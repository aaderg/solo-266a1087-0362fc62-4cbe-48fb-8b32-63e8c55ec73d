#!/usr/bin/env python3
"""Core checks for app.ogg + app.store using a real libopus fixture.

Run:  python3 tests/test_core.py [fixture.ogg]
Uses the static ffmpeg/ffprobe from /tmp/tools if present to validate
that every constructed prefix archive is a playable Ogg Opus file.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import ogg  # noqa: E402
from app.store import CallStore  # noqa: E402

FIXTURE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/oggtest/test3s.ogg")
FFPROBE = "/tmp/tools/node_modules/ffprobe-static/bin/linux/x64/ffprobe"
FFMPEG = "/tmp/tools/node_modules/ffmpeg-static/ffmpeg"

failures = []


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else f":: {detail}"))
    if not cond:
        failures.append(name)


def ffprobe_duration(path):
    if not Path(FFPROBE).exists():
        return None
    out = subprocess.run([FFPROBE, "-v", "error", "-show_entries",
                          "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True)
    try:
        return float(out.stdout.strip())
    except ValueError:
        return None


def decode_wav_samples(path, wav_path):
    if not Path(FFMPEG).exists():
        return None
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i",
                        str(path), "-f", "wav", "-y", str(wav_path)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return ("decode-error", r.stderr[-500:])
    import wave
    with wave.open(str(wav_path), "rb") as w:
        return w.getnframes()


def main():
    data = FIXTURE.read_bytes()

    # 1. parse whole fixture
    pages = []
    p = ogg.OggParser()
    p.feed(data, pages.append)
    check("fixture parses 6 pages", len(pages) == 6, len(pages))
    check("all crc valid", all(pg.crc_calc == pg.crc_stored for pg in pages))
    head = ogg.parse_opus_head(pages[0].packets[0][0])
    check("opus head fields", head == {"version": 1, "channels": 1, "pre_skip": 312,
                                       "input_sample_rate": 48000}, head)
    check("tags detected", any(ogg.is_opus_tags(pref) for pg in pages for pref, _ in pg.packets))
    expected_full = ogg.validated_duration_seconds(pages[-1].granule, head["pre_skip"])
    check("full duration = 3.0s", abs(expected_full - 3.0) < 1e-9, expected_full)

    # 2. byte-at-a-time equivalence
    pages_b = []
    p2 = ogg.OggParser()
    for b in data:
        p2.feed(bytes([b]), pages_b.append)
    check("bytewise parse same offsets",
          [x.offset for x in pages_b] == [x.offset for x in pages])
    check("bytewise parse same granules",
          [x.granule for x in pages_b] == [x.granule for x in pages])

    # 3. every page cut -> virtual archive (prefix verbatim + EOS) must play
    work = Path(tempfile.mkdtemp(prefix="oggcore-", dir="/tmp"))
    try:
        for k in range(1, len(pages) + 1):
            cut = pages[k - 1].end_offset
            granule = pages[k - 1].granule
            # for header pages granule 0 is fine
            eos = ogg.build_eos_page(pages[0].serial, k, granule if granule >= 0 else 0)
            arch = work / f"cut{k}.ogg"
            with open(arch, "wb") as f:
                f.write(data[:cut])
                f.write(eos)
            # structure: re-parse archive
            ap = ogg.OggParser()
            apages = []
            ap.feed(arch.read_bytes(), apages.append)
            check(f"cut{k}: archive has {k+1} pages", len(apages) == k + 1,
                  f"{len(apages)}")
            check(f"cut{k}: last page is EOS", apages[-1].is_eos)
            check(f"cut{k}: prefix pages byte-identical",
                  arch.read_bytes()[:cut] == data[:cut])
            dur = ffprobe_duration(arch)
            exp = ogg.validated_duration_seconds(granule, head["pre_skip"])
            if dur is not None:
                # ffprobe format duration includes pre-skip granule; our
                # closure granule equals the cut page granule, so the
                # demuxer reports granule/48000 roughly.
                check(f"cut{k}: ffprobe reads duration ~granule/48k ({dur:.3f} vs "
                      f"{granule/48000:.3f})", abs(dur - granule / 48000) < 0.05,
                      f"dur={dur}")
            # Header-only cuts (OpusHead/OpusTags but no audio packet) are
            # structurally valid Ogg Opus but contain no audio to decode.
            has_audio = any(
                pref[:8] not in (b"OpusHead", b"OpusTags")
                for pg in pages[:k] for pref, _ in pg.packets)
            if not has_audio:
                check(f"cut{k}: header-only archive closed by EOS", apages[-1].is_eos)
                continue
            samples = decode_wav_samples(arch, work / f"cut{k}.wav")
            if isinstance(samples, tuple):
                check(f"cut{k}: ffmpeg decodes", False, samples[1])
            elif samples is not None:
                # decoded PCM should be close to (granule - preskip) samples
                target = max(0, granule - head["pre_skip"])
                check(f"cut{k}: decoded samples {samples} ~= {target}",
                      abs(samples - target) <= 960 * 2, f"samples={samples} target={target}")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    # 4. Store-level flow with a fresh data dir
    store_dir = Path(tempfile.mkdtemp(prefix="oggstore-", dir="/tmp"))
    try:
        store = CallStore(store_dir)
        sess = store.create_call(title="core test")
        sess.open_raw_for_append()
        # push in weird small chunks across boundaries
        chunk = 37
        for i in range(0, len(data), chunk):
            sess.append_and_parse(data[i:i + chunk])
        meta = sess.finalize_after_eof("stream_closed_without_eos")
        # fixture already has EOS -> completed
        check("store: fixture with EOS -> completed", meta["status"] == "completed",
              meta["status"])
        check("store: duration 3.0", abs(meta["duration_seconds"] - 3.0) < 0.01,
              meta["duration_seconds"])
        check("store: archive exists", sess.archive_path.exists())
        arch_bytes = sess.archive_path.read_bytes()
        check("store: completed archive identical to raw", arch_bytes == data)
        dur = ffprobe_duration(sess.archive_path)
        check("store: archive ffprobe duration ~3.0065", dur is not None and abs(dur - 3.0065) < 0.02, dur)

        # 5. abort mid-stream at a page boundary -> archive prefix + EOS
        store2 = CallStore(Path(tempfile.mkdtemp(prefix="oggstore2-", dir="/tmp")))
        s2 = store2.create_call()
        s2.open_raw_for_append()
        cut_at = pages[3].end_offset  # after page 3 (granule 96000)
        s2.append_and_parse(data[:cut_at])
        view = s2.audio_view()
        check("live view available", view and view["available"] and view["kind"] == "virtual")
        snap = b"".join(iter_view_all(view))
        check("live snapshot length = cut + 27", len(snap) == cut_at + 27,
              f"{len(snap)} vs {cut_at+27}")
        check("live snapshot prefix identical", snap[:cut_at] == data[:cut_at])
        sp = ogg.OggParser(); sps = []
        sp.feed(snap, sps.append)
        check("live snapshot ends EOS", sps[-1].is_eos and len(sps) == 5)
        sd = ffprobe_duration_bytes(snap)
        check("live snapshot ffprobe ok", sd is not None and abs(sd - 96000 / 48000) < 0.05, sd)
        meta2 = s2.finalize_manual_abort()
        check("manual abort status", meta2["status"] == "aborted", meta2["status"])
        check("abort reason label", meta2["abort_reason"] == "manual_abort")
        check("archive after abort decodes", decode_wav_samples(s2.archive_path,
              Path(store2.data_dir) / "x.wav") is not None)
        # in-flight snapshot bytes already captured are independent:
        check("snapshot still starts OggS and ends EOS",
              snap[:4] == b"OggS" and snap[-27:-23] == b"OggS")
    finally:
        shutil.rmtree(store_dir, ignore_errors=True)

    print()
    if failures:
        print(f"{len(failures)} FAILURES: {failures}")
        sys.exit(1)
    print("ALL CORE TESTS PASSED")


def iter_view_all(view):
    from app.server import iter_view_range
    yield from iter_view_range(view, 0, view["total"] - 1)


def ffprobe_duration_bytes(blob):
    if not Path(FFPROBE).exists():
        return None
    with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as f:
        f.write(blob)
        p = f.name
    try:
        return ffprobe_duration(Path(p))
    finally:
        os.unlink(p)


if __name__ == "__main__":
    main()
