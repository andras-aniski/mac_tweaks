"""The review window itself, not a stand-in: what's ticked, what Push posts, and when it can."""
import pytest

import pr_reviewer as m
from conftest import key

COMMENT = {"severity": "MUST-FIX", "title": "T", "path": "a.ts", "line": 2, "body": "B", "source": "code",
           "sources": ["code"], "edited": False, "verification": None, "followup": None, "reply_to": None}
UNEXPLAINED = {"status": None, "text": "", "error": "", "meta": "", "stale": False, "verdict": None, "concern": None,
               "correction": None, "recheck": None, "steps": [], "finished": None}


def explained(verdict, recheck=None):
    return dict(UNEXPLAINED, status="done", verdict=verdict, recheck=recheck)


@pytest.fixture
def make(monkeypatch):
    """A ReviewWindow on comments 0..n-1; verdicts: comment id -> the explainer's verdict, changed by the test."""
    monkeypatch.setattr(m, "NSBeep", lambda: None)

    def make_window(n=2, verdicts=None, summary="", rechecks=None):
        verdicts = verdicts if verdicts is not None else {}
        rechecks = rechecks if rechecks is not None else {}
        result = {"summary": summary, "summary_edited": False, "rejected": [], "tickets": [], "followups": [],
                  "comments": [dict(COMMENT, id=i, title=f"T{i}") for i in range(n)]}
        pushes, saves, spent = [], [], {}

        def explanation(c):
            if c["id"] in verdicts:
                return explained(verdicts[c["id"]], rechecks.get(c["id"]))
            return dict(UNEXPLAINED, recheck=rechecks.get(c["id"]))

        window = m.ReviewWindow(key(1), {"number": 1, "title": "t", "author": "a", "url": "u"}, result,
                                result["comments"], 0, [], {"total": 1.0, "agents": []}, {
                                    "push": lambda comments, summary, approve=False: pushes.append(
                                        ([c["id"] for c in comments], summary, approve)),
                                    "approve": lambda: None, "save": saves.append,
                                    "explanation": explanation, "explain": lambda c: None,
                                    "spent": lambda: spent},
                                summary_new=True)
        window.pushes, window.saves, window.verdicts, window.rechecks = pushes, saves, verdicts, rechecks
        window.spent = spent  # what the explanations and re-checks cost: the test fills it in
        return window

    return make_window


def tick(window, index, on):
    window.boxes[index].setState_(1 if on else 0)
    window._toggle(index)


def test_my_ticks_are_reported_and_put_back_when_the_window_opens_again(make, monkeypatch):
    held = []
    window = make(3, {2: "partly"})
    window.actions["hold"] = lambda ticks, hold, drafts: held.append((ticks, hold, drafts))
    tick(window, 0, False)
    tick(window, 2, True)  # the explainer doubts it; I keep it
    assert held[-1] == ({"0": False, "2": True}, True, {})
    tick(window, 0, True)
    assert held[-1] == ({"0": True, "2": True}, False, {})
    window._edit(1)
    assert held[-1][1] is True and held[-1][2] == {"1": {"severity": "MUST-FIX", "title": "T1", "body": "B"}}
    reopened = make(3, {2: "partly"})  # as after a restart
    reopened = m.ReviewWindow(key(1), reopened.pr, reopened.result, reopened.comments, 0, [], {"total": 1.0,
                              "agents": []}, reopened.actions, ticks={"0": False, "2": True},
                              drafts={"1": {"severity": "QUESTION", "title": "T1?", "body": "Mine, unsaved."}})
    assert reopened.picked == [False, True, True] and reopened.chosen == {0, 2}
    assert reopened.editing == {1: {"severity": "QUESTION", "title": "T1?", "body": "Mine, unsaved."}}
    assert reopened.holds_push() and not reopened.push_button.isEnabled()  # the draft is back, and holds


def test_a_comment_only_claude_doubts_doesnt_hold_the_automatic_push(make):
    window = make(2, {1: "partly"})
    assert window.picked == [True, False] and not window.holds_push()  # not settled yet anyway: the explainer disagrees
    tick(window, 0, False)
    assert window.holds_push()


def test_comments_start_ticked_but_the_ones_claude_doubts(make):
    window = make(3, {1: "partly", 2: "incorrect"})
    assert window.picked == [True, False, False]
    assert window.push_button.title() == "Push 1 comment" and window.push_button.isEnabled()


def test_push_posts_the_ticked_ones_and_the_summary_only_when_ticked(make):
    window = make(2, summary="Overall fine.")
    tick(window, 0, False)
    window._fire("push")
    assert window.pushes[-1] == ([1], None, False)
    window.summary_box.setState_(1)
    window._toggle(None)
    assert window.push_button.title() == "Push 1 + summary"
    window._fire("push_approve")
    assert window.pushes[-1] == ([1], "Overall fine.", True)


def test_push_hands_over_copies(make):
    """A re-check that ends during the push changes the window's comments, not what's being posted."""
    window = make(1)
    posted = []
    window.actions["push"] = lambda comments, summary, approve=False: posted.extend(comments)
    window._fire("push")
    assert posted[0] == window.comments[0] and posted[0] is not window.comments[0]


def test_push_stays_off_while_pushing_whatever_rebuilds_the_rows(make):
    window = make(2)
    window.set_pushing(True)
    window.explanation_changed()  # an explanation of another comment ended meanwhile
    tick(window, 1, False)
    assert not window.push_button.isEnabled() and not window._return_pressed()
    window.set_pushing(False)  # it failed
    assert window.push_button.isEnabled() and window.push_button.title() == "Push 1 comment"


def test_after_a_failed_push_push_stays_off_with_a_draft_open_and_approve_once_approved(make):
    window = make(1)
    window.set_approving("approved")
    window._edit(0)
    window.set_pushing(True)
    window.set_pushing(False)
    assert not window.push_button.isEnabled() and not window.approve_button.isEnabled()


def test_push_waits_for_the_edit(make):
    window = make(1)
    window._edit(0)
    assert not window.push_button.isEnabled()
    window._cancel(0)
    assert window.push_button.isEnabled()


def test_an_empty_text_isnt_saved(make):
    window = make(1)
    window._edit(0)
    window.editors[0]["body"].setString_("   ")
    window._save(0)
    assert window.saves == [] and 0 in window.editing
    window.editors[0]["body"].setString_("New text.")
    window._save(0)
    assert window.comments[0]["body"] == "New text." and window.comments[0]["edited"] and len(window.saves) == 1


def test_an_edit_isnt_saved_while_copilot_rechecks_the_comment(make):
    """Its verdict is about the text it was given: it would replace or drop the edit."""
    window = make(1)
    window._edit(0)
    window.rechecks[0] = {"status": "running"}
    window.editors[0]["body"].setString_("New text.")
    window._save(0)
    assert window.saves == [] and window.comments[0]["body"] == "B" and "re-checking" in window.step_error


def test_my_tick_outlasts_the_next_verdict(make):
    window = make(1, {0: "partly"})
    assert window.picked == [False]
    tick(window, 0, True)  # push it anyway
    window.verdicts.pop(0)  # the explainer explains it again
    window.explanation_changed()
    window.verdicts[0] = "partly"  # and still finds it partly correct
    window.explanation_changed()
    assert window.picked == [True]


def test_my_untick_outlasts_a_correct_verdict(make):
    window = make(1, {0: "incorrect"})
    tick(window, 0, False)
    window.verdicts[0] = "correct"
    window.explanation_changed()
    assert window.picked == [False]


def test_the_total_counts_the_explanations_and_rechecks(make):
    window = make()
    assert " · 1.0 AI credits in total" in window._subtitle()
    window.spent.update(explain=[3, 1.5], recheck=[2, 4.25])
    window.explanation_changed()  # one ended
    assert " · 6.8 AI credits in total" in window.sub.stringValue()
    table = window._rows().subviews()[-1].textStorage().string()
    assert "Review\t1.0\nExplanations (3)\t1.5\nRe-checks (2)\t4.2\nTotal\t6.8" in table
