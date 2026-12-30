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
    return {"schema": "qq-canary-bisect/1", "repo": "xo-space", "culprit": culprit, "verified": True, "stage": "soak",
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


def test_a_record_kind_no_trigger_names_is_reported(cfg_v1, tmp_path):
    """infra-config's validate (from #44) refuses a config that leaves a kind out; the gardener
    still lists such a record rather than drop it."""
    for t in cfg_v1["postmortem"]["trigger"]:
        if "red-run" in t.get("records", []):
            t["records"].remove("red-run")
    f = failures.new("red-run", "quirq-ai/xo-space", "123", run_id="123")
    failures.open_record(f, tmp_path / "failures")
    [d] = postmortem.due(cfg_v1, tmp_path / "failures", datetime(2026, 12, 27, 10, tzinfo=timezone.utc))
    assert d.event == "" and postmortem.needs_person(d)


def test_track_and_stub_triggers_are_not_due(cfg_v1, tmp_path):
    f = failures.new("auto-revert", "quirq-ai/xo-space", "e" * 40)
    failures.open_record(f, tmp_path / "failures")
    assert postmortem.due(cfg_v1, tmp_path / "failures", datetime.now(timezone.utc) + timedelta(days=9)) == []


@pytest.mark.parametrize("change,why", [
    (lambda run, b: run.update(repo="innernet"), "canary run is for 'innernet'"),
    (lambda run, b: run.update(commit="e" * 40), "no failed run on bbbbbbbbbbbb"),
    (lambda run, b: b.update(bad="e" * 40), "bad differ"),
    (lambda run, b: b.update(good="e" * 40), "good differ"),
    (lambda run, b: b.update(stage="verify"), "stage differ"),
    (lambda run, b: b.update(repo="innernet"), "repo differ"),
    (lambda run, b: b.update(schema="qq-canary-bisect/2"), "schema differ"),
    (lambda run, b: b.update(culprit="HEAD~1"), "not commits and answers"),
    (lambda run, b: b.update(probes=[["d" * 40, "fail <img>"]]), "not commits and answers"),
])
def test_evidence_about_something_else_is_refused(cfg_v1, config_root, tmp_path, change, why):
    """The draft cites only this record's run and a bisection of that run's range and stage."""
    state = rollback_record(tmp_path / "failures")
    run, b = canary_run(), bisected("d" * 40)
    change(run, b)
    with pytest.raises(GardenerError, match=re.escape(why)):
        postmortem.draft(cfg_v1, config_root, state, canary_run=run, bisected=b)


def test_a_bisection_needs_its_canary_run(cfg_v1, config_root, tmp_path):
    state = rollback_record(tmp_path / "failures")
    with pytest.raises(GardenerError, match="needs the canary run"):
        postmortem.draft(cfg_v1, config_root, state, bisected=bisected("d" * 40))


def test_a_rollback_moved_under_earlier_by_a_later_hold_is_found(cfg_v1, config_root, tmp_path):
    """release puts a same-day hold on top and moves the rollback to `earlier`."""
    state = rollback_record(tmp_path / "failures")
    rollback = canary_run()
    hold = {**canary_run(), "commit": "f" * 40, "previous": BAD, "outcome": "held",
            "started_at": "2026-12-26T13:00:00Z",
            "stages": [{"name": "verify", "ok": False, "ran": True, "detail": "tests failed"}]}
    day = {**hold, "earlier": [{k: v for k, v in rollback.items()}]}
    body = postmortem.draft(cfg_v1, config_root, state, canary_run=day, bisected=bisected("d" * 40))
    assert "`soak`" in body and "tests failed" not in body and "Inferred from a verified" in body
    from qqgarden import canary
    assert canary.failed_run(day)["outcome"] == "held"
    assert canary.failed_run(day, commit=BAD)["outcome"] == "rolled-back"


def test_canary_run_fields_never_reach_the_draft_raw(cfg_v1, config_root, tmp_path):
    state = rollback_record(tmp_path / "failures")
    run = canary_run()
    run.update(run_url="https://evil.invalid/x @octocat", started_at="![x](https://evil.invalid/p.png)",
               finished_at="@octocat", stages=[{"name": "soak <b>", "ok": False, "ran": True, "detail": "d"}])
    body = postmortem.draft(cfg_v1, config_root, state, canary_run=run)
    for raw in ("@octocat", "![x]", "<b>"):
        assert all(raw not in part for part in body.split("`")[0::2]), raw   # only inside code spans
    assert "`withheld`" in body                     # an unknown stage name is not a public label


def test_stage_detail_that_reads_as_security_is_withheld(cfg_v1, config_root, tmp_path):
    state = rollback_record(tmp_path / "failures")
    run = canary_run()
    run["stages"][1]["detail"] = "auth bypass: token leaked CVE-2026-1234"
    body = postmortem.draft(cfg_v1, config_root, state, canary_run=run)
    assert "bypass" not in body and "CVE" not in body and "detail withheld" in body


def test_a_fuzz_record_is_private_never_overdue(root_v1, tmp_path, capsys):
    f = failures.new("fuzz", "quirq-ai/xo-space", "crash-1", stage="fuzz-smoke")
    failures.open_record(f, tmp_path / "failures")
    assert cli.main(["postmortem", "due", "--config", str(root_v1), "--records", str(tmp_path / "failures"),
                     "--now", "2027-01-27T10:00:00Z"]) == 0
    assert "private: security-looking" in capsys.readouterr().out


def test_an_unreadable_record_is_listed_and_the_rest_still_are(root_v1, tmp_path, capsys):
    records = tmp_path / "failures"
    rollback_record(records, opened_at="2026-12-26T09:10:00Z")
    bad = records / "qq-failure-broken"
    bad.mkdir()
    (bad / failures.RECORD).write_text("{not json")
    assert cli.main(["postmortem", "due", "--config", str(root_v1), "--records", str(records),
                     "--now", "2026-12-27T10:00:00Z"]) == 1
    out = capsys.readouterr().out
    assert "qq-failure-broken: UNREADABLE" in out and "OVERDUE (canary-rollback" in out
