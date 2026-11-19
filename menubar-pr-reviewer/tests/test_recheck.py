"""The explainer's verdict on a comment, and the re-check by Copilot's verifier that keeps, corrects or drops it."""
import json
import os

import pytest

import copilot_review
import explainer
import flow
import history
import pr_reviewer as m
from conftest import NOW, key, load, make_pr, write_explanation

COMMENTS = [
    {"severity": "MUST-FIX", "title": "Sale price 0", "path": "a.ts", "line": 1, "body": "Use ??.", "source": "code",
     "verification": {"verdict": "confirmed", "note": "Traced."}},
    {"severity": "CONSIDER", "title": "Rounding", "path": None, "line": None, "body": "Add a helper.",
     "source": "simplicity"},
]


class FakeProc:
    def __init__(self, pid=5151):
        self.pid, self.code = pid, None

    def poll(self):
        return self.code


@pytest.fixture
def review(app, monkeypatch):
    """A finished review of acme/web#1 with two comments, the first one explained as incorrect; the explainer,
    Copilot and the checkout stubbed. Returns the re-checks started: (comment id, concerns, options)."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "abc", "started": NOW, "comments": 2,
                                     "must_fix": 1, "credits": {"total": 1.0, "agents": []}}
    workdir = m.review_dir(key(1))
    os.makedirs(workdir)
    with open(os.path.join(workdir, "result.json"), "w") as f:
        json.dump({"summary": "S", "comments": COMMENTS}, f)
    monkeypatch.setattr(explainer, "acquire_checkout", lambda *args: None)
    monkeypatch.setattr(explainer, "release_checkout", lambda *args, **kwargs: None)
    monkeypatch.setattr(explainer, "start", lambda *args, **kwargs: FakeProc(4242))
    started = []

    def start_recheck(key, workdir, cid, session_id, comment, concerns, **options):
        started.append((cid, concerns, options))
        return FakeProc()

    monkeypatch.setattr(copilot_review, "start_recheck", start_recheck)
    monkeypatch.setattr(copilot_review, "credits", lambda files, session: {
        "total": 2.5, "agents": [("Verification", 2.5)], "tokens": 900, "models": [("gpt-5.5", 2.5)]})
    monkeypatch.setattr(copilot_review, "credits_so_far", lambda session: None)
    comment = comment_of(app)
    app.explain(key(1), "s", comment)
    write_explanation(workdir, "0",
                      "**What's wrong**: nothing: salePrice is never 0 (types.ts:8).\n\nVerdict: incorrect")
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    return started


def comment_of(app, cid=0):
    result = copilot_review.read_result(m.review_dir(key(1)))
    return next(c for c in result["comments"] if c["id"] == cid)


def where(app, comment, gone=False):
    """Where the comment is in the loop, as the review window shows it: (its trail, kind, button title)."""
    info = app.explanation(key(1), "s", comment)
    st = flow.state(info, gone=gone, edited=bool(comment.get("edited")))
    return [label for label, _ in flow.trail(info, edited=bool(comment.get("edited")))], st["kind"], st["title"]


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f)


def finish(app, verdict, cid="0"):
    write(os.path.join(copilot_review.recheck_dir(m.review_dir(key(1)), cid), "verdict.json"), verdict)
    app.recheck_procs[(key(1), cid)].code = 0
    app._check_rechecks()


def test_the_explanation_says_whether_the_comment_is_right(app, review):
    info = app.explanation(key(1), "s", comment_of(app))
    assert info["verdict"] == "incorrect"
    assert info["text"] == "**What's wrong**: nothing: salePrice is never 0 (types.ts:8)."  # without the verdict line
    assert where(app, comment_of(app)) == (["Copilot", "Explainer: incorrect"], "you", "Re-check with Copilot")


def test_split_verdict():
    assert explainer.split_verdict("Text.\n\nVerdict: correct") == ("Text.", "correct")
    assert explainer.split_verdict("Text.\n**Verdict:** Partly correct.") == ("Text.", "partly")
    assert explainer.split_verdict("Text.\nVerdict: incorrect: the fix breaks X") == ("Text.", "incorrect")
    assert explainer.split_verdict("No verdict, the verdict is in the text.") == (
        "No verdict, the verdict is in the text.", None)


def test_a_recheck_that_drops_the_comment(app, review):
    comment = comment_of(app)
    assert app.recheck(key(1), "s", comment) is None
    (cid, concerns, options), = review
    assert cid == "0" and "salePrice is never 0" in concerns and concerns.endswith("Verdict: incorrect")
    assert options == {"model": None, "effort": "medium", "context": "long_context"}  # the review settings
    info = app.explanation(key(1), "s", comment)
    assert flow.state(info)["kind"] == "busy" and flow.state(info)["text"] == "Copilot re-checking…"

    finish(app, {"verdict": "rejected", "reason": "Right: types.ts:8 makes salePrice positive."})
    info = app.recheck_info(key(1), "s", "0")
    assert (info["status"], info["outcome"]) == ("done", "dropped") and info["meta"] == "2.5 AIC"
    result = copilot_review.read_result(m.review_dir(key(1)))
    assert [c["title"] for c in result["comments"]] == ["Rounding"]
    assert result["rejected"][0]["title"] == "Sale price 0"
    assert result["rejected"][0]["reason"].startswith("Right: types.ts:8")
    job = app.state["reviews"][key(1)]
    assert (job["comments"], job["must_fix"]) == (1, 0)
    event, = [e for e in history.load(m.history_path()) if e["event"] == "recheck"]
    assert (event["outcome"], event["credits"], event["agents"]) == ("dropped", 2.5, [["Verification", 2.5]])
    month = history.spending(history.load(m.history_path()))[2]
    assert month[1] == 5.0 and month[2] == 0  # its credits and the explanation's count, but neither is a review
    assert where(app, comment, gone=True) == (["Copilot", "Explainer: incorrect", "Copilot dropped it"], "done", None)


PARTLY = ("**Concern:** Removing the fallback already fails a test, so the claim is wrong.\n\n"
          "**What's wrong**: only the guard is untested.\n\n"
          "<corrected-comment>\nLevel: nit\nTitle: Guard untested\n\nThe guard on `a.ts:1` has no test.\n\n"
          "**Concern:** not the explanation's.\n</corrected-comment>\n\nVerdict: partly correct")


def explain_partly(app, text=PARTLY):
    """Explain the first comment again, and have the explainer find it partly correct."""
    comment = comment_of(app)
    app.explain(key(1), "s", comment)
    write_explanation(m.review_dir(key(1)), "0", text)
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    return comment


def test_copilot_gets_the_concern_it_is_asked_to_check(app, review):
    app.recheck(key(1), "s", explain_partly(app))
    (_, concerns, _), = review
    assert concerns.startswith("**Concern:** Removing the fallback already fails a test")
    assert "only the guard is untested" in concerns and concerns.endswith("Verdict: partly")


def test_copilot_gets_claudes_version_of_the_comment(app, review):
    app.recheck(key(1), "s", explain_partly(app))
    (_, concerns, _), = review
    assert ("<suggested-comment>\nLevel: NITPICK\nTitle: Guard untested\n\nThe guard on `a.ts:1` has no test.\n\n"
            "**Concern:** not the explanation's.\n</suggested-comment>\n\nVerdict: partly") in concerns


def test_without_a_version_copilot_gets_only_the_explanation(app, review):
    app.recheck(key(1), "s", comment_of(app))
    (_, concerns, _), = review
    assert "suggested-comment" not in concerns


def test_claudes_version_doesnt_change_the_comment(app, review):
    app.recheck(key(1), "s", explain_partly(app))
    finish(app, {"verdict": "confirmed", "reason": "Holds as it is."})
    assert comment_of(app)["title"] == "Sale price 0"  # only Copilot's verdict changes a comment


def test_comments_corrected_by_claude_earlier_stay_signed_off():
    kept = {"verdict": copilot_review.CORRECTED_BY_CLAUDE, "note": "Narrower."}
    assert copilot_review.verification(kept) == kept
    assert m.ReviewWindow.VERDICTS[copilot_review.CORRECTED_BY_CLAUDE] == "corrected by Claude"


def test_the_explanation_gives_the_comment_as_claude_would_post_it(app, review):
    info = app.explanation(key(1), "s", explain_partly(app))
    assert info["correction"] == {"severity": "NITPICK", "title": "Guard untested",
                                  "body": "The guard on `a.ts:1` has no test.\n\n**Concern:** not the explanation's."}
    assert info["verdict"] == "partly" and info["concern"].startswith("Removing the fallback")
    assert info["text"] == "**What's wrong**: only the guard is untested."
    assert m.ReviewWindow._correction(info) == info["correction"]
    assert m.ReviewWindow._correction(dict(info, stale=True)) is None
    assert m.ReviewWindow._correction(dict(info, verdict="correct")) is None
    past = {k: v for k, v in info.items() if k != "correction"}  # kept before there were any
    assert m.ReviewWindow._correction(past) is None


def test_split_correction():
    block = "<corrected-comment>\n**Level:** SHOULD-FIX\n**Title:** T\n\nB\n\nC\n</corrected-comment>"
    assert explainer.split_correction(f"Before.\n\n{block}\n\nAfter.") == (
        {"severity": "SHOULD-FIX", "title": "T", "body": "B\n\nC"}, "Before.\n\nAfter.")
    assert explainer.split_correction("No version.") == (None, "No version.")
    for broken in ("<corrected-comment>\nJust text.\n</corrected-comment>", "<corrected-comment>\nLevel: NIT\nTitle: T\n\nB"):
        assert explainer.split_correction(broken) == (None, broken)  # stays in the text, to read


def explain_again_prompt(app, monkeypatch, comment):
    """The prompt the explainer gets when the comment is explained again."""
    prompts = []

    def start(key, workdir, cid, session_id, comment, sources=None, rechecked=None, **options):
        prompts.append(explainer.explain_prompt(key, comment, sources, rechecked))
        return FakeProc(4242)

    monkeypatch.setattr(explainer, "start", start)
    app.explain(key(1), "s", comment)
    return prompts[0]


def test_explaining_again_answers_why_copilot_kept_the_comment(app, review, monkeypatch):
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "confirmed", "reason": "Both fallbacks are untested: see total.spec.ts."})
    prompt = explain_again_prompt(app, monkeypatch, comment)
    assert "The concern: Removing the fallback already fails a test" in prompt
    assert "Both fallbacks are untested: see total.spec.ts." in prompt
    assert "{{" not in prompt


def test_copilot_is_not_mentioned_unless_it_kept_the_comment(app, review, monkeypatch):
    comment = explain_partly(app)
    prompt = explain_again_prompt(app, monkeypatch, comment)  # no re-check yet
    assert "{{" not in prompt and "Copilot" not in prompt
    assert "with file paths and lines" in prompt  # the rest of the prompt is there

    corrected = explain_partly(app)
    app.recheck(key(1), "s", corrected)
    finish(app, {"verdict": "corrected", "reason": "Narrowed.", "severity": "nit", "title": "T", "body": "B."})
    assert "Copilot" not in explain_again_prompt(app, monkeypatch, comment_of(app))


def test_copilot_kept_the_text_it_saw_not_a_later_edit(app, review, monkeypatch):
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "confirmed", "reason": "Kept."})
    edited = dict(comment, body="My own words.")
    assert "Copilot" not in explain_again_prompt(app, monkeypatch, edited)


def test_a_recheck_from_before_the_hash_still_counts(app, review, monkeypatch):
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "confirmed", "reason": "Kept for a reason."})
    entry = app.state["reviews"][key(1)]["rechecks"]["0"]
    del entry["hash"], entry["concern"]
    prompt = explain_again_prompt(app, monkeypatch, comment)
    assert "Kept for a reason." in prompt and "The concern: (not recorded)" in prompt


def test_a_dropped_comment_cant_be_rechecked_again(app, review):
    comment = comment_of(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "rejected", "reason": "Right."})
    assert app.recheck(key(1), "s", comment) == "Copilot dropped this comment, or it was pushed: it's no longer in the review."
    assert len(review) == 1  # no second Copilot run
    assert app.recheck_info(key(1), "s", "0")["outcome"] == "dropped"


def test_a_recheck_that_corrects_the_comment(app, review):
    comment = comment_of(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "corrected", "reason": "Real, but the level is wrong.", "severity": "nit",
                 "title": "Sale price 0", "body": "Better as `??`."})
    corrected = comment_of(app)
    assert (corrected["severity"], corrected["body"]) == ("NITPICK", "Better as `??`.")
    assert corrected["verification"]["verdict"] == "corrected"
    info = app.explanation(key(1), "s", corrected)
    assert info["stale"]  # the explainer explained the old text: it explains the new one next
    assert where(app, corrected) == (["Copilot", "Explainer: incorrect", "Copilot corrected it"], "you", "Explain again")


def test_a_recheck_that_keeps_the_comment(app, review):
    app.recheck(key(1), "s", comment_of(app))
    finish(app, {"verdict": "confirmed", "reason": "salePrice can be 0: see the coupon import."})
    # the explainer answers Copilot's reason next
    assert where(app, comment_of(app)) == (["Copilot", "Explainer: incorrect", "Copilot kept it"], "you", "Explain again")


def test_the_open_window_gets_the_verdict(app, review):
    class Window:
        def __init__(self):
            self.result, self.changed = copilot_review.read_result(m.review_dir(key(1))), 0

        def result_changed(self):
            self.changed += 1

        def explanation_changed(self):
            pass

        def tick(self):
            pass

    window = app.windows[key(1)] = Window()
    app.recheck(key(1), "s", comment_of(app))
    finish(app, {"verdict": "rejected", "reason": "Not real."})
    assert window.changed == 1 and [c["title"] for c in window.result["comments"]] == ["Rounding"]
    assert [c["title"] for c in copilot_review.read_result(m.review_dir(key(1)))["comments"]] == ["Rounding"]


def test_a_recheck_needs_a_current_explanation_and_budget(app, review, monkeypatch):
    other = comment_of(app, 1)
    assert app.recheck(key(1), "s", other).startswith("Explain the comment first")
    monkeypatch.setattr(app, "_over_budget", lambda: True)
    assert app.recheck(key(1), "s", comment_of(app)) == "The monthly AI credit budget is used up."
    assert review == []


def test_a_recheck_without_a_verdict_fails(app, review):
    app.recheck(key(1), "s", comment_of(app))
    app.recheck_procs[(key(1), "0")].code = 0
    app._check_rechecks()
    info = app.recheck_info(key(1), "s", "0")
    assert info["status"] == "failed" and info["error"].startswith("Copilot finished without a verdict")
    assert [c["title"] for c in comment_of_all(app)] == ["Sale price 0", "Rounding"]  # nothing changed


def comment_of_all(app):
    return copilot_review.read_result(m.review_dir(key(1)))["comments"]


def test_discarding_the_review_stops_its_recheck(app, review, monkeypatch):
    stopped = []
    monkeypatch.setattr(copilot_review, "stop", stopped.append)
    app.recheck(key(1), "s", comment_of(app))
    app._drop_review(key(1))
    assert stopped == [5151]


def test_read_recheck_validates(tmp_path):
    def verdict(data):
        write(os.path.join(copilot_review.recheck_dir(str(tmp_path), "3"), "verdict.json"), data)
        return copilot_review.read_recheck(str(tmp_path), "3")

    assert verdict({"verdict": "confirmed", "reason": " ok "}) == {"verdict": "confirmed", "reason": "ok"}
    assert verdict({"verdict": "question", "reason": "r", "severity": "MUST-FIX", "title": "T", "body": "B?"})[
        "severity"] == "QUESTION"  # a question is a QUESTION, whatever level it says
    with pytest.raises(RuntimeError, match="without the corrected comment"):
        verdict({"verdict": "corrected", "reason": "r"})
    with pytest.raises(RuntimeError, match="isn't one of"):
        verdict({"verdict": "maybe"})


def test_the_recheck_prompt_says_how_to_weigh_a_suggested_comment():
    with open(copilot_review.RECHECK_PROMPT_PATH) as f:
        prompt = f.read()
    assert "`<suggested-comment>`" in prompt and "A suggested comment is a proposal" in prompt


def test_the_recheck_prompt_has_the_comment_and_the_concerns():
    comment = dict(COMMENTS[0], id=7, edited=False)
    prompt = copilot_review.recheck_prompt("acme/web#1", comment, "It's wrong: see types.ts:8.",
                                           "recheck/7/verdict.json")
    assert "{{" not in prompt and "acme/web#1" in prompt
    assert '"title": "Sale price 0"' in prompt and '"id": 0' in prompt and "verification" not in prompt
    assert "It's wrong: see types.ts:8." in prompt and "`recheck/7/verdict.json`" in prompt
    assert "`prr-verify`" in prompt


def test_an_explanation_without_a_verdict_is_marked_grey(app, review):
    info = dict(app.explanation(key(1), "s", comment_of(app)), verdict=None, steps=[])  # e.g. before verdicts
    assert [label for label, tone in flow.trail(info)] == ["Copilot", "Explainer: no verdict"]
    assert flow.trail(info)[1][1] == "gray"
    assert flow.state(info)["kind"] == "you" and flow.state(info)["title"] == "Explain again"


class WindowStub:
    """Just what ReviewWindow.explanation_changed needs, without AppKit."""

    def __init__(self, comments, verdicts):
        self.verdicts, self.comments, self.pane = verdicts, comments, None
        self.actions = {"explanation": lambda c: {"status": "done", "stale": False,
                                                  "verdict": self.verdicts.get(c["id"])}}
        self.doubted = {c["id"] for c in comments if self._doubtful(c)}
        self.picked = [c["id"] not in self.doubted for c in comments]
        self.unticked = set(self.doubted)
        self.chosen = set()

    def _doubtful(self, c):
        return m.ReviewWindow._doubtful(self, c)

    def _agreed(self, c):
        return m.ReviewWindow._agreed(self, c)

    def _rebuild(self):
        pass

    def changed(self):
        m.ReviewWindow.explanation_changed(self)


def test_an_overstated_or_wrong_comment_is_unticked_once():
    comments = [{"id": 0}, {"id": 1}, {"id": 2}]
    window = WindowStub(comments, {0: "partly"})
    assert window.picked == [False, True, True]  # explained before the window opened
    window.verdicts.update({1: "incorrect", 2: "correct"})
    window.changed()
    assert window.picked == [False, False, True]
    window.picked[1] = True  # I tick it again: push it anyway
    window.changed()  # another explanation finishes
    assert window.picked == [False, True, True]


def test_a_comment_found_correct_after_all_is_ticked_again():
    comments = [{"id": 0}, {"id": 1}, {"id": 2}]
    window = WindowStub(comments, {0: "partly", 1: "incorrect", 2: "partly"})
    assert window.picked == [False, False, False]
    window.unticked.discard(2)  # I untick it myself: it stays unticked
    window.verdicts.update({0: None, 1: None, 2: None})  # re-checked and corrected: the explanations are stale
    window.changed()
    assert window.picked == [False, False, False]
    window.verdicts.update({0: "correct", 1: "partly", 2: "correct"})  # explained again
    window.changed()
    assert window.picked == [True, False, False]
    window.picked[0] = False  # I untick it: another explanation doesn't tick it again
    window.changed()
    assert window.picked == [False, False, False]


def test_the_prompts_ask_for_facts_not_overstatement():
    assert "**Facts rule.**" in open(copilot_review.PROMPT_PATH).read()
    for agent in copilot_review.CHECKERS:
        with open(os.path.join(copilot_review.COPILOT_DIR, ".github", "agents", f"{agent}.agent.md")) as f:
            assert "**Facts only.**" in f.read(), agent
    with open(os.path.join(copilot_review.COPILOT_DIR, ".github", "agents", "prr-verify.agent.md")) as f:
        assert "**Is it overstated?**" in f.read()
    with open(explainer.PROMPT_PATH) as f:
        assert "overstated" in f.read()


def test_explain_all_explains_only_what_has_no_current_explanation():
    infos = {0: {"status": None}, 1: {"status": "running"}, 2: {"status": "done", "stale": False, "verdict": "correct"},
             3: {"status": "done", "stale": True, "verdict": "correct"}, 4: {"status": "failed"},
             5: {"status": "done", "stale": False, "verdict": None}}
    started = []

    class Stub:
        comments, explaining = [{"id": i} for i in infos], None
        actions = {"explanation": lambda c: dict({"stale": False, "verdict": None}, **infos[c["id"]]),
                   "explain": lambda c: started.append(c["id"])}

        def _unexplained(self):
            return m.ReviewWindow._unexplained(self)

        def explanation_changed(self):
            pass

    stub = Stub()
    m.ReviewWindow._explain_all(stub)
    assert started == [0, 3, 4, 5]  # not the running one, nor the current one
    assert stub.explaining == {"id": 0}


def test_the_concern_comes_first_in_the_colour_of_the_verdict():
    text = "**Concern:** It overstates the overlap.\n\n**What's wrong**: the spec loads no CSS.\n\nVerdict: partly correct"
    text, verdict = explainer.split_verdict(text)
    concern, rest = explainer.split_concern(text)
    assert (verdict, concern, rest) == ("partly", "It overstates the overlap.", "**What's wrong**: the spec loads no CSS.")
    assert explainer.split_concern("**What's wrong**: nothing.") == (None, "**What's wrong**: nothing.")
    info = {"status": "done", "stale": False, "verdict": "partly", "concern": concern}
    assert m.ReviewWindow._concern(info) == ("It overstates the overlap.", m.AMBER)
    assert m.ReviewWindow._concern(dict(info, verdict="incorrect"))[1] == m.RED
    assert m.ReviewWindow._concern(dict(info, verdict="correct")) is None
    assert m.ReviewWindow._concern(dict(info, stale=True)) is None  # the comment changed since


def test_the_checks_colours_can_be_changed(app):
    assert m.agent_colors(app.config)["code"] == m.hex_rgb(m.AGENT_COLORS["prr-code"])

    class Window:
        colors = None

        def set_colors(self, colors):
            self.colors = colors

        def tick(self):
            pass

    window = app.windows[key(1)] = Window()
    app.set_agent_color("prr-code", (1.0, 0.0, 0.5))
    assert m.load_config()["copilot_agent_colors"] == {"prr-code": "#FF0080"}
    assert window.colors["code"] == m.hex_rgb("#FF0080")  # open review windows follow
    app.set_agent_color("prr-code", m.hex_rgb(m.AGENT_COLORS["prr-code"]))  # back to its default
    assert m.load_config()["copilot_agent_colors"] == {}
    m.save_config(dict(m.load_config(), copilot_agent_colors={"prr-code": "red", "prr-gone": "#FFFFFF",
                                                              "prr-docs": "#112233"}))
    assert m.load_config()["copilot_agent_colors"] == {"prr-docs": "#112233"}


def open_window(comments, past=None):
    """A ReviewWindow of these comments as its methods see it, without AppKit."""
    class Label:
        def setStringValue_(self, text):
            self.text = text

    window = m.ReviewWindow.__new__(m.ReviewWindow)
    window.__dict__.update(
        pr={"author": "ann"}, aic={"total": 1.5}, stale=False, past=past, sub=Label(), pane=None,
        comments=list(comments), result={"comments": list(comments)}, picked=[True] * len(comments),
        doubted=set(), unticked=set(), chosen=set(), editing={}, editors={}, _rebuild=lambda: None,
        actions={"explanation": lambda c: {"status": "done", "stale": False, "verdict": None}})
    return window


def test_the_window_counts_what_is_left_once_a_recheck_drops_a_comment():
    comments = [dict(c, id=i) for i, c in enumerate(COMMENTS)]
    window = open_window(comments)
    # explanations without a verdict: each waits for me to explain it again
    assert window._subtitle() == "by ann · 2 comments to push · 1.5 AI credits in total · 2 waiting for you"
    window.result["comments"].pop(0)
    window.result_changed()
    assert window.sub.text == "by ann · 1 comment to push · 1.5 AI credits in total · 1 waiting for you"
    window.result["comments"].pop(0)
    window.result_changed()
    assert window.sub.text == "by ann · Nothing to push · 1.5 AI credits in total"


def test_a_past_review_says_what_became_of_it():
    window = open_window([dict(COMMENTS[0], id=0)], past={"line": "approved"})
    assert window._subtitle() == "by ann · approved · 1.5 AI credits in total"


# where a comment is in the loop: the explainer explains, Copilot re-checks, until both agree

def test_the_loop_goes_round_until_both_agree(app, review):
    assert where(app, comment_of(app)) == (["Copilot", "Explainer: incorrect"], "you", "Re-check with Copilot")
    app.recheck(key(1), "s", comment_of(app))
    finish(app, {"verdict": "confirmed", "reason": "salePrice can be 0: see the coupon import."})
    explain_partly(app)  # the explainer answers Copilot's reason, and still finds it overstated
    trail = ["Copilot", "Explainer: incorrect", "Copilot kept it", "Explainer: partly correct"]
    assert where(app, comment_of(app)) == (trail, "you", "Re-check with Copilot (round 2)")
    app.recheck(key(1), "s", comment_of(app))
    assert where(app, comment_of(app))[1] == "busy"
    finish(app, {"verdict": "corrected", "reason": "Only the guard is untested.", "severity": "nit",
                 "title": "Guard untested", "body": "The guard on `a.ts:1` has no test."})
    trail.append("Copilot corrected it")
    assert where(app, comment_of(app)) == (trail, "you", "Explain again")
    explain_partly(app, "**What's wrong**: the guard has no test.\n\nVerdict: correct")
    assert where(app, comment_of(app)) == (trail + ["Explainer agrees"], "done", None)
    info = app.explanation(key(1), "s", comment_of(app))
    assert flow.state(info)["text"] == "both agree"


def test_an_edit_is_a_step_of_mine(app, review):
    result = copilot_review.read_result(m.review_dir(key(1)))
    app._save_edits(key(1), "s", result)  # nothing changed: no step
    assert [s["who"] for s in app.state["reviews"][key(1)]["steps"]["0"]] == ["explainer"]
    edited = next(c for c in result["comments"] if c["id"] == 0)
    edited.update(body="Use `??` here.", edited=True)
    app._save_edits(key(1), "s", result)
    assert where(app, edited) == (["Copilot", "Explainer: incorrect", "you edited it"], "you", "Explain again")
    assert flow.state(app.explanation(key(1), "s", edited))["text"] == "edited since the explanation"
    explain_partly(app, "**What's wrong**: nothing now.\n\nVerdict: correct")
    assert flow.state(app.explanation(key(1), "s", comment_of(app)), edited=True)["text"] == \
        "Explainer agrees with your edit"


def test_a_comment_edited_before_its_first_explanation():
    info = {"status": None, "steps": []}
    assert [label for label, _ in flow.trail(info, edited=True)] == ["Copilot", "you edited it"]
    st = flow.state(info, edited=True)
    assert (st["kind"], st["title"]) == ("you", "Explain")


def test_steps_of_a_review_from_before_they_were_kept_come_from_its_last_explanation_and_recheck():
    kept_then_explained = {"status": "done", "verdict": "partly", "finished": 30,
                           "recheck": {"status": "done", "outcome": "kept", "finished": 20}}
    assert [label for label, _ in flow.trail(kept_then_explained)] == [
        "Copilot", "Copilot kept it", "Explainer: partly correct"]
    assert flow.state(kept_then_explained)["action"] == "recheck"
    explained_then_kept = dict(kept_then_explained, finished=10)
    assert flow.state(explained_then_kept)["title"] == "Explain again"  # the explainer answers Copilot next


def test_a_failed_recheck_is_tried_again():
    info = {"status": "done", "verdict": "incorrect", "finished": 10, "steps": [{"who": "explainer", "verdict": "incorrect"}],
            "recheck": {"status": "failed", "error": "No verdict.", "finished": 20}}
    st = flow.state(info)
    assert (st["kind"], st["text"], st["title"]) == ("you", "the re-check failed", "Re-check with Copilot")


def test_a_failed_explanation_is_tried_again():
    st = flow.state({"status": "failed", "steps": []})
    assert (st["kind"], st["title"]) == ("you", "Explain again")


def test_a_past_review_shows_the_loop_without_a_next_step():
    info = {"status": "done", "verdict": "partly", "steps": [{"who": "explainer", "verdict": "partly"}]}
    assert flow.state(info, past=True)["action"] is None
    assert flow.state(dict(info, verdict="correct"), past=True)["text"] == "both agree"
    assert flow.state({"status": None}, past=True)["kind"] is None


def test_a_long_loop_keeps_the_first_and_latest_steps():
    rounds = [{"who": "explainer", "verdict": "partly"}, {"who": "copilot", "outcome": "kept"}] * 5
    labels = [label for label, _ in flow.trail({"steps": rounds})]
    assert len(labels) == flow.LONG and labels[:2] == ["Copilot", "…"]
    assert labels[-1] == "Copilot kept it"


def test_a_row_shows_only_the_latest_step():
    rounds = [{"who": "explainer", "verdict": "partly"}, {"who": "copilot", "outcome": "kept"}] * 3
    assert flow.trail({"steps": rounds}, latest=True) == [("Copilot kept it", "plain")]
    assert flow.trail({"status": None}, latest=True) == []  # just written: nothing after Copilot yet
    assert flow.trail({"status": None}, edited=True, latest=True) == [("you edited it", "plain")]


def test_the_tally():
    states = [{"kind": "you", "text": ""}, {"kind": "you", "text": ""}, {"kind": "busy", "text": ""},
              {"kind": "done", "text": "both agree"}, {"kind": "done", "text": "dropped"}]
    assert flow.counts(states) == "2 waiting for you · 1 running · 1 agreed"
    assert flow.counts([]) == ""


def test_explain_again_waits_for_copilots_verdict():
    """Explain again during a re-check would explain a comment Copilot may be about to change."""
    explained = []
    window = m.ReviewWindow.__new__(m.ReviewWindow)
    info = {"status": "done", "recheck": {"status": "running"}}
    window.__dict__.update(explaining={"id": 0}, explanation_changed=lambda: None,
                           actions={"explanation": lambda c: info, "explain": explained.append,
                                    "stop_explain": explained.append})
    window._again()
    assert explained == []
    info["recheck"] = {"status": "done", "outcome": "kept"}
    window._again()
    assert explained == [{"id": 0}]


def test_each_state_says_whats_going_on_and_what_to_do():
    busy = flow.state({"status": "done", "verdict": "partly", "recheck": {"status": "running"}})
    assert (busy["kind"], busy["action"]) == ("busy", None) and busy["why"].startswith("Copilot is checking")
    assert flow.state({"status": "running"})["why"].startswith("The explainer is reading")
    mine = flow.state({"status": "done", "verdict": "partly", "steps": [{"who": "explainer", "verdict": "partly"}]})
    assert mine["why"] == ("The explainer disagrees with the comment: have Copilot check its concerns. "
                           "Click Re-check with Copilot.")
    agreed = flow.state({"status": "done", "verdict": "correct", "steps": [{"who": "explainer", "verdict": "correct"}]})
    assert agreed["why"].endswith("Nothing left to do.")


def test_steps_from_when_claude_code_explained_read_as_the_explainers():
    """A past review keeps its steps as they were taken."""
    info = {"status": "done", "verdict": "correct", "steps": [
        {"who": "claude", "verdict": "partly"}, {"who": "copilot", "outcome": "corrected"},
        {"who": "claude", "verdict": "correct"}]}
    assert [label for label, _ in flow.trail(info)] == [
        "Copilot", "Explainer: partly correct", "Copilot corrected it", "Explainer agrees"]
    assert flow.state(info)["text"] == "both agree"


def test_an_edit_after_a_failed_recheck_asks_for_an_explanation_first():
    """A re-check needs a current explanation: Re-check with Copilot would be refused."""
    info = {"status": "done", "verdict": "incorrect", "finished": 10, "stale": True,
            "steps": [{"who": "explainer", "verdict": "incorrect"}, {"who": "you"}],
            "recheck": {"status": "failed", "finished": 20}}
    st = flow.state(info)
    assert (st["action"], st["text"]) == ("explain", "edited since the explanation")


def test_an_edit_while_it_is_explained_comes_after_its_verdict(app, review):
    """the explainer explained the text from before the edit: its verdict goes before the edit in the trail."""
    explain_again = comment_of(app)
    app.explain(key(1), "s", explain_again)
    result = copilot_review.read_result(m.review_dir(key(1)))
    edited = next(c for c in result["comments"] if c["id"] == 0)
    edited.update(body="Use `??` here.", edited=True)
    app._save_edits(key(1), "s", result)  # while the explainer explains
    write_explanation(m.review_dir(key(1)), "0", "**What's wrong**: nothing.\n\nVerdict: correct")
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    trail, kind, title = where(app, edited)
    assert trail == ["Copilot", "Explainer: incorrect", "Explainer agrees", "you edited it"]
    assert (kind, title) == ("you", "Explain again")


def test_edits_in_a_row_are_one_step(app, review):
    result = copilot_review.read_result(m.review_dir(key(1)))
    edited = next(c for c in result["comments"] if c["id"] == 0)
    for body in ("Use `??` here.", "Use `??` instead of `||`."):
        edited.update(body=body, edited=True)
        app._save_edits(key(1), "s", result)
    assert where(app, edited)[0] == ["Copilot", "Explainer: incorrect", "you edited it"]


def test_the_pane_isnt_redrawn_under_a_selection():
    """Every second while the explainer or Copilot works: not while I'm selecting text in the pane, which it would clear."""
    from types import SimpleNamespace

    class Label:
        def setStringValue_(self, text):
            self.text = text

    selection = SimpleNamespace(length=0)
    filled = []
    window = m.ReviewWindow.__new__(m.ReviewWindow)
    window.__dict__.update(
        explaining={"id": 0}, _fill_pane=lambda scroll=True: filled.append(scroll),
        pane={"text": SimpleNamespace(selectedRange=lambda: selection), "meta": Label()},
        actions={"explanation": lambda c: {"status": "running", "meta": "Opus · high effort · 0:42",
                                           "recheck": None}})
    window.tick()
    assert filled == [False]
    selection.length = 5
    window.tick()
    assert filled == [False] and window.pane["meta"].text == "Opus · high effort · 0:42"


def test_an_edit_before_explaining_again_isnt_merged_with_one_made_during_it(app, review, monkeypatch):
    """the explainer explained the first edit: the second one, made while it worked, is a step of its own after it."""
    clock = iter(range(1000, 2000, 10))
    monkeypatch.setattr(m.time, "time", lambda: next(clock))
    result = copilot_review.read_result(m.review_dir(key(1)))
    edited = next(c for c in result["comments"] if c["id"] == 0)
    edited.update(body="Use `??` here.", edited=True)
    app._save_edits(key(1), "s", result)
    app.explain(key(1), "s", edited)
    edited.update(body="Use `??` instead of `||`.")
    app._save_edits(key(1), "s", result)  # while the explainer explains the first edit
    write_explanation(m.review_dir(key(1)), "0", "**What's wrong**: nothing.\n\nVerdict: correct")
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    assert where(app, edited)[0] == ["Copilot", "Explainer: incorrect", "you edited it", "Explainer agrees", "you edited it"]


def stub_window(comment, info, editing=None):
    """A ReviewWindow showing one comment, as its methods see it, without AppKit."""
    started = []
    window = m.ReviewWindow.__new__(m.ReviewWindow)
    window.__dict__.update(
        comments=[comment], past=None, explaining=comment, editing=editing or {}, step_error=None,
        explanation_changed=lambda: None, pane={"text": None},
        actions={"explanation": lambda c: info, "recheck": lambda c: started.append(c) or None,
                 "explain": started.append})
    return window, started


def test_no_edit_while_copilot_rechecks_the_comment():
    """Copilot's verdict is about the text it was given: a correction would replace the edit."""
    comment = {"id": 0, "edited": False}
    info = {"status": "done", "verdict": "partly", "stale": False, "recheck": {"status": "running"}}
    window, _ = stub_window(comment, info)
    assert not window._can_edit(comment)
    info["recheck"] = {"status": "done", "outcome": "kept"}
    assert window._can_edit(comment)


def test_no_recheck_while_the_comment_is_being_edited():
    comment = {"id": 0, "edited": False}
    info = {"status": "done", "verdict": "partly", "stale": False, "recheck": None,
            "steps": [{"who": "explainer", "verdict": "partly"}]}
    window, started = stub_window(comment, info, editing={0: {"body": "draft"}})
    window._step(comment)
    assert started == [] and window.step_error.startswith("Save or cancel your edit")
    window.editing = {}
    window._step(comment)
    assert started == [comment] and window.step_error is None


def test_every_explanation_and_recheck_counts_in_the_reviews_cost(app, review):
    """Each run costs 2.5 here; the review itself 1.0. Explain again and later rounds replace a comment's latest
    explanation and re-check, but what they cost stays counted."""
    app.recheck(key(1), "s", comment_of(app))
    finish(app, {"verdict": "confirmed", "reason": "It holds."})
    app.recheck(key(1), "s", explain_partly(app))
    finish(app, {"verdict": "confirmed", "reason": "Still holds."})
    job = app.state["reviews"][key(1)]
    assert app.spending(job) == {"review": 1.0, "explain": [2, 5.0], "recheck": [2, 5.0], "total": 11.0}
    detail = app._review_detail(job, app.info["acme/web"]["prs"][0], NOW)
    assert any(text == " · 11.0 AIC" for text, _ in detail)  # the row: the whole cost, not only the review's
    again = m.PRReviewerApp()  # kept across a restart
    assert again.spending(again.state["reviews"][key(1)])["total"] == 11.0


def test_a_review_from_before_the_tally_counts_its_latest_runs(app, review):
    app.recheck(key(1), "s", comment_of(app))
    finish(app, {"verdict": "confirmed", "reason": "It holds."})
    del app.state["reviews"][key(1)]["spent"]  # as an older version left it
    app._save_state()
    again = m.PRReviewerApp()
    assert again.state["reviews"][key(1)]["spent"] == {"explain": [1, 2.5], "recheck": [1, 2.5]}
