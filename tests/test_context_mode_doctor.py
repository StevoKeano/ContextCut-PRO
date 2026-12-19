"""Tests for Stage C: the ``--doctor`` preflight CLI flag.

Covers ``qdrant_proxy_final.run_doctor`` — the function backing
``python3 qdrant_proxy_final.py --doctor`` — verifying its report output
(upstream LLM reachability, Qdrant reachability, SQLite FTS5 porter +
trigram support, and the copy-paste ``OPENAI_BASE_URL`` client snippet)
and its exit code (0 when the local checks pass).
"""

import sqlite3

import pytest

import qdrant_proxy_final as qp


def _fake_http_ok(url, timeout=2.0):
    return (True, "HTTP 200")


def test_run_doctor_returns_zero_and_reports_all_checks(capsys, monkeypatch):
    """With reachable services + FTS5 support, doctor exits 0 and prints the report."""
    monkeypatch.setattr(qp, "_doctor_http_reachable", _fake_http_ok)

    exit_code = qp.run_doctor()
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "[doctor] ContextCut-PRO preflight diagnostics" in out
    assert "upstream LLM  : OK" in out
    assert "qdrant        : OK" in out
    assert "porter=OK" in out
    assert "trigram=OK" in out
    assert "OPENAI_BASE_URL=http://localhost:18787/v1" in out
    assert "local checks passed" in out


def test_run_doctor_exit_code_independent_of_remote_reachability(capsys, monkeypatch):
    """Remote checks are informational; only local (FTS5) checks drive the exit code."""
    monkeypatch.setattr(
        qp, "_doctor_http_reachable", lambda url, timeout=2.0: (False, "connection refused")
    )

    exit_code = qp.run_doctor()
    out = capsys.readouterr().out

    assert exit_code == 0
    assert "UNREACHABLE" in out
    # Local FTS5 checks still ran and passed.
    assert "porter=OK" in out
    assert "trigram=OK" in out


def test_run_doctor_exit_one_when_fts5_unavailable(capsys, monkeypatch):
    """Local FTS5 failure must flip the exit code to 1."""
    monkeypatch.setattr(qp, "_doctor_http_reachable", _fake_http_ok)
    monkeypatch.setattr(
        qp, "_doctor_fts5_support", lambda: {"porter": True, "trigram": False}
    )

    exit_code = qp.run_doctor()
    out = capsys.readouterr().out

    assert exit_code == 1
    assert "trigram=MISSING" in out
    assert "local checks FAILED" in out


def test_doctor_fts5_support_probes_real_sqlite():
    """The real FTS5 probe returns booleans for both tokenizers."""
    support = qp._doctor_fts5_support()
    assert set(support) == {"porter", "trigram"}
    assert all(isinstance(v, bool) for v in support.values())
    # If this SQLite build has FTS5 at all, both tokenizers must be present
    # (the proxy's own retrieval relies on them).
    try:
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(body)")
        conn.close()
        fts5_available = True
    except sqlite3.OperationalError:
        fts5_available = False
    if fts5_available:
        assert support["porter"] is True
        assert support["trigram"] is True


def test_doctor_cli_flag_wired_in_main_source():
    """``--doctor`` must short-circuit before the server starts."""
    import inspect
    source = inspect.getsource(qp._legacy)
    main_block = source.split('if __name__ == "__main__":', 1)[-1]
    assert '"--doctor" in sys.argv' in main_block
    assert "run_doctor()" in main_block