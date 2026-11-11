"""Explanations of review comments, in plain words, by Claude Code running headless on my Claude subscription.

Each one runs `claude -p` in the review's folder, where it can read the PR's context, the reviewer's transcript and
a checkout of the PR's head, and nothing else: no shell, no edits, no web. Its answer goes to
explain/<comment id>.json. Nothing here touches AppKit; the app calls these from worker threads.
"""
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading

import copilot_review

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
PROMPT_PATH = os.path.join(TOOL_DIR, "claude", "explain-prompt.md")
RECHECK_PART_RE = re.compile(r"\{\{#recheck\}\}\n(.*?)\{\{/recheck\}\}\n", re.DOTALL)  # of the prompt
DEFAULT_ACCOUNT = "~/.claude"  # where `claude` keeps its login when CLAUDE_CONFIG_DIR isn't set

MODELS = ["default", "fable", "opus", "sonnet", "haiku"]  # aliases for the latest of each; default: Claude Code's
EFFORTS = ["low", "medium", "high", "xhigh", "max"]  # --effort
CONTEXTS = ["auto", "500k", "200k"]  # --autocompact: the current models all have 1M; these compact sooner
TOOLS = "Read,Grep,Glob"  # read-only, and only inside the review folder

_lock = threading.Lock()
_checkout_users = {}  # workdir -> explanations using its checkout
_checkout_locks = {}  # workdir -> the lock of its checkout, see _checkout_lock()


def find_claude():
    return shutil.which("claude") or next(
        (p for p in (os.path.expanduser("~/.local/bin/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude")
         if os.path.exists(p)), None
    )


def _credential_var(name):
    """A variable that would run Claude on another login, a key, a token or another provider than the picked
    account: ANTHROPIC_API_KEY, ANTHROPIC_BASE_URL, CLAUDE_CODE_USE_BEDROCK, CLAUDE_CODE_OAUTH_TOKEN…"""
    return (name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_"))
            or name in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"))


def environment(account=None):
    """account: a Claude config folder (CLAUDE_CONFIG_DIR), None for the default one."""
    env = {k: v for k, v in os.environ.items() if not _credential_var(k)}
    if account:
        env["CLAUDE_CONFIG_DIR"] = os.path.expanduser(account)
    return env


def accounts():
    """The Claude logins to pick from: [(config folder or None for the default, label)], the label saying who is
    signed in there and on which plan. Another login is a folder ~/.claude-<name>, made by signing in with
    CLAUDE_CONFIG_DIR=~/.claude-<name> claude."""
    home = os.path.expanduser("~")
    found = [None] + sorted("~/" + os.path.basename(p) for p in glob.glob(os.path.join(home, ".claude-*"))
                            if os.path.isdir(p))
    return [(account, f"{account or DEFAULT_ACCOUNT} · {status_text(account_status(account))}") for account in found]


def account_status(account=None):
    """{"email", "plan"} of the login, {} when nobody is signed in there, None if it can't be told."""
    claude = find_claude()
    if not claude:
        return None
    try:
        out = subprocess.run([claude, "auth", "status", "--json"], capture_output=True, text=True, timeout=20,
                             env=environment(account), stdin=subprocess.DEVNULL)
        status = json.loads(out.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not status.get("loggedIn"):
        return {}
    plan = status.get("subscriptionType") or ("API key" if status.get("authMethod") != "claude.ai" else "")
    return {"email": status.get("email") or "", "plan": plan}


def status_text(status):
    if status is None:
        return "can't tell who's signed in"
    if not status:
        return "not signed in"
    plan = status["plan"]
    return status["email"] + (f" ({plan.title() if plan.islower() else plan})" if plan else "")


def comment_hash(comment):
    """Tells whether a comment changed since it was explained."""
    text = json.dumps([comment.get(k) for k in ("severity", "title", "path", "line", "body")])
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def comment_markdown(comment, sources=None):
    """The comment as the prompt gives it. sources: label of each reviewer subagent."""
    lines = [f'[{comment["severity"]}] {comment["title"]}'.rstrip()]
    if comment.get("path"):
        lines.append(f'File: {comment["path"]}' + (f', line {comment["line"]}' if comment.get("line") else ""))
    else:
        lines.append("A general comment, not on a line")
    if comment.get("source"):
        lines.append(f'Raised by: the {(sources or {}).get(comment["source"], comment["source"])} check')
    if comment.get("reply_to"):
        lines.append(f'Posted as a reply in the reviewer\'s earlier thread, which it reopens: {comment["reply_to"]}')
    return "\n".join(lines) + "\n\n" + comment["body"]


def explain_prompt(key, comment, sources=None, rechecked=None):
    """rechecked: what Copilot's re-check that kept this comment answered, {"concern" or None, "reason"}."""
    with open(PROMPT_PATH) as f:
        prompt = f.read()
    prompt = RECHECK_PART_RE.sub(lambda part: part.group(1) if rechecked else "", prompt)
    values = {"key": key, "comment": comment_markdown(comment, sources)}
    if rechecked:
        values.update(earlier_concern=rechecked["concern"] or "(not recorded)", copilot_reason=rechecked["reason"])
    for name, value in values.items():
        prompt = prompt.replace("{{" + name + "}}", value)
    return prompt


def output_path(workdir, cid):
    return os.path.join(workdir, "explain", f"{cid}.json")


# --- The checkout ---------------------------------------------------------------

def _checkout_lock(workdir):
    """The lock of one review's checkout: held while it's checked out or removed. _lock only guards the counts, so
    one repo's checkout doesn't hold up the others, nor the app, which counts out on its main thread."""
    with _lock:
        return _checkout_locks.setdefault(workdir, threading.Lock())


def _count_out(workdir):
    """One user fewer; True when that was the last one. Under _lock."""
    users = _checkout_users.get(workdir, 0) - 1
    if users > 0:
        _checkout_users[workdir] = users
        return False
    _checkout_users.pop(workdir, None)
    return True


def acquire_checkout(workdir, clone, head):
    """Check out the reviewed commit in workdir/checkout, from the repo's clone, unless it's there already. The
    review removed its own checkout when it finished. Each acquire needs a release_checkout()."""
    checkout = os.path.join(workdir, "checkout")
    with _lock:  # counted in first, so a release meanwhile doesn't remove what this checks out
        _checkout_users[workdir] = _checkout_users.get(workdir, 0) + 1
    with _checkout_lock(workdir):
        try:
            if os.path.isdir(os.path.join(checkout, ".git")) and subprocess.run(
                    ["git", "rev-parse", "HEAD"], cwd=checkout, capture_output=True, text=True).stdout.strip() == head:
                return
            copilot_review.remove_checkout(workdir)
            if subprocess.run(["git", "cat-file", "-e", f"{head}^{{commit}}"], cwd=clone,
                              capture_output=True).returncode:
                raise RuntimeError("The reviewed commit is gone from the repo's local clone. Discard the review "
                                   "and review the PR again.")
            with copilot_review.CLONE_LOCKS.setdefault(clone, threading.Lock()):
                copilot_review.git(["clone", "--local", "--no-checkout", "--quiet", clone, checkout])
            # a symlink the PR adds becomes a file holding its target: nothing in the checkout points outside it
            copilot_review.git(["-c", "core.symlinks=false", "checkout", "--quiet", "--detach", head], cwd=checkout)
            copilot_review.seal(checkout)  # as the review's own checkout was
        except Exception:
            with _lock:
                _count_out(workdir)
            raise


def adopt_checkout(workdir):
    """Count an explanation that was already running when the app started, as acquire_checkout() would have."""
    with _lock:
        _checkout_users[workdir] = _checkout_users.get(workdir, 0) + 1


def release_checkout(workdir, remove=True):
    """Remove the checkout once no explanation reads it. remove False: only count it out, as when the whole review
    folder goes anyway; that never waits for a checkout in progress."""
    if not remove:
        with _lock:
            _count_out(workdir)
        return
    with _checkout_lock(workdir):  # an acquire counted in meanwhile keeps it; one waiting checks it out again
        with _lock:
            last = _count_out(workdir)
        if last:
            copilot_review.remove_checkout(workdir)


def remove_unused_checkout(workdir):
    """Remove the checkout a review leaves when it ends, unless an explanation or a re-check has started reading it
    meanwhile. Under the checkout's lock, so one starting now waits, and checks it out again."""
    with _checkout_lock(workdir):
        with _lock:
            unused = not _checkout_users.get(workdir)
        if unused:
            copilot_review.remove_checkout(workdir)


# --- Running Claude ---------------------------------------------------------------

def start(key, workdir, cid, comment, model="default", effort="medium", context="auto", account=None, sources=None,
          rechecked=None):
    """Start Claude in the background; returns the Popen. Its answer goes to output_path(workdir, cid).
    rechecked: see explain_prompt."""
    claude = find_claude()
    if not claude:
        raise RuntimeError("Claude Code not found. Install it from https://claude.com/claude-code, then sign in "
                           "by running `claude`.")
    folder = os.path.join(workdir, "explain")
    if os.path.islink(folder):  # a run in the review folder may have left one, for the app to write through
        os.remove(folder)
    os.makedirs(folder, exist_ok=True)
    out = output_path(workdir, cid)
    copilot_review.remove_planted(workdir)  # Claude would load a CLAUDE.md a run left there
    cmd = [
        claude, "-p", explain_prompt(key, comment, sources, rechecked),
        "--output-format", "json",
        "--tools", TOOLS,
        # no hooks, settings, MCP servers, skills or saved session: only the files in the review folder
        "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
        "--effort", effort,
    ]
    if model != "default":
        cmd += ["--model", model]
    if context != "auto":
        cmd += ["--autocompact", context]
    # The review folder is the working directory, not the checkout, so the PR's own CLAUDE.md, settings and hooks
    # aren't loaded. Claude gets its own copies of the files; the app closes its own.
    # an earlier answer goes: this one replaces it
    with copilot_review.open_new(out) as stdout, copilot_review.open_new(out.replace(".json", ".log")) as stderr:
        return subprocess.Popen(cmd, cwd=workdir, env=environment(account), stdin=subprocess.DEVNULL,
                                stdout=stdout, stderr=stderr, start_new_session=True)


def model_name(model_id):
    """claude-sonnet-5-5 -> Sonnet 5.5"""
    parts = model_id.removeprefix("claude-").split("-")
    words = [p for p in parts if not p.isdigit()]
    version = ".".join(p for p in parts if p.isdigit())
    return " ".join(w.title() for w in words) + (f" {version}" if version else "")


def read(workdir, cid):
    """The finished explanation: {"text", "verdict", "concern", "correction": see split_correction, "model",
    "seconds"}; raises RuntimeError with why there's none."""
    out = output_path(workdir, cid)
    try:
        with open(out, errors="replace") as f:  # cut off in a character when Claude was killed mid-write
            raw = f.read()
    except FileNotFoundError:
        raise RuntimeError("Claude's answer is gone.") from None
    try:
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise ValueError("not a JSON object")
    except ValueError:
        log = ""
        try:
            with open(out.replace(".json", ".log")) as f:
                log = f.read().strip()
        except OSError:
            pass
        said = (log or raw).strip()[-400:]
        raise RuntimeError(f"Claude stopped without an answer{': ' + said if said else '.'}") from None
    text = str(result.get("result") or "").strip()
    if result.get("is_error") or result.get("subtype") != "success" or not text:
        raise RuntimeError(text or f'Claude stopped: {result.get("subtype") or "no answer"}')
    text, verdict = split_verdict(text)
    correction, text = split_correction(text)  # first: what it quotes isn't the explanation's concern
    concern, text = split_concern(text)
    usage = result.get("modelUsage") or {}
    main = max(usage, key=lambda m: usage[m].get("outputTokens", 0), default=None)
    return {"text": text, "verdict": verdict, "concern": concern, "correction": correction,
            "model": model_name(main) if main else "", "seconds": (result.get("duration_ms") or 0) / 1000}


CORRECTION_RE = re.compile(r"\s*<corrected-comment>\s*(.*?)\s*</corrected-comment>\s*", re.DOTALL)
CORRECTION_PARTS_RE = re.compile(r"[*_]*level[*_]*\s*:\s*[*_]*\s*([^\n]+)\n\s*[*_]*title[*_]*\s*:\s*[*_]*\s*([^\n]+)\n+(.+)",
                                 re.IGNORECASE | re.DOTALL)


def split_correction(text):
    """(the comment as Claude would post it instead, {"severity", "title", "body"}, or None; the explanation without
    it). One it wrote in another form stays in the text, to read."""
    match = CORRECTION_RE.search(text)
    parts = CORRECTION_PARTS_RE.fullmatch(match.group(1)) if match else None
    if not parts:
        return None, text
    correction = {"severity": copilot_review.severity(parts.group(1)), "title": parts.group(2).strip(" *_"),
                  "body": parts.group(3).strip()}
    return correction, (text[:match.start()] + "\n\n" + text[match.end():]).strip()


CONCERN_RE = re.compile(r"(?:^|\n\n)[ \t]*[*_]*concern[*_]*\s*:\s*[*_]*\s*(.+?)(?=\n\s*\n|\Z)", re.IGNORECASE | re.DOTALL)


def split_concern(text):
    """(the "**Concern:**" paragraph's text, or None; the explanation without that paragraph)."""
    match = CONCERN_RE.search(text)
    if not match:
        return None, text
    concern = match.group(1).strip()
    return concern, (text[:match.start()] + text[match.end():]).strip()


VERDICT_RE = re.compile(r"\n\s*[*_`]*verdict[*_`]*\s*:?\s*[*_`]*\s*(correct|partly correct|incorrect)\b[^\n]*$",
                        re.IGNORECASE)


def split_verdict(text):
    """(the explanation without its last line, the verdict it ends with: "correct", "partly" or "incorrect", or
    None when it has none)."""
    match = VERDICT_RE.search("\n" + text)
    if not match:
        return text, None
    verdict = match.group(1).lower()
    return text[:max(0, match.start() - 1)].rstrip(), {"partly correct": "partly"}.get(verdict, verdict)
