import json
from datetime import timedelta

from forgerepo import build, remote_main_state, snapshot
from history import NOW

from qqgarden import cli, config, cycle
from qqgarden.backends import load
from qqgarden.ledger import Entry, Ledger
from qqgarden.policy import Policy


def run_cycle(cfg, snap, tmp_path, dry_run=False, precision=False):
    """The cycle's outcomes; revert-precision verdicts (V1-GAR-02) only with `precision`."""
    backend = load("snapshot", path=snap, forge_dir=tmp_path / "forge")
    repos = [r for r in config.repos(cfg) if r.name == "xo-space"]
    out = cycle.run(cfg, repos, backend, Ledger(tmp_path / "ledger"), Policy.from_config(cfg), NOW,
                    timedelta(minutes=15), 100, dry_run=dry_run)
    return out if precision else [o for o in out if o.group != "precision"]


def test_planted_build_break_is_reverted_within_30_minutes(cfg, tmp_path):
    """V0-GAR-03 done-when, offline half. The break lands 20 min before the cycle, its post-submit
    and the next commit's are red (so the culprit is verified), and the cycle lands a clean revert."""
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    culprit = xo["commits"][1]
    assert remote_main_state(tmp_path) == "broken"
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "reverted", o.reason
    assert o.culprit == culprit["sha"] and o.kind == "build"
    from qqgarden.postsubmit import parse_time
    assert NOW - parse_time(culprit["landed_at"]) <= timedelta(minutes=30)
    assert remote_main_state(tmp_path) == "ok"          # main is green again
    pr = json.loads((tmp_path / "forge" / "prs" / "1.json").read_text())
    assert pr["title"] == f"Revert {culprit['sha'][:12]} (qq gardener)" and culprit["sha"] in pr["body"]
    assert "`commit 5`" in pr["body"]
    assert pr["assignees"] == ["sharmasuraj0123"]        # org.toml policy-owner, rotation empty
    led = Ledger(tmp_path / "ledger")
    assert led.counts(NOW - timedelta(hours=24)).created == 1
    # A second cycle does not revert it again.
    [o2] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o2.step == "refused" and "already has a revert" in o2.reason


def test_v0_config_proposes_and_leaves_main_alone(cfg, tmp_path):
    xo = build(tmp_path)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "proposed" and "auto_land_repos" in o.reason
    assert remote_main_state(tmp_path) == "broken"
    assert o.revert == "local://xo-space/pull/1"


def test_store_records_alone_never_make_a_failure_revertable(cfg, tmp_path):
    """Any workflow run can write the results store today, so a stored unexpected test must not
    turn a failure GitHub cannot explain into a revert."""
    from qqgarden.evidence import Evidence
    xo = build(tmp_path)
    xo["failed_steps"] = {}                      # GitHub names no failed step
    backend = load("snapshot", path=snapshot(tmp_path, **{"xo-space": xo}), forge_dir=tmp_path / "forge")
    repos = [r for r in config.repos(cfg) if r.name == "xo-space"]

    class Forged(Evidence):
        def unexpected_tests(self, repo, builder, commit):
            return ["planted::test"]
    ev = Forged(backend, {r.name: r for r in repos})
    [o] = cycle.run(cfg, repos, backend, Ledger(tmp_path / "ledger"), Policy.from_config(cfg), NOW,
                    timedelta(minutes=15), 100, evidence=ev)
    assert o.kind == "unknown" and o.step != "proposed" and o.revert == ""
    assert not (tmp_path / "ledger").exists()


def test_red_once_waits_for_verification(cfg, tmp_path):
    xo = build(tmp_path, n=5, brk=5, rerun_red=False)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "awaiting-verification"
    assert not (tmp_path / "ledger").exists()


def test_conflicting_revert_is_refused_and_not_counted(cfg, tmp_path):
    xo = build(tmp_path, conflict=True)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "refused" and "not a clean revert" in o.reason
    assert Ledger(tmp_path / "ledger").counts(NOW - timedelta(hours=24)).created == 0


def test_cap_reached_refuses(cfg, tmp_path):
    led = Ledger(tmp_path / "ledger")
    for i in range(Policy.from_config(cfg).daily_cap):
        led.reserve(Entry(id=f"innernet-{i:012x}", repo="innernet", culprit=f"{i:040x}", kind="test",
                          action="propose", created_at="2026-10-04T11:00:00Z"))
    xo = build(tmp_path)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "refused" and "daily cap reached" in o.reason


def test_dry_run_creates_nothing(cfg, tmp_path):
    xo = build(tmp_path)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, dry_run=True)
    assert o.step == "dry-run" and o.reason.startswith("would propose")
    assert not (tmp_path / "forge").exists()


def test_github_without_identity_reports_only(cfg, tmp_path):
    from qqgarden.backends import github
    b = github.Backend(token="", write_token="")
    assert "QQ_GARDENER_TOKEN" in b.identity_problem()
    assert b.auth_env() == {}
    env = github.Backend(token="", write_token="t0k").auth_env()
    assert "t0k" not in env["GIT_CONFIG_VALUE_0"]       # base64, and only in env


def test_cli_cycle(config_root, tmp_path, capsys):
    xo = build(tmp_path)
    snap = snapshot(tmp_path, **{"xo-space": xo})
    rc = cli.main(["cycle", "--config", str(config_root), "--backend", "snapshot", "--snapshot", str(snap),
                   "--repo", "xo-space", "--ledger", str(tmp_path / "ledger"), "--now", NOW.isoformat(),
                   "--json"])
    assert rc == 0
    [o] = json.loads(capsys.readouterr().out)
    assert o["step"] == "proposed"


def shared_ledger(tmp_path):
    """A worktree of a `ledger` branch on a local bare remote, as the workflow checks it out."""
    from forgerepo import g
    remote = tmp_path / "ledger.git"
    g(tmp_path, "init", "-q", "--bare", "-b", "ledger", str(remote))
    g(tmp_path, "clone", "-q", str(remote), "led")
    g(tmp_path / "led", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
      "--allow-empty", "-m", "ledger")
    g(tmp_path / "led", "push", "-q", "origin", "HEAD:ledger")
    return tmp_path / "led"


def refused(args, capsys, why):
    rc = cli.main(args)
    return rc == 2 and why in capsys.readouterr().err


def revert_args(config_root, snap, led, culprit, *extra):
    return ["revert", "--config", str(config_root), "--backend", "snapshot", "--snapshot", str(snap),
            "--repo", "xo-space", "--ledger", str(led), "--now", NOW.isoformat(), "--culprit", culprit[:12],
            *extra]


def bisect_range(tmp_path):
    """Commit 4 (the break's parent) never ran, so the red range is 3..5: two suspects to bisect."""
    xo = build(tmp_path)
    parent = xo["commits"][2]["sha"]
    xo["runs"] = [r for r in xo["runs"] if r["commit"] != parent]
    return xo


def bisected(culprit, parent, verified=True):
    return json.dumps({"culprit": culprit, "verified": verified,
                       "probes": [[culprit, "fail"], [culprit, "fail"], [parent, "pass"]]})


def test_cli_revert_needs_a_verified_bisect_of_this_culprit(config_root, tmp_path, capsys, monkeypatch):
    xo = bisect_range(tmp_path)
    culprit, parent = xo["commits"][1]["sha"], xo["commits"][2]["sha"]
    snap = snapshot(tmp_path, **{"xo-space": xo})
    led = shared_ledger(tmp_path)
    monkeypatch.setattr(cli, "LEDGER_REMOTE", str(tmp_path / "ledger"))   # origin is ledger.git
    args = revert_args(config_root, snap, led, culprit, "--publish-ledger", "ledger")
    assert refused(args, capsys, "verified culprit")
    bj = tmp_path / "bisect.json"
    bj.write_text(bisected(parent, xo["commits"][3]["sha"]))                    # another commit
    assert refused(args + ["--bisect-json", str(bj)], capsys, "verified culprit")
    bj.write_text(bisected(culprit, parent, verified=False))
    assert refused(args + ["--bisect-json", str(bj)], capsys, "verified culprit")
    bj.write_text(json.dumps({"culprit": culprit, "verified": True}))              # no probes behind it
    assert refused(args + ["--bisect-json", str(bj)], capsys, "verified culprit")
    bj.write_text(bisected(culprit, xo["commits"][3]["sha"]))                     # not its parent
    assert refused(args + ["--bisect-json", str(bj)], capsys, "verified culprit")
    bj.write_text(bisected(culprit, parent))
    assert cli.main(args + ["--bisect-json", str(bj), "--json"]) == 0
    [o] = json.loads(capsys.readouterr().out)
    assert o["step"] == "proposed" and o["kind"] == "build"      # the kind came from the red run
    from forgerepo import g
    assert f"reverts/xo-space-{culprit[:12]}.json" in g(tmp_path / "ledger.git", "ls-tree", "-r",
                                                          "--name-only", "ledger")


def test_cli_revert_refuses_a_private_ledger(config_root, tmp_path, capsys):
    xo = build(tmp_path)
    snap = snapshot(tmp_path, **{"xo-space": xo})
    for extra in ([], ["--publish-ledger", "mine"]):
        args = revert_args(config_root, snap, tmp_path / "ledger", xo["commits"][1]["sha"], *extra)
        assert refused(args, capsys, "shared ledger")


def test_cli_revert_refuses_a_ledger_that_is_not_the_shared_one(config_root, tmp_path, capsys):
    """A worktree of any other remote with a `ledger` branch is an empty ledger: refused."""
    xo = bisect_range(tmp_path)
    culprit, parent = xo["commits"][1]["sha"], xo["commits"][2]["sha"]
    bj = tmp_path / "bisect.json"
    bj.write_text(bisected(culprit, parent))
    args = revert_args(config_root, snapshot(tmp_path, **{"xo-space": xo}), shared_ledger(tmp_path), culprit,
                       "--publish-ledger", "ledger", "--bisect-json", str(bj))
    assert refused(args, capsys, "must be a worktree of https://github.com/quirq-ai/gardener")
    assert not (tmp_path / "forge").exists()


def test_cli_revert_refuses_a_commit_outside_a_red_range(config_root, tmp_path, capsys):
    xo = build(tmp_path)
    snap = snapshot(tmp_path, **{"xo-space": xo})
    green = xo["commits"][3]["sha"]                  # commit 3, before the break
    bj = tmp_path / "bisect.json"
    bj.write_text(bisected(green, xo["commits"][4]["sha"]))
    args = revert_args(config_root, snap, shared_ledger(tmp_path), green,
                       "--publish-ledger", "ledger", "--bisect-json", str(bj))
    assert refused(args, capsys, "not a suspect")
    assert not (tmp_path / "forge").exists()


def test_a_later_red_commit_does_not_verify_an_innocent_one(cfg, tmp_path):
    """A flaky red on commit 5 and a real break on commit 6: 5 is not reverted on 6's evidence."""
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path, rerun_red=False)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "awaiting-verification"
    assert not (tmp_path / "forge").exists()


def test_a_revert_branch_without_a_pr_is_stuck_not_a_crash(cfg, tmp_path):
    from forgerepo import g
    xo = build(tmp_path)
    culprit = xo["commits"][1]["sha"]
    g(tmp_path / "xo-space.git", "branch", f"qq-gardener/revert-{culprit[:12]}", "main")
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "stuck" and "a person must" in o.reason
    assert Ledger(tmp_path / "ledger").counts(NOW - timedelta(hours=24)).created == 0


def test_one_failing_group_does_not_stop_the_cycle(cfg, tmp_path, monkeypatch):
    from qqgarden.errors import GardenerError
    xo = build(tmp_path)

    def boom(*a, **k):
        raise GardenerError("forge said no")
    monkeypatch.setattr(cycle, "revert_culprit", boom)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "error" and "forge said no" in o.reason


def test_a_concurrent_writer_taking_the_last_slot_wins(cfg, tmp_path):
    """Two writers each see 9 of 10; the second to push re-decides after pulling and backs out."""
    import subprocess
    from forgerepo import g
    from qqgarden.errors import GardenerError
    import pytest
    cap = Policy.from_config(cfg).daily_cap
    remote = tmp_path / "ledger.git"
    g(tmp_path, "init", "-q", "--bare", "-b", "ledger", str(remote))
    g(tmp_path, "clone", "-q", str(remote), "seed")
    seed = Ledger(tmp_path / "seed", publish="ledger")
    for i in range(cap - 1):
        seed.reserve(Entry(id=f"s{i}", repo="innernet", culprit=f"{i:040x}", kind="test", action="propose",
                           created_at="2026-10-04T11:00:00Z"))
    g(tmp_path, "clone", "-q", "-b", "ledger", str(remote), "a")
    g(tmp_path, "clone", "-q", "-b", "ledger", str(remote), "b")
    a, b = Ledger(tmp_path / "a", publish="ledger"), Ledger(tmp_path / "b", publish="ledger")
    since = NOW - timedelta(hours=24)

    def recheck(ledger, rid):
        return lambda: "" if ledger.counts(since, exclude=rid).created < cap else "daily cap reached"
    a.reserve(Entry(id="ra", repo="xo-space", culprit="a" * 40, kind="build", action="propose",
                    created_at="2026-10-04T11:30:00Z"), recheck=recheck(a, "ra"))
    with pytest.raises(GardenerError, match="another writer"):
        b.reserve(Entry(id="rb", repo="xo-space", culprit="b" * 40, kind="build", action="propose",
                        created_at="2026-10-04T11:30:00Z"), recheck=recheck(b, "rb"))
    names = g(remote, "ls-tree", "-r", "--name-only", "ledger")
    assert "reverts/ra.json" in names and "reverts/rb.json" not in names


def test_two_writers_saving_the_same_record_leave_a_clean_worktree(tmp_path):
    from forgerepo import g
    from qqgarden.errors import GardenerError
    import pytest
    remote = tmp_path / "ledger.git"
    g(tmp_path, "init", "-q", "--bare", "-b", "ledger", str(remote))
    g(tmp_path, "clone", "-q", str(remote), "seed")
    Ledger(tmp_path / "seed", publish="ledger").reserve(
        Entry(id="s", repo="innernet", culprit="0" * 40, kind="test", action="propose",
              created_at="2026-10-04T11:00:00Z"))
    g(tmp_path, "clone", "-q", "-b", "ledger", str(remote), "a")
    g(tmp_path, "clone", "-q", "-b", "ledger", str(remote), "b")
    a, b = Ledger(tmp_path / "a", publish="ledger"), Ledger(tmp_path / "b", publish="ledger")
    a.reserve(Entry(id="r", repo="xo-space", culprit="a" * 40, kind="build", action="propose",
                    created_at="2026-10-04T11:30:00Z"))
    with pytest.raises(GardenerError, match="could not rebase"):
        b.reserve(Entry(id="r", repo="xo-space", culprit="a" * 40, kind="build", action="land",
                        created_at="2026-10-04T11:31:00Z"))
    assert not (tmp_path / "b" / ".git" / "rebase-merge").exists()
    assert g(tmp_path / "b", "status", "--porcelain") == ""


def test_two_writers_cannot_both_take_the_last_submit_slot(cfg, tmp_path):
    """A reservation that decided to land counts as landed at once, so the second writer re-decides
    after pulling it in and backs out instead of landing past submit_daily_limit."""
    import pytest
    from forgerepo import g
    from qqgarden.errors import GardenerError
    from qqgarden.policy import Action, decide
    p = Policy.from_config(cfg)
    p = type(p)(**{**p.__dict__, "auto_land_repos": frozenset({"xo-space"})})
    limit = p.types["build"].submit_daily_limit
    assert limit > 0
    remote = tmp_path / "ledger.git"
    g(tmp_path, "init", "-q", "--bare", "-b", "ledger", str(remote))
    g(tmp_path, "clone", "-q", str(remote), "seed")
    seed = Ledger(tmp_path / "seed", publish="ledger")
    for i in range(limit - 1):
        seed.reserve(Entry(id=f"s{i}", repo="xo-space", culprit=f"{i:040x}", kind="build", action="land",
                           created_at="2026-10-04T11:00:00Z"))
    g(tmp_path, "clone", "-q", "-b", "ledger", str(remote), "a")
    g(tmp_path, "clone", "-q", "-b", "ledger", str(remote), "b")
    a, b = Ledger(tmp_path / "a", publish="ledger"), Ledger(tmp_path / "b", publish="ledger")
    since = NOW - p.window
    young = NOW - timedelta(minutes=20)

    def judge(ledger, rid):
        return decide(p, "xo-space", "build", young, True, False, ledger.counts(since, exclude=rid), NOW)
    assert judge(a, "ra").action is Action.LAND and judge(b, "rb").action is Action.LAND

    def recheck(ledger, rid):
        return lambda: "" if judge(ledger, rid).action is Action.LAND else "now propose"
    a.reserve(Entry(id="ra", repo="xo-space", culprit="a" * 40, kind="build", action="land",
                    created_at="2026-10-04T11:30:00Z"), recheck=recheck(a, "ra"))
    with pytest.raises(GardenerError, match="another writer"):
        b.reserve(Entry(id="rb", repo="xo-space", culprit="b" * 40, kind="build", action="land",
                        created_at="2026-10-04T11:30:00Z"), recheck=recheck(b, "rb"))
    assert b.counts(since).landed_by_kind == {"build": limit}


def landed_revert(tmp_path, xo, conclusion):
    """The cycle's revert is on main; its own post-submit reported `conclusion` (None: not yet)."""
    from forgerepo import g
    sha = g(tmp_path / "xo-space.git", "rev-parse", "main")
    when = (NOW - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    xo["commits"].insert(0, {"sha": sha, "landed_at": when, "title": f"Revert {xo['commits'][1]['sha'][:12]} (qq gardener)"})
    if conclusion:
        url = "https://example.invalid/xo-space/runs/200"
        xo["runs"].append({"builder": "xo-space-postsubmit", "commit": sha, "status": "completed",
                           "conclusion": conclusion, "id": "200", "attempt": 1, "url": url})
        xo["failed_steps"][url] = ["build (demo)"]
    return sha


def test_still_red_after_the_revert_landed_goes_to_a_person(cfg, tmp_path):
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "reverted"
    landed_revert(tmp_path, xo, None)                  # its post-submit has not reported yet
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "refused" and "already has a revert" in o.reason
    xo["commits"].pop(0)
    landed_revert(tmp_path, xo, "failure")             # red on the revert too: a second break
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "needs-person" and "still red after its revert" in o.reason


def test_a_gardener_revert_is_never_reverted(cfg, tmp_path):
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    xo["commits"][1]["title"] = "Revert 0123456789ab (qq gardener)"
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "needs-person" and "own revert" in o.reason
    assert not (tmp_path / "forge").exists()


def test_titles_never_reach_markdown_raw():
    assert cycle.inline("fixes #1 `x`\n@someone") == "`fixes #1 'x' @someone`"
    cut = cycle.inline("a" * 100, 20)
    assert len(cut) == 20 and cut.startswith("`") and cut.endswith("...`")
    assert cycle.revert_title("ab" * 20) == "Revert abababababab (qq gardener)"
    assert cycle.GARDENER_REVERT.match(cycle.revert_title("ab" * 20))


def test_a_parent_red_on_its_rerun_is_not_a_verified_culprit(cfg, tmp_path):
    """Audit B2: with and without the suspect. A parent that goes red when re-run means the
    environment broke, not the culprit: a person looks, nothing is reverted."""
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    parent = xo["commits"][2]["sha"]
    [rerun] = [r for r in xo["runs"] if r["commit"] == parent and r["attempt"] == 2]
    rerun["conclusion"] = "failure"
    xo["runs"].append({**rerun, "attempt": 3, "conclusion": "success"})
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "needs-person" and "was red on one attempt" in o.reason
    assert not (tmp_path / "forge" / "prs").exists()


def test_verification_reruns_the_parent_too(cfg, tmp_path):
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    parent = xo["commits"][2]["sha"]
    xo["runs"] = [r for r in xo["runs"] if not (r["commit"] == parent and r["attempt"] == 2)]
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "awaiting-verification"
    [url] = {r["url"] for r in xo["runs"] if r["commit"] == parent}
    assert o.reason == f"re-running {url}"


def test_a_fetch_failure_is_infra_and_never_reverted(cfg, tmp_path):
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    for url in xo["failed_steps"]:
        xo["failed_steps"][url] = ["fetch (demo)"]
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "refused" and o.kind == "infra"
    assert not (tmp_path / "forge" / "prs").exists()


def test_a_parent_rerun_from_before_the_break_does_not_verify(cfg, tmp_path):
    """The parent's second green ran before the culprit first failed: it says nothing about now."""
    from forgerepo import stamp
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path)
    parent = xo["commits"][2]["sha"]
    [rerun] = [r for r in xo["runs"] if r["commit"] == parent and r["attempt"] == 2]
    rerun["started_at"] = stamp(NOW - timedelta(minutes=29))
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "awaiting-verification" and rerun["url"] in o.reason


def test_a_refused_rerun_goes_to_a_person(cfg, tmp_path):
    from qqgarden.errors import GardenerError
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    xo = build(tmp_path, rerun_red=False)
    backend = load("snapshot", path=snapshot(tmp_path, **{"xo-space": xo}), forge_dir=tmp_path / "forge")

    def refuse(*a):
        raise GardenerError("HTTP 403: run too old")
    backend.forge.rerun = refuse
    repos = [r for r in config.repos(cfg) if r.name == "xo-space"]
    [o] = cycle.run(cfg, repos, backend, Ledger(tmp_path / "ledger"), Policy.from_config(cfg), NOW,
                    timedelta(minutes=15), 100)
    assert o.step == "needs-person" and "refused a re-run" in o.reason


def test_a_squashed_gardener_revert_is_still_recognised():
    assert cycle.GARDENER_REVERT.match("Revert 0123456789ab (qq gardener) (#45)")
    assert not cycle.GARDENER_REVERT.match("Revert 0123456789ab (qq gardener) and more")


def test_cli_revert_refuses_a_doctored_ledger_worktree(config_root, tmp_path, capsys, monkeypatch):
    """A local commit deleting reservations would survive the pull and empty the cap: refused."""
    from forgerepo import g
    xo = bisect_range(tmp_path)
    culprit, parent = xo["commits"][1]["sha"], xo["commits"][2]["sha"]
    led = shared_ledger(tmp_path)
    monkeypatch.setattr(cli, "LEDGER_REMOTE", str(tmp_path / "ledger"))
    g(led, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty",
      "-m", "local only")
    bj = tmp_path / "bisect.json"
    bj.write_text(bisected(culprit, parent))
    args = revert_args(config_root, snapshot(tmp_path, **{"xo-space": xo}), led, culprit,
                       "--publish-ledger", "ledger", "--bisect-json", str(bj))
    assert refused(args, capsys, "is not the published ledger branch")
    (led / "stray").write_text("x")
    assert refused(args, capsys, "uncommitted changes")
    assert not (tmp_path / "forge").exists()


def test_cli_revert_leaves_a_one_commit_range_to_the_cycle(config_root, tmp_path, capsys, monkeypatch):
    """A hand-written bisection must not stand in for the cycle's run-based verification."""
    xo = build(tmp_path)
    culprit, parent = xo["commits"][1]["sha"], xo["commits"][2]["sha"]
    led = shared_ledger(tmp_path)
    monkeypatch.setattr(cli, "LEDGER_REMOTE", str(tmp_path / "ledger"))
    bj = tmp_path / "bisect.json"
    bj.write_text(bisected(culprit, parent))
    args = revert_args(config_root, snapshot(tmp_path, **{"xo-space": xo}), led, culprit,
                       "--publish-ledger", "ledger", "--bisect-json", str(bj))
    assert refused(args, capsys, "for bisected ranges only")
    assert not (tmp_path / "forge").exists()


def test_cli_revert_takes_a_one_commit_range_whose_first_red_is_a_backfill(config_root, tmp_path, capsys,
                                                                           monkeypatch):
    """The cycle sends those to bisection, so the bisected revert must be possible."""
    xo = build(tmp_path)
    culprit, parent = xo["commits"][1]["sha"], xo["commits"][2]["sha"]
    for r in xo["runs"]:
        if r["commit"] == culprit:
            r.update(backfill=True, head_sha=xo["commits"][0]["sha"])
    led = shared_ledger(tmp_path)
    monkeypatch.setattr(cli, "LEDGER_REMOTE", str(tmp_path / "ledger"))
    bj = tmp_path / "bisect.json"
    bj.write_text(bisected(culprit, parent))
    args = revert_args(config_root, snapshot(tmp_path, **{"xo-space": xo}), led, culprit,
                       "--publish-ledger", "ledger", "--bisect-json", str(bj), "--json")
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)[0]["step"] == "proposed"


def test_planted_test_break_gets_a_proposed_revert(cfg, tmp_path):
    """V1-GAR-01 done-when, offline: a planted test break (a `test (...)` step fails, red twice on
    its own run, parent green twice) gets a revert PR that is proposed, never landed, even in a
    repo that allows auto-landing: test_failure.submit_daily_limit is 0 in auto_revert.toml."""
    cfg["auto_revert"]["policy"]["auto_land_repos"] = ["xo-space"]
    assert cfg["auto_revert"]["test_failure"]["submit_daily_limit"] == 0
    xo = build(tmp_path, step="test (demo)")
    culprit = xo["commits"][1]
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.kind == "test" and o.step == "proposed", o.reason
    assert o.culprit == culprit["sha"] and "test reverts are proposed only" in o.reason
    assert remote_main_state(tmp_path) == "broken"          # nothing landed
    pr = json.loads((tmp_path / "forge" / "prs" / "1.json").read_text())
    assert pr["title"] == f"Revert {culprit['sha'][:12]} (qq gardener)"
    assert "V1-GAR-01" in pr["body"] and "`xo-space-postsubmit: test (demo)`" in pr["body"]
    assert pr["assignees"] == ["sharmasuraj0123"]
    [e] = Ledger(tmp_path / "ledger").entries()
    assert e.kind == "test" and e.action == "propose" and e.builders == ["xo-space-postsubmit"]


def _land_pr(tmp_path, xo, conclusion, attempts=1, step="test (demo)"):
    """Merge the first local revert PR onto main and give its commit a post-submit verdict, on
    `attempts` attempts of one run."""
    import subprocess
    pr = json.loads((tmp_path / "forge" / "prs" / "1.json").read_text())
    remote = tmp_path / "xo-space.git"
    subprocess.run(["git", "push", "-q", ".", f"refs/heads/{pr['branch']}:refs/heads/main"], cwd=remote, check=True)
    sha = subprocess.run(["git", "rev-parse", "refs/heads/main"], cwd=remote, check=True,
                         capture_output=True, text=True).stdout.strip()
    when = (NOW - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    xo["commits"].insert(0, {"sha": sha, "landed_at": when, "title": pr["title"]})
    url = "https://example.invalid/xo-space/runs/300"
    for n in range(1, attempts + 1):
        xo["runs"].append({"builder": "xo-space-postsubmit", "commit": sha, "status": "completed",
                           "conclusion": conclusion, "id": "300", "attempt": n, "url": url})
    if conclusion == "failure":
        xo["failed_steps"][url] = [step]
        xo.setdefault("attempt_failed_steps", {})[url] = {str(n): [step] for n in range(1, attempts + 1)}
    return sha


ZERO = {"confirmed": 0, "wrong": 0, "closed": 0, "expired": 0, "pending": 0}


def _precision(tmp_path):
    return json.loads((tmp_path / "ledger" / "summary" / "precision.json").read_text())["by_kind"]


def test_revert_precision_counts_a_confirmed_culprit(cfg, tmp_path):
    """V1-GAR-02: a revert whose own post-submit is green confirms the culprit, and the precision
    summary the scorecard reads says 1 of 1."""
    xo = build(tmp_path, step="test (demo)")
    [o] = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    assert o.step == "proposed"
    assert _precision(tmp_path)["all"] == {**ZERO, "pending": 1, "precision": None}
    _land_pr(tmp_path, xo, "success")                 # an owner landed it; main is green again
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    [v] = [x for x in out if x.group == "precision"]
    assert v.step == "revert-confirmed", v.reason
    assert _precision(tmp_path)["test"] == {**ZERO, "confirmed": 1, "precision": 1.0}
    verdict = json.loads(next((tmp_path / "ledger" / "verdicts").glob("*.json")).read_text())
    assert verdict["verdict"] == "confirmed" and verdict["schema"] == "qq-revert-verdict/1"
    # A verdict is written once and never asked about again.
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert not [x for x in out if x.group == "precision"]


def test_a_closed_revert_is_counted_apart_never_as_wrong(cfg, tmp_path):
    """Closed unmerged may be an innocent commit, a fix forward or a hand revert: not a verdict."""
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    p = tmp_path / "forge" / "prs" / "1.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "closed": True}))
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    [v] = [x for x in out if x.group == "precision"]
    assert v.step == "revert-closed" and "closed without landing" in v.reason
    assert _precision(tmp_path)["all"] == {**ZERO, "closed": 1, "precision": None}


def test_revert_precision_counts_still_red_twice_after_the_revert_as_wrong(cfg, tmp_path):
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=2)
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    [v] = [x for x in out if x.group == "precision"]
    assert v.step == "revert-wrong" and "still red on the revert" in v.reason
    assert _precision(tmp_path)["all"]["precision"] == 0.0


import pytest  # noqa: E402


@pytest.mark.parametrize("conclusion,attempts,step,why", [
    ("failure", 1, "test (demo)", "red once"),
    ("timed_out", 2, "test (demo)", "concluded timed_out"),
    ("startup_failure", 2, "test (demo)", "concluded startup_failure"),
    ("failure", 2, "fetch (deps)", "read as infra"),
])
def test_a_red_that_is_not_a_verdict_on_the_code_leaves_the_revert_pending(cfg, tmp_path, conclusion,
                                                                            attempts, step, why):
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, conclusion, attempts=attempts, step=step)
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert not [x for x in out if x.group == "precision" and x.step.startswith("revert-")]
    assert not (tmp_path / "ledger" / "verdicts").exists()
    from qqgarden import precision
    led = Ledger(tmp_path / "ledger")
    snap = snapshot(tmp_path, **{"xo-space": xo})
    backend = load("snapshot", path=snap, forge_dir=tmp_path / "forge")
    [j] = precision.judge_all(config.repos(cfg), backend, led, NOW, cycle.LANDED_POLL)
    assert j.verdict == "pending" and why in j.reason, j.reason


def test_a_revert_that_is_red_then_green_is_a_flake_not_a_verdict(cfg, tmp_path, monkeypatch):
    """Red then green on the revert's own commit says nothing about the culprit: pending, then
    expired, never confirmed (the gardener's own re-run must not tilt precision up)."""
    from qqgarden.backends import localforge
    monkeypatch.setattr(localforge.LocalForge, "rerun", lambda self, repo, url, failed_only=True: True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    xo["runs"].append({**xo["runs"][-1], "conclusion": "success", "attempt": 2})
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert not [x for x in out if x.group == "precision" and x.step.startswith("revert-")]
    from qqgarden import precision
    backend = load("snapshot", path=snapshot(tmp_path, **{"xo-space": xo}), forge_dir=tmp_path / "forge")
    [j] = precision.judge_all(config.repos(cfg), backend, Ledger(tmp_path / "ledger"), NOW, cycle.LANDED_POLL)
    assert j.verdict == "pending" and "a flake, not a verdict" in j.reason


def test_an_old_revert_with_no_verdict_expires(cfg, tmp_path):
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    from qqgarden import precision
    led = Ledger(tmp_path / "ledger")
    backend = load("snapshot", path=snapshot(tmp_path, **{"xo-space": xo}), forge_dir=tmp_path / "forge")
    later = NOW + cycle.LANDED_POLL + timedelta(hours=1)
    [j] = precision.judge_all(config.repos(cfg), backend, led, later, cycle.LANDED_POLL)
    assert j.verdict == "expired"
    assert precision.summary(led, later)["by_kind"]["all"] == {**ZERO, "expired": 1, "precision": None}
    # Written once: never asked about again.
    assert not precision.judge_all(config.repos(cfg), backend, led, later, cycle.LANDED_POLL)


def test_one_revert_that_cannot_be_judged_does_not_block_the_others(cfg, tmp_path, monkeypatch):
    from qqgarden import precision
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    led = Ledger(tmp_path / "ledger")
    [e] = led.entries()
    other = Entry(**{**e.__dict__, "id": e.id + "-b"})
    monkeypatch.setattr(led, "entries", lambda: [other, e])
    monkeypatch.setattr(led, "revert_links", lambda: {e.id: "local://1", other.id: "local://2"})
    calls = []

    def judge(entry, url, repo, backend):
        calls.append(entry.id)
        if entry.id == other.id:
            raise ConnectionError("502")
        return precision.Judged(entry.id, entry.repo, "confirmed", "green")
    monkeypatch.setattr(precision, "judge", judge)
    backend = load("snapshot", path=snapshot(tmp_path, **{"xo-space": xo}), forge_dir=tmp_path / "forge")
    js = precision.judge_all(config.repos(cfg), backend, led, NOW, cycle.LANDED_POLL)
    assert [j.verdict for j in js] == ["error", "confirmed"] and calls == [other.id, e.id]
    assert set(led.verdicts()) == {e.id}


def test_revert_precision_waits_for_the_reverts_own_run(cfg, tmp_path):
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    sha = _land_pr(tmp_path, xo, "success")
    xo["runs"] = [r for r in xo["runs"] if r["commit"] != sha]       # its post-submit has not reported
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert not [x for x in out if x.group == "precision"]
    assert not (tmp_path / "ledger" / "verdicts").exists()
    assert _precision(tmp_path)["all"]["pending"] == 1


def test_no_precision_summary_before_the_first_revert(cfg, tmp_path):
    from qqgarden import precision
    led = Ledger(tmp_path / "ledger")
    assert precision.write_summary(led, NOW) is False and not (tmp_path / "ledger").exists()
    assert precision.summary(led, NOW)["by_kind"]["all"]["precision"] is None


def test_a_first_red_on_the_revert_asks_once_for_a_re_run(cfg, tmp_path, monkeypatch):
    """Nothing else re-runs a landed revert's run: without this a wrong revert never gets its
    second red and precision drifts to 100 %."""
    from qqgarden.backends import localforge
    asked = []
    monkeypatch.setattr(localforge.LocalForge, "rerun",
                        lambda self, repo, url, failed_only=True: asked.append((url, failed_only)) or True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert asked == [("https://example.invalid/xo-space/runs/300", True)]
    # The re-run came back red too: now it is judged wrong, and nothing more is asked.
    xo["runs"].append({**xo["runs"][-1], "attempt": 2})
    xo["attempt_failed_steps"]["https://example.invalid/xo-space/runs/300"]["2"] = ["test (demo)"]
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    [v] = [x for x in out if x.group == "precision"]
    assert v.step == "revert-wrong" and len(asked) == 1


def test_a_red_past_its_first_attempt_is_not_re_run_again(cfg, tmp_path, monkeypatch):
    from qqgarden.backends import localforge
    asked = []
    monkeypatch.setattr(localforge.LocalForge, "rerun",
                        lambda self, repo, url, failed_only=True: asked.append(url) or True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    xo["runs"].append({**xo["runs"][-1], "conclusion": "cancelled", "attempt": 2})
    xo["runs"].append({**xo["runs"][-1], "conclusion": "failure", "attempt": 3})
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert asked == []


def test_an_infra_red_and_a_test_red_are_not_wrong(cfg, tmp_path):
    """Both red attempts must fail at a build or test step: a fetch outage on one is no verdict."""
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=2)
    url = "https://example.invalid/xo-space/runs/300"
    xo["attempt_failed_steps"][url] = {"1": ["fetch (deps)"], "2": ["test (demo)"]}
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert not [x for x in out if x.group == "precision" and x.step.startswith("revert-")]
    assert not (tmp_path / "ledger" / "verdicts").exists()


@pytest.mark.parametrize("rerun,why", [
    (lambda self, repo, url, failed_only=True: False, "refused: the forge said no"),
    (lambda self, repo, url, failed_only=True: (_ for _ in ()).throw(ConnectionError("502")),
     "refused: ConnectionError"),
])
def test_a_refused_re_run_is_reported(cfg, tmp_path, monkeypatch, rerun, why):
    from qqgarden.backends import localforge
    monkeypatch.setattr(localforge.LocalForge, "rerun", rerun)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    [o] = [x for x in out if x.group == "precision"]
    assert o.step == "rerun-refused" and o.reason.endswith(why), o.reason


def test_an_asked_re_run_is_reported(cfg, tmp_path, monkeypatch):
    from qqgarden.backends import localforge
    monkeypatch.setattr(localforge.LocalForge, "rerun", lambda self, repo, url, failed_only=True: True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert [x.step for x in out if x.group == "precision"] == ["rerun-asked"]


def test_a_second_attempt_is_never_re_run(cfg, tmp_path, monkeypatch):
    from qqgarden.backends import localforge
    asked = []
    monkeypatch.setattr(localforge.LocalForge, "rerun",
                        lambda self, repo, url, failed_only=True: asked.append(url) or True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    # Attempt 1 was cancelled and attempt 2 is red: one red attempt, but past the first, so the
    # gardener asks nothing (`attempt == 1`, not `<= 2`).
    xo["runs"][-1]["conclusion"] = "cancelled"
    xo["runs"].append({**xo["runs"][-1], "conclusion": "failure", "attempt": 2})
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert asked == [] and not [x for x in out if x.group == "precision"]


def test_a_dry_run_judges_nothing_and_asks_for_nothing(cfg, tmp_path, monkeypatch):
    from qqgarden.backends import localforge
    asked = []
    monkeypatch.setattr(localforge.LocalForge, "rerun",
                        lambda self, repo, url, failed_only=True: asked.append(url) or True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, dry_run=True, precision=True)
    assert asked == [] and not [x for x in out if x.group == "precision"]


def test_a_run_green_on_an_earlier_attempt_is_never_wrong(cfg, tmp_path):
    """Green, then red twice on the same run: the revert built green once, so it is no verdict."""
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=3)
    xo["runs"][-3]["conclusion"] = "success"
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    assert not [x for x in out if x.group == "precision"]
    assert not (tmp_path / "ledger" / "verdicts").exists()


def test_no_identity_asks_nothing_and_says_so(cfg, tmp_path, monkeypatch):
    from qqgarden.backends import localforge
    asked = []
    monkeypatch.setattr(localforge.LocalForge, "rerun",
                        lambda self, repo, url, failed_only=True: asked.append(url) or True)
    xo = build(tmp_path, step="test (demo)")
    run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path)
    _land_pr(tmp_path, xo, "failure", attempts=1)
    monkeypatch.setattr(localforge.LocalForge, "identity_problem", lambda self: "no bot identity")
    out = run_cycle(cfg, snapshot(tmp_path, **{"xo-space": xo}), tmp_path, precision=True)
    [o] = [x for x in out if x.group == "precision"]
    assert asked == [] and o.step == "rerun-refused" and o.reason.endswith("refused: no bot identity")
