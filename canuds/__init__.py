"""canuds — streaming candump -> ISO-TP -> UDS request/response pairing API.

Zero third-party dependencies: only the Python standard library is required.

Public entry points:
    parse_path(path, ...) -> dict      # parse a file into a full result envelope
    parse_text(text, ...) -> dict      # parse in-memory text (small logs)
    run_path_stream(path, writer, ..) # streaming parse with a JSON writer sink
    serve(host, port)                  # HTTP API server
"""

__version__ = "1.0.0"
SCHEMA = "canuds-parse/v1"

from .engine import EngineOptions, parse_path, parse_text, run_path_stream

__all__ = [
    "__version__",
    "SCHEMA",
    "EngineOptions",
    "parse_path",
    "parse_text",
    "run_path_stream",
]
