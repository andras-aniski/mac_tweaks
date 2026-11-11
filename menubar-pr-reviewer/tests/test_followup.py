"""Follow-up: whether the author addressed my earlier comments, and raising again the ones resolved without a fix."""
import json
import os

import pr_reviewer as m
from conftest import NOW, key, load, make_pr

cr = m.copilot_review


def thread(*comments, resolved=False, outdated=False, path="src/a.ts", line=12):
    return {"resolved": resolved, "outdated": outdated, "path": path, "line": line, "original_line": 9,
            "comments": [{"id": 100 + i, "author": who, "body": body, "url": f"https://github.com/c/{100 + i}"}
                         for i, (who, body) in enumerate(comments)]}


THREADS = [
    thread(("Me", "**[SHOULD-FIX]** (Technical correctness) Keep a zero price\n\n`||` drops 0."), ("ann", "Done."),
           resolved=True),
    thread(("bob", "Rename this?")),  # not mine
    thread(("me", "Why a new helper?"), outdated=True, line=None),
]


def test_previous_comments_are_my_threads_and_each_part_of_my_review_texts():
    existing = [
        {"author": "me", "path": None, "line": None, "url": "https://github.com/r/1",
         "body": "Summary of the PR.\n\n---\n\n**[QUESTION]** (Docs alignment) Docs?\n\n`README.md`\n\nWhere?"},
        {"author": "bob", "path": None, "line": None, "url": "https://github.com/r/2", "body": "LGTM"},
        {"author": "me", "path": None, "line": None, "url": "https://github.com/r/3", "body": "", "approved": True},
        {"author": "me", "path": None, "line": None, "url": "https://github.com/r/4",
         "body": "LGTM\n\n---\n\n**[CONSIDER]** Front matter\n\n```yaml\n---\ntitle: x\n---\n```\n\nHeading\n---\nText"},
    ]
    items = cr.previous_comments("ME", THREADS, existing)
    assert [(i["id"], i["kind"], i["resolved"], i["severity"], i["title"]) for i in items] == [
        ("C1", "thread", True, "SHOULD-FIX", "Keep a zero price"),
        ("C2", "thread", False, None, "Why a new helper?"),
        ("C3", "general", None, None, "Summary of the PR."),
        ("C4", "general", None, "QUESTION", "Docs?"),
        ("C5", "general", None, None, "LGTM"),
        ("C6", "general", None, "CONSIDER", "Front matter"),  # one part: --- in code and under a heading stay
    ]
    assert items[5]["body"].endswith("title: x\n---\n```\n\nHeading\n---\nText")
    assert cr.actionable(items) == 4  # the threads and the comments with a level: not a summary or an LGTM
    assert cr.actionable([i for i in items if i["kind"] == "general" and not i["severity"]]) == 0
    assert items[0]["replies"] == [{"author": "ann", "body": "Done."}] and items[0]["line"] == 12
    assert items[1]["line"] == 9 and items[1]["outdated"]  # outdated: where it was when I made it
    text = cr.previous_markdown(items)
    assert "## C1 · thread on src/a.ts:12 · resolved\n\nhttps://github.com/c/100\n\n" in text
    assert "### Replies\n\n- ann:\n\nDone.\n" in text
    assert "## C2 · thread on src/a.ts:9 · open, outdated" in text
    assert cr.previous_markdown([]) == "(no earlier comments)\n"
    assert cr.previous_comments(None, THREADS, existing) == []  # without my login, nothing is mine


def test_previous_comments_say_whether_anyone_answered_them():
    threads = [
        thread(("me", "Rename?"), ("ann", "Why?")),
        thread(("me", "Zero?"), ("ME", "Ping."), ("sonar[bot]", "Quality gate passed.")),  # my own and a bot's: no
        thread(("me", "Test?")),
    ]
    existing = [
        {"author": "me", "path": None, "line": None, "url": "u1", "body": "**[QUESTION]** Docs?",
         "at": "2026-11-02T10:00:00Z"},
        {"author": "ann", "path": None, "line": None, "url": "u2", "body": "Will do.", "at": "2026-11-03T10:00:00Z"},
        {"author": "me", "path": None, "line": None, "url": "u3", "body": "**[QUESTION]** Ticket?",
         "at": "2026-11-04T10:00:00Z"},
        {"author": "bob", "path": None, "line": None, "url": "u4", "body": "+1", "at": "2026-11-05T10:00:00Z"},
    ]
    items = cr.previous_comments("me", threads, existing, author="Ann")
    # a general one: answered when the PR's author wrote in the conversation since, not another reviewer
    assert [i["answered"] for i in items] == [True, False, False, True, False]
    assert [i["answered"] for i in cr.previous_comments("me", [], existing)] == [None, None]  # author unknown


def test_threads_leave_out_pending_comments_and_name_me(monkeypatch):
    data = {"data": {"viewer": {"login": "me"}, "repository": {"pullRequest": {"reviewThreads": {"nodes": [
        {"isResolved": True, "isOutdated": False, "path": "a.ts", "line": 3, "originalLine": 3, "comments": {"nodes": [
            {"databaseId": 7, "state": "SUBMITTED", "author": {"login": "me"}, "body": "x", "url": "u"},
            {"databaseId": 8, "state": "PENDING", "author": {"login": "me"}, "body": "draft", "url": "u2"}]}},
        {"isResolved": False, "isOutdated": False, "path": "b.ts", "line": 1, "originalLine": 1, "comments": {
            "nodes": [{"databaseId": 9, "state": "PENDING", "author": {"login": "me"}, "body": "y", "url": "u3"}]}},
    ]}}}}}
    monkeypatch.setattr(cr, "api", lambda method, path, token, body=None: data)
    me, threads = cr.pr_threads("acme/web#7", "t")
    assert me == "me"
    assert [[c["id"] for c in t["comments"]] for t in threads] == [[7]]


def test_threads_are_read_past_the_first_page(monkeypatch):
    def page(n, more):
        return {"data": {"viewer": {"login": "me"}, "repository": {"pullRequest": {"reviewThreads": {
            "pageInfo": {"hasNextPage": more, "endCursor": f"c{n}"},
            "nodes": [{"isResolved": False, "isOutdated": False, "path": "a.ts", "line": n, "originalLine": n,
                       "comments": {"nodes": [{"databaseId": n, "state": "SUBMITTED", "author": {"login": "me"},
                                               "body": "x", "url": "u"}]}}]}}}}}

    cursors = []

    def api(method, path, token, body=None):
        cursors.append(body["variables"]["after"])
        return page(len(cursors), more=len(cursors) < 3)

    monkeypatch.setattr(cr, "api", api)
    me, threads = cr.pr_threads("acme/web#7", "t")
    assert cursors == [None, "c1", "c2"] and [t["line"] for t in threads] == [1, 2, 3] and me == "me"


def test_a_comment_in_a_resolved_thread_doesnt_stop_a_follow_up_being_pushed(monkeypatch):
    old = "`||` drops a salePrice of 0, so discounted items cost full price."
    pages = {
        "/repos/acme/web/pulls/7/comments": [{"id": 100, "user": {"login": "me"}, "path": "src/a.ts", "line": 12,
                                              "body": old, "html_url": "https://github.com/c/100"}],
        "/repos/acme/web/issues/7/comments": [],
        "/repos/acme/web/pulls/7/reviews": [],
    }
    monkeypatch.setattr(cr, "api_all", lambda path, token: pages[path])
    followup = {"severity": "SHOULD-FIX", "title": "Zero price", "path": "src/a.ts", "line": 12, "body": old,
                "source": "followup"}
    resolved = cr.existing_comments("acme/web#7", "t", [thread(("me", old), resolved=True)])
    assert resolved[0]["resolved"] and "on src/a.ts:12 (resolved thread):" in cr.comments_markdown(resolved)
    assert not cr.already_on_pr(followup, resolved)
    assert cr.already_on_pr(dict(followup, source="code"), resolved)  # other comments still aren't posted twice
    still_open = cr.existing_comments("acme/web#7", "t", [thread(("me", old))])
    assert cr.already_on_pr(followup, still_open)


def test_a_follow_up_comment_is_headed_with_its_check():
    comment = {"severity": "SHOULD-FIX", "title": "Zero price", "path": None, "line": None, "body": "b",
               "source": "followup"}
    assert cr.comment_text(comment).startswith("**[SHOULD-FIX]** (Follow-up) Zero price")


def write_review(workdir, followups, previous):
    os.makedirs(os.path.join(workdir, "context"))
    with open(os.path.join(workdir, "result.json"), "w") as f:
        json.dump({"summary": "S", "comments": [], "followups": followups}, f)
    with open(os.path.join(workdir, "context", "previous-comments.json"), "w") as f:
        json.dump(previous, f)


PREVIOUS = [
    {"id": f"C{i}", "kind": "thread", "url": f"https://github.com/c/{i}", "path": "a.ts", "line": i,
     "resolved": i == 1, "outdated": False, "severity": None, "title": f"Comment {i}", "body": "b", "replies": []}
    for i in range(1, 6)
]
VERDICTS = [
    {"id": "C1", "verdict": "not-addressed", "reason": "Still `||`."},
    {"id": "C2", "verdict": "Partly", "reason": "Half."},  # read loosely
    {"id": "C3", "verdict": "pushed_back", "reason": "Another PR."},
    {"id": "C4", "verdict": "no-request", "reason": "A summary."},
    {"id": "C9", "verdict": "addressed", "reason": "Not one of mine: left out."},
]


def test_verdicts_are_joined_with_my_earlier_comments(tmp_path):
    workdir = str(tmp_path / "review")
    write_review(workdir, VERDICTS, PREVIOUS)
    result = cr.read_result(workdir)
    assert cr.note_followups(workdir, result)
    assert [(f["id"], f["verdict"], f["title"]) for f in result["followups"]] == [
        ("C1", "not-addressed", "Comment 1"), ("C2", "partly", "Comment 2"), ("C3", "pushed-back", "Comment 3"),
        ("C4", "no-request", "Comment 4"), ("C5", None, "Comment 5")]  # C5: no verdict, so not checked
    cr.save_result(workdir, result)
    again = cr.read_result(workdir)
    assert again["followups"] == result["followups"] and again["followups"][0]["resolved"] is True
    assert cr.followup_counts(again) == {"not_fixed": 2, "pushed_back": 1, "addressed": 0, "unchecked": 1}


def test_a_followup_entry_copilot_dressed_up_doesnt_skip_the_join(tmp_path):
    """Copilot's result is written from the PR's text: a "kind" or "url" of its own doesn't hide my earlier comments
    from the join, so the ones it gave no verdict count as unchecked, and its link isn't kept."""
    workdir = str(tmp_path / "review")
    crafted = [{"id": "C9", "verdict": "addressed", "kind": "thread", "url": "file:///etc/passwd"}]
    write_review(workdir, crafted, PREVIOUS)
    result = cr.read_result(workdir)
    cr.untrusted(result)
    assert cr.note_followups(workdir, result)
    assert [f["id"] for f in result["followups"]] == ["C1", "C2", "C3", "C4", "C5"]
    assert cr.followup_counts(result)["unchecked"] == 5 and "file:///etc/passwd" not in str(result)


def test_a_review_without_earlier_comments_skips_the_follow_up(app, monkeypatch):
    agents = []
    previous = {"count": 0}
    monkeypatch.setattr(cr, "prepare", lambda *a: {"head": "h", "base": "origin/main", "previous": previous["count"]})
    monkeypatch.setattr(cr, "start", lambda *a, **kw: agents.append(kw["agents"]))
    monkeypatch.setattr(app, "_review_started", lambda key, session, proc, meta: agents.append(meta["followup"]))
    load(app, make_pr(1))
    app._start_review(key(1))
    previous["count"] = 2
    app._start_review(key(1))
    assert cr.FOLLOWUP not in agents[0] and agents[1] is False
    assert cr.FOLLOWUP in agents[2] and agents[3] is True


def finish(app, monkeypatch, followup):
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "running", "session": "s", "started": NOW, "pid": 1,
                                     "followup": followup}
    workdir = m.review_dir(key(1))
    write_review(workdir, VERDICTS, PREVIOUS)
    monkeypatch.setattr(cr, "alive", lambda pid: False)
    monkeypatch.setattr(cr, "credits", lambda workdir, session: {"total": 1.0, "agents": []})
    app._check_reviews()
    return app.state["reviews"][key(1)], cr.read_result(workdir)


def test_a_finished_review_keeps_what_the_follow_up_found(app, monkeypatch):
    job, result = finish(app, monkeypatch, followup=True)
    assert job["followups"] == {"not_fixed": 2, "pushed_back": 1, "addressed": 0, "unchecked": 1}
    assert result["followups"][0]["url"] == "https://github.com/c/1"  # joined, and saved


def test_without_the_follow_up_the_earlier_comments_arent_listed_as_unchecked(app, monkeypatch):
    job, result = finish(app, monkeypatch, followup=False)
    assert result["followups"] == []  # Copilot wasn't asked for them: what it wrote anyway isn't kept


def test_no_automatic_approval_while_earlier_comments_are_open(app, monkeypatch):
    approved = []
    monkeypatch.setattr(cr, "head_sha", lambda k, token: "reviewed")
    monkeypatch.setattr(cr, "approve", lambda k, head, token: approved.append(k))
    load(app, *(make_pr(n, ready_h=5) for n in range(1, 5)))
    for number, counts in ((1, {"not_fixed": 1, "pushed_back": 0}), (2, {"not_fixed": 0, "pushed_back": 1}),
                           (3, {"not_fixed": 0, "pushed_back": 0, "addressed": 2}),
                           (4, {"not_fixed": 0, "pushed_back": 0, "addressed": 1, "unchecked": 1})):
        app.state["reviews"][key(number)] = {"status": "done", "auto": True, "session": "s", "head": "reviewed",
                                              "started": NOW - 1800, "comments": 0, "followups": counts,
                                              "credits": {"total": 1.0, "agents": []}}
    app.config["automation"].update(since=NOW - 48 * 3600, approve=True)
    app._automate()
    assert approved == [key(3)]


class Row:
    def set_button(self, *args):
        pass

    def fill(self, title, who, status, led):
        self.status = "".join(text for text, _ in status)


def test_the_row_says_how_many_resolved_comments_werent_fixed(app):
    pr = make_pr(1, review="COMMENTED", threads=(3, 3), pushed_h=1)
    load(app, pr)
    job = {"status": "done", "session": "s", "head": "h", "started": NOW, "comments": 1, "credits": {"total": 1.0}}
    app.state["reviews"][key(1)] = dict(job, followups={"not_fixed": 1, "pushed_back": 1})
    row = Row()
    app._fill_row(row, key(1), app._tracked()[key(1)], False, NOW)
    assert row.status.startswith(" · 3/3 resolved, 1 not fixed, 1 pushed back · 1 comment")
    pr = make_pr(2, review="COMMENTED", threads=(0, 0))  # only general comments: no thread count to follow
    load(app, pr)
    app.state["reviews"][key(2)] = dict(job, followups={"not_fixed": 2, "pushed_back": 0})
    app._fill_row(row, key(2), app._tracked()[key(2)], True, NOW)
    assert row.status.startswith(" · 2 not fixed · 1 comment")
    app.state["reviews"][key(2)]["followups"] = {"not_fixed": 0, "pushed_back": 0, "unchecked": 1}
    app._fill_row(row, key(2), app._tracked()[key(2)], True, NOW)
    assert row.status.startswith(" · 1 not checked · 1 comment")  # why it isn't approved automatically


def test_a_web_link_in_a_comment_shows_as_its_text_and_opens_its_page():
    text = m.RichText().markdown("[Raised before](https://github.com/acme/web/pull/42#r1) and see [Doc](docs/x.md).")
    assert text.text.string() == "Raised before and see [Doc](docs/x.md)."  # a relative path says more as written
    link = text.text.attribute_atIndex_effectiveRange_(m.NSLinkAttributeName, 0, None)[0]
    assert link.absoluteString() == "https://github.com/acme/web/pull/42#r1"


class GitHub:
    """The GitHub calls of a reopen or a push, in order, on one PR whose threads are THREADS."""

    def __init__(self, monkeypatch, threads=None):
        self.calls = []
        self.threads = [dict(t, node_id=f"T{i}") for i, t in enumerate(threads or THREADS)]
        monkeypatch.setattr(cr, "pr_threads", lambda key, token: ("me", [dict(t) for t in self.threads]))
        monkeypatch.setattr(cr, "api", self.api)

    def api(self, method, path, token, body=None):
        if path == "/graphql":
            self.calls.append(("unresolve", body["variables"]["id"]))
            return {"data": {}}
        if "/issues/" in path:  # a comment in the PR's conversation
            self.calls.append(("conversation", body["body"]))
            return {}
        self.calls.append((path.split("/pulls/", 1)[1].split("/", 1)[1], body.get("body") or body.get("event")))
        return {}


def test_reopening_unresolves_the_thread_then_replies_in_it(monkeypatch):
    github = GitHub(monkeypatch)
    cr.reply_in_thread("acme/web#7", "https://github.com/c/100", "Still not fixed: `||`.", "t")
    assert github.calls == [("unresolve", "T0"), ("comments/100/replies", "Still not fixed: `||`.")]
    github.calls.clear()
    cr.reply_in_thread("acme/web#7", "https://github.com/c/100", "Again.", "t",
                       [dict(github.threads[0], resolved=False)], "me")  # open already: just the reply
    assert github.calls == [("comments/100/replies", "Again.")]
    try:
        cr.reply_in_thread("acme/web#7", "https://github.com/c/999", "x", "t")
        raise AssertionError("expected an error")
    except RuntimeError as e:
        assert "isn't on the PR" in str(e)


def test_a_follow_up_is_pushed_as_a_reply_in_its_thread_not_a_new_comment(tmp_path, monkeypatch):
    github = GitHub(monkeypatch)
    os.makedirs(tmp_path / "context")
    (tmp_path / "context" / "diff.patch").write_text("")
    followup = {"severity": "SHOULD-FIX", "title": "Zero price", "path": "src/a.ts", "line": 12, "body": "Still `||`.",
                "source": "followup", "reply_to": "https://github.com/c/100"}
    cr.push("acme/web#7", str(tmp_path), "head", [followup], "t")
    assert [c[0] for c in github.calls] == ["unresolve", "comments/100/replies"]  # no review with nothing in it
    assert github.calls[1][1].startswith("**[SHOULD-FIX]** (Follow-up) Zero price")
    github.calls.clear()
    other = dict(followup, source="code", reply_to=None, path=None, line=None, body="New.")
    cr.push("acme/web#7", str(tmp_path), "head", [followup, other], "t", approve=True)
    # the replies first: a failure after them leaves no review posted, so pushing again posts it once
    assert [c[0] for c in github.calls] == ["unresolve", "comments/100/replies", "reviews"]
    assert github.calls[2][1] == "**[SHOULD-FIX]** (Technical correctness) Zero price\n\nNew."


def test_a_follow_up_finding_gets_the_link_of_the_thread_it_raises_again(tmp_path):
    workdir = str(tmp_path / "review")
    write_review(workdir, VERDICTS, PREVIOUS + [dict(PREVIOUS[0], id="C6", kind="general", url="https://github.com/r/6")])
    with open(os.path.join(workdir, "result.json")) as f:
        data = json.load(f)
    data["comments"] = [{"severity": "SHOULD-FIX", "title": "t", "path": None, "line": None, "body": "b",
                         "source": "followup", "followup": followup}
                        for followup in ("C1", "C6", "C9")]
    with open(os.path.join(workdir, "result.json"), "w") as f:
        json.dump(data, f)
    result = cr.read_result(workdir)
    cr.note_followups(workdir, result)
    cr.save_result(workdir, result)
    # a thread: into it; a general comment, or one it can't find: a comment in the review, as before
    assert [c["reply_to"] for c in cr.read_result(workdir)["comments"]] == ["https://github.com/c/1", None, None]


def test_reopen_from_the_review_window(app, monkeypatch):
    github = GitHub(monkeypatch)
    load(app, make_pr(1))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "h", "started": NOW, "comments": 0,
                                     "credits": {"total": 1.0}}
    workdir = m.review_dir(key(1))
    previous = [dict(PREVIOUS[0], url="https://github.com/c/100")]
    write_review(workdir, VERDICTS[:1], previous)
    result = cr.read_result(workdir)
    cr.note_followups(workdir, result)
    cr.save_result(workdir, result)

    class Window:
        result = cr.read_result(workdir)
        rebuilt = 0

        def _rebuild(self):
            Window.rebuilt += 1

    app.windows[key(1)] = Window()
    asked = []

    class Dialog:
        def __init__(self, message, title, default_text, **kw):
            asked.append(default_text)

        def run(self):
            return type("Response", (), {"clicked": 1, "text": asked[-1] + " Please use `??`."})()

    monkeypatch.setattr(m.rumps, "Window", Dialog)
    alerts = []
    monkeypatch.setattr(m.rumps, "alert", lambda *args, **kw: alerts.append(args))  # a real one would block
    app._reopen(key(1), "s", Window.result["followups"][0])
    ask = "Could you fix it, or reply here with why you'd keep it as it is?"
    assert alerts == [] and asked == [f"Still not fixed: Still `||`.\n\n{ask}"]
    assert github.calls == [("unresolve", "T0"),
                            ("comments/100/replies", f"Still not fixed: Still `||`.\n\n{ask} Please use `??`.")]
    assert cr.read_result(workdir)["followups"][0]["reopened"] is True and Window.rebuilt == 1


def test_the_reply_starts_without_copilots_mentions(app, monkeypatch):
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "h", "started": NOW, "comments": 0}
    app.windows[key(1)] = object()
    asked = []

    class Dialog:
        def __init__(self, message, title, default_text, **kw):
            asked.append(default_text)

        def run(self):
            return type("Response", (), {"clicked": 0, "text": ""})()  # Cancel

    monkeypatch.setattr(m.rumps, "Window", Dialog)
    followup = {"id": "c1", "verdict": "not-addressed", "reason": "Ask @alice and @acme/security first.",
                "kind": "thread", "url": "u", "title": "T", "resolved": False}
    app._reopen(key(1), "s", followup)
    assert "`@alice`" in asked[0] and "`@acme/security`" in asked[0]


def test_reply_in_an_open_thread_from_the_review_window(app, monkeypatch):
    github = GitHub(monkeypatch, [thread(("me", "Rename?"))])
    load(app, make_pr(1))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "h", "started": NOW, "comments": 0,
                                     "credits": {"total": 1.0}}
    workdir = m.review_dir(key(1))
    write_review(workdir, VERDICTS[:1], [dict(PREVIOUS[0], resolved=False, url="https://github.com/c/100")])
    result = cr.read_result(workdir)
    cr.note_followups(workdir, result)
    cr.save_result(workdir, result)

    class Window:
        result = cr.read_result(workdir)

        def _rebuild(self):
            pass

    app.windows[key(1)] = Window()
    asked = []

    class Dialog:
        def __init__(self, message, title, default_text, ok, **kw):
            asked.append((title, ok))

        def run(self):
            return type("Response", (), {"clicked": 1, "text": "Still not fixed."})()

    monkeypatch.setattr(m.rumps, "Window", Dialog)
    monkeypatch.setattr(m.rumps, "alert", lambda *args, **kw: asked.append(args))
    app._reopen(key(1), "s", Window.result["followups"][0])
    assert asked == [('Reply to "Comment 1"', "Reply")]
    assert github.calls == [("comments/100/replies", "Still not fixed.")]  # open: nothing to unresolve
    assert cr.read_result(workdir)["followups"][0]["reopened"] is True


def test_an_unfixed_comment_nobody_answered_stands_out():
    no_reply = m.ReviewWindow._no_reply
    assert no_reply({"verdict": "not-addressed", "answered": False})
    assert no_reply({"verdict": "partly", "answered": False}) and no_reply({"verdict": None, "answered": False})
    assert not no_reply({"verdict": "not-addressed", "answered": True})
    assert not no_reply({"verdict": "addressed", "answered": False})  # fixed: nothing to chase
    assert not no_reply({"verdict": "not-addressed"})  # a review from before replies were noted
    assert not no_reply({"verdict": "not-addressed", "answered": False, "reopened": True})  # I followed it up


def test_whether_it_was_answered_is_kept_with_the_verdict(tmp_path):
    workdir = str(tmp_path / "review")
    write_review(workdir, VERDICTS, [dict(PREVIOUS[0], answered=False)])
    result = cr.read_result(workdir)
    cr.note_followups(workdir, result)
    cr.save_result(workdir, result)
    assert cr.read_result(workdir)["followups"][0]["answered"] is False


def test_reply_to_a_general_comment_goes_in_the_conversation_with_a_link_to_it(app, monkeypatch):
    github = GitHub(monkeypatch)
    load(app, make_pr(1))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "head": "h", "started": NOW, "comments": 0,
                                     "credits": {"total": 1.0}}
    workdir = m.review_dir(key(1))
    general = dict(PREVIOUS[0], kind="general", resolved=None, url="https://github.com/r/6", title="Docs?")
    write_review(workdir, [{"id": "C1", "verdict": "partly", "reason": "README.md:3 names it."}], [general])
    result = cr.read_result(workdir)
    cr.note_followups(workdir, result)
    cr.save_result(workdir, result)

    class Window:
        result = cr.read_result(workdir)

        def _rebuild(self):
            pass

    app.windows[key(1)] = Window()
    asked = []

    class Dialog:
        def __init__(self, message, title, default_text, ok, **kw):
            asked.append((title, default_text))

        def run(self):
            return type("Response", (), {"clicked": 1, "text": asked[-1][1]})()

    monkeypatch.setattr(m.rumps, "Window", Dialog)
    monkeypatch.setattr(m.rumps, "alert", lambda *args, **kw: asked.append(args))
    app._reopen(key(1), "s", Window.result["followups"][0])
    text = ("About my earlier comment, [Docs?](https://github.com/r/6):\n\nOnly partly fixed: README.md:3 names it."
            "\n\nCould you finish it, or reply here with why you'd leave the rest as it is?")
    assert asked == [('Reply to "Docs?"', text)]
    assert github.calls == [("conversation", text)]  # no thread to reply in
    assert cr.read_result(workdir)["followups"][0]["reopened"] is True
