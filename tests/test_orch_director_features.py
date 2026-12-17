import json
import os
import subprocess
from pathlib import Path

import pytest

import orch_manager


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *args], cwd=str(cwd), text=True, capture_output=True)
    if check and proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stdout}\n{proc.stderr}")
    return proc


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "app.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return repo


class TestCheckpointStore:
    def test_atomic_write_and_read_roundtrip(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-1")
        cp = orch_manager.WaveCheckpoint(
            run_id="run-1",
            wave_id="wave-1",
            status=orch_manager.CHECKPOINT_STATUS_PASSED,
            git_sha="abc123",
            input_prompt_hash="hash",
            prompt_snapshot="do the thing",
            output_summary="ok",
            modified_files=["app.py"],
            duration_sec=1.23,
            model_used="qwen3:fast",
            tier="fast",
        )
        path = store.write(cp)
        assert path.exists()
        # no temp files left behind
        leftovers = list(path.parent.glob("*.tmp"))
        assert leftovers == []

        loaded = store.read("wave-1")
        assert loaded is not None
        assert loaded.run_id == "run-1"
        assert loaded.wave_id == "wave-1"
        assert loaded.status == "passed"
        assert loaded.git_sha == "abc123"
        assert loaded.modified_files == ["app.py"]
        assert loaded.model_used == "qwen3:fast"
        assert loaded.tier == "fast"

        # file is valid json
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["wave_id"] == "wave-1"
        assert data["status"] == "passed"

    def test_atomic_write_replaces_existing(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-2")
        cp1 = orch_manager.WaveCheckpoint(run_id="run-2", wave_id="wave-1", status="running")
        store.write(cp1)
        cp2 = orch_manager.WaveCheckpoint(run_id="run-2", wave_id="wave-1", status="failed", error="boom")
        store.write(cp2)
        loaded = store.read("wave-1")
        assert loaded.status == "failed"
        assert loaded.error == "boom"

    def test_list_checkpoint_runs_and_format(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-a")
        store.write(orch_manager.WaveCheckpoint(run_id="run-a", wave_id="wave-1", status="passed"))
        store.write(orch_manager.WaveCheckpoint(run_id="run-a", wave_id="wave-2", status="failed"))
        store2 = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-b")
        store2.write(orch_manager.WaveCheckpoint(run_id="run-b", wave_id="wave-1", status="passed"))

        runs = orch_manager.list_checkpoint_runs(ws)
        run_ids = {r["run_id"] for r in runs}
        assert {"run-a", "run-b"} <= run_ids

        listing = orch_manager.format_checkpoint_listing(ws)
        assert "run-a" in listing
        assert "wave-1=passed" in listing
        assert "wave-2=failed" in listing

    def test_resume_from_skips_passed_waves(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-r")
        head = orch_manager._current_git_sha(ws)
        store.write(orch_manager.WaveCheckpoint(run_id="run-r", wave_id="wave-1", status="passed", git_sha=head))
        store.write(orch_manager.WaveCheckpoint(run_id="run-r", wave_id="wave-2", status="passed", git_sha=head))
        store.write(orch_manager.WaveCheckpoint(run_id="run-r", wave_id="wave-3", status="failed", git_sha=head))

        skipped, target, err = orch_manager.resolve_resume_plan(store, "wave-3", head)
        assert err is None
        assert skipped == ["wave-1", "wave-2"]
        assert target is not None
        assert target.wave_id == "wave-3"

    def test_resume_from_rejects_when_earlier_not_passed(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-r2")
        head = orch_manager._current_git_sha(ws)
        store.write(orch_manager.WaveCheckpoint(run_id="run-r2", wave_id="wave-1", status="failed", git_sha=head))
        store.write(orch_manager.WaveCheckpoint(run_id="run-r2", wave_id="wave-2", status="failed", git_sha=head))

        skipped, target, err = orch_manager.resolve_resume_plan(store, "wave-2", head)
        assert skipped == []
        assert target is None
        assert err is not None
        assert "wave-1" in err
        assert "not 'passed'" in err

    def test_resume_from_rejects_git_sha_mismatch(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-r3")
        store.write(orch_manager.WaveCheckpoint(run_id="run-r3", wave_id="wave-1", status="failed", git_sha="deadbeef"))
        skipped, target, err = orch_manager.resolve_resume_plan(store, "wave-1", "cafebabe")
        assert err is not None
        assert "git_sha mismatch" in err
        assert target is not None

    def test_resume_from_missing_checkpoint(self, tmp_path):
        ws = _init_repo(tmp_path)
        store = orch_manager.CheckpointStore(ws, tmp_path / "artifacts", "run-missing")
        skipped, target, err = orch_manager.resolve_resume_plan(store, "wave-9", "abc")
        assert err is not None
        assert "not found" in err.lower()
        assert skipped == []
        assert target is None


class TestWorktreeManager:
    def test_create_isolated_edit_merge_and_cleanup(self, tmp_path):
        ws = _init_repo(tmp_path)
        mgr = orch_manager.WorktreeManager(ws, "run-wt")
        wt1 = mgr.create("wave-1")
        wt2 = mgr.create("wave-2")
        assert wt1.exists()
        assert wt2.exists()
        assert wt1 != wt2

        # isolated edits in parallel worktrees
        (wt1 / "a.txt").write_text("from wave1\n", encoding="utf-8")
        (wt2 / "b.txt").write_text("from wave2\n", encoding="utf-8")
        assert not (ws / "a.txt").exists()
        assert not (ws / "b.txt").exists()

        assert mgr.commit_all(wt1, "wave1") is True
        assert mgr.commit_all(wt2, "wave2") is True

        r1 = mgr.merge_branch("wave-1")
        assert r1["ok"] is True
        assert r1["conflict"] is False
        r2 = mgr.merge_branch("wave-2")
        assert r2["ok"] is True

        # merged into main workspace
        assert (ws / "a.txt").read_text(encoding="utf-8") == "from wave1\n"
        assert (ws / "b.txt").read_text(encoding="utf-8") == "from wave2\n"

        mgr.cleanup_all()
        assert not wt1.exists()
        assert not wt2.exists()
        # ephemeral branches removed
        branches = _git(ws, "branch", "--list", "orch/run-wt/*").stdout
        assert branches.strip() == ""

    def test_conflict_rollback(self, tmp_path):
        ws = _init_repo(tmp_path)
        mgr = orch_manager.WorktreeManager(ws, "run-conflict")
        wt1 = mgr.create("wave-1")
        wt2 = mgr.create("wave-2")

        # conflicting edits to same line
        (wt1 / "app.py").write_text("def hello():\n    return 'one'\n", encoding="utf-8")
        (wt2 / "app.py").write_text("def hello():\n    return 'two'\n", encoding="utf-8")
        mgr.commit_all(wt1, "wave1")
        mgr.commit_all(wt2, "wave2")

        r1 = mgr.merge_branch("wave-1")
        assert r1["ok"] is True
        r2 = mgr.merge_branch("wave-2")
        assert r2["ok"] is False
        assert r2["conflict"] is True
        assert "app.py" in r2["conflicting_files"]

        # merge aborted cleanly; workspace has wave-1 only
        status = _git(ws, "status", "--porcelain").stdout
        assert "UU" not in status
        assert "<<<<<<" not in (ws / "app.py").read_text(encoding="utf-8")
        assert "one" in (ws / "app.py").read_text(encoding="utf-8")

        mgr.cleanup_all()
        assert not (ws / ".orchestrator" / "worktrees" / "run-conflict").exists()

    def test_cleanup_on_partial_failure(self, tmp_path):
        ws = _init_repo(tmp_path)
        mgr = orch_manager.WorktreeManager(ws, "run-clean")
        wt = mgr.create("wave-1")
        (wt / "x.txt").write_text("x\n", encoding="utf-8")
        # simulate crash path: cleanup should still work
        mgr.cleanup_wave("wave-1")
        assert not wt.exists()
        # branch removed
        branches = _git(ws, "branch", "--list", "orch/run-clean/*").stdout
        assert branches.strip() == ""

    def test_cleanup_stale_worktrees(self, tmp_path):
        ws = _init_repo(tmp_path)
        mgr = orch_manager.WorktreeManager(ws, "run-stale")
        wt = mgr.create("wave-1")
        # leave it behind (simulate crash) then call cleanup_stale_worktrees
        assert wt.exists()
        removed = orch_manager.cleanup_stale_worktrees(ws)
        assert removed >= 1
        assert not wt.exists()
        # prune happened (no git worktree list entries pointing to missing path)
        listed = _git(ws, "worktree", "list", "--porcelain").stdout
        assert "run-stale" not in listed


class TestModelTierEscalation:
    def test_tier_chain_defaults_to_primary(self, monkeypatch):
        monkeypatch.delenv("ORCH_TIER_FAST", raising=False)
        monkeypatch.delenv("ORCH_TIER_PRIMARY", raising=False)
        monkeypatch.delenv("ORCH_TIER_ESCALATION", raising=False)
        args = orch_manager.argparse.Namespace(
            implementer_model="qwen3-coder:30b",
            tier_fast=None, tier_primary=None, tier_escalation=None,
            model=None, allow_escalation=False, max_retries_per_tier=1,
        )
        chain = orch_manager._tier_chain(args)
        assert chain == [("primary", "qwen3-coder:30b")]

    def test_tier_chain_from_env_or_flags(self, monkeypatch):
        monkeypatch.setenv("ORCH_TIER_FAST", "gemma4:12b")
        monkeypatch.setenv("ORCH_TIER_PRIMARY", "qwen3-coder:30b")
        monkeypatch.setenv("ORCH_TIER_ESCALATION", "gpt-5")
        args = orch_manager.argparse.Namespace(
            implementer_model="fallback",
            tier_fast=os.environ.get("ORCH_TIER_FAST"),
            tier_primary=os.environ.get("ORCH_TIER_PRIMARY"),
            tier_escalation=os.environ.get("ORCH_TIER_ESCALATION"),
            model=None, allow_escalation=False, max_retries_per_tier=1,
        )
        chain = orch_manager._tier_chain(args)
        assert chain == [("fast", "gemma4:12b"), ("primary", "qwen3-coder:30b"), ("escalation", "gpt-5")]

    def test_escalation_advances_fast_to_primary_to_escalation(self, monkeypatch):
        monkeypatch.setenv("ORCH_TIER_FAST", "fast-m")
        monkeypatch.setenv("ORCH_TIER_PRIMARY", "primary-m")
        monkeypatch.setenv("ORCH_TIER_ESCALATION", "esc-m")
        args = orch_manager.argparse.Namespace(
            implementer_model="primary-m",
            tier_fast="fast-m", tier_primary="primary-m", tier_escalation="esc-m",
            model=None, allow_escalation=False, max_retries_per_tier=1,
        )
        assert orch_manager._tier_for_attempt(1, args) == ("fast-m", "fast")
        assert orch_manager._tier_for_attempt(2, args) == ("primary-m", "primary")
        assert orch_manager._tier_for_attempt(3, args) == ("esc-m", "escalation")
        # stays on last tier
        assert orch_manager._tier_for_attempt(4, args) == ("esc-m", "escalation")

    def test_max_retries_per_tier(self, monkeypatch):
        args = orch_manager.argparse.Namespace(
            implementer_model="primary-m",
            tier_fast="fast-m", tier_primary="primary-m", tier_escalation="esc-m",
            model=None, allow_escalation=False, max_retries_per_tier=2,
        )
        assert orch_manager._tier_for_attempt(1, args)[0] == "fast-m"
        assert orch_manager._tier_for_attempt(2, args)[0] == "fast-m"
        assert orch_manager._tier_for_attempt(3, args)[0] == "primary-m"
        assert orch_manager._tier_for_attempt(4, args)[0] == "primary-m"
        assert orch_manager._tier_for_attempt(5, args)[0] == "esc-m"

    def test_pinned_model_without_escalation(self, monkeypatch):
        args = orch_manager.argparse.Namespace(
            implementer_model="primary-m",
            tier_fast="fast-m", tier_primary="primary-m", tier_escalation="esc-m",
            model="my-pinned", allow_escalation=False, max_retries_per_tier=1,
        )
        assert orch_manager._tier_for_attempt(1, args) == ("my-pinned", "pinned")
        assert orch_manager._tier_for_attempt(2, args) == ("my-pinned", "pinned")
        assert orch_manager._tier_for_attempt(3, args) == ("my-pinned", "pinned")

    def test_pinned_model_with_escalation(self, monkeypatch):
        args = orch_manager.argparse.Namespace(
            implementer_model="primary-m",
            tier_fast="fast-m", tier_primary="primary-m", tier_escalation="esc-m",
            model="my-pinned", allow_escalation=True, max_retries_per_tier=1,
        )
        m1, t1 = orch_manager._tier_for_attempt(1, args)
        m2, t2 = orch_manager._tier_for_attempt(2, args)
        assert m1 == "my-pinned"
        # escalates beyond pinned into tier chain
        assert m2 in {"fast-m", "primary-m", "esc-m"}
        assert t2 != "pinned"

    def test_escalation_reason_detection(self):
        inspection = {"passed": False, "failures": ["check pytest failed"]}
        reason = orch_manager._escalation_reason("fast", True, "FAILED tests/test_x.py - AssertionError", inspection)
        assert "escalated from fast" in reason
        assert "verification/pytest failure" in reason

        reason2 = orch_manager._escalation_reason("fast", True, "UnboundLocalError: local variable 'x'", {"passed": False, "failures": []})
        assert "syntax/import failure" in reason2

    def test_main_records_tier_and_checkpoint_on_failure(self, tmp_path, monkeypatch):
        """Integration-style: main() writes checkpoint with tier info when run fails."""
        ws = _init_repo(tmp_path)
        prompt = tmp_path / "prompt.md"
        prompt.write_text("Do thing", encoding="utf-8")

        # fake orchestrator run: just exits 0 but we will make check fail
        def fake_run(cmd, cwd=None, **kwargs):
            # simulate orchestrator creating no artifact / no-op
            return subprocess.CompletedProcess(cmd, 0, "", "")
        monkeypatch.setattr(orch_manager.subprocess, "run", fake_run)
        monkeypatch.setattr(orch_manager, "run_check_command", lambda cmd, cwd: (False, "FAILED tests/test_x.py::t - AssertionError: boom\n1 failed"))
        monkeypatch.setattr(orch_manager, "find_latest_run_dir", lambda *a, **k: None)

        rc = orch_manager.main([
            "--workspace", str(ws),
            "--prompt-file", str(prompt),
            "--max-runs", "2",
            "--check-command", "pytest -q",
            "--tier-fast", "fast-m",
            "--tier-primary", "primary-m",
            "--tier-escalation", "esc-m",
            "--max-retries-per-tier", "1",
            "--run-id", "testrun",
            "--no-push",
            "--artifacts-dir", str(tmp_path / "arts"),
        ])
        assert rc == 1

        store = orch_manager.CheckpointStore(ws, tmp_path / "arts", "testrun")
        cps = store.load_all()
        assert len(cps) == 2
        assert cps[0].wave_id == "wave-1"
        assert cps[0].status == "failed"
        assert cps[0].tier == "fast"
        assert cps[0].model_used == "fast-m"
        assert cps[1].wave_id == "wave-2"
        assert cps[1].tier == "primary"
        assert cps[1].model_used == "primary-m"
        assert "escalated from fast" in (cps[1].escalation_reason or "")

    def test_main_resume_from_skips_passed_wave(self, tmp_path, monkeypatch):
        ws = _init_repo(tmp_path)
        prompt = tmp_path / "prompt.md"
        prompt.write_text("Do thing", encoding="utf-8")
        artifacts = tmp_path / "arts"
        run_id = "resume-run"
        store = orch_manager.CheckpointStore(ws, artifacts, run_id)
        head = orch_manager._current_git_sha(ws)
        store.write(orch_manager.WaveCheckpoint(run_id=run_id, wave_id="wave-1", status="passed", git_sha=head, model_used="fast-m", tier="fast"))
        # wave-2 failed previously
        store.write(orch_manager.WaveCheckpoint(run_id=run_id, wave_id="wave-2", status="failed", git_sha=head, model_used="primary-m", tier="primary"))

        calls = []

        def fake_run(cmd, cwd=None, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        def fake_check(cmd, cwd):
            # pass on first (only) attempt
            return True, "1 passed"

        # make inspect_orchestration_run return passed
        monkeypatch.setattr(orch_manager.subprocess, "run", fake_run)
        monkeypatch.setattr(orch_manager, "run_check_command", fake_check)
        fake_run_dir = tmp_path / "fake-run"
        fake_run_dir.mkdir()
        (fake_run_dir / "final-report.json").write_text(json.dumps({
            "overall": "pass", "failures": [], "cycles": [{"git": {"changed_files": ["app.py"]}}]
        }), encoding="utf-8")
        monkeypatch.setattr(orch_manager, "find_latest_run_dir", lambda *a, **k: fake_run_dir)
        monkeypatch.setattr(orch_manager, "commit_and_push", lambda *a, **k: (True, "committed"))

        rc = orch_manager.main([
            "--workspace", str(ws),
            "--prompt-file", str(prompt),
            "--max-runs", "5",
            "--check-command", "pytest -q",
            "--tier-fast", "fast-m",
            "--tier-primary", "primary-m",
            "--tier-escalation", "esc-m",
            "--max-retries-per-tier", "1",
            "--run-id", run_id,
            "--resume-from", "wave-2",
            "--no-push",
            "--artifacts-dir", str(artifacts),
        ])
        assert rc == 0
        # only one orchestrator invocation (wave-2 retried)
        orch_calls = [c for c in calls if isinstance(c, list) and any('orchestrator.py' in str(x) for x in c)]
        assert len(orch_calls) == 1
        # wave-2 should now be passed
        cp2 = store.read("wave-2")
        assert cp2 is not None
        assert cp2.status == "passed"
        # wave-1 untouched
        cp1 = store.read("wave-1")
        assert cp1.status == "passed"

    def test_main_list_checkpoints_exits_zero(self, tmp_path, monkeypatch, capsys):
        ws = _init_repo(tmp_path)
        prompt = tmp_path / "prompt.md"
        prompt.write_text("Do thing", encoding="utf-8")
        store = orch_manager.CheckpointStore(ws, tmp_path / "arts", "lr1")
        store.write(orch_manager.WaveCheckpoint(run_id="lr1", wave_id="wave-1", status="passed"))
        rc = orch_manager.main([
            "--workspace", str(ws),
            "--prompt-file", str(prompt),
            "--list-checkpoints",
            "--artifacts-dir", str(tmp_path / "arts"),
        ])
        assert rc == 0
        out = capsys.readouterr().out
        assert "lr1" in out
        assert "wave-1=passed" in out
