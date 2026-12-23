"""Deploy scripts against stub gcloud and bq commands (no GCP calls)."""

import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STUB = """#!/bin/bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$*" in
  "config get-value project") echo demo-proj ;;
  *" describe "* | *" show "*) exit "$STUB_LOOKUP" ;;
  *" create "* | *" update "* | *" mk "*) echo PERMISSION_DENIED >&2; exit "$STUB_WRITE" ;;
esac
"""


@pytest.fixture
def run_script(tmp_path):
    for name in ("gcloud", "bq"):
        (tmp_path / name).write_text(STUB)
        (tmp_path / name).chmod(0o755)
    log = tmp_path / "calls.log"

    def run(script, *args, exists, write_exit=0):
        env = {
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "GCP_PROJECT": "demo-proj",
            "STUB_LOG": str(log),
            "STUB_LOOKUP": "0" if exists else "1",
            "STUB_WRITE": str(write_exit),
        }
        log.write_text("")
        result = subprocess.run(["bash", ROOT / "deploy" / script, *args], env=env, capture_output=True, text=True)
        return result, log.read_text().splitlines()

    return run


@pytest.mark.parametrize("script,args", [("monitoring.sh", ()), ("setup_gcp.sh", ("oauth.json",))])
def test_refused_create_stops_the_script(run_script, script, args):
    result, calls = run_script(script, *args, exists=False, write_exit=1)
    assert result.returncode != 0 and "PERMISSION_DENIED" in result.stderr
    assert sum(" create " in call for call in calls) == 1


@pytest.mark.parametrize("exists,verb", [(False, "create"), (True, "update")])
def test_metrics_are_created_or_updated(run_script, exists, verb):
    result, calls = run_script("monitoring.sh", exists=exists)
    assert result.returncode == 0
    writes = [call for call in calls if call.startswith(f"gcloud logging metrics {verb} ")]
    assert len(writes) == 4 and all('resource.labels.job_name="zoho-bq-sync" AND jsonPayload.' in w for w in writes)


def test_setup_creates_only_what_is_missing(run_script):
    result, calls = run_script("setup_gcp.sh", "oauth.json", exists=True)
    assert result.returncode == 0
    assert not [call for call in calls if " create " in call or " mk " in call]
    result, calls = run_script("setup_gcp.sh", "oauth.json", exists=False)
    assert result.returncode == 0
    assert len([call for call in calls if " create " in call or " mk " in call]) == 6
