"""
Unit tests for the git / GitHub PR agent tools: ``git_create_branch``,
``git_commit_verified``, ``gh_create_pr``.

``agent_handler._run_subprocess`` is mocked, so no real git or gh commands run.
"""

import subprocess
from unittest.mock import patch

import pytest


def _cp(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=args, returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestGitCreateBranch:
    def test_valid_branch_runs_checkout(self, mock_subprocess):
        from agent_handler import git_create_branch

        mock_subprocess.return_value = _cp(
            ["git", "checkout", "-b", "feature/x-1.2_3"],
            stdout="Switched to a new branch 'feature/x-1.2_3'\n",
        )
        result = git_create_branch.invoke({"branch_name": "feature/x-1.2_3"})
        assert "Switched to a new branch" in result
        assert mock_subprocess.call_args[0][0] == [
            "git",
            "checkout",
            "-b",
            "feature/x-1.2_3",
        ]

    def test_uses_workspace_cwd(self, mock_subprocess, tmp_path, monkeypatch):
        import agent_handler

        monkeypatch.setattr(agent_handler, "AGENT_WORKSPACE", tmp_path)
        mock_subprocess.return_value = _cp(
            ["git", "checkout", "-b", "dev"], stdout="Switched to a new branch 'dev'\n"
        )
        agent_handler.git_create_branch.invoke({"branch_name": "dev"})
        assert mock_subprocess.call_args[1]["cwd"] == str(tmp_path)

    @pytest.mark.parametrize(
        "bad",
        ["", "bad name", "feat;rm", "feat b", "feat!", "feat~1", "feat^2", "*", "a\\b"],
    )
    def test_invalid_branch_names_rejected(self, mock_subprocess, bad):
        from agent_handler import git_create_branch

        result = git_create_branch.invoke({"branch_name": bad})
        assert "invalid branch name" in result
        mock_subprocess.assert_not_called()

    def test_failure_returns_stderr(self, mock_subprocess):
        from agent_handler import git_create_branch

        mock_subprocess.return_value = _cp(
            ["git", "checkout", "-b", "dup"],
            returncode=1,
            stderr="fatal: a branch named 'dup' already exists",
        )
        result = git_create_branch.invoke({"branch_name": "dup"})
        assert "error" in result.lower()
        assert "already exists" in result

    def test_timeout(self, mock_subprocess):
        from agent_handler import git_create_branch

        mock_subprocess.side_effect = subprocess.TimeoutExpired(
            cmd=["git", "checkout", "-b", "slow"], timeout=30
        )
        result = git_create_branch.invoke({"branch_name": "slow"})
        assert "timed out" in result.lower()


class TestGitCommitVerified:
    def test_stages_non_secret_files_and_commits(self, mock_subprocess):
        from agent_handler import git_commit_verified

        calls = []

        def fake(args, **kwargs):
            calls.append(list(args))
            if args[1] == "status":
                return _cp(
                    args,
                    stdout=" M app.py\n?? notes.md\n?? .env\n?? secrets/api.key\n",
                )
            if args[1] == "add":
                return _cp(args)
            return _cp(
                args,
                stdout="[main 1234abc] my message\n 2 files changed, 5 insertions(+)\n",
            )

        mock_subprocess.side_effect = fake
        result = git_commit_verified.invoke({"message": "my message"})

        add_call = next(c for c in calls if c[1] == "add")
        assert add_call == ["git", "add", "--", "app.py", "notes.md"]
        assert ".env" not in add_call
        commit_call = next(c for c in calls if c[1] == "commit")
        assert commit_call == ["git", "commit", "-m", "my message"]
        assert "my message" in result
        assert "skipped secret files" in result
        assert ".env" in result

    def test_clean_tree_skips_commit(self, mock_subprocess):
        from agent_handler import git_commit_verified

        mock_subprocess.return_value = _cp(
            ["git", "status", "--porcelain"], stdout=""
        )
        result = git_commit_verified.invoke({"message": "noop"})
        assert "nothing to commit" in result
        assert mock_subprocess.call_count == 1
        assert mock_subprocess.call_args[0][0] == ["git", "status", "--porcelain"]

    def test_only_secret_files_skips_commit(self, mock_subprocess):
        from agent_handler import git_commit_verified

        mock_subprocess.return_value = _cp(
            ["git", "status", "--porcelain"], stdout="?? .env\n?? server.pem\n"
        )
        result = git_commit_verified.invoke({"message": "secrets only"})
        assert "nothing to commit" in result
        assert ".env" in result
        assert mock_subprocess.call_count == 1

    def test_empty_message_rejected(self, mock_subprocess):
        from agent_handler import git_commit_verified

        result = git_commit_verified.invoke({"message": "   "})
        assert "message is required" in result
        mock_subprocess.assert_not_called()

    def test_commit_failure_reports_error(self, mock_subprocess):
        from agent_handler import git_commit_verified

        def fake(args, **kwargs):
            if args[1] == "status":
                return _cp(args, stdout=" M app.py\n")
            if args[1] == "add":
                return _cp(args)
            return _cp(
                args, returncode=1, stderr="Please tell me who you are (git config)"
            )

        mock_subprocess.side_effect = fake
        result = git_commit_verified.invoke({"message": "who am i"})
        assert "error" in result.lower()
        assert "who you are" in result

    def test_status_failure_reports_error(self, mock_subprocess):
        from agent_handler import git_commit_verified

        mock_subprocess.return_value = _cp(
            ["git", "status", "--porcelain"],
            returncode=128,
            stderr="fatal: not a git repository",
        )
        result = git_commit_verified.invoke({"message": "x"})
        assert "git status failed" in result
        assert "not a git repository" in result


class TestGhCreatePr:
    def test_missing_gh_binary_errors_without_subprocess(self, mock_subprocess):
        from agent_handler import gh_create_pr

        with patch("agent_handler.shutil.which", return_value=None):
            result = gh_create_pr.invoke({"title": "T", "body": "B"})
        assert "not found on PATH" in result
        mock_subprocess.assert_not_called()

    def test_returns_pr_url(self, mock_subprocess):
        from agent_handler import gh_create_pr

        with patch("agent_handler.shutil.which", return_value="/usr/bin/gh"):
            mock_subprocess.return_value = _cp(
                ["gh"], stdout="https://github.com/owner/repo/pull/7\n"
            )
            result = gh_create_pr.invoke(
                {"title": "My PR", "body": "Details", "base": "develop"}
            )
        assert mock_subprocess.call_args[0][0] == [
            "gh",
            "pr",
            "create",
            "--title",
            "My PR",
            "--body",
            "Details",
            "--base",
            "develop",
        ]
        assert "https://github.com/owner/repo/pull/7" in result

    def test_base_defaults_to_main(self, mock_subprocess):
        from agent_handler import gh_create_pr

        with patch("agent_handler.shutil.which", return_value="/usr/bin/gh"):
            mock_subprocess.return_value = _cp(
                ["gh"], stdout="https://github.com/owner/repo/pull/8"
            )
            gh_create_pr.invoke({"title": "T", "body": "B"})
        args = mock_subprocess.call_args[0][0]
        assert args[args.index("--base") + 1] == "main"

    def test_gh_failure_reports_stderr(self, mock_subprocess):
        from agent_handler import gh_create_pr

        with patch("agent_handler.shutil.which", return_value="/usr/bin/gh"):
            mock_subprocess.return_value = _cp(
                ["gh"],
                returncode=1,
                stderr="nothing to push (no commits ahead of base)",
            )
            result = gh_create_pr.invoke({"title": "T", "body": "B"})
        assert "error" in result.lower()
        assert "no commits ahead" in result

    def test_uses_workspace_cwd(self, mock_subprocess, tmp_path, monkeypatch):
        import agent_handler

        monkeypatch.setattr(agent_handler, "AGENT_WORKSPACE", tmp_path)
        with patch("agent_handler.shutil.which", return_value="/usr/bin/gh"):
            mock_subprocess.return_value = _cp(
                ["gh"], stdout="https://github.com/owner/repo/pull/9"
            )
            agent_handler.gh_create_pr.invoke({"title": "T", "body": "B"})
        assert mock_subprocess.call_args[1]["cwd"] == str(tmp_path)


class TestRegistration:
    def test_tools_registered(self):
        import agent_handler

        names = {t.name for t in agent_handler.ALL_TOOLS}
        assert {"git_create_branch", "git_commit_verified", "gh_create_pr"} <= names
        for name in ("git_create_branch", "git_commit_verified", "gh_create_pr"):
            assert name in agent_handler.TOOL_DESCRIPTIONS

    def test_hitl_interrupt_list(self):
        import agent_handler

        if agent_handler.HumanInTheLoopMiddleware is None:
            pytest.skip("langchain middleware unavailable")
        # build_agent wires the interrupt_on dict; assert via source inspection
        # to avoid constructing a live LLM client here.
        import inspect

        src = inspect.getsource(agent_handler.build_agent)
        assert '"git_commit_verified"' in src
        assert '"gh_create_pr"' in src
