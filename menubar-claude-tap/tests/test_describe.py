"""The menu row text for a recorded call."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import claude_tap as m  # noqa: E402


def summary(**kw):
    s = {"id": "x", "started": 0, "pending": False, "method": "POST", "path": "/v1/messages?beta=true",
         "status": 200, "model": "claude-opus-5-5", "usage": {}, "stop_reason": None, "duration": None, "error": None}
    s.update(kw)
    return s


def test_finished_message_call():
    s = summary(usage={"input_tokens": 200, "cache_read_input_tokens": 9000, "cache_creation_input_tokens": 800,
                       "output_tokens": 1234}, stop_reason="end_turn", duration=3.21)
    title, subtitle = m.describe(s)
    assert title.endswith("  claude-opus-5-5")
    assert subtitle == "10k in (90% cached) · 1.2k out · end_turn · 3.2 s"


def test_other_endpoints_running_and_failed_calls():
    assert m.describe(summary(path="/v1/messages/count_tokens", usage={"input_tokens": 5}))[1] \
        == "POST /v1/messages/count_tokens"
    assert m.describe(summary(pending=True, status=None))[1] == "in flight…"
    assert m.describe(summary(status=None, error="upstream: refused"))[1] == "failed: upstream: refused"
    assert m.describe(summary(status=429, error="rate limited"))[1] == "HTTP 429: rate limited"
