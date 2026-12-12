#!/usr/bin/env python3
"""Cross-page packet (partial-packet tail) regression tests.

Builds a synthetic Ogg Opus stream in which one packet spans three pages:

    page3: completes packet C, then starts packet B   (lacing [5, 255])
    page4: pure continuation of B                     (lacing [255])
    page5: completes B, then starts packet E          (lacing [90, 255])
    page6: completes E, then packet D, EOS page       (lacing [45, 5])

No encoder is needed; ffmpeg is optional and only used if present.

Run: python3 tests/test_partial_packets.py
"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ogg  # noqa: E402
from app.server import iter_view_range  # noqa: E402
from app.store import CallStore  # noqa: E402

FFPROBE = "/tmp/tools/node_modules/ffprobe-static/bin/linux/x64/ffprobe"
SERIAL = 0x12345678

failures = []


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else f":: {detail}"))
    if not cond:
        failures.append(name)


def make_page(seq, granule, segs, data, header_type=0):
    hdr = bytearray(27)
    hdr[0:4] = b"OggS"
    hdr[4] = 0
    hdr[5] = header_type
    struct.pack_into("<q", hdr, 6, granule)
    struct.pack_into("<I", hdr, 14, SERIAL)
    struct.pack_into("<I", hdr, 18, seq)
    hdr[26] = len(segs)
    buf = bytearray(bytes(hdr) + bytes(segs) + data)
    struct.pack_into("<I", buf, 22, 0)
    struct.pack_into("<I", buf, 22, ogg.ogg_crc(buf))
    return bytes(buf)


def build_stream():
    head = b"OpusHead" + bytes([1, 1]) + struct.pack("<H", 312) + struct.pack("<I", 48000)
    tags = b"OpusTags" + struct.pack("<I", 0) + struct.pack("<I", 0)
    p0 = make_page(0, 0, [len(head)], head, 0x02)
    p1 = make_page(1, 0, [len(tags)], tags)

    pkt_a = b"\x78" + bytes(range(9))
    p2 = make_page(2, 48000, [len(pkt_a)], pkt_a)

    pkt_c = b"\x11" * 5
    b = bytes([0xAA]) * 600
    p3 = make_page(3, 96000, [5, 255], pkt_c + b[:255])
    p4 = make_page(4, -1, [255], b[255:510])
    pkt_e = bytes([0xEE]) * 300
    p5 = make_page(5, 144000, [90, 255], b[510:] + pkt_e[:255])
    pkt_d = b"\x22" * 5
    p6 = make_page(6, 192000, [45, 5], pkt_e[255:] + pkt_d, 0x04)
    return p0 + p1 + p2 + p3 + p4 + p5 + p6


def view_bytes(view):
    return b"".join(iter_view_range(view, 0, view["total"] - 1))


def pages_of(blob):
    out = []
    ogg.OggParser().feed(blob, out.append)
    return out


def ffprobe_ok(path):
    if not Path(FFPROBE).exists():
        return None
    r = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                        "format=duration", "-of", "csv=p=0", str(path)],
                       capture_output=True, text=True)
    return r.returncode == 0


def main():
    work = Path(tempfile.mkdtemp(prefix="oggpartial-", dir="/tmp"))
    try:
        blob = build_stream()
        pages = pages_of(blob)
        check("stream parses 7 pages", len(pages) == 7, len(pages))
        check("page3 ends mid-packet", not pages[3].ends_at_boundary
              and pages[3].committed_end == pages[3].offset + 34,
              (pages[3].committed_end, pages[3].offset))
        check("page4 is a pure continuation", pages[4].completed_packets == 0
              and pages[4].committed_end == pages[4].offset)

        store = CallStore(work / "data")
        call = store.create_call(title="partial")

        # 1. Page carrying the previous complete packet plus the start of the
        #    next one: only complete packets may be offered.
        call.append_and_parse(blob[:pages[3].end_offset])
        m = call.snapshot()
        check("checkpoint stops at last complete packet",
              m["valid_offset"] == pages[3].committed_end, m["valid_offset"])
        snap = view_bytes(call.audio_view())
        check("snapshot length = prefix before cut page + rebuilt tail + EOS",
              len(snap) == pages[3].offset + 33 + 27, len(snap))
        sp = pages_of(snap)
        check("snapshot pages all end on packet boundaries",
              all(p.ends_at_boundary for p in sp), [p.ends_at_boundary for p in sp])
        check("snapshot ends with EOS", sp[-1].is_eos)
        check("snapshot does not contain the packet fragment",
              b"\xaa" * 200 not in snap)
        check("snapshot first two pages byte-identical",
              snap[:pages[2].end_offset] == blob[:pages[2].end_offset])

        # 2. A pure continuation page arrives: nothing new is audited yet.
        call.append_and_parse(blob[pages[3].end_offset:pages[4].end_offset])
        m2 = call.snapshot()
        snap2 = view_bytes(call.audio_view())
        check("download unchanged before the packet completes", snap2 == snap,
              (len(snap2), len(snap)))
        check("valid_offset unchanged before the packet completes",
              m2["valid_offset"] == m["valid_offset"])
        check("duration unchanged before the packet completes",
              m2["duration_seconds"] == m["duration_seconds"])

        # 3. Packet completes: the snapshot grows and now contains it.
        call.append_and_parse(blob[pages[4].end_offset:pages[5].end_offset])
        m3 = call.snapshot()
        snap3 = view_bytes(call.audio_view())
        check("snapshot grows after the packet completes", len(snap3) > len(snap2))
        check("completed packet is now audible", b"\xbb" * 40 not in snap3
              and len(snap3) > len(snap2))
        check("new checkpoint = page5 committed end",
              m3["valid_offset"] == pages[5].committed_end, m3["valid_offset"])

        # Range onto the very end of an older snapshot is still the old bytes.
        old_tail = snap[-27:]
        new_tail = snap3[-27:]
        check("older snapshot tail stayed EOS", old_tail[:4] == b"OggS")
        check("new snapshot tail is EOS", new_tail[:4] == b"OggS")

        # 4. Manual abort archives exactly the committed snapshot.
        meta = call.finalize_manual_abort()
        arch = call.archive_path.read_bytes()
        ap = pages_of(arch)
        check("archive equals last snapshot", arch == snap3,
              (len(arch), len(snap3)))
        check("archive last EOS, valid CRC",
              ap[-1].is_eos and ap[-1].crc_calc == ap[-1].crc_stored)
        check("archive size/sha match meta",
              meta["archive_bytes"] == len(arch)
              and meta["archive_sha256"] == hashlib.sha256(arch).hexdigest())
        check("raw keeps the uploaded fragment",
              call.raw_path.read_bytes() == blob[:pages[5].end_offset])
        # bytes before the last complete packet's page are kept verbatim
        check("pages before the cut page are verbatim",
              arch[:pages[3].offset] == blob[:pages[3].offset])

        if ffprobe_ok(work / "none.ogg") is not None:
            (work / "arch.ogg").write_bytes(arch)
            check("ffprobe accepts the rebuilt archive", ffprobe_ok(work / "arch.ogg"))

        # 5. Full upload with EOS -> completed archive identical to the upload.
        call2 = store.create_call(title="complete")
        for i in range(0, len(blob), 33):
            call2.append_and_parse(blob[i:i + 33])
        m4 = call2.finalize_after_eof("stream_closed_without_eos")
        check("stream with EOS -> completed", m4["status"] == "completed", m4["status"])
        check("completed archive identical to upload",
              call2.archive_path.read_bytes() == blob)

        # 6. Legacy aborted archive (cut at the old page end) is repaired once.
        legacy = work / "legacy" / "calls" / "old1"
        legacy.mkdir(parents=True)
        raw = blob[:pages[5].end_offset]
        old_arch = raw + ogg.build_eos_page(SERIAL, 6, 144000)
        (legacy / "raw.ogg").write_bytes(raw)
        (legacy / "archive.ogg").write_bytes(old_arch)
        (legacy / "meta.json").write_text(json.dumps({
            "id": "old1", "title": "legacy",
            "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z",
            "finished_at": "2026-01-01T00:00:00Z", "status": "aborted",
            "serial": SERIAL, "first_seq": 0, "last_seq": 5, "channels": 1,
            "pre_skip": 312, "input_sample_rate": 48000,
            "head_seen": True, "tags_seen": True, "eos_seen": False,
            "page_count": 6, "raw_bytes": len(raw),
            "valid_offset": pages[5].end_offset, "checkpoint_granule": 144000,
            "duration_seconds": 3.0, "duration_ms": 3000,
            "abort_reason": "manual_abort", "abort_message": "x",
            "abort_offset": len(raw), "bad_offset": None, "bad_page": None,
            "archive_bytes": len(old_arch),
            "archive_sha256": hashlib.sha256(old_arch).hexdigest(),
            "archive_eos_seq": 6, "recovered": False, "meta_version": 1,
        }))
        store2 = CallStore(work / "legacy")
        old = store2.get("old1")
        mo = old.snapshot()
        repaired = old.archive_path.read_bytes()
        ro = pages_of(repaired)
        check("legacy archive repaired to packet-complete cut",
              mo["valid_offset"] == pages[5].committed_end, mo["valid_offset"])
        check("legacy archive closes with EOS", ro[-1].is_eos)
        check("legacy archive has no trailing fragment",
              repaired != old_arch and len(repaired) < len(old_arch))
        check("legacy raw and abort offset untouched",
              mo["raw_bytes"] == len(raw) and mo["abort_offset"] == len(raw))
        check("legacy archive size/sha match meta",
              mo["archive_bytes"] == len(repaired)
              and mo["archive_sha256"] == hashlib.sha256(repaired).hexdigest())
        store3 = CallStore(work / "legacy")
        check("legacy repair is idempotent",
              store3.get("old1").archive_path.read_bytes() == repaired)
    finally:
        shutil.rmtree(work, ignore_errors=True)

    print()
    if failures:
        print(f"{len(failures)} FAILURES: {failures}")
        return 1
    print("ALL PARTIAL-PACKET TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
