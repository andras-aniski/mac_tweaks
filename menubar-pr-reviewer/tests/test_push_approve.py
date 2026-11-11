"""Push and approve, from the Push button's menu: the comments and the approval, as one review when it can be."""
import os

import pytest

import pr_reviewer as m
from conftest import NOW, key, load, make_pr

COMMENT = {"id": 0, "severity": "MUST-FIX", "title": "T", "path": "a.ts", "line": 2, "body": "B", "source": "code"}


class Window:
    def __init__(self):
        self.pushing = []

    def set_pushing(self, pushing, approve=False):
        self.pushing.append((pushing, approve))

    def set_approving(self, state):
        pass

    def close(self):
        pass


@pytest.fixture
def github(app, monkeypatch, notes):
    """A finished review of acme/web#1 at commit "reviewed", its window open; GitHub stubbed."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "reviewed", "started": NOW,
                                     "credits": {"total": 1.0, "agents": []}}
    os.makedirs(os.path.join(m.review_dir(key(1)), "context"))
    app.windows[key(1)] = Window()
    calls = {"head": "reviewed", "reviews": [], "alerts": []}
    monkeypatch.setattr(m.copilot_review, "head_sha", lambda k, token: calls["head"])
    monkeypatch.setattr(m.copilot_review, "to_push", lambda k, comments, token, summary: (comments, 0, summary))
    monkeypatch.setattr(m.copilot_review, "push", lambda k, workdir, head, comments, token, summary=None,
                        approve=False: calls["reviews"].append(("push", head, len(comments), approve)))
    monkeypatch.setattr(m.copilot_review, "approve",
                        lambda k, head, token: calls["reviews"].append(("approve", head)))
    monkeypatch.setattr(m.rumps, "alert", lambda title, *a, **kw: calls["alerts"].append(title) or 1)
    return calls


def test_push_and_approve_is_one_review(app, github, notes):
    app._push_review(key(1), [COMMENT], None, approve=True)
    assert github["reviews"] == [("push", "reviewed", 1, True)]  # the comments, approving: one notification
    assert notes == [f"Review of {key(1)} pushed and approved"]
    assert app.submitted[key(1)][0] == "APPROVED"
    assert key(1) not in app.state["reviews"]
    events = [e["event"] for e in m.history.load(m.history_path())]
    assert events == ["push", "approve"]


def test_push_alone_still_comments(app, github, notes):
    app._push_review(key(1), [COMMENT], None)
    assert github["reviews"] == [("push", "reviewed", 1, False)] and github["alerts"] == []
    assert notes == [f"Review of {key(1)} pushed"] and app.submitted[key(1)][0] == "COMMENTED"


def test_new_commits_since_the_review_ask_first(app, github, notes):
    github["head"] = "newer"
    app._push_review(key(1), [COMMENT], None, approve=True)
    assert github["alerts"] == [f"{key(1)} has new commits since this review"]
    # the comments on the reviewed commit, where their lines are; the approval on the latest one
    assert github["reviews"] == [("push", "reviewed", 1, False), ("approve", "newer")]  # the commit the alert named
    assert notes == [f"Review of {key(1)} pushed and approved"]


def test_new_commits_and_cancel_push_nothing(app, github, monkeypatch):
    github["head"] = "newer"
    monkeypatch.setattr(m.rumps, "alert", lambda *a, **kw: 0)
    app._push_review(key(1), [COMMENT], None, approve=True)
    assert github["reviews"] == [] and key(1) in app.state["reviews"]
    assert app.windows[key(1)].pushing == [(True, True), (False, False)]  # the buttons are back


def test_the_review_payload_approves(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(m.copilot_review, "api", lambda method, path, token, body=None: sent.append(body))
    os.makedirs(tmp_path / "context")
    (tmp_path / "context" / "diff.patch").write_text("")
    m.copilot_review.push(key(1), str(tmp_path), "abc", [], "t", approve=True)
    assert sent == [{"commit_id": "abc", "event": "APPROVE", "comments": []}]


def test_approve_counts_the_comments_left_in_the_window(app, github, monkeypatch):
    texts = []
    monkeypatch.setattr(m.rumps, "alert", lambda title, text, **kw: texts.append(text) or 1)
    app.windows[key(1)].comments = [COMMENT]  # it opened with two: a re-check dropped one
    app._approve(key(1))
    assert texts == ["The 1 comment from this review isn't pushed. You can still push or discard them afterwards."]
    assert key(1) in app.state["reviews"]  # the comment stays, to push or discard


def test_approve_ends_a_review_whose_comments_were_all_dropped(app, github):
    app.windows[key(1)].comments = []
    app._approve(key(1))
    assert github["alerts"] == [] and github["reviews"] == [("approve", "reviewed")]
    assert key(1) not in app.state["reviews"]
