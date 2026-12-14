#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def clean_backups(workspace: Path, keep_files: set[Path] | None = None) -> None:
    keep = {p.resolve() for p in (keep_files or set())}
    for pattern in ("*.bak*", "*~", "_diag.cjs"):
        for p in workspace.rglob(pattern):
            resolved = p.resolve()
            if ".git" not in p.parts and p.is_file() and resolved not in keep:
                p.unlink(missing_ok=True)


def run_check_command(check_cmd: str, workspace: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        check_cmd,
        cwd=str(workspace),
        shell=True,
        text=True,
        capture_output=True,
    )
    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, combined


def current_branch(workspace: Path) -> str:
    proc = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], workspace)
    branch = (proc.stdout or "").strip()
    return branch if proc.returncode == 0 and branch and branch != "HEAD" else "main"


def has_uncommitted_changes(workspace: Path) -> bool:
    proc = run_cmd(["git", "status", "--porcelain"], workspace)
    return proc.returncode == 0 and bool((proc.stdout or "").strip())


def commit_and_push(
    workspace: Path,
    message: str,
    push: bool = True,
    branch: str | None = None,
) -> tuple[bool, str]:
    if not has_uncommitted_changes(workspace):
        return True, "No workspace changes to commit."

    add_proc = run_cmd(["git", "add", "-A"], workspace)
    if add_proc.returncode != 0:
        return False, f"git add failed: {(add_proc.stderr or add_proc.stdout).strip()}"

    commit_proc = run_cmd(["git", "commit", "-m", message], workspace)
    if commit_proc.returncode != 0:
        detail = (commit_proc.stderr or commit_proc.stdout).strip()
        return False, f"git commit failed: {detail}"

    commit_summary = (commit_proc.stdout or "").splitlines()[0] if commit_proc.stdout else message
    if not push:
        return True, f"Committed locally (--no-push): {commit_summary}"

    target_branch = branch or current_branch(workspace)
    push_proc = run_cmd(["git", "push", "origin", target_branch], workspace)
    if push_proc.returncode != 0:
        detail = (push_proc.stderr or push_proc.stdout).strip()
        return False, f"Committed ({commit_summary}), but git push failed: {detail}"

    return True, f"Committed and pushed to origin/{target_branch}: {commit_summary}"


def find_latest_run_dir(artifacts_dir: Path, since_ts: float | None = None) -> Path | None:
    if not artifacts_dir.is_dir():
        return None
    candidates = [p for p in artifacts_dir.iterdir() if p.is_dir()]
    if since_ts is not None:
        recent = [p for p in candidates if p.stat().st_mtime >= since_ts - 2.0]
        if recent:
            candidates = recent
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime)


def inspect_orchestration_run(run_dir: Path | None) -> dict[str, Any]:
    if run_dir is None or not run_dir.is_dir():
        return {
            "run_id": "",
            "overall": "missing",
            "passed": False,
            "failures": ["No orchestration artifact directory found."],
            "changed_files": [],
            "report_path": "",
        }

    final_report_path = run_dir / "final-report.json"
    if final_report_path.is_file():
        try:
            data = json.loads(final_report_path.read_text(encoding="utf-8"))
            overall = str(data.get("overall") or "fail").lower()
            failures = [str(x) for x in (data.get("failures") or [])]
            cycles = data.get("cycles") or []
            last_cycle = cycles[-1] if cycles and isinstance(cycles[-1], dict) else {}
            changed_files = list((last_cycle.get("git") or {}).get("changed_files") or [])
            return {
                "run_id": run_dir.name,
                "overall": overall,
                "passed": overall == "pass",
                "failures": failures,
                "changed_files": changed_files,
                "report_path": str(final_report_path),
            }
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "run_id": run_dir.name,
                "overall": "corrupt",
                "passed": False,
                "failures": [f"Failed to parse {final_report_path}: {exc}"],
                "changed_files": [],
                "report_path": str(final_report_path),
            }

    cycle_reports = sorted((run_dir / "cycles").glob("cycle-*/cycle-report.json"))
    if cycle_reports:
        latest_cycle_path = cycle_reports[-1]
        try:
            cdata = json.loads(latest_cycle_path.read_text(encoding="utf-8"))
            gate = cdata.get("gate") or {}
            passed = bool(gate.get("passed", False))
            failures = [str(x) for x in (gate.get("failures") or [])]
            changed_files = list((cdata.get("git") or {}).get("changed_files") or [])
            return {
                "run_id": run_dir.name,
                "overall": "pass" if passed else "fail",
                "passed": passed,
                "failures": failures,
                "changed_files": changed_files,
                "report_path": str(latest_cycle_path),
            }
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "run_id": run_dir.name,
                "overall": "corrupt",
                "passed": False,
                "failures": [f"Failed to parse {latest_cycle_path}: {exc}"],
                "changed_files": [],
                "report_path": str(latest_cycle_path),
            }

    return {
        "run_id": run_dir.name,
        "overall": "incomplete",
        "passed": False,
        "failures": [f"Orchestration run {run_dir.name} exited before writing cycle-report.json."],
        "changed_files": [],
        "report_path": str(run_dir),
    }


def write_retry_prompt(
    base_prompt_text: str,
    retry_prompt_path: Path,
    attempt: int,
    inspection: dict[str, Any],
    check_output: str,
    workspace: Path,
) -> Path:
    stat_proc = run_cmd(["git", "status", "--short"], workspace)
    git_status_summary = (stat_proc.stdout or "").strip() or "(clean)"

    failure_lines = "\n".join(f"- {item}" for item in (inspection.get("failures") or []))
    if not failure_lines:
        failure_lines = "- Check command failed or required changes were incomplete."

    clipped_check = check_output[-3000:] if len(check_output) > 3000 else check_output
    safe_check = (clipped_check or "(no check output)").replace("```", "'''")

    retry_text = (
        f"# Retry Pass {attempt} (Previous Run: {inspection.get('run_id') or 'unknown'})\n\n"
        "Address the unresolved failures below while preserving all working code and keeping tests intact.\n\n"
        f"## Unresolved Gate / Orchestration Issues\n{failure_lines}\n\n"
        f"## Current Git Status\n{git_status_summary}\n\n"
        f"## Latest Check Output\n{safe_check}\n\n"
        f"## Original Prompt\n{base_prompt_text.strip()}\n"
    )
    retry_prompt_path.parent.mkdir(parents=True, exist_ok=True)
    retry_prompt_path.write_text(retry_text, encoding="utf-8")
    return retry_prompt_path


def build_orchestrator_cmd(
    args: argparse.Namespace,
    workspace: Path,
    active_prompt_file: Path,
) -> list[str]:
    cmd = [
        args.python_bin,
        args.orchestrator_script,
        "--workspace",
        str(workspace),
        "--prompt-file",
        str(active_prompt_file),
        "--base-url",
        args.base_url,
        "--api-key",
        args.api_key,
        "--implementer-model",
        args.implementer_model,
        "--verifier-model",
        args.verifier_model,
        "--check-command",
        args.check_command,
        "--implementer-max-steps",
        str(args.implementer_max_steps),
        "--verifier-max-steps",
        str(args.verifier_max_steps),
        "--ctx-limit",
        str(args.ctx_limit),
        "--artifacts-dir",
        args.artifacts_dir,
        "--no-tts-live",
        "--no-tts-announce",
        "--allow-dirty",
        "--allow-running",
    ]
    if args.use_opencode:
        cmd.append("--use-opencode")
        if args.opencode_model:
            cmd.extend(["--opencode-model", args.opencode_model])
    return cmd


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Autonomous inspect -> commit/push -> retry loop around orchestrator.py"
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--check-command", default="npm test")
    parser.add_argument("--max-runs", type=int, default=5)
    parser.add_argument("--implementer-max-steps", type=int, default=40)
    parser.add_argument("--verifier-max-steps", type=int, default=8)
    parser.add_argument("--ctx-limit", type=int, default=24576)
    parser.add_argument("--base-url", default="[http://127.0.0.1:18788/v1](http://127.0.0.1:18788/v1)")
    parser.add_argument("--api-key", default="local")
    parser.add_argument("--implementer-model", default="qwen3.8-flash-next-iq3_s")
    parser.add_argument("--verifier-model", default="qwen3.8-flash-next-iq3_s")
    parser.add_argument("--orchestrator-script", default="/home/steve/dev/ContextCut-PRO/orchestrator.py")
    parser.add_argument("--python-bin", default="/home/steve/contextcut/venv/bin/python")
    parser.add_argument("--artifacts-dir", default=str(Path.home() / ".contextcut" / "orchestrations"))
    parser.add_argument("--use-opencode", action="store_true", help="Route orchestrator agents through OpenCode")
    parser.add_argument("--opencode-model", default=None, help="Optional provider/model for OpenCode")
    parser.add_argument("--no-push", action="store_true", help="Commit locally without pushing to origin")
    parser.add_argument("--branch", default=None, help="Target git branch for push (defaults to current branch)")
    parser.add_argument("--commit-prefix", default="chore(orch)", help="Commit message prefix")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    original_prompt_path = Path(args.prompt_file).resolve()
    artifacts_dir = Path(args.artifacts_dir).expanduser().resolve()
    base_prompt_text = original_prompt_path.read_text(encoding="utf-8")
    state_dir = artifacts_dir / "_manager_state" / workspace.name
    retry_prompt_path = state_dir / "retry-prompt.md"

    active_prompt_path = original_prompt_path
    last_check_output = ""

    for attempt in range(1, args.max_runs + 1):
        print(f"\n=== orch_manager attempt {attempt}/{args.max_runs} ({workspace.name}) ===")
        clean_backups(workspace, keep_files={retry_prompt_path})

        started_ts = datetime.now().timestamp()
        cmd = build_orchestrator_cmd(args, workspace, active_prompt_path)
        subprocess.run(cmd, cwd=str(workspace))
        clean_backups(workspace, keep_files={retry_prompt_path})

        latest_run = find_latest_run_dir(artifacts_dir, since_ts=started_ts)
        info = inspect_orchestration_run(latest_run)
        print(
            f"[inspect] run_id={info['run_id'] or 'none'} overall={info['overall']} "
            f"failures={len(info['failures'])}"
        )
        for err in info["failures"]:
            print(f"  - {err}")

        checks_ok, check_output = run_check_command(args.check_command, workspace)
        last_check_output = check_output
        print(f"[check] `{args.check_command}` -> {'PASS' if checks_ok else 'FAIL'}")

        if info["passed"] and checks_ok:
            msg = f"{args.commit_prefix}: {workspace.name} run {info['run_id'] or f'attempt-{attempt}'}"
            git_ok, git_msg = commit_and_push(
                workspace,
                message=msg,
                push=not args.no_push,
                branch=args.branch,
            )
            print(f"[git] {git_msg}")
            if git_ok:
                return 0
            print("[git] Commit/push failed; preparing retry with git diagnostic.")
            info["failures"] = [*info["failures"], git_msg]

        if attempt < args.max_runs:
            active_prompt_path = write_retry_prompt(
                base_prompt_text=base_prompt_text,
                retry_prompt_path=retry_prompt_path,
                attempt=attempt + 1,
                inspection=info,
                check_output=last_check_output,
                workspace=workspace,
            )
            print(f"[retry] Wrote focused follow-up prompt -> {active_prompt_path}")

    print(f"Reached max-runs ({args.max_runs}) without a clean verified pass & push.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
