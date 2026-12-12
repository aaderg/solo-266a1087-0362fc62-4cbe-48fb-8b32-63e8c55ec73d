"""HTTP front-end for the recording archive service (Python stdlib only).

Endpoints
---------
GET  /api/health                 service health + store stats
GET  /api/reasons                reason code -> Chinese label map
POST /api/calls                  create a call  (JSON: title?, call_id?)
GET  /api/calls                  list calls (newest first)
GET  /api/calls/<id>             full state of one call
POST /api/calls/<id>/stream      one continuous upload body (raw Ogg Opus;
                                 Content-Length or Transfer-Encoding: chunked)
PUT  /api/calls/<id>/stream      alias of POST stream
POST /api/calls/<id>/chunks      append one raw chunk (Content-Length body)
POST /api/calls/<id>/complete     signal that chunked upload is finished
POST /api/calls/<id>/abort        abort and archive the validated prefix
GET  /api/calls/<id>/audio       playable snapshot (inline, Range supported)
HEAD /api/calls/<id>/audio
GET  /api/calls/<id>/download     attachment download of the snapshot/archive
GET  /api/calls/<id>/raw          raw uploaded bytes (evidence, unchanged)
GET  /                              web UI
GET  /app.js /styles.css ...       static assets
"""

from __future__ import annotations

import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterator, Optional

# Support both `python -m app.server` and `python app/server.py`.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "app"

from . import ogg
from .store import (
    ALL_REASON_LABELS,
    REASON_CHUNK_COMPLETE,
    REASON_STREAM_CLOSED,
    CallStore,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WEB_DIR = REPO_ROOT / "web"

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".png": "image/png",
    ".woff2": "font/woff2",
}

READ_BLOCK = 1 << 16


# ---------------------------------------------------------------------------
# Request body iterators (bounded memory)
# ---------------------------------------------------------------------------

def iter_length_body(rfile, length: int, block: int = READ_BLOCK) -> Iterator[bytes]:
    remaining = length
    while remaining > 0:
        chunk = rfile.read(min(block, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        yield chunk


def iter_chunked_body(rfile, block: int = READ_BLOCK) -> Iterator[bytes]:
    """Decode an HTTP/1.1 chunked request body from a buffered reader."""
    while True:
        size_line = rfile.readline(1 << 16)
        if not size_line:
            return
        size_part = size_line.split(b";", 1)[0].strip()
        try:
            size = int(size_part, 16)
        except ValueError:
            raise ValueError(f"invalid chunk size line: {size_line!r}")
        if size == 0:
            # Last chunk: consume trailing headers until blank line.
            while True:
                line = rfile.readline(1 << 16)
                if line in (b"\r\n", b"\n", b""):
                    break
            return
        remaining = size
        while remaining > 0:
            chunk = rfile.read(min(block, remaining))
            if not chunk:
                return
            remaining -= len(chunk)
            yield chunk
        # Chunk terminator CRLF
        rfile.read(2)


def iter_until_eof(rfile, block: int = READ_BLOCK) -> Iterator[bytes]:
    while True:
        chunk = rfile.read(block)
        if not chunk:
            return
        yield chunk


# ---------------------------------------------------------------------------
# View streaming (virtual live snapshot or materialized archive)
# ---------------------------------------------------------------------------

def iter_view_range(view: dict[str, Any], start: int, end: int) -> Iterator[bytes]:
    """Yield bytes [start, end] (inclusive) of an audio view."""
    if view["kind"] == "file":
        with open(view["path"], "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                buf = f.read(min(READ_BLOCK, remaining))
                if not buf:
                    break
                remaining -= len(buf)
                yield buf
        return

    # virtual: [0, cut) from raw.ogg, then the rebuilt tail page holding the
    # last complete packet, then the synthesized EOS page bytes
    cut = int(view["cut"])
    tail: bytes = view.get("tail") or b""
    eos: bytes = view["eos"]
    raw_path = view["raw_path"]
    tail_start = cut
    eos_start = cut + len(tail)
    pos = start
    with open(raw_path, "rb") as f:
        while pos <= end:
            if pos < cut:
                seg_end = min(end + 1, cut)
                f.seek(pos)
                take = min(READ_BLOCK, seg_end - pos)
                buf = f.read(take)
                if not buf:
                    # raw is shorter than the captured cut (should not happen)
                    break
                yield buf
                pos += len(buf)
            elif pos < eos_start:
                tp = pos - tail_start
                take = min(READ_BLOCK, end + 1 - pos, len(tail) - tp)
                yield tail[tp:tp + take]
                pos += take
            else:
                ep = pos - eos_start
                avail = len(eos) - ep
                if avail <= 0:
                    break
                take = min(READ_BLOCK, end + 1 - pos, avail)
                yield eos[ep:ep + take]
                pos += take


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------

class ArchiveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OggArchive/1.0"

    # Quieter, structured logging to stdout (docker logs)
    def log_message(self, fmt: str, *args: Any) -> None:
        try:
            print(f"{self.log_date_time_string()} {self.address_string()} {fmt % args}",
                  flush=True)
        except Exception:
            pass

    # -- helpers ------------------------------------------------------------

    @property
    def store(self) -> CallStore:
        return self.server.store  # type: ignore[attr-defined]

    def _send_json(self, obj: Any, status: int = 200,
                   extra_headers: Optional[dict[str, str]] = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _send_error_json(self, status: int, error: str,
                         detail: Optional[dict] = None) -> None:
        payload: dict[str, Any] = {"error": error}
        if detail:
            payload["detail"] = detail
        self._send_json(payload, status=status)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 1 << 20))
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ValueError("invalid JSON body")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _body_chunks(self) -> Iterator[bytes]:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            return iter_chunked_body(self.rfile)
        length_header = self.headers.get("Content-Length")
        if length_header is not None:
            return iter_length_body(self.rfile, int(length_header))
        return iter_until_eof(self.rfile)

    def _send_static(self, rel: str) -> None:
        web_root = Path(self.server.web_dir).resolve()  # type: ignore[attr-defined]
        rel = rel.lstrip("/")
        if not rel:
            rel = "index.html"
        target = (web_root / urllib.parse.unquote(rel)).resolve()
        try:
            target.relative_to(web_root)
        except ValueError:
            self._send_error_json(403, "forbidden")
            return
        if target.is_dir() or not target.exists():
            self._send_error_json(404, "not_found")
            return
        ctype = STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
        try:
            data = target.read_bytes()
        except OSError:
            self._send_error_json(404, "not_found")
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                pass

    # -- CORS preflight -----------------------------------------------------

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods",
                          "GET, POST, PUT, HEAD, OPTIONS")
        self.send_header("Access-Control-Allow-Headers",
                         "Content-Type, Range, X-Chunk-Index, X-Call-Id")
        self.send_header("Content-Length", "0")
        self.end_headers()

    # -- GET / HEAD ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._route_get(head=False)

    def do_HEAD(self) -> None:  # noqa: N802
        self._route_get(head=True)

    def _route_get(self, head: bool) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if path in ("/api/health", "/health", "/healthz", "/api/healthz"):
                self._send_json({"ok": True, "time": utc_now(), "store": self.store.stats()})
                return
            if path == "/api/reasons":
                self._send_json({"reasons": ALL_REASON_LABELS,
                                 "bad_page": ogg.BAD_PAGE_REASONS})
                return
            if path == "/api/calls":
                self._send_json({"calls": self.store.list_summaries()})
                return

            m = re.fullmatch(r"/api/calls/([^/]+)(/([^/]+))?", path)
            if m:
                cid = urllib.parse.unquote(m.group(1))
                sub = m.group(3)
                session = self.store.get(cid)
                if session is None:
                    self._send_error_json(404, "call_not_found", {"call_id": cid})
                    return
                if sub is None:
                    self._send_json(session.snapshot())
                    return
                if sub in ("audio", "download"):
                    view = session.audio_view()
                    if view is None or not view.get("available"):
                        reason = (view or {}).get("reason", "unavailable")
                        self._send_error_json(
                            409 if reason == "headers_not_ready" else 404,
                            "audio_unavailable", {"reason": reason, "call_id": cid})
                        return
                    self._serve_view(view, attachment=(sub == "download"), head=head)
                    return
                if sub == "raw":
                    self._serve_raw(session, head=head)
                    return
                self._send_error_json(404, "unknown_endpoint", {"sub": sub})
                return

            ms = re.fullmatch(r"/api/snapshots/([^/]+)/(audio|download)", path)
            if ms:
                sid = urllib.parse.unquote(ms.group(1))
                view = self.store.get_snapshot(sid)
                if view is None:
                    self._send_error_json(404, "snapshot_not_found", {"snapshot": sid})
                    return
                self._serve_view(view, attachment=(ms.group(2) == "download"), head=head)
                return

            # Static UI / assets
            if path.startswith("/api/"):
                self._send_error_json(404, "not_found", {"path": path})
                return
            self._send_static(path)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            print(f"[server] GET {path} failed: {type(exc).__name__}: {exc}", flush=True)
            try:
                self._send_error_json(500, "internal_error",
                                      {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass

    # -- POST / PUT ---------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        self._route_write()

    def do_PUT(self) -> None:  # noqa: N802
        self._route_write()

    def _route_write(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        try:
            if path == "/api/upload" and self.command == "POST":
                # One-shot convenience endpoint: create a call and consume
                # the raw Ogg Opus body in a single request.
                qs = urllib.parse.parse_qs(parsed.query)
                title = (qs.get("title") or [None])[0] or self.headers.get("X-Title")
                cid = (qs.get("call_id") or [None])[0]
                try:
                    session = self.store.create_call(title=title, cid=cid)
                except ValueError as exc:
                    self._send_error_json(409, "create_failed", {"message": str(exc)})
                    return
                self._handle_stream(session)
                return

            if path == "/api/calls" and self.command == "POST":
                self._handle_create()
                return

            m = re.fullmatch(r"/api/calls/([^/]+)/([^/]+)", path)
            if not m:
                if path.startswith("/api/"):
                    self._send_error_json(404, "not_found", {"path": path})
                else:
                    self._send_error_json(405, "method_not_allowed")
                return

            cid = urllib.parse.unquote(m.group(1))
            action = m.group(2)
            session = self.store.get(cid)
            if session is None:
                self._send_error_json(404, "call_not_found", {"call_id": cid})
                return

            if action == "stream" and self.command in ("POST", "PUT"):
                self._handle_stream(session)
                return
            if action == "chunks" and self.command == "POST":
                self._handle_chunk(session)
                return
            if action == "complete" and self.command == "POST":
                meta = session.finalize_after_eof(REASON_CHUNK_COMPLETE)
                self._send_json(meta, status=200)
                return
            if action == "abort" and self.command == "POST":
                meta = session.finalize_manual_abort()
                self._send_json(meta, status=200)
                return
            if action == "snapshots" and self.command == "POST":
                created = self.store.create_snapshot(cid)
                if created is None:
                    self._send_error_json(409, "audio_unavailable",
                                           {"call_id": cid, "reason": "headers_not_ready"})
                    return
                sid, view = created
                self._send_json({
                    "snapshot_id": sid,
                    "audio_url": f"/api/snapshots/{sid}/audio",
                    "download_url": f"/api/snapshots/{sid}/download",
                    "total_bytes": view["total"],
                    "partial": bool(view.get("partial")),
                    "duration_seconds": view.get("duration_seconds", 0.0),
                }, status=201)
                return

            self._send_error_json(404, "unknown_action", {"action": action})
        except ValueError as exc:
            self._send_error_json(400, "bad_request", {"message": str(exc)})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as exc:  # noqa: BLE001
            print(f"[server] {self.command} {path} failed: "
                  f"{type(exc).__name__}: {exc}", flush=True)
            try:
                self._send_error_json(500, "internal_error",
                                      {"error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                pass

    def _handle_create(self) -> None:
        try:
            data = self._read_json()
        except ValueError as exc:
            self._send_error_json(400, "bad_json", {"message": str(exc)})
            return
        title = data.get("title")
        if title is not None:
            title = str(title)[:120]
        cid = data.get("call_id") or data.get("id")
        if cid is not None:
            cid = str(cid)[:64]
        try:
            session = self.store.create_call(title=title, cid=cid)
        except ValueError as exc:
            self._send_error_json(409, "create_failed", {"message": str(exc)})
            return
        self._send_json(session.snapshot(), status=201,
                        extra_headers={"Location": f"/api/calls/{session.id}"})

    def _handle_stream(self, session) -> None:
        """Consume one continuous upload and close the call at body end."""
        bad_page: Optional[ogg.OggBadPage] = None
        try:
            for chunk in self._body_chunks():
                try:
                    session.append_and_parse(chunk)
                except ogg.OggBadPage as bad:
                    bad_page = bad
                    break
        except (ConnectionError, BrokenPipeError, ConnectionResetError,
                socket.timeout, OSError) as exc:
            print(f"[upload] {session.id} connection lost: {type(exc).__name__}: {exc}",
                  flush=True)
            meta = session.finalize_disconnect()
            self._send_json(meta, status=200)
            self.close_connection = True
            return

        if bad_page is not None:
            # Session already finalized inside append_and_parse.
            meta = session.snapshot()
            self._send_json(meta, status=422,
                            extra_headers={"Connection": "close"})
            self.close_connection = True
            return

        meta = session.finalize_after_eof(REASON_STREAM_CLOSED)
        status = 200 if meta["status"] != "rejected" else 422
        self._send_json(meta, status=status)

    def _handle_chunk(self, session) -> None:
        """Append a single chunk request; the response carries fresh state."""
        bad_page: Optional[ogg.OggBadPage] = None
        try:
            for chunk in self._body_chunks():
                try:
                    session.append_and_parse(chunk)
                except ogg.OggBadPage as bad:
                    bad_page = bad
                    break
        except (ConnectionError, BrokenPipeError, ConnectionResetError,
                socket.timeout, OSError) as exc:
            print(f"[chunk] {session.id} connection lost: {type(exc).__name__}: {exc}",
                  flush=True)
            meta = session.finalize_disconnect()
            self._send_json(meta, status=200)
            self.close_connection = True
            return

        meta = session.snapshot()
        if bad_page is not None or meta["status"] != "uploading":
            self._send_json(meta, status=422 if bad_page else 200)
            return
        self._send_json(meta, status=200)

    # -- media serving ------------------------------------------------------

    def _serve_view(self, view: dict[str, Any], attachment: bool, head: bool) -> None:
        total = int(view["total"])
        start, end, status = 0, total - 1, 200
        range_header = self.headers.get("Range")
        if range_header:
            parsed_range = self._parse_range(range_header, total)
            if parsed_range is None:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{total}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed_range
            status = 206

        call_id = view.get("meta", {}).get("id", "call")
        filename = view.get("filename", f"call-{call_id}.ogg")
        disposition = "attachment" if attachment else "inline"
        self.send_response(status)
        self.send_header("Content-Type", "audio/ogg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Disposition",
                         f'{disposition}; filename="{filename}"')
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()

        if head:
            return
        try:
            for buf in iter_view_range(view, start, end):
                self.wfile.write(buf)
        except (BrokenPipeError, ConnectionResetError):
            # Reader (browser/curl) went away; nothing to do.
            return
        except OSError as exc:
            print(f"[audio] view stream error (call={call_id}): {exc}", flush=True)

    @staticmethod
    def _parse_range(header: str, total: int) -> Optional[tuple[int, int]]:
        m = re.fullmatch(r"\s*bytes=(\d*)-(\d*)\s*", header)
        if not m:
            return None
        a, b = m.group(1), m.group(2)
        if a == "" and b == "":
            return None
        if a == "":
            # suffix range: last N bytes
            suffix = int(b)
            if suffix <= 0:
                return None
            start = max(0, total - suffix)
            return start, total - 1
        start = int(a)
        end = int(b) if b else total - 1
        if start >= total or start > end:
            return None
        return start, min(end, total - 1)

    def _serve_raw(self, session, head: bool) -> None:
        path = session.raw_path
        if not path.exists():
            self._send_error_json(404, "raw_missing", {"call_id": session.id})
            return
        total = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "application/ogg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Disposition",
                         f'attachment; filename="raw-{session.id}.ogg"')
        self.send_header("Content-Length", str(total))
        self.end_headers()
        if head:
            return
        try:
            with open(path, "rb") as f:
                while True:
                    buf = f.read(READ_BLOCK)
                    if not buf:
                        break
                    self.wfile.write(buf)
        except (BrokenPipeError, ConnectionResetError):
            return


def utc_now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Server factory / entry point
# ---------------------------------------------------------------------------

class ArchiveHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], handler: type[BaseHTTPRequestHandler],
                 store: CallStore, web_dir: Path):
        super().__init__(addr, handler)
        self.store = store
        self.web_dir = web_dir


def create_server(store: CallStore, host: str = "0.0.0.0", port: int = 8000,
                  web_dir: Optional[Path] = None) -> ArchiveHTTPServer:
    return ArchiveHTTPServer((host, port), ArchiveHandler, store,
                            web_dir or DEFAULT_WEB_DIR)


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Ogg Opus recording archive service")
    parser.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("PORT") or os.environ.get("HTTP_PORT") or "8000"))
    parser.add_argument("--data-dir",
                        default=os.environ.get("ARCHIVE_DATA_DIR", str(REPO_ROOT / "data")))
    parser.add_argument("--web-dir",
                        default=os.environ.get("WEB_DIR", str(DEFAULT_WEB_DIR)))
    alt_default = int(os.environ["ALT_PORT"]) if os.environ.get("ALT_PORT") else None
    parser.add_argument("--alt-port", type=int, default=alt_default,
                        help="optional second listener (e.g. 8080)")
    args = parser.parse_args(argv)

    web_dir = Path(args.web_dir)
    if not web_dir.exists():
        print(f"[server] WARNING: web dir {web_dir} does not exist", flush=True)

    print(f"[server] data dir: {Path(args.data_dir).resolve()}", flush=True)
    store = CallStore(args.data_dir)
    print(f"[server] recovered {store.stats()['calls']} calls", flush=True)

    servers: list[ArchiveHTTPServer] = []
    httpd = create_server(store, args.host, args.port, web_dir)
    servers.append(httpd)
    thread = threading.Thread(target=httpd.serve_forever, name="http-serve-8000", daemon=True)
    thread.start()
    print(f"[server] Ogg archive web on http://{args.host}:{args.port} "
          f"(web={web_dir})", flush=True)

    if args.alt_port and args.alt_port != args.port:
        try:
            alt_httpd = create_server(store, args.host, args.alt_port, web_dir)
            servers.append(alt_httpd)
            alt_thread = threading.Thread(target=alt_httpd.serve_forever,
                                          name=f"http-serve-{args.alt_port}", daemon=True)
            alt_thread.start()
            print(f"[server] secondary listener on http://{args.host}:{args.alt_port}",
                  flush=True)
        except OSError as exc:
            print(f"[server] WARNING: alt port {args.alt_port} unavailable: {exc}",
                  flush=True)

    stop = threading.Event()

    def _handle_signal(signum, frame):  # noqa: ANN001
        print(f"[server] received signal {signum}, shutting down", flush=True)
        stop.set()

    try:
        import signal
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
    except (ValueError, OSError):
        # Not the main thread (e.g. embedded by tests).
        pass

    try:
        stop.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for srv in servers:
            srv.shutdown()
            srv.server_close()
        print("[server] stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
