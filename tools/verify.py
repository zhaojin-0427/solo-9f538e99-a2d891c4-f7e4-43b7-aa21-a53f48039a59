#!/usr/bin/env python3
"""End-to-end verification for the canuds delivery.

Checks, in order:
  1. bundled unittest suite;
  2. every shipped sample reproduces its checked-in *.expected.json golden;
  3. the hand-derived samples/expectations.json semantic oracle;
  4. the HTTP service boots under `python -m canuds serve` and parses uploads
     via multipart and raw bodies;
  5. a ~300 MB generated log parses with peak RSS <= 64 MiB and exact row count.

Environment:
  SKIP_LARGE=1          skip the 300 MB memory test
  LARGE_BYTES=N         override the stress-log size (e.g. 20000000 for a quick run)
  SOLO_CHECK_OUTPUT_DIR used for large artifacts and temp outputs
"""

from __future__ import annotations

import json
import math
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name}: {detail}")
        print(f"  FAIL  {name}  {detail}")


def section(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


def output_dir() -> str:
    d = os.environ.get("SOLO_CHECK_OUTPUT_DIR")
    if d:
        os.makedirs(d, exist_ok=True)
        return d
    d = tempfile.mkdtemp(prefix="solo-check.")
    return d


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, cwd=ROOT, env=env, **kw)


# --------------------------------------------------------------------- checks
def check_unittests() -> None:
    section("1/5 unit tests")
    p = run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"])
    check("unittest suite (22 tests)", p.returncode == 0,
          (p.stdout + p.stderr)[-2000:])


def check_goldens(work: str) -> None:
    section("2/5 golden reference regression")
    goldens = []
    for dirpath, _dirs, files in os.walk(os.path.join(ROOT, "samples")):
        for f in files:
            if f.endswith(".expected.json"):
                goldens.append(os.path.join(dirpath, f))
    goldens.sort()
    check("golden files present (8)", len(goldens) == 8, f"found {len(goldens)}")
    for exp_path in goldens:
        log_path = exp_path[: -len(".expected.json")] + ".log"
        rel = os.path.relpath(log_path, ROOT)
        actual_path = os.path.join(work, os.path.basename(exp_path) + ".actual")
        p = run([sys.executable, "-m", "canuds", "parse", log_path, "-o", actual_path])
        if p.returncode != 0:
            check(f"golden run {rel}", False, p.stderr[-500:])
            continue
        try:
            with open(exp_path, encoding="utf-8") as fh:
                expected = json.load(fh)
            with open(actual_path, encoding="utf-8") as fh:
                actual = json.load(fh)
            check(f"golden deep-equal {rel}", actual == expected,
                  "output differs from checked-in reference")
        except Exception as exc:  # noqa: BLE001
            check(f"golden compare {rel}", False, repr(exc))


def getpath(obj, path: str):
    cur = obj
    for part in path.split("."):
        if cur is None:
            return None
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            cur = getattr(cur, part, None)
    return cur


def values_equal(a, b) -> bool:
    if isinstance(b, float) and isinstance(a, (int, float)):
        return math.isclose(float(a), b, rel_tol=0, abs_tol=1e-6)
    return a == b


def check_expectations() -> None:
    section("3/5 hand-derived semantic oracle (samples/expectations.json)")
    from canuds import parse_path

    with open(os.path.join(ROOT, "samples", "expectations.json"), encoding="utf-8") as fh:
        spec = json.load(fh)
    for rel, exp in spec.items():
        if rel.startswith("_"):
            continue
        log_path = os.path.join(ROOT, rel)
        env = parse_path(log_path)
        prefix = os.path.basename(rel)

        for key, val in exp.get("summary", {}).items():
            check(f"{prefix} summary.{key}={val}", env["summary"].get(key) == val,
                  f"actual={env['summary'].get(key)!r}")

        for status, n in exp.get("rows_count_by_status", {}).items():
            got = sum(1 for r in env["results"] if r["status"] == status)
            check(f"{prefix} rows status {status} == {n}", got == n, f"actual={got}")

        by_id = {r["result_id"]: r for r in env["results"]}
        for row_check in exp.get("rows", []):
            rid = row_check["result_id"]
            row = by_id.get(rid)
            if row is None:
                check(f"{prefix} row {rid} exists", False, "missing result_id")
                continue
            for key, want in row_check.items():
                if key == "result_id":
                    continue
                got = getpath(row, key)
                check(f"{prefix} {rid}.{key}", values_equal(got, want),
                      f"want={want!r} got={got!r}")

        for i, ec in enumerate(exp.get("corruptions", [])):
            match = next((c for c in env["corrupt_messages"]
                          if all(values_equal(c.get(k), v) for k, v in ec.items())), None)
            check(f"{prefix} corruption[{i}] {ec.get('reason')}@L{ec.get('line')}",
                  match is not None,
                  f"no corruption matching {ec}; actual={env['corrupt_messages']}")

        for i, bl in enumerate(exp.get("bad_lines", [])):
            match = next((b for b in env["bad_lines"]
                          if all(b.get(k) == v for k, v in bl.items())), None)
            check(f"{prefix} bad_line[{i}] L{bl.get('line')} {bl.get('reason')}",
                  match is not None, f"actual={env['bad_lines']}")

        if "unmatched" in exp:
            check(f"{prefix} unmatched count", len(env["unmatched_responses"]) == len(exp["unmatched"]),
                  f"actual={len(env['unmatched_responses'])}")


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def http_json(url: str, data: bytes | None = None, headers: dict | None = None,
              timeout: float = 60.0):
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read()
        return resp.status, dict(resp.headers), json.loads(body.decode("utf-8"))


def multipart_body(path: str, field: str = "file") -> tuple[bytes, str]:
    boundary = "----canudsverify" + uuid.uuid4().hex
    with open(path, "rb") as fh:
        data = fh.read()
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="{field}"; filename="{os.path.basename(path)}"\r\n'.encode(),
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n",
        data,
        b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ])
    return body, boundary


def check_api(work: str) -> None:
    section("4/5 HTTP API (Docker Compose entrypoint is the same `canuds serve`)")
    port = free_port()
    log_path = open(os.path.join(work, "api_server.log"), "w", encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "canuds", "serve", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, stdout=log_path, stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONPATH": ROOT},
    )
    base = f"http://127.0.0.1:{port}"
    try:
        ready = False
        last_err = ""
        for _ in range(80):  # up to 16 s
            if proc.poll() is not None:
                break
            try:
                _st, _h, health = http_json(base + "/healthz", timeout=2)
                if health.get("status") == "ok":
                    ready = True
                    break
            except Exception as exc:  # noqa: BLE001
                last_err = repr(exc)
                time.sleep(0.2)
        check("server /healthz becomes ready", ready,
              f"proc_rc={proc.poll()} {last_err}; see {work}/api_server.log")
        if not ready:
            log_path.flush()
            print(open(os.path.join(work, "api_server.log"), encoding="utf-8", errors="replace").read()[-3000:])
            return

        try:
            _st, _h, health = http_json(base + "/healthz")
            check("health payload schema", health.get("schema") == "canuds-parse/v1", str(health))
        except Exception as exc:  # noqa: BLE001
            check("health payload schema", False, repr(exc))

        # Multipart upload of the rich valid session.
        try:
            body, boundary = multipart_body(os.path.join(ROOT, "samples", "valid", "obd_session.log"))
            _st, _h, env = http_json(
                base + "/api/parse", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=120)
            check("multipart parse HTTP 200 envelope", env.get("schema") == "canuds-parse/v1")
            check("multipart session 25 rows", env.get("summary", {}).get("result_rows") == 25,
                  str(env.get("summary")))
            r10 = next((r for r in env["results"] if r["result_id"] == "R0010-E6"), None)
            check("multipart interleaved write pairing",
                  r10 is not None and r10["status"] == "answered"
                  and r10["response"]["uds_hex"] == "6EF190",
                  str(r10)[:300])
        except Exception as exc:  # noqa: BLE001
            check("multipart parse", False, repr(exc))

        # Raw body upload of the seq-gap bad sample.
        try:
            raw = open(os.path.join(ROOT, "samples", "bad", "seq_gap.log"), "rb").read()
            _st, _h, env = http_json(
                base + "/parse", raw,
                {"Content-Type": "application/octet-stream"}, timeout=60)
            corrs = env.get("corrupt_messages", [])
            check("raw upload seq-gap corruption L6",
                  len(corrs) == 1 and corrs[0]["reason"] == "sequence_gap"
                  and corrs[0]["line"] == 6 and corrs[0]["expected_sequence"] == 2
                  and corrs[0]["actual_sequence"] == 3,
                  str(corrs))
            good = [r for r in env["results"] if r["result_id"] == "R0004-E0"]
            check("raw upload recovery after corruption",
                  bool(good) and good[0]["status"] == "answered"
                  and good[0]["response"]["uds_hex"] == "410D3C", str(good)[:300])
        except Exception as exc:  # noqa: BLE001
            check("raw upload seq-gap", False, repr(exc))

        # Multipart bad-lines sample.
        try:
            body, boundary = multipart_body(os.path.join(ROOT, "samples", "bad", "bad_lines.log"))
            _st, _h, env = http_json(
                base + "/api/v1/parse", body,
                {"Content-Type": f"multipart/form-data; boundary={boundary}"}, timeout=60)
            bl = {(b["line"], b["reason"]) for b in env.get("bad_lines", [])}
            check("bad-lines reported with line numbers",
                  {(3, "unrecognized_line"), (4, "bad_hex_payload"),
                   (5, "bad_hex_payload"), (6, "dlc_length_mismatch")} <= bl, str(bl))
        except Exception as exc:  # noqa: BLE001
            check("bad-lines upload", False, repr(exc))

        # JSONL streaming endpoint.
        try:
            body, boundary = multipart_body(os.path.join(ROOT, "samples", "valid", "datetime_prefix.log"))
            req = urllib.request.Request(
                base + "/api/parse?format=jsonl", data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
            with urllib.request.urlopen(req, timeout=60) as resp:
                text = resp.read().decode("utf-8")
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
            types = [r["type"] for r in records]
            check("jsonl endpoint streams result+summary",
                  "result" in types and types[-1] == "summary" and records[-1]["summary"]["answered"] == 1,
                  types[:5])
        except Exception as exc:  # noqa: BLE001
            check("jsonl endpoint", False, repr(exc))

        # Unknown route -> 404 JSON.
        try:
            http_json(base + "/no-such-path", timeout=10)
            check("unknown route 404", False, "no exception")
        except urllib.error.HTTPError as exc:
            check("unknown route 404", exc.code == 404, f"code={exc.code}")
        except Exception as exc:  # noqa: BLE001
            check("unknown route 404", False, repr(exc))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log_path.close()


def check_large_memory(work: str) -> None:
    section("5/5 300 MB streaming memory check (<= 64 MiB RSS)")
    if os.environ.get("SKIP_LARGE") == "1":
        print("  SKIP  SKIP_LARGE=1")
        return
    target = int(os.environ.get("LARGE_BYTES", "300000000"))
    out_dir = output_dir()
    log_path = os.path.join(out_dir, f"large_candump_{target//1_000_000}mb.log")
    t0 = time.time()
    gen = run([sys.executable, os.path.join(ROOT, "tools", "make_large_log.py"),
               "--bytes", str(target), "--out", log_path],
              capture_output=True, text=True, timeout=1800)
    if gen.returncode != 0:
        check("generate large log", False, (gen.stderr or gen.stdout)[-2000:])
        return
    meta_line = [ln for ln in gen.stdout.splitlines() if ln.startswith("{")][-1]
    meta = json.loads(meta_line)
    size_mb = os.path.getsize(log_path) / 1e6
    print(f"  generated {size_mb:.1f} MB, {meta['lines']} lines, {meta['cycles']} cycles "
          f"in {meta['elapsed_s']}s -> {log_path}")
    check("large log reached target size", os.path.getsize(log_path) >= target * 0.99,
          f"{os.path.getsize(log_path)} bytes")

    t1 = time.time()
    parsed = run([sys.executable, "-m", "canuds", "parse", log_path,
                  "--jsonl", "-o", "/dev/null", "--stats"],
                 capture_output=True, text=True, timeout=1800)
    elapsed = time.time() - t1
    if parsed.returncode != 0:
        check("parse large log", False, (parsed.stderr or parsed.stdout)[-3000:])
        return
    stats_lines = [ln for ln in parsed.stderr.splitlines() if ln.startswith("{") and "max_rss_kb" in ln]
    if not stats_lines:
        check("parse large log stats", False, parsed.stderr[-1000:])
        return
    stats = json.loads(stats_lines[-1])
    rss_kb = stats["max_rss_kb"]
    summ = stats["summary"]
    limit_kb = 64 * 1024
    print(f"  parse elapsed {elapsed:.1f}s  peak RSS {rss_kb/1024:.1f} MiB "
          f"(limit 64 MiB)  rows={summ['result_rows']} answered={summ['answered']} "
          f"bad={summ['bad_lines']} corr={summ['corrupt_messages']}")
    check(f"peak RSS <= 64 MiB (actual {rss_kb/1024:.1f} MiB)", rss_kb <= limit_kb,
          f"max_rss_kb={rss_kb}")
    check("large log row count == generated cycles",
          summ["result_rows"] == meta["cycles"] and summ["answered"] == meta["cycles"],
          f"rows={summ['result_rows']} answered={summ['answered']} cycles={meta['cycles']}")
    check("large log parses without corruption/bad lines",
          summ["corrupt_messages"] == 0 and summ["bad_lines"] == 0
          and summ["unmatched_responses"] == 0, str({k: summ[k] for k in
          ('corrupt_messages', 'bad_lines', 'unmatched_responses')}))


def main() -> int:
    work = output_dir()
    print(f"canuds verification — repo={ROOT}\nwork={work}\npython={sys.version.split()[0]}")
    check_unittests()
    check_goldens(work)
    check_expectations()
    if os.environ.get("SKIP_API") != "1":
        check_api(work)
    else:
        section("4/5 HTTP API")
        print("  SKIP  SKIP_API=1")
    check_large_memory(work)

    print("\n" + "=" * 60)
    print(f"RESULT: {PASS} passed, {FAIL} failed")
    if FAIL:
        print("Failures:")
        for f in FAILURES:
            print("  -", f)
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
