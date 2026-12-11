#!/usr/bin/env python3
"""Generate the shipped candump fixtures (valid logs + focused bad samples).

The generator uses its own small ISO-TP encoder (independent of the parser) so
the line layout is exactly the scenario described in samples/README.md.  It
also writes ``samples/manifest.json`` with the 1-based line numbers of every
notable frame, which the verifier uses for independent line-number checks.

Run from the repository root:  python3 tools/build_fixtures.py
"""

from __future__ import annotations

import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, "samples")
T0 = 1733875200.0  # fixed base epoch so outputs are deterministic

VIN = b"1HGBH41JXMN109186"          # 17 ASCII chars
PART = b"PARTNO-0001-A"             # 13 ASCII chars


def sf(payload: bytes) -> bytes:
    """Encode a classic-CAN SingleFrame, padded to 8 bytes."""
    assert 1 <= len(payload) <= 7, payload
    frame = bytes([len(payload)]) + payload
    return frame + b"\x00" * (8 - len(frame))


def ff_cf(payload: bytes) -> list[bytes]:
    """Encode a payload as FF + CFs (8-byte classic CAN frames)."""
    n = len(payload)
    assert n > 7 and n <= 4095
    frames = [bytes([0x10 | (n >> 8), n & 0xFF]) + payload[:6]]
    rest = payload[6:]
    sn = 1
    while rest:
        chunk = rest[:7]
        rest = rest[7:]
        frames.append(bytes([0x20 | sn]) + chunk)
        sn = (sn + 1) & 0x0F
    return [f + b"\x00" * (8 - len(f)) for f in frames]


class LogBuilder:
    def __init__(self, path: str, dialect: str = "hash"):
        self.path = path
        self.dialect = dialect
        self.lines: list[str] = []
        self.manifest: dict[str, int] = {}

    def _stamp(self, off: float) -> str:
        return f"{T0 + off:.6f}"

    def frame(self, off: float, cid: int, data: bytes, tag: str = "") -> int:
        lineno = len(self.lines) + 1
        ts = self._stamp(off)
        if self.dialect == "hash":
            line = f"({ts}) can0 {cid:03X}#{data.hex().upper()}\n"
        elif self.dialect == "spaced":
            bs = " ".join(f"{b:02X}" for b in data)
            line = f"  can0  {cid:03X}   [8]  {bs}\n"
        elif self.dialect == "datetime":
            # T0 = 2024-12-11 00:00:00 UTC; render the wall clock with offset.
            import datetime as _dt
            t = _dt.datetime.fromtimestamp(T0 + off, tz=_dt.timezone.utc)
            wall = t.strftime("%Y-%m-%d %H:%M:%S.") + f"{t.microsecond:06d}"
            line = f"{wall} can0 {cid:03X}#{data.hex().upper()}\n"
        else:
            raise ValueError(self.dialect)
        self.lines.append(line)
        if tag:
            self.manifest[tag] = lineno
        return lineno

    def raw(self, text: str, tag: str = "", no_newline: bool = False) -> int:
        lineno = len(self.lines) + 1
        self.lines.append(text if no_newline else text + "\n")
        if tag:
            self.manifest[tag] = lineno
        return lineno

    def write(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "w", encoding="utf-8", newline="") as fh:
            fh.writelines(self.lines)


def build_valid_session() -> dict:
    b = LogBuilder(os.path.join(SAMPLES, "valid", "obd_session.log"))
    m = b.manifest

    # 1) physical ECU0: mode 01 PID 0C engine speed, fast SF answer (20 ms)
    b.frame(0.000, 0x7E0, sf(bytes.fromhex("010C")), "req_rpm_ecu0")
    b.frame(0.020, 0x7E8, sf(bytes.fromhex("410C1AF8")), "resp_rpm_ecu0")

    # 2) physical ECU1: mode 09 PID 02 VIN, 20-byte response FF+2CF
    b.frame(1.000, 0x7E1, sf(bytes.fromhex("0902")), "req_vin_ecu1")
    vin_resp = bytes.fromhex("490201") + VIN
    frames = ff_cf(vin_resp)
    b.frame(1.030, 0x7E9, frames[0], "vin_ecu1_ff")
    b.frame(1.032, 0x7E9, frames[1], "vin_ecu1_cf1")
    b.frame(1.034, 0x7E9, frames[2], "vin_ecu1_cf2")

    # 3) functional 0x7DF mode 01 PID 00: ECU0/ECU2 answer, ECU3 0x78 then
    #    final at +1.2 s; ECUs 1,4,5,6,7 stay silent.
    b.frame(2.000, 0x7DF, sf(bytes.fromhex("0100")), "func1_req")
    b.frame(2.015, 0x7E8, sf(bytes.fromhex("4100BE3FA813")), "func1_ecu0_bitmap")
    b.frame(2.020, 0x7EB, sf(bytes.fromhex("7F0178")), "func1_ecu3_pending")
    b.frame(2.025, 0x7EA, sf(bytes.fromhex("410018000000")), "func1_ecu2_bitmap")
    b.frame(3.200, 0x7EB, sf(bytes.fromhex("410018000000")), "func1_ecu3_final")

    # 4) interleaved multi-frame reads: ECU5 (7E5->7ED, VIN DID F190) and
    #    ECU6 (7E6->7EE, part number DID F187); their FF/CF frames interleave.
    b.frame(4.000, 0x7E5, sf(bytes.fromhex("22F190")), "req_did_f190_ecu5")
    e5 = ff_cf(bytes.fromhex("62F190") + VIN)
    b.frame(4.020, 0x7ED, e5[0], "ecu5_ff")
    b.frame(4.030, 0x7E6, sf(bytes.fromhex("22F187")), "req_did_f187_ecu6")
    e6 = ff_cf(bytes.fromhex("62F187") + PART)
    b.frame(4.040, 0x7EE, e6[0], "ecu6_ff")
    b.frame(4.045, 0x7ED, e5[1], "ecu5_cf1")
    b.frame(4.050, 0x7EE, e6[1], "ecu6_cf1")
    b.frame(4.055, 0x7ED, e5[2], "ecu5_cf2")
    b.frame(4.060, 0x7EE, e6[2], "ecu6_cf2")

    # 5) ECU7 TesterPresent 3E -> 7E 00
    b.frame(5.000, 0x7E7, sf(bytes.fromhex("3E00")), "req_tp_ecu7")
    b.frame(5.010, 0x7EF, sf(bytes.fromhex("7E00")), "resp_tp_ecu7")

    # 6) ECU0 mode 03 -> definitive negative 7F 03 11
    b.frame(6.000, 0x7E0, sf(bytes.fromhex("03")), "req_dtc_ecu0")
    b.frame(6.025, 0x7E8, sf(bytes.fromhex("7F0311")), "resp_nrc11_ecu0")

    # 7) ECU1 PID 05 with NO answer -> timeout (swept at line of next req)
    b.frame(7.000, 0x7E1, sf(bytes.fromhex("0105")), "req_silent_ecu1")

    # 8) functional PID 01: only ECU2 sends 0x78 at +20 ms and never final;
    #    the 5 s extension expires around t=13.02 (driven by later frames).
    b.frame(8.000, 0x7DF, sf(bytes.fromhex("0101")), "func2_req")
    b.frame(8.020, 0x7EA, sf(bytes.fromhex("7F0178")), "func2_ecu2_pending")

    # 9) multi-frame WRITE request on ECU6 with a flow-control frame on 7EE.
    wreq = ff_cf(bytes.fromhex("2EF190") + VIN)
    b.frame(10.000, 0x7E6, wreq[0], "write_ecu6_ff")
    b.frame(10.010, 0x7EE, bytes.fromhex("3000000000000000"), "fc_ecu6")
    b.frame(10.020, 0x7E6, wreq[1], "write_ecu6_cf1")
    b.frame(10.030, 0x7E6, wreq[2], "write_ecu6_cf2")
    b.frame(10.050, 0x7EE, sf(bytes.fromhex("6EF190")), "write_ecu6_ack")

    # 10) out-of-scope traffic (classic id and 29-bit extended id)
    b.frame(12.000, 0x123, bytes.fromhex("1122334455667788"), "out_of_scope_123")
    b.frame(12.500, 0x18DAF110, sf(bytes.fromhex("3E00")), "out_of_scope_ext")

    # 11) final ECU0 PID 05 exchange at t=13.10/13.12 (20 ms, in window).
    #     Its request line at t=13.10 also drives the top-of-line sweep that
    #     expires the func2 0x78 slot (extended deadline 13.02).
    b.frame(13.100, 0x7E0, sf(bytes.fromhex("0105")), "req_coolant_ecu0_tail")
    b.frame(13.120, 0x7E8, sf(bytes.fromhex("41056E")), "resp_coolant_ecu0_tail")

    b.write()
    return b.manifest


def build_spaced_plain() -> dict:
    """Default candump spaced format, no timestamps -> virtual clock."""
    b = LogBuilder(os.path.join(SAMPLES, "valid", "plain_candump_spaced.log"), dialect="spaced")
    b.frame(0.0, 0x7E0, sf(bytes.fromhex("010C")), "req_rpm")
    b.frame(0.0, 0x7E8, sf(bytes.fromhex("410C1AF8")), "resp_rpm")
    b.frame(0.0, 0x7DF, sf(bytes.fromhex("0100")), "func_req")
    b.frame(0.0, 0x7E8, sf(bytes.fromhex("4100BE3FA813")), "func_ecu0")
    b.write()
    return b.manifest


def build_datetime() -> dict:
    """Wall-clock timestamp prefix variant."""
    b = LogBuilder(os.path.join(SAMPLES, "valid", "datetime_prefix.log"), dialect="datetime")
    b.frame(0.0, 0x7E0, sf(bytes.fromhex("010D")), "req_speed")
    b.frame(0.050, 0x7E8, sf(bytes.fromhex("410D3C")), "resp_speed60")
    b.write()
    return b.manifest


def build_seq_gap() -> dict:
    b = LogBuilder(os.path.join(SAMPLES, "bad", "seq_gap.log"))
    b.frame(0.000, 0x7E0, sf(bytes.fromhex("0100")), "good1_req")
    b.frame(0.020, 0x7E8, sf(bytes.fromhex("4100BE3FA813")), "good1_resp")
    b.frame(1.000, 0x7E1, sf(bytes.fromhex("0902")), "bad_req_ecu1")
    frames = ff_cf(bytes.fromhex("490201") + VIN)
    b.frame(1.030, 0x7E9, frames[0], "gap_ff_line4")
    b.frame(1.032, 0x7E9, frames[1], "gap_cf1_line5")          # SN 1 correct
    # Deliberately wrong SN: PCI low nibble 3 instead of expected 2.
    bad_cf = bytes([0x23]) + frames[2][1:]
    b.frame(1.034, 0x7E9, bad_cf, "gap_jump_line6")            # sequence_gap here
    b.frame(1.036, 0x7E9, frames[2], "gap_trailing_cf_line7")   # absorbed
    b.frame(2.000, 0x7E2, sf(bytes.fromhex("0105")), "good2_req")
    b.frame(2.020, 0x7EA, sf(bytes.fromhex("41056E")), "good2_resp")
    b.frame(3.000, 0x7E0, sf(bytes.fromhex("010D")), "good3_req")
    b.frame(3.015, 0x7E8, sf(bytes.fromhex("410D3C")), "good3_resp")
    b.write()
    return b.manifest


def build_missing_ff() -> dict:
    b = LogBuilder(os.path.join(SAMPLES, "bad", "missing_ff.log"))
    b.frame(0.000, 0x7E0, sf(bytes.fromhex("010C")), "good1_req")
    b.frame(0.020, 0x7E8, sf(bytes.fromhex("410C1AF8")), "good1_resp")
    b.frame(1.000, 0x7E8, bytes.fromhex("2101020304050607"), "orphan_cf_line3")
    b.frame(1.010, 0x7E8, bytes.fromhex("2208090A0B0C0D0E"), "orphan_cf_line4")
    b.frame(2.000, 0x7E0, sf(bytes.fromhex("010C")), "good2_req")
    b.frame(2.020, 0x7E8, sf(bytes.fromhex("410C1AF8")), "good2_resp")
    b.frame(3.000, 0x7E1, sf(bytes.fromhex("0105")), "good3_req")
    b.frame(3.020, 0x7E9, sf(bytes.fromhex("410550")), "good3_resp")
    b.write()
    return b.manifest


def build_length_mismatch() -> dict:
    b = LogBuilder(os.path.join(SAMPLES, "bad", "length_mismatch.log"))
    b.frame(0.000, 0x7E0, sf(bytes.fromhex("010C")), "good1_req")
    b.frame(0.020, 0x7E8, sf(bytes.fromhex("410C1AF8")), "good1_resp")
    b.frame(1.000, 0x7E5, sf(bytes.fromhex("22F190")), "badlen_req")
    frames = ff_cf(bytes.fromhex("62F190") + VIN)  # declares 20
    b.frame(1.030, 0x7ED, frames[0], "badlen_ff_line4")
    b.frame(1.032, 0x7ED, frames[1], "badlen_cf1_line5")
    # No CF2 and no EOF-completing frame: close() reports length_mismatch.
    b.frame(2.000, 0x7E2, sf(bytes.fromhex("010D")), "good2_req")
    b.frame(2.020, 0x7EA, sf(bytes.fromhex("410D46")), "good2_resp")
    b.write()
    return b.manifest


def build_bad_lines() -> dict:
    b = LogBuilder(os.path.join(SAMPLES, "bad", "bad_lines.log"))
    b.frame(0.000, 0x7E0, sf(bytes.fromhex("010C")), "good_req_line1")
    b.frame(0.020, 0x7E8, sf(bytes.fromhex("410C1AF8")), "good_resp_line2")
    b.raw("this line is pure garbage and not a candump frame", "garbage_line3")
    b.raw("(1733875001.000000) can0 7E8#06410", "odd_hex_line4")          # odd nibbles
    b.raw("(1733875002.000000) can0 7E0#02010", "odd_hex_line5")          # odd nibbles
    b.raw("  can0  7E9   [8]  02 09 02", "dlc_mismatch_line6")             # DLC 8 vs 3 bytes
    b.frame(3.000, 0x7E1, sf(bytes.fromhex("0105")), "good2_req_line7")
    b.frame(3.020, 0x7E9, sf(bytes.fromhex("410550")), "good2_resp_line8")
    b.write()
    return b.manifest


def build_truncated_tail() -> dict:
    b = LogBuilder(os.path.join(SAMPLES, "bad", "truncated_tail.log"))
    b.frame(0.000, 0x7E0, sf(bytes.fromhex("010C")), "good_req_line1")
    b.frame(0.020, 0x7E8, sf(bytes.fromhex("410C1AF8")), "good_resp_line2")
    b.frame(1.000, 0x7E1, sf(bytes.fromhex("0902")), "trunc_req_line3")
    frames = ff_cf(bytes.fromhex("490201") + VIN)
    b.frame(1.030, 0x7E9, frames[0], "trunc_ff_line4")
    b.frame(1.032, 0x7E9, frames[1], "trunc_cf1_line5")
    # Physically cut tail line: odd hex length, no trailing newline.
    b.raw("(1733875100.100000) can0 7E9#224E3130393", "cut_tail_line6",
          no_newline=True)
    b.write()
    return b.manifest


def main() -> None:
    manifest = {}
    manifest["valid/obd_session.log"] = build_valid_session()
    manifest["valid/plain_candump_spaced.log"] = build_spaced_plain()
    manifest["valid/datetime_prefix.log"] = build_datetime()
    manifest["bad/seq_gap.log"] = build_seq_gap()
    manifest["bad/missing_ff.log"] = build_missing_ff()
    manifest["bad/length_mismatch.log"] = build_length_mismatch()
    manifest["bad/bad_lines.log"] = build_bad_lines()
    manifest["bad/truncated_tail.log"] = build_truncated_tail()
    with open(os.path.join(SAMPLES, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)
    print("fixtures written under", SAMPLES)
    for rel, m in manifest.items():
        print(f"  {rel}: {len(m)} tagged lines")


if __name__ == "__main__":
    main()
