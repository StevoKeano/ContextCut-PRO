"""
Unit tests for the parallel implementer path in orchestrator.py:
worktree creation, patch merging, conflict failure handling, and cleanup.

These use REAL git repos in tmp dirs (git is a hard dependency of the
orchestrator) but monkeypatch ``run_agent`` so no LLM runs.
"""

import subprocess
from pathlib import Path

import pytest

import orchestrator
from orchestrator import (
    CheckResult,
    gate_checks,
    merge_parallel_results,
    plan_subtasks,
    run_parallel_implementers,
)

MULTI_MANDATE_PROMPT = """TASK:
1. Build the login page in auth.py.
2. Build the dashboard in dashboard.py.
3. Add CSV export in export.py.
4. Add a settings panel in settings.py.
"""


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True
    )


@pytest.fixture
def repo(tmp_path):
    git = lambda *a: _git(tmp_path, *a)
    git("init", "-q", "-b", "main")
    (tmp_path / "app.py").write_text('x = 1\nprint(x)\n')
    (tmp_path / "README.md").write_text("# app\n")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    git("add", "-A")
    git("commit", "-qm", "baseline")
    return tmp_path


def _run_parallel(repo: Path, artifact: Path, monkeypatch, worker, subtasks=None):
    monkeypatch.setattr(orchestrator, "run_agent", worker)
    return run_parallel_implementers(
        subtasks or ["do A", "do B"],
        workspace=repo,
        artifact_dir=artifact,
        baseline=None,
        model=None,
        base_url=None,
        api_key=None,
        max_steps=10,
        timeout=60,
        reasoning="none",
        max_tokens=100,
        ctx_limit=1000,
        progress=lambda message: None,
    )


def _done_worker(prompt: str, *, workspace: Path, **kwargs) -> dict:
    marker = "a" if "do A" in prompt else "b"
    Path(workspace, f"mod_{marker}.py").write_text(f"# from worker {marker}\n")
    return {
        "status": "done",
        "run_id": f"run-{marker}",
        "steps": 3,
        "output": f"worker {marker} finished",
        "log_path": "",
    }


class TestPlanSubtasks:
    def test_default_single_worker_returns_original(self):
        assert plan_subtasks(MULTI_MANDATE_PROMPT) == [MULTI_MANDATE_PROMPT]

    def test_fewer_than_two_mandates_not_split(self):
        prompt = "TASK:\n1. Only one mandate here.\n"
        assert plan_subtasks(prompt, 4) == [prompt]

    def test_splits_multi_mandate_prompt(self):
        subtasks = plan_subtasks(MULTI_MANDATE_PROMPT, 2)
        assert len(subtasks) == 2
        assert "login page" in subtasks[0]
        assert "CSV export" in subtasks[0]
        assert "dashboard" in subtasks[1]
        assert "settings panel" in subtasks[1]
        for subtask in subtasks:
            assert "Work ONLY on the assigned subset" in subtask
            assert "FULL TASK CONTEXT" in subtask

    def test_worker_cap_limits_groups(self):
        assert len(plan_subtasks(MULTI_MANDATE_PROMPT, 3)) == 3
        assert len(plan_subtasks(MULTI_MANDATE_PROMPT, 8)) == 4


class TestWorktreeCreation:
    def test_each_worker_gets_own_worktree(self, repo, tmp_path, monkeypatch):
        seen: list[str] = []

        def worker(prompt: str, *, workspace: Path, **kwargs) -> dict:
            seen.append(str(workspace))
            return _done_worker(prompt, workspace=workspace, **kwargs)

        _run_parallel(repo, tmp_path / "art", monkeypatch, worker)
        assert len(seen) == 2
        assert len(set(seen)) == 2
        for path in seen:
            assert path != str(repo)
            assert (tmp_path / "art" / "worktrees").name in path
        patches = sorted((tmp_path / "art" / "worktrees").glob("*.patch"))
        assert len(patches) == 2

    def test_worker_without_changes_produces_empty_patch(self, repo, tmp_path,
                                                         monkeypatch):
        def worker(prompt: str, *, workspace: Path, **kwargs) -> dict:
            return {
                "status": "done", "run_id": "r", "steps": 1,
                "output": "nothing", "log_path": "",
            }

        results, checks = _run_parallel(repo, tmp_path / "art", monkeypatch, worker)
        for patch in (tmp_path / "art" / "worktrees").glob("*.patch"):
            assert patch.read_text() == ""
        merge = next(c for c in checks if c.name == "worktree_merge")
        assert merge.passed is True
        assert "applied 0/2" in merge.stdout


class TestPatchMerging:
    def test_disjoint_changes_merge_into_main_workspace(self, repo, tmp_path,
                                                        monkeypatch):
        results, checks = _run_parallel(
            repo, tmp_path / "art", monkeypatch, _done_worker
        )
        assert (repo / "mod_a.py").is_file()
        assert (repo / "mod_b.py").is_file()
        names = [check.name for check in checks]
        assert names == ["parallel_worker_1", "parallel_worker_2", "worktree_merge"]
        assert all(check.passed for check in checks)
        merged = merge_parallel_results(results, checks)
        assert merged["status"] == "done"
        assert merged["steps"] == 6
        assert gate_checks(checks).passed is True

    def test_worker_failure_fails_gate(self, repo, tmp_path, monkeypatch):
        def worker(prompt: str, *, workspace: Path, **kwargs) -> dict:
            if "do A" in prompt:
                raise RuntimeError("agent crashed")
            return _done_worker(prompt, workspace=workspace, **kwargs)

        results, checks = _run_parallel(repo, tmp_path / "art", monkeypatch, worker)
        worker1 = next(c for c in checks if c.name == "parallel_worker_1")
        assert worker1.passed is False
        assert "agent crashed" in worker1.error or "error" in worker1.error
        assert merge_parallel_results(results, checks)["status"] == "incomplete"
        assert gate_checks(checks).passed is False


class TestConflictHandling:
    def test_conflicting_patches_record_failed_worktree_merge(self, repo,
                                                              tmp_path, monkeypatch):
        def worker(prompt: str, *, workspace: Path, **kwargs) -> dict:
            (Path(workspace) / "app.py").write_text(
                'x = "from-A"\nprint(x)\n' if "do A" in prompt
                else 'x = "from-B"\nprint(x)\n'
            )
            return _done_worker(prompt, workspace=workspace, **kwargs)

        results, checks = _run_parallel(repo, tmp_path / "art", monkeypatch, worker)
        merge = next(c for c in checks if c.name == "worktree_merge")
        assert merge.passed is False
        assert "patch conflict" in merge.error
        gate = gate_checks(checks)
        assert gate.passed is False
        assert any("worktree_merge" in failure for failure in gate.failures)
        # the first patch still landed; exactly one of the two values is present
        content = (repo / "app.py").read_text()
        assert ('"from-A"' in content) ^ ('"from-B"' in content)
        assert merge_parallel_results(results, checks)["status"] == "incomplete"


class TestCleanup:
    def test_worktrees_removed_after_run(self, repo, tmp_path, monkeypatch):
        _run_parallel(repo, tmp_path / "art", monkeypatch, _done_worker)
        for name in ("worker-1", "worker-2"):
            assert not (tmp_path / "art" / "worktrees" / name).exists()
        listing = _git(repo, "worktree", "list")
        worktree_lines = [line for line in listing.stdout.splitlines() if line]
        assert len(worktree_lines) == 1
        assert "worktrees/worker-" not in listing.stdout

    def test_worktrees_removed_even_on_worker_crash(self, repo, tmp_path,
                                                    monkeypatch):
        def worker(prompt: str, *, workspace: Path, **kwargs) -> dict:
            raise RuntimeError("boom")

        _run_parallel(repo, tmp_path / "art", monkeypatch, worker)
        assert not (tmp_path / "art" / "worktrees" / "worker-1").exists()
        assert not (tmp_path / "art" / "worktrees" / "worker-2").exists()

    def test_non_git_workspace_fails_closed(self, tmp_path, monkeypatch):
        plain = tmp_path / "plain"
        plain.mkdir()
        results, checks = _run_parallel(
            plain, tmp_path / "art", monkeypatch, _done_worker
        )
        assert results == []
        assert len(checks) == 1
        assert checks[0].name == "worktree_merge"
        assert checks[0].passed is False


class TestCliFlag:
    def test_default_and_parse(self):
        parser = orchestrator.build_parser()
        assert parser.parse_args(["--workspace", "/x"]).parallel_workers == 1
        assert parser.parse_args(
            ["--workspace", "/x", "--parallel-workers", "3"]
        ).parallel_workers == 3

    @pytest.mark.parametrize("value", ["0", "-1", "5"])
    def test_out_of_range_rejected(self, repo, value, capsys):
        with pytest.raises(SystemExit) as exc:
            orchestrator.main(
                ["--workspace", str(repo), "--prompt", "hello",
                 "--parallel-workers", value]
            )
        assert exc.value.code == 2

    def test_dry_run_reports_value(self, repo, capsys):
        assert orchestrator.main(
            ["--workspace", str(repo), "--prompt", "hello",
             "--parallel-workers", "2", "--dry-run"]
        ) == 0
        import json

        payload = json.loads(capsys.readouterr().out)
        assert payload["parallel_workers"] == 2
