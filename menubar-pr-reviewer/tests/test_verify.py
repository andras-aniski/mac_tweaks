"""Verification: with prr-verify on, only the comments it signed off reach me, whatever the orchestrator wrote."""
import json
import os

import pr_reviewer as m
from conftest import NOW, key, load, make_pr

SIGNED = {"severity": "MUST-FIX", "title": "Signed", "path": "a.ts", "line": 1, "body": "b", "source": "code",
          "verification": {"verdict": "confirmed", "note": "Traced it."}}
UNSIGNED = {"severity": "MUST-FIX", "title": "Unsigned", "path": "a.ts", "line": 2, "body": "b", "source": "code"}


def finish(app, monkeypatch, verified):
    """A review whose Copilot exited after writing one signed-off and one unsigned comment."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "running", "session": "s", "started": NOW, "pid": 1,
                                     "verified": verified}
    workdir = m.review_dir(key(1))
    os.makedirs(workdir)
    with open(os.path.join(workdir, "result.json"), "w") as f:
        json.dump({"summary": "S", "comments": [SIGNED, UNSIGNED]}, f)
    monkeypatch.setattr(m.copilot_review, "alive", lambda pid: False)
    monkeypatch.setattr(m.copilot_review, "credits", lambda workdir, session: {"total": 1.0, "agents": []})
    app._check_reviews()
    return app.state["reviews"][key(1)], m.copilot_review.read_result(workdir)


def test_comments_verification_didnt_sign_off_are_held_back(app, monkeypatch):
    job, result = finish(app, monkeypatch, verified=True)
    assert job["status"] == "done" and job["comments"] == 1 and job["must_fix"] == 1
    assert [c["title"] for c in result["comments"]] == ["Signed"]
    assert [r["title"] for r in result["rejected"]] == ["Unsigned"]


def test_without_verification_every_comment_reaches_me(app, monkeypatch):
    job, result = finish(app, monkeypatch, verified=False)
    assert job["comments"] == 2
    assert result["rejected"] == []
