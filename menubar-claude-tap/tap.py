"""The proxy: forwards every request to the Anthropic API unchanged and records each exchange.

No AppKit here, so the tests can drive it directly.
"""
import copy
import gzip
import http.client
import http.server
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.parse
import uuid
import zlib

VIEWER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "viewer.html")

# Never stored as is: only the kind of credential (API key or OAuth token) is kept.
SECRET_HEADERS = {"x-api-key", "authorization", "proxy-authorization", "cookie", "set-cookie"}
# Belong to one connection, not the message, so they aren't passed on.
HOP_HEADERS = {"connection", "keep-alive", "proxy-connection", "transfer-encoding", "te", "trailer", "upgrade",
               "host", "content-length"}
ID_RE = re.compile(r"^[0-9A-Za-z-]+$")


# --- Recording ----------------------------------------------------------------

def redact(name, value):
    """Keep only the scheme and the token's kind, e.g. `Bearer sk-ant-oat01-…`."""
    if name.lower() not in SECRET_HEADERS:
        return value
    m = re.match(r"(Bearer\s+|Basic\s+)?(sk-ant-[a-z]+\d*-)?", value, re.I)
    return f"{m.group(0)}…" if m.group(0) else "…"


def headers_dict(items):
    """Header pairs as a dict, secrets redacted; a repeated header's values are joined as HTTP allows."""
    out = {}
    for name, value in items:
        value = redact(name, value)
        key = name.lower()
        out[key] = f"{out[key]}, {value}" if key in out else value
    return out


def decode_body(raw, encoding):
    """Undo gzip/deflate for the record; anything else stays bytes."""
    encoding = (encoding or "").strip().lower()
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        return zlib.decompress(raw)
    return raw


def parse_body(raw, content_type):
    """JSON as an object, SSE as a list of events, other text as a string. Returns (kind, value)."""
    if not raw:
        return "empty", None
    content_type = (content_type or "").lower()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "binary", f"<{len(raw)} bytes>"
    if "text/event-stream" in content_type:
        return "sse", parse_sse(text)
    try:
        return "json", json.loads(text)
    except ValueError:
        return "text", text


def parse_sse(text):
    """Server-sent events as [{"event": name, "data": parsed JSON or text}]."""
    events = []
    name, data = None, []
    for line in text.replace("\r\n", "\n").split("\n") + [""]:
        if line == "":
            if data or name:
                payload = "\n".join(data)
                try:
                    payload = json.loads(payload)
                except ValueError:
                    pass
                events.append({"event": name or "message", "data": payload})
            name, data = None, []
        elif line.startswith(":"):
            continue  # comment
        else:
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
    return events


def assemble(events):
    """Rebuild the Message a streamed response adds up to, the way the SDKs' get_final_message() does."""
    message = None
    partial_json = {}
    for event in events:
        data = event["data"]
        if not isinstance(data, dict):
            continue
        kind = data.get("type", event["event"])
        if kind == "message_start":
            message = copy.deepcopy(data.get("message", {}))
            message["content"] = []
        elif message is None:
            if kind == "error":
                return {"type": "error", "error": data.get("error")}
            continue
        elif kind == "content_block_start":
            block = copy.deepcopy(data.get("content_block", {}))
            index = data.get("index", len(message["content"]))
            while len(message["content"]) <= index:
                message["content"].append(None)
            message["content"][index] = block
        elif kind == "content_block_delta":
            index = data.get("index", 0)
            if index >= len(message["content"]) or message["content"][index] is None:
                continue
            block = message["content"][index]
            delta = data.get("delta", {})
            for key, value in delta.items():
                if key == "type":
                    continue
                if key == "partial_json":
                    partial_json[index] = partial_json.get(index, "") + value
                elif key == "citation":
                    block.setdefault("citations", []).append(value)
                elif isinstance(value, str) and isinstance(block.get(key), str):
                    block[key] += value
                elif isinstance(value, list) and isinstance(block.get(key), list):
                    block[key].extend(value)
                else:
                    block[key] = value
        elif kind == "content_block_stop":
            index = data.get("index", 0)
            if index in partial_json and index < len(message["content"]) and message["content"][index] is not None:
                text = partial_json.pop(index)
                try:
                    message["content"][index]["input"] = json.loads(text) if text else {}
                except ValueError:
                    message["content"][index]["input"] = text  # cut off, e.g. at max_tokens
        elif kind == "message_delta":
            message.update(data.get("delta", {}))
            if "usage" in data:
                message.setdefault("usage", {}).update(data["usage"])
        elif kind == "error":
            message["error"] = data.get("error")
    for index, text in partial_json.items():  # stream ended before content_block_stop
        if index < len(message["content"]) and message["content"][index] is not None:
            message["content"][index]["input"] = text
    if message is not None:
        message["content"] = [b for b in message["content"] if b is not None]
    return message


def summarize(ex):
    """The few facts the menu and the viewer's list show for an exchange."""
    req = ex.get("request", {})
    res = ex.get("response") or {}
    body = req.get("body") if isinstance(req.get("body"), dict) else {}
    message = res.get("message") or (res.get("body") if isinstance(res.get("body"), dict) else None) or {}
    usage = message.get("usage") or {}
    error = ex.get("error")
    if not error and isinstance(message.get("error"), dict):
        error = message["error"].get("message") or message["error"].get("type")
    headers = res.get("headers") or {}
    return {
        "id": ex["id"],
        "started": ex["started"],
        "pending": ex.get("pending", False),
        "method": req.get("method"),
        "path": req.get("path"),
        "status": res.get("status"),
        "model": message.get("model") or body.get("model"),
        "stream": bool(body.get("stream")),
        "messages": len(body["messages"]) if isinstance(body.get("messages"), list) else None,
        "tools": len(body["tools"]) if isinstance(body.get("tools"), list) else None,
        "stop_reason": message.get("stop_reason"),
        "usage": {k: usage[k] for k in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                        "cache_creation_input_tokens") if isinstance(usage.get(k), int)},
        "ttfb": ex.get("ttfb"),
        "duration": ex.get("duration"),
        "request_id": headers.get("request-id"),
        "error": error,
    }


class Store:
    """Finished exchanges as JSON files in a folder, the newest `keep` of them; running ones in memory."""

    def __init__(self, folder, keep=200, on_change=None):
        self.folder = folder
        self.keep = keep
        self.on_change = on_change
        self.lock = threading.Lock()
        self.pending = {}  # id -> exchange
        self.index = []  # summaries, oldest first
        os.makedirs(folder, exist_ok=True)
        for name in sorted(os.listdir(folder)):
            if name.endswith(".summary.json"):
                try:
                    with open(os.path.join(folder, name)) as f:
                        self.index.append(json.load(f))
                except (OSError, ValueError):
                    pass

    def _changed(self):
        if self.on_change:
            self.on_change()

    def begin(self, ex):
        ex["pending"] = True
        with self.lock:
            self.pending[ex["id"]] = ex
        self._changed()

    def finish(self, ex):
        ex["pending"] = False
        summary = summarize(ex)
        self._write(f'{ex["id"]}.json', ex)
        self._write(f'{ex["id"]}.summary.json', summary)
        with self.lock:
            self.pending.pop(ex["id"], None)
            self.index.append(summary)
            old, self.index = self.index[:-self.keep] if self.keep else [], self.index[-self.keep:]
        for s in old:
            for suffix in (".json", ".summary.json"):
                try:
                    os.remove(os.path.join(self.folder, s["id"] + suffix))
                except OSError:
                    pass
        self._changed()

    def _write(self, name, data):
        path = os.path.join(self.folder, name)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)

    def summaries(self):
        """Newest first, running ones included."""
        with self.lock:
            running = [summarize(ex) for ex in self.pending.values()]
            done = list(self.index)
        return sorted(running + done, key=lambda s: s["started"], reverse=True)

    def load(self, ex_id):
        if not ID_RE.match(ex_id):
            return None
        with self.lock:
            if ex_id in self.pending:
                return copy.deepcopy(self.pending[ex_id])
        try:
            with open(os.path.join(self.folder, f"{ex_id}.json")) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def clear(self):
        with self.lock:
            ids = [s["id"] for s in self.index]
            self.index = []
        for ex_id in ids:
            for suffix in (".json", ".summary.json"):
                try:
                    os.remove(os.path.join(self.folder, ex_id + suffix))
                except OSError:
                    pass
        self._changed()


def new_id():
    now = time.time()
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now)) + f"-{int(now % 1 * 1000):03d}-{uuid.uuid4().hex[:6]}"


# --- Proxy --------------------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: "TapServer"

    def log_message(self, format, *args):
        pass  # the record is the log

    def do_GET(self):
        self.dispatch()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = do_GET

    def dispatch(self):
        # Only answer requests addressed to this machine by name, so a web page can't reach the
        # recordings through DNS rebinding.
        if self.headers.get("Host", "") not in self.server.allowed_hosts:
            self.reply(403, "application/json", b'{"error": "unexpected Host header"}')
            return
        if self.path == "/__tap" or self.path.startswith("/__tap/"):
            self.serve_viewer()
        else:
            self.proxy()

    def reply(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    # viewer

    def serve_viewer(self):
        path = urllib.parse.urlsplit(self.path).path
        store = self.server.store
        if path in ("/__tap", "/__tap/"):
            with open(VIEWER_PATH, "rb") as f:
                self.reply(200, "text/html; charset=utf-8", f.read())
        elif path == "/__tap/api/exchanges":
            self.reply(200, "application/json", json.dumps(store.summaries()).encode())
        elif path.startswith("/__tap/api/exchanges/"):
            ex = store.load(path.rsplit("/", 1)[1])
            if ex is None:
                self.reply(404, "application/json", b'{"error": "not found"}')
            else:
                self.reply(200, "application/json", json.dumps(ex, ensure_ascii=False).encode())
        else:
            self.reply(404, "application/json", b'{"error": "not found"}')

    # proxy

    def read_request_body(self):
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            body = bytearray()
            while True:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                        pass  # trailers
                    return bytes(body)
                body += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def proxy(self):
        server = self.server
        body = self.read_request_body()
        upstream = server.upstream
        ex = {
            "id": new_id(),
            "started": time.time(),
            "upstream": f"{upstream.scheme}://{upstream.netloc}",
            "request": {"method": self.command, "path": self.path, "headers": headers_dict(self.headers.items())},
            "response": None,
            "error": None,
        }
        req = ex["request"]
        try:
            kind, req["body"] = parse_body(decode_body(body, self.headers.get("Content-Encoding")),
                                           self.headers.get("Content-Type"))
        except (OSError, zlib.error):
            kind, req["body"] = "binary", f"<{len(body)} bytes>"
        req["body_kind"], req["body_bytes"] = kind, len(body)
        server.store.begin(ex)
        try:
            self.forward(ex, body)
        finally:
            ex["duration"] = time.time() - ex["started"]
            server.store.finish(ex)

    def forward(self, ex, body):
        upstream = self.server.upstream
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_HEADERS}
        headers["Host"] = upstream.netloc
        # Ask for an uncompressed response, so the stream can be read and recorded as it passes.
        headers["Accept-Encoding"] = "identity"
        if body or self.command in ("POST", "PUT", "PATCH"):
            headers["Content-Length"] = str(len(body))
        conn_class = http.client.HTTPSConnection if upstream.scheme == "https" else http.client.HTTPConnection
        kwargs = {"context": self.server.ssl_context} if upstream.scheme == "https" else {}
        conn = conn_class(upstream.hostname, upstream.port, timeout=self.server.timeout_seconds, **kwargs)
        try:
            try:
                conn.request(self.command, upstream.path.rstrip("/") + self.path, body=body or None, headers=headers)
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException) as e:
                ex["error"] = f"upstream: {e}"
                payload = json.dumps({"type": "error", "error": {"type": "api_error",
                                                                 "message": f"claude-tap could not reach "
                                                                            f"{ex['upstream']}: {e}"}}).encode()
                self.reply(502, "application/json", payload)
                return
            ex["ttfb"] = time.time() - ex["started"]
            ex["response"] = {"status": resp.status, "reason": resp.reason,
                              "headers": headers_dict(resp.getheaders())}
            raw = self.relay(ex, resp)
            res = ex["response"]
            res["body_bytes"] = len(raw)
            try:
                kind, res["body"] = parse_body(decode_body(raw, resp.getheader("Content-Encoding")),
                                               resp.getheader("Content-Type"))
            except (OSError, zlib.error):
                kind, res["body"] = "binary", f"<{len(raw)} bytes>"
            res["body_kind"] = kind
            if kind == "sse":
                res["events"] = res.pop("body")
                res["message"] = assemble(res["events"])
                res["body"] = None
        finally:
            conn.close()

    def relay(self, ex, resp):
        """Pass the response on as it arrives (streams stay live) and return all its bytes."""
        has_body = self.command != "HEAD" and resp.status not in (204, 304) and resp.status >= 200
        length = resp.getheader("Content-Length")
        chunked = has_body and length is None
        self.send_response_only(resp.status, resp.reason)
        for name, value in resp.getheaders():
            if name.lower() not in HOP_HEADERS:
                self.send_header(name, value)
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        elif length is not None:
            self.send_header("Content-Length", length)
        self.end_headers()
        raw = bytearray()
        client_gone = False
        while has_body:
            try:
                data = resp.read1(65536)
            except (OSError, http.client.HTTPException) as e:
                # End the client's response without its last chunk, so it sees the cut too.
                ex["error"] = f"upstream connection broke mid-response: {e}"
                self.close_connection = True
                return bytes(raw)
            if not data:
                break
            raw += data
            if client_gone:
                continue
            try:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data) if chunked else data)
                self.wfile.flush()
            except OSError:
                client_gone = True  # keep reading: the record still gets the whole response
                ex["error"] = "the client closed the connection before the response ended"
                self.close_connection = True
        if chunked and not client_gone:
            try:
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                self.close_connection = True
        return bytes(raw)


class TapServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, upstream, store, host="127.0.0.1", timeout_seconds=900):
        self.upstream = urllib.parse.urlsplit(upstream)
        self.store = store
        self.timeout_seconds = timeout_seconds
        self.ssl_context = ssl.create_default_context()
        super().__init__((host, port), Handler)
        port = self.server_address[1]
        self.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    @property
    def port(self):
        return self.server_address[1]

    def start(self):
        threading.Thread(target=self.serve_forever, daemon=True).start()
        return self


def is_listening(port, host="127.0.0.1"):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0
