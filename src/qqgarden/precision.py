"""V1-GAR-02: revert precision. How often the commit the gardener reverted was the culprit after all.

Each created revert gets one write-once verdict in the ledger (`verdicts/<id>.json`) once its
outcome is known:

- `confirmed`: the revert landed and every builder of its failure group is green on the revert's
  own post-submit run. Without the commit the build passes, so it was the culprit.
- `wrong`: the revert landed and a builder of the group is still red on the revert's own run, a
  real red: the run's last two attempts both concluded `failure` (never green), and its failed
  steps are a build or test step (groups.classify), not infra. A time-out, a broken workflow, a
  fetch outage or one red attempt is not a verdict: the revert stays pending, and after a first red
  attempt the cycle asks once for a re-run of the failed jobs (nothing else re-runs it).
- `closed`: the revert PR was closed without landing. A person may have found the commit
  innocent, or fixed it forward, or reverted it by hand, so this is counted on its own and never
  as wrong or confirmed.
- `expired`: no verdict within LANDED_POLL (14 days) of the revert. Counted on its own, so an old
  unjudged revert does not sit in `pending` for ever.

Only GitHub's own data decides, as for the revert itself: the PR's state and the post-submit runs
of the revert commit.

    precision = confirmed / (confirmed + wrong)

`summary` is what the scorecard reads: `summary/precision.json` on the ledger branch (schema
`qq-gardener-precision/1`), per failure type and in total, with `precision` null while no revert
has been judged. A missing number is never shown as 100%.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from qqgarden import postsubmit
from qqgarden.config import Repo
from qqgarden.groups import classify
from qqgarden.ledger import Entry, Ledger
from qqgarden.model import CONCLUSIONS, RunState

SCHEMA = "qq-gardener-precision/1"
SUMMARY = Path("summary") / "precision.json"
VERDICTS = ("confirmed", "wrong", "closed", "expired", "pending")


@dataclass(frozen=True)
class Judged:
    id: str
    repo: str
    verdict: str        # confirmed, wrong, closed, expired, pending, or error (not written)
    reason: str


def judge(entry: Entry, revert_url: str, repo: Repo, backend) -> Judged:
    """One revert's verdict from the forge and the revert commit's post-submit runs."""
    forge = backend.forge
    base = dict(id=entry.id, repo=entry.repo)
    if forge.closed_unmerged(repo, revert_url):
        return Judged(**base, verdict="closed",
                      reason="the revert PR was closed without landing; not counted either way")
    landed = forge.landed(repo, revert_url)
    if not landed:
        return Judged(**base, verdict="pending", reason="the revert has not landed")
    sha = landed.rstrip("/").rsplit("/", 1)[-1]
    builders = entry.builders or list(repo.postsubmit)
    states, red, waiting = {}, [], []
    for b in builders:
        runs, _ = backend.runs(repo, b)
        run = postsubmit.latest_runs(runs).get((b, sha))
        states[b] = run.state if run else RunState.MISSING
        if states[b] is RunState.RED:
            why = _not_a_real_red(run, repo, backend)
            (waiting if why else red).append(f"{b} ({why})" if why else b)
        elif states[b] is not RunState.GREEN:
            waiting.append(b)
    if red:
        return Judged(**base, verdict="wrong",
                      reason=f"still red on the revert {sha[:12]}, twice, at a build or test step: "
                      + ", ".join(sorted(red)))
    if not waiting:
        return Judged(**base, verdict="confirmed", reason=f"green on the revert {sha[:12]}: "
                      + ", ".join(sorted(states)))
    return Judged(**base, verdict="pending",
                  reason=f"the revert {sha[:12]} has no verdict yet from " + ", ".join(sorted(waiting)))


def _not_a_real_red(run, repo: Repo, backend) -> str:
    """"" when the red is a verdict on the code; otherwise why it is not (yet)."""
    if run.conclusion != "failure":
        return f"concluded {run.conclusion or 'running'}, not a test or build failure"
    attempts = [c for c, _ in backend.attempts(repo, run.url, run.attempt)]
    states = [CONCLUSIONS.get(c, RunState.CANCELLED) for c in attempts]
    if RunState.GREEN in states:
        return "green on another attempt"
    if attempts[-2:] != ["failure", "failure"]:
        if run.attempt == 1:
            # Nothing else re-runs a landed revert's run, so without this a wrong revert would stay
            # pending until it expires and precision would drift towards 100 %. One re-run of the
            # failed jobs, asked once: a run past its first attempt is never asked again.
            try:
                asked = backend.forge.rerun(repo, run.url, True)
            except Exception as err:   # noqa: BLE001 - no identity, or the API refused
                return f"red once; a re-run could not be asked for ({type(err).__name__})"
            return "red once; asked for one re-run of its failed jobs" if asked else \
                "red once; the re-run was refused"
        return "red once; waiting for a second red attempt"
    kind = classify(backend.failed_steps(repo, run.url), None)
    if kind not in ("build", "test"):
        return f"its failed steps read as {kind}, not build or test"
    return ""


def judge_all(repos: list[Repo], backend, ledger: Ledger, now: datetime, poll) -> list[Judged]:
    """Judge every linked revert that has no verdict yet, and write the ones that are final. A
    revert older than `poll` (a timedelta) with no verdict is written `expired` and not asked
    about again. One revert that cannot be judged (an API error) is an `error` for this cycle and
    does not stop the others."""
    by_name = {r.name: r for r in repos}
    links, done = ledger.revert_links(), ledger.verdicts()
    out = []
    for e in ledger.entries():
        repo, url = by_name.get(e.repo), links.get(e.id)
        if repo is None or not url or e.id in done or backend.forge is None:
            continue
        if now - postsubmit.parse_time(e.created_at) > poll:
            j = Judged(e.id, e.repo, "expired", f"no verdict within {poll.days} days of the revert")
        else:
            try:
                j = judge(e, url, repo, backend)
            except Exception as err:   # noqa: BLE001 - one revert's outage never blocks the rest
                out.append(Judged(e.id, e.repo, "error", f"{type(err).__name__}: {err}"))
                continue
        if j.verdict != "pending":
            ledger.set_verdict(e.id, j.verdict, j.reason, stamp(now))
        out.append(j)
    return out


def summary(ledger: Ledger, now: datetime) -> dict:
    """Counts per failure type and in total. Reverts with no verdict are pending."""
    verdicts = ledger.verdicts()
    zero = dict.fromkeys(VERDICTS, 0)
    kinds: dict[str, dict] = {}
    for e in ledger.entries():
        v = verdicts.get(e.id, {}).get("verdict", "pending")
        for k in (e.kind, "all"):
            c = kinds.setdefault(k, dict(zero))
            c[v if v in c else "pending"] += 1
    for c in kinds.values():
        judged = c["confirmed"] + c["wrong"]
        c["precision"] = round(c["confirmed"] / judged, 4) if judged else None
    kinds.setdefault("all", {**zero, "precision": None})
    return {"schema": SCHEMA, "generated_at": stamp(now), "by_kind": kinds}


def write_summary(ledger: Ledger, now: datetime) -> bool:
    """Write summary/precision.json when its counts changed; True when it did. Nothing is written
    before the first revert, so an empty ledger stays empty."""
    if not ledger.entries():
        return False
    path = ledger.root / SUMMARY
    new = summary(ledger, now)
    try:
        old = json.loads(path.read_text())
    except (OSError, ValueError):
        old = None
    if old is not None and old.get("by_kind") == new["by_kind"]:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(new, sort_keys=True, indent=2) + "\n")
    return True


def stamp(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
