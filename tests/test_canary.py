"""V1-GAR-04: a failed canary is bisected to its commit."""
import json
import subprocess
from pathlib import Path

import pytest

from qqgarden import canary, cli
from qqgarden.bisect import Probe
from qqgarden.errors import GardenerError

ROOT = Path(__file__).resolve().parent.parent


def plant(tmp_path, n=12, brk=7):
    out = subprocess.run([str(ROOT / "tools" / "plant-break.sh"), str(tmp_path / "repo"), str(n), str(brk)],
                         check=True, capture_output=True, text=True).stdout
    return dict(line.split("=", 1) for line in out.split())


def held(good, bad, stage="verify", later=(), outcome="held"):
    """A release-state canary run record as release writes it (shape of xo-space 2026-11-17)."""
    return {"schema": "qq-canary-run/1", "repo": "xo-space", "date": "2026-12-26", "commit": bad,
            "previous": good, "outcome": outcome, "reason": f"held at {stage}: tests failed",
            "run_url": "https://example.invalid/release/runs/1", "later": list(later),
            "stages": [{"name": "build", "ok": True, "ran": True, "detail": "sha256:0"},
                       {"name": stage, "ok": False, "ran": True, "detail": "tests failed"}]}


def test_planted_canary_failure_is_bisected_to_its_commit(config_root, tmp_path, capsys):
    """V1-GAR-04 done-when, offline: a canary held at verify on the day's newest commit names the
    planted culprit, verified (a failing re-probe and a passing parent)."""
    p = plant(tmp_path)
    rec = tmp_path / "run.json"
    rec.write_text(json.dumps(held(p["good"], p["bad"])))
    out = tmp_path / "bisect.json"
    rc = cli.main(["canary-bisect", "--config", str(config_root), "--run-record", str(rec),
                   "--repo-dir", str(tmp_path / "repo"), "--run", "./check.sh", "--json", "--out", str(out)])
    assert rc == 0
    r = json.loads(out.read_text())
    assert r["culprit"] == p["culprit"] and r["verified"] and r["stage"] == "verify"
    assert r["schema"] == "qq-canary-bisect/1" and r["suspects"] == 11
    assert json.loads(capsys.readouterr().out) == r


def test_a_later_failed_run_of_the_day_is_the_one_bisected(tmp_path):
    p = plant(tmp_path)
    first = {**held(p["good"], p["good"]), "outcome": "noop", "stages": []}
    rec = {**first, "later": [held(p["good"], p["bad"], stage="fuzz-smoke")]}
    r = canary.bisect_run(rec, tmp_path / "repo", lambda c: Probe.FAIL if c == p["bad"] else Probe.PASS,
                          verify=False)
    assert r.stage == "fuzz-smoke" and r.culprit == p["bad"]


def test_a_rolled_back_canary_is_bisected_at_its_soak_stage(tmp_path):
    """V1-REL-01's automatic rollback: outcome rolled-back, with a failed soak stage."""
    p = plant(tmp_path)
    rec = held(p["good"], p["bad"], stage="soak", outcome="rolled-back")
    rec["soak"] = {"outcome": "failed", "rounds": 3, "operation": "0" * 32}
    r = canary.bisect_run(rec, tmp_path / "repo", lambda c: Probe.FAIL if c == p["bad"] else Probe.PASS,
                          verify=False)
    assert r.stage == "soak" and r.culprit == p["bad"]


@pytest.mark.parametrize("change, why", [
    (dict(outcome="shipped"), "no canary failed a stage"),
    (dict(outcome="error"), "no canary failed a stage"),
    (dict(stages=[{"name": "verify", "ok": False, "ran": False}]), "no canary failed a stage"),
    (dict(schema="qq-canary-run/2"), "gardener needs updating"),
    (dict(previous=""), "no previous shipped canary"),
])
def test_records_that_name_no_commit_are_refused(tmp_path, change, why):
    p = plant(tmp_path)
    with pytest.raises(GardenerError, match=why):
        canary.bisect_run({**held(p["good"], p["bad"]), **change}, tmp_path / "repo",
                          lambda c: Probe.PASS, verify=True)


def test_same_commit_as_the_last_shipped_is_for_a_person(tmp_path):
    p = plant(tmp_path)
    with pytest.raises(GardenerError, match="not in a commit"):
        canary.bisect_run(held(p["bad"], p["bad"]), tmp_path / "repo", lambda c: Probe.PASS, verify=True)


def test_a_flaky_stage_names_no_culprit(config_root, tmp_path):
    p = plant(tmp_path)
    rec = tmp_path / "run.json"
    rec.write_text(json.dumps(held(p["good"], p["bad"])))
    # Every commit passes: the canary's failure does not reproduce, so nothing is named.
    rc = cli.main(["canary-bisect", "--config", str(config_root), "--run-record", str(rec),
                   "--repo-dir", str(tmp_path / "repo"), "--run", "true"])
    assert rc == 1
