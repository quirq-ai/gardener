"""V1-GAR-03: postmortem drafts from failure records; triggers from postmortem.toml (V1-CFG-04)."""
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from qqresults import failures

from qqgarden import cli, config, postmortem
from qqgarden.errors import GardenerError

# What V1-CFG-04 adds to infra-config's postmortem.toml: the failure-record kinds of each trigger.
RECORDS = {"canary-deploy-failed": ["canary-held", "canary-rollback"], "auto-revert": ["auto-revert"],
           "fuzz-security-crash": ["fuzz"]}
GOOD, BAD = "a" * 40, "b" * 40


def with_records(cfg):
    for t in cfg["postmortem"]["trigger"]:
        if t["event"] in RECORDS:
            t.setdefault("records", RECORDS[t["event"]])
    return cfg


@pytest.fixture
def cfg_v1(cfg):
    return with_records(cfg)


@pytest.fixture
def root_v1(config_root, tmp_path):
    """A copy of the pinned infra-config with V1-CFG-04's `records` lines, unless it has them."""
    dest = tmp_path / "infra-config"
    shutil.copytree(config_root, dest, ignore=shutil.ignore_patterns(".git"))
    p = dest / "config" / "postmortem.toml"
    text = p.read_text()
    if "records =" not in text:
        for event, kinds in RECORDS.items():
            text = text.replace(f'event = "{event}"', f'event = "{event}"\nrecords = {json.dumps(kinds)}', 1)
        p.write_text(text)
        sp = dest / "schema" / "postmortem.schema.json"
        schema = json.loads(sp.read_text())
        schema["properties"]["trigger"]["items"]["properties"]["records"] = {
            "type": "array", "uniqueItems": True, "items": {"type": "string"}}
        sp.write_text(json.dumps(schema))
    return dest


def rollback_record(parent, opened_at=None, **kw):
    f = failures.new("canary-rollback", "quirq-ai/xo-space", f"sha256:{'c' * 64}", channel="canary",
                     last_good=GOOD, first_bad=BAD, stage="soak", signal="error-rate",
                     run_id="51816005592", operation="e373a744f07e23cd6ad5af5f413d9e1a",
                     summary="canary rolled back after the soak", **kw)
    if opened_at:
        import dataclasses
        f = dataclasses.replace(f, opened_at=opened_at)
    state, _ = failures.open_record(f, parent)
    return state


def canary_run():
    return {"schema": "qq-canary-run/1", "repo": "xo-space", "date": "2026-12-26", "commit": BAD,
            "previous": GOOD, "outcome": "rolled-back", "started_at": "2026-12-26T08:00:00Z",
            "finished_at": "2026-12-26T09:10:00Z",
            "run_url": "https://github.com/quirq-ai/release/actions/runs/51816005592",
            "stages": [{"name": "build", "ok": True, "ran": True},
                       {"name": "soak", "ok": False, "ran": True, "detail": "error-rate over its bar"}]}


def bisected(culprit):
    return {"schema": "qq-canary-bisect/1", "culprit": culprit, "verified": True, "stage": "soak",
            "good": GOOD, "bad": BAD, "suspects": 4,
            "probes": [[culprit, "fail"], [GOOD, "pass"], [culprit, "fail"], [GOOD, "pass"]]}


def test_trigger_comes_from_postmortem_toml(cfg_v1, cfg):
    assert postmortem.trigger_for(cfg_v1, "canary-rollback") == postmortem.Trigger("canary-deploy-failed", "required")
    assert postmortem.trigger_for(cfg_v1, "auto-revert").mode == "stub"
    for t in cfg["postmortem"]["trigger"]:
        t.pop("records", None)
    with pytest.raises(GardenerError, match="does not guess"):
        postmortem.trigger_for(cfg, "canary-rollback")


def test_a_rollback_draft_cites_evidence_for_every_claim(cfg_v1, config_root, tmp_path):
    """V1-GAR-03: every claim in the draft carries the record, run, operation or commit behind it."""
    state = rollback_record(tmp_path / "failures")
    culprit = "d" * 40
    body = postmortem.draft(cfg_v1, config_root, state, "https://example.invalid/issues/7", canary_run(),
                            bisected(culprit), commit_url=lambda s: f"https://github.com/quirq-ai/xo-space/commit/{s}")
    assert body.startswith(f"<!-- qq-postmortem: {state.record.id} -->")
    assert "**Trigger:** canary-deploy-failed" in body and "**Status:** draft" in body
    summary = body.split("## Summary", 1)[1].split("##", 1)[0].strip()
    for sentence in [s for s in re.split(r"(?<=\.)\s+", summary) if s]:
        assert re.search(r"record `|actions/runs/|operation `|/commit/", sentence), sentence
    assert "Inferred from a verified canary bisection" in body and f"/commit/{culprit}" in body
    assert "| 2026-12-26T09:10:00Z | mitigated (rolled-back) | operation `e373a744f07e23cd6ad5af5f413d9e1a` |" in body
    assert "- [x] Culprit:" in body and "- [ ] Fix: _not linked yet_" in body
    # Every placeholder the drafter can fill is filled; only the owner's tables remain.
    assert not re.search(r"<(Two or three|What was held|The mechanism|commit link|run link)", body)


def test_without_a_verified_bisection_the_root_cause_is_left_open(cfg_v1, config_root, tmp_path):
    state = rollback_record(tmp_path / "failures")
    b = {**bisected("d" * 40), "verified": False}
    body = postmortem.draft(cfg_v1, config_root, state, canary_run=canary_run(), bisected=b)
    assert "Not known yet" in body and "Inferred" not in body


def test_untrusted_text_stays_inline_code(cfg_v1, config_root, tmp_path):
    state = rollback_record(tmp_path / "failures")
    run = canary_run()
    run["stages"][1]["detail"] = "boom @someone [x](https://evil.invalid) `rm`"
    body = postmortem.draft(cfg_v1, config_root, state, canary_run=run)
    assert "`boom @someone [x](https://evil.invalid) 'rm'`" in body


def test_a_security_looking_record_gets_no_public_draft(cfg_v1, config_root, tmp_path):
    state = rollback_record(tmp_path / "failures", security=True)
    with pytest.raises(GardenerError, match="security"):
        postmortem.draft(cfg_v1, config_root, state)


def test_every_canary_rollback_has_a_draft_within_24_hours(root_v1, tmp_path, capsys):
    """V1-GAR-03 done-when, offline: a rollback record with no postmortem is due, then overdue after
    draft_within_hours; drafting it with --open files it and links it, and nothing is due."""
    records = tmp_path / "failures"
    opened = "2026-12-26T09:10:00Z"
    state = rollback_record(records, opened_at=opened)
    due = ["postmortem", "due", "--config", str(root_v1), "--records", str(records)]
    assert cli.main([*due, "--now", "2026-12-26T20:00:00Z"]) == 0
    assert "due (canary-rollback, canary-deploy-failed" in capsys.readouterr().out
    assert cli.main([*due, "--now", "2026-12-27T10:00:00Z"]) == 1
    assert "OVERDUE" in capsys.readouterr().out
    run, bis = tmp_path / "run.json", tmp_path / "bisect.json"
    run.write_text(json.dumps(canary_run()))
    bis.write_text(json.dumps(bisected("d" * 40)))
    assert cli.main(["postmortem", "draft", "--config", str(root_v1), "--record", str(state.path),
                     "--canary-run", str(run), "--bisect", str(bis), "--open",
                     "--tracker-dir", str(tmp_path / "issues")]) == 0
    url = capsys.readouterr().out.strip()
    assert failures.read(state.path).links["postmortem"] == url
    assert cli.main([*due, "--now", "2026-12-27T10:00:00Z"]) == 0
    assert "no postmortem is due" in capsys.readouterr().out
    # A second --open files nothing new.
    assert cli.main(["postmortem", "draft", "--config", str(root_v1), "--record", str(state.path),
                     "--open", "--tracker-dir", str(tmp_path / "issues")]) == 0
    assert "already has a postmortem" in capsys.readouterr().out


def test_a_record_kind_no_trigger_names_is_reported(root_v1, tmp_path, capsys):
    f = failures.new("red-run", "quirq-ai/xo-space", "123", run_id="123")
    failures.open_record(f, tmp_path / "failures")
    assert cli.main(["postmortem", "due", "--config", str(root_v1), "--records", str(tmp_path / "failures"),
                     "--now", "2026-12-27T10:00:00Z"]) == 1
    assert "no trigger names this kind" in capsys.readouterr().out


def test_track_and_stub_triggers_are_not_due(cfg_v1, tmp_path):
    f = failures.new("auto-revert", "quirq-ai/xo-space", "e" * 40)
    failures.open_record(f, tmp_path / "failures")
    assert postmortem.due(cfg_v1, tmp_path / "failures", datetime.now(timezone.utc) + timedelta(days=9)) == []
