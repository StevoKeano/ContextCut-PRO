import json
import sqlite3

import pytest

import orchestrator


def test_destructive_shell_patterns_flagged():
    for command in (
        "rm -rf /tmp/x",
        "git push --force origin main",
        "dd if=/dev/zero of=/dev/sda",
        "mkfs.ext4 /dev/sda1",
        "echo 'DROP TABLE users' | psql",
        "systemctl stop nginx",
        "curl -X POST https://example.com/hook",
    ):
        result = orchestrator.evaluate_tool_call_safety(
            "shell_exec", {"command": command}, workspace_root="/workspace"
        )
        assert result["high_risk"] is True, command
        assert result["requires_approval"] is True
        assert result["reasons"]


def test_safe_shell_call_not_flagged():
    result = orchestrator.evaluate_tool_call_safety(
        "shell_exec", {"command": "ls -la"}, workspace_root="/workspace"
    )
    assert result["high_risk"] is False
    assert result["reflection"]["intent_ok"] is True


def test_write_outside_workspace_flagged(tmp_path):
    outside = tmp_path.parent / "outside.txt"
    result = orchestrator.evaluate_tool_call_safety(
        "write_file", {"path": str(outside)}, workspace_root=tmp_path
    )
    assert result["high_risk"] is True
    assert any("outside workspace" in r for r in result["reasons"])


def test_write_inside_workspace_allowed(tmp_path):
    result = orchestrator.evaluate_tool_call_safety(
        "write_file", {"path": str(tmp_path / "inside.txt")}, workspace_root=tmp_path
    )
    assert result["high_risk"] is False
    assert result["reflection"]["path_boundary_ok"] is True


def test_gate_disabled_by_default_in_headless(monkeypatch, tmp_path):
    monkeypatch.delenv("CONTEXTCUT_HITL_GATE_ENABLED", raising=False)
    db_path = tmp_path / "approvals.db"
    gate = orchestrator.maybe_gate_tool_call(
        "shell_exec",
        {"command": "rm -rf /tmp/x"},
        workspace_root=tmp_path,
        interactive_default=False,
        db_path=db_path,
        timeout_sec=0.01,
    )
    assert gate["allowed"] is True
    assert gate["gated"] is False


def test_gate_waits_and_blocks_on_reject(monkeypatch, tmp_path):
    monkeypatch.setenv("CONTEXTCUT_HITL_GATE_ENABLED", "1")
    db_path = tmp_path / "approvals.db"

    import threading

    def reject_soon():
        import time

        time.sleep(0.1)
        conn = orchestrator._ensure_hitl_db(db_path)
        try:
            conn.execute(
                "UPDATE hitl_approvals SET status='rejected', note=?, resolved_at=? WHERE status='pending'",
                ("not allowed", 1.0),
            )
            conn.commit()
        finally:
            conn.close()

    threading.Thread(target=reject_soon, daemon=True).start()
    gate = orchestrator.maybe_gate_tool_call(
        "shell_exec",
        {"command": "rm -rf /tmp/x"},
        session_id="s1",
        workspace_root=tmp_path,
        interactive_default=True,
        db_path=db_path,
        timeout_sec=2,
        poll_interval=0.01,
    )
    assert gate["allowed"] is False
    assert gate["gated"] is True
    assert gate["decision"] == "rejected"
    assert gate["note"] == "not allowed"
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT tool_name, status FROM hitl_approvals").fetchone()
        assert row == ("shell_exec", "rejected")
    finally:
        conn.close()


def test_approval_resolve_endpoint(make_handler, monkeypatch, tmp_path):
    monkeypatch.setattr(orchestrator, "_hitl_db_path", lambda path=None: tmp_path / "approval.db")
    import qdrant_proxy_final as qp

    monkeypatch.setattr(qp, "SESSION_FILE", str(tmp_path / "approval.db"))
    approval = qp.create_hitl_approval(
        "s1", "shell_exec", {"command": "rm -rf /tmp/x"}, "recursive file deletion"
    )
    status, raw = make_handler(
        f"/api/approvals/{approval['id']}/resolve",
        "POST",
        json.dumps({"decision": "approve", "note": "ok"}).encode(),
    )
    assert status == 200
    payload = json.loads(raw.split(b"\r\n\r\n", 1)[-1])
    assert payload["approval"]["status"] == "approved"
    assert payload["approval"]["note"] == "ok"


def test_approval_list_includes_tool_approvals(make_handler, monkeypatch, tmp_path):
    import qdrant_proxy_final as qp

    monkeypatch.setattr(qp, "SESSION_FILE", str(tmp_path / "approval.db"))
    qp.create_hitl_approval("s1", "write_file", {"path": "/etc/passwd"}, "outside")
    status, raw = make_handler("/api/approvals?status=all", "GET")
    assert status == 200
    payload = json.loads(raw.split(b"\r\n\r\n", 1)[-1])
    assert payload["ok"] is True
    assert any(a["tool_name"] == "write_file" for a in payload["tool_approvals"])


def test_coding_agent_exposes_safety_evaluator():
    import coding_agent

    assert coding_agent.evaluate_tool_call_safety is orchestrator.evaluate_tool_call_safety
