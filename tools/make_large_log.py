#!/usr/bin/env python3
"""Generate a large (~300 MB by default) deterministic candump log for the
resident-memory check.  Traffic is a realistic mix of physical exchanges across
all eight OBD ECU slots, single frames and interleaved multi-frame transfers.

The generator writes in bounded chunks and never holds the log in memory.

Usage:
    python3 tools/make_large_log.py [--bytes 300000000] [--out PATH]
Default output: $SOLO_CHECK_OUTPUT_DIR/large_candump_300mb.log or a temp file.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time

T0 = 1733875200.0

VIN_HEX = "314847424834314A584D4E313039313836"        # "1HGBH41JXMN109186"
PART_HEX = "504152544E4F2D303030312D41"               # "PARTNO-0001-A"

# (request payload hex, response payload hex) pairs; long responses are encoded
# as ISO-TP multi-frame by the writer below.
SCENARIOS = [
    ("010C", "410C1AF8"),                 # RPM
    ("0105", "41056E"),                    # coolant 70 C
    ("010D", "410D3C"),                    # speed 60 km/h
    ("0104", "41044D"),                    # load ~30%
    ("012F", "412F73"),                    # fuel ~45%
    ("3E00", "7E00"),                      # tester present
    ("03", "7F0311"),                      # unsupported mode -> NRC
    ("22F190", "62F190" + VIN_HEX),        # VIN multi-frame (20 B)
    ("22F187", "62F187" + PART_HEX),       # part number multi-frame (16 B)
    ("0902", "490201" + VIN_HEX),         # mode 09 VIN (20 B)
]


def sf_frames(payload: bytes) -> list[bytes]:
    f = bytes([len(payload)]) + payload
    return [f + b"\x00" * (8 - len(f))]


def mf_frames(payload: bytes) -> list[bytes]:
    n = len(payload)
    if n <= 7:
        return sf_frames(payload)
    frames = [bytes([0x10 | (n >> 8), n & 0xFF]) + payload[:6]]
    rest = payload[6:]
    sn = 1
    while rest:
        chunk = rest[:7]
        rest = rest[7:]
        frames.append(bytes([0x20 | sn]) + chunk)
        sn = (sn + 1) & 0x0F
    return [f + b"\x00" * (8 - len(f)) for f in frames]


def fmt_line(ts: float, cid: int, data: bytes) -> str:
    return f"({ts:.6f}) can0 {cid:03X}#{data.hex().upper()}\n"


def default_out() -> str:
    out_dir = os.environ.get("SOLO_CHECK_OUTPUT_DIR")
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        return os.path.join(out_dir, "large_candump_300mb.log")
    d = tempfile.mkdtemp(prefix="solo-check.")
    return os.path.join(d, "large_candump.log")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bytes", type=int, default=300_000_000, dest="target_bytes")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()

    out = args.out or default_out()
    target = args.target_bytes
    t_start = time.time()
    lines = 0
    cycles = 0
    ts = T0
    buf: list[str] = []
    FLUSH_EVERY = 4096

    with open(out, "w", encoding="utf-8", newline="") as fh:
        i = 0
        while os.path.getsize(out) < target:
            k = i % 8
            req_hex, rsp_hex = SCENARIOS[i % len(SCENARIOS)]
            req_id = 0x7E0 + k
            rsp_id = 0x7E8 + k
            ts += 0.001 + (i % 5) * 0.0003

            req_payload = bytes.fromhex(req_hex)
            req_frames = mf_frames(req_payload) if len(req_payload) > 7 else sf_frames(req_payload)
            for fr in req_frames:
                buf.append(fmt_line(ts, req_id, fr))
                ts += 0.0008
                lines += 1
            rsp_frames = mf_frames(bytes.fromhex(rsp_hex))
            for fr in rsp_frames:
                buf.append(fmt_line(ts, rsp_id, fr))
                ts += 0.0008
                lines += 1
            cycles += 1
            i += 1
            if len(buf) >= FLUSH_EVERY:
                fh.write("".join(buf))
                buf.clear()
                if cycles % 20000 == 0:
                    fh.flush()
                    size = os.path.getsize(out)
                    print(f"  {size/1e6:8.1f} MB / {target/1e6:.0f} MB  "
                          f"lines={lines} cycles={cycles} elapsed={time.time()-t_start:.1f}s",
                          file=sys.stderr, flush=True)
        if buf:
            fh.write("".join(buf))

    size = os.path.getsize(out)
    print(json_dumps({"out": out, "bytes": size, "lines": lines, "cycles": cycles,
                      "elapsed_s": round(time.time() - t_start, 2)}))
    return 0


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    raise SystemExit(main())
