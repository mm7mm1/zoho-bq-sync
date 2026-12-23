"""Zoho and BigQuery change while a run is reading: nothing live may be lost or soft-deleted."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import FakeClock, FakeMetadata, FakeRecords, InMemoryWarehouse, zf
from zoho_bq_sync.config import SyncSettings
from zoho_bq_sync.sync.engine import SyncEngine
from zoho_bq_sync.zoho.metadata import ZohoModule

MODULE = "Bookings"
TABLE, CHILD = "bookings", "bookings_items"
FIELDS = {
    MODULE: [zf("Name", "text", "1"), zf("Modified_Time", "datetime", "2"), zf("Items", "subform", "3")],
    "Items": [zf("Service", "text", "10")],
}


class Org:
    """Ten bookings with one subform row each, listed three per page."""

    def __init__(self, fields=FIELDS):
        self.clock = FakeClock(datetime(2026, 11, 17, 2, 0, tzinfo=UTC))
        self.metadata = FakeMetadata([ZohoModule(MODULE, generated_type="custom")], fields)
        self.records = FakeRecords(self.clock, subform_fields=["Items"], per_page=3)
        self.wh = InMemoryWarehouse()
        self.overrides = {}
        self.save_all("v1")

    def save(self, rid, name):
        self.records.upsert(MODULE, {"id": rid, "Name": name, "Items": [{"id": f"i{rid}", "Service": name}]})

    def save_all(self, name):
        for n in range(10):
            self.clock.advance(60)
            self.save(f"{n:02d}", name)

    def engine(self):
        return SyncEngine(
            metadata=self.metadata,
            records=self.records,
            warehouse=self.wh,
            # No overlap: it would re-read a skipped record and hide that it was skipped.
            settings=SyncSettings(modules=(MODULE,), overlap_seconds=0, table_name_overrides=self.overrides),
            clock=self.clock,
        )

    def run(self, **kw):
        self.clock.advance(3600)
        (result,) = self.engine().run(**kw).modules
        self.records.after_page = None
        return result

    def after_page(self, *actions):
        """actions: (page number, callable); each runs once, right after that page was served."""
        todo = dict(actions)

        def hook(page):
            self.clock.advance(1)
            if page in todo:
                todo.pop(page)()
                self.clock.advance(1)

        self.records.after_page = hook

    def assert_replicated(self):
        live = {rid: r["Name"] for rid, r in self.records.store[MODULE].items()}
        assert {rid: r["name"] for rid, r in self.wh.active(TABLE).items()} == live
        assert {r["parent_id"]: r["service"] for r in self.wh.active(CHILD).values()} == live


def test_undisturbed_listing_rereads_every_page_that_had_a_next_one():
    org = Org()
    result = org.run()
    assert not result.drift_detected and org.records.reread_pages == [1, 2, 3]
    org.assert_replicated()


def test_single_page_listing_is_not_read_twice():
    org = Org()
    org.records.per_page = 200
    assert not org.run().drift_detected and org.records.reread_pages == []


@pytest.mark.parametrize("page", [1, 2, 3])
def test_deletion_between_pages_loses_no_change(page):
    org = Org()
    org.run()
    org.save_all("v2")
    org.after_page((page, lambda: org.records.delete(MODULE, "00")))
    result = org.run()
    assert result.mode == "incremental" and result.drift_detected
    org.run()
    org.assert_replicated()


@pytest.mark.parametrize("page", [1, 2, 3])
def test_deletion_between_pages_of_a_full_run_soft_deletes_only_that_record(page):
    org = Org()
    org.run()
    org.after_page((page, lambda: org.records.delete(MODULE, "00")))
    result = org.run(full=True)
    assert result.drift_detected
    assert set(org.wh.active(TABLE)) >= set(org.records.store[MODULE])
    org.run()
    org.assert_replicated()


def test_deletion_that_empties_the_last_page_is_noticed():
    org = Org()
    org.run()
    # Ten records, three per page: the tenth slides onto page 3 and page 4 comes back empty.
    org.after_page((3, lambda: org.records.delete(MODULE, "07")))
    assert org.run(full=True).drift_detected
    org.run()
    org.assert_replicated()


def test_record_saved_twice_while_paging_loses_no_change():
    org = Org()
    org.run()
    org.save_all("v2")
    # Only the second save is visible in the listing; the pages between the two are already shifted.
    org.after_page((1, lambda: org.save("00", "v3")), (3, lambda: org.save("00", "v4")))
    assert org.run().drift_detected
    org.run()
    org.assert_replicated()


def test_module_without_modified_time_does_not_delete_after_a_shift():
    org = Org({**FIELDS, MODULE: [f for f in FIELDS[MODULE] if f.api_name != "Modified_Time"]})
    org.run()
    org.after_page((1, lambda: org.records.delete(MODULE, "00")))
    assert org.run().drift_detected
    assert set(org.wh.active(TABLE)) >= set(org.records.store[MODULE])
    org.run()
    org.assert_replicated()


def test_full_run_with_drift_leaves_earlier_deletions_to_the_next_run():
    org = Org()
    org.run()
    org.clock.advance(3600)
    org.records.delete(MODULE, "05")
    org.clock.advance(8 * 3600)
    org.after_page((1, lambda: org.save("00", "v2")))
    assert org.run(full=True).drift_detected
    assert org.run().deleted_records == 1
    org.assert_replicated()


def test_first_load_with_drift_still_reads_deletions_from_its_checkpoint():
    org = Org()
    org.after_page((2, lambda: org.records.delete(MODULE, "00")))
    assert org.run().drift_detected
    org.run()
    org.assert_replicated()


@pytest.mark.parametrize("incremental_started_first", [False, True])
def test_full_run_keeps_a_record_that_a_concurrent_run_inserted(incremental_started_first):
    org = Org()
    org.run()
    org.clock.advance(3600)
    earlier = org.engine() if incremental_started_first else None
    org.clock.advance(60)

    def new_booking_reaches_bigquery_first():
        org.records.after_page = None
        org.save("99", "new")
        org.clock.advance(5)
        (earlier or org.engine()).run()

    # After the last page: the full listing is complete and undisturbed, but older than the new booking.
    org.after_page((4, new_booking_reaches_bigquery_first))
    (full,) = org.engine().run(full=True).modules
    assert full.status == "success" and not full.drift_detected
    org.assert_replicated()


def test_deletion_seen_only_by_the_full_listing_of_a_concurrent_row_is_applied_later():
    org = Org()
    org.run()
    org.clock.advance(3600)
    full = org.engine()
    org.clock.advance(1200)  # e.g. a long module before this one
    org.save("99", "new")
    org.engine().run()
    org.clock.advance(60)
    org.records.delete(MODULE, "99")
    org.clock.advance(1200)
    full.run(full=True)
    org.clock.advance(3600)
    org.engine().run()
    org.assert_replicated()


def test_checkpoint_moves_over_the_pages_before_the_shift():
    org = Org()
    org.run()
    before = org.wh.states[MODULE].last_modified_time
    org.save_all("v2")
    org.after_page((3, lambda: org.records.delete(MODULE, "06")))  # leaves page 3, pages 1 and 2 stay as read
    result = org.run()
    assert result.drift_detected
    v2_times = sorted(r["Modified_Time"] for r in org.records.store[MODULE].values())
    # Nine v2 records are left; page 3 was read as 06, 07, 08, and 08 is now the eighth of them.
    assert result.checkpoint_after == datetime.fromisoformat(v2_times[7])
    assert result.checkpoint_after > before + timedelta(minutes=1)


def test_full_run_keeps_a_full_read_requested_while_it_ran():
    org = Org()
    org.run()
    org.after_page((1, lambda: org.wh.mark_full_sync_pending(MODULE, "requested meanwhile")))
    assert org.run(full=True).mode == "full"
    assert org.wh.states[MODULE].full_sync_pending == "requested meanwhile"
    assert org.run().mode == "full"
    assert org.wh.states[MODULE].full_sync_pending is None


def test_module_moved_back_to_an_older_table_is_read_in_full():
    org = Org({**FIELDS, MODULE: [f for f in FIELDS[MODULE] if f.api_name != "Items"]})
    org.run()
    org.overrides = {MODULE: "bookings_b"}
    org.run()
    org.save_all("v2")
    org.run()  # these edits reach only bookings_b
    org.overrides = {}
    result = org.run()
    assert (result.mode, result.mode_reason) == ("full", "target table changed from bookings_b to bookings")
    assert {r["name"] for r in org.wh.active(TABLE).values()} == {"v2"}
