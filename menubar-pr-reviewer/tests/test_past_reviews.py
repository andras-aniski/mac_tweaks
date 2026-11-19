"""Past reviews: a finished review's comments and explanations outlast its folder, however it ended."""
import json
import os

import pytest

import copilot_review
import explainer
import past_reviews
import pr_reviewer as m
from conftest import NOW, key, load, make_pr, write_explanation

COMMENTS = [
    {"id": 0, "severity": "MUST-FIX", "title": "A price of 0 is lost", "path": "src/total.ts", "line": 2,
     "body": "Use `??`.", "source": "code", "edited": False},
    {"id": 1, "severity": "CONSIDER", "title": "Simplify", "path": None, "line": None,
     "body": "Could be shorter.", "source": "simplicity", "edited": False},
]
DIFF = """diff --git a/src/total.ts b/src/total.ts
--- a/src/total.ts
+++ b/src/total.ts
@@ -1,2 +1,2 @@
 const a = 1;
-const total = price || full;
+const total = price || sale || full;
"""


def explained(comment):
    return {"status": "done", "model": None, "model_used": "claude-opus-5.5", "effort": "medium",
            "context": "default", "started": NOW, "session": "e0", "hash": explainer.comment_hash(comment),
            "answer_model": "claude-opus-5.5", "seconds": 41.8, "credits": 0.6, "verdict": "partly"}


@pytest.fixture
def finished(app):
    """A finished review of acme/web#1 with two comments, the first of them explained."""
    load(app, make_pr(1, ready_h=5))
    workdir = m.review_dir(key(1))
    os.makedirs(os.path.join(workdir, "context"))
    with open(os.path.join(workdir, "context", "diff.patch"), "w") as f:
        f.write(DIFF)
    copilot_review.save_result(workdir, {"summary": "Looks fine.", "summary_edited": False,
                                         "comments": [dict(c) for c in COMMENTS], "rejected": []})
    write_explanation(workdir, "0", "**Concern:** It's overstated.\n\n0 counts as missing.\n\n**Verdict:** partly correct")
    app.state["reviews"][key(1)] = {
        "status": "done", "session": "s1", "head": "abc", "started": NOW, "comments": 2, "title": "PR 1",
        "author": "ann", "credits": {"total": 12.5, "agents": [["Main", 12.5]]},
        "explains": {"0": explained(COMMENTS[0])}, "spent": {"explain": [2, 1.1], "recheck": [1, 3.0]},
    }
    return workdir


def kept():
    return past_reviews.load_all(m.past_reviews_dir())


def test_a_pushed_review_keeps_its_comments_explanations_and_code(app, finished):
    app._pushed(key(1), 1, 0, pushed=[0], summary=True)
    assert not os.path.exists(finished)  # the folder still goes
    [review] = kept()
    assert review["key"] == key(1) and review["title"] == "PR 1" and review["author"] == "ann"
    assert [c["title"] for c in review["result"]["comments"]] == ["A price of 0 is lost", "Simplify"]
    assert review["result"]["summary"] == "Looks fine."
    assert review["pushed"] == [0] and review["summary_pushed"] and not review["approved"]
    assert review["credits"]["total"] == 12.5
    assert review["spent"] == {"explain": [2, 1.1], "recheck": [1, 3.0]}  # every run, for the window's total
    info = review["explanations"]["0"]
    assert info["text"] == "0 counts as missing." and info["verdict"] == "partly"
    assert info["concern"] == "It's overstated." and "claude-opus-5.5" in info["meta"]
    assert "1" not in review["explanations"]  # never explained
    code = past_reviews.code_map(review["code"])
    assert any("price || sale" in text for _, _, text in code[("src/total.ts", 2)])


def test_push_and_approve(app, finished):
    app._pushed(key(1), 2, 0, False, False, True, [0, 1])
    [review] = kept()
    assert review["approved"] and review["pushed"] == [0, 1]
    assert past_reviews.outcome_text(review) == "2 of 2 comments pushed, approved"


def test_an_approved_review_without_pushed_comments_is_kept(app, finished):
    app._approved(key(1), 0)
    [review] = kept()
    assert review["approved"] and review["pushed"] == []
    assert past_reviews.outcome_text(review) == "approved"


def test_approving_then_discarding_the_comments_remembers_the_approval(app, finished, monkeypatch):
    app._approved(key(1), 2)  # the comments stay, to push or discard
    assert os.path.exists(finished) and kept() == []
    monkeypatch.setattr(m.rumps, "alert", lambda *args, **kwargs: 1)
    app._discard_review(key(1))
    [review] = kept()
    assert past_reviews.outcome_text(review) == "approved, discarded"


def test_the_approval_outlasts_a_restart_of_the_app(app, finished):
    app._approved(key(1), 2)
    assert m.load_state()["reviews"][key(1)]["approved"]


def test_a_review_whose_pr_got_merged_is_kept(app, finished):
    load(app)  # the PR isn't open any more
    assert key(1) not in app.state["reviews"]
    [review] = kept()
    assert past_reviews.outcome_text(review) == "nothing pushed"


def test_edits_are_kept_and_an_explanation_of_the_old_text_says_so(app, finished):
    result = copilot_review.read_result(finished)
    result["comments"][0].update(body="Use `??` everywhere.", edited=True)
    copilot_review.save_result(finished, result)
    app._pushed(key(1), 1, 0, pushed=[0])
    [review] = kept()
    assert review["result"]["comments"][0]["body"] == "Use `??` everywhere."
    assert review["explanations"]["0"]["stale"]


def test_explanations_and_rechecks_still_running_arent_kept_as_running(app, finished, monkeypatch):
    monkeypatch.setattr(copilot_review, "stop", lambda pid: None)
    monkeypatch.setattr(explainer, "release_checkout", lambda workdir, remove=True: None)
    job = app.state["reviews"][key(1)]
    job["explains"]["1"] = dict(explained(COMMENTS[1]), status="running", pid=1)
    job["rechecks"] = {"0": {"status": "running", "pid": 2, "session": "r", "started": NOW}}
    app._pushed(key(1), 1, 0, pushed=[0])
    [review] = kept()
    assert "1" not in review["explanations"]
    assert review["explanations"]["0"]["recheck"] is None


@pytest.mark.parametrize("status", ["running", "failed", "preparing"])
def test_only_a_finished_review_is_kept(app, finished, monkeypatch, status):
    monkeypatch.setattr(copilot_review, "stop", lambda pid: None)
    monkeypatch.setattr(copilot_review, "credits_so_far", lambda session: 0.0)
    app.state["reviews"][key(1)].update(status=status, pid=1)
    app._drop_review(key(1))
    assert kept() == []


def test_a_failure_to_keep_it_still_drops_the_review_so_it_cant_be_pushed_twice(app, finished, monkeypatch, notes):
    def fail(*args):
        raise RuntimeError("broken")

    monkeypatch.setattr(app, "explanation", fail)
    app._pushed(key(1), 1, 0, pushed=[0])
    assert key(1) not in app.state["reviews"] and not os.path.exists(finished)
    assert "Couldn't keep the review of acme/web#1" in notes


def test_a_failure_to_write_it_still_drops_the_review(app, finished, monkeypatch, notes):
    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(past_reviews, "save", fail)
    app._pushed(key(1), 1, 0, pushed=[0])
    assert key(1) not in app.state["reviews"] and not os.path.exists(finished)
    assert "Couldn't keep the review of acme/web#1" in notes


def test_a_review_whose_result_is_gone_is_left_out(app, finished):
    os.remove(os.path.join(finished, "result.json"))
    app._drop_review(key(1))
    assert kept() == []


def test_two_rounds_of_a_pr_are_both_kept(app, finished):
    app._pushed(key(1), 1, 0, pushed=[0])
    review = kept()[0]
    past_reviews.save(m.past_reviews_dir(), dict(review, session="s2", ended=review["ended"] + 10))
    assert [r["session"] for r in kept()] == ["s2", "s1"]


def test_a_broken_file_is_left_out(app, finished):
    app._pushed(key(1), 1, 0, pushed=[0])
    with open(os.path.join(m.past_reviews_dir(), "broken.json"), "w") as f:
        f.write("{not json")
    with open(os.path.join(m.past_reviews_dir(), "other.json"), "w") as f:
        f.write("[]")
    assert len(kept()) == 1


def test_loading_one_prs_reviews_leaves_out_the_others(app, finished):
    app._pushed(key(1), 1, 0, pushed=[0])
    review = kept()[0]
    past_reviews.save(m.past_reviews_dir(), dict(review, session="s2", ended=review["ended"] + 10))
    past_reviews.save(m.past_reviews_dir(), dict(review, key=key(12), session="s3", ended=review["ended"] + 20))
    assert [r["session"] for r in past_reviews.load_all(m.past_reviews_dir(), key(1))] == ["s2", "s1"]
    assert [r["session"] for r in past_reviews.load_all(m.past_reviews_dir(), key(12))] == ["s3"]
    assert past_reviews.load_all(m.past_reviews_dir(), key(5)) == []


@pytest.fixture
def opened(app, monkeypatch):
    """What clicks open: {"past": sessions of past reviews, "github": URLs}."""
    seen = {"past": [], "github": []}
    monkeypatch.setattr(app, "_open_past_review", lambda review: seen["past"].append(review["session"]))
    monkeypatch.setattr(m.webbrowser, "open", seen["github"].append)
    return seen


def test_a_click_on_a_row_opens_the_prs_latest_past_review(app, finished, opened):
    app._pushed(key(1), 1, 0, pushed=[0])
    review = kept()[0]
    past_reviews.save(m.past_reviews_dir(), dict(review, session="s2", ended=review["ended"] + 10))
    app.menu_structure = None
    app._render_menu(*app._groups())
    app.rows[key(1)].mouseUp_(None)
    assert opened == {"past": ["s2"], "github": []}


def test_a_click_on_a_row_without_a_past_review_opens_github(app, opened):
    load(app, make_pr(1, ready_h=5))
    app._render_menu(*app._groups())
    app.rows[key(1)].mouseUp_(None)
    assert opened == {"past": [], "github": ["https://github.com/acme/web/pull/1"]}


def test_the_github_link_goes_to_github_even_with_a_past_review(app, finished, opened):
    app._pushed(key(1), 1, 0, pushed=[0])
    app._render_menu(*app._groups())
    app.rows[key(1)].link.performClick_(None)
    assert opened == {"past": [], "github": ["https://github.com/acme/web/pull/1"]}


def test_a_click_in_the_approved_submenu_opens_the_past_review(app, finished, opened):
    app._approved(key(1), 0)
    load(app, make_pr(1, ready_h=5, review="APPROVED", review_h=1))
    app._render_menu(*app._groups())
    app.approved_items[key(1)].callback(app.approved_items[key(1)])
    assert opened == {"past": ["s1"], "github": []}


def test_no_folder_yet():
    assert past_reviews.load_all("/nonexistent/past-reviews") == []


@pytest.mark.parametrize("review, text", [
    ({"pushed": [0, 1]}, "2 of 3 comments pushed"),
    ({"pushed": [0], "approved": True}, "1 of 3 comments pushed, approved"),
    ({"summary_pushed": True}, "summary pushed"),
    ({"approved": True, "discarded": True}, "approved, discarded"),
    ({"discarded": True}, "discarded"),
    ({}, "nothing pushed"),
])
def test_outcome_text(review, text):
    assert past_reviews.outcome_text({"result": {"comments": [{}, {}, {}]}, **review}) == text


def test_the_filter_needs_every_word():
    review = {"key": "acme/web#12", "title": "Fix the cart", "author": "ann"}
    for text in ("", "acme", "#12", "CART", "web cart ann"):
        assert past_reviews.matches(review, text)
    for text in ("#13", "cart bob"):
        assert not past_reviews.matches(review, text)


def test_the_comments_location_survives_being_saved():
    code = {("a.ts", 3): [(" ", 3, "x")]}
    saved = json.loads(json.dumps(past_reviews.code_rows(code)))
    assert past_reviews.code_map(saved)[("a.ts", 3)] == [[" ", 3, "x"]]
