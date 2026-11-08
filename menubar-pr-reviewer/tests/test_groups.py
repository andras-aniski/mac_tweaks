"""Which group a PR is in, and when it moves: the rules in the README's diagram."""
import pytest

import pr_reviewer as m
from conftest import HOUR, NOW, groups, key, load, make_pr

CASES = [
    # (what, the PR, its group)
    ("not reviewed", {}, "to review"),
    ("my own", {"author": "me"}, None),
    ("commented, one of my threads open", {"review": "COMMENTED", "threads": (1, 2), "pushed_h": 1}, "reviewed"),
    ("changes requested, all resolved, pushed since",
     {"review": "CHANGES_REQUESTED", "threads": (3, 3), "pushed_h": 1}, "to review"),
    ("all resolved, nothing since my review", {"review": "COMMENTED", "threads": (2, 2), "pushed_h": 20}, "reviewed"),
    ("all resolved, a reply since my review",
     {"review": "COMMENTED", "threads": (2, 2), "pushed_h": 20, "replied_h": 1}, "to review"),
    ("no threads, pushed since", {"review": "COMMENTED", "pushed_h": 1}, "reviewed"),
    ("my review requested again", {"review": "COMMENTED", "requested": True}, "to review"),
    ("approved", {"review": "APPROVED", "pushed_h": 20}, "approved"),
    ("approved, new commits since", {"review": "APPROVED", "pushed_h": 1}, "approved"),
    ("approved, my review requested again", {"review": "APPROVED", "requested": True}, "to review"),
    ("approval dismissed", {"review": "DISMISSED", "pushed_h": 1}, "to review"),
]


@pytest.mark.parametrize("what, pr, group", CASES, ids=[c[0] for c in CASES])
def test_group(app, what, pr, group):
    load(app, make_pr(1, **pr))
    assert [name for name, numbers in groups(app).items() if 1 in numbers] == ([group] if group else [])


def test_ignore_and_put_back(app):
    load(app, make_pr(1))
    app.ignore(key(1))
    assert groups(app)["ignored"] == [1]
    app.unignore(key(1), None)
    assert groups(app)["to review"] == [1]


def test_a_reviewed_pr_ignores_the_ignore_list(app):
    load(app, make_pr(1, review="COMMENTED", threads=(0, 1)))
    app.ignore(key(1))
    assert groups(app)["reviewed"] == [1]


def test_author_lists(app):
    app.config.update(allow=["Ann", "bob"], block=["bob", "renovate[bot]"], author_filter="allow")
    load(app, make_pr(1, author="ann"), make_pr(2, author="bob"), make_pr(3, author="carol"),
         make_pr(4, author="bob", review="COMMENTED", threads=(0, 1)))
    assert groups(app)["to review"] == [1, 2]  # only the allow list applies: carol isn't on it
    assert groups(app)["reviewed"] == [4]  # the lists don't apply to PRs I reviewed
    app.config["author_filter"] = "block"
    assert groups(app)["to review"] == [1, 3]  # bob is blocked
    app.config["author_filter"] = "none"
    assert groups(app)["to review"] == [1, 2, 3]  # the lists are kept, and unused


def test_bot_logins_match_with_or_without_the_suffix():
    assert m.author_ok("renovate", {"allow": [], "block": ["renovate[bot]"], "author_filter": "block"}) is False
    assert m.author_ok("dependabot[bot]", {"allow": ["dependabot"], "block": [], "author_filter": "allow"}) is True


def test_an_empty_allow_list_lets_everyone_in():
    assert m.author_ok("ann", {"allow": [], "block": [], "author_filter": "allow"}) is True


def test_a_config_from_before_the_choice_uses_the_list_with_logins():
    assert m.author_filter({"allow": [], "block": ["bob"]}) == "block"
    assert m.author_filter({"allow": ["ann"], "block": []}) == "allow"
    assert m.author_filter({"allow": [], "block": []}) == "none"
    assert m.author_filter({"allow": ["ann"], "block": [], "author_filter": "none"}) == "none"
    assert m.author_filter({"allow": ["ann"], "block": [], "author_filter": "nonsense"}) == "allow"


def test_to_review_order(app):
    """Back from Reviewed first, then the newest ready for review."""
    load(app, make_pr(1, ready_h=30), make_pr(2, ready_h=5),
         make_pr(3, ready_h=90, review="COMMENTED", threads=(1, 1), pushed_h=2))
    assert groups(app)["to review"] == [3, 2, 1]


def test_finished_reviews_are_listed_in_to_approve(app):
    load(app, make_pr(1), make_pr(2), make_pr(3))
    app.state["reviews"][key(2)] = {"status": "done", "session": "s", "started": 0, "comments": 0,
                                    "credits": {"total": 1.0, "agents": []}}
    app.state["reviews"][key(3)] = {"status": "running", "session": "s", "started": 0, "pid": 1}
    app._render_menu(*app._groups())
    to_review, to_approve = app.menu_structure[:2]
    assert to_review == [key(1), key(3)]  # running and unreviewed ones stay
    assert to_approve == [key(2)]


def test_new_prs_notify_once_and_not_on_the_first_poll(app, notes):
    load(app, make_pr(1))
    assert notes == []  # already open when the repo was added
    load(app, make_pr(1), make_pr(2))
    load(app, make_pr(1), make_pr(2))
    assert notes == [f"New PR to review: {key(2)}"]


def test_coming_back_to_review_notifies(app, notes):
    load(app, make_pr(1, review="COMMENTED", threads=(1, 2), pushed_h=1))
    load(app, make_pr(1, review="COMMENTED", threads=(2, 2), pushed_h=1))
    assert notes == [f"Back to review: {key(1)} (comments resolved)"]


def test_closed_prs_are_forgotten(app):
    load(app, make_pr(1), make_pr(2))
    app.ignore(key(1))
    load(app, make_pr(2))
    assert app.state["ignored"] == []
    assert app.state["known"]["acme/web"] == [2]


def test_menu_bar_count_is_what_waits_on_me(app):
    titles = []
    app._render_title = titles.append
    del app._render  # the real one, to see the count it passes on
    app._render_menu = lambda *a: None
    load(app, make_pr(1), make_pr(2, review="COMMENTED", threads=(0, 1)), make_pr(3, review="APPROVED"))
    app._render()
    assert titles[-1] == 1


def test_summarize_keeps_an_approval_after_a_comment_review():
    def node(**extra):
        base = {
            "number": 1, "title": "t", "url": "u", "isDraft": False, "createdAt": "2026-10-01T09:00:00Z",
            "author": {"login": "ann"}, "reviewRequests": {"nodes": []}, "commits": {"nodes": []},
            "pushes": {"nodes": []}, "ready": {"nodes": []}, "reviewThreads": {"nodes": []},
            "reviews": {"nodes": []},
        }
        return {**base, **extra}

    reviews = {"nodes": [{"state": "APPROVED", "submittedAt": "2026-10-02T09:00:00Z"},
                         {"state": "COMMENTED", "submittedAt": "2026-10-03T09:00:00Z"}]}
    threads = {"nodes": [
        {"isResolved": True, "started": {"nodes": [{"author": {"login": "Me"}}]},
         "latest": {"nodes": [{"createdAt": "2026-10-04T09:00:00Z"}]}},
        {"isResolved": False, "started": {"nodes": [{"author": {"login": "bob"}}]},
         "latest": {"nodes": [{"createdAt": "2026-10-05T09:00:00Z"}]}},
    ]}
    pr = m.summarize(node(reviews=reviews, reviewThreads=threads), "me")
    assert pr["review"]["state"] == "APPROVED"
    assert pr["review"]["at"] == m.parse_time("2026-10-03T09:00:00Z")  # the last review, whatever its state
    assert pr["threads"] == (1, 1)  # only the threads I started
    assert pr["replied"] == m.parse_time("2026-10-04T09:00:00Z")


def test_a_dismissed_approval_comes_back_with_a_notification(app, notes):
    load(app, make_pr(1, review="APPROVED"))
    load(app, make_pr(1, review="DISMISSED", pushed_h=1))
    assert groups(app)["to review"] == [1]
    assert notes == [f"Back to review: {key(1)} (review dismissed)"]


def summarized(*states):
    """summarize() of a PR with my reviews in these states, an hour apart."""
    node = {
        "number": 1, "title": "t", "url": "u", "isDraft": False, "createdAt": "2026-10-01T09:00:00Z",
        "author": {"login": "ann"}, "reviewRequests": {"nodes": []}, "commits": {"nodes": []},
        "pushes": {"nodes": []}, "ready": {"nodes": []}, "reviewThreads": {"nodes": []},
        "reviews": {"nodes": [{"state": s, "submittedAt": f"2026-10-02T{9 + i:02}:00:00Z"} for i, s in enumerate(states)]},
    }
    return m.summarize(node, "me")


def test_a_comment_review_after_a_dismissal_counts():
    """A dismissed review no longer stands, so a comment review after it is my state, and the PR is reviewed again."""
    assert summarized("APPROVED", "COMMENTED")["review"]["state"] == "APPROVED"
    assert summarized("DISMISSED", "COMMENTED")["review"]["state"] == "COMMENTED"
    assert summarized("COMMENTED", "DISMISSED")["review"]["state"] == "DISMISSED"
    assert summarized("DISMISSED", "COMMENTED", "APPROVED")["review"]["state"] == "APPROVED"


def test_a_review_of_an_older_head_says_so(app):
    load(app, make_pr(1, ready_h=5, pushed_h=1))
    pr = app._tracked()[key(1)]
    job = {"status": "done", "started": NOW - 2 * HOUR, "comments": 2, "credits": {"total": 30.0}}
    assert (" · new commits", m.AMBER) in app._review_detail(job, pr, NOW)
    job["started"] = NOW - HOUR / 2  # after the last push
    assert (" · new commits", m.AMBER) not in app._review_detail(job, pr, NOW)


def test_approving_moves_the_pr_right_away(app):
    """Not only once the poll that follows is in: till then it showed in To review."""
    load(app, make_pr(1), make_pr(2))
    app._approved(key(1), 0)
    assert groups(app)["to review"] == [2] and groups(app)["approved"] == [1]


@pytest.mark.parametrize("pr", [{}, {"review": "COMMENTED", "requested": True},
                                {"review": "CHANGES_REQUESTED", "threads": (1, 1), "pushed_h": 1}],
                         ids=["not reviewed", "review requested again", "changes requested, all resolved"])
def test_pushing_comments_moves_the_pr_right_away(app, pr):
    load(app, make_pr(1, **pr))
    app._pushed(key(1), 2, 0)
    assert groups(app)["reviewed"] == [1]
    assert app._tracked()[key(1)]["review"]["state"] == pr.get("review", "COMMENTED")


def test_pushing_nothing_new_doesnt_move_it(app):
    load(app, make_pr(1))
    app._pushed(key(1), 0, 2)  # all of them were already on the PR
    assert groups(app)["to review"] == [1]


def test_it_stays_approved_till_githubs_data_has_the_approval(app):
    """Right after approving, GitHub can still return the PR without the approval, or with my review requested."""
    load(app, make_pr(1, review="COMMENTED", requested=True))  # the author asked for another review
    app._approved(key(1), 0)
    at = app.submitted[key(1)][1]
    load(app, make_pr(1, review="COMMENTED", requested=True))
    assert groups(app)["approved"] == [1]
    load(app, make_pr(1, review="APPROVED", review_h=(NOW - at) / HOUR, requested=True))
    assert groups(app)["approved"] == [1]
    load(app, make_pr(1, review="APPROVED", review_h=(NOW - at) / HOUR))
    assert groups(app)["approved"] == [1] and app.submitted == {}
    load(app, make_pr(1, review="APPROVED", requested=True))  # from here on, GitHub's data counts
    assert groups(app)["to review"] == [1]


def test_githubs_data_counts_again_after_a_while(app, monkeypatch):
    load(app, make_pr(1))
    app._approved(key(1), 0)
    later = m.time.time() + m.SUBMITTED_SECONDS + 1  # not NOW: that's when the test run started
    monkeypatch.setattr(m.time, "time", lambda: later)
    load(app, make_pr(1))
    assert groups(app)["to review"] == [1] and app.submitted == {}


def test_comments_pushed_right_after_approving_keep_it_approved(app):
    load(app, make_pr(1))
    app._approved(key(1), 0)
    app._pushed(key(1), 2, 0)
    load(app, make_pr(1, review="COMMENTED"))  # GitHub doesn't have the approval yet
    assert groups(app)["approved"] == [1]
