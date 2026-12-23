# Live check

How to run the pipeline against a Zoho developer org with synthetic bookings (`WB-SYN-` prefix)
and a real BigQuery dataset, and what each step should show. The unit tests use mocks; this page
covers what they cannot prove.

## Setup

1. Create the Zoho module, the subform and the OAuth client: [zoho_setup.md](zoho_setup.md).

2. Local configuration. `GCP_PROJECT` has no default on purpose.

```bash
cp .env.example .env
```

3. Google credentials for BigQuery, kept apart from any other gcloud work on the machine:

```bash
set -a; source .env; set +a
gcloud config configurations create zoho-bq-sync --no-activate
gcloud config set account you@example.com --configuration zoho-bq-sync
gcloud config set project "$GCP_PROJECT" --configuration zoho-bq-sync
CLOUDSDK_CONFIG=$HOME/.config/gcloud-zoho-bq-sync gcloud auth application-default login
CLOUDSDK_CONFIG=$HOME/.config/gcloud-zoho-bq-sync gcloud auth application-default set-quota-project "$GCP_PROJECT"
```

Then uncomment `CLOUDSDK_ACTIVE_CONFIG_NAME` and `GOOGLE_APPLICATION_CREDENTIALS` in `.env` and
source it again. The global gcloud configuration and the global ADC stay untouched.

4. Check the Zoho layout and seed synthetic data:

```bash
python scripts/seed_demo_data.py check
python scripts/seed_demo_data.py create --count 8
```

5. Integration tests: Zoho read-only, BigQuery in a temporary dataset.

```bash
RUN_LIVE_TESTS=1 BQ_TEST_PROJECT="$GCP_PROJECT" python -m pytest -m integration -q
```

## Initial load

```bash
python -m zoho_bq_sync sync --summary
```

Expected: both datasets and all tables are created, `extraction_window mode=full reason=no
checkpoint (initial load)`, one `bq_transaction_committed`, and `reconciliation ... status=OK`.

Run the queries in `sql/demo/` with
`bq query --project_id="$GCP_PROJECT" --use_legacy_sql=false < sql/demo/<file>.sql`:

| Query | Expected |
|---|---|
| `01_parent_bookings` | 8 rows with typed columns |
| `02_child_services` | every subform row with its `parent_id` |
| `03_parent_child_join` | `services_total` equals `package_price` for each booking |

## A new field, an edit and a removed subform row

1. In Zoho Setup, add the field **Apostille Deadline** (Date) to Wedding Bookings.
2. On one booking set it to 2027-05-20, delete one Booked Services row, and save.
3. `python -m zoho_bq_sync discover --modules Wedding_Bookings --compare-bigquery` marks
   `apostille_deadline` as `NEW`.
4. Run `python -m zoho_bq_sync sync --summary` again, with no code change. Expected:
   `schema_evolved added=[...]`, then `extraction_window mode=incremental`.

| Query | Expected |
|---|---|
| `04_schema_columns` | `apostille_deadline DATE YES` as the last column |
| `05_new_field_values` | the edited booking has the date, the others are NULL |
| `06_sync_state` | the checkpoint equals the latest `Modified_Time` read |
| `07_sync_runs` | a `full` run, then an `incremental` one with fewer `api_calls` |
| `08_reconciliation` | parent and child checks are OK |
| `09_deleted_rows` | the removed subform row with `_is_deleted = TRUE` |

An incremental run re-reads everything modified within the overlap window (300 s by default)
before the checkpoint, so it can list more records than were edited.

## Several list pages

The seeded org fits on one page. A small page size exercises the paging:

```bash
ZOHO_PAGE_SIZE=3 python -m zoho_bq_sync sync --full --summary
```

Expected: `drift_detected: false`. After a listing of several pages, every page but the last is
requested again to see whether the list has shifted. If `pagination_drift_detected` appears while
nobody is editing, Zoho does not keep the order of records with the same `Modified_Time` between two
requests, and a full resync of a multi-page module would never soft-delete missing rows.

## Subform edits and the parent `Modified_Time`

Edit **only** a subform row of one booking in the Zoho UI, at least 5 minutes after the last other
change, then run `sync` and check that the booking is in the run. If it is not, the org does not
bump the parent's `Modified_Time` for subform edits, and such edits arrive only with `sync --full`.

## Token limit

Every CLI command and every `seed_demo_data.py` call refreshes a Zoho access token, and Zoho
allows 10 per refresh token in 10 minutes. Beyond that the refresh fails with
`Zoho token refresh failed: HTTP 400, error=Access Denied` until the window clears.
