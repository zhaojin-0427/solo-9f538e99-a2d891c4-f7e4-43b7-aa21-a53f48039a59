"""Streaming request/response pairing engine.

The engine consumes :class:`~canuds.candump.ParsedLine` objects one at a time,
feeds in-scope frames to the ISO-TP reassembler and maintains a small set of
outstanding pairing slots per OBD response ECU (0x7E8..0x7EF).

Address model (OBD 11-bit):

================  =============================================
0x7DF             functional request (fans out to all 8 ECUs)
0x7E0..0x7E7      physical request, ECU index k = id - 0x7E0
0x7E8..0x7EF      response of ECU index k = id - 0x7E8
================  =============================================

Timing policy (from the task specification):

* first response deadline: request first-frame time + 50 ms;
* a UDS negative response ``7F <SID> 78`` (requestCorrectlyReceived-
  ResponsePending) is **not** final: it renews the deadline to its own
  timestamp + 5 s, and every further 0x78 renews again;
* any other complete UDS response (positive or negative with another NRC)
  settles the slot as ``answered``;
* a slot whose wait deadline passes is settled as ``timeout`` and removed
  from the FIFO queue, so a later frame can never be attributed to a request
  that already timed out;
* an ISO-TP corruption on an ECU's open transfer settles that slot as
  ``corrupt`` with the corruption's line numbers; the reassembler's discard
  mode guarantees following frames start a fresh message.

Result groups are emitted in request-start line order through ``row_sink``;
the engine never retains result rows when a sink is supplied, which keeps
resident memory flat on 300 MB logs.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from . import uds as uds_mod
from .candump import BadLine, Frame, iter_file, iter_lines
from .isotp import IsoCorruption, IsoMessage, IsoTpReassembler
from . import __version__

__all__ = ["EngineOptions", "Engine", "parse_path", "parse_text", "run_path_stream",
           "FUNCTIONAL_ID", "PHYS_REQ_IDS", "RESP_IDS", "ecu_k", "resp_id_for_k"]

GENERATOR = f"canuds/{__version__}"

FUNCTIONAL_ID = 0x7DF
PHYS_REQ_IDS = tuple(range(0x7E0, 0x7E8))     # 0x7E0..0x7E7
RESP_IDS = tuple(range(0x7E8, 0x7F0))         # 0x7E8..0x7EF
SCOPE_IDS = frozenset({FUNCTIONAL_ID, *PHYS_REQ_IDS, *RESP_IDS})

FIRST_TIMEOUT_S = 0.05
PENDING_EXTEND_S = 5.0
DEADLINE_EPS_S = 1e-6


def ecu_k(can_id: int) -> Optional[int]:
    """ECU index 0..7 for a response id, else None."""
    if 0x7E8 <= can_id <= 0x7EF:
        return can_id - 0x7E8
    return None


def resp_id_for_k(k: int) -> int:
    return 0x7E8 + k


def phys_req_id_for_k(k: int) -> int:
    return 0x7E0 + k


@dataclass
class EngineOptions:
    first_timeout_s: float = FIRST_TIMEOUT_S
    pending_extend_s: float = PENDING_EXTEND_S
    functional_ecu_count: int = 8
    #: virtual seconds added per line when the log carries no timestamps
    virtual_dt_s: float = 0.001
    #: keep a bounded history of timed-out slots for late-response diagnostics
    recent_timeout_size: int = 32


@dataclass
class Slot:
    group: "RequestGroup"
    ecu_k: int
    can_id: int
    request_seq: int
    request_line: int
    request_t: Optional[float]
    request_time_raw: Optional[str]
    phase: str = "wait_first"          # wait_first | assembling | pending_wait | settled
    deadline: Optional[float] = None
    pending: list[dict] = field(default_factory=list)
    response: Optional[dict] = None
    corruption: Optional[dict] = None
    status: Optional[str] = None       # answered | timeout | corrupt
    timeout_info: Optional[dict] = None
    first_response_t: Optional[float] = None
    first_response_raw: Optional[str] = None
    first_response_line: Optional[int] = None


@dataclass
class RequestGroup:
    seq: int
    request_line: int
    request_t: Optional[float]
    request_time_raw: Optional[str]
    request_can_id: int
    addressing: str                    # functional | physical
    decoded_request: dict
    request_hex: str
    slots: list[Slot] = field(default_factory=list)
    emitted: bool = False


RowSink = Callable[[list[dict]], None]
EventSink = Callable[[str, dict], None]


class Engine:
    def __init__(self, options: Optional[EngineOptions] = None,
                 row_sink: Optional[RowSink] = None,
                 event_sink: Optional[EventSink] = None,
                 keep_records: bool = True):
        self.opts = options or EngineOptions()
        self.reasm = IsoTpReassembler()
        self.row_sink = row_sink
        self.event_sink = event_sink
        # When streaming JSONL we emit every anomaly through event_sink and do
        # not retain record lists, keeping RSS flat even for pathological logs.
        self.keep_records = keep_records

        self.groups: dict[int, RequestGroup] = {}
        self._next_seq = 0
        self._emit_cursor = 0
        self.queues: dict[int, deque[Slot]] = {k: deque() for k in range(self.opts.functional_ecu_count)}
        self.recent_timeouts: dict[int, deque[dict]] = {
            k: deque(maxlen=self.opts.recent_timeout_size)
            for k in range(self.opts.functional_ecu_count)
        }

        self.now: Optional[float] = None
        self._virtual_clock = 0.0

        # Accumulated diagnostic records (small by nature; streamed via event_sink
        # for JSONL mode so even pathological logs stay memory-flat).
        self.corruption_records: list[dict] = []
        self.bad_line_records: list[dict] = []
        self.unmatched_records: list[dict] = []
        self.result_rows: list[dict] = [] if row_sink is None else None
        self.rows_emitted = 0

        self.lines_total = 0
        self.lines_ignored = 0
        self.frames_total = 0
        self.frames_in_scope = 0
        self.frames_out_of_scope = 0
        self.request_messages = 0
        self.response_messages = 0
        self.count_answered = 0
        self.count_timeout = 0
        self.count_corrupt = 0
        self.count_pending_indicators = 0
        self.count_functional_requests = 0
        self.count_physical_requests = 0
        self.count_corruption_events = 0
        self.count_bad_line_events = 0
        self.count_unmatched_events = 0
        self.finished = False

    # ------------------------------------------------------------- clocking
    def _advance_clock(self, ts: Optional[float]) -> float:
        if ts is not None:
            if self.now is None or ts > self.now:
                self.now = ts
            return self.now
        # No timestamp on this line: run a deterministic virtual clock.
        self._virtual_clock += self.opts.virtual_dt_s
        if self.now is None or self.now < self._virtual_clock:
            self.now = self._virtual_clock
        return self.now

    # ------------------------------------------------------------- public API
    def run_file(self, path: str) -> "Engine":
        for parsed in iter_file(path):
            self.handle(parsed)
        self.finish()
        return self

    def run_text(self, text: str) -> "Engine":
        for parsed in iter_lines(text):
            self.handle(parsed)
        self.finish()
        return self

    def handle(self, parsed) -> None:
        self.lines_total += 1
        if isinstance(parsed, BadLine):
            if parsed.reason in ("blank_line", "comment_line"):
                self.lines_ignored += 1
                return
            rec = parsed.to_dict()
            self.count_bad_line_events += 1
            if self.keep_records:
                self.bad_line_records.append(rec)
            if self.event_sink:
                self.event_sink("bad_line", rec)
            now = self._advance_clock(None)
            self._sweep(now)
            self._emit_ready()
            return

        frame: Frame = parsed
        self.frames_total += 1
        now = self._advance_clock(frame.ts)

        # Enforce deadlines BEFORE this line's frames are interpreted: a slot
        # whose window has closed is settled timeout and removed first, so a
        # response carried by the current line can never be attached to a
        # request that already timed out.
        self._sweep(now)

        if frame.can_id not in SCOPE_IDS:
            self.frames_out_of_scope += 1
            self._emit_ready()
            return
        self.frames_in_scope += 1

        k = ecu_k(frame.can_id)
        if k is not None:
            self._observe_response_start(k, frame)

        events = self.reasm.feed(frame.can_id, frame.data, frame.lineno,
                                frame.ts, frame.ts_raw)
        for ev in events:
            if isinstance(ev, IsoMessage):
                self._on_message(ev)
            elif isinstance(ev, IsoCorruption):
                self._on_corruption(ev)

        # Deadline enforcement for this line already ran above, before the
        # frame was interpreted; settlement paths emit ready groups themselves.
        self._emit_ready()

    def finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        for ev in self.reasm.close():
            if isinstance(ev, IsoCorruption):
                self._on_corruption(ev)
        # End of capture: every slot still open is a timeout (or a corrupt
        # assembly which close() already settled).
        self._sweep(force=True)
        for seq in sorted(self.groups):
            self._emit_group(self.groups[seq])
        self.groups.clear()

    # ------------------------------------------------------- frame observation
    def _observe_response_start(self, k: int, frame: Frame) -> None:
        """Mark the slot whose response PDU is beginning (SF/FF)."""
        if not frame.data:
            return
        pci_type = frame.data[0] >> 4
        if pci_type not in (0, 1):
            return  # CF/FC: assembly state tracked by the reassembler
        q = self.queues[k]
        if not q:
            return
        head = q[0]
        if head.phase == "assembling":
            # A new start while the head transfer is assembling means the old
            # transfer is being superseded; the reassembler emits the
            # corruption event that settles the old slot.
            return
        if head.phase not in ("wait_first", "pending_wait"):
            return
        head.phase = "assembling"
        # Preserve the very first response PDU timestamp (it may be a 0x78
        # pending frame); later PDUs update only the phase/deadline.
        if head.first_response_t is None:
            head.first_response_t = frame.ts
            head.first_response_raw = frame.ts_raw
            head.first_response_line = frame.lineno

    # ------------------------------------------------------------- messages
    def _on_message(self, msg: IsoMessage) -> None:
        k = ecu_k(msg.can_id)
        if k is not None:
            self.response_messages += 1
            self._on_response_message(k, msg)
        elif msg.can_id == FUNCTIONAL_ID or msg.can_id in PHYS_REQ_IDS:
            self.request_messages += 1
            self._on_request_message(msg)
        # Any other id is impossible (frames filtered before reassembly).

    def _on_request_message(self, msg: IsoMessage) -> None:
        decoded = uds_mod.decode_request(msg.payload)
        if decoded is None:
            corr = IsoCorruption(
                can_id=msg.can_id, reason="bad_uds_message", line=msg.last_line,
                line_start=msg.first_line, line_end=msg.last_line,
                detail="reassembled ISO-TP payload is empty and cannot be a UDS request",
            )
            self._on_corruption(corr)
            return

        seq = self._next_seq
        self._next_seq += 1
        is_func = msg.can_id == FUNCTIONAL_ID
        group = RequestGroup(
            seq=seq,
            request_line=msg.first_line,
            request_t=msg.t0,
            request_time_raw=msg.t0_raw,
            request_can_id=msg.can_id,
            addressing="functional" if is_func else "physical",
            decoded_request=decoded,
            request_hex=msg.payload.hex().upper(),
        )
        self.groups[seq] = group
        if is_func:
            self.count_functional_requests += 1
            n = self.opts.functional_ecu_count
            for k in range(n):
                slot = self._new_slot(group, k, msg)
                group.slots.append(slot)
                self.queues[k].append(slot)
        else:
            k = msg.can_id - 0x7E0
            self.count_physical_requests += 1
            slot = self._new_slot(group, k, msg)
            group.slots.append(slot)
            self.queues[k].append(slot)

    def _new_slot(self, group: RequestGroup, k: int, req_msg: IsoMessage) -> Slot:
        deadline = None
        if req_msg.t0 is not None:
            deadline = req_msg.t0 + self.opts.first_timeout_s
        return Slot(
            group=group, ecu_k=k, can_id=resp_id_for_k(k),
            request_seq=group.seq, request_line=group.request_line,
            request_t=group.request_t, request_time_raw=group.request_time_raw,
            deadline=deadline,
        )

    def _on_response_message(self, k: int, msg: IsoMessage) -> None:
        q = self.queues[k]
        slot = self._match_slot(q, msg)
        decoded = uds_mod.decode_response(msg.payload)

        if slot is None:
            rec = self._unmatched_record(k, msg, decoded)
            self.count_unmatched_events += 1
            if self.keep_records:
                self.unmatched_records.append(rec)
            if self.event_sink:
                self.event_sink("unmatched_response", rec)
            return

        if decoded is not None and decoded.get("is_pending"):
            self.count_pending_indicators += 1
            prec = {
                "line": msg.first_line,
                "line_end": msg.last_line,
                "time": msg.t0_raw,
                "time_sec": msg.t0,
                "uds_hex": decoded["uds_hex"],
                "nrc": decoded["nrc"],
                "nrc_name": decoded["nrc_name"],
            }
            slot.pending.append(prec)
            slot.phase = "pending_wait"
            if msg.t0 is not None:
                slot.deadline = msg.t0 + self.opts.pending_extend_s
            return

        # Final response (positive or a definitive negative NRC).
        slot.phase = "settled"
        slot.status = "answered"
        slot.response = self._response_record(k, msg, decoded)
        self.count_answered += 1
        self._remove_slot(q, slot)
        self._check_group(slot.group)

    def _match_slot(self, q: deque[Slot], msg: IsoMessage) -> Optional[Slot]:
        """FIFO match: prefer the slot currently assembling this PDU, else the
        oldest open slot for the ECU whose request predates the response."""
        if not q:
            return None
        for slot in q:
            if slot.phase == "assembling":
                return slot
        candidates = [s for s in q if s.phase in ("wait_first", "pending_wait")]
        if candidates:
            candidates.sort(key=lambda s: (s.request_t is None, s.request_t if s.request_t is not None else 0.0, s.request_line))
            return candidates[0]
        return q[0]

    # ------------------------------------------------------------- corruption
    def _on_corruption(self, corr: IsoCorruption) -> None:
        rec = corr.to_dict()
        self.count_corruption_events += 1
        if self.keep_records:
            self.corruption_records.append(rec)
        if self.event_sink:
            self.event_sink("corrupt_message", rec)

        k = ecu_k(corr.can_id)
        if k is None:
            # Corruption on a request id (or unknown): no slot to fail. The
            # damaged message is isolated in corrupt_messages; no request group
            # exists for it because groups are only created from complete PDU.
            return

        q = self.queues[k]
        target = None
        for slot in q:
            if slot.phase in ("assembling", "wait_first", "pending_wait"):
                target = slot
                break
        if target is None:
            return
        target.phase = "settled"
        target.status = "corrupt"
        target.corruption = rec
        self.count_corrupt += 1
        self._remove_slot(q, target)
        self._check_group(target.group)

    # ---------------------------------------------------------------- sweep
    def _sweep(self, now: Optional[float] = None, force: bool = False) -> None:
        if now is None:
            now = self.now
        for k, q in self.queues.items():
            expired: list[Slot] = []
            for slot in q:
                if slot.phase not in ("wait_first", "pending_wait"):
                    continue
                if force:
                    expired.append(slot)
                elif (slot.deadline is not None and now is not None
                      and now > slot.deadline + DEADLINE_EPS_S):
                    expired.append(slot)
            for slot in expired:
                self._settle_timeout(slot, now)

    def _settle_timeout(self, slot: Slot, now: Optional[float]) -> None:
        q = self.queues[slot.ecu_k]
        self._remove_slot(q, slot)
        slot.phase = "settled"
        slot.status = "timeout"
        self.count_timeout += 1
        last_pending_t = slot.pending[-1]["time_sec"] if slot.pending else None
        if slot.pending:
            reason = "no_final_response_after_pending"
            deadline = (last_pending_t + self.opts.pending_extend_s
                        if last_pending_t is not None else slot.deadline)
        else:
            reason = "no_response"
            deadline = slot.deadline
        slot.timeout_info = {
            "reason": reason,
            "first_timeout_ms": round(self.opts.first_timeout_s * 1000, 3),
            "pending_extend_ms": round(self.opts.pending_extend_s * 1000, 3),
            "deadline_sec": deadline,
            "observed_until_sec": now,
            "pending_count": len(slot.pending),
        }
        self.recent_timeouts[slot.ecu_k].append({
            "request_seq": slot.request_seq,
            "request_line": slot.request_line,
            "request_t": slot.request_t,
            "deadline": slot.deadline,
            "expired_at": now,
        })
        self._check_group(slot.group)

    def _remove_slot(self, q: deque[Slot], slot: Slot) -> None:
        try:
            q.remove(slot)
        except ValueError:
            pass

    # ------------------------------------------------------------- emission
    def _check_group(self, group: RequestGroup) -> None:
        if group.emitted:
            return
        if all(s.phase == "settled" for s in group.slots):
            self._emit_ready()

    def _emit_ready(self) -> None:
        while self._emit_cursor in self.groups:
            g = self.groups[self._emit_cursor]
            if not all(s.phase == "settled" for s in g.slots):
                break
            self._emit_group(g)
            self._emit_cursor += 1

    def _emit_group(self, group: RequestGroup) -> None:
        if group.emitted:
            return
        group.emitted = True
        rows = [self._row_dict(group, s) for s in group.slots]
        self.rows_emitted += len(rows)
        if self.row_sink is not None:
            self.row_sink(rows)
        else:
            self.result_rows.extend(rows)
        # Release heavy objects; the cursor mechanics key off _emit_cursor.
        self.groups.pop(group.seq, None)

    # ------------------------------------------------------------- records
    def _response_record(self, k: int, msg: IsoMessage, decoded: Optional[dict]) -> dict:
        latency_ms = None
        completion_ms = None
        if msg.t0 is not None and msg.t_last is not None:
            completion_ms = round((msg.t_last - msg.t0) * 1000, 3)
        return {
            "can_id": f"0x{msg.can_id:03X}",
            "ecu": f"{msg.can_id:03X}",
            "line_start": msg.first_line,
            "line_end": msg.last_line,
            "line_span": [msg.first_line, msg.last_line],
            "time": msg.t0_raw,
            "time_sec": msg.t0,
            "last_time": msg.t_last_raw,
            "frame_count": msg.frame_count,
            "iso_tp_payload_hex": msg.payload.hex().upper(),
            "decoded": decoded,
        }

    def _unmatched_record(self, k: int, msg: IsoMessage, decoded: Optional[dict]) -> dict:
        hint = None
        for rt in reversed(self.recent_timeouts[k]):
            if msg.t0 is None or rt["expired_at"] is None or msg.t0 >= rt["expired_at"] - 1e-6:
                hint = {
                    "possible_request_seq": rt["request_seq"] + 1,  # seq is 0-based; expose 1-based
                    "possible_request_line": rt["request_line"],
                    "note": "response arrived after the matching slot timed out",
                }
                break
        rec = {
            "can_id": f"0x{msg.can_id:03X}",
            "ecu": f"{msg.can_id:03X}",
            "line_start": msg.first_line,
            "line_end": msg.last_line,
            "time": msg.t0_raw,
            "time_sec": msg.t0,
            "reason": "late_after_timeout" if hint else "no_outstanding_request",
            "payload_hex": msg.payload.hex().upper(),
            "decoded": decoded,
        }
        if hint:
            rec["pairing_hint"] = hint
        return rec

    def _row_dict(self, group: RequestGroup, slot: Slot) -> dict:
        req = group.decoded_request
        req_t = group.request_t
        # Latency to the final response's first frame (== its ISO-TP start).
        final_t = None
        if slot.response is not None:
            final_t = slot.response.get("time_sec")
        latency_ms = None
        first_latency_ms = None
        if req_t is not None:
            if final_t is not None:
                latency_ms = round((final_t - req_t) * 1000, 3)
            if slot.first_response_t is not None:
                first_latency_ms = round((slot.first_response_t - req_t) * 1000, 3)

        pending_times = [p["time_sec"] for p in slot.pending if p.get("time_sec") is not None]
        last_pending_t = pending_times[-1] if pending_times else None
        applicable_deadline = None
        within_limit = None
        if slot.status == "answered" and final_t is not None:
            if last_pending_t is not None:
                applicable_deadline = last_pending_t + self.opts.pending_extend_s
            else:
                applicable_deadline = (req_t + self.opts.first_timeout_s) if req_t is not None else None
            if applicable_deadline is not None:
                within_limit = final_t <= applicable_deadline + DEADLINE_EPS_S

        timing = {
            "request_time_sec": req_t,
            "first_response_latency_ms": first_latency_ms,
            "final_response_latency_ms": latency_ms,
            "first_deadline_ms": round(self.opts.first_timeout_s * 1000, 3),
            "pending_count": len(slot.pending),
            "last_pending_time_sec": last_pending_t,
            "extended_deadline_ms": round(self.opts.pending_extend_s * 1000, 3) if slot.pending else None,
            "applicable_deadline_sec": applicable_deadline,
            "within_limit": within_limit,
        }

        resp = slot.response
        response_out = None
        if resp is not None:
            dec = resp.get("decoded") or {}
            response_out = {
                "can_id": resp["can_id"],
                "line_start": resp["line_start"],
                "line_end": resp["line_end"],
                "time": resp["time"],
                "time_sec": resp["time_sec"],
                "frame_count": resp["frame_count"],
                "uds_hex": dec.get("uds_hex") or resp["iso_tp_payload_hex"],
                "kind": dec.get("kind"),
                "positive": dec.get("positive"),
                "response_sid": dec.get("response_sid"),
                "service": dec.get("service", req.get("service")),
                "service_name": dec.get("service_name"),
                "data_hex": dec.get("data_hex", ""),
                "nrc": dec.get("nrc"),
                "nrc_name": dec.get("nrc_name"),
                "decoded": {k: v for k, v in dec.items()
                            if k in ("pid", "pid_int", "pid_decoded", "vin", "info_type",
                                     "did", "did_text", "did_data_hex")},
            }

        return {
            "result_id": f"R{group.seq + 1:04d}-E{slot.ecu_k}",
            "request_seq": group.seq + 1,
            "request_line": group.request_line,
            "request_time": group.request_time_raw,
            "request_time_sec": req_t,
            "request_can_id": f"0x{group.request_can_id:03X}",
            "request_can_id_dec": group.request_can_id,
            "addressing": group.addressing,
            "ecu_index": slot.ecu_k,
            "ecu": f"0x{slot.can_id:03X}",
            "ecu_id": f"{slot.can_id:03X}",
            "ecu_name": f"ECU_{slot.can_id:03X}",
            "service": req.get("service"),
            "service_name": req.get("service_name"),
            "request_uds_hex": group.request_hex,
            "request_decoded": {k: v for k, v in req.items()
                                if k in ("subfunction", "pid", "pid_int", "pid_decoded",
                                         "info_type", "data_hex")},
            "status": slot.status,
            "timing": timing,
            "pending_responses": slot.pending,
            "response": response_out,
            "timeout": slot.timeout_info,
            "corruption": slot.corruption,
        }

    # ------------------------------------------------------------- envelope
    def summary(self) -> dict:
        return {
            "lines_total": self.lines_total,
            "lines_ignored_comments_blank": self.lines_ignored,
            "bad_lines": self.count_bad_line_events,
            "frames_total": self.frames_total,
            "frames_in_scope": self.frames_in_scope,
            "frames_out_of_scope": self.frames_out_of_scope,
            "iso_tp_messages_reassembled": self.request_messages + self.response_messages,
            "request_messages": self.request_messages,
            "response_messages": self.response_messages,
            "requests_total": self._next_seq,
            "functional_requests": self.count_functional_requests,
            "physical_requests": self.count_physical_requests,
            "result_rows": (len(self.result_rows) if self.result_rows is not None
                            else self.rows_emitted),
            "answered": self.count_answered,
            "timeout": self.count_timeout,
            "corrupt": self.count_corrupt,
            "pending_indicators_0x78": self.count_pending_indicators,
            "corrupt_messages": self.count_corruption_events,
            "unmatched_responses": self.count_unmatched_events,
        }

    def envelope(self, options: Optional[EngineOptions] = None) -> dict:
        opts = options or self.opts
        return {
            "schema": "canuds-parse/v1",
            "generator": GENERATOR,
            "options": {
                "first_timeout_ms": opts.first_timeout_s * 1000,
                "pending_extend_ms": opts.pending_extend_s * 1000,
                "functional_ecu_count": opts.functional_ecu_count,
                "virtual_dt_ms": opts.virtual_dt_s * 1000,
            },
            "results": self.result_rows if self.result_rows is not None else [],
            "corrupt_messages": self.corruption_records,
            "bad_lines": self.bad_line_records,
            "unmatched_responses": self.unmatched_records,
            "summary": self.summary(),
        }


# Convenience functions -------------------------------------------------------

def parse_path(path: str, options: Optional[EngineOptions] = None) -> dict:
    eng = Engine(options=options)
    eng.run_file(path)
    return eng.envelope()


def parse_text(text: str, options: Optional[EngineOptions] = None) -> dict:
    eng = Engine(options=options)
    eng.run_text(text)
    return eng.envelope()


def run_path_stream(path: str, row_sink: RowSink,
                    event_sink: Optional[EventSink] = None,
                    options: Optional[EngineOptions] = None) -> Engine:
    eng = Engine(options=options, row_sink=row_sink, event_sink=event_sink)
    eng.run_file(path)
    return eng
