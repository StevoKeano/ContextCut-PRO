#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from orchestrator import MAX_PARALLEL_WORKERS, plan_subtasks


CHECKPOINT_STATUS_PENDING = "pending"
CHECKPOINT_STATUS_RUNNING = "running"
CHECKPOINT_STATUS_PASSED = "passed"
CHECKPOINT_STATUS_FAILED = "failed"
VALID_CHECKPOINT_STATUSES = {
    CHECKPOINT_STATUS_PENDING,
    CHECKPOINT_STATUS_RUNNING,
    CHECKPOINT_STATUS_PASSED,
    CHECKPOINT_STATUS_FAILED,
}


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _json_load(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _default_run_id(workspace: Path) -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", workspace.name).strip("-") or "workspace"
    return f"{stamp}-{slug}"


def _git_stdout(workspace: Path, args: list[str]) -> str:
    proc = run_cmd(["git", *args], workspace)
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def _current_git_sha(workspace: Path) -> str:
    return _git_stdout(workspace, ["rev-parse", "HEAD"])


@dataclass
class WaveCheckpoint:
    run_id: str
    wave_id: str
    status: str
    git_sha: str = ""
    input_prompt_hash: str = ""
    prompt_snapshot: str = ""
    output_summary: str = ""
    modified_files: list[str] = field(default_factory=list)
    duration_sec: float = 0.0
    model_used: str = ""
    error: str = ""
    tier: str = ""
    escalation_reason: str = ""
    started_at: str = ""
    finished_at: str = ""
    orchestrator_run_id: str = ""

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WaveCheckpoint":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        return cls(**{k: v for k, v in data.items() if k in known})

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CheckpointStore:
    def __init__(self, workspace: Path, artifacts_dir: Path, run_id: str):
        self.workspace = workspace
        self.artifacts_dir = artifacts_dir
        self.run_id = run_id
        self.root = workspace / ".orchestrator" / "checkpoints" / run_id

    def path_for(self, wave_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", wave_id).strip("-") or "wave"
        return self.root / f"{safe}.json"

    def write(self, checkpoint: WaveCheckpoint) -> Path:
        path = self.path_for(checkpoint.wave_id)
        _atomic_write_json(path, checkpoint.to_dict())
        return path

    def read(self, wave_id: str) -> WaveCheckpoint | None:
        data = _json_load(self.path_for(wave_id))
        if not data:
            return None
        return WaveCheckpoint.from_dict(data)

    def list_wave_ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        ids = []
        for p in sorted(self.root.glob("*.json")):
            data = _json_load(p)
            if data and data.get("wave_id"):
                ids.append(str(data["wave_id"]))
            else:
                ids.append(p.stem)
        def _key(w: str) -> tuple[int, str]:
            m = re.search(r"(\d+)", w)
            return (int(m.group(1)) if m else 10**9, w)
        return sorted(set(ids), key=_key)

    def load_all(self) -> list[WaveCheckpoint]:
        out: list[WaveCheckpoint] = []
        for wave_id in self.list_wave_ids():
            cp = self.read(wave_id)
            if cp:
                out.append(cp)
        return out


def list_checkpoint_runs(workspace: Path, limit: int = 20) -> list[dict[str, Any]]:
    root = workspace / ".orchestrator" / "checkpoints"
    if not root.is_dir():
        return []
    runs: list[dict[str, Any]] = []
    for run_dir in root.iterdir():
        if not run_dir.is_dir():
            continue
        cps: list[dict[str, Any]] = []
        for p in sorted(run_dir.glob("*.json")):
            data = _json_load(p)
            if data:
                cps.append(data)
        def _wkey(d: dict[str, Any]) -> tuple[int, str]:
            w = str(d.get("wave_id") or "")
            m = re.search(r"(\d+)", w)
            return (int(m.group(1)) if m else 10**9, w)
        cps.sort(key=_wkey)
        statuses = [str(c.get("status") or "?") for c in cps]
        mtime = max((p.stat().st_mtime for p in run_dir.glob("*.json")), default=run_dir.stat().st_mtime)
        runs.append({
            "run_id": run_dir.name,
            "waves": statuses,
            "wave_count": len(cps),
            "mtime": mtime,
            "checkpoints": cps,
        })
    runs.sort(key=lambda r: r["mtime"], reverse=True)
    return runs[:limit]


def format_checkpoint_listing(workspace: Path, limit: int = 20) -> str:
    runs = list_checkpoint_runs(workspace, limit=limit)
    if not runs:
        return "No checkpoints found."
    lines = ["RUN ID | WAVES | STATUSES", "-" * 72]
    for r in runs:
        wave_names = [str(c.get("wave_id") or "?") for c in r["checkpoints"]]
        status_pairs = [f"{c.get('wave_id')}={c.get('status')}" for c in r["checkpoints"]]
        summary = ", ".join(status_pairs) if status_pairs else "(none)"
        lines.append(f"{r['run_id']} | {r['wave_count']} | {summary}")
    return "\n".join(lines)


def resolve_resume_plan(
    store: CheckpointStore,
    resume_from: str,
    current_git_sha: str,
) -> tuple[list[str], WaveCheckpoint | None, str | None]:
    """Return (skipped_wave_ids, resume_checkpoint, error_message)."""
    target = store.read(resume_from)
    if target is None:
        return [], None, f"Checkpoint not found: run_id={store.run_id} wave_id={resume_from}"
    waves = store.load_all()
    def _key(w: str) -> tuple[int, str]:
        m = re.search(r"(\d+)", w)
        return (int(m.group(1)) if m else 10**9, w)
    ordered = sorted(waves, key=lambda c: _key(c.wave_id))
    target_key = _key(target.wave_id)
    skipped: list[str] = []
    for cp in ordered:
        if _key(cp.wave_id) < target_key:
            if cp.status != CHECKPOINT_STATUS_PASSED:
                return [], None, (
                    f"Cannot resume from {resume_from}: earlier wave {cp.wave_id} has status {cp.status!r}, not 'passed'"
                )
            skipped.append(cp.wave_id)
    # git sha compatibility: if target recorded a sha, require current HEAD to match
    # (the caller may also allow resume when resuming from a failed wave whose git_sha is the pre-wave sha)
    recorded = (target.git_sha or "").strip()
    if recorded and current_git_sha and recorded != current_git_sha:
        # allow resume if current HEAD matches any later known passed state's sha? No - be strict and clear.
        return [], target, (
            f"git_sha mismatch for {resume_from}: checkpoint={recorded[:12]} current={current_git_sha[:12]}. "
            f"Refusing to resume on a different commit."
        )
    return skipped, target, None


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


def _git(workspace: Path, args: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return run_cmd(["git", *args], workspace, timeout=timeout)


class WorktreeManager:
    """Create/merge/cleanup isolated git worktrees for parallel waves."""

    def __init__(self, workspace: Path, run_id: str):
        self.workspace = workspace.resolve()
        self.run_id = run_id
        self.root = self.workspace / ".orchestrator" / "worktrees" / run_id
        self.root.mkdir(parents=True, exist_ok=True)

    def _branch_name(self, wave_id: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", wave_id).strip("-") or "wave"
        return f"orch/{self.run_id}/{safe}"

    def worktree_path(self, wave_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", wave_id).strip("-") or "wave"
        return self.root / safe

    def create(self, wave_id: str, base_ref: str = "HEAD") -> Path:
        wt = self.worktree_path(wave_id)
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        branch = self._branch_name(wave_id)
        # ensure branch name not stale
        _git(self.workspace, ["branch", "-D", branch])
        proc = _git(self.workspace, ["worktree", "add", "-b", branch, str(wt), base_ref])
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "git worktree add failed").strip())
        return wt

    def commit_all(self, worktree: Path, message: str) -> bool:
        add = _git(worktree, ["add", "-A"])
        if add.returncode != 0:
            raise RuntimeError((add.stderr or add.stdout).strip())
        status = _git(worktree, ["status", "--porcelain"])
        if not (status.stdout or "").strip():
            return False
        commit = _git(worktree, ["commit", "-m", message])
        if commit.returncode != 0:
            raise RuntimeError((commit.stderr or commit.stdout).strip())
        return True

    def merge_branch(self, wave_id: str, target_branch: str | None = None) -> dict[str, Any]:
        """Merge ephemeral branch into target branch. Returns structured result."""
        branch = self._branch_name(wave_id)
        target = target_branch or current_branch(self.workspace)
        # ensure on target branch
        co = _git(self.workspace, ["checkout", target])
        if co.returncode != 0:
            return {"ok": False, "conflict": False, "error": (co.stderr or co.stdout).strip(), "conflicting_files": []}
        merge = _git(self.workspace, ["merge", "--no-ff", "-m", f"merge {branch}", branch])
        if merge.returncode == 0:
            return {"ok": True, "conflict": False, "error": "", "conflicting_files": []}
        # conflict or other merge error
        conflicts = _git(self.workspace, ["diff", "--name-only", "--diff-filter=U"])
        conflicting_files = [l.strip() for l in (conflicts.stdout or "").splitlines() if l.strip()]
        _git(self.workspace, ["merge", "--abort"])
        return {
            "ok": False,
            "conflict": bool(conflicting_files) or "CONFLICT" in ((merge.stdout or "") + (merge.stderr or "")),
            "error": ((merge.stderr or merge.stdout) or "").strip(),
            "conflicting_files": conflicting_files,
        }

    def cleanup_wave(self, wave_id: str) -> None:
        wt = self.worktree_path(wave_id)
        branch = self._branch_name(wave_id)
        if wt.exists():
            proc = _git(self.workspace, ["worktree", "remove", "--force", str(wt)])
            if proc.returncode != 0:
                shutil.rmtree(wt, ignore_errors=True)
        _git(self.workspace, ["branch", "-D", branch])

    def cleanup_all(self) -> None:
        if not self.root.is_dir():
            return
        for child in sorted(self.root.iterdir()):
            if child.is_dir():
                _git(self.workspace, ["worktree", "remove", "--force", str(child)])
                shutil.rmtree(child, ignore_errors=True)
            else:
                try:
                    child.unlink()
                except OSError:
                    pass
        # prune stale metadata
        _git(self.workspace, ["worktree", "prune"])
        # remove ephemeral branches for this run
        branches = _git(self.workspace, ["branch", "--list", f"orch/{self.run_id}/*"])
        for line in (branches.stdout or "").splitlines():
            name = line.strip().lstrip("*").strip()
            if name:
                _git(self.workspace, ["branch", "-D", name])
        shutil.rmtree(self.root, ignore_errors=True)


def cleanup_stale_worktrees(workspace: Path, worktrees_root: Path | None = None) -> int:
    root = worktrees_root or (workspace / ".orchestrator" / "worktrees")
    removed = 0
    if root.is_dir():
        for run_dir in sorted(root.iterdir()):
            if not run_dir.is_dir():
                continue
            for wt in sorted(run_dir.iterdir()):
                if not wt.is_dir():
                    continue
                proc = _git(workspace, ["worktree", "remove", "--force", str(wt)])
                if proc.returncode != 0:
                    shutil.rmtree(wt, ignore_errors=True)
                removed += 1
            shutil.rmtree(run_dir, ignore_errors=True)
    _git(workspace, ["worktree", "prune"])
    # clean leftover orch branches only under .orchestrator namespace
    branches = _git(workspace, ["branch", "--list", "orch/*"])
    for line in (branches.stdout or "").splitlines():
        name = line.strip().lstrip("*").strip()
        if name:
            _git(workspace, ["branch", "-D", name])
    return removed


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
        "--parallel-workers",
        str(args.parallel_workers),
    ]
    if args.use_opencode:
        cmd.append("--use-opencode")
        if args.opencode_model:
            cmd.extend(["--opencode-model", args.opencode_model])
    return cmd


def _run_orchestrator_once(
    args: argparse.Namespace,
    workspace: Path,
    prompt_path: Path,
    *,
    model_used: str,
) -> None:
    wave_args = argparse.Namespace(**vars(args))
    wave_args.implementer_model = model_used
    cmd = build_orchestrator_cmd(wave_args, workspace, prompt_path)
    subprocess.run(cmd, cwd=str(workspace))


def run_parallel_wave(
    *,
    args: argparse.Namespace,
    workspace: Path,
    prompt_text: str,
    prompt_path: Path,
    run_id: str,
    wave_id: str,
    model_used: str,
    artifacts_dir: Path,
) -> dict[str, Any]:
    """Run parallel subtasks in isolated worktrees, merge back deterministically.

    Returns dict with keys: mode, subtasks, merged, conflicts, error, worktree_results.
    Falls back to sequential execution on merge conflict.
    """
    subtasks = plan_subtasks(prompt_text, max(2, int(args.parallel_workers)))
    if len(subtasks) <= 1:
        _run_orchestrator_once(args, workspace, prompt_path, model_used=model_used)
        return {"mode": "sequential", "subtasks": 1, "merged": True, "conflicts": [], "error": "", "worktree_results": []}

    manager = WorktreeManager(workspace, run_id)
    worktree_results: list[dict[str, Any]] = []
    created: list[tuple[str, Path]] = []
    merge_conflicts: list[str] = []
    base_ref = _current_git_sha(workspace) or "HEAD"
    try:
        # create worktrees
        for idx, subtask in enumerate(subtasks, 1):
            sub_wave = f"{wave_id}.p{idx}"
            wt = manager.create(sub_wave, base_ref=base_ref)
            sub_prompt = prompt_path.parent / f".{wave_id}.worker-{idx}.md"
            sub_prompt.write_text(subtask, encoding="utf-8")
            created.append((sub_wave, wt))
            worktree_results.append({"wave_id": sub_wave, "worktree": str(wt), "prompt_file": str(sub_prompt), "status": "pending"})

        # run each subtask in its own worktree (sequential dispatch here; isolation is the key guarantee)
        for entry in worktree_results:
            sub_wave = entry["wave_id"]
            wt = Path(entry["worktree"])
            sub_prompt = Path(entry["prompt_file"])
            print(f"[parallel] running {sub_wave} in {wt}")
            try:
                _run_orchestrator_once(args, wt, sub_prompt, model_used=model_used)
                # commit worktree changes so merge can pick them up
                manager.commit_all(wt, f"orch: {run_id} {sub_wave}")
                entry["status"] = "done"
            except Exception as exc:
                entry["status"] = "failed"
                entry["error"] = str(exc)

        # merge in deterministic order
        for entry in worktree_results:
            sub_wave = entry["wave_id"]
            if entry.get("status") != "done":
                continue
            result = manager.merge_branch(sub_wave)
            entry["merge"] = result
            if not result.get("ok"):
                merge_conflicts.extend(result.get("conflicting_files") or [])
                merge_conflicts.append(result.get("error") or f"merge failed for {sub_wave}")
                # stop merging further; fall back to sequential
                break

        if merge_conflicts:
            # rollback to clean state for sequential fallback
            _git(workspace, ["merge", "--abort"])
            # fall back to sequential execution
            print(f"[parallel] merge conflict detected, falling back to sequential: {merge_conflicts[:3]}")
            _run_orchestrator_once(args, workspace, prompt_path, model_used=model_used)
            return {
                "mode": "parallel-fallback-sequential",
                "subtasks": len(subtasks),
                "merged": False,
                "conflicts": merge_conflicts,
                "error": "merge conflict; fell back to sequential",
                "worktree_results": worktree_results,
            }

        return {
            "mode": "parallel",
            "subtasks": len(subtasks),
            "merged": True,
            "conflicts": [],
            "error": "",
            "worktree_results": worktree_results,
        }
    finally:
        for entry in worktree_results:
            try:
                manager.cleanup_wave(entry["wave_id"])
            except Exception:
                pass
        # prune
        _git(workspace, ["worktree", "prune"])


def _tier_for_attempt(attempt: int, args: argparse.Namespace) -> tuple[str, str]:
    """Return (model, tier_name) for this attempt."""
    explicit = getattr(args, "model", None)
    if explicit:
        if getattr(args, "allow_escalation", False):
            tiers = _tier_chain(args)
            # pin to explicit as primary-equivalent start but allow escalation upward
            # treat explicit as the first tier
            chain = [("pinned", explicit)] + [(n, m) for n, m in tiers if m and m != explicit]
            idx = min(max(0, attempt - 1), len(chain) - 1)
            return chain[idx][1], chain[idx][0]
        return explicit, "pinned"
    tiers = _tier_chain(args)
    if not tiers:
        return args.implementer_model, "primary"
    max_retries = max(1, int(getattr(args, "max_retries_per_tier", 1) or 1))
    # consume tiers in order, each gets max_retries attempts
    idx = min((attempt - 1) // max_retries, len(tiers) - 1)
    name, model = tiers[idx]
    return model, name


def _tier_chain(args: argparse.Namespace) -> list[tuple[str, str]]:
    chain: list[tuple[str, str]] = []
    fast = (getattr(args, "tier_fast", None) or os.environ.get("ORCH_TIER_FAST") or "").strip()
    primary = (getattr(args, "tier_primary", None) or os.environ.get("ORCH_TIER_PRIMARY") or "").strip()
    escalation = (getattr(args, "tier_escalation", None) or os.environ.get("ORCH_TIER_ESCALATION") or "").strip()
    if not fast and not primary and not escalation:
        # default: use existing implementer model as primary only
        primary = str(getattr(args, "implementer_model", "") or "").strip()
        if primary:
            chain.append(("primary", primary))
        return chain
    if fast:
        chain.append(("fast", fast))
    if primary:
        chain.append(("primary", primary))
    elif getattr(args, "implementer_model", None):
        chain.append(("primary", str(args.implementer_model)))
    if escalation:
        chain.append(("escalation", escalation))
    # dedupe adjacent duplicates while preserving order
    deduped: list[tuple[str, str]] = []
    for name, model in chain:
        if not deduped or deduped[-1][1] != model:
            deduped.append((name, model))
    return deduped or [("primary", str(getattr(args, "implementer_model", "qwen3.8-flash-next-iq3_s")))]


def _escalation_reason(prev_tier: str | None, prev_failed: bool, check_output: str, inspection: dict[str, Any]) -> str:
    if not prev_failed or not prev_tier:
        return ""
    reasons: list[str] = []
    if "tool-loop" in (check_output or "").lower() or any("tool-loop" in str(f).lower() for f in (inspection.get("failures") or [])):
        reasons.append("tool-loop guard/syntax failure signal")
    low = (check_output or "").lower()
    if any(tok in low for tok in ("syntaxerror", "importerror", "modulenotfounderror", "nameerror", "unboundlocalerror")):
        reasons.append("syntax/import failure")
    if "failed" in low or not inspection.get("passed", True):
        reasons.append("verification/pytest failure")
    if not reasons:
        reasons.append("previous tier failed")
    return f"escalated from {prev_tier}: " + ", ".join(dict.fromkeys(reasons))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Autonomous inspect -> commit/push -> retry loop around orchestrator.py"
    )
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--prompt-file", required=False, default=None)
    parser.add_argument("--check-command", default="npm test")
    parser.add_argument("--max-runs", type=int, default=5)
    parser.add_argument("--implementer-max-steps", type=int, default=40)
    parser.add_argument("--verifier-max-steps", type=int, default=8)
    parser.add_argument(
        "--parallel-workers",
        type=int,
        default=1,
        help="Split cycle-1 prompt into N concurrent worktree implementers (1-4)",
    )
    parser.add_argument("--parallel", action="store_true", help="Enable parallel worktree execution (default workers=2 when --parallel-workers not set)")
    parser.add_argument("--ctx-limit", type=int, default=24576)
    parser.add_argument("--base-url", default="[http://127.0.0.1:18788/v1](http://127.0.0.1:18788/v1)")
    parser.add_argument("--api-key", default="local")
    parser.add_argument("--implementer-model", default=os.environ.get("ORCH_TIER_PRIMARY", "qwen3.8-flash-next-iq3_s"))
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
    # Director / checkpoint flags
    parser.add_argument("--run-id", default=None, help="Explicit run ID for checkpointing (default: auto timestamp/slug)")
    parser.add_argument("--resume-from", default=None, help="Resume from a specific wave_id, skipping earlier passed waves")
    parser.add_argument("--list-checkpoints", action="store_true", help="List recent checkpoint runs and exit")
    parser.add_argument("--cleanup-worktrees", action="store_true", help="Remove stale .orchestrator/worktrees and exit")
    # Model tier escalation flags
    parser.add_argument("--model", default=None, help="Pin all waves to this model (deterministic override)")
    parser.add_argument("--tier-fast", default=os.environ.get("ORCH_TIER_FAST"), help="Fast/cheap tier model (or ORCH_TIER_FAST)")
    parser.add_argument("--tier-primary", default=os.environ.get("ORCH_TIER_PRIMARY"), help="Primary tier model (or ORCH_TIER_PRIMARY)")
    parser.add_argument("--tier-escalation", default=os.environ.get("ORCH_TIER_ESCALATION"), help="Escalation tier model (or ORCH_TIER_ESCALATION)")
    parser.add_argument("--max-retries-per-tier", type=int, default=int(os.environ.get("ORCH_MAX_RETRIES_PER_TIER", "1") or "1"))
    parser.add_argument("--allow-escalation", action="store_true", help="Allow tier escalation when --model is pinned")
    args = parser.parse_args(argv)

    if args.parallel and args.parallel_workers == 1:
        args.parallel_workers = 2

    if args.parallel_workers < 1:
        parser.error("--parallel-workers must be at least 1")
    if args.parallel_workers > MAX_PARALLEL_WORKERS:
        parser.error(f"--parallel-workers must be at most {MAX_PARALLEL_WORKERS}")

    workspace = Path(args.workspace).resolve()
    artifacts_dir = Path(args.artifacts_dir).expanduser().resolve()

    if args.cleanup_worktrees:
        wt_root = workspace / ".orchestrator" / "worktrees"
        removed = cleanup_stale_worktrees(workspace, wt_root)
        print(f"Removed {removed} stale worktree(s) under {wt_root}")
        return 0

    if args.list_checkpoints:
        print(format_checkpoint_listing(workspace))
        return 0

    if not args.prompt_file:
        parser.error("--prompt-file is required unless --list-checkpoints or --cleanup-worktrees is used")
    original_prompt_path = Path(args.prompt_file).resolve()
    base_prompt_text = original_prompt_path.read_text(encoding="utf-8")
    state_dir = artifacts_dir / "_manager_state" / workspace.name
    retry_prompt_path = state_dir / "retry-prompt.md"

    run_id = args.run_id or _default_run_id(workspace)
    store = CheckpointStore(workspace, artifacts_dir, run_id)
    print(f"[run] run_id={run_id} checkpoints={store.root}")

    active_prompt_path = original_prompt_path
    last_check_output = ""
    baseline_failures: int | None = None
    prev_tier: str | None = None
    prev_failed = False
    prev_inspection: dict[str, Any] = {}

    # baseline pytest failure count (best-effort)
    base_ok, base_out = run_check_command(args.check_command, workspace)
    if not base_ok:
        baseline_failures = pytest_failure_count(base_out)

    start_attempt = 1
    if args.resume_from:
        current_sha = _current_git_sha(workspace)
        skipped, target_cp, err = resolve_resume_plan(store, args.resume_from, current_sha)
        if err:
            print(f"[resume] ERROR: {err}")
            return 2
        if skipped:
            print(f"[resume] skipping passed waves: {', '.join(skipped)}")
        if target_cp and target_cp.status == CHECKPOINT_STATUS_PASSED:
            print(f"[resume] wave {args.resume_from} already passed; nothing to do.")
            return 0
        # determine attempt number from wave id
        m = re.search(r"(\d+)", args.resume_from)
        if m:
            start_attempt = max(1, int(m.group(1)))
        # restore retry prompt context if available
        if target_cp and target_cp.prompt_snapshot:
            # if resuming a failed wave, keep the same prompt snapshot
            active_prompt_path = retry_prompt_path if retry_prompt_path.is_file() else original_prompt_path
        print(f"[resume] resuming from {args.resume_from} (attempt {start_attempt})")

    for attempt in range(start_attempt, args.max_runs + 1):
        wave_id = f"wave-{attempt}"
        model_used, tier_name = _tier_for_attempt(attempt, args)
        esc_reason = _escalation_reason(prev_tier, prev_failed, last_check_output, prev_inspection)
        if prev_tier and prev_tier != tier_name:
            print(f"[tier] escalation -> {tier_name} ({model_used}) reason={esc_reason or 'policy'}")
        else:
            print(f"[tier] wave={wave_id} tier={tier_name} model={model_used}")

        print(f"\n=== orch_manager attempt {attempt}/{args.max_runs} ({workspace.name}) ===")
        if attempt == start_attempt:
            ensure_workspace_hygiene(workspace)
        clean_backups(workspace, keep_files={retry_prompt_path})

        git_sha_before = _current_git_sha(workspace)
        prompt_snapshot = active_prompt_path.read_text(encoding="utf-8") if active_prompt_path.is_file() else base_prompt_text
        checkpoint = WaveCheckpoint(
            run_id=run_id,
            wave_id=wave_id,
            status=CHECKPOINT_STATUS_RUNNING,
            git_sha=git_sha_before,
            input_prompt_hash=_sha256_text(prompt_snapshot),
            prompt_snapshot=prompt_snapshot,
            model_used=model_used,
            tier=tier_name,
            escalation_reason=esc_reason if prev_tier != tier_name else "",
            started_at=_now_iso(),
        )
        store.write(checkpoint)

        started_ts = datetime.now().timestamp()
        started_mono = time.monotonic()
        # apply tier model selection for this wave
        wave_args = argparse.Namespace(**vars(args))
        wave_args.implementer_model = model_used
        use_manager_parallel = bool(args.parallel) and args.parallel_workers > 1
        parallel_info: dict[str, Any] | None = None
        if use_manager_parallel:
            print(f"[parallel] manager worktree isolation enabled workers={args.parallel_workers}")
            parallel_info = run_parallel_wave(
                args=wave_args,
                workspace=workspace,
                prompt_text=prompt_snapshot,
                prompt_path=active_prompt_path,
                run_id=run_id,
                wave_id=wave_id,
                model_used=model_used,
                artifacts_dir=artifacts_dir,
            )
            if parallel_info.get("conflicts"):
                print(f"[parallel] conflicts recorded: {parallel_info['conflicts'][:3]}")
        else:
            _run_orchestrator_once(wave_args, workspace, active_prompt_path, model_used=model_used)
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

        wave_passed = bool(info["passed"] and checks_ok)
        checkpoint.duration_sec = round(time.monotonic() - started_mono, 3)
        checkpoint.finished_at = _now_iso()
        checkpoint.git_sha = _current_git_sha(workspace) or git_sha_before
        checkpoint.output_summary = f"overall={info.get('overall')} checks_ok={checks_ok} failures={len(info.get('failures') or [])}"
        checkpoint.modified_files = list(info.get("changed_files") or [])
        checkpoint.orchestrator_run_id = str(info.get("run_id") or "")
        checkpoint.error = "" if wave_passed else "; ".join([str(x) for x in (info.get("failures") or [])][:5])
        if parallel_info:
            mode = parallel_info.get("mode")
            checkpoint.output_summary += f" parallel_mode={mode}"
            if parallel_info.get("conflicts"):
                checkpoint.error = ((checkpoint.error + "; ") if checkpoint.error else "") + "merge_conflicts=" + ",".join(parallel_info["conflicts"][:3])

        if wave_passed:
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
                checkpoint.status = CHECKPOINT_STATUS_PASSED
                checkpoint.output_summary += " committed=yes"
                store.write(checkpoint)
                print(f"[checkpoint] {wave_id} -> {checkpoint.status} ({checkpoint.duration_sec}s, tier={tier_name})")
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
            checkpoint.error = git_msg

        # auto-rollback on large regression
        rollback_msg = maybe_rollback_regression(workspace, baseline_failures, check_output)
        if rollback_msg:
            print(f"[rollback] {rollback_msg}")
            info["failures"] = [*info.get("failures", []), rollback_msg]
            checkpoint.error = ((checkpoint.error + "; ") if checkpoint.error else "") + rollback_msg

        checkpoint.status = CHECKPOINT_STATUS_FAILED
        store.write(checkpoint)
        print(f"[checkpoint] {wave_id} -> {checkpoint.status} ({checkpoint.duration_sec}s, tier={tier_name}, model={model_used})")

        prev_tier = tier_name
        prev_failed = True
        prev_inspection = info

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
