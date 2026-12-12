"""Streaming Ogg/Opus page validation and closure helpers.

Implements the subset of the Ogg container (RFC 3533) and Ogg Opus
(RFC 7845) rules needed by the recording archive service:

* incremental, bounded-memory page framing (one page <= 65307 bytes);
* Ogg page CRC verification (poly 0x04c11db7, table driven);
* capture-pattern / version checks;
* serial-number and page-sequence continuity checks;
* OpusHead / OpusTags packet detection and pre-skip extraction;
* granule based validated duration at 48 kHz minus pre-skip;
* synthesis of a valid End-Of-Stream page used to close an archive.

The parser never retains audio packets: it only keeps the first 16
bytes of the packet currently being reassembled for header detection.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable, Optional

OGG_MAGIC = b"OggS"
OGG_VERSION = 0
HEADER_LEN = 27
MAX_SEGMENTS = 255
MAX_PAGE_DATA = MAX_SEGMENTS * 255  # 65025
MAX_PAGE_BYTES = HEADER_LEN + MAX_SEGMENTS + MAX_PAGE_DATA  # 65307

FLAG_CONTINUATION = 0x01
FLAG_BOS = 0x02
FLAG_EOS = 0x04

GRANULE_UNKNOWN = -(1 << 64)  # two's complement -1


# ---------------------------------------------------------------------------
# Ogg CRC (RFC 3533): polynomial 0x04c11db7, MSB-first, init 0, no final xor
# ---------------------------------------------------------------------------

def _build_crc_table() -> list[int]:
    table = [0] * 256
    for i in range(256):
        crc = i << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
        table[i] = crc
    return table


CRC_TABLE = _build_crc_table()


def ogg_crc(data: bytes | bytearray) -> int:
    crc = 0
    table = CRC_TABLE
    for b in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ table[((crc >> 24) ^ b) & 0xFF]
    return crc


def ogg_crc_bitwise(data: bytes) -> int:
    """Reference implementation, used by tests to cross-check the table."""
    crc = 0
    for b in data:
        crc ^= b << 24
        for _ in range(8):
            if crc & 0x80000000:
                crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFF
    return crc


# ---------------------------------------------------------------------------
# Bad page error
# ---------------------------------------------------------------------------

REASON_CRC = "bad_page_crc"
REASON_MAGIC = "bad_page_magic"
REASON_VERSION = "bad_page_version"
REASON_SEQ = "bad_page_seq"
REASON_SERIAL = "bad_page_serial"

BAD_PAGE_REASONS = {
    REASON_CRC: "Ogg 页校验和（CRC）错误",
    REASON_MAGIC: "Ogg 页魔数（OggS）错误",
    REASON_VERSION: "Ogg 页版本号错误",
    REASON_SEQ: "Ogg 页序号跳号",
    REASON_SERIAL: "Ogg 流序列号不符",
}


class OggBadPage(Exception):
    """Raised when a framed Ogg page fails validation."""

    def __init__(self, reason: str, offset: int, message: str,
                 details: Optional[dict] = None, frame_len: Optional[int] = None):
        super().__init__(message)
        self.reason = reason
        self.offset = offset          # absolute byte offset of the page start
        self.message = message
        self.details = details or {}
        self.frame_len = frame_len

    def to_dict(self) -> dict:
        d = {
            "reason": self.reason,
            "reason_label": BAD_PAGE_REASONS.get(self.reason, self.reason),
            "offset": self.offset,
            "message": self.message,
        }
        if self.details:
            d["details"] = self.details
        return d


# ---------------------------------------------------------------------------
# Page representation
# ---------------------------------------------------------------------------

@dataclass
class OggPage:
    offset: int                 # absolute offset of page start in the stream
    end_offset: int             # absolute offset just past the page
    version: int
    header_type: int
    granule: int                 # signed 64-bit
    serial: int
    seq: int
    crc_stored: int
    crc_calc: int
    segment_table: bytes
    frame: bytes                 # full page bytes (header + table + data)
    packets: list[tuple[bytes, int]] = field(default_factory=list)
    # (prefix up to 16 bytes, total packet length) for packets completing here
    completed_packets: int = 0
    # Number of lacing segments that belong to complete packets on this
    # page.  Smaller than ``len(segment_table)`` when the final packet
    # continues onto the next page.
    complete_seg_count: int = 0
    # Absolute stream offset just past the last packet that completes on
    # this page (equal to ``offset`` when no packet completes here).
    committed_end: int = 0
    # True when the last packet on this page ends exactly at the page end.
    ends_at_boundary: bool = True

    @property
    def is_bos(self) -> bool:
        return bool(self.header_type & FLAG_BOS)

    @property
    def is_eos(self) -> bool:
        return bool(self.header_type & FLAG_EOS)

    @property
    def is_continuation(self) -> bool:
        return bool(self.header_type & FLAG_CONTINUATION)


# ---------------------------------------------------------------------------
# Incremental parser
# ---------------------------------------------------------------------------

class OggParser:
    """Push parser.

    Feed arbitrary byte chunks via :meth:`feed`.  Every fully framed and
    validated page is handed to ``accept``.  The first invalid page raises
    :class:`OggBadPage`; the parser is not usable afterwards (the session is
    terminal in that case).
    """

    def __init__(self):
        self._buf = bytearray()
        self._base = 0             # absolute stream offset of buf[0]
        self.serial: Optional[int] = None
        self.last_seq: Optional[int] = None
        # packet reassembly state (only the first 16 bytes are retained)
        self._pkt_prefix = bytearray()
        self._pkt_len = 0

    # -- public API ---------------------------------------------------------

    def feed(self, data: bytes | bytearray, accept: Callable[[OggPage], None]) -> None:
        if data:
            self._buf.extend(data)
        while True:
            page = self._extract_page()
            if page is None:
                return
            self._scan_packets(page)
            accept(page)

    def buffered_bytes(self) -> int:
        return len(self._buf)

    # -- framing / validation ----------------------------------------------

    def _declared_frame_len(self) -> tuple[int, int, bytes]:
        nseg = self._buf[26]
        seg_table = bytes(self._buf[27:27 + nseg])
        return HEADER_LEN + nseg + sum(seg_table), nseg, seg_table

    def _extract_page(self) -> Optional[OggPage]:
        if len(self._buf) < HEADER_LEN:
            return None

        frame_len, nseg, seg_table = self._declared_frame_len()
        if frame_len > MAX_PAGE_BYTES:
            # Cannot happen for a well-formed nseg table (max is bounded),
            # but keep the guard explicit.
            raise OggBadPage(
                REASON_MAGIC, self._base,
                f"declared page length {frame_len} exceeds maximum {MAX_PAGE_BYTES}",
                {"declared_length": frame_len}, frame_len=frame_len)
        if len(self._buf) < frame_len:
            return None  # wait for more bytes

        frame = bytes(self._buf[:frame_len])
        start = self._base

        if frame[0:4] != OGG_MAGIC:
            raise OggBadPage(
                REASON_MAGIC, start,
                f"bad capture pattern {frame[0:4]!r} (expected b'OggS')",
                {"actual_magic": frame[0:4].hex(), "declared_length": frame_len},
                frame_len=frame_len)

        version = frame[4]
        if version != OGG_VERSION:
            raise OggBadPage(
                REASON_VERSION, start,
                f"unsupported Ogg version {version} (expected 0)",
                {"actual_version": version}, frame_len=frame_len)

        header_type = frame[5]
        granule = struct.unpack_from("<q", frame, 6)[0]
        serial = struct.unpack_from("<I", frame, 14)[0]
        seq = struct.unpack_from("<I", frame, 18)[0]
        crc_stored = struct.unpack_from("<I", frame, 22)[0]

        zeroed = bytearray(frame)
        struct.pack_into("<I", zeroed, 22, 0)
        crc_calc = ogg_crc(zeroed)
        if crc_calc != crc_stored:
            raise OggBadPage(
                REASON_CRC, start,
                f"CRC mismatch at page offset {start}: stored 0x{crc_stored:08x} "
                f"calculated 0x{crc_calc:08x}",
                {"stored_crc": f"0x{crc_stored:08x}",
                 "calculated_crc": f"0x{crc_calc:08x}",
                 "serial": serial, "seq": seq},
                frame_len=frame_len)

        if self.serial is None:
            self.serial = serial
        elif serial != self.serial:
            raise OggBadPage(
                REASON_SERIAL, start,
                f"serial mismatch at page offset {start}: page serial "
                f"0x{serial:08x} differs from stream serial 0x{self.serial:08x}",
                {"actual_serial": f"0x{serial:08x}",
                 "expected_serial": f"0x{self.serial:08x}",
                 "seq": seq},
                frame_len=frame_len)

        expected_seq = 0 if self.last_seq is None else (self.last_seq + 1) & 0xFFFFFFFF
        if seq != expected_seq:
            raise OggBadPage(
                REASON_SEQ, start,
                f"page sequence gap at offset {start}: got seq {seq}, "
                f"expected {expected_seq}",
                {"actual_seq": seq, "expected_seq": expected_seq,
                 "last_seq": self.last_seq},
                frame_len=frame_len)
        self.last_seq = seq

        page = OggPage(
            offset=start,
            end_offset=start + frame_len,
            version=version,
            header_type=header_type,
            granule=granule,
            serial=serial,
            seq=seq,
            crc_stored=crc_stored,
            crc_calc=crc_calc,
            segment_table=seg_table,
            frame=frame,
            ends_at_boundary=(nseg == 0 or seg_table[-1] < 255),
        )

        del self._buf[:frame_len]
        self._base += frame_len
        return page

    # -- lacing / packet scan ----------------------------------------------

    def _scan_packets(self, page: OggPage) -> None:
        """Walk lacing values and report packets completing on this page.

        Only the first 16 bytes of each packet are retained (enough for the
        OpusHead/OpusTags magic and fixed header fields).  A final lacing
        value of 255 means the packet continues on the following page; the
        page is then ``truncated`` to the last byte belonging to a complete
        packet so callers never treat an incomplete packet as validated
        audio.
        """
        frame = page.frame
        data_off = HEADER_LEN + len(page.segment_table)
        dpos = data_off
        prefix = self._pkt_prefix
        plen = self._pkt_len

        # Number of segments belonging to packets that complete here, and
        # the absolute offset just past the last such packet.
        complete_segs = 0
        committed_end = page.offset
        for idx, lv in enumerate(page.segment_table):
            seg = frame[dpos:dpos + lv]
            dpos += lv
            plen += lv
            if len(prefix) < 16:
                take = min(16 - len(prefix), lv)
                if take > 0:
                    prefix.extend(seg[:take])
            if lv < 255:
                # A lacing value below 255 terminates the packet.
                page.packets.append((bytes(prefix), plen))
                page.completed_packets += 1
                prefix.clear()
                plen = 0
                complete_segs = idx + 1
                committed_end = page.offset + dpos

        self._pkt_prefix = prefix
        self._pkt_len = plen

        ends_at_boundary = plen == 0
        if ends_at_boundary:
            # Nothing dangles: the whole page is committed (this also covers
            # an empty page, e.g. the synthesized EOS page).
            committed_end = page.offset + len(frame)

        page.complete_seg_count = complete_segs
        page.committed_end = committed_end
        page.ends_at_boundary = ends_at_boundary

    @staticmethod
    def truncate_page(page: OggPage) -> OggPage:
        """Rebuild ``page`` ending at its last complete packet.

        Returns a new page whose bytes stop at the last packet that is
        fully contained in ``page``.  When the page already ends on a
        packet boundary it is returned unchanged; when no packet completes
        on the page the result is empty (``offset == end_offset``).

        The rebuilt page needs a shortened segment table (and therefore a
        shorter header), so it is re-framed and the CRC recomputed.  The
        original raw bytes of the page remain untouched in ``raw.ogg``.
        """
        nseg = page.complete_seg_count
        if page.ends_at_boundary:
            return page
        orig_data_off = HEADER_LEN + len(page.segment_table)
        keep_data = sum(page.segment_table[:nseg])
        if nseg == 0:
            return OggPage(
                offset=page.offset, end_offset=page.offset,
                version=page.version, header_type=page.header_type,
                granule=page.granule, serial=page.serial, seq=page.seq,
                crc_stored=page.crc_stored, crc_calc=page.crc_calc,
                segment_table=b"", frame=b"", packets=[],
                completed_packets=0, committed_end=page.committed_end,
                ends_at_boundary=True)
        header = bytearray(page.frame[:HEADER_LEN])
        header[26] = nseg
        frame = bytes(header) + page.segment_table[:nseg] \
            + page.frame[orig_data_off:orig_data_off + keep_data]
        frame = bytearray(frame)
        struct.pack_into("<I", frame, 22, 0)
        struct.pack_into("<I", frame, 22, ogg_crc(frame))
        frame = bytes(frame)
        end = page.offset + len(frame)
        return OggPage(
            offset=page.offset, end_offset=end,
            version=page.version, header_type=page.header_type,
            granule=page.granule, serial=page.serial, seq=page.seq,
            crc_stored=struct.unpack_from("<I", frame, 22)[0],
            crc_calc=struct.unpack_from("<I", frame, 22)[0],
            segment_table=page.segment_table[:nseg],
            frame=frame, packets=list(page.packets),
            completed_packets=page.completed_packets,
            complete_seg_count=nseg, committed_end=end,
            ends_at_boundary=True)


# ---------------------------------------------------------------------------
# Opus header helpers
# ---------------------------------------------------------------------------

def parse_opus_head(prefix: bytes) -> Optional[dict]:
    """Extract OpusHead fields from the first >=16 bytes of the packet."""
    if len(prefix) < 16 or prefix[:8] != b"OpusHead":
        return None
    version = prefix[8]
    channels = prefix[9]
    pre_skip = struct.unpack_from("<H", prefix, 10)[0]
    input_rate = struct.unpack_from("<I", prefix, 12)[0]
    return {
        "version": version,
        "channels": channels,
        "pre_skip": pre_skip,
        "input_sample_rate": input_rate or 48000,
    }


def is_opus_tags(prefix: bytes) -> bool:
    return prefix[:8] == b"OpusTags"


def validated_duration_seconds(granule: Optional[int], pre_skip: Optional[int]) -> float:
    """RFC 7845 section 4.3: playback time = (granule - pre-skip) / 48000."""
    if granule is None or granule < 0 or granule == GRANULE_UNKNOWN:
        return 0.0
    skip = pre_skip or 0
    return max(0, granule - skip) / 48000.0


def build_eos_page(serial: int, seq: int, granule: int) -> bytes:
    """Build a valid 27-byte empty End-Of-Stream page with a correct CRC.

    An empty page (zero segment table entries) is legal and cleanly closes
    a prefix that ends on a page boundary.
    """
    page = bytearray(HEADER_LEN)
    page[0:4] = OGG_MAGIC
    page[4] = OGG_VERSION
    page[5] = FLAG_EOS
    struct.pack_into("<q", page, 6, granule if granule >= 0 else 0)
    struct.pack_into("<I", page, 14, serial & 0xFFFFFFFF)
    struct.pack_into("<I", page, 18, seq & 0xFFFFFFFF)
    struct.pack_into("<I", page, 22, 0)  # CRC field zeroed while computing
    page[26] = 0                         # no segments
    struct.pack_into("<I", page, 22, ogg_crc(page))
    return bytes(page)


def format_clock(seconds: float) -> str:
    """Format seconds as H:MM:SS.t (tenths) for the UI."""
    if seconds is None or seconds < 0:
        seconds = 0.0
    tenths = int(round(seconds * 10))
    h, rem = divmod(tenths, 36000)
    m, rem = divmod(rem, 600)
    s, t = divmod(rem, 10)
    if h:
        return f"{h}:{m:02d}:{s:02d}.{t}"
    return f"{m:02d}:{s:02d}.{t}"
