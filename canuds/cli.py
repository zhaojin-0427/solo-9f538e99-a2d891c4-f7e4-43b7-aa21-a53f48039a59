"""Command line interface:

    python -m canuds parse LOG.candump [-o result.json] [--jsonl] [--pretty]
    python -m canuds serve [--host 0.0.0.0] [--port 8080]
    python -m canuds selftest

The ``parse`` command streams the log line by line and streams the result JSON,
so peak RSS stays low even for 300 MB captures.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
from typing import Optional

from . import SCHEMA, __version__
from .engine import EngineOptions, parse_path
from .report import write_envelope_stream, write_jsonl_stream


def _build_options(args: argparse.Namespace) -> EngineOptions:
    return EngineOptions(
        first_timeout_s=(args.first_timeout_ms / 1000.0) if args.first_timeout_ms else 0.05,
        pending_extend_s=(args.pending_extend_ms / 1000.0) if args.pending_extend_ms else 5.0,
        virtual_dt_s=(args.virtual_dt_ms / 1000.0) if args.virtual_dt_ms else 0.001,
    )


def cmd_parse(args: argparse.Namespace) -> int:
    if not os.path.isfile(args.log):
        print(f"error: log file not found: {args.log}", file=sys.stderr)
        return 2
    opts = _build_options(args)

    out_fh = None
    if args.output and args.output != "-":
        out_fh = open(args.output, "w", encoding="utf-8")
        out = out_fh
    else:
        out = sys.stdout

    try:
        if args.pretty:
            envelope = parse_path(args.log, opts)
            json.dump(envelope, out, ensure_ascii=False, indent=2)
            out.write("\n")
            engine_summary = envelope["summary"]
        elif args.jsonl:
            engine = write_jsonl_stream(args.log, out, opts)
            engine_summary = engine.summary()
        else:
            engine = write_envelope_stream(args.log, out, opts)
            engine_summary = engine.summary()
    finally:
        if out_fh is not None:
            out_fh.close()

    if args.stats:
        max_rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        stats = {"schema": SCHEMA, "version": __version__,
                 "max_rss_kb": max_rss_kb, "summary": engine_summary}
        print(json.dumps(stats, ensure_ascii=False), file=sys.stderr)
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    from .api import run_server
    host = args.host or os.environ.get("CANUDS_HOST", "0.0.0.0")
    port = args.port or int(os.environ.get("CANUDS_PORT", "8080"))
    run_server(host, port)
    return 0


def cmd_selftest(args: argparse.Namespace) -> int:
    """Run the bundled unittest suite."""
    import unittest
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tests_dir = os.path.join(root, "tests")
    if root not in sys.path:
        sys.path.insert(0, root)
    loader = unittest.TestLoader()
    if os.path.isdir(tests_dir):
        suite = loader.discover(start_dir=tests_dir, top_level_dir=root,
                               pattern="test_*.py")
    else:
        suite = loader.loadTestsFromName("tests.test_engine")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m canuds",
        description="Streaming candump/ISO-TP/UDS request-response parser API",
    )
    sub = p.add_subparsers(dest="command", required=True)

    pp = sub.add_parser("parse", help="parse a candump log and emit a result envelope")
    pp.add_argument("log", help="path to the candump log")
    pp.add_argument("-o", "--output", default="-", help="output JSON path (default: stdout)")
    pp.add_argument("--jsonl", action="store_true", help="stream one JSON record per line")
    pp.add_argument("--pretty", action="store_true", help="collect and pretty-print JSON")
    pp.add_argument("--first-timeout-ms", type=float, default=None,
                    help="first-response timeout (default 50)")
    pp.add_argument("--pending-extend-ms", type=float, default=None,
                    help="extension after 0x78 (default 5000)")
    pp.add_argument("--virtual-dt-ms", type=float, default=None,
                    help="per-line virtual clock when log has no timestamps (default 1)")
    pp.add_argument("--stats", action="store_true", help="print memory/summary stats to stderr")
    pp.set_defaults(func=cmd_parse)

    ps = sub.add_parser("serve", help="start the HTTP parsing service")
    ps.add_argument("--host", default=None)
    ps.add_argument("--port", type=int, default=None)
    ps.set_defaults(func=cmd_serve)

    pt = sub.add_parser("selftest", help="run bundled unit tests")
    pt.set_defaults(func=cmd_selftest)
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
