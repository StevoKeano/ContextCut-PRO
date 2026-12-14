"""Tests for Context Mode telemetry.

Covers the ``get_session_savings()`` math (raw/sent byte aggregation,
compression ratio, indexed chunk counts, intercepted tool calls) and the
``GET /api/context-mode/stats`` route exposed by the dashboard handler.
"""

import json

from context_mode_store import ContextModeStore


def _seed_default_session():
    """Seed the ``default`` session with a known events journal.

    Journal contents (event_type / raw_bytes / returned_bytes):
      - tool_output_intercepted / 1000 / 200
      - index_write             /  500 /   0   (summary: "indexed 2 chunks")
      - tool_output_intercepted /  300 / 100
    Expected aggregates:
      raw_bytes_total        = 1800
      sent_bytes_total       = 300
      bytes_saved            = 1500
      compression_ratio      = 6.0
      indexed_chunks         = 2   (parsed from the index_write summary)
      tool_calls_intercepted = 2
    """
    with ContextModeStore("default") as store:
        store.log_event(
            "tool_output_intercepted",
            target="file_a",
            raw_bytes=1000,
            returned_bytes=200,
            summary="Intercepted tool output",
        )
        store.log_event(
            "index_write",
            target="file_a",
            raw_bytes=500,
            returned_bytes=0,
            summary="indexed 2 chunks",
        )
        store.log_event(
            "tool_output_intercepted",
            target="file_b",
            raw_bytes=300,
            returned_bytes=100,
            summary="Intercepted tool output",
        )


def test_get_session_savings_math(tmp_path, monkeypatch):
    import context_mode_store

    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    _seed_default_session()

    savings = context_mode_store.get_session_savings()

    assert savings["raw_bytes_total"] == 1800
    assert savings["sent_bytes_total"] == 300
    assert savings["bytes_saved"] == 1500
    assert savings["compression_ratio"] == 6.0
    assert savings["indexed_chunks"] == 2
    assert savings["tool_calls_intercepted"] == 2


def test_get_session_savings_scoped_to_session(tmp_path, monkeypatch):
    import context_mode_store

    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    with ContextModeStore("telemetry-session") as store:
        store.log_event(
            "tool_output_intercepted",
            target="x",
            raw_bytes=700,
            returned_bytes=70,
            summary="Intercepted",
        )

    savings = context_mode_store.get_session_savings("telemetry-session")
    assert savings["raw_bytes_total"] == 700
    assert savings["sent_bytes_total"] == 70
    assert savings["bytes_saved"] == 630
    assert savings["compression_ratio"] == 10.0
    assert savings["tool_calls_intercepted"] == 1
    # No index_write events recorded for this session.
    assert savings["indexed_chunks"] == 0


def test_get_session_savings_empty_session(tmp_path, monkeypatch):
    import context_mode_store

    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))

    savings = context_mode_store.get_session_savings("never-touched")

    assert savings["raw_bytes_total"] == 0
    assert savings["sent_bytes_total"] == 0
    assert savings["bytes_saved"] == 0
    # Zero sent bytes must not divide by zero.
    assert savings["compression_ratio"] == 0.0
    assert savings["indexed_chunks"] == 0
    assert savings["tool_calls_intercepted"] == 0


def test_get_session_savings_indexed_chunks_fallback(tmp_path, monkeypatch):
    """Unparseable index_write summaries fall back to the event count."""
    import context_mode_store

    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    with ContextModeStore("fallback-session") as store:
        store.log_event(
            "index_write",
            target="x",
            raw_bytes=10,
            returned_bytes=0,
            summary="wrote index without a count",
        )
        store.log_event(
            "index_write",
            target="y",
            raw_bytes=10,
            returned_bytes=0,
            summary="indexed 3 chunks",
        )

    savings = context_mode_store.get_session_savings("fallback-session")
    # 3 (parsed) + 1 (fallback count for the unparseable summary) = 4
    assert savings["indexed_chunks"] == 4


def test_context_mode_stats_route(make_handler, tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    _seed_default_session()

    status, raw = make_handler("/api/context-mode/stats", "GET")

    assert status == 200
    payload = json.loads(raw.split(b"\r\n\r\n", 1)[-1] if b"\r\n\r\n" in raw else raw)
    assert payload["raw_bytes_total"] == 1800
    assert payload["sent_bytes_total"] == 300
    assert payload["bytes_saved"] == 1500
    assert payload["compression_ratio"] == 6.0
    assert payload["indexed_chunks"] == 2
    assert payload["tool_calls_intercepted"] == 2


def test_context_mode_stats_route_empty_session(make_handler, tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))

    status, raw = make_handler("/api/context-mode/stats", "GET")

    assert status == 200
    payload = json.loads(raw.split(b"\r\n\r\n", 1)[-1] if b"\r\n\r\n" in raw else raw)
    assert payload["raw_bytes_total"] == 0
    assert payload["sent_bytes_total"] == 0
    assert payload["bytes_saved"] == 0
    assert payload["compression_ratio"] == 0.0
    assert payload["indexed_chunks"] == 0
    assert payload["tool_calls_intercepted"] == 0