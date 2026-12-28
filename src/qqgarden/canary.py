"""V1-GAR-04: bisect a failed canary to its commit.

release's canary (V0-REL-02) runs once a day per product on the newest lkgr commit and writes one
record per day, `canary/<repo>/runs/<date>.json` on its `release-state` branch (schema
`qq-canary-run/1`). A canary that is held (or, from V1-REL-01, rolled back) failed one of its
stages, such as `verify` (the full test suites), `fuzz-smoke` or `deploy-probe`, on `commit`. The
last canary that shipped was `previous`, so the day's culprit is in previous..commit.

`bisect_run` takes that record and bisects the range with GAR-02's bisection (`bisect.py`),
verified the same way when `require_culprit_verification` is set (auto_revert.toml). The probe is
a command the caller chooses for the failed stage, run in a scratch worktree per commit (exit 0
pass, 125 can't tell, else fail): the stage's own check, run on one commit. The result says which
commit to revert or fix; reverting it is GAR-03's `qqgarden revert`, within the same caps.

Only a stage that ran and failed counts. A canary that errored (its own infra failed), or one held
without a failed stage, names no commit and is refused, as is a record of another schema.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from qqgarden import bisect, git
from qqgarden.errors import GardenerError

RUN_SCHEMA = "qq-canary-run/1"
SCHEMA = "qq-canary-bisect/1"
# Outcomes in which a stage of the canary failed on its commit. V1-REL-01 writes "rolled-back"
# with a failed `soak` stage; a soak with no data rolls nothing back, so it is not one of these.
FAILED_OUTCOMES = ("held", "rolled-back")


@dataclass
class CanaryBisect:
    repo: str
    date: str
    run_url: str
    stage: str                 # the failed stage
    stage_detail: str
    good: str                  # the last canary that shipped (`previous`)
    bad: str                   # the failed canary's commit
    suspects: int = 0
    culprit: str = ""
    verified: bool = False
    probes: list[list[str]] = field(default_factory=list)
    reason: str = ""
    schema: str = SCHEMA

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def failed_run(record: dict) -> dict:
    """The day's failed canary: the record itself or one of its `later` runs, the newest that
    failed. Raises when the record names no failed stage."""
    if record.get("schema") != RUN_SCHEMA:
        raise GardenerError(f"not a {RUN_SCHEMA} record (schema {record.get('schema')!r}); "
                            "the gardener needs updating for it")
    runs = [record, *record.get("later", [])]
    failed = [r for r in runs if r.get("outcome") in FAILED_OUTCOMES and failed_stage(r)]
    if not failed:
        outcomes = ", ".join(sorted({str(r.get("outcome")) for r in runs}))
        raise GardenerError(f"{record.get('repo')} {record.get('date')}: no canary failed a stage "
                            f"({outcomes}); nothing to bisect")
    return failed[-1]


def failed_stage(run: dict) -> dict | None:
    return next((s for s in run.get("stages", []) if s.get("ran") and s.get("ok") is False), None)


def suspects(repo_dir: Path, good: str, bad: str) -> tuple[list[str], str]:
    """First-parent commits in good..bad, oldest first, and the first one's real first parent."""
    if not good:
        raise GardenerError("the failed canary has no previous shipped canary; nothing to bisect against")
    if good == bad:
        raise GardenerError(f"previous and failed canary are the same commit {bad[:12]}: the failure is "
                            "not in a commit (an environment or a flaky stage); for a person")
    if git.run(["merge-base", "--is-ancestor", good, bad], cwd=repo_dir, check=False).returncode:
        raise GardenerError(f"{good[:12]} is not an ancestor of {bad[:12]}; nothing to bisect between them")
    out = git.run(["rev-list", "--first-parent", "--reverse", f"{good}..{bad}"], cwd=repo_dir).stdout.split()
    if not out:
        raise GardenerError(f"{good[:12]}..{bad[:12]} has no first-parent commits")
    parent = git.run(["rev-parse", f"{out[0]}^1"], cwd=repo_dir).stdout.strip()
    return out, parent


def bisect_run(record: dict, repo_dir: Path, probe: Callable[[str], bisect.Probe],
               verify: bool) -> CanaryBisect:
    run = failed_run(record)
    stage = failed_stage(run) or {}
    res = CanaryBisect(repo=str(run.get("repo", "")), date=str(run.get("date", "")),
                       run_url=str(run.get("run_url", "")), stage=str(stage.get("name", "")),
                       stage_detail=str(stage.get("detail", ""))[:200],
                       good=str(run.get("previous", "")), bad=str(run.get("commit", "")))
    found, parent = suspects(Path(repo_dir), res.good, res.bad)
    res.suspects = len(found)
    b = bisect.bisect(found, parent, probe, verify)
    res.culprit, res.verified, res.reason = b.culprit, b.verified, b.reason
    res.probes = [list(p) for p in b.probes]
    return res
