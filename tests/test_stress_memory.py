#!/usr/bin/env python3
"""Memory-boundedness stress test.

Synthesizes a long (multi-hour) valid Ogg Opus stream by repeating a real
50-packet audio page with advancing seq/granule and correct CRC, pushes it
through CallSession exactly like the HTTP layer, closes the archive, and
drains the download view. Asserts peak RSS stays small and the streamed
byte count is correct.

Run: python3 tests/test_stress_memory.py [target_mb]
"""
import os
import resource
import struct
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ogg  # noqa: E402
from app.server import iter_view_range  # noqa: E402
from app.store import CallStore  # noqa: E402

FIXTURE = Path("/tmp/oggtest/test3s.ogg")
TARGET_MB = int(sys.argv[1]) if len(sys.argv) > 1 else 200
CHUNK = 256 * 1024


def rewrite(frame: bytes, *, seq: int, granule: int) -> bytes:
    buf = bytearray(frame)
    struct.pack_into("<q", buf, 6, granule)
    struct.pack_into("<I", buf, 18, seq & 0xFFFFFFFF)
    struct.pack_into("<I", buf, 22, 0)
    struct.pack_into("<I", buf, 22, ogg.ogg_crc(buf))
    return bytes(buf)


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def main():
    if not FIXTURE.exists():
        print("SKIP: fixture missing (run ffmpeg generation first)")
        return 0
    data = FIXTURE.read_bytes()
    pages = []
    p = ogg.OggParser()
    p.feed(data, pages.append)
    head_page, tags_page, audio_template = pages[0].frame, pages[1].frame, pages[2].frame
    page_len = len(audio_template)
    n_pages = (TARGET_MB * 1024 * 1024) // page_len
    expected_bytes = len(head_page) + len(tags_page) + n_pages * page_len
    expected_seconds = (n_pages * 48000 - 312) / 48000

    work = Path(tempfile.mkdtemp(prefix="oggstress-", dir="/tmp"))
    print(f"workdir={work} pages={n_pages} stream={expected_bytes/1e6:.1f}MB "
          f"duration~{expected_seconds/3600:.2f}h rss_start={rss_mb():.1f}MB")

    store = CallStore(work / "data")
    sess = store.create_call(title="stress")
    sess.open_raw_for_append()

    t0 = time.time()
    buf = bytearray()
    fed = 0
    # header pages
    for fr in (head_page, tags_page):
        sess.append_and_parse(fr)
        fed += len(fr)
    # synthesized audio pages
    for i in range(n_pages):
        fr = rewrite(audio_template, seq=2 + i, granule=(i + 1) * 48000)
        buf.extend(fr)
        if len(buf) >= CHUNK:
            sess.append_and_parse(bytes(buf))
            fed += len(buf)
            buf.clear()
    if buf:
        sess.append_and_parse(bytes(buf))
        fed += len(buf)
    dt = time.time() - t0
    meta = sess.snapshot()
    print(f"fed {fed/1e6:.1f}MB in {dt:.1f}s ({fed/dt/1e6:.1f} MB/s) "
          f"rss_peak={rss_mb():.1f}MB")
    assert meta["page_count"] == 2 + n_pages, meta["page_count"]
    assert abs(meta["duration_seconds"] - round(expected_seconds, 3)) < 0.01, \
        (meta["duration_seconds"], expected_seconds)
    assert meta["valid_offset"] == expected_bytes, (meta["valid_offset"], expected_bytes)
    rss_after_upload = rss_mb()
    print(f"duration reported: {meta['duration_seconds']}s "
          f"({meta['duration_seconds']/3600:.2f}h)")

    meta = sess.finalize_manual_abort()
    assert meta["status"] == "aborted", meta["status"]
    arch_size = sess.archive_path.stat().st_size
    print(f"archive written {arch_size/1e6:.1f}MB rss_peak={rss_mb():.1f}MB")

    # drain the downloadable view fully (virtual/file path -> archive file here)
    view = sess.audio_view()
    assert view["available"] and view["kind"] == "file"
    got = 0
    t1 = time.time()
    for chunk in iter_view_range(view, 0, view["total"] - 1):
        got += len(chunk)
    dt2 = time.time() - t1
    assert got == arch_size, (got, arch_size)
    print(f"download drain {got/1e6:.1f}MB in {dt2:.1f}s rss_peak={rss_mb():.1f}MB")

    peak = rss_mb()
    print(f"PEAK RSS {peak:.1f} MB")
    if peak > 150:
        print(f"FAIL: peak RSS {peak:.1f}MB exceeds 150MB bound")
        return 1
    print("STRESS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
