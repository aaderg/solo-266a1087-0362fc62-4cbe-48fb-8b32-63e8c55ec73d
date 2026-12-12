#!/usr/bin/env python3
"""End-to-end HTTP integration tests for the archive service.

Runs the real app in-process on an ephemeral port for API/Range/fault/
concurrency checks, and spawns `python -m app.server` as a subprocess to
verify SIGKILL + restart recovery with the same data directory.

Run:  python3 tests/test_integration.py [fixture.ogg]
"""
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.error
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import ogg  # noqa: E402
from app.server import create_server  # noqa: E402
from app.store import CallStore  # noqa: E402

FIXTURE = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/tmp/oggtest/test3s.ogg")
FFMPEG = "/tmp/tools/node_modules/ffmpeg-static/ffmpeg"
FFPROBE = "/tmp/tools/node_modules/ffprobe-static/bin/linux/x64/ffprobe"

failures = []


def check(name, cond, detail=""):
    print(("PASS" if cond else "FAIL"), "-", name, ("" if cond else f":: {detail}"))
    if not cond:
        failures.append(name)


# ---------------------------------------------------------------- helpers

def http_json(method, url, body=None, headers=None, raw=False):
    data = None
    hdr = dict(headers or {})
    if body is not None and not raw:
        data = json.dumps(body).encode()
        hdr.setdefault("Content-Type", "application/json")
    elif raw:
        data = body
    req = urllib.request.Request(url, data=data, method=method, headers=hdr)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def conn_request(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    conn.request(method, path, body=body, headers=headers or {})
    r = conn.getresponse()
    payload = r.read()
    hdrs = {k.lower(): v for k, v in r.getheaders()}
    conn.close()
    return r.status, hdrs, payload


def parse_pages(blob):
    out = []
    p = ogg.OggParser()
    p.feed(blob, out.append)
    return out


def rebuild_page(frame: bytes, *, serial=None, seq=None, granule=None,
                  header_type=None) -> bytes:
    """Rewrite page header fields and recompute the CRC."""
    buf = bytearray(frame)
    if header_type is not None:
        buf[5] = header_type
    if granule is not None:
        import struct
        struct.pack_into("<q", buf, 6, granule)
    if serial is not None:
        import struct
        struct.pack_into("<I", buf, 14, serial & 0xFFFFFFFF)
    if seq is not None:
        import struct
        struct.pack_into("<I", buf, 18, seq & 0xFFFFFFFF)
    import struct
    struct.pack_into("<I", buf, 22, 0)
    struct.pack_into("<I", buf, 22, ogg.ogg_crc(buf))
    return bytes(buf)


def decode_samples(blob: bytes, workdir: Path):
    if not Path(FFMPEG).exists():
        return None
    p = workdir / "check.ogg"
    w = workdir / "check.wav"
    p.write_bytes(blob)
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-i",
                         str(p), "-f", "wav", "-y", str(w)],
                        capture_output=True, text=True)
    if r.returncode != 0:
        return ("error", r.stderr[-300:])
    with wave.open(str(w), "rb") as wf:
        return wf.getnframes()


# ---------------------------------------------------------------- in-proc

def run_inprocess_tests(data_dir: Path):
    print("\n=== in-process HTTP tests ===")
    store = CallStore(data_dir)
    httpd = create_server(store, "127.0.0.1", 0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        st, _, body = http_json("GET", f"{base}/api/health")
        check("health 200", st == 200, st)
        check("health ok", json.loads(body)["ok"] is True)

        st, _, body = http_json("POST", f"{base}/api/calls", {"title": "集成测试通话"})
        check("create 201", st == 201, f"{st} {body[:200]}")
        cid = json.loads(body)["id"]
        check("create title", json.loads(body)["title"] == "集成测试通话")

        st, _, body = http_json("GET", f"{base}/api/calls")
        ids = [c["id"] for c in json.loads(body)["calls"]]
        check("list contains call", cid in ids)

        data = FIXTURE.read_bytes()
        pages = parse_pages(data)
        pre = 312

        # Push page-by-page via /chunks; assert live duration at each step.
        expected_dur = 0.0
        for i, pg in enumerate(pages):
            chunk = data[pg.offset:pg.end_offset]
            st, _, body = conn_request(port, "POST", f"/api/calls/{cid}/chunks",
                                       body=chunk,
                                       headers={"Content-Type": "application/ogg"})
            check(f"chunk page {i} accepted 200", st == 200, f"{st} {body[:200]}")
            meta = json.loads(body)
            if pg.completed_packets > 0 and pg.granule >= 0:
                expected_dur = ogg.validated_duration_seconds(pg.granule, pre)
            check(f"page {i} live duration {meta['duration_seconds']} ~ {expected_dur:.3f}",
                  abs(meta["duration_seconds"] - round(expected_dur, 3)) < 0.002,
                  f"{meta['duration_seconds']} vs {expected_dur}")
            check(f"page {i} valid_offset={pg.end_offset}",
                  meta["valid_offset"] == pg.end_offset, meta["valid_offset"])

        # Complete -> fixture has EOS -> completed, archive byte-identical.
        st, _, body = conn_request(port, "POST", f"/api/calls/{cid}/complete")
        meta = json.loads(body)
        check("complete -> completed", meta["status"] == "completed", meta["status"])
        st, hdr, body = conn_request(port, "GET", f"/api/calls/{cid}/download")
        check("download completed 200", st == 200, st)
        check("download bytes identical to fixture", body == data,
              f"{len(body)} vs {len(data)}")
        check("download disposition", "attachment" in hdr.get("content-disposition", ""))

        # Range support on archive audio
        st, hdr, body = conn_request(port, "GET", f"/api/calls/{cid}/audio",
                                     headers={"Range": "bytes=0-99"})
        check("range 206", st == 206, st)
        check("range body len 100", len(body) == 100, len(body))
        check("range content-range", hdr.get("content-range", "").startswith("bytes 0-99/"),
              hdr.get("content-range"))
        check("range first bytes OggS", body[:4] == b"OggS")
        st, hdr, body = conn_request(port, "GET", f"/api/calls/{cid}/audio",
                                     headers={"Range": "bytes=-27"})
        check("suffix range 206 len 27", st == 206 and len(body) == 27, f"{st} {len(body)}")
        check("suffix range equals file tail", body == data[-27:])
        st, _, _ = conn_request(port, "GET", f"/api/calls/{cid}/audio",
                                headers={"Range": "bytes=999999999-"})
        check("bad range 416", st == 416, st)

        # ---- mid-upload snapshot on a fresh call -------------------------
        st, _, body = http_json("POST", f"{base}/api/calls", {"title": "live"})
        cid2 = json.loads(body)["id"]
        cut3 = pages[3].end_offset  # through page 3, granule 96000
        conn_request(port, "POST", f"/api/calls/{cid2}/chunks",
                     body=data[:cut3], headers={"Content-Type": "application/ogg"})
        st, _, body = conn_request(port, "GET", f"/api/calls/{cid2}/download")
        check("live download 200", st == 200, st)
        eos_expected = ogg.build_eos_page(pages[0].serial, 4, 96000)
        expected_snap = data[:cut3] + eos_expected
        check("live snapshot exactly prefix+EOS at start checkpoint", body == expected_snap,
              f"len {len(body)} vs {len(expected_snap)}")
        # Range over the virtual EOS tail
        st, hdr, body = conn_request(port, "GET", f"/api/calls/{cid2}/audio",
                                    headers={"Range": f"bytes={cut3}-{cut3+26}"})
        check("virtual tail range 206", st == 206 and body == eos_expected, f"{st}")
        samples = decode_samples(body if len(body) > 1000 else expected_snap, data_dir)
        # full snapshot decode
        samples = decode_samples(expected_snap, data_dir)
        check("live snapshot decodes to ~95688 samples",
              isinstance(samples, int) and abs(samples - 95688) <= 1920 * 2, samples)

        # ---- fault injection ------------------------------------------------
        def fault_flow(name, stream_blob, expected_reason, expect_status=422,
                       reject=False, check_offset=None):
            st, _, body = http_json("POST", f"{base}/api/calls", {"title": name})
            fc = json.loads(body)["id"]
            st, _, body = http_json("POST", f"{base}/api/calls/{fc}/stream",
                                    body=stream_blob, raw=True,
                                    headers={"Content-Type": "application/ogg"})
            check(f"{name}: stream response {expect_status}", st == expect_status,
                  f"{st} {body[:200]}")
            meta = json.loads(body)
            want_status = "rejected" if reject else "aborted"
            check(f"{name}: status {want_status}", meta["status"] == want_status,
                  meta["status"])
            check(f"{name}: reason {expected_reason}", meta["abort_reason"] == expected_reason,
                  meta["abort_reason"])
            if check_offset is not None:
                check(f"{name}: offset {check_offset}", meta.get("abort_offset") == check_offset,
                      meta.get("abort_offset"))
            if not reject:
                st2, _, arch = conn_request(port, "GET", f"/api/calls/{fc}/download")
                check(f"{name}: archive download 200", st2 == 200, st2)
                ps = parse_pages(arch)
                check(f"{name}: archive closed with EOS", ps[-1].is_eos and arch[:4] == b"OggS")
                return fc, meta, arch
            else:
                st2, _, _ = conn_request(port, "GET", f"/api/calls/{fc}/audio")
                check(f"{name}: audio unavailable (409/404)", st2 in (409, 404), st2)
                return fc, meta, None

        # CRC corruption inside page 3
        bad_crc = bytearray(data)
        off = pages[3].offset + 200
        bad_crc[off] ^= 0xFF
        fc, meta, arch = fault_flow("bad-crc", bytes(bad_crc), "bad_page_crc",
                                    check_offset=pages[3].offset)
        check("crc fault bad_page details", meta["bad_page"]["stored_crc"] !=
              meta["bad_page"]["calculated_crc"])
        samples = decode_samples(arch, data_dir)
        check("crc archive decodes (~47688)", isinstance(samples, int) and
              abs(samples - 47688) <= 1920 * 2, samples)
        # raw evidence is byte-identical to what was uploaded
        st, _, raw = conn_request(port, "GET", f"/api/calls/{fc}/raw")
        check("raw evidence equals uploaded bytes", st == 200 and raw == bytes(bad_crc))

        # Magic corruption at page 2 start
        bad_magic = bytearray(data)
        bad_magic[pages[2].offset] = ord("X")
        fault_flow("bad-magic", bytes(bad_magic), "bad_page_magic",
                   check_offset=pages[2].offset)

        # Version corruption at page 2
        bad_ver = bytearray(data)
        bad_ver[pages[2].offset + 4] = 1
        fault_flow("bad-version", bytes(bad_ver), "bad_page_version",
                   check_offset=pages[2].offset)

        # Sequence gap: renumber page 3 to seq 9 with valid CRC
        p3_new = rebuild_page(data[pages[3].offset:pages[3].end_offset], seq=9)
        seq_gap = data[:pages[3].offset] + p3_new + data[pages[3].end_offset:]
        fault_flow("seq-gap", seq_gap, "bad_page_seq", check_offset=pages[3].offset)

        # Serial mismatch: change serial of page 3 with valid CRC/seq
        p3_ser = rebuild_page(data[pages[3].offset:pages[3].end_offset],
                              serial=0x12345678)
        ser_bad = data[:pages[3].offset] + p3_ser + data[pages[3].end_offset:]
        fault_flow("serial-mismatch", ser_bad, "bad_page_serial",
                   check_offset=pages[3].offset)

        # Missing OpusHead: craft page0 with a non-OpusHead packet, keep tags page
        fake_head = ogg.build_eos_page(0xABCDEF01, 0, 0)  # placeholder, rebuild below
        # Build a real BOS page containing a bogus packet of 16 bytes.
        bogus_pkt = b"NOT-OPUS-HEAD!!!"  # 16 bytes -> lacing 16 (<255)
        bos = bytearray(27 + 1 + len(bogus_pkt))
        bos[0:4] = b"OggS"; bos[4] = 0; bos[5] = 0x02
        import struct
        struct.pack_into("<q", bos, 6, 0)
        struct.pack_into("<I", bos, 14, 0xABCDEF01)
        struct.pack_into("<I", bos, 18, 0)
        bos[26] = 1; bos[27] = len(bogus_pkt); bos[28:28+len(bogus_pkt)] = bogus_pkt
        struct.pack_into("<I", bos, 22, ogg.ogg_crc(bos))
        # original OpusTags page (page1) has serial 0xff8ed5b0/seq1 -> rebuild serial+seq
        tags_page = rebuild_page(data[pages[1].offset:pages[1].end_offset],
                                 serial=0xABCDEF01, seq=1)
        # audio pages 2..5 renumbered seq 2..5 with new serial
        rest = b""
        for i, pg in enumerate(pages[2:], start=2):
            fr = rebuild_page(data[pg.offset:pg.end_offset],
                               serial=0xABCDEF01, seq=i)
            rest += fr
        missing_head = bytes(bos) + tags_page + rest
        fault_flow("missing-head", missing_head, "missing_opus_head",
                   expect_status=422, reject=True)

        # Missing OpusTags: drop page1 and renumber pages 2..5 to seq 1..4
        no_tags = data[:pages[1].offset]  # page0 OpusHead
        for i, pg in enumerate(pages[2:], start=1):
            no_tags += rebuild_page(data[pg.offset:pg.end_offset], seq=i)
        fault_flow("missing-tags", no_tags, "missing_opus_tags",
                   expect_status=422, reject=True)

        # ---- concurrent uploads + downloads ----------------------------------
        print("\n--- concurrency ---")
        conc_dir = data_dir / "conc"
        conc_store = CallStore(conc_dir)
        ch = create_server(conc_store, "127.0.0.1", 0)
        cport = ch.server_address[1]
        ct = threading.Thread(target=ch.serve_forever, daemon=True)
        ct.start()
        cbase = f"http://127.0.0.1:{cport}"
        errors = []

        def worker(n):
            try:
                st, _, b = http_json("POST", f"{cbase}/api/calls", {"title": f"c{n}"})
                c = json.loads(b)["id"]
                # push in 4KiB chunks
                for i in range(0, len(data), 4096):
                    s, _, _ = conn_request(cport, "POST", f"/api/calls/{c}/chunks",
                                           body=data[i:i+4096],
                                           headers={"Content-Type": "application/ogg"})
                    if s != 200:
                        errors.append(f"worker{n} chunk status {s}")
                s, _, b = conn_request(cport, "POST", f"/api/calls/{c}/complete")
                if s != 200 or json.loads(b)["status"] != "completed":
                    errors.append(f"worker{n} complete {s} {b[:120]}")
                s, _, b = conn_request(cport, "GET", f"/api/calls/{c}/download")
                if s != 200 or b != data:
                    errors.append(f"worker{n} download {s} len {len(b)}")
            except Exception as e:  # noqa
                errors.append(f"worker{n} exc {type(e).__name__}: {e}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t_ in threads:
            t_.start()
        for t_ in threads:
            t_.join(timeout=60)
        check("4 concurrent uploads/downloads all correct", not errors, errors[:3])

        # downloader hammering a live call while another finalizes
        st, _, b = http_json("POST", f"{cbase}/api/calls", {"title": "race"})
        race_id = json.loads(b)["id"]
        conn_request(cport, "POST", f"/api/calls/{race_id}/chunks",
                     body=data[:pages[3].end_offset],
                     headers={"Content-Type": "application/ogg"})
        dl_ok = []

        def downloader():
            for _ in range(10):
                try:
                    s, _, blob = conn_request(cport, "GET", f"/api/calls/{race_id}/download")
                    dl_ok.append((s, len(blob), blob[:4] == b"OggS", blob[-27:-23] == b"OggS"))
                except Exception as e:  # noqa
                    dl_ok.append(("exc", str(e)))
                time.sleep(0.02)

        dth = threading.Thread(target=downloader)
        dth.start()
        time.sleep(0.05)
        conn_request(cport, "POST", f"/api/calls/{race_id}/abort")
        dth.join(timeout=30)
        good = [r for r in dl_ok if r and r[0] == 200 and r[2] and r[3]]
        check("in-flight downloads during finalize unaffected", len(good) == len(dl_ok) and len(dl_ok) >= 5,
              dl_ok[:3])
        ch.shutdown(); ch.server_close()
    finally:
        httpd.shutdown()
        httpd.server_close()
        t.join(timeout=5)


# ---------------------------------------------------------------- subprocess restart

def run_restart_test(root_dir: Path):
    print("\n=== SIGKILL + restart recovery test ===")
    data_dir = root_dir / "restart-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    port = 18091
    env = dict(os.environ, ARCHIVE_DATA_DIR=str(data_dir), PORT=str(port),
               PYTHONPATH=str(ROOT), PYTHONUNBUFFERED="1")
    cmd = [sys.executable, "-m", "app.server", "--port", str(port),
           "--data-dir", str(data_dir)]

    def wait_health(timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                st, _, b = http_json("GET", f"http://127.0.0.1:{port}/api/health")
                if st == 200:
                    return True
            except Exception:
                pass
            time.sleep(0.3)
        return False

    log1 = open(root_dir / "server1.log", "wb")
    proc = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=log1,
                            stderr=subprocess.STDOUT)
    try:
        check("server1 health", wait_health())
        st, _, b = http_json("POST", f"http://127.0.0.1:{port}/api/calls",
                             {"title": "restart call"})
        cid = json.loads(b)["id"]
        data = FIXTURE.read_bytes()
        pages = parse_pages(data)
        # push through page 3 only, then hard-kill WITHOUT complete/abort
        conn_request(port, "POST", f"/api/calls/{cid}/chunks",
                     body=data[:pages[3].end_offset],
                     headers={"Content-Type": "application/ogg"})
        time.sleep(0.5)  # let meta flush / writes settle
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)
        check("server1 killed", proc.returncode == -9, proc.returncode)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        log1.close()

    # restart with the same data directory
    log2 = open(root_dir / "server2.log", "wb")
    proc2 = subprocess.Popen(cmd, cwd=str(ROOT), env=env, stdout=log2,
                             stderr=subprocess.STDOUT)
    try:
        check("server2 health after restart", wait_health())
        st, _, b = http_json(f"GET", f"http://127.0.0.1:{port}/api/calls/{cid}")
        check("call still exists after restart", st == 200, f"{st} {b[:200]}")
        meta = json.loads(b)
        check("recovered status aborted(process_restart)",
              meta["status"] == "aborted" and meta["abort_reason"] == "process_restart",
              f"{meta['status']} {meta['abort_reason']}")
        check("recovered duration ~1.9935s", abs(meta["duration_seconds"] - 1.9935) < 0.01,
              meta["duration_seconds"])
        arch = data_dir / "calls" / cid / "archive.ogg"
        check("archive.ogg rebuilt on disk", arch.exists())
        st, _, blob = conn_request(port, "GET", f"/api/calls/{cid}/download")
        check("download after restart 200", st == 200, st)
        ps = parse_pages(blob)
        check("recovered archive closed EOS", ps[-1].is_eos and len(ps) == 5, len(ps))
        samples = decode_samples(blob, root_dir)
        check("recovered archive decodes ~95688", isinstance(samples, int) and
              abs(samples - 95688) <= 1920 * 2, samples)
        # list API shows it
        st, _, b = http_json("GET", f"http://127.0.0.1:{port}/api/calls")
        check("list after restart includes call", cid in [c["id"] for c in json.loads(b)["calls"]])
    finally:
        proc2.terminate()
        try:
            proc2.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc2.kill()
        log2.close()

    # show server logs on failure for debugging
    if failures:
        for lf in (root_dir / "server1.log", root_dir / "server2.log"):
            print(f"--- {lf} ---")
            print(lf.read_text(errors="replace")[-2000:])


def main():
    root_dir = Path(tempfile.mkdtemp(prefix="oggint-", dir="/tmp"))
    print("temp root:", root_dir)
    try:
        run_inprocess_tests(root_dir)
        run_restart_test(root_dir)
    finally:
        pass  # keep logs/data for inspection under /tmp/oggint-*
    print()
    if failures:
        print(f"{len(failures)} FAILURES: {failures}")
        sys.exit(1)
    print("ALL INTEGRATION TESTS PASSED")


if __name__ == "__main__":
    main()
