"""Claude Tap: a local proxy between Claude Code and the Anthropic API, with the calls listed in the menu bar.

Start Claude Code with ANTHROPIC_BASE_URL=http://127.0.0.1:<port> and every request it sends, and every response it
gets, is recorded. The menu lists the recent ones; the viewer in the browser shows each one in full.
"""
import argparse
import json
import os
import sys
import time
from functools import partial

import rumps
from AppKit import (
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSImage,
    NSImageLeading,
    NSMenu,
    NSMenuItem,
    NSPasteboard,
    NSPasteboardTypeString,
    NSWorkspace,
)
from Foundation import NSURL
from PyObjCTools import AppHelper

import tap

APP_NAME = "menubar-claude-tap"
SUPPORT_DIR = rumps.application_support(APP_NAME)
CONFIG_PATH = os.path.join(SUPPORT_DIR, "config.json")
DATA_DIR = os.path.join(SUPPORT_DIR, "exchanges")
DEFAULTS = {"port": 8790, "upstream": "https://api.anthropic.com", "keep": 200}
MENU_ROWS = 15


def load_config():
    config = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH) as f:
            config.update(json.load(f))
    except FileNotFoundError:
        pass
    except ValueError as e:
        raise ValueError(f"{CONFIG_PATH}: {e}")
    return config


def base_url(config):
    return f'http://127.0.0.1:{config["port"]}'


def start_command(config):
    return f"ANTHROPIC_BASE_URL={base_url(config)} claude"


def tokens(n):
    return f"{n / 1000:.0f}k" if n >= 10000 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def describe(s):
    """A recorded call as (title, subtitle) for its menu row."""
    when = time.strftime("%H:%M:%S", time.localtime(s["started"]))
    path = (s.get("path") or "").split("?")[0]
    title = f'{when}  {s.get("model") or path}'
    bits = [] if path == "/v1/messages" else [f'{s.get("method")} {path}']
    u = s.get("usage") or {}
    if s.get("pending"):
        bits.append("in flight…")
    elif s.get("status") is None:
        bits.append(f'failed: {s.get("error") or "no response"}')
    else:
        if s["status"] >= 400:
            bits.append(f'HTTP {s["status"]}' + (f': {s["error"]}' if s.get("error") else ""))
        if "output_tokens" in u:
            prompt = sum(u.get(k, 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
            part = f"{tokens(prompt)} in"
            if u.get("cache_read_input_tokens") and prompt:
                part += f' ({round(100 * u["cache_read_input_tokens"] / prompt)}% cached)'
            bits += [part, f'{tokens(u["output_tokens"])} out']
        if s.get("stop_reason"):
            bits.append(s["stop_reason"])
        if s.get("duration") is not None:
            bits.append(f'{s["duration"]:.1f} s')
    return title, " · ".join(bits)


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

class ClaudeTapApp(rumps.App):
    def __init__(self):
        super().__init__("Claude Tap", title="⇄", quit_button=None)
        # Menu bar only: no Dock icon.
        NSApplication.sharedApplication().setActivationPolicy_(NSApplicationActivationPolicyAccessory)
        self.error = None
        self.server = None
        self.refresh_queued = False
        self.shown = None
        try:
            self.config = load_config()
        except ValueError as e:
            self.config, self.error = dict(DEFAULTS), str(e)
        self.store = tap.Store(DATA_DIR, keep=self.config["keep"], on_change=self._changed)
        if not self.error:
            try:
                self.server = tap.TapServer(self.config["port"], self.config["upstream"], self.store).start()
            except OSError as e:
                self.error = f'Port {self.config["port"]}: {e.strerror or e}'
        rumps.events.before_start.register(self._on_start)

    def _on_start(self):
        install_edit_menu()
        button = self._nsapp.nsstatusitem.button()
        image = NSImage.imageWithSystemSymbolName_accessibilityDescription_("arrow.left.arrow.right", "Claude Tap")
        if image is not None:
            image.setTemplate_(True)
            button.setImage_(image)
            button.setImagePosition_(NSImageLeading)
        self._render()

    def _changed(self):
        """Called from the proxy's threads: render once on the main thread, however many calls changed."""
        if not self.refresh_queued:
            self.refresh_queued = True
            AppHelper.callAfter(self._render)

    def _render(self):
        self.refresh_queued = False
        summaries = self.store.summaries()
        running = sum(1 for s in summaries if s["pending"])
        button = self._nsapp.nsstatusitem.button()
        has_image = button.image() is not None
        button.setTitle_(f" {running}" if running else ("" if has_image else "⇄"))
        if self.error:
            button.setTitle_(" !" if has_image else "⇄ !")
        rows = [(s["id"], describe(s)) for s in summaries[:MENU_ROWS]]
        if rows != self.shown or not self.menu:
            self.shown = rows
            self._build_menu(summaries[:MENU_ROWS])
            self.menu._menu.update()

    @classmethod
    def _forget_items(cls, menu):
        # rumps registers every MenuItem in a class-level dict and clear() doesn't drop them
        for item in menu.values():
            if isinstance(item, rumps.MenuItem):
                rumps.rumps.NSApp._ns_to_py_and_callback.pop(item._menuitem, None)
                cls._forget_items(item)

    def _build_menu(self, recent):
        self._forget_items(self.menu)
        self.menu.clear()
        items = []
        if self.error:
            status = rumps.MenuItem("Not recording")
            status._menuitem.setSubtitle_(self.error)
        else:
            status = rumps.MenuItem(f"Listening on {base_url(self.config)}")
            status._menuitem.setSubtitle_(f'→ {self.config["upstream"]}')
        items.append(status)
        copy = rumps.MenuItem("Copy start command", callback=self.copy_command)
        copy._menuitem.setSubtitle_(start_command(self.config))
        items += [copy, rumps.MenuItem("Open viewer", callback=lambda _: self.open_viewer()), None]

        if recent:
            # placeholder titles: rumps keys items by title and skips duplicates
            for s in recent:
                item = rumps.MenuItem(s["id"], callback=partial(self.open_viewer, s["id"]))
                title, subtitle = describe(s)
                item._menuitem.setTitle_(title)
                item._menuitem.setSubtitle_(subtitle)
                items.append(item)
        else:
            items.append(rumps.MenuItem("No calls recorded yet"))
        items.append(None)
        if recent:
            items.append(rumps.MenuItem("Clear history", callback=self.clear))
        items.append(rumps.MenuItem("Show recordings in Finder", callback=self.reveal))
        items.append(rumps.MenuItem("Quit", callback=rumps.quit_application))
        self.menu.update(items)

    # actions

    def copy_command(self, _):
        board = NSPasteboard.generalPasteboard()
        board.clearContents()
        board.setString_forType_(start_command(self.config), NSPasteboardTypeString)

    def open_viewer(self, ex_id=None, _=None):
        url = f"{base_url(self.config)}/__tap/" + (f"#{ex_id}" if ex_id else "")
        NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url))

    def clear(self, _):
        if rumps.alert("Clear history?", "Deletes every recorded call.", ok="Clear", cancel="Cancel") == 1:
            self.store.clear()

    def reveal(self, _):
        NSWorkspace.sharedWorkspace().openURL_(NSURL.fileURLWithPath_(DATA_DIR))


# --- CLI ---------------------------------------------------------------------

def cli(argv):
    parser = argparse.ArgumentParser(
        prog="claude_tap",
        description="Records what Claude Code sends to the Anthropic API and what it gets back. Run without a "
        "command to start the menu bar app (the proxy).",
        epilog=f"Config: {CONFIG_PATH}\nRecordings: {DATA_DIR}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "claude", help="start Claude Code through the tap",
        description="Start Claude Code with ANTHROPIC_BASE_URL pointing at the tap. Arguments are passed on to claude.",
        epilog="examples:\n  claude_tap claude\n  claude_tap claude -p 'say hi' --model haiku",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    run.add_argument("args", nargs=argparse.REMAINDER, help="arguments for claude")
    commands.add_parser("list", help="show the recent calls", description="Print one line per recorded call, newest first.")
    commands.add_parser("help", help="show this help and every command's parameters")
    if argv[0] == "claude":  # everything after it is claude's, flags included
        args = argparse.Namespace(command="claude", args=argv[1:])
    else:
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
        sys.exit(str(e))

    if args.command == "claude":
        if not tap.is_listening(config["port"]):
            sys.exit(f'The tap isn\'t running on port {config["port"]}. Start it first: claude-tap')
        env = dict(os.environ, ANTHROPIC_BASE_URL=base_url(config))
        os.execvpe("claude", ["claude", *args.args], env)

    if args.command == "list":
        for s in tap.Store(DATA_DIR, keep=config["keep"]).summaries():
            title, subtitle = describe(s)
            print(f'{s["id"]}  {title}  {subtitle}')


if __name__ == "__main__":
    if len(sys.argv) > 1:
        cli(sys.argv[1:])
    else:
        ClaudeTapApp().run()
