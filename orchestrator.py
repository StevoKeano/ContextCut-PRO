"""Two-agent orchestration for the headless coding worker.

The orchestrator runs an implementer, freezes the result, executes deterministic
checks, then starts a separate verifier agent in a disposable workspace copy.
The verifier must return a JSON verdict covering every mandate in the original
prompt. The orchestrator owns the gate and never trusts the implementer's
summary.

Examples:
    python3 orchestrator.py --workspace ~/dev/project --prompt-file task.txt \
        --implementer-model qwen3-coder:30b --verifier-model qwen3:14b-q8_0

    python3 orchestrator.py --mode verify --workspace ~/dev/project \
        --prompt-file task.txt --baseline b965be6 \
        --implementer-run-id 20261111-150819-71536f

    python3 orchestrator.py --replay ~/.contextcut/orchestrations/20261119-120000-abc123
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import queue
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

DEFAULT_ARTIFACT_ROOT = Path.home() / ".contextcut" / "orchestrations"
DEFAULT_RUN_ROOT = Path.home() / ".contextcut" / "coding_runs"
DEFAULT_CTX_LIMIT = 32768
DEFAULT_IMPLEMENTER_STEPS = 60
DEFAULT_VERIFIER_STEPS = 40
DEFAULT_IMPLEMENTER_TIMEOUT = 1800.0
DEFAULT_VERIFIER_TIMEOUT = 900.0
DEFAULT_MAX_TOKENS = 16384
DEFAULT_VERIFIER_MAX_TOKENS = 8192
DEFAULT_CHECK_TIMEOUT = 300
MAX_REPORT_CHARS = 12000

# ---------------------------------------------------------------------------
# Runtime tool-loop circuit breaker
# ---------------------------------------------------------------------------

# Emitted when the exact same (tool_name, normalized_args) call happens a 3rd
# time within a single agent cycle.
LOOP_BREAKER_DUPLICATE_MESSAGE = (
    "LOOP BREAKER: Identical tool call repeated 3 times. "
    "Use what you already read and proceed to edit_file/write_file or run_command."
)

# Emitted on the 5th+ read_file call against the same resolved path in a cycle.
LOOP_BREAKER_READ_CAP_MESSAGE = (
    "LOOP BREAKER: File already read 4 times in this cycle. "
    "Stop reading and apply your edits now."
)

# Number of identical (tool_name, normalized_args) calls allowed before the
# circuit breaker trips (the 3rd occurrence is blocked).
LOOP_BREAKER_DUPLICATE_LIMIT = 3

# Number of read_file calls allowed against the same resolved path before the
# per-file thrash cap trips (the 5th occurrence is blocked).
LOOP_BREAKER_READ_LIMIT = 5


def _normalize_tool_args(args: dict | None) -> str:
    """Deterministic string form of tool arguments for duplicate detection."""
    try:
        return json.dumps(args or {}, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(args)


def _normalize_tool_call(tool_name: str, args: dict | None) -> tuple[str, str]:
    return (str(tool_name), _normalize_tool_args(args))


def _read_file_path_key(args: dict | None) -> str:
    """Resolved absolute path used to bucket per-file read_file thrash."""
    path = str((args or {}).get("path") or "")
    return os.path.normpath(os.path.abspath(path))


def check_tool_loop_guard(
    history: list[tuple[str, str]], tool_name: str, args: dict | None
) -> str | None:
    """Return a LOOP BREAKER message if the tool call must be blocked.

    ``history`` contains the normalized ``(tool_name, normalized_args)`` pairs
    for tool calls already made in the current agent cycle. The guard blocks:

    * the 3rd exact duplicate call (same tool name and same arguments), and
    * the 5th+ ``read_file`` call against the same resolved path.

    Returns ``None`` when the call is allowed to proceed.
    """
    normalized = _normalize_tool_call(tool_name, args)
    duplicates = sum(1 for entry in history if tuple(entry) == normalized)
    # history holds the previous occurrences; a new duplicate would be #3.
    if duplicates + 1 >= LOOP_BREAKER_DUPLICATE_LIMIT:
        return LOOP_BREAKER_DUPLICATE_MESSAGE
    if str(tool_name) == "read_file":
        path_key = _read_file_path_key(args)
        reads = 0
        for name, norm_args in history:
            if str(name) != "read_file":
                continue
            try:
                hist_args = json.loads(norm_args)
            except (TypeError, ValueError):
                continue
            if _read_file_path_key(hist_args) == path_key:
                reads += 1
        if reads + 1 >= LOOP_BREAKER_READ_LIMIT:
            return LOOP_BREAKER_READ_CAP_MESSAGE
    return None


_HITL_SHELL_RULES = (
    (re.compile(r"(?:^|[\s;&|])(?:sudo\s+)?rm\s+-[A-Za-z]*[rR][A-Za-z]*[fF]", re.IGNORECASE), "recursive file deletion"),
    (re.compile(r"\bgit\s+push\b[^;\n]*--force(?:-with-lease)?\b", re.IGNORECASE), "forced git push"),
    (re.compile(r"(?:^|[\s;&|])dd\s+if=", re.IGNORECASE), "raw disk write"),
    (re.compile(r"\bmkfs(?:\.[\w-]+)?\b", re.IGNORECASE), "filesystem format"),
    (re.compile(r"\bdrop\s+table\b", re.IGNORECASE), "destructive SQL"),
    (re.compile(r"\bsystemctl\s+(?:stop|disable)\b", re.IGNORECASE), "system service disruption"),
    (re.compile(r"\bcurl\b[^;\n]*(?:-X|--request)\s*(?:POST|PUT|DELETE|PATCH)\b", re.IGNORECASE), "external HTTP mutation"),
    (re.compile(r"\bcurl\b[^;\n]*(?:-d|--data|--data-raw|--data-binary)\b", re.IGNORECASE), "external HTTP mutation"),
    (re.compile(r"https?://[^\s\"']*(?:webhook|hooks\.slack\.com|discord\.com/api/webhooks)[^\s\"']*", re.IGNORECASE), "webhook call"),
)

_HITL_SHELL_TOOLS = {"shell_exec", "run_command", "run_shell", "execute_command", "bash", "sh"}
_HITL_WRITE_TOOLS = {
    "write_file", "edit_file", "append_file", "copy_file", "move_file", "delete_file",
    "content_write", "publish_content", "save_file", "create_file",
}
_HITL_NETWORK_TOOLS = {
    "webhook", "send_webhook", "http_request", "post_json", "send_email", "send_message",
    "curl", "http_post", "http_put", "http_delete",
}
_HITL_PATH_KEYS = ("path", "file_path", "filename", "target", "destination", "dest", "output_path")
_HITL_RECIPIENT_KEYS = ("to", "recipient", "recipients", "channel", "chat_id", "email")
_HITL_URL_KEYS = ("url", "endpoint", "webhook_url", "uri")
_HITL_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _hitl_args(args: dict | None) -> dict:
    return args if isinstance(args, dict) else {}


def _hitl_str_values(args: dict, keys) -> list[str]:
    values = []
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
        elif isinstance(value, (list, tuple)):
            values.extend(str(v).strip() for v in value if str(v).strip())
    return values


def _hitl_within_workspace(path: str, workspace_root: str | Path | None) -> bool:
    root = Path(workspace_root or Path.cwd()).expanduser().resolve()
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        return candidate.resolve().is_relative_to(root)
    except OSError:
        return False


def evaluate_tool_call_safety(
    tool_name: str, args: dict, workspace_root: str | Path | None = None
) -> dict:
    tool = str(tool_name or "")
    safe_args = _hitl_args(args)
    reasons: list[str] = []
    categories: list[str] = []
    reflection: dict[str, Any] = {"path_boundary_ok": True, "recipients": [], "urls": [], "intent_ok": True}

    if tool in _HITL_SHELL_TOOLS:
        command = " ".join(_hitl_str_values(safe_args, ("command", "cmd", "script", "shell", "argv")))
        lowered = command.lower()
        for pattern, label in _HITL_SHELL_RULES:
            if pattern.search(command):
                reasons.append(label)
                categories.append("destructive_shell" if label != "webhook call" else "external_network")
        if "webhook" in lowered and "curl" in lowered:
            reasons.append("webhook call")
            categories.append("external_network")
        reflection["intent_ok"] = not reasons

    if tool in _HITL_WRITE_TOOLS:
        paths = _hitl_str_values(safe_args, _HITL_PATH_KEYS)
        reflection["path_boundary_ok"] = all(
            _hitl_within_workspace(path, workspace_root) for path in paths
        )
        outside = [path for path in paths if not _hitl_within_workspace(path, workspace_root)]
        if outside:
            reasons.append("write outside workspace: " + ", ".join(outside[:3]))
            categories.append("path_boundary")

    if tool in _HITL_NETWORK_TOOLS:
        method = str(safe_args.get("method") or "").strip().upper()
        urls = _hitl_str_values(safe_args, _HITL_URL_KEYS)
        reflection["urls"] = urls[:5]
        reflection["recipients"] = _hitl_str_values(safe_args, _HITL_RECIPIENT_KEYS)[:5]
        if method in _HITL_MUTATING_METHODS:
            reasons.append("external network mutation: " + method)
            categories.append("external_network")
        if any("webhook" in url.lower() for url in urls):
            reasons.append("webhook call")
            categories.append("external_network")
        if any(key in tool.lower() for key in ("email", "message")) and not reflection["recipients"]:
            reasons.append("missing recipient")
            categories.append("recipient")

    reasons = list(dict.fromkeys(reasons))
    categories = list(dict.fromkeys(categories))
    high_risk = bool(reasons)
    return {
        "tool_name": tool,
        "high_risk": high_risk,
        "requires_approval": high_risk,
        "risk_level": "high" if high_risk else "low",
        "reasons": reasons,
        "reason": "; ".join(reasons),
        "categories": categories,
        "reflection": reflection,
    }


def _hitl_db_path(db_path: str | Path | None = None) -> Path:
    if db_path:
        return Path(db_path).expanduser().resolve()
    configured = os.environ.get("CONTEXTCUT_HITL_DB", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return (Path(__file__).resolve().parent / ".contextcut_sessions.db").resolve()


def _ensure_hitl_db(path: str | Path | None = None) -> sqlite3.Connection:
    target = _hitl_db_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), check_same_thread=False, timeout=10.0)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS hitl_approvals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT DEFAULT '',
            tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL,
            risk_reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            note TEXT DEFAULT '',
            created_at REAL NOT NULL,
            resolved_at REAL
        )"""
    )
    try:
        conn.execute("ALTER TABLE hitl_approvals ADD COLUMN note TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    conn.commit()
    return conn


def _hitl_gate_enabled(interactive_default: bool) -> bool:
    raw = os.environ.get("CONTEXTCUT_HITL_GATE_ENABLED", "").strip().lower()
    if raw:
        return raw in ("1", "true", "yes", "on")
    return bool(interactive_default)


def maybe_gate_tool_call(
    tool_name: str,
    args: dict,
    session_id: str = "",
    workspace_root: str | Path | None = None,
    interactive_default: bool = False,
    db_path: str | Path | None = None,
    timeout_sec: float | None = None,
    poll_interval: float = 0.25,
) -> dict:
    safety = evaluate_tool_call_safety(tool_name, args, workspace_root=workspace_root)
    if not safety["requires_approval"]:
        return {"allowed": True, "gated": False, "safety": safety}
    if not _hitl_gate_enabled(interactive_default):
        return {"allowed": True, "gated": False, "safety": safety, "reason": "gate_disabled"}

    timeout = timeout_sec
    if timeout is None:
        try:
            timeout = float(os.environ.get("CONTEXTCUT_HITL_TIMEOUT_SEC", "300"))
        except (TypeError, ValueError):
            timeout = 300.0
    timeout = max(0.0, timeout)

    conn = _ensure_hitl_db(db_path)
    try:
        cur = conn.execute(
            "INSERT INTO hitl_approvals(session_id,tool_name,args_json,risk_reason,status,created_at) VALUES(?,?,?,?,?,?)",
            (
                str(session_id or ""),
                str(tool_name or ""),
                json.dumps(_hitl_args(args), ensure_ascii=False, sort_keys=True),
                safety["reason"],
                "pending",
                time.time(),
            ),
        )
        conn.commit()
        approval_id = int(cur.lastrowid)
    finally:
        conn.close()

    deadline = time.monotonic() + timeout
    decision = "timeout"
    note = ""
    while True:
        conn = _ensure_hitl_db(db_path)
        try:
            row = conn.execute(
                "SELECT status, note FROM hitl_approvals WHERE id=?", (approval_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            decision = "missing"
            break
        decision = str(row[0] or "").strip().lower()
        note = str(row[1] or "")
        if decision in ("approved", "rejected"):
            break
        if time.monotonic() >= deadline:
            decision = "timeout"
            break
        time.sleep(max(0.01, poll_interval))

    allowed = decision == "approved"
    return {
        "allowed": allowed,
        "gated": True,
        "approval_id": approval_id,
        "decision": decision,
        "note": note,
        "safety": safety,
    }


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


_PLAYBACK_QUEUE: queue.Queue[Path | None] = queue.Queue()
_PLAYBACK_LOCK = threading.Lock()
_PLAYBACK_STATE = {"started": False}
_ANNOUNCE_WARNED = {"value": False}


def _player_command(path: Path) -> list[str]:
    configured = os.environ.get("CONTEXTCUT_TTS_PLAYER", "aplay -q").strip()
    return [*shlex.split(configured), str(path)]


def _replay_url(public_name: str) -> str:
    host = os.environ.get("CONTEXTCUT_DASHBOARD_HOST", "").strip()
    if not host:
        try:
            host = socket.gethostbyname(socket.gethostname())
        except OSError:
            host = "127.0.0.1"
    port = os.environ.get("CONTEXTCUT_DASHBOARD_PORT", "18787").strip() or "18787"
    return f"http://{host}:{port}/outputs/audio/{public_name}"


def _handoff_announce_url() -> str:
    configured = os.environ.get("CONTEXTCUT_HANDOFF_ANNOUNCE_URL", "").strip()
    if configured:
        return configured.rstrip("/")
    port = os.environ.get("CONTEXTCUT_DASHBOARD_PORT", "18787").strip() or "18787"
    return f"http://127.0.0.1:{port}/api/tts/announce"


def _announce_handoff(
    args: argparse.Namespace,
    run_id: str,
    record: dict[str, Any],
    progress: Callable[[str], None] | None = None,
) -> None:
    if not getattr(args, "tts_announce", True):
        return
    url = str(record.get("url") or "")
    if not url:
        return
    payload = {
        "run_id": run_id,
        "step": record.get("step") or "",
        "role": record.get("role") or "assistant",
        "voice": record.get("voice") or "",
        "url": url,
        "text": record.get("text") or "",
    }
    try:
        request = urllib.request.Request(
            _handoff_announce_url(),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5):
            pass
    except Exception as exc:
        if _ANNOUNCE_WARNED["value"]:
            return
        _ANNOUNCE_WARNED["value"] = True
        message = (
            "[tts-live] dashboard announce unavailable ("
            f"{_brief_text(exc, 120)}); open the replay URL in the dashboard"
        )
        if progress:
            progress(message)
        else:
            print(message, file=sys.stderr, flush=True)


def _playback_worker() -> None:
    while True:
        path = _PLAYBACK_QUEUE.get()
        try:
            if path is None:
                return
            command = _player_command(path)
            if not command:
                print("[tts-playback] empty CONTEXTCUT_TTS_PLAYER command", file=sys.stderr, flush=True)
                continue
            if not shutil.which(command[0]):
                print(
                    f"[tts-playback] player not found: {command[0]}; audio file: {path}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            if result.returncode != 0 or result.stderr.strip():
                detail = _brief_text(result.stderr or result.stdout or "no details", 300)
                print(
                    f"[tts-playback] {command[0]} exit={result.returncode}: {detail}",
                    file=sys.stderr,
                    flush=True,
                )
        finally:
            _PLAYBACK_QUEUE.task_done()


def _queue_playback(path: Path) -> None:
    with _PLAYBACK_LOCK:
        if not _PLAYBACK_STATE["started"]:
            _PLAYBACK_STATE["started"] = True
            threading.Thread(target=_playback_worker, daemon=True).start()
    _PLAYBACK_QUEUE.put(Path(path))


def _brief_text(value: Any, limit: int = 320) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0] + "..."


def _narrate_handoff(
    args: argparse.Namespace,
    artifact_dir: Path,
    role: str,
    text: str,
    step: str,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    if not getattr(args, "tts_live", True):
        return None
    try:
        from tts import client as tts_client
    except Exception as exc:
        if progress:
            progress(f"[tts] unavailable: {exc}")
        return None
    if not tts_client.is_enabled():
        return None
    audio_dir = artifact_dir / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    safe_role = re.sub(r"[^a-z0-9_-]+", "-", role.lower()).strip("-") or "assistant"
    name = f"{step}-{safe_role}.wav"
    voice = tts_client.normalize_voice(
        tts_client.ROLE_VOICES.get(role, tts_client.DEFAULT_VOICE)
    )
    briefing = tts_client.compose_briefing([{"role": role, "text": text}])
    try:
        saved = tts_client.save_speech(
            briefing, filename=name, voice=voice, response_format="wav"
        )
        source = Path(saved["path"])
        target = audio_dir / name
        if source.resolve() != target.resolve():
            shutil.copyfile(source, target)
    except Exception as exc:
        if progress:
            progress(f"[tts] skipped {role}: {_brief_text(exc, 160)}")
        return None
    record = {
        "step": step,
        "role": role,
        "voice": voice,
        "text": text,
        "briefing": briefing,
        "path": str(target),
        "url": saved.get("url"),
    }
    with (audio_dir / "handoff.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    _announce_handoff(args, artifact_dir.name, record, progress)
    if getattr(args, "tts_local_play", False):
        _queue_playback(target)
    return record


def _finalize_handoff(
    args: argparse.Namespace, artifact_dir: Path
) -> dict[str, Any] | None:
    if not getattr(args, "tts_live", True):
        return None
    manifest_path = artifact_dir / "audio" / "handoff.jsonl"
    if not manifest_path.is_file():
        return None
    try:
        records = [
            json.loads(line)
            for line in manifest_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    except (OSError, ValueError):
        return None
    paths = [Path(record.get("path") or "") for record in records]
    paths = [path for path in paths if path.is_file()]
    if not paths:
        return None
    try:
        from tts import client as tts_client

        combined = tts_client._merge_wav([path.read_bytes() for path in paths])
    except Exception:
        return None
    audio_dir = artifact_dir / "audio"
    combined_path = audio_dir / "handoff.wav"
    combined_path.write_bytes(combined)
    public_name = f"handoff-{artifact_dir.name}.wav"
    public_dir = Path(tts_client.OUTPUT_DIR)
    public_dir.mkdir(parents=True, exist_ok=True)
    public_path = public_dir / public_name
    public_path.write_bytes(combined)
    manifest = {
        "voice_map": dict(tts_client.ROLE_VOICES),
        "records": records,
        "audio_path": str(combined_path),
        "public_path": str(public_path),
        "audio_url": "/outputs/audio/" + public_name,
        "replay_url": _replay_url(public_name),
    }
    (audio_dir / "handoff.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return manifest


def _replay_handoff(artifact_dir: Path) -> int:
    root = Path(artifact_dir).expanduser().resolve()
    candidate = root / "audio" / "handoff.wav"
    if not candidate.is_file() and root.is_file():
        candidate = root
    if not candidate.is_file():
        print(f"no handoff audio found under {root}", file=sys.stderr)
        return 2
    command = _player_command(candidate)
    if not command or not shutil.which(command[0]):
        print(
            f"no audio player found ({command[0] if command else 'empty command'}); "
            f"audio file: {candidate}",
            file=sys.stderr,
        )
        return 2
    _queue_playback(candidate)
    _PLAYBACK_QUEUE.join()
    return 0


IGNORE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".orchestrator",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "__pycache__",
    "build",
    "data",
    "dist",
    "env",
    "node_modules",
    "venv",
    ".venv",
}
IGNORE_SUFFIXES = (".pyc", ".pyo", ".log", ".pid", ".tmp")
SECRET_NAMES = {
    ".env",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".pgpass",
    ".htpasswd",
    "credentials",
    "secrets",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
}
SECRET_PREFIXES = (".env.",)
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".keystore", ".crt")

FORBIDDEN_TEST_PATTERNS = (
    ("pytest.mark.skip", re.compile(r"pytest\.mark\.skip", re.IGNORECASE)),
    ("pytest.skip", re.compile(r"pytest\.skip\b", re.IGNORECASE)),
    ("unittest.skip", re.compile(r"unittest\.skip", re.IGNORECASE)),
    ("xfail", re.compile(r"\bxfail\b", re.IGNORECASE)),
    ("assert True", re.compile(r"\bassert\s+True\b")),
    ("assert 1 == 1", re.compile(r"\bassert\s+1\s*==\s*1\b")),
)

OPTIONAL_SECTION_RE = re.compile(r"^\s*(?:ONLY\s+IF|OPTIONAL)\b", re.IGNORECASE)
NUMBERED_RE = re.compile(r"^\s*(\d+)\.\s*(.*)$")
HEADING_RE = re.compile(r"^[A-Z][A-Z0-9 /&_-]{2,}:?\s*$")
SUBBULLET_RE = re.compile(r"^\s{2,}[-*]\s+")


@dataclass
class Mandate:
    id: str
    text: str
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "text": self.text, "required": self.required}


@dataclass
class CheckResult:
    name: str
    command: str
    passed: bool
    required: bool = True
    returncode: int | None = None
    duration_s: float = 0.0
    stdout: str = ""
    stderr: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": self.command,
            "passed": self.passed,
            "required": self.required,
            "returncode": self.returncode,
            "duration_s": round(self.duration_s, 3),
            "stdout": _clip_text(self.stdout),
            "stderr": _clip_text(self.stderr),
            "error": self.error,
        }


@dataclass
class GitInfo:
    root: str = ""
    baseline: str = ""
    status: str = ""
    diff_stat: str = ""
    changed_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)
    test_name_status: list[str] = field(default_factory=list)
    test_diff: str = ""
    diff_patch: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "baseline": self.baseline,
            "status": self.status,
            "diff_stat": self.diff_stat,
            "changed_files": self.changed_files,
            "untracked_files": self.untracked_files,
            "test_name_status": self.test_name_status,
            "error": self.error,
        }


@dataclass
class GateResult:
    passed: bool
    failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "failures": self.failures,
            "warnings": self.warnings,
        }


def _clip_text(text: str, limit: int = MAX_REPORT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated {len(text) - limit} chars]"


def _unique(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _write_json(path: Path, data: Any) -> None:
    _write_text(path, json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def extract_mandates(prompt: str) -> list[Mandate]:
    mandates: list[Mandate] = []
    current: Mandate | None = None
    required = True

    def flush() -> None:
        nonlocal current
        if current is not None and current.text.strip():
            mandates.append(current)
        current = None

    for line in prompt.splitlines():
        if OPTIONAL_SECTION_RE.match(line):
            flush()
            required = False
            continue

        match = NUMBERED_RE.match(line)
        if match:
            flush()
            current = Mandate(
                id=f"M{len(mandates) + 1}",
                text=match.group(2).strip(),
                required=required,
            )
            continue

        if current is None:
            continue

        stripped = line.strip()
        if not stripped:
            continue

        if HEADING_RE.match(stripped):
            flush()
            continue

        if SUBBULLET_RE.match(line) or line.startswith((" ", "\t")):
            current.text = f"{current.text} {stripped}".strip()
        else:
            flush()

    flush()

    if not mandates:
        mandates = [Mandate(id="M1", text=prompt.strip(), required=True)]

    for index, mandate in enumerate(mandates, 1):
        mandate.id = f"M{index}"
    return mandates


def load_mandates(path: Path) -> list[Mandate]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("mandates")
    if not isinstance(data, list):
        raise ValueError("mandates file must contain a list or an object with a mandates list")

    mandates: list[Mandate] = []
    for index, item in enumerate(data, 1):
        if isinstance(item, str):
            mandates.append(Mandate(id=f"M{index}", text=item, required=True))
            continue
        if not isinstance(item, dict):
            raise ValueError(f"mandate {index} must be a string or object")
        text = str(item.get("text", "")).strip()
        if not text:
            raise ValueError(f"mandate {index} is missing text")
        mandates.append(
            Mandate(
                id=str(item.get("id") or f"M{index}"),
                text=text,
                required=_as_bool(item.get("required", True), default=True),
            )
        )

    ids = [m.id for m in mandates]
    if len(ids) != len(set(ids)):
        raise ValueError("mandate ids must be unique")
    return mandates


def _run_process(
    cmd: Sequence[str],
    cwd: Path,
    timeout: float,
) -> tuple[str, int | None, str, str, str, float]:
    command = shlex.join([str(part) for part in cmd])
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [str(part) for part in cmd],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return command, proc.returncode, proc.stdout or "", proc.stderr or "", "", time.monotonic() - started
    except FileNotFoundError as exc:
        return command, None, "", "", str(exc), time.monotonic() - started
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        return command, None, stdout, stderr, f"timeout after {timeout:g}s", time.monotonic() - started
    except Exception as exc:
        return command, None, "", "", str(exc), time.monotonic() - started


def run_check(
    name: str,
    cmd: Sequence[str],
    cwd: Path,
    timeout: float,
    required: bool = True,
) -> CheckResult:
    command, returncode, stdout, stderr, error, duration = _run_process(cmd, cwd, timeout)
    passed = returncode == 0 and not error
    return CheckResult(
        name=name,
        command=command,
        passed=passed,
        required=required,
        returncode=returncode,
        duration_s=duration,
        stdout=stdout,
        stderr=stderr,
        error=error,
    )


def _git(workspace: Path, args: Sequence[str]) -> tuple[int, str, str, str]:
    command, returncode, stdout, stderr, error, _ = _run_process(
        ["git", *args], workspace, 60
    )
    return returncode if returncode is not None else 1, stdout, stderr, error


def collect_git_info(workspace: Path, baseline: str | None = None) -> GitInfo:
    workspace = Path(workspace).expanduser().resolve()
    returncode, stdout, stderr, error = _git(workspace, ["rev-parse", "--show-toplevel"])
    if returncode != 0:
        return GitInfo(error=stderr.strip() or error or "not a git repository")

    root = stdout.strip()
    base = (baseline or "").strip()
    if not base:
        returncode, stdout, stderr, error = _git(workspace, ["rev-parse", "HEAD"])
        if returncode != 0:
            return GitInfo(root=root, error=stderr.strip() or error or "cannot resolve HEAD")
        base = stdout.strip()

    returncode, _, stderr, error = _git(workspace, ["rev-parse", "--verify", base])
    if returncode != 0:
        return GitInfo(
            root=root,
            baseline=base,
            error=stderr.strip() or error or f"invalid baseline: {base}",
        )

    status_rc, status_out, _, _ = _git(workspace, ["status", "--porcelain"])
    diff_stat_rc, diff_stat_out, _, _ = _git(
        workspace, ["diff", "--stat", base, "--", "."]
    )
    changed_rc, changed_out, _, _ = _git(
        workspace, ["diff", "--name-only", base, "--", "."]
    )
    untracked_rc, untracked_out, _, _ = _git(
        workspace, ["ls-files", "--others", "--exclude-standard", "--", "."]
    )
    test_status_rc, test_status_out, _, _ = _git(
        workspace, ["diff", "--name-status", base, "--", "tests"]
    )
    test_diff_rc, test_diff_out, _, _ = _git(
        workspace, ["diff", "--unified=0", base, "--", "tests"]
    )
    patch_rc, patch_out, _, _ = _git(
        workspace, ["diff", "--binary", base, "--", "."]
    )

    errors = []
    if status_rc != 0:
        errors.append("git status failed")
    if diff_stat_rc != 0:
        errors.append("git diff --stat failed")
    if changed_rc != 0:
        errors.append("git diff --name-only failed")
    if untracked_rc != 0:
        errors.append("git ls-files failed")
    if test_status_rc != 0:
        errors.append("git diff --name-status tests failed")
    if test_diff_rc != 0:
        errors.append("git diff tests failed")
    if patch_rc != 0:
        errors.append("git diff patch failed")

    return GitInfo(
        root=root,
        baseline=base,
        status=status_out,
        diff_stat=diff_stat_out,
        changed_files=[line for line in changed_out.splitlines() if line.strip()],
        untracked_files=[line for line in untracked_out.splitlines() if line.strip()],
        test_name_status=[line for line in test_status_out.splitlines() if line.strip()],
        test_diff=test_diff_out,
        diff_patch=patch_out,
        error="; ".join(errors),
    )


def test_integrity_check(workspace: Path, git_info: GitInfo) -> CheckResult:
    if git_info.error:
        return CheckResult(
            name="test_integrity",
            command="git diff inspection",
            passed=True,
            required=False,
            stdout="Skipped because git baseline information is unavailable.",
            error=git_info.error,
        )

    issues: list[str] = []
    warnings: list[str] = []
    changed_tests: set[str] = set()
    new_tests: set[str] = set()

    for line in git_info.test_name_status:
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status, path = parts[0], parts[1]
        changed_tests.add(path)
        if status.startswith("D"):
            issues.append(f"deleted test file: {path}")

    for rel in git_info.untracked_files:
        if rel.startswith("tests/") and rel.endswith(".py"):
            new_tests.add(rel)

    for line in git_info.test_diff.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added = line[1:]
            for label, pattern in FORBIDDEN_TEST_PATTERNS:
                if pattern.search(added):
                    issues.append(f"added {label}: {added.strip()[:160]}")
        elif line.startswith("-"):
            removed = line[1:]
            if re.match(r"^\s*(?:async\s+)?def test_", removed):
                issues.append(f"removed test function: {removed.strip()[:160]}")
            elif re.search(r"\bassert\b", removed):
                warnings.append(f"removed assertion: {removed.strip()[:160]}")

    for rel in sorted(changed_tests | new_tests):
        if not rel.startswith("tests/") or not rel.endswith(".py"):
            continue
        path = Path(workspace) / rel
        if not path.is_file():
            continue
        if rel in new_tests:
            for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                for label, pattern in FORBIDDEN_TEST_PATTERNS:
                    if pattern.search(line):
                        issues.append(f"{rel}:{lineno}: {label}")

    if changed_tests:
        warnings.append("changed test files: " + ", ".join(sorted(changed_tests)))
    if new_tests:
        warnings.append("new test files: " + ", ".join(sorted(new_tests)))

    lines = [f"FAIL: {issue}" for issue in issues]
    lines.extend(f"WARN: {warning}" for warning in warnings)
    return CheckResult(
        name="test_integrity",
        command="git diff inspection",
        passed=not issues,
        required=True,
        stdout="\n".join(lines),
        error="" if not issues else "test integrity violations detected",
    )


def protected_files_check(git_info: GitInfo, protected: Sequence[str]) -> CheckResult:
    if git_info.error:
        return CheckResult(
            name="protected_files",
            command="git diff inspection",
            passed=True,
            required=False,
            stdout="Skipped because git baseline information is unavailable.",
            error=git_info.error,
        )

    changed = set(git_info.changed_files) | set(git_info.untracked_files)
    hits: list[str] = []
    for raw in protected:
        path = raw.strip().lstrip("./")
        if not path:
            continue
        prefix = path.rstrip("/") + "/"
        if path in changed or any(item.startswith(prefix) for item in changed):
            hits.append(path)

    return CheckResult(
        name="protected_files",
        command="git diff inspection",
        passed=not hits,
        required=True,
        stdout="\n".join(f"changed protected file: {path}" for path in hits),
        error="" if not hits else "protected files changed",
    )


_HTML_BUTTON_RE = re.compile(r"<button\b(?P<attrs>[^>]*)>", re.IGNORECASE)
_HTML_ATTR_RE = re.compile(
    r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')"
)
_HTML_SCRIPT_RE = re.compile(r"<script\b[^>]*>(?P<body>.*?)</script>", re.IGNORECASE | re.DOTALL)
_JS_FUNCTION_RE = re.compile(r"function\s+([A-Za-z_$][\w$]*)\s*\(")
_ENTRY_PREFIXES = ("init", "start", "main", "boot", "setup")


def _html_attrs(raw: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _HTML_ATTR_RE.finditer(raw):
        value = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[match.group(1).lower()] = value
    return attrs


def _camel_case(name: str) -> str:
    parts = name.split("-")
    return parts[0] + "".join(part.title() for part in parts[1:])


def web_app_check(workspace: Path) -> CheckResult | None:
    """Generic smoke check for a self-contained HTML app.

    Catches two silent-failure classes that a syntax/feature check misses:
    an init function that is defined but never invoked, and buttons that are
    never wired to any handler.
    """
    index = Path(workspace) / "index.html"
    if not index.is_file():
        return None
    html = index.read_text(encoding="utf-8", errors="replace")
    if "<script" not in html.lower():
        return None
    if re.search(r"<script\b[^>]*\bsrc\s*=", html, re.IGNORECASE):
        return None

    scripts = "\n".join(match.group("body") for match in _HTML_SCRIPT_RE.finditer(html))
    if not scripts.strip():
        return None

    problems: list[str] = []

    for match in _JS_FUNCTION_RE.finditer(scripts):
        name = match.group(1)
        if not name.lower().startswith(_ENTRY_PREFIXES):
            continue
        if len(re.findall(rf"\b{re.escape(name)}\b", scripts)) <= 1:
            problems.append(
                f"init function {name}() is defined but never called or registered "
                "(invoke it on DOMContentLoaded or at the end of the script)"
            )

    aliases: dict[str, set[str]] = {}
    for match in re.finditer(
        r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*document\."
        r"(?:getElementById\(\s*['\"]([^'\"]+)['\"]\s*\)"
        r"|querySelector\(\s*['\"]#([^'\"]+)['\"]\s*\))",
        scripts,
    ):
        aliases.setdefault(match.group(2) or match.group(3), set()).add(match.group(1))

    delegated = bool(
        re.search(
            r"addEventListener\(\s*['\"]click['\"].{0,400}?(?:closest|matches)\(\s*['\"]button",
            scripts,
            re.DOTALL,
        )
    )
    if not delegated:
        for match in _HTML_BUTTON_RE.finditer(html):
            attrs = _html_attrs(match.group("attrs"))
            if "onclick" in attrs:
                continue
            label = attrs.get("id") or attrs.get("data-command") or "<anonymous>"
            data_attrs = [key for key in attrs if key.startswith("data-")]
            if data_attrs:
                missing = [
                    key
                    for key in data_attrs
                    if not re.search(
                        rf"dataset(?:\.{re.escape(_camel_case(key[5:]))}\b|\[\s*['\"]{re.escape(_camel_case(key[5:]))}['\"]\s*\])",
                        scripts,
                    )
                    and f"data-{key[5:]}" not in scripts
                ]
                if missing:
                    problems.append(
                        f"button {label} has {', '.join(missing)} but the script never reads it"
                    )
                continue
            button_id = attrs.get("id")
            if not button_id:
                problems.append("button has no id, data-* attribute, or onclick handler")
                continue
            wired = bool(
                re.search(
                    rf"(?:getElementById\(\s*['\"]{re.escape(button_id)}['\"]\s*\)"
                    rf"|querySelector\(\s*['\"]#{re.escape(button_id)}['\"]\s*\))"
                    rf"[^;]{{0,200}}?\.addEventListener\(",
                    scripts,
                    re.DOTALL,
                )
            )
            if not wired:
                wired = any(
                    re.search(
                        rf"\b{re.escape(alias)}\s*(?:\.addEventListener\(|\.onclick\s*=)",
                        scripts,
                    )
                    for alias in aliases.get(button_id, ())
                )
            if not wired:
                for class_name in attrs.get("class", "").split():
                    if re.search(
                        rf"querySelectorAll\(\s*['\"]\.{re.escape(class_name)}['\"]\s*\)"
                        rf".{{0,200}}?addEventListener\(",
                        scripts,
                        re.DOTALL,
                    ):
                        wired = True
                        break
            if not wired:
                problems.append(
                    f"button #{button_id} has no click handler "
                    "(add addEventListener or a data-command)"
                )

    return CheckResult(
        name="web_app_wiring",
        command="single-file HTML app inspection",
        passed=not problems,
        required=True,
        stdout="\n".join(problems),
        error="" if not problems else "web app initialization or button wiring is incomplete",
    )


def default_checks(workspace: Path) -> list[tuple[str, list[str]]]:
    workspace = Path(workspace)
    checks: list[tuple[str, list[str]]] = []

    python_targets = []
    if (workspace / "server.py").is_file():
        python_targets.append("server.py")
    if (workspace / "beep_locator").is_dir():
        python_targets.append("beep_locator")
    if python_targets:
        checks.append(("compileall", ["python3", "-m", "compileall", "-q", *python_targets]))

    tests_dir = workspace / "tests"
    if tests_dir.is_dir() and any(tests_dir.rglob("test_*.py")):
        checks.append(("pytest", ["python3", "-m", "pytest", "-q"]))

    if (workspace / "static" / "detector.js").is_file():
        checks.append(("node_check", ["node", "--check", "static/detector.js"]))

    if (workspace / "tests" / "detector.test.mjs").is_file():
        checks.append(("node_test", ["node", "--test", "tests/detector.test.mjs"]))

    return checks


def scan_async_warnings(checks: Sequence[CheckResult]) -> CheckResult | None:
    pytest_result = next((check for check in checks if check.name == "pytest"), None)
    if pytest_result is None:
        return None
    combined = f"{pytest_result.stdout}\n{pytest_result.stderr}"
    if "never awaited" not in combined:
        return None
    lines = [line for line in combined.splitlines() if "never awaited" in line or "app.py:" in line]
    return CheckResult(
        name="unawaited_coroutines",
        command="pytest output scan",
        passed=False,
        required=True,
        stdout="\n".join(lines[:20]),
        error="pytest reported un-awaited coroutines",
    )


def pytest_test_count_check(
    workspace: Path,
    minimum: int,
    timeout: float,
) -> CheckResult:
    command = ["python3", "-m", "pytest", "--collect-only", "-q"]
    result = run_check(
        "pytest_test_count",
        command,
        workspace,
        timeout,
        required=True,
    )
    if not result.passed:
        return result

    output = f"{result.stdout}\n{result.stderr}"
    match = re.search(r"(\d+)\s+tests?\s+collected", output)
    if match:
        count = int(match.group(1))
    else:
        count = len(
            {
                line.strip()
                for line in result.stdout.splitlines()
                if "::" in line and not line.startswith(("=", "_"))
            }
        )

    result.stdout = f"{count} tests collected (minimum {minimum}).\n{result.stdout}"
    if count < minimum:
        result.passed = False
        result.error = f"only {count} pytest tests collected; minimum is {minimum}"
    return result


def run_deterministic_checks(
    source_workspace: Path,
    check_workspace: Path,
    git_info: GitInfo,
    protected: Sequence[str],
    custom_commands: Sequence[tuple[str, list[str]]],
    timeout: float,
    min_pytest_tests: int = 0,
) -> list[CheckResult]:
    results: list[CheckResult] = []

    if git_info.error:
        results.append(
            CheckResult(
                name="git_baseline",
                command="git rev-parse",
                passed=True,
                required=False,
                stdout="Git-based checks skipped.",
                error=git_info.error,
            )
        )
    else:
        results.append(test_integrity_check(source_workspace, git_info))
        if protected:
            results.append(protected_files_check(git_info, protected))
        results.append(
            CheckResult(
                name="diff_stat",
                command="git diff --stat",
                passed=True,
                required=False,
                stdout=git_info.diff_stat,
            )
        )
        results.append(
            CheckResult(
                name="git_status",
                command="git status --porcelain",
                passed=True,
                required=False,
                stdout=git_info.status,
            )
        )
        if git_info.untracked_files:
            results.append(
                CheckResult(
                    name="untracked_files",
                    command="git ls-files --others --exclude-standard",
                    passed=True,
                    required=False,
                    stdout="\n".join(git_info.untracked_files),
                )
            )

    if min_pytest_tests > 0:
        results.append(pytest_test_count_check(check_workspace, min_pytest_tests, timeout))

    commands = default_checks(check_workspace) + list(custom_commands)
    if not commands:
        results.append(
            CheckResult(
                name="checks_configured",
                command="internal",
                passed=False,
                required=True,
                error="no checks found; pass --check-command",
            )
        )

    for index, (name, cmd) in enumerate(commands, 1):
        results.append(run_check(name or f"check-{index}", cmd, check_workspace, timeout))

    web_check = web_app_check(source_workspace)
    if web_check is not None:
        results.append(web_check)

    async_warning = scan_async_warnings(results)
    if async_warning is not None:
        results.append(async_warning)

    return results


def _ignore_copy(_directory: str, names: list[str]) -> list[str]:
    ignored: list[str] = []
    for name in names:
        if name in IGNORE_DIRS or name in SECRET_NAMES:
            ignored.append(name)
        elif name.startswith(SECRET_PREFIXES) or name.endswith(SECRET_SUFFIXES):
            ignored.append(name)
        elif name.endswith(IGNORE_SUFFIXES) or ".bak-" in name:
            ignored.append(name)
    return ignored


def copy_workspace(source: Path, destination: Path) -> Path:
    source = Path(source).expanduser().resolve()
    destination = Path(destination)
    if destination.exists():
        shutil.rmtree(destination)
    shutil.copytree(source, destination, ignore=_ignore_copy)
    return destination


def _manifest_ignored(rel: Path) -> bool:
    if any(part in IGNORE_DIRS for part in rel.parts[:-1]):
        return True
    name = rel.name
    if name in SECRET_NAMES:
        return True
    if name.startswith(SECRET_PREFIXES) or name.endswith(SECRET_SUFFIXES):
        return True
    if name.endswith(IGNORE_SUFFIXES) or ".bak-" in name:
        return True
    return False


def file_manifest(root: Path) -> dict[str, str]:
    root = Path(root)
    manifest: dict[str, str] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if _manifest_ignored(rel):
            continue
        manifest[rel.as_posix()] = _sha256(path)
    return manifest


def compare_manifests(
    before: dict[str, str], after: dict[str, str]
) -> tuple[list[str], list[str], list[str]]:
    changed = sorted(key for key in before.keys() & after.keys() if before[key] != after[key])
    removed = sorted(before.keys() - after.keys())
    added = sorted(after.keys() - before.keys())
    return changed, removed, added


def _format_mandates(mandates: Sequence[Mandate]) -> str:
    lines = []
    for mandate in mandates:
        kind = "required" if mandate.required else "optional"
        lines.append(f"- {mandate.id} [{kind}]: {mandate.text}")
    return "\n".join(lines)


def _format_checks(checks: Sequence[CheckResult]) -> str:
    lines: list[str] = []
    for check in checks:
        status = "PASS" if check.passed else "FAIL"
        kind = "required" if check.required else "informational"
        lines.append(f"- {check.name} [{status}, {kind}]: {check.command}")
        if check.error:
            lines.append(f"  error: {check.error}")
        if check.stdout.strip():
            lines.append("  stdout:")
            lines.append(_indent(_clip_text(check.stdout, 4000)))
        if check.stderr.strip():
            lines.append("  stderr:")
            lines.append(_indent(_clip_text(check.stderr, 4000)))
    return "\n".join(lines)


def _indent(text: str, prefix: str = "    ") -> str:
    return "\n".join(prefix + line for line in text.splitlines())


def build_file_evidence(
    workspace: Path,
    paths: Sequence[str],
    *,
    max_file_chars: int = 60000,
    max_total_chars: int = 60000,
) -> str:
    parts: list[str] = []
    total = 0
    seen: set[str] = set()
    skipped_suffixes = {".md", ".png", ".jpg", ".jpeg", ".gif", ".wav", ".pyc"}
    for raw in paths:
        if not raw or raw in seen:
            continue
        seen.add(raw)
        if raw.startswith((".orchestrator/", "data/")):
            continue
        keep_doc = Path(raw).name in {"TODO.md", "README.md"}
        if Path(raw).suffix.lower() in skipped_suffixes and not keep_doc:
            continue
        path = workspace / raw
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        block = f"--- FILE: {raw} ---\n{_clip_text(text, max_file_chars)}\n"
        if total + len(block) > max_total_chars:
            remaining = max_total_chars - total
            if remaining <= 200:
                break
            block = block[:remaining] + "\n... [file evidence truncated]\n"
        parts.append(block)
        total += len(block)
        if total >= max_total_chars:
            break
    return "\n".join(parts) if parts else "(no file evidence available)"


def verifier_evidence_paths(workspace: Path, git_info: GitInfo) -> list[str]:
    """Choose current source/document files to embed for the verifier."""
    candidates = [*git_info.changed_files, *git_info.untracked_files]
    candidates.extend(["README.md", "TODO.md", "pyproject.toml", "setup.cfg", "requirements.txt"])

    if not any(Path(raw).suffix.lower() == ".py" for raw in candidates if raw):
        returncode, stdout, _, _ = _git(workspace, ["ls-files"])
        if returncode == 0:
            candidates.extend(stdout.splitlines())

    allowed_suffixes = {
        ".py",
        ".md",
        ".txt",
        ".toml",
        ".cfg",
        ".ini",
        ".html",
        ".htm",
        ".css",
        ".js",
        ".mjs",
    }
    evidence: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        rel = raw.strip().lstrip("./")
        if not rel or rel in seen:
            continue
        seen.add(rel)
        if rel.startswith((".orchestrator/", "data/")):
            continue
        name = Path(rel).name
        if name.startswith("debug_") or ".bak" in name or ".orig" in name:
            continue
        if "pytest_cache" in Path(rel).parts or Path(rel).suffix.lower() not in allowed_suffixes:
            continue
        if not (workspace / rel).is_file():
            continue
        evidence.append(rel)
    return evidence


def build_verifier_prompt(
    original_prompt: str,
    mandates: Sequence[Mandate],
    git_info: GitInfo,
    checks: Sequence[CheckResult],
    todo_present: bool,
    file_evidence: str = "",
) -> str:
    return f"""You are an independent verifier. Do not edit existing project files.
The workspace is a disposable copy. If you need scratch files, put them under
.orchestrator/scratch/.

You must independently verify every mandate below. Do not trust any implementer
summary; none is provided. Read the code, run the required commands, and check
the actual behavior.

MANDATORY INSPECTION PROTOCOL
The current file evidence below is authoritative and was read from the
verification workspace. Base your verdict on it, not on the original prompt.
The original prompt describes the starting state, not necessarily the current
state. When reading the baseline diff, lines beginning with '-' are removed code
and lines beginning with '+' are current code. Do not treat removed lines as present.
You have tools. Use them when the embedded evidence is insufficient or when you
need to verify runtime behavior. If you use tools, inspect the actual current
files rather than inferring from the prompt. A report that contradicts the
current file evidence is invalid.

MANDATE CHECKLIST
{_format_mandates(mandates)}

ORIGINAL PROMPT
<<<ORIGINAL_PROMPT_BEGIN>>>
{original_prompt.strip()}
<<<ORIGINAL_PROMPT_END>>>

BASELINE
- baseline: {git_info.baseline or "unavailable"}
- status:
{_indent(git_info.status or "(clean or unavailable)")}
- diff stat:
{_indent(git_info.diff_stat or "(no diff or unavailable)")}
- baseline diff: .orchestrator/implementer.diff
- git status: .orchestrator/git-status.txt
- diff stat: .orchestrator/diff-stat.txt

BASELINE DIFF (inline, clipped; '-' removed, '+' current)
{_clip_text(git_info.diff_patch or "(no diff or unavailable)", 12000)}

CURRENT FILE EVIDENCE (authoritative; read from the verification workspace)
{file_evidence or "(no file evidence available)"}

DETERMINISTIC CHECK RESULTS
{_format_checks(checks)}

TODO.md PRESENT: {todo_present}

VERIFICATION RULES
1. A required mandate must be PASS. Anything else fails the gate.
2. An optional mandate may be PASS, or DEFERRED only if TODO.md exists and
   actually covers it. FAIL and UNKNOWN fail the gate.
3. UNKNOWN means you could not establish the result; it fails closed.
4. Re-run the key commands yourself. Do not rely only on the provided results.
5. Check that tests were not deleted, skipped, xfailed, trivialized, or weakened.
   Compare test files against .orchestrator/implementer.diff. New test files are
   allowed in greenfield work; do not set test_integrity.weakened=true merely
   because tests are new or show as untracked. Flag weakening only when a
   baseline test was deleted, skipped, xfailed, or had assertions removed or
   trivialized.
6. Check that no placeholder or simulated implementation remains where the
   mandate requires real behavior.
7. Evidence must name files, line numbers, commands, and observed output.
8. The deterministic check results are authoritative. If they establish a
   mandate, mark it PASS even if you did not re-run the command yourself.
   Use the embedded current file evidence to verify source-level mandates; only
   mark UNKNOWN when neither the checks nor the evidence establish the result.
9. Reserve your final 3 steps to emit the required JSON verdict so the run never ends at max_steps without a report.
10. Return JSON only. Do not use markdown fences or add prose outside the JSON.

REQUIRED JSON SCHEMA
{{
  "overall": "pass" or "fail",
  "mandates": [
    {{
      "id": "M1",
      "status": "pass" or "fail" or "unknown" or "deferred",
      "evidence": ["file:line ...", "command ..."],
      "issues": ["specific unresolved problem"]
    }}
  ],
  "test_integrity": {{
    "weakened": false,
    "notes": "what you checked"
  }},
  "unresolved": ["mandate ids or issue summaries"]
}}
"""


def parse_verifier_report(text: str) -> dict[str, Any] | None:
    if not text or not text.strip():
        return None

    candidates: list[str] = []
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if fenced:
        candidates.append(fenced.group(1))
    candidates.append(text)

    for candidate in candidates:
        start = candidate.find("{")
        while start != -1:
            try:
                obj, _ = json.JSONDecoder().raw_decode(candidate[start:])
            except json.JSONDecodeError:
                start = candidate.find("{", start + 1)
                continue
            if isinstance(obj, dict) and ("mandates" in obj or "overall" in obj):
                return obj
            start = candidate.find("{", start + 1)
    return None


def _normalize_status(value: Any) -> str:
    return str(value or "").strip().lower()


def _status_map(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = report.get("mandates")
    result: dict[str, dict[str, Any]] = {}
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            mandate_id = str(item.get("id") or "").strip()
            if mandate_id:
                result[mandate_id] = item
    elif isinstance(raw, dict):
        for key, value in raw.items():
            if isinstance(value, dict):
                item = dict(value)
            else:
                item = {"status": value}
            item.setdefault("id", key)
            result[str(key)] = item
    return result


_CITATION_RE = re.compile(
    r"(?:file:)?"
    r"(?P<path>[A-Za-z0-9_./-]+\.(?:html?|css|m?js|jsx|ts|tsx|py|md|json|txt|sh|ya?ml))"
    r":(?P<start>\d+)(?:-(?P<end>\d+))?"
)


def invalid_verifier_citations(
    report: dict[str, Any] | None, workspace: Path
) -> list[str]:
    """Return verifier evidence citations that point at missing files or bad lines."""
    if not report:
        return []
    root = Path(workspace).resolve()
    invalid: list[str] = []
    for item in _status_map(report).values():
        evidence = item.get("evidence") or []
        if isinstance(evidence, str):
            evidence = [evidence]
        if not isinstance(evidence, list):
            continue
        for entry in evidence:
            for match in _CITATION_RE.finditer(str(entry)):
                citation = match.group(0)
                rel = match.group("path")
                start = int(match.group("start"))
                end = int(match.group("end") or start)
                target = (root / rel).resolve()
                try:
                    target.relative_to(root)
                except ValueError:
                    invalid.append(f"{citation} (outside workspace)")
                    continue
                if not target.is_file():
                    invalid.append(f"{citation} (missing file)")
                    continue
                try:
                    lines = len(
                        target.read_text(encoding="utf-8", errors="replace").splitlines()
                    )
                except OSError:
                    invalid.append(f"{citation} (unreadable file)")
                    continue
                if start < 1 or end < start or end > lines:
                    invalid.append(f"{citation} (file has {lines} lines)")
    return _unique(invalid)


def _report_issues(report: dict[str, Any] | None) -> list[str]:
    if not report:
        return []
    issues: list[str] = []
    for item in _status_map(report).values():
        raw = item.get("issues") or []
        if isinstance(raw, str):
            raw = [raw]
        if isinstance(raw, list):
            for issue in raw:
                issues.append(f"{item.get('id', '?')}: {issue}")
    unresolved = report.get("unresolved") or []
    if isinstance(unresolved, str):
        unresolved = [unresolved]
    if isinstance(unresolved, list):
        issues.extend(str(item) for item in unresolved)
    return issues


def gate_report(
    report: dict[str, Any] | None,
    mandates: Sequence[Mandate],
    checks: Sequence[CheckResult],
    *,
    todo_present: bool,
    verifier_status: str,
    verifier_read_only: bool,
) -> GateResult:
    failures: list[str] = []
    warnings: list[str] = []

    for check in checks:
        if check.required and not check.passed:
            detail = check.error or check.stderr or check.stdout
            failures.append(f"check {check.name} failed: {_clip_text(detail, 800).strip()}")
        elif not check.passed:
            detail = check.error or check.stderr or check.stdout
            warnings.append(f"informational check {check.name} failed: {_clip_text(detail, 400).strip()}")

    if verifier_status != "done":
        failures.append(f"verifier stopped with status={verifier_status}")
    if not verifier_read_only:
        failures.append("verifier modified existing workspace files")

    if report is None:
        failures.append("verifier did not return parseable JSON")
    else:
        overall = _normalize_status(report.get("overall"))
        if overall not in {"pass", "fail"}:
            failures.append("verifier report is missing overall=pass or overall=fail")
        elif overall == "fail":
            failures.append("verifier overall=fail")

        integrity = report.get("test_integrity")
        if not isinstance(integrity, dict):
            failures.append("verifier report is missing test_integrity")
        elif _as_bool(integrity.get("weakened"), default=False):
            failures.append("verifier reports weakened tests")

        unresolved = report.get("unresolved") or []
        if isinstance(unresolved, str):
            unresolved = [unresolved]
        if unresolved:
            failures.append("verifier unresolved: " + "; ".join(str(item) for item in unresolved))

        statuses = _status_map(report)
        for mandate in mandates:
            item = statuses.get(mandate.id)
            if item is None:
                failures.append(f"{mandate.id}: verifier returned no verdict")
                continue
            status = _normalize_status(item.get("status"))
            if mandate.required:
                if status != "pass":
                    failures.append(f"{mandate.id}: required mandate status={status or 'missing'}")
            elif status == "pass":
                continue
            elif status == "deferred":
                if not todo_present:
                    failures.append(f"{mandate.id}: deferred but TODO.md is missing")
            else:
                failures.append(f"{mandate.id}: optional mandate status={status or 'missing'}")

        expected = {mandate.id for mandate in mandates}
        extra = sorted(set(statuses) - expected)
        if extra:
            warnings.append("verifier returned unknown mandate ids: " + ", ".join(extra))

    return GateResult(
        passed=not failures,
        failures=_unique(failures),
        warnings=_unique(warnings),
    )


def gate_checks(checks: Sequence[CheckResult]) -> GateResult:
    failures: list[str] = []
    warnings: list[str] = []
    for check in checks:
        if check.required and not check.passed:
            detail = check.error or check.stderr or check.stdout
            failures.append(f"check {check.name} failed: {_clip_text(detail, 800).strip()}")
        elif not check.passed:
            detail = check.error or check.stderr or check.stdout
            warnings.append(f"informational check {check.name} failed: {_clip_text(detail, 400).strip()}")
    return GateResult(passed=not failures, failures=_unique(failures), warnings=_unique(warnings))


def _opencode_model(args: argparse.Namespace, agent: str) -> str | None:
    explicit = getattr(args, "opencode_model", None)
    if explicit:
        return str(explicit)
    specific = os.environ.get(f"CONTEXTCUT_OPENCODE_MODEL_{agent.upper()}", "").strip()
    if specific:
        return specific
    general = os.environ.get("CONTEXTCUT_OPENCODE_MODEL", "").strip()
    if general:
        return general
    native = getattr(args, "implementer_model", None)
    if agent == "plan":
        native = getattr(args, "verifier_model", None) or native
    if native and "/" in str(native):
        return str(native)
    return None


def run_agent(
    prompt: str,
    *,
    workspace: Path,
    model: str | None,
    base_url: str | None,
    api_key: str | None,
    max_steps: int,
    timeout: float,
    reasoning: str,
    max_tokens: int,
    ctx_limit: int,
    reasoning_budget_tokens: int | None = None,
    progress: Callable[[str], None],
    use_opencode: bool = False,
    agent_mode: str = "build",
    opencode_model: str | None = None,
    opencode_cache: bool = False,
) -> Any:
    if use_opencode:
        from coding_agent import run_opencode_task

        return run_opencode_task(
            prompt,
            workspace=workspace,
            agent=agent_mode,
            model=opencode_model,
            timeout=timeout,
            cache=opencode_cache,
            progress=progress,
        )

    from coding_agent import run_task

    return run_task(
        prompt,
        workspace=workspace,
        model=model,
        base_url=base_url,
        api_key=api_key,
        max_steps=max_steps,
        timeout=timeout,
        reasoning=reasoning,
        reasoning_budget_tokens=reasoning_budget_tokens,
        max_tokens=max_tokens,
        ctx_limit=ctx_limit,
        progress=progress,
    )


def _agent_result_dict(result: Any) -> dict[str, Any]:
    if hasattr(result, "to_dict"):
        return result.to_dict()
    if isinstance(result, dict):
        return result
    return {"status": "error", "output": str(result), "run_id": "", "log_path": ""}


def _copy_run_log(result: dict[str, Any], destination: Path) -> None:
    log_path = str(result.get("log_path") or "")
    if not log_path:
        return
    source = Path(log_path).expanduser()
    if source.is_file():
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


# ── Parallel implementers (git worktrees) ─────────────────────────────────────

MAX_PARALLEL_WORKERS = 4


def plan_subtasks(prompt: str, workers: int = 1) -> list[str]:
    """Split a multi-mandate prompt into independent per-worker work items.

    Returns ``[prompt]`` when there is nothing to split (fewer than 2 workers
    or fewer than 2 mandates); otherwise one focused subtask prompt per group
    of mandates, each carrying the full task for context.
    """
    workers = int(workers)
    if workers < 2:
        return [prompt]
    mandates = extract_mandates(prompt)
    if len(mandates) < 2:
        return [prompt]
    groups: list[list[Mandate]] = [[] for _ in range(min(workers, len(mandates)))]
    for index, mandate in enumerate(mandates):
        groups[index % len(groups)].append(mandate)
    subtasks: list[str] = []
    for group in groups:
        if not group:
            continue
        body = "\n".join(
            f"- [{mandate.id}] {mandate.text.strip()}" for mandate in group
        )
        subtasks.append(
            "Work ONLY on the assigned subset of the overall task. Touch only the "
            "files your subset needs; other workers own the rest.\n\n"
            f"YOUR SUBTASKS\n{body}\n\n"
            f"FULL TASK CONTEXT (do not implement the other items)\n{prompt.strip()}\n"
        )
    return subtasks if len(subtasks) > 1 else [prompt]


def _worker_patch(worktree: Path) -> tuple[bool, str, str]:
    """Return (ok, unified diff, error) for all changes inside *worktree*."""
    returncode, _stdout, stderr, error = _git(worktree, ["add", "-A", "--intent-to-add"])
    if returncode != 0:
        return False, "", f"git add -N failed: {stderr.strip() or error}"
    untracked = [
        line[3:].strip().strip('"')
        for line in (
            _git(worktree, ["status", "--porcelain"])[1] or ""
        ).splitlines()
        if line.startswith("?? ")
    ]
    if untracked:
        _git(worktree, ["reset", "-q", "--", *untracked])
    returncode, stdout, stderr, error = _git(worktree, ["diff"])
    if returncode != 0:
        return False, "", f"git diff failed: {stderr.strip() or error}"
    return True, stdout, ""


def _apply_worker_patch(workspace: Path, patch_path: Path) -> tuple[bool, str]:
    returncode, _stdout, stderr, error = _git(
        workspace, ["apply", "-p1", "--whitespace=nowarn", str(patch_path)]
    )
    if returncode == 0:
        return True, ""
    return False, stderr.strip() or error or f"git apply exited {returncode}"


def _remove_worktrees(workspace: Path, worktrees: Sequence[Path]) -> list[str]:
    errors: list[str] = []
    for worktree in worktrees:
        returncode, _stdout, stderr, error = _git(
            workspace, ["worktree", "remove", "--force", str(worktree)]
        )
        if returncode != 0 and worktree.exists():
            shutil.rmtree(worktree, ignore_errors=True)
            errors.append(f"worktree remove {worktree.name}: {stderr.strip() or error}")
    _git(workspace, ["worktree", "prune"])
    return errors


def run_parallel_implementers(
    subtasks: Sequence[str],
    *,
    workspace: Path,
    artifact_dir: Path,
    baseline: str | None,
    model: str | None,
    base_url: str | None,
    api_key: str | None,
    max_steps: int,
    timeout: float,
    reasoning: str,
    max_tokens: int,
    ctx_limit: int,
    reasoning_budget_tokens: int | None = None,
    progress: Callable[[str], None],
    use_opencode: bool = False,
    opencode_model: str | None = None,
    opencode_cache: bool = False,
    check_timeout: float = DEFAULT_CHECK_TIMEOUT,
) -> tuple[list[dict[str, Any]], list[CheckResult]]:
    """Run one implementer per subtask in an isolated ``git worktree``.

    Each worktree lives under ``artifact_dir / "worktrees"``; its changes are
    captured as a unified patch and applied to the main workspace in order.
    Worktrees are always removed before this returns, i.e. before
    ``collect_git_info`` and the deterministic/verifier gate run. A patch that
    does not apply yields ``CheckResult(name="worktree_merge", passed=False)``
    so the gate fails closed and triggers a fix cycle.
    """
    workspace = Path(workspace).expanduser().resolve()
    worktrees_root = artifact_dir / "worktrees"
    worktrees_root.mkdir(parents=True, exist_ok=True)

    returncode, _stdout, stderr, error = _git(workspace, ["rev-parse", "HEAD"])
    if returncode != 0:
        return [], [
            CheckResult(
                name="worktree_merge",
                command="git rev-parse HEAD",
                passed=False,
                error=f"parallel implementers need a committed git baseline: {stderr.strip() or error}",
            )
        ]

    created: list[Path] = []
    prepared: list[tuple[str, Path, Path]] = []
    setup_errors: list[str] = []
    for index, subtask in enumerate(subtasks, 1):
        worktree = worktrees_root / f"worker-{index}"
        patch_path = worktrees_root / f"worker-{index}.patch"
        _write_text(worktrees_root / f"worker-{index}.prompt.txt", subtask)
        ref = (baseline or "").strip() or "HEAD"
        returncode, _stdout, stderr, error = _git(
            workspace, ["worktree", "add", "--detach", str(worktree), ref]
        )
        if returncode != 0:
            setup_errors.append(f"worker-{index}: {stderr.strip() or error}")
            continue
        created.append(worktree)
        prepared.append((subtask, worktree, patch_path))

    results: list[dict[str, Any]] = []
    if prepared:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(prepared)
        ) as pool:
            futures = [
                pool.submit(
                    run_agent,
                    subtask,
                    workspace=worktree,
                    model=model,
                    base_url=base_url,
                    api_key=api_key,
                    max_steps=max_steps,
                    timeout=timeout,
                    reasoning=reasoning,
                    reasoning_budget_tokens=reasoning_budget_tokens,
                    max_tokens=max_tokens,
                    ctx_limit=ctx_limit,
                    progress=progress,
                    use_opencode=use_opencode,
                    agent_mode="build",
                    opencode_model=opencode_model,
                    opencode_cache=opencode_cache,
                )
                for subtask, worktree, _patch in prepared
            ]
            for (subtask, worktree, patch_path), future in zip(prepared, futures):
                try:
                    result = _agent_result_dict(future.result())
                except Exception as exc:
                    result = {
                        "status": "error",
                        "output": str(exc),
                        "run_id": "",
                        "log_path": "",
                    }
                results.append(result)
                progress(
                    f"[parallel] worker {worktree.name}: {result.get('status')} "
                    f"run={result.get('run_id')}"
                )
                ok, diff, err = _worker_patch(worktree)
                if not ok:
                    setup_errors.append(f"patch capture {worktree.name}: {err}")
                    continue
                _write_text(patch_path, diff)

    cleanup_errors = _remove_worktrees(workspace, created)

    checks: list[CheckResult] = []
    merge_errors = list(setup_errors) + list(cleanup_errors)
    applied = 0
    for index, result in enumerate(results, 1):
        status = str(result.get("status") or "unknown")
        checks.append(
            CheckResult(
                name=f"parallel_worker_{index}",
                command=f"implementer worker-{index}",
                passed=status == "done",
                required=True,
                stdout=f"status={status}; steps={result.get('steps')}",
                error="" if status == "done" else f"worker-{index} status={status}",
            )
        )
        patch_path = worktrees_root / f"worker-{index}.patch"
        if patch_path.is_file() and patch_path.read_text(encoding="utf-8").strip():
            ok, err = _apply_worker_patch(workspace, patch_path)
            if ok:
                applied += 1
            else:
                merge_errors.append(f"worker-{index} patch conflict: {err}")

    checks.append(
        CheckResult(
            name="worktree_merge",
            command="git apply worker patches",
            passed=not merge_errors,
            required=True,
            stdout=f"applied {applied}/{len(results)} worker patches",
            error="; ".join(merge_errors),
        )
    )
    return results, checks


def merge_parallel_results(
    results: Sequence[dict[str, Any]],
    merge_checks: Sequence[CheckResult],
) -> dict[str, Any]:
    """Collapse worker results into one implementer-style summary dict."""
    merge_ok = all(check.passed for check in merge_checks)
    statuses = [str(result.get("status") or "unknown") for result in results]
    done = bool(results) and all(status == "done" for status in statuses) and merge_ok
    steps = sum(int(result.get("steps") or 0) for result in results)
    output = "\n\n".join(
        f"worker-{index} ({result.get('status')}): {result.get('output') or ''}"
        for index, result in enumerate(results, 1)
    )
    return {
        "status": "done" if done else "incomplete",
        "run_id": ",".join(str(result.get("run_id") or "") for result in results),
        "steps": steps,
        "output": output,
        "log_path": "",
        "workers": statuses,
    }


def _write_git_artifacts(cycle_dir: Path, git_info: GitInfo) -> None:
    git_dir = cycle_dir / "git"
    git_dir.mkdir(parents=True, exist_ok=True)
    _write_text(git_dir / "baseline.txt", (git_info.baseline or "") + "\n")
    _write_text(git_dir / "status.txt", git_info.status or "")
    _write_text(git_dir / "diff-stat.txt", git_info.diff_stat or "")
    _write_text(git_dir / "diff.patch", git_info.diff_patch or "")
    _write_text(git_dir / "test.diff", git_info.test_diff or "")
    if git_info.error:
        _write_text(git_dir / "error.txt", git_info.error + "\n")


def _write_verifier_context(verifier_dir: Path, git_info: GitInfo) -> None:
    context_dir = verifier_dir / ".orchestrator"
    context_dir.mkdir(parents=True, exist_ok=True)
    _write_text(context_dir / "baseline.txt", (git_info.baseline or "") + "\n")
    _write_text(context_dir / "git-status.txt", git_info.status or "")
    _write_text(context_dir / "diff-stat.txt", git_info.diff_stat or "")
    _write_text(context_dir / "implementer.diff", git_info.diff_patch or "")
    _write_text(context_dir / "test.diff", git_info.test_diff or "")


def _save_checks(cycle_dir: Path, checks: Sequence[CheckResult]) -> None:
    check_dir = cycle_dir / "checks"
    check_dir.mkdir(parents=True, exist_ok=True)
    for index, check in enumerate(checks, 1):
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", check.name).strip("-") or f"check-{index}"
        _write_text(check_dir / f"{index:02d}-{safe}.stdout.txt", check.stdout or "")
        _write_text(check_dir / f"{index:02d}-{safe}.stderr.txt", check.stderr or "")
    _write_json(check_dir / "checks.json", [check.to_dict() for check in checks])


def build_fix_prompt(original_prompt: str, issues: Sequence[str]) -> str:
    bullets = "\n".join(f"- {issue}" for issue in issues) or "- No details were returned."
    return f"""The previous verification found these unresolved issues:
{bullets}

Fix only these gaps. Do not weaken tests. Preserve all completed work.

ORIGINAL MANDATE
{original_prompt.strip()}
"""


def _with_verification_commands(prompt: str, commands: Sequence[str]) -> str:
    """Surface the gate's check commands to the implementer so it can self-verify."""
    listing = "\n".join(f"- {command.strip()}" for command in commands if command.strip())
    if not listing:
        return prompt
    return f"""{prompt.rstrip()}

SELF-VERIFICATION (required)
Before you finish, run these commands from the workspace and fix every failure:
{listing}
If the workspace is a single-file web app, also make sure initialization runs on load and
every button is wired to a handler.
For large files (>300 lines), use read_file(start_line=..., end_line=...) instead of python3 -c line-slicing loops.
"""


def _run_is_finished(run_id: str) -> bool | None:
    events_path = DEFAULT_RUN_ROOT / run_id / "events.jsonl"
    if not events_path.is_file():
        return None
    try:
        for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "finish":
                return True
    except (OSError, json.JSONDecodeError):
        return None
    return False


def _run_tool_count(run_id: str) -> int:
    events_path = DEFAULT_RUN_ROOT / run_id / "events.jsonl"
    if not events_path.is_file():
        return 0
    count = 0
    try:
        for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if event.get("type") == "tool":
                count += 1
    except (OSError, json.JSONDecodeError):
        return 0
    return count


def _run_cycle(
    *,
    cycle: int,
    args: argparse.Namespace,
    original_prompt: str,
    mandates: Sequence[Mandate],
    artifact_dir: Path,
    baseline: str | None,
    run_implementer: bool,
    run_verifier: bool,
    previous_issues: Sequence[str],
    progress: Callable[[str], None],
) -> dict[str, Any]:
    cycle_dir = artifact_dir / "cycles" / f"cycle-{cycle}"
    cycle_dir.mkdir(parents=True, exist_ok=True)
    source = Path(args.workspace).expanduser().resolve()

    implementer: dict[str, Any]
    implementer_changes: tuple[list[str], list[str], list[str]] = ([], [], [])
    parallel_checks: list[CheckResult] = []
    if run_implementer:
        prompt = original_prompt if cycle == 1 else build_fix_prompt(original_prompt, previous_issues)
        prompt = _with_verification_commands(prompt, args.check_command)
        _write_text(cycle_dir / "implementer" / "prompt.txt", prompt)
        use_opencode = bool(getattr(args, "use_opencode", False))
        before_implementer = file_manifest(source)
        parallel_workers = max(1, int(getattr(args, "parallel_workers", 1) or 1))
        subtasks = plan_subtasks(prompt, parallel_workers) if parallel_workers > 1 else [prompt]
        if len(subtasks) > 1:
            progress(
                f"[cycle {cycle}] parallel implementers: {len(subtasks)} worktree "
                f"workers (of max {parallel_workers})"
            )
            try:
                worker_results, parallel_checks = run_parallel_implementers(
                    subtasks,
                    workspace=source,
                    artifact_dir=cycle_dir,
                    baseline=baseline,
                    model=args.implementer_model,
                    base_url=args.base_url,
                    api_key=args.api_key,
                    max_steps=args.implementer_max_steps,
                    timeout=args.implementer_timeout,
                    reasoning=args.reasoning,
                    max_tokens=args.max_tokens,
                    ctx_limit=args.ctx_limit,
                    reasoning_budget_tokens=getattr(args, "reasoning_budget_tokens", None),
                    progress=progress,
                    use_opencode=use_opencode,
                    opencode_model=_opencode_model(args, "build"),
                    opencode_cache=bool(getattr(args, "opencode_cache", False)),
                    check_timeout=args.check_timeout,
                )
            except Exception as exc:
                worker_results = []
                parallel_checks = [
                    CheckResult(
                        name="worktree_merge",
                        command="parallel implementers",
                        passed=False,
                        error=f"parallel run failed: {exc}",
                    )
                ]
            implementer = merge_parallel_results(worker_results, parallel_checks)
            for index, result in enumerate(worker_results, 1):
                _write_json(cycle_dir / "implementer" / f"worker-{index}.json", result)
                _copy_run_log(result, cycle_dir / "implementer" / f"worker-{index}-events.jsonl")
        else:
            progress(
                f"[cycle {cycle}] implementer start "
                f"({'opencode agent=build' if use_opencode else 'native'})"
            )
            try:
                result = run_agent(
                    prompt,
                    workspace=source,
                    model=args.implementer_model,
                    base_url=args.base_url,
                    api_key=args.api_key,
                    max_steps=args.implementer_max_steps,
                    timeout=args.implementer_timeout,
                    reasoning=args.reasoning,
                    reasoning_budget_tokens=getattr(args, "reasoning_budget_tokens", None),
                    max_tokens=args.max_tokens,
                    ctx_limit=args.ctx_limit,
                    progress=progress,
                    use_opencode=use_opencode,
                    agent_mode="build",
                    opencode_model=_opencode_model(args, "build"),
                    opencode_cache=bool(getattr(args, "opencode_cache", False)),
                )
                implementer = _agent_result_dict(result)
            except Exception as exc:
                implementer = {"status": "error", "output": str(exc), "run_id": "", "log_path": ""}
        implementer_changes = compare_manifests(before_implementer, file_manifest(source))
        _write_json(cycle_dir / "implementer" / "result.json", implementer)
        _copy_run_log(implementer, cycle_dir / "implementer" / "events.jsonl")
        progress(
            f"[cycle {cycle}] implementer {implementer.get('status')} "
            f"run={implementer.get('run_id')} steps={implementer.get('steps')}"
        )
        _narrate_handoff(
            args,
            artifact_dir,
            "implementer",
            f"Cycle {cycle}: {implementer.get('status')} in "
            f"{implementer.get('steps')} steps. {_brief_text(implementer.get('output'))}",
            f"cycle-{cycle:02d}",
            progress,
        )
    else:
        implementer = {
            "status": "not-run",
            "run_id": args.implementer_run_id or "",
            "output": "Existing workspace verified without running an implementer.",
            "log_path": "",
        }
        _write_json(cycle_dir / "implementer" / "result.json", implementer)

    git_info = collect_git_info(source, baseline)
    _write_git_artifacts(cycle_dir, git_info)
    if git_info.error:
        progress(f"[cycle {cycle}] git: {git_info.error}")

    check_workspace = copy_workspace(source, cycle_dir / "check-workspace")
    custom_commands = [
        (f"custom-{index}", shlex.split(command))
        for index, command in enumerate(args.check_command, 1)
        if command.strip()
    ]
    checks = run_deterministic_checks(
        source,
        check_workspace,
        git_info,
        args.protected,
        custom_commands,
        args.check_timeout,
        args.min_pytest_tests,
    )
    checks.extend(parallel_checks)
    _save_checks(cycle_dir, checks)
    progress(f"[cycle {cycle}] deterministic checks: {sum(1 for c in checks if not c.passed)} failed")

    if run_implementer:
        impl_status = str(implementer.get("status") or "unknown")
        impl_done = impl_status == "done"
        checks.append(
            CheckResult(
                name="implementer_done",
                command="coding agent result",
                passed=impl_done,
                required=True,
                stdout=f"status={impl_status}; steps={implementer.get('steps')}",
                error=""
                if impl_done
                else f"implementer did not finish successfully (status={impl_status})",
            )
        )
        impl_changed, impl_removed, impl_added = implementer_changes
        made_changes = bool(impl_changed or impl_removed or impl_added)
        checks.append(
            CheckResult(
                name="implementer_changed_workspace",
                command="workspace manifest comparison",
                passed=made_changes,
                required=True,
                stdout="\n".join(
                    [
                        *(f"modified: {path}" for path in impl_changed),
                        *(f"removed: {path}" for path in impl_removed),
                        *(f"added: {path}" for path in impl_added),
                    ]
                ),
                error=""
                if made_changes
                else "implementer finished without changing any workspace files",
            )
        )
        _save_checks(cycle_dir, checks)

    failed_checks = [check for check in checks if not check.passed]
    _narrate_handoff(
        args,
        artifact_dir,
        "execution",
        f"Cycle {cycle}: {len(failed_checks)} of {len(checks)} checks failed. "
        f"{_brief_text('; '.join(f'{check.name}: {check.error}' for check in failed_checks if check.error))}",
            f"cycle-{cycle:02d}",

        progress,
    )

    verifier: dict[str, Any]
    verifier_report: dict[str, Any] | None = None
    verifier_read_only = True
    verifier_status = "not-run"
    gate: GateResult

    deterministic_blockers = [
        check for check in checks
        if check.required and not check.passed and check.name in {"implementer_changed_workspace", "pytest", "compileall", "pytest_test_count"}
    ]
    # also fast-fail when implementer itself didn't finish or any required deterministic check failed
    hard_fail = any(
        check.required and not check.passed and check.name in {
            "implementer_changed_workspace", "implementer_done", "pytest", "compileall",
            "pytest_test_count", "node_test", "node_check", "web_app_wiring", "worktree_merge",
        }
        for check in checks
    )

    if run_verifier and hard_fail:
        progress(f"[cycle {cycle}] fast-fail: skipping LLM verifier because deterministic gates failed")
        verifier_status = "skipped-fast-fail"
        verifier = {
            "status": verifier_status,
            "run_id": "",
            "output": "Verifier skipped: deterministic gate failures present; fix those first.",
            "log_path": "",
        }
        _write_json(cycle_dir / "verifier" / "result.json", verifier)
        gate = gate_checks(checks)
        gate_data = gate.to_dict()
        _narrate_handoff(
            args,
            artifact_dir,
            "gate",
            f"Cycle {cycle}: gate {'passed' if gate_data.get('passed') else 'failed'} (fast-fail). "
            f"{_brief_text('; '.join(gate_data.get('failures') or []))}",
            f"cycle-{cycle:02d}",
            progress,
        )
        cycle_report = {
            "cycle": cycle,
            "implementer": implementer,
            "git": git_info.to_dict(),
            "checks": [check.to_dict() for check in checks],
            "verifier": {
                "status": verifier_status,
                "run_id": verifier.get("run_id"),
                "read_only": verifier_read_only,
                "report": verifier_report,
            },
            "gate": gate.to_dict(),
            "artifacts": str(cycle_dir),
            "fast_fail": True,
        }
        _write_json(cycle_dir / "cycle-report.json", cycle_report)
        if not args.keep_workspaces:
            shutil.rmtree(check_workspace, ignore_errors=True)
        return cycle_report

    if run_verifier:
        verifier_dir = copy_workspace(source, cycle_dir / "verifier-workspace")
        _write_verifier_context(verifier_dir, git_info)
        before_manifest = file_manifest(verifier_dir)
        evidence_paths = verifier_evidence_paths(source, git_info)
        file_evidence = build_file_evidence(verifier_dir, evidence_paths)
        verifier_prompt = build_verifier_prompt(
            original_prompt,
            mandates,
            git_info,
            checks,
            (source / "TODO.md").is_file(),
            file_evidence,
        )
        _write_text(cycle_dir / "verifier" / "prompt.txt", verifier_prompt)
        use_opencode = bool(getattr(args, "use_opencode", False))
        progress(
            f"[cycle {cycle}] verifier start "
            f"({'opencode agent=plan' if use_opencode else 'native'})"
        )
        try:
            result = run_agent(
                verifier_prompt,
                workspace=verifier_dir,
                model=args.verifier_model or args.implementer_model,
                base_url=args.base_url,
                api_key=args.api_key,
                max_steps=args.verifier_max_steps,
                timeout=args.verifier_timeout,
                reasoning=args.verifier_reasoning,
                reasoning_budget_tokens=getattr(args, "reasoning_budget_tokens", None),
                max_tokens=args.verifier_max_tokens,
                ctx_limit=args.ctx_limit,
                progress=progress,
                use_opencode=use_opencode,
                agent_mode="plan",
                opencode_model=_opencode_model(args, "plan"),
                opencode_cache=bool(getattr(args, "opencode_cache", False)),
            )
            verifier = _agent_result_dict(result)
        except Exception as exc:
            verifier = {"status": "error", "output": str(exc), "run_id": "", "log_path": ""}

        after_manifest = file_manifest(verifier_dir)
        changed, removed, added = compare_manifests(before_manifest, after_manifest)
        verifier_read_only = not changed and not removed
        read_only_check = CheckResult(
            name="verifier_read_only",
            command="manifest comparison",
            passed=verifier_read_only,
            required=True,
            stdout="\n".join(
                [*(f"modified: {path}" for path in changed), *(f"removed: {path}" for path in removed)]
            ),
            error="" if verifier_read_only else "verifier modified existing files",
        )
        if added:
            read_only_check.stdout = (
                (read_only_check.stdout + "\n" if read_only_check.stdout else "")
                + "added files: "
                + ", ".join(added)
            )
        checks.append(read_only_check)

        tool_count = _run_tool_count(str(verifier.get("run_id") or ""))
        has_evidence = bool(file_evidence and file_evidence != "(no file evidence available)")
        has_diff = bool(git_info.diff_patch.strip())
        inspected = tool_count > 0 or has_evidence or has_diff
        inspection_check = CheckResult(
            name="verifier_inspected",
            command="coding run event and evidence inspection",
            passed=inspected,
            required=True,
            stdout=(
                f"tool calls: {tool_count}; "
                f"file evidence: {'yes' if has_evidence else 'no'}; "
                f"baseline diff: {'yes' if has_diff else 'no'}"
            ),
            error="" if inspected else "verifier made no tool calls and no file or diff evidence was embedded",
        )
        checks.append(inspection_check)
        _save_checks(cycle_dir, checks)

        _write_json(cycle_dir / "verifier" / "result.json", verifier)
        _copy_run_log(verifier, cycle_dir / "verifier" / "events.jsonl")
        verifier_report = parse_verifier_report(str(verifier.get("output") or ""))
        _write_json(
            cycle_dir / "verifier" / "report.json",
            verifier_report if verifier_report is not None else {"parse_error": True, "raw_output": verifier.get("output")},
        )
        invalid_citations = invalid_verifier_citations(verifier_report, source)
        checks.append(
            CheckResult(
                name="verifier_evidence_valid",
                command="verifier citation validation",
                passed=not invalid_citations,
                required=True,
                stdout="\n".join(invalid_citations),
                error=""
                if not invalid_citations
                else "verifier cited missing files or out-of-range lines",
            )
        )
        _save_checks(cycle_dir, checks)
        verifier_status = str(verifier.get("status") or "unknown")
        progress(
            f"[cycle {cycle}] verifier {verifier_status} "
            f"run={verifier.get('run_id')} steps={verifier.get('steps')}"
        )
        verdict = str((verifier_report or {}).get("overall") or verifier_status)
        concerns = [
            *((verifier_report or {}).get("unresolved") or []),
            *(issue for mandate in ((verifier_report or {}).get("mandates") or []) for issue in (mandate.get("issues") or [])),
        ]
        _narrate_handoff(
            args,
            artifact_dir,
            "reviewer",
            f"Cycle {cycle}: review verdict {verdict}. {_brief_text('; '.join(concerns))}",
            f"cycle-{cycle:02d}",
            progress,
        )
        gate = gate_report(
            verifier_report,
            mandates,
            checks,
            todo_present=(source / "TODO.md").is_file(),
            verifier_status=verifier_status,
            verifier_read_only=verifier_read_only,
        )
    else:
        verifier = {
            "status": "not-run",
            "run_id": "",
            "output": "Verifier skipped.",
            "log_path": "",
        }
        _write_json(cycle_dir / "verifier" / "result.json", verifier)
        gate = gate_checks(checks)

    gate_data = gate.to_dict()
    _narrate_handoff(
        args,
        artifact_dir,
        "gate",
        f"Cycle {cycle}: gate {'passed' if gate_data.get('passed') else 'failed'}. "
        f"{_brief_text('; '.join(gate_data.get('failures') or []))}",
            f"cycle-{cycle:02d}",

        progress,
    )

    cycle_report = {
        "cycle": cycle,
        "implementer": implementer,
        "git": git_info.to_dict(),
        "checks": [check.to_dict() for check in checks],
        "verifier": {
            "status": verifier_status,
            "run_id": verifier.get("run_id"),
            "read_only": verifier_read_only,
            "report": verifier_report,
        },
        "gate": gate.to_dict(),
        "artifacts": str(cycle_dir),
    }
    _write_json(cycle_dir / "cycle-report.json", cycle_report)

    if not args.keep_workspaces:
        shutil.rmtree(check_workspace, ignore_errors=True)
        verifier_workspace = cycle_dir / "verifier-workspace"
        shutil.rmtree(verifier_workspace, ignore_errors=True)

    return cycle_report


def _resolve_prompt(args: argparse.Namespace) -> str:
    positional = " ".join(args.prompt).strip()
    option = (args.prompt_text or "").strip()
    if args.prompt_file and (positional or option):
        raise SystemExit("pass either --prompt-file or prompt text, not both")
    if positional and option:
        raise SystemExit("pass either a positional prompt or --prompt, not both")
    if args.prompt_file:
        return Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    if option:
        return option
    if positional:
        return positional
    raise SystemExit("a prompt, --prompt, or --prompt-file is required")


def _resolve_baseline(args: argparse.Namespace, workspace: Path) -> str | None:
    if args.baseline:
        return args.baseline
    info = collect_git_info(workspace, None)
    return info.baseline or None


def _check_dirty_workspace(workspace: Path, allow_dirty: bool) -> None:
    if allow_dirty:
        return
    info = collect_git_info(workspace, None)
    if info.error:
        return
    if info.status.strip():
        raise SystemExit(
            "workspace has uncommitted changes; commit/stash them or pass --allow-dirty "
            "(use --mode verify to audit an existing dirty workspace)"
        )


def orchestrate(args: argparse.Namespace, original_prompt: str) -> dict[str, Any]:
    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        raise SystemExit(f"workspace is not a directory: {workspace}")

    mandates = load_mandates(Path(args.mandates_file).expanduser()) if args.mandates_file else extract_mandates(original_prompt)
    if not mandates:
        raise SystemExit("no mandates were found")

    if args.mode == "run":
        _check_dirty_workspace(workspace, args.allow_dirty)
    elif args.implementer_run_id and not args.allow_running:
        finished = _run_is_finished(args.implementer_run_id)
        if finished is False:
            raise SystemExit(
                f"implementer run {args.implementer_run_id} is still active; wait for it to finish "
                "or pass --allow-running"
            )

    artifact_root = Path(args.artifacts_dir).expanduser()
    orchestration_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    artifact_dir = artifact_root / orchestration_id
    artifact_dir.mkdir(parents=True, exist_ok=False)

    _write_text(artifact_dir / "original_prompt.txt", original_prompt.rstrip() + "\n")
    _write_json(artifact_dir / "mandates.json", [mandate.to_dict() for mandate in mandates])

    baseline = _resolve_baseline(args, workspace)
    progress = _make_progress(args.quiet)
    progress(f"[orchestrator] id={orchestration_id}")
    progress(f"[orchestrator] workspace={workspace}")
    progress(f"[orchestrator] mode={args.mode} baseline={baseline or 'unavailable'}")
    _narrate_handoff(
        args,
        artifact_dir,
        "orchestrator",
        f"Starting {args.mode} in {workspace.name}.",
        "start",
        progress,
    )

    max_cycles = 1 if args.mode in {"verify", "check"} else args.max_cycles
    cycles: list[dict[str, Any]] = []
    previous_issues: list[str] = []

    for cycle in range(1, max_cycles + 1):
        cycle_report = _run_cycle(
            cycle=cycle,
            args=args,
            original_prompt=original_prompt,
            mandates=mandates,
            artifact_dir=artifact_dir,
            baseline=baseline,
            run_implementer=args.mode == "run",
            run_verifier=args.mode != "check",
            previous_issues=previous_issues,
            progress=progress,
        )
        cycles.append(cycle_report)
        if cycle_report["gate"]["passed"]:
            break
        previous_issues = _unique(
            [*cycle_report["gate"]["failures"], *_report_issues(cycle_report["verifier"]["report"])]
        )
        if args.mode != "run":
            break

    final_gate = cycles[-1]["gate"] if cycles else {"passed": False, "failures": ["no cycles ran"], "warnings": []}
    handoff = _finalize_handoff(args, artifact_dir)
    report = {
        "orchestration": {
            "id": orchestration_id,
            "mode": args.mode,
            "workspace": str(workspace),
            "baseline": baseline,
            "implementer_model": args.implementer_model,
            "verifier_model": args.verifier_model or args.implementer_model,
            "use_opencode": bool(getattr(args, "use_opencode", False)),
            "opencode_model": _opencode_model(args, "build"),
            "opencode_model_verifier": _opencode_model(args, "plan"),
            "opencode_cache": bool(getattr(args, "opencode_cache", False)),
            "artifacts": str(artifact_dir),
            "handoff_audio_url": handoff.get("audio_url") if handoff else None,
            "handoff_replay_url": handoff.get("replay_url") if handoff else None,
            "handoff_audio_path": handoff.get("audio_path") if handoff else None,
        },
        "overall": "pass" if final_gate["passed"] else "fail",
        "failures": final_gate["failures"],
        "warnings": final_gate["warnings"],
        "mandates": [mandate.to_dict() for mandate in mandates],
        "cycles": cycles,
    }
    _write_json(artifact_dir / "final-report.json", report)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    else:
        print(f"ORCHESTRATION {report['overall'].upper()}")
        print(f"Artifacts: {artifact_dir}")
        if handoff:
            print(f"Handoff audio: {handoff['replay_url']}")
            print(f"Handoff file: {handoff['audio_path']}")
        for failure in report["failures"]:
            print(f"FAIL: {failure}")
        for warning in report["warnings"]:
            print(f"WARN: {warning}")

    return report


def _make_progress(quiet: bool) -> Callable[[str], None]:
    def progress(message: str) -> None:
        if not quiet:
            print(message, file=sys.stderr, flush=True)

    return progress


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run an implementer and an independent verifier with a hard gate.",
        allow_abbrev=False,
    )
    parser.add_argument("prompt", nargs="*", help="implementer task")
    parser.add_argument("--prompt", dest="prompt_text", default=None, help="implementer task text")
    parser.add_argument("--prompt-file", type=Path, help="read the original prompt from a file")
    parser.add_argument("--mandates-file", type=Path, help="JSON mandate checklist")
    parser.add_argument("--workspace", default=None, help="project workspace")
    parser.add_argument(
        "--mode",
        choices=("run", "verify", "check"),
        default="run",
        help="run implementer+verifier, verify existing work, or only run checks",
    )
    parser.add_argument("--baseline", default=None, help="git baseline commit")
    parser.add_argument("--implementer-run-id", default=None, help="existing implementer run id")
    parser.add_argument("--implementer-model", default=None)
    parser.add_argument("--verifier-model", default=None)
    parser.add_argument(
        "--use-opencode",
        action="store_true",
        default=_env_flag("CONTEXTCUT_USE_OPENCODE"),
        help="route implementer/verifier turns through `opencode run` (env: CONTEXTCUT_USE_OPENCODE)",
    )
    parser.add_argument(
        "--opencode-model",
        default=os.environ.get("CONTEXTCUT_OPENCODE_MODEL", "").strip() or None,
        help="model for `opencode run --model` (provider/model); per-agent overrides via "
        "CONTEXTCUT_OPENCODE_MODEL_BUILD / CONTEXTCUT_OPENCODE_MODEL_PLAN",
    )
    parser.add_argument(
        "--opencode-cache",
        action="store_true",
        default=_env_flag("CONTEXTCUT_OPENCODE_CACHE"),
        help="pass -c to `opencode run` to continue the last session "
        "(env: CONTEXTCUT_OPENCODE_CACHE)",
    )
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--implementer-max-steps", type=int, default=DEFAULT_IMPLEMENTER_STEPS)
    parser.add_argument("--verifier-max-steps", type=int, default=DEFAULT_VERIFIER_STEPS)
    parser.add_argument("--implementer-timeout", type=float, default=DEFAULT_IMPLEMENTER_TIMEOUT)
    parser.add_argument("--verifier-timeout", type=float, default=DEFAULT_VERIFIER_TIMEOUT)
    parser.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS)
    parser.add_argument("--verifier-max-tokens", type=int, default=DEFAULT_VERIFIER_MAX_TOKENS)
    parser.add_argument("--ctx-limit", type=int, default=DEFAULT_CTX_LIMIT)
    parser.add_argument("--reasoning", default="default")
    parser.add_argument("--verifier-reasoning", default="default")
    parser.add_argument(
        "--reasoning-budget-tokens",
        type=int,
        default=None,
        help="Strata thinking budget in tokens (default 256; 0 disables)",
    )
    parser.add_argument("--max-cycles", type=int, default=2)
    parser.add_argument(
        "--parallel-workers",
        type=int,
        default=1,
        help="run up to N concurrent git-worktree implementers for multi-mandate "
        "prompts (default 1 = single implementer, max 4)",
    )
    parser.add_argument("--check-timeout", type=float, default=DEFAULT_CHECK_TIMEOUT)
    parser.add_argument("--check-command", action="append", default=[], help="custom check command")
    parser.add_argument(
        "--min-pytest-tests",
        type=int,
        default=0,
        help="require at least this many collected pytest tests",
    )
    parser.add_argument("--protected", action="append", default=[], help="path that must not change")
    parser.add_argument("--artifacts-dir", default=str(DEFAULT_ARTIFACT_ROOT))
    parser.add_argument(
        "--tts-live",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="synthesize role-tagged handoffs and announce them to the dashboard",
    )
    parser.add_argument(
        "--tts-announce",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="POST handoff segments to the dashboard for browser playback",
    )
    parser.add_argument(
        "--tts-local-play",
        action="store_true",
        help="also play handoffs on the Ubuntu host via CONTEXTCUT_TTS_PLAYER",
    )
    parser.add_argument(
        "--replay",
        metavar="ARTIFACT_DIR",
        default=None,
        help="play a previous orchestration's handoff.wav and exit",
    )
    parser.add_argument("--allow-dirty", action="store_true", help="allow dirty workspace in run mode")
    parser.add_argument("--allow-running", action="store_true", help="verify an active implementer run")
    parser.add_argument(
        "--keep-workspaces",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="keep check and verifier workspace copies",
    )
    parser.add_argument("--json", action="store_true", help="print the final report as JSON")
    parser.add_argument("--quiet", action="store_true", help="suppress progress output")
    parser.add_argument("--dry-run", action="store_true", help="print resolved configuration")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.replay:
            return _replay_handoff(Path(args.replay))
        if not args.workspace:
            parser.error("--workspace is required unless --replay is used")
        original_prompt = _resolve_prompt(args)
        if args.max_cycles < 1:
            parser.error("--max-cycles must be at least 1")
        if args.parallel_workers < 1:
            parser.error("--parallel-workers must be at least 1")
        if args.parallel_workers > MAX_PARALLEL_WORKERS:
            parser.error(f"--parallel-workers must be at most {MAX_PARALLEL_WORKERS}")
        if args.dry_run:
            workspace = Path(args.workspace).expanduser().resolve()
            print(
                json.dumps(
                    {
                        "mode": args.mode,
                        "workspace": str(workspace),
                        "baseline": args.baseline,
                        "implementer_model": args.implementer_model,
                        "verifier_model": args.verifier_model or args.implementer_model,
                        "use_opencode": args.use_opencode,
                        "opencode_model": _opencode_model(args, "build"),
                        "opencode_model_verifier": _opencode_model(args, "plan"),
                        "opencode_cache": args.opencode_cache,
                        "tts_live": args.tts_live,
                        "tts_announce": args.tts_announce,
                        "tts_local_play": args.tts_local_play,
                        "implementer_max_steps": args.implementer_max_steps,
                        "verifier_max_steps": args.verifier_max_steps,
                        "implementer_timeout": args.implementer_timeout,
                        "verifier_timeout": args.verifier_timeout,
                        "ctx_limit": args.ctx_limit,
                        "max_cycles": args.max_cycles,
                        "parallel_workers": args.parallel_workers,
                        "checks": [
                            {"name": name, "command": command}
                            for name, command in default_checks(workspace)
                        ],
                        "custom_checks": args.check_command,
                        "min_pytest_tests": args.min_pytest_tests,
                        "protected": args.protected,
                    },
                    indent=2,
                )
            )
            return 0
        report = orchestrate(args, original_prompt)
        return 0 if report["overall"] == "pass" else 1
    except SystemExit:
        raise
    except Exception as exc:
        print(f"orchestrator error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
