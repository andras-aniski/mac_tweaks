"""The Settings window: the tracked repos, how often to check, the author lists, the budget, the review model,
effort, context and subagents, the automation, and what explanations run on.

Changes apply right away: a text field when you press Return or leave it, a checkbox or a pop-up when you click it. The app
calls update() whenever the config changes, also from outside the window (the command line, a hand edit).
"""
from AppKit import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSApp,
    NSAttributedString,
    NSBackingStoreBuffered,
    NSBeep,
    NSBezelStyleRounded,
    NSBezierPath,
    NSButton,
    NSColor,
    NSControlSizeRegular,
    NSColorSpace,
    NSColorWell,
    NSColorWellStyleMinimal,
    NSFont,
    NSFontAttributeName,
    NSFontWeightSemibold,
    NSForegroundColorAttributeName,
    NSImageView,
    NSMenuItem,
    NSMutableAttributedString,
    NSPopUpButton,
    NSTextAlignmentRight,
    NSTextField,
    NSWindow,
    NSScroller,
    NSScrollerStyleLegacy,
    NSScrollView,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
)
from Foundation import NSMakePoint, NSMakeRect, NSMakeSize, NSObject

import copilot_review
import flow
from stats_view import FlippedView, screen_room

WIDTH = 600
MARGIN = 20
LABEL_W = 170
CONTROL_X = MARGIN + LABEL_W + 10
CONTROL_W = WIDTH - CONTROL_X - MARGIN
REPO_ROW = 42
AGENT_ROW = 22  # the subagents' checkboxes, two per row

FIELDS = (  # name, label, width (None: the whole column), unit
    ("poll", "Check for PRs every", 60, "minutes"),
    ("allow", "Only PRs by", None, None),
    ("block", "Skip PRs by", None, None),
    ("budget", "Monthly AI credit budget", 80, "AIC"),
    ("wait", "Wait before reviewing", 60, "minutes"),
)
MODEL_W = 280
OPTIONS = (  # config key, label, [(value, title)]: the pop-ups under Review model
    ("copilot_effort", "Thinking effort", [("none", "None"), ("minimal", "Minimal"), ("low", "Low"),
                                           ("medium", "Medium"), ("high", "High"), ("xhigh", "Extra high"),
                                           ("max", "Max")]),
    ("copilot_context", "Context window", [("default", "Standard"), ("long_context", "Long context")]),
)
AUTHOR_FILTERS = [("none", "None: everyone's PRs"), ("allow", "Allow list: only PRs by"),
                  ("block", "Block list: skip PRs by")]  # the pop-up above the two lists
CLAUDE_OPTIONS = (  # the same, under Explanations
    ("claude_model", "Claude model", [("default", "Claude Code default"), ("fable", "Fable"), ("opus", "Opus"),
                                      ("sonnet", "Sonnet"), ("haiku", "Haiku")]),
    ("claude_effort", "Thinking effort", [("low", "Low"), ("medium", "Medium"), ("high", "High"),
                                          ("xhigh", "Extra high"), ("max", "Max")]),
    ("claude_context", "Context window", [("auto", "1M (full)"), ("500k", "500K"), ("200k", "200K")]),
)

AUTOMATION = (  # in the order a review goes through them
    ("review", "Review automatically", "PRs in To review, once the wait is over"),
    ("explain", "Explain comments automatically",
     "Finished reviews' comments without a current explanation, also after a re-check or an edit"),
    ("recheck", "Re-check with Copilot automatically",
     f"When Claude disagrees, up to {flow.AUTO_ROUNDS} rounds per comment, on AI credits. With both on: until "
     "they agree"),
    ("push", "Push comments automatically",
     "An automatic review's comments, once Claude agrees with every one. Needs Explain and Re-check on"),
    ("approve", "Approve when there are no comments",
     "Finished reviews in To review that found nothing, or whose comments Copilot all dropped"),
)


class BoxView(FlippedView):
    def drawRect_(self, rect):
        NSColor.labelColor().colorWithAlphaComponent_(0.05).set()
        NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(self.bounds(), 8, 8).fill()


class SettingsTarget(NSObject):
    def fire_(self, sender):
        self.callback()


class SettingsDelegate(NSObject):
    """The window's and the text fields' delegate."""

    def windowShouldClose_(self, window):
        window.makeFirstResponder_(None)  # commits the field being edited
        return True

    def controlTextDidChange_(self, notification):
        self.owner.edited(notification.object())


def _label(text, size=13, color=None, wrap=False):
    label = NSTextField.wrappingLabelWithString_(text) if wrap else NSTextField.labelWithString_(text)
    label.setFont_(NSFont.systemFontOfSize_(size))
    if color:
        label.setTextColor_(color)
    return label


def _colored(segments, size=11):
    """[(text, NSColor, rgb tuple, or None for the secondary color)] as an attributed string."""
    out = NSMutableAttributedString.alloc().init()
    for text, c in segments:
        if isinstance(c, tuple):
            c = NSColor.colorWithSRGBRed_green_blue_alpha_(*c, 1.0)
        out.appendAttributedString_(NSAttributedString.alloc().initWithString_attributes_(text, {
            NSFontAttributeName: NSFont.systemFontOfSize_(size),
            NSForegroundColorAttributeName: c or NSColor.secondaryLabelColor(),
        }))
    return out


def _height(label, width):
    if not label.stringValue():
        return 0
    return label.cell().cellSizeForBounds_(NSMakeRect(0, 0, width, 10000)).height


class SettingsWindow:
    def __init__(self, actions):
        """actions: the app. It has track_repo(text) and set_poll / set_wait / set_budget(text), which return an
        error message or None, set_authors(name, text), set_author_filter(mode), set_admins(key, text), remove_repo(key),
        set_automation(name, on), set_model(model or None), set_review_option(key, value), set_agent(name, on),
        which returns an error message or None, set_agent_color(name, rgb), set_claude_account(folder or None) and
        show_prompt(_)."""
        self.actions = actions
        self.targets = []  # AppKit doesn't retain targets
        self.dirty = set()  # fields typed in but not committed yet: update() leaves them alone
        self.errors = {}  # field name -> error message
        self.repo_error = None
        self.config = self.repos = None
        self.month_spent, self.budget_share = 0.0, None
        self.models = (None, [])  # (Copilot's default model or None, the models it offers)
        self.model_values = None  # per item of the pop-up: the model id, None for the default, "-" for a separator
        self.accounts = []  # [(Claude config folder or None for the default, label)]
        self.colors = {}  # the checks' colours, {agent name: rgb}
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, self._width(), 400),
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskResizable,
            NSBackingStoreBuffered, False,
        )
        self.window.setReleasedWhenClosed_(False)
        self.window.setTitle_("PR Reviewer Settings")
        self.window.setAutorecalculatesKeyViewLoop_(True)  # Tab goes through the fields top to bottom
        self.delegate = SettingsDelegate.alloc().init()
        self.delegate.owner = self
        self.window.setDelegate_(self.delegate)
        # the settings scroll when the window is shorter than they are, e.g. on a small screen
        self.view = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH, 400))
        self.scroll = NSScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, self._width(), 400))
        self.scroll.setHasVerticalScroller_(True)
        self.scroll.setAutohidesScrollers_(True)
        self.scroll.setDrawsBackground_(False)
        self.scroll.setDocumentView_(self.view)
        self.window.setContentView_(self.scroll)
        self.content_height = None  # the settings' height, as last laid out

        self.headings = {name: self._heading(name) for name in ("Repositories", "Pull requests", "Copilot reviews",
                                                                 "Automation", "Explanations")}
        self.repo_box = BoxView.alloc().initWithFrame_(NSMakeRect(0, 0, WIDTH - 2 * MARGIN, REPO_ROW))
        self.view.addSubview_(self.repo_box)
        self.repo_field = NSTextField.textFieldWithString_("")
        self.repo_field.setPlaceholderString_("https://github.com/owner/repo, or owner/repo")
        self._on(self.repo_field, self._track)  # Return tracks it; leaving the field doesn't
        self.view.addSubview_(self.repo_field)
        self.track_button = self._button("Track", self._track)
        self.window.setInitialFirstResponder_(self.repo_field)  # not a Remove button: Space would press it
        self.repo_error_label = _label("", 11, NSColor.systemRedColor(), wrap=True)
        self.view.addSubview_(self.repo_error_label)

        self.fields = {}
        for name, text, width, unit in FIELDS:
            label = _label(text + ":")
            label.setAlignment_(NSTextAlignmentRight)
            field = NSTextField.textFieldWithString_("")
            field.cell().setSendsActionOnEndEditing_(True)
            field.setDelegate_(self.delegate)
            self._on(field, lambda name=name: self._commit(name))
            hint = _label("", 11, NSColor.secondaryLabelColor(), wrap=True)
            parts = [label, field, hint] + ([_label(unit)] if unit else [])
            for view in parts:
                self.view.addSubview_(view)
            self.fields[name] = {"label": label, "field": field, "hint": hint, "width": width,
                                 "unit": parts[3] if unit else None}
        self.filter_label = _label("Author filter:")
        self.filter_label.setAlignment_(NSTextAlignmentRight)
        self.filter_popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, 220, 25), False)
        self.filter_popup.addItemsWithTitles_([title for _, title in AUTHOR_FILTERS])
        self._on(self.filter_popup, self._pick_filter)
        self.view.addSubview_(self.filter_label)
        self.view.addSubview_(self.filter_popup)
        self.model_label = _label("Review model:")
        self.model_label.setAlignment_(NSTextAlignmentRight)
        self.model_popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, MODEL_W, 25), False)
        self._on(self.model_popup, self._pick_model)
        self.model_hint = _label("", 11, NSColor.secondaryLabelColor(), wrap=True)
        for view in (self.model_label, self.model_popup, self.model_hint):
            self.view.addSubview_(view)
        self.options = {}  # config key -> (label, pop-up, values)
        for key, text, choices in OPTIONS + CLAUDE_OPTIONS:
            label = _label(text + ":")
            label.setAlignment_(NSTextAlignmentRight)
            popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, 160, 25), False)
            popup.addItemsWithTitles_([title for _, title in choices])
            self._on(popup, lambda key=key: self._pick_option(key))
            self.view.addSubview_(label)
            self.view.addSubview_(popup)
            self.options[key] = (label, popup, [value for value, _ in choices])
        self.agents_label = _label("Subagents:")
        self.agents_label.setAlignment_(NSTextAlignmentRight)
        self.agents_hint = _label("", 11, NSColor.secondaryLabelColor(), wrap=True)
        self.view.addSubview_(self.agents_label)
        self.view.addSubview_(self.agents_hint)
        self.agent_checks = {}
        for name in copilot_review.SUBAGENTS:
            target = self._target(lambda name=name: self._toggle_agent(name))
            box = NSButton.checkboxWithTitle_target_action_(copilot_review.AGENT_LABELS[name], target, "fire:")
            self.view.addSubview_(box)
            self.agent_checks[name] = box
        self.agent_wells = {}  # the checks' colours in the review window; Verification has none
        for name in copilot_review.FINDERS:
            well = NSColorWell.colorWellWithStyle_(NSColorWellStyleMinimal)
            well.setToolTip_(f"The colour of {copilot_review.AGENT_LABELS[name]} in the review window")
            self._on(well, lambda name=name: self._pick_color(name))
            self.view.addSubview_(well)
            self.agent_wells[name] = well
        self.checks = {}
        for name, title, hint in AUTOMATION:
            target = self._target(lambda name=name: self._toggle(name))
            box = NSButton.checkboxWithTitle_target_action_(title, target, "fire:")
            hint = _label(hint, 11, NSColor.secondaryLabelColor(), wrap=True)
            self.view.addSubview_(box)
            self.view.addSubview_(hint)
            self.checks[name] = (box, hint)
        self.account_label = _label("Account:")
        self.account_label.setAlignment_(NSTextAlignmentRight)
        self.account_popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, CONTROL_W, 25), False)
        self._on(self.account_popup, self._pick_account)
        self.claude_hint = _label("", 11, NSColor.secondaryLabelColor(), wrap=True)
        for view in (self.account_label, self.account_popup, self.claude_hint):
            self.view.addSubview_(view)
        self.prompt_button = self._button("Prompts…", lambda: self.actions.show_prompt(None))
        self.close_button = self._button("Close", self.close)

    # building

    def _heading(self, text):
        label = NSTextField.labelWithString_(text)
        label.setFont_(NSFont.systemFontOfSize_weight_(13, NSFontWeightSemibold))
        self.view.addSubview_(label)
        return label

    def _target(self, callback):
        target = SettingsTarget.alloc().init()
        target.callback = callback
        self.targets.append(target)
        return target

    def _on(self, control, callback):
        control.setTarget_(self._target(callback))
        control.setAction_("fire:")

    def _button(self, title, callback, parent=None):
        button = NSButton.buttonWithTitle_target_action_(title, self._target(callback), "fire:")
        button.setBezelStyle_(NSBezelStyleRounded)
        (parent or self.view).addSubview_(button)
        return button

    def _fill_repos(self):
        for view in list(self.repo_box.subviews()):
            view.removeFromSuperview()
        width = WIDTH - 2 * MARGIN
        if not self.repos:
            label = _label("No repos tracked yet. Add one below.", 13, NSColor.secondaryLabelColor())
            label.setFrame_(NSMakeRect(12, (REPO_ROW - 17) / 2, width - 24, 17))
            self.repo_box.addSubview_(label)
        for i, (key, detail, image, admins) in enumerate(self.repos):
            y = i * REPO_ROW
            led = NSImageView.imageViewWithImage_(image)
            led.setFrame_(NSMakeRect(12, y + (REPO_ROW - 14) / 2, 14, 14))
            right = width - 10
            for title, callback in (("Remove", lambda key=key: self._remove(key)),
                                    ("Admins…", lambda key=key, admins=admins: self._edit_admins(key, admins))):
                button = self._button(title, callback, self.repo_box)
                size = button.frame().size
                right -= size.width
                button.setFrameOrigin_(NSMakePoint(right, y + (REPO_ROW - size.height) / 2))
                right -= 4
            name = _label(key)
            name.setFrame_(NSMakeRect(34, y + 5, right - 40, 17))
            info = _label(detail, 11, NSColor.secondaryLabelColor())
            info.setFrame_(NSMakeRect(34, y + 22, right - 40, 14))
            for view in (led, name, info):
                self.repo_box.addSubview_(view)

    def _layout(self):
        inner = WIDTH - 2 * MARGIN
        y = MARGIN

        def place(view, x, width, height):
            view.setFrame_(NSMakeRect(x, y, width, height))

        def heading(name):
            nonlocal y
            y += 6
            place(self.headings[name], MARGIN, inner, 17)
            y += 25

        def hint(label, x, width):
            nonlocal y
            height = _height(label, width)
            place(label, x, width, height)
            y += height

        def field(name):
            nonlocal y
            f = self.fields[name]
            width = f["width"] or CONTROL_W
            y_row = y
            place(f["label"], MARGIN, LABEL_W, 17)
            f["label"].setFrameOrigin_(NSMakePoint(MARGIN, y_row + 3))
            place(f["field"], CONTROL_X, width, 22)
            if f["unit"]:
                f["unit"].setFrame_(NSMakeRect(CONTROL_X + width + 6, y_row + 3, 120, 17))
            y += 26
            hint(f["hint"], CONTROL_X, CONTROL_W)
            y += 10

        heading("Repositories")
        box_h = REPO_ROW * max(1, len(self.repos or ()))
        place(self.repo_box, MARGIN, inner, box_h)
        y += box_h + 10
        track_w = self.track_button.frame().size.width
        place(self.repo_field, MARGIN, inner - track_w - 8, 22)
        self.track_button.setFrameOrigin_(NSMakePoint(WIDTH - MARGIN - track_w, y + (22 - self.track_button.frame().size.height) / 2))
        y += 26
        hint(self.repo_error_label, MARGIN, inner)
        y += 10

        heading("Pull requests")
        field("poll")
        place(self.filter_label, MARGIN, LABEL_W, 17)
        self.filter_label.setFrameOrigin_(NSMakePoint(MARGIN, y + 4))
        place(self.filter_popup, CONTROL_X - 3, 220, 25)  # the pop-up's bezel is inset: line it up with the fields
        y += 34
        for name in ("allow", "block"):
            field(name)
        heading("Copilot reviews")
        field("budget")
        def popups(rows):
            nonlocal y
            for label, popup, width in rows:
                place(label, MARGIN, LABEL_W, 17)
                label.setFrameOrigin_(NSMakePoint(MARGIN, y + 4))
                place(popup, CONTROL_X - 3, width, 25)  # the pop-up's bezel is inset: line it up with the fields
                y += 30

        popups([(self.model_label, self.model_popup, MODEL_W)]
               + [(self.options[key][0], self.options[key][1], 160) for key, _, _ in OPTIONS])
        hint(self.model_hint, CONTROL_X, CONTROL_W)
        y += 12
        place(self.agents_label, MARGIN, LABEL_W, 17)
        self.agents_label.setFrameOrigin_(NSMakePoint(MARGIN, y + 1))
        column = CONTROL_W / 2
        for i, (name, box) in enumerate(self.agent_checks.items()):
            x, row = CONTROL_X + i % 2 * column, y + i // 2 * AGENT_ROW
            well = self.agent_wells.get(name)
            if well:  # its colour, at the start: the checkbox moves right
                well.setFrame_(NSMakeRect(x, row - 1, 26, 20))
            box.setFrame_(NSMakeRect(x + 32, row, column - 32, 18))
        y += (len(self.agent_checks) + 1) // 2 * AGENT_ROW
        hint(self.agents_hint, CONTROL_X, CONTROL_W)
        y += 10
        heading("Automation")
        field("wait")
        for box, label in self.checks.values():
            place(box, CONTROL_X, CONTROL_W, 18)
            y += 20
            hint(label, CONTROL_X + 20, CONTROL_W - 20)
            y += 10
        heading("Explanations")
        popups([(self.options[key][0], self.options[key][1], 160) for key, _, _ in CLAUDE_OPTIONS]
               + [(self.account_label, self.account_popup, CONTROL_W + 3)])
        hint(self.claude_hint, CONTROL_X, CONTROL_W)
        y += 10

        y += 10
        button_h = self.close_button.frame().size.height
        self.prompt_button.setFrameOrigin_(NSMakePoint(MARGIN, y))
        close_w = self.close_button.frame().size.width
        self.close_button.setFrameOrigin_(NSMakePoint(WIDTH - MARGIN - close_w, y))
        height = y + button_h + MARGIN
        self.view.setFrameSize_(NSMakeSize(WIDTH, height))
        if height == self.content_height:
            return  # keep the size I gave the window
        self.content_height = height
        # as tall as the settings, up to the screen's height: then they scroll. It can be resized up to their height.
        width = self._width()
        self.window.setContentMaxSize_(NSMakeSize(width, height))
        self.window.setContentMinSize_(NSMakeSize(width, min(height, 240)))
        frame = self.window.frame()
        new = self.window.frameRectForContentRect_(NSMakeRect(0, 0, width, height))
        room = screen_room(self.window)
        new_height = min(new.size.height, room) if room else new.size.height
        if new_height != frame.size.height:  # grow or shrink downwards: the title bar stays put
            top = frame.origin.y + frame.size.height
            self.window.setFrame_display_(NSMakeRect(frame.origin.x, top - new_height, new.size.width, new_height),
                                          True)

    @staticmethod
    def _width():
        """The window's width: the settings', and a scroll bar's when scroll bars take room (a mouse is attached and
        System Settings shows them always)."""
        style = NSScroller.preferredScrollerStyle()
        return WIDTH + (NSScroller.scrollerWidthForControlSize_scrollerStyle_(NSControlSizeRegular, style)
                        if style == NSScrollerStyleLegacy else 0)

    # showing the config

    def update(self, config, repos, month_spent, budget_share=None, models=(None, []), accounts=(), colors=None):
        """repos: [(owner/repo, status line, LED image, admins comma-separated)]. budget_share: (percentage, rgb) of the budget used.
        models: (the model Copilot uses by default or None, the models it offers).
        accounts: the Claude logins, [(config folder or None for the default, label)].
        colors: the checks' colours in the review window, {agent name: rgb}."""
        self.colors = colors or {}
        self.config, self.month_spent, self.budget_share, self.models = config, month_spent, budget_share, models
        self.accounts = list(accounts)
        if repos != self.repos:
            self.repos = repos
            self._fill_repos()
        self._refresh()

    def _refresh(self):
        config, automation = self.config, self.config["automation"]
        budget = config.get("monthly_budget")
        values = {
            "poll": f'{config["poll_minutes"]:g}',
            "allow": ", ".join(config["allow"]),
            "block": ", ".join(config["block"]),
            "budget": f"{budget:g}" if budget is not None else "",
            "wait": f'{automation["wait_minutes"]:g}',
        }
        hints = {
            "poll": "Each check is one GitHub request per repo and 50 open PRs.",
            "allow": "GitHub logins, separated by commas. Empty: everyone's PRs.",
            "block": "Their PRs never show up in To review.",
            "budget": [(f"{self.month_spent:.1f} AIC used this month", None)]
                      + ([(" (", None), self.budget_share, (")", None)] if self.budget_share else [])
                      + [(". Once the budget is used up, no new review starts. Empty: no limit.", None)],
            "wait": "After the PR is marked ready, pushed to, or replied to in your threads.",
        }
        # the list not in use stays editable, greyed, and keeps its logins for when it's picked
        mode = config["author_filter"]
        self.filter_popup.selectItemAtIndex_([value for value, _ in AUTHOR_FILTERS].index(mode))
        for name in ("allow", "block"):
            if name != mode:
                title = dict(AUTHOR_FILTERS)[name].split(":")[0]
                hints[name] = f"Not in use: pick {title} under Author filter to use it."
            self.fields[name]["label"].setTextColor_(
                NSColor.labelColor() if name == mode else NSColor.disabledControlTextColor())
        for name, f in self.fields.items():
            if name not in self.dirty and f["field"].stringValue() != values[name]:
                f["field"].setStringValue_(values[name])
            error = self.errors.get(name)
            if error:
                f["hint"].setAttributedStringValue_(_colored([(error, NSColor.systemRedColor())]))
            elif isinstance(hints[name], list):
                f["hint"].setAttributedStringValue_(_colored(hints[name]))
            else:
                f["hint"].setAttributedStringValue_(_colored([(hints[name], None)]))
        self._fill_models()
        for key, (_, popup, values) in self.options.items():
            popup.selectItemAtIndex_(values.index(self.config[key]))
        for name, box in self.agent_checks.items():
            box.setState_(int(name not in config["copilot_agents_off"]))
        for name, well in self.agent_wells.items():
            if name in self.colors:
                well.setColor_(NSColor.colorWithSRGBRed_green_blue_alpha_(*self.colors[name], 1.0))
        if self.errors.get("agents"):
            self.agents_hint.setAttributedStringValue_(_colored([(self.errors["agents"], NSColor.systemRedColor())]))
        else:
            self.agents_hint.setAttributedStringValue_(_colored([(
                "The checks run in parallel, then Verification checks their findings against the code: only what it "
                "signs off reaches you. Follow-up runs with them on a PR you commented on before: it checks whether "
                "the author addressed each of your comments, and raises again the ones resolved without a fix. Each "
                "uses its own AI credits. Untick one to skip it in the reviews that start "
                "from now on. Click a colour to change how the comments a check found are marked in the review "
                "window.", None)]))
        for name, (box, _) in self.checks.items():
            box.setState_(int(automation[name]))
        self.checks["push"][0].setEnabled_(automation["explain"] and automation["recheck"])
        self._fill_accounts()
        self.repo_error_label.setStringValue_(self.repo_error or "")
        self._layout()

    def _fill_models(self):
        default, models = self.models
        current = self.config.get("copilot_model")
        entries = [(None, f"Copilot default ({default})" if default else "Copilot default"),
                   ("auto", "Auto: Copilot picks"), ("-", None)]
        entries += [(model, model) for model in models if model != "auto"]
        if current and current not in [value for value, _ in entries]:
            entries.append((current, current))  # not offered (any more): keep showing what's saved
        values = [value for value, _ in entries]
        if values != self.model_values:
            self.model_values = values
            self.model_popup.removeAllItems()
            for value, title in entries:
                if value == "-":
                    self.model_popup.menu().addItem_(NSMenuItem.separatorItem())
                else:
                    self.model_popup.addItemWithTitle_(title)
        self.model_popup.selectItemAtIndex_(values.index(current))
        self.model_hint.setStringValue_(
            "Used by the reviews that start from now on, for the orchestrator and its agents. Copilot default: the "
            "model set in Copilot CLI (/model). Long context is priced higher on the models that have it."
        )

    def _fill_accounts(self):
        current = self.config.get("claude_account")
        accounts = self.accounts or [(None, "~/.claude")]
        if current and current not in [a for a, _ in accounts]:
            accounts.append((current, f"{current} · not found"))  # gone: keep showing what's saved
        self.account_values = [a for a, _ in accounts]
        self.account_popup.removeAllItems()
        self.account_popup.addItemsWithTitles_([label for _, label in accounts])
        self.account_popup.selectItemAtIndex_(self.account_values.index(current))
        self.claude_hint.setStringValue_(
            "Explain, on a comment in the review window, runs Claude Code on this login's subscription, not on AI "
            "credits. To add a login, sign in once with CLAUDE_CONFIG_DIR=~/.claude-<name> claude. The models all "
            "have a 1M context; a smaller one sums up sooner."
        )

    # actions

    def edited(self, field):
        self.dirty.update(name for name, f in self.fields.items() if f["field"] is field)

    def _commit(self, name):
        if name not in self.dirty:
            return  # Return, then leaving the field: one commit is enough
        self.dirty.discard(name)
        text = self.fields[name]["field"].stringValue()
        if name in ("allow", "block"):
            self.errors[name] = self.actions.set_authors(name, text)
        else:
            self.errors[name] = getattr(self.actions, f"set_{name}")(text)
        if self.errors[name]:
            NSBeep()  # the field goes back to the saved value, and the hint says what was wrong
        self._refresh()

    def _track(self):
        text = self.repo_field.stringValue().strip()
        if not text:
            return
        self.repo_error = self.actions.track_repo(text)
        if self.repo_error:
            NSBeep()
        else:
            self.repo_field.setStringValue_("")
        self._refresh()

    def _remove(self, key):
        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Stop tracking {key}?")
        alert.setInformativeText_("Its PRs leave the menu, and their Copilot reviews are deleted.")
        alert.addButtonWithTitle_("Stop tracking")
        alert.addButtonWithTitle_("Cancel")
        if alert.runModal() == NSAlertFirstButtonReturn:
            self.actions.remove_repo(key)

    def _edit_admins(self, key, admins):
        """admins: the repo's admins, comma-separated."""
        alert = NSAlert.alloc().init()
        alert.setMessageText_(f"Admins of {key}")
        alert.setInformativeText_("The tech lead and architects: GitHub logins, separated by commas or spaces. "
                                  "Copilot doesn't ask them to get their own sign-off, and doesn't ask for one "
                                  "that an admin already gave on the PR.")
        field = NSTextField.textFieldWithString_(admins)
        field.setPlaceholderString_("alice, bob")
        field.setFrame_(NSMakeRect(0, 0, 300, 22))
        alert.setAccessoryView_(field)
        alert.addButtonWithTitle_("Save")
        alert.addButtonWithTitle_("Cancel")
        alert.layout()
        alert.window().setInitialFirstResponder_(field)
        if alert.runModal() == NSAlertFirstButtonReturn:
            self.actions.set_admins(key, field.stringValue())

    def _pick_filter(self):
        self.actions.set_author_filter(AUTHOR_FILTERS[self.filter_popup.indexOfSelectedItem()][0])
        self._refresh()

    def _pick_option(self, key):
        _, popup, values = self.options[key]
        self.actions.set_review_option(key, values[popup.indexOfSelectedItem()])
        self._refresh()

    def _pick_account(self):
        self.actions.set_claude_account(self.account_values[self.account_popup.indexOfSelectedItem()])
        self._refresh()

    def _pick_color(self, name):
        rgb = self.agent_wells[name].color().colorUsingColorSpace_(NSColorSpace.sRGBColorSpace())
        self.actions.set_agent_color(name, (rgb.redComponent(), rgb.greenComponent(), rgb.blueComponent()))

    def _pick_model(self):
        self.actions.set_model(self.model_values[self.model_popup.indexOfSelectedItem()])
        self._refresh()

    def _toggle_agent(self, name):
        self.errors["agents"] = self.actions.set_agent(name, bool(self.agent_checks[name].state()))
        if self.errors["agents"]:
            NSBeep()  # the box gets ticked again, and the hint says why
        self._refresh()

    def _toggle(self, name):
        self.actions.set_automation(name, bool(self.checks[name][0].state()))
        self._refresh()  # back off when it asked first and you cancelled

    # the window

    def show(self, suggest=None, focus=None):
        """suggest: a repo to pre-fill the Track field with. focus: the field to put the cursor in."""
        if suggest and not self.repo_field.stringValue():
            self.repo_field.setStringValue_(suggest)
        if not self.window.isVisible():
            self.window.center()
        NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)
        if focus:
            self.window.makeFirstResponder_(self.fields[focus]["field"])

    def close(self):
        self.window.makeFirstResponder_(None)  # commits the field being edited
        self.window.close()
