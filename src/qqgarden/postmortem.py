"""V1-GAR-03: blameless postmortem drafts from failure records, every claim citing its evidence.

A failure record (test-pipelines' `Failure`, read through qqresults) is the event; infra-config's
postmortem.toml (V1-CFG-04) says which trigger it belongs to (`[[trigger]] records`, the record
kinds each event covers) and whether that trigger wants a postmortem:

- `required`: the gardener drafts one from the evidence, within `[policy] draft_within_hours`;
- `stub`: the template with the record's links filled in (V0-GAR-04's revert stubs);
- `track`: no postmortem, the record alone.

The draft fills infra-config's template and only states what a record, run, operation or commit
shows, each line with that link or id beside it. What it cannot know (impact on users, action
items, lessons) is left for the owner who reviews it (`[policy] reviewed_by`), and a root cause is
written only from a verified bisection, marked as inferred from the probes it lists. Free text
from records and canary runs is shown as inline code, and the record is read through qqresults'
public view, so a value that may not be public is withheld. A security-looking record gets no
public draft at all.

`due` lists the records of `required` triggers that have no postmortem link yet, and which of them
are past `draft_within_hours`: the check behind "a draft for every canary rollback within 24 h".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from qqresults import failures

from qqgarden import canary, postsubmit
from qqgarden.errors import GardenerError
from qqgarden.records import template


@dataclass(frozen=True)
class Trigger:
    event: str
    mode: str            # required, stub or track


def trigger_for(cfg: dict, kind: str) -> Trigger:
    """The postmortem.toml trigger whose `records` name this failure kind. The gardener never
    guesses: a kind no trigger names, or a config without `records` (before V1-CFG-04), is an error."""
    found = [t for t in cfg.get("postmortem", {}).get("trigger", []) if kind in t.get("records", [])]
    if not found:
        raise GardenerError(f"infra-config postmortem.toml names no trigger for failure records of kind "
                            f"{kind!r} ([[trigger]] records, V1-CFG-04); the gardener does not guess")
    if len(found) > 1:
        raise GardenerError(f"postmortem.toml names failure kind {kind!r} in more than one trigger: "
                            + ", ".join(t["event"] for t in found))
    return Trigger(found[0]["event"], found[0]["postmortem"])


def code(text: str, limit: int = 200) -> str:
    """Untrusted text as inline code, on one line: it cannot mention, link or format anything."""
    body = " ".join(str(text).replace("`", "'").split())
    if len(body) > limit:
        body = body[:limit - 3] + "..."
    return f"`{body}`" if body else "_none recorded_"


def _row(time: str, event: str, evidence: str) -> str:
    return f"| {time} | {event} | {evidence or '_none recorded_'} |"


HEX = re.compile(r"[0-9a-f]{7,40}")
TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})")
RUN_URL = re.compile(r"https://github\.com/quirq-ai/release/actions/runs/[0-9]{1,20}(?:/attempts/[0-9]{1,4})?")
PROBE_ANSWERS = ("pass", "fail", "unknown")


def _time(v) -> str:
    """A time from a canary run, shown as it is only when it is one."""
    return str(v) if v and TIME.fullmatch(str(v)) else (code(v, 40) if v else "")


def _name(repo: str) -> str:
    return str(repo).rsplit("/", 1)[-1]


def canary_evidence(f: failures.Failure, day: dict | None, bisected: dict | None) -> tuple[dict, dict | None]:
    """The canary run of this record from the day's qq-canary-run/1 record, and the bisection of
    that run, each checked to be about this record: the same repo, the record's first bad commit
    (when it names one), and for the bisection the run's own range and failed stage. Evidence
    about anything else is refused, never cited."""
    if day is None:
        if bisected:
            raise GardenerError("a bisection needs the canary run record it bisected (--canary-run)")
        return {}, None
    if _name(day.get("repo", "")) != _name(f.repo):
        raise GardenerError(f"the canary run is for {_name(day.get('repo', ''))!r}, the record for "
                            f"{_name(f.repo)!r}; not this record's evidence")
    bad = f.first_bad if HEX.fullmatch(f.first_bad or "") else ""
    found = [r for r in canary.failed_runs(day) if not bad or str(r.get("commit", "")).startswith(bad)]
    if not found:
        raise GardenerError(f"the canary run record has no failed run on {bad[:12] or 'any commit'}; "
                            "not this record's evidence")
    if not bad and len(found) > 1:
        raise GardenerError("the canary run record holds more than one failed run and the record "
                            "names no first bad commit; which one is this record's cannot be told")
    run = found[-1]
    if not bisected:
        return run, None
    stage = canary.failed_stage(run) or {}
    want = {"schema": canary.SCHEMA, "repo": _name(run.get("repo", "")), "bad": run.get("commit"),
            "good": run.get("previous"), "stage": stage.get("name")}
    got = {"schema": bisected.get("schema"), "repo": _name(bisected.get("repo", "")),
           "bad": bisected.get("bad"), "good": bisected.get("good"), "stage": bisected.get("stage")}
    if got != want:
        diff = ", ".join(k for k in want if got[k] != want[k])
        raise GardenerError(f"the bisection is not of this canary run ({diff} differ); not this record's evidence")
    probes = bisected.get("probes", [])
    if (bisected.get("culprit") and not canary.SHA.fullmatch(str(bisected["culprit"]))) or not (
            isinstance(probes, list) and all(isinstance(p, list) and len(p) == 2 and canary.SHA.fullmatch(str(p[0]))
                                             and p[1] in PROBE_ANSWERS for p in probes)):
        raise GardenerError("the bisection's culprit or probes are not commits and answers; refused")
    return run, bisected


def draft(cfg: dict, config_root: Path, state: failures.State, record_url: str = "",
          canary_run: dict | None = None, bisected: dict | None = None,
          commit_url=lambda sha: f"`{sha[:12]}`") -> str:
    """The draft's Markdown. `canary_run` is the day's qq-canary-run/1 record, `bisected` a
    qq-canary-bisect/1 result for it; `commit_url(sha)` renders a commit as a link."""
    if state.security:
        raise GardenerError(f"{state.record.id} looks security-related: no public postmortem draft "
                            "(test-pipelines' rule); a person handles it privately")
    trig = trigger_for(cfg, state.record.kind)
    f = failures.public_view(state.current, state.public_summary)
    run, bisected = canary_evidence(f, canary_run, bisected)
    stage = canary.failed_stage(run) or {} if run else {}
    run_url = str(run.get("run_url", ""))
    cite = {"record": f"record `{f.id}`" + (f" {record_url}" if record_url else ""),
            "run": (run_url if RUN_URL.fullmatch(run_url) else code(run_url, 120) if run_url else "")
            or (f"run `{f.run_id}`" if f.run_id else ""),
            "operation": f"operation `{f.operation}`" if f.operation else "",
            "bad": commit_url(f.first_bad) if re.fullmatch(r"[0-9a-f]{7,40}", f.first_bad or "") else "",
            "good": commit_url(f.last_good) if re.fullmatch(r"[0-9a-f]{7,40}", f.last_good or "") else ""}
    what = {"canary-held": "the canary was held", "canary-rollback": "the canary was rolled back",
            "auto-revert": "the gardener reverted a commit", "red-run": "a post-submit run went red",
            "fuzz": "a fuzz target crashed"}.get(f.kind, f"a {f.kind} failure was recorded")
    lines = [f"In {code(f.repo, 60)}, {what} ({cite['record']})."]
    if f.stage or stage:
        name = failures.public_value(str(stage.get("name", "")), f.repo, "stage") if stage else f.stage
        detail = str(stage.get("detail") or "")
        if detail and failures.free_text_reads_as_security(detail, f.repo):
            shown = "_detail withheld: it reads as security-related (test-pipelines' rule)_"
        else:
            shown = code(detail or f.signal)
        lines.append(f"It failed at stage {code(name, 60)}: {shown} ({cite['run'] or cite['record']}).")
    if f.channel:
        lines.append(f"Channel: {code(f.channel, 40)} ({cite['record']}).")
    if f.last_good or f.first_bad:
        lines.append(f"Range: {cite['good'] or '_unknown_'} (last good) to {cite['bad'] or '_unknown_'} "
                     f"(first bad) ({cite['record']}).")
    if f.operation:
        lines.append(f"Mitigated by {cite['operation']} ({cite['record']}).")
    summary = " ".join(lines)

    culprit = f.culprit
    if bisected and bisected.get("culprit") and bisected.get("verified"):
        probes = ", ".join(f"`{c[:12]}` {a}" for c, a in bisected.get("probes", []))
        suspects = bisected.get("suspects")
        root = (f"Inferred from a verified canary bisection ({suspects if isinstance(suspects, int) else '?'} commits in "
                f"`{str(bisected.get('good', ''))[:12]}`..`{str(bisected.get('bad', ''))[:12]}`, probes: "
                f"{probes}): {commit_url(bisected['culprit'])} is the first commit that fails stage "
                f"{code(failures.public_value(str(bisected.get('stage', '')), f.repo, 'stage'), 60)}. "
                "The mechanism inside it is for the owner to "
                "confirm.")
        culprit = culprit or bisected["culprit"]
    elif culprit:
        root = (f"The record names {commit_url(culprit) if re.fullmatch(r'[0-9a-f]{7,40}', culprit) else code(culprit)} "
                f"as the culprit ({cite['record']}). The mechanism inside it is for the owner to confirm.")
    else:
        root = ("Not known yet: no culprit is linked and no verified bisection was given "
                "(`qqgarden canary-bisect`). For the owner.")

    started = _time(run.get("started_at")) or f.opened_at
    outcome = run.get("outcome")
    rows = [
        _row("", "first bad commit landed", cite["bad"]),
        _row(started, "first red run", cite["run"]),
        _row(f.opened_at, "detected (record opened)", cite["record"]),
        _row(_time(run.get("finished_at")),
             f"mitigated ({outcome if outcome in canary.FAILED_OUTCOMES else code(outcome, 20) if outcome else 'see record'})",
             cite["operation"]),
        _row("", "resolved", code(f.fix) if f.fix else "_not yet: the fix is linked to the record_"),
    ]
    needs = {"culprit": culprit, "fix": f.fix, "covering-test": f.covering_test}
    tick = "\n".join(f"- [{'x' if v else ' '}] {k.replace('-', ' ').capitalize()}: "
                     + (code(v) if v else "_not linked yet_") for k, v in needs.items())

    tmpl = template(config_root, cfg)
    out = tmpl
    fill = {
        "# Postmortem: <one line naming what failed>":
            f"# Postmortem: {f.kind} in {f.repo[:40]}" + (f" at {f.stage[:40]}" if f.stage else ""),
        "**Trigger:** <postmortem.toml event, e.g. canary-deploy-failed>": f"**Trigger:** {trig.event}",
        "**Repo or area:** <repo or config area>": f"**Repo or area:** {f.repo}",
        "**Status:** draft | in review | final":
            f"**Status:** draft (by the gardener, V1-GAR-03); reviewed by: "
            f"{cfg['postmortem']['policy']['reviewed_by']}",
        "**Failure record:** <link to the tracked record>": f"**Failure record:** `{f.id}`" + (f" {record_url}" if record_url else ""),
        "<Two or three sentences: what broke, who or what noticed, how long it lasted, what users saw.>":
            summary,
        "| | first bad commit landed | <commit link> |": rows[0],
        "| | first red run | <run link> |": rows[1],
        "| | detected | <run, alert or probe link> |": rows[2],
        "| | mitigated (revert, rollback or hold) | <PR or operation key> |": rows[3],
        "| | resolved | <commit or run link> |": rows[4],
        "<What was held, rolled back or reverted; channels and users affected; time main was red.>":
            f"{what.capitalize()} ({cite['record']}). Users affected and time spent red: for the owner; "
            "the records do not say.",
        "<The mechanism that failed and what set it off, with links. Inferred claims are marked as inferred.>":
            root,
        "- [ ] Culprit: <commit>\n- [ ] Fix: <PR>\n"
        "- [ ] Covering test: <test, fuzz target, corpus entry, gate or health signal that now catches this>":
            tick,
        "<What went well, what went badly, and where we got lucky.>": "For the owner.",
    }
    for old, new in fill.items():
        if old not in out:
            raise GardenerError(f"infra-config's {cfg['postmortem']['policy']['template']} changed "
                                f"({old[:40]!r} is gone); the gardener's drafter needs updating")
        out = out.replace(old, new)
    return f"<!-- qq-postmortem: {f.id} -->\n{out}"


@dataclass(frozen=True)
class Due:
    id: str
    kind: str
    event: str           # "" when no postmortem.toml trigger names the record's kind
    opened_at: str
    overdue: bool
    private: bool = False   # security-looking: no public draft; a person handles it privately
    error: str = ""         # the record could not be read


def due(cfg: dict, records_root: Path, now: datetime) -> list[Due]:
    """Records of `required` triggers with no postmortem link yet, oldest first.

    A security-looking record (every fuzz record, by test-pipelines' rule) gets no public draft,
    so it is listed as private and never overdue: its postmortem is a person's, off the public
    tracker. A record that cannot be read is listed with the error and the rest still are."""
    within = timedelta(hours=int(cfg["postmortem"]["policy"]["draft_within_hours"]))
    out = []
    root = Path(records_root)
    for p in sorted(root.iterdir()) if root.is_dir() else []:
        if not (p / failures.RECORD).is_file():
            continue
        try:
            state = failures.read(p)
            opened = postsubmit.parse_time(state.record.opened_at)
        except Exception as err:   # noqa: BLE001 - one bad record never hides the others
            out.append(Due(p.name, "", "", "", False, error=f"{type(err).__name__}: {err}"[:200]))
            continue
        try:
            trig = trigger_for(cfg, state.record.kind)
        except GardenerError:
            # No trigger names this kind: listed, never silently dropped, so config can catch up.
            out.append(Due(state.record.id, state.record.kind, "", state.record.opened_at, False))
            continue
        if trig.mode != "required" or state.links.get("postmortem") or state.current.postmortem:
            continue
        if state.security:
            out.append(Due(state.record.id, state.record.kind, trig.event, state.record.opened_at, False,
                           private=True))
            continue
        out.append(Due(state.record.id, state.record.kind, trig.event, state.record.opened_at,
                       now - opened > within))
    return sorted(out, key=lambda d: d.opened_at)


def needs_person(d: Due) -> bool:
    """What `postmortem due` fails on: overdue, a kind no trigger names, or a record it cannot read."""
    return d.overdue or bool(d.error) or not d.event
