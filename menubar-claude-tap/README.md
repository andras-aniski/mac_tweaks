# menubar-claude-tap

Shows what Claude Code sends to the Anthropic API and what it gets back (built with [rumps](https://github.com/jaredks/rumps)). It is a small proxy on your Mac: Claude Code talks to it instead of `api.anthropic.com`, and it passes every call on unchanged while recording the request, the response and their metadata. It's for learning how the API is used: the system prompt, tools, messages, caching, streaming and token usage.

| Menu bar | Menu |
|---|---|
| <img src="screenshots/idle.png" width="40" alt="Menu bar item"> | <img src="screenshots/menu.png" width="351" alt="Menu"> |

<img src="screenshots/viewer.png" width="1280" alt="Viewer">

## Features

- **Recording**: every call a Claude Code started through the tap makes is recorded: request headers and body, response headers and body, and timings. Your API key or OAuth token is never stored; only its kind is kept (`sk-ant-oat01-…`).
- **Recent calls**: the menu lists the last 15 calls with model, prompt and output tokens, the share served from the cache, stop reason and duration. Click one to open it in the viewer. While calls are running, their count shows next to the menu bar icon.
- **Viewer**: **Open viewer** opens a page in the browser with every recorded call. For each call:
  - **Overview**: timings, token usage with what each number means, the main parameters (model, `max_tokens`, `thinking`, effort), where the cache breakpoints are, the stop reason, the `anthropic-beta` features used and the rate limit headers.
  - **Request**: the system prompt, every tool definition and the whole conversation, block by block.
  - **Response**: for a streamed reply, the server-sent events and the message they add up to.
  - **Headers** and **Raw JSON**, with buttons to copy the request or response JSON.
- **Filter**: the viewer's search box filters by model, path or id; **/v1/messages only** hides Claude Code's other calls (token counting, startup checks).
- **Start command**: **Copy start command** copies the line that starts Claude Code through the tap.
- **History**: the last 200 calls are kept, also across restarts. **Clear history** deletes them all, **Show recordings in Finder** opens their folder.

## How it works

- The tap listens on `http://127.0.0.1:8790` and forwards everything to `https://api.anthropic.com`, path, headers and body unchanged. It only asks for an uncompressed response (`Accept-Encoding: identity`), so it can read the stream as it passes. Streamed replies reach Claude Code as they arrive.
- Only a Claude Code started with `ANTHROPIC_BASE_URL` pointing at the tap goes through it. Others, including ones already running, talk to the API directly as before.
- It works with an API key and with a Claude subscription login: the credential just passes through.
- The viewer is served by the tap itself, at `http://127.0.0.1:8790/__tap/`. It answers only requests addressed to `127.0.0.1` or `localhost`.
- Recordings are JSON files in `~/Library/Application Support/menubar-claude-tap/exchanges/`, one per call. They hold everything Claude saw and wrote, including the files it read, so treat them like your conversations.
- Settings are in `~/Library/Application Support/menubar-claude-tap/config.json`, all optional: `port` (default `8790`), `upstream` (default `https://api.anthropic.com`) and `keep`, the number of calls kept (default `200`). Restart the app after changing them.

## Setup

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## Tests

The proxy is covered by tests against a fake API on localhost: passing calls through unchanged, recording them without the credential, putting a stream back together, and keeping only the newest calls. The menu isn't; check it by hand.

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest tests
```

## Run

```sh
.venv/bin/python claude_tap.py
```

To keep it running after the terminal is closed, start it with `nohup` as described in [menubar-pr-watchlist](../menubar-pr-watchlist/README.md#run-without-keeping-a-terminal-open):

```sh
nohup .venv/bin/python claude_tap.py >/dev/null 2>&1 & disown
```

Stop it with **Quit** in its menu. A Claude Code started through the tap can't reach the API while the tap is stopped.

## Use it with Claude Code

Start Claude Code with `ANTHROPIC_BASE_URL` set to the tap. **Copy start command** in the menu copies this line:

```sh
ANTHROPIC_BASE_URL=http://127.0.0.1:8790 claude
```

Or let the command line do it. It checks that the tap is running first, and passes any arguments on to `claude`:

```sh
.venv/bin/python claude_tap.py claude
```

To list the recorded calls in the terminal:

```sh
.venv/bin/python claude_tap.py list
```

`.venv/bin/python claude_tap.py help` shows every command.
