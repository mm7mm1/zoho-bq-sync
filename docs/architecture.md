# Architecture

## Components

```mermaid
flowchart TB
  subgraph GCP
    SCH[Cloud Scheduler] -->|POST jobs/zoho-bq-sync:run| JOB
    subgraph JOB[Cloud Run Job - one task]
      CLI[cli.py] --> ENG[sync/engine.py]
      ENG --> MD[zoho/metadata.py]
      ENG --> EX[sync/extract.py] --> RC[zoho/records.py]
      MD --> HC[zoho/client.py]
      RC --> HC
      HC --> AUTH[zoho/auth.py]
      ENG --> SB[schema/builder.py + evolution.py]
      ENG --> TR[transform/normalize.py]
      ENG --> CP[sync/checkpoint.py]
      ENG --> WH[warehouse/bigquery.py] --> SQL[warehouse/sql.py]
    end
    SM[(Secret Manager)] -. file mount .-> AUTH
    WH --> STG[(zoho_crm_staging)]
    WH --> DW[(zoho_crm)]
    JOB --> LOG[Cloud Logging]
  end
  AUTH --> ZA[Zoho Accounts]
  HC --> ZC[Zoho CRM API v8]
```

## One module, one run

```mermaid
sequenceDiagram
  autonumber
  participant E as Engine
  participant Z as Zoho API v8
  participant B as BigQuery
  E->>Z: GET settings/fields?module=Wedding_Bookings
  E->>Z: GET settings/fields?module=Booked_Services (subform)
  E->>B: SELECT _sync_state (checkpoint)
  E->>B: get_table schema
  opt a target table is new or changed, or a backfill is due
    E->>B: UPDATE _sync_state SET full_sync_pending
  end
  E->>B: create table / ADD COLUMN / ALTER COLUMN SET DATA TYPE (additive DDL)
  E->>Z: GET Wedding_Bookings?fields=Modified_Time&sort_by=Modified_Time (If-Modified-Since: checkpoint-overlap)
  opt more than one page
    E->>Z: the same request for every page but the last (has the list shifted?)
  end
  loop per changed record (subform module)
    E->>Z: GET Wedding_Bookings/{id}
  end
  E->>Z: GET Wedding_Bookings/deleted?type=all (If-Modified-Since)
  E->>B: load jobs -> staging tables (parent, child, deleted)
  E->>B: SELECT delete guard (child tables, on a full run also the parent)
  E->>B: BEGIN TRANSACTION, MERGE parent, MERGE child, soft-delete removed children, apply deletions + cascade, MERGE _sync_state, COMMIT
  E->>Z: GET Wedding_Bookings/actions/count
  E->>B: reconciliation counts, append _reconciliation and _sync_runs
```

## Data model

```mermaid
erDiagram
  wedding_bookings ||--o{ wedding_bookings_services : "parent_id = id"
  wedding_bookings {
    STRING id PK "Zoho record id"
    STRING name
    STRING ceremony_type
    DATE wedding_date
    NUMERIC package_price
    TIMESTAMP modified_time "version column"
    STRING owner_id
    STRING owner_name
    TIMESTAMP _synced_at
    STRING _run_id
    BOOL _is_deleted
    TIMESTAMP _deleted_at
    STRING _raw_json
  }
  wedding_bookings_services {
    STRING id PK "subform row id"
    STRING parent_id FK
    INT64 _row_index
    TIMESTAMP _parent_modified_time "version column"
    STRING service_name
    NUMERIC unit_price
    INT64 quantity
    BOOL _is_deleted
  }
  _sync_state {
    STRING module PK
    TIMESTAMP last_modified_time "checkpoint"
    TIMESTAMP last_deleted_check
    TIMESTAMP updated_at "last success"
    STRING child_tables
    STRING full_sync_pending "why the next run must be full"
  }
```

## Key design decisions

The checkpoint commits with the data, a versioned MERGE, a drift-safe checkpoint, load jobs
instead of streaming, additive-only schema changes, soft deletes with a mass-deletion guard,
one transaction per module, a hard API budget and a warehouse protocol.
[decisions.md](decisions.md) records the context and the cost of each.

## Type mapping

| Zoho data_type | BigQuery | Notes |
|---|---|---|
| text, textarea, email, phone, website, picklist, autonumber | STRING | |
| integer, bigint | INT64 | |
| double, percent | FLOAT64 | |
| currency, decimal | NUMERIC | Loaded as a decimal string: no float rounding |
| boolean | BOOL | |
| date | DATE | |
| datetime | TIMESTAMP | Converted to UTC |
| lookup, ownerlookup, userlookup | `<f>_id` STRING + `<f>_name` STRING | |
| multiselectpicklist | REPEATED STRING | `UNNEST()` in queries |
| multiselectlookup, multiuserlookup, fileupload, imageupload, consent_lookup | STRING (JSON text) | `JSON_VALUE()` works on it |
| formula, rollup_summary | from `return_type` | |
| subform | child table | `<parent>_<subform>` or `TABLE_NAME_OVERRIDES` |
| unknown | via `json_type`, else JSON text | Logs `type_mapping_fallback` |

Column names come from the Zoho API name, lowercased, with non-`[a-z0-9_]` characters replaced.
A leading `_` is reserved for pipeline columns. Collisions are resolved deterministically by Zoho
field id order. Each column description starts with the Zoho field it belongs to
(`Zoho field Vendor.name: ...`), and a later run keeps that assignment. Do not edit that part.
