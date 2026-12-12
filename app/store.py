"""Per-call storage, checkpoint state, archive closure and restart recovery.

Layout under ``data_dir``::

    calls/<call_id>/
        raw.ogg          # exact bytes received from the upload (append-only)
        archive.ogg      # finalized playable archive (good prefix + EOS page)
        meta.json        # authoritative small state document (atomic rename)

Memory discipline:

* upload bytes pass through fixed-size reads and are written straight to
  ``raw.ogg``; page parsing keeps at most one page (~64 KiB) buffered;
* archives are copied with fixed-size buffers + incremental hashing, never
  loaded whole;
* download views map the raw prefix plus a tiny synthesized EOS page and
  are streamed range-by-range;
* all state that must survive a hard restart is either in ``meta.json`` or
  recoverable by re-scanning ``raw.ogg``.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import struct
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import ogg

CHUNK_COPY = 1 << 16  # 64 KiB

STATUS_UPLOADING = "uploading"
STATUS_COMPLETED = "completed"
STATUS_ABORTED = "aborted"
STATUS_REJECTED = "rejected"

# Closure / abort reasons (non-bad-page stops)
REASON_CLIENT_DISCONNECT = "client_disconnect"
REASON_STREAM_CLOSED = "stream_closed_without_eos"
REASON_CHUNK_COMPLETE = "chunk_complete_without_eos"
REASON_MANUAL_ABORT = "manual_abort"
REASON_PROCESS_RESTART = "process_restart"
REASON_MISSING_HEAD = "missing_opus_head"
REASON_MISSING_TAGS = "missing_opus_tags"
REASON_RAW_MISSING = "raw_record_missing"

STOP_REASON_LABELS = {
    REASON_CLIENT_DISCONNECT: "上传连接中断（网络断开/客户端掉线）",
    REASON_STREAM_CLOSED: "上传流在收到 EOS 结束页之前关闭",
    REASON_CHUNK_COMPLETE: "分块上传完成，但流中没有 EOS 结束页",
    REASON_MANUAL_ABORT: "人工中止上传",
    REASON_PROCESS_RESTART: "服务强停重启，未结束的上传按中止处理",
    REASON_MISSING_HEAD: "缺少 OpusHead 标识头，整份不收",
    REASON_MISSING_TAGS: "缺少 OpusTags 注释头，整份不收",
    REASON_RAW_MISSING: "原始上传记录缺失",
}

ALL_REASON_LABELS = {**ogg.BAD_PAGE_REASONS, **STOP_REASON_LABELS}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_call_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)


def safe_call_id(cid: str) -> bool:
    return bool(cid) and len(cid) <= 64 and all(
        c.isalnum() or c in "-_." for c in cid
    ) and cid not in (".", "..")


def _initial_meta(cid: str, title: Optional[str]) -> dict[str, Any]:
    now = utc_now_iso()
    return {
        "id": cid,
        "title": title or f"通话 {cid}",
        "created_at": now,
        "updated_at": now,
        "finished_at": None,
        "status": STATUS_UPLOADING,
        # stream identity / headers
        "serial": None,
        "first_seq": None,
        "last_seq": None,
        "channels": None,
        "pre_skip": None,
        "input_sample_rate": None,
        "head_seen": False,
        "tags_seen": False,
        "eos_seen": False,
        # validation checkpoint
        "page_count": 0,
        "raw_bytes": 0,
        "valid_offset": 0,          # end offset of the last fully valid page
        "checkpoint_granule": None,  # granule of last page completing a packet
        "duration_seconds": 0.0,
        "duration_ms": 0,
        # closure
        "abort_reason": None,
        "abort_message": None,
        "abort_offset": None,
        "bad_offset": None,
        "bad_page": None,
        "archive_bytes": None,
        "archive_sha256": None,
        "archive_eos_seq": None,
        "recovered": False,
        "meta_version": 1,
    }


class CallSession:
    def __init__(self, store: "CallStore", cid: str, meta: dict[str, Any],
                 dir_path: Path):
        self.store = store
        self.id = cid
        self.dir = dir_path
        self.raw_path = dir_path / "raw.ogg"
        self.archive_path = dir_path / "archive.ogg"
        self.meta_path = dir_path / "meta.json"
        self.meta: dict[str, Any] = meta
        self.lock = threading.RLock()
        self.parser = ogg.OggParser()
        self._raw_fd: Optional[int] = None
        self._last_meta_flush = 0.0
        self._meta_dirty = False

    # ------------------------------------------------------------------ meta

    def write_meta_locked(self) -> None:
        self.meta["updated_at"] = utc_now_iso()
        tmp = self.meta_path.with_name("meta.json.tmp")
        data = json.dumps(self.meta, ensure_ascii=False, indent=2).encode("utf-8")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.meta_path)
        self._meta_dirty = False
        self._last_meta_flush = time.monotonic()

    def maybe_flush_meta_locked(self, force: bool = False) -> None:
        if force or (self._meta_dirty and time.monotonic() - self._last_meta_flush >= 0.2):
            self.write_meta_locked()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.meta, ensure_ascii=False))

    def summary(self) -> dict[str, Any]:
        with self.lock:
            m = self.meta
            return {
                "id": m["id"],
                "title": m["title"],
                "status": m["status"],
                "created_at": m["created_at"],
                "updated_at": m["updated_at"],
                "finished_at": m["finished_at"],
                "duration_seconds": m["duration_seconds"],
                "duration_ms": m["duration_ms"],
                "raw_bytes": m["raw_bytes"],
                "valid_offset": m["valid_offset"],
                "page_count": m["page_count"],
                "head_seen": m["head_seen"],
                "tags_seen": m["tags_seen"],
                "eos_seen": m["eos_seen"],
                "abort_reason": m["abort_reason"],
                "abort_reason_label": ALL_REASON_LABELS.get(m["abort_reason"]),
                "abort_offset": m["abort_offset"],
                "archive_ready": self.archive_path.exists() and m["status"] != STATUS_UPLOADING
                                  and m["status"] != STATUS_REJECTED,
            }

    # ----------------------------------------------------------------- raw IO

    def open_raw_for_append(self) -> None:
        with self.lock:
            if self._raw_fd is None:
                self._raw_fd = os.open(self.raw_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)

    def close_raw_locked(self) -> None:
        if self._raw_fd is not None:
            try:
                os.close(self._raw_fd)
            except OSError:
                pass
            self._raw_fd = None

    def _write_raw_locked(self, chunk: bytes) -> None:
        if self._raw_fd is None:
            # Recovery-loaded session: open append if an upload somehow arrives.
            self._raw_fd = os.open(self.raw_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        mv = memoryview(chunk)
        while mv:
            written = os.write(self._raw_fd, mv)
            mv = mv[written:]
        self.meta["raw_bytes"] += len(chunk)

    # ------------------------------------------------------------- parsing

    def append_and_parse(self, chunk: bytes) -> None:
        """Append one network chunk to raw.ogg and feed the validator."""
        with self.lock:
            if self.meta["status"] != STATUS_UPLOADING:
                raise RuntimeError("call is already finalized")
            self._write_raw_locked(chunk)
            try:
                self.parser.feed(chunk, self._accept_page_locked)
            except ogg.OggBadPage as bad:
                self._finalize_bad_page_locked(bad)
                raise
            self._meta_dirty = True
            self.maybe_flush_meta_locked()

    def _accept_page_locked(self, page: ogg.OggPage) -> None:
        m = self.meta
        m["page_count"] += 1
        m["last_seq"] = page.seq
        if m["serial"] is None:
            m["serial"] = page.serial
            m["first_seq"] = page.seq

        for prefix, _length in page.packets:
            head = ogg.parse_opus_head(prefix)
            if head is not None:
                m["head_seen"] = True
                m["channels"] = head["channels"]
                m["pre_skip"] = head["pre_skip"]
                m["input_sample_rate"] = head["input_sample_rate"]
            elif ogg.is_opus_tags(prefix):
                m["tags_seen"] = True

        if page.is_eos:
            m["eos_seen"] = True

        m["valid_offset"] = page.end_offset
        if page.completed_packets > 0 and page.granule >= 0:
            m["checkpoint_granule"] = page.granule

        self._update_duration_locked()
        self._meta_dirty = True

    def _update_duration_locked(self) -> None:
        m = self.meta
        dur = ogg.validated_duration_seconds(m["checkpoint_granule"], m["pre_skip"])
        m["duration_seconds"] = round(dur, 3)
        m["duration_ms"] = int(round(dur * 1000))

    # ----------------------------------------------------------- archive

    def _eos_granule_locked(self) -> int:
        g = self.meta["checkpoint_granule"]
        return g if isinstance(g, int) and g >= 0 else 0

    def _next_eos_seq_locked(self) -> int:
        last = self.meta["last_seq"]
        return (last + 1) & 0xFFFFFFFF if isinstance(last, int) else 0

    def _copy_prefix_and_eos_locked(self) -> int:
        """Create archive.ogg = raw[0:valid_offset] verbatim + synthesized EOS."""
        m = self.meta
        cut = int(m["valid_offset"] or 0)
        serial = m["serial"]
        if serial is None:
            raise RuntimeError("cannot build archive without a serial")
        eos_seq = self._next_eos_seq_locked()
        eos = ogg.build_eos_page(serial, eos_seq, self._eos_granule_locked())

        tmp = self.archive_path.with_name("archive.ogg.tmp")
        h = hashlib.sha256()
        total = 0
        with open(self.raw_path, "rb") as src, open(tmp, "wb") as dst:
            remaining = cut
            while remaining > 0:
                buf = src.read(min(CHUNK_COPY, remaining))
                if not buf:
                    break
                dst.write(buf)
                h.update(buf)
                total += len(buf)
                remaining -= len(buf)
            dst.write(eos)
            h.update(eos)
            total += len(eos)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, self.archive_path)
        m["archive_bytes"] = total
        m["archive_sha256"] = h.hexdigest()
        m["archive_eos_seq"] = eos_seq
        return total

    def _copy_raw_as_archive_locked(self) -> int:
        """Normal completion: the upload already carries a valid EOS page."""
        tmp = self.archive_path.with_name("archive.ogg.tmp")
        h = hashlib.sha256()
        total = 0
        with open(self.raw_path, "rb") as src, open(tmp, "wb") as dst:
            while True:
                buf = src.read(CHUNK_COPY)
                if not buf:
                    break
                dst.write(buf)
                h.update(buf)
                total += len(buf)
            dst.flush()
            os.fsync(dst.fileno())
        os.replace(tmp, self.archive_path)
        self.meta["archive_bytes"] = total
        self.meta["archive_sha256"] = h.hexdigest()
        self.meta["archive_eos_seq"] = self.meta["last_seq"]
        return total

    # --------------------------------------------------------- finalization

    def _headers_complete_locked(self) -> bool:
        return bool(self.meta["head_seen"] and self.meta["tags_seen"])

    def _mark_rejected_locked(self, reason: str, message: str) -> None:
        m = self.meta
        m["status"] = STATUS_REJECTED
        m["abort_reason"] = reason
        m["abort_reason_label"] = ALL_REASON_LABELS.get(reason, reason)
        m["abort_message"] = message
        m["finished_at"] = utc_now_iso()
        self.close_raw_locked()
        self.write_meta_locked()

    def _finalize_bad_page_locked(self, bad: ogg.OggBadPage) -> None:
        m = self.meta
        if m["status"] != STATUS_UPLOADING:
            return
        m["abort_reason"] = bad.reason
        m["abort_reason_label"] = bad.to_dict()["reason_label"]
        m["abort_message"] = bad.message
        m["bad_offset"] = bad.offset
        m["abort_offset"] = bad.offset
        m["bad_page"] = bad.details
        m["finished_at"] = utc_now_iso()
        self.close_raw_locked()

        if not self._headers_complete_locked():
            missing = REASON_MISSING_HEAD if not m["head_seen"] else REASON_MISSING_TAGS
            m["status"] = STATUS_REJECTED
            m["abort_reason"] = missing
            m["abort_reason_label"] = ALL_REASON_LABELS[missing]
            m["abort_message"] = (
                f"坏页（{ogg.BAD_PAGE_REASONS.get(bad.reason, bad.reason)}）出现在必要头之前，"
                f"且缺少 {'OpusHead' if not m['head_seen'] else 'OpusTags'}，整份不收。"
                f" 坏页偏移 {bad.offset}。")
            m["bad_page"] = bad.details
            self.write_meta_locked()
            return

        self._update_duration_locked()
        self._copy_prefix_and_eos_locked()
        m["status"] = STATUS_ABORTED
        self.write_meta_locked()

    def finalize_after_eof(self, reason: str = REASON_STREAM_CLOSED) -> dict[str, Any]:
        """Called when the request body ends (clean EOF or chunk complete)."""
        with self.lock:
            m = self.meta
            if m["status"] != STATUS_UPLOADING:
                return self.snapshot()
            self.close_raw_locked()
            if os.path.exists(self.raw_path):
                m["raw_bytes"] = max(m["raw_bytes"], os.path.getsize(self.raw_path))

            if m["eos_seen"] and self._headers_complete_locked():
                self._copy_raw_as_archive_locked()
                m["status"] = STATUS_COMPLETED
                m["finished_at"] = utc_now_iso()
                self.write_meta_locked()
                return self.snapshot()

            if not self._headers_complete_locked():
                missing = REASON_MISSING_HEAD if not m["head_seen"] else REASON_MISSING_TAGS
                self._mark_rejected_locked(
                    missing,
                    f"上传结束时缺少 {'OpusHead 标识头' if missing == REASON_MISSING_HEAD else 'OpusTags 注释头'}，"
                    "整份不收。")
                return self.snapshot()

            m["status"] = STATUS_ABORTED
            m["abort_reason"] = reason
            m["abort_reason_label"] = ALL_REASON_LABELS.get(reason, reason)
            m["abort_message"] = ALL_REASON_LABELS.get(reason, reason)
            m["abort_offset"] = m["raw_bytes"]
            m["finished_at"] = utc_now_iso()
            self._update_duration_locked()
            self._copy_prefix_and_eos_locked()
            self.write_meta_locked()
            return self.snapshot()

    def finalize_disconnect(self) -> dict[str, Any]:
        """Called when reading the request body raises (client gone / reset)."""
        with self.lock:
            m = self.meta
            if m["status"] != STATUS_UPLOADING:
                return self.snapshot()
            self.close_raw_locked()
            if os.path.exists(self.raw_path):
                m["raw_bytes"] = max(m["raw_bytes"], os.path.getsize(self.raw_path))

            # A connection drop after the complete EOS stream arrived is a
            # finished recording, not an abort.
            if m["eos_seen"] and self._headers_complete_locked():
                self._copy_raw_as_archive_locked()
                m["status"] = STATUS_COMPLETED
                m["finished_at"] = utc_now_iso()
                self.write_meta_locked()
                return self.snapshot()

            if not self._headers_complete_locked():
                missing = REASON_MISSING_HEAD if not m["head_seen"] else REASON_MISSING_TAGS
                self._mark_rejected_locked(
                    missing,
                    f"连接中断时缺少 {'OpusHead 标识头' if missing == REASON_MISSING_HEAD else 'OpusTags 注释头'}，"
                    "整份不收。")
                return self.snapshot()

            m["status"] = STATUS_ABORTED
            m["abort_reason"] = REASON_CLIENT_DISCONNECT
            m["abort_reason_label"] = ALL_REASON_LABELS[REASON_CLIENT_DISCONNECT]
            m["abort_message"] = ALL_REASON_LABELS[REASON_CLIENT_DISCONNECT]
            m["abort_offset"] = m["raw_bytes"]
            m["finished_at"] = utc_now_iso()
            self._update_duration_locked()
            self._copy_prefix_and_eos_locked()
            self.write_meta_locked()
            return self.snapshot()

    def finalize_manual_abort(self) -> dict[str, Any]:
        with self.lock:
            if self.meta["status"] != STATUS_UPLOADING:
                return self.snapshot()
            self.close_raw_locked()
            m = self.meta
            if os.path.exists(self.raw_path):
                m["raw_bytes"] = max(m["raw_bytes"], os.path.getsize(self.raw_path))
            if not self._headers_complete_locked():
                missing = REASON_MISSING_HEAD if not m["head_seen"] else REASON_MISSING_TAGS
                self._mark_rejected_locked(
                    missing,
                    f"人工中止时缺少 "
                    f"{'OpusHead 标识头' if missing == REASON_MISSING_HEAD else 'OpusTags 注释头'}，整份不收。")
                return self.snapshot()
            m["status"] = STATUS_ABORTED
            m["abort_reason"] = REASON_MANUAL_ABORT
            m["abort_reason_label"] = ALL_REASON_LABELS[REASON_MANUAL_ABORT]
            m["abort_message"] = ALL_REASON_LABELS[REASON_MANUAL_ABORT]
            m["abort_offset"] = m["raw_bytes"]
            m["finished_at"] = utc_now_iso()
            self._update_duration_locked()
            self._copy_prefix_and_eos_locked()
            self.write_meta_locked()
            return self.snapshot()

    # ------------------------------------------------------------ recovery

    def recover_after_restart(self) -> None:
        """Re-scan raw.ogg and close a session left in 'uploading'."""
        with self.lock:
            m = self.meta
            if m["status"] != STATUS_UPLOADING:
                self._ensure_archive_locked()
                return

            if not self.raw_path.exists():
                self._mark_rejected_locked(
                    REASON_RAW_MISSING,
                    "重启后找不到原始上传记录 raw.ogg，无法恢复已校验内容。")
                return

            # Reset validation-derived state; the raw file is the truth.
            for key, default in (
                ("serial", None), ("first_seq", None), ("last_seq", None),
                ("channels", None), ("pre_skip", None), ("input_sample_rate", None),
                ("head_seen", False), ("tags_seen", False), ("eos_seen", False),
                ("page_count", 0), ("valid_offset", 0),
                ("checkpoint_granule", None), ("duration_seconds", 0.0),
                ("duration_ms", 0),
            ):
                m[key] = default
            m["recovered"] = True
            self.parser = ogg.OggParser()

            size = self.raw_path.stat().st_size
            m["raw_bytes"] = size
            bad: Optional[ogg.OggBadPage] = None
            try:
                with open(self.raw_path, "rb") as src:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        self.parser.feed(chunk, self._accept_page_locked)
            except ogg.OggBadPage as bp:
                bad = bp

            if bad is not None:
                self._finalize_bad_page_locked(bad)
                return

            # Clean EOF of the spool file (process was killed mid-upload or
            # the writer ended without a finalization record).
            self.close_raw_locked()
            if m["eos_seen"] and self._headers_complete_locked():
                self._copy_raw_as_archive_locked()
                m["status"] = STATUS_COMPLETED
                m["finished_at"] = utc_now_iso()
                m["abort_reason"] = None
                self.write_meta_locked()
                return

            if not self._headers_complete_locked():
                missing = REASON_MISSING_HEAD if not m["head_seen"] else REASON_MISSING_TAGS
                self._mark_rejected_locked(
                    missing,
                    f"重启恢复时发现缺少 "
                    f"{'OpusHead 标识头' if missing == REASON_MISSING_HEAD else 'OpusTags 注释头'}，整份不收。")
                return

            m["status"] = STATUS_ABORTED
            m["abort_reason"] = REASON_PROCESS_RESTART
            m["abort_reason_label"] = ALL_REASON_LABELS[REASON_PROCESS_RESTART]
            m["abort_message"] = ALL_REASON_LABELS[REASON_PROCESS_RESTART]
            m["abort_offset"] = size
            m["finished_at"] = utc_now_iso()
            self._update_duration_locked()
            self._copy_prefix_and_eos_locked()
            self.write_meta_locked()

    def _ensure_archive_locked(self) -> None:
        """Rebuild a missing archive for an already-terminal session."""
        m = self.meta
        tmp = self.archive_path.with_name("archive.ogg.tmp")
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        if self.archive_path.exists():
            return
        if m["status"] == STATUS_COMPLETED and self.raw_path.exists():
            self._copy_raw_as_archive_locked()
            self.write_meta_locked()
        elif m["status"] == STATUS_ABORTED and m["head_seen"] and m["tags_seen"] \
                and m["serial"] is not None and self.raw_path.exists():
            self._copy_prefix_and_eos_locked()
            self.write_meta_locked()

    # -------------------------------------------------------- audio view

    def audio_view(self) -> Optional[dict[str, Any]]:
        """Snapshot a streamable playable view at request start.

        For an in-progress call this is the verbatim validated prefix plus a
        freshly built EOS page; the cutoff and EOS parameters are captured now
        so later uploads/finalization cannot change this response.
        """
        with self.lock:
            m = self.meta
            if m["status"] == STATUS_REJECTED:
                return {"available": False, "reason": m["abort_reason"], "meta": dict(m)}

            if m["status"] == STATUS_UPLOADING:
                if not m["head_seen"] or m["serial"] is None:
                    return {"available": False, "reason": "headers_not_ready", "meta": dict(m)}
                cut = int(m["valid_offset"] or 0)
                eos = ogg.build_eos_page(
                    m["serial"], self._next_eos_seq_locked(), self._eos_granule_locked())
                return {
                    "available": True,
                    "kind": "virtual",
                    "raw_path": str(self.raw_path),
                    "cut": cut,
                    "eos": eos,
                    "total": cut + len(eos),
                    "partial": True,
                    "duration_seconds": m["duration_seconds"],
                    "meta": json.loads(json.dumps(m, ensure_ascii=False)),
                    "filename": f"call-{self.id}-partial.ogg",
                }

            # Terminal accepted session: serve the materialized archive.
            if self.archive_path.exists():
                return {
                    "available": True,
                    "kind": "file",
                    "path": str(self.archive_path),
                    "total": self.archive_path.stat().st_size,
                    "partial": m["status"] == STATUS_ABORTED,
                    "duration_seconds": m["duration_seconds"],
                    "meta": json.loads(json.dumps(m, ensure_ascii=False)),
                    "filename": f"call-{self.id}.ogg",
                }
            return {"available": False, "reason": "archive_missing", "meta": dict(m)}


class CallStore:
    def __init__(self, data_dir: str | os.PathLike[str]):
        self.data_dir = Path(data_dir)
        self.calls_dir = self.data_dir / "calls"
        self.calls_dir.mkdir(parents=True, exist_ok=True)
        self._registry_lock = threading.RLock()
        self._calls: dict[str, CallSession] = {}
        # Pinned playback/download snapshots: tiny metadata only (a virtual
        # view references raw.ogg + a 27-byte EOS page); no audio bytes.
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._snap_lock = threading.Lock()
        self._load_and_recover()

    # ------------------------------------------------------------ snapshots

    def create_snapshot(self, cid: str) -> Optional[tuple[str, dict[str, Any]]]:
        session = self.get(cid)
        if session is None:
            return None
        view = session.audio_view()
        if view is None or not view.get("available"):
            return None
        sid = secrets.token_hex(8)
        with self._snap_lock:
            self._snapshots[sid] = view
            if len(self._snapshots) > 256:
                for old in list(self._snapshots)[:-256]:
                    self._snapshots.pop(old, None)
        return sid, view

    def get_snapshot(self, sid: str) -> Optional[dict[str, Any]]:
        with self._snap_lock:
            return self._snapshots.get(sid)

    # ------------------------------------------------------------ registry

    def create_call(self, title: Optional[str] = None, cid: Optional[str] = None) -> CallSession:
        if cid is not None:
            cid = cid.strip()
            if not safe_call_id(cid):
                raise ValueError("invalid call id")
        else:
            cid = new_call_id()
        with self._registry_lock:
            if cid in self._calls or (self.calls_dir / cid).exists():
                raise ValueError(f"call {cid} already exists")
            d = self.calls_dir / cid
            d.mkdir(parents=True, exist_ok=True)
            meta = _initial_meta(cid, title)
            session = CallSession(self, cid, meta, d)
            session.write_meta_locked()
            session.open_raw_for_append()
            self._calls[cid] = session
            return session

    def get(self, cid: str) -> Optional[CallSession]:
        with self._registry_lock:
            return self._calls.get(cid)

    def require(self, cid: str) -> CallSession:
        s = self.get(cid)
        if s is None:
            raise KeyError(cid)
        return s

    def list_summaries(self) -> list[dict[str, Any]]:
        with self._registry_lock:
            sessions = list(self._calls.values())
        items = [s.summary() for s in sessions]
        items.sort(key=lambda x: x["created_at"], reverse=True)
        return items

    # ------------------------------------------------------------ startup

    def _load_and_recover(self) -> None:
        for d in sorted(self.calls_dir.iterdir()):
            if not d.is_dir():
                continue
            meta_path = d / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            cid = meta.get("id") or d.name
            if not safe_call_id(cid):
                continue
            session = CallSession(self, cid, meta, d)
            self._calls[cid] = session
            # Recovery may re-scan a potentially long raw file; run it
            # synchronously so the first request sees consistent state.
            session.recover_after_restart()

    def stats(self) -> dict[str, Any]:
        with self._registry_lock:
            n = len(self._calls)
            uploading = sum(1 for s in self._calls.values()
                            if s.meta.get("status") == STATUS_UPLOADING)
        return {"calls": n, "uploading": uploading, "data_dir": str(self.data_dir)}
