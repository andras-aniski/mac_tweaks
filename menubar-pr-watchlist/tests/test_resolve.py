"""Resolve: rebasing my conflicting PR onto its base, with Claude resolving the conflicts, then pushing with a lease.

The git side runs on real repos in a scratch folder: a bare repo stands in for GitHub, Claude is stubbed."""
import os
import subprocess

import pytest

import pr_watchlist as m
import resolve
from conftest import KEY, load, make_pr

REFS = {"title": "Add login", "head": "login", "base": "main", "head_repo": "acme/web", "base_repo": "acme/web"}


@pytest.mark.parametrize("pr, ok", [
    (make_pr(mergeable="CONFLICTING", mine=True), True),
    (make_pr(mergeable="CONFLICTING"), False),  # someone else's
    (make_pr(mergeable="MERGEABLE", mine=True), False),
    (make_pr(mergeable="CONFLICTING", mine=True, head_repo=None), False),  # branch deleted
    (make_pr(state="CLOSED", mergeable="CONFLICTING", mine=True), False),
])
def test_resolve_refs(pr, ok):
    assert (m.resolve_refs(pr) == REFS) if ok else m.resolve_refs(pr) is None


@pytest.fixture
def started(app, monkeypatch):
    """The app with Resolve clicked on a conflicting PR of mine; the worker doesn't run."""
    monkeypatch.setattr(m.threading, "Thread", lambda target, args, daemon: type("T", (), {"start": lambda s: None})())
    load(app, make_pr(mergeable="CONFLICTING", mine=True))
    app.resolve_pr(KEY)
    return app


def test_resolve_marks_the_pr_until_done(started, notes):
    assert started.resolving == {KEY}
    started._resolved(KEY, "Kept both imports.", "bbb222", None)
    assert not started.resolving and started.pushed == {KEY: "bbb222"}
    assert notes == ["login: rebased and pushed"]


def test_failed_resolve_leaves_the_button(started, notes):
    started._resolved(KEY, None, None, "Claude didn't finish the rebase.")
    assert not started.resolving and not started.pushed
    assert started.info[KEY]["resolve"] == REFS
    assert notes == ["login: couldn't resolve the conflicts"]


def test_no_second_resolve_until_github_checked_the_push(started):
    started._resolved(KEY, "ok", "bbb222", None)
    # right after the push GitHub doesn't know the mergeability yet: the old conflict state is kept
    load(started, make_pr(mergeable="UNKNOWN", merge_state="UNKNOWN", mine=True, head="bbb222"))
    assert started.pushed == {KEY: "bbb222"}
    started.resolve_pr(KEY)
    assert not started.resolving
    # once GitHub has checked it, Resolve is offered again if it still conflicts
    load(started, make_pr(mergeable="CONFLICTING", mine=True, head="bbb222"))
    assert not started.pushed and started.info[KEY]["resolve"] == REFS


# --- git -----------------------------------------------------------------------

@pytest.fixture
def remote(tmp_path, monkeypatch):
    """A bare repo standing in for acme/web on GitHub: main, and the PR's branch login off its first commit."""
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("[user]\n\tname = Test\n\temail = test@example.com\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    bare = tmp_path / "remote.git"
    monkeypatch.setattr(resolve, "repo_url", lambda name: str(bare))
    work = tmp_path / "seed"
    run("init", "--quiet", "--bare", str(bare))
    run("clone", "--quiet", str(bare), str(work))
    commit(work, "app.py", "import os\n", "start")
    run("push", "--quiet", "origin", "main", cwd=work)
    run("checkout", "--quiet", "-b", "login", cwd=work)
    commit(work, "app.py", "import os\nimport login\n", "add login")
    run("push", "--quiet", "origin", "login", cwd=work)
    run("checkout", "--quiet", "main", cwd=work)
    return bare, work


def run(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def commit(work, name, text, message):
    (work / name).write_text(text)
    run("add", name, cwd=work)
    run("commit", "--quiet", "-m", message, cwd=work)


def advance_main(remote, text):
    bare, work = remote
    commit(work, "app.py", text, "main moves on")
    run("push", "--quiet", "origin", "main", cwd=work)


def show(bare, ref, path="app.py"):
    return run("show", f"{ref}:{path}", cwd=bare)


def fake_claude(monkeypatch, *resolutions, also=None, stage=True):
    """Claude stubbed: at each stop writes the next of `resolutions` to app.py and stages it, or gives up, leaving
    the markers in, when it's None. It doesn't continue the rebase: the app does."""
    calls = []
    left = list(resolutions)

    def claude(prompt, cwd, log_path):
        calls.append(prompt)
        if also:
            also()
        resolution = left.pop(0)
        if resolution is None:
            return "Not sure which import to keep."
        with open(os.path.join(cwd, "app.py"), "w") as f:
            f.write(resolution)
        if stage:
            run("add", "app.py", cwd=cwd)
        return "app.py: kept both imports."

    monkeypatch.setattr(resolve, "run_claude", claude)
    return calls


def test_conflict_resolved_and_pushed(remote, tmp_path, monkeypatch):
    bare, _ = remote
    advance_main(remote, "import os\nimport sys\n")
    calls = fake_claude(monkeypatch, "import os\nimport sys\nimport login\n")
    summary, head = resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert len(calls) == 1 and summary == "app.py: kept both imports."
    assert "commit 1 of 1" in calls[0] and "- `app.py`" in calls[0]
    assert run("rev-parse", "login", cwd=bare) == head
    assert show(bare, "login") == "import os\nimport sys\nimport login"
    assert run("rev-parse", "login~1", cwd=bare) == run("rev-parse", "main", cwd=bare)
    assert not os.listdir(tmp_path / "work" / "worktrees")


def test_clean_rebase_pushes_without_claude(remote, tmp_path, monkeypatch):
    bare, work = remote
    commit(work, "other.py", "x = 1\n", "unrelated")
    run("push", "--quiet", "origin", "main", cwd=work)
    calls = fake_claude(monkeypatch, "unused")
    summary, head = resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert not calls and head == run("rev-parse", "login", cwd=bare)
    assert show(bare, "login", "other.py") == "x = 1"


def test_claude_giving_up_pushes_nothing(remote, tmp_path, monkeypatch):
    bare, _ = remote
    advance_main(remote, "import os\nimport sys\n")
    before = run("rev-parse", "login", cwd=bare)
    fake_claude(monkeypatch, None)
    with pytest.raises(RuntimeError, match="left conflicts in app.py. Not sure"):
        resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert run("rev-parse", "login", cwd=bare) == before


def test_lease_keeps_a_push_made_meanwhile(remote, tmp_path, monkeypatch):
    bare, work = remote
    advance_main(remote, "import os\nimport sys\n")

    def someone_pushes():
        run("checkout", "--quiet", "login", cwd=work)
        commit(work, "notes.md", "wip\n", "pushed from another machine")
        run("push", "--quiet", "origin", "login", cwd=work)

    fake_claude(monkeypatch, "import os\nimport sys\nimport login\n", also=someone_pushes)
    with pytest.raises(RuntimeError, match="git push failed"):
        resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert run("log", "-1", "--format=%s", "login", cwd=bare) == "pushed from another machine"


def test_conflict_markers_left_push_nothing(remote, tmp_path, monkeypatch):
    bare, _ = remote
    advance_main(remote, "import os\nimport sys\n")
    before = run("rev-parse", "login", cwd=bare)
    fake_claude(monkeypatch, "import os\n<<<<<<< HEAD\nimport sys\n=======\nimport login\n>>>>>>> add login\n")
    with pytest.raises(RuntimeError, match="left conflicts in app.py"):
        resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert run("rev-parse", "login", cwd=bare) == before


def test_each_conflicting_commit_gets_its_own_run(remote, tmp_path, monkeypatch):
    bare, work = remote
    run("checkout", "--quiet", "login", cwd=work)
    commit(work, "app.py", "import pathlib\nimport login\n", "use pathlib")  # next to main's change too
    run("push", "--quiet", "origin", "login", cwd=work)
    run("checkout", "--quiet", "main", cwd=work)
    advance_main(remote, "import os\nimport sys\n")
    calls = fake_claude(monkeypatch, "import os\nimport sys\nimport login\n",
                        "import pathlib\nimport sys\nimport login\n")
    summary, head = resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert ["commit 1 of 2" in calls[0], "commit 2 of 2" in calls[1]] == [True, True]
    assert run("log", "--format=%s", "-3", "login", cwd=bare).splitlines() == ["use pathlib", "add login",
                                                                              "main moves on"]
    assert show(bare, "login") == "import pathlib\nimport sys\nimport login"


def test_resolution_claude_didnt_stage_is_used(remote, tmp_path, monkeypatch):
    bare, _ = remote
    advance_main(remote, "import os\nimport sys\n")
    fake_claude(monkeypatch, "import os\nimport sys\nimport login\n", stage=False)
    resolve.resolve(KEY, REFS, "token", str(tmp_path / "work"))
    assert show(bare, "login") == "import os\nimport sys\nimport login"
