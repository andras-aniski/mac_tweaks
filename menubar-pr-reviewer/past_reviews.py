"""Reviews that ended: what they said, kept after their folder is deleted, and the window that lists them.

One JSON file per review, in past-reviews/ next to the config:
{"key", "session", "title", "author", "started", "ended", "head", "credits", "result": as read_result() gives it,
 "explanations": {comment id: what the review window's pane shows, see PRReviewerApp.explanation},
 "code": [[path, line, rows]], "pushed": [comment ids], "summary_pushed", "approved", "discarded"}
"""
import json
import os
import re
from datetime import datetime

from AppKit import (
    NSApp,
    NSAttributedString,
    NSBackingStoreBuffered,
    NSBezelBorder,
    NSColor,
    NSFont,
    NSFontAttributeName,
    NSFontWeightSemibold,
    NSForegroundColorAttributeName,
    NSLineBreakByTruncatingTail,
    NSMutableAttributedString,
    NSScrollView,
    NSSearchField,
    NSTableColumn,
    NSTableView,
    NSTextAlignmentCenter,
    NSTextField,
    NSViewHeightSizable,
    NSViewMinYMargin,
    NSViewWidthSizable,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
)
from Foundation import NSMakeRect, NSMakeSize, NSObject

import stats_view


def save(folder, review):
    os.makedirs(folder, exist_ok=True)
    name = file_stem(review["key"]) + review["session"] + ".json"
    path = os.path.join(folder, name)
    with open(path + ".tmp", "w") as f:
        json.dump(review, f, indent=1)
    os.replace(path + ".tmp", path)


def file_stem(key):
    return re.sub(r"[/#]", "__", key) + "__"


def load_all(folder, key=None):
    """The past reviews, of one PR if a key is given, the last one to end first. A file that can't be read is left
    out."""
    reviews = []
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        return []
    for name in names:
        if not name.endswith(".json") or key and not name.startswith(file_stem(key)):
            continue
        try:
            with open(os.path.join(folder, name)) as f:
                review = json.load(f)
            # what the window and its rows read: a file without them, e.g. edited by hand, would break them
            review["key"].split("#")[1]
            if not isinstance(review["result"]["comments"], list) or not isinstance(review["ended"], (int, float)):
                raise TypeError
            reviews.append((review["ended"], review))
        except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            continue
    return [review for _, review in sorted(reviews, key=lambda r: -r[0])]


def code_rows(code):
    """copilot_review.code_excerpts()'s {(path, line): rows} in a form JSON can hold."""
    return [[path, line, rows] for (path, line), rows in code.items()]


def code_map(rows):
    return {(path, line): code for path, line, code in rows}


def outcome_text(review):
    """What became of the review, e.g. "3 of 5 comments pushed, approved"."""
    total, pushed = len(review["result"]["comments"]), len(review.get("pushed") or ())
    done = []
    if pushed:
        done.append(f'{pushed} of {total} comment{"s" if total != 1 else ""} pushed')
    elif review.get("summary_pushed"):
        done.append("summary pushed")
    if review.get("approved"):
        done.append("approved")
    if review.get("discarded"):
        done.append("discarded")
    return ", ".join(done) or "nothing pushed"


def when_text(review):
    return datetime.fromtimestamp(review["ended"]).strftime("%-d %b %H:%M")


def detail_text(review):
    """A list row's second line."""
    explained = len(review.get("explanations") or {})
    parts = [review["key"].split("#")[0], review.get("author") or "", when_text(review), outcome_text(review)]
    if explained:
        parts.append(f'{explained} explanation{"s" if explained != 1 else ""}')
    return " · ".join(p for p in parts if p)


def matches(review, text):
    """Does the review have every word of the filter, in its repo and number, title or author?"""
    haystack = f'{review["key"]} {review.get("title") or ""} {review.get("author") or ""}'.lower()
    return all(word in haystack for word in text.lower().split())


class _RowSource(NSObject):
    """The list's rows, as the table asks for them."""

    def numberOfRowsInTableView_(self, table):
        return len(self.owner.shown)

    def tableView_viewForTableColumn_row_(self, table, column, row):
        review = self.owner.shown[row]
        text = NSMutableAttributedString.alloc().init()
        for part, font, color in (
            (f'#{review["key"].split("#")[1]} {review.get("title") or ""}\n',
             NSFont.systemFontOfSize_weight_(13, NSFontWeightSemibold), NSColor.labelColor()),
            (detail_text(review), NSFont.systemFontOfSize_(11), NSColor.secondaryLabelColor()),
        ):
            text.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(part, {
                NSFontAttributeName: font, NSForegroundColorAttributeName: color,
            }))
        label = NSTextField.labelWithAttributedString_(text)
        label.setLineBreakMode_(NSLineBreakByTruncatingTail)
        label.setMaximumNumberOfLines_(2)
        return label


class PastReviewsWindow:
    """Every past review, with a filter; a click opens one with on_open(review)."""

    WIDTH, HEIGHT = 640, 520

    def __init__(self, on_open):
        self.on_open = on_open
        self.reviews = self.shown = []
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, self.WIDTH, self.HEIGHT),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable,
            NSBackingStoreBuffered,
            False,
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_("Past reviews")
        self.window.setMinSize_(NSMakeSize(420, 280))
        view = self.window.contentView()
        w, h = self.WIDTH, self.HEIGHT

        self.filter_target = stats_view._Target.alloc().init()
        self.filter_target.callback = self._filter
        self.search = NSSearchField.alloc().initWithFrame_(NSMakeRect(20, h - 42, w - 40, 24))
        self.search.setPlaceholderString_("Filter by repo, PR number, title or author")
        self.search.setTarget_(self.filter_target)
        self.search.setAction_("fire:")
        self.search.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)
        view.addSubview_(self.search)

        scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(20, 20, w - 40, h - 74))
        scroll.setHasVerticalScroller_(True)
        scroll.setBorderType_(NSBezelBorder)
        scroll.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        self.source = _RowSource.alloc().init()
        self.source.owner = self
        self.table = NSTableView.alloc().initWithFrame_(scroll.contentView().bounds())
        column = NSTableColumn.alloc().initWithIdentifier_("review")
        column.setWidth_(scroll.contentSize().width)
        self.table.addTableColumn_(column)
        self.table.setHeaderView_(None)
        self.table.setRowHeight_(40)
        self.table.setColumnAutoresizingStyle_(1)  # NSTableViewUniformColumnAutoresizingStyle: fills the width
        self.table.setDataSource_(self.source)
        self.table.setDelegate_(self.source)
        self.click_target = stats_view._Target.alloc().init()
        self.click_target.callback = self._clicked
        self.table.setTarget_(self.click_target)
        self.table.setAction_("fire:")
        scroll.setDocumentView_(self.table)
        view.addSubview_(scroll)

        self.empty = NSTextField.labelWithString_("")
        self.empty.setTextColor_(NSColor.secondaryLabelColor())
        self.empty.setAlignment_(NSTextAlignmentCenter)
        self.empty.setFrame_(NSMakeRect(40, h / 2 - 10, w - 80, 20))
        self.empty.setAutoresizingMask_(NSViewWidthSizable | NSViewMinYMargin)
        view.addSubview_(self.empty)

    def update(self, reviews):
        self.reviews = reviews
        self._filter()

    def _filter(self):
        text = self.search.stringValue()
        self.shown = [r for r in self.reviews if matches(r, text)]
        self.table.reloadData()
        self.empty.setStringValue_("No past review matches." if self.reviews
                                   else "A review shows up here once it has ended: pushed, approved or discarded.")
        self.empty.setHidden_(bool(self.shown))

    def _clicked(self):
        row = self.table.clickedRow()
        if 0 <= row < len(self.shown):
            self.table.deselectAll_(None)
            self.on_open(self.shown[row])

    def show(self):
        if not self.window.isVisible():
            stats_view.fit_on_screen(self.window)
            self.window.center()
        NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)
