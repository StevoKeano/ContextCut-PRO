from context_mode_store import log_event, build_compaction_snapshot, ContextModeStore
from context_mode_sandbox import ctx_resume


def test_compaction_snapshot_budget_and_priority(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    sid = "test_compact_1"

    log_event(sid, "task_goal", summary="Implement Context Mode FTS5 compaction")
    log_event(sid, "edit_file", target="context_mode_store.py", summary="Added build_compaction_snapshot")
    log_event(sid, "error", exit_code=1, summary="AssertionError: checkpoint exceeded 2048 bytes")
    log_event(sid, "decision", summary="Use 3-tier priority eviction under 2048B")

    for i in range(40):
        log_event(sid, "read_file", target=f"routine_file_{i}.py", summary="x" * 120)

    snap = build_compaction_snapshot(sid, max_bytes=2048)
    assert "<session_checkpoint>" in snap
    assert len(snap.encode("utf-8")) <= 2048
    assert "Implement Context Mode FTS5 compaction" in snap
    assert "context_mode_store.py" in snap
    assert "AssertionError: checkpoint exceeded 2048 bytes" in snap
    assert "ctx_resume" in snap or "ctx_search" in snap


def test_compaction_snapshot_ctx_resume_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    sid = "test_compact_resume"
    with ContextModeStore(sid) as store:
        store.index_output("read_file:full_payload", "FULL_UNTRUNCATED_PAYLOAD_MARKER_998877")
        seq = store.log_event("read_file", target="full_payload", raw_bytes=10000, returned_bytes=500, summary="Indexed full payload")

    build_compaction_snapshot(sid, max_bytes=2048)
    restored = ctx_resume(seq, session_id=sid)
    assert "FULL_UNTRUNCATED_PAYLOAD_MARKER_998877" in restored
