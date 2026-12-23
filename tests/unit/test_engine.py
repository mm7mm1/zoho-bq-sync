"""End-to-end orchestration on MOCK Zoho + in-memory warehouse (no network)."""

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import FakeClock, FakeMetadata, FakeRecords, InMemoryWarehouse, zf
from zoho_bq_sync.config import SyncSettings
from zoho_bq_sync.sync.engine import SyncEngine, SyncRunFailed
from zoho_bq_sync.zoho.metadata import ZohoModule

UTC = UTC
MODULE = "Wedding_Bookings"
SETTINGS = SyncSettings(
    modules=(MODULE,), overlap_seconds=300, table_name_overrides={"Booked_Services": "wedding_bookings_services"}
)


def parent_fields():
    return [
        zf("Name", "text", "10"),
        zf("Modified_Time", "datetime", "11"),
        zf("Package_Price", "currency", "12"),
        zf("Booking_Status", "picklist", "13"),
        zf("Booked_Services", "subform", "14", associated_module="Booked_Services"),
    ]


def service_fields():
    return [zf("Service_Name", "text", "20"), zf("Unit_Price", "currency", "21"), zf("Parent_Id", "lookup", "22")]


def booking(rid, name, services, status="Inquiry"):
    return {
        "id": rid,
        "Name": name,
        "Package_Price": sum(s["Unit_Price"] for s in services),
        "Booking_Status": status,
        "Booked_Services": [{"Parent_Id": {"id": rid}, **s} for s in services],
    }


@pytest.fixture
def env():
    clock = FakeClock(datetime(2026, 11, 17, 9, 0, tzinfo=UTC))
    metadata = FakeMetadata(
        [
            ZohoModule("Wedding_Bookings", generated_type="custom"),
            ZohoModule("Booked_Services", generated_type="subform"),
        ],
        {MODULE: parent_fields(), "Booked_Services": service_fields()},
    )
    records = FakeRecords(clock, subform_fields=["Booked_Services"])
    records.upsert(
        MODULE,
        booking(
            "1",
            "WB-SYN-0001",
            [
                {"id": "s1", "Service_Name": "Civil registration", "Unit_Price": 650},
                {"id": "s2", "Service_Name": "Photographer", "Unit_Price": 1200},
            ],
        ),
    )
    clock.advance(60)
    records.upsert(MODULE, booking("2", "WB-SYN-0002", [{"id": "s3", "Service_Name": "Venue", "Unit_Price": 2100}]))
    clock.advance(60)
    warehouse = InMemoryWarehouse()
    return clock, metadata, records, warehouse


def run(env, settings=SETTINGS, **kw):
    clock, metadata, records, warehouse = env
    clock.advance(600)
    engine = SyncEngine(metadata=metadata, records=records, warehouse=warehouse, settings=settings, clock=clock)
    return engine.run(**kw)


def test_initial_full_load_creates_parent_and_child_tables(env):
    _, _, records, wh = env
    report = run(env)
    (result,) = report.modules
    assert result.mode == "full" and result.status == "success"
    assert set(wh.tables) == {"wedding_bookings", "wedding_bookings_services"}
    assert set(wh.active("wedding_bookings")) == {"1", "2"}
    children = wh.active("wedding_bookings_services")
    assert {k: v["parent_id"] for k, v in children.items()} == {"s1": "1", "s2": "1", "s3": "2"}
    assert children["s2"]["unit_price"] == "1200"
    # Subform module: list call asks only for ids + Modified_Time, then one GET per record.
    assert records.list_calls[0]["fields"] == ["Modified_Time"] and records.detail_calls == 2
    state = wh.states[MODULE]
    assert state.last_modified_time == datetime(2026, 11, 17, 9, 1, tzinfo=UTC)
    assert all(r["status"] == "OK" for r in result.reconciliation)
    assert wh.runs[0]["status"] == "success" and wh.runs[0]["mode"] == "full"


def test_incremental_uses_checkpoint_minus_overlap_and_upserts(env):
    clock, _, records, wh = env
    run(env)
    clock.advance(60)
    changed = records.store[MODULE]["2"]
    changed["Booking_Status"] = "Confirmed"
    records.upsert(MODULE, changed)

    report = run(env)
    (result,) = report.modules
    assert result.mode == "incremental"
    assert records.list_calls[-1]["since"] == datetime(2026, 11, 17, 9, 1, tzinfo=UTC) - timedelta(seconds=300)
    assert wh.rows("wedding_bookings")["2"]["booking_status"] == "Confirmed"
    assert records.deleted_calls, "deleted-records API must be polled in incremental mode"
    assert wh.states[MODULE].last_modified_time > datetime(2026, 11, 17, 9, 1, tzinfo=UTC)


def test_new_custom_field_is_added_and_loaded_without_code_change(env):
    clock, metadata, records, wh = env
    run(env)
    # An admin adds "Apostille Deadline" (Date) in Zoho and fills it on one booking.
    metadata.fields[MODULE].append(zf("Apostille_Deadline", "date", "15", custom_field=True))
    clock.advance(60)
    rec = records.store[MODULE]["1"]
    rec["Apostille_Deadline"] = "2027-05-20"
    records.upsert(MODULE, rec)

    report = run(env)
    (result,) = report.modules
    assert result.new_columns == ["wedding_bookings.apostille_deadline"]
    assert ("add", "wedding_bookings", ["apostille_deadline"]) in wh.ddl
    assert wh.rows("wedding_bookings")["1"]["apostille_deadline"] == "2027-05-20"
    assert wh.rows("wedding_bookings")["2"].get("apostille_deadline") is None  # history kept, untouched row stays NULL


def test_backfill_flag_turns_new_field_into_full_resync(env):
    _, metadata, _, _ = env
    run(env)
    metadata.fields[MODULE].append(zf("Apostille_Deadline", "date", "15"))
    report = run(env, settings=SyncSettings(**{**SETTINGS.__dict__, "backfill_on_new_fields": True}))
    assert report.modules[0].mode == "full" and "backfill" in report.modules[0].mode_reason


def test_failed_backfill_is_repeated_by_the_next_run(env):
    clock, metadata, records, wh = env
    backfill = replace(SETTINGS, backfill_on_new_fields=True)
    for booking_record in records.store[MODULE].values():
        booking_record["Tier"] = "gold"  # filled in Zoho long before the column exists in BigQuery
    run(env)
    clock.advance(3600)
    metadata.fields[MODULE].append(zf("Tier", "text", "15"))
    wh.fail_next_apply = RuntimeError("BigQuery transaction aborted")
    with pytest.raises(SyncRunFailed):
        run(env, settings=backfill)

    # The column exists now, so only the recorded request can tell the retry to read everything.
    assert run(env, settings=backfill, since=datetime(2026, 11, 17, tzinfo=UTC)).modules[0].mode == "window"
    (retry,) = run(env, settings=backfill).modules
    assert retry.mode == "full" and "backfill" in retry.mode_reason
    assert {r["tier"] for r in wh.active("wedding_bookings").values()} == {"gold"}
    assert run(env, settings=backfill).modules[0].mode == "incremental"


@pytest.mark.parametrize(
    "overrides",
    [
        {"Booked_Services": "wedding_bookings_services", MODULE: "crm_bookings"},
        {"Booked_Services": "deal_services"},
    ],
)
def test_changed_target_table_gets_every_record(env, overrides):
    clock, _, _, wh = env
    run(env)
    clock.advance(3600)
    moved = replace(SETTINGS, table_name_overrides=overrides)
    wh.fail_next_apply = RuntimeError("BigQuery transaction aborted")  # after the new table was created
    with pytest.raises(SyncRunFailed):
        run(env, settings=moved)
    (result,) = run(env, settings=moved).modules
    assert result.mode == "full" and "target table" in result.mode_reason
    assert set(wh.active(overrides.get(MODULE, "wedding_bookings"))) == {"1", "2"}
    assert set(wh.active(overrides["Booked_Services"])) == {"s1", "s2", "s3"}
    assert run(env, settings=moved).modules[0].mode == "incremental"


def test_target_moved_back_to_an_existing_table_is_refreshed(env):
    clock, _, records, wh = env
    run(env)
    moved = replace(SETTINGS, table_name_overrides={"Booked_Services": "deal_services"})
    clock.advance(3600)
    run(env, settings=moved)
    records.upsert(MODULE, booking("2", "WB-SYN-0002", [{"id": "s4", "Service_Name": "Music", "Unit_Price": 400}]))
    run(env, settings=moved)
    clock.advance(3600)
    run(env, settings=moved)

    clock.advance(3600)
    assert run(env).modules[0].mode == "full"  # no table is created this time, but its rows are old
    assert set(wh.active("wedding_bookings_services")) == {"s1", "s2", "s4"}


def test_dropped_target_table_is_loaded_again(env):
    clock, _, _, wh = env
    run(env)
    clock.advance(3600)
    del wh.tables["wedding_bookings_services"]
    assert run(env).modules[0].mode == "full"
    assert set(wh.active("wedding_bookings_services")) == {"s1", "s2", "s3"}


def test_state_written_by_an_older_version_does_not_force_a_full_run(env):
    _, _, _, wh = env
    run(env)
    wh.states[MODULE] = replace(wh.states[MODULE], child_tables=None)
    assert run(env).modules[0].mode == "incremental"


def two_modules(env, sub_a="Items", sub_b="Items"):
    clock, _, _, wh = env
    fields = [zf("Name", "text", "1"), zf("Modified_Time", "datetime", "2")]
    metadata = FakeMetadata(
        [ZohoModule("Orders"), ZohoModule("Quotes")],
        {
            "Orders": [*fields, zf(sub_a, "subform", "3")],
            "Quotes": [*fields, zf(sub_b, "subform", "4")],
            sub_a: [zf("Service", "text", "10")],
            sub_b: [zf("Service", "text", "10")],
        },
    )
    records = FakeRecords(clock, subform_fields=[sub_a, sub_b])
    records.upsert("Orders", {"id": "o1", "Name": "o", sub_a: [{"id": "os1", "Service": "x"}]})
    records.upsert("Quotes", {"id": "q1", "Name": "q", sub_b: [{"id": "qs1", "Service": "y"}]})
    return clock, metadata, records, wh


def test_two_subforms_cannot_share_a_table(env):
    env = two_modules(env)
    shared = SyncSettings(modules=("Orders", "Quotes"), table_name_overrides={"Items": "line_items"})
    with pytest.raises(SyncRunFailed) as exc:
        run(env, settings=shared)
    orders, quotes = exc.value.report.modules
    assert orders.status == "success" and "Orders.Items and Quotes.Items" in quotes.error
    assert set(env[3].active("line_items")) == {"os1"} and "quotes" not in env[3].tables

    # Alone in its run it would find no rival, and --full would soft-delete the rows of Orders.
    with pytest.raises(SyncRunFailed, match="line_items holds the rows of Orders"):
        run(env, settings=shared, modules=["Quotes"], full=True)
    assert set(env[3].active("line_items")) == {"os1"}

    separate = replace(shared, table_name_overrides={"Items": "line_items", "Quotes.Items": "quote_items"})
    run(env, settings=separate)
    assert set(env[3].active("line_items")) == {"os1"} and set(env[3].active("quote_items")) == {"qs1"}


def test_module_that_cannot_fit_the_budget_leaves_it_to_the_others(env):
    clock, metadata, records, wh = two_modules(env)
    for n in range(50):
        records.upsert("Orders", {"id": f"big{n}", "Name": "o", "Items": []})
    records.max_calls = 30
    with pytest.raises(SyncRunFailed) as exc:
        run((clock, metadata, records, wh), settings=SyncSettings(modules=("Orders", "Quotes")))
    orders, quotes = exc.value.report.modules
    assert "ApiBudgetExceeded" in orders.error and "51 listed records" in orders.error
    assert quotes.status == "success" and set(wh.active("quotes")) == {"q1"}
    assert records.detail_calls == 1  # nothing was spent on records that could not all be read


def subform_env(env, bookings, rows_each):
    clock, metadata, _, wh = env
    records = FakeRecords(clock, subform_fields=["Booked_Services"])
    for b in range(bookings):
        rows = [{"id": f"s{b}-{n}", "Service_Name": "x", "Unit_Price": 1} for n in range(rows_each)]
        records.upsert(MODULE, booking(f"{b}", f"WB-SYN-{b}", rows))
    return clock, metadata, records, wh


@pytest.mark.parametrize("full", [True, False])
def test_responses_without_the_subform_cannot_empty_the_child_table(env, full, caplog):
    env = subform_env(env, bookings=10, rows_each=5)
    _, _, records, wh = env
    run(env)
    for record in records.store[MODULE].values():
        del record["Booked_Services"]
        records.upsert(MODULE, record)
    with caplog.at_level(logging.WARNING), pytest.raises(SyncRunFailed) as exc:
        run(env, full=full)
    assert "SafetyCheckError" in exc.value.report.modules[0].error
    assert "subform_missing_in_response" in caplog.messages
    assert wh.count_active("wedding_bookings_services") == 50


@pytest.mark.parametrize("full", [True, False])
def test_small_child_table_can_lose_most_of_its_rows(env, full):
    env = subform_env(env, bookings=2, rows_each=9)
    _, _, records, wh = env
    run(env)
    records.upsert(MODULE, {**records.store[MODULE]["0"], "Booked_Services": []})
    records.upsert(MODULE, {**records.store[MODULE]["1"], "Booked_Services": []})
    run(env, full=full)
    assert wh.count_active("wedding_bookings_services") == 0


def test_removed_subform_row_is_soft_deleted(env):
    clock, _, records, wh = env
    run(env)
    clock.advance(60)
    rec = records.store[MODULE]["1"]
    rec["Booked_Services"] = [r for r in rec["Booked_Services"] if r["id"] != "s2"]
    records.upsert(MODULE, rec)

    report = run(env)
    services = wh.rows("wedding_bookings_services")
    assert services["s2"]["_is_deleted"] is True and services["s1"]["_is_deleted"] is False
    assert services["s3"]["_is_deleted"] is False  # other parents are not touched
    check = next(r for r in report.modules[0].reconciliation if r["check_name"] == "child_rows_for_synced_parents")
    # The 300 s overlap window re-reads booking 2 as well: both parents are reconciled.
    assert check["status"] == "OK" and check["expected"] == 2


def test_deleted_parent_cascades_to_children(env):
    clock, _, records, wh = env
    run(env)
    clock.advance(60)
    records.delete(MODULE, "2")

    report = run(env)
    assert report.modules[0].deleted_records == 1
    assert wh.rows("wedding_bookings")["2"]["_is_deleted"] is True
    assert wh.rows("wedding_bookings_services")["s3"]["_is_deleted"] is True
    assert wh.count_active("wedding_bookings") == 1


def test_full_resync_reconciles_missing_rows(env):
    _, _, records, wh = env
    run(env)
    records.store[MODULE].pop("2")  # vanished without a deleted-records entry (e.g. older than retention)
    report = run(env, full=True)
    assert report.modules[0].mode == "full"
    assert wh.rows("wedding_bookings")["2"]["_is_deleted"] is True
    assert wh.rows("wedding_bookings_services")["s3"]["_is_deleted"] is True


def test_full_resync_refuses_mass_delete(env):
    _, _, records, wh = env
    run(env)
    records.store[MODULE].clear()
    with pytest.raises(SyncRunFailed) as exc:
        run(env, full=True)
    assert "SafetyCheckError" in exc.value.report.modules[0].error
    assert wh.count_active("wedding_bookings") == 2


def test_failed_apply_keeps_checkpoint_and_tables(env):
    clock, _, records, wh = env
    run(env)
    checkpoint = wh.states[MODULE].last_modified_time
    clock.advance(60)
    rec = records.store[MODULE]["1"]
    rec["Booking_Status"] = "Completed"
    records.upsert(MODULE, rec)
    wh.fail_next_apply = RuntimeError("BigQuery transaction aborted")

    with pytest.raises(SyncRunFailed) as exc:
        run(env)
    assert exc.value.report.modules[0].status == "failed"
    assert wh.states[MODULE].last_modified_time == checkpoint
    assert wh.rows("wedding_bookings")["1"]["booking_status"] == "Inquiry"
    assert wh.runs[-1]["status"] == "failed"

    # Safe retry: the next run re-reads the same window and converges.
    run(env)
    assert wh.rows("wedding_bookings")["1"]["booking_status"] == "Completed"


def test_replaying_the_same_window_is_idempotent(env):
    _, _, _, wh = env
    run(env)
    snapshot = {k: dict(v) for k, v in wh.rows("wedding_bookings").items()}
    run(env, since=datetime(2026, 11, 17, 8, 0, tzinfo=UTC))
    after = wh.rows("wedding_bookings")
    assert {k: {c: v for c, v in r.items() if not c.startswith("_")} for k, r in after.items()} == {
        k: {c: v for c, v in r.items() if not c.startswith("_")} for k, r in snapshot.items()
    }
    assert wh.count_active("wedding_bookings_services") == 3


def test_window_replay_does_not_move_checkpoint(env):
    _, _, _, wh = env
    run(env)
    checkpoint = wh.states[MODULE].last_modified_time
    report = run(env, since=datetime(2026, 11, 1, tzinfo=UTC), until=datetime(2026, 11, 17, 9, 0, 30, tzinfo=UTC))
    assert report.modules[0].mode == "window"
    assert wh.states[MODULE].last_modified_time == checkpoint


def test_window_replay_does_not_count_as_a_recent_sync(env):
    _, _, _, wh = env
    window = dict(since=datetime(2026, 11, 1, tzinfo=UTC), until=datetime(2026, 11, 17, 9, 0, 30, tzinfo=UTC))
    run(env, **window)
    assert wh.states[MODULE].updated_at is None  # nothing up to now has been loaded yet
    run(env)
    last_sync = wh.states[MODULE].updated_at
    run(env, **window)
    assert last_sync is not None and wh.states[MODULE].updated_at == last_sync


def test_dry_run_writes_nothing(env):
    _, _, _, wh = env
    report = run(env, dry_run=True)
    assert report.modules[0].status == "dry_run"
    assert wh.tables == {} and wh.states == {} and wh.runs == [] and wh.writes == 0

    run(env)
    writes, moved = wh.writes, replace(SETTINGS, table_name_overrides={"Booked_Services": "deal_services"})
    assert run(env, settings=moved, dry_run=True).modules[0].mode == "full"
    assert wh.writes == writes and wh.states[MODULE].full_sync_pending is None
