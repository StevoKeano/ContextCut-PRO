#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import re
import shutil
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


_FAILED_RE = re.compile(r"^FAILED\s+(\S+)\s+-\s+(\w+(?:::\w+)*):\s*(.+)$", re.MULTILINE)
_TRACE_FILE_RE = re.compile(r'^(?:>?\s*)File "([^"]+)", line (\d+), in .+$', re.MULTILINE)
_ERR_LINE_RE = re.compile(r"^([A-Za-z_][\w.]*(?:Error|Exception)):\s*(.+)$", re.MULTILINE)
_SIG_RE = re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\(([^)]*)\)", re.MULTILINE)


def parse_failed_tests(output: str) -> list[dict[str, str]]:
    failures: list[dict[str, str]] = []
    for m in _FAILED_RE.finditer(output or ""):
        nodeid, exc_type, msg = m.group(1), m.group(2), m.group(3).strip()
        test_file = nodeid.split("::", 1)[0]
        # find nearest traceback frame in same test file
        frame_file, frame_line = "", ""
        for fm in _TRACE_FILE_RE.finditer(output):
            fpath, ln = fm.group(1), fm.group(2)
            if test_file and (fpath.endswith(test_file) or test_file.endswith(Path(fpath).name)):
                frame_file, frame_line = fpath, ln
        if not frame_file:
            frames = list(_TRACE_FILE_RE.finditer(output))
            if frames:
                frame_file, frame_line = frames[-1].group(1), frames[-1].group(2)
        failures.append({
            "nodeid": nodeid,
            "exception": exc_type,
            "message": msg,
            "test_file": test_file,
            "file": frame_file,
            "line": frame_line,
        })
    return failures


def parse_error_locations(output: str) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for m in _ERR_LINE_RE.finditer(output or ""):
        exc, msg = m.group(1), m.group(2).strip()
        if exc not in {"UnboundLocalError", "ImportError", "NameError", "ModuleNotFoundError"}:
            continue
        # find the traceback frame closest before this error
        err_pos = m.start()
        frame_file, frame_line = "", ""
        for fm in _TRACE_FILE_RE.finditer(output[:err_pos]):
            frame_file, frame_line = fm.group(1), fm.group(2)
        out.append({"exception": exc, "message": msg, "file": frame_file, "line": frame_line})
    # dedupe preserving order
    seen: set[tuple[str, str, str]] = set()
    uniq = []
    for item in out:
        key = (item["exception"], item["file"], item["line"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(item)
    return uniq


def extract_signature_drifts(workspace: Path, failures: list[dict[str, str]]) -> list[str]:
    diff_proc = run_cmd(["git", "diff", "--unified=3", "--", "*.py"], workspace)
    diff = diff_proc.stdout or ""
    if not diff:
        return []
    changed_funcs: list[tuple[str, str, str]] = []  # (name, old_sig, new_sig)
    # collect removed/added defs
    removed: dict[str, str] = {}
    added: dict[str, str] = {}
    for line in diff.splitlines():
        if line.startswith("---") or line.startswith("+++"):
            continue
        if line.startswith("-"):
            m = _SIG_RE.match(line[1:])
            if m:
                removed[m.group(1)] = m.group(2).strip()
        elif line.startswith("+"):
            m = _SIG_RE.match(line[1:])
            if m:
                added[m.group(1)] = m.group(2).strip()
    for name, new_sig in added.items():
        old_sig = removed.get(name)
        if old_sig is not None and old_sig != new_sig:
            changed_funcs.append((name, old_sig, new_sig))
    if not changed_funcs:
        return []

    warnings: list[str] = []
    failing_test_files = {f["test_file"] for f in failures if f.get("test_file", "").startswith("tests/")}
    for name, old_sig, new_sig in changed_funcs:
        call_sites: list[str] = []
        for tf in sorted(failing_test_files):
            tp = workspace / tf
            if not tp.is_file():
                continue
            try:
                text = tp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for i, line in enumerate(text.splitlines(), 1):
                if re.search(rf"\b{name}\s*\(", line):
                    call_sites.append(f"{tf}:{i}")
                    if len(call_sites) >= 5:
                        break
            if len(call_sites) >= 5:
                break
        target = ", ".join(call_sites) if call_sites else "failing tests"
        warnings.append(
            f"SIGNATURE MISMATCH RISK: {name}({old_sig}) -> {name}({new_sig}) changed in git diff; "
            f"preserve existing positional parameter order for callers in {target}."
        )
    return warnings


def build_failure_triage_packet(
    inspection: dict[str, Any],
    check_output: str,
    workspace: Path,
) -> str:
    failures = parse_failed_tests(check_output)
    errors = parse_error_locations(check_output)
    lines: list[str] = ["## Failure Triage Packet (deterministic)"]

    if failures:
        lines.append("### Exact Pytest Failures")
        for f in failures[:12]:
            loc = f"{f['file']}:{f['line']}" if f.get("file") and f.get("line") else (f.get("file") or "unknown-location")
            lines.append(f"- FAILED {f['nodeid']} - {f['exception']}: {f['message']} (top frame: {loc})")
    else:
        lines.append("### Exact Pytest Failures")
        lines.append("- (none parsed from check output)")

    root_causes = [e for e in errors if e["exception"] in {"UnboundLocalError", "ImportError", "NameError", "ModuleNotFoundError"}]
    if root_causes:
        lines.append("### Root Cause Hints")
        for e in root_causes[:8]:
            loc = f"{e['file']}:{e['line']}" if e.get("file") and e.get("line") else "unknown-location"
            if e["exception"] in {"UnboundLocalError", "NameError"}:
                lines.append(
                    f"- ROOT CAUSE DETECTED: {loc} raises {e['exception']}: {e['message']}. "
                    f"Move the import/definition above line {e['line'] or 'the failing line'} or fix scope ordering."
                )
            else:
                lines.append(f"- ROOT CAUSE DETECTED: {loc} raises {e['exception']}: {e['message']}. Fix import path/order or missing dependency.")

    sig_warnings = extract_signature_drifts(workspace, failures)
    if sig_warnings:
        lines.append("### Signature Drift")
        for w in sig_warnings[:8]:
            lines.append(f"- {w}")

    # zero-change escalation
    insp_failures = inspection.get("failures") or []
    zero_change = any("implementer_changed_workspace" in str(f) or "changed 0 files" in str(f).lower() for f in insp_failures)
    if not zero_change:
        # also detect from changed_files
        changed = inspection.get("changed_files") or []
        overall = str(inspection.get("overall") or "")
        if not changed and overall in {"fail", "incomplete", "error"}:
            # heuristic: no changed files reported
            zero_change = True
    if zero_change:
        lines.append("### Zero-Change Escalation")
        lines.append("- ZERO-CHANGE DETECTED: previous attempt modified 0 files. Skip exploratory preamble and edit the target file within your first 3 steps.")

    return "\n".join(lines)


def current_branch(workspace: Path) -> str:
    proc = run_cmd(["git", "rev-parse", "--abbrev-ref", "HEAD"], workspace)
    branch = (proc.stdout or "").strip()
    return branch if proc.returncode == 0 and branch and branch != "HEAD" else "main"


def has_uncommitted_changes(workspace: Path) -> bool:
    proc = run_cmd(["git", "status", "--porcelain"], workspace)
    return proc.returncode == 0 and bool((proc.stdout or "").strip())


def ensure_workspace_hygiene(workspace: Path) -> None:
    git_dir = workspace / ".git"
    if not git_dir.exists():
        return
    # Ensure .orchestrator is ignored
    gi = workspace / ".gitignore"
    try:
        content = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    except OSError:
        content = ""
    if ".orchestrator/" not in content.splitlines() and ".orchestrator" not in content.splitlines():
        with gi.open("a", encoding="utf-8") as fh:
            if content and not content.endswith("\n"):
                fh.write("\n")
            fh.write(".orchestrator/\n")
    # Remove stale scratch artifacts but preserve other .orchestrator tracking
    scratch = workspace / ".orchestrator" / "scratch"
    if scratch.exists():
        shutil.rmtree(scratch, ignore_errors=True)
    ensure_conftest_isolation(workspace)


def ensure_conftest_isolation(workspace: Path) -> str | None:
    """Ensure tests/conftest.py resets process-wide session state between tests."""
    conftest = workspace / "tests" / "conftest.py"
    if not conftest.is_file():
        return None
    try:
        text = conftest.read_text(encoding="utf-8")
    except OSError:
        return None
    if "set_active_session_id" not in text:
        return None
    if "set_active_session_id(None)" in text:
        return None
    # Add a safe autouse fixture reset if missing.
    addition = (
        "\n\nimport pytest\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def _reset_active_session_id():\n"
        "    try:\n"
        "        from app import set_active_session_id\n"
        "    except Exception:\n"
        "        yield\n"
        "        return\n"
        "    set_active_session_id(None)\n"
        "    yield\n"
        "    set_active_session_id(None)\n"
    )
    # avoid duplicate pytest import issues crudely
    if "import pytest" in text:
        addition = (
            "\n\n@pytest.fixture(autouse=True)\n"
            "def _reset_active_session_id():\n"
            "    try:\n"
            "        from app import set_active_session_id\n"
            "    except Exception:\n"
            "        yield\n"
            "        return\n"
            "    set_active_session_id(None)\n"
            "    yield\n"
            "    set_active_session_id(None)\n"
        )
    conftest.write_text(text.rstrip() + addition, encoding="utf-8")
    return "patched tests/conftest.py to reset set_active_session_id(None) between tests"


def clean_untracked_temp_artifacts(workspace: Path) -> list[str]:
    proc = run_cmd(["git", "status", "--porcelain"], workspace)
    removed: list[str] = []
    if proc.returncode != 0:
        return removed
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("?? "):
            continue
        rel = line[3:].strip()
        if not rel or "/" in rel.rstrip("/"):
            continue
        p = workspace / rel
        if not p.is_file():
            continue
        name = p.name
        # root-level suspicious binary/temp artifacts (no extension, or common junk) but never source files
        if name in {".orchestrator"}:
            continue
        suspicious = (
            (("." not in name) and name not in {"Makefile", "Dockerfile", "LICENSE", "README"})
            or name.endswith((".db", ".sqlite", ".sqlite3", ".tmp", ".bak"))
        )
        if not suspicious:
            continue
        # avoid deleting obvious project files
        if name.endswith((".py", ".md", ".txt", ".toml", ".json", ".yaml", ".yml", ".cfg", ".ini", ".sh")):
            continue
        try:
            # small heuristic: binary or sqlite header
            data = p.read_bytes()[:32]
            is_binary = b"\x00" in data or data.startswith(b"SQLite format 3")
            is_nameless = "." not in name
            if is_binary or is_nameless or name.endswith((".db", ".sqlite", ".sqlite3", ".tmp")):
                p.unlink(missing_ok=True)
                removed.append(rel)
        except OSError:
            continue
    return removed


def pytest_failure_count(output: str) -> int:
    # count FAILED lines; fallback to summary "N failed"
    fails = len(re.findall(r"^FAILED\s+\S+", output or "", re.MULTILINE))
    if fails:
        return fails
    m = re.search(r"(\d+)\s+failed", output or "")
    return int(m.group(1)) if m else 0


def maybe_rollback_regression(workspace: Path, baseline_failures: int | None, current_output: str) -> str | None:
    if baseline_failures is None:
        return None
    current = pytest_failure_count(current_output)
    if current > baseline_failures + 5:
        run_cmd(["git", "checkout", "--", "."], workspace)
        # remove untracked python cruft from broken attempt but keep untracked tests? safest: remove only non-test untracked py files
        proc = run_cmd(["git", "status", "--porcelain"], workspace)
        for line in (proc.stdout or "").splitlines():
            if not line.startswith("?? "):
                continue
            rel = line[3:].strip()
            if rel.startswith("tests/"):
                continue
            p = workspace / rel
            if p.is_file() and p.suffix in {".py", ".pyc"}:
                try:
                    p.unlink()
                except OSError:
                    pass
        return f"Rolled back workspace (pytest failures {baseline_failures} -> {current}, regression > 5)."
    return None


def run_on_all_pass(cmd: str, workspace: Path) -> tuple[bool, str]:
    proc = subprocess.run(cmd, cwd=str(workspace), shell=True, text=True, capture_output=True)
    out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    return proc.returncode == 0, out[-3000:]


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
    triage = build_failure_triage_packet(inspection, check_output, workspace)
    zero_change = "ZERO-CHANGE DETECTED" in triage
    preamble = (
        "ZERO-CHANGE ESCALATION: Skip exploratory preamble. Edit the target file within your first 3 steps.\n\n"
        if zero_change else ""
    )

    retry_text = (
        f"# Retry Pass {attempt} (Previous Run: {inspection.get('run_id') or 'unknown'})\n\n"
        f"{preamble}"
        "Address the unresolved failures below while preserving all working code and keeping tests intact.\n\n"
        f"{triage}\n\n"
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
    parser.add_argument("--on-all-pass-cmd", default=None, help="Shell command to run after a verified pass+push (e.g. sync/restart)")
    args = parser.parse_args()

    workspace = Path(args.workspace).resolve()
    original_prompt_path = Path(args.prompt_file).resolve()
    artifacts_dir = Path(args.artifacts_dir).expanduser().resolve()
    base_prompt_text = original_prompt_path.read_text(encoding="utf-8")
    state_dir = artifacts_dir / "_manager_state" / workspace.name
    retry_prompt_path = state_dir / "retry-prompt.md"

    active_prompt_path = original_prompt_path
    last_check_output = ""
    baseline_failures: int | None = None

    # baseline pytest failure count (best-effort)
    base_ok, base_out = run_check_command(args.check_command, workspace)
    if not base_ok:
        baseline_failures = pytest_failure_count(base_out)

    for attempt in range(1, args.max_runs + 1):
        print(f"\n=== orch_manager attempt {attempt}/{args.max_runs} ({workspace.name}) ===")
        if attempt == 1:
            ensure_workspace_hygiene(workspace)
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
            removed = clean_untracked_temp_artifacts(workspace)
            if removed:
                print(f"[hygiene] removed temp artifacts before commit: {', '.join(removed)}")
            msg = f"{args.commit_prefix}: {workspace.name} run {info['run_id'] or f'attempt-{attempt}'}"
            git_ok, git_msg = commit_and_push(
                workspace,
                message=msg,
                push=not args.no_push,
                branch=args.branch,
            )
            print(f"[git] {git_msg}")
            if git_ok:
                if args.on_all_pass_cmd:
                    ok, out = run_on_all_pass(args.on_all_pass_cmd, workspace)
                    print(f"[on-all-pass] {'OK' if ok else 'FAIL'}")
                    if out:
                        print(out)
                    if not ok:
                        return 1
                return 0
            print("[git] Commit/push failed; preparing retry with git diagnostic.")
            info["failures"] = [*info["failures"], git_msg]

        # auto-rollback on large regression
        rollback_msg = maybe_rollback_regression(workspace, baseline_failures, check_output)
        if rollback_msg:
            print(f"[rollback] {rollback_msg}")
            info["failures"] = [*info.get("failures", []), rollback_msg]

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
