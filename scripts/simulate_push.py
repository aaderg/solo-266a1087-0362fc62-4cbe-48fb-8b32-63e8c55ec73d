#!/usr/bin/env python3
"""Simulate the dispatch terminal pushing an Ogg Opus call to the archive.

Examples
--------
# one continuous upload (Content-Length), watch the web UI live
python3 scripts/simulate_push.py --file /tmp/oggtest/test3s.ogg --mode stream

# chunked append with slow cadence so the page visibly grows
python3 scripts/simulate_push.py --file call.ogg --mode chunks \
    --chunk-size 16384 --interval 0.25

# literal HTTP Transfer-Encoding: chunked on the single upload
python3 scripts/simulate_push.py --file call.ogg --mode stream --http-chunked

# inject a bad page and show the archived result / reason + offset
python3 scripts/simulate_push.py --file call.ogg --fault crc

# simulate a network drop halfway through a chunked push
python3 scripts/simulate_push.py --file call.ogg --mode chunks --fault disconnect
"""
from __future__ import annotations

import argparse
import hashlib
import json
import socket
import struct
import sys
import time
import urllib.request
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app import ogg  # noqa: E402


def http_json(url: str, payload: dict | None = None, method: str = "POST"):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
        return e.code, json.loads(e.read())


def post_raw(url: str, body: bytes, ctype: str = "application/ogg"):
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:  # type: ignore[attr-defined]
        return e.code, json.loads(e.read())


def parse_pages(blob: bytes):
    pages, p = [], ogg.OggParser()
    p.feed(blob, pages.append)
    return pages


def inject_fault(data: bytearray, fault: str, pages) -> bytes:
    if fault == "none":
        return bytes(data)
    if fault == "crc":
        pg = pages[min(3, len(pages) - 1)]
        data[pg.offset + 200] ^= 0xFF
        return bytes(data)
    if fault == "magic":
        pg = pages[min(2, len(pages) - 1)]
        data[pg.offset] = ord("X")
        return bytes(data)
    if fault == "version":
        pg = pages[min(2, len(pages) - 1)]
        data[pg.offset + 4] = 1
        return bytes(data)
    if fault == "seq":
        pg = pages[min(3, len(pages) - 1)]
        buf = bytearray(data[pg.offset:pg.end_offset])
        struct.pack_into("<I", buf, 18, (pg.seq + 10) & 0xFFFFFFFF)
        struct.pack_into("<I", buf, 22, 0)
        struct.pack_into("<I", buf, 22, ogg.ogg_crc(buf))
        return bytes(data[:pg.offset]) + bytes(buf) + bytes(data[pg.end_offset:])
    if fault == "serial":
        pg = pages[min(3, len(pages) - 1)]
        buf = bytearray(data[pg.offset:pg.end_offset])
        struct.pack_into("<I", buf, 14, 0xDEADBEEF)
        struct.pack_into("<I", buf, 22, 0)
        struct.pack_into("<I", buf, 22, ogg.ogg_crc(buf))
        return bytes(data[:pg.offset]) + bytes(buf) + bytes(data[pg.end_offset:])
    raise ValueError(f"unknown fault {fault}")


def raw_chunked_upload(host: str, port: int, path: str, blob: bytes,
                       abort_after: int | None = None):
    """Send one request with Transfer-Encoding: chunked over a raw socket."""
    s = socket.create_connection((host, port), timeout=30)
    try:
        s.sendall(
            f"POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\n"
            "Content-Type: application/ogg\r\nTransfer-Encoding: chunked\r\n"
            "Connection: close\r\n\r\n".encode())
        step = 16 * 1024
        sent = 0
        for i in range(0, len(blob), step):
            part = blob[i:i + step]
            s.sendall(f"{len(part):X}\r\n".encode() + part + b"\r\n")
            sent += len(part)
            if abort_after is not None and sent >= abort_after:
                # Hard drop: linger with RST if possible.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                             struct.pack("ii", 1, 0))
                s.close()
                return None
        s.sendall(b"0\r\n\r\n")
        resp = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            resp += chunk
        return resp.decode(errors="replace")
    finally:
        try:
            s.close()
        except OSError:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--file", required=True)
    ap.add_argument("--title", default=None)
    ap.add_argument("--call-id", default=None)
    ap.add_argument("--mode", choices=["stream", "chunks"], default="stream")
    ap.add_argument("--chunk-size", type=int, default=64 * 1024)
    ap.add_argument("--interval", type=float, default=0.0)
    ap.add_argument("--http-chunked", action="store_true",
                    help="use literal HTTP chunked transfer for stream mode")
    ap.add_argument("--fault", choices=["none", "crc", "magic", "version",
                                        "seq", "serial", "disconnect"],
                    default="none")
    args = ap.parse_args()

    url = args.url.rstrip("/")
    blob0 = Path(args.file).read_bytes()
    pages = parse_pages(blob0)
    print(f"loaded {args.file}: {len(blob0)} bytes, {len(pages)} Ogg pages, "
          f"sha256={hashlib.sha256(blob0).hexdigest()[:16]}")

    cid = args.call_id
    if not cid:
        st, meta = http_json(f"{url}/api/calls",
                             {"title": args.title or Path(args.file).stem})
        if st != 201:
            print("create failed:", st, meta)
            return 1
        cid = meta["id"]
    print(f"call id: {cid}  UI: {url}/#call/{cid}")

    host = urllib.parse.urlparse(url).hostname or "127.0.0.1"
    port = urllib.parse.urlparse(url).port or 8000
    api = f"{url}/api/calls/{cid}"

    if args.fault == "disconnect":
        if args.mode == "stream" or args.http_chunked:
            resp = raw_chunked_upload(host, port, f"/api/calls/{cid}/stream",
                                      blob0, abort_after=len(blob0) // 2)
            print("connection dropped mid-upload; server response:", resp)
        else:
            # push chunks until halfway then drop the socket on next request
            data = blob0
            half = len(data) // 2
            for i in range(0, half, args.chunk_size):
                part = data[i:i + args.chunk_size]
                if i + args.chunk_size >= half:
                    raw_chunked_upload(host, port, f"/api/calls/{cid}/chunks",
                                        part, abort_after=len(part) // 2)
                    break
                st, meta = post_raw(f"{api}/chunks", part)
                print(f"  chunk @{i}: {st} duration={meta.get('duration_seconds')}s")
                if args.interval:
                    time.sleep(args.interval)
        time.sleep(0.5)
        _, meta = http_json(f"{api}", method="GET")
        print("final state:", json.dumps(
            {k: meta.get(k) for k in ("status", "abort_reason", "abort_offset",
                                      "duration_seconds", "valid_offset")},
            ensure_ascii=False, indent=2))
        print(f"archive: {api}/download")
        return 0

    blob = inject_fault(bytearray(blob0), args.fault, pages)
    if args.fault != "none":
        print(f"injected fault: {args.fault}")

    if args.mode == "stream" and not args.http_chunked:
        st, meta = post_raw(f"{api}/stream", blob)
        print(f"stream response {st}: status={meta.get('status')} "
              f"reason={meta.get('abort_reason')} offset={meta.get('abort_offset')} "
              f"duration={meta.get('duration_seconds')}s")
    elif args.mode == "stream" and args.http_chunked:
        resp = raw_chunked_upload(host, port, f"/api/calls/{cid}/stream", blob)
        print("chunked stream response:\n", (resp or "")[-800:])
    else:
        for i in range(0, len(blob), args.chunk_size):
            part = blob[i:i + args.chunk_size]
            st, meta = post_raw(f"{api}/chunks", part)
            print(f"  chunk @{i:>8} +{len(part):>6}: {st} "
                  f"status={meta.get('status')} duration={meta.get('duration_seconds')}s")
            if meta.get("status") != "uploading":
                print("  session terminal:", meta.get("abort_reason"),
                      meta.get("abort_offset"))
                break
            if args.interval:
                time.sleep(args.interval)
        else:
            st, meta = http_json(f"{api}/complete")
            print(f"complete: {st} status={meta.get('status')} "
                  f"reason={meta.get('abort_reason')} duration={meta.get('duration_seconds')}s")

    print(f"player/download: {api}/audio  |  {api}/download  |  raw: {api}/raw")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
