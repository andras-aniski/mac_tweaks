"""Claude's verdict on a comment, and the re-check by Copilot's verifier that keeps, corrects or drops it."""
import json
import os

import pytest

import claude_explain
import copilot_review
import history
import pr_reviewer as m
from conftest import NOW, key, load, make_pr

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
    """A finished review of acme/web#1 with two comments, the first one explained by Claude as incorrect; Claude,
    Copilot and the checkout stubbed. Returns the re-checks started: (comment id, concerns, options)."""
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "abc", "started": NOW, "comments": 2,
                                     "must_fix": 1, "credits": {"total": 1.0, "agents": []}}
    workdir = m.review_dir(key(1))
    os.makedirs(workdir)
    with open(os.path.join(workdir, "result.json"), "w") as f:
        json.dump({"summary": "S", "comments": COMMENTS}, f)
    monkeypatch.setattr(claude_explain, "acquire_checkout", lambda *args: None)
    monkeypatch.setattr(claude_explain, "release_checkout", lambda *args: None)
    monkeypatch.setattr(claude_explain, "start", lambda *args, **kwargs: FakeProc(4242))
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
    write(claude_explain.output_path(workdir, "0"), {
        "type": "result", "subtype": "success", "is_error": False, "duration_ms": 1000, "modelUsage": {},
        "result": "**What's wrong**: nothing: salePrice is never 0 (types.ts:8).\n\nVerdict: incorrect"})
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    return started


def comment_of(app, cid=0):
    result = copilot_review.read_result(m.review_dir(key(1)))
    return next(c for c in result["comments"] if c["id"] == cid)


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
    assert m.ReviewWindow._mark(info) == ("explanation: incorrect", m.RED)


def test_split_verdict():
    assert claude_explain.split_verdict("Text.\n\nVerdict: correct") == ("Text.", "correct")
    assert claude_explain.split_verdict("Text.\n**Verdict:** Partly correct.") == ("Text.", "partly")
    assert claude_explain.split_verdict("Text.\nVerdict: incorrect: the fix breaks X") == ("Text.", "incorrect")
    assert claude_explain.split_verdict("No verdict, the verdict is in the text.") == (
        "No verdict, the verdict is in the text.", None)


def test_a_recheck_that_drops_the_comment(app, review):
    comment = comment_of(app)
    assert app.recheck(key(1), "s", comment) is None
    (cid, concerns, options), = review
    assert cid == "0" and "salePrice is never 0" in concerns and concerns.endswith("Verdict: incorrect")
    assert options == {"model": None, "effort": "medium", "context": "long_context"}  # the review settings
    assert m.ReviewWindow._mark(app.explanation(key(1), "s", comment)) == ("re-checking with Copilot…", m.BLUE)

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
    assert month[1] == 2.5 and month[2] == 0  # its credits count, but it isn't a review


PARTLY = ("**Concern:** Removing the fallback already fails a test, so the claim is wrong.\n\n"
          "**What's wrong**: only the guard is untested.\n\n"
          "<corrected-comment>\nLevel: nit\nTitle: Guard untested\n\nThe guard on `a.ts:1` has no test.\n\n"
          "**Concern:** not the explanation's.\n</corrected-comment>\n\nVerdict: partly correct")


def explain_partly(app, text=PARTLY):
    """Explain the first comment again, and have Claude find it partly correct."""
    comment = comment_of(app)
    app.explain(key(1), "s", comment)
    write(claude_explain.output_path(m.review_dir(key(1)), "0"), {
        "type": "result", "subtype": "success", "is_error": False, "duration_ms": 1000, "modelUsage": {},
        "result": text})
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    return comment


def test_copilot_gets_the_concern_it_is_asked_to_check(app, review):
    app.recheck(key(1), "s", explain_partly(app))
    (_, concerns, _), = review
    assert concerns.startswith("**Concern:** Removing the fallback already fails a test")
    assert "only the guard is untested" in concerns and concerns.endswith("Verdict: partly")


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
    assert claude_explain.split_correction(f"Before.\n\n{block}\n\nAfter.") == (
        {"severity": "SHOULD-FIX", "title": "T", "body": "B\n\nC"}, "Before.\n\nAfter.")
    assert claude_explain.split_correction("No version.") == (None, "No version.")
    for broken in ("<corrected-comment>\nJust text.\n</corrected-comment>", "<corrected-comment>\nLevel: NIT\nTitle: T\n\nB"):
        assert claude_explain.split_correction(broken) == (None, broken)  # stays in the text, to read


def test_using_claudes_version_replaces_the_comment_and_explains_it_afresh(app, review):
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "confirmed", "reason": "Copilot disagrees."})  # the deadlock: Copilot kept it
    assert app.recheck_info(key(1), "s", "0")["outcome"] == "kept"

    assert app.use_correction(key(1), "s", comment) is None
    result = copilot_review.read_result(m.review_dir(key(1)))
    corrected = next(c for c in result["comments"] if c["id"] == 0)
    assert (corrected["severity"], corrected["title"]) == ("NITPICK", "Guard untested")
    assert corrected["path"] == "a.ts" and corrected["line"] == 1  # on the same line
    assert corrected["verification"]["verdict"] == copilot_review.CORRECTED_BY_CLAUDE
    assert corrected["verification"]["note"].startswith("Removing the fallback")
    assert [c["id"] for c in result["comments"]] == [1, 0]  # sorted by its new level
    job = app.state["reviews"][key(1)]
    assert job["must_fix"] == 0

    info = app.explanation(key(1), "s", corrected)
    assert info["status"] == "running" and not info["stale"]  # a new explanation, of the new text
    assert info["correction"] is None and info["recheck"] is None  # Copilot's verdict was on the old text
    write(claude_explain.output_path(m.review_dir(key(1)), "0"), {
        "type": "result", "subtype": "success", "is_error": False, "duration_ms": 1000, "modelUsage": {},
        "result": "**What's wrong**: the guard is untested.\n\nVerdict: correct"})
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    assert m.ReviewWindow._mark(app.explanation(key(1), "s", corrected)) == ("explanation agrees", m.GREEN)


def test_claudes_version_is_only_used_on_the_text_it_was_written_for(app, review):
    comment = comment_of(app)
    assert app.use_correction(key(1), "s", comment).startswith("This explanation has no corrected comment")  # none
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    assert app.use_correction(key(1), "s", comment).startswith("Copilot is re-checking")
    finish(app, {"verdict": "confirmed", "reason": "Kept."})
    edited = dict(comment, body="My own words.")
    assert app.use_correction(key(1), "s", edited).startswith("This explanation has no corrected comment")
    assert comment_of(app)["title"] == "Sale price 0"  # nothing changed


def test_a_comment_gone_meanwhile_cant_take_claudes_version(app, review):
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "rejected", "reason": "Not real."})
    assert app.use_correction(key(1), "s", comment).startswith("Copilot dropped this comment")


def explain_again_prompt(app, monkeypatch, comment):
    """The prompt Claude gets when the comment is explained again."""
    prompts = []

    def start(key, workdir, cid, comment, sources=None, rechecked=None, **options):
        prompts.append(claude_explain.explain_prompt(key, comment, sources, rechecked))
        return FakeProc(4242)

    monkeypatch.setattr(claude_explain, "start", start)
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
    assert "Kept for a reason." in prompt and "The concern: (it wasn't kept)" in prompt


def test_claudes_version_is_explained_without_copilots_reason(app, review, monkeypatch):
    comment = explain_partly(app)
    app.recheck(key(1), "s", comment)
    finish(app, {"verdict": "confirmed", "reason": "About the old text."})
    prompts = []
    monkeypatch.setattr(claude_explain, "start", lambda key, workdir, cid, comment, sources=None, rechecked=None, **o: (
        prompts.append(claude_explain.explain_prompt(key, comment, sources, rechecked)), FakeProc(4242))[1])
    assert app.use_correction(key(1), "s", comment) is None
    assert "About the old text." not in prompts[0] and "Guard untested" in prompts[0]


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
    assert info["stale"] and m.ReviewWindow._mark(info) is None  # Claude explained the old text


def test_a_recheck_that_keeps_the_comment(app, review):
    app.recheck(key(1), "s", comment_of(app))
    finish(app, {"verdict": "confirmed", "reason": "salePrice can be 0: see the coupon import."})
    info = app.explanation(key(1), "s", comment_of(app))
    assert m.ReviewWindow._mark(info) == ("explanation: incorrect · Copilot re-checked and kept it", m.RED)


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


def test_the_recheck_prompt_has_the_comment_and_the_concerns():
    comment = dict(COMMENTS[0], id=7, edited=False)
    prompt = copilot_review.recheck_prompt("acme/web#1", comment, "It's wrong: see types.ts:8.",
                                           "recheck/7/verdict.json")
    assert "{{" not in prompt and "acme/web#1" in prompt
    assert '"title": "Sale price 0"' in prompt and '"id": 0' in prompt and "verification" not in prompt
    assert "It's wrong: see types.ts:8." in prompt and "`recheck/7/verdict.json`" in prompt
    assert "`prr-verify`" in prompt


def test_an_explanation_without_a_verdict_is_marked_grey(app, review):
    info = dict(app.explanation(key(1), "s", comment_of(app)), verdict=None)  # e.g. explained before verdicts
    assert m.ReviewWindow._mark(info) == ("explanation without a verdict: explain again", m.GRAY)


class WindowStub:
    """Just what ReviewWindow.explanation_changed needs, without AppKit."""

    def __init__(self, comments, verdicts):
        self.verdicts, self.comments, self.pane = verdicts, comments, None
        self.actions = {"explanation": lambda c: {"status": "done", "stale": False,
                                                  "verdict": self.verdicts.get(c["id"])}}
        self.doubted = {c["id"] for c in comments if self._doubtful(c)}
        self.picked = [c["id"] not in self.doubted for c in comments]
        self.unticked = set(self.doubted)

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
    with open(claude_explain.PROMPT_PATH) as f:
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
    text, verdict = claude_explain.split_verdict(text)
    concern, rest = claude_explain.split_concern(text)
    assert (verdict, concern, rest) == ("partly", "It overstates the overlap.", "**What's wrong**: the spec loads no CSS.")
    assert claude_explain.split_concern("**What's wrong**: nothing.") == (None, "**What's wrong**: nothing.")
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
