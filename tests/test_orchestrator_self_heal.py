import json
import os
import shutil
import subprocess
from pathlib import Path

import orch_manager
from coding_tools import Workspace
from orchestrator import CheckResult


def test_run_command_rewrites_python_when_missing(monkeypatch, tmp_path):
    ws = Workspace(tmp_path)
    calls = {}

    def fake_which(name):
        if name == "python":
            return None
        return shutil.which(name)

    def fake_run(argv, **kwargs):
        calls["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr("coding_tools.shutil.which", fake_which)
    monkeypatch.setattr("coding_tools.subprocess.run", fake_run)

    out = ws.run_command("python -c \"print('hi')\"")
    assert calls["argv"][1:] == ["-c", "print('hi')"]
    assert calls["argv"][0] != "python"
    assert "rewrote `python`" in out
    assert "Exit code: 0" in out


def test_read_file_line_range_and_outline(tmp_path):
    ws = Workspace(tmp_path)
    lines = ["# header"]
    for i in range(1, 320):
        if i == 10:
            lines.append("def foo(x, y=1):")
            lines.append("    return x + y")
        elif i == 200:
            lines.append("class Bar:")
            lines.append("    def baz(self):")
            lines.append("        return 42")
        else:
            lines.append(f"VAL_{i} = {i}")
    (tmp_path / "big.py").write_text("\n".join(lines) + "\n", encoding="utf-8")

    out = ws.read_file("big.py")
    assert "symbol outline" in out
    assert "def foo(" in out
    assert "class Bar" in out
    assert "Use read_file(start_line=..., end_line=...) for targeted reads" in out

    ranged = ws.read_file("big.py", start_line=10, end_line=13)
    assert "[lines 10-13 of" in ranged
    assert "def foo(x, y=1):" in ranged
    assert "VAL_200" not in ranged
    assert "class Bar" not in ranged


def test_failure_triage_packet_extracts_failures_and_root_cause(tmp_path):
    output = """
FAILED tests/test_app.py::test_one - UnboundLocalError: local variable 'db' referenced before assignment
Traceback (most recent call last):
  File \"tests/test_app.py\", line 9, in test_one
    app.run()
  File \"app.py\", line 42, in run
    db.execute('select 1')
UnboundLocalError: local variable 'db' referenced before assignment
"""
    inspection = {"failures": ["check pytest failed: ..."], "changed_files": ["app.py"], "overall": "fail"}
    pkt = orch_manager.build_failure_triage_packet(inspection, output, tmp_path)
    assert "FAILED tests/test_app.py::test_one" in pkt
    assert "UnboundLocalError" in pkt
    assert "app.py:42" in pkt
    assert "ROOT CAUSE DETECTED" in pkt


def test_signature_drift_warning(tmp_path):
    # set up a git repo with a signature change and a failing test referencing it
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("def foo(a, b):\n    return a + b\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text("from app import foo\n\ndef test_foo():\n    assert foo(1, 2) == 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, text=True)

    # change signature
    (tmp_path / "app.py").write_text("def foo(a, b, c=0):\n    return a + b + c\n", encoding="utf-8")
    failures = [{"test_file": "tests/test_app.py"}]
    warnings = orch_manager.extract_signature_drifts(tmp_path, failures)
    assert any("SIGNATURE MISMATCH RISK" in w for w in warnings)
    assert any("foo(" in w for w in warnings)


def test_fast_fail_gate_when_pytest_fails():
    # deterministic gate should fail when required pytest fails; verifier skip is exercised via cycle logic
    checks = [CheckResult(name="pytest", command="python3 -m pytest -q", passed=False, required=True, error="1 failed")]
    # gate_checks marks required failures
    from orchestrator import gate_checks
    gate = gate_checks(checks)
    assert gate.passed is False
    assert any("pytest" in f for f in gate.failures)


def test_auto_rollback_on_regression(tmp_path):
    # create git repo
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text("ok = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True, text=True)

    # make a broken edit
    (tmp_path / "app.py").write_text("broken = True\n", encoding="utf-8")
    output = "\n".join([f"FAILED tests/test_x.py::test_{i} - AssertionError: boom" for i in range(7)])
    msg = orch_manager.maybe_rollback_regression(tmp_path, baseline_failures=0, current_output=output)
    assert msg is not None
    assert "Rolled back" in msg
    assert (tmp_path / "app.py").read_text(encoding="utf-8") == "ok = True\n"
