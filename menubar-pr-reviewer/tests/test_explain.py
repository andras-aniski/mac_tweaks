"""Explain: Claude explains a review comment in the background, on my subscription, and the answer is kept."""
import json
import os
import subprocess

import pytest

import claude_explain
import copilot_review
import pr_reviewer as m
from conftest import NOW, key, load, make_pr

RELEASE_CHECKOUT = claude_explain.release_checkout  # the real one, for the tests that count users of a checkout
COMMENT = {"id": 0, "severity": "MUST-FIX", "title": "A sale price of 0 falls back to the full price",
           "path": "src/cart/total.ts", "line": 15, "body": "Use `??` instead of `||`.", "source": "code",
           "edited": False}


class FakeProc:
    def __init__(self, pid=4242):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code


def answer(text="**What's wrong**: 0 counts as missing.", **extra):
    return {"type": "result", "subtype": "success", "is_error": False, "result": text, "duration_ms": 41800,
            "modelUsage": {"claude-haiku-5-5": {"outputTokens": 20}, "claude-sonnet-5-5": {"outputTokens": 900}},
            **extra}


@pytest.fixture
def released(monkeypatch):
    """The review folders whose checkout an explanation let go of, once per release."""
    calls = []
    monkeypatch.setattr(claude_explain, "release_checkout", lambda workdir, remove=True: calls.append(workdir))
    return calls


@pytest.fixture
def review(app, monkeypatch, released):
    """A finished review of acme/web#1, its Claude stubbed: started (FakeProc) is filled as explanations start."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "abc", "started": NOW, "comments": 1,
                                     "credits": {"total": 1.0, "agents": []}}
    workdir = m.review_dir(key(1))
    os.makedirs(workdir)
    started = []
    monkeypatch.setattr(claude_explain, "acquire_checkout", lambda *args: None)

    def start(key, workdir, cid, comment, **options):
        started.append(dict(options, cid=cid))
        return FakeProc()

    monkeypatch.setattr(claude_explain, "start", start)
    return started


def finish(app, output, cid="0"):
    """Claude exits, having written output (a dict, or raw text)."""
    path = claude_explain.output_path(m.review_dir(key(1)), cid)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(output if isinstance(output, str) else json.dumps(output))
    app.explain_procs[(key(1), cid)].code = 0
    app._check_explains()


def test_an_explanation_runs_with_the_settings_and_is_kept(app, review):
    app.config.update(claude_model="sonnet", claude_effort="high", claude_context="200k")
    comment = dict(COMMENT)
    assert app.explanation(key(1), "s", comment)["status"] is None
    app.explain(key(1), "s", comment)
    assert review == [{"cid": "0", "model": "sonnet", "effort": "high", "context": "200k", "account": None, "rechecked": None,
                       "sources": m.ReviewWindow.SOURCES}]
    assert app.explanation(key(1), "s", comment)["status"] == "running"
    app.explain(key(1), "s", comment)  # clicked again while it runs: nothing new starts
    assert len(review) == 1

    finish(app, answer())
    info = app.explanation(key(1), "s", comment)
    assert info["status"] == "done" and info["text"].startswith("**What's wrong**")
    assert info["meta"] == "Sonnet 5.5 · high effort · took 42s"  # the model that wrote most of it
    assert not info["stale"]

    app.explain_texts.clear()  # e.g. after a restart: read from the review folder again
    assert m.load_state()["reviews"][key(1)]["explains"]["0"]["status"] == "done"
    assert app.explanation(key(1), "s", comment)["text"].startswith("**What's wrong**")


def test_an_explanation_of_a_comment_edited_since_is_stale(app, review):
    comment = dict(COMMENT)
    app.explain(key(1), "s", comment)
    finish(app, answer())
    comment["body"] = "Use the nullish coalescing operator."
    assert app.explanation(key(1), "s", comment)["stale"]


def test_a_failed_explanation_says_why(app, review):
    app.explain(key(1), "s", dict(COMMENT))
    finish(app, answer("You've hit your usage limit.", is_error=True))
    info = app.explanation(key(1), "s", COMMENT)
    assert info["status"] == "failed" and info["error"] == "You've hit your usage limit."

    app.explain(key(1), "s", dict(COMMENT))  # Explain again
    finish(app, "")  # killed before it answered
    assert app.explanation(key(1), "s", COMMENT)["error"] == "Claude stopped without an answer."


def test_claude_not_installed(app, review, monkeypatch):
    def start(*args, **kwargs):
        raise RuntimeError("Claude Code not found.")

    monkeypatch.setattr(claude_explain, "start", start)
    app.explain(key(1), "s", dict(COMMENT))
    info = app.explanation(key(1), "s", COMMENT)
    assert info["status"] == "failed" and info["error"] == "Claude Code not found."


def test_stop(app, review, monkeypatch):
    stopped = []
    monkeypatch.setattr(copilot_review, "stop", stopped.append)
    app.explain(key(1), "s", dict(COMMENT))
    app.stop_explain(key(1), "s", COMMENT)
    assert stopped == [4242]
    assert app.explanation(key(1), "s", COMMENT)["error"] == "Stopped."


def test_discarding_the_review_stops_its_explanations(app, review, released, monkeypatch):
    stopped = []
    monkeypatch.setattr(copilot_review, "stop", stopped.append)
    app.explain(key(1), "s", dict(COMMENT))
    app._drop_review(key(1))
    assert stopped == [4242]
    assert released == [m.review_dir(key(1))]  # its checkout isn't counted as in use any more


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
    Deferred.run_all()  # Claude starts after all, for a review that's gone
    assert stopped == [4242]
    assert released == [m.review_dir(key(1))]


def test_explanations_running_through_a_restart_share_the_checkout(app, review, monkeypatch):
    monkeypatch.setattr(claude_explain, "release_checkout", RELEASE_CHECKOUT)
    monkeypatch.setattr(claude_explain, "_checkout_users", {})
    workdir = m.review_dir(key(1))
    os.makedirs(os.path.join(workdir, "checkout"))
    app.state["reviews"][key(1)]["explains"] = {
        cid: {"status": "running", "pid": pid, "proc_started": f"started {pid}", "started": NOW, "model": "default",
              "effort": "medium", "context": "auto", "hash": ""} for cid, pid in (("0", 1001), ("1", 1002))}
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
    app.state["reviews"][key(1)]["explains"] = {"0": {"status": "preparing", "started": NOW, "model": "default",
                                                      "effort": "medium", "context": "auto", "hash": ""}}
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
    m.save_config({"repos": [], "claude_model": "gpt", "claude_effort": "minimal", "claude_account": ""})
    config = m.load_config()
    assert (config["claude_model"], config["claude_effort"], config["claude_context"]) == ("default", "medium", "auto")
    assert "claude_account" not in config  # the login in ~/.claude
    app.set_claude_account("~/.claude-personal")
    assert m.load_config()["claude_account"] == "~/.claude-personal"
    app.set_claude_account(None)
    assert "claude_account" not in m.load_config()


# --- claude_explain -------------------------------------------------------------

def test_claude_runs_read_only_on_the_subscription(tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(claude_explain, "find_claude", lambda: "/bin/claude")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, **kw: runs.append((cmd, kw)) or FakeProc())
    elsewhere = {"ANTHROPIC_API_KEY": "sk-test", "ANTHROPIC_BASE_URL": "https://proxy.example",
                 "CLAUDE_CODE_OAUTH_TOKEN": "token", "CLAUDE_CODE_USE_BEDROCK": "1", "CLAUDE_CONFIG_DIR": "/elsewhere"}
    for name, value in elsewhere.items():  # any of these would run it on another login, token or provider
        monkeypatch.setenv(name, value)

    claude_explain.start(key(1), str(tmp_path), "3", COMMENT, sources={"code": "Technical correctness"})
    cmd, kw = runs[-1]
    assert cmd[cmd.index("--tools") + 1] == "Read,Grep,Glob"
    assert cmd[cmd.index("--effort") + 1] == "medium"
    assert "--model" not in cmd and "--autocompact" not in cmd  # Claude Code's default, the full context
    assert cmd[cmd.index("--setting-sources") + 1] == ""  # no hooks or settings from anywhere
    assert not set(elsewhere) & set(kw["env"])
    assert kw["stdout"].closed and kw["stderr"].closed  # Claude has its own copies; the app keeps none open
    assert kw["cwd"] == str(tmp_path)  # the review folder, not the checkout
    prompt = cmd[cmd.index("-p") + 1]
    assert "[MUST-FIX] A sale price of 0 falls back to the full price\nFile: src/cart/total.ts, line 15\n" \
           "Raised by: the Technical correctness check\n\nUse `??` instead of `||`." in prompt
    assert "acme/web#1" in prompt and "{{" not in prompt and "Copilot" not in prompt

    claude_explain.start(key(1), str(tmp_path), "3", COMMENT, rechecked={"concern": "Overstated.", "reason": "It holds."})
    prompt = runs[-1][0][runs[-1][0].index("-p") + 1]
    assert "The concern: Overstated." in prompt and "<copilot-reason>\nIt holds.\n</copilot-reason>" in prompt

    claude_explain.start(key(1), str(tmp_path), "3", COMMENT, model="opus", context="200k",
                         account="~/.claude-personal")
    cmd, kw = runs[-1]
    assert cmd[cmd.index("--model") + 1] == "opus" and cmd[cmd.index("--autocompact") + 1] == "200k"
    assert kw["env"]["CLAUDE_CONFIG_DIR"] == os.path.expanduser("~/.claude-personal")


def test_model_names():
    assert claude_explain.model_name("claude-sonnet-5-5") == "Sonnet 5.5"
    assert claude_explain.model_name("claude-fable-5-1") == "Fable 5.1"
    assert claude_explain.model_name("claude-opus-5") == "Opus 5"


def test_status_text():
    assert claude_explain.status_text({"email": "me@example.com", "plan": "max"}) == "me@example.com (Max)"
    assert claude_explain.status_text({}) == "not signed in"
    assert claude_explain.status_text(None) == "can't tell who's signed in"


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

    claude_explain.acquire_checkout(workdir, str(clone), head)
    claude_explain.acquire_checkout(workdir, str(clone), head)  # a second explanation at the same time
    assert (tmp_path / "review" / "checkout" / "total.ts").exists()
    link = tmp_path / "review" / "checkout" / "link"
    assert not link.is_symlink() and link.read_text() == str(tmp_path / "secret")  # its target, as text
    claude_explain.release_checkout(workdir)
    assert (tmp_path / "review" / "checkout").exists()  # the other one still reads it
    claude_explain.release_checkout(workdir)
    assert not (tmp_path / "review" / "checkout").exists()

    with pytest.raises(RuntimeError, match="gone from the repo's local clone"):
        claude_explain.acquire_checkout(workdir, str(clone), "0" * 40)
    assert workdir not in claude_explain._checkout_users
