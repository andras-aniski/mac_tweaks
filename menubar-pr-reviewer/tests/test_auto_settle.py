"""Settings → Automation: Explain comments automatically and Re-check with Copilot automatically, which run the loop
that settles each comment by themselves, and the row's button that follows it."""
import json
import os

import pytest

import copilot_review
import explainer
import flow
import pr_reviewer as m
from conftest import HOUR, NOW, key, load, make_pr, write_explanation

COMMENTS = [
    {"severity": "MUST-FIX", "title": "Sale price 0", "path": "a.ts", "line": 1, "body": "Use ??.", "source": "code"},
    {"severity": "CONSIDER", "title": "Rounding", "path": None, "line": None, "body": "Add a helper.",
     "source": "simplicity"},
]
KEPT = {"verdict": "confirmed", "reason": "salePrice can be 0: see the coupon import."}


class FakeProc:
    def __init__(self):
        self.pid, self.code = 4242, None

    def poll(self):
        return self.code


@pytest.fixture
def review(app, monkeypatch):
    """A finished review of acme/web#1 with two comments, nothing explained yet; the explainer, Copilot and the checkout
    stubbed. Returns what was started: [("explain" or "recheck", comment id)]."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "abc", "started": NOW, "comments": 2,
                                     "must_fix": 1, "credits": {"total": 1.0, "agents": []}}
    workdir = m.review_dir(key(1))
    os.makedirs(workdir)
    with open(os.path.join(workdir, "result.json"), "w") as f:
        json.dump({"summary": "S", "comments": COMMENTS}, f)
    started = []
    monkeypatch.setattr(explainer, "acquire_checkout", lambda *args: None)
    monkeypatch.setattr(explainer, "release_checkout", lambda *args, **kwargs: None)

    def start(key, workdir, cid, *args, **kwargs):
        started.append(("explain", cid))
        return FakeProc()

    def start_recheck(key, workdir, cid, *args, **kwargs):
        started.append(("recheck", cid))
        return FakeProc()

    monkeypatch.setattr(explainer, "start", start)
    monkeypatch.setattr(copilot_review, "start_recheck", start_recheck)
    monkeypatch.setattr(copilot_review, "credits", lambda files, session: {
        "total": 2.5, "agents": [("Verification", 2.5)], "tokens": 900, "models": [("gpt-5.5", 2.5)]})
    monkeypatch.setattr(copilot_review, "credits_so_far", lambda session: None)
    return started


def turn_on(app, **settings):
    for name, on in settings.items():
        app.set_automation(name, on)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


def explained(app, verdict, cid="0"):
    """The explanation of the comment ends, with this verdict."""
    write_explanation(m.review_dir(key(1)), cid, f"**What's wrong**: something.\n\nVerdict: {verdict}")
    app.explain_procs[(key(1), cid)].code = 0
    app._check_explains()


def rechecked(app, verdict, cid="0"):
    """Copilot's re-check of the comment ends, with this verdict."""
    write(os.path.join(copilot_review.recheck_dir(m.review_dir(key(1)), cid), "verdict.json"), verdict)
    app.recheck_procs[(key(1), cid)].code = 0
    app._check_rechecks()


def button(app):
    return m.PRReviewerApp._review_button(app.state["reviews"][key(1)])[0]


def trail(app, cid=0):
    comment = next(c for c in copilot_review.read_result(m.review_dir(key(1)))["comments"] if c["id"] == cid)
    return [label for label, _ in flow.trail(app.explanation(key(1), "s", comment))]


def test_off_by_default(app, review):
    assert (app.config["automation"]["explain"], app.config["automation"]["recheck"]) == (False, False)
    app._automate()
    assert review == []
    assert button(app) == "Ready to comment"


def test_switching_it_on_explains_the_finished_reviews(app, review):
    turn_on(app, explain=True)
    assert review == [("explain", "0"), ("explain", "1")]
    assert button(app) == "Explaining…"


def test_a_review_that_ends_is_explained(app, review, monkeypatch):
    turn_on(app, explain=True)
    review.clear()
    job = app.state["reviews"][key(1)]
    job.update(status="running", pid=1)
    del job["explains"]
    monkeypatch.setattr(copilot_review, "alive", lambda pid: False)
    monkeypatch.setattr(copilot_review, "remove_checkout", lambda workdir: None)
    app._check_reviews()
    assert review == [("explain", "0"), ("explain", "1")]


def test_explain_alone_doesnt_recheck(app, review):
    turn_on(app, explain=True)
    explained(app, "incorrect")
    assert ("recheck", "0") not in review
    assert button(app) == "Explaining…"  # the other comment
    explained(app, "correct", "1")
    assert button(app) == "Ready to comment"


def test_recheck_alone_waits_for_my_explanation(app, review):
    turn_on(app, recheck=True)
    assert review == []
    app.explain(key(1), "s", copilot_review.read_result(m.review_dir(key(1)))["comments"][0])
    explained(app, "partly correct")
    assert review[-1] == ("recheck", "0")
    assert button(app) == "Re-checking…"
    rechecked(app, KEPT)
    assert review[-1] == ("recheck", "0")  # explaining again is mine to do
    assert button(app) == "Ready to comment"


def test_both_go_on_until_they_agree(app, review):
    turn_on(app, explain=True, recheck=True)
    explained(app, "correct", "1")
    explained(app, "incorrect")
    assert button(app) == "Re-checking…"
    rechecked(app, KEPT)
    assert review[-1] == ("explain", "0")  # the explainer answers Copilot's reason
    assert button(app) == "Explaining (2)…"
    explained(app, "partly correct")
    assert button(app) == "Re-checking (2)…"
    rechecked(app, {"verdict": "corrected", "reason": "Only the guard is untested.", "severity": "nit",
                    "title": "Guard untested", "body": "The guard on `a.ts:1` has no test."})
    assert button(app) == "Explaining (3)…"  # the new text
    explained(app, "correct")
    assert trail(app) == ["Copilot", "Explainer: incorrect", "Copilot kept it", "Explainer: partly correct",
                          "Copilot corrected it", "Explainer agrees"]
    assert button(app) == "Ready to comment"
    assert review == [("explain", "0"), ("explain", "1"), ("recheck", "0"), ("explain", "0"), ("recheck", "0"),
                      ("explain", "0")]


def test_a_dropped_comment_ends_it(app, review):
    turn_on(app, explain=True, recheck=True)
    explained(app, "correct", "1")
    explained(app, "incorrect")
    rechecked(app, {"verdict": "rejected", "reason": "Right: types.ts:8 makes salePrice positive."})
    assert review[-1] == ("recheck", "0")
    assert app.state["reviews"][key(1)]["comments"] == 1
    assert button(app) == "Ready to comment"


def test_the_rechecks_stop_after_some_rounds(app, review):
    turn_on(app, explain=True, recheck=True)
    explained(app, "correct", "1")
    for _ in range(flow.AUTO_ROUNDS):
        explained(app, "partly correct")
        rechecked(app, KEPT)
    explained(app, "partly correct")  # the explainer answers the last round, then it's my turn
    assert sum(1 for kind, _ in review if kind == "recheck") == flow.AUTO_ROUNDS
    comment = copilot_review.read_result(m.review_dir(key(1)))["comments"][0]
    st = flow.state(app.explanation(key(1), "s", comment))
    assert (st["kind"], st["title"]) == ("you", f"Re-check with Copilot (round {flow.AUTO_ROUNDS + 1})")


def test_a_failure_isnt_tried_again(app, review):
    turn_on(app, explain=True, recheck=True)
    app._explain_failed(key(1), "s", "0", "Copilot CLI not found")
    explained(app, "incorrect", "1")
    app._recheck_failed(key(1), "s", "1", "Couldn't check out the PR's code")
    review.clear()
    app._automate()
    assert review == []


def test_no_verdict_is_left_to_me(app, review):
    turn_on(app, explain=True)
    explained(app, "unsure")
    review.clear()
    app._automate()
    assert review == []


def test_an_edit_is_explained(app, review):
    turn_on(app, explain=True)
    explained(app, "correct")
    explained(app, "correct", "1")
    review.clear()
    result = copilot_review.read_result(m.review_dir(key(1)))
    result["comments"][0].update(body="Use `??` here.", edited=True)
    app._save_edits(key(1), "s", result)
    assert review == [("explain", "0")]


def test_the_backlog_waits_after_the_app_starts(app, review):
    app.config["automation"].update(explain=True)  # on from before the app started
    app.started_at = NOW - 60
    app._automate()
    assert review == []
    app.started_at = NOW - m.STARTUP_GRACE
    app._automate()
    assert review == [("explain", "0"), ("explain", "1")]


def test_a_step_that_ends_right_after_the_app_starts_goes_on(app, review):
    """E.g. Explain all, clicked in the first minutes: the re-checks follow the explanations right away."""
    app.started_at = NOW - 60
    app.config["automation"].update(recheck=True)
    app.explain(key(1), "s", copilot_review.read_result(m.review_dir(key(1)))["comments"][0])
    explained(app, "partly correct")
    assert review[-1] == ("recheck", "0")


def test_no_recheck_over_budget(app, review, monkeypatch):
    turn_on(app, explain=True, recheck=True)
    monkeypatch.setattr(app, "_over_budget", lambda: True)  # the explanation used it up
    explained(app, "incorrect")
    assert ("recheck", "0") not in review


def test_no_explanation_over_budget(app, review, monkeypatch):
    monkeypatch.setattr(app, "_over_budget", lambda: True)
    turn_on(app, explain=True, recheck=True)
    assert review == [] and not app.state["reviews"][key(1)].get("explains")


@pytest.fixture
def acted(app, monkeypatch):
    """The automatic pushes and approvals of acme/web#1, an automatic review, instead of making them."""
    calls = []
    monkeypatch.setattr(app, "_auto_act", lambda k, action: calls.append(action))
    app.state["reviews"][key(1)]["auto"] = True
    app.config["automation"]["since"] = NOW - 48 * HOUR
    return calls


def test_an_automatic_push_waits_until_they_agree(app, review, acted):
    turn_on(app, explain=True, recheck=True, push=True)
    app._automate()
    assert acted == []
    explained(app, "correct", "1")
    explained(app, "incorrect")
    app._automate()
    assert acted == []  # Copilot re-checks it
    rechecked(app, {"verdict": "corrected", "reason": "Only the guard is untested.", "severity": "nit",
                    "title": "Guard untested", "body": "The guard on `a.ts:1` has no test."})
    app._automate()
    assert acted == []  # the explainer explains the new text
    explained(app, "correct")
    app._automate()
    assert acted == ["push"]


def test_a_comment_left_to_me_isnt_pushed(app, review, acted):
    turn_on(app, explain=True, recheck=True, push=True)
    explained(app, "correct", "1")
    explained(app, "unsure")  # no verdict: Explain again is mine
    app._automate()
    assert acted == []


def test_comments_all_dropped_get_approved(app, review, acted):
    turn_on(app, explain=True, recheck=True, push=True)
    app.config["automation"]["approve"] = True
    for cid in ("0", "1"):
        explained(app, "incorrect", cid)
        rechecked(app, {"verdict": "rejected", "reason": "Not in this code."}, cid)
    app._automate()
    assert acted == ["approve"]


def test_push_needs_explain_and_recheck(app):
    automation = app.config["automation"]
    app.set_automation("push", True)
    turn_on(app, explain=True)
    app.set_automation("push", True)
    assert not automation["push"]
    turn_on(app, recheck=True, push=True)
    assert automation["push"]
    turn_on(app, recheck=False)  # off with it
    assert not automation["push"]
    turn_on(app, recheck=True)
    assert not automation["push"]


def test_a_saved_push_without_both_is_off(app):
    config = m.load_config()
    config["automation"].update(push=True, explain=True)
    m.save_config(config)
    assert not m.load_config()["automation"]["push"]


def test_the_settings_are_kept(app):
    turn_on(app, explain=True, recheck=True)
    automation = m.load_config()["automation"]
    assert (automation["explain"], automation["recheck"]) == (True, True)


READY = f"Review of {key(1)} is ready to push"
NOTHING_LEFT = f"Nothing left to push in {key(1)}"
DROPPED = {"verdict": "rejected", "reason": "Not in this code."}


def test_a_banner_once_claude_agrees_with_every_comment(app, review, notes):
    turn_on(app, explain=True)
    explained(app, "correct")
    assert READY not in notes  # the other comment is still being explained
    explained(app, "correct", "1")
    assert notes.count(READY) == 1
    result = copilot_review.read_result(m.review_dir(key(1)))
    result["comments"][0].update(body="Use `??` here.", edited=True)
    app._save_edits(key(1), "s", result)
    explained(app, "correct")
    assert notes.count(READY) == 1  # once per review


def test_the_banner_waits_until_they_agree(app, review, notes):
    turn_on(app, explain=True, recheck=True)
    explained(app, "correct", "1")
    explained(app, "incorrect")
    rechecked(app, {"verdict": "corrected", "reason": "Only the guard is untested.", "severity": "nit",
                    "title": "Guard untested", "body": "The guard on `a.ts:1` has no test."})
    assert READY not in notes
    explained(app, "correct")
    assert notes.count(READY) == 1


def test_no_banner_while_a_comment_is_left_to_me(app, review, notes):
    turn_on(app, explain=True)  # no re-check: a disagreement is mine
    explained(app, "correct", "1")
    explained(app, "incorrect")
    assert READY not in notes


def test_no_banner_without_explain_automatically(app, review, notes):
    for comment in copilot_review.read_result(m.review_dir(key(1)))["comments"]:
        app.explain(key(1), "s", comment)
    explained(app, "correct")
    explained(app, "correct", "1")
    assert READY not in notes


def test_no_banner_when_it_gets_pushed_automatically(app, review, notes, acted):
    turn_on(app, explain=True, recheck=True, push=True)
    explained(app, "correct")
    explained(app, "correct", "1")
    assert READY not in notes
    app._automate()
    assert acted == ["push"]


def test_a_dropped_comment_leaves_the_rest_ready(app, review, notes):
    turn_on(app, explain=True, recheck=True)
    explained(app, "correct", "1")
    explained(app, "incorrect")
    rechecked(app, DROPPED)
    assert notes.count(READY) == 1


def test_all_dropped_is_ready_to_approve(app, review, notes, monkeypatch):
    sent = []
    monkeypatch.setattr(m, "notify", lambda title, message, on_click=None: sent.append((title, message)))
    turn_on(app, explain=True, recheck=True)
    for cid in ("0", "1"):
        explained(app, "incorrect", cid)
        rechecked(app, DROPPED, cid)
    assert sent[-1] == (NOTHING_LEFT, "Copilot dropped every comment: ready to approve")


def test_all_dropped_with_my_earlier_comments_unfixed(app, review, notes, monkeypatch):
    sent = []
    monkeypatch.setattr(m, "notify", lambda title, message, on_click=None: sent.append((title, message)))
    app.state["reviews"][key(1)]["followups"] = {"not_fixed": 2}
    turn_on(app, explain=True, recheck=True)
    for cid in ("0", "1"):
        explained(app, "incorrect", cid)
        rechecked(app, DROPPED, cid)
    assert sent[-1] == (NOTHING_LEFT, "Copilot dropped every comment, but 2 of your earlier comments aren't fixed")


def test_no_banner_when_all_dropped_gets_approved_automatically(app, review, notes, acted):
    turn_on(app, explain=True, recheck=True)
    app.config["automation"]["approve"] = True  # set_automation asks first
    for cid in ("0", "1"):
        explained(app, "incorrect", cid)
        rechecked(app, DROPPED, cid)
    assert NOTHING_LEFT not in notes
    app._automate()
    assert acted == ["approve"]
