"""Explain: Copilot explains a review comment in the background, with a model of its own, and the answer is kept."""
import json
import os
import subprocess

import pytest

import copilot_review
import explainer
import history
import pr_reviewer as m
from conftest import NOW, key, load, make_pr, write_explanation

RELEASE_CHECKOUT = explainer.release_checkout  # the real one, for the tests that count users of a checkout
COMMENT = {"id": 0, "severity": "MUST-FIX", "title": "A sale price of 0 falls back to the full price",
           "path": "src/cart/total.ts", "line": 15, "body": "Use `??` instead of `||`.", "source": "code",
           "edited": False}


class FakeProc:
    def __init__(self, pid=4242):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code


ANSWER = "**What's wrong**: 0 counts as missing."


@pytest.fixture
def released(monkeypatch):
    """The review folders whose checkout an explanation let go of, once per release."""
    calls = []
    monkeypatch.setattr(explainer, "release_checkout", lambda workdir, remove=True: calls.append(workdir))
    return calls


@pytest.fixture
def review(app, monkeypatch, released):
    """A finished review of acme/web#1, its Copilot stubbed: started (FakeProc) is filled as explanations start;
    each spends 0.8 AI credits."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "abc", "started": NOW, "comments": 1,
                                     "credits": {"total": 1.0, "agents": []}}
    workdir = m.review_dir(key(1))
    os.makedirs(workdir)
    started = []
    monkeypatch.setattr(explainer, "acquire_checkout", lambda *args: None)

    def start(key, workdir, cid, session_id, comment, **options):
        started.append(dict(options, cid=cid))
        return FakeProc()

    monkeypatch.setattr(explainer, "start", start)
    monkeypatch.setattr(copilot_review, "credits", lambda files, session: {
        "total": 0.8, "agents": [("Orchestrator", 0.8)], "tokens": 5000, "models": [("claude-opus-5.5", 0.8)]})
    monkeypatch.setattr(copilot_review, "credits_so_far", lambda session: 0.3)
    return started


def finish(app, text=ANSWER, cid="0", events=None):
    """Copilot exits, its last message this text, or with these log events."""
    write_explanation(m.review_dir(key(1)), cid, text, events=events)
    app.explain_procs[(key(1), cid)].code = 0
    app._check_explains()


def test_an_explanation_runs_with_the_settings_and_is_kept(app, review, monkeypatch):
    app.config.update(copilot_model="claude-sonnet-5.5", explain_model="claude-opus-5.5", explain_effort="high",
                      explain_context="long_context")
    comment = dict(COMMENT)
    assert app.explanation(key(1), "s", comment)["status"] is None
    assert app.explain(key(1), "s", comment) is None
    assert review == [{"cid": "0", "model": "claude-opus-5.5", "effort": "high", "context": "long_context",
                       "rechecked": None, "sources": m.ReviewWindow.SOURCES}]
    info = app.explanation(key(1), "s", comment)
    assert info["status"] == "running" and info["meta"].startswith("claude-opus-5.5 · high effort · 0:0")
    assert info["meta"].endswith(" · 0.3 AIC")  # so far
    assert app.explain(key(1), "s", comment) is None  # clicked again while it runs: nothing new starts
    assert len(review) == 1

    monkeypatch.setattr(m.time, "time", lambda: NOW + 42)
    app.state["reviews"][key(1)]["explains"]["0"]["started"] = NOW
    finish(app)
    info = app.explanation(key(1), "s", comment)
    assert info["status"] == "done" and info["text"].startswith("**What's wrong**")
    assert info["meta"] == "claude-opus-5.5 · high effort · took 42s · 0.8 AIC"
    assert not info["stale"]
    logged = [e for e in history.load(m.history_path()) if e["event"] == "explain"]
    assert [(e["status"], e["credits"], e["model"], e["agents"]) for e in logged] == [
        ("done", 0.8, "claude-opus-5.5", [["Explanations", 0.8]])]
    assert app._month_spent() == 0.8  # counts towards the budget

    app.explain_texts.clear()  # e.g. after a restart: read from the review folder again
    assert m.load_state()["reviews"][key(1)]["explains"]["0"]["status"] == "done"
    assert app.explanation(key(1), "s", comment)["text"].startswith("**What's wrong**")


def test_an_explanation_of_a_comment_edited_since_is_stale(app, review):
    comment = dict(COMMENT)
    app.explain(key(1), "s", comment)
    finish(app)
    comment["body"] = "Use the nullish coalescing operator."
    assert app.explanation(key(1), "s", comment)["stale"]


def test_a_failed_explanation_says_why(app, review):
    app.explain(key(1), "s", dict(COMMENT))
    finish(app, events=[{"type": "session.error", "data": {"message": "You've hit your rate limit."}}])
    info = app.explanation(key(1), "s", COMMENT)
    assert info["status"] == "failed"
    assert info["error"] == "Copilot stopped without an answer: You've hit your rate limit."
    assert info["meta"].endswith(" · 0.8 AIC")  # what it spent before it failed

    app.explain(key(1), "s", dict(COMMENT))  # Explain again
    finish(app, events=[{"type": "assistant.message", "data": {"content": "Reading…", "toolRequests": [{}]}}])
    assert app.explanation(key(1), "s", COMMENT)["error"] == "Copilot stopped without an answer."  # killed meanwhile


def test_copilot_not_installed(app, review, monkeypatch):
    def start(*args, **kwargs):
        raise RuntimeError("Copilot CLI not found")

    monkeypatch.setattr(explainer, "start", start)
    app.explain(key(1), "s", dict(COMMENT))
    info = app.explanation(key(1), "s", COMMENT)
    assert info["status"] == "failed" and info["error"] == "Copilot CLI not found"


def test_no_explanation_over_budget(app, review):
    app.config["monthly_budget"] = 10
    history.append(m.history_path(), {"event": "review", "key": key(2), "status": "done", "credits": 10})
    assert app.explain(key(1), "s", dict(COMMENT)) == "The monthly AI credit budget is used up."
    assert review == [] and app.explanation(key(1), "s", COMMENT)["status"] is None


def test_stop(app, review, monkeypatch):
    stopped = []
    monkeypatch.setattr(copilot_review, "stop", stopped.append)
    app.explain(key(1), "s", dict(COMMENT))
    app.stop_explain(key(1), "s", COMMENT)
    assert stopped == [4242]
    assert app.explanation(key(1), "s", COMMENT)["error"] == "Stopped."
    logged = [e for e in history.load(m.history_path()) if e["event"] == "explain"]
    assert [(e["status"], e["credits"]) for e in logged] == [("stopped", 0.3)]  # what it spent so far


def test_discarding_the_review_stops_its_explanations(app, review, released, monkeypatch):
    stopped = []
    monkeypatch.setattr(copilot_review, "stop", stopped.append)
    app.explain(key(1), "s", dict(COMMENT))
    app._drop_review(key(1))
    assert stopped == [4242]
    assert released == [m.review_dir(key(1))]  # its checkout isn't counted as in use any more
    assert [e["status"] for e in history.load(m.history_path()) if e["event"] == "explain"] == ["stopped"]


class Deferred:
    """threading.Thread that runs its target only when the test says so."""
    waiting = []

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        Deferred.waiting.append(self)

    @classmethod
    def run_all(cls):
        while cls.waiting:
            thread = cls.waiting.pop(0)
            thread.target(*thread.args)


def test_discarding_the_review_while_an_explanation_starts(app, review, released, monkeypatch):
    stopped = []
    monkeypatch.setattr(copilot_review, "stop", stopped.append)
    monkeypatch.setattr(m.threading, "Thread", Deferred)
    app.explain(key(1), "s", dict(COMMENT))  # preparing: checking out the code
    app._drop_review(key(1))
    assert stopped == [] and released == []
    Deferred.run_all()  # Copilot starts after all, for a review that's gone
    assert stopped == [4242]
    assert released == [m.review_dir(key(1))]


def test_explanations_running_through_a_restart_share_the_checkout(app, review, monkeypatch):
    monkeypatch.setattr(explainer, "release_checkout", RELEASE_CHECKOUT)
    monkeypatch.setattr(explainer, "_checkout_users", {})
    workdir = m.review_dir(key(1))
    os.makedirs(os.path.join(workdir, "checkout"))
    app.state["reviews"][key(1)]["explains"] = {
        cid: {"status": "running", "pid": pid, "session": f"s{cid}", "started": NOW, "model": None,
              "effort": "medium", "context": "default", "hash": ""} for cid, pid in (("0", 1001), ("1", 1002))}
    app._save_state()
    again = m.PRReviewerApp()  # the app restarted while both ran
    again._render = lambda: None
    alive = {1001: False, 1002: True}
    monkeypatch.setattr(copilot_review, "alive", lambda pid: alive[pid])
    again._check_explains()  # the first one is done
    assert os.path.isdir(os.path.join(workdir, "checkout"))  # the second one still reads it
    alive[1002] = False
    again._check_explains()
    assert not os.path.exists(os.path.join(workdir, "checkout"))


def test_an_explanation_cut_off_by_a_restart_turns_failed(app, review):
    app.state["reviews"][key(1)]["explains"] = {"0": {"status": "preparing", "started": NOW, "model": None,
                                                      "effort": "medium", "context": "default", "hash": ""}}
    app._save_state()
    again = m.PRReviewerApp()
    entry = again.state["reviews"][key(1)]["explains"]["0"]
    assert entry["status"] == "failed" and entry["error"].startswith("Interrupted")


def test_comment_ids_outlast_edits_and_resorting(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"summary": "", "comments": [
        {"severity": "NITPICK", "title": "a", "body": "a"},
        {"severity": "MUST-FIX", "title": "b", "body": "b"},
    ]}))
    result = copilot_review.read_result(str(tmp_path))
    assert [(c["title"], c["id"]) for c in result["comments"]] == [("b", 1), ("a", 0)]  # sorted by level
    result["comments"][1]["severity"] = "MUST-FIX"  # edited: now it sorts differently
    copilot_review.save_result(str(tmp_path), result)
    again = copilot_review.read_result(str(tmp_path))
    assert {c["title"]: c["id"] for c in again["comments"]} == {"a": 0, "b": 1}


def test_config_defaults_and_bad_values(app):
    m.save_config({"repos": [], "explain_model": "", "explain_effort": "huge", "claude_model": "opus",
                   "claude_effort": "high", "claude_context": "200k", "claude_account": "~/.claude-personal"})
    config = m.load_config()
    assert (config["explain_effort"], config["explain_context"]) == ("medium", "default")
    assert "explain_model" not in config  # Copilot's default
    assert not [name for name in config if name.startswith("claude_")]  # from when Claude Code explained
    app.set_model("gpt-6.2-sol", "explain_model")
    assert m.load_config()["explain_model"] == "gpt-6.2-sol" and "copilot_model" not in m.load_config()
    app.set_model(None, "explain_model")
    assert "explain_model" not in m.load_config()


# --- explainer -------------------------------------------------------------

def test_copilot_explains_locked_down_without_subagents(tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(copilot_review, "find_copilot", lambda: "/bin/copilot")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: runs.append((cmd, kw)) or FakeProc())

    explainer.start(key(1), str(tmp_path), "3", "sess-1", COMMENT, sources={"code": "Technical correctness"})
    cmd, kw = runs[-1]
    assert "--sandbox" in cmd and "--no-ask-user" in cmd and cmd[cmd.index("--session-id") + 1] == "sess-1"
    assert "--add-dir" not in cmd and not (tmp_path / "explain" / "3" / "copilot").exists()  # no subagents
    assert not [a for a in cmd if a.startswith("--allow-tool=write")]  # its answer is its last message
    assert "--deny-tool=shell(git push)" in cmd and "--allow-tool=shell(cat)" in cmd
    assert "--model" not in cmd and "--reasoning-effort" not in cmd and "--context" not in cmd  # Copilot's own
    assert kw["cwd"] == str(tmp_path)  # the review folder, not the checkout
    assert (tmp_path / "explain" / "3" / "copilot.log").exists()  # where its answer goes
    prompt = cmd[cmd.index("-p") + 1]
    assert "[MUST-FIX] A sale price of 0 falls back to the full price\nFile: src/cart/total.ts, line 15\n" \
           "Raised by: the Technical correctness check\n\nUse `??` instead of `||`." in prompt
    assert "acme/web#1" in prompt and "{{" not in prompt and "<reviewer-reason>" not in prompt

    explainer.start(key(1), str(tmp_path), "3", "sess-2", COMMENT,
                    rechecked={"concern": "Overstated.", "reason": "It holds."})
    prompt = runs[-1][0][runs[-1][0].index("-p") + 1]
    assert "The concern: Overstated." in prompt and "<reviewer-reason>\nIt holds.\n</reviewer-reason>" in prompt

    explainer.start(key(1), str(tmp_path), "3", "sess-3", COMMENT, model="claude-opus-5.5", effort="high",
                    context="long_context")
    cmd, _ = runs[-1]
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5.5" and cmd[cmd.index("--reasoning-effort") + 1] == "high"
    assert cmd[cmd.index("--context") + 1] == "long_context"


def test_the_answer_is_the_last_message_of_the_run(tmp_path):
    workdir = str(tmp_path)
    write_explanation(workdir, "0", "Final.\n\nVerdict: correct", model="gpt-6.2-sol", events=[
        {"type": "assistant.message", "data": {"content": "Let me look.", "toolRequests": [{"name": "view"}]}},
        {"type": "assistant.message", "data": {"content": "Final.\n\nVerdict: correct", "model": "gpt-6.2-sol"}},
        {"type": "assistant.message", "agentId": "a1", "data": {"content": "A subagent's report."}},
        {"type": "assistant.message", "data": {"content": "", "model": "gpt-6.2-sol"}},
    ])
    answer = explainer.read(workdir, "0")
    assert (answer["text"], answer["verdict"], answer["model"]) == ("Final.", "correct", "gpt-6.2-sol")
    with pytest.raises(RuntimeError, match="gone"):
        explainer.read(workdir, "1")


def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_the_checkout_is_made_from_the_clone_and_removed_after_the_last_explanation(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    git("init", "-q", cwd=clone)
    (clone / "total.ts").write_text("const price = item.salePrice || item.price;\n")
    (tmp_path / "secret").write_text("not the PR's\n")
    (clone / "link").symlink_to(tmp_path / "secret")  # a PR can add a link to anywhere
    git("add", ".", cwd=clone)
    git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "c", cwd=clone)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=clone, capture_output=True, text=True).stdout.strip()
    workdir = str(tmp_path / "review")
    os.makedirs(workdir)

    explainer.acquire_checkout(workdir, str(clone), head)
    explainer.acquire_checkout(workdir, str(clone), head)  # a second explanation at the same time
    assert (tmp_path / "review" / "checkout" / "total.ts").exists()
    link = tmp_path / "review" / "checkout" / "link"
    assert not link.is_symlink() and link.read_text() == str(tmp_path / "secret")  # its target, as text
    explainer.release_checkout(workdir)
    assert (tmp_path / "review" / "checkout").exists()  # the other one still reads it
    explainer.release_checkout(workdir)
    assert not (tmp_path / "review" / "checkout").exists()

    with pytest.raises(RuntimeError, match="gone from the repo's local clone"):
        explainer.acquire_checkout(workdir, str(clone), "0" * 40)
    assert workdir not in explainer._checkout_users
