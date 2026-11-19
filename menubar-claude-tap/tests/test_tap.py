"""The proxy and its records, against a fake Anthropic API on localhost. Nothing reaches the network."""
import http.client
import http.server
import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tap  # noqa: E402

STREAM = [
    ("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5", "content": [],
        "stop_reason": None, "usage": {"input_tokens": 12, "cache_read_input_tokens": 3000,
                                       "cache_creation_input_tokens": 40, "output_tokens": 1}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0,
                             "content_block": {"type": "thinking", "thinking": "", "signature": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "thinking_delta", "thinking": "Let me "}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "thinking_delta", "thinking": "check."}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "signature_delta", "signature": "sig=="}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("ping", {"type": "ping"}),
    ("content_block_start", {"type": "content_block_start", "index": 1,
                             "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 1,
                             "delta": {"type": "text_delta", "text": "Hello"}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 1,
                             "delta": {"type": "text_delta", "text": " there"}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 1}),
    ("content_block_start", {"type": "content_block_start", "index": 2, "content_block": {
        "type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 2,
                             "delta": {"type": "input_json_delta", "partial_json": '{"command": "l'}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 2,
                             "delta": {"type": "input_json_delta", "partial_json": 's -la"}'}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 2}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                       "usage": {"output_tokens": 57}}),
    ("message_stop", {"type": "message_stop"}),
]


def sse(events):
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events)


# --- Parsing --------------------------------------------------------------------

def test_stream_adds_up_to_the_final_message():
    message = tap.assemble(tap.parse_sse(sse(STREAM)))
    assert message["content"] == [
        {"type": "thinking", "thinking": "Let me check.", "signature": "sig=="},
        {"type": "text", "text": "Hello there"},
        {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls -la"}},
    ]
    assert message["stop_reason"] == "tool_use"
    assert message["usage"] == {"input_tokens": 12, "cache_read_input_tokens": 3000,
                                "cache_creation_input_tokens": 40, "output_tokens": 57}


def test_sse_with_crlf_comments_and_multiline_data():
    events = tap.parse_sse(': keep-alive\r\nevent: a\r\ndata: {"x":\r\ndata: 1}\r\n\r\ndata: plain\r\n\r\n')
    assert events == [{"event": "a", "data": {"x": 1}}, {"event": "message", "data": "plain"}]


def test_stream_cut_off_keeps_the_partial_tool_input():
    cut = [e for e in STREAM if e[0] != "message_stop"][:13]  # ends in the middle of the tool input
    message = tap.assemble(tap.parse_sse(sse(cut)))
    assert message["content"][2]["input"] == '{"command": "l'
    assert message["stop_reason"] is None


def test_error_event_before_the_message():
    error = {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}
    assert tap.assemble(tap.parse_sse(sse([("error", error)]))) == error


def test_citations_are_collected():
    events = [
        ("message_start", {"type": "message_start", "message": {"content": [], "usage": {}}}),
        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "citations_delta", "citation": {"cited_text": "a"}}}),
        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                 "delta": {"type": "citations_delta", "citation": {"cited_text": "b"}}}),
    ]
    block = tap.assemble(tap.parse_sse(sse(events)))["content"][0]
    assert block["citations"] == [{"cited_text": "a"}, {"cited_text": "b"}]


@pytest.mark.parametrize("name, value, expected", [
    ("Authorization", "Bearer sk-ant-oat01-abcdef123", "Bearer sk-ant-oat01-…"),
    ("x-api-key", "sk-ant-api03-abcdef123", "sk-ant-api03-…"),
    ("Authorization", "Bearer something-else", "Bearer …"),
    ("x-api-key", "whatever", "…"),
    ("anthropic-beta", "a,b", "a,b"),
])
def test_secrets_are_redacted_to_their_kind(name, value, expected):
    assert tap.redact(name, value) == expected


# --- Store ----------------------------------------------------------------------

def exchange(n, started):
    return {"id": f"20261118-000000-000-{n:06d}", "started": started, "request": {"method": "POST", "path": "/v1/messages",
            "body": {"model": "claude-haiku-5-5", "messages": []}}, "response": {"status": 200, "headers": {}}}


def test_store_keeps_the_newest_and_reloads_them(tmp_path):
    store = tap.Store(str(tmp_path), keep=2)
    for n in range(3):
        ex = exchange(n, 100 + n)
        store.begin(ex)
        store.finish(ex)
    assert [s["id"][-1] for s in store.summaries()] == ["2", "1"]
    assert len(os.listdir(tmp_path)) == 4  # a record and a summary each
    assert store.load(exchange(0, 0)["id"]) is None

    again = tap.Store(str(tmp_path), keep=2)
    assert [s["id"][-1] for s in again.summaries()] == ["2", "1"]
    assert again.load(exchange(2, 0)["id"])["request"]["body"]["model"] == "claude-haiku-5-5"

    again.clear()
    assert again.summaries() == [] and os.listdir(tmp_path) == []


def test_store_shows_running_calls_and_refuses_odd_ids(tmp_path):
    store = tap.Store(str(tmp_path))
    ex = exchange(1, 100)
    store.begin(ex)
    assert store.summaries()[0]["pending"] is True
    assert store.load("../config") is None


# --- Proxy ----------------------------------------------------------------------

class FakeAPI(http.server.BaseHTTPRequestHandler):
    """Answers like the Anthropic API: a stream for stream=true, JSON otherwise. Remembers what it got."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeAPI.seen.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("request-id", "req_123")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for name, data in STREAM:
                chunk = sse([(name, data)]).encode()
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
        else:
            payload = json.dumps({"type": "error", "error": {"type": "invalid_request_error",
                                                             "message": "max_tokens: required"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)


@pytest.fixture
def api():
    FakeAPI.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


@pytest.fixture
def proxy(api, tmp_path):
    server = tap.TapServer(0, api, tap.Store(str(tmp_path / "rec"))).start()
    yield server
    server.shutdown()


def call(proxy, body, host=None, method="POST", path="/v1/messages?beta=true"):
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer sk-ant-oat01-SECRET",
               "anthropic-version": "2023-06-01", "Accept-Encoding": "gzip, br"}
    if host:
        headers["Host"] = host
    conn.request(method, path, body=json.dumps(body) if body is not None else None, headers=headers)
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp, data


def test_stream_passes_through_unchanged_and_is_recorded(proxy):
    body = {"model": "claude-opus-5-5", "max_tokens": 100, "stream": True,
            "messages": [{"role": "user", "content": "hi"}]}
    resp, data = call(proxy, body)
    assert resp.status == 200 and resp.getheader("request-id") == "req_123"
    assert data.decode() == sse(STREAM)

    upstream = FakeAPI.seen[0]
    assert upstream["path"] == "/v1/messages?beta=true"
    assert upstream["headers"]["Authorization"] == "Bearer sk-ant-oat01-SECRET"  # the real credential goes on
    assert upstream["headers"]["Accept-Encoding"] == "identity"
    assert upstream["body"] == body

    [summary] = proxy.store.summaries()
    assert summary["model"] == "claude-opus-5-5" and summary["stop_reason"] == "tool_use"
    assert summary["usage"]["output_tokens"] == 57 and summary["request_id"] == "req_123"
    record = proxy.store.load(summary["id"])
    assert record["request"]["body"] == body
    assert record["request"]["headers"]["authorization"] == "Bearer sk-ant-oat01-…"
    assert "SECRET" not in json.dumps(record)
    assert len(record["response"]["events"]) == len(STREAM)
    assert record["response"]["message"]["content"][1]["text"] == "Hello there"


def test_json_error_response_is_recorded(proxy):
    resp, data = call(proxy, {"model": "claude-opus-5-5", "messages": []})
    assert resp.status == 400 and json.loads(data)["error"]["type"] == "invalid_request_error"
    [summary] = proxy.store.summaries()
    assert summary["status"] == 400 and summary["error"] == "max_tokens: required"


def test_viewer_and_api_are_served_locally(proxy):
    call(proxy, {"model": "m", "messages": []})
    resp, data = call(proxy, None, method="GET", path="/__tap/")
    assert resp.status == 200 and b"<title>Claude Tap</title>" in data
    resp, data = call(proxy, None, method="GET", path="/__tap/api/exchanges")
    [summary] = json.loads(data)
    resp, data = call(proxy, None, method="GET", path=f'/__tap/api/exchanges/{summary["id"]}')
    assert json.loads(data)["request"]["body"]["model"] == "m"
    assert len(FakeAPI.seen) == 1  # viewer requests stay local


def test_other_hosts_are_refused(proxy):
    resp, _ = call(proxy, None, method="GET", path="/__tap/api/exchanges", host="evil.example:80")
    assert resp.status == 403


def test_unreachable_upstream_gives_a_502_and_a_record(tmp_path):
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAPI) as closed:
        port = closed.server_address[1]  # bound, then closed: nothing listens there
    server = tap.TapServer(0, f"http://127.0.0.1:{port}", tap.Store(str(tmp_path))).start()
    try:
        resp, data = call(server, {"model": "m", "messages": []})
        assert resp.status == 502 and json.loads(data)["type"] == "error"
        [summary] = server.store.summaries()
        assert summary["status"] is None and summary["error"].startswith("upstream:")
    finally:
        server.shutdown()
