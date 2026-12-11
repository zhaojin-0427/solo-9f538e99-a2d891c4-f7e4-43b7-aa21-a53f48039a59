"""Streaming output writers for parse results.

``JsonEnvelopeStream`` emits the same envelope shape as
:func:`canuds.engine.parse_path` but writes result rows as they are produced,
so a 300 MB log never accumulates the result set in memory.  Anomaly lists are
small by nature and are flushed in the footer after the results array.

``JsonlStream`` emits one JSON record per line (``result`` /
``corrupt_message`` / ``bad_line`` / ``unmatched_response``) and retains
nothing at all — used by the memory stress path and by stream consumers.
"""

from __future__ import annotations

import json
from typing import Callable, Optional, TextIO

from . import SCHEMA, __version__
from .engine import Engine, EngineOptions

__all__ = ["JsonEnvelopeStream", "JsonlStream", "write_envelope_stream", "write_jsonl_stream"]


def _dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class JsonEnvelopeStream:
    def __init__(self, write: Callable[[str], None], options: EngineOptions):
        self._write = write
        self._options = options
        self._result_count = 0
        self._first = True
        self._write(
            '{"schema":' + _dumps(SCHEMA)
            + ',"generator":' + _dumps(f"canuds/{__version__}")
            + ',"options":' + _dumps({
                "first_timeout_ms": options.first_timeout_s * 1000,
                "pending_extend_ms": options.pending_extend_s * 1000,
                "functional_ecu_count": options.functional_ecu_count,
                "virtual_dt_ms": options.virtual_dt_s * 1000,
            })
            + ',"results":['
        )

    def rows(self, rows: list[dict]) -> None:
        for row in rows:
            if self._first:
                self._first = False
                self._write(_dumps(row))
            else:
                self._write("," + _dumps(row))
            self._result_count += 1

    def finish(self, engine: Engine) -> None:
        self._write("],")
        self._write('"corrupt_messages":' + _dumps(engine.corruption_records) + ",")
        self._write('"bad_lines":' + _dumps(engine.bad_line_records) + ",")
        self._write('"unmatched_responses":' + _dumps(engine.unmatched_records) + ",")
        self._write('"summary":' + _dumps(engine.summary()) + "}")


class JsonlStream:
    def __init__(self, write: Callable[[str], None]):
        self._write = write

    def rows(self, rows: list[dict]) -> None:
        for row in rows:
            self._write(_dumps({"type": "result", "row": row}) + "\n")

    def event(self, kind: str, rec: dict) -> None:
        self._write(_dumps({"type": kind, "record": rec}) + "\n")

    def finish(self, engine: Engine) -> None:
        self._write(_dumps({"type": "summary", "summary": engine.summary()}) + "\n")


def write_envelope_stream(path: str, out: TextIO, options: Optional[EngineOptions] = None) -> Engine:
    opts = options or EngineOptions()
    stream = JsonEnvelopeStream(out.write, opts)
    engine = Engine(options=opts, row_sink=stream.rows)
    engine.run_file(path)
    stream.finish(engine)
    out.flush()
    return engine


def write_jsonl_stream(path: str, out: TextIO, options: Optional[EngineOptions] = None) -> Engine:
    opts = options or EngineOptions()
    stream = JsonlStream(out.write)
    engine = Engine(options=opts, row_sink=stream.rows, event_sink=stream.event,
                    keep_records=False)
    engine.run_file(path)
    stream.finish(engine)
    out.flush()
    return engine
