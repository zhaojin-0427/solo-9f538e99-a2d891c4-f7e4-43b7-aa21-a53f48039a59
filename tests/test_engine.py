"""Unit tests for the candump -> ISO-TP -> UDS pairing pipeline."""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from canuds import parse_text
from canuds.candump import parse_line
from canuds.engine import Engine, EngineOptions, run_path_stream
from canuds.isotp import IsoTpReassembler
from canuds.report import JsonlStream


def line(ts, cid, hexdata, iface="can0"):
    return f"({ts:.6f}) {iface} {cid:03X}#{hexdata}\n"


def sf(payload_hex: str) -> str:
    p = bytes.fromhex(payload_hex)
    f = bytes([len(p)]) + p
    return (f + b"\x00" * (8 - len(f))).hex().upper()


def mf(hex_payload: str):
    p = bytes.fromhex(hex_payload)
    frames = [bytes([0x10 | (len(p) >> 8), len(p) & 0xFF]) + p[:6]]
    rest = p[6:]
    sn = 1
    while rest:
        c = rest[:7]
        rest = rest[7:]
        frames.append(bytes([0x20 | sn]) + c)
        sn = (sn + 1) & 0x0F
    return [(f + b"\x00" * (8 - len(f))).hex().upper() for f in frames]


def rows_by_id(env):
    return {r["result_id"]: r for r in env["results"]}


class LineParserTests(unittest.TestCase):
    def test_log_hash_format(self):
        f = parse_line(line(1.5, 0x7E0, "02010C0000000000"), 7)
        self.assertEqual(f.lineno, 7)
        self.assertEqual(f.can_id, 0x7E0)
        self.assertEqual(f.data.hex(), "02010c0000000000")
        self.assertAlmostEqual(f.ts, 1.5)
        self.assertEqual(f.ts_raw, "1.500000")

    def test_spaced_format_with_dlc(self):
        ln = "  can0  7E8   [8]  06 41 0C 1A F8 00 00 00\n"
        f = parse_line(ln, 2)
        self.assertEqual(f.can_id, 0x7E8)
        self.assertEqual(f.data[1:5].hex(), "410c1af8")
        self.assertIsNone(f.ts)

    def test_bad_odd_hex(self):
        b = parse_line("(1.0) can0 7E8#06410\n", 3)
        self.assertEqual(b.reason, "bad_hex_payload")
        self.assertEqual(b.lineno, 3)

    def test_garbage_line(self):
        b = parse_line("totally unrelated text\n", 9)
        self.assertEqual(b.reason, "unrecognized_line")

    def test_comment_and_blank(self):
        self.assertEqual(parse_line("# header\n", 1).reason, "comment_line")
        self.assertEqual(parse_line("\n", 2).reason, "blank_line")

    def test_datetime_prefix(self):
        f = parse_line("2024-12-11 10:00:00.123456 can0 7E0#0201050000000000\n", 1)
        self.assertEqual(f.can_id, 0x7E0)
        self.assertIsNotNone(f.ts)
        self.assertIn("2024-12-11", f.ts_raw)


class IsoTpTests(unittest.TestCase):
    def test_sf_reassembly_strips_padding(self):
        r = IsoTpReassembler()
        ev = r.feed(0x7E8, bytes.fromhex("04410C1AF8000000"), 1, 0.0)
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0].payload.hex().upper(), "410C1AF8")

    def test_multiframe_sequence(self):
        r = IsoTpReassembler()
        frames = mf("490201" + "1HGBH41JXMN109186".encode().hex())
        evs = []
        for i, h in enumerate(frames, 1):
            evs += r.feed(0x7E9, bytes.fromhex(h), i, float(i))
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].payload, bytes.fromhex("490201") + b"1HGBH41JXMN109186")
        self.assertEqual(evs[0].first_line, 1)
        self.assertEqual(evs[0].last_line, 3)
        self.assertEqual(r.close(), [])

    def test_sequence_gap_marks_message_and_absorbs_tail(self):
        r = IsoTpReassembler()
        frames = mf("62F190" + "1HGBH41JXMN109186".encode().hex())
        r.feed(0x7ED, bytes.fromhex(frames[0]), 1, 0.0)
        r.feed(0x7ED, bytes.fromhex(frames[1]), 2, 0.1)
        bad = bytes([0x23]) + bytes.fromhex(frames[2])[1:]
        ev = r.feed(0x7ED, bad, 3, 0.2)
        self.assertEqual(ev[0].reason, "sequence_gap")
        self.assertEqual((ev[0].expected_sn, ev[0].actual_sn), (2, 3))
        # trailing CFs of the broken transfer are absorbed, no new events
        ev2 = r.feed(0x7ED, bytes.fromhex(frames[2]), 4, 0.3)
        self.assertEqual(ev2, [])
        # a fresh SF resets the channel and reassembles fine
        ev3 = r.feed(0x7ED, bytes.fromhex(sf("41056E")), 5, 0.4)
        self.assertEqual(ev3[0].payload.hex().upper(), "41056E")

    def test_missing_first_frame_coalesced(self):
        r = IsoTpReassembler()
        ev = r.feed(0x7E8, bytes.fromhex("2101020304050607"), 2, 0.0)
        self.assertEqual(ev[0].reason, "missing_first_frame")
        self.assertEqual(ev[0].line, 2)
        self.assertEqual(r.feed(0x7E8, bytes.fromhex("2208090A0B0C0D0E"), 3, 0.1), [])

    def test_incomplete_ff_at_close_is_length_mismatch(self):
        r = IsoTpReassembler()
        frames = mf("62F190" + "1HGBH41JXMN109186".encode().hex())
        r.feed(0x7ED, bytes.fromhex(frames[0]), 1, 0.0)
        r.feed(0x7ED, bytes.fromhex(frames[1]), 2, 0.1)
        close = r.close()
        self.assertEqual(len(close), 1)
        self.assertEqual(close[0].reason, "length_mismatch")
        self.assertEqual(close[0].declared_length, 20)

    def test_flow_control_ignored(self):
        r = IsoTpReassembler()
        self.assertEqual(r.feed(0x7EE, bytes.fromhex("3000000000000000"), 1, 0.0), [])


class PairingTests(unittest.TestCase):
    def test_fast_physical_positive(self):
        log = line(0.0, 0x7E0, sf("010C")) + line(0.02, 0x7E8, sf("410C1AF8"))
        env = parse_text(log)
        self.assertEqual(env["summary"]["answered"], 1)
        r = env["results"][0]
        self.assertEqual(r["status"], "answered")
        self.assertEqual(r["response"]["decoded"]["pid_decoded"]["value"], 1726.0)
        self.assertTrue(r["timing"]["within_limit"])

    def test_negative_nrc_is_final(self):
        log = line(0.0, 0x7E0, sf("03")) + line(0.025, 0x7E8, sf("7F0311"))
        env = parse_text(log)
        r = env["results"][0]
        self.assertEqual(r["status"], "answered")
        self.assertEqual(r["response"]["kind"], "negative")
        self.assertEqual(r["response"]["nrc"], "11")

    def test_silent_physical_timeout(self):
        log = line(0.0, 0x7E1, sf("0105")) + line(1.0, 0x123, "1122334455667788")
        env = parse_text(log)
        r = env["results"][0]
        self.assertEqual(r["status"], "timeout")
        self.assertEqual(r["timeout"]["reason"], "no_response")

    def test_78_extends_deadline_and_is_not_final(self):
        log = (
            line(0.0, 0x7E0, sf("0100"))
            + line(0.02, 0x7E8, sf("7F0178"))
            + line(4.9, 0x7E8, sf("410018000000"))
        )
        env = parse_text(log)
        r = env["results"][0]
        self.assertEqual(r["status"], "answered")
        self.assertEqual(r["timing"]["pending_count"], 1)
        self.assertEqual(r["pending_responses"][0]["nrc"], "78")
        self.assertTrue(r["timing"]["within_limit"])
        self.assertEqual(env["summary"]["pending_indicators_0x78"], 1)

    def test_final_after_extended_deadline_times_out_and_response_unmatched(self):
        log = (
            line(0.0, 0x7E0, sf("0100"))
            + line(0.02, 0x7E8, sf("7F0178"))
            + line(5.2, 0x7E8, sf("410018000000"))
        )
        env = parse_text(log)
        r = env["results"][0]
        self.assertEqual(r["status"], "timeout")
        self.assertEqual(r["timeout"]["reason"], "no_final_response_after_pending")
        self.assertEqual(len(env["unmatched_responses"]), 1)
        self.assertEqual(env["unmatched_responses"][0]["reason"], "late_after_timeout")

    def test_first_response_after_50ms_without_pending_times_out(self):
        log = line(0.0, 0x7E0, sf("0100")) + line(0.06, 0x7E8, sf("410018000000"))
        env = parse_text(log)
        self.assertEqual(env["results"][0]["status"], "timeout")
        self.assertEqual(len(env["unmatched_responses"]), 1)

    def test_functional_fans_out_to_eight_ecus(self):
        log = (
            line(0.0, 0x7DF, sf("0100"))
            + line(0.01, 0x7E8, sf("4100BE3FA813"))
            + line(0.02, 0x7EA, sf("410018000000"))
        )
        env = parse_text(log)
        self.assertEqual(len(env["results"]), 8)
        by_ecu = {r["ecu"]: r for r in env["results"]}
        self.assertEqual(by_ecu["0x7E8"]["status"], "answered")
        self.assertEqual(by_ecu["0x7EA"]["status"], "answered")
        self.assertEqual(by_ecu["0x7E9"]["status"], "timeout")
        self.assertEqual(by_ecu["0x7EF"]["status"], "timeout")
        self.assertEqual(env["summary"]["functional_requests"], 1)

    def test_interleaved_multiframe_across_ecus_pairs_by_id(self):
        e5 = mf("62F190" + b"1HGBH41JXMN109186".hex())
        e6 = mf("62F187" + b"PARTNO-0001-A".hex())
        log = (
            line(0.0, 0x7E5, sf("22F190"))
            + line(0.02, 0x7ED, e5[0])
            + line(0.03, 0x7E6, sf("22F187"))
            + line(0.04, 0x7EE, e6[0])
            + line(0.045, 0x7ED, e5[1])
            + line(0.05, 0x7EE, e6[1])
            + line(0.055, 0x7ED, e5[2])
            + line(0.06, 0x7EE, e6[2])
        )
        env = parse_text(log)
        by_id = {r["request_can_id"]: r for r in env["results"]}
        self.assertEqual(by_id["0x7E5"]["response"]["decoded"]["vin"], "1HGBH41JXMN109186")
        self.assertEqual(by_id["0x7E6"]["response"]["decoded"]["did_text"], "PARTNO-0001-A")

    def test_corrupt_response_does_not_poison_next_request(self):
        bad = mf("490201" + b"1HGBH41JXMN109186".hex())
        bad_cf = (bytes([0x23]) + bytes.fromhex(bad[2])[1:]).hex().upper()
        log = (
            line(0.0, 0x7E1, sf("0902"))
            + line(0.02, 0x7E9, bad[0])
            + line(0.03, 0x7E9, bad[1])
            + line(0.04, 0x7E9, bad_cf)
            + line(1.0, 0x7E0, sf("010D"))
            + line(1.02, 0x7E8, sf("410D3C"))
        )
        env = parse_text(log)
        statuses = [r["status"] for r in env["results"]]
        self.assertEqual(statuses, ["corrupt", "answered"])
        self.assertEqual(env["corrupt_messages"][0]["line"], 4)
        good = env["results"][1]
        self.assertEqual(good["response"]["uds_hex"], "410D3C")

    def test_streaming_jsonl_emits_records(self):
        import io
        buf = io.StringIO()
        stream = JsonlStream(buf.write)
        eng = Engine(row_sink=stream.rows, event_sink=stream.event)
        eng.run_text(line(0.0, 0x7E0, sf("010C")) + line(0.02, 0x7E8, sf("410C1AF8")))
        stream.finish(eng)
        records = [json.loads(x) for x in buf.getvalue().splitlines()]
        kinds = [r["type"] for r in records]
        self.assertIn("result", kinds)
        self.assertEqual(records[-1]["type"], "summary")
        result = next(r["row"] for r in records if r["type"] == "result")
        self.assertEqual(result["status"], "answered")


if __name__ == "__main__":
    unittest.main(verbosity=2)
