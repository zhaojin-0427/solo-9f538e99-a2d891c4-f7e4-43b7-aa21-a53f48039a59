"""Streaming candump line parser.

Supports the candump line dialects that show up in real technician captures and
in synthetic test logs:

* ``candump -L`` / canplayer log format::

      (1733875200.123456) can0 7E0#0201000000000000
      (1733875200.123456) can0 7E8#06410C1AF8000000

* plain ``candump`` spaced format (with or without a timestamp prefix)::

      can0  7E0   [8]  02 01 00 00 00 00 00 00
      (1733875200.123456) can0  7E8   [8]  06 41 0C 1A F8 00 00 00

* compact ``ID#HEX`` lines, optionally with a ``[seconds]`` / ``(seconds)`` /
  ``YYYY-MM-DD HH:MM:SS.mmm`` timestamp prefix::

      [0.020123] 7E8#06410C1AF8000000
      2024-12-11 10:00:00.123 7E0#020100

Every non-empty line that cannot be decoded is returned as a :class:`BadLine`
with its 1-based physical line number, so callers can report it instead of
crashing.

The parser is line-at-a-time: it never holds the whole log in memory.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Optional, Union

__all__ = ["Frame", "BadLine", "ParsedLine", "parse_line", "iter_lines", "iter_file"]

_HEX = re.compile(r"^[0-9A-Fa-f]*$")
_HEX2 = re.compile(r"^[0-9A-Fa-f]{2}$")
_ID = r"(?:0x)?([0-9A-Fa-f]{1,8})"

# (epoch seconds in parens) iface ID#hex
_RE_LOG_HASH = re.compile(
    r"^\s*(?:\((?P<ts>\d+(?:\.\d+)?)\)\s+)?"
    r"(?P<iface>[A-Za-z0-9_.\-]+)\s+"
    r"(?:0x)?(?P<cid>[0-9A-Fa-f]{1,8})#"
    r"(?P<data>[0-9A-Fa-f]*)\s*$"
)

# optional (ts) / [ts] prefix, iface, ID, [DLC], spaced bytes
_RE_SPACED = re.compile(
    r"^\s*"
    r"(?:[(\[](?P<ts>\d+(?:\.\d+)?)[)\]]\s+)?"
    r"(?P<iface>[A-Za-z0-9_.\-]+)\s+"
    r"(?:0x)?(?P<cid>[0-9A-Fa-f]{1,8})\s+"
    r"\[(?P<dlc>\d{1,3})\]\s*"
    r"(?P<bytes>(?:[0-9A-Fa-f]{2}[\s]?)*)\s*$"
)

# [ts] ID#hex  or  (ts) ID#hex  or  bare ID#hex
_RE_BARE_HASH = re.compile(
    r"^\s*(?:[(\[](?P<ts>\d+(?:\.\d+)?)[)\]]\s+)?"
    r"(?:0x)?(?P<cid>[0-9A-Fa-f]{1,8})#"
    r"(?P<data>[0-9A-Fa-f]*)\s*$"
)

# wall-clock date/time prefix followed by either hash or spaced form
_RE_DATETIME = re.compile(
    r"^\s*"
    r"(?P<date>\d{4}[-/]\d{1,2}[-/]\d{1,2})[ T]"
    r"(?P<clock>\d{1,2}:\d{2}:\d{2}(?:[.,]\d+)?)\s+"
    r"(?:(?P<iface>[A-Za-z0-9_.\-]+)\s+)?"
    r"(?:0x)?(?P<cid>[0-9A-Fa-f]{1,8})"
    r"(?:#(?P<hashdata>[0-9A-Fa-f]*)"
    r"|\s+\[(?P<dlc>\d{1,3})\]\s*(?P<spaced>(?:[0-9A-Fa-f]{2}[\s]?)*))"
    r"\s*$"
)

# leading bare float timestamp + rest (rest tried by the other patterns after
# stripping the prefix; this regex only detects the prefix).
_RE_LEAD_FLOAT = re.compile(r"^\s*(?P<ts>\d+\.\d+)\s+(?P<rest>.*\S)\s*$")

_COMMENT_PREFIXES = ("#", "//", ";", "candump ")


@dataclass(frozen=True)
class Frame:
    lineno: int
    can_id: int
    data: bytes
    ts: Optional[float]          # seconds on a monotonic/epoch clock, or None
    ts_raw: Optional[str]        # original timestamp token text
    iface: Optional[str]
    raw: str
    dialect: str                 # "log_hash" | "spaced" | "bare_hash" | "datetime"

    @property
    def data_hex(self) -> str:
        return self.data.hex().upper()


@dataclass(frozen=True)
class BadLine:
    lineno: int
    raw: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict:
        d = {
            "line": self.lineno,
            "reason": self.reason,
            "raw": self.raw.rstrip("\n")[:500],
        }
        if self.detail:
            d["detail"] = self.detail
        return d


ParsedLine = Union[Frame, BadLine]


def _parse_wallclock(date: str, clock: str) -> tuple[Optional[float], str]:
    """Parse ``2024-12-11 10:00:00.123456`` (or comma fraction) to epoch seconds."""
    frac = 0.0
    main_clock = clock
    if "," in clock:
        main_clock, frac_s = clock.split(",", 1)
        if frac_s.isdigit():
            frac = float("0." + frac_s)
    elif "." in clock:
        main_clock, frac_s = clock.split(".", 1)
        if frac_s.isdigit():
            frac = float("0." + frac_s)
    try:
        y, m, d = (int(x) for x in date.replace("/", "-").split("-"))
        hh, mm, ss = (int(x) for x in main_clock.split(":"))
        dt = datetime(y, m, d, hh, mm, ss, tzinfo=timezone.utc)
        return dt.timestamp() + frac, f"{date} {clock}"
    except (ValueError, OverflowError):
        return None, f"{date} {clock}"


def _decode_hex_data(hexstr: str) -> Optional[bytes]:
    if hexstr is None:
        return None
    if len(hexstr) % 2 != 0 or not _HEX.match(hexstr):
        return None
    try:
        return bytes.fromhex(hexstr)
    except ValueError:
        return None


def _decode_spaced(text: str) -> Optional[bytes]:
    if text is None or text.strip() == "":
        return b""
    tokens = text.split()
    out = bytearray()
    for tok in tokens:
        if not _HEX2.match(tok):
            return None
        out.append(int(tok, 16))
    return bytes(out)


def _make_frame(
    lineno: int,
    raw: str,
    cid_text: str,
    data: bytes,
    ts_text: Optional[str],
    iface: Optional[str],
    dialect: str,
    ts_sec: Optional[float] = None,
) -> Frame:
    can_id = int(cid_text, 16)
    if ts_sec is None and ts_text is not None:
        try:
            ts_sec = float(ts_text)
        except ValueError:
            ts_sec = None
    return Frame(
        lineno=lineno,
        can_id=can_id,
        data=data,
        ts=ts_sec,
        ts_raw=ts_text,
        iface=iface,
        raw=raw.rstrip("\n"),
        dialect=dialect,
    )


def parse_line(raw: str, lineno: int) -> ParsedLine:
    """Parse one physical log line (without needing its newline)."""
    line = raw.rstrip("\r\n")
    stripped = line.strip()

    if stripped == "":
        # Blank lines are separators, not corruption. Represent as a special
        # None-ish marker via BadLine? Callers filter blanks before calling.
        return BadLine(lineno=lineno, raw=raw, reason="blank_line")

    if stripped.startswith(_COMMENT_PREFIXES):
        return BadLine(lineno=lineno, raw=raw, reason="comment_line")

    # 1) candump -L: (ts) iface ID#HEX
    m = _RE_LOG_HASH.match(line)
    if m:
        data = _decode_hex_data(m.group("data") or "")
        if data is None:
            return BadLine(
                lineno, raw, "bad_hex_payload",
                f"CAN id {m.group('cid')} has malformed hex data "
                f"{(m.group('data') or '')[:40]!r} (odd length or non-hex)",
            )
        return _make_frame(
            lineno, raw, m.group("cid"), data,
            m.group("ts"), m.group("iface"), "log_hash",
        )

    # 2) default candump spaced: iface ID [DLC] bytes...
    m = _RE_SPACED.match(line)
    if m:
        data = _decode_spaced(m.group("bytes") or "")
        if data is None:
            return BadLine(lineno, raw, "bad_byte_list", "spaced byte list contains non-hex tokens")
        dlc = int(m.group("dlc"))
        if len(data) != dlc:
            # DLC/byte mismatch is a malformed frame line (often truncation).
            return BadLine(
                lineno, raw, "dlc_length_mismatch",
                f"declared DLC={dlc} but found {len(data)} data bytes",
            )
        return _make_frame(
            lineno, raw, m.group("cid"), data,
            m.group("ts"), m.group("iface"), "spaced",
        )

    # 3) wall-clock datetime prefix
    m = _RE_DATETIME.match(line)
    if m:
        ts_sec, ts_raw = _parse_wallclock(m.group("date"), m.group("clock"))
        if m.group("hashdata") is not None:
            data = _decode_hex_data(m.group("hashdata") or "")
            if data is None:
                return BadLine(lineno, raw, "bad_hex_payload", "malformed hex after '#'")
        else:
            data = _decode_spaced(m.group("spaced") or "")
            if data is None:
                return BadLine(lineno, raw, "bad_byte_list", "spaced byte list contains non-hex tokens")
            dlc = int(m.group("dlc"))
            if len(data) != dlc:
                return BadLine(lineno, raw, "dlc_length_mismatch",
                               f"declared DLC={dlc} but found {len(data)} data bytes")
        return _make_frame(lineno, raw, m.group("cid"), data, ts_raw,
                           m.group("iface"), "datetime", ts_sec=ts_sec)

    # 4) compact ID#HEX with optional bracket/paren timestamp
    m = _RE_BARE_HASH.match(line)
    if m:
        data = _decode_hex_data(m.group("data") or "")
        if data is None:
            return BadLine(lineno, raw, "bad_hex_payload",
                           f"malformed hex data after '#' for id {m.group('cid')}")
        return _make_frame(lineno, raw, m.group("cid"), data,
                           m.group("ts"), None, "bare_hash")

    # 5) leading bare float timestamp, then retry the remainder as a line.
    m = _RE_LEAD_FLOAT.match(line)
    if m:
        rest = m.group("rest")
        sub = parse_line(rest + "\n", lineno)
        if isinstance(sub, Frame):
            # Attach the leading timestamp if the inner dialect had none.
            if sub.ts is None:
                return Frame(
                    lineno=lineno, can_id=sub.can_id, data=sub.data,
                    ts=float(m.group("ts")), ts_raw=m.group("ts"),
                    iface=sub.iface, raw=line, dialect=sub.dialect + "_leadts",
                )
            return sub
        if isinstance(sub, BadLine) and sub.reason not in ("blank_line", "comment_line"):
            # Re-report with the original raw line.
            return BadLine(lineno, raw, sub.reason, sub.detail)

    # 6) looks like a CAN-ish fragment but is cut/malformed (truncated tail).
    if "#" in line or re.search(r"\b[0-9A-Fa-f]{3,8}\s*\[\d+\]", line):
        return BadLine(lineno, raw, "malformed_can_line",
                       "line resembles a CAN frame but could not be decoded (possible truncation)")

    return BadLine(lineno=lineno, raw=raw, reason="unrecognized_line",
                   detail="not a supported candump line format")


def iter_lines(text: str) -> Iterator[ParsedLine]:
    """Parse a whole text blob (small logs / tests)."""
    for lineno, line in enumerate(text.splitlines(keepends=True), 1):
        yield parse_line(line, lineno)


def iter_file(path: str, encoding: str = "utf-8") -> Iterator[ParsedLine]:
    """Stream a log file line by line with bounded memory."""
    with open(path, "r", encoding=encoding, errors="replace", newline="") as fh:
        for lineno, line in enumerate(fh, 1):
            yield parse_line(line, lineno)
