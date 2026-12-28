"""V1-GAR-02: revert precision. How often the commit the gardener reverted was the culprit after all.

Each created revert gets one write-once verdict in the ledger (`verdicts/<id>.json`) once its
outcome is known:

- `confirmed`: the revert landed and every builder of its failure group is green on the revert's
  own post-submit run. Without the commit the build passes, so it was the culprit.
- `wrong`: the revert PR was closed without landing (the PR body asks a person to do exactly
  that when the revert is wrong), or it landed and a builder of the group is still red on the
  revert's own run.

Until then the revert is `pending`; one that neither lands nor closes within LANDED_POLL is
left unjudged and never counted. Only GitHub's own data decides, as for the revert itself: the
PR's state and the post-submit runs of the revert commit.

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
from qqgarden.ledger import Entry, Ledger
from qqgarden.model import RunState

SCHEMA = "qq-gardener-precision/1"
SUMMARY = Path("summary") / "precision.json"


@dataclass(frozen=True)
class Judged:
    id: str
    repo: str
    verdict: str        # confirmed, wrong, or pending
    reason: str


def judge(entry: Entry, revert_url: str, repo: Repo, backend) -> Judged:
    """One revert's verdict from the forge and the revert commit's post-submit runs."""
    forge = backend.forge
    base = dict(id=entry.id, repo=entry.repo)
    if forge.closed_unmerged(repo, revert_url):
        return Judged(**base, verdict="wrong",
                      reason="the revert PR was closed without landing: a person judged the commit innocent")
    landed = forge.landed(repo, revert_url)
    if not landed:
        return Judged(**base, verdict="pending", reason="the revert has not landed")
    sha = landed.rstrip("/").rsplit("/", 1)[-1]
    builders = entry.builders or list(repo.postsubmit)
    states = {}
    for b in builders:
        runs, _ = backend.runs(repo, b)
        run = postsubmit.latest_runs(runs).get((b, sha))
        states[b] = run.state if run else RunState.MISSING
    red = sorted(b for b, s in states.items() if s is RunState.RED)
    if red:
        return Judged(**base, verdict="wrong",
                      reason=f"still red on the revert {sha[:12]}: " + ", ".join(red))
    if all(s is RunState.GREEN for s in states.values()):
        return Judged(**base, verdict="confirmed", reason=f"green on the revert {sha[:12]}: "
                      + ", ".join(sorted(states)))
    waiting = sorted(b for b, s in states.items() if s is not RunState.GREEN)
    return Judged(**base, verdict="pending",
                  reason=f"the revert {sha[:12]} has no verdict yet from " + ", ".join(waiting))


def judge_all(repos: list[Repo], backend, ledger: Ledger, now: datetime, poll) -> list[Judged]:
    """Judge every linked revert that has no verdict yet, and write the ones that are final. A
    revert older than `poll` (a timedelta) with no verdict is not asked about again."""
    by_name = {r.name: r for r in repos}
    links, done = ledger.revert_links(), ledger.verdicts()
    out = []
    for e in ledger.entries():
        repo, url = by_name.get(e.repo), links.get(e.id)
        if repo is None or not url or e.id in done or backend.forge is None:
            continue
        if now - postsubmit.parse_time(e.created_at) > poll:
            continue
        j = judge(e, url, repo, backend)
        if j.verdict != "pending":
            ledger.set_verdict(e.id, j.verdict, j.reason, stamp(now))
        out.append(j)
    return out


def summary(ledger: Ledger, now: datetime) -> dict:
    """Counts per failure type and in total. Reverts with no verdict are pending."""
    verdicts = ledger.verdicts()
    kinds: dict[str, dict[str, int]] = {}
    for e in ledger.entries():
        v = verdicts.get(e.id, {}).get("verdict", "pending")
        for k in (e.kind, "all"):
            c = kinds.setdefault(k, {"confirmed": 0, "wrong": 0, "pending": 0})
            c[v if v in c else "pending"] += 1
    for c in kinds.values():
        judged = c["confirmed"] + c["wrong"]
        c["precision"] = round(c["confirmed"] / judged, 4) if judged else None
    kinds.setdefault("all", {"confirmed": 0, "wrong": 0, "pending": 0, "precision": None})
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
