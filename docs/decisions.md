# Decisions

Short records of the choices that shape the sync: the context, the decision, and its cost.
[architecture.md](architecture.md) shows how the pieces fit together.

## 1. The checkpoint commits in the same transaction as the data

**Context.** An incremental sync keeps two things in step: the rows in BigQuery and the point in
Zoho it has read up to. If they are written separately, a crash between the two writes either
loses records (checkpoint ahead of data) or leaves the two out of step.

**Decision.** `_sync_state` is updated by a MERGE inside the same BigQuery transaction as the
parent, subform and deletion statements. Either all of them commit or none do.

**Cost.** A failure anywhere in the batch discards the whole batch, and the next run reads the
same window again, spending the same Zoho API calls a second time.

## 2. A versioned MERGE over an overlapping window

**Context.** Runs repeat: a retry, a crash, the overlap below. A plain upsert would let an older
read overwrite a newer row.

**Decision.** Each run reads from the checkpoint minus `SYNC_OVERLAP_SECONDS` (300 by default).
The MERGE updates a row only when `S.modified_time >= T.modified_time`, so a replay never moves a
row back in time. The same version may rewrite a row, which is how new columns get backfilled.

**Cost.** Every run re-reads the last five minutes of changes it already has. Correctness rests
on Zoho bumping `Modified_Time` on every edit; where the docs do not prove that (a subform-only
edit), [zoho_api_notes.md](zoho_api_notes.md) flags it and
[live_check.md](live_check.md) shows how to check it.

## 3. A drift-safe checkpoint

**Context.** The list API paginates by offset over records sorted by `Modified_Time`. A record
edited during the run jumps to the end, the rest shift left, and one record can slide onto a page
already read. A deletion shifts the list in the same way but leaves no `Modified_Time` to notice.
Advancing the checkpoint to the max `Modified_Time` seen would lose the skipped record for good,
and a full resync would take it for deleted.

**Decision.** After a listing of more than one page, every page that had a next one is requested
again ([sync/extract.py](../src/zoho_bq_sync/sync/extract.py)). If the ids on it are no longer the
same, the list has shifted. The checkpoint advances only over the pages before the first shift and
before the first edit made during extraction
([sync/checkpoint.py](../src/zoho_bq_sync/sync/checkpoint.py)), and a full resync skips its
missing-row step and leaves the deletion checkpoint where it was. Later pages are still merged; the
next run re-reads from the safe point. Polling the deleted-records endpoint instead would be
cheaper, but Zoho does not document how soon a deletion appears there, and it would not show a
record that left the list for another reason.

**Cost.** A listing of `n` pages costs `n - 1` more calls; one page (200 records) costs nothing.
On a busy org the checkpoint moves more slowly than the data, so runs re-read more records than
strictly changed.

## 4. Load jobs into staging tables, not streaming inserts

**Context.** Rows still in the streaming buffer cannot be changed by UPDATE, DELETE or MERGE, and
the MERGE runs right after the load.

**Decision.** Each batch is loaded with a load job into `zoho_crm_staging`, then merged into
`zoho_crm` inside the transaction. Load jobs are free, atomic and checked against the schema.

**Cost.** A load job takes seconds rather than milliseconds, and BigQuery caps load jobs per table
per day. Both are fine for a scheduled batch and would not be for a real-time feed.

## 5. Additive-only schema evolution, outside the transaction

**Context.** Zoho admins add, rename and retype fields without telling anyone. BigQuery does not
allow DDL inside a multi-statement transaction.

**Decision.** New fields become NULLABLE columns, supported widenings use
`ALTER COLUMN SET DATA TYPE`, and a narrowed type is coerced into the wider column. Nothing is
dropped or renamed. Any other type conflict raises `SchemaConflictError` before a row is written.
The column description names the Zoho field that fills it, so a column whose field is gone is not
handed to another field with a similar name.

The DDL runs before the data transaction. An unused NULLABLE column is harmless, but the DDL also
hides that old records were never loaded: after a failed run the table and the column simply exist.
So when a target table is new or changed, or `BACKFILL_ON_NEW_FIELDS` applies, the need for a full
read is first written to `_sync_state.full_sync_pending`. Every run is full until one commits. A
full run clears only the request it started with.

**Cost.** Columns only accumulate. A field renamed in Zoho shows up as a new column, and its
history stays in the old one, so a query has to COALESCE the two. Columns created before the
description named the field keep the old rule. A subform added to a large module triggers one full
read, which costs a call per record. If that does not fit `ZOHO_MAX_API_CALLS_PER_RUN`, the module
fails every run, and its ordinary edits stop too, until the cap is raised: a loud stop instead of a
subform table that silently lacks old rows. After a target moves back to a table it used before,
records deleted in between stay active there if the list shifts during the full read; the count
check shows it and `sync --full` repairs it.

## 6. Soft deletes, with a guard on mass deletion

**Context.** Deleted records still matter for audit and for last month's numbers. A full resync
also marks as deleted every row that Zoho no longer returns, so a bad response could wipe a table.

**Decision.** Deletions set `_is_deleted` and `_deleted_at` instead of removing rows. Before a full
resync applies, a guard counts how many active rows it would delete and refuses if that exceeds
`MAX_DELETE_FRACTION` (0.5 by default). Subform rows are deleted by every run, whenever their
re-read parent no longer has them, so each subform table is guarded in every mode. There the guard
starts at 20 rows: emptying a few subforms can legitimately remove most of a small table.

A full resync judges only rows that are older than itself. A row that another run wrote, or that
changed in Zoho, after it started is left alone.

**Cost.** Every analyst query needs `_is_deleted IS NOT TRUE`, and storage keeps the deleted rows.
A genuine mass deletion in Zoho needs someone to raise the threshold for one run. The guard does not
see a bad response that empties fewer subforms than the threshold; a response without the subform
key is logged as `subform_missing_in_response`.

## 7. One transaction per module

**Context.** One broken module (a schema conflict, a permissions change) should not stop the
others from syncing.

**Decision.** Each module runs and commits on its own. A failed module is logged and skipped, and
the run still exits non-zero, so the Cloud Run execution shows as failed. A table belongs to one
module or subform: a second one mapped to it fails before it writes, because each would soft-delete
the other's rows.

**Cost.** Modules are not consistent with each other: after a partial failure one table can be
newer than a related one until the next good run.

## 8. A hard API call budget per run

**Context.** Zoho API credits are shared by the whole org for 24 hours. A runaway sync, or a
subform module that needs one call per changed record, could starve every other integration.

**Decision.** The client counts calls and raises `ApiBudgetExceeded` at
`ZOHO_MAX_API_CALLS_PER_RUN` (2000 by default). The error tells the operator to check the org's
daily credits before raising it. Once a module is listed, the calls it still needs are known. If
they do not fit, it fails at once and leaves the budget to the modules after it.

**Cost.** A backfill larger than the budget cannot finish: the checkpoint only moves with a
committed batch, so every run starts from the same place and fails at the same point until someone
raises the cap. The budget is per process. Cloud Run repeats a failed task once
(`--max-retries 1`), so one scheduled execution can spend up to twice the cap.

## 9. The warehouse behind a small protocol

**Context.** The engine's logic (checkpoints, deletions, schema changes) needs fast tests, and a
BigQuery project is not available in CI.

**Decision.** The engine talks to a `Warehouse` protocol. Orchestration is tested against an
in-memory model of the SQL semantics, and the BigQuery SQL is tested as strings.

**Cost.** Unit tests do not prove that the SQL runs on BigQuery. Only the live integration test
does, and it needs a real project, so it is not part of CI.
