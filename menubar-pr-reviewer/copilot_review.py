"""Copilot reviews of a PR: gather its context, run Copilot CLI headless, read the result and the AI credits, push.

Nothing here touches AppKit; the app calls these from worker threads.
"""
import difflib
import json
import os
import re
import shutil
import signal
import subprocess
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
    "prr-verify": "Verification",
}
SUBAGENTS = [name for name in AGENT_LABELS if name != "main"]
VERIFIER = "prr-verify"  # runs after the others, and signs off their merged findings
CHECKERS = [name for name in SUBAGENTS if name != VERIFIER]  # check the PR in parallel; the comments' sources
VERDICTS = ["confirmed", "corrected", "question"]  # the verifier's, on the comments it signed off
CORRECTED_BY_CLAUDE = "corrected_by_claude"  # in a verification from when I could put Claude's version in place of a comment
# Copilot only reads and reports: the app posts the comments, after you've seen them. The PR's description and
# comments are written by others, so it gets an allowlist rather than --allow-all-tools: read-only shell commands,
# and writing its result file. Reading files inside the checkout and the --add-dir folders needs no permission.
ALLOWED_SHELL = [
    "git diff", "git log", "git show", "git blame", "git grep", "git status",
    "cd", "pwd", "ls", "cat", "head", "tail", "wc", "grep", "rg", "sort", "uniq", "diff",
]
EFFORTS = ["none", "minimal", "low", "medium", "high", "xhigh", "max"]  # --reasoning-effort
CONTEXTS = ["default", "long_context"]  # --context: the context window tier
# a backstop: deny rules win over allow rules
DENIED_TOOLS = ["shell(gh)", "shell(git push)", "shell(git fetch)", "shell(curl)", "shell(wget)", "url"]
# The Jira tickets a PR names are read with the Atlassian MCP server from ~/.copilot/mcp-config.json, signed in as
# me. Copilot runs read-only MCP tools without asking; the ones that write are denied by name, as a backstop.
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
    """The models Copilot CLI offers; [] if it can't tell. It has no command that lists only those."""
    copilot = find_copilot()
    if not copilot:
        return []
    try:
        out = subprocess.run([copilot, "help", "config"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_models(out.stdout)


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
            "Authorization": f"bearer {token}",
            "Accept": accept,
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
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


def existing_comments(key, token):
    """Every comment on the PR, by anyone: [{"author", "path", "line", "body"}]; path is None for general ones.
    Approvals are in it too, with or without a text, marked "approved": True."""
    owner, name, number = split_key(key)
    base = f"/repos/{owner}/{name}"

    def login(c):
        return (c.get("user") or {}).get("login", "ghost")

    comments = [
        {"author": login(c), "path": c["path"], "line": c.get("line") or c.get("original_line"), "body": c["body"]}
        for c in api_all(f"{base}/pulls/{number}/comments", token)
    ]
    comments += [
        {"author": login(c), "path": None, "line": None, "body": c["body"]}
        for c in api_all(f"{base}/issues/{number}/comments", token)
    ]
    comments += [
        {"author": login(r), "path": None, "line": None, "body": r.get("body") or "",
         **({"approved": True} if r.get("state") == "APPROVED" else {})}
        for r in api_all(f"{base}/pulls/{number}/reviews", token) if r.get("body") or r.get("state") == "APPROVED"
    ]
    return comments


def is_admin(login, admins):
    return login.lower() in {a.lower() for a in admins}


def pr_markdown(key, pr, issues, admins=()):
    """context/pr.md: the PR's title, author, description and linked issues, and the repo's admins if it has any."""
    author = (pr.get("user") or {}).get("login", "ghost")
    parts = [
        f'# {pr["title"]}\n\n{key} by {author}' + (" (admin)" if is_admin(author, admins) else "")
        + f': {pr["html_url"]}\n'
        + (f'Repo admins (tech lead and architects): {", ".join(admins)}\n' if admins else "")
        + f'Base branch: {pr["base"]["ref"]} · head commit: {pr["head"]["sha"]}\n\n## Description\n\n'
        f'{pr.get("body") or "(no description)"}\n'
    ]
    for issue in issues:
        parts.append(f'\n## Linked issue #{issue["number"]}: {issue["title"]}\n\n{issue["url"]}\n\n'
                     f'{issue.get("body") or "(no description)"}\n')
    return "".join(parts)


def comments_markdown(existing, admins=()):
    """context/existing-comments.md, with the admins' comments and approvals marked."""
    def entry(c):
        who = c["author"] + (" (admin)" if is_admin(c["author"], admins) else "")
        if c.get("approved"):
            return f"- {who} approved the PR" + (f':\n\n{c["body"]}\n\n' if c["body"] else "\n\n")
        return f'- {who}' + (f' on {c["path"]}:{c["line"]}' if c["path"] else "") + f':\n\n{c["body"]}\n\n'

    return "".join(entry(c) for c in existing) or "(no comments yet)\n"


def _normalize(text):
    return re.sub(r"\s+", " ", text or "").strip().lower()


def already_on_pr(comment, existing):
    """True if an existing comment says (nearly) the same at the same place. Copilot already drops the ones that
    say it in other words; this catches the ones posted since the review, e.g. by an earlier push."""
    texts = {_normalize(comment["body"])} | {_normalize(comment_text(comment, location, domain))  # domain: as posted
                                             for location in (False, True) for domain in (True, False)}  # before it
    for e in existing:
        if comment["path"] and e["path"] not in (None, comment["path"]):
            continue
        other = _normalize(e["body"])
        if any(difflib.SequenceMatcher(None, text, other).ratio() >= 0.85 for text in texts):
            return True
    return False


def commentable_lines(diff):
    """{path: set of line numbers in the new version that are in the diff}: where inline comments can go."""
    lines, path, right = {}, None, None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            path = row[6:] if row.startswith("+++ b/") else None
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
            current = row[6:] if row.startswith("+++ b/") else None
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

    Returns {"head": sha, "base": the base branch's ref in the checkout}.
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
    write(os.path.join(context, "existing-comments.md"), comments_markdown(existing_comments(key, token), admins))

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
    return {"head": head, "base": f"origin/{base}"}


def remove_checkout(workdir):
    shutil.rmtree(os.path.join(workdir, "checkout"), ignore_errors=True)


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
           max_ai_credits=None):
    """Run Copilot headless on a prompt, in the review folder, locked down as reviews are. files: the folder for its
    log (copilot.log), usage.json and transcript (session.md). output: the one file it may write."""
    copilot = find_copilot()
    if not copilot:
        raise RuntimeError("Copilot CLI not found; install it with `brew install copilot-cli`")
    os.makedirs(files, exist_ok=True)
    cmd = [
        copilot, "-p", prompt,
        "--no-ask-user", "--disable-builtin-mcps", "--sandbox", "--disallow-temp-dir",
        "--add-dir", COPILOT_DIR,
        "--session-id", session_id, "--name", name,
        "--output-format", "json",
        "--usage-output-file", os.path.join(files, "usage.json"),
        "--share", os.path.join(files, "session.md"),
        f"--allow-tool=write({output})",
    ]
    cmd += [f"--allow-tool=shell({command})" for command in ALLOWED_SHELL]
    cmd += [f"--deny-tool={tool}" for tool in DENIED_TOOLS]
    server = atlassian_server()
    if server:
        cmd += [f"--allow-tool={server}({tool})" for tool in ATLASSIAN_READ_TOOLS]
        cmd += [f"--deny-tool={server}({tool})" for tool in ATLASSIAN_WRITE_TOOLS]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--reasoning-effort", effort]
    if context:
        cmd += ["--context", context]
    if max_ai_credits:
        cmd += ["--max-ai-credits", str(max_ai_credits)]
    # COPILOT_ALLOW_ALL would approve every tool, and "true" would also trust the checkout's hooks and MCP servers
    env = {k: v for k, v in os.environ.items() if k != "COPILOT_ALLOW_ALL"}
    # The review folder is the working directory: the sandbox only reads there. It isn't the checkout either, so
    # Copilot doesn't load the PR's own instructions, agents or hooks. Copilot gets its own copy of the log file.
    with open(os.path.join(files, "copilot.log"), "w") as log:
        return subprocess.Popen(cmd, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)


def atlassian_server(path=None):
    """The name of the Atlassian MCP server in Copilot's config, or None when there's none."""
    try:
        with open(path or MCP_CONFIG) as f:
            servers = json.load(f).get("mcpServers") or {}
    except (OSError, ValueError, AttributeError):
        return None
    return next((name for name, server in servers.items()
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
                data = event.get("data") or {}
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


# --- Re-checking one comment ------------------------------------------------------

RECHECK_PROMPT_PATH = os.path.join(COPILOT_DIR, "recheck-prompt.md")
RECHECK_VERDICTS = VERDICTS + ["rejected"]


def recheck_dir(workdir, cid):
    return os.path.join(workdir, "recheck", str(cid))


def recheck_prompt(key, comment, concerns, output):
    """The prompt for a re-check of one comment, with the concerns of Claude's explanation of it."""
    finding = {k: comment[k] for k in ("severity", "title", "path", "line", "body", "source")}
    with open(RECHECK_PROMPT_PATH) as f:
        prompt = f.read()
    for name, value in {"key": key, "finding": json.dumps(dict(finding, id=0), indent=2), "concerns": concerns,
                        "output": output}.items():
        prompt = prompt.replace("{{" + name + "}}", value)
    return prompt


def start_recheck(key, workdir, cid, session_id, comment, concerns, model=None, effort=None, context=None):
    """Have Copilot's verifier check one comment again, against Claude's concerns about it. Needs the checkout.
    Its verdict goes to recheck_dir()/verdict.json; returns the Popen."""
    files = recheck_dir(workdir, cid)
    shutil.rmtree(files, ignore_errors=True)  # an earlier re-check's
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
    note = (outcome["reason"] + " " if outcome["reason"] else "") + "(Re-checked after Claude's explanation.)"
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
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def alive(pid):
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
                  "verification"}],
    "rejected": [{"title", "source", "reason"}], "tickets": [{"key", "read", "skipped", "reason"}]}; raises if missing.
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
    comments = []
    for i, c in enumerate(result.get("comments") or []):
        if not (isinstance(c, dict) and isinstance(c.get("body"), str) and c["body"].strip()):
            continue
        path = c.get("path") if isinstance(c.get("path"), str) and c.get("path") else None
        line = c.get("line") if isinstance(c.get("line"), int) and path else None
        comments.append({
            "id": c["id"] if isinstance(c.get("id"), int) and not isinstance(c["id"], bool) else i,
            "severity": severity(c.get("severity")),
            "title": str(c.get("title") or "").strip(),
            "path": path,
            "line": line,
            "body": c["body"].strip(),
            "source": str(c.get("source", "")),
            "sources": sources(c),
            "edited": c.get("edited") is True,  # by me, in the review window
            "verification": verification(c.get("verification")),
        })
    comments.sort(key=lambda c: SEVERITIES.index(c["severity"]))  # stable: Copilot's order within a level
    rejected = [{"title": str(r.get("title") or "").strip(), "source": str(r.get("source") or ""),
                 "sources": sources(r), "reason": str(r.get("reason") or "").strip()}
                for r in result.get("rejected") or [] if isinstance(r, dict)]
    return {"summary": str(result.get("summary") or ""), "summary_edited": result.get("summary_edited") is True,
            "comments": comments, "rejected": [r for r in rejected if r["title"] or r["reason"]],
            "tickets": tickets(result.get("tickets"))}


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
    with open(path + ".tmp", "w") as f:
        json.dump(result, f, indent=2)
    os.replace(path + ".tmp", path)


def severity(value):
    """One of SEVERITIES; anything unrecognised becomes CONSIDER, so nothing is overstated."""
    text = re.sub(r"[^A-Z]", "", str(value or "").upper())
    return SEVERITY_ALIASES.get(text, "CONSIDER")


def comment_text(comment, location=False, domain=True):
    """The comment as posted: the repo review format's `**[LEVEL]** (Domain) Title` heading, then the body.
    Domain: the checks that found it ("Repo conventions"), left out when none is known.
    location: name the file and line too, for comments that go in the review's body."""
    domains = [AGENT_LABELS[f"prr-{name}"] for name in sources(comment) if f"prr-{name}" in CHECKERS] if domain else []
    heading = f'**[{comment["severity"]}]**' + (f' ({", ".join(domains)})' if domains else "") \
        + (f' {comment["title"]}' if comment["title"] else "")
    where = ""
    if location and comment["path"]:
        where = f'`{comment["path"]}' + (f':{comment["line"]}' if comment["line"] else "") + "`\n\n"
    return f'{heading}\n\n{where}{comment["body"]}'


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
                data = event.get("data") or {}
                if event.get("type") == "session.error" and data.get("message"):
                    error = data["message"].strip()
                    if data.get("errorCode") == "ai_credit_soft_cap_exhausted":
                        error += ' The cap per review is "copilot_max_ai_credits" in the config.'
                elif event.get("type") == "assistant.message" and data.get("content") and not (
                        data.get("parentToolCallId") or event.get("agentId")):
                    said = data["content"].strip()
    except FileNotFoundError:
        pass
    return error or ": ".join(printed) or None, said[:600] if said else None


def _events(session_id):
    path = os.path.join(SESSION_STATE, session_id, "events.jsonl")
    try:
        with open(path, errors="ignore") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except FileNotFoundError:
        return


def credits_so_far(session_id):
    """AI credits used by a running session, from its latest usage checkpoint; None before the first one."""
    total = None
    for e in _events(session_id):
        if e.get("type") == "session.usage_checkpoint":
            total = (e.get("data") or {}).get("totalNanoAiu", total)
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
    text = _normalize(summary)
    return any(text in _normalize(e["body"]) or difflib.SequenceMatcher(None, text, _normalize(e["body"])).ratio() >= 0.85
               for e in existing if e["path"] is None)


def push(key, workdir, head, comments, token, summary=None, approve=False):
    """Post the comments as one review on the reviewed commit. Its text is the summary, if given, and the comments on
    lines outside the diff. approve: the review also approves the PR at that commit."""
    owner, name, number = split_key(key)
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
    body = "\n\n---\n\n".join(([summary] if summary else []) + [comment_text(c, location=True) for c in general])
    if body:
        review["body"] = body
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
