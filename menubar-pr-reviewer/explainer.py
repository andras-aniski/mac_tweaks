"""Explanations of review comments, in plain words, by Copilot CLI on the same license and AI credits as the reviews,
with a model, effort and context of their own.

Each one runs Copilot in the review's folder, locked down as reviews are (see copilot_review.launch), where it can
read the PR's context, the reviewer's transcript and a checkout of the PR's head. It gets no subagents and writes
nothing: its answer is its last message, in explain/<comment id>/copilot.log. Nothing here touches AppKit; the app
calls these from worker threads.
"""
import hashlib
import json
import os
import re
import subprocess
import threading

import copilot_review

PROMPT_PATH = os.path.join(copilot_review.COPILOT_DIR, "explain-prompt.md")
RECHECK_PART_RE = re.compile(r"\{\{#recheck\}\}\n(.*?)\{\{/recheck\}\}\n", re.DOTALL)  # of the prompt

_lock = threading.Lock()
_checkout_users = {}  # workdir -> explanations using its checkout
_checkout_locks = {}  # workdir -> the lock of its checkout, see _checkout_lock()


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


def explain_dir(workdir, cid):
    """Where an explanation's run keeps its log, usage and transcript."""
    return os.path.join(workdir, "explain", str(cid))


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


# --- Running Copilot ---------------------------------------------------------------

def start(key, workdir, cid, session_id, comment, model=None, effort=None, context=None, sources=None,
          rechecked=None):
    """Start Copilot in the background; returns the Popen. Its answer goes to explain_dir()'s copilot.log.
    model, effort, context: None for Copilot's own setting. rechecked: see explain_prompt."""
    files = explain_dir(workdir, cid)
    if os.path.islink(os.path.dirname(files)):  # left by a run in the folder: removed, not deleted through
        os.remove(os.path.dirname(files))
    copilot_review.remove(files)  # an earlier explanation's: this one replaces it
    return copilot_review.launch(explain_prompt(key, comment, sources, rechecked), workdir, files, session_id,
                                 f"Explain {key}", None, model, effort, context, agents=False)


def read(workdir, cid):
    """The finished explanation: {"text", "verdict", "concern", "correction": see split_correction, "model": the
    model id that wrote it, or ""}; raises RuntimeError with why there's none."""
    files = explain_dir(workdir, cid)
    if not os.path.isdir(files):
        raise RuntimeError("The explanation is gone.")
    found = copilot_review.final_message(files)
    if not found:
        error, _ = copilot_review.why_no_result(files)
        raise RuntimeError(f"Copilot stopped without an answer{': ' + error if error else '.'}")
    text, model = found
    text, verdict = split_verdict(text)
    correction, text = split_correction(text)  # first: what it quotes isn't the explanation's concern
    concern, text = split_concern(text)
    return {"text": text, "verdict": verdict, "concern": concern, "correction": correction, "model": model or ""}


CORRECTION_RE = re.compile(r"\s*<corrected-comment>\s*(.*?)\s*</corrected-comment>\s*", re.DOTALL)
CORRECTION_PARTS_RE = re.compile(r"[*_]*level[*_]*\s*:\s*[*_]*\s*([^\n]+)\n\s*[*_]*title[*_]*\s*:\s*[*_]*\s*([^\n]+)\n+(.+)",
                                 re.IGNORECASE | re.DOTALL)


def split_correction(text):
    """(the comment as the explainer would post it instead, {"severity", "title", "body"}, or None; the explanation
    without it). One it wrote in another form stays in the text, to read."""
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
