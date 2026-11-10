import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from functools import partial

import objc
import rumps
from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSAttributedString,
    NSBezelStyleRounded,
    NSBezierPath,
    NSButton,
    NSColor,
    NSControlSizeSmall,
    NSFont,
    NSFontAttributeName,
    NSGradient,
    NSImage,
    NSImageView,
    NSLineBreakByTruncatingTail,
    NSMenu,
    NSMenuItem,
    NSMutableAttributedString,
    NSPasteboard,
    NSPasteboardTypeString,
    NSTextAttachment,
    NSTextField,
    NSTrackingActiveAlways,
    NSTrackingArea,
    NSTrackingInVisibleRect,
    NSTrackingMouseEnteredAndExited,
    NSView,
    NSViewMinXMargin,
    NSViewWidthSizable,
)
from Foundation import NSMakePoint, NSMakeRect, NSMakeSize, NSRunLoop, NSRunLoopCommonModes
from PyObjCTools import AppHelper

import banner
import resolve

POLL_SECONDS = 60
BLINK_SECONDS = 0.5
API_URL = "https://api.github.com/graphql"
PR_RE = re.compile(r"(?:https?://github\.com/)?([\w.-]+)/([\w.-]+)(?:/pull/|#)(\d+)(?:[/?#]\S*)?")
CONFIG_PATH = os.path.join(rumps.application_support("menubar-pr-watchlist"), "config.json")

RED = (1.00, 0.23, 0.19)
YELLOW = (1.00, 0.76, 0.03)
BLUE = (0.04, 0.52, 1.00)
GREEN = (0.19, 0.82, 0.35)
PURPLE = (0.69, 0.32, 0.87)
GRAY = (0.56, 0.56, 0.58)

STATES = {
    "conflict": (RED, "Has conflicts"),
    "failing": (RED, "Checks failing"),
    "comments": (YELLOW, "Unresolved comments"),
    "waiting": (BLUE, "Not mergeable yet"),
    "ready": (GREEN, "Ready to merge"),
    "merged": (PURPLE, "Merged"),
    "closed": (GRAY, "Closed"),
    "pending": (GRAY, "Checking…"),
    "error": (GRAY, "Not found or no access"),
}

# reviewThreads(first: 100) undercounts unresolved threads on PRs with more than 100 of them.
PR_FRAGMENT = """
fragment F on PullRequest {
  title url state isDraft mergeable mergeStateStatus reviewDecision viewerDidAuthor
  headRefName headRefOid baseRefName headRepository { nameWithOwner } baseRepository { nameWithOwner }
  reviewThreads(first: 100) { nodes { isResolved } }
  commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
}
"""


# --- LED icons ---------------------------------------------------------------

LED_SIZE = 14.0
LED_CORE = 8.0
LED_DIM = 0.25  # alpha of a blinking LED's off phase, so its spot stays visible
_led_cache = {}


def led_image(rgb, dim=False):
    """A flat, solid dot with a soft glow, like the caps-lock / MagSafe LEDs."""
    if (rgb, dim) in _led_cache:
        return _led_cache[rgb, dim]
    alpha = LED_DIM if dim else 1.0
    base = NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, alpha)

    def draw(_rect):
        c = LED_SIZE / 2
        center = NSMakePoint(c, c)
        halo = NSGradient.alloc().initWithStartingColor_endingColor_(
            base.colorWithAlphaComponent_(0.45 * alpha), base.colorWithAlphaComponent_(0.0)
        )
        halo.drawFromCenter_radius_toCenter_radius_options_(center, LED_CORE / 2 - 1, center, c, 0)

        base.set()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(c - LED_CORE / 2, c - LED_CORE / 2, LED_CORE, LED_CORE)
        ).fill()
        return True

    image = NSImage.imageWithSize_flipped_drawingHandler_(NSMakeSize(LED_SIZE, LED_SIZE), False, draw)
    _led_cache[rgb, dim] = image
    return image


# --- PR row ------------------------------------------------------------------

ROW_HEIGHT = 40
ROW_INSET = 5  # the hover highlight, like the native menu selection
TEXT_X = 42  # where a native item with an image puts its text
ROW_MIN_WIDTH = 320


class PRRowView(NSView):
    """A PR's menu row: LED, title, a second line, and an optional button on the right. Clicking anywhere else calls
    on_open. Menu items with a view get no highlight or click handling from the menu, so this does both."""

    @objc.python_method
    def setup(self, on_open, on_button):
        self.on_open, self.on_button = on_open, on_button
        self.hover = False
        self.setAutoresizingMask_(NSViewWidthSizable)

        self.led = NSImageView.imageViewWithImage_(led_image(GRAY))
        self.led.setFrame_(NSMakeRect(TEXT_X - 20, (ROW_HEIGHT - LED_SIZE) / 2, LED_SIZE, LED_SIZE))
        self.addSubview_(self.led)

        self.title_label = self._label(NSFont.menuFontOfSize_(0))
        self.detail_label = self._label(NSFont.menuFontOfSize_(NSFont.smallSystemFontSize()))

        self.button = NSButton.buttonWithTitle_target_action_("", self, "buttonClicked:")
        self.button.setBezelStyle_(NSBezelStyleRounded)
        self.button.setControlSize_(NSControlSizeSmall)
        self.button.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
        self.button.setRefusesFirstResponder_(True)  # no focus ring when the menu opens
        self.button.setAutoresizingMask_(NSViewMinXMargin)
        self.button.setHidden_(True)
        self.addSubview_(self.button)

        options = NSTrackingMouseEnteredAndExited | NSTrackingActiveAlways | NSTrackingInVisibleRect
        self.addTrackingArea_(NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), options, self, None
        ))

    @objc.python_method
    def _label(self, font):
        label = NSTextField.labelWithString_("")
        label.setFont_(font)
        label.setLineBreakMode_(NSLineBreakByTruncatingTail)
        label.setAutoresizingMask_(NSViewWidthSizable)
        self.addSubview_(label)
        return label

    @objc.python_method
    def fill(self, title, detail, led, button=None, enabled=True):
        """button: the button's title, None for no button."""
        self.title_label.setStringValue_(title)
        self.detail_label.setStringValue_(detail)
        self.led.setImage_(led)
        self.button.setHidden_(button is None)
        if button is not None and self.button.title() != button:
            self.button.setTitle_(button)
            self.button.sizeToFit()
        self.button.setEnabled_(enabled)
        self._layout()

    @objc.python_method
    def _layout(self):
        """As wide as the text and the button need; a wider menu widens it."""
        text = max(self.title_label.intrinsicContentSize().width, self.detail_label.intrinsicContentSize().width)
        button = 0 if self.button.isHidden() else self.button.frame().size.width + 12
        width = max(ROW_MIN_WIDTH, self.frame().size.width if self.superview() else 0, TEXT_X + text + button + 16 + 24)  # the menu gives views less than they ask for
        self.setFrameSize_(NSMakeSize(width, ROW_HEIGHT))  # a menu follows its views' size, also while it's open
        right = width - 14 - button
        self.title_label.setFrame_(NSMakeRect(TEXT_X, 3, right - TEXT_X, 18))
        self.detail_label.setFrame_(NSMakeRect(TEXT_X, 21, right - TEXT_X, 16))
        size = self.button.frame().size
        self.button.setFrameOrigin_(NSMakePoint(width - 14 - size.width, (ROW_HEIGHT - size.height) / 2))
        self._color_text()

    @objc.python_method
    def _color_text(self):
        selected = NSColor.selectedMenuItemTextColor()
        self.title_label.setTextColor_(selected if self.hover else NSColor.labelColor())
        self.detail_label.setTextColor_(selected if self.hover else NSColor.secondaryLabelColor())

    @objc.python_method
    def _set_hover(self, hover):
        if hover != self.hover:
            self.hover = hover
            self._color_text()
            self.setNeedsDisplay_(True)

    def isFlipped(self):
        return True

    def viewDidMoveToWindow(self):
        self._set_hover(False)  # the menu closed while hovered: no mouseExited

    def drawRect_(self, rect):
        if self.hover:
            NSColor.selectedContentBackgroundColor().set()
            bounds = self.bounds()
            NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(ROW_INSET, 0, bounds.size.width - 2 * ROW_INSET, bounds.size.height), 5, 5
            ).fill()

    def hitTest_(self, point):
        # the labels would swallow clicks; the button keeps its own
        hit = objc.super(PRRowView, self).hitTest_(point)
        return hit if hit is None or isinstance(hit, NSButton) else self

    def mouseEntered_(self, event):
        self._set_hover(True)

    def mouseExited_(self, event):
        self._set_hover(False)

    def mouseDown_(self, event):
        pass  # claim the click, so mouseUp_ comes here

    def mouseUp_(self, event):
        item = self.enclosingMenuItem()
        menu = item and item.menu()
        if menu is not None:
            menu.cancelTracking()
        self._set_hover(False)
        AppHelper.callAfter(self.on_open)

    def buttonClicked_(self, sender):
        # with the menu still open, and deferred: never rebuild the menu inside the button's own action
        AppHelper.callAfter(self.on_button)


def resolve_refs(pr):
    """What Resolve needs to rebase the PR, or None if it can't: only a conflicting open PR of mine (the gh login's),
    whose branch still exists."""
    if not (pr["state"] == "OPEN" and pr["mergeable"] == "CONFLICTING" and pr.get("viewerDidAuthor")
            and pr.get("headRepository")):
        return None
    return {"title": pr["title"], "head": pr["headRefName"], "base": pr["baseRefName"],
            "head_repo": pr["headRepository"]["nameWithOwner"], "base_repo": pr["baseRepository"]["nameWithOwner"]}


# --- GitHub ------------------------------------------------------------------

def find_gh():
    return shutil.which("gh") or next(
        (p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if os.path.exists(p)), None
    )


def gh_token():
    gh = find_gh()
    if not gh:
        raise RuntimeError("gh CLI not found")
    out = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=15)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError("gh auth token failed; run `gh auth login`")
    return out.stdout.strip()


def fetch_prs(prs, token):
    """Fetch all PRs in one GraphQL request; returns a list aligned with `prs` (None = not found)."""
    parts = [
        f'p{i}: repository(owner: {json.dumps(p["owner"])}, name: {json.dumps(p["repo"])}) '
        f'{{ pullRequest(number: {p["number"]}) {{ ...F }} }}'
        for i, p in enumerate(prs)
    ]
    query = "query { " + " ".join(parts) + " }" + PR_FRAGMENT
    req = urllib.request.Request(
        API_URL,
        data=json.dumps({"query": query}).encode(),
        headers={"Authorization": f"bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = json.load(resp)
    data = body.get("data")
    if data is None:
        raise RuntimeError("; ".join(e.get("message", "?") for e in body.get("errors", [])) or "empty response")
    return [(data.get(f"p{i}") or {}).get("pullRequest") for i in range(len(prs))]


def http_error_text(e):
    try:
        message = json.load(e)["message"]
    except (ValueError, KeyError, TypeError, OSError):
        message = e.reason
    return f"HTTP {e.code} {message}"


def unresolved_count(pr):
    return sum(1 for t in pr["reviewThreads"]["nodes"] if not t["isResolved"])


def checks_rollup(pr):
    commits = pr["commits"]["nodes"]
    rollup = commits and commits[0]["commit"]["statusCheckRollup"]
    return rollup["state"] if rollup else None


def checks_running(pr):
    """CI is still running on an open PR's last commit, whatever else it is waiting for."""
    return pr["state"] == "OPEN" and checks_rollup(pr) in ("PENDING", "EXPECTED")


def classify(pr):
    """Map a GraphQL PR to a state key; None means GitHub is still computing mergeability."""
    if pr["state"] == "MERGED":
        return "merged"
    if pr["state"] == "CLOSED":
        return "closed"
    if pr["mergeable"] == "CONFLICTING":
        return "conflict"
    rollup = checks_rollup(pr)
    if rollup in ("FAILURE", "ERROR"):
        return "failing"
    if unresolved_count(pr) or pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "comments"
    if pr["mergeable"] == "UNKNOWN" or pr["mergeStateStatus"] == "UNKNOWN":
        return None
    if rollup in ("PENDING", "EXPECTED"):
        return "waiting"  # UNSTABLE also covers running non-required checks
    if not pr["isDraft"] and pr["mergeStateStatus"] in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        return "ready"
    return "waiting"


def pr_key(p):
    return f'{p["owner"]}/{p["repo"]}#{p["number"]}'


def parse_pr(text):
    """A PR URL or owner/repo#123, optionally followed by a label; None if there's no PR in it."""
    match = PR_RE.search(text)
    if not match:
        return None
    number = int(match.group(3))
    label = text[match.end():].strip() or f"#{number}"
    return {"owner": match.group(1), "repo": match.group(2), "number": number, "label": label}


def work_dir():
    """Where Resolve keeps its clones, worktrees and Claude's logs."""
    return os.path.join(os.path.dirname(CONFIG_PATH), "resolve")


def notify(title, message, url):
    """A banner of the app's own that opens url when clicked: clicking an osascript notification only opens Script
    Editor."""
    banner.show(title, message, partial(webbrowser.open, url))


# --- Config ------------------------------------------------------------------

def load_config():
    """Raises ValueError if the file isn't a valid watchlist."""
    try:
        with open(CONFIG_PATH) as f:
            config = json.load(f)
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict) or not isinstance(config.setdefault("prs", []), list):
        raise ValueError('expected an object with a "prs" list')
    for p in config["prs"]:
        if not (isinstance(p, dict) and isinstance(p.get("owner"), str) and isinstance(p.get("repo"), str)
                and isinstance(p.get("number"), int)):
            raise ValueError(f"invalid PR entry: {json.dumps(p)}")
        if not isinstance(p.get("label"), str) or not p["label"].strip():
            p["label"] = f'#{p["number"]}'
    config.setdefault("show_labels", True)
    return config


def save_config(config):
    # write-then-rename, so the app never reads a half-written file
    tmp = f"{CONFIG_PATH}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(config, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


def config_mtime():
    try:
        return os.stat(CONFIG_PATH).st_mtime_ns
    except FileNotFoundError:
        return None


def install_edit_menu():
    """Give the app a main menu with an Edit menu. A menu bar app shows none, but without one ⌘C, ⌘V, ⌘X, ⌘A and ⌘Z
    do nothing in its text fields: AppKit finds those shortcuts through the main menu."""
    edit = NSMenu.alloc().initWithTitle_("Edit")
    for title, action, key in (("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), (None, None, None), ("Cut", "cut:", "x"),
                               ("Copy", "copy:", "c"), ("Paste", "paste:", "v"), ("Select All", "selectAll:", "a")):
        if title is None:
            edit.addItem_(NSMenuItem.separatorItem())
        else:  # no target: the action goes to the focused field
            edit.addItemWithTitle_action_keyEquivalent_(title, action, key)
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Edit", None, "")
    item.setSubmenu_(edit)
    main = NSMenu.alloc().initWithTitle_("")
    main.addItem_(item)
    NSApplication.sharedApplication().setMainMenu_(main)


# --- App ---------------------------------------------------------------------

class PRWatchlistApp(rumps.App):
    def __init__(self):
        super().__init__("PR Watchlist", title="PRs", quit_button=None)
        # Menu bar only: no Dock icon.
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        try:
            self.config = load_config()
        except ValueError:
            self.config = {"prs": [], "show_labels": True}
        self.config_mtime = config_mtime()
        self.info = {}  # key -> {"state", "title", "url", "unresolved", "running", "head_sha", "resolve"}
        self.resolving = set()  # keys of the PRs Resolve is working on
        self.pushed = {}  # key -> the head Resolve pushed, while GitHub still computes its mergeability
        self.token = None
        self.busy = False
        self.error = None
        self.updated_at = None
        self.next_poll_at = 0
        self.menu_structure = None
        self.pr_items = {}  # key -> MenuItem
        self.labels_item = self.status_item = None
        self.timer = rumps.Timer(self.tick, 1)
        self.blink_timer = rumps.Timer(self.blink, BLINK_SECONDS)
        self.blink_on = True
        rumps.events.before_start.register(self._on_start)

    @property
    def prs(self):
        return self.config["prs"]

    def _on_start(self):
        install_edit_menu()
        self._render()
        # keep ticking while the menu is open, so the countdown stays live and LEDs keep blinking
        for timer in (self.timer, self.blink_timer):
            timer.start()
            NSRunLoop.currentRunLoop().addTimer_forMode_(timer._nstimer, NSRunLoopCommonModes)

    # config

    def _save_config(self):
        save_config(self.config)
        self.config_mtime = config_mtime()

    def _check_config(self):
        """Pick up edits made outside the app, e.g. by `pr_watchlist.py add`."""
        mtime = config_mtime()
        if mtime == self.config_mtime:
            return
        self.config_mtime = mtime
        try:
            config = load_config()
        except ValueError:
            return  # broken hand edit: keep what we have
        before = {pr_key(p) for p in self.prs}
        self.config = config
        keys = {pr_key(p) for p in self.prs}
        self.info = {k: v for k, v in self.info.items() if k in keys}
        if keys - before:
            self.next_poll_at = 0  # fetch new PRs on the next tick
        self._render()

    # polling

    def tick(self, _):
        self._check_config()
        if time.time() >= self.next_poll_at:
            self.poll()
        self._render_status()

    def blink(self, _):
        """Blink the LEDs of PRs whose checks are running."""
        if not any(self._running(p) for p in self.prs):
            if self.blink_on:
                return
            self.blink_on = True
        else:
            self.blink_on = not self.blink_on
        self._render_title()
        for p in self.prs:
            item = self.pr_items.get(pr_key(p))
            if item is not None:
                item._menuitem.view().led.setImage_(self._led(p))

    def poll(self, _=None):
        if self.busy or not self.prs:
            return
        self.busy = True
        self.next_poll_at = time.time() + POLL_SECONDS
        snapshot = list(self.prs)
        threading.Thread(target=self._poll_worker, args=(snapshot,), daemon=True).start()

    def _poll_worker(self, snapshot):
        try:
            if not self.token:
                self.token = gh_token()
            results = fetch_prs(snapshot, self.token)
            AppHelper.callAfter(self._apply, snapshot, results, None)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self.token = None  # refetch from gh next time
            AppHelper.callAfter(self._apply, snapshot, None, http_error_text(e))
        except Exception as e:
            AppHelper.callAfter(self._apply, snapshot, None, str(e))

    def _apply(self, snapshot, results, error):
        self.busy = False
        self.error = error
        if results is not None:
            self.updated_at = time.strftime("%H:%M")
            current = {pr_key(p) for p in self.prs}
            for p, pr in zip(snapshot, results):
                key = pr_key(p)
                if key in current:
                    self._update_pr(p, pr)
        self._render()

    def _update_pr(self, p, pr):
        key = pr_key(p)
        old = self.info.get(key)
        if pr is None:
            self.info[key] = {"state": "error", "title": "", "url": self._url(p), "unresolved": 0, "running": False}
            return
        verdict = classify(pr)
        state = verdict or (old["state"] if old else "pending")
        if verdict is not None or pr.get("headRefOid") != self.pushed.get(key):
            self.pushed.pop(key, None)  # GitHub has checked what Resolve pushed, or someone pushed since
        unresolved = unresolved_count(pr)
        self.info[key] = {"state": state, "title": pr["title"], "url": pr["url"], "unresolved": unresolved,
                          "running": checks_running(pr), "head_sha": pr.get("headRefOid"), "resolve": resolve_refs(pr)}
        if not old or old["state"] in ("pending", "error"):
            return
        if state != old["state"]:
            notify(f'{p["label"]}: {STATES[state][1]}', pr["title"], pr["url"])
        elif state == "comments" and unresolved > old["unresolved"]:
            notify(f'{p["label"]}: new review comment', pr["title"], pr["url"])

    @staticmethod
    def _url(p):
        return f'https://github.com/{p["owner"]}/{p["repo"]}/pull/{p["number"]}'

    # rendering

    def _state(self, p):
        return self.info.get(pr_key(p), {}).get("state", "pending")

    def _running(self, p):
        return self.info.get(pr_key(p), {}).get("running", False)

    def _led(self, p):
        return led_image(STATES[self._state(p)][0], dim=self._running(p) and not self.blink_on)

    def _render(self):
        self._render_title()
        self._render_menu()

    def _render_title(self):
        font = NSFont.menuBarFontOfSize_(0)
        attrs = {NSFontAttributeName: font}
        title = NSMutableAttributedString.alloc().init()

        def text(s):
            title.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(s, attrs))

        if not self.prs:
            text("PRs")
        for i, p in enumerate(self.prs):
            if i:
                text("  " if self.config["show_labels"] else " ")
            attachment = NSTextAttachment.alloc().init()
            attachment.setImage_(self._led(p))
            attachment.setBounds_(NSMakeRect(0, (font.capHeight() - LED_SIZE) / 2, LED_SIZE, LED_SIZE))
            title.appendAttributedString_(NSAttributedString.attributedStringWithAttachment_(attachment))
            if self.config["show_labels"]:
                text(" " + p["label"])
        if self.error:
            text(" ⚠︎")
        self._nsapp.nsstatusitem.button().setAttributedTitle_(title)

    def _render_menu(self):
        structure = (
            [(pr_key(p), p["label"]) for p in self.prs],
            any(self._state(p) in ("merged", "closed") for p in self.prs),
        )
        if structure != self.menu_structure:
            self.menu_structure = structure
            self._build_menu()
        for p in self.prs:
            self._fill_pr_item(self.pr_items[pr_key(p)], p)
        self.labels_item.state = self.config["show_labels"]
        self._render_status()

    def _build_menu(self):
        # rumps registers every MenuItem in a class-level dict and clear() doesn't drop them
        self._forget_items(self.menu)
        self.menu.clear()
        self.pr_items = {}
        for p in self.prs:
            key = pr_key(p)
            row = PRRowView.alloc().initWithFrame_(NSMakeRect(0, 0, ROW_MIN_WIDTH, ROW_HEIGHT))
            row.setup(partial(self._open_pr, key), partial(self.resolve_pr, key))
            self.pr_items[key] = item = rumps.MenuItem(key)  # placeholder title: rumps keys items by title
            item._menuitem.setView_(row)
        items = list(self.pr_items.values())
        if items:
            items.append(None)

        items.append(rumps.MenuItem("Add PR…", callback=self.add_pr))
        if self.prs:
            rename = rumps.MenuItem("Rename")
            remove = rumps.MenuItem("Remove")
            for p in self.prs:
                rename.add(rumps.MenuItem(f'{p["label"]}  ({pr_key(p)})', callback=partial(self.rename_pr, pr_key(p))))
                remove.add(rumps.MenuItem(f'{p["label"]}  ({pr_key(p)})', callback=partial(self.remove_pr, pr_key(p))))
            items += [rename, remove]
            if self.menu_structure[1]:
                items.append(rumps.MenuItem("Remove merged/closed", callback=self.remove_finished))
            items.append(rumps.MenuItem("Refresh now", callback=self.poll))
        self.labels_item = rumps.MenuItem("Show labels", callback=self.toggle_labels)
        items += [self.labels_item, None]

        self.status_item = rumps.MenuItem("")
        items.append(self.status_item)
        items.append(rumps.MenuItem("Quit", callback=rumps.quit_application))
        self.menu.update(items)

    @classmethod
    def _forget_items(cls, menu):
        for item in menu.values():
            if isinstance(item, rumps.MenuItem):
                rumps.rumps.NSApp._ns_to_py_and_callback.pop(item._menuitem, None)
                cls._forget_items(item)

    def _fill_pr_item(self, item, p):
        key = pr_key(p)
        info = self.info.get(key, {})
        state = self._state(p)
        detail = STATES[state][1]
        if state == "comments" and info.get("unresolved"):
            detail += f' ({info["unresolved"]})'
        name = info.get("title") or key
        if len(name) > 60:
            name = name[:59] + "…"
        if info.get("running"):
            detail += " · CI running"
        button, enabled = None, True
        if key in self.resolving:
            detail += " · rebasing, Claude resolves the conflicts"
            button, enabled = "Resolving…", False
        elif key in self.pushed:
            detail = "Rebased and pushed · GitHub is checking it"
        elif info.get("resolve"):
            button = "Resolve"
        item._menuitem.view().fill(f'{p["label"]} — {name}', f"{key} · {detail}", self._led(p), button, enabled)

    def _render_status(self):
        if self.status_item is None:
            return
        if not self.prs:
            text = "No PRs watched"
        elif self.busy or not (self.updated_at or self.error):
            text = "Updating…"
        else:
            left = max(0, round(self.next_poll_at - time.time()))
            if self.error:
                text = f"Error: {self.error[:80]} · retry in {left}s"
            else:
                text = f"Updated {self.updated_at} · next in {left}s"
        self.status_item.title = text

    # actions

    def _open_pr(self, key):
        p = next((x for x in self.prs if pr_key(x) == key), None)
        if p:
            webbrowser.open(self.info.get(key, {}).get("url") or self._url(p))

    def resolve_pr(self, key):
        """Rebase my conflicting PR onto its base branch, let Claude resolve the conflicts, push with a lease."""
        refs = self.info.get(key, {}).get("resolve")
        if key in self.resolving or key in self.pushed or not refs:
            return
        self.resolving.add(key)
        self._render()
        threading.Thread(target=self._resolve_worker, args=(key, refs), daemon=True).start()

    def _resolve_worker(self, key, refs):
        try:
            if not self.token:
                self.token = gh_token()
            summary, head = resolve.resolve(key, refs, self.token, work_dir())
            AppHelper.callAfter(self._resolved, key, summary, head, None)
        except Exception as e:
            AppHelper.callAfter(self._resolved, key, None, None, str(e) or type(e).__name__)

    def _resolved(self, key, summary, head, error):
        self.resolving.discard(key)
        p = next((x for x in self.prs if pr_key(x) == key), None)
        if p is None:
            return
        url = self.info.get(key, {}).get("url") or self._url(p)
        if error:
            notify(f'{p["label"]}: couldn\'t resolve the conflicts', error, url)
        else:
            if head:
                self.pushed[key] = head
            notify(f'{p["label"]}: rebased and pushed', summary, url)
        self.next_poll_at = 0
        self._render()

    def add_pr(self, _):
        clip = NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or ""
        response = rumps.Window(
            message="Paste a PR URL (or owner/repo#123), optionally followed by a short label.",
            title="Watch pull request",
            default_text=clip.strip() if PR_RE.search(clip) else "",
            ok="Add",
            cancel="Cancel",
            dimensions=(360, 24),
        ).run()
        if not response.clicked:
            return
        p = parse_pr(response.text.strip())
        if not p:
            rumps.alert("Not a PR", "Expected e.g. https://github.com/owner/repo/pull/123")
            return
        self._check_config()
        if pr_key(p) in {pr_key(x) for x in self.prs}:
            return
        self.prs.append(p)
        self._save_config()
        self._render()
        self.next_poll_at = 0  # a poll may be running with the old list

    def rename_pr(self, key, _):
        p = next(x for x in self.prs if pr_key(x) == key)
        response = rumps.Window(
            message=f"Label for {key}", title="Rename", default_text=p["label"],
            ok="Save", cancel="Cancel", dimensions=(200, 24),
        ).run()
        # the config may have changed while the dialog was open
        self._check_config()
        p = next((x for x in self.prs if pr_key(x) == key), None)
        if p and response.clicked and response.text.strip():
            p["label"] = response.text.strip()
            self._save_config()
            self._render()

    def remove_pr(self, key, _):
        self._check_config()
        self.config["prs"] = [x for x in self.prs if pr_key(x) != key]
        self.info.pop(key, None)
        self._save_config()
        self._render()

    def remove_finished(self, _):
        self._check_config()
        finished = {pr_key(x) for x in self.prs if self._state(x) in ("merged", "closed")}
        self.config["prs"] = [x for x in self.prs if pr_key(x) not in finished]
        self.info = {k: v for k, v in self.info.items() if k not in finished}
        self._save_config()
        self._render()

    def toggle_labels(self, _):
        self._check_config()
        self.config["show_labels"] = not self.config["show_labels"]
        self._save_config()
        self._render()


# --- CLI ---------------------------------------------------------------------

def cli(argv):
    parser = argparse.ArgumentParser(
        prog="pr_watchlist",
        description="Watches GitHub PRs from the macOS menu bar. Run without a command to start the app; "
        "the commands edit its watchlist, and a running app picks up changes within a second.",
        epilog=f"Watchlist: {CONFIG_PATH}",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser(
        "add", help="watch a PR",
        description="Watch a PR. The label is shown next to its LED; without one, #<number> is used.\n"
        "Adding a PR that is already watched does nothing.",
        epilog="examples:\n  pr_watchlist add https://github.com/owner/repo/pull/123 auth\n  pr_watchlist add owner/repo#123",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add.add_argument("pr", metavar="PR", help="PR URL or owner/repo#123")
    add.add_argument("label", nargs="*", metavar="LABEL", help="short label, may contain spaces (default: #<number>)")
    remove = commands.add_parser(
        "remove", help="stop watching PRs",
        description="Stop watching one or more PRs.\nExits with status 1 if any of them isn't watched.",
        epilog='examples:\n  pr_watchlist remove owner/repo#123\n  pr_watchlist remove auth "other label"',
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    remove.add_argument("pr", nargs="+", metavar="PR",
                        help="PR URL, owner/repo#123, or label (quote labels with spaces)")
    commands.add_parser("list", help="show watched PRs",
                        description="Print one line per watched PR: owner/repo#123 and its label.")
    commands.add_parser("help", help="show this help and every command's parameters")
    args = parser.parse_args(argv)

    if args.command == "help":
        print(parser.format_help())
        for name, sub in commands.choices.items():
            if name != "help":
                print(f"--- {name} ---\n{sub.format_help()}")
        return

    try:
        config = load_config()
    except ValueError as e:
        sys.exit(f"{CONFIG_PATH}: {e}")
    prs = config["prs"]

    if args.command == "list":
        for p in prs:
            print(f'{pr_key(p)}  {p["label"]}')
        return

    if args.command == "add":
        p = parse_pr(" ".join([args.pr, *args.label]))
        if not p:
            sys.exit("Not a PR. Expected e.g. https://github.com/owner/repo/pull/123")
        if pr_key(p) in {pr_key(x) for x in prs}:
            print(f"Already watching {pr_key(p)}")
            return
        prs.append(p)
        save_config(config)
        print(f'Watching {pr_key(p)} as {p["label"]}')
        return

    missing = []
    for ref in args.pr:
        p = parse_pr(ref)
        matches = [x for x in prs if (p and pr_key(x) == pr_key(p)) or x["label"] == ref]
        if len(matches) > 1:
            sys.exit(f"{ref} matches several PRs: " + ", ".join(pr_key(x) for x in matches))
        if not matches:
            missing.append(ref)
            continue
        prs.remove(matches[0])
        print(f'Removed {pr_key(matches[0])} ({matches[0]["label"]})')
    if len(missing) < len(args.pr):
        save_config(config)
    if missing:
        sys.exit("Not watched: " + ", ".join(missing))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        cli(sys.argv[1:])
    else:
        PRWatchlistApp().run()
