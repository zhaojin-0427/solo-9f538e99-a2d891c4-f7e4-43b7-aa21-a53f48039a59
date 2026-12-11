"""Stdlib-only HTTP API for the candump parser.

Endpoints
---------
``GET  /healthz``            -> ``{"status":"ok", ...}``
``GET  /``                   -> short usage / schema info
``POST /api/parse``          -> parse an uploaded candump log

Accepted upload encodings for ``POST /api/parse`` (aliases ``/parse``,
``/v1/parse``, ``/api/v1/parse``, ``/upload``):

1. ``multipart/form-data`` with a file part (field name ``file``/``log``/
   ``upload``/any field carrying a filename);
2. raw body (``Content-Type: application/octet-stream`` or text/*) containing
   the candump log — e.g. ``curl --data-binary @capture.log``;
3. ``application/json`` with ``{"log": "<text>"}`` / ``{"content": ...}`` /
   ``{"log_b64": "..."}`` (small logs only).

Query options: ``?first_timeout_ms=50&pending_extend_ms=5000&virtual_dt_ms=1``
and ``?format=jsonl`` for a streaming JSON-lines response.

The response is a streaming ``canuds-parse/v1`` envelope; uploads are spooled
to a temporary file and parsed line-by-line, so neither request upload nor
parsing buffers the whole capture in memory.
"""

from __future__ import annotations

import base64
import io
import json
import os
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from . import SCHEMA, __version__
from .engine import EngineOptions

PARSE_PATHS = {
    "/api/parse", "/parse", "/v1/parse", "/api/v1/parse", "/upload",
    "/api/upload",
}
MAX_JSON_BODY = 64 * 1024 * 1024


def _options_from_query(query: dict[str, list[str]]) -> EngineOptions:
    def f(name: str, default: float) -> float:
        try:
            return float(query.get(name, [default])[0])
        except (ValueError, IndexError):
            return default

    opts = EngineOptions()
    ft = f("first_timeout_ms", 50.0)
    pe = f("pending_extend_ms", 5000.0)
    vd = f("virtual_dt_ms", 1.0)
    if ft > 0:
        opts.first_timeout_s = ft / 1000.0
    if pe > 0:
        opts.pending_extend_s = pe / 1000.0
    if vd >= 0:
        opts.virtual_dt_s = vd / 1000.0
    return opts


class _MultipartPart:
    def __init__(self, headers: dict[str, str], rfile):
        self.headers = headers
        self.rfile = rfile
        self.name: Optional[str] = None
        self.filename: Optional[str] = None
        self.content_type: Optional[str] = None
        cd = headers.get("content-disposition", "")
        for token in cd.split(";"):
            token = token.strip()
            if token.startswith("name="):
                self.name = token[5:].strip('"')
            elif token.startswith("filename="):
                self.filename = token[9:].strip('"') or None
        self.content_type = headers.get("content-type")


def _read_headers(rfile) -> dict[str, str]:
    headers: dict[str, str] = {}
    while True:
        line = rfile.readline()
        if not line or line in (b"\r\n", b"\n"):
            break
        try:
            text = line.decode("utf-8", errors="replace").rstrip("\r\n")
        except Exception:
            continue
        if ":" in text:
            k, v = text.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return headers


def _stream_part_to_file(rfile, boundary: bytes, dest) -> bool:
    """Stream one multipart part body to ``dest`` until the boundary marker.

    Returns True if a boundary marker was found.  A rolling buffer keeps the
    scan memory bounded by the marker length regardless of upload size.
    """
    marker = b"\r\n--" + boundary
    keep_len = len(marker) - 1
    buf = b""
    found = False
    while True:
        # read1() performs at most one underlying recv and returns as soon as
        # data is available; plain read(1 MiB) would try to fill the request
        # and block on the keep-alive socket after the part body is complete.
        chunk = rfile.read1(1 << 20)
        if not chunk:
            break
        data = buf + chunk
        idx = data.find(marker)
        if idx >= 0:
            dest.write(data[:idx])
            found = True
            break
        if keep_len > 0 and len(data) > keep_len:
            dest.write(data[:-keep_len])
            buf = data[-keep_len:]
        else:
            buf = data
    if not found and buf:
        dest.write(buf)
    return found


def _drain_part(rfile, boundary: bytes) -> None:
    marker = b"\r\n--" + boundary
    keep_len = len(marker) - 1
    buf = b""
    while True:
        chunk = rfile.read1(1 << 20)
        if not chunk:
            return
        data = buf + chunk
        if marker in data:
            return
        buf = data[-keep_len:] if len(data) > keep_len else data


def _spool_multipart(rfile, content_type: str, tmp_dir: str) -> tuple[Optional[str], Optional[str]]:
    """Find the file part and spool it; returns (temp_path, filename)."""
    m = None
    for token in content_type.split(";"):
        token = token.strip()
        if token.startswith("boundary="):
            m = token[len("boundary="):].strip('"')
            break
    if not m:
        raise ValueError("multipart Content-Type lacks a boundary")
    boundary = m.encode("utf-8")

    first = rfile.readline()
    if not first:
        raise ValueError("empty multipart body")
    if not first.lstrip().startswith(b"--" + boundary):
        # Some clients prepend a preamble; scan forward to the first boundary.
        # (readline-based skip is enough for the preamble line.)
        if boundary not in first:
            while True:
                line = rfile.readline()
                if not line:
                    raise ValueError("multipart boundary not found")
                if line.startswith(b"--" + boundary):
                    break

    tmp_path = None
    filename = None
    while True:
        headers = _read_headers(rfile)
        if not headers:
            break
        part = _MultipartPart(headers, rfile)
        fd, path = tempfile.mkstemp(prefix="canuds-upload-", suffix=".log", dir=tmp_dir)
        with os.fdopen(fd, "wb") as dest:
            if part.filename is not None or (part.name in ("file", "log", "upload", "candump")):
                _stream_part_to_file(rfile, boundary, dest)
                tmp_path = path
                filename = part.filename or f"{part.name or 'upload'}.log"
            else:
                # Non-file field: drain its body and discard the temp file.
                os.close(fd)
                os.unlink(path)
                _drain_part(rfile, boundary)
        if tmp_path is not None:
            break
        # After a drained part the reader is positioned at the boundary line's
        # following CRLF; the next readline yields the next boundary line only
        # if the scanner stopped exactly at marker. Our scanner consumes up to
        # the marker but not the following "\r\n"/"--"; re-sync below.
        _resync_to_boundary(rfile, boundary)
    return tmp_path, filename


def _resync_to_boundary(rfile, boundary: bytes) -> None:
    """Read lines until a line beginning with ``--boundary``."""
    target = b"--" + boundary
    for _ in range(16):
        line = rfile.readline()
        if not line:
            return
        if line.startswith(target):
            return


def _spool_raw(rfile, length: Optional[int], tmp_dir: str) -> str:
    fd, path = tempfile.mkstemp(prefix="canuds-upload-", suffix=".log", dir=tmp_dir)
    with os.fdopen(fd, "wb") as dest:
        remaining = length if length is not None else -1
        while remaining != 0:
            want = min(1 << 20, remaining) if remaining > 0 else 1 << 20
            chunk = rfile.read(want)
            if not chunk:
                break
            dest.write(chunk)
            if remaining > 0:
                remaining -= len(chunk)
    return path


def _spool_json_body(rfile, length: int, tmp_dir: str) -> str:
    raw = rfile.read(length) if length else rfile.read(MAX_JSON_BODY + 1)
    if len(raw) > MAX_JSON_BODY:
        raise ValueError("JSON body too large; use multipart/raw upload for large logs")
    try:
        obj = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"invalid JSON body: {exc}") from exc
    text = None
    if isinstance(obj, dict):
        for key in ("log", "content", "data", "candump", "text"):
            v = obj.get(key)
            if isinstance(v, str):
                text = v
                break
        if text is None and isinstance(obj.get("log_b64"), str):
            text = base64.b64decode(obj["log_b64"]).decode("utf-8", errors="replace")
    if text is None:
        raise ValueError('JSON body must be an object with a "log" string (or log_b64)')
    fd, path = tempfile.mkstemp(prefix="canuds-upload-", suffix=".log", dir=tmp_dir)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


class CanUdsHandler(BaseHTTPRequestHandler):
    server_version = f"canuds/{__version__}"
    protocol_version = "HTTP/1.1"

    # -- quiet logging -----------------------------------------------------
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        try:
            print(f"[canuds-api] {self.address_string()} - {fmt % args}", flush=True)
        except Exception:
            pass

    # -- helpers -----------------------------------------------------------
    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass
        self.close_connection = True

    def _send_text(self, status: int, text: str, ctype: str = "text/plain; charset=utf-8") -> None:
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass
        self.close_connection = True

    # -- GET ---------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path in ("/healthz", "/health", "/ready"):
            self._send_json(200, {
                "status": "ok", "service": "canuds", "version": __version__,
                "schema": SCHEMA,
            })
            return
        if parsed.path in ("/", "/index.html", "/docs"):
            self._send_json(200, {
                "service": "canuds",
                "version": __version__,
                "schema": SCHEMA,
                "endpoints": {
                    "health": "GET /healthz",
                    "parse": "POST /api/parse (multipart file field or raw candump body)",
                },
                "examples": [
                    "curl -sS -F file=@capture.log http://127.0.0.1:8080/api/parse",
                    "curl -sS --data-binary @capture.log -H 'Content-Type: application/octet-stream' http://127.0.0.1:8080/api/parse",
                    "curl -sS -F file=@capture.log 'http://127.0.0.1:8080/api/parse?format=jsonl'",
                ],
                "addressing": {
                    "functional_request": "0x7DF",
                    "physical_requests": ["0x7E0..0x7E7"],
                    "response_ids": ["0x7E8..0x7EF"],
                },
                "timing": {"first_response_ms": 50, "after_0x78_extend_ms": 5000},
            })
            return
        self._send_json(404, {"error": "not_found", "path": parsed.path})

    # -- POST --------------------------------------------------------------
    def _send_continue_if_needed(self) -> None:
        """Acknowledge ``Expect: 100-continue`` so large curl/HTTP uploads
        do not wait for the client's 1 s fallback before streaming the body."""
        expect = self.headers.get("Expect", "")
        if expect.lower().startswith("100-continue"):
            try:
                self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            except OSError:
                pass

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in PARSE_PATHS:
            self._send_json(404, {"error": "not_found", "path": parsed.path})
            return

        self._send_continue_if_needed()

        query = urllib.parse.parse_qs(parsed.query)
        opts = _options_from_query(query)
        want_jsonl = query.get("format", ["json"])[0].lower() in ("jsonl", "ndjson", "jsonlines")
        tmp_dir = os.environ.get("TMPDIR") or tempfile.gettempdir()

        ctype = self.headers.get("Content-Type", "")
        length_hdr = self.headers.get("Content-Length")
        try:
            length = int(length_hdr) if length_hdr else None
        except ValueError:
            length = None

        tmp_path = None
        upload_name = None
        try:
            if ctype.lower().startswith("multipart/form-data"):
                tmp_path, upload_name = _spool_multipart(self.rfile, ctype, tmp_dir)
                if tmp_path is None:
                    raise ValueError("no file part found in multipart upload")
            elif ctype.lower().startswith("application/json"):
                tmp_path = _spool_json_body(self.rfile, length or 0, tmp_dir)
            else:
                tmp_path = _spool_raw(self.rfile, length, tmp_dir)
        except Exception as exc:  # upload handling errors are client errors
            self._send_json(400, {"error": "upload_failed", "detail": str(exc)})
            return

        try:
            self._stream_parse(tmp_path, opts, want_jsonl, upload_name)
        except (BrokenPipeError, ConnectionResetError):
            # Client went away while we were streaming the result.
            print(f"[canuds-api] client disconnected during parse of {upload_name or tmp_path}",
                  flush=True)
        except FileNotFoundError:
            self._send_json(400, {"error": "parse_failed", "detail": "spooled log disappeared"})
        except Exception as exc:  # pragma: no cover - defensive
            print(f"[canuds-api] parse error: {exc!r}", flush=True)
            try:
                self._send_json(500, {"error": "parse_failed", "detail": str(exc)})
            except Exception:
                pass
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def _stream_parse(self, path: str, opts: EngineOptions, jsonl: bool,
                       upload_name: Optional[str]) -> None:
        ctype_out = "application/x-ndjson; charset=utf-8" if jsonl else "application/json; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype_out)
        self.send_header("X-CanUDS-Schema", SCHEMA)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        # Buffer many small JSON writes into few socket sends.  detach() in
        # the finally block hands the raw wfile back without closing it: the
        # handler framework still owns self.wfile and flushes it afterwards.
        buffered = io.BufferedWriter(self.wfile, 1 << 20)

        def write_text(s: str) -> None:
            buffered.write(s.encode("utf-8"))

        try:
            if jsonl:
                from .report import JsonlStream
                stream = JsonlStream(write_text)
                from .engine import Engine
                engine = Engine(options=opts, row_sink=stream.rows, event_sink=stream.event,
                                keep_records=False)
                engine.run_file(path)
                stream.finish(engine)
            else:
                write_envelope_stream_like(path, opts, write_text)
            buffered.flush()
        finally:
            try:
                buffered.flush()
                buffered.detach()
            except (BrokenPipeError, ConnectionResetError, ValueError):
                pass

    # -- other methods -----------------------------------------------------
    def do_HEAD(self) -> None:  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()


def write_envelope_stream_like(path: str, opts: EngineOptions, write_text) -> None:
    """Drive :class:`JsonEnvelopeStream` with an arbitrary text writer."""
    from .engine import Engine
    from .report import JsonEnvelopeStream
    stream = JsonEnvelopeStream(write_text, opts)
    engine = Engine(options=opts, row_sink=stream.rows)
    engine.run_file(path)
    stream.finish(engine)


def run_server(host: str = "0.0.0.0", port: int = 8080) -> None:
    import signal

    server = ThreadingHTTPServer((host, port), CanUdsHandler)
    server.daemon_threads = True
    actual_port = server.server_address[1]
    print(f"[canuds-api] {__version__} listening on http://{host}:{actual_port} "
          f"(schema {SCHEMA})", flush=True)

    def _shutdown(signum, frame):  # noqa: ANN001
        print(f"[canuds-api] received signal {signum}, shutting down", flush=True)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
