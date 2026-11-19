import argparse
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from functools import partial

import objc
import rumps

import banner
import explainer
import copilot_review
import flow
import history
import past_reviews
import settings_view
import stats_view
from AppKit import (
    NSApp,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackgroundColorAttributeName,
    NSAttributedString,
    NSBackingStoreBuffered,
    NSBezelStyleRounded,
    NSBezelBorder,
    NSBezierPath,
    NSBeep,
    NSButton,
    NSColor,
    NSComboButton,
    NSComboButtonStyleSplit,
    NSControlSizeSmall,
    NSFont,
    NSFontAttributeName,
    NSFontManager,
    NSEventModifierFlagCommand,
    NSEventModifierFlagControl,
    NSEventModifierFlagOption,
    NSEventModifierFlagShift,
    NSEventTypeKeyDown,
    NSFontWeightSemibold,
    NSForegroundColorAttributeName,
    NSGradient,
    NSImage,
    NSImageSymbolConfiguration,
    NSImageView,
    NSItalicFontMask,
    NSLineBreakByTruncatingTail,
    NSLinkAttributeName,
    NSMenu,
    NSMaxXEdge,
    NSMaxYEdge,
    NSMenuItem,
    NSMinXEdge,
    NSMinYEdge,
    NSMutableAttributedString,
    NSMutableParagraphStyle,
    NSParagraphStyleAttributeName,
    NSPopUpButton,
    NSPasteboard,
    NSPasteboardTypeString,
    NSScrollView,
    NSTextAlignmentCenter,
    NSTextAlignmentRight,
    NSTextAttachment,
    NSTextBlock,
    NSTextBlockAbsoluteValueType,
    NSTextBlockBorder,
    NSTextBlockMargin,
    NSTextBlockPadding,
    NSTextBlockPercentageValueType,
    NSTextBlockWidth,
    NSTextTab,
    NSTextField,
    NSText,
    NSTextView,
    NSTrackingActiveAlways,
    NSTrackingArea,
    NSTrackingInVisibleRect,
    NSTrackingMouseEnteredAndExited,
    NSView,
    NSViewHeightSizable,
    NSViewMaxXMargin,
    NSViewMaxYMargin,
    NSViewMinXMargin,
    NSViewMinYMargin,
    NSViewWidthSizable,
    NSWindow,
    NSWindowBelow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
)
from Foundation import NSURL, NSMakePoint, NSMakeRect, NSMakeSize, NSObject, NSRunLoop, NSRunLoopCommonModes
from PyObjCTools import AppHelper

DEFAULT_POLL_MINUTES = 15
AUTOMATION_DEFAULTS = {"wait_minutes": 30, "review": False, "explain": False, "recheck": False, "push": False,
                       "approve": False}
# what reviews and explanations run with; their models are "copilot_model" and "explain_model", missing for Copilot's
# default
REVIEW_DEFAULTS = {"copilot_effort": "medium", "copilot_context": "long_context",
                   "explain_effort": "medium", "explain_context": "default"}
REVIEW_CHOICES = {"copilot_effort": copilot_review.EFFORTS, "copilot_context": copilot_review.CONTEXTS,
                  "explain_effort": copilot_review.EFFORTS, "explain_context": copilot_review.CONTEXTS}
RETRY_SECONDS = 120
SUBMITTED_SECONDS = 10 * 60  # how long a review I submitted overrides GitHub's data that doesn't have it yet
CLOCK_SKEW = 60  # between this Mac and GitHub
STARTUP_GRACE = 5 * 60  # nothing automatic this soon after the app starts: time to see what's due
MAX_LISTED = 10  # per group; the rest go in a submenu
API_URL = "https://api.github.com/graphql"
REPO_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?(?:[/?#]\S*)?$")
PR_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+)/([\w.-]+?)(?:/pulls?/|#)(\d+)(?:[/?#]\S*)?$")
CONFIG_PATH = os.path.join(rumps.application_support("menubar-pr-reviewer"), "config.json")

ORANGE = (1.00, 0.58, 0.00)
GREEN = (0.20, 0.78, 0.35)
RED = (1.00, 0.27, 0.23)
GRAY = (0.56, 0.56, 0.58)
BLUE = (0.25, 0.55, 1.00)
AMBER = (0.98, 0.70, 0.10)
COPILOT_PURPLE = (0.60, 0.45, 0.90)  # Copilot's word in the explanation pane

AGENT_COLORS = {  # the checks' colours by default, in the review window; each can be changed in Settings
    "prr-acceptance": "#30B0C7",  # teal
    "prr-docs": "#AF52DE",  # purple
    "prr-code": "#5E5CE6",  # indigo
    "prr-tests": "#34C759",  # green
    "prr-simplicity": "#A2845E",  # brown
    "prr-conventions": "#D4A72C",  # ochre
    "prr-followup": "#FF2D55",  # pink
}
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def hex_rgb(value):
    """"#5E5CE6" -> (0.37, 0.36, 0.9)"""
    return tuple(int(value[i:i + 2], 16) / 255 for i in (1, 3, 5))


def rgb_hex(rgb):
    return "#" + "".join(f"{round(max(0.0, min(1.0, c)) * 255):02X}" for c in rgb)


def agent_colors(config):
    """{source name ("code"): rgb} of each check, with the colours picked in Settings."""
    picked = config.get("copilot_agent_colors") or {}
    return {name.removeprefix("prr-"): hex_rgb(picked.get(name, default)) for name, default in AGENT_COLORS.items()}


SEVERITY_COLORS = {  # the comment levels of copilot_review.SEVERITIES
    "MUST-FIX": RED,
    "SHOULD-FIX": ORANGE,
    "QUESTION": BLUE,
    "CONSIDER": GRAY,
    "NITPICK": GRAY,
}

REVIEW_STATES = {  # my latest review -> (label, LED)
    "APPROVED": ("Approved", GREEN),
    "CHANGES_REQUESTED": ("Changes requested", RED),
    "COMMENTED": ("Commented", GRAY),
    "DISMISSED": ("Reviewed", GRAY),  # always back in To review, which says it was dismissed
}

# Pending (unsubmitted) reviews don't count, nor a comment review that only replies in threads. A comment review
# doesn't change an earlier approval or change request, as on GitHub, so the last of those is fetched on its own
# (decided); one made after my review was dismissed does replace it, so the dismissals are fetched, with when.
# Pushes = the last commit and the last force push.
# My threads = review threads that I started (up to 100 per PR, pageInfo says if there are more), and when they last
# had a reply.
PR_FIELDS = """
fragment PR on PullRequest {
  number title url isDraft createdAt
  author { login }
  reviews(author: $me, last: 20, states: [APPROVED, CHANGES_REQUESTED, COMMENTED, DISMISSED]) {
    nodes { state submittedAt body comments(first: 10) { totalCount nodes { replyTo { id } } } }
  }
  decided: reviews(author: $me, last: 1, states: [APPROVED, CHANGES_REQUESTED, DISMISSED]) {
    nodes { state submittedAt }
  }
  dismissals: timelineItems(last: 100, itemTypes: [REVIEW_DISMISSED_EVENT]) {
    nodes { ... on ReviewDismissedEvent { createdAt review { author { login } } } }
  }
  reviewRequests(first: 50) { nodes { requestedReviewer { ... on User { login } } } }
  reviewThreads(first: 100) {
    pageInfo { hasNextPage }
    nodes {
      isResolved
      started: comments(first: 1) { nodes { author { login } } }
      latest: comments(last: 1) { nodes { createdAt } }
    }
  }
  commits(last: 1) { nodes { commit { committedDate } } }
  pushes: timelineItems(last: 1, itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT]) {
    nodes { ... on HeadRefForcePushedEvent { createdAt } }
  }
  ready: timelineItems(last: 1, itemTypes: [READY_FOR_REVIEW_EVENT]) {
    nodes { ... on ReadyForReviewEvent { createdAt } }
  }
}
"""
QUERY = PR_FIELDS + """
query($owner: String!, $name: String!, $after: String, $me: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 50, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes { ...PR }
    }
  }
}
"""
# one PR, for the ones reviewed from "Review a PR…": drafts too, and any repo
PR_QUERY = PR_FIELDS + """
query($owner: String!, $name: String!, $number: Int!, $me: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) { state ...PR }
  }
}
"""


# --- Icons -------------------------------------------------------------------

LED_SIZE = 14.0
LED_CORE = 8.0
_led_cache = {}


def led_image(rgb):
    """A flat, solid dot with a soft glow, like the caps-lock / MagSafe LEDs."""
    if rgb in _led_cache:
        return _led_cache[rgb]
    base = NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, 1.0)

    def draw(_rect):
        c = LED_SIZE / 2
        center = NSMakePoint(c, c)
        halo = NSGradient.alloc().initWithStartingColor_endingColor_(
            base.colorWithAlphaComponent_(0.45), base.colorWithAlphaComponent_(0.0)
        )
        halo.drawFromCenter_radius_toCenter_radius_options_(center, LED_CORE / 2 - 1, center, c, 0)

        base.set()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(c - LED_CORE / 2, c - LED_CORE / 2, LED_CORE, LED_CORE)
        ).fill()
        return True

    image = NSImage.imageWithSize_flipped_drawingHandler_(NSMakeSize(LED_SIZE, LED_SIZE), False, draw)
    _led_cache[rgb] = image
    return image


def glasses_image(font, rgb=None):
    """The menu bar icon: orange when there is something to review, otherwise a template that follows the menu bar."""
    config = NSImageSymbolConfiguration.configurationWithPointSize_weight_(font.pointSize(), 0.0)
    if rgb:
        config = config.configurationByApplyingConfiguration_(
            NSImageSymbolConfiguration.configurationWithPaletteColors_(
                [NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, 1.0)]
            )
        )
    image = NSImage.imageWithSystemSymbolName_accessibilityDescription_("eyeglasses", "PRs to review")
    image = image.imageWithSymbolConfiguration_(config)
    image.setTemplate_(rgb is None)
    return image


def color(rgb):
    return NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, 1.0)


def subtitled(title, segments):
    """A menu item title with a colored second line, [(text, rgb or None for the secondary color)]:
    setSubtitle_ only takes plain text."""
    out = NSMutableAttributedString.alloc().init()
    for text, font, c in [(title + "\n", NSFont.menuFontOfSize_(0), NSColor.labelColor())] + [
        (text, NSFont.menuFontOfSize_(11), color(rgb) if rgb else NSColor.secondaryLabelColor())
        for text, rgb in segments
    ]:
        out.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(
            text, {NSFontAttributeName: font, NSForegroundColorAttributeName: c}
        ))
    return out


# --- PR row ------------------------------------------------------------------

ROW_WIDTH = 600
ROW_HEIGHT = 40  # one line each; longer text wraps and makes the row taller
TITLE_LINE = 18
DETAIL_LINE = 15
ROW_INSET = 5  # the hover highlight, like the native menu selection
TEXT_X = 34


def unbroken(text):
    """Text of items joined by " · " that only wraps between the items."""
    return " · ".join(item.replace(" ", "\u00a0") for item in text.split(" · "))


class PRRowView(NSView):
    """A menu row with a link to GitHub and buttons on the right. Clicking anywhere else calls on_open.

    Menu items with a view get no highlight or click handling from the menu, so this does both.
    """

    LINK_TITLE = "↗"
    LINK_W = 24  # wider than the arrow: a click that just misses it would open the past review instead

    @objc.python_method
    def setup(self, on_open, buttons, on_github):
        """buttons: [(title, callback)], left to right."""
        self.on_open, self.on_github = on_open, on_github
        self.hover = False
        self.who, self.status, self.status_below = "", [], False
        self.button_colors = {}
        self.setAutoresizingMask_(NSViewWidthSizable)

        self.led = NSImageView.imageViewWithImage_(led_image(GRAY))
        self.led.setFrameSize_(NSMakeSize(LED_SIZE, LED_SIZE))
        self.addSubview_(self.led)

        self.link = NSButton.buttonWithTitle_target_action_(self.LINK_TITLE, self, "linkClicked:")
        self.link.setBordered_(False)
        self.link.setRefusesFirstResponder_(True)
        self.link.setAccessibilityLabel_("Open on GitHub")
        self.link.setAutoresizingMask_(NSViewMinXMargin)
        self.addSubview_(self.link)
        self._color_link()

        self.callbacks = [callback for _, callback in buttons]
        self.buttons = []
        for i, (title, _) in enumerate(buttons):  # added left to right, so VoiceOver reads them in order
            button = NSButton.buttonWithTitle_target_action_(title, self, "buttonClicked:")
            button.setBezelStyle_(NSBezelStyleRounded)
            button.setControlSize_(NSControlSizeSmall)
            button.setFont_(NSFont.systemFontOfSize_(NSFont.smallSystemFontSize()))
            button.setTag_(i)
            button.setRefusesFirstResponder_(True)  # no focus ring on the first button when the menu opens
            button.sizeToFit()
            button.setAutoresizingMask_(NSViewMinXMargin)
            self.addSubview_(button)
            self.buttons.append(button)

        self.title_label = self._label()
        self.detail_label = self._label()
        self.title_label.setFont_(NSFont.menuFontOfSize_(0))
        self.detail_label.setFont_(NSFont.menuFontOfSize_(NSFont.smallSystemFontSize()))
        self._layout()

        options = NSTrackingMouseEnteredAndExited | NSTrackingActiveAlways | NSTrackingInVisibleRect
        self.addTrackingArea_(NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(), options, self, None
        ))

    @objc.python_method
    def _layout(self):
        """The buttons right-aligned, the labels wrapped in the rest, the row as tall as they need."""
        row_width = self.frame().size.width
        x = row_width - 14 - sum(b.frame().size.width + 4 for b in self.buttons) + 4
        link = self.link.frame().size
        right = x - 4 - link.width
        width = right - 6 - TEXT_X
        title = max(TITLE_LINE, self._text_height(self.title_label, width))
        detail = max(DETAIL_LINE, self._text_height(self.detail_label, width))
        height = 3 + title + detail + 4
        self.setFrameSize_(NSMakeSize(row_width, height))  # a menu follows its views' size, also while it's open
        self.title_label.setFrame_(NSMakeRect(TEXT_X, 3, width, title))
        self.detail_label.setFrame_(NSMakeRect(TEXT_X, 3 + title, width, detail))
        self.led.setFrameOrigin_(NSMakePoint(TEXT_X - 18, (height - LED_SIZE) / 2))
        self.link.setFrameOrigin_(NSMakePoint(right, (height - link.height) / 2))
        for button in self.buttons:
            size = button.frame().size
            button.setFrameOrigin_(NSMakePoint(x, (height - size.height) / 2))
            x += size.width + 4

    @objc.python_method
    def _text_height(self, label, width):
        return label.cell().cellSizeForBounds_(NSMakeRect(0, 0, width, 10000)).height

    def resizeSubviewsWithOldSize_(self, old):
        # a wider item in the menu widens this row: more room, so fewer lines
        objc.super(PRRowView, self).resizeSubviewsWithOldSize_(old)
        if self.frame().size.width != old.width:
            self._layout()

    @objc.python_method
    def set_button(self, index, title, rgb=None):
        button = self.buttons[index]
        if button.title() == title and self.button_colors.get(index) == rgb:
            return
        self.button_colors[index] = rgb
        if rgb:
            # a coloured, semibold title: menus ignore bezelColor
            style = NSMutableParagraphStyle.alloc().init()
            style.setAlignment_(NSTextAlignmentCenter)
            button.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(title, {
                NSFontAttributeName: NSFont.systemFontOfSize_weight_(NSFont.smallSystemFontSize(), NSFontWeightSemibold),
                NSForegroundColorAttributeName: color(rgb),
                NSParagraphStyleAttributeName: style,
            }))
        else:
            button.setTitle_(title)
        button.sizeToFit()
        self._layout()

    @objc.python_method
    def _label(self):
        label = NSTextField.wrappingLabelWithString_("")
        label.setSelectable_(False)
        self.addSubview_(label)
        return label

    @objc.python_method
    def fill(self, title, who, status, led):
        """who: the repo, author and date. status: what follows, as [(text, rgb or None for the secondary color)],
        the first starting with " · "."""
        self.title_label.setStringValue_(title)
        self.who, self.status, self.status_below = who, status, bool(status)  # the status on a line of its own
        self.led.setImage_(led_image(led))
        self._color_text()
        self._layout()

    @objc.python_method
    def _color_link(self):
        """The link's colour, or the highlight's text colour, on which it stays readable."""
        self.link.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(self.LINK_TITLE, {
            NSFontAttributeName: NSFont.systemFontOfSize_(13),
            NSForegroundColorAttributeName: NSColor.selectedMenuItemTextColor() if self.hover else NSColor.linkColor(),
        }))
        self.link.sizeToFit()
        self.link.setFrameSize_(NSMakeSize(self.LINK_W, self.link.frame().size.height))

    @objc.python_method
    def _color_text(self):
        self._color_link()
        selected = NSColor.selectedMenuItemTextColor()
        self.title_label.setTextColor_(selected if self.hover else NSColor.labelColor())
        self._color_detail()

    @objc.python_method
    def _color_detail(self):
        selected = NSColor.selectedMenuItemTextColor()
        font = self.detail_label.font()
        segments = [(self.who, None)] + self.status
        if self.status_below:
            segments[1] = ("\n" + segments[1][0].removeprefix(" · "), segments[1][1])
        detail = NSMutableAttributedString.alloc().init()
        for text, rgb in segments:
            c = selected if self.hover else color(rgb) if rgb else NSColor.secondaryLabelColor()
            detail.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(
                unbroken(text), {NSFontAttributeName: font, NSForegroundColorAttributeName: c}
            ))
        self.detail_label.setAttributedStringValue_(detail)

    @objc.python_method
    def _set_hover(self, hover):
        if hover != self.hover:
            self.hover = hover
            self._color_text()
            self.setNeedsDisplay_(True)

    @objc.python_method
    def _close_menu_then(self, callback):
        item = self.enclosingMenuItem()
        menu = item and item.menu()
        while menu is not None and menu.supermenu() is not None:
            menu = menu.supermenu()
        if menu is not None:
            menu.cancelTracking()
        self._set_hover(False)
        AppHelper.callAfter(callback)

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
        # the labels would swallow clicks; the buttons keep theirs
        hit = objc.super(PRRowView, self).hitTest_(point)
        return hit if hit is None or isinstance(hit, NSButton) else self

    def mouseEntered_(self, event):
        self._set_hover(True)

    def mouseExited_(self, event):
        self._set_hover(False)

    def mouseDown_(self, event):
        pass  # claim the click, so mouseUp_ comes here

    def mouseUp_(self, event):
        self._close_menu_then(self.on_open)

    def linkClicked_(self, sender):
        AppHelper.callAfter(self._close_menu_then, self.on_github)

    def buttonClicked_(self, sender):
        """Run the button's callback with the menu still open. If it returns a function (one that shows a dialog
        or a window), close the menu and run that."""
        callback = self.callbacks[sender.tag()]

        def run():  # deferred: the callback may rebuild the menu, and with it this view
            then = callback()
            if then:
                self._close_menu_then(then)

        AppHelper.callAfter(run)  # performSelectorOnMainThread: runs while the menu is tracking too


def pr_row_item(key, on_open, buttons, on_github):
    # placeholder title: rumps keys items by title and skips duplicates
    item = rumps.MenuItem(key)
    row = PRRowView.alloc().initWithFrame_(NSMakeRect(0, 0, ROW_WIDTH, ROW_HEIGHT))
    row.setup(on_open, buttons, on_github)
    item._menuitem.setView_(row)
    return item


# --- Review window -------------------------------------------------------------

class ButtonTarget(NSObject):
    def fire_(self, sender):
        self.callback()


class RichText:
    """An attributed string, built piece by piece, with just enough GitHub Markdown to read a comment."""

    def __init__(self):
        self.text = NSMutableAttributedString.alloc().init()
        self.body = NSFont.systemFontOfSize_(13)
        self.bold = NSFont.systemFontOfSize_weight_(13, NSFontWeightSemibold)
        self.small = NSFont.systemFontOfSize_(11)
        self.code = NSFont.monospacedSystemFontOfSize_weight_(12, 0)

    def add(self, s, font=None, color=None, style=None, link=None, background=None):
        attrs = {NSFontAttributeName: font or self.body, NSForegroundColorAttributeName: color or NSColor.labelColor()}
        if background:
            attrs[NSBackgroundColorAttributeName] = background
        if style:
            attrs[NSParagraphStyleAttributeName] = style
        if link:  # a selectable text view opens it on a click
            attrs[NSLinkAttributeName] = NSURL.URLWithString_(link)
        self.text.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(s, attrs))
        return self

    def markdown(self, s, color=None, style=None, small=False):
        """**bold**, *italic*, `code`, [links](https://…) and fenced code blocks; in a colour, a paragraph style, or
        small, if given. A link to a relative path stays as written: the path says more than its text."""
        body = self.small if small else self.body
        bold = NSFont.systemFontOfSize_weight_(body.pointSize(), NSFontWeightSemibold)
        code = NSFont.monospacedSystemFontOfSize_weight_(body.pointSize() - 1, 0)
        for i, part in enumerate(re.split(r"```[^\n]*\n?", s)):
            if i % 2:
                self.add(part, code, color, style)
                continue
            # an italic's stars hug its text, so `a * b * c` stays as it is
            for token in re.split(r"(\*\*[^*\n]+\*\*|`[^`\n]+`|\[[^\]\n]+\]\(https?://[^)\s]+\)"
                                  r"|(?<![\w*])\*[^*\s](?:[^*\n]*[^*\s])?\*(?![\w*]))", part):
                link = re.fullmatch(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", token)
                if link:
                    self.add(link.group(1), body, color, style, link=link.group(2))
                elif token.startswith("**") and token.endswith("**") and len(token) > 4:
                    self.add(token[2:-2], bold, color, style)
                elif token.startswith("*") and token.endswith("*") and len(token) > 2:
                    italic = NSFontManager.sharedFontManager().convertFont_toHaveTrait_(body, NSItalicFontMask)
                    self.add(token[1:-1], italic, color, style)
                elif token.startswith("`") and token.endswith("`") and len(token) > 2:
                    self.add(token[1:-1], code, color, style)
                elif token:
                    self.add(token, body, color, style)
        return self

    def callout(self, label, s, rgb):
        """A paragraph on a tint of rgb: label in that colour, then the Markdown text."""
        block = NSTextBlock.alloc().init()
        block.setValue_type_forDimension_(100, NSTextBlockPercentageValueType, NSTextBlockWidth)
        block.setBackgroundColor_(color(rgb).colorWithAlphaComponent_(0.16))
        block.setBorderColor_(color(rgb))
        block.setWidth_type_forLayer_edge_(3, NSTextBlockAbsoluteValueType, NSTextBlockBorder, NSMinXEdge)
        for edge, width in ((NSMinXEdge, 8), (NSMaxXEdge, 8), (NSMinYEdge, 6), (NSMaxYEdge, 6)):
            block.setWidth_type_forLayer_edge_(width, NSTextBlockAbsoluteValueType, NSTextBlockPadding, edge)
        style = NSMutableParagraphStyle.alloc().init()
        style.setTextBlocks_([block])
        self.add(label, self.bold, color(rgb), style)
        return self.markdown(s.strip() + "\n", None, style)

    def excerpt(self, rows, line):
        """The code a comment is about, as GitHub shows it: rows from copilot_review.diff_excerpt, added ones green,
        deleted ones red, with the new version's line numbers, and the commented line stressed."""
        font = NSFont.monospacedSystemFontOfSize_weight_(11, 0)
        stressed = NSFont.monospacedSystemFontOfSize_weight_(11, NSFontWeightSemibold)
        char = NSAttributedString.alloc().initWithString_attributes_("0", {NSFontAttributeName: font}).size().width
        digits = max(len(str(n)) for _, n, _ in rows if n) if any(n for _, n, _ in rows) else 1
        tints = {"+": NSColor.systemGreenColor(), "-": NSColor.systemRedColor(), " ": NSColor.labelColor()}
        for i, (kind, n, text) in enumerate(rows):
            here = n == line and kind != "-"
            block = NSTextBlock.alloc().init()
            block.setValue_type_forDimension_(100, NSTextBlockPercentageValueType, NSTextBlockWidth)
            block.setBackgroundColor_(tints[kind].colorWithAlphaComponent_(
                (0.32 if kind != " " else 0.14) if here else (0.14 if kind != " " else 0.04)))
            for edge in (NSMinXEdge, NSMaxXEdge):
                block.setWidth_type_forLayer_edge_(6, NSTextBlockAbsoluteValueType, NSTextBlockPadding, edge)
            if i == 0:
                block.setWidth_type_forLayer_edge_(6, NSTextBlockAbsoluteValueType, NSTextBlockMargin, NSMinYEdge)
            if i == len(rows) - 1:
                block.setWidth_type_forLayer_edge_(8, NSTextBlockAbsoluteValueType, NSTextBlockMargin, NSMaxYEdge)
            style = NSMutableParagraphStyle.alloc().init()
            style.setTextBlocks_([block])
            gutter = f'{n if n else "":>{digits}} {kind} '
            style.setHeadIndent_(char * len(gutter))  # a wrapped line goes on after the gutter
            self.add(gutter, stressed if here else font, None if here else NSColor.secondaryLabelColor(), style)
            self.add(text.expandtabs(4) + "\n", stressed if here else font, style=style)
        return self


class ClickableTextView(NSTextView):
    """A read-only text view that also reports a plain click, but not a drag that selects text: on_click."""

    def mouseDown_(self, event):
        objc.super(ClickableTextView, self).mouseDown_(event)  # returns once the mouse is up
        callback = getattr(self, "on_click", None)
        if callback and self.selectedRange().length == 0:
            AppHelper.callAfter(callback)  # it may rebuild the rows: not while this view handles the click


class RowsView(stats_view.FlippedView):
    """The review window's rows. A click between their texts selects the comment it's in: rows is
    [(top, bottom, callback)]."""

    def mouseDown_(self, event):
        y = self.convertPoint_fromView_(event.locationInWindow(), None).y
        for top, bottom, callback in getattr(self, "rows", ()):
            if top <= y < bottom:
                AppHelper.callAfter(callback)
                return


def text_block(text, x, y, width, on_click=None):
    """A read-only, selectable text view sized to its text. on_click: called on a plain click in it."""
    view = ClickableTextView.alloc().initWithFrame_(NSMakeRect(x, y, width, 10))
    view.on_click = on_click
    view.setEditable_(False)
    view.setDrawsBackground_(False)
    view.setTextContainerInset_(NSMakeSize(0, 0))
    view.textContainer().setLineFragmentPadding_(0)
    view.textStorage().setAttributedString_(text)
    layout = view.layoutManager()
    layout.ensureLayoutForTextContainer_(view.textContainer())
    view.setFrameSize_(NSMakeSize(width, layout.usedRectForTextContainer_(view.textContainer()).size.height + 2))
    return view


class ReturnWindow(NSWindow):
    """A window where Return calls on_return(), unless a field being edited takes it; on_return returns whether it
    did something. Like a default button, for a control that can't be one."""

    def performKeyEquivalent_(self, event):
        handler = getattr(self, "on_return", None)
        if (handler and event.type() == NSEventTypeKeyDown and event.keyCode() in (36, 76)  # Return, Enter
                and not event.modifierFlags() & (NSEventModifierFlagCommand | NSEventModifierFlagOption
                                                 | NSEventModifierFlagControl | NSEventModifierFlagShift)):
            responder = self.firstResponder()
            editing = responder is not None and responder.isKindOfClass_(NSText) and responder.isEditable()
            if not editing and handler():
                return True
        return objc.super(ReturnWindow, self).performKeyEquivalent_(event)


class SelectedView(stats_view.FlippedView):
    def drawRect_(self, rect):
        NSColor.controlAccentColor().colorWithAlphaComponent_(0.12).set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(self.bounds(), 6, 6).fill()


class ReviewWindow:
    """The comments a Copilot review is about to push, each with a checkbox, and the AI credits it used.

    Each comment, and the summary when it can be pushed, has an Edit link: it turns into fields with the Markdown,
    and Save keeps the change in the result.

    Each comment also has an Explain link: it opens a pane at the right with an explanation of the comment,
    started on the first click and kept for the next ones.

    actions: {"push": fn(comments, summary or None) or None (no Push button), "approve": fn, "discard": fn,
              "open": fn, "session": fn or None, "save": fn(result), after an edit,
              "explain": fn(comment) -> error, "stop_explain": fn(comment), "explanation": fn(comment) -> dict, see
              PRReviewerApp.explanation, "recheck": fn(comment) -> error, "spent": fn() -> what the explanations and
              re-checks cost, {"explain": [runs, AI credits], "recheck": [...]},
              "hold": fn(ticks, held, drafts), on each change: the ticks I chose {str(id): bool}, whether the review
              is mine to push (holds_push), and the edits I haven't saved {str(id) or "summary": draft}}
    code: {(path, line): rows}, the code each comment is about, from copilot_review.code_excerpts
    ticks, drafts: "hold"'s from before, put back
    past: for a review that has ended, {"pushed": comment ids, "summary_pushed", "line": what became of it}: read-only,
    its actions only "open" and "explanation"
    """

    WIDTH, HEIGHT = 760, 600
    PANE_W = 480
    SOURCES = {"acceptance": "Acceptance criteria", "docs": "Docs alignment", "code": "Technical correctness",
               "tests": "Test coverage", "simplicity": "Simplicity", "conventions": "Repo conventions",
               "followup": "Follow-up"}
    # the follow-up's verdicts on my earlier comments: (label, colour), in the order they're listed
    FOLLOWUPS = {"not-addressed": ("Not addressed", RED), "partly": ("Partly addressed", ORANGE),
                 "pushed-back": ("Author pushed back", AMBER), None: ("Not checked", GRAY),
                 "gone": ("Code gone", GRAY), "addressed": ("Addressed", GREEN)}
    VERDICTS = {"confirmed": "verified", "corrected": "corrected in verification",
                "question": "made a question in verification",
                copilot_review.CORRECTED_BY_CLAUDE: "corrected by Claude"}

    def __init__(self, key, pr, result, fresh, skipped, inline, aic, actions, stale=False, summary_new=True,
                 code=None, colors=None, past=None, ticks=None, drafts=None):
        self.past = past
        self.pr, self.stale = pr, stale
        self.targets = []  # the buttons' targets: NSButton doesn't retain them
        self.colors = colors or {}  # source name -> rgb: the checks' colours
        self.row_targets = []  # the same for the buttons in the rows, which are made again on each change
        self.actions = actions
        self.result = result
        # fresh is a part of result["comments"], the same dicts: an edit changes both
        self.comments, self.summary = fresh, result["summary"]
        self.skipped, self.inline, self.aic = skipped, inline, aic
        self.code = code or {}
        self.editing = {}  # what's being edited, by index (None: the summary): its draft {"severity", "title", "body"}
        self.editors = {}  # the same, the fields of the drafts on screen
        self.focus = False  # the index whose editor gets the keyboard once it's shown
        # what Push posts: every comment, ticked to start with, but the ones the explanation found overstated or
        # wrong; the summary, as the review's text, only if ticked
        self.doubted = {c["id"] for c in fresh if self._doubtful(c)}  # those, as last seen
        self.picked = [c["id"] not in self.doubted for c in fresh]
        self.unticked = set(self.doubted)  # those unticked for it, until I tick or untick them myself
        self.chosen = set()  # the ones I ticked or unticked myself: no verdict changes them back
        for i, c in enumerate(fresh):  # as I left them, before the app restarted or the window was closed
            choice = (ticks or {}).get(str(c["id"]))
            if isinstance(choice, bool):
                self.picked[i] = choice
                self.chosen.add(c["id"])
                self.unticked.discard(c["id"])
            draft = (drafts or {}).get(str(c["id"]))
            if isinstance(draft, dict) and isinstance(draft.get("body"), str):  # an edit I hadn't saved
                self.editing[i] = {"severity": draft.get("severity") or c["severity"],
                                   "title": draft.get("title") if isinstance(draft.get("title"), str) else c["title"],
                                   "body": draft["body"]}
        if isinstance((drafts or {}).get("summary"), dict) and isinstance(drafts["summary"].get("body"), str):
            self.editing[None] = {"body": drafts["summary"]["body"]}
        self.pushing = False
        self.summary_new = summary_new
        self.summary_pushable = bool(self.summary) and summary_new and bool(actions.get("push"))
        self.summary_picked = False
        # the comments on the left; the explanation pane at the right of them, always there
        full = self.WIDTH + (self.PANE_W if actions.get("explanation") else 0)
        self.window = ReturnWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, full, self.HEIGHT),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable,
            NSBackingStoreBuffered,
            False,
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_(f"Past review of {key}" if past else f"Review of {key}")
        self.window.setContentMinSize_(NSMakeSize(full, 360))
        self.window.setContentMaxSize_(NSMakeSize(full, 4000))  # fixed width: the rows are laid out for it
        w, h = self.WIDTH, self.HEIGHT
        view = self.main = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, w, h))
        view.setAutoresizingMask_(NSViewHeightSizable | NSViewMaxXMargin)
        self.window.contentView().addSubview_(view)
        self.pane = None  # its views
        self.explaining = None  # the comment the pane shows: the one last clicked

        # the PR's title, and a link to it on GitHub at the end of the line
        link = self._link("Open on GitHub ↗", partial(self._fire, "open"), self.targets)
        link_w = link.frame().size.width
        link.setFrameOrigin_(NSMakePoint(w - 20 - link_w, h - 38))
        link.setAutoresizingMask_(NSViewMinYMargin)
        view.addSubview_(link)
        heading = NSTextField.labelWithString_(f'#{pr["number"]} {pr["title"]}')
        heading.setFont_(NSFont.systemFontOfSize_weight_(15, NSFontWeightSemibold))
        heading.setLineBreakMode_(NSLineBreakByTruncatingTail)
        heading.setFrame_(NSMakeRect(20, h - 38, w - 52 - link_w, 20))
        heading.setAutoresizingMask_(NSViewMinYMargin)
        view.addSubview_(heading)
        sub = self.sub = NSTextField.labelWithString_(self._subtitle())
        sub.setTextColor_(NSColor.secondaryLabelColor())
        sub.setFrame_(NSMakeRect(20, h - 60, w - 40, 18))
        sub.setAutoresizingMask_(NSViewMinYMargin)
        view.addSubview_(sub)

        scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(20, 56, w - 40, h - 128))
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(NSBezelBorder)
        scroll.setAutoresizingMask_(NSViewHeightSizable)
        self.scroll = scroll
        scroll.setDocumentView_(self._rows())
        view.addSubview_(scroll)

        self.right = []  # right to left: Push, Approve, Close; laid out again when Push's title changes
        for title, action in (("Push", "push"), ("Approve", "approve"), ("Close", "close")):
            if action != "close" and not actions.get(action):
                continue
            button = self._push_button() if action == "push" else self._button(title, action)
            button.setAutoresizingMask_(NSViewMinXMargin | NSViewMaxYMargin)
            view.addSubview_(button)
            self.right.append(button)
            if action == "approve":
                self.approve_button = button
        if actions.get("push"):
            # Return pushes, as it did before Push got its menu: a combo button has no key equivalent, and AppKit
            # clears the one of a default button you can't see. Approve never has one: no approving with Return.
            self.window.on_return = self._return_pressed
            self._update_push()  # its title says what it posts
        else:
            self._layout_right()
        x = 20
        for title, action in (("Discard review", "discard"), ("Copilot session", "session")):
            if not actions.get(action):
                continue
            button = self._button(title, action)
            button.setFrameOrigin_(NSMakePoint(x, 14))
            button.setAutoresizingMask_(NSViewMaxXMargin | NSViewMaxYMargin)
            view.addSubview_(button)
            x += button.frame().size.width + 8
        if actions.get("explanation"):
            self._build_pane()
            self._fill_pane()

    def _rows(self):
        """The summary, one row per comment with its checkbox, and the AI credits."""
        width = self.scroll.contentSize().width
        doc = RowsView.alloc().initWithFrame_(NSMakeRect(0, 0, width, 100))
        doc.rows = []
        pad, indent = 12, 34
        y = pad
        secondary = NSColor.secondaryLabelColor()
        skipped, inline, aic = self.skipped, self.inline, self.aic
        self.row_targets, self.editors = [], {}
        editable = bool(self.actions.get("push"))
        explains = bool(self.actions.get("explanation"))

        def block(text, x, right=0, on_click=None):
            nonlocal y
            view = text_block(text.text, x, y, width - x - pad - right, on_click)
            doc.addSubview_(view)
            y += view.frame().size.height

        def row_links(index):
            """Edit, at the end of the row's first line; returns the room it takes."""
            links = []
            if editable and (index is None or self._can_edit(self.comments[index])):
                links.append(("Edit", partial(AppHelper.callAfter, self._edit, index)))
            right = width - pad
            for title, callback in reversed(links):  # right to left: Edit at the end
                link = self._link(title, callback, self.row_targets)
                right -= link.frame().size.width
                link.setFrameOrigin_(NSMakePoint(right, y - 1))
                doc.addSubview_(link)
                right -= 14
            return width - pad - right - 6 if links else 0

        def select(c):
            """What a click on the comment does: show it in the explanation pane."""
            return partial(self.show_explanation, c) if explains else None

        def row_done(c, top):
            """The comment's row ends here: a click anywhere in it selects it, and the one selected is tinted."""
            if explains:
                doc.rows.append((top - 6, y + 6, select(c)))
            if c is self.explaining:
                view = SelectedView.alloc().initWithFrame_(NSMakeRect(4, top - 6, width - 8, y - top + 12))
                doc.addSubview_positioned_relativeTo_(view, NSWindowBelow, None)

        def editor(index, heading):
            """The draft's fields: the level and the title for a comment, then the Markdown, then Cancel and Save."""
            nonlocal y
            draft, fields, x = self.editing[index], {}, indent
            w = width - x - pad
            if index is not None:
                level = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(x - 3, y - 2, 130, 25), False)
                level.addItemsWithTitles_(copilot_review.SEVERITIES)
                level.selectItemWithTitle_(draft["severity"])
                title = NSTextField.textFieldWithString_(draft["title"])
                title.setPlaceholderString_("Title")
                title.setFrame_(NSMakeRect(x + 134, y, w - 134, 22))
                doc.addSubview_(level)
                doc.addSubview_(title)
                fields.update(severity=level, title=title)
                y += 28
            block(heading, x)
            y += 4
            measure = text_block(RichText().add(draft["body"] + "\n").text, 0, 0, w - 24).frame().size.height
            box = NSScrollView.alloc().initWithFrame_(NSMakeRect(x, y, w, min(max(measure + 16, 96), 360)))
            box.setHasVerticalScroller_(True)
            box.setBorderType_(NSBezelBorder)
            size = box.contentSize()
            body = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, size.width, size.height))
            body.setRichText_(False)  # Markdown, as it's posted
            body.setAllowsUndo_(True)
            body.setFont_(RichText().body)
            body.setTextContainerInset_(NSMakeSize(4, 6))
            body.setAutoresizingMask_(NSViewWidthSizable)
            # the user's text replacements and smart quotes would break code and Markdown
            body.setAutomaticQuoteSubstitutionEnabled_(False)
            body.setAutomaticDashSubstitutionEnabled_(False)
            body.setAutomaticTextReplacementEnabled_(False)
            body.setAutomaticSpellingCorrectionEnabled_(False)
            body.setString_(draft["body"])
            box.setDocumentView_(body)
            doc.addSubview_(box)
            fields["body"] = body
            y += box.frame().size.height + 8
            right = width - pad
            for title, action in (("Save", self._save), ("Cancel", self._cancel)):
                target = ButtonTarget.alloc().init()
                target.callback = partial(AppHelper.callAfter, action, index)
                self.row_targets.append(target)
                button = NSButton.buttonWithTitle_target_action_(title, target, "fire:")
                button.setBezelStyle_(NSBezelStyleRounded)
                button.sizeToFit()
                right -= button.frame().size.width
                button.setFrameOrigin_(NSMakePoint(right, y))
                doc.addSubview_(button)
                right -= 8
            y += 32
            self.editors[index] = fields

        def checkbox(index, ticked=True):
            target = ButtonTarget.alloc().init()
            target.callback = partial(self._toggle, index)
            self.targets.append(target)
            box = NSButton.checkboxWithTitle_target_action_("", target, "fire:")
            box.setState_(1 if ticked else 0)
            box.setFrameOrigin_(NSMakePoint(pad, y - 1))
            doc.addSubview_(box)
            if index is None:
                self.summary_box = box
            else:
                self.boxes[index] = box

        self.boxes = {}
        unread = copilot_review.unread_tickets(self.result)
        if unread:  # the acceptance check went without them; it's for me to fix, not the author
            text = RichText().add("⚠︎ Couldn't open " + ", ".join(t["key"] for t in unread) + "\n", RichText().bold,
                                  NSColor.systemRedColor())
            for t in unread:
                text.add(f'{t["key"]}: {t["reason"] or "no reason given"}\n', RichText().small, NSColor.systemRedColor())
            if any(t["reason"] == copilot_review.SIGN_IN for t in unread):
                text.add("Run copilot in a terminal and sign in to Atlassian under /mcp, then discard this review and "
                         "review again.\n", RichText().small, NSColor.systemRedColor())
            text.add(f'{"Its" if len(unread) == 1 else "Their"} acceptance criteria weren\'t checked.\n',
                     RichText().small, secondary)
            block(text, pad)
            y += 18
        not_opened = copilot_review.skipped_tickets(self.result)
        if not_opened:  # left out on purpose, e.g. a parent ticket: nothing to fix
            text = RichText().add("Not opened: " + ", ".join(t["key"] for t in not_opened) + "\n", RichText().bold,
                                  secondary)
            for t in not_opened:
                text.add(f'{t["key"]}: {t["reason"] or "no reason given"}\n', RichText().small, secondary)
            block(text, pad)
            y += 18
        if self.summary:
            if self.summary_pushable:
                checkbox(None, ticked=self.summary_picked)
                heading = RichText().add("Summary", RichText().bold).add(
                    "  ·  posted as the review's text" + ("  ·  edited" if self.result.get("summary_edited") else ""),
                    RichText().small, secondary)
                if None in self.editing:
                    editor(None, heading)
                else:
                    right = row_links(None)
                    block(heading.add("\n").markdown(self.summary), indent, right)
            else:
                note = "" if self.summary_new else "  ·  already on the PR"
                if self.past:
                    note = "  ·  pushed" if self.past.get("summary_pushed") else "  ·  not pushed"
                block(RichText().add("Summary", RichText().bold).add(note + "\n", RichText().small, secondary)
                      .markdown(self.summary), pad)
            y += 18
        earlier = sorted((f for f in self.result.get("followups") or [] if f["verdict"] != "no-request"),
                         key=lambda f: list(self.FOLLOWUPS).index(f["verdict"]))
        if earlier:  # what became of my earlier comments: whether the author addressed them
            counts = copilot_review.followup_counts(self.result)
            tally = [f'{n} {label}' for n, label in ((counts["not_fixed"], "not fixed"),
                                                     (counts["pushed_back"], "pushed back"),
                                                     (counts["unchecked"], "not checked"),
                                                     (counts["addressed"], "addressed")) if n]
            raised = any(c.get("reply_to") for c in self.comments)
            unanswered = sum(1 for f in earlier if self._no_reply(f))
            note = "  ·  ".join(tally) + ("." if tally else "")
            if raised:
                note += " Resolved ones that weren't fixed are raised again below, as replies in their threads."
            heading = RichText().add(f"Your earlier comments ({len(earlier)})", RichText().bold)
            if unanswered:
                heading.add("   ").add(f" {unanswered} with no reply ", NSFont.boldSystemFontOfSize_(11),
                                       NSColor.whiteColor(), background=color(RED))
            block(heading.add("\n").add(note.strip() + "\n" if note.strip() else "", RichText().small, secondary), pad)
            # threads a comment below replies in; in a past review, only the pushed ones did
            pending = {c.get("reply_to") for c in self.comments
                       if not self.past or c["id"] in self.past["pushed"]}
            for f in earlier:
                y += 8
                right = width - pad  # the links at the end of the row's first line, right to left
                links = [("Open ↗", partial(webbrowser.open, f["url"]))] if github_url(f.get("url")) else []
                # an unfixed comment that no comment below raises again (in an open thread, a resolved one
                # Verification dropped, or a general comment): reply to it, which reopens a resolved thread
                if self.actions.get("reopen") and f.get("url") and f.get("kind") in ("thread", "general") \
                        and not f.get("reopened") and f["verdict"] in copilot_review.NOT_FIXED \
                        and f["url"] not in pending:
                    links.append(("Reopen…" if f.get("resolved") else "Reply…",
                                  partial(AppHelper.callAfter, self.actions["reopen"], f)))
                for title, callback in links:
                    link = self._link(title, callback, self.row_targets, small=True)
                    right -= link.frame().size.width
                    link.setFrameOrigin_(NSMakePoint(right, y))
                    doc.addSubview_(link)
                    right -= 12
                label, rgb = self.FOLLOWUPS[f["verdict"]]
                text = RichText().add(label, NSFont.systemFontOfSize_weight_(13, NSFontWeightSemibold), color(rgb))
                badge = None
                if f.get("reopened"):  # I followed it up from here: the author's turn
                    badge = (" REOPENED " if f.get("resolved") else " REPLIED ", BLUE)
                elif self._no_reply(f):  # nobody answered it: the one to chase
                    badge = (" NO REPLY ", RED)
                if badge:
                    text.add("  ").add(badge[0], NSFont.boldSystemFontOfSize_(11), NSColor.whiteColor(),
                                       background=color(badge[1]))
                where = f.get("path") or "General comment"
                where += f':{f["line"]}' if f.get("path") and f.get("line") else ""
                state = None if f.get("resolved") is None else \
                    "open" if f.get("reopened") or not f["resolved"] else "resolved"  # reopened: open again
                if f.get("url") and f["url"] in pending and not f.get("reopened"):
                    state += ", raised again below"
                text.add("  ·  " + where + (f"  ·  {state}" if state else ""), RichText().small, secondary)
                text.add("\n" + (f'[{f["severity"]}] ' if f.get("severity") else "")).markdown(f.get("title") or "")
                text.add("\n")
                if f["reason"]:
                    text.markdown(f["reason"], secondary, small=True).add("\n")
                block(text, indent, width - pad - right)
            y += 18
        block(RichText().add(f'{"Comments" if self.past else "Comments to push"} ({len(self.comments)})\n',
                             RichText().bold)
              .add(f"{skipped} more {'are' if skipped != 1 else 'is'} already on the PR and left out.\n"
                   if skipped else "", RichText().small, secondary)
              .add("" if self.comments else "None.\n" if self.past else "None: there is nothing to push.\n", None,
                   secondary), pad)
        for i, c in enumerate(self.comments):
            y += 12
            top = y
            if self.past:
                extra = ["pushed" if c["id"] in self.past["pushed"] else "not pushed"]
            else:
                checkbox(i, self.picked[i])
                if c.get("reply_to"):
                    extra = ["replies in your earlier thread, and reopens it"]
                elif c["path"] and not any(c is d for d in inline):
                    extra = ["goes in the review's text: the line isn't in the diff"]
                else:
                    extra = []
            code = self.code.get((c["path"], c["line"]))
            if i in self.editing:
                heading = self._add_where(RichText(), c, extra)
                editor(i, heading.add("\n").excerpt(code, c["line"]) if code else heading)
                row_done(c, top)
                continue
            right = row_links(i)
            text = self._add_where(self._heading(c), c, extra)
            if explains:
                # where it is in the loop that settles it, with the next step at the right when it's mine
                block(text, indent, right, on_click=select(c))
                info = self.actions["explanation"](c)
                st = self._state(c, info)
                taken = 0
                if st["action"]:
                    link = self._link("→ " + st["title"], partial(AppHelper.callAfter, self._step, c),
                                      self.row_targets, small=True)
                    taken = link.frame().size.width + 14
                    link.setFrameOrigin_(NSMakePoint(width - pad - link.frame().size.width, y))
                    doc.addSubview_(link)
                y += 2
                block(self._trail(c, info, st, full=False), indent, taken, on_click=select(c))
                text = RichText()
                concern = self._concern(info)
                if concern:  # the reason, right under the trail
                    text.add("Concern: ", NSFont.systemFontOfSize_weight_(11, NSFontWeightSemibold),
                             color(concern[1]))
                    text.markdown(concern[0], color(concern[1]), small=True).add("\n")
            else:
                text.add("\n")
            if code:
                text.excerpt(code, c["line"])
            block(self._verification_note(text.markdown(c["body"]), c), indent, 0 if explains else right,
                  on_click=select(c))
            row_done(c, top)

        rejected = self.result.get("rejected") or []
        if rejected:  # what verification turned down: not pushed, but worth knowing why
            y += 18
            text = RichText().add(f"Dropped in verification ({len(rejected)})\n", RichText().bold)
            for i, r in enumerate(rejected):
                text.add(("\n" if i else "") + (r["title"] or "Untitled finding"), RichText().bold)
                self._add_sources(text, r.get("sources") or ([r["source"]] if r.get("source") else []))
                text.add("\n")
                text.add(r["reason"] + "\n", RichText().small, secondary)
            block(text, pad)

        y += 18
        table = NSMutableParagraphStyle.alloc().init()  # the AI credits, in a column
        table.setTabStops_([NSTextTab.alloc().initWithTextAlignment_location_options_(NSTextAlignmentRight, 220, {})])
        credits = RichText().add("AI credits\n", RichText().bold)
        for label, value in aic["agents"]:
            credits.add(f"{label}\t{value:.1f}\n", style=table)
        if not aic["agents"]:
            credits.add("No per-agent breakdown in the session log.\n", credits.small, secondary)
        spent = self._spent()
        followed = [(label, *spent[kind]) for kind, label in (("explain", "Explanations"), ("recheck", "Re-checks"))
                    if spent.get(kind, [0])[0]]
        if followed:  # the review's own total, then what settling its comments cost on top
            credits.add(f'Review\t{aic["total"]:.1f}\n', credits.bold, style=table)
            for label, n, value in followed:
                credits.add(f"{label} ({n})\t{value:.1f}\n", style=table)
        credits.add(f'Total\t{self._total():.1f}', credits.bold, style=table)
        block(credits, pad)
        doc.setFrameSize_(NSMakeSize(width, y + pad))
        return doc

    def _add_where(self, text, c, extra=None):
        """Where the comment is, the checks that found it, each in its colour, and what happened to it since."""
        small, secondary = RichText().small, NSColor.secondaryLabelColor()
        text.add(c["path"] + (f':{c["line"]}' if c["line"] else "") if c["path"] else "General comment", small,
                 secondary)
        self._add_sources(text, c.get("sources") or ([c["source"]] if c.get("source") else []))
        verdict = (c.get("verification") or {}).get("verdict")
        for item in ([self.VERDICTS[verdict]] if verdict else []) + (["edited"] if c.get("edited") else []) + (extra or []):
            text.add("  ·  " + item, small, secondary)
        return text

    def _add_sources(self, text, sources):
        """The checks, by name, each in its colour from Settings: "  ·  Technical correctness, Test coverage"."""
        small, secondary = RichText().small, NSColor.secondaryLabelColor()
        bold = NSFont.systemFontOfSize_weight_(11, NSFontWeightSemibold)
        for i, source in enumerate(sources):
            text.add(", " if i else "  ·  ", small, secondary)
            rgb = self.colors.get(source)
            text.add(self.SOURCES.get(source, source).replace(" ", "\u00a0"), bold if rgb else small,
                     color(rgb) if rgb else secondary)
        return text

    def set_colors(self, colors):
        """The checks' colours changed in Settings."""
        self.colors = colors
        self._rebuild()
        if self.pane is not None:
            self._fill_pane(scroll=False)

    def _verification_note(self, text, c):
        """Under the comment: what verification checked, or changed."""
        note = (c.get("verification") or {}).get("note")
        if note:
            label = self.VERDICTS[c["verification"]["verdict"]]
            text.add(f"\n{label[0].upper()}{label[1:]}: ", RichText().small, NSColor.secondaryLabelColor())
            text.markdown(note, NSColor.secondaryLabelColor(), small=True)
        return text

    @staticmethod
    def _heading(c):
        """[LEVEL] Title, on a line."""
        text = RichText()
        text.add(f'[{c["severity"]}]', text.bold, color(SEVERITY_COLORS[c["severity"]]))
        return text.add(f' {c["title"]}\n' if c["title"] else "\n", text.bold)

    # the explanation pane

    def show_explanation(self, c):
        """Show the comment's explanation in the pane, and start one if it has none yet. A click on the comment,
        or its Explain link, does this."""
        error = None
        if self.actions["explanation"](c)["status"] is None and not self.past:
            error = self.actions["explain"](c)
        changed, self.explaining = self.explaining is not c, c
        if changed or error:
            self.step_error = error
        self._fill_pane(scroll=changed)
        if changed:
            self._rebuild()  # the tint moves to it

    def _doubtful(self, c):
        """The current explanation of the comment says it's partly correct (e.g. overstated) or incorrect."""
        if not self.actions.get("explanation"):
            return False
        info = self.actions["explanation"](c)
        return info["status"] == "done" and not info["stale"] and info["verdict"] in ("partly", "incorrect")

    def _agreed(self, c):
        """The current explanation of the comment finds it correct."""
        info = self.actions["explanation"](c)
        return info["status"] == "done" and not info["stale"] and info["verdict"] == "correct"

    def explanation_changed(self):
        """An explanation of this review started, finished or failed. One that now finds its comment overstated or
        wrong unticks it, once: tick it again to push it anyway. One that finds it correct after all, e.g. once a
        re-check corrected it, ticks it again. Neither once I ticked or unticked it myself."""
        for i, c in enumerate(self.comments):
            doubtful = self._doubtful(c)
            if c["id"] in self.chosen:
                pass
            elif doubtful and c["id"] not in self.doubted:
                self.picked[i] = False
                self.unticked.add(c["id"])
            elif c["id"] in self.unticked and self._agreed(c):
                self.picked[i] = True
                self.unticked.discard(c["id"])
            (self.doubted.add if doubtful else self.doubted.discard)(c["id"])
        if hasattr(self, "sub"):
            self.sub.setStringValue_(self._subtitle())  # the tally of where the comments are
        self._rebuild()  # the trails, their links and the ticks
        if self.pane is not None:
            self._fill_pane(scroll=False)

    def tick(self):
        """Every second: how long the explanation, or the re-check, has been running."""
        if self.explaining is not None:
            info = self.actions["explanation"](self.explaining)
            if (info["status"] in ("preparing", "running")
                    or (info["recheck"] or {}).get("status") in ("preparing", "running")):
                if self.pane["text"].selectedRange().length:  # redrawing would clear what I'm selecting
                    if info["status"] in ("preparing", "running"):
                        self.pane["meta"].setStringValue_(info["meta"])  # the time goes on there
                else:
                    self._fill_pane(scroll=False)

    def _build_pane(self):
        """The explanation pane, at the right of the comments."""
        h = self.window.contentView().frame().size.height
        pw = self.PANE_W
        view = NSView.alloc().initWithFrame_(NSMakeRect(self.WIDTH, 0, pw, h))
        view.setAutoresizingMask_(NSViewHeightSizable)
        title = NSTextField.labelWithString_("Explanation")
        title.setFont_(NSFont.systemFontOfSize_weight_(15, NSFontWeightSemibold))
        title.setFrame_(NSMakeRect(0, h - 38, pw - 20, 20))
        title.setAutoresizingMask_(NSViewMinYMargin)
        meta = NSTextField.labelWithString_("")
        meta.setTextColor_(NSColor.secondaryLabelColor())
        meta.setLineBreakMode_(NSLineBreakByTruncatingTail)
        meta.setFrame_(NSMakeRect(0, h - 60, pw - 20, 18))
        meta.setAutoresizingMask_(NSViewMinYMargin)
        scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 56, pw - 20, h - 128))
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(NSBezelBorder)
        scroll.setAutoresizingMask_(NSViewHeightSizable)
        size = scroll.contentSize()
        text = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, size.width, size.height))
        text.setEditable_(False)  # selectable, to copy from
        text.setAutoresizingMask_(NSViewWidthSizable)
        text.setTextContainerInset_(NSMakeSize(10, 10))
        scroll.setDocumentView_(text)
        target = ButtonTarget.alloc().init()
        target.callback = self._again
        self.targets.append(target)
        again = NSButton.buttonWithTitle_target_action_("Explain again", target, "fire:")
        again.setBezelStyle_(NSBezelStyleRounded)
        again.setFrameOrigin_(NSMakePoint(0, 14))
        again.setAutoresizingMask_(NSViewMaxYMargin)
        target = ButtonTarget.alloc().init()
        target.callback = self._step
        self.targets.append(target)
        step = NSButton.buttonWithTitle_target_action_("Re-check with Copilot", target, "fire:")  # the next step
        step.setBezelStyle_(NSBezelStyleRounded)
        step.setAutoresizingMask_(NSViewMaxYMargin)
        target = ButtonTarget.alloc().init()
        target.callback = self._explain_all
        self.targets.append(target)
        explain_all = NSButton.buttonWithTitle_target_action_("Explain all", target, "fire:")
        explain_all.setBezelStyle_(NSBezelStyleRounded)
        explain_all.setAutoresizingMask_(NSViewMinYMargin)
        for v in (title, meta, scroll, again, step, explain_all):
            view.addSubview_(v)
        self.window.contentView().addSubview_(view)
        self.pane = {"view": view, "meta": meta, "text": text, "again": again, "next": step,
                     "explain_all": explain_all}
        self.step_error = None  # why the last Explain or Re-check click didn't start one

    def _unexplained(self):
        """The comments Explain all explains: never explained, failed, edited since, or without a verdict. Not the
        ones being explained, nor the current ones."""
        def needs(info):
            return (info["status"] in (None, "failed")
                    or info["status"] == "done" and (info["stale"] or not info["verdict"]))
        return [c for c in self.comments if needs(self.actions["explanation"](c))]

    def _explain_all(self):
        errors = [self.actions["explain"](c) for c in self._unexplained()]
        self.step_error = next((e for e in errors if e), None)
        if self.step_error:
            NSBeep()
        if self.explaining is None and self.comments:
            self.explaining = self.comments[0]  # something to watch
        self.explanation_changed()

    def _layout_explain_all(self):
        """Explain all, at the right of the pane's title, with how many it would explain; greyed out at none."""
        if self.past:
            self.pane["explain_all"].setHidden_(True)
            return
        button, n = self.pane["explain_all"], len(self._unexplained())
        button.setTitle_(f"Explain all ({n})" if n else "Explain all")
        button.setEnabled_(n > 0)
        button.sizeToFit()
        size, h = button.frame().size, self.pane["view"].frame().size.height
        button.setFrameOrigin_(NSMakePoint(self.PANE_W - 20 - size.width, h - 38 + (20 - size.height) / 2))

    TONES = {"green": GREEN, "amber": AMBER, "red": RED, "gray": GRAY, "plain": None}

    def _state(self, c, info):
        """Where the comment is in the loop that settles it, see flow.state."""
        return flow.state(info, gone=not any(c is d for d in self.comments), past=bool(self.past),
                          edited=bool(c.get("edited")))

    def _trail(self, c, info, st, detail="", full=True):
        """The loop so far, as a line: "Copilot › Explainer: partly correct › Copilot kept it › your turn". Each step
        in the colour of what it found, the one at work in blue, with detail (how long, and its AI credits). Not full
        (a comment's row): only the latest step and who has it now, e.g. "Copilot kept it › your turn", and only
        "✓ both agree" once settled."""
        text = RichText()
        semi, small = NSFont.systemFontOfSize_weight_(11, NSFontWeightSemibold), text.small
        secondary = NSColor.secondaryLabelColor()

        def part(label, rgb=None, plain=False):
            if text.text.length():
                text.add(" › ", small, secondary)
            nb = label.replace(" ", "\u00a0").replace("-", "\u2011")  # a step wraps as a whole
            text.add(nb, semi if rgb else small, color(rgb) if rgb else NSColor.labelColor() if plain else secondary)

        agreed = st["kind"] == flow.DONE and st["text"] not in ("gone", "dropped")
        if full or not agreed:  # a settled row says only that: its last step is the explainer agreeing
            for label, tone in flow.trail(info, edited=bool(c.get("edited")), latest=not full):
                part(label, self.TONES[tone], plain=tone == "plain")
        if st["kind"] == flow.BUSY:
            part("⟳ " + st["text"] + (f" {detail}" if detail else ""), BLUE)
        elif st["kind"] == flow.YOU:
            part("your turn" + (f': {st["text"]}' if st["text"] else ""), ORANGE)
        elif agreed:
            part("✓ " + st["text"], GREEN)
        return text

    @staticmethod
    def _concern(info):
        """(The explainer's concern about the comment, the colour of its verdict), or None when it has none."""
        if info["status"] != "done" or info["stale"] or not info.get("concern"):
            return None
        rgb = {"partly": AMBER, "incorrect": RED}.get(info["verdict"])
        return (info["concern"], rgb) if rgb else None

    @staticmethod
    def _correction(info):
        """The comment the explainer would post instead of this one, or None when it wrote none for the current text."""
        questioned = info["status"] == "done" and not info["stale"] and info["verdict"] in ("partly", "incorrect")
        return info.get("correction") if questioned else None  # .get: a past review may be from before them

    def _fill_pane(self, scroll=True):
        c = self.explaining
        secondary = NSColor.secondaryLabelColor()
        small = RichText().small
        self._layout_explain_all()
        if c is None:
            text = RichText().add("Click a comment to read its explanation, if it has one." if self.past else
                                  "Click a comment to have the explainer explain it: what's wrong, why it matters, how "
                                  "the fix works, and why it was suggested. If it disagrees, Copilot re-checks it, "
                                  "until both agree.", None, secondary)
            self.pane["text"].textStorage().setAttributedString_(text.text)
            self.pane["meta"].setStringValue_("")
            self.pane["again"].setHidden_(True)
            self.pane["next"].setHidden_(True)
            return
        info = self.actions["explanation"](c)
        st = self._state(c, info)
        recheck = info["recheck"] or {}
        status = info["status"]
        busy_detail = recheck.get("meta", "") if recheck.get("status") in ("preparing", "running") else ""
        text = self._add_where(self._heading(c), c).add("\n")
        text.text.appendAttributedString_(self._trail(c, info, st, busy_detail).text)
        text.add("\n\n")
        # what's going on now, and what to do: on top, so it's the first thing read
        if st["kind"] == flow.BUSY:
            explaining = st["text"] == "Explaining…"
            # how long, and its credits: after the model and effort in the explanation's meta
            took = info["meta"].split(" · ", 2)[-1] if explaining else busy_detail
            text.callout(f'⟳ {st["text"].rstrip("…")} ({took}): ', st["why"], BLUE).add("\n")
        elif st["kind"] == flow.YOU:
            text.callout("Your turn: ", st["why"], ORANGE).add("\n")
        elif st["kind"] == flow.DONE:
            text.callout("✓ Done: " if st["text"] not in ("gone", "dropped") else "Done: ", st["why"],
                         GREEN if st["text"] not in ("gone", "dropped") else GRAY).add("\n")
        if self.step_error:
            text.add(self.step_error + "\n\n", small, NSColor.systemRedColor())
        done = flow.steps(info)
        copilot_last = recheck.get("status") == "done" and done and done[-1]["who"] == "copilot"
        if recheck.get("status") == "failed" and st["action"] == "recheck" and st["text"]:
            text.callout("Copilot's re-check failed: ", recheck["error"] or "no reason given", RED).add("\n")
        elif copilot_last:  # its answer is the latest word: on top, above the explanation it answered
            label = flow.label(done[-1])[0]
            text.callout(f"{label}: ", (recheck["reason"] or "no reason given") + f' ({recheck["meta"]})',
                         COPILOT_PURPLE).add("\n")
        if status in ("preparing", "running"):
            pass  # the box above says so
        elif status == "failed":
            text.add("Couldn't explain it. ", RichText().bold, NSColor.systemRedColor()).add(info["error"] or "")
        elif self.past and status is None:
            text.add("This comment wasn't explained before the review ended.", None, secondary)
        elif status == "done":
            if info["stale"]:
                corrected = done and done[-1]["who"] == "copilot" and done[-1].get("outcome") == "corrected"
                text.add(("Copilot corrected the comment after this explanation." if corrected
                          else "The comment was edited after this explanation.")
                         + ("" if self.past else " Click Explain again for one of the new text.") + "\n\n",
                         small, NSColor.systemOrangeColor())
            elif not info["verdict"] and not self.past:
                text.add("This explanation doesn't end with a verdict (it may be from before they were added). "
                         "Click Explain again for one.\n\n", small, NSColor.systemOrangeColor())
            if copilot_last and not info["stale"]:
                text.add("The explanation, which Copilot answered:\n\n", small, secondary)
            concern = self._concern(info)
            if concern:  # the reason first, in the colour of its verdict
                text.callout("Concern: ", concern[0], concern[1]).add("\n")
            correction = self._correction(info)
            if correction:  # what it would post instead, right under why
                text.callout("Explainer's version: ", f'**[{correction["severity"]}] {correction["title"]}**\n\n'
                             + correction["body"], BLUE)
                if st["action"] == "recheck":
                    text.add("Re-check with Copilot gives Copilot this version too, to check and use what holds "
                             "up.\n", small, secondary)
                text.add("\n")
            text.markdown(info["text"])
        if recheck.get("status") == "done" and not copilot_last:  # an earlier round
            text.add("\n\nEarlier, " + flow.label({"who": "copilot", "outcome": recheck["outcome"]})[0] + ": ",
                     NSFont.systemFontOfSize_weight_(11, NSFontWeightSemibold), secondary)
            text.add(recheck["reason"] + f' ({recheck["meta"]})', small, secondary)
        if st["action"] == "recheck" and not self.past:
            text.add("\n\nRe-check with Copilot has Copilot's Verification agent check the explainer's concerns, and "
                     "its version if it wrote one, against the code, then keep, correct or drop the comment. It uses AI "
                     "credits.", small, secondary)
        self.pane["text"].textStorage().setAttributedString_(text.text)
        if scroll:
            self.pane["text"].scrollPoint_(NSMakePoint(0, 0))
        self.pane["meta"].setStringValue_(info["meta"])
        # Explain again, or Stop while the explainer works, at the left; the next step at the right, when it's mine
        again, step = self.pane["again"], self.pane["next"]
        explainer_busy = status in ("preparing", "running")
        again.setTitle_("Stop" if explainer_busy else "Explain again")
        again.setEnabled_(status != "preparing")  # nothing to stop until Copilot started
        again.sizeToFit()
        gone = not any(c is d for d in self.comments)  # e.g. a re-check dropped it: nothing left to act on
        copilot_busy = recheck.get("status") in ("preparing", "running")
        # no Explain again while Copilot re-checks: its verdict may change the comment
        again.setHidden_(bool(self.past) or (gone and not explainer_busy) or status is None or copilot_busy
                         or (st["action"] == "explain" and not explainer_busy))
        # the next step when it's mine; while the explainer or the re-check is at work, who it is, greyed out
        step.setHidden_(not (st["action"] or st["kind"] == flow.BUSY))
        step.setEnabled_(bool(st["action"]))
        if st["action"] or st["kind"] == flow.BUSY:
            step.setTitle_(st["title"] or st["text"])
            step.sizeToFit()
            step.setFrameOrigin_(NSMakePoint(self.PANE_W - 20 - step.frame().size.width, 14))

    def _can_edit(self, c):
        """Not while Copilot re-checks the comment: its verdict is about the text it was given, and a correction
        would replace the edit."""
        if not self.actions.get("explanation"):
            return True
        recheck = self.actions["explanation"](c)["recheck"] or {}
        return recheck.get("status") not in ("preparing", "running")

    def _step(self, c=None):
        """Take the comment's next step: explain it (again), or have Copilot re-check it. From the link in its row,
        which also shows it in the pane, or the pane's button."""
        c = c or self.explaining
        if c is None:
            return
        changed = self.explaining is not c
        self.explaining = c
        self.step_error = None
        st = self._state(c, self.actions["explanation"](c))
        if st["action"] == "recheck" and any(d is c for i, d in enumerate(self.comments) if i in self.editing):
            self.step_error = "Save or cancel your edit first: Copilot re-checks the comment as it is now."
            NSBeep()
        elif st["action"] == "recheck":
            self.step_error = self.actions["recheck"](c)
            if self.step_error:
                NSBeep()
        elif st["action"] == "explain":
            self.step_error = self.actions["explain"](c)
            if self.step_error:
                NSBeep()
        self.explanation_changed()
        if changed:
            self.pane["text"].scrollPoint_(NSMakePoint(0, 0))

    def _spent(self):
        """What the explanations and re-checks cost: {"explain": [runs, AI credits], "recheck": [...]}, or {}."""
        return self.actions["spent"]() if self.actions.get("spent") else {}

    def _total(self):
        """The review's AI credits with its explanations' and re-checks'."""
        spent = self._spent()
        return self.aic["total"] + sum(spent.get(kind, [0, 0.0])[1] for kind in ("explain", "recheck"))

    def _subtitle(self):
        """The line under the PR's title."""
        n = len(self.comments)
        count = f'{n} comment{"s" if n != 1 else ""} to push' if n else "Nothing to push"
        if self.past:
            count = self.past["line"]
        tally = ""
        if self.actions.get("explanation") and self.comments:
            tally = flow.counts([self._state(c, self.actions["explanation"](c)) for c in self.comments])
        return (f'by {self.pr["author"]} · {count} · {self._total():.1f} AI credits in total'
                + (" · ⚠︎ new commits since this review" if self.stale else "") + (f" · {tally}" if tally else ""))

    def result_changed(self):
        """A re-check corrected a comment in self.result, or dropped one: show what's
        left, keeping the ticks and the drafts being edited."""
        self._sync()
        self.editors = {}  # their indices are the old ones
        alive = self.result["comments"]
        old = {id(c): i for i, c in enumerate(self.comments)}
        kept = sorted((c for c in self.comments if any(c is d for d in alive)),
                      key=lambda c: copilot_review.SEVERITIES.index(c["severity"]))
        self.picked = [self.picked[old[id(c)]] for c in kept]
        self.editing = {**({None: self.editing[None]} if None in self.editing else {}),
                        **{i: self.editing[old[id(c)]] for i, c in enumerate(kept) if old[id(c)] in self.editing}}
        self.comments = kept
        self.sub.setStringValue_(self._subtitle())
        self.explanation_changed()

    def _again(self):
        c = self.explaining
        if c is None:
            return
        info = self.actions["explanation"](c)
        if (info["recheck"] or {}).get("status") in ("preparing", "running"):
            NSBeep()  # wait for Copilot's verdict: it may change the comment
            return
        if info["status"] == "running":
            self.actions["stop_explain"](c)
        else:
            self.step_error = self.actions["explain"](c)
            if self.step_error:
                NSBeep()
        self.explanation_changed()

    def _edit(self, index):
        if index is None:
            self.editing[None] = {"body": self.summary}
        else:
            c = self.comments[index]
            self.editing[index] = {"severity": c["severity"], "title": c["title"], "body": c["body"]}
        self.focus = index
        self._rebuild()

    def _cancel(self, index):
        self._sync()
        self.editing.pop(index, None)
        self._rebuild()

    def _save(self, index):
        """Keep the draft, unless its text is empty."""
        self._sync()
        draft = self.editing[index]
        body = draft["body"].strip()
        if not body:
            NSBeep()
            return
        if index is None:
            if body != self.summary:
                self.summary = self.result["summary"] = body
                self.result["summary_edited"] = True
        else:
            c = self.comments[index]
            if not self._can_edit(c):  # Copilot's verdict on the old text would replace or drop it
                self.explaining = c
                self.step_error = "Copilot is re-checking this comment: save once its verdict is in."
                NSBeep()
                if self.pane is not None:
                    self._fill_pane(scroll=False)
                return
            new = {"severity": draft["severity"], "title": draft["title"].strip(), "body": body}
            if any(c[k] != v for k, v in new.items()):
                c.update(new, edited=True)
        del self.editing[index]
        self.actions["save"](self.result)
        self._rebuild()

    def _sync(self):
        """The drafts from their fields, before the rows are made again."""
        for index, fields in self.editors.items():
            draft = self.editing.get(index)
            if draft is None:
                continue
            draft["body"] = fields["body"].string()
            if "severity" in fields:
                draft["severity"] = fields["severity"].titleOfSelectedItem()
                draft["title"] = fields["title"].stringValue()

    def _rebuild(self):
        """The rows again, after an edit started or ended, where they were scrolled to."""
        self._sync()
        origin = self.scroll.contentView().bounds().origin
        doc = self._rows()
        self.scroll.setDocumentView_(doc)
        doc.scrollPoint_(origin)
        if self.actions.get("push"):
            self._update_push()
        if self.focus is not False and self.focus in self.editors:
            self.window.makeFirstResponder_(self.editors[self.focus]["body"])
        self.focus = False

    def _toggle(self, index):
        if index is None:
            self.summary_picked = bool(self.summary_box.state())
        else:
            self.picked[index] = bool(self.boxes[index].state())
            self.unticked.discard(self.comments[index]["id"])
            self.chosen.add(self.comments[index]["id"])
        self._update_push()

    def _picked(self):
        return [c for c, picked in zip(self.comments, self.picked) if picked]

    def _update_push(self):
        n = len(self._picked())
        if n and self.summary_picked:
            title = f"Push {n} + summary"
        elif n:
            title = f'Push {n} comment{"s" if n != 1 else ""}'
        else:
            title = "Push the summary" if self.summary_picked else "Push"
        self.push_button.setTitle_(title)
        enabled = (n > 0 or self.summary_picked) and not self.editing and not self.pushing  # save or cancel first
        self.push_button.setEnabled_(enabled)
        self.push_approve_item.setTitle_(title + " and approve" if enabled else "Push and approve")
        self.push_approve_item.setEnabled_(enabled)
        self._layout_right()
        if self.actions.get("hold"):  # kept with the review, for once the window is gone
            self.actions["hold"](
                {str(c["id"]): p for c, p in zip(self.comments, self.picked) if c["id"] in self.chosen},
                self.holds_push(),
                {("summary" if i is None else str(self.comments[i]["id"])): dict(d) for i, d in self.editing.items()})

    def holds_push(self):
        """Whether the review is mine to push, not Push automatically's: an edit I haven't saved, or a comment I
        unticked myself. One the explainer doubts holds it anyway, till it agrees: that's not mine."""
        return bool(self.editing) or any(not p for c, p in zip(self.comments, self.picked) if c["id"] in self.chosen)

    def _layout_right(self):
        x = self.WIDTH - 20
        for button in self.right:
            button.sizeToFit()
            x -= button.frame().size.width
            button.setFrameOrigin_(NSMakePoint(x, 14))
            x -= 8

    @staticmethod
    def _no_reply(followup):
        """An earlier comment of mine that isn't fixed (or wasn't checked) and that nobody answered: in its thread, or
        for a general one, the author in the conversation since. Unknown (older reviews) doesn't count, nor one I've
        replied to from the window: that's marked as such."""
        return followup.get("answered") is False and not followup.get("reopened") \
            and (followup["verdict"] in copilot_review.NOT_FIXED
                                                       or followup["verdict"] is None)

    def _link(self, title, callback, targets, small=False):
        """A borderless button that looks like a link; small: in the size of the comment's details."""
        target = ButtonTarget.alloc().init()
        target.callback = callback
        targets.append(target)
        link = NSButton.buttonWithTitle_target_action_(title, target, "fire:")
        link.setBordered_(False)
        link.setAttributedTitle_(NSAttributedString.alloc().initWithString_attributes_(title, {
            NSFontAttributeName: NSFont.systemFontOfSize_weight_(11, NSFontWeightSemibold) if small
            else NSFont.systemFontOfSize_(13),
            NSForegroundColorAttributeName: NSColor.linkColor(),
        }))
        link.setRefusesFirstResponder_(True)  # no focus ring on it when the window opens
        link.sizeToFit()
        return link

    def _button(self, title, action):
        target = ButtonTarget.alloc().init()
        target.callback = partial(self._fire, action)
        self.targets.append(target)
        button = NSButton.buttonWithTitle_target_action_(title, target, "fire:")
        button.setBezelStyle_(NSBezelStyleRounded)
        return button

    def _return_pressed(self):
        """Return pushes, when Push would."""
        if not self.push_button.isEnabled():
            return False
        self._fire("push")
        return True

    def _push_button(self):
        """Push, as a split button: a click pushes, the arrow at its right has Push and approve."""
        target = ButtonTarget.alloc().init()
        target.callback = partial(self._fire, "push_approve")
        self.targets.append(target)
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)  # _update_push enables it
        self.push_approve_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("Push and approve", "fire:",
                                                                                         "")
        self.push_approve_item.setTarget_(target)
        menu.addItem_(self.push_approve_item)
        target = ButtonTarget.alloc().init()
        target.callback = partial(self._fire, "push")
        self.targets.append(target)
        self.push_button = NSComboButton.comboButtonWithTitle_menu_target_action_("Push", menu, target, "fire:")
        self.push_button.setStyle_(NSComboButtonStyleSplit)
        return self.push_button

    def _fire(self, action):
        if action == "close":
            self.close()
        elif action in ("push", "push_approve"):
            # copies: a re-check that ends meanwhile changes the window's, not what's being posted
            self.actions["push"]([dict(c) for c in self._picked()], self.summary if self.summary_picked else None,
                                 approve=action == "push_approve")
        else:
            self.actions[action]()

    def show(self):
        """Bring the window up, centred on the screen unless it's already showing where I left it."""
        if not self.window.isVisible():
            stats_view.fit_on_screen(self.window)
            self.window.center()
        NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)

    def set_pushing(self, pushing, approve=False):
        """While the comments are posted, and with approve, the approval too: no second click on either, also when
        the rows are made again meanwhile. Afterwards Push is as the ticks and drafts say, and Approve stays off
        once it's approved."""
        self.pushing = pushing
        if pushing:
            self.push_button.setEnabled_(False)
            self.push_approve_item.setEnabled_(False)
            self.push_button.setTitle_("Pushing and approving…" if approve else "Pushing…")
            self.approve_button.setEnabled_(False)
            self._layout_right()
        else:
            self.approve_button.setEnabled_(self.approve_button.title() != "Approved")
            self._update_push()

    def set_approving(self, state):
        """state: "approving", "approved", or None to undo "approving" after a failure."""
        self.approve_button.setEnabled_(state is None)
        self.approve_button.setTitle_({"approving": "Approving…", "approved": "Approved"}.get(state, "Approve"))

    def close(self):
        self.window.close()


# --- Prompt window -------------------------------------------------------------

class PromptWindow:
    """The review prompt and the subagents' instructions, from the files Copilot gets, and the prompt explanations
    get, read-only."""

    WIDTH, HEIGHT = 820, 680

    def __init__(self):
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, self.WIDTH, self.HEIGHT),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable,
            NSBackingStoreBuffered,
            False,
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_("Prompts")
        self.window.setMinSize_(NSMakeSize(520, 360))
        view = self.window.contentView()
        w, h = self.WIDTH, self.HEIGHT
        scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(20, 56, w - 40, h - 76))
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(NSBezelBorder)
        scroll.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        size = scroll.contentSize()
        self.text = NSTextView.alloc().initWithFrame_(NSMakeRect(0, 0, size.width, size.height))
        self.text.setEditable_(False)  # selectable, to copy from
        self.text.setAutoresizingMask_(NSViewWidthSizable)
        self.text.setTextContainerInset_(NSMakeSize(10, 10))
        scroll.setDocumentView_(self.text)
        view.addSubview_(scroll)
        self.target = ButtonTarget.alloc().init()
        self.target.callback = self.window.close
        close = NSButton.buttonWithTitle_target_action_("Close", self.target, "fire:")
        close.setBezelStyle_(NSBezelStyleRounded)
        close.setKeyEquivalent_("\r")
        close.setFrameOrigin_(NSMakePoint(w - 20 - close.frame().size.width, 14))
        close.setAutoresizingMask_(NSViewMinXMargin | NSViewMaxYMargin)
        view.addSubview_(close)

    def update(self, agents):
        """agents: the subagents reviews run; the others are marked off."""
        bold = NSFont.systemFontOfSize_weight_(14, NSFontWeightSemibold)
        small = NSFont.systemFontOfSize_(11)
        mono = NSFont.monospacedSystemFontOfSize_weight_(12, 0)
        text = NSMutableAttributedString.alloc().init()

        def add(s, font, color=None):
            text.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(s, {
                NSFontAttributeName: font, NSForegroundColorAttributeName: color or NSColor.labelColor(),
            }))

        folder = os.path.join(copilot_review.COPILOT_DIR, ".github", "agents")
        sections = [("Review prompt", copilot_review.PROMPT_PATH, None)] + [
            (copilot_review.AGENT_LABELS.get(name.removesuffix(".agent.md"), name) + " subagent",
             os.path.join(folder, name), name.removesuffix(".agent.md"))
            for name in sorted(os.listdir(folder)) if name.endswith(".agent.md")
        ] + [("Explain prompt", explainer.PROMPT_PATH, None),
             ("Re-check prompt", copilot_review.RECHECK_PROMPT_PATH, None)]
        for i, (title, path, agent) in enumerate(sections):
            note = os.path.relpath(path, copilot_review.TOOL_DIR)
            if path == copilot_review.PROMPT_PATH:
                note += ("  ·  {{key}} and {{base}} are filled in for each PR, and the lines of subagents that are "
                         "off in Settings are left out")
            elif path == explainer.PROMPT_PATH:
                note += ("  ·  for Explain in the review window; {{key}} and {{comment}} are filled in for each "
                         "comment, and the {{#recheck}} part only goes in once Copilot's re-check kept the comment")
            elif path == copilot_review.RECHECK_PROMPT_PATH:
                note += ("  ·  for Re-check with Copilot in the review window; the comment and its explanation "
                         "are filled in")
            elif agent not in agents:
                note += "  ·  off in Settings: reviews don't run it"
            add(("\n\n" if i else "") + title + "\n", bold)
            add(note + "\n\n", small, NSColor.secondaryLabelColor())
            with open(path) as f:
                add(f.read().rstrip() + "\n", mono)
        self.text.textStorage().setAttributedString_(text)
        self.text.scrollPoint_(NSMakePoint(0, 0))

    def show(self):
        if not self.window.isVisible():
            stats_view.fit_on_screen(self.window)
            self.window.center()
        NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)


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


def graphql(query, variables, token):
    """The response's data; raises if there is none. Partial data (e.g. a repo not found) is returned as is."""
    req = urllib.request.Request(
        API_URL,
        data=json.dumps({"query": query, "variables": variables}).encode(),
        headers={"Content-Type": "application/json"},
    )
    req.add_unredirected_header("Authorization", f"bearer {token}")  # not to wherever a redirect points
    body = json.loads(copilot_review.read_url(req, timeout=20))
    data = body.get("data")
    if data is None:
        raise RuntimeError("; ".join(e.get("message", "?") for e in body.get("errors", [])) or "empty response")
    return data


def fetch_repo(r, me, token):
    """Open, non-draft PRs of a repo; None if the repo isn't found."""
    prs, after = [], None
    while True:
        data = graphql(QUERY, {"owner": r["owner"], "name": r["repo"], "after": after, "me": me}, token)
        if data.get("repository") is None:
            return None
        page = data["repository"]["pullRequests"]
        prs += [summarize(pr, me) for pr in page["nodes"] if not pr["isDraft"]]
        if not page["pageInfo"]["hasNextPage"]:
            return prs
        after = page["pageInfo"]["endCursor"]


class NoAccess(RuntimeError):
    """GitHub didn't give the PR's repo: it's gone, or I can't read it now, e.g. a lapsed SSO authorization."""


def unreadable_pr(key, error):
    """A stand-in for a PR from "Review a PR…" that the app has never read since it started, e.g. its repo is gone:
    its row says why, and has Remove. Nothing automatic happens to it."""
    owner, name, number = copilot_review.split_key(key)
    return {"number": number, "title": "Can't be read", "url": f"https://github.com/{owner}/{name}/pull/{number}",
            "author": "", "ready": 0, "pushed": 0, "review": None, "threads": (0, 0), "more_threads": False,
            "replied": 0, "requested": False, "error": error}


def fetch_pr(key, me, token):
    """One PR, drafts too; None if it isn't open or is gone from its repo. Raises NoAccess when the repo itself
    can't be read: that may be for a moment."""
    owner, name, number = copilot_review.split_key(key)
    data = graphql(PR_QUERY, {"owner": owner, "name": name, "number": number, "me": me}, token)
    if data.get("repository") is None:
        raise NoAccess(f"{owner}/{name} not found or no access")
    pr = data["repository"].get("pullRequest")
    return summarize(pr, me) if pr and pr["state"] == "OPEN" else None


def replies_only(review):
    """A comment review with no text whose comments all reply in threads: what GitHub makes of a reply, e.g. in
    someone else's thread. It isn't a review of the PR."""
    comments = review.get("comments") or {}
    nodes = comments.get("nodes") or []
    return review["state"] == "COMMENTED" and not (review.get("body") or "").strip() and bool(nodes) \
        and comments.get("totalCount", len(nodes)) == len(nodes) and all(n.get("replyTo") for n in nodes)


def review_state(reviews, decided, dismissed_at):
    """My review state: the last approval, change request or dismissal (decided), which a comment review doesn't
    change, unless it came after the dismissal; else "COMMENTED" if there's a comment review, else None.
    dismissed_at: when my review was last dismissed, None if unknown: then the dismissed review's own time."""
    if decided is None:
        return "COMMENTED" if reviews else None
    if decided["state"] != "DISMISSED":
        return decided["state"]
    since = dismissed_at if dismissed_at is not None else parse_time(decided["submittedAt"])
    later = any(r["state"] == "COMMENTED" and parse_time(r["submittedAt"]) > since for r in reviews)
    return "COMMENTED" if later else "DISMISSED"


def summarize(pr, me):
    submitted = [r for r in pr["reviews"]["nodes"] if r["submittedAt"]]
    reviews = [r for r in submitted if not replies_only(r)]
    if "decided" in pr:
        decided = next((r for r in reversed(pr["decided"]["nodes"]) if r and r["submittedAt"]), None)
    else:
        decided = next((r for r in reversed(reviews) if r["state"] != "COMMENTED"), None)
    dismissed = [parse_time(e["createdAt"]) for e in (pr.get("dismissals") or {}).get("nodes") or []
                 if e and e.get("createdAt")
                 and (((e.get("review") or {}).get("author") or {}).get("login") or "").lower() == me.lower()]
    if not dismissed and decided and decided["state"] == "DISMISSED" and "dismissals" in pr:
        # mine is older than the dismissals fetched, e.g. a repo that dismisses every approval on each push: a
        # comment review after the oldest of those is after mine too; one before it may be, and isn't counted, so
        # the PR rather shows in To review than hides in Reviewed
        dismissed = [min((parse_time(e["createdAt"]) for e in pr["dismissals"].get("nodes") or []
                          if e and e.get("createdAt")), default=math.inf)]
    state = review_state(reviews, decided, max(dismissed, default=None))
    pushes = [c["commit"]["committedDate"] for c in pr["commits"]["nodes"]]
    pushes += [e["createdAt"] for e in pr["pushes"]["nodes"] if e]
    ready = [pr["createdAt"]] + [e["createdAt"] for e in pr["ready"]["nodes"] if e]
    mine = [
        t for t in pr["reviewThreads"]["nodes"]
        if any(((c["author"] or {}).get("login") or "").lower() == me.lower() for c in t["started"]["nodes"])
    ]
    return {
        "number": pr["number"],
        "title": pr["title"],
        "url": pr["url"],
        "author": (pr["author"] or {}).get("login", "ghost"),
        "ready": max(parse_time(t) for t in ready),
        "pushed": max((parse_time(t) for t in pushes), default=0),
        # my review state as GitHub shows it, and when I last reviewed or replied
        "review": {
            "state": state,
            "at": max(parse_time(r["submittedAt"]) for r in submitted + ([decided] if decided else [])),
        } if state else None,
        "threads": (sum(t["isResolved"] for t in mine), len(mine)),  # (resolved, total) of my threads
        # more than the 100 threads fetched: mine may be among the others
        "more_threads": bool((pr["reviewThreads"].get("pageInfo") or {}).get("hasNextPage")),
        "replied": max((parse_time(c["createdAt"]) for t in mine for c in t["latest"]["nodes"]), default=0),
        "requested": any(
            ((n["requestedReviewer"] or {}).get("login") or "").lower() == me.lower()
            for n in pr["reviewRequests"]["nodes"]
        ),
    }


def parse_time(s):
    return datetime.fromisoformat(s).timestamp()


def http_error_text(e):
    """e.g. "HTTP 422 Unprocessable Entity: <GitHub's reasons>"."""
    try:
        body = json.load(e)
    except (ValueError, TypeError, OSError):
        body = {}
    message = body.get("message") or e.reason if isinstance(body, dict) else e.reason
    errors = body.get("errors") if isinstance(body, dict) else None
    reasons = [err if isinstance(err, str) else err.get("message") or json.dumps(err) for err in errors or []]
    return f"HTTP {e.code} {message}" + (f": {'; '.join(reasons)}" if reasons else "")


def ours(pid, marker):
    """Whether a run that was running when the app quit is still that run: see copilot_review.started_as."""
    return copilot_review.started_as(pid, marker)


def github_url(url):
    """Whether url is a GitHub page, for the links a review's result gives: Copilot writes those."""
    return isinstance(url, str) and url.startswith("https://github.com/")


def repo_key(r):
    return f'{r["owner"]}/{r["repo"]}'


def parse_repo(text):
    """A repo URL (any page in it) or owner/repo; None if it isn't one."""
    match = REPO_RE.match(text.strip())
    return match and {"owner": match.group(1), "repo": match.group(2)}


def parse_pr(text):
    """A PR URL (any page of it) or owner/repo#123, as "owner/repo#123"; None if it isn't one."""
    match = PR_RE.match(text.strip())
    return match and f"{match.group(1)}/{match.group(2)}#{int(match.group(3))}"


def parse_logins(text):
    """GitHub logins separated by commas or whitespace, with or without @."""
    return list(dict.fromkeys(login.lstrip("@") for login in re.split(r"[\s,]+", text) if login.lstrip("@")))


def parse_minutes(text, minimum):
    """A number of minutes, at least minimum, as an int when it's whole; raises ValueError."""
    minutes = float(text.strip())
    if not (math.isfinite(minutes) and minutes >= minimum):
        raise ValueError(text)
    return int(minutes) if minutes.is_integer() else minutes


def parse_budget(text):
    """AI credits a month: None (no limit) for an empty text, else a positive number; raises ValueError."""
    if not text.strip():
        return None
    credits = float(text.strip())
    if not (math.isfinite(credits) and credits > 0):
        raise ValueError(text)
    return int(credits) if credits.is_integer() else credits


def same_login(login):
    # GraphQL drops the [bot] suffix that the REST API and the web UI show
    return login.lower().removesuffix("[bot]")


AUTHOR_FILTERS = ["none", "allow", "block"]  # which list is in use: picked in Settings; both keep their logins


def author_filter(config):
    """The list in use. A config from before the choice uses the one with logins, as the app did then."""
    if config.get("author_filter") in AUTHOR_FILTERS:
        return config["author_filter"]
    return "allow" if config.get("allow") else "block" if config.get("block") else "none"


def author_ok(author, config):
    """Whether the list in use lets the author's PRs into To review. An empty allow list lets everyone's in."""
    mode, login = author_filter(config), same_login(author)
    if mode == "allow":
        allow = {same_login(a) for a in config["allow"]}
        return not allow or login in allow
    if mode == "block":
        return login not in {same_login(a) for a in config["block"]}
    return True


def find_repo(repos, key):
    """The tracked repo "owner/repo" (any case), or None."""
    return next((r for r in repos if repo_key(r).lower() == key.lower()), None)


def repo_admins(config, key):
    """The admins (tech lead and architects) of the repo of "owner/repo#123"; [] if it isn't tracked."""
    return (find_repo(config["repos"], key.split("#")[0]) or {}).get("admins", [])


def add_logins(logins, changes):
    have = {same_login(a) for a in logins}
    return logins + [a for a in changes if same_login(a) not in have]


def remove_logins(logins, changes):
    gone = {same_login(a) for a in changes}
    return [a for a in logins if same_login(a) not in gone]


def last_activity(pr):
    """When the PR was marked ready for review, last pushed to, or last replied to in my threads."""
    return max(pr["ready"], pr["pushed"], pr["replied"])


def back_to_review(pr):
    """Why a PR I reviewed is back in To review, or None: my review was requested again or dismissed (e.g. a repo
    that dismisses approvals on a new push), or all the threads I started are resolved and something happened since
    my last review (new commits, or replies in them)."""
    review = pr["review"]
    if not review:
        return None
    if pr["requested"]:
        return "review re-requested"  # GitHub drops you from the requests when you submit a review
    if review["state"] == "DISMISSED":
        return "review dismissed"
    resolved, total = pr["threads"]
    if pr.get("more_threads"):
        return None  # some of my threads may not be among the ones fetched
    if review["state"] != "APPROVED" and total and resolved == total and max(pr["pushed"], pr["replied"]) > review["at"]:
        return "comments resolved"
    return None


def submit_review(pr, state, at):
    """Update pr as if I had just submitted a review ("APPROVED" or "COMMENTED") at that time, the way summarize()
    sees it on the next poll."""
    old = (pr["review"] or {}).get("state")
    if state == "COMMENTED" and old not in (None, "COMMENTED", "DISMISSED"):
        state = old  # a comment review doesn't override an approval or a change request
    pr["review"] = {"state": state, "at": at}
    pr["requested"] = False  # GitHub drops you from the requests when you submit a review


def has_review(pr, state, at):
    """Whether GitHub's data on pr has the review I submitted at that time. Right after it's submitted, GitHub can
    still return the PR without it, or with my review still requested."""
    review = pr["review"]
    return bool(review) and review["state"] == state and review["at"] >= at - CLOCK_SKEW and not pr["requested"]


def new_commits(pr, job):
    """Whether the PR got commits after its Copilot review started: the review is of an older head."""
    return pr["pushed"] > job["started"]


def duration(seconds):
    minutes = max(0, int(seconds // 60))
    if minutes < 60:
        return f"{minutes}m"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}h"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours}h" if days < 7 and hours else f"{days}d"


def notify(title, message, on_click=None):
    """A notification, or with on_click, a banner of the app's own that runs it when clicked: clicking an osascript
    notification only opens Script Editor."""
    if on_click is None:
        notify_osascript(title, message)
    else:
        banner.show(title, message, on_click)


def notify_osascript(title, message):
    subprocess.Popen([
        "osascript",
        "-e", "on run argv",
        "-e", 'display notification (item 2 of argv) with title (item 1 of argv) sound name "Glass"',
        "-e", "end run",
        title, message,
    ])


# --- Config and state ----------------------------------------------------------

def state_path():
    # next to the config, so pointing CONFIG_PATH at a scratch file moves both
    return os.path.join(os.path.dirname(CONFIG_PATH), "state.json")


def lock_instance():
    """Hold the config folder's lock while the app runs; None if another instance holds it.
    Two instances would start the same automatic reviews in the same folder and delete each other's results."""
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    f = open(os.path.join(os.path.dirname(CONFIG_PATH), "instance.lock"), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    return f  # the lock lasts as long as the file stays open


def review_dir(key):
    """Where a Copilot review keeps the PR's context, its checkout and its result."""
    return os.path.join(os.path.dirname(CONFIG_PATH), "reviews", re.sub(r"[/#]", "__", key))


def history_path():
    return os.path.join(os.path.dirname(CONFIG_PATH), "history.jsonl")


def clones_dir():
    return os.path.join(os.path.dirname(CONFIG_PATH), "clones")


def past_reviews_dir():
    return os.path.join(os.path.dirname(CONFIG_PATH), "past-reviews")


def load_config():
    """Raises ValueError if the file isn't a valid config."""
    try:
        with open(CONFIG_PATH) as f:
            config = json.load(f)
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict) or not isinstance(config.setdefault("repos", []), list):
        raise ValueError('expected an object with a "repos" list')
    for r in config["repos"]:
        if not (isinstance(r, dict) and isinstance(r.get("owner"), str) and isinstance(r.get("repo"), str)):
            raise ValueError(f"invalid repo entry: {json.dumps(r)}")
        admins = r.get("admins", [])
        if not (isinstance(admins, list) and all(isinstance(a, str) for a in admins)):
            raise ValueError(f'"admins" of {repo_key(r)} must be a list of GitHub logins')
    for name in ("allow", "block"):
        logins = config.setdefault(name, [])
        if not (isinstance(logins, list) and all(isinstance(a, str) for a in logins)):
            raise ValueError(f'"{name}" must be a list of GitHub logins')
    config["author_filter"] = author_filter(config)
    def number(value, minimum):  # JSON has NaN and Infinity too
        return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value) \
            and value >= minimum

    budget = config.get("monthly_budget")
    if budget is not None and not (number(budget, 0) and budget > 0):
        del config["monthly_budget"]  # AI credits per calendar month; no limit without it
    if "copilot_max_ai_credits" in config:  # a cap per review, hand-edited: Copilot refuses one below 30
        cap = config["copilot_max_ai_credits"]
        if not number(cap, -math.inf):
            raise ValueError('"copilot_max_ai_credits" must be a number of AI credits, 30 or more')
        config["copilot_max_ai_credits"] = max(cap, 30)  # a lower one still caps, at the least Copilot takes
    if not number(config.get("poll_minutes"), 1):
        config["poll_minutes"] = DEFAULT_POLL_MINUTES
    # "since": when auto-review was switched on; PRs whose wait was over by then aren't reviewed automatically
    automation = config.get("automation") if isinstance(config.get("automation"), dict) else {}
    automation = {**AUTOMATION_DEFAULTS, **automation}
    if not number(automation["wait_minutes"], 0):
        automation["wait_minutes"] = AUTOMATION_DEFAULTS["wait_minutes"]
    for name in ("review", "push", "approve", "explain", "recheck"):
        automation[name] = automation[name] is True
    # an automatic push needs the comments settled first: explained, and re-checked where the explainer disagrees
    automation["push"] = automation["push"] and automation["explain"] and automation["recheck"]
    config["automation"] = automation
    for name in ("copilot_model", "explain_model"):
        model = config.get(name)
        if not (isinstance(model, str) and model.strip()):
            config.pop(name, None)  # Copilot's default
    for name in ("claude_model", "claude_effort", "claude_context", "claude_account"):
        config.pop(name, None)  # from when Claude Code explained the comments
    # the checks' colours that differ from AGENT_COLORS, "#RRGGBB"
    colors = config.get("copilot_agent_colors")
    config["copilot_agent_colors"] = {name: value for name, value in colors.items()
                                      if name in AGENT_COLORS and isinstance(value, str) and HEX_RE.match(value)} \
        if isinstance(colors, dict) else {}
    for name, default in REVIEW_DEFAULTS.items():
        if config.get(name) not in REVIEW_CHOICES[name]:
            config[name] = default
    # the subagents that reviews skip; listing the ones off keeps a new subagent on. At least one check runs.
    off = config.get("copilot_agents_off")
    off = [a for a in copilot_review.SUBAGENTS if a in off] if isinstance(off, list) else []
    config["copilot_agents_off"] = off if not set(copilot_review.CHECKERS) <= set(off) else []
    return config


def review_agents(config):
    """The subagents that reviews run."""
    return [a for a in copilot_review.SUBAGENTS if a not in config["copilot_agents_off"]]


def load_state():
    """What the app remembers between runs; starts over if the file is missing or broken."""
    try:
        with open(state_path()) as f:
            state = json.load(f)
    except (FileNotFoundError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    return {
        "known": state.get("known") if isinstance(state.get("known"), dict) else {},  # repo -> PR numbers seen
        "ignored": state.get("ignored") if isinstance(state.get("ignored"), list) else [],  # "owner/repo#123"
        # PRs reviewed from "Review a PR…" that the tracked repos don't list: other repos, drafts, my own, filtered
        "custom": state.get("custom") if isinstance(state.get("custom"), list) else [],
        # key -> Copilot review: {"status": preparing|running|done|failed, "session", "started", "pid", "head",
        #                         "model", "effort", "context", "comments", "credits", "error",
        #                         "explains": {comment id: an explanation, see PRReviewerApp.explain}}
        "reviews": state.get("reviews") if isinstance(state.get("reviews"), dict) else {},
        # key -> the PR's last activity when its last review started: no automatic review without anything new
        "reviewed_activity": state.get("reviewed_activity") if isinstance(state.get("reviewed_activity"), dict) else {},
    }


def write_json(path, data):
    # write-then-rename, so nobody reads a half-written file
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def save_config(config):
    write_json(CONFIG_PATH, config)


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

def suggested_comment(correction):
    """The explainer's version of a comment, as the part of its explanation a re-check gets. The explanation's text
    doesn't have it: see explainer.split_correction."""
    if not correction:
        return ""
    return (f'\n\n<suggested-comment>\nLevel: {correction["severity"]}\nTitle: {correction["title"]}\n\n'
            f'{correction["body"]}\n</suggested-comment>')


class PRReviewerApp(rumps.App):
    def __init__(self):
        super().__init__("PR Reviewer", title="", quit_button=None)
        # Menu bar only: no Dock icon.
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        # why config.json can't be read, if it can't: nothing is saved over it till it's fixed
        self.config_error = None
        try:
            self.config = load_config()
        except ValueError as e:
            self.config_error = str(e)
            self.config = {"repos": [], "allow": [], "block": [], "automation": dict(AUTOMATION_DEFAULTS),
                           "poll_minutes": DEFAULT_POLL_MINUTES, **REVIEW_DEFAULTS,
                           "copilot_agents_off": [], "copilot_agent_colors": {}, "author_filter": "none"}
        self.config_mtime = config_mtime()
        self.state = load_state()
        for key, job in self.state["reviews"].items():
            if job.get("status") == "preparing":  # the app quit before Copilot started
                job.update(status="failed", error="Interrupted: the app quit while preparing the review")
            elif job.get("status") == "running" and not ours(job.get("pid"), job.get("session")):
                job["pid"] = None  # it ended while the app was quit, and its pid is someone else's now
            for entries in (job.get("explains", {}), job.get("rechecks", {})):
                for entry in entries.values():
                    if entry["status"] == "running" and not ours(entry.get("pid"), entry.get("session")):
                        entry["pid"] = None  # it ended while the app was quit
                    if entry["status"] == "preparing":  # the app quit before Copilot started
                        entry.update(status="failed", error="Interrupted: the app quit before it started.",
                                     finished=time.time())
                    elif entry["status"] == "running":  # it reads the checkout until _check_explains() sees it end
                        explainer.adopt_checkout(review_dir(key))
            if "spent" not in job:  # from before every run was counted: the latest one of each comment, at least
                job["spent"] = {kind: [len(done), round(sum(e.get("credits") or 0 for e in done), 3)]
                                for kind, entries in (("explain", job.get("explains", {})),
                                                      ("recheck", job.get("rechecks", {})))
                                for done in [[e for e in entries.values() if e["status"] in ("done", "failed")]]}
        self.procs = {}  # key -> Popen of the reviews started by this run
        self.explain_procs = {}  # (key, comment id) -> Popen of the explanations started by this run
        self.recheck_procs = {}  # (key, comment id) -> Popen of the re-checks started by this run
        self.explain_texts = {}  # (key, session, comment id) -> explainer.read(), once read
        self.auto_busy = set()  # keys with an automatic push or approval in flight
        self.approving = set()  # keys approved with a row's Approve button, in flight
        self.pushing = set()  # keys whose review window's push is in flight
        self.opening = set()  # keys whose review window is being made
        self.automated_at = 0
        self.started_at = time.time()
        self.models = []  # what Copilot CLI offers, for Settings; fetched when Settings opens
        self.windows = {}  # key -> ReviewWindow
        self.info = {}  # repo key -> {"prs": [summarize() dicts]} or {"error": text}
        self.custom_prs = {}  # key -> summarize() of a PR in state["custom"], once fetched
        self.back = set()  # keys of reviewed PRs that are back in To review
        self.submitted = {}  # key -> (state, time) of a review I just submitted, till GitHub's data has it
        self.token = self.login = None
        self.busy = False
        self.error = None
        self.updated_at = None
        self.next_poll_at = 0
        self.rendered_minute = None
        self.menu_structure = None
        self.rows = {}  # "owner/repo#123" -> PRRowView
        self.approved_items = {}  # "owner/repo#123" -> MenuItem in the Approved submenu
        self.repo_items = {}  # repo key -> MenuItem
        self.stats_item = self.settings_item = self.status_item = None
        self.month_spent = 0.0
        self.stats_window = self.prompt_window = self.settings_window = self.past_window = None
        self.past_review_windows = {}  # session -> ReviewWindow
        self.timer = rumps.Timer(self.tick, 1)
        rumps.events.before_start.register(self._on_start)

    @property
    def repos(self):
        return self.config["repos"]

    def _on_start(self):
        install_edit_menu()
        # Not with no config.json: a file missing for a moment, or deleted to start over, would take every review,
        # ignored PR and clone along. The first save writes one, and the next start tidies up.
        if not self.config_error and os.path.exists(CONFIG_PATH):
            self._forget_clones()
            self._forget_untracked()  # e.g. repos `pr_reviewer.py remove` took out while the app was quit
        self._render()
        self.timer.start()
        # keep ticking while the menu is open, so the countdown stays live
        NSRunLoop.currentRunLoop().addTimer_forMode_(self.timer._nstimer, NSRunLoopCommonModes)

    # config and state

    def _config_locked(self):
        """Before a setting changes: config.json again, in case it was edited. While it can't be read, says so and
        returns why, and the setting stays as it is: a change that can't be saved mustn't take effect either, e.g.
        Stop tracking dropping a repo's reviews for good."""
        self._check_config()
        if not self.config_error:
            return None
        rumps.alert("Settings aren't changed", f"{CONFIG_PATH} can't be read: {self.config_error}\n\n"
                    "Fix it, or delete it to start over, and the app picks it up.")
        return f"Not changed: {os.path.basename(CONFIG_PATH)} can't be read."

    def _save_config(self):
        """Save the config, unless config.json couldn't be read: that would write over what's in it."""
        if self.config_error:
            rumps.alert("Settings aren't saved", f"{CONFIG_PATH} can't be read: {self.config_error}\n\n"
                        "Fix it, or delete it to start over, and the app picks it up.")
            return
        save_config(self.config)
        self.config_mtime = config_mtime()

    def _save_state(self):
        write_json(state_path(), self.state)

    def _check_config(self):
        """Pick up edits made outside the app, e.g. by `pr_reviewer.py add`."""
        mtime = config_mtime()
        if mtime == self.config_mtime:
            return
        if mtime is None and not self.config_error:
            return  # gone for a moment, e.g. an editor saving it: keep what we have, and the next save writes it
        self.config_mtime = mtime
        try:
            config = load_config()
        except ValueError as e:
            self.config_error = str(e)  # broken hand edit: keep what we have, and don't save over it
            self._render()
            return
        self.config_error = None
        before = {repo_key(r) for r in self.repos}
        self.config = config
        if {repo_key(r) for r in self.repos} - before:
            self.next_poll_at = 0  # fetch new repos on the next tick
        self._forget_untracked()
        self._render()

    def _forget_clones(self):
        """Delete the clones of repos that nothing uses any more: not tracked, no PR from "Review a PR…" and no
        review. At start, before any review runs: a review dropped since may still be reading its clone."""
        used = {repo_key(r).lower() for r in self.repos}
        used |= {k.split("#")[0].lower() for k in list(self.state["reviews"]) + self.state["custom"]}
        root = clones_dir()
        for owner in os.listdir(root) if os.path.isdir(root) else []:
            for name in os.listdir(os.path.join(root, owner)) if os.path.isdir(os.path.join(root, owner)) else []:
                if f"{owner}/{name}".lower() not in used:
                    threading.Thread(target=shutil.rmtree, args=(os.path.join(root, owner, name), True),
                                     daemon=True).start()

    def _forget_untracked(self):
        keys = {repo_key(r) for r in self.repos}
        custom = set(self.state["custom"])
        self.info = {k: v for k, v in self.info.items() if k in keys}
        self.back = {k for k in self.back if k.split("#")[0] in keys or k in custom}
        self.state["known"] = {k: v for k, v in self.state["known"].items() if k in keys}
        self.state["ignored"] = [k for k in self.state["ignored"] if k.split("#")[0] in keys]
        self.state["reviewed_activity"] = {
            k: v for k, v in self.state["reviewed_activity"].items() if k.split("#")[0] in keys or k in custom
        }
        for key in [k for k in self.state["reviews"] if k.split("#")[0] not in keys and k not in custom]:
            self._drop_review(key)
        self._save_state()

    # polling

    def tick(self, _):
        self._check_config()
        self._check_reviews()
        self._check_explains()
        self._check_rechecks()
        for window in self.windows.values():
            window.tick()
        now = time.time()
        if now - self.automated_at >= 20:
            self.automated_at = now
            self._automate()
        if now >= self.next_poll_at:
            self.poll()
        if int(now // 60) != self.rendered_minute:
            self._render()  # the times shown in the menu grow
        else:
            self._render_status()

    def poll(self, _=None):
        if self.busy or not (self.repos or self.state["custom"]):
            return
        self.busy = True
        self.next_poll_at = time.time() + self.config["poll_minutes"] * 60
        snapshot = list(self.repos)
        threading.Thread(target=self._poll_worker, args=(snapshot, list(self.state["custom"])), daemon=True).start()

    def _poll_worker(self, snapshot, custom=()):
        """Each repo and each PR from "Review a PR…" on its own: one that can't be read shows its error, and the
        others are still fetched. Signing in, or GitHub refusing the token, stops the poll."""
        results, custom_results, error, broken = {}, {}, None, []

        def fetch(what, item):
            try:
                return what(item, self.login, self.token), None
            except NoAccess as e:  # the PR's repo is gone, or I can't read it: its row says so, as a repo's does
                return None, str(e)
            except urllib.error.HTTPError as e:
                if e.code == 401:
                    raise
                failed = http_error_text(e)
            except Exception as e:
                failed = str(e)
            broken.append((repo_key(item) if isinstance(item, dict) else item, failed))
            return None, failed

        try:
            self._sign_in()
            for r in snapshot:
                prs, failed = fetch(fetch_repo, r)
                results[repo_key(r)] = {"error": failed} if failed else \
                    {"error": "Not found or no access"} if prs is None else {"prs": prs}
            for key in custom:
                pr, failed = fetch(fetch_pr, key)
                custom_results[key] = {"error": failed} if failed else pr
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self.token = None  # refetch from gh next time
            error = http_error_text(e)
        except Exception as e:
            error = str(e)
        if not error and broken:  # the status line says so too, and the poll is retried soon
            error = f"{broken[0][0]}: {broken[0][1]}" if len(broken) == 1 else \
                "Couldn't read " + ", ".join(k for k, _ in broken)
        AppHelper.callAfter(self._apply, results, error, custom_results)

    def _sign_in(self):
        """Get the token and my login, if they aren't there yet. On a background thread: it runs gh. Both or
        neither: a poll without my login would fail until the app restarts."""
        if not (self.token and self.login):
            token = gh_token()
            login = graphql("{ viewer { login } }", {}, token)["viewer"]["login"]
            self.token, self.login = token, login

    def _apply(self, results, error, custom=None):
        """custom: key -> the PR of a key in state["custom"], None once it's merged, closed or gone, or {"error"}
        when it couldn't be read: it stays as it was."""
        self.busy = False
        self.error = error
        if error:
            self.next_poll_at = time.time() + RETRY_SECONDS
        else:
            self.updated_at = time.strftime("%H:%M")
        current = {repo_key(r) for r in self.repos}
        results = {k: v for k, v in results.items() if k in current}
        # a repo that can't be read keeps the PRs it had, with its error
        results = {k: dict(v, prs=self.info[k]["prs"]) if "error" in v and "prs" in self.info.get(k, {}) else v
                   for k, v in results.items()}
        # no notifications for what was already there when a repo was added (or the app started)
        first_seen = {k for k, v in results.items() if "error" not in v and k not in self.state["known"]}
        first_polled = {k for k in results if "prs" not in self.info.get(k, {})}
        self.info.update(results)

        new = []
        for rk, result in results.items():
            if "error" in result:
                continue
            numbers = sorted(pr["number"] for pr in result["prs"])
            if rk not in first_seen:
                known = set(self.state["known"][rk])
                new += [f"{rk}#{n}" for n in numbers if n not in known]
            self.state["known"][rk] = numbers
            # forget merged and closed PRs (and ones turned back into drafts)
            still_open = {f"{rk}#{n}" for n in numbers}
            self.state["ignored"] = [k for k in self.state["ignored"] if k.split("#")[0] != rk or k in still_open]
            self.state["reviewed_activity"] = {
                k: v for k, v in self.state["reviewed_activity"].items() if k.split("#")[0] != rk or k in still_open
            }
            for key in [k for k in self.state["reviews"] if k.split("#")[0] == rk and k not in still_open
                        and k not in self.state["custom"]]:  # those go by their own result: e.g. a draft
                self._drop_review(key)
        quiet = set(first_polled)
        for key, pr in (custom or {}).items():
            if key not in self.state["custom"]:
                continue  # removed meanwhile
            if pr is None:
                self._forget_custom(key)
            elif "error" not in pr:
                if key not in self.custom_prs or self.custom_prs[key].get("error"):
                    quiet.add(key)  # what was already there when the app started: no notification
                self.custom_prs[key] = pr
            elif key not in self.custom_prs or self.custom_prs[key].get("error"):
                self.custom_prs[key] = unreadable_pr(key, pr["error"])  # a row with the error, and Remove
        # a review I submitted, till GitHub's data has it
        tracked = self._tracked()
        for k, (state, at) in list(self.submitted.items()):
            pr = tracked.get(k)
            if time.time() - at > SUBMITTED_SECONDS or (pr and has_review(pr, state, at)):
                del self.submitted[k]
            elif pr:
                submit_review(pr, state, at)
        self._save_state()

        to_review = self._groups()[0]
        tracked = self._tracked()
        fresh = [k for k in new if k in to_review]
        if len(fresh) == 1:
            pr = tracked[fresh[0]]
            notify(f"New PR to review: {fresh[0]}", f'{pr["title"]} · {pr["author"]}')
        elif fresh:
            notify(f"{len(fresh)} new PRs to review", ", ".join(fresh))
        self._notify_back(quiet=quiet)
        self._automate()
        self._render()

    # groups

    def _tracked(self):
        """Every open, non-draft PR of the tracked repos, and the ones reviewed from "Review a PR…", keyed by
        "owner/repo#123"."""
        listed = {f'{k}#{pr["number"]}': pr for k, info in self.info.items() for pr in info.get("prs", [])}
        return {**listed, **self.custom_prs}

    def _groups(self):
        """(to review, reviewed, ignored, approved), each {key: PR} in menu order.

        Reviewed: PRs I submitted a review for, whoever the author is, waiting on the author. The Review button
        alone doesn't count.
        Approved: the ones I approved.
        To review: PRs waiting on me. Those I reviewed come back when back_to_review() says so, e.g. my approval
        was dismissed.
        To review / ignored: the rest, by authors that pass the allow and block lists. My own PRs are in none.
        PRs reviewed from "Review a PR…" are in To review whoever wrote them, while their Copilot review lasts and
        until I review them on GitHub.
        PRs by authors the lists leave out (_outside()), e.g. after switching lists, are listed as those are: in
        To review while their Copilot review lasts, else only once I've reviewed them, until I remove them.
        """
        to_review, reviewed, ignored, approved = [], [], [], []
        for key, pr in self._tracked().items():
            custom = key in self.state["custom"]
            if self._mine(pr) and not custom:
                continue
            outside = self._outside(key, pr)
            if outside and key in self.state["ignored"]:
                continue  # removed
            if back_to_review(pr) or ((custom or outside) and key in self.state["reviews"]):
                to_review.append((key, pr))
            elif pr["review"] and pr["review"]["state"] == "APPROVED":
                approved.append((key, pr))
            elif pr["review"]:
                reviewed.append((key, pr))
            elif custom:
                to_review.append((key, pr))
            elif outside:
                continue
            elif key in self.state["ignored"]:
                ignored.append((key, pr))
            else:
                to_review.append((key, pr))
        # the ones back from Reviewed first, then the newest ready for review
        to_review.sort(key=lambda item: (not back_to_review(item[1]), -item[1]["ready"]))
        ignored.sort(key=lambda item: -item[1]["ready"])
        reviewed.sort(key=lambda item: -item[1]["review"]["at"])
        approved.sort(key=lambda item: -item[1]["review"]["at"])
        return dict(to_review), dict(reviewed), dict(ignored), dict(approved)

    def _submitted(self, key, state):
        """I submitted a review: move the PR to its group now, not once the poll that follows is in."""
        now = time.time()
        pr = self._tracked().get(key)
        if pr:
            submit_review(pr, state, now)
            state = pr["review"]["state"]  # e.g. still approved, after comments pushed right after approving
        self.submitted[key] = (state, now)

    def _mine(self, pr):
        return bool(self.login) and same_login(pr["author"]) == same_login(self.login)

    def _outside(self, key, pr):
        """A listed PR whose author the list in use leaves out. Its row has Remove, as a PR from "Review a PR…"
        does."""
        return key not in self.state["custom"] and not self._mine(pr) and not author_ok(pr["author"], self.config)

    def _notify_back(self, quiet=()):
        """Notify about PRs I reviewed that are back in To review. quiet: repos, and PRs from "Review a PR…",
        fetched for the first time since the app started."""
        to_review = self._groups()[0]
        back = {key: back_to_review(pr) for key, pr in to_review.items()}
        back = {key: why for key, why in back.items() if why}
        new = sorted(k for k in back.keys() - self.back if k.split("#")[0] not in quiet and k not in quiet)
        self.back = set(back)
        if len(new) == 1:
            notify(f"Back to review: {new[0]} ({back[new[0]]})", to_review[new[0]]["title"])
        elif new:
            notify(f"{len(new)} PRs are back to review", ", ".join(new))

    # rendering

    def _month_spent(self):
        """AI credits spent on reviews this calendar month: the finished ones, and the running ones so far."""
        finished = history.spending(history.load(history_path()))[2][1]
        running = sum(copilot_review.credits_so_far(job["session"]) or 0
                      for job in self.state["reviews"].values() if job["status"] == "running")
        running += sum(copilot_review.credits_so_far(entry["session"]) or 0
                       for job in self.state["reviews"].values()
                       for entry in [*job.get("rechecks", {}).values(), *job.get("explains", {}).values()]
                       if entry["status"] == "running" and entry.get("session"))
        return finished + running

    def _spending_summary(self):
        """The statistics item's second line, as [(text, rgb or None)]: today, this week and this month, and the
        budget if there is one. The share of the budget is green, amber from 80% and red once it's used up."""
        spent = history.spending(history.load(history_path()))
        running = self.month_spent - spent[2][1]  # what running reviews have spent so far: they started recently
        text = (f"Today {spent[0][1] + running:.1f} · this week {spent[1][1] + running:.1f} · "
                f"this month {self.month_spent:.1f}")
        share = self._budget_share()
        if share is None:
            return [(text + " AIC", None)]
        budget = self.config["monthly_budget"]
        if share[1] == RED:
            return [("⚠︎ Over budget", RED), (f" · {text} of {budget:g} AIC", None)]
        return ([("⚠︎ ", AMBER)] if share[1] == AMBER else []) + [(f"{text} of {budget:g} AIC (", None), share, (")", None)]

    def _budget_share(self):
        """(percentage, rgb) of the monthly budget used: green, amber from 80%, red once it's used up. None without
        a budget."""
        budget = self.config.get("monthly_budget")
        if budget is None:
            return None
        fraction = self.month_spent / budget
        return f"{fraction:.0%}", RED if fraction >= 1 else AMBER if fraction >= 0.8 else GREEN

    def _over_budget(self):
        budget = self.config.get("monthly_budget")
        return budget is not None and self._month_spent() >= budget

    def _render(self):
        self.rendered_minute = int(time.time() // 60)
        self.month_spent = self._month_spent()
        to_review, reviewed, ignored, approved = self._groups()
        self._render_title(sum(not pr.get("error") for pr in to_review.values()))  # the PRs waiting on me
        self._render_menu(to_review, reviewed, ignored, approved)
        if self.settings_window is not None and self.settings_window.window.isVisible():
            self._update_settings(to_review)

    def _render_title(self, count):
        font = NSFont.menuBarFontOfSize_(0)
        attrs = {NSFontAttributeName: font}
        title = NSMutableAttributedString.alloc().init()

        def text(s):
            title.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(s, attrs))

        icon = glasses_image(font, ORANGE if count else None)
        size = icon.size()
        attachment = NSTextAttachment.alloc().init()
        attachment.setImage_(icon)
        attachment.setBounds_(NSMakeRect(0, (font.capHeight() - size.height) / 2, size.width, size.height))
        title.appendAttributedString_(NSAttributedString.attributedStringWithAttachment_(attachment))
        if count:
            text(f" {count}")
        if self.error or self.config_error:
            text(" ⚠︎")
        self._nsapp.nsstatusitem.button().setAttributedTitle_(title)

    def _render_menu(self, to_review, reviewed, ignored, approved):
        tracked = self._tracked()
        # To approve: the PRs in To review whose Copilot review is done, waiting for me to push or approve
        done = {key for key in to_review if self.state["reviews"].get(key, {}).get("status") == "done"}
        structure = (
            [key for key in to_review if key not in done],
            [key for key in to_review if key in done],
            [key for key in to_review if back_to_review(tracked[key])],  # back from Reviewed: Approve, not Ignore
            [key for key in [*to_review, *reviewed]  # Remove, not Ignore
             if key in self.state["custom"] or self._outside(key, tracked[key])],
            list(reviewed),
            list(ignored),
            list(approved),
            [(repo_key(r), "error" in self.info.get(repo_key(r), {})) for r in self.repos],
        )
        if structure != self.menu_structure:
            self.menu_structure = structure
            self._build_menu()
        now = time.time()
        tracked = self._tracked()
        for key, row in self.rows.items():
            self._fill_row(row, key, tracked[key], key in reviewed, now)
        for key, item in self.approved_items.items():
            item._menuitem.setSubtitle_(f'{tracked[key]["author"]} · approved {duration(now - tracked[key]["review"]["at"])} ago')
        for rk, item in self.repo_items.items():
            self._fill_repo_item(item, rk, to_review)
        self.stats_item._menuitem.setAttributedTitle_(subtitled("Review statistics…", self._spending_summary()))
        self._render_status()

    def _build_menu(self):
        # rumps registers every MenuItem in a class-level dict and clear() doesn't drop them
        self._forget_items(self.menu)
        self.menu.clear()
        to_review, to_approve, back, removable, reviewed, ignored, approved, repos = self.menu_structure
        self.rows = {}
        items = []

        def rows(keys, buttons, back=()):
            def row(key):
                # it's been reviewed: no ignoring, but approving once my comments are addressed
                if key in back:
                    own = [buttons[0], ("Approve", self.approve)]
                elif key in removable:
                    own = [buttons[0]]
                else:
                    own = buttons
                if key in removable:  # after Approve on a back row
                    own = own + [("Remove", self.remove)]
                item = pr_row_item(key, partial(self._open_pr, key), [
                    (title, partial(callback, key)) for title, callback in own
                ], partial(self._open_on_github, key))
                self.rows[key] = item._menuitem.view()
                return item

            items.extend(row(key) for key in keys[:MAX_LISTED])
            if len(keys) > MAX_LISTED:
                more = rumps.MenuItem(f"{len(keys) - MAX_LISTED} more")
                more.update([row(key) for key in keys[MAX_LISTED:]])
                items.append(more)
            items.append(None)

        if repos or to_review:
            items.append(rumps.MenuItem(f"To review ({len(to_review)})" if to_review else "Nothing to review"))
            rows(to_review, [("Review", self.review), ("Ignore", self.ignore)], back)
        if to_approve:
            items.append(rumps.MenuItem(f"To approve ({len(to_approve)})"))
            rows(to_approve, [("Review", self.review), ("Ignore", self.ignore)], back)
        if reviewed:
            items.append(rumps.MenuItem(f"Reviewed ({len(reviewed)})"))
            rows(reviewed, [("Review", self.review)])

        self.repo_items = {}
        if ignored:
            tracked = self._tracked()
            item = rumps.MenuItem(f"Ignored ({len(ignored)})")
            item.update([rumps.MenuItem("Click one to put it back in To review")] + [
                rumps.MenuItem(f'{key} {tracked[key]["title"]}', callback=partial(self.unignore, key))
                for key in ignored
            ])
            items.append(item)
        self.approved_items = {}
        if approved:
            tracked = self._tracked()
            item = rumps.MenuItem(f"Approved ({len(approved)})")
            for key in approved:
                self.approved_items[key] = rumps.MenuItem(
                    f'{key} {tracked[key]["title"]}', callback=partial(self._open_pr, key)
                )
            item.update([rumps.MenuItem("Click one to open it")] + list(self.approved_items.values()))
            items.append(item)
        for rk in [rk for rk, failed in repos if failed]:  # the rest are in Settings
            item = self.repo_items[rk] = rumps.MenuItem(
                rk, callback=partial(self._open, f"https://github.com/{rk}/pulls"))
            items.append(item)
        if ignored or approved or self.repo_items:
            items.append(None)

        self.stats_item = rumps.MenuItem("Review statistics…", callback=self.show_stats)
        if repos or self.state["custom"]:
            items.append(rumps.MenuItem("Refresh now", callback=self.refresh))
        items.append(rumps.MenuItem("Review a PR…", callback=self.review_pr))
        items.append(rumps.MenuItem("Past reviews…", callback=self.show_past_reviews))
        items.append(self.stats_item)
        self.settings_item = rumps.MenuItem("Settings…", callback=self.show_settings)
        if not repos:
            self.settings_item._menuitem.setSubtitle_("Track a repo to start")
        items.append(self.settings_item)
        items.append(None)

        self.status_item = rumps.MenuItem("")
        items.append(self.status_item)
        items.append(rumps.MenuItem("Quit", callback=rumps.quit_application))
        self.menu.update(items)
        self.menu._menu.update()  # grey out the headers again when this runs with the menu open

    @classmethod
    def _forget_items(cls, menu):
        for item in menu.values():
            if isinstance(item, rumps.MenuItem):
                rumps.rumps.NSApp._ns_to_py_and_callback.pop(item._menuitem, None)
                cls._forget_items(item)

    def _fill_row(self, row, key, pr, reviewed, now):
        title = f'#{pr["number"]} {pr["title"]}'
        who = f'{key.split("#")[0]} · {pr["author"]}'
        job = self.state["reviews"].get(key)
        # a back row has its own Approve, for the latest commit
        row.set_button(0, *self._review_button(job, self._budget_used_up(), None if back_to_review(pr) else
                                               key in self.approving))
        if pr.get("error"):  # unreadable_pr(): all there is to say is why
            row.fill(f'#{pr["number"]}', key.split("#")[0], [(" · ", None), (pr["error"], RED)], RED)
            return
        if not reviewed and not back_to_review(pr):
            if job:  # its status says more than when the PR got ready
                status = self._review_detail(job, pr, now)
            else:
                who += f' · ready {duration(now - pr["ready"])} ago'
                status = self._auto_detail(key, pr, now)
            row.fill(title, who, status, ORANGE)
            return
        label, led = REVIEW_STATES[pr["review"]["state"]]
        who += f' · {label} {duration(now - pr["review"]["at"])} ago'
        resolved, total = pr["threads"]
        status = []
        if total:
            status += [(" · ", None), (f"{resolved}/{total} resolved", GREEN if resolved == total else None)]
        for i, segment in enumerate(self._followup_detail(job)):  # "3/3 resolved, 1 not fixed"
            status += [(", " if total or i else " · ", None), segment]
        status += self._review_detail(job, pr, now)
        if not reviewed:  # back in To review
            row.set_button(1, *(("Approving…", ORANGE) if key in self.approving else ("Approve",)))
            status.append((f" · {back_to_review(pr)}", GREEN))
            if not job:
                status += self._auto_detail(key, pr, now)
            row.fill(title, who, status, ORANGE)
            return
        row.fill(title, who, status, led)

    @staticmethod
    def _followup_detail(job):
        """What the review's follow-up found of my earlier comments: those not fixed, pushed back on, or not checked.
        Any of them keeps the PR from being approved automatically."""
        counts = (job or {}).get("followups") if (job or {}).get("status") == "done" else None
        if not counts:
            return []
        detail = []
        if counts["not_fixed"]:
            detail.append((f'{counts["not_fixed"]} not fixed', RED))
        if counts["pushed_back"]:
            detail.append((f'{counts["pushed_back"]} pushed back', AMBER))
        if counts.get("unchecked"):
            detail.append((f'{counts["unchecked"]} not checked', AMBER))
        return detail

    def _budget_used_up(self):
        budget = self.config.get("monthly_budget")
        return budget is not None and self.month_spent >= budget

    @staticmethod
    def _review_button(job, over_budget=False, approving=None):
        """(title, bezel color) of a row's Review button. approving: whether the PR is being approved, or None
        when the row approves it with a button of its own: then a review that found nothing reads No comments."""
        if not job and over_budget:
            return "Over budget", RED
        status = (job or {}).get("status")
        if status in ("preparing", "running"):
            return "Reviewing…", ORANGE
        if status == "done":
            at_work = PRReviewerApp._at_work(job)
            if at_work:  # the explainer or the re-check is settling a comment; the round shows once it isn't the first
                kind, n = at_work
                return ("Re-checking" if kind == "recheck" else "Explaining") + (f" ({n})…" if n > 1 else "…"), ORANGE
            if job["comments"]:
                return "Ready to comment", GREEN
            if approving is None:
                return "No comments", BLUE
            return ("Approving…", ORANGE) if approving else ("Approve", BLUE)
        if status == "failed":
            return "Review failed", RED
        return "Review", None

    @staticmethod
    def _at_work(job):
        """("recheck" or "explain", round) while Copilot re-checks or explains a comment of the review, else
        None. The round is that of the loop, see flow.state: the re-checks done on the comment, plus one. With
        several at work, a re-check comes first, and the furthest round."""
        steps = job.get("steps", {})
        for kind, entries in (("recheck", job.get("rechecks", {})), ("explain", job.get("explains", {}))):
            busy = [cid for cid, e in entries.items() if e["status"] in ("preparing", "running")]
            if busy:
                return kind, max(sum(1 for s in steps.get(cid, []) if s["who"] == "copilot") for cid in busy) + 1
        return None

    def _auto_detail(self, key, pr, now):
        """When a PR without a review gets an automatic one."""
        due = self._auto_review_in(key, pr, now)
        if due is None or self._budget_used_up():
            return []
        return [(" · ", None), (f"auto-review in {duration(due)}" if due > 0 else "auto-review due", BLUE)]

    @staticmethod
    def _review_detail(job, pr, now):
        """The review's part of a row's second line."""
        if not job:
            return []
        status = job["status"]
        # the review is of an older head: pushing puts comments on that commit, approving needs the latest
        stale = [(" · new commits", AMBER)] if status in ("running", "done") and new_commits(pr, job) else []
        if status == "preparing":
            return [(" · preparing", ORANGE)]
        if status == "running":
            credits = copilot_review.credits_so_far(job["session"])
            spent = f" · {credits:.1f} AIC" if credits is not None else ""
            auto = " (automatic)" if job.get("auto") else ""
            return [(f' · reviewing{auto} for {duration(now - job["started"])}{spent}', ORANGE)] + stale
        if status == "done":
            n, must = job["comments"], job.get("must_fix", 0)
            detail = [(f' · {n} comment{"s" if n != 1 else ""}', GREEN if n else BLUE)]
            if must:
                detail.append((f" ({must} must-fix)", RED))
            # with its explanations and re-checks
            detail.append((f' · {PRReviewerApp.spending(job)["total"]:.1f} AIC', GREEN if n else BLUE))
            if job.get("unread_tickets"):  # its acceptance check went without them: signing in again may fix it
                detail.append((f' · ⚠︎ couldn\'t open {", ".join(job["unread_tickets"])}', RED))
            return detail + stale
        return [(" · review failed", RED)]

    def _repo_status(self, key, to_review):
        """(status line, LED color) of a tracked repo."""
        info = self.info.get(key)
        waiting = sum(1 for k in to_review if k.split("#")[0] == key)
        if info is None:
            return "Checking…", GRAY
        if "error" in info:
            return info["error"], RED
        return f'{len(info["prs"])} open' + (f" · {waiting} to review" if waiting else ""), ORANGE if waiting else GRAY

    def _fill_repo_item(self, item, key, to_review):
        detail, rgb = self._repo_status(key, to_review)
        item._menuitem.setImage_(led_image(rgb))
        item._menuitem.setSubtitle_(detail)

    def _render_status(self):
        if self.status_item is None:
            return
        if self.config_error:
            text = f"config.json: {self.config_error[:80]}"
        elif not (self.repos or self.state["custom"]):
            text = "No repos tracked"
        elif self.busy or not (self.updated_at or self.error):
            text = "Updating…"
        else:
            left = max(0, round(self.next_poll_at - time.time()))
            left = f"{left}s" if left < 60 else f"{left // 60}m"
            if self.error:
                text = f"Error: {self.error[:80]} · retry in {left}"
            else:
                text = f"Updated {self.updated_at} · next in {left}"
        self.status_item.title = text

    # actions

    @staticmethod
    def _open(url, _):
        webbrowser.open(url)

    def _open_pr(self, key, _=None):
        """A click on a PR in the menu: its finished review's comments, else its last past review, or the PR on
        GitHub when it has neither."""
        if self.state["reviews"].get(key, {}).get("status") == "done":
            self._open_review(key)
            return
        reviews = past_reviews.load_all(past_reviews_dir(), key)
        if reviews:
            self._open_past_review(reviews[0])
        else:
            self._open_on_github(key)

    def _open_on_github(self, key):
        pr = self._tracked().get(key)
        if pr:
            webbrowser.open(pr["url"])

    # Copilot reviews

    def review(self, key):
        """The Review button. Starting a review keeps the menu open; for a review there is already, this returns
        the dialog or window to show once the menu has closed."""
        job = self.state["reviews"].get(key)
        pr = self._tracked().get(key)
        if job and job["status"] == "done" and not job["comments"] and pr and not back_to_review(pr):
            if key not in self.approving:  # it reads Approve: see _review_button
                return partial(self._approve_found_nothing, key)
            return None
        if job:
            return partial(self._review_dialog, key)
        if self._over_budget():
            return self._budget_alert
        self._start_review(key)

    def _review_dialog(self, key):
        job = self.state["reviews"].get(key)
        status = (job or {}).get("status")
        if status in ("preparing", "running"):
            if rumps.alert(f"Stop the review of {key}?", "Copilot keeps the AI credits it has used so far.",
                           ok="Stop review", cancel="Keep reviewing") == 1:
                now = self.state["reviews"].get(key)
                if not now or now["session"] != job["session"] or now["status"] not in ("preparing", "running"):
                    return  # it ended while the alert was up: its result stays
                self._drop_review(key)
                self._save_state()
                self._render()
        elif status == "done":
            self._open_review(key)
        elif status == "failed":
            if rumps.alert(f"The review of {key} failed", job.get("error") or "Unknown error",
                           ok="Retry", cancel="Close") == 1:
                if self.state["reviews"].get(key) is not job:
                    return  # changed while the alert was up
                if self._over_budget():
                    self._budget_alert()
                    return
                self._drop_review(key)
                self._start_review(key)

    def _notification_clicked(self, info):
        """A review's banner does what the row's button does: open the comments, or offer to retry."""
        job = self.state["reviews"].get(info.get("review"))
        if job and job["session"] == info.get("session"):  # not one started since
            self._review_dialog(info["review"])

    def _budget_alert(self):
        if rumps.alert(
            "This month's review budget is used up",
            f'{self._month_spent():.1f} of {self.config["monthly_budget"]:g} AI credits spent. New reviews can start '
            "again next month, or after raising the budget.",
            ok="Change budget…", cancel="Close",
        ) == 1:
            self.show_settings(focus="budget")

    def _start_review(self, key, auto=False):
        if key not in self._tracked():
            return
        session = str(uuid.uuid4())
        pr = self._tracked()[key]
        self.state["reviewed_activity"][key] = last_activity(pr)
        self.state["reviews"][key] = {
            "status": "preparing", "session": session, "started": time.time(),
            "title": pr["title"], "author": pr["author"], "auto": auto,
            # for the statistics
            "model": self.config.get("copilot_model") or copilot_review.default_model(),
            "effort": self.config["copilot_effort"], "context": self.config["copilot_context"],
        }
        options = {"model": self.config.get("copilot_model"), "effort": self.config["copilot_effort"],
                   "context": self.config["copilot_context"], "agents": review_agents(self.config)}
        # only what verification signs off reaches me: see _check_reviews
        self.state["reviews"][key]["verified"] = copilot_review.VERIFIER in options["agents"]
        self._save_state()
        self._render()
        threading.Thread(target=self._review_worker, args=(key, session, options), daemon=True).start()

    def _review_worker(self, key, session, options):
        """options: start()'s model, effort, context and agents."""
        workdir = review_dir(key)
        try:
            token = self.token or gh_token()
            copilot_review.rmtree(workdir)  # a sealed checkout's .git is read-only
            os.makedirs(workdir)
            meta = copilot_review.prepare(key, workdir, clones_dir(), token, repo_admins(self.config, key))
            if not meta.get("previous"):  # no earlier comments of mine to follow up
                options = dict(options, agents=[a for a in options["agents"] if a != copilot_review.FOLLOWUP])
            meta["followup"] = copilot_review.FOLLOWUP in options["agents"]
            # the budget only keeps reviews from starting: one cut off by it would leave no result to show
            proc = copilot_review.start(key, workdir, session, meta["base"], **options,
                                        max_ai_credits=self.config.get("copilot_max_ai_credits"))
        except urllib.error.HTTPError as e:
            AppHelper.callAfter(self._review_failed, key, session, http_error_text(e))
            return
        except Exception as e:
            AppHelper.callAfter(self._review_failed, key, session, str(e))
            return
        AppHelper.callAfter(self._review_started, key, session, proc, meta)

    def _review_started(self, key, session, proc, meta):
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session:  # stopped while preparing
            copilot_review.stop(proc.pid)
            return
        self.procs[key] = proc
        job.update(status="running", pid=proc.pid, head=meta["head"], followup=meta["followup"],
                   previous=meta.get("previous", 0), earlier=meta.get("earlier") if meta["followup"] else None)
        self._save_state()
        self._render()

    def _review_failed(self, key, session, error):
        job = self.state["reviews"].get(key)
        if job and job["session"] == session:
            job.update(status="failed", error=error)
            self._save_state()
            notify(f"Review of {key} failed", error,
                   partial(self._notification_clicked, {"review": key, "session": session}))
            self._render()

    def _auto_review_in(self, key, pr, now):
        """Seconds until a PR in To review gets an automatic review (0: due), or None if it won't get one."""
        automation = self.config["automation"]
        if pr.get("error"):  # unreadable_pr()
            return None
        activity = last_activity(pr)
        due = activity + automation["wait_minutes"] * 60
        if not automation["review"] or due < automation.get("since", 0):
            return None  # the backlog: its wait was over before auto-review was switched on
        if activity <= self.state["reviewed_activity"].get(key, 0):
            return None  # reviewed since its last activity (pushed, approved, discarded or failed)
        return max(0.0, due - now, self.started_at + STARTUP_GRACE - now)

    def _automate(self):
        """Start a due automatic review, and push or approve finished ones, as the Automation settings say: push an
        automatic review once the explainer agrees with each of its comments, approve one that has none left, e.g.
        because Copilot dropped them all."""
        automation = self.config["automation"]
        jobs = self.state["reviews"]
        to_review = self._groups()[0]
        now = time.time()
        busy = any(job.get("auto") and job["status"] in ("preparing", "running") for job in jobs.values())
        if now < self.started_at + STARTUP_GRACE:
            return  # _auto_review_in() counts down to its end
        if automation["review"] and not busy and not self._over_budget():
            for key, pr in to_review.items():  # one automatic review at a time
                if key not in jobs and self._auto_review_in(key, pr, now) == 0:
                    self._start_review(key, auto=True)
                    break
        for key, job in list(jobs.items()):
            if job["status"] != "done":
                continue
            self._auto_settle(key)  # e.g. after the grace period, or the explanations and re-checks it missed
            action = self._auto_action(key, job, self._tracked().get(key), to_review)
            if action == "push" and self._settled(key, job) and self._window_lets_push(key):
                self._auto_act(key, "push")
            elif action == "approve":
                self._auto_act(key, "approve")

    def _auto_action(self, key, job, pr, to_review=None):
        """What Push or Approve automatically does with a finished review once its comments are settled: "push",
        "approve", or None when neither will, and it's mine to do: e.g. new commits since the review started, an
        earlier attempt failed, or one of mine is in flight."""
        automation = self.config["automation"]
        if key in self.auto_busy or key in self.pushing or key in self.approving or job.get("auto_failed") \
                or pr is None or pr.get("error") or new_commits(pr, job):
            return None
        if job["comments"]:
            return "push" if automation["push"] and job.get("auto") else None
        if automation["approve"] and key in (self._groups()[0] if to_review is None else to_review) \
                and not self._mine(pr) and not self._followups_open(job) and not job.get("held"):
            return "approve"  # not when verification held back findings it didn't check: they may be real
        return None

    def _window_lets_push(self, key):
        """Not while the review's window has a comment being edited, or one I unticked: that's mine to push. Without
        the window, e.g. after a restart, as it was last: kept with the review by _hold()."""
        window = self.windows.get(key)
        if window is not None:
            return not window.holds_push()
        return not (self.state["reviews"].get(key) or {}).get("hold")

    def _hold(self, key, session, ticks, held, drafts=None):
        """The review window's ticks I chose, whether it holds the automatic push, and my unsaved edits, kept with
        the review: the window puts them back when it opens again, e.g. after a restart."""
        job = self.state["reviews"].get(key)
        drafts = drafts or {}
        if job and job["session"] == session and (job.get("ticks") != ticks or bool(job.get("hold")) != held
                                                  or (job.get("drafts") or {}) != drafts):
            job.update(ticks=ticks, hold=held, drafts=drafts)
            self._save_state()

    @staticmethod
    def _followups_open(job):
        """How many of my earlier comments the review found not fixed, pushed back on, or couldn't check (the
        follow-up gave them no verdict, or didn't run): mine to look at before the PR is approved."""
        counts = job.get("followups") or {}
        unchecked = counts.get("unchecked", 0)
        if not job.get("followup") and job.get("previous"):
            unchecked += job["previous"]  # e.g. with the Follow-up check off
        return counts.get("not_fixed", 0) + counts.get("pushed_back", 0) + unchecked

    def _in_grace(self):
        return time.time() < self.started_at + STARTUP_GRACE

    def _auto_settle(self, key, only=None):
        """With Explain automatically or Re-check automatically on, take the next step of the loop on each comment of
        a finished review that's waiting for it: Copilot explains a comment that has no current explanation, and
        re-checks one the explainer disagrees with. Not a failed one again. Called when a review, an explanation or a
        re-check ends, on an edit, when the setting is switched on, and every _automate(), which waits out the grace
        period after the app starts: a step that just ended goes on right away, the backlog waits. only: the ids of
        the comments to take on, None for all. Not one being edited in the review window: the explainer and the
        re-check would check the text from before the edit."""
        automation = self.config["automation"]
        if not (automation["explain"] or automation["recheck"]):
            return
        job = self.state["reviews"].get(key)
        if not job or job["status"] != "done" or key in self.auto_busy or key in self.pushing:
            return
        window = self.windows.get(key)
        editing = {str(window.comments[i]["id"]) for i in window.editing if i is not None} if window else set()
        started = False
        for c, st in self._comment_states(key, job) or []:
            if str(c["id"]) in editing or (only is not None and str(c["id"]) not in only):
                continue
            step = flow.auto_step(st, automation["explain"], automation["recheck"])
            if step == "explain" and self.explain(key, job["session"], c) is None:  # not over budget
                started = True
            elif step == "recheck" and self.recheck(key, job["session"], c) is None:  # not over budget
                started = True
        if started:
            self._explanation_changed(key)

    def _notify_settled(self, key):
        """Once the automatic loop has settled a review, the explainer agreeing with every comment left, say it's
        ready to push, or, when Copilot dropped them all, that there's nothing left to push. Once per review, and not when
        Push or Approve automatically takes it from here: that has a banner of its own. Called when a step ends."""
        automation = self.config["automation"]
        job = self.state["reviews"].get(key)
        if not automation["explain"] or not job or job["status"] != "done" or job.get("settled_notified"):
            return
        states = self._comment_states(key, job)
        if states is None or any(st["kind"] != flow.DONE for _, st in states):
            return
        job["settled_notified"] = True
        self._save_state()
        left = job["comments"]
        pr = self._tracked().get(key)
        on_click = partial(self._notification_clicked, {"review": key, "session": job["session"]})
        action = self._auto_action(key, job, pr)
        if left:
            if action != "push" or not self._window_lets_push(key):  # else _automate pushes it, with its banner
                notify(f"Review of {key} is ready to push",
                       "The explainer agrees with " + ("the comment" if left == 1 else f"all {left} comments"),
                       on_click)
            return
        if action == "approve":
            return  # _automate approves it
        mine = pr is not None and self._mine(pr)
        unfixed = self._followups_open(job)
        if mine:
            message = "Copilot dropped every comment"
        elif job.get("held"):
            held = job["held"]
            message = (f"Copilot dropped every comment, but {held} finding" + (" wasn't" if held == 1 else "s weren't")
                       + " verified: see them in the review")
        elif unfixed:
            message = (f"Copilot dropped every comment, but {unfixed} of your earlier comments "
                       + ("isn't" if unfixed == 1 else "aren't") + " fixed")
        else:
            message = "Copilot dropped every comment: ready to approve"
        notify(f"Nothing left to push in {key}", message, on_click)

    def _comment_states(self, key, job):
        """[(comment, flow.state)] of a finished review's comments, or None when its result can't be read."""
        window = self.windows.get(key)
        on_pr = set(job.get("on_pr") or ())  # what the window left out when it opened, as it's on the PR already
        try:  # the open window leaves out the comments already on the PR
            comments = window.comments if window else [c for c in copilot_review.read_result(review_dir(key))["comments"]
                                                       if str(c["id"]) not in on_pr]
        except Exception:
            return None  # opening the review says what's wrong
        return [(c, flow.state(self.explanation(key, job["session"], c), edited=bool(c.get("edited"))))
                for c in list(comments)]

    def _settled(self, key, job):
        """True when the explainer agrees with each of the review's comments as they are now. Not while one is being
        explained or re-checked, nor when one is left to me: a failure, no verdict, or the rounds used up. Also when
        the result can't be read: the push finds that out and says so."""
        states = self._comment_states(key, job)
        return states is None or all(st["kind"] == flow.DONE for _, st in states)

    def _auto_act(self, key, action):
        """Push a finished automatic review's comments, or approve a PR whose review found nothing. Not while a
        push or an approval of mine is in flight, nor a push while the review window has a comment I unticked or
        am editing."""
        if key in self.auto_busy or key in self.pushing or key in self.approving \
                or action == "push" and not self._window_lets_push(key):
            return
        self.auto_busy.add(key)
        job = self.state["reviews"][key]
        session = job["session"]

        def worker():
            try:
                token = self.token or gh_token()
                if action == "approve":
                    if copilot_review.head_sha(key, token) != job["head"]:
                        raise RuntimeError("the PR has new commits since the review")
                    copilot_review.approve(key, job["head"], token)
                    AppHelper.callAfter(self._approved, key, 0, True, session=session)
                    return
                try:
                    result = copilot_review.read_result(review_dir(key))
                except Exception as e:
                    AppHelper.callAfter(self._auto_failed, key, action, str(e))
                    AppHelper.callAfter(self._result_lost, key, job["session"], str(e), False)
                    return
                fresh, skipped, summary = copilot_review.to_push(key, result["comments"], token, result["summary"])
                if fresh or summary:
                    copilot_review.push(key, review_dir(key), job["head"], fresh, token, summary)
                AppHelper.callAfter(self._pushed, key, len(fresh), skipped, True, bool(summary), False,
                                    [c["id"] for c in fresh], session=session,
                                    replied=[c["reply_to"] for c in fresh if c.get("reply_to")])
            except urllib.error.HTTPError as e:
                AppHelper.callAfter(self._auto_failed, key, action, http_error_text(e))
            except Exception as e:
                AppHelper.callAfter(self._auto_failed, key, action, str(e))

        threading.Thread(target=worker, daemon=True).start()

    def _auto_failed(self, key, action, error):
        """Don't try again: the review stays for me to push or approve by hand."""
        self.auto_busy.discard(key)
        job = self.state["reviews"].get(key)
        if job:
            job["auto_failed"] = error
            self._save_state()
        notify(f"Couldn't {action} {key} automatically", error)
        self._render()

    def _check_reviews(self):
        """Pick up the reviews whose Copilot has exited, including ones started before an app restart."""
        for key, job in list(self.state["reviews"].items()):
            if job["status"] != "running":
                continue
            proc = self.procs.get(key)
            if proc.poll() is None if proc else copilot_review.alive(job["pid"]):
                continue
            self.procs.pop(key, None)
            workdir = review_dir(key)
            job["credits"] = self._credits(workdir, job["session"])
            try:
                result = copilot_review.read_result(workdir)
                # Copilot's result as it wrote it, the one time it's read so: what only the app knows is the app's
                cleared = copilot_review.untrusted(result)
                if not job.get("followup") and result["followups"]:  # Copilot wasn't asked for them
                    result["followups"], cleared = [], True
                held = job.get("verified") and copilot_review.signed_off(result)
                joined = job.get("followup") and copilot_review.note_followups(workdir, result, job.get("earlier"))
                job.pop("earlier", None)  # only needed for this first read
                if copilot_review.note_access(workdir, result) or held or joined or cleared:
                    copilot_review.save_result(workdir, result)  # what verification didn't sign off is held back
                job["held"] = held or 0
                job["followups"] = copilot_review.followup_counts(result)
                comments = result["comments"]
                job["comments"] = len(comments)
                job["must_fix"] = sum(1 for c in comments if c["severity"] == "MUST-FIX")
                job["unread_tickets"] = [t["key"] for t in copilot_review.unread_tickets(result)]
                job["status"] = "done"
                n = job["comments"]
                unread = f' · couldn\'t open {", ".join(job["unread_tickets"])}' if job["unread_tickets"] else ""
                notify(f"Review of {key} is done",
                       f'{n} comment{"s" if n != 1 else ""} · {job["credits"]["total"]:.1f} AI credits{unread}',
                       partial(self._notification_clicked, {"review": key, "session": job["session"]}))
            except Exception as e:
                # The app's own failure, e.g. a full disk, is a failed review too: what's saved may still hold
                # what verification didn't sign off. Retry runs it again.
                error = str(e) if isinstance(e, RuntimeError) else f"Couldn't process Copilot's result: {e}"
                job.update(status="failed", error=error)
                notify(f"Review of {key} failed", error,
                       partial(self._notification_clicked, {"review": key, "session": job["session"]}))
            self._log_review(key, job)
            self._save_state()
            # not the checkout an explanation that starts right now, e.g. automatically, reads
            threading.Thread(target=explainer.remove_unused_checkout, args=(workdir,), daemon=True).start()
            self._auto_settle(key)
            self._render()

    @staticmethod
    def _credits(files, session):
        """A run's AI credits; when they can't be read, the last checkpoint's, marked with the error."""
        try:
            return copilot_review.credits(files, session)
        except Exception as e:
            try:
                so_far = copilot_review.credits_so_far(session) or 0.0
            except Exception:
                so_far = 0.0
            return {"total": so_far, "agents": [], "tokens": 0, "models": [], "error": str(e)}

    @staticmethod
    def _add_spent(job, kind, credits):
        """A run on one of the review's comments ended, kind "explain" or "recheck": count it and its AI credits in
        the review's "spent", {kind: [runs, AI credits]}. Every run counts, not only each comment's latest."""
        n, total = job.setdefault("spent", {}).get(kind, [0, 0.0])
        job["spent"][kind] = [n + 1, round(total + (credits or 0), 3)]

    @staticmethod
    def spending(job):
        """What the review cost so far: {"review", "explain": [runs, AI credits], "recheck": [runs, AI credits],
        "total"}, the runs still going counted with what they've spent so far."""
        review = (copilot_review.credits_so_far(job["session"]) or 0.0 if job.get("status") == "running"
                  else (job.get("credits") or {}).get("total") or 0.0)
        found = {"review": review}
        for kind, entries in (("explain", job.get("explains", {})), ("recheck", job.get("rechecks", {}))):
            n, credits = (job.get("spent") or {}).get(kind, [0, 0.0])
            running = [e for e in entries.values() if e["status"] == "running" and e.get("session")]
            found[kind] = [n + len(running),
                           credits + sum(copilot_review.credits_so_far(e["session"]) or 0.0 for e in running)]
        found["total"] = review + found["explain"][1] + found["recheck"][1]
        return found

    @staticmethod
    def _spent_so_far(entry):
        """What a run stopped before it finished has spent: its last usage checkpoint."""
        total = copilot_review.credits_so_far(entry["session"]) or 0.0 if entry.get("session") else 0.0
        return {"total": total, "agents": [], "tokens": 0, "models": []}

    @staticmethod
    def _log_explain(key, entry, spent):
        """An explanation ended: what it spent goes in the history, under Explanations."""
        history.append(history_path(), {
            "event": "explain", "key": key, "status": entry["status"], "verdict": entry.get("verdict"),
            "credits": round(spent["total"], 3), "agents": [["Explanations", round(spent["total"], 3)]],
            "tokens": spent["tokens"], "models": [[m, round(c, 3)] for m, c in spent["models"]],
            "model": entry.get("model_used"), "effort": entry.get("effort"), "context": entry.get("context"),
            **({"credits_error": spent["error"]} if spent.get("error") else {}),
        })

    def _drop_review(self, key):
        """Forget a review: stop its Copilot, close its window, delete its files, keeping what a finished one said
        for Past reviews. The caller saves the state."""
        past = self._past_review(key)
        job = self.state["reviews"].pop(key, None)
        self.procs.pop(key, None)
        window = self.windows.pop(key, None)
        if window:
            window.close()
        workdir = review_dir(key)
        for procs, entries in ((self.explain_procs, "explains"), (self.recheck_procs, "rechecks")):
            for cid, entry in (job or {}).get(entries, {}).items():
                if entry["status"] == "running":  # one still preparing is stopped and released once it starts
                    copilot_review.stop(entry["pid"])
                    procs.pop((key, cid), None)
                    explainer.release_checkout(workdir, remove=False)  # the folder goes anyway; never waits
                    # what it has spent so far counts, as a stopped review's does
                    if entries == "rechecks":
                        spent = copilot_review.credits_so_far(entry["session"]) or 0.0
                        history.append(history_path(), {
                            "event": "recheck", "key": key, "status": "stopped", "outcome": None,
                            "credits": round(spent, 3), "agents": [], "tokens": 0, "models": [],
                            "model": entry.get("model_used"), "effort": entry.get("effort"),
                            "context": entry.get("context"),
                        })
                    else:
                        self._log_explain(key, dict(entry, status="stopped"), self._spent_so_far(entry))
        if job and job.get("status") == "running" and job.get("pid"):
            copilot_review.stop(job["pid"])
            # what it has spent so far: its last usage checkpoint
            spent = copilot_review.credits_so_far(job["session"]) or 0.0
            self._log_review(key, dict(job, status="stopped", credits={"total": spent, "agents": [], "tokens": 0}))
        # Out of the way now, so a review started next in the same place keeps its own files: deleted in the
        # background, once what Past reviews keeps is taken from it.
        gone = f"{workdir}.old-{(job or {}).get('session') or uuid.uuid4()}"
        try:
            os.replace(workdir, gone)
        except FileNotFoundError:
            gone = None
        except OSError:
            gone = workdir

        def cleanup():
            if past:
                self._keep_review(key, past, gone or workdir)
            if gone:
                copilot_review.remove_checkout(gone)
                copilot_review.rmtree(gone)

        threading.Thread(target=cleanup, daemon=True).start()

    def _past_review(self, key):
        """What Past reviews keeps of a finished review, or None. Explanations and re-checks still running are lost
        with it, and aren't kept as running. Nothing here may stop the review being dropped: right after a push, it
        would be pushed again."""
        job = self.state["reviews"].get(key)
        if not job or job["status"] != "done":
            return None
        try:
            result = copilot_review.read_result(review_dir(key))
        except Exception:
            return None  # its files are gone: nothing to keep
        try:
            explanations = {}
            for c in result["comments"]:
                info = self.explanation(key, job["session"], c)
                if info["status"] == "done":
                    recheck = info["recheck"] if (info["recheck"] or {}).get("status") == "done" else None
                    explanations[str(c["id"])] = dict(info, recheck=recheck, past=True)
            return {
                "key": key, "session": job["session"], "title": job.get("title", ""), "author": job.get("author", ""),
                "started": job["started"], "ended": time.time(), "head": job.get("head"),
                "credits": job.get("credits") or {"total": 0.0, "agents": []}, "result": result,
                "spent": {k: v for k, v in self.spending(job).items() if k in ("explain", "recheck")},
                "explanations": explanations, "code": [], "pushed": job.get("pushed", []),
                "summary_pushed": job.get("summary_pushed", False), "approved": job.get("approved", False),
                "discarded": job.get("discarded", False),
            }
        except Exception as e:
            notify(f"Couldn't keep the review of {key}", str(e))
            return None

    def _keep_review(self, key, past, workdir):
        """Write it down with the code its comments are about, before its folder goes."""
        owner, name, _ = copilot_review.split_key(key)
        try:
            past["code"] = past_reviews.code_rows(copilot_review.code_excerpts(
                workdir, os.path.join(clones_dir(), owner, name), past["head"], past["result"]["comments"]))
            past_reviews.save(past_reviews_dir(), past)
        except Exception as e:
            AppHelper.callAfter(notify, f"Couldn't keep the review of {key}", str(e))

    def show_past_reviews(self, _):
        if self.past_window is None:
            self.past_window = past_reviews.PastReviewsWindow(self._open_past_review)
        self.past_window.update(past_reviews.load_all(past_reviews_dir()))
        self.past_window.show()

    def _open_past_review(self, review):
        """The review window, read-only, on what was kept of the review."""
        window = self.past_review_windows.get(review["session"])
        if window is None:
            key, result = review["key"], review["result"]
            owner, name, number = copilot_review.split_key(key)
            pr = {"number": number, "title": review.get("title", ""), "author": review.get("author", "")}
            explanations = review.get("explanations") or {}
            unexplained = {"status": None, "text": "", "error": "", "meta": "", "stale": False, "verdict": None,
                           "concern": None, "recheck": None}
            window = self.past_review_windows[review["session"]] = ReviewWindow(
                key, pr, result, result["comments"], 0, [], review["credits"], {
                    "open": partial(webbrowser.open, f"https://github.com/{owner}/{name}/pull/{number}"),
                    "explanation": lambda c: explanations.get(str(c["id"]), unexplained),
                    "spent": lambda: review.get("spent") or {},
                }, code=past_reviews.code_map(review.get("code") or []), colors=agent_colors(self.config),
                past={"pushed": set(review.get("pushed") or ()), "summary_pushed": review.get("summary_pushed"),
                      "line": f'{past_reviews.when_text(review)} · {past_reviews.outcome_text(review)}'})
        window.show()

    def _open_review(self, key):
        """Show the comments a finished review is about to push, without the ones already on the PR."""
        if key in self.windows:
            self.windows[key].show()
            return
        if key in self.opening:
            return  # a click while it's being made
        self.opening.add(key)
        session, head = self.state["reviews"][key]["session"], self.state["reviews"][key].get("head")

        def worker():
            try:
                try:
                    result = copilot_review.read_result(review_dir(key))
                except Exception as e:
                    AppHelper.callAfter(self._result_lost, key, session, str(e))
                    return
                try:
                    fresh, skipped, summary = copilot_review.to_push(key, result["comments"],
                                                                     self.token or gh_token(), result["summary"])
                except Exception as e:  # e.g. a rate limit: GitHub's reason, not "HTTP Error 403: Forbidden"
                    AppHelper.callAfter(rumps.alert, f"Can't open the review of {key}",
                                        http_error_text(e) if isinstance(e, urllib.error.HTTPError) else str(e))
                    return
                owner, name, _ = copilot_review.split_key(key)
                code = copilot_review.code_excerpts(review_dir(key), os.path.join(clones_dir(), owner, name),
                                                    head, fresh)
                AppHelper.callAfter(self._show_review, key, session, result, fresh, skipped, summary, code)
            finally:
                AppHelper.callAfter(self.opening.discard, key)  # after the calls above: they run in order

        threading.Thread(target=worker, daemon=True).start()

    def _result_lost(self, key, session, error, ask=True):
        """A finished review whose result can't be read is a failed one: offer to retry it."""
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session:
            return
        job.update(status="failed", error=error)
        self._save_state()
        self._render()
        if ask:
            self._review_dialog(key)

    def _show_review(self, key, session, result, fresh, skipped, summary, code=None):
        job = self.state["reviews"].get(key)
        pr = self._tracked().get(key)
        if not job or job["session"] != session or pr is None:
            return
        if key in self.windows:
            self.windows[key].show()
            return
        # the ones on the PR already: the automatic steps leave them out too, with the window closed
        job["on_pr"] = [str(c["id"]) for c in result["comments"] if not any(c is d for d in fresh)]
        workdir = review_dir(key)
        with open(os.path.join(workdir, "context", "diff.patch")) as f:
            lines = copilot_review.commentable_lines(f.read())
        inline = [c for c in fresh if c["path"] and c["line"] in lines.get(c["path"], ())]
        transcript = next((p for p in (os.path.join(workdir, "session.md"), os.path.join(workdir, "copilot.log"))
                           if os.path.exists(p)), None)
        window = ReviewWindow(key, pr, result, fresh, skipped, inline, job["credits"], {
            "push": partial(self._push_review, key) if fresh else None,
            "approve": partial(self._approve, key),
            "discard": partial(self._discard_review, key),
            "open": partial(webbrowser.open, pr["url"]),
            "session": partial(subprocess.Popen, ["open", "-e", transcript]) if transcript else None,
            "save": partial(self._save_edits, key, session),
            "explain": partial(self.explain, key, session),
            "stop_explain": partial(self.stop_explain, key, session),
            "spent": partial(self._window_spent, key, session),
            "explanation": partial(self.explanation, key, session),
            "recheck": partial(self.recheck, key, session),
            "reopen": partial(self._reopen, key, session),
            "hold": partial(self._hold, key, session),
        }, stale=new_commits(pr, job), summary_new=summary is not None, code=code,
            colors=agent_colors(self.config), ticks=job.get("ticks"), drafts=job.get("drafts"))
        self.windows[key] = window
        window.show()

    # explanations of the comments, by Copilot with the Explanations settings

    def explain(self, key, session, comment):
        """Have Copilot explain a comment of a finished review, in the background, with the Explanations settings.
        Uses AI credits, within the budget. Its state goes in the review's "explains": {"status": preparing|running|
        done|failed, "session", "pid", "started", "finished", "model" (as set, None for Copilot's default),
        "model_used", "effort", "context", "hash" (of the comment it explained), "error", "answer_model", "seconds",
        "credits", "verdict"}; its text in the review folder. Returns an error message, or None once it started (or
        when it's running already)."""
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session:
            return "The review is gone."
        cid = str(comment["id"])
        entry = job.setdefault("explains", {}).get(cid)
        if entry and entry["status"] in ("preparing", "running"):
            return None
        if self._over_budget():
            return "The monthly AI credit budget is used up."
        self._check_config()
        options = {"model": self.config.get("explain_model"), "effort": self.config["explain_effort"],
                   "context": self.config["explain_context"]}
        explain_session = str(uuid.uuid4())
        job["explains"][cid] = dict(options, status="preparing", session=explain_session, started=time.time(),
                                    hash=explainer.comment_hash(comment),
                                    model_used=options["model"] or copilot_review.default_model())
        self.explain_texts.pop((key, session, cid), None)
        self._save_state()
        owner, name, _ = copilot_review.split_key(key)
        clone, workdir = os.path.join(clones_dir(), owner, name), review_dir(key)
        rechecked = self._kept_by_copilot(job, cid, comment)

        def worker():
            try:
                explainer.acquire_checkout(workdir, clone, job.get("head"))
            except Exception as e:
                AppHelper.callAfter(self._explain_failed, key, session, cid, f"Couldn't check out the PR's code: {e}")
                return
            try:
                proc = explainer.start(key, workdir, cid, explain_session, comment, rechecked=rechecked,
                                       sources=ReviewWindow.SOURCES, **options)
            except Exception as e:
                explainer.release_checkout(workdir)
                AppHelper.callAfter(self._explain_failed, key, session, cid, str(e))
                return
            AppHelper.callAfter(self._explain_started, key, session, cid, proc)

        threading.Thread(target=worker, daemon=True).start()
        return None

    @staticmethod
    def _kept_by_copilot(job, cid, comment):
        """What Copilot's re-check answered when it kept the comment as it is now, for the explainer to weigh when it
        explains it again: {"concern", "reason"}, or None. The comment edited since isn't what it kept. A re-check
        from before they kept a hash counts as current, and has no concern."""
        entry = job.get("rechecks", {}).get(cid)
        if not entry or entry.get("outcome") != "kept" or not entry.get("reason"):
            return None
        current = explainer.comment_hash(comment)
        if entry.get("hash", current) != current:
            return None
        return {"concern": entry.get("concern"), "reason": entry["reason"]}

    def _window_spent(self, key, session):
        """The review window's "spent": what its explanations and re-checks cost so far, see spending()."""
        job = self.state["reviews"].get(key)
        return self.spending(job) if job and job["session"] == session else {}

    def _explain_entry(self, key, session, cid):
        job = self.state["reviews"].get(key)
        if job and job["session"] == session:
            return job.get("explains", {}).get(cid)
        return None

    def _explain_started(self, key, session, cid, proc):
        entry = self._explain_entry(key, session, cid)
        if entry is None or entry["status"] != "preparing":  # the review was discarded or pushed meanwhile
            copilot_review.stop(proc.pid)
            # a dropped review's folder is gone: a review started since may have its own checkout there
            threading.Thread(target=explainer.release_checkout, args=(review_dir(key), entry is not None),
                             daemon=True).start()
            return
        entry.update(status="running", pid=proc.pid)
        self.explain_procs[(key, cid)] = proc
        self._save_state()
        self._explanation_changed(key)
        self._render()  # the row's button says Explaining…

    def _explain_failed(self, key, session, cid, error):
        entry = self._explain_entry(key, session, cid)
        if entry is None:
            return
        entry.update(status="failed", error=error, finished=time.time())
        self._save_state()
        self._explanation_changed(key)
        self._render()

    def stop_explain(self, key, session, comment):
        cid = str(comment["id"])
        entry = self._explain_entry(key, session, cid)
        if entry is None or entry["status"] != "running":
            return
        copilot_review.stop(entry["pid"])
        self.explain_procs.pop((key, cid), None)
        spent = self._spent_so_far(entry)
        entry.update(status="failed", error="Stopped.", finished=time.time(), credits=round(spent["total"], 3))
        self._log_explain(key, dict(entry, status="stopped"), spent)
        self._add_spent(self.state["reviews"][key], "explain", spent["total"])
        self._save_state()
        threading.Thread(target=explainer.release_checkout, args=(review_dir(key),), daemon=True).start()
        self._explanation_changed(key)
        self._render()

    def _check_explains(self):
        """Pick up the explanations whose Copilot has exited, including ones started before an app restart: log their
        credits, and read their answer."""
        ended = {}
        for key, job in list(self.state["reviews"].items()):
            for cid, entry in job.get("explains", {}).items():
                if entry["status"] != "running":
                    continue
                proc = self.explain_procs.get((key, cid))
                if proc.poll() is None if proc else copilot_review.alive(entry["pid"]):
                    continue
                self.explain_procs.pop((key, cid), None)
                workdir = review_dir(key)
                spent = self._credits(explainer.explain_dir(workdir, cid), entry["session"])
                try:
                    answer = explainer.read(workdir, cid)
                    entry.update(status="done", answer_model=answer["model"], verdict=answer["verdict"])
                    self.explain_texts[(key, job["session"], cid)] = answer
                    self._add_step(job, cid, {"who": flow.EXPLAINER, "verdict": answer["verdict"],
                                              "hash": entry["hash"]}, edits_since=entry["started"])
                except Exception as e:  # anything else would stop every tick, again after a restart
                    entry.update(status="failed", error=str(e))
                entry.update(finished=time.time(), credits=round(spent["total"], 3))
                entry["seconds"] = entry["finished"] - entry["started"]
                self._log_explain(key, entry, spent)
                self._add_spent(job, "explain", spent["total"])
                self._save_state()
                threading.Thread(target=explainer.release_checkout, args=(workdir,), daemon=True).start()
                self._explanation_changed(key)
                ended.setdefault(key, set()).add(cid)
        for key, cids in ended.items():  # not in the loop: the next step adds to the entries it goes through
            self._auto_settle(key, only=cids if self._in_grace() else None)  # the backlog waits out the grace
            self._notify_settled(key)
        if ended:
            self._render()

    def _explanation_changed(self, key):
        window = self.windows.get(key)
        if window:
            window.explanation_changed()

    def explanation(self, key, session, comment):
        """What the review window shows of a comment's explanation: {"status": None (never asked for), preparing,
        running, done or failed, "text", "error", "meta": the model, effort, time and AI credits, "stale": the comment
        was edited since, "verdict": the explainer's on the comment, "correct", "partly", "incorrect" or None,
        "concern", "correction": the comment as the explainer would post it instead, see explainer.split_correction,
        "recheck": see recheck_info(), "steps": the loop that settles the comment so far, see _add_step, "finished":
        when the explanation ended}."""
        cid = str(comment["id"])
        entry = self._explain_entry(key, session, cid)
        job = self.state["reviews"].get(key) or {}
        info = {"status": None, "text": "", "error": "", "meta": "", "stale": False, "verdict": None,
                "concern": None, "correction": None, "recheck": self.recheck_info(key, session, cid),
                "steps": list(job.get("steps", {}).get(cid, [])) if job.get("session") == session else [],
                "finished": None}
        if entry is None:
            return info
        info.update(status=entry["status"], finished=entry.get("finished"))
        effort = {"xhigh": "extra high"}.get(entry["effort"], entry["effort"]) + " effort"
        model = entry.get("model_used") or "Copilot's default model"
        if entry["status"] in ("preparing", "running"):
            seconds = int(time.time() - entry["started"])
            so_far = copilot_review.credits_so_far(entry["session"]) if entry["status"] == "running" else None
            info["meta"] = f"{model} · {effort} · {seconds // 60}:{seconds % 60:02d}" + (
                f" · {so_far:.1f} AIC" if so_far else "")
        elif entry["status"] == "failed":
            spent = f' · {entry["credits"]:.1f} AIC' if entry.get("credits") else ""
            info.update(error=entry.get("error") or "", meta=f"{model} · {effort}{spent}")
        else:
            answer = self.explain_texts.get((key, session, cid))
            if answer is None:
                try:
                    answer = self.explain_texts[(key, session, cid)] = explainer.read(review_dir(key), cid)
                except RuntimeError as e:
                    info.update(status="failed", error=str(e))
                    return info
            info.update(text=answer["text"], stale=entry["hash"] != explainer.comment_hash(comment),
                        verdict=answer.get("verdict"), concern=answer.get("concern"),
                        correction=answer.get("correction"),
                        meta=f'{entry.get("answer_model") or model} · {effort} · took '
                             f'{round(entry.get("seconds", 0))}s · {entry.get("credits", 0):.1f} AIC')
        return info

    # re-checks by Copilot, of a comment the explanation questioned

    def recheck(self, key, session, comment):
        """Have Copilot's verifier check the comment again, against the concerns of the explanation, and keep,
        correct or drop it. Uses AI credits, within the budget. Its state goes in the review's "rechecks":
        {comment id: {"status": preparing|running|done|failed, "session", "pid", "started", "finished", "model",
        "effort", "context", "hash" (of the comment it checked), "concern" (the explainer's, that it checked),
        "outcome": kept|corrected|dropped|gone, "reason", "error"}}. Returns an error message,
        or None once it started."""
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session:
            return "The review is gone."
        cid = str(comment["id"])
        entry = job.setdefault("rechecks", {}).get(cid)
        if entry and entry["status"] in ("preparing", "running"):
            return None
        window = self.windows.get(key)
        result = window.result if window else copilot_review.read_result(review_dir(key))
        if not any(str(c["id"]) == cid for c in result["comments"]):
            return "Copilot dropped this comment, or it was pushed: it's no longer in the review."
        info = self.explanation(key, session, comment)
        if info["status"] != "done" or info["stale"]:
            return "Explain the comment first: Copilot checks the explanation's concerns."
        if self._over_budget():
            return "The monthly AI credit budget is used up."
        self._check_config()
        options = {"model": self.config.get("copilot_model"), "effort": self.config["copilot_effort"],
                   "context": self.config["copilot_context"]}
        recheck_session = str(uuid.uuid4())
        job["rechecks"][cid] = dict(options, status="preparing", session=recheck_session, started=time.time(),
                                    hash=explainer.comment_hash(comment), concern=info.get("concern"),
                                    model_used=self.config.get("copilot_model") or copilot_review.default_model())
        self._save_state()
        owner, name, _ = copilot_review.split_key(key)
        clone, workdir = os.path.join(clones_dir(), owner, name), review_dir(key)
        concern = f'**Concern:** {info["concern"]}\n\n' if info.get("concern") else ""  # not in the text
        concerns = (concern + info["text"] + suggested_comment(info.get("correction"))
                    + f'\n\nVerdict: {info["verdict"] or "not given"}')

        def worker():
            try:
                explainer.acquire_checkout(workdir, clone, job.get("head"))
            except Exception as e:
                AppHelper.callAfter(self._recheck_failed, key, session, cid, f"Couldn't check out the PR's code: {e}")
                return
            try:
                proc = copilot_review.start_recheck(key, workdir, cid, recheck_session, comment, concerns, **options)
            except Exception as e:
                explainer.release_checkout(workdir)
                AppHelper.callAfter(self._recheck_failed, key, session, cid, str(e))
                return
            AppHelper.callAfter(self._recheck_started, key, session, cid, proc)

        threading.Thread(target=worker, daemon=True).start()
        self._explanation_changed(key)
        return None

    def _recheck_entry(self, key, session, cid):
        job = self.state["reviews"].get(key)
        if job and job["session"] == session:
            return job.get("rechecks", {}).get(cid)
        return None

    def _recheck_started(self, key, session, cid, proc):
        entry = self._recheck_entry(key, session, cid)
        if entry is None or entry["status"] != "preparing":  # the review was discarded or pushed meanwhile
            copilot_review.stop(proc.pid)
            # a dropped review's folder is gone: a review started since may have its own checkout there
            threading.Thread(target=explainer.release_checkout, args=(review_dir(key), entry is not None),
                             daemon=True).start()
            return
        entry.update(status="running", pid=proc.pid)
        self.recheck_procs[(key, cid)] = proc
        self._save_state()
        self._explanation_changed(key)
        self._render()  # the row's button says Re-checking…

    def _recheck_failed(self, key, session, cid, error):
        entry = self._recheck_entry(key, session, cid)
        if entry is None:
            return
        entry.update(status="failed", error=error, finished=time.time())
        self._save_state()
        self._explanation_changed(key)
        self._render()

    def _check_rechecks(self):
        """Pick up the re-checks whose Copilot has exited: log their credits, and apply their verdict."""
        ended = {}
        for key, job in list(self.state["reviews"].items()):
            for cid, entry in job.get("rechecks", {}).items():
                if entry["status"] != "running":
                    continue
                proc = self.recheck_procs.get((key, cid))
                if proc.poll() is None if proc else copilot_review.alive(entry["pid"]):
                    continue
                self.recheck_procs.pop((key, cid), None)
                workdir = review_dir(key)
                files = copilot_review.recheck_dir(workdir, cid)
                spent = self._credits(files, entry["session"])
                try:
                    outcome = copilot_review.read_recheck(workdir, cid)
                    entry.update(status="done", reason=outcome["reason"],
                                 outcome=self._apply_recheck(key, job, cid, outcome) or "gone")
                    comment = self._comment_now(key, cid)
                    self._add_step(job, cid, {"who": "copilot", "outcome": entry["outcome"],
                                              "hash": explainer.comment_hash(comment) if comment else None})
                except (RuntimeError, OSError) as e:
                    entry.update(status="failed", error=str(e))
                entry.update(finished=time.time(), credits=round(spent["total"], 3))
                self._add_spent(job, "recheck", spent["total"])
                history.append(history_path(), {
                    "event": "recheck", "key": key, "status": entry["status"], "outcome": entry.get("outcome"),
                    "credits": round(spent["total"], 3),
                    "agents": [[label, round(c, 3)] for label, c in spent["agents"]], "tokens": spent["tokens"],
                    "models": [[m, round(c, 3)] for m, c in spent["models"]],
                    "model": entry.get("model_used"), "effort": entry.get("effort"), "context": entry.get("context"),
                    **({"credits_error": spent["error"]} if spent.get("error") else {}),
                })
                self._save_state()
                threading.Thread(target=explainer.release_checkout, args=(workdir,), daemon=True).start()
                self._explanation_changed(key)
                ended.setdefault(key, set()).add(cid)
        for key, cids in ended.items():  # not in the loop: the next step adds to the entries it goes through
            self._auto_settle(key, only=cids if self._in_grace() else None)  # the backlog waits out the grace
            self._notify_settled(key)
        if ended:
            self._render()

    @staticmethod
    def _add_step(job, cid, step, edits_since=None):
        """A step of the loop that settles a comment is done: the explainer explained it, Copilot re-checked it, or I
        edited it. Kept in the review's "steps": {comment id: [step]}, oldest first, see flow.steps; "hash" is the comment
        as it was right after the step. edits_since: when the step started; my edits since then come after it, as
        it was about the text from before them."""
        done = job.setdefault("steps", {}).setdefault(cid, [])
        at = len(done)
        while edits_since is not None and at and done[at - 1]["who"] == "you" and done[at - 1]["at"] >= edits_since:
            at -= 1
        done.insert(at, dict(step, at=time.time()))

    def _comment_now(self, key, cid):
        """The comment with id cid as the review has it now, from the open window if there is one, or None."""
        window = self.windows.get(key)
        try:
            result = window.result if window else copilot_review.read_result(review_dir(key))
        except Exception:
            return None
        return next((c for c in result["comments"] if str(c["id"]) == cid), None)

    def _apply_recheck(self, key, job, cid, outcome):
        """Apply the verdict to the review's result, the one in its open window if there is one, and save it."""
        workdir = review_dir(key)
        window = self.windows.get(key)
        result = window.result if window else copilot_review.read_result(workdir)
        applied = copilot_review.apply_recheck(result, cid, outcome)
        if applied is None:
            return None
        copilot_review.save_result(workdir, result)
        job["comments"] = len(result["comments"])
        job["must_fix"] = sum(1 for c in result["comments"] if c["severity"] == "MUST-FIX")
        if window:
            window.result_changed()
        return applied

    def recheck_info(self, key, session, cid):
        """What the review window shows of a comment's re-check: None when there's none, else {"status",
        "meta", "outcome", "reason", "error", "finished"}."""
        entry = self._recheck_entry(key, session, cid)
        if entry is None:
            return None
        info = {"status": entry["status"], "outcome": entry.get("outcome"), "reason": entry.get("reason") or "",
                "error": entry.get("error") or "", "meta": "", "finished": entry.get("finished")}
        if entry["status"] in ("preparing", "running"):
            seconds = int(time.time() - entry["started"])
            so_far = copilot_review.credits_so_far(entry["session"]) if entry["status"] == "running" else None
            info["meta"] = f"{seconds // 60}:{seconds % 60:02d}" + (f" · {so_far:.1f} AIC" if so_far else "")
        elif entry["status"] == "done":
            info["meta"] = f'{entry.get("credits", 0):.1f} AIC'
        return info

    def _save_edits(self, key, session, result):
        """Keep the comments I edited in the review window, for pushing and for the next time it opens."""
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session:
            return
        try:
            copilot_review.save_result(review_dir(key), result)
        except OSError as e:
            rumps.alert(f"Couldn't save the edit to the review of {key}", str(e))
            return
        job["must_fix"] = sum(1 for c in result["comments"] if c["severity"] == "MUST-FIX")
        edited = set()
        for c in result["comments"]:  # an edit since the last step is a step of mine
            done = job.get("steps", {}).get(str(c["id"]))
            current = explainer.comment_hash(c)
            if not done and c.get("edited"):
                edited.add(str(c["id"]))  # edited before any step
            if done and done[-1].get("hash") not in (None, current):
                # edits in a row are one step, the latest text; not across an explanation or a re-check started
                # since: it's about the text from before this edit
                started = max([e.get("started", 0) for e in (job.get(kind, {}).get(str(c["id"]))
                                                             for kind in ("explains", "rechecks")) if e] or [0])
                if done[-1]["who"] == "you" and done[-1]["at"] > started:
                    done[-1].update(hash=current, at=time.time())
                else:
                    self._add_step(job, str(c["id"]), {"who": "you", "hash": current})
                edited.add(str(c["id"]))
        self._auto_settle(key, only=edited if self._in_grace() else None)  # the explainer explains the new text
        self._save_state()
        self._render()

    def _reopen(self, key, session, followup):
        """Reply to an earlier comment of mine the review found not fixed, with the text I confirm, which starts as the
        follow-up's reason: in its thread, unresolving it first if it's resolved; for a general comment, which has no
        thread, in the PR's conversation, with a link to it."""
        job = self.state["reviews"].get(key)
        window = self.windows.get(key)
        if not job or job["session"] != session or not window:
            return
        # a fix or a reason: either settles it, so the reply asks for both
        if followup["verdict"] == "partly":
            lead, ask = "Only partly fixed", "Could you finish it, or reply here with why you'd leave the rest as it is?"
        else:
            lead, ask = "Still not fixed", "Could you fix it, or reply here with why you'd keep it as it is?"
        title = followup.get("title") or "your comment"
        resolved = followup.get("resolved")
        general = followup.get("kind") == "general"
        # the reason is Copilot's, which the PR can steer: its mentions in code, as when it's pushed. I can add one.
        text = f'{lead}: {copilot_review.defang_mentions(followup["reason"])}\n\n{ask}'
        if general:
            message = "Posts this in the PR's conversation, which notifies the author."
            text = f'About my earlier comment, [{followup.get("title") or "here"}]({followup["url"]}):\n\n{text}'
        elif resolved:
            message = "Reopens the thread on GitHub and posts this reply in it, which notifies the author."
        else:
            message = "Posts this reply in the thread on GitHub, which notifies the author."
        response = rumps.Window(
            message, f'Reopen "{title}"' if resolved else f'Reply to "{title}"', default_text=text,
            ok="Reopen and reply" if resolved else "Reply", cancel="Cancel", dimensions=(460, 140),
        ).run()
        if response.clicked != 1 or not response.text.strip():
            return
        body = response.text.strip()

        def worker():
            try:
                if general:
                    copilot_review.comment_on_pr(key, body, self.token or gh_token())
                else:
                    copilot_review.reply_in_thread(key, followup["url"], body, self.token or gh_token())
            except urllib.error.HTTPError as e:
                AppHelper.callAfter(rumps.alert, f"Couldn't reply on {key}", http_error_text(e))
                return
            except Exception as e:
                AppHelper.callAfter(rumps.alert, f"Couldn't reply on {key}", str(e))
                return
            AppHelper.callAfter(self._reopened, key, session, followup["id"])

        threading.Thread(target=worker, daemon=True).start()

    def _reopened(self, key, session, fid):
        """Mark that I replied to the earlier comment, so its window and Past reviews say so."""
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session:
            return
        window = self.windows.get(key)
        try:
            result = window.result if window else copilot_review.read_result(review_dir(key))
            for f in result["followups"]:
                if f["id"] == fid:
                    f["reopened"] = True
            copilot_review.save_result(review_dir(key), result)
        except Exception as e:
            notify(f"Replied on {key}", f"but couldn't note it in the review: {e}")
        if window:
            window._rebuild()

    def _push_review(self, key, comments, summary, approve=False, latest=None):
        """Post the comments as one review on the reviewed commit. approve: that review also approves the PR, so the
        author gets one notification; when the PR got new commits since, ask first, then push the comments on the
        reviewed commit and approve the commit I was shown (latest), as Approve does. Once at a time: not while a
        push or an approval of the PR is in flight, mine or automatic."""
        window = self.windows.get(key)
        job = self.state["reviews"].get(key)
        if not window or not job or key in self.pushing or key in self.approving or key in self.auto_busy:
            return
        self.pushing.add(key)
        session = job["session"]
        window.set_pushing(True, approve)

        def worker():
            try:
                token = self.token or gh_token()
                if approve and not latest:
                    head = copilot_review.head_sha(key, token)
                    if head != job["head"]:
                        AppHelper.callAfter(self._push_approve_moved, key, comments, summary, job["head"], head)
                        return
                # someone may have commented meanwhile
                fresh, _, summary_new = copilot_review.to_push(key, comments, token, summary)
                if approve and not latest:  # one review: the comments, and the approval, even with no comments left
                    copilot_review.push(key, review_dir(key), job["head"], fresh, token, summary_new, approve=True)
                else:
                    if fresh or summary_new:
                        copilot_review.push(key, review_dir(key), job["head"], fresh, token, summary_new)
                    if approve:  # the commit the dialog named: GitHub refuses it if there's a newer one
                        copilot_review.approve(key, latest, token)
            except urllib.error.HTTPError as e:
                AppHelper.callAfter(self._push_failed, key, http_error_text(e))
                return
            except Exception as e:
                AppHelper.callAfter(self._push_failed, key, str(e))
                return
            AppHelper.callAfter(self._pushed, key, len(fresh), len(comments) - len(fresh), False, bool(summary_new),
                                approve, [c["id"] for c in fresh], session=session,
                                replied=[c["reply_to"] for c in fresh if c.get("reply_to")])

        threading.Thread(target=worker, daemon=True).start()

    def _push_approve_moved(self, key, comments, summary, reviewed, head):
        """Push and approve, but the PR got new commits since the review: GitHub won't take an approval of the
        reviewed commit, so ask about approving the latest one."""
        self.pushing.discard(key)
        window = self.windows.get(key)
        if window:
            window.set_pushing(False)
        if rumps.alert(
            f"{key} has new commits since this review",
            f"Copilot reviewed {reviewed[:7]}; the PR is now at {head[:7]}. Push the comments on the reviewed commit, "
            f"and approve {head[:7]} anyway? Its changes since the review weren't reviewed.",
            ok="Push and approve anyway", cancel="Cancel",
        ) == 1:
            self._push_review(key, comments, summary, approve=True, latest=head)

    def _push_failed(self, key, error):
        self.pushing.discard(key)
        window = self.windows.get(key)
        if window:
            window.set_pushing(False)
        rumps.alert(f"Couldn't push the comments to {key}", error)

    def _log_review(self, key, job):
        credits = job.get("credits") or {}
        history.append(history_path(), {
            "event": "review", "key": key, "status": job["status"], "started": job["started"],
            "title": job.get("title", ""), "author": job.get("author", ""),
            "credits": round(credits.get("total") or 0, 3),
            "agents": [[label, round(c, 3)] for label, c in credits.get("agents") or []],
            "tokens": credits.get("tokens") or 0,
            # [model, credits]; model ids alone when an older version finished the review
            "models": [m if isinstance(m, str) else [m[0], round(m[1], 3)] for m in credits.get("models") or []],
            "model": job.get("model"), "effort": job.get("effort"), "context": job.get("context"),
            "comments": job.get("comments", 0), "must_fix": job.get("must_fix", 0),
            **({"credits_error": credits["error"]} if credits.get("error") else {}),
        })

    def _pushed(self, key, posted, skipped, auto=False, summary=False, approved=False, pushed=(), session=None,
                replied=()):
        """pushed: the ids of the comments that were posted; replied: the links of my earlier comments whose threads
        they replied in. session: the review's, which is left alone if another one took its place meanwhile."""
        self.auto_busy.discard(key)
        self.pushing.discard(key)
        history.append(history_path(), {"event": "push", "key": key, "posted": posted, "skipped": skipped,
                                        "auto": auto, "summary": summary})
        if approved:
            history.append(history_path(), {"event": "approve", "key": key, "auto": auto})
        message = f'Posted {posted} comment{"s" if posted != 1 else ""}' + (" and the summary" if summary else "")
        if skipped:
            message += f", left out {skipped} already on the PR"
        notify(f"Review of {key} pushed" + (" and approved" if approved else "") + (" automatically" if auto else ""),
               message)
        if approved:
            self._submitted(key, "APPROVED")
        elif posted or summary:
            self._submitted(key, "COMMENTED")
        job = self.state["reviews"].get(key)
        if job and session not in (None, job["session"]):
            job = None  # pushed, but a new review of the PR is there now
        if job:  # for Past reviews
            job.update(pushed=list(pushed), summary_pushed=summary, approved=approved or job.get("approved", False))
            if replied:
                self._reopened_by_push(key, set(replied))
            self._drop_review(key)
        self._save_state()
        self.next_poll_at = 0  # the rest of what changed on GitHub
        self._render()

    def _reopened_by_push(self, key, replied):
        """My earlier comments whose threads a pushed comment replied in, which reopened them: as the Reopen… link
        marks them, for Past reviews."""
        window = self.windows.get(key)
        try:
            result = window.result if window else copilot_review.read_result(review_dir(key))
            for f in result["followups"]:
                if f.get("url") in replied:
                    f["reopened"] = True
            copilot_review.save_result(review_dir(key), result)
        except Exception:
            pass  # Past reviews just won't say so

    def _approve(self, key, latest=None):
        """Approve the PR at the commit Copilot reviewed; latest: at that newer commit, after I agreed to that.
        The comments stay, to push or discard."""
        window = self.windows.get(key)
        job = self.state["reviews"].get(key)
        if not job or key in self.approving or key in self.pushing or key in self.auto_busy:
            return
        # as they are now: a re-check may have dropped some since the window opened
        unpushed = len(window.comments) if window else job["comments"]
        comments = "1 comment from this review isn't" if unpushed == 1 else f"{unpushed} comments from this review aren't"
        if unpushed and not latest and rumps.alert(
            f"Approve {key}?",
            f"The {comments} pushed. You can still push or discard them afterwards.",
            ok="Approve", cancel="Cancel",
        ) != 1:
            return
        if self.state["reviews"].get(key) is not job or key in self.approving or key in self.auto_busy:
            return  # changed while the alert was up
        session = job["session"]
        if window:
            window.set_approving("approving")
        self.approving.add(key)
        self._render()

        def worker():
            try:
                token = self.token or gh_token()
                if not latest:
                    head = copilot_review.head_sha(key, token)
                    if head != job["head"]:
                        AppHelper.callAfter(self._approve_moved, key, job["head"], head)
                        return
                copilot_review.approve(key, latest or job["head"], token)
            except urllib.error.HTTPError as e:
                AppHelper.callAfter(self._approve_failed, key, http_error_text(e))
                return
            except Exception as e:
                AppHelper.callAfter(self._approve_failed, key, str(e))
                return
            AppHelper.callAfter(self._approved, key, unpushed, session=session)

        threading.Thread(target=worker, daemon=True).start()

    def _approve_moved(self, key, reviewed, head):
        """The PR got new commits since the review: approving the reviewed commit fails, so ask about the latest."""
        window = self.windows.get(key)
        if window:
            window.set_approving(None)
        self.approving.discard(key)
        self._render()
        if rumps.alert(
            f"{key} has new commits since this review",
            f"Copilot reviewed {reviewed[:7]}; the PR is now at {head[:7]}. Approve {head[:7]} anyway? "
            "Its changes since the review weren't reviewed. Or discard this review and review it again.",
            ok="Approve anyway", cancel="Cancel",
        ) == 1:
            self._approve(key, latest=head)

    def _approve_failed(self, key, error):
        window = self.windows.get(key)
        if window:
            window.set_approving(None)
        self.approving.discard(key)
        self._render()
        rumps.alert(f"Couldn't approve {key}", error)

    def _approve_found_nothing(self, key):
        """The row's Approve button, for a review that found nothing: approve the commit Copilot reviewed."""
        job = self.state["reviews"].get(key)
        if not job:
            return
        found = f"Copilot found nothing to comment on in {job.get('head', '')[:7] or 'it'}."
        if job.get("held"):
            held = job["held"]
            found = (f"Copilot left no comments in {job.get('head', '')[:7] or 'it'}, but verification didn't check "
                     f"{held} finding" + ("" if held == 1 else "s") + ": they were held back. Open the review to "
                     "read them.")
        if rumps.alert(f"Approve {key}?", f"{found} This approves that commit.", ok="Approve",
                       cancel="Cancel") != 1:
            return
        self._approve(key)

    def approve(self, key):
        """The Approve button of a PR back from Reviewed: returns the dialog to show once the menu has closed."""
        if key not in self.approving:
            return partial(self._approve_back, key)

    def _approve_back(self, key):
        """Approve a PR I reviewed before at its latest commit, e.g. now that my comments are resolved."""
        pr = self._tracked().get(key)
        if not pr or rumps.alert(
            f"Approve {key}?",
            f"It's back in To review: {back_to_review(pr) or 'reviewed before'}. This approves its latest commit.",
            ok="Approve", cancel="Cancel",
        ) != 1:
            return
        job = self.state["reviews"].get(key)
        # a running Copilot review, or one with comments, stays: stop, push or discard it from the row
        keep = bool(job) and (job["status"] in ("preparing", "running") or (job["status"] == "done" and job["comments"]))
        self.approving.add(key)
        self._render()

        def worker():
            try:
                copilot_review.approve(key, None, self.token or gh_token())
            except urllib.error.HTTPError as e:
                AppHelper.callAfter(self._approve_back_failed, key, http_error_text(e))
                return
            except Exception as e:
                AppHelper.callAfter(self._approve_back_failed, key, str(e))
                return
            AppHelper.callAfter(partial(self._approved, key, 0, keep_review=keep))

        threading.Thread(target=worker, daemon=True).start()

    def _approve_back_failed(self, key, error):
        self.approving.discard(key)
        self._render()
        rumps.alert(f"Couldn't approve {key}", error)

    def _approved(self, key, unpushed, auto=False, keep_review=False, session=None):
        """session: the review's, which is left alone if another one took its place meanwhile."""
        self.auto_busy.discard(key)
        self.approving.discard(key)
        history.append(history_path(), {"event": "approve", "key": key, "auto": auto})
        notify(f"Approved {key}" + (" automatically" if auto else ""), self._tracked().get(key, {}).get("title", ""))
        self._submitted(key, "APPROVED")
        job = self.state["reviews"].get(key)
        if job and session not in (None, job["session"]):
            job, keep_review = None, True
        if job:  # for Past reviews, also when the comments are pushed or discarded later
            job["approved"] = True
        if unpushed and job:  # keep the window, to push or discard the comments
            window = self.windows.get(key)
            if window:
                window.set_approving("approved")
        elif not keep_review:
            self._drop_review(key)
        self._save_state()
        self.next_poll_at = 0  # the rest of what changed on GitHub
        self._render()

    def show_prompt(self, _):
        if self.prompt_window is None:
            self.prompt_window = PromptWindow()
        self.prompt_window.update(review_agents(self.config))  # from the files: what the next review gets
        self.prompt_window.show()

    def show_stats(self, _):
        if self.stats_window is None:
            self.stats_window = stats_view.StatsWindow()
        self.stats_window.update(history.load(history_path()), self.config.get("monthly_budget"), self._month_spent())
        self.stats_window.show()

    def _discard_review(self, key):
        session = (self.state["reviews"].get(key) or {}).get("session")
        if rumps.alert(f"Discard the review of {key}?",
                       "Its comments aren't pushed. You can still read them in Past reviews.",
                       ok="Discard", cancel="Cancel") != 1:
            return
        job = self.state["reviews"].get(key)
        if not job or job["session"] != session or key in self.pushing or key in self.auto_busy:
            return  # pushed or gone while the alert was up
        history.append(history_path(), {"event": "discard", "key": key})
        if job:  # for Past reviews
            job["discarded"] = True
        self._drop_review(key)
        self._save_state()
        self._render()

    def ignore(self, key):
        if key not in self.state["ignored"]:
            self.state["ignored"].append(key)
            self._save_state()
        self._render()

    def unignore(self, key, _):
        self.state["ignored"] = [k for k in self.state["ignored"] if k != key]
        self._save_state()
        self._render()

    def refresh(self, _):
        self.poll()

    # PRs from "Review a PR…"

    def review_pr(self, _):
        """Review any PR, e.g. one in a repo I don't track, a draft, or one that the author lists leave out."""
        clip = (NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or "").strip()
        response = rumps.Window(
            "Paste its URL, or owner/repo#123.", "Review a PR", default_text=clip if parse_pr(clip) else "",
            ok="Review", cancel="Cancel", dimensions=(360, 24),
        ).run()
        if response.clicked != 1:
            return
        key = parse_pr(response.text)
        if not key:
            rumps.alert("Not a PR", "Expected e.g. https://github.com/owner/repo/pull/123")
            return
        threading.Thread(target=self._fetch_pr_worker, args=(key,), daemon=True).start()

    def _fetch_pr_worker(self, key):
        pr, error = None, None
        try:
            self._sign_in()
            pr = fetch_pr(key, self.login, self.token)
        except urllib.error.HTTPError as e:
            error = http_error_text(e)
        except Exception as e:
            error = str(e)
        AppHelper.callAfter(self._got_pr, key, pr, error)

    def _got_pr(self, key, pr, error):
        if error or pr is None:
            rumps.alert(f"Can't review {key}", error or "It isn't open, or it can't be found.")
            return
        key = parse_pr(pr["url"])  # as GitHub spells it
        tracked = find_repo(self.repos, key.split("#")[0])
        if tracked:  # as the config does, as the repo's listing will once a draft is ready
            key = f'{repo_key(tracked)}#{key.split("#")[1]}'
        key = next((k for k in self._tracked() if k.lower() == key.lower()), key)  # or as the menu does
        if key in self.state["reviews"]:
            self._review_dialog(key)  # stop it, open its comments, or retry
            return
        if self._over_budget():
            self._budget_alert()
            return
        to_review, reviewed = self._groups()[:2]
        if key not in to_review and key not in reviewed and key not in self.state["custom"]:
            self.state["custom"].append(key)  # not listed with a Review button: list it in To review
        if key in self.state["custom"]:
            self.custom_prs[key] = pr
        self._start_review(key)

    def remove(self, key):
        """The Remove button of a PR from "Review a PR…", or of one whose author the list in use leaves out: takes
        its Copilot review along, after asking."""
        if key in self.state["reviews"]:
            return partial(self._confirm_remove, key)
        self._remove(key)

    def _confirm_remove(self, key):
        if rumps.alert(f"Remove {key}?", "Its Copilot review is stopped, or moves to Past reviews. Nothing is pushed.",
                       ok="Remove", cancel="Cancel") == 1:
            self._remove(key)

    def _remove(self, key):
        if key in self.state["custom"]:
            self._forget_custom(key)
        else:  # its author is off the list: ignored, so it's hidden, and in Ignored once the author is back on it
            if key not in self.state["ignored"]:
                self.state["ignored"].append(key)
            if key in self.state["reviews"]:
                self._drop_review(key)
        self._save_state()
        self._render()

    def _forget_custom(self, key):
        """Stop listing a PR from "Review a PR…", and drop its review. The caller saves the state."""
        self.state["custom"] = [k for k in self.state["custom"] if k != key]
        self.custom_prs.pop(key, None)
        self.state["reviewed_activity"].pop(key, None)
        if key in self.state["reviews"]:
            self._drop_review(key)

    def show_settings(self, _=None, focus=None):
        if self.settings_window is None:
            self.settings_window = settings_view.SettingsWindow(self)
        self._update_settings(self._groups()[0])
        clip = (NSPasteboard.generalPasteboard().stringForType_(NSPasteboardTypeString) or "").strip()
        r = parse_repo(clip)
        new = r and repo_key(r).lower() not in {repo_key(x).lower() for x in self.repos}
        self.settings_window.show(suggest=clip if new else None, focus=focus)
        threading.Thread(target=self._models_worker, daemon=True).start()

    def _models_worker(self):
        models = copilot_review.models()
        AppHelper.callAfter(self._got_models, models)

    def _got_models(self, models):
        if models and models != self.models:
            self.models = models
            self._update_settings(self._groups()[0])

    def _update_settings(self, to_review):
        repos = []
        for r in self.repos:
            detail, rgb = self._repo_status(repo_key(r), to_review)
            admins = r.get("admins", [])
            if admins:
                detail += f' · {len(admins)} admin{"s" if len(admins) != 1 else ""}'
            repos.append((repo_key(r), detail, led_image(rgb), ", ".join(admins)))
        self.settings_window.update(self.config, repos, self.month_spent, self._budget_share(),
                                    (copilot_review.default_model(), self.models),
                                    {f"prr-{source}": rgb for source, rgb in agent_colors(self.config).items()})

    # settings: each returns an error message, or None once it's saved

    def track_repo(self, text):
        r = parse_repo(text)
        if not r:
            return "Not a repo. Expected e.g. https://github.com/owner/repo"
        if locked := self._config_locked():
            return locked
        same = find_repo(self.repos, repo_key(r))
        if same:
            return f"Already tracking {repo_key(same)}"
        self.repos.append(r)
        self._save_config()
        self.next_poll_at = 0  # a poll may be running with the old list
        self._render()

    def remove_repo(self, key):
        if locked := self._config_locked():
            return locked
        self.config["repos"] = [x for x in self.repos if repo_key(x) != key]
        self._save_config()
        self._forget_untracked()
        self._render()

    def set_admins(self, key, text):
        """key: "owner/repo"; text: the logins of its tech lead and architects."""
        if locked := self._config_locked():
            return locked
        r = find_repo(self.repos, key)
        if r is None:
            return f"Not tracking {key}"
        logins = parse_logins(text)
        if logins:
            r["admins"] = logins
        else:
            r.pop("admins", None)
        self._save_config()
        self._render()

    def set_automation(self, name, on):
        if locked := self._config_locked():
            return locked
        automation = self.config["automation"]
        if on == automation[name]:
            return
        if name == "push" and on and not (automation["explain"] and automation["recheck"]):
            return  # the comments are pushed once explained and re-checked: Settings keeps the box off until then
        if name == "approve" and on:
            if rumps.alert(
                "Approve automatically?",
                "Every finished review in To review that found nothing to comment on, or whose comments Copilot all "
                "dropped, will be approved without asking.",
                ok="Turn on", cancel="Cancel",
            ) != 1:
                return
            if locked := self._config_locked():  # config.json may have changed while the alert was up
                return locked
            automation = self.config["automation"]
        automation[name] = on
        if name in ("explain", "recheck") and not on:
            automation["push"] = False
        if name == "review" and on:
            automation["since"] = time.time()  # not the backlog: only PRs still waiting, or active from now on
        self._save_config()
        if name in ("explain", "recheck") and on:
            for key in list(self.state["reviews"]):  # the finished reviews waiting for me too
                self._auto_settle(key)
        self._render()

    def set_poll(self, text):
        try:
            minutes = parse_minutes(text, 1)
        except ValueError:
            return "Not a number of minutes. Expected 1 or more, e.g. 15."
        if locked := self._config_locked():
            return locked
        self.config["poll_minutes"] = minutes
        self._save_config()
        self.next_poll_at = min(self.next_poll_at, time.time() + minutes * 60)  # a shorter interval applies now
        self._render()

    def set_wait(self, text):
        try:
            minutes = parse_minutes(text, 0)
        except ValueError:
            return "Not a number of minutes. Expected e.g. 30."
        if locked := self._config_locked():
            return locked
        self.config["automation"]["wait_minutes"] = minutes
        self._save_config()
        self._render()

    def set_budget(self, text):
        try:
            budget = parse_budget(text)
        except ValueError:
            return "Not a number of AI credits. Expected e.g. 500, or nothing for no limit."
        if locked := self._config_locked():
            return locked
        if budget is None:
            self.config.pop("monthly_budget", None)
        else:
            self.config["monthly_budget"] = budget
        self._save_config()
        self._render()

    def set_model(self, model, name="copilot_model"):
        """model: a Copilot model id, "auto", or None for Copilot's default; name: copilot_model for reviews and
        re-checks, explain_model for explanations."""
        if locked := self._config_locked():
            return locked
        if model:
            self.config[name] = model
        else:
            self.config.pop(name, None)
        self._save_config()

    def set_review_option(self, name, value):
        """name: a key of REVIEW_CHOICES, e.g. "copilot_effort" or "explain_context"; value: one of its choices."""
        if locked := self._config_locked():
            return locked
        self.config[name] = value
        self._save_config()

    def set_agent_color(self, name, rgb):
        """name: one of AGENT_COLORS; rgb: its new colour, None for its default. Open review windows follow."""
        if locked := self._config_locked():
            return locked
        colors = dict(self.config["copilot_agent_colors"])
        if rgb is None or rgb_hex(rgb) == AGENT_COLORS[name]:
            colors.pop(name, None)
        else:
            colors[name] = rgb_hex(rgb)
        self.config["copilot_agent_colors"] = colors
        self._save_config()
        for window in list(self.windows.values()) + list(self.past_review_windows.values()):
            window.set_colors(agent_colors(self.config))

    def set_agent(self, name, on):
        """name: one of copilot_review.SUBAGENTS. Returns an error message, or None. The last check can't be turned
        off: Verification alone would have nothing to verify."""
        if locked := self._config_locked():
            return locked
        off = [a for a in self.config["copilot_agents_off"] if a != name] + ([] if on else [name])
        if set(copilot_review.CHECKERS) <= set(off):
            return "At least one check has to run."
        self.config["copilot_agents_off"] = [a for a in copilot_review.SUBAGENTS if a in off]
        self._save_config()
        return None

    def set_authors(self, name, text):
        """Returns an error message, or None. Either list can be edited, also while the other is in use."""
        if locked := self._config_locked():
            return locked
        self.config[name] = parse_logins(text)
        self._save_config()
        self._render()

    def set_author_filter(self, mode):
        """mode: one of AUTHOR_FILTERS, the list in use."""
        if locked := self._config_locked():
            return locked
        self.config["author_filter"] = mode
        self._save_config()
        self._render()


# --- CLI ---------------------------------------------------------------------

def cli(argv):
    parser = argparse.ArgumentParser(
        prog="pr_reviewer",
        description="Lists the PRs of GitHub repos for you to review, in the macOS menu bar. Run without a command "
        "to start the app; the commands edit its config, and a running app picks up changes within a second.",
        epilog=f"Config: {CONFIG_PATH}",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser(
        "add", help="track a repo",
        description="Track a repo's open, non-draft PRs. Adding a repo that is already tracked does nothing.",
        epilog="examples:\n  pr_reviewer add https://github.com/owner/repo\n  pr_reviewer add owner/repo",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    add.add_argument("repo", metavar="REPO", help="repo URL or owner/repo")
    remove = commands.add_parser(
        "remove", help="stop tracking repos",
        description="Stop tracking one or more repos.\nExits with status 1 if any of them isn't tracked.",
        epilog="example:\n  pr_reviewer remove owner/repo other/repo",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    remove.add_argument("repo", nargs="+", metavar="REPO", help="repo URL or owner/repo")
    author_filter_cmd = commands.add_parser(
        "filter", help="show or pick the author list in use",
        description="Which author list applies to To review: none (everyone's PRs), allow or block. Both lists keep "
        "their logins when you switch. Without a choice: show the one in use.",
        epilog="examples:\n  pr_reviewer filter\n  pr_reviewer filter block\n  pr_reviewer filter none",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    author_filter_cmd.add_argument("mode", nargs="?", choices=AUTHOR_FILTERS)
    for name, what in (
        ("allow", "With the allow filter, only PRs by these authors show up in To review. When the list is empty, "
                  "everyone's do."),
        ("block", "With the block filter, PRs by these authors never show up in To review."),
    ):
        sub = commands.add_parser(
            name, help=f"show or edit the {name} list of authors",
            description=what + " Without logins: show the list.",
            epilog=f"examples:\n  pr_reviewer {name}\n  pr_reviewer {name} alice bob\n"
            f"  pr_reviewer {name} --remove alice",
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        sub.add_argument("logins", nargs="*", metavar="LOGIN", help="GitHub login")
        sub.add_argument("-r", "--remove", action="store_true", help="remove the logins instead of adding them")
    admins = commands.add_parser(
        "admins", help="show or edit a repo's admins",
        description="A repo's admins are its tech lead and architects. Copilot doesn't ask them to get their own "
        "sign-off, and doesn't ask for one that an admin already gave on the PR. Without logins: show them.\n"
        "Exits with status 1 if the repo isn't tracked.",
        epilog="examples:\n  pr_reviewer admins owner/repo\n  pr_reviewer admins owner/repo alice bob\n"
        "  pr_reviewer admins owner/repo --remove alice",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    admins.add_argument("repo", metavar="REPO", help="repo URL or owner/repo")
    admins.add_argument("logins", nargs="*", metavar="LOGIN", help="GitHub login")
    admins.add_argument("-r", "--remove", action="store_true", help="remove the logins instead of adding them")
    budget = commands.add_parser(
        "budget", help="show or set the monthly AI credit budget",
        description="AI credits Copilot reviews may use per calendar month. Once they're used up, no new review "
        "starts. Without a number: show the budget and this month's spending.",
        epilog="examples:\n  pr_reviewer budget\n  pr_reviewer budget 500\n  pr_reviewer budget --off",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    budget.add_argument("credits", nargs="?", metavar="AIC", help="the new budget")
    budget.add_argument("--off", action="store_true", help="remove the budget: no limit")
    stats = commands.add_parser("stats", help="show the AI credits spent on reviews, and the reviewed PRs",
                                description="AI credits spent on Copilot reviews today, this week, this month and in "
                                "all, then by model, then every reviewed PR with its review rounds.",
                                epilog=f"History: {history_path()}")
    stats.add_argument("--model", help="only the reviews that used this model, e.g. claude-sonnet-5.5")
    commands.add_parser("list", help="show tracked repos, their admins and the author lists",
                        description="Print the tracked repos with their admins, then the allow and block lists.")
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
    repos = config["repos"]

    if args.command == "budget":
        if args.off:
            config.pop("monthly_budget", None)
            save_config(config)
        elif args.credits is not None:
            try:
                credits = parse_budget(args.credits)  # as Settings takes it
            except ValueError:
                credits = None
            if credits is None:
                sys.exit("Expected a positive number of AI credits, or --off")
            config["monthly_budget"] = credits
            save_config(config)
        spent = history.spending(history.load(history_path()))[2][1]
        limit = config.get("monthly_budget")
        print(f"{limit:g} AIC a month, {spent:.1f} used" if limit is not None
              else f"No limit, {spent:.1f} AIC used this month")
        return

    if args.command == "stats":
        events = history.load(history_path())
        models = history.by_model(events, 0)
        if args.model:
            if args.model not in dict(models):
                sys.exit(f'No reviews with {args.model}. Models used: {", ".join(m for m, _ in models) or "none"}')
            events = history.with_model(events, args.model)
        for label, credits, reviews in history.spending(events):
            print(f'{label:<11}{credits:>9.1f} AIC   {reviews} review{"s" if reviews != 1 else ""}')
        if not args.model:
            print()
            for model, credits in models:
                print(f"{model:<20}{credits:>9.1f} AIC")
        for pr in history.by_pr(events):
            n = len(pr["rounds"])
            print(f'\n{pr["key"]} {pr["title"]}\n  {pr["author"]} · {n} round{"s" if n != 1 else ""} · '
                  f'{pr["credits"]:.1f} AIC' + (f' · {history.tokens_text(pr["tokens"])} tokens' if pr["tokens"] else ""))
            for r in pr["rounds"]:
                print(f'  Round {r["number"]}: {history.round_text(r)}')
        return

    if args.command == "list":
        for r in repos:
            print(repo_key(r) + (f'  admins: {", ".join(r["admins"])}' if r.get("admins") else ""))
        print(f'filter: {config["author_filter"]}')
        print(f'allow: {", ".join(config["allow"]) or "(everyone)"}')
        print(f'block: {", ".join(config["block"]) or "(nobody)"}')
        return

    if args.command == "filter":
        if args.mode and args.mode != config["author_filter"]:
            config["author_filter"] = args.mode
            save_config(config)
        print(config["author_filter"])
        return

    if args.command in ("allow", "block"):
        logins = config[args.command]
        changes = parse_logins(" ".join(args.logins))
        if args.remove:
            config[args.command] = remove_logins(logins, changes)
        else:
            config[args.command] = add_logins(logins, changes)
        if changes:
            save_config(config)
        print(", ".join(config[args.command]) or ("(everyone)" if args.command == "allow" else "(nobody)"))
        return

    if args.command == "admins":
        r = parse_repo(args.repo)
        match = r and find_repo(repos, repo_key(r))
        if not match:
            sys.exit(f"Not tracked: {args.repo}")
        changes = parse_logins(" ".join(args.logins))
        logins = (remove_logins if args.remove else add_logins)(match.get("admins", []), changes)
        if logins:
            match["admins"] = logins
        else:
            match.pop("admins", None)
        if changes:
            save_config(config)
        print(", ".join(logins) or "(none)")
        return

    if args.command == "add":
        r = parse_repo(args.repo)
        if not r:
            sys.exit("Not a repo. Expected e.g. https://github.com/owner/repo")
        if repo_key(r).lower() in {repo_key(x).lower() for x in repos}:
            print(f"Already tracking {repo_key(r)}")
            return
        repos.append(r)
        save_config(config)
        print(f"Tracking {repo_key(r)}")
        return

    missing = []
    for ref in args.repo:
        r = parse_repo(ref)
        match = r and find_repo(repos, repo_key(r))
        if not match:
            missing.append(ref)
            continue
        repos.remove(match)
        print(f"Removed {repo_key(match)}")
    if len(missing) < len(args.repo):
        save_config(config)
    if missing:
        sys.exit("Not tracked: " + ", ".join(missing))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        cli(sys.argv[1:])
    else:
        lock = lock_instance()
        if lock is None:
            notify("PR Reviewer is already running", "Quit it before starting another one.")
            sys.exit("menubar-pr-reviewer is already running")
        PRReviewerApp().run()
