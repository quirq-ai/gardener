import subprocess

import pytest

from qqgarden import backends, git
from qqgarden.backends import github
from qqgarden.config import Repo
from qqgarden.errors import GardenerError

REPO = Repo(name="demo", source="github.com/quirq-ai/demo", default_branch="main",
            postsubmit=("demo-postsubmit",), timeout_minutes=30)


def test_unknown_backend():
    with pytest.raises(GardenerError, match="no gardener backend 'nope'"):
        backends.load("nope")


def test_github_runs_parse(monkeypatch):
    b = github.Backend(token="")
    seen = []

    def fake_get(path):
        seen.append(path)
        own = {"event": "push", "path": ".github/workflows/qq-demo-postsubmit.yml",
               "head_repository": {"full_name": "quirq-ai/demo"}, "head_branch": "main"}
        return {"workflow_runs": [
            {**own, "id": 7, "head_sha": "a" * 40, "status": "completed", "conclusion": "failure",
             "run_attempt": 2, "html_url": "https://github.com/x/runs/7", "updated_at": "2026-10-04T10:00:00Z"},
            {**own, "id": 8, "head_sha": "b" * 40, "status": "in_progress", "conclusion": None,
             "html_url": "https://github.com/x/runs/8", "updated_at": "2026-10-04T10:01:00Z"},
            # none of these is the builder: a fork, another event, another workflow file
            {**own, "id": 9, "head_sha": "c" * 40, "status": "completed", "conclusion": "failure",
             "head_repository": {"full_name": "someone/demo"}},
            {**own, "id": 10, "head_sha": "c" * 40, "status": "completed", "conclusion": "failure",
             "event": "pull_request"},
            {**own, "id": 11, "head_sha": "c" * 40, "status": "completed", "conclusion": "failure",
             "path": ".github/workflows/other.yml"},
            {**own, "id": 12, "head_sha": "c" * 40, "status": "completed", "conclusion": "failure",
             "head_branch": "topic"},
        ]}
    monkeypatch.setattr(b, "_get", fake_get)
    runs, note = b.runs(REPO, "demo-postsubmit")
    assert note == ""
    assert "/repos/quirq-ai/demo/actions/workflows/qq-demo-postsubmit.yml/runs?" in seen[0]
    assert "event=push" in seen[0] and "branch=main" in seen[0]
    assert [(r.commit[0], r.state.value, r.attempt) for r in runs] == [("a", "red", 2), ("b", "pending", 1)]
    assert runs[1].finished_at == ""


def test_github_undelivered_workflow_is_a_note(monkeypatch):
    b = github.Backend(token="")
    monkeypatch.setattr(b, "_get", lambda path: None)
    runs, note = b.runs(REPO, "demo-postsubmit")
    assert runs == [] and "has not been delivered" in note


def test_first_parent_skips_merged_branch_commits(tmp_path):
    def g(*a):
        subprocess.run(["git", *a], cwd=tmp_path, check=True, capture_output=True)
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.invalid")
    g("config", "user.name", "t")
    g("commit", "-q", "--allow-empty", "-m", "one")
    g("checkout", "-q", "-b", "side")
    g("commit", "-q", "--allow-empty", "-m", "side work")
    g("checkout", "-q", "main")
    g("commit", "-q", "--allow-empty", "-m", "two")
    g("merge", "-q", "--no-ff", "side", "-m", "merge side")
    titles = [c.title for c in git.first_parent(tmp_path, "main", 10)]
    assert titles == ["merge side", "two", "one"]


def test_github_lands_a_revert_only_at_its_own_commit(monkeypatch):
    b = github.Backend(token="", write_token="t")
    sent = []

    def fake_send(method, path, token, body=None):
        sent.append((method, path, body))
        return {"node_id": "PR_1", "head": {"sha": "a" * 40}} if method == "GET" else {}
    monkeypatch.setattr(b, "_send", fake_send)
    url = "https://github.com/quirq-ai/demo/pull/7"
    with pytest.raises(GardenerError, match="no longer the revert commit"):
        b.queue_land(REPO, url, "b" * 40)                 # someone pushed to the revert branch
    assert [m for m, _, _ in sent] == ["GET"]
    b.queue_land(REPO, url, "a" * 40)
    method, path, body = sent[-1]
    assert (method, path) == ("POST", "/graphql") and "expectedHeadOid" in body["query"]
    assert body["variables"] == {"id": "PR_1", "head": "a" * 40}


def test_github_reruns_failed_jobs_of_a_red_and_all_of_a_green(monkeypatch):
    b = github.Backend(token="", write_token="t")
    sent = []
    monkeypatch.setattr(b, "_send", lambda method, path, token, body=None: sent.append(path))
    run = "https://github.com/quirq-ai/demo/actions/runs/42"
    assert b.rerun(REPO, run, failed_only=True) and b.rerun(REPO, run, failed_only=False)
    assert sent == ["/repos/quirq-ai/demo/actions/runs/42/rerun-failed-jobs",
                    "/repos/quirq-ai/demo/actions/runs/42/rerun"]
    assert not b.rerun(REPO, "https://example.invalid/not-a-run")


def test_github_reads_every_attempt(monkeypatch):
    b = github.Backend(token="")
    got = {1: "failure", 2: "success"}
    monkeypatch.setattr(b, "_get", lambda path: {"conclusion": got[int(path.rsplit("/", 1)[1])],
                                                 "run_started_at": f"t{path.rsplit('/', 1)[1]}"})
    assert b.attempts(REPO, "https://github.com/quirq-ai/demo/actions/runs/42", 2) == [
        ("failure", "t1"), ("success", "t2")]


def test_github_rerun_in_progress_keeps_its_last_verdict(monkeypatch):
    from qqgarden.model import BuilderRun, RunState
    b = github.Backend(token="")
    monkeypatch.setattr(b, "_get", lambda path: {"conclusion": "failure", "run_started_at": "t"})
    run = BuilderRun("demo-postsubmit", "c" * 40, "in_progress", "", "42", 2,
                     "https://github.com/quirq-ai/demo/actions/runs/42")
    assert b._with_prior(REPO, run).state is RunState.RED


def test_github_attempt_failed_steps_reads_that_attempt(monkeypatch):
    b = github.Backend(token="")
    seen = []
    docs = {
        1: {"jobs": [{"status": "completed", "steps": [{"name": "build (x)", "conclusion": "failure"},
                                                      {"name": "test (y)", "conclusion": "skipped"}]}]},
        2: {"jobs": [{"status": "in_progress", "steps": [{"name": "build (x)", "conclusion": "failure"}]}]},
        3: {"jobs": [{"status": "completed", "steps": [{"name": "build (x)", "conclusion": "success"}]}]},
        5: {"total_count": 101, "jobs": [{"status": "completed", "steps": [{"name": "build (x)", "conclusion": "success"}]}]},
    }

    def fake_get(path):
        seen.append(path)
        return docs.get(int(path.split("/attempts/")[1].split("/")[0]))

    monkeypatch.setattr(b, "_get", fake_get)
    url = "https://github.com/quirq-ai/demo/actions/runs/7"
    assert b.attempt_failed_steps(REPO, url, 1) == ["build (x)"]
    assert seen == ["/repos/quirq-ai/demo/actions/runs/7/attempts/1/jobs?per_page=100"]
    assert b.attempt_failed_steps(REPO, url, 2) is None          # still running
    assert b.attempt_failed_steps(REPO, url, 3) == []            # complete and green
    assert b.attempt_failed_steps(REPO, url, 4) is None          # no such attempt
    assert b.attempt_failed_steps(REPO, url, 5) is None          # more jobs than one page
    assert b.attempt_failed_steps(REPO, "not a run", 1) is None


@pytest.mark.parametrize("pr,closed", [
    ({"state": "closed", "merged_at": None}, True),
    ({"state": "closed", "merged_at": "2026-12-28T10:00:00Z"}, False),   # merged: landed, not closed
    ({"state": "open", "merged_at": None}, False),
])
def test_closed_unmerged_is_only_a_pr_closed_without_merging(monkeypatch, pr, closed):
    b = github.Backend(token="")
    monkeypatch.setattr(b, "_get", lambda path: pr)
    assert b.closed_unmerged(REPO, "https://github.com/quirq-ai/xo-space/pull/7") is closed
