"""ISO 15765-2 (ISO-TP) reassembly for classic-CAN 11-bit diagnostic IDs.

The reassembler is per CAN identifier and strictly streaming.  It emits two
kinds of events as frames are consumed:

* :class:`IsoMessage` — a fully reassembled UDS payload with its line span;
* :class:`IsoCorruption` — one damaged ISO-TP message with the offending line
  number(s) and a stable reason code.

Damage isolation rules implemented here:

* a CF whose sequence number is not the expected one invalidates exactly the
  in-progress message (``sequence_gap``); the channel stays in a discard mode
  until the next SF/FF so trailing CFs of the same broken transfer are
  absorbed and never leak into the next request/response;
* a CF with no preceding FF is reported as ``missing_first_frame`` and the
  orphan run is coalesced until the next start frame;
* an FF whose declared length is inconsistent (``length_declaration``) or that
  never receives enough bytes before a new start / EOF is reported as
  ``length_mismatch`` / ``truncated``;
* short/malformed PCI frames are reported as ``bad_frame``.

Flow-control frames (PCI type 3) are ignored: they are link-control traffic,
never UDS data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, Optional, Union

__all__ = ["IsoMessage", "IsoCorruption", "IsoTpReassembler", "PCI_SF", "PCI_FF", "PCI_CF", "PCI_FC"]

PCI_SF = 0
PCI_FF = 1
PCI_CF = 2
PCI_FC = 3

MAX_CLASSIC_LENGTH = 4095


@dataclass
class IsoMessage:
    can_id: int
    payload: bytes
    first_line: int
    last_line: int
    t0: Optional[float]
    t_last: Optional[float]
    frame_count: int
    t0_raw: Optional[str] = None
    t_last_raw: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "can_id": f"0x{self.can_id:03X}",
            "payload_hex": self.payload.hex().upper(),
            "line_start": self.first_line,
            "line_end": self.last_line,
            "frame_count": self.frame_count,
            "time": self.t0_raw,
        }


@dataclass
class IsoCorruption:
    can_id: int
    reason: str
    line: int                       # primary detection line
    line_start: int                 # first line of the involved message
    line_end: int                   # last absorbed line
    detail: str
    expected_sn: Optional[int] = None
    actual_sn: Optional[int] = None
    declared_length: Optional[int] = None

    def to_dict(self) -> dict:
        d = {
            "reason": self.reason,
            "reason_label_zh": _REASON_ZH.get(self.reason, self.reason),
            "can_id": f"0x{self.can_id:03X}",
            "line": self.line,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "detail": self.detail,
        }
        if self.expected_sn is not None:
            d["expected_sequence"] = self.expected_sn
        if self.actual_sn is not None:
            d["actual_sequence"] = self.actual_sn
        if self.declared_length is not None:
            d["declared_length"] = self.declared_length
        return d


_REASON_ZH = {
    "sequence_gap": "续帧序号跳变",
    "missing_first_frame": "缺少首帧",
    "length_declaration": "长度声明不符",
    "length_mismatch": "重组长度与声明不符",
    "truncated": "报文截断",
    "bad_frame": "CAN/ISO-TP 帧损坏",
    "superseded": "未完成的传输被新首帧取代",
}


@dataclass
class _State:
    ff_line: int
    t0: Optional[float]
    last_line: int
    t_last: Optional[float]
    declared: int
    buf: bytearray = field(default_factory=bytearray)
    next_sn: int = 1
    frame_count: int = 1  # the FF itself
    mode: str = "good"   # good | bad
    corr: Optional[IsoCorruption] = None
    t0_raw: Optional[str] = None
    t_last_raw: Optional[str] = None


Event = Union[IsoMessage, IsoCorruption]


class IsoTpReassembler:
    """One reassembly state machine per CAN identifier."""

    def __init__(self) -> None:
        self._states: dict[int, _State] = {}

    # ------------------------------------------------------------------ feed
    def feed(self, can_id: int, data: bytes, lineno: int,
             ts: Optional[float], ts_raw: Optional[str] = None) -> list[Event]:
        events: list[Event] = []
        if not data:
            events.append(IsoCorruption(
                can_id=can_id, reason="bad_frame", line=lineno,
                line_start=lineno, line_end=lineno,
                detail="CAN frame has zero data bytes, no ISO-TP PCI byte",
            ))
            return events

        pci_type = data[0] >> 4
        low = data[0] & 0x0F

        if pci_type == PCI_FC:
            # Flow control: link layer only. It must never disturb assembly.
            return events

        if pci_type == PCI_SF:
            events.extend(self._on_sf(can_id, data, low, lineno, ts, ts_raw))
        elif pci_type == PCI_FF:
            events.extend(self._on_ff(can_id, data, low, lineno, ts, ts_raw))
        elif pci_type == PCI_CF:
            events.extend(self._on_cf(can_id, data, low, lineno, ts, ts_raw))
        else:
            events.append(IsoCorruption(
                can_id=can_id, reason="bad_frame", line=lineno,
                line_start=lineno, line_end=lineno,
                detail=f"unknown ISO-TP PCI type {pci_type} in byte 0x{data[0]:02X}",
            ))
        return events

    # --------------------------------------------------------------- handlers
    def _abort_active(self, can_id: int, new_line: int) -> list[Event]:
        """If a transfer is open on this id, close it as corrupted."""
        st = self._states.pop(can_id, None)
        if st is None:
            return []
        if st.mode == "bad" and st.corr is not None:
            st.corr.line_end = max(st.corr.line_end, new_line - 1)
            return []  # its corruption was already emitted
        return [IsoCorruption(
            can_id=can_id, reason="superseded", line=st.last_line,
            line_start=st.ff_line, line_end=st.last_line,
            declared_length=st.declared,
            detail=(f"ISO-TP transfer declared {st.declared} bytes but a new "
                    f"start frame appeared at line {new_line} before completion "
                    f"(received {len(st.buf)} bytes)"),
        )]

    def _on_sf(self, can_id, data, length, lineno, ts, ts_raw=None) -> list[Event]:
        events = self._abort_active(can_id, lineno)
        if length == 0:
            events.append(IsoCorruption(
                can_id=can_id, reason="length_declaration", line=lineno,
                line_start=lineno, line_end=lineno, declared_length=0,
                detail="SingleFrame declares payload length 0",
            ))
            return events
        if len(data) < 1 + length:
            events.append(IsoCorruption(
                can_id=can_id, reason="truncated", line=lineno,
                line_start=lineno, line_end=lineno, declared_length=length,
                detail=(f"SingleFrame PCI declares {length} payload bytes but the "
                        f"CAN frame only carries {len(data) - 1} bytes after PCI"),
            ))
            return events
        payload = bytes(data[1:1 + length])
        events.append(IsoMessage(
            can_id=can_id, payload=payload, first_line=lineno, last_line=lineno,
            t0=ts, t_last=ts, frame_count=1, t0_raw=ts_raw, t_last_raw=ts_raw,
        ))
        return events

    def _on_ff(self, can_id, data, low_nibble, lineno, ts, ts_raw=None) -> list[Event]:
        events = self._abort_active(can_id, lineno)
        if len(data) < 2:
            events.append(IsoCorruption(
                can_id=can_id, reason="bad_frame", line=lineno,
                line_start=lineno, line_end=lineno,
                detail="FirstFrame is shorter than its 2-byte PCI header",
            ))
            return events

        declared = ((low_nibble & 0x0F) << 8) | data[1]
        payload_start = 2
        if declared == 0:
            # ISO-TP escape: 12-bit length field zero => 4-byte length follows.
            if len(data) < 6:
                events.append(IsoCorruption(
                    can_id=can_id, reason="length_declaration", line=lineno,
                    line_start=lineno, line_end=lineno, declared_length=0,
                    detail="escape FirstFrame (FF_DL=0) has no 4-byte length field",
                ))
                return events
            declared = int.from_bytes(data[2:6], "big")
            payload_start = 6

        if not (7 < declared <= 0xFFFFFFFF):
            events.append(IsoCorruption(
                can_id=can_id, reason="length_declaration", line=lineno,
                line_start=lineno, line_end=lineno, declared_length=declared,
                detail=(f"FirstFrame declares length {declared}; a FirstFrame must "
                        f"carry more than 7 bytes (SingleFrame is used for <= 7)"),
            ))
            return events
        if declared > 0xFFFFFFFF:
            events.append(IsoCorruption(
                can_id=can_id, reason="length_declaration", line=lineno,
                line_start=lineno, line_end=lineno, declared_length=declared,
                detail="declared ISO-TP length exceeds supported range",
            ))
            return events

        initial = bytes(data[payload_start:8])  # up to 6 bytes in classic FF
        st = _State(
            ff_line=lineno, t0=ts, last_line=lineno, t_last=ts,
            declared=declared, buf=bytearray(initial),
            t0_raw=ts_raw, t_last_raw=ts_raw,
        )
        self._states[can_id] = st
        return events

    def _on_cf(self, can_id, data, sn, lineno, ts, ts_raw=None) -> list[Event]:
        st = self._states.get(can_id)
        if st is None:
            # Orphan CF run: report once, then coalesce the rest until an FF/SF.
            corr = IsoCorruption(
                can_id=can_id, reason="missing_first_frame", line=lineno,
                line_start=lineno, line_end=lineno, actual_sn=sn,
                detail=(f"ConsecutiveFrame with sequence number {sn} at line {lineno} "
                        f"has no preceding FirstFrame on CAN id 0x{can_id:03X}"),
            )
            # Park a sentinel bad state so sibling orphan CFs are absorbed.
            self._states[can_id] = _State(
                ff_line=lineno, t0=ts, last_line=lineno, t_last=ts,
                declared=-1, mode="bad", corr=corr,
                t0_raw=ts_raw, t_last_raw=ts_raw,
            )
            return [corr]

        if st.mode == "bad":
            assert st.corr is not None
            st.corr.line_end = lineno
            st.last_line = lineno
            st.t_last = ts
            st.t_last_raw = ts_raw
            return []

        expected = st.next_sn
        if sn != expected:
            corr = IsoCorruption(
                can_id=can_id, reason="sequence_gap", line=lineno,
                line_start=st.ff_line, line_end=lineno,
                expected_sn=expected, actual_sn=sn, declared_length=st.declared,
                detail=(f"ConsecutiveFrame sequence jump at line {lineno}: "
                        f"expected SN {expected} but received SN {sn} "
                        f"(transfer started at line {st.ff_line}, "
                        f"declared {st.declared} bytes, {len(st.buf)} assembled)"),
            )
            st.mode = "bad"
            st.corr = corr
            st.last_line = lineno
            st.t_last = ts
            st.t_last_raw = ts_raw
            return [corr]

        chunk = data[1:8]
        st.buf.extend(chunk)
        st.next_sn = (sn + 1) & 0x0F
        st.frame_count += 1
        st.last_line = lineno
        st.t_last = ts
        st.t_last_raw = ts_raw

        if len(st.buf) >= st.declared:
            payload = bytes(st.buf[:st.declared])
            msg = IsoMessage(
                can_id=can_id, payload=payload, first_line=st.ff_line,
                last_line=lineno, t0=st.t0, t_last=ts,
                frame_count=st.frame_count,
                t0_raw=st.t0_raw, t_last_raw=ts_raw,
            )
            del self._states[can_id]
            return [msg]
        return []

    # ------------------------------------------------------------------ close
    def close(self) -> list[Event]:
        """Finalize transfers still open at end of file.

        Corruptions detected mid-stream (sequence gaps, orphan-CF runs) were
        already emitted and their record objects mutated in place; only the
        still-healthy but incomplete assemblies need a final event here.
        """
        events: list[Event] = []
        for can_id, st in list(self._states.items()):
            self._states.pop(can_id, None)
            if st.mode == "bad" or st.declared < 0:
                continue
            events.append(IsoCorruption(
                can_id=can_id, reason="length_mismatch", line=st.last_line,
                line_start=st.ff_line, line_end=st.last_line,
                declared_length=st.declared,
                detail=(f"End of log reached before ISO-TP transfer completed: "
                        f"FirstFrame at line {st.ff_line} declared {st.declared} bytes "
                        f"but only {len(st.buf)} bytes were reassembled "
                        f"(last frame line {st.last_line})"),
            ))
        return events

    def active_count(self) -> int:
        return len(self._states)
