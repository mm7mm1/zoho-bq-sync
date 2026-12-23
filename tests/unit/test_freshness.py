"""The freshness command on an in-memory warehouse."""

from datetime import UTC, datetime, timedelta

import pytest

from tests.fakes import InMemoryWarehouse
from zoho_bq_sync import cli
from zoho_bq_sync.warehouse.base import SyncState


@pytest.fixture
def check(monkeypatch):
    def run(*states, **env):
        warehouse = InMemoryWarehouse()
        warehouse.states = {s.module: s for s in states}
        monkeypatch.setattr(cli, "build_warehouse", lambda settings: warehouse)
        monkeypatch.setattr(cli, "configure_logging", lambda *args: None)
        monkeypatch.setenv("GCP_PROJECT", "demo-proj")
        for key in ("ZOHO_MODULES", "ZOHO_EXCLUDE_MODULES"):
            monkeypatch.setenv(key, env.get(key, ""))
        return cli.main(["freshness", "--max-age-hours", "26"])

    return run


def state(module, hours):
    return SyncState(module, module.lower(), updated_at=datetime.now(UTC) - timedelta(hours=hours))


def test_fresh_and_stale_modules(check):
    assert check(state("Deals", 2)) == 0
    assert check(state("Deals", 2), state("Contacts", 30)) == 2
    assert check() == 2


def test_configured_module_that_never_synced_is_stale(check, capsys):
    assert check(state("Deals", 2), ZOHO_MODULES="Deals,Contacts") == 2
    assert '"module": "Contacts"' in capsys.readouterr().out
    assert check(state("Deals", 2), ZOHO_MODULES="Deals,Contacts", ZOHO_EXCLUDE_MODULES="Contacts") == 0
    assert check(state("Deals", 2), ZOHO_MODULES="*") == 0


def test_module_known_only_from_a_window_replay_is_stale(check):
    assert check(state("Deals", 2), SyncState("Contacts", "contacts")) == 2
