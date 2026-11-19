"""Shared fixtures: the app on a scratch config folder, with no menu, no network and no background threads."""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import explainer  # noqa: E402
import pr_reviewer as m  # noqa: E402

NOW = time.time()
HOUR = 3600


def make_pr(number, *, author="ann", ready_h=50, pushed_h=None, review=None, review_h=10, requested=False,
            threads=(0, 0), replied_h=None):
    """A PR as summarize() returns it. The *_h arguments are hours ago."""
    def ago(hours):
        return NOW - hours * HOUR

    return {
        "number": number,
        "title": f"PR {number}",
        "url": f"https://github.com/acme/web/pull/{number}",
        "author": author,
        "ready": ago(ready_h),
        "pushed": ago(ready_h if pushed_h is None else pushed_h),
        "review": {"state": review, "at": ago(review_h)} if review else None,
        "requested": requested,
        "threads": threads,
        "replied": ago(replied_h) if replied_h is not None else 0,
    }


def key(number):
    return f"acme/web#{number}"


class InlineThread:
    """threading.Thread that runs its target right away, so a test sees the result."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing reaches GitHub or anywhere else: a test that needs a response stubs the call that makes it."""
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to reach the network")
    monkeypatch.setattr(m.urllib.request, "urlopen", refuse)


@pytest.fixture(autouse=True)
def scratch_config(tmp_path, monkeypatch):
    """Every test's config, state, reviews, clones and history are in its own scratch folder, never the real ones:
    the app deletes clones and reviews it no longer needs when it starts."""
    monkeypatch.setattr(m, "CONFIG_PATH", str(tmp_path / "config.json"))


@pytest.fixture(autouse=True)
def no_browser(monkeypatch):
    """Nothing opens in the browser: a test that expects it stubs webbrowser.open."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test opened {args[:1]} in the browser")
    monkeypatch.setattr(m.webbrowser, "open", refuse)


@pytest.fixture(autouse=True)
def no_dialogs(monkeypatch):
    """A real alert or text dialog would show on screen and block the run: a test that expects one stubs it."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test opened a dialog: {args[:1]}")
    monkeypatch.setattr(m.rumps, "alert", refuse)
    monkeypatch.setattr(m.rumps, "Window", refuse)


@pytest.fixture(autouse=True)
def fake_pids(monkeypatch):
    """The pids in the tests' state are made up: after a restart they count as the runs the app started."""
    monkeypatch.setattr(m.copilot_review, "started_as", lambda pid, marker: bool(pid))


@pytest.fixture(autouse=True)
def no_sessions(tmp_path, monkeypatch):
    """Copilot's session events, for the AI credits, come from a scratch folder, never the real one."""
    monkeypatch.setattr(m.copilot_review, "SESSION_STATE", str(tmp_path / "session-state"))


@pytest.fixture(autouse=True)
def no_mcp_config(tmp_path, monkeypatch):
    """Copilot's MCP servers come from a scratch file, none by default, never the real one."""
    monkeypatch.setattr(m.copilot_review, "MCP_CONFIG", str(tmp_path / "mcp-config.json"))


@pytest.fixture
def notes(monkeypatch):
    """The notifications the app shows, by title."""
    sent = []
    monkeypatch.setattr(m, "notify", lambda title, message, on_click=None: sent.append(title))
    return sent


@pytest.fixture
def app(tmp_path, monkeypatch, notes):
    """The app tracking acme/web, on a scratch config folder, without a menu, threads or GitHub."""
    monkeypatch.setattr(m, "CONFIG_PATH", str(tmp_path / "config.json"))
    m.save_config({"repos": [{"owner": "acme", "repo": "web"}], "allow": [], "block": []})
    monkeypatch.setattr(m.AppHelper, "callAfter", lambda f, *args, **kwargs: f(*args, **kwargs))
    monkeypatch.setattr(m.threading, "Thread", InlineThread)
    instance = m.PRReviewerApp()
    instance._render = lambda: None
    instance.login, instance.token = "me", "token"
    instance.started_at = NOW - HOUR  # past the grace period after starting
    return instance


def load(app, *prs):
    """A successful poll that found these PRs."""
    app._apply({"acme/web": {"prs": list(prs)}}, None)


def groups(app):
    """{group: [PR numbers]}"""
    to_review, reviewed, ignored, approved = app._groups()
    return {name: [int(k.split("#")[1]) for k in group] for name, group in
            (("to review", to_review), ("reviewed", reviewed), ("ignored", ignored), ("approved", approved))}


def write_explanation(workdir, cid, text, model="claude-opus-5.5", events=None):
    """An explanation's Copilot run ends, its last message this text, as Copilot logs it. events: the log's
    events instead."""
    files = explainer.explain_dir(workdir, cid)
    os.makedirs(files, exist_ok=True)
    if events is None:
        events = [{"type": "assistant.message", "data": {"content": "I'll read the code.", "toolRequests": [{}]}},
                  {"type": "assistant.message", "data": {"content": text, "model": model, "toolRequests": []}}]
    with open(os.path.join(files, "copilot.log"), "w") as f:
        f.writelines(json.dumps(e) + "\n" for e in events)
