"""Copilot reviews of a PR: gather its context, run Copilot CLI headless, read the result and the AI credits, push.

Nothing here touches AppKit; the app calls these from worker threads.
"""
import difflib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
COPILOT_DIR = os.path.join(TOOL_DIR, "copilot")  # .github/agents/*.agent.md (loaded with --add-dir) and the prompt
PROMPT_PATH = os.path.join(COPILOT_DIR, "review-prompt.md")
SESSION_STATE = os.path.expanduser("~/.copilot/session-state")
COPILOT_SETTINGS = os.path.expanduser("~/.copilot/settings.json")
MCP_CONFIG = os.path.expanduser("~/.copilot/mcp-config.json")
NANO_AIU = 1e9  # per AI credit
RETRY_DELAYS = (1, 3)  # seconds before each retry of a GitHub request a flaky connection dropped
CLONE_LOCKS = {}  # clone path -> Lock: reviews of one repo would race on its refs (cannot lock ref 'origin/master')

# Comment levels, most important first, as in the sb-fe-mfe review guidelines
SEVERITIES = ["MUST-FIX", "SHOULD-FIX", "QUESTION", "CONSIDER", "NITPICK"]
SEVERITY_ALIASES = {
    "MUSTFIX": "MUST-FIX", "MUST": "MUST-FIX", "BLOCKER": "MUST-FIX",
    "SHOULDFIX": "SHOULD-FIX", "SHOULD": "SHOULD-FIX",
    "QUESTION": "QUESTION", "QA": "QUESTION", "Q": "QUESTION",
    "CONSIDER": "CONSIDER", "SUGGESTION": "CONSIDER",
    "NITPICK": "NITPICK", "NIT": "NITPICK",
}

AGENT_LABELS = {
    "main": "Orchestrator",
    "prr-acceptance": "Acceptance criteria",
    "prr-docs": "Docs alignment",
    "prr-code": "Technical correctness",
    "prr-tests": "Test coverage",
    "prr-simplicity": "Simplicity",
    "prr-conventions": "Repo conventions",
    "prr-followup": "Follow-up",
    "prr-verify": "Verification",
}
SUBAGENTS = [name for name in AGENT_LABELS if name != "main"]
VERIFIER = "prr-verify"  # runs after the others, and signs off their merged findings
FOLLOWUP = "prr-followup"  # checks my earlier comments on the PR; only runs when there are some
CHECKERS = [name for name in SUBAGENTS if name not in (VERIFIER, FOLLOWUP)]  # check the PR's files in parallel
FINDERS = CHECKERS + [FOLLOWUP]  # the comments' sources
# the follow-up's verdict on each of my earlier comments
FOLLOWUP_VERDICTS = ["addressed", "partly", "not-addressed", "pushed-back", "gone", "no-request"]
NOT_FIXED = ("partly", "not-addressed")
VERDICTS = ["confirmed", "corrected", "question"]  # the verifier's, on the comments it signed off
CORRECTED_BY_CLAUDE = "corrected_by_claude"  # in a verification from when I could put Claude's version in place of a comment
# Copilot only reads and reports: the app posts the comments, after you've seen them. The PR's description and
# comments are written by others, so it gets an allowlist rather than --allow-all-tools: read-only shell commands,
# and writing its result file. Reading files inside the checkout and the --add-dir folders needs no permission.
# Not git grep (-O runs a pager of the caller's choice) or rg (--pre runs a preprocessor): Copilot's own grep and
# glob tools search. Not sort or uniq either: they can write files (sort -o, uniq in out).
ALLOWED_SHELL = [
    "git diff", "git log", "git show", "git blame", "git status",
    "cd", "pwd", "ls", "cat", "head", "tail", "wc", "grep", "diff",
]
# what a run could leave in the review folder, its working directory, for the next run there to load
PLANTED = ["AGENTS.md", "CLAUDE.md", "GEMINI.md", ".github", ".mcp.json", ".vscode", ".copilot", ".claude", ".agents"]
# Git settings for every git command Copilot runs, from the environment, which outranks a repo's own config. A
# folder in the PR shaped like a git dir would otherwise be a repo of its own, whose config runs a program of its
# choice (core.fsmonitor on git status, diff.external on git diff) when Copilot is talked into cd-ing into it.
GIT_HARDENING = {"safe.bareRepository": "explicit", "core.fsmonitor": "false"}
EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]  # --reasoning-effort
CONTEXTS = ["default", "long_context"]  # --context: the context window tier
# a backstop: deny rules win over allow rules
DENIED_TOOLS = ["shell(gh)", "shell(git push)", "shell(git fetch)", "shell(curl)", "shell(wget)", "url"]
# The Jira tickets a PR names are read with the Atlassian MCP server from ~/.copilot/mcp-config.json, signed in as
# me: its two read tools are allowed, the ones that write are denied by name, as a backstop. The other MCP servers
# there are turned off for reviews.
ATLASSIAN_READ_TOOLS = ["getJiraIssue", "getAccessibleAtlassianResources"]
ATLASSIAN_WRITE_TOOLS = [
    "addCommentToJiraIssue", "addWorklogToJiraIssue", "createIssueLink", "createJiraIssue", "editJiraIssue",
    "transitionJiraIssue", "createConfluenceFooterComment", "createConfluenceInlineComment", "createConfluencePage",
    "updateConfluencePage",
]
TICKET_KEY = re.compile(r"[A-Z][A-Z0-9]+-[0-9]+")

CONTEXT_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      closingIssuesReferences(first: 10) { nodes { number title url body } }
    }
  }
}
"""
# Review threads, with whether they're resolved, which REST doesn't say; pending comments aren't posted yet
THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id isResolved isOutdated path line originalLine
          comments(first: 100) { nodes { databaseId state author { login } body url } }
        }
      }
    }
  }
}
"""


def split_key(key):
    """"owner/repo#123" -> ("owner", "repo", 123)"""
    repo, number = key.split("#")
    owner, name = repo.split("/")
    return owner, name, int(number)


def find_copilot():
    return shutil.which("copilot") or next(
        (p for p in ("/opt/homebrew/bin/copilot", "/usr/local/bin/copilot") if os.path.exists(p)), None
    )


def parse_models(help_text):
    """The model ids listed under `model` in `copilot help config`."""
    lines = help_text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().startswith("`model`:")), None)
    models = []
    for line in lines[start + 1:] if start is not None else []:
        match = re.fullmatch(r'\s*- "([^"]+)"\s*', line)
        if not match:
            break
        models.append(match.group(1))
    return models


def models():
    """The models Copilot CLI offers me, as its /model picker lists them: the ones my license and my organization's
    policies allow. When it can't tell, every model it knows (`copilot help config`), available or not; [] if
    neither works."""
    return available_models() or known_models()


def known_models():
    """Every model Copilot CLI knows, available to me or not, from `copilot help config`; [] if it can't tell."""
    copilot = find_copilot()
    if not copilot:
        return []
    try:
        out = subprocess.run([copilot, "help", "config"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_models(out.stdout)


def available_models(timeout=30):
    """The models I can use, without "auto", or [] if it can't tell: from a session Copilot CLI opens over ACP
    (`copilot --acp`), which lists them. No prompt goes to it, so it costs nothing. It runs in an empty folder, and
    the empty session it leaves is removed."""
    copilot = find_copilot()
    if not copilot:
        return []
    folder = tempfile.mkdtemp(prefix="prr-models-")
    session = None
    try:
        # unbuffered: a reply read ahead into a buffer would be invisible to select()
        proc = subprocess.Popen([copilot, "--acp", "--disable-builtin-mcps"], cwd=folder, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                                env={k: v for k, v in os.environ.items() if k != "COPILOT_ALLOW_ALL"})
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        return []
    try:
        end = time.time() + timeout
        replies = _acp_requests(proc, end, [
            ("initialize", {"protocolVersion": 1, "clientCapabilities": {}}),
            ("session/new", {"cwd": folder, "mcpServers": []}),
        ])
        result = (replies[-1] or {}).get("result") if len(replies) == 2 else None
        if not isinstance(result, dict):
            return []
        session = result.get("sessionId")
        return parse_acp_models(result)
    except (OSError, ValueError):
        return []
    finally:
        proc.kill()
        proc.wait()
        shutil.rmtree(folder, ignore_errors=True)
        remove_empty_session(session)


def _acp_requests(proc, end, requests):
    """Send JSON-RPC requests to an ACP agent one by one; returns each one's reply, until one has none by end."""
    replies = []
    for i, (method, params) in enumerate(requests, start=1):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}) + "\n").encode())
        proc.stdin.flush()
        reply = None
        while reply is None and time.time() < end:
            ready, _, _ = select.select([proc.stdout], [], [], max(0.0, min(1.0, end - time.time())))
            if not ready:
                continue
            line = proc.stdout.readline()
            if not line:
                return replies  # it exited
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if isinstance(message, dict) and message.get("id") == i:
                reply = message
        if reply is None:
            break
        replies.append(reply)
    return replies


def parse_acp_models(result):
    """The model ids an ACP session/new result lists as available, in its order, without "auto" and without the
    ones whose Copilot enablement says they're off."""
    listed = ((result.get("models") or {}) if isinstance(result.get("models"), dict) else {}).get("availableModels")
    found = []
    for m in listed if isinstance(listed, list) else []:
        if not isinstance(m, dict) or not isinstance(m.get("modelId"), str):
            continue
        meta = m.get("_meta") if isinstance(m.get("_meta"), dict) else {}
        if m["modelId"] != "auto" and meta.get("copilotEnablement", "enabled") == "enabled" \
                and m["modelId"] not in found:
            found.append(m["modelId"])
    return found


def remove_empty_session(session):
    """Remove the folder an ACP session left in Copilot's session state, if nothing happened in it."""
    if not isinstance(session, str) or not re.fullmatch(r"[0-9a-f-]{8,}", session):
        return
    folder = os.path.join(SESSION_STATE, session)
    if os.path.isdir(folder) and not os.path.islink(folder) and not os.path.exists(os.path.join(folder, "events.jsonl")):
        shutil.rmtree(folder, ignore_errors=True)


def default_model():
    """The model Copilot uses without --model: the one set in Copilot CLI, or None."""
    try:
        with open(COPILOT_SETTINGS) as f:
            model = json.load(f).get("model")
    except (OSError, ValueError, AttributeError):
        return None
    return model if isinstance(model, str) and model else None


# --- GitHub ------------------------------------------------------------------

def api(method, path, token, body=None, accept="application/vnd.github+json"):
    req = urllib.request.Request(
        "https://api.github.com" + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Accept": accept,
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    req.add_unredirected_header("Authorization", f"bearer {token}")  # not to wherever a redirect points
    # a POST that lost its response may have been applied: posting a review twice is worse than failing
    data = read_url(req, timeout=30, retry=method == "GET" or path == "/graphql")
    return data.decode() if "diff" in accept else json.loads(data or b"null")


def read_url(req, timeout, retry=True):
    """The response body. A dropped connection, a timeout or a 502/503/504 is tried again, if retry."""
    for delay in (*RETRY_DELAYS, None) if retry else (None,):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except OSError as e:  # URLError, RemoteDisconnected and TimeoutError are all OSErrors
            if delay is None or isinstance(e, urllib.error.HTTPError) and e.code not in (502, 503, 504):
                raise
        time.sleep(delay)


def api_all(path, token):
    items, page = [], 1
    while True:
        batch = api("GET", f"{path}?per_page=100&page={page}", token)
        items += batch
        if len(batch) < 100:
            return items
        page += 1


def pr_threads(key, token):
    """(my login, the PR's review threads): [{"node_id", "resolved", "outdated", "path", "line", "original_line",
    "comments": [{"id", "author", "body", "url"}]}], the comments in order, the pending ones left out."""
    owner, name, number = split_key(key)
    nodes, after, me = [], None, None
    while True:
        data = api("POST", "/graphql", token, {"query": THREADS_QUERY, "variables": {
            "owner": owner, "name": name, "number": number, "after": after,
        }}).get("data") or {}
        me = me or (data.get("viewer") or {}).get("login")
        page = ((data.get("repository") or {}).get("pullRequest") or {}).get("reviewThreads") or {}
        nodes += page.get("nodes") or []
        info = page.get("pageInfo") or {}
        if not (info.get("hasNextPage") and info.get("endCursor")):
            break
        after = info["endCursor"]
    threads = []
    for t in nodes:
        comments = [{"id": c.get("databaseId"), "author": (c.get("author") or {}).get("login", "ghost"),
                     "body": c.get("body") or "", "url": c.get("url")}
                    for c in (t.get("comments") or {}).get("nodes") or [] if c.get("state") != "PENDING"]
        if comments:
            threads.append({"node_id": t.get("id"), "resolved": t.get("isResolved") is True, "outdated": t.get("isOutdated") is True,
                            "path": t.get("path"), "line": t.get("line"), "original_line": t.get("originalLine"),
                            "comments": comments})
    return me, threads


UNRESOLVE = """
mutation($id: ID!) { unresolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }
"""


def reply_in_thread(key, url, body, token, threads=None, me=None):
    """Reopen the thread my earlier comment at url started: unresolve it, if it's resolved, then post body as a reply
    in it, which notifies the author. Unresolving first, so a retry after a failed reply doesn't reply twice.
    threads, me: pr_threads()'s, fetched if not given. Only a thread I started: the url may come from a file a
    sandboxed run could rewrite."""
    owner, name, number = split_key(key)
    if threads is None:
        me, threads = pr_threads(key, token)
    thread = next((t for t in threads if t["comments"][0]["url"] == url), None)
    if thread is None:
        raise RuntimeError("The earlier comment's thread isn't on the PR any more.")
    if not me:
        raise RuntimeError("Couldn't tell who's signed in to GitHub, so not replying in an earlier thread.")
    if thread["comments"][0]["author"].lower() != me.lower():
        raise RuntimeError(f"Not replying in {url}: {thread['comments'][0]['author']} started that thread, not you.")
    if thread["resolved"]:
        data = api("POST", "/graphql", token, {"query": UNRESOLVE, "variables": {"id": thread["node_id"]}})
        if (data or {}).get("errors"):
            raise RuntimeError("GitHub didn't reopen the thread: " + "; ".join(
                str(e.get("message") or e) for e in data["errors"]))
        thread["resolved"] = False
    api("POST", f'/repos/{owner}/{name}/pulls/{number}/comments/{thread["comments"][0]["id"]}/replies', token,
        {"body": body})


def comment_on_pr(key, body, token):
    """Post body in the PR's conversation, e.g. a follow-up on an earlier general comment of mine, which has no thread
    to reply in."""
    owner, name, number = split_key(key)
    api("POST", f"/repos/{owner}/{name}/issues/{number}/comments", token, {"body": body})


def existing_comments(key, token, threads=None):
    """Every comment on the PR, by anyone: [{"author", "path", "line", "body", "url", "at", "outdated"}]; path is None
    for general ones, line is the original one for an outdated comment, at is when it was posted (ISO 8601, "" when unknown). Approvals are in it too, with or without a text, marked "approved": True; the comments of resolved threads
    are marked "resolved": True. threads: pr_threads()'s, fetched if not given."""
    owner, name, number = split_key(key)
    base = f"/repos/{owner}/{name}"
    if threads is None:
        threads = pr_threads(key, token)[1]
    resolved = {c["id"] for t in threads if t["resolved"] for c in t["comments"]}

    def login(c):
        return (c.get("user") or {}).get("login", "ghost")

    comments = [
        {"author": login(c), "path": c["path"], "line": c.get("line") or c.get("original_line"), "body": c["body"],
         "url": c.get("html_url"), "at": c.get("created_at") or "", "outdated": c.get("line") is None,
         **({"resolved": True} if c.get("id") in resolved else {})}
        for c in api_all(f"{base}/pulls/{number}/comments", token)
    ]
    comments += [
        {"author": login(c), "path": None, "line": None, "body": c["body"], "url": c.get("html_url"),
         "at": c.get("created_at") or ""}
        for c in api_all(f"{base}/issues/{number}/comments", token)
    ]
    comments += [
        {"author": login(r), "path": None, "line": None, "body": r.get("body") or "", "url": r.get("html_url"),
         "at": r.get("submitted_at") or "", **({"approved": True} if r.get("state") == "APPROVED" else {})}
        for r in api_all(f"{base}/pulls/{number}/reviews", token) if r.get("body") or r.get("state") == "APPROVED"
    ]
    return comments


def is_bot(login):
    return (login or "").lower().endswith(("[bot]", "-bot"))


def previous_comments(me, threads, existing, author=None):
    """My earlier comments on the PR, for the follow-up check: [{"id": "C1", "kind": "thread" or "general", "url",
    "path", "line", "resolved" (None for a general one), "outdated", "severity", "title", "body", "replies":
    [{"author", "body"}], "answered"}]. answered: whether anyone but me (and bots) replied in its thread; for a general
    comment, whether the PR's author wrote in its conversation since, None when the author isn't known. Each thread I started is one; a general comment of mine is one per part of it, as the
    app's reviews put each comment whose line isn't in the diff in their text, after the summary, between ---
    lines."""
    def mine(login):
        return bool(me) and (login or "").lower() == me.lower()

    items = []
    for t in threads:
        first = t["comments"][0]
        if mine(first["author"]):
            items.append({"kind": "thread", "url": first["url"], "path": t["path"],
                          "line": t["line"] or t["original_line"], "resolved": t["resolved"],
                          "outdated": t["outdated"], "body": first["body"].strip(),
                          "replies": [{"author": c["author"], "body": c["body"].strip()} for c in t["comments"][1:]],
                          "answered": any(not mine(c["author"]) and not is_bot(c["author"])
                                          for c in t["comments"][1:])})
    for e in existing:
        if e["path"] is None and mine(e["author"]):
            answered = None if not author or not e.get("at") else any(
                o["path"] is None and (o["author"] or "").lower() == author.lower() and not mine(o["author"])
                and o.get("at", "") > e["at"] for o in existing)
            for part in parts(e["body"]):
                if part.strip():
                    items.append({"kind": "general", "url": e.get("url"), "path": None, "line": None,
                                  "resolved": None, "outdated": False, "body": part.strip(), "replies": [],
                                  "answered": answered})
    for i, item in enumerate(items, 1):
        heading = re.match(r"\*\*\[([A-Z-]+)\]\*\*(?:[ \t]*\([^)\n]*\))?[ \t]*", item["body"])
        rest = item["body"][heading.end():] if heading else item["body"]
        title = next((line.strip() for line in rest.splitlines() if line.strip()), "")
        item.update(id=f"C{i}", severity=heading.group(1) if heading and heading.group(1) in SEVERITIES else None,
                    title=title if len(title) <= 120 else title[:119] + "…")
    return items


def parts(body):
    """A review's text cut at its --- lines, as the app joins the summary and the comments on lines outside the
    diff. Only a --- after a blank line, outside code blocks: not a heading's underline or a line of YAML."""
    found, lines, fenced = [], [], False
    for line in body.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if not fenced and line.strip() == "---" and (not lines or not lines[-1].strip()):
            found.append("\n".join(lines))
            lines = []
        else:
            lines.append(line)
    return found + ["\n".join(lines)]


def actionable(items):
    """How many of previous_comments()'s items may ask the author for something: the threads, and the general
    comments with a level, as the app posts them. A review's summary or an "LGTM" alone doesn't start a follow-up."""
    return sum(1 for item in items if item["kind"] == "thread" or item["severity"])


def previous_markdown(items):
    """context/previous-comments.md: my earlier comments, for the follow-up check."""
    def entry(item):
        if item["kind"] == "thread":
            where = f'thread on {item["path"]}' + (f':{item["line"]}' if item["line"] else "")
            state = ("resolved" if item["resolved"] else "open") + (", outdated" if item["outdated"] else "")
        else:
            where, state = "general comment, in a review's text or the PR's conversation", "no thread to resolve"
        replies = "".join(f'\n- {r["author"]}:\n\n{r["body"]}\n' for r in item["replies"])
        return (f'## {item["id"]} · {where} · {state}\n\n{item["url"] or ""}\n\n{item["body"]}\n'
                + (f"\n### Replies\n{replies}" if replies else "") + "\n")

    return "".join(entry(item) for item in items) or "(no earlier comments)\n"


def is_admin(login, admins):
    return login.lower() in {a.lower() for a in admins}


def pr_markdown(key, pr, issues, admins=()):
    """context/pr.md: the PR's title, author, description and linked issues, and the repo's admins if it has any."""
    author = (pr.get("user") or {}).get("login", "ghost")
    parts = [
        f'# {pr["title"]}\n\n{key} by {author}' + (" (admin)" if is_admin(author, admins) else "")
        + f': {pr["html_url"]}\n'
        + (f'Repo admins (tech lead and architects): {", ".join(admins)}\n' if admins else "")
        + f'Base branch: {pr["base"]["ref"]} · head branch: {pr["head"].get("ref") or "?"} · '
        f'head commit: {pr["head"]["sha"]}\n\n## Description\n\n'
        f'{pr.get("body") or "(no description)"}\n'
    ]
    for issue in issues:
        parts.append(f'\n## Linked issue #{issue["number"]}: {issue["title"]}\n\n{issue["url"]}\n\n'
                     f'{issue.get("body") or "(no description)"}\n')
    return "".join(parts)


def comments_markdown(existing, admins=()):
    """context/existing-comments.md, with the admins' comments and approvals, and the resolved threads, marked."""
    def entry(c):
        who = c["author"] + (" (admin)" if is_admin(c["author"], admins) else "")
        if c.get("approved"):
            return f"- {who} approved the PR" + (f':\n\n{c["body"]}\n\n' if c["body"] else "\n\n")
        return f'- {who}' + (f' on {c["path"]}:{c["line"]}' if c["path"] else "") \
            + (" (resolved thread)" if c.get("resolved") else "") + f':\n\n{c["body"]}\n\n'

    return "".join(entry(c) for c in existing) or "(no comments yet)\n"


def _normalize(text):
    return re.sub(r"\s+", " ", text or "").strip().lower()


LINE_SLACK = 5  # lines shift with new commits: the same text this close is the same comment


def already_on_pr(comment, existing):
    """True if an existing comment says (nearly) the same at the same place: in the review's text, or on the same
    file within LINE_SLACK lines (anywhere in it, for an outdated one, whose line is from an older version). Copilot
    already drops the ones that say it in other words; this catches the ones posted since the review, e.g. by an
    earlier push. A review's text is compared part by part too, as push() joins the summary and the comments on
    lines outside the diff. A reply in an earlier thread of mine is looked for wherever that thread is. A comment in
    a resolved thread doesn't count against a follow-up: it raises one again on purpose, as it was resolved without
    a fix."""
    texts = {_normalize(comment["body"])} | {_normalize(comment_text(comment, location, domain))  # domain: as posted
                                             for location in (False, True) for domain in (True, False)}  # before it
    followup = "followup" in sources(comment)
    for e in existing:
        if followup and e.get("resolved"):
            continue
        if comment["path"] and not comment.get("reply_to"):
            if e["path"] not in (None, comment["path"]):
                continue
            if e["path"] and comment["line"] and e["line"] and not e.get("outdated") \
                    and abs(e["line"] - comment["line"]) > LINE_SLACK:
                continue
        others = {_normalize(e["body"])} | ({_normalize(p) for p in parts(e["body"])} if e["path"] is None else set())
        if any(difflib.SequenceMatcher(None, text, other).ratio() >= 0.85 for text in texts for other in others):
            return True
    return False


def diff_path(row):
    """The new version's path in a diff's "+++ " row; None for /dev/null. Git ends a path that has a space with a
    tab, and quotes one with other characters C-style: "b/caf\\303\\251.ts"."""
    path = row[4:].rstrip("\t")
    if path.startswith('"') and path.endswith('"') and len(path) > 1:
        try:
            path = path[1:-1].encode("latin-1").decode("unicode_escape").encode("latin-1").decode("utf-8")
        except (UnicodeError, ValueError):
            return None
    return path[2:] if path.startswith("b/") else None


def commentable_lines(diff):
    """{path: set of line numbers in the new version that are in the diff}: where inline comments can go."""
    lines, path, right = {}, None, None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            path = diff_path(row)
            right = None
        elif row.startswith("@@"):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)", row)
            right = int(match.group(1)) if match else None
        elif path and right is not None and row[:1] in (" ", "+"):
            lines.setdefault(path, set()).add(right)
            right += 1
    return lines


def diff_excerpt(diff, path, line, before=6, after=3):
    """The rows of the diff around a line of the new version: [(kind, line number or None, text)], kind "+", "-" or
    " ", line numbers in the new version (None for a deleted line). None if the line isn't in the diff."""
    current, hunk = None, []
    old_left = new_left = 0  # the hunk's rows still to come, by its @@ header: a deleted "-- x" reads as "--- x"
    right = None
    for row in diff.splitlines() + [""]:  # the sentinel ends the last hunk
        if old_left > 0 or new_left > 0:
            kind = row[:1]
            if kind == "-":
                hunk.append(("-", None, row[1:]))
                old_left -= 1
            elif kind in (" ", "+"):
                hunk.append((kind, right, row[1:]))
                right += 1
                new_left -= 1
                old_left -= kind == " "
            elif kind != "\\":  # "\ No newline at end of file" is part of the hunk; anything else ends it
                old_left = new_left = 0
            if old_left > 0 or new_left > 0:
                continue
            at = next((j for j, (k, n, _) in enumerate(hunk) if n == line and k != "-"), None)
            if current == path and at is not None:
                return hunk[max(0, at - before):at + after + 1]
            hunk = []
            continue
        if row.startswith("+++ "):
            current = diff_path(row)
        elif match := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", row):
            old_left, right, new_left = int(match.group(1) or 1), int(match.group(2)), int(match.group(3) or 1)
    return None


def file_excerpt(clone, head, path, line, before=4, after=3):
    """The same rows from the file as it is at head, for a line the diff doesn't show; None if it can't be read."""
    try:
        out = subprocess.run(["git", "show", f"{head}:{path}"], cwd=clone, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = out.stdout.decode(errors="replace").splitlines()
    if out.returncode or not 1 <= line <= len(lines):
        return None
    first = max(1, line - before)
    return [(" ", n, lines[n - 1]) for n in range(first, min(len(lines), line + after) + 1)]


def code_excerpts(workdir, clone, head, comments):
    """{(path, line): rows} for the comments on a line: the code they're about, as diff_excerpt gives it."""
    try:
        with open(os.path.join(workdir, "context", "diff.patch")) as f:
            diff = f.read()
    except OSError:
        diff = ""
    code = {}
    for c in comments:
        where = (c["path"], c["line"])
        if c["path"] and c["line"] and where not in code:
            rows = diff_excerpt(diff, *where) or (file_excerpt(clone, head, *where) if head else None)
            if rows:
                code[where] = rows
    return code


def git(args, cwd=None, token=None):
    cmd, env = ["git"], dict(os.environ, GIT_TERMINAL_PROMPT="0")
    if token:
        # the token goes through the environment, never on the command line or into a git config
        cmd += ["-c", "credential.helper=", "-c",
                'credential.helper=!f() { echo username=x-access-token; echo "password=$PRR_GIT_TOKEN"; }; f']
        env["PRR_GIT_TOKEN"] = token
    out = subprocess.run(cmd + args, cwd=cwd, env=env, capture_output=True, text=True, timeout=1800)
    if out.returncode:
        raise RuntimeError(f"git {args[0]} failed: {out.stderr.strip()[-300:]}")
    return out.stdout


# --- Review ------------------------------------------------------------------

def prepare(key, workdir, clones_dir, token, admins=()):
    """Write the PR's context to workdir/context and check out its head in workdir/checkout. admins: the logins of
    the repo's tech lead and architects, marked in the context so Copilot doesn't ask them for their own sign-off.

    Returns {"head": sha, "base": the base branch's ref in the checkout, "previous": how many earlier comments of
    mine may ask the author for something, see actionable(): the follow-up runs only when there are some}.
    """
    owner, name, number = split_key(key)
    context = os.path.join(workdir, "context")
    os.makedirs(context, exist_ok=True)

    pr = api("GET", f"/repos/{owner}/{name}/pulls/{number}", token)
    issues = api("POST", "/graphql", token, {"query": CONTEXT_QUERY, "variables": {
        "owner": owner, "name": name, "number": number,
    }})["data"]["repository"]["pullRequest"]["closingIssuesReferences"]["nodes"]
    write(os.path.join(context, "pr.md"), pr_markdown(key, pr, issues, admins))
    write(os.path.join(context, "diff.patch"),
          api("GET", f"/repos/{owner}/{name}/pulls/{number}", token, accept="application/vnd.github.diff"))
    me, threads = pr_threads(key, token)
    existing = existing_comments(key, token, threads)
    write(os.path.join(context, "existing-comments.md"), comments_markdown(existing, admins))
    previous = previous_comments(me, threads, existing, (pr.get("user") or {}).get("login"))
    write(os.path.join(context, "previous-comments.md"), previous_markdown(previous))
    write(os.path.join(context, "previous-comments.json"), json.dumps(previous, indent=2))

    # One full clone per repo, reused. Copilot's sandbox only reads inside the review folder, so each review gets
    # its own clone of it there (hardlinked, so it's quick): a worktree's .git would point outside.
    clone = os.path.join(clones_dir, owner, name)
    base, head = pr["base"]["ref"], pr["head"]["sha"]
    base_ref = f"+refs/heads/{base}:refs/remotes/origin/{base}"
    refs = [f"+refs/remotes/origin/{base}:refs/remotes/origin/{base}", f"+refs/prr/{number}:refs/prr/{number}"]
    checkout = os.path.join(workdir, "checkout")
    remove_checkout(workdir)
    with CLONE_LOCKS.setdefault(clone, threading.Lock()):  # setdefault is atomic
        partial = os.path.isdir(clone) and subprocess.run(
            ["git", "config", "--get", "remote.origin.partialclonefilter"], cwd=clone, capture_output=True, text=True
        ).stdout.strip()
        if partial or not os.path.isdir(os.path.join(clone, ".git")):  # partial: git would fetch blobs in the sandbox
            shutil.rmtree(clone, ignore_errors=True)
            git(["clone", "--no-checkout", f"https://github.com/{owner}/{name}.git", clone], token=token)
        try:  # by its sha: GitHub can move refs/pull/N/head minutes, even an hour, after a push
            git(["fetch", "--force", "origin", base_ref, f"+{head}:refs/prr/{number}"], cwd=clone, token=token)
        except RuntimeError:  # a fork's commit, which GitHub serves only once refs/pull/N/head has it
            git(["fetch", "--force", "origin", base_ref, f"+refs/pull/{number}/head:refs/prr/{number}"],
                cwd=clone, token=token)
        if subprocess.run(["git", "cat-file", "-e", f"{head}^{{commit}}"], cwd=clone).returncode:
            raise RuntimeError(f"GitHub hasn't updated #{number}'s code to its last push yet. Retry in a few minutes.")
        git(["clone", "--local", "--no-checkout", clone, checkout])
        git(["fetch", "--force", "--no-tags", "origin"] + refs, cwd=checkout)
    # a symlink the PR adds becomes a file holding its target: nothing in the checkout points outside it
    git(["-c", "core.symlinks=false", "checkout", "--quiet", "--detach", head], cwd=checkout)
    seal(checkout)
    # earlier: the app's own copy of my earlier comments, kept outside the folder Copilot can write in
    return {"head": head, "base": f"origin/{base}", "previous": actionable(previous), "earlier": previous}


def seal(checkout):
    """Once the PR's code is checked out, before Copilot reads it: no folder in it is a repository of its
    own (unrepo), and its .git is read-only. Copilot's allowed git commands can write a file (git log --output=), and
    a .git/config, or a .git/commondir pointing at the PR's files, of the PR's choice would run a program on the
    next git diff (diff.external, textconv, ...). Reading git needs no write: an index refresh is skipped."""
    unrepo(checkout)
    git_dir = os.path.join(checkout, ".git")
    os.chmod(os.path.join(git_dir, "config"), 0o444)
    os.chmod(git_dir, 0o555)


def rmtree(path):
    """shutil.rmtree, also through a sealed checkout's read-only .git; other errors are ignored, as with
    ignore_errors."""
    def writable(func, failed, exc):
        if isinstance(exc, PermissionError) and not os.path.islink(os.path.dirname(failed)):
            try:
                os.chmod(os.path.dirname(failed), 0o755)
                func(failed)
            except OSError:
                pass
    shutil.rmtree(path, onexc=writable)


def unrepo(checkout):
    """Take HEAD out of every folder in the PR's files that git would take for a repository of its own (HEAD, objects
    and refs), so no git run inside it reads that folder's config, whatever git's settings. Returns their paths."""
    found = []
    for folder, dirs, files in os.walk(checkout):
        if folder == checkout:
            dirs[:] = [d for d in dirs if d != ".git"]
        if "HEAD" in files and "objects" in dirs and "refs" in dirs:
            os.remove(os.path.join(folder, "HEAD"))
            found.append(os.path.relpath(folder, checkout))
    return found


def remove_planted(workdir):
    """Instructions an earlier run in the review folder may have written there for the next one to load: reviews,
    re-checks and explanations all run in it."""
    for planted in PLANTED:
        remove(os.path.join(workdir, planted))


def remove(path):
    """Remove a file, a folder or a symlink; a symlink is removed, never followed."""
    if os.path.islink(path) or os.path.isfile(path):
        os.remove(path)
    elif os.path.isdir(path):
        rmtree(path)


def inside(path, folder):
    """Whether path, symlinks resolved, is folder or inside it."""
    real = os.path.realpath(folder)
    return os.path.commonpath([os.path.realpath(path), real]) == real


def git_env(env):
    """env with GIT_HARDENING added to what git reads from the environment. Both ways, as Copilot may set
    GIT_CONFIG_COUNT for its own git settings, which replaces ours there."""
    env = dict(env)
    count = int(env.get("GIT_CONFIG_COUNT") or 0) if str(env.get("GIT_CONFIG_COUNT") or "0").isdigit() else 0
    for i, (k, v) in enumerate(GIT_HARDENING.items(), start=count):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    env["GIT_CONFIG_COUNT"] = str(count + len(GIT_HARDENING))
    params = " ".join(f"'{k}'='{v}'" for k, v in GIT_HARDENING.items())
    env["GIT_CONFIG_PARAMETERS"] = f'{env["GIT_CONFIG_PARAMETERS"]} {params}' if env.get("GIT_CONFIG_PARAMETERS") \
        else params
    return env


def remove_checkout(workdir):
    remove(os.path.join(workdir, "checkout"))


def review_prompt(key, base, agents=None):
    """The prompt for a PR. agents: the subagents to run, None for all; the others' lines are left out, and so are
    the blocks between <!-- name --> and <!-- /name --> of the ones that are off. The markers never go in."""
    with open(PROMPT_PATH) as f:
        lines = f.read().splitlines(keepends=True)
    off = set(SUBAGENTS) - set(SUBAGENTS if agents is None else agents)
    kept, skipping = [], None
    for line in lines:
        if marker := re.fullmatch(r"<!-- (/?)([\w-]+) -->\n?", line):
            closing, name = marker.groups()
            if not closing and name in off:
                skipping = name
            elif closing and name == skipping:
                skipping = None
            continue
        if skipping or ((match := re.match(r"\s*- `([\w-]+)`:", line)) and match.group(1) in off):
            continue
        kept.append(line)
    prompt = "".join(kept)
    for name, value in {"key": key, "base": base}.items():
        prompt = prompt.replace("{{" + name + "}}", value)
    return prompt


def start(key, workdir, session_id, base, model=None, effort=None, context=None, agents=None, max_ai_credits=None):
    """Start Copilot in the background; returns the Popen. It outlives the app, so a restart can pick it up.
    model, effort, context: None for Copilot's own setting. The subagents inherit them. agents: as review_prompt()."""
    return launch(review_prompt(key, base, agents), workdir, workdir, session_id, f"Review {key}",
                  os.path.join(workdir, "result.json"), model, effort, context, max_ai_credits)


def launch(prompt, workdir, files, session_id, name, output, model=None, effort=None, context=None,
           max_ai_credits=None, agents=True):
    """Run Copilot headless on a prompt, in the review folder, locked down as reviews are. files: the folder for its
    log (copilot.log), usage.json and transcript (session.md), and its own copy of the agents. output: the one file
    it may write, None for none: its answer is its last message, see final_message(). agents: whether it gets the
    subagents."""
    copilot = find_copilot()
    if not copilot:
        raise RuntimeError("Copilot CLI not found; install it with `brew install copilot-cli`")
    # The sandbox can write in the review folder, so an earlier run may have left a symlink where this one's files
    # go, for the app, which isn't sandboxed, to delete or write through: those are removed, never followed.
    if files != workdir:
        parent = os.path.dirname(files)
        if os.path.islink(parent):
            os.remove(parent)
        if os.path.islink(files):
            os.remove(files)
    os.makedirs(files, exist_ok=True)
    if not inside(files, workdir):
        raise RuntimeError(f"{files} isn't inside the review folder.")
    for written in ("copilot", "copilot.log", "usage.json", "session.md"):  # here by the app or by Copilot
        if os.path.islink(os.path.join(files, written)):
            os.remove(os.path.join(files, written))
    # The sandbox can write in the folders it's given: each run gets a copy of the agents, so nothing a run writes
    # reaches the next one, and the app reads its prompts from the original.
    copy = os.path.join(files, "copilot")
    remove(copy)
    if agents:
        shutil.copytree(COPILOT_DIR, copy, ignore=shutil.ignore_patterns("__pycache__"))
    remove_planted(workdir)
    cmd = [
        copilot, "-p", prompt,
        "--no-ask-user", "--disable-builtin-mcps", "--sandbox", "--disallow-temp-dir",
        *(["--add-dir", copy] if agents else []),
        "--session-id", session_id, "--name", name,
        "--output-format", "json",
        "--usage-output-file", os.path.join(files, "usage.json"),
        "--share", os.path.join(files, "session.md"),
        *([f"--allow-tool=write({output})"] if output else []),
    ]
    cmd += [f"--allow-tool=shell({command})" for command in ALLOWED_SHELL]
    cmd += [f"--deny-tool={tool}" for tool in DENIED_TOOLS]
    server = atlassian_server()
    if server:
        cmd += [f"--allow-tool={server}({tool})" for tool in ATLASSIAN_READ_TOOLS]
        cmd += [f"--deny-tool={server}({tool})" for tool in ATLASSIAN_WRITE_TOOLS]
    for other in mcp_servers():  # e.g. a GitHub, fetch or browser server: no web or GitHub access
        if other != server:
            cmd += ["--disable-mcp-server", other]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--reasoning-effort", effort]
    if context:
        cmd += ["--context", context]
    if max_ai_credits:
        cmd += ["--max-ai-credits", str(max_ai_credits)]
    # COPILOT_ALLOW_ALL would approve every tool, and "true" would also trust the checkout's hooks and MCP servers
    env = git_env({k: v for k, v in os.environ.items() if k != "COPILOT_ALLOW_ALL"})
    # The review folder is the working directory: the sandbox can read and write there, and in the agents' copy. It
    # isn't the checkout, so Copilot doesn't load the PR's own instructions, agents or hooks. Copilot gets its own
    # copy of the log file.
    with open_new(os.path.join(files, "copilot.log")) as log:
        return subprocess.Popen(cmd, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def mcp_servers(path=None):
    """{name: server} of the MCP servers in Copilot's config; {} when it can't be read."""
    try:
        with open(path or MCP_CONFIG) as f:
            servers = json.load(f).get("mcpServers")
    except (OSError, ValueError, AttributeError):
        return {}
    return servers if isinstance(servers, dict) else {}


def atlassian_server(path=None):
    """The name of the Atlassian MCP server in Copilot's config, or None when there's none."""
    return next((name for name, server in mcp_servers(path).items()
                 if isinstance(server, dict) and re.match(r"https://([\w-]+\.)*atlassian\.com/",
                                                          str(server.get("url") or ""))), None)


def mcp_status(workdir, server):
    """The MCP server's last status in the run's log ("connected", "needs-auth", "failed", ...), None if it isn't
    there."""
    status = None
    try:
        with open(os.path.join(workdir, "copilot.log"), errors="ignore") as f:
            for line in f:
                if server not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                if event.get("type") == "session.mcp_server_status_changed" and data.get("serverName") == server:
                    status = data.get("status")
    except FileNotFoundError:
        pass
    return status


SIGN_IN = "Atlassian needs you to sign in again"


def note_access(workdir, result, server=None):
    """Put the reason I can fix in place of Copilot's for each ticket it couldn't open: Atlassian wanted a sign-in,
    didn't connect, or isn't set up. Returns whether it changed anything."""
    unread = unread_tickets(result)
    if not unread:
        return False
    server = server or atlassian_server()
    status = mcp_status(workdir, server) if server else None
    if not server:
        reason = "no Atlassian MCP server is set up in Copilot"
    elif status == "needs-auth":
        reason = SIGN_IN
    elif status not in (None, "connected"):
        reason = f"Copilot's Atlassian MCP server didn't connect ({status})"
    else:
        return False
    for ticket in unread:
        ticket["reason"] = reason
    return True


def unread_tickets(result):
    """The tickets the review couldn't open, [{"key", "read", "skipped", "reason"}]."""
    return [t for t in result.get("tickets") or [] if not t["read"] and not t.get("skipped")]


def skipped_tickets(result):
    """The tickets the review left unopened on purpose, e.g. a parent the PR names only as background."""
    return [t for t in result.get("tickets") or [] if not t["read"] and t.get("skipped")]


def tickets(value):
    """result.json's "tickets", each {"key", "read", "skipped", "reason"}; entries without a ticket key are dropped.
    skipped: not opened on purpose, as the PR names it only as background, rather than for want of access."""
    found = []
    for t in value if isinstance(value, list) else []:
        if isinstance(t, dict) and isinstance(t.get("key"), str) and TICKET_KEY.fullmatch(t["key"].strip()):
            read = t.get("read") is True
            found.append({"key": t["key"].strip(), "read": read, "skipped": not read and t.get("skipped") is True,
                          "reason": str(t.get("reason") or "").strip()})
    return found


FOLLOWUP_KEYS = ("kind", "url", "path", "line", "resolved", "outdated", "severity", "title",  # from previous_comments
                 "answered")


def followups(value):
    """result.json's "followups": [{"id", "verdict": one of FOLLOWUP_VERDICTS or None (not checked), "reason"}],
    and once note_followups() has joined them with my earlier comments, those comments' FOLLOWUP_KEYS too, and
    "reopened": whether I replied in its thread from the review window, which reopens it if it was resolved."""
    found = []
    for f in value if isinstance(value, list) else []:
        if isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"].strip():
            verdict = str(f.get("verdict") or "").strip().lower().replace("_", "-").replace(" ", "-")
            entry = {"id": f["id"].strip(), "verdict": verdict if verdict in FOLLOWUP_VERDICTS else None,
                     "reason": str(f.get("reason") or "").strip()}
            if "kind" in f:
                entry.update({k: f.get(k) for k in FOLLOWUP_KEYS}, reopened=f.get("reopened") is True)
            found.append(entry)
    return found


def note_followups(workdir, result, previous=None):
    """Join the follow-up's verdicts with my earlier comments, so the result says on its own what each was, wherever
    it's shown: each earlier comment gets an entry, with verdict None when the follow-up gave it none. A comment that
    raises an earlier thread of mine again gets its link as "reply_to", so it goes in that thread. Only on Copilot's
    result as it wrote it, once: what it says about the comments beyond their verdicts (their kind, link, ...) is
    replaced by what the app knows. previous: prepare()'s "earlier", the app's copy; else
    context/previous-comments.json, which the run could have rewritten. Returns whether it changed anything."""
    if previous is None:
        try:
            with open(os.path.join(workdir, "context", "previous-comments.json")) as f:
                previous = json.load(f)
        except (OSError, ValueError):
            return False
    if not isinstance(previous, list):
        return False
    verdicts = {f["id"]: f for f in result["followups"]}
    result["followups"] = [
        {"id": item["id"], "verdict": (verdicts.get(item["id"]) or {}).get("verdict"),
         "reason": (verdicts.get(item["id"]) or {}).get("reason", ""), **{k: item.get(k) for k in FOLLOWUP_KEYS},
         "reopened": False}
        for item in previous if isinstance(item, dict) and isinstance(item.get("id"), str)
    ]
    threads = {f["id"]: f["url"] for f in result["followups"] if f["kind"] == "thread" and f["url"]}
    for c in result["comments"]:
        c["reply_to"] = threads.get(c.get("followup"))
    return bool(result["followups"])


def untrusted(result):
    """Drop what only the app may say from Copilot's result as it wrote it: the threads its comments reply in, and
    what the follow-up's entries say beyond their verdicts. note_followups() puts back the ones it knows. Returns
    whether it changed anything."""
    changed = False
    for c in result["comments"]:
        changed |= c["reply_to"] is not None
        c["reply_to"] = None
    plain = [{k: f[k] for k in ("id", "verdict", "reason")} for f in result["followups"]]
    changed |= plain != result["followups"]
    result["followups"] = plain
    return changed


def followup_counts(result):
    """{"not_fixed": partly or not addressed, "pushed_back", "addressed", "unchecked"} of my earlier comments, the
    ones that asked for nothing left out."""
    verdicts = [f["verdict"] for f in result.get("followups") or [] if f["verdict"] != "no-request"]
    return {"not_fixed": sum(v in NOT_FIXED for v in verdicts), "pushed_back": verdicts.count("pushed-back"),
            "addressed": verdicts.count("addressed"), "unchecked": verdicts.count(None)}


# --- Re-checking one comment ------------------------------------------------------

RECHECK_PROMPT_PATH = os.path.join(COPILOT_DIR, "recheck-prompt.md")
RECHECK_VERDICTS = VERDICTS + ["rejected"]


def recheck_dir(workdir, cid):
    return os.path.join(workdir, "recheck", str(cid))


def recheck_prompt(key, comment, concerns, output):
    """The prompt for a re-check of one comment, with the concerns of the explanation of it."""
    finding = {k: comment[k] for k in ("severity", "title", "path", "line", "body", "source")}
    with open(RECHECK_PROMPT_PATH) as f:
        prompt = f.read()
    for name, value in {"key": key, "finding": json.dumps(dict(finding, id=0), indent=2), "concerns": concerns,
                        "output": output}.items():
        prompt = prompt.replace("{{" + name + "}}", value)
    return prompt


def start_recheck(key, workdir, cid, session_id, comment, concerns, model=None, effort=None, context=None):
    """Have Copilot's verifier check one comment again, against the explainer's concerns about it. Needs the checkout.
    Its verdict goes to recheck_dir()/verdict.json; returns the Popen."""
    files = recheck_dir(workdir, cid)
    if os.path.islink(os.path.dirname(files)):  # left by a run in the folder: removed, not deleted through
        os.remove(os.path.dirname(files))
    remove(files)  # an earlier re-check's
    output = os.path.join(files, "verdict.json")
    return launch(recheck_prompt(key, comment, concerns, os.path.relpath(output, workdir)), workdir, files,
                  session_id, f"Re-check {key}", output, model, effort, context)


def read_recheck(workdir, cid):
    """The verifier's verdict on the comment: {"verdict": one of RECHECK_VERDICTS, "reason", and for corrected and
    question, "severity", "title", "body"}; raises RuntimeError with why there's none."""
    files = recheck_dir(workdir, cid)
    try:
        with open(os.path.join(files, "verdict.json")) as f:
            data = json.load(f)
    except FileNotFoundError:
        error, said = why_no_result(files)
        raise RuntimeError(f"Copilot stopped before writing a verdict: {error}" if error else
                           "Copilot finished without a verdict" + (f". It said: {said}" if said else ".")) from None
    except ValueError as e:
        raise RuntimeError(f"Copilot wrote an invalid verdict: {e}") from None
    if not isinstance(data, dict) or data.get("verdict") not in RECHECK_VERDICTS:
        raise RuntimeError("Copilot wrote a verdict that isn't one of " + ", ".join(RECHECK_VERDICTS) + ".")
    outcome = {"verdict": data["verdict"], "reason": str(data.get("reason") or "").strip()}
    if data["verdict"] in ("corrected", "question"):
        body = data.get("body")
        if not (isinstance(body, str) and body.strip()):
            raise RuntimeError(f'Copilot said "{data["verdict"]}" without the corrected comment.')
        outcome.update(severity="QUESTION" if data["verdict"] == "question" else severity(data.get("severity")),
                       title=str(data.get("title") or "").strip(), body=body.strip())
    return outcome


def apply_recheck(result, cid, outcome):
    """Apply a re-check's verdict to the comment with id cid in a read_result() result: kept, corrected (its new
    level, title and text), or dropped to "rejected". Returns "kept", "corrected" or "dropped"; None when the
    comment is gone (pushed, or discarded meanwhile)."""
    comment = next((c for c in result["comments"] if str(c["id"]) == str(cid)), None)
    if comment is None:
        return None
    note = (outcome["reason"] + " " if outcome["reason"] else "") + "(Re-checked after the explanation.)"
    if outcome["verdict"] == "rejected":
        result["comments"].remove(comment)
        result["rejected"].append({"title": comment["title"], "source": comment["source"],
                                   "sources": comment.get("sources") or [], "reason": note})
        return "dropped"
    if outcome["verdict"] == "confirmed":
        comment["verification"] = {"verdict": "confirmed", "note": note}
        return "kept"
    comment.update({k: outcome[k] for k in ("severity", "title", "body")},
                   verification={"verdict": outcome["verdict"], "note": note})
    result["comments"].sort(key=lambda c: SEVERITIES.index(c["severity"]))
    return "corrected"


def stop(pid):
    if not pid:
        return  # see started_as()
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def started_as(pid, marker):
    """Whether pid is still the process the app started: its command line has marker, e.g. the run's session id.
    After a restart, a pid of a run that ended meanwhile may be another process's."""
    if not pid or not marker:
        return False
    try:
        out = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True  # can't tell: as before
    return marker in out.stdout


def alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_result(workdir):
    """Copilot's comments: {"summary": str, "summary_edited": bool,
    "comments": [{"id", "severity", "title", "path", "line", "body", "source", "sources", "edited",
                  "verification", "followup", "reply_to"}],
    "rejected": [{"title", "source", "reason"}], "tickets": [{"key", "read", "skipped", "reason"}],
    "followups": see followups()}; raises if missing.
    id: the comment's place in Copilot's list, kept when the result is saved again, so it outlasts edits.
    verification: the verifier's {"verdict": one of VERDICTS, "note"}, or None when it didn't sign the comment off;
    CORRECTED_BY_CLAUDE as the verdict in reviews from when I could replace it with Claude's version.
    rejected: the findings the verifier turned down, with why.
    tickets: the Jira tickets the PR names, whether Copilot opened them, and if not, whether it chose not to, and
    why."""
    if not os.path.isdir(workdir):
        raise RuntimeError(f"The review's files are gone: {workdir}")
    try:
        with open(os.path.join(workdir, "result.json")) as f:
            result = json.load(f)
    except FileNotFoundError:
        error, said = why_no_result(workdir)
        if error:
            text = f"Copilot stopped before writing a result: {error}"
        else:
            text = "Copilot finished without writing a result" + (f". It said: {said}" if said else "")
        raise RuntimeError(f"{text}\n\nLog: {workdir}/copilot.log") from None
    except ValueError as e:
        raise RuntimeError(f"Copilot wrote an invalid result.json: {e}") from None
    if not isinstance(result, dict):
        raise RuntimeError("Copilot wrote an invalid result.json: it isn't a JSON object")

    def listed(name):
        return result.get(name) if isinstance(result.get(name), list) else []

    def number(value):
        return isinstance(value, int) and not isinstance(value, bool)

    raw = [(i, c) for i, c in enumerate(listed("comments"))
           if isinstance(c, dict) and isinstance(c.get("body"), str) and c["body"].strip()]
    # an id stays the comment's for good, so no two may share one: Copilot's own, while it's unused, else its place
    # in the list, else the next free number
    taken = {c["id"] for _, c in raw if number(c.get("id"))}
    ids, used = {}, set()
    for i, c in raw:
        if number(c.get("id")) and c["id"] not in used:
            ids[i] = c["id"]
            used.add(c["id"])
    for i, c in raw:
        if i not in ids:
            free = i if i not in used and i not in taken else next(n for n in range(len(raw) + len(used) + 1)
                                                                   if n not in used and n not in taken)
            ids[i] = free
            used.add(free)
    comments = []
    for i, c in raw:
        path = c.get("path") if isinstance(c.get("path"), str) and c.get("path") else None
        line = c.get("line") if number(c.get("line")) and c["line"] > 0 and path else None
        comments.append({
            "id": ids[i],
            "severity": severity(c.get("severity")),
            "title": str(c.get("title") or "").strip(),
            "path": path,
            "line": line,
            "body": c["body"].strip(),
            "source": str(c.get("source", "")),
            "sources": sources(c),
            "edited": c.get("edited") is True,  # by me, in the review window
            "verification": verification(c.get("verification")),
            # a follow-up's: the earlier comment it raises again, and that comment's link once note_followups found
            # its thread: then it's posted as a reply there, not as a new comment
            "followup": c["followup"].strip() if isinstance(c.get("followup"), str) and c["followup"].strip() else None,
            "reply_to": c["reply_to"] if isinstance(c.get("reply_to"), str) and c["reply_to"] else None,
        })
    comments.sort(key=lambda c: SEVERITIES.index(c["severity"]))  # stable: Copilot's order within a level
    rejected = [{"title": str(r.get("title") or "").strip(), "source": str(r.get("source") or ""),
                 "sources": sources(r), "reason": str(r.get("reason") or "").strip()}
                for r in listed("rejected") if isinstance(r, dict)]
    return {"summary": str(result.get("summary") or ""), "summary_edited": result.get("summary_edited") is True,
            "comments": comments, "rejected": [r for r in rejected if r["title"] or r["reason"]],
            "tickets": tickets(result.get("tickets")), "followups": followups(result.get("followups"))}


def sources(comment):
    """Every subagent that found what the comment says, by its source name ("code"), the one whose wording it
    kept first: its "sources", else its "source" alone."""
    names = [comment.get("source")] + (comment.get("sources") if isinstance(comment.get("sources"), list) else [])
    seen = []
    for name in names:
        if isinstance(name, str) and name.strip() and name.strip() not in seen:
            seen.append(name.strip())
    return seen


def verification(value):
    """The verifier's sign-off of a comment, {"verdict", "note"}, or None when there's none."""
    if not (isinstance(value, dict) and value.get("verdict") in VERDICTS + [CORRECTED_BY_CLAUDE]):
        return None
    return {"verdict": value["verdict"], "note": str(value.get("note") or "").strip()}


def signed_off(result):
    """Hold back the comments the verifier didn't sign off, e.g. when the orchestrator skipped it: they go to
    "rejected", so nothing reaches me unverified. Returns how many it held back."""
    held = [c for c in result["comments"] if c["verification"] is None]
    result["comments"] = [c for c in result["comments"] if c["verification"] is not None]
    result["rejected"] += [{"title": c["title"], "source": c["source"], "sources": c["sources"],
                            "reason": "Verification didn't sign it off, so it wasn't checked against the code."}
                           for c in held]
    return len(held)


def save_result(workdir, result):
    """Write the result back as read_result reads it, e.g. once I edited its comments."""
    path = os.path.join(workdir, "result.json")
    with open_new(path + ".tmp") as f:
        json.dump(result, f, indent=2)
    os.replace(path + ".tmp", path)  # a rename: a symlink at path is replaced, not followed


def open_new(path):
    """open(path, "w") for a file in a folder a sandboxed run can write in: what's there goes, and the file is
    created anew, never through a symlink left there, even one made in between."""
    if os.path.lexists(path):
        remove(path)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), "w")


def severity(value):
    """One of SEVERITIES; anything unrecognised becomes CONSIDER, so nothing is overstated."""
    text = re.sub(r"[^A-Z]", "", str(value or "").upper())
    return SEVERITY_ALIASES.get(text, "CONSIDER")


# @login or @org/team, not in an email address, a URL or a word
MENTION_RE = re.compile(r"(?<![\w`./@-])@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[A-Za-z0-9](?:[\w-]*[A-Za-z0-9])?)?)"
                        r"(?![\w@/-])")


def defang_mentions(text):
    """Put each @-mention in code, outside code blocks and spans, so posting the text notifies nobody: the PR's
    text can ask Copilot to tag someone."""
    out, fenced = [], False
    for line in text.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if fenced or line.lstrip().startswith(("```", "~~~")):
            out.append(line)
            continue
        pieces = re.split(r"(`+[^`]*`+)", line)  # the code spans at the odd places
        out.append("".join(p if i % 2 else MENTION_RE.sub(r"`@\1`", p) for i, p in enumerate(pieces)))
    return "\n".join(out)


def comment_text(comment, location=False, domain=True):
    """The comment as posted: the repo review format's `**[LEVEL]** (Domain) Title` heading, then the body.
    Domain: the checks that found it ("Repo conventions"), left out when none is known.
    location: name the file and line too, for comments that go in the review's body."""
    domains = [AGENT_LABELS[f"prr-{name}"] for name in sources(comment) if f"prr-{name}" in FINDERS] if domain else []
    heading = f'**[{comment["severity"]}]**' + (f' ({", ".join(domains)})' if domains else "") \
        + (f' {comment["title"]}' if comment["title"] else "")
    where = ""
    if location and comment["path"]:
        where = f'`{comment["path"]}' + (f':{comment["line"]}' if comment["line"] else "") + "`\n\n"
    return defang_mentions(f'{heading}\n\n{where}{comment["body"]}')


def why_no_result(workdir):
    """(the error that stopped the session, the orchestrator's last words) from the run's JSONL output; each None if
    there's none. A subagent's words aren't the orchestrator's: they're its report, e.g. its findings."""
    error = said = None
    printed = []  # plain "Error: " lines, as when Copilot can't reach its server before the session starts
    try:
        with open(os.path.join(workdir, "copilot.log"), errors="ignore") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    if line.startswith("Error: "):
                        printed.append(line[len("Error: "):].strip())
                    continue
                if not isinstance(event, dict):
                    continue
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                if event.get("type") == "session.error" and isinstance(data.get("message"), str):
                    error = data["message"].strip()
                    if data.get("errorCode") == "ai_credit_soft_cap_exhausted":
                        error += ' The cap per review is "copilot_max_ai_credits" in the config.'
                elif event.get("type") == "assistant.message" and isinstance(data.get("content"), str) and not (
                        data.get("parentToolCallId") or event.get("agentId")):
                    said = data["content"].strip()
    except FileNotFoundError:
        pass
    return error or ": ".join(printed) or None, said[:600] if said else None


def final_message(files):
    """(the text, the model) of Copilot's last message in a run's log, the orchestrator's, not a subagent's report;
    None when it has none. A message that also calls tools is one on the way, not the answer."""
    found = None
    try:
        with open(os.path.join(files, "copilot.log"), errors="ignore") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("type") != "assistant.message" or event.get("agentId"):
                    continue
                data = event.get("data") if isinstance(event.get("data"), dict) else {}
                content = data.get("content")
                if data.get("parentToolCallId") or data.get("toolRequests") or not isinstance(content, str):
                    continue
                if content.strip():
                    found = (content.strip(), data.get("model") if isinstance(data.get("model"), str) else None)
    except FileNotFoundError:
        pass
    return found


def _events(session_id):
    path = os.path.join(SESSION_STATE, session_id, "events.jsonl")
    try:
        with open(path, errors="ignore") as f:
            for line in f:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except FileNotFoundError:
        return


def credits_so_far(session_id):
    """AI credits used by a running session, from its latest usage checkpoint; None before the first one."""
    total = None
    for e in _events(session_id):
        data = e.get("data")
        if e.get("type") == "session.usage_checkpoint" and isinstance(data, dict) \
                and isinstance(data.get("totalNanoAiu"), (int, float)):
            total = data["totalNanoAiu"]
    return None if total is None else total / NANO_AIU


def credits(workdir, session_id):
    """{"total": AI credits, "agents": [(label, AI credits)], "tokens": n, "models": [(id, AI credits)]}: the
    orchestrator and each subagent, and each model, the most credits first, from the session's final metrics. Without them (e.g. a stopped review) only the total is known."""
    summary = None
    for e in _events(session_id):
        if e.get("type") == "session.shutdown":
            summary = e.get("data") or {}
    if summary is None:
        try:
            with open(os.path.join(workdir, "usage.json")) as f:
                summary = json.load(f)
        except (FileNotFoundError, ValueError):
            summary = {}
    total = summary.get("totalNanoAiu")
    if total is None:
        so_far = credits_so_far(session_id)
        return {"total": so_far or 0.0, "agents": [], "tokens": 0, "models": []}
    model_metrics = summary.get("modelMetrics") or {}
    if not model_metrics:  # add up the agents' instead
        for metrics in (summary.get("agentMetrics") or {}).values():
            for model, m in (metrics.get("modelMetrics") or {}).items():
                total_m = model_metrics.setdefault(model, {"usage": {}, "totalNanoAiu": 0})
                total_m["totalNanoAiu"] += m.get("totalNanoAiu") or 0
                for k, v in (m.get("usage") or {}).items():
                    total_m["usage"][k] = total_m["usage"].get(k, 0) + (v or 0)
    tokens = sum((m.get("usage") or {}).get("inputTokens", 0) + (m.get("usage") or {}).get("outputTokens", 0)
                 for m in model_metrics.values())
    per_agent = {}
    for agent_id, metrics in (summary.get("agentMetrics") or {}).items():
        name = "main" if agent_id == "main" else metrics.get("agentName") or agent_id
        per_agent[name] = per_agent.get(name, 0) + (metrics.get("totalNanoAiu") or 0)
    order = list(AGENT_LABELS)
    agents = sorted(per_agent.items(), key=lambda item: order.index(item[0]) if item[0] in order else len(order))
    return {
        "total": total / NANO_AIU,
        "agents": [(AGENT_LABELS.get(name, name), nano / NANO_AIU) for name, nano in agents],
        "tokens": tokens,  # input (cached included) and output, every agent
        "models": sorted(((model, (m.get("totalNanoAiu") or 0) / NANO_AIU) for model, m in model_metrics.items()),
                         key=lambda item: -item[1]),
    }


def to_push(key, comments, token, summary=None):
    """(the comments that aren't on the PR yet, how many were left out because they are, the summary unless it's on
    the PR already)."""
    existing = existing_comments(key, token)
    fresh = [c for c in comments if not already_on_pr(c, existing)]
    if summary and summary_on_pr(summary, existing):
        summary = None
    return fresh, len(comments) - len(fresh), summary


def summary_on_pr(summary, existing):
    """True if a review's text already has the summary (it's posted at the top of it)."""
    text = _normalize(defang_mentions(summary))
    return any(text in _normalize(e["body"]) or difflib.SequenceMatcher(None, text, _normalize(e["body"])).ratio() >= 0.85
               for e in existing if e["path"] is None)


def push(key, workdir, head, comments, token, summary=None, approve=False):
    """Post the comments as one review on the reviewed commit. Its text is the summary, if given, and the comments on
    lines outside the diff. approve: the review also approves the PR at that commit. A follow-up of an earlier
    thread of mine (its "reply_to") goes in that thread instead, which it reopens. @-mentions are put in code, so
    nobody is notified."""
    owner, name, number = split_key(key)
    replies = [c for c in comments if c.get("reply_to")]
    comments = [c for c in comments if not c.get("reply_to")]
    # The replies first and the review last, so a failure leaves no review posted: pushing again posts it once,
    # with its approval, and to_push() leaves out the replies already posted.
    me, threads = pr_threads(key, token) if replies else (None, [])
    for c in replies:
        reply_in_thread(key, c["reply_to"], comment_text(c), token, threads, me)
    with open(os.path.join(workdir, "context", "diff.patch")) as f:
        lines = commentable_lines(f.read())
    inline = [c for c in comments if c["path"] and c["line"] in lines.get(c["path"], ())]
    general = [c for c in comments if c not in inline]
    review = {
        "commit_id": head,
        "event": "APPROVE" if approve else "COMMENT",
        "comments": [
            {"path": c["path"], "line": c["line"], "side": "RIGHT", "body": comment_text(c)} for c in inline
        ],
    }
    body = "\n\n---\n\n".join(([defang_mentions(summary)] if summary else [])
                              + [comment_text(c, location=True) for c in general])
    if body:
        review["body"] = body
    if review["comments"] or body or approve:  # GitHub refuses a comment review with nothing in it
        api("POST", f"/repos/{owner}/{name}/pulls/{number}/reviews", token, review)


def head_sha(key, token):
    """The PR's current head commit."""
    owner, name, number = split_key(key)
    return api("GET", f"/repos/{owner}/{name}/pulls/{number}", token)["head"]["sha"]


def approve(key, head, token):
    """Approve the PR at a commit; head None: at its latest one."""
    owner, name, number = split_key(key)
    review = {"event": "APPROVE"}
    if head:
        review["commit_id"] = head
    api("POST", f"/repos/{owner}/{name}/pulls/{number}/reviews", token, review)


def write(path, text):
    with open(path, "w") as f:
        f.write(text)
