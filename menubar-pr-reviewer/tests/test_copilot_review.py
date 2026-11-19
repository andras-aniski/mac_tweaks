"""Reading Copilot's result and credits, and what gets posted to GitHub."""
import http.client
import json
import subprocess
import sys

import pytest

import copilot_review as cr

DIFF = """diff --git a/src/a.ts b/src/a.ts
--- a/src/a.ts
+++ b/src/a.ts
@@ -10,3 +10,4 @@ fn
 keep
-old
+new1
+new2
 tail
diff --git a/gone.txt b/gone.txt
--- a/gone.txt
+++ /dev/null
@@ -1 +0,0 @@
-x
"""


def comment(severity="SHOULD-FIX", title="Title", path="src/a.ts", line=11, body="Body."):
    return {"severity": severity, "title": title, "path": path, "line": line, "body": body, "source": "code"}


def test_commentable_lines():
    assert cr.commentable_lines(DIFF) == {"src/a.ts": {10, 11, 12, 13}}


@pytest.mark.parametrize("given, level", [
    ("MUST-FIX", "MUST-FIX"), ("[should-fix]", "SHOULD-FIX"), ("nit", "NITPICK"), ("QA", "QUESTION"),
    ("question", "QUESTION"), ("suggestion", "CONSIDER"), ("whatever", "CONSIDER"), (None, "CONSIDER"),
])
def test_severity(given, level):
    assert cr.severity(given) == level


def test_comment_text():
    assert cr.comment_text(comment()) == "**[SHOULD-FIX]** (Technical correctness) Title\n\nBody."
    assert cr.comment_text(comment(title="")) == "**[SHOULD-FIX]** (Technical correctness)\n\nBody."
    assert cr.comment_text(comment(), location=True) == \
        "**[SHOULD-FIX]** (Technical correctness) Title\n\n`src/a.ts:11`\n\nBody."


def test_comment_text_names_every_check_that_found_it():
    both = dict(comment(), sources=["code", "conventions"])
    assert cr.comment_text(both).startswith("**[SHOULD-FIX]** (Technical correctness, Repo conventions) Title")
    for unknown in ("", "main", "verify", "made-up"):  # no domain rather than a wrong one
        assert cr.comment_text(dict(comment(), source=unknown)) == "**[SHOULD-FIX]** Title\n\nBody."


def test_already_on_pr_matches_comments_posted_before_domains():
    old = {"author": "me", "path": "src/a.ts", "line": 11, "body": "**[SHOULD-FIX]** Title\n\nBody."}
    assert cr.already_on_pr(comment(), [old])


def test_read_result_validates_and_orders_by_level(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"summary": "S", "comments": [
        {"severity": "nit", "title": "a", "path": "x.ts", "line": 2, "body": "n"},
        {"severity": "MUST-FIX", "title": "b", "path": "x.ts", "line": "3", "body": "m"},  # line isn't a number
        {"severity": "QUESTION", "path": "", "line": 5, "body": "q"},  # no path: a general comment
        {"severity": "MUST-FIX", "body": "  "},  # empty: dropped
        "not a comment",
    ]}))
    result = cr.read_result(str(tmp_path))
    assert result["summary"] == "S"
    assert [(c["severity"], c["path"], c["line"]) for c in result["comments"]] == [
        ("MUST-FIX", "x.ts", None), ("QUESTION", None, None), ("NITPICK", "x.ts", 2)]


def test_edits_are_kept_in_the_result(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"summary": "S", "comments": [comment(body="Copilot's.")]}))
    result = cr.read_result(str(tmp_path))
    assert not result["summary_edited"] and not result["comments"][0]["edited"]
    result["comments"][0].update(severity="NITPICK", title="Mine", body="My words.", edited=True)
    result.update(summary="My summary.", summary_edited=True)
    cr.save_result(str(tmp_path), result)
    again = cr.read_result(str(tmp_path))
    assert again == result
    assert cr.comment_text(again["comments"][0]) == "**[NITPICK]** (Technical correctness) Mine\n\nMy words."


def test_every_subagent_that_found_a_comment_is_kept(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"summary": "S", "comments": [
        dict(comment(title="merged"), sources=["tests", "code", "tests", 3, " "]),  # its own source first, once
        dict(comment(title="older")),  # before sources: its source alone
        dict(comment(title="none"), source=""),
    ]}))
    assert [c["sources"] for c in cr.read_result(str(tmp_path))["comments"]] == [["code", "tests"], ["code"], []]


def test_read_result_keeps_the_verification(tmp_path):
    (tmp_path / "result.json").write_text(json.dumps({"summary": "S", "comments": [
        dict(comment(title="ok"), verification={"verdict": "confirmed", "note": "Traced it."}),
        dict(comment(title="odd"), verification={"verdict": "maybe"}),  # not a verdict: not signed off
        comment(title="none"),
    ], "rejected": [{"title": "Wrong", "source": "code", "reason": "Validated upstream."}, "junk", {}]}))
    result = cr.read_result(str(tmp_path))
    assert [c["verification"] for c in result["comments"]] == [{"verdict": "confirmed", "note": "Traced it."},
                                                                 None, None]
    assert result["rejected"] == [{"title": "Wrong", "source": "code", "sources": ["code"],
                                   "reason": "Validated upstream."}]

    assert cr.signed_off(result) == 2  # what verification didn't sign off is held back
    assert [c["title"] for c in result["comments"]] == ["ok"]
    assert [r["title"] for r in result["rejected"]] == ["Wrong", "odd", "none"]
    assert result["rejected"][1]["reason"].startswith("Verification didn't sign it off")
    cr.save_result(str(tmp_path), result)
    assert cr.read_result(str(tmp_path)) == result


def test_read_result_explains_a_missing_result(tmp_path):
    (tmp_path / "copilot.log").write_text(
        json.dumps({"type": "assistant.message", "data": {"content": "The sandbox blocked me."}}) + "\n")
    with pytest.raises(RuntimeError, match="The sandbox blocked me"):
        cr.read_result(str(tmp_path))


def test_a_missing_result_shows_why_the_session_stopped_not_a_subagents_report(tmp_path):
    events = [
        {"type": "assistant.message", "data": {"content": "Waiting for the four reviewers to finish."}},
        {"type": "assistant.message", "agentId": "a1",
         "data": {"content": '```json\n{"findings": []}\n```', "parentToolCallId": "toolu_1"}},
        {"type": "session.error", "data": {"errorType": "session_limits", "errorCode": "ai_credit_soft_cap_exhausted",
                                           "message": "Session limit reached (95.89/60 AI credits used)."}},
    ]
    (tmp_path / "copilot.log").write_text("".join(json.dumps(e) + "\n" for e in events))
    with pytest.raises(RuntimeError) as e:
        cr.read_result(str(tmp_path))
    assert str(e.value).startswith("Copilot stopped before writing a result: Session limit reached (95.89/60")
    assert "findings" not in str(e.value) and "copilot_max_ai_credits" in str(e.value)
    (tmp_path / "copilot.log").write_text("".join(json.dumps(e) + "\n" for e in events[:2]))
    with pytest.raises(RuntimeError, match="It said: Waiting for the four reviewers"):
        cr.read_result(str(tmp_path))


def test_a_missing_result_shows_the_error_copilot_printed_before_its_session_started(tmp_path):
    (tmp_path / "copilot.log").write_text(
        json.dumps({"type": "session.mcp_server_status_changed", "data": {"status": "pending"}}) + "\n"
        "Error: Failed to load models\n\nError: Model catalog request timed out after 30000ms\n\n"
        "Copilot could not retrieve the list of available models.\n\nTo resolve this, try the following:\n")
    with pytest.raises(RuntimeError) as e:
        cr.read_result(str(tmp_path))
    assert str(e.value).startswith("Copilot stopped before writing a result: "
                                   "Failed to load models: Model catalog request timed out after 30000ms\n\nLog: ")


def test_duplicates_are_recognised():
    existing = [{"author": "bob", "path": "src/a.ts", "line": 11, "body": "This  should handle the NULL case."}]
    assert cr.already_on_pr(comment(body="this should handle the null case", title=""), existing)
    assert not cr.already_on_pr(comment(path="src/b.ts", body="This should handle the NULL case."), existing)
    assert not cr.already_on_pr(comment(path=None, body="Missing tests for retries."), existing)
    posted = [{"author": "me", "path": "src/a.ts", "line": 11, "body": cr.comment_text(comment())}]
    assert cr.already_on_pr(comment(), posted)  # an earlier push of the same comment


def test_summary_on_the_pr():
    existing = [{"author": "me", "path": None, "line": None, "body": "Looks good overall.\n\n---\n\nmore"}]
    assert cr.summary_on_pr("Looks  good overall.", existing)
    assert not cr.summary_on_pr("Something else entirely.", existing)


def test_push_puts_comments_on_their_lines_and_the_rest_in_the_text(tmp_path, monkeypatch):
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "diff.patch").write_text(DIFF)
    sent = []
    monkeypatch.setattr(cr, "api", lambda method, path, token, body=None, accept=None: sent.append((path, body)))
    cr.push("acme/web#7", str(tmp_path), "sha", [comment(line=11), comment(line=99), comment(path=None)], "t",
            summary="The summary.")
    path, review = sent[0]
    assert path == "/repos/acme/web/pulls/7/reviews"
    assert review["commit_id"] == "sha" and review["event"] == "COMMENT"
    assert [(c["path"], c["line"]) for c in review["comments"]] == [("src/a.ts", 11)]
    parts = review["body"].split("\n\n---\n\n")
    assert parts[0] == "The summary." and "`src/a.ts:99`" in parts[1] and len(parts) == 3


def test_approve_at_a_commit_or_the_latest(monkeypatch):
    sent = []
    monkeypatch.setattr(cr, "api", lambda method, path, token, body=None, accept=None: sent.append(body))
    cr.approve("acme/web#7", "sha", "t")
    cr.approve("acme/web#7", None, "t")
    assert sent == [{"event": "APPROVE", "commit_id": "sha"}, {"event": "APPROVE"}]


def write_events(directory, session, events):
    (directory / session).mkdir(parents=True)
    (directory / session / "events.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n")


def test_credits_per_agent(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "SESSION_STATE", str(tmp_path))
    write_events(tmp_path, "s1", [
        {"type": "session.usage_checkpoint", "data": {"totalNanoAiu": 9e9}},
        {"type": "session.shutdown", "data": {
            "totalNanoAiu": 30e9,
            "modelMetrics": {
                "claude-sonnet-5.5": {"usage": {"inputTokens": 1000, "outputTokens": 50}, "totalNanoAiu": 18e9},
                "claude-haiku-5.5": {"usage": {"inputTokens": 0, "outputTokens": 0}, "totalNanoAiu": 12e9},
            },
            "agentMetrics": {
                "main": {"totalNanoAiu": 6e9},
                "a": {"agentName": "prr-code", "totalNanoAiu": 12e9},
                "b": {"agentName": "prr-docs", "totalNanoAiu": 5e9},
                "c": {"agentName": "prr-docs", "totalNanoAiu": 7e9},  # the same subagent twice: added up
            }}},
    ])
    credits = cr.credits(str(tmp_path), "s1")
    assert credits["total"] == 30
    assert credits["agents"] == [("Orchestrator", 6), ("Docs alignment", 12), ("Technical correctness", 12)]
    assert credits["tokens"] == 1050
    assert credits["models"] == [("claude-sonnet-5.5", 18), ("claude-haiku-5.5", 12)]  # the most credits first
    assert cr.credits_so_far("s1") == 9


def test_credits_without_a_final_summary(tmp_path, monkeypatch):
    """A stopped review: only its last checkpoint."""
    monkeypatch.setattr(cr, "SESSION_STATE", str(tmp_path))
    write_events(tmp_path, "s2", [{"type": "session.usage_checkpoint", "data": {"totalNanoAiu": 4.5e9}}])
    assert cr.credits(str(tmp_path), "s2") == {"total": 4.5, "agents": [], "tokens": 0, "models": []}
    assert cr.credits_so_far("missing") is None


HELP_CONFIG = """\
  `logLevel`: log level for CLI; defaults to "default".

  `model`: AI model to use for Copilot CLI; can be changed with /model command or --model flag option.
    - "claude-sonnet-5.5"
    - "gpt-6.1-sol"
    - "kimi-k3"

  `contextTier`: context window tier for tiered-pricing models (e.g., "default" or "long_context").
    - Can also be set with --context flag (overrides persisted setting)
"""


def test_models_are_read_from_the_config_help():
    assert cr.parse_models(HELP_CONFIG) == ["claude-sonnet-5.5", "gpt-6.1-sol", "kimi-k3"]
    assert cr.parse_models("no models here") == []


FAKE_ACP = """\
import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "initialize":
        result = {"protocolVersion": 1}
    else:
        os.makedirs(os.path.join(os.environ["STATE"], "1234abcd-0000"), exist_ok=True)  # as Copilot leaves it
        result = {"sessionId": "1234abcd-0000", "models": {"currentModelId": "claude-sonnet-5.5", "availableModels": [
            {"modelId": "auto", "name": "Auto"},
            {"modelId": "claude-sonnet-5.5", "_meta": {"copilotEnablement": "enabled"}},
            {"modelId": "gpt-6.2-sol", "_meta": {"copilotEnablement": "enabled"}},
            {"modelId": "claude-fable-5.2", "_meta": {"copilotEnablement": "disabled"}},
            {"modelId": "kimi-k3"}, "not a model"]}}
    print(json.dumps({"note": "a notification first"}))
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


def test_only_the_models_my_license_allows_are_offered(tmp_path, monkeypatch):
    """As Copilot's /model picker lists them: from a session it opens over ACP, with no prompt."""
    copilot = tmp_path / "copilot"
    copilot.write_text(f"#!{sys.executable}\n" + FAKE_ACP)
    copilot.chmod(0o755)
    state = tmp_path / "session-state"
    state.mkdir()
    (state / "other-session").mkdir()  # someone's real session
    monkeypatch.setenv("STATE", str(state))
    monkeypatch.setattr(cr, "SESSION_STATE", str(state))
    monkeypatch.setattr(cr, "find_copilot", lambda: str(copilot))
    monkeypatch.setattr(cr, "known_models", lambda: ["every", "model"])
    assert cr.models() == ["claude-sonnet-5.5", "gpt-6.2-sol", "kimi-k3"]
    assert sorted(p.name for p in state.iterdir()) == ["other-session"]  # the empty session it left is gone


def test_without_acp_every_known_model_is_offered(tmp_path, monkeypatch):
    copilot = tmp_path / "copilot"
    copilot.write_text("#!/bin/sh\nexit 1\n")  # an older Copilot CLI, or not signed in
    copilot.chmod(0o755)
    monkeypatch.setattr(cr, "find_copilot", lambda: str(copilot))
    monkeypatch.setattr(cr, "known_models", lambda: ["claude-sonnet-5.5", "claude-fable-5.2"])
    assert cr.available_models(timeout=5) == []
    assert cr.models() == ["claude-sonnet-5.5", "claude-fable-5.2"]


def test_a_session_with_events_is_never_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "SESSION_STATE", str(tmp_path))
    (tmp_path / "1234abcd-0000").mkdir()
    (tmp_path / "1234abcd-0000" / "events.jsonl").write_text("{}\n")
    cr.remove_empty_session("1234abcd-0000")
    cr.remove_empty_session("../1234abcd-0000")
    assert (tmp_path / "1234abcd-0000" / "events.jsonl").exists()


def test_default_model_is_copilots_own_setting(tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(cr, "COPILOT_SETTINGS", str(settings))
    assert cr.default_model() is None  # no settings file
    settings.write_text('{"model": "claude-sonnet-5.5", "contextTier": "long_context"}')
    assert cr.default_model() == "claude-sonnet-5.5"
    settings.write_text("// not JSON")
    assert cr.default_model() is None


def test_start_passes_the_model_effort_and_context(tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(cr, "find_copilot", lambda: "copilot")
    monkeypatch.setattr(cr.subprocess, "Popen", lambda cmd, **kw: runs.append(cmd))
    cr.start("acme/web#1", str(tmp_path), "s", "main", model="claude-opus-5.5", effort="high", context="default")
    cr.start("acme/web#1", str(tmp_path), "s", "main")
    flags = [[a for a in cmd if a in ("--model", "--reasoning-effort", "--context")] for cmd in runs]
    assert flags == [["--model", "--reasoning-effort", "--context"], []]
    cmd = runs[0]
    assert cmd[cmd.index("--reasoning-effort") + 1] == "high" and cmd[cmd.index("--context") + 1] == "default"


PR = {"title": "Add a cache", "html_url": "https://github.com/acme/web/pull/7", "user": {"login": "Alice"},
      "base": {"ref": "main"}, "head": {"sha": "abc"}, "body": "Caches things."}


def test_pr_context_marks_an_admin_author_and_lists_the_admins():
    text = cr.pr_markdown("acme/web#7", PR, [], ["alice", "bob"])
    assert "acme/web#7 by Alice (admin): " in text
    assert "Repo admins (tech lead and architects): alice, bob\n" in text
    assert "by Alice (admin)" not in cr.pr_markdown("acme/web#7", PR, [], ["bob"])
    plain = cr.pr_markdown("acme/web#7", PR, [])
    assert "(admin)" not in plain and "Repo admins" not in plain


def test_existing_comments_mark_the_admins_and_their_approvals(monkeypatch):
    pages = {
        "/repos/acme/web/pulls/7/comments": [{"user": {"login": "bob"}, "path": "src/a.ts", "line": 3, "body": "Ok."}],
        "/repos/acme/web/issues/7/comments": [],
        "/repos/acme/web/pulls/7/reviews": [
            {"user": {"login": "Bob"}, "state": "APPROVED", "body": ""},
            {"user": {"login": "carol"}, "state": "COMMENTED", "body": ""},
            {"user": {"login": "carol"}, "state": "COMMENTED", "body": "Nice."},
        ],
    }
    monkeypatch.setattr(cr, "api_all", lambda path, token: pages[path])
    existing = cr.existing_comments("acme/web#7", "t", threads=[])
    assert [(c["author"], c.get("approved", False)) for c in existing] == [
        ("bob", False), ("Bob", True), ("carol", False)]
    text = cr.comments_markdown(existing, ["bob"])
    assert "- bob (admin) on src/a.ts:3:\n\nOk.\n\n" in text
    assert "- Bob (admin) approved the PR\n\n" in text
    assert "- carol:\n\nNice.\n\n" in text
    assert cr.comments_markdown([]) == "(no comments yet)\n"


def test_reviews_of_the_same_repo_can_prepare_at_once(tmp_path, monkeypatch):
    def run(*args, cwd=tmp_path):
        return cr.subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def commit(message):
        run("commit", "--quiet", "--allow-empty", "-m", message, cwd=work)
        run("push", "--quiet", "--force", "origin", "HEAD:refs/heads/master", cwd=work)

    upstream, work, clone = tmp_path / "upstream.git", tmp_path / "work", tmp_path / "clones" / "acme" / "web"
    run("init", "--quiet", "--bare", str(upstream))
    run("init", "--quiet", str(work))
    run("config", "user.name", "T", cwd=work)
    run("config", "user.email", "t@example.com", cwd=work)
    run("remote", "add", "origin", str(upstream), cwd=work)
    commit("base")
    numbers = range(1, 9)
    for number in numbers:
        run("push", "--quiet", "origin", f"HEAD:refs/pull/{number}/head", cwd=work)
    head = run("rev-parse", "HEAD", cwd=work)
    run("clone", "--quiet", "--no-checkout", str(upstream), str(clone))
    commit("master moved on")  # each review's fetch now updates origin/master in the shared clone

    def api(method, path, token, body=None, accept=None):
        if method == "POST":
            return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
        return "diff" if accept else {"base": {"ref": "master"}, "head": {"sha": head}}

    monkeypatch.setattr(cr, "api", api)
    monkeypatch.setattr(cr, "existing_comments", lambda key, token, threads=None: [])
    monkeypatch.setattr(cr, "pr_markdown", lambda key, pr, issues, admins: "")
    errors = []

    def review(number):
        try:
            cr.prepare(f"acme/web#{number}", str(tmp_path / f"review{number}"), str(tmp_path / "clones"), None)
        except Exception as e:
            errors.append(str(e))

    threads = [cr.threading.Thread(target=review, args=(number,)) for number in numbers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


def test_prepare_checks_out_the_head_while_the_pull_ref_lags_behind(tmp_path, monkeypatch):
    def run(*args, cwd=tmp_path):
        return cr.subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    upstream, work, fork = tmp_path / "upstream.git", tmp_path / "work", tmp_path / "fork"
    run("init", "--quiet", "--bare", str(upstream))
    run("init", "--quiet", str(work))
    run("config", "user.name", "T", cwd=work)
    run("config", "user.email", "t@example.com", cwd=work)
    run("remote", "add", "origin", str(upstream), cwd=work)
    run("commit", "--quiet", "--allow-empty", "-m", "base", cwd=work)
    run("push", "--quiet", "origin", "HEAD:refs/heads/master", cwd=work)
    run("commit", "--quiet", "--allow-empty", "-m", "first push", cwd=work)
    run("push", "--quiet", "origin", "HEAD:refs/heads/feature", "HEAD:refs/pull/1/head", "HEAD:refs/pull/2/head",
        cwd=work)
    clones = tmp_path / "clones"
    run("clone", "--quiet", "--no-checkout", str(upstream), str(clones / "acme" / "web"))
    run("commit", "--quiet", "--allow-empty", "-m", "second push", cwd=work)
    run("push", "--quiet", "origin", "HEAD:refs/heads/feature", cwd=work)  # GitHub hasn't moved the pull refs yet
    head = run("rev-parse", "HEAD", cwd=work)
    run("clone", "--quiet", str(work), str(fork))
    run("commit", "--quiet", "--allow-empty", "-m", "fork push", cwd=fork)  # on a fork's branch only
    fork_head = run("rev-parse", "HEAD", cwd=fork)
    heads = {"1": head, "2": fork_head}

    def api(method, path, token, body=None, accept=None):
        if method == "POST":
            return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
        return "diff" if accept else {"base": {"ref": "master"}, "head": {"sha": heads[path.rsplit("/", 1)[1]]}}

    monkeypatch.setattr(cr, "api", api)
    monkeypatch.setattr(cr, "existing_comments", lambda key, token, threads=None: [])
    monkeypatch.setattr(cr, "pr_markdown", lambda key, pr, issues, admins: "")
    assert cr.prepare("acme/web#1", str(tmp_path / "review1"), str(clones), None)["head"] == head
    assert run("rev-parse", "HEAD", cwd=tmp_path / "review1" / "checkout") == head
    with pytest.raises(RuntimeError, match="GitHub hasn't updated"):
        cr.prepare("acme/web#2", str(tmp_path / "review2"), str(clones), None)


def test_the_checkout_has_no_symlinks(tmp_path, monkeypatch):
    def run(*args, cwd=tmp_path):
        return cr.subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    upstream, work = tmp_path / "upstream.git", tmp_path / "work"
    run("init", "--quiet", "--bare", str(upstream))
    run("init", "--quiet", str(work))
    run("config", "user.name", "T", cwd=work)
    run("config", "user.email", "t@example.com", cwd=work)
    run("remote", "add", "origin", str(upstream), cwd=work)
    (work / "link").symlink_to(tmp_path / "secret")  # a PR can add a link to anywhere
    run("add", "link", cwd=work)
    run("commit", "--quiet", "-m", "link", cwd=work)
    run("push", "--quiet", "origin", "HEAD:refs/heads/master", "HEAD:refs/pull/1/head", cwd=work)
    head = run("rev-parse", "HEAD", cwd=work)
    clones = tmp_path / "clones"
    run("clone", "--quiet", "--no-checkout", str(upstream), str(clones / "acme" / "web"))

    def api(method, path, token, body=None, accept=None):
        if method == "POST":
            return {"data": {"repository": {"pullRequest": {"closingIssuesReferences": {"nodes": []}}}}}
        return "diff" if accept else {"base": {"ref": "master"}, "head": {"sha": head}}

    monkeypatch.setattr(cr, "api", api)
    monkeypatch.setattr(cr, "existing_comments", lambda key, token, threads=None: [])
    monkeypatch.setattr(cr, "pr_markdown", lambda key, pr, issues, admins: "")
    cr.prepare("acme/web#1", str(tmp_path / "review1"), str(clones), None)
    link = tmp_path / "review1" / "checkout" / "link"
    assert not link.is_symlink() and link.read_text() == str(tmp_path / "secret")  # its target, as text


def test_the_prompt_leaves_out_the_subagents_that_are_off():
    full = cr.review_prompt("acme/web#1", "origin/main")
    assert all(f"- `{agent}`:" in full for agent in cr.SUBAGENTS)
    assert "{{" not in full and "acme/web#1" in full
    assert "<!--" not in full  # the markers of the verification step
    prompt = cr.review_prompt("acme/web#1", "origin/main", ["prr-code", "prr-docs", "prr-verify"])
    assert "- `prr-code`:" in prompt and "- `prr-docs`:" in prompt
    assert "- `prr-acceptance`:" not in prompt and "- `prr-conventions`:" not in prompt
    assert "- `MUST-FIX`:" in prompt  # other lists stay whole
    followed = cr.review_prompt("acme/web#1", "origin/main", ["prr-code", "prr-docs", "prr-followup", "prr-verify"])
    assert len(full.splitlines()) - len(followed.splitlines()) == len(cr.CHECKERS) - 2
    assert "prr-followup" in followed and "previous-comments.md" in followed and '"followups"' in followed
    assert "prr-followup" not in prompt and "previous-comments" not in prompt and "followups" not in prompt
    assert "`verification`" in prompt or '"verification"' in prompt

    unverified = cr.review_prompt("acme/web#1", "origin/main", ["prr-code"])
    assert "prr-verify" not in unverified and "verification" not in unverified and "<!--" not in unverified
    assert "rejected" not in unverified  # the whole step is gone, and nothing refers to it
    assert "4. Write `result.json`" in unverified


def test_each_subagent_has_its_instructions_and_a_label_for_its_comments():
    import pr_reviewer
    for agent in cr.SUBAGENTS:
        with open(cr.os.path.join(cr.COPILOT_DIR, ".github", "agents", f"{agent}.agent.md")) as f:
            assert f"\nname: {agent}\n" in f.read()
    assert {f"prr-{source}" for source in pr_reviewer.ReviewWindow.SOURCES} == set(cr.FINDERS)
    assert {f"prr-{source}" for source in pr_reviewer.agent_colors({})} == set(cr.FINDERS)
    assert set(pr_reviewer.ReviewWindow.FOLLOWUPS) == set(cr.FOLLOWUP_VERDICTS) - {"no-request"} | {None}
    assert set(pr_reviewer.ReviewWindow.VERDICTS) == set(cr.VERDICTS) | {cr.CORRECTED_BY_CLAUDE}
    full = cr.review_prompt("acme/web#1", "origin/main")
    assert all(f"`{source}`" in full for source in pr_reviewer.ReviewWindow.SOURCES)


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self.body


def flaky_github(monkeypatch, *failures):
    """urlopen raises these, one per request, then answers {}; returns the requests' methods."""
    sent, failures = [], list(failures)

    def urlopen(req, timeout):
        sent.append(req.get_method())
        if failures:
            raise failures.pop(0)
        return FakeResponse(b"{}")

    monkeypatch.setattr(cr.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(cr.time, "sleep", lambda seconds: None)
    return sent


def http_error(code):
    return cr.urllib.error.HTTPError("https://api.github.com", code, "error", {}, None)


def test_a_dropped_connection_is_retried(monkeypatch):
    sent = flaky_github(monkeypatch, http.client.RemoteDisconnected("Remote end closed connection without response"),
                        TimeoutError("The read operation timed out"))
    assert cr.api("GET", "/repos/acme/web/pulls/1", "token") == {}
    assert sent == ["GET"] * 3


def test_a_graphql_query_is_retried_on_a_bad_gateway(monkeypatch):
    sent = flaky_github(monkeypatch, http_error(502))
    assert cr.api("POST", "/graphql", "token", {"query": "{ viewer { login } }"}) == {}
    assert len(sent) == 2


def test_retries_give_up_after_a_few_tries(monkeypatch):
    sent = flaky_github(monkeypatch, *[cr.urllib.error.URLError("handshake timed out")] * 5)
    with pytest.raises(cr.urllib.error.URLError):
        cr.api("GET", "/repos/acme/web/pulls/1", "token")
    assert len(sent) == len(cr.RETRY_DELAYS) + 1


def test_a_github_error_is_not_retried(monkeypatch):
    sent = flaky_github(monkeypatch, http_error(404))
    with pytest.raises(cr.urllib.error.HTTPError):
        cr.api("GET", "/repos/acme/web/pulls/1", "token")
    assert len(sent) == 1


def test_a_review_is_not_posted_again_when_its_response_is_lost(monkeypatch):
    sent = flaky_github(monkeypatch, http.client.RemoteDisconnected("Remote end closed connection without response"))
    with pytest.raises(http.client.RemoteDisconnected):
        cr.api("POST", "/repos/acme/web/pulls/1/reviews", "token", {"event": "COMMENT"})
    assert sent == ["POST"]


def test_diff_excerpt_shows_the_hunk_around_the_line():
    assert cr.diff_excerpt(DIFF, "src/a.ts", 11) == [
        (" ", 10, "keep"), ("-", None, "old"), ("+", 11, "new1"), ("+", 12, "new2"), (" ", 13, "tail")]
    assert cr.diff_excerpt(DIFF, "src/a.ts", 12, before=1, after=0) == [("+", 11, "new1"), ("+", 12, "new2")]
    assert cr.diff_excerpt(DIFF, "src/a.ts", 20) is None  # not in the diff
    assert cr.diff_excerpt(DIFF, "other.ts", 11) is None


def test_diff_excerpt_reads_deleted_lines_that_look_like_headers():
    """A deleted SQL comment "-- x" is "--- x" in the diff, and an added "++ y" is "+++ y": still rows of the hunk."""
    diff = ("diff --git a/q.sql b/q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,2 @@\n"
            "--- x\n+++ y\n\\ No newline at end of file\n mid\n")
    assert cr.diff_excerpt(diff, "q.sql", 1) == [("-", None, "-- x"), ("+", 1, "++ y"), (" ", 2, "mid")]
    assert cr.diff_excerpt(diff, "y", 1) is None


def test_code_excerpts_reads_lines_outside_the_diff_from_the_clone(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / "src").mkdir()
    (clone / "src" / "a.ts").write_text("".join(f"line {n}\n" for n in range(1, 31)))
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(["git", "init", "-q"], cwd=clone, check=True)
    subprocess.run(["git", "add", "."], cwd=clone, check=True)
    subprocess.run(git + ["commit", "-qm", "c"], cwd=clone, check=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=clone, capture_output=True, text=True).stdout.strip()
    workdir = tmp_path / "review"
    (workdir / "context").mkdir(parents=True)
    (workdir / "context" / "diff.patch").write_text(DIFF)
    code = cr.code_excerpts(str(workdir), str(clone), head, [
        comment(line=11), comment(line=25), comment(path="nope.ts", line=3), comment(line=None), comment(path=None)])
    assert code[("src/a.ts", 11)][2] == ("+", 11, "new1")  # from the diff
    assert code[("src/a.ts", 25)] == [(" ", n, f"line {n}") for n in range(21, 29)]  # from the file at head
    assert set(code) == {("src/a.ts", 11), ("src/a.ts", 25)}
