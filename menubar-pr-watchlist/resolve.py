"""Rebase one of my PRs onto the latest base branch, let Claude Code resolve the conflicts, and force-push with a lease.

Works in a bare clone per repo, kept under the work folder, with a throwaway worktree per PR: the user's own checkouts
are never touched. Nothing here touches AppKit; the app calls resolve() from a worker thread.
"""
import json
import os
import re
import shutil
import subprocess
import threading

CLAUDE_TIMEOUT = 3600
MAX_STOPS = 30  # conflicting commits in one rebase
# Claude only resolves the files at each stop; the app drives the rebase. It can't commit, push, reset or abort.
CLAUDE_TOOLS = "Read,Edit,Write,Grep,Glob,Bash"
CLAUDE_ALLOWED = [
    "Read", "Edit", "Write", "Grep", "Glob",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)", "Bash(git add:*)",
    "Bash(git rm:*)", "Bash(git checkout --ours:*)", "Bash(git checkout --theirs:*)",
]
ADDED_MARKER_RE = re.compile(r"^\+(<{7}|>{7})( |$)", re.MULTILINE)  # in a diff
MARKER_RE = re.compile(r"^(<{7}|>{7})( |$)", re.MULTILINE)  # in a file
CLONE_LOCKS = {}  # clone path -> Lock


def repo_url(name_with_owner):
    return f"https://github.com/{name_with_owner}.git"


def find_claude():
    return shutil.which("claude") or next(
        (p for p in (os.path.expanduser("~/.local/bin/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude")
         if os.path.exists(p)), None
    )


def git(args, cwd=None, token=None, check=True):
    cmd = ["git"]
    # no editor for rebase --continue, no password prompt
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true")
    if token:
        # the token goes through the environment, never on the command line or into a git config
        cmd += ["-c", "credential.helper=", "-c",
                'credential.helper=!f() { echo username=x-access-token; echo "password=$PRW_GIT_TOKEN"; }; f']
        env["PRW_GIT_TOKEN"] = token
    out = subprocess.run(cmd + args, cwd=cwd, env=env, capture_output=True, text=True, timeout=1800)
    if check and out.returncode:
        raise RuntimeError(f"git {args[0]} failed: {(out.stderr or out.stdout).strip()[-300:]}")
    return out


def rebase_dir(worktree):
    path = git(["rev-parse", "--git-path", "rebase-merge"], cwd=worktree).stdout.strip()
    return os.path.join(worktree, path)


def rebasing(worktree):
    return os.path.isdir(rebase_dir(worktree))


def progress(worktree):
    """(the commit being applied, how many there are), counting from 1; (None, None) if unknown."""
    try:
        return tuple(int(open(os.path.join(rebase_dir(worktree), name)).read()) for name in ("msgnum", "end"))
    except (OSError, ValueError):
        return None, None


def unmerged(worktree):
    out = git(["diff", "--name-only", "--diff-filter=U", "-z"], cwd=worktree).stdout
    return [path for path in out.split("\0") if path]


def with_markers(worktree, paths):
    found = []
    for path in paths:
        try:
            with open(os.path.join(worktree, path), errors="replace") as f:
                if MARKER_RE.search(f.read()):
                    found.append(path)
        except (FileNotFoundError, IsADirectoryError):
            pass  # deleted: resolved by removing it
    return found


def claude_prompt(key, pr, onto, fork_point, files, step, steps):
    which = f"commit {step} of {steps}" if step else "a commit"
    listed = "\n".join(f"- `{path}`" for path in files)
    return f"""You are in a git worktree of the pull request {key}, "{pr['title']}", in the middle of rebasing its \
branch `{pr['head']}` onto the latest `{pr['base']}`. The rebase stopped on conflicts while applying {which} of the \
PR. Conflicted files:

{listed}

Resolve them so that the PR's changes still do what they meant to, on top of what changed on `{pr['base']}`:

- `git show REBASE_HEAD` is the PR commit being applied.
- `git log -p {fork_point}..{onto} -- <file>` shows what changed on `{pr['base']}` since the PR branched off.
- Edit each conflicted file with the Edit tool until no conflict markers are left, then `git add` it (or `git rm` \
it if it should go).
- Only resolve this stop. Don't run `git rebase --continue`, commit, abort, reset or push: once you're done, the \
rebase is continued for you, and you're called again if a later commit conflicts.
- Only plain git commands run: anything chained (`;`, `&&`, `|`), prefixed (`cd`, `VAR=…`) or another program is \
refused. Run one git command at a time.
- If you can't resolve a conflict with confidence, leave its markers in and say why.

Reply with only one short line per file you resolved, saying what you kept. If you left any unresolved, say why."""


def run_claude(prompt, cwd, log_path):
    """Run Claude Code headless in cwd; returns its final message. Raises if it couldn't run or failed."""
    claude = find_claude()
    if not claude:
        raise RuntimeError("Claude Code not found. Install it from https://claude.com/claude-code and sign in by "
                           "running `claude`.")
    cmd = [
        claude, "-p", prompt, "--output-format", "json",
        "--tools", CLAUDE_TOOLS, "--allowedTools", *CLAUDE_ALLOWED, "--permission-mode", "acceptEdits",
        # no hooks, settings or MCP servers: the repo's own .claude settings could run anything
        "--setting-sources", "", "--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence",
    ]
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}  # started from a Claude Code session
    env.update(GIT_EDITOR="true", GIT_TERMINAL_PROMPT="0")
    out = subprocess.run(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=CLAUDE_TIMEOUT)
    with open(log_path, "a") as f:  # one run per stop
        f.write(f"--- prompt ---\n{prompt}\n--- stdout ---\n{out.stdout}\n--- stderr ---\n{out.stderr}\n")
    try:
        result = json.loads(out.stdout)
    except ValueError:
        raise RuntimeError(f"Claude Code failed: {(out.stderr or out.stdout).strip()[-300:]}") from None
    if result.get("is_error"):
        raise RuntimeError(f"Claude Code failed: {str(result.get('result'))[-300:]}")
    return (result.get("result") or "").strip()


def resolve(key, pr, token, work_dir):
    """Rebase the PR onto its base, resolve conflicts with Claude, push with a lease. Returns (what was done, as text;
    the pushed head, None if nothing was pushed).

    pr: {"title", "head": branch, "base": branch, "head_repo": owner/name, "base_repo": owner/name}.
    Raises RuntimeError with the reason when it gives up; nothing is pushed then.
    """
    owner, repo = pr["base_repo"].split("/")
    number = key.rsplit("#", 1)[1]
    clone = os.path.join(work_dir, "clones", owner, repo)
    worktree = os.path.join(work_dir, "worktrees", f"{owner}-{repo}-{number}")
    log_path = os.path.join(work_dir, "logs", f"{owner}-{repo}-{number}.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    open(log_path, "w").close()  # Claude's runs for this resolve go here
    head_ref, base_ref = f"refs/resolve/{number}/head", f"refs/resolve/{number}/base"

    with CLONE_LOCKS.setdefault(clone, threading.Lock()):
        if not os.path.isdir(clone):
            os.makedirs(os.path.dirname(clone), exist_ok=True)
            git(["init", "--quiet", "--bare", clone])
        _remove_worktree(clone, worktree)
        git(["fetch", "--quiet", "--no-tags", "--force", repo_url(pr["base_repo"]),
             f"+refs/heads/{pr['base']}:{base_ref}"], cwd=clone, token=token)
        git(["fetch", "--quiet", "--no-tags", "--force", repo_url(pr["head_repo"]),
             f"+refs/heads/{pr['head']}:{head_ref}"], cwd=clone, token=token)
        # the lease: the push fails if the branch moved since this fetch
        lease = git(["rev-parse", head_ref], cwd=clone).stdout.strip()
        onto = git(["rev-parse", base_ref], cwd=clone).stdout.strip()
        git(["worktree", "add", "--quiet", "--detach", worktree, lease], cwd=clone)

    try:
        fork_point = git(["merge-base", onto, lease], cwd=worktree).stdout.strip()
        summaries = []
        step = git(["rebase", "--quiet", onto], cwd=worktree, check=False)
        for _ in range(MAX_STOPS):
            if not step.returncode:
                break
            files = unmerged(worktree) if rebasing(worktree) else []
            if not files:
                raise RuntimeError(f"git rebase stopped: {(step.stderr or step.stdout).strip()[-300:]}")
            summary = run_claude(claude_prompt(key, pr, onto, fork_point, files, *progress(worktree)), worktree,
                                 log_path)
            if summary:
                summaries.append(summary)
            left = with_markers(worktree, files)
            if left:
                raise RuntimeError(f"Claude left conflicts in {', '.join(left)}. {summary}")
            git(["add", "-u"], cwd=worktree)  # what Claude resolved but didn't stage
            step = git(["rebase", "--continue"], cwd=worktree, check=False)
        if step.returncode:
            raise RuntimeError(f"The rebase stopped on conflicts more than {MAX_STOPS} times.")
        if git(["status", "--porcelain", "--untracked-files=no"], cwd=worktree).stdout.strip():
            raise RuntimeError("The rebase left uncommitted changes.")
        if git(["merge-base", "--is-ancestor", onto, "HEAD"], cwd=worktree, check=False).returncode:
            raise RuntimeError(f"The result isn't based on the latest {pr['base']}.")
        if ADDED_MARKER_RE.search(git(["diff", onto, "HEAD"], cwd=worktree).stdout):
            raise RuntimeError("Conflict markers are left in the code.")
        head = git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()
        if head == lease:
            return f"Already up to date with {pr['base']}: nothing to push.", None
        git(["push", "--quiet", f"--force-with-lease=refs/heads/{pr['head']}:{lease}", repo_url(pr["head_repo"]),
             f"HEAD:refs/heads/{pr['head']}"], cwd=worktree, token=token)
        return "\n".join(summaries) or "Rebased without conflicts.", head
    finally:
        with CLONE_LOCKS[clone]:
            _remove_worktree(clone, worktree)


def _remove_worktree(clone, worktree):
    git(["worktree", "remove", "--force", worktree], cwd=clone, check=False)
    shutil.rmtree(worktree, ignore_errors=True)
    git(["worktree", "prune"], cwd=clone, check=False)
