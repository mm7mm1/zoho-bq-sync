"""BigQuery adapter wiring with a mocked google-cloud-bigquery client (no GCP calls)."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from google.api_core import exceptions as gexc
from google.cloud import bigquery

from zoho_bq_sync.config import BigQuerySettings
from zoho_bq_sync.errors import SafetyCheckError
from zoho_bq_sync.schema.model import Column, TableSpec
from zoho_bq_sync.warehouse.base import ApplyBatch, ChildBatch, SyncState
from zoho_bq_sync.warehouse.bigquery import BigQueryWarehouse, to_schema
from zoho_bq_sync.warehouse.ops import (
    RECONCILIATION_COLUMNS,
    RECONCILIATION_TABLE,
    RUNS_COLUMNS,
    RUNS_TABLE,
    STATE_COLUMNS,
    STATE_TABLE,
)

SETTINGS = BigQuerySettings(project="demo-proj", dataset="zoho_crm", staging_dataset="zoho_crm_staging", location="EU")
PARENT = TableSpec(
    "wedding_bookings",
    "Wedding_Bookings",
    (Column("id", "STRING", "REQUIRED"), Column("modified_time", "TIMESTAMP"), Column("_is_deleted", "BOOL")),
    version_column="modified_time",
)
CHILD = TableSpec(
    "wedding_bookings_services",
    "Booked_Services",
    (
        Column("id", "STRING", "REQUIRED"),
        Column("parent_id", "STRING", "REQUIRED"),
        Column("_parent_modified_time", "TIMESTAMP"),
    ),
    version_column="_parent_modified_time",
    parent_key="parent_id",
    subform_field="Booked_Services",
)
RUN_TS = datetime(2026, 11, 17, 10, tzinfo=UTC)


def batch(**kw):
    defaults = dict(
        module="Wedding_Bookings",
        run_id="r20261117T100000Z_abc123",
        run_ts=RUN_TS,
        mode="incremental",
        parent_spec=PARENT,
        parent_rows=[{"id": "1", "modified_time": "2026-11-17T09:00:00+00:00", "_is_deleted": False}],
        children=[
            ChildBatch(CHILD, [{"id": "s1", "parent_id": "1", "_parent_modified_time": "2026-11-17T09:00:00+00:00"}])
        ],
        deleted=[],
        soft_delete_missing=False,
        max_delete_fraction=0.5,
        new_state=SyncState("Wedding_Bookings", "wedding_bookings", last_modified_time=RUN_TS),
    )
    defaults.update(kw)
    return ApplyBatch(**defaults)


def make_client(guard_rows=None, child_guard_rows=None):
    client = MagicMock()
    script_job = MagicMock(job_id="job-1")
    client.guards = []

    def query(sql, job_config=None):
        job = MagicMock(job_id="q")
        if sql.startswith("SELECT COUNT(*) AS active_rows"):
            client.guards.append((sql, job_config))
            rows = child_guard_rows if "FROM `demo-proj.zoho_crm.wedding_bookings_services`" in sql else guard_rows
            job.result.return_value = rows or [{"active_rows": 0, "would_delete": 0}]
            return job
        client.scripts.append((sql, job_config))
        return script_job

    client.scripts = []
    client.query.side_effect = query
    client.list_jobs.return_value = [
        SimpleNamespace(
            statement_type="MERGE",
            dml_stats=SimpleNamespace(inserted_row_count=1, updated_row_count=2, deleted_row_count=0),
            query="MERGE x",
        ),
    ]
    return client


def test_apply_batch_stages_with_load_jobs_and_runs_one_transaction():
    client = make_client()
    wh = BigQueryWarehouse(SETTINGS, client=client, sleep=lambda s: None)
    stats = wh.apply_batch(batch())

    created = [c.args[0].table_id for c in client.create_table.call_args_list]
    assert created == [
        "wedding_bookings__r20261117T100000Z_abc123",
        "wedding_bookings_services__r20261117T100000Z_abc123",
    ]
    load_targets = [c.args[1] for c in client.load_table_from_json.call_args_list]
    assert load_targets == [
        "demo-proj.zoho_crm_staging.wedding_bookings__r20261117T100000Z_abc123",
        "demo-proj.zoho_crm_staging.wedding_bookings_services__r20261117T100000Z_abc123",
    ]
    ((script, config),) = client.scripts
    assert (
        script.startswith("BEGIN\nBEGIN TRANSACTION;") and "MERGE `demo-proj.zoho_crm.wedding_bookings` AS T" in script
    )
    params = {p.name: p for p in config.query_parameters}
    assert params["run_id"].value == "r20261117T100000Z_abc123" and params["checkpoint"].type_ == "TIMESTAMP"
    assert stats.summary() == {"inserted": 1, "updated": 2, "deleted": 0}
    assert client.delete_table.call_count == 2  # staging dropped after commit


def test_full_resync_guard_blocks_mass_delete_before_transaction():
    client = make_client(guard_rows=[{"active_rows": 10, "would_delete": 9}])
    wh = BigQueryWarehouse(SETTINGS, client=client)
    with pytest.raises(SafetyCheckError):
        wh.apply_batch(batch(mode="full", soft_delete_missing=True))
    assert client.scripts == [] and client.delete_table.call_count == 0  # staging kept for debugging


@pytest.mark.parametrize("mode", ["full", "incremental"])
def test_guard_covers_child_tables_in_every_mode(mode):
    client = make_client(child_guard_rows=[{"active_rows": 30, "would_delete": 20}])
    with pytest.raises(SafetyCheckError, match=f"This {mode} run would soft-delete 20 of 30"):
        BigQueryWarehouse(SETTINGS, client=client).apply_batch(batch(mode=mode, soft_delete_missing=mode == "full"))
    assert client.scripts == []
    guard_sql, config = client.guards[-1]
    # A full run also drops children of parents that are gone; the others touch only re-read parents.
    assert ("@run_ts" in guard_sql) == (mode == "full")
    assert ("wedding_bookings__r20261117T100000Z_abc123` GROUP BY id) AS P" in guard_sql) == (mode == "incremental")
    assert config.query_parameters[0].value == RUN_TS


def test_guard_lets_a_small_child_table_lose_its_rows():
    client = make_client(child_guard_rows=[{"active_rows": 19, "would_delete": 19}])
    BigQueryWarehouse(SETTINGS, client=client).apply_batch(batch())
    assert len(client.scripts) == 1


def test_state_columns_are_added_to_a_table_from_an_older_version():
    old = [c for c in STATE_COLUMNS if c.name not in ("child_tables", "full_sync_pending")]
    tables = {STATE_TABLE: old, RUNS_TABLE: RUNS_COLUMNS, RECONCILIATION_TABLE: RECONCILIATION_COLUMNS}
    client = MagicMock()
    schemas = {name: SimpleNamespace(schema=to_schema(columns)) for name, columns in tables.items()}
    client.get_table.side_effect = lambda table_id: schemas[table_id.rsplit(".", 1)[1]]
    BigQueryWarehouse(SETTINGS, client=client).ensure_ops_tables()
    assert [f.name for f in schemas[STATE_TABLE].schema] == [c.name for c in STATE_COLUMNS]
    client.update_table.assert_called_once_with(schemas[STATE_TABLE], ["schema"])
    client.create_table.assert_not_called()


@pytest.mark.parametrize("stored,expected", [(None, None), ("", ()), ("a,b", ("a", "b"))])
def test_child_tables_round_trip_and_unknown_differs_from_none(stored, expected):
    client = MagicMock()
    client.query.return_value.result.return_value = [
        {"module": "Deals", "table_name": "deals", "child_tables": stored, "full_sync_pending": "why"}
    ]
    state = BigQueryWarehouse(SETTINGS, client=client).load_state("Deals")
    assert state.child_tables == expected and state.full_sync_pending == "why"

    client = make_client()
    new_state = SyncState("Deals", "deals", child_tables=("a", "b"))
    BigQueryWarehouse(SETTINGS, client=client).apply_batch(batch(mode="window", new_state=new_state))
    params = {p.name: p.value for p in client.scripts[0][1].query_parameters}
    assert params["child_tables"] == "a,b" and params["mode"] == "window"


def test_pending_full_sync_is_written_to_the_state_row():
    client = make_client()
    BigQueryWarehouse(SETTINGS, client=client).mark_full_sync_pending("Deals", "new table")
    ((statement, config),) = client.scripts
    assert statement == (
        "UPDATE `demo-proj.zoho_crm._sync_state` SET full_sync_pending = @reason WHERE module = @module"
    )
    assert {p.name: p.value for p in config.query_parameters} == {"module": "Deals", "reason": "new table"}


def test_concurrent_update_is_retried():
    client = make_client()
    calls = {"n": 0}
    original = client.query.side_effect

    def flaky(sql, job_config=None):
        if sql.startswith("BEGIN") and calls["n"] == 0:
            calls["n"] += 1
            raise gexc.BadRequest("Transaction is aborted due to concurrent update against table x")
        return original(sql, job_config)

    client.query.side_effect = flaky
    sleeps = []
    BigQueryWarehouse(SETTINGS, client=client, sleep=sleeps.append).apply_batch(batch())
    assert sleeps == [5] and len(client.scripts) == 1


def test_get_table_columns_normalizes_legacy_types():
    client = MagicMock()
    client.get_table.return_value = SimpleNamespace(
        schema=[
            bigquery.SchemaField("id", "STRING", mode="REQUIRED"),
            bigquery.SchemaField("guests", "INTEGER", description="Zoho field Guests: Guests (integer)"),
            bigquery.SchemaField("ok", "BOOLEAN"),
        ]
    )
    cols = BigQueryWarehouse(SETTINGS, client=client).get_table_columns("wedding_bookings")
    assert [(c.name, c.type, c.mode, c.description) for c in cols] == [
        ("id", "STRING", "REQUIRED", None),
        ("guests", "INT64", "NULLABLE", "Zoho field Guests: Guests (integer)"),
        ("ok", "BOOL", "NULLABLE", None),
    ]


def test_missing_table_returns_none():
    client = MagicMock()
    client.get_table.side_effect = gexc.NotFound("nope")
    assert BigQueryWarehouse(SETTINGS, client=client).get_table_columns("x") is None


def test_add_columns_appends_nullable_fields():
    client = MagicMock()
    table = SimpleNamespace(schema=[bigquery.SchemaField("id", "STRING", mode="REQUIRED")])
    client.get_table.return_value = table
    BigQueryWarehouse(SETTINGS, client=client).add_columns(
        "wedding_bookings", [Column("apostille_deadline", "DATE", "REQUIRED")]
    )
    assert [(f.name, f.field_type, f.mode) for f in table.schema] == [
        ("id", "STRING", "REQUIRED"),
        ("apostille_deadline", "DATE", "NULLABLE"),
    ]
    client.update_table.assert_called_once_with(table, ["schema"])
