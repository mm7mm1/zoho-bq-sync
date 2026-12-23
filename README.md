# zoho-bq-sync

[![CI](https://github.com/mm7mm1/zoho-bq-sync/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/mm7mm1/zoho-bq-sync/actions/workflows/ci.yml)

Zoho CRM (REST API v8) to Google BigQuery replication for a demo business: an agency that
organizes international weddings and civil marriages. Zoho CRM is the operational system.
BigQuery is the analytical warehouse.

The demo runs against a **Zoho developer org with synthetic records** (every booking name
starts with `WB-SYN-`). Unit tests use clearly labelled mocks. Nothing has been deployed yet.
`deploy/` holds the scripts that do it.

## What it does

| Capability | How |
|---|---|
| OAuth 2.0 | Refresh-token grant, the 1 h access token is cached and refreshed 5 min before expiry. Re-auth happens once on `INVALID_TOKEN`. A guard stops refresh storms (Zoho allows 10 tokens per 10 min). |
| Data centers | `ZOHO_DC` = us, eu, in, au, jp, cn, ca, sa, us-developer, us-sandbox or eu-developer, plus explicit URL overrides |
| Discovery | `GET /settings/modules` and `GET /settings/fields?module=` cover standard, custom and subform modules. Converted leads are a known gap, see the limitations. |
| Dynamic schema | Zoho `data_type` is mapped to a BigQuery type. New fields arrive as `ADD COLUMN` (NULLABLE). Safe widening uses `ALTER COLUMN SET DATA TYPE`. Nothing is ever dropped. |
| Subforms | Each subform goes to its own child table with a `parent_id` FK. Rows removed in Zoho are soft-deleted when the parent is re-synced. |
| Incremental | `If-Modified-Since` + `sort_by=Modified_Time`. The persistent checkpoint stays behind any edit or deletion that shifted the list during paging, and has a configurable overlap. |
| Deletions | `GET /{module}/deleted?type=all` handles incremental deletes. A full resync soft-deletes rows missing upstream. A mass-delete guard covers the module table and its subform tables. |
| Idempotent writes | Load job into a staging table, then versioned `MERGE` statements and the checkpoint update in **one BigQuery transaction** |
| Rate limits | Exponential backoff with jitter, `Retry-After`, a 429-aware client, `X-API-CREDITS-REMAINING` tracking and a per-run API-call budget |
| Observability | JSON logs for Cloud Logging, `_sync_runs`, `_sync_state` and `_reconciliation` tables, a freshness command and log-based metrics |

## Architecture

```mermaid
flowchart LR
  SCH[Cloud Scheduler<br/>daily 02:00] -->|OAuth, run.invoker| JOB[Cloud Run Job<br/>python -m zoho_bq_sync sync]
  SM[(Secret Manager<br/>zoho-oauth JSON)] -->|mounted file| JOB
  JOB -->|refresh token| ACC[accounts.zoho.*<br/>/oauth/v2/token]
  JOB -->|metadata, records, deleted, count| API[Zoho CRM API v8]
  JOB -->|load jobs| STG[(zoho_crm_staging<br/>per-run tables, 24h TTL)]
  STG -->|MERGE in one transaction| DW[(zoho_crm<br/>wedding_bookings<br/>wedding_bookings_services)]
  JOB --> OPS[(zoho_crm._sync_state<br/>_sync_runs<br/>_reconciliation)]
  JOB -->|JSON stdout| LOG[Cloud Logging] --> MON[Log metrics + alerts]
```

More diagrams are in [docs/architecture.md](docs/architecture.md), and the design decisions with
their costs in [docs/decisions.md](docs/decisions.md).

## Repository layout

```
src/zoho_bq_sync/
  config.py            env configuration, data centers
  secrets.py           env / mounted file / Secret Manager resolution
  logging_setup.py     JSON (Cloud Logging) and text formatters, run context
  zoho/
    auth.py            OAuth refresh-token flow
    client.py          HTTP client: retries, backoff, re-auth, budget, credits
    metadata.py        module and field discovery
    records.py         list (page/page_token), by ids, single record, deleted, count
  schema/
    type_mapping.py    Zoho data_type -> BigQuery type
    naming.py          identifier normalization and collision handling
    builder.py         parent and child TableSpecs from metadata
    evolution.py       additive schema diff (create / add / widen / conflict)
  transform/
    coerce.py          value coercion (NUMERIC as decimal string, UTC timestamps)
    normalize.py       record -> parent row, subform -> child rows
  warehouse/
    sql.py             MERGE / UPDATE / transaction SQL generation
    bigquery.py        staging, transaction, DDL, reconciliation queries
    ops.py             operational table schemas
  sync/
    extract.py         extraction strategy per module
    checkpoint.py      drift-safe checkpoint
    engine.py          orchestration
    reconcile.py       row-count checks
  demo/synthetic.py    deterministic synthetic bookings
scripts/               OAuth bootstrap, seeding and mutation of demo data
sql/demo, sql/monitoring
deploy/                GCP setup, Cloud Run Job, Scheduler, monitoring
tests/unit             mocked, fast
tests/integration      live Zoho / BigQuery, opt-in
docs/                  architecture, decisions, Zoho API notes, setup, deployment, live check
```

## Quick start (local)

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt && pip install -e .
python -m pytest tests -q          # unit tests, no network
cp .env.example .env               # then fill it in (GCP_PROJECT has no default)
# this repo's own gcloud config and ADC, separate from other GCP work: docs/live_check.md, Setup
CLOUDSDK_CONFIG=$HOME/.config/gcloud-zoho-bq-sync gcloud auth application-default login
set -a; source .env; set +a
python -m zoho_bq_sync discover --modules Wedding_Bookings
python -m zoho_bq_sync sync --summary
```

1. Zoho org and module setup: [docs/zoho_setup.md](docs/zoho_setup.md).
2. GCP deployment: [docs/deployment.md](docs/deployment.md).
3. Checking a live run step by step: [docs/live_check.md](docs/live_check.md).

## Commands

| Command | Purpose |
|---|---|
| `sync` | Incremental by default. The first run is a full load. |
| `sync --full` | Manual full resync: re-reads everything and soft-deletes rows missing in Zoho |
| `sync --since 2026-11-01T00:00:00Z [--until ...]` | Replays a window. The checkpoint is not moved. |
| `sync --dry-run` | Extracts and plans only, writes nothing to BigQuery |
| `discover [--compare-bigquery]` | Shows the generated schema and marks columns that would be added |
| `reconcile` | Compares the Zoho record count with active BigQuery rows (read-only) |
| `freshness --max-age-hours 26` | Exits with code 2 if a module has no recent successful sync. A module listed in `ZOHO_MODULES` that never synced counts as stale, a window replay does not count as a sync. |

## Tests

```bash
python -m pytest tests -q                                   # unit (default, mocked)
ruff check . && ruff format --check .                      # lint and format, also in CI
mypy                                                       # type check, also in CI
RUN_LIVE_TESTS=1 python -m pytest -m integration tests/integration/test_live_zoho.py
RUN_LIVE_TESTS=1 BQ_TEST_PROJECT=<project> python -m pytest -m integration tests/integration/test_live_bigquery.py
```

The unit tests cover OAuth refresh, pagination (`page` and `page_token`), field chunking, retry and
backoff, field discovery, type mapping, schema evolution, subform normalization, MERGE SQL,
checkpoints, records edited or deleted between two pages, the BigQuery adapter (mocked client), the
deploy scripts (stub `gcloud`) and end-to-end orchestration.
The orchestration tests use an in-memory warehouse that models the SQL semantics.
The live BigQuery test runs the generated SQL against a temporary dataset.

## Status and honest limitations

- CI runs the 193 unit tests on Python 3.11 and 3.14 and builds the Docker image on every pull request.
- Not yet verified: the live integration tests and the GCP deployment.
  Run them in your project first, following [docs/live_check.md](docs/live_check.md).
- Leads: a converted lead drops out of the list Zoho returns by default, so its conversion is not replicated.
  See [docs/zoho_api_notes.md](docs/zoho_api_notes.md#known-limitations-and-alternatives-not-implemented).
- Zoho API behaviour that cannot be proven from the docs (e.g. whether an edit to a subform row
  alone bumps the parent `Modified_Time`) is flagged in [docs/zoho_api_notes.md](docs/zoho_api_notes.md).
  [docs/live_check.md](docs/live_check.md) shows how to check it.
