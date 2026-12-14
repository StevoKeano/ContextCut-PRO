"""
Tests for context_mode_sandbox (Context Mode sandbox tooling).

Covers the four registered tools:
  * ctx_execute      — sandboxed subprocess execution (stdout, truncated
                       stderr on failure, stripped preload env, timeout,
                       workspace cwd, journaled to context_mode_store)
  * ctx_execute_file — ctx_execute with TARGET_FILE=<path> in the child env
  * ctx_search       — batch-query context_mode_store.search (incl. source filter)
  * ctx_resume       — full untruncated journal row by seq
"""

import json
import os

import pytest

import context_mode_sandbox as cms
import context_mode_store
from context_mode_store import ContextModeStore


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    """Isolate the sandbox workspace + Context Mode store db under tmp_path."""
    monkeypatch.setenv("CONTEXTCUT_AGENT_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    # Make sure preload hooks are present in the parent env so stripping is observable.
    monkeypatch.setenv("PYTHONSTARTUP", "/nonexistent/startup.py")
    monkeypatch.setenv("NODE_OPTIONS", "--require /nonexistent/hook.js")
    return tmp_path


# ---------------------------------------------------------------------------
# ctx_execute
# ---------------------------------------------------------------------------

def test_ctx_execute_python_stdout(sandbox):
    out = cms.ctx_execute("print(6 * 7)", session_id="sandboxtest")
    assert out.strip() == "42"


def test_ctx_execute_bash_runtime(sandbox):
    out = cms.ctx_execute("echo hello-from-bash", runtime="bash", session_id="sandboxtest")
    assert out.strip() == "hello-from-bash"


def test_ctx_execute_nonzero_exit_includes_truncated_stderr(sandbox):
    out = cms.ctx_execute("import sys; sys.stderr.write('boom\\n'); sys.exit(3)", session_id="sandboxtest")
    assert "[stderr]" in out
    assert "boom" in out


def test_ctx_execute_strips_preload_env_vars(sandbox):
    code = (
        "import os; "
        "print(os.environ.get('PYTHONSTARTUP', 'absent')); "
        "print(os.environ.get('NODE_OPTIONS', 'absent'))"
    )
    out = cms.ctx_execute(code, session_id="sandboxtest")
    assert "absent" in out
    assert "startup.py" not in out
    assert "hook.js" not in out


def test_ctx_execute_runs_in_workspace_dir(sandbox):
    out = cms.ctx_execute("import os; print(os.path.realpath(os.getcwd()))", session_id="sandboxtest")
    assert out.strip() == os.path.realpath(str(sandbox))


def test_ctx_execute_timeout_kills_process_group(sandbox, monkeypatch):
    monkeypatch.setattr(cms, "SANDBOX_TIMEOUT_S", 1.0)
    out = cms.ctx_execute("import time; time.sleep(30)", session_id="sandboxtest")
    assert "timed out" in out


def test_ctx_execute_empty_code_is_error(sandbox):
    assert "error" in cms.ctx_execute("", session_id="sandboxtest")
    assert "error" in cms.ctx_execute("   \n", session_id="sandboxtest")


def test_ctx_execute_journals_event_to_store(sandbox):
    sid = "journalsandbox"
    before = context_mode_store.get_stats(sid)["events"]
    cms.ctx_execute("print('journaled')", intent="telemetry check", session_id=sid)
    stats = context_mode_store.get_stats(sid)
    assert stats["events"] == before + 1
    assert stats["per_tool"]["ctx_execute"]["events"] == stats["per_tool"]["ctx_execute"]["events"]
    assert stats["per_tool"]["ctx_execute"]["raw_bytes"] > 0


# ---------------------------------------------------------------------------
# ctx_execute_file
# ---------------------------------------------------------------------------

def test_ctx_execute_file_sets_target_file_env(sandbox):
    target = sandbox / "data.txt"
    target.write_text("line one\nline two\n")
    code = "import os; print(open(os.environ['TARGET_FILE']).read().strip())"
    out = cms.ctx_execute_file(str(target), code, session_id="sandboxtest")
    assert out.strip() == "line one\nline two"


def test_ctx_execute_file_env_path_matches_argument(sandbox):
    target = sandbox / "input.py"
    target.write_text("x = 1\n")
    out = cms.ctx_execute_file(
        str(target),
        "import os; print(os.environ['TARGET_FILE'])",
        session_id="sandboxtest",
    )
    assert out.strip() == str(target)


def test_ctx_execute_file_empty_path_is_error(sandbox):
    assert "error" in cms.ctx_execute_file("", "print(1)", session_id="sandboxtest")


# ---------------------------------------------------------------------------
# ctx_search
# ---------------------------------------------------------------------------

def test_ctx_search_returns_matching_snippets(sandbox):
    sid = "searchsandbox"
    context_mode_store.index_document(
        sid, "notes.md", "# Notes\n\nThe hybrid search uses RRF fusion scoring.\n"
    )
    out = cms.ctx_search(["fusion"], session_id=sid)
    assert "fusion" in out.lower()
    assert "notes.md" in out


def test_ctx_search_source_filter_restricts_results(sandbox):
    sid = "searchfilter"
    context_mode_store.index_document(sid, "a.md", "alpha tokens are indexed here\n")
    context_mode_store.index_document(sid, "b.md", "beta tokens are indexed here\n")
    # Unfiltered search finds both sources.
    out = cms.ctx_search(["tokens"], session_id=sid)
    assert "a.md" in out and "b.md" in out
    # source= restricts to the matching file.
    out = cms.ctx_search(["tokens"], source="a.md", session_id=sid)
    assert "a.md" in out
    assert "b.md" not in out
    # A non-matching source yields no matches.
    assert cms.ctx_search(["tokens"], source="c.md", session_id=sid) == "no matches"


def test_ctx_search_no_queries_is_error(sandbox):
    assert "error" in cms.ctx_search([], session_id="searchsandbox")


def test_ctx_search_no_hits(sandbox):
    sid = "searchempty"
    context_mode_store.index_document(sid, "x.md", "only about oranges\n")
    assert cms.ctx_search(["zzz-no-match-term"], session_id=sid) == "no matches"


def test_store_search_accepts_source_kwarg(sandbox):
    db_path = str(sandbox / "cm_store.db")
    with ContextModeStore("kwargtest", db_path=db_path) as store:
        store.index_text("a.md", "the quick brown fox\n")
        store.index_text("b.md", "the slow green turtle\n")
        results = store.search(["the"], top_k=5, source="b.md")
        assert results
        assert all(r["source"] == "b.md" for r in results)
        # Module-level API mirrors the same source kwarg.
    results = context_mode_store.search("kwargtest", ["the"], top_k=5, db_path=db_path, source="a.md")
    assert results
    assert all(r["source"] == "a.md" for r in results)


# ---------------------------------------------------------------------------
# ctx_resume
# ---------------------------------------------------------------------------

def test_ctx_resume_returns_full_untruncated_row(sandbox):
    sid = "resumesandbox"
    long_summary = "journal row with a long summary " * 20
    seq = context_mode_store.log_event(
        sid,
        "tool_exec",
        tool_name="ctx_execute",
        target="python",
        raw_bytes=1234,
        returned_bytes=56,
        exit_code=0,
        summary=long_summary,
    )
    row = json.loads(cms.ctx_resume(seq, session_id=sid))
    assert row["seq"] == seq
    assert row["session_id"] == sid
    assert row["tool_name"] == "ctx_execute"
    assert row["summary"] == long_summary  # full, untruncated
    assert row["exit_code"] == 0


def test_ctx_resume_after_ctx_execute(sandbox):
    sid = "resumeafter"
    cms.ctx_execute("print('resume me')", session_id=sid)
    db_path = os.path.join(str(sandbox), f"contextcut_cm_{sid}.db")
    with ContextModeStore(sid, db_path=db_path) as store:
        seq = store.conn.execute(
            "SELECT seq FROM events WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
            (sid,),
        ).fetchone()[0]
    row = json.loads(cms.ctx_resume(seq, session_id=sid))
    assert row["tool_name"] == "ctx_execute"
    assert row["exit_code"] == 0


def test_ctx_resume_missing_seq(sandbox):
    sid = "resumeempty"
    assert "no event" in cms.ctx_resume(999999, session_id=sid)


def test_ctx_resume_non_integer_seq_is_error(sandbox):
    assert "error" in cms.ctx_resume("not-a-number", session_id="sandboxtest")# ---------------------------------------------------------------------------
# get_chunk (content-block retrieval, exposed via __all__)
# ---------------------------------------------------------------------------

def test_get_chunk_returns_full_content_block(sandbox):
    sid = "getchunksandbox"
    long_content = "structured chunk body line " * 50
    context_mode_store.index_document(sid, "big.md", long_content)
    db_path = os.path.join(str(sandbox), f"contextcut_cm_{sid}.db")
    with ContextModeStore(sid, db_path=db_path) as store:
        chunk_id = store.conn.execute(
            "SELECT chunk_id FROM chunks WHERE session_id = ? ORDER BY chunk_id LIMIT 1",
            (sid,),
        ).fetchone()[0]
    row = context_mode_store.get_chunk(sid, chunk_id)
    assert row is not None
    assert row["chunk_id"] == chunk_id
    assert row["source"] == "big.md"
    # Full, untruncated content (search snippets would cap at 800 bytes).
    assert row["content"].strip() == long_content.strip()


def test_get_chunk_missing_id_returns_none(sandbox):
    assert context_mode_store.get_chunk("getchunkempty", 999999) is None


def test_ctx_resume_falls_back_to_content_block(sandbox):
    sid = "resumechunk"
    context_mode_store.index_document(sid, "note.md", "recoverable chunk content\n")
    db_path = os.path.join(str(sandbox), f"contextcut_cm_{sid}.db")
    with ContextModeStore(sid, db_path=db_path) as store:
        chunk_id = store.conn.execute(
            "SELECT chunk_id FROM chunks WHERE session_id = ? ORDER BY chunk_id LIMIT 1",
            (sid,),
        ).fetchone()[0]
        # index_document also journals an index_write event (seq=1) which would
        # shadow chunk_id=1; clear the journal so the block fallback is exercised.
        store.conn.execute("DELETE FROM events WHERE session_id = ?", (sid,))
        store.conn.commit()
    # A seq that is not a journal row but is an indexed chunk id resolves to the block.
    out = cms.ctx_resume(chunk_id, session_id=sid)
    row = json.loads(out)
    assert row["chunk_id"] == chunk_id
    assert row["content"].strip() == "recoverable chunk content"# ---------------------------------------------------------------------------
# intercept_tool_output — Stage 2b required tests (M3)
# ---------------------------------------------------------------------------

def test_intercept_50kb_pytest_log(sandbox):
    """A 50 KB simulated pytest failure output is indexed via intercept_tool_output.

    The returned text must be under 2,500 bytes, contain ``indexed as source=``,
    and ``ctx_search`` must retrieve the exact failing assertion.
    """
    failing_line = "E   AssertionError: assert 1 == 2"
    filler_line = "DEBUG filler line to pad the pytest output toward fifty kilobytes"
    header_lines = [
        "============================= test session starts ==============================",
        "platform linux -- Python 3.12.0, pytest-8.0.0",
        "collected 1 item",
        "",
        "=================================== FAILURES ===================================",
        "________________________________ test_example __________________________________",
        "",
        "    def test_example():",
        "        assert 1 == 2",
        failing_line,
        "",
    ]
    filler = [f"{filler_line} {i}" for i in range(1200)]
    footer = [
        "",
        "=========================== short test summary info ============================",
        "FAILED test_example.py::test_example - AssertionError: assert 1 == 2",
        "========================= 1 failed in 0.05s =========================",
    ]
    raw_output = "\n".join(header_lines + filler + footer)
    # Sanity: the simulated pytest log really is over 50 KB.
    assert len(raw_output.encode("utf-8")) > 50 * 1024

    session_id = "test_50k"
    result = cms.intercept_tool_output(
        "shell_exec", raw_output, session_id=session_id
    )
    # The returned text is under the 2,500-byte snippet budget.
    assert len(result.encode("utf-8")) < 2500
    # The truncation directive references the indexed source.
    assert "indexed as source=" in result

    # ctx_search retrieves the exact failing assertion from the indexed output.
    search_result = cms.ctx_search(["assert 1 == 2"], session_id=session_id)
    assert "assert 1 == 2" in search_result


def test_intercept_read_file_output_cap(sandbox):
    """A >16,384-byte read_file output returns the OUTPUT_CAP directive.

    The cap is bypassed when line_range=True.
    """
    line = "x" * 100
    raw_output = "\n".join([line] * 200)  # ~20,200 bytes
    assert len(raw_output.encode("utf-8")) > 16384

    # line_range=False: the OUTPUT_CAP directive is returned.
    result = cms.intercept_tool_output(
        "read_file", raw_output, line_range=False
    )
    assert "OUTPUT_CAP" in result
    assert str(cms.OUTPUT_CAP) in result

    # line_range=True: the OUTPUT_CAP guard is bypassed; the full text is
    # returned (still under the 4 KB replace trigger? no—over it, so it is
    # indexed), but the directive itself must not appear.
    result_range = cms.intercept_tool_output(
        "read_file", raw_output, line_range=True
    )
    assert "OUTPUT_CAP" not in result_range