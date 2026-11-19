"""Polling, grouping, config, and what the app does with a review around pushes, approvals and restarts."""
import json
import os

import pytest

import copilot_review
import history
import past_reviews
import pr_reviewer as m
from conftest import NOW, groups, key, load, make_pr, write_explanation
from test_auto_settle import explained, review, turn_on, write  # noqa: F401  (review: a fixture)


# --- Polling --------------------------------------------------------------------

def test_a_failed_login_lookup_is_tried_again_on_the_next_poll(app, monkeypatch):
    app.token = app.login = None
    monkeypatch.setattr(m, "gh_token", lambda: "tok")
    answers = [OSError("offline"), {"viewer": {"login": "me"}}]

    def graphql(query, variables, token):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(m, "graphql", graphql)
    monkeypatch.setattr(m, "fetch_repo", lambda r, me, token: [make_pr(1)] if me == "me" else None)
    app._poll_worker(list(app.repos))
    assert app.token is None and app.login is None and app.error == "offline"
    app._poll_worker(list(app.repos))
    assert app.login == "me" and app.error is None and groups(app)["to review"] == [1]


def test_a_repo_that_cant_be_read_doesnt_stop_the_others(app, monkeypatch):
    app.config["repos"] = [{"owner": "acme", "repo": "big"}, {"owner": "acme", "repo": "web"}]
    load(app, make_pr(1))  # acme/web had PR 1

    def fetch_repo(r, me, token):
        if r["repo"] == "big":
            raise RuntimeError("Something went wrong while executing your query")
        return [make_pr(1), make_pr(2)]

    monkeypatch.setattr(m, "fetch_repo", fetch_repo)
    app.info["acme/big"] = {"prs": [dict(make_pr(9), url="https://github.com/acme/big/pull/9")]}
    app._poll_worker(list(app.repos))
    assert app.info["acme/big"]["error"].startswith("Something went wrong")
    assert len(app.info["acme/big"]["prs"]) == 1  # the PRs it had stay
    assert [pr["number"] for pr in app.info["acme/web"]["prs"]] == [1, 2]
    assert app._repo_status("acme/big", {})[1] == m.RED and "acme/big" in app.error


def test_a_custom_pr_whose_repo_cant_be_read_is_kept(app, monkeypatch):
    app.state["custom"] = ["other/lib#5"]
    app.custom_prs["other/lib#5"] = make_pr(5)
    monkeypatch.setattr(m, "fetch_repo", lambda r, me, token: [])
    monkeypatch.setattr(m, "graphql", lambda query, variables, token: {"repository": None})
    app._poll_worker(list(app.repos), ["other/lib#5"])
    assert app.state["custom"] == ["other/lib#5"] and app.custom_prs["other/lib#5"]["title"] == make_pr(5)["title"]
    # its own trouble, as a tracked repo's is: no error for the whole poll, so no retry of everything in 2 minutes
    assert app.error is None  # _apply() brings the next poll forward only on an error


def test_a_custom_pr_never_read_since_the_start_still_has_a_row_to_remove_it(app, monkeypatch):
    app.state["custom"] = ["other/lib#5"]  # as after a restart: never read in this run
    monkeypatch.setattr(m, "fetch_repo", lambda r, me, token: [])
    monkeypatch.setattr(m, "graphql", lambda query, variables, token: {"repository": None})
    app._poll_worker(list(app.repos), ["other/lib#5"])
    pr = app._groups()[0]["other/lib#5"]  # listed in To review, with Remove (as every custom PR's row)
    assert "not found or no access" in pr["error"] and pr["url"] == "https://github.com/other/lib/pull/5"
    assert app._auto_review_in("other/lib#5", pr, m.time.time() + 10 ** 6) is None  # nothing automatic
    filled = []
    row = type("Row", (), {"set_button": lambda self, *a: None, "fill": lambda self, *a: filled.append(a)})()
    app._fill_row(row, "other/lib#5", pr, False, m.time.time())
    title, who, status, led = filled[0]
    assert (title, who, led) == ("#5", "other/lib", m.RED) and status[1] == (pr["error"], m.RED)  # no "ready … ago"
    counted = []
    monkeypatch.setattr(app, "_render_menu", lambda *a: None)
    monkeypatch.setattr(app, "_render_title", counted.append)
    m.PRReviewerApp._render(app)
    assert counted == [0]  # not a PR waiting on me
    app.remove("other/lib#5")
    assert "other/lib#5" not in app.state["custom"] and "other/lib#5" not in app.custom_prs


def test_a_custom_pr_back_to_review_isnt_announced_on_every_start(app, notes):
    app.state["custom"] = ["other/lib#5"]
    back = make_pr(5, review="COMMENTED", review_h=10, threads=(1, 1), pushed_h=1)
    app._apply({"acme/web": {"prs": []}}, None, {"other/lib#5": back})
    assert notes == []
    app.custom_prs.clear()  # as after a restart
    app.back = set()
    app._apply({"acme/web": {"prs": []}}, None, {"other/lib#5": back})
    assert notes == []


def test_a_draft_reviewed_from_review_a_pr_takes_the_configs_spelling(app, monkeypatch):
    monkeypatch.setattr(app, "_start_review", lambda key, auto=False: None)
    app._got_pr("Acme/Web#7", dict(make_pr(7), url="https://github.com/Acme/Web/pull/7"), None)
    assert app.state["custom"] == [key(7)]


# --- Grouping ------------------------------------------------------------------------

def summarized(reviews, decided=None, dismissals=(), more_threads=False):
    """summarize() of a PR with my reviews [(state, hour on 2 Oct, reply only)], as the query gives them."""
    def at(hour):
        return f"2026-10-02T{hour:02}:00:00Z"

    node = {
        "number": 1, "title": "t", "url": "u", "isDraft": False, "createdAt": "2026-10-01T09:00:00Z",
        "author": {"login": "ann"}, "reviewRequests": {"nodes": []}, "commits": {"nodes": []},
        "pushes": {"nodes": []}, "ready": {"nodes": []},
        "reviewThreads": {"nodes": [], "pageInfo": {"hasNextPage": more_threads}},
        "reviews": {"nodes": [{"state": s, "submittedAt": at(h), "body": "" if reply else "Looks off.",
                               "comments": {"totalCount": 1, "nodes": [{"replyTo": {"id": "x"} if reply else None}]}}
                              for s, h, reply in reviews]},
        "decided": {"nodes": [{"state": decided[0], "submittedAt": at(decided[1])}] if decided else []},
        "dismissals": {"nodes": [{"createdAt": at(h), "review": {"author": {"login": who}}} for who, h in dismissals]},
    }
    return m.summarize(node, "me")


def test_a_reply_in_someone_elses_thread_isnt_a_review():
    assert summarized([("COMMENTED", 10, True)])["review"] is None
    assert summarized([("COMMENTED", 10, False)])["review"]["state"] == "COMMENTED"


def test_an_approval_pushed_out_of_the_last_20_still_counts():
    replies = [("COMMENTED", h, False) for h in range(10, 20)]
    assert summarized(replies, decided=("APPROVED", 9))["review"]["state"] == "APPROVED"


def test_a_comment_before_the_dismissal_doesnt_hide_it():
    """Approved at 10, commented at 11, approval dismissed by a push at 12: back to review."""
    reviews = [("DISMISSED", 10, False), ("COMMENTED", 11, False)]
    pr = summarized(reviews, decided=("DISMISSED", 10), dismissals=[("me", 12), ("bob", 13)])
    assert pr["review"]["state"] == "DISMISSED" and m.back_to_review(pr) == "review dismissed"
    later = summarized(reviews + [("COMMENTED", 14, False)], decided=("DISMISSED", 10), dismissals=[("me", 12)])
    assert later["review"]["state"] == "COMMENTED"


def test_my_dismissal_older_than_the_ones_fetched_still_counts():
    """A repo that dismisses every approval on each push: mine at 12 isn't among the ones fetched any more."""
    reviews = [("DISMISSED", 10, False), ("COMMENTED", 13, False)]
    others = [("bob", 14), ("cy", 15)]
    pr = summarized(reviews, decided=("DISMISSED", 10), dismissals=others)
    assert pr["review"]["state"] == "DISMISSED" and m.back_to_review(pr) == "review dismissed"
    assert 'timelineItems(last: 100, itemTypes: [REVIEW_DISMISSED_EVENT])' in m.PR_FIELDS
    # a comment review after the oldest of those is after mine too
    again = summarized(reviews + [("COMMENTED", 16, False)], decided=("DISMISSED", 10), dismissals=others)
    assert again["review"]["state"] == "COMMENTED"


def test_more_threads_than_fetched_dont_say_comments_resolved():
    pr = make_pr(1, review="COMMENTED", review_h=10, threads=(2, 2), pushed_h=1)
    assert m.back_to_review(pr) == "comments resolved"
    assert m.back_to_review(dict(pr, more_threads=True)) is None


# --- Config ----------------------------------------------------------------------------

def test_a_config_that_cant_be_read_at_start_isnt_saved_over(tmp_path, monkeypatch, notes):
    path = tmp_path / "config.json"
    monkeypatch.setattr(m, "CONFIG_PATH", str(path))
    broken = '{"repos": [{"owner": "acme", "repo": "web", "admins": "al"}], "monthly_budget": 50}'
    path.write_text(broken)
    alerts = []
    monkeypatch.setattr(m.rumps, "alert", lambda *a, **kw: alerts.append(a[0]))
    a = m.PRReviewerApp()
    a._render = lambda: None
    assert "admins" in a.config_error
    poll = a.config["poll_minutes"]
    assert a.set_poll("10") == "Not changed: config.json can't be read."  # shown in Settings
    assert path.read_text() == broken and alerts == ["Settings aren't changed"]
    assert a.config["poll_minutes"] == poll  # nor does it take effect: it would be gone on the next start
    a.state["reviews"]["acme/web#1"] = {"status": "done", "session": "s"}
    a.config["repos"] = [{"owner": "acme", "repo": "web"}]  # as the app had it before the file broke
    a.remove_repo("acme/web")
    assert a.repos == [{"owner": "acme", "repo": "web"}] and "acme/web#1" in a.state["reviews"]  # reviews kept
    path.write_text('{"repos": [{"owner": "acme", "repo": "web"}]}')  # fixed
    os.utime(path, ns=(1, 1))
    a._check_config()
    assert a.config_error is None and a.repos == [{"owner": "acme", "repo": "web"}]
    a.set_poll("10")
    assert json.loads(path.read_text())["poll_minutes"] == 10


def test_a_config_gone_for_a_moment_keeps_what_the_app_has(app):
    load(app, make_pr(1))
    app.ignore(key(1))
    os.remove(m.CONFIG_PATH)
    app._check_config()
    assert app.repos and app.state["ignored"] == [key(1)]


@pytest.mark.parametrize("name, value", [("poll_minutes", "NaN"), ("poll_minutes", "Infinity"),
                                         ("monthly_budget", "Infinity"), ("monthly_budget", "NaN")])
def test_nan_and_infinity_arent_numbers_here(tmp_path, monkeypatch, name, value):
    path = tmp_path / "config.json"
    monkeypatch.setattr(m, "CONFIG_PATH", str(path))
    path.write_text(f'{{"repos": [], "{name}": {value}, "automation": {{"wait_minutes": {value}}}}}')
    config = m.load_config()
    assert config.get(name) in (None, m.DEFAULT_POLL_MINUTES)
    assert config["automation"]["wait_minutes"] == m.AUTOMATION_DEFAULTS["wait_minutes"]


@pytest.mark.parametrize("value, cap", [("50", 50), ("30", 30), ("10", 30), ('"abc"', None), ("true", None),
                                        ("NaN", None), ("null", None)])
def test_a_hand_edited_credit_cap_per_review_is_checked(tmp_path, monkeypatch, value, cap):
    """Copilot refuses a cap below 30, which would fail every review: a lower one caps at 30, and one that isn't a
    number is a broken config, which the status line names, rather than no cap at all."""
    path = tmp_path / "config.json"
    monkeypatch.setattr(m, "CONFIG_PATH", str(path))
    path.write_text(f'{{"repos": [], "copilot_max_ai_credits": {value}}}')
    if cap is None:
        with pytest.raises(ValueError, match="copilot_max_ai_credits"):
            m.load_config()
    else:
        assert m.load_config()["copilot_max_ai_credits"] == cap


def test_the_cli_takes_the_budget_as_settings_does(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "CONFIG_PATH", str(tmp_path / "config.json"))
    m.save_config({"repos": []})
    with pytest.raises(SystemExit):
        m.cli(["budget", "inf"])
    m.cli(["budget", "500"])
    assert m.load_config()["monthly_budget"] == 500


def test_turning_on_auto_approve_survives_a_reload_during_its_alert(app, monkeypatch):
    def alert(*args, **kwargs):  # the CLI changes the config while the alert is up
        config = m.load_config()
        config["poll_minutes"] = 7
        m.save_config(config)
        os.utime(m.CONFIG_PATH, ns=(2, 2))
        app._check_config()
        return 1

    monkeypatch.setattr(m.rumps, "alert", alert)
    app.set_automation("approve", True)
    assert m.load_config()["automation"]["approve"] is True and m.load_config()["poll_minutes"] == 7


def test_no_config_file_at_start_takes_nothing_along(app, monkeypatch):
    load(app, make_pr(1))
    app.ignore(key(1))
    app.state["reviews"][key(1)] = {"status": "done", "session": "s", "comments": 0}
    app._save_state()
    os.makedirs(os.path.join(m.clones_dir(), "acme", "web", ".git"))
    os.remove(m.CONFIG_PATH)  # gone for a moment, or deleted to start over
    monkeypatch.setattr(m, "install_edit_menu", lambda: None)
    monkeypatch.setattr(m, "NSRunLoop", type("RunLoop", (), {"currentRunLoop": staticmethod(
        lambda: type("Loop", (), {"addTimer_forMode_": lambda self, t, mode: None})())}))
    started = m.PRReviewerApp()
    started._render = lambda: None
    started.timer = type("Timer", (), {"start": lambda self: None, "_nstimer": None})()
    started._on_start()
    assert key(1) in started.state["reviews"] and started.state["ignored"] == [key(1)]
    assert os.path.isdir(os.path.join(m.clones_dir(), "acme", "web"))


def test_clones_of_repos_nothing_uses_go_at_start(app):
    for repo in ("acme/web", "acme/gone", "other/lib"):
        os.makedirs(os.path.join(m.clones_dir(), repo, ".git"))
    app.state["custom"] = ["other/lib#5"]
    app._forget_clones()
    assert sorted(os.listdir(os.path.join(m.clones_dir(), "acme"))) == ["web"]
    assert os.listdir(os.path.join(m.clones_dir(), "other")) == ["lib"]


# --- Restarts --------------------------------------------------------------------------

def test_a_run_whose_pid_is_someone_elses_after_a_restart_isnt_trusted(app, monkeypatch):
    app.state["reviews"][key(1)] = {"status": "running", "session": "s1", "started": NOW, "pid": 4242,
                                     "explains": {"0": {"status": "running", "pid": 4343}},
                                     "rechecks": {"1": {"status": "preparing", "session": "r1"}}}
    app._save_state()
    monkeypatch.setattr(m.copilot_review, "started_as", lambda pid, marker: False)
    again = m.PRReviewerApp()
    job = again.state["reviews"][key(1)]
    assert job["pid"] is None and job["explains"]["0"]["pid"] is None
    assert job["rechecks"]["1"]["status"] == "failed" and job["rechecks"]["1"]["finished"]  # not retried


# --- Automation -------------------------------------------------------------------------

@pytest.fixture
def acted(app, monkeypatch):
    """What _automate does to the reviews, without GitHub."""
    done = []
    monkeypatch.setattr(app, "_auto_act", lambda key, action: done.append(action))
    return done


def finished(app, **job):
    load(app, make_pr(1, ready_h=5))
    app.state["reviews"][key(1)] = {"status": "done", "auto": True, "session": "s", "head": "h", "started": NOW,
                                     "comments": 0, "credits": {"total": 1.0, "agents": []}, **job}


def test_a_review_that_cant_open_says_githubs_reason(app, monkeypatch):
    import io
    import urllib.error
    finished(app, comments=1)
    alerts = []
    monkeypatch.setattr(m.rumps, "alert", lambda title, message=None, **kw: alerts.append(message))
    monkeypatch.setattr(m.copilot_review, "read_result", lambda d: {"comments": [], "summary": ""})

    def rate_limited(*args, **kwargs):
        raise urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b'{"message": "API rate limit exceeded"}'))

    monkeypatch.setattr(m.copilot_review, "to_push", rate_limited)
    app._open_review(key(1))
    assert alerts == ["HTTP 403 API rate limit exceeded"]


def test_no_automatic_approval_when_verification_held_findings_back(app, acted, notes, monkeypatch):
    app.config["automation"].update(approve=True, explain=True)
    finished(app, held=2)
    monkeypatch.setattr(app, "_comment_states", lambda key, job: [])
    app._automate()
    assert acted == []
    app._notify_settled(key(1))
    assert notes == [f"Nothing left to push in {key(1)}"]


def test_no_automatic_approval_over_earlier_comments_nobody_checked(app, acted):
    app.config["automation"].update(approve=True)
    finished(app, followup=False, previous=2)
    app._automate()
    assert acted == []
    app.state["reviews"][key(1)]["previous"] = 0
    app._automate()
    assert acted == ["approve"]


def test_the_ready_banner_shows_when_the_automatic_push_wont_act(app, notes, monkeypatch):
    app.config["automation"].update(explain=True, recheck=True, push=True)
    finished(app, comments=1)
    app._tracked()[key(1)]["pushed"] = NOW + 60  # the author pushed during the loop
    monkeypatch.setattr(app, "_comment_states", lambda key, job: [])
    app._notify_settled(key(1))
    assert notes == [f"Review of {key(1)} is ready to push"]


class Window:
    def __init__(self, comments, picked=None, editing=None):
        self.comments, self.result = comments, {"comments": comments}
        self.picked = picked or [True] * len(comments)
        self.editing = editing or {}

    def close(self):
        pass

    def explanation_changed(self):
        pass

    def holds_push(self):  # the unticks here are mine
        return bool(self.editing) or not all(self.picked)


def test_no_automatic_push_over_what_i_unticked_or_am_editing(app, monkeypatch):
    finished(app, comments=2)
    pushed = []
    monkeypatch.setattr(m.copilot_review, "read_result", lambda d: {"comments": [], "summary": ""})
    monkeypatch.setattr(m.copilot_review, "to_push", lambda *a, **kw: pushed.append(a) or ([], 0, None))
    app.windows[key(1)] = Window([{"id": 0}, {"id": 1}], picked=[True, False])
    app._auto_act(key(1), "push")
    app.windows[key(1)] = Window([{"id": 0}, {"id": 1}], editing={0: {"body": "draft"}})
    app._auto_act(key(1), "push")
    assert pushed == [] and app.auto_busy == set()


def test_what_i_held_back_stays_held_after_a_restart(app, notes, monkeypatch):
    finished(app, comments=2)
    pushed = []
    monkeypatch.setattr(m.copilot_review, "to_push", lambda *a, **kw: pushed.append(a) or ([], 0, None))
    session = app.state["reviews"][key(1)]["session"]
    app._hold(key(1), session, {"1": False}, True)  # the window reported my untick
    app._save_state()
    restarted = m.PRReviewerApp()  # no window any more
    restarted.state = m.load_state()
    assert restarted.state["reviews"][key(1)]["ticks"] == {"1": False}
    assert not restarted._window_lets_push(key(1))
    restarted._auto_act(key(1), "push")
    assert pushed == []
    # and the ready banner says it's mine to push, rather than waiting for a push that won't come
    restarted.config["automation"].update(explain=True, push=True)
    monkeypatch.setattr(restarted, "_comment_states", lambda key, job: [])
    monkeypatch.setattr(restarted, "_tracked", lambda: app._tracked())
    restarted.state["reviews"][key(1)]["auto"] = True
    restarted._notify_settled(key(1))
    assert f"Review of {key(1)} is ready to push" in notes
    app._hold(key(1), "another session", {}, False)  # an older window's report doesn't touch a newer review
    assert app.state["reviews"][key(1)]["hold"] is True


def test_a_push_in_flight_stops_a_second_one(app, monkeypatch):
    finished(app, comments=1)
    held = []
    monkeypatch.setattr(m.threading, "Thread", lambda target, args=(), daemon=None: type(
        "T", (), {"start": lambda s: held.append(target)})())

    class PushWindow(Window):
        def set_pushing(self, *args):
            pass

    app.windows[key(1)] = PushWindow([{"id": 0}])
    app._push_review(key(1), [{"id": 0}], None)
    app._push_review(key(1), [{"id": 0}], None)  # a second click, or Return
    app._auto_act(key(1), "push")  # the automation's tick
    assert len(held) == 1 and app.auto_busy == set()


def test_the_automatic_loop_leaves_a_comment_being_edited(app, review):  # noqa: F811
    turn_on(app, explain=True)
    review.clear()
    app.state["reviews"][key(1)]["explains"] = {}
    comments = copilot_review.read_result(m.review_dir(key(1)))["comments"]
    app.windows[key(1)] = Window(comments, editing={0: {"body": "draft"}})
    app._auto_settle(key(1))
    assert review == [("explain", "1")]


def test_in_the_grace_period_only_the_comment_whose_step_ended_goes_on(app, review):  # noqa: F811
    app.explain(key(1), "s", copilot_review.read_result(m.review_dir(key(1)))["comments"][0])
    app.started_at = NOW  # just started
    app.config["automation"]["explain"] = True  # on since before the restart
    assert review == [("explain", "0")]  # the click; comment 1 waits
    explained(app, "incorrect")
    assert review == [("explain", "0")]  # comment 1 still waits: it was waiting already


def test_a_running_rechecks_credits_count_when_its_review_is_dropped(app, review, monkeypatch):  # noqa: F811
    app.state["reviews"][key(1)]["rechecks"] = {"0": {"status": "running", "session": "r", "pid": 1,
                                                       "model_used": "gpt-5.5"}}
    monkeypatch.setattr(copilot_review, "credits_so_far", lambda session: 7.5)
    monkeypatch.setattr(copilot_review, "stop", lambda pid: None)
    app._drop_review(key(1))
    recheck = [e for e in history.load(m.history_path()) if e["event"] == "recheck"]
    assert [(e["status"], e["credits"]) for e in recheck] == [("stopped", 7.5)]


def test_a_dropped_reviews_folder_is_out_of_the_way_at_once(app, review, monkeypatch):  # noqa: F811
    held = []
    monkeypatch.setattr(m.threading, "Thread", lambda target, args=(), daemon=None: type(
        "T", (), {"start": lambda s: held.append(target)})())
    workdir = m.review_dir(key(1))
    app._drop_review(key(1))
    assert not os.path.exists(workdir)  # a review started now gets a folder of its own
    os.makedirs(workdir)
    for cleanup in held:
        cleanup()
    assert os.path.isdir(workdir)
    assert not [n for n in os.listdir(os.path.dirname(workdir)) if ".old-" in n]


def test_credits_that_cant_be_read_fall_back_to_the_last_checkpoint(monkeypatch):
    monkeypatch.setattr(copilot_review, "credits", lambda files, session: {}.get("x").get("y"))
    monkeypatch.setattr(copilot_review, "credits_so_far", lambda session: 3.5)
    spent = m.PRReviewerApp._credits("/nowhere", "s")
    assert spent["total"] == 3.5 and spent["error"]


def test_an_explanation_whose_log_is_garbled_fails_without_stopping_the_tick(app, review):  # noqa: F811
    comment = copilot_review.read_result(m.review_dir(key(1)))["comments"][0]
    app.explain(key(1), "s", comment)
    write_explanation(m.review_dir(key(1)), "0", "", events=[[], None, "caf\u00e9", {"type": "assistant.message",
                                                                                    "data": "not an object"}])
    app.explain_procs[(key(1), "0")].code = 0
    app._check_explains()
    assert app.state["reviews"][key(1)]["explains"]["0"]["status"] == "failed"


def test_comments_already_on_the_pr_stay_out_once_the_window_closed(app, review):  # noqa: F811
    app.state["reviews"][key(1)]["on_pr"] = ["1"]
    states = app._comment_states(key(1), app.state["reviews"][key(1)])
    assert [c["id"] for c, _ in states] == [0]


def test_a_pushed_reply_marks_its_earlier_comment_replied(app, review):  # noqa: F811
    workdir = m.review_dir(key(1))
    result = copilot_review.read_result(workdir)
    result["followups"] = [{"id": "C1", "verdict": "not-addressed", "reason": "", "kind": "thread",
                            "url": "https://github.com/c/1", "reopened": False}]
    copilot_review.save_result(workdir, result)
    app._reopened_by_push(key(1), {"https://github.com/c/1"})
    assert copilot_review.read_result(workdir)["followups"][0]["reopened"] is True


def test_discard_confirmed_after_the_review_was_pushed_does_nothing(app, review, monkeypatch):  # noqa: F811
    def alert(*args, **kwargs):  # the automatic push ends while the alert is up
        app.state["reviews"].pop(key(1))
        return 1

    monkeypatch.setattr(m.rumps, "alert", alert)
    app._discard_review(key(1))
    assert not [e for e in history.load(m.history_path()) if e["event"] == "discard"]


def test_a_second_click_while_the_window_is_being_made_opens_one(app, review, monkeypatch):  # noqa: F811
    held = []
    monkeypatch.setattr(m.threading, "Thread", lambda target, args=(), daemon=None: type(
        "T", (), {"start": lambda s: held.append(target)})())
    app._open_review(key(1))
    app._open_review(key(1))
    assert len(held) == 1


# --- Statistics and past reviews ----------------------------------------------------------

def event(kind, at, credits, model, **more):
    return {"event": kind, "key": key(1), "at": at, "credits": credits, "models": [[model, credits]], **more}


def test_a_prs_line_counts_its_rechecks_and_each_goes_by_its_own_model():
    events = [event("review", 1, 10, "opus", status="done"), event("recheck", 2, 6, "sonnet", status="done")]
    pr = history.by_pr(events)[0]
    assert pr["credits"] == 16 and "1 re-check (6.0 AIC)" in history.round_text(pr["rounds"][0])
    assert history.spending(history.with_model(events, "opus"))[3][1] == 10
    assert [e["event"] for e in history.with_model(events, "sonnet")] == ["recheck"]


def test_a_past_review_file_without_what_the_window_reads_is_left_out(tmp_path):
    good = {"key": key(1), "ended": 2, "result": {"comments": []}}
    for name, content in (("a.json", good), ("b.json", {"ended": 1}), ("c.json", dict(good, key="nohash")),
                         ("d.json", dict(good, result={"comments": 5}))):
        (tmp_path / name).write_text(json.dumps(content))
    assert past_reviews.load_all(str(tmp_path)) == [good]


def test_the_open_link_of_an_earlier_comment_is_github_only():
    assert m.github_url("https://github.com/acme/web/pull/1#r1")
    assert not m.github_url("file:///etc/passwd") and not m.github_url("https://evil.example/github.com/")

