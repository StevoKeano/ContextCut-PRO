"""
agent_handler.py — LangChain agent for ContextCut-PRO.

Uses the new `create_agent` API from LangChain 1.3+ (langgraph-based).
All tools call ContextCut-PRO internals directly.
"""

import io
import os
import re
from collections import deque
import json
import uuid
import hashlib
import shlex
import tokenize
import subprocess
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import concurrent.futures

from langchain.tools import tool
from langchain_openai import ChatOpenAI
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage, ToolMessage
from langchain_core.callbacks import BaseCallbackHandler
from diffusion.client import chat_client_kwargs
from qdrant_proxy_final import qdrant_context
from untrusted_content import (
    BEGIN_PREFIX,
    SAFETY_WARNING,
    UNTRUSTED_GUIDANCE,
    wrap_untrusted,
)
from capabilities import CAPABILITIES_BLURB, capabilities_text
import context_mode_sandbox
from agent_policy import (
    CommandNeedsApproval,
    CommandPolicyError,
    SECRET_DIRS,
    SECRET_NAMES,
    SECRET_PREFIXES,
    SECRET_SUFFIXES,
    is_private_url,
    is_sensitive_path,
    parse_command,
)

try:
    from langgraph.checkpoint.memory import InMemorySaver
    from langchain.agents.middleware import (
        AgentMiddleware,
        AgentState,
        HumanInTheLoopMiddleware,
    )

    _AGENT_CHECKPOINTER = InMemorySaver()
except Exception:  # pragma: no cover - optional dependency drift
    InMemorySaver = None
    AgentMiddleware = None
    AgentState = None
    HumanInTheLoopMiddleware = None
    _AGENT_CHECKPOINTER = None

_DEEP_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2)
MAX_WRITE_BYTES = int(os.environ.get("AGENT_MAX_WRITE_BYTES", str(2 * 1024 * 1024)))
MAX_LIST_ENTRIES = int(os.environ.get("AGENT_MAX_LIST_ENTRIES", "2000"))
MAX_WEB_RESULTS = 10
MAX_TOP_K = 20


def _env_int(name: str, default: int) -> int:
    """Parse an integer env var, falling back to *default* when invalid."""
    try:
        return int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return default


# Context tuning: keep large tool results small but allow full agent answers.
_configured_agent_max_tokens = _env_int("CONTEXTCUT_MAX_TOKENS", 16384)
AGENT_MAX_TOKENS = (
    _configured_agent_max_tokens if _configured_agent_max_tokens > 0 else 16384
)
TOOL_OUTPUT_MAX_CHARS = _env_int("CONTEXTCUT_TOOL_OUTPUT_MAX_CHARS", 4000)
READ_FILE_OUTPUT_MAX_CHARS = _env_int("CONTEXTCUT_READ_FILE_OUTPUT_MAX_CHARS", 12000)
SEARCH_OUTPUT_MAX_CHARS = _env_int("CONTEXTCUT_SEARCH_OUTPUT_MAX_CHARS", 6000)
TOOL_TURN_MAX_TOKENS = _env_int("CONTEXTCUT_TOOL_TURN_MAX_TOKENS", AGENT_MAX_TOKENS)
AGENT_RECURSION_LIMIT = max(25, _env_int("CONTEXTCUT_AGENT_RECURSION_LIMIT", 150))
TOOL_TURN_REASONING = os.environ.get(
    "CONTEXTCUT_TOOL_TURN_REASONING", "none"
).strip().lower()
if TOOL_TURN_REASONING in {"", "default", "off", "none", "false"}:
    TOOL_TURN_REASONING = ""

EMPTY_STOP_RECOVERY_LIMIT = max(
    0, min(2, _env_int("CONTEXTCUT_EMPTY_STOP_RETRIES", 2))
)
EMPTY_STOP_RECOVERY_MESSAGE = (
    "You stopped without finishing or summarizing. Check whether all requested steps "
    "are complete; if any remain, call the next tool now, otherwise provide a brief "
    "completion summary."
)

INSPECTION_BUDGET = 2
INSPECTION_TOOL_NAMES = {"read_file", "list_dir", "grep", "find_files"}
MUTATING_FILE_TOOL_NAMES = {"append_file", "write_file"}
INSPECTION_BUDGET_MESSAGE = (
    "Inspection budget reached (2 reads). Do not run more read/python inspection "
    "commands—call append_file or write_file now."
)

_TOOL_OUTPUT_LIMITS = {
    "read_file": READ_FILE_OUTPUT_MAX_CHARS,
    "vector_search": SEARCH_OUTPUT_MAX_CHARS,
}

WRITE_CHUNK_MAX_LINES = 120
WRITE_CHUNK_MAX_CHARS = 4500
TOOL_MESSAGE_OUTPUT_MAX_CHARS = 2500
MESSAGE_OUTPUT_CLAMPED_TOOLS = frozenset({"read_file", "shell_exec", "run_python"})
HISTORICAL_WRITE_PAYLOAD_MAX_CHARS = 400
HISTORICAL_WRITE_ARG_KEYS = frozenset({"content", "code", "new_str"})
RECENT_MESSAGES_PRESERVED = 4
TOOL_TURN_LOOKBACK = 3
READ_SLICE_TOOL_NAMES = frozenset({"read_file", "shell_exec"})
REPEAT_READ_MESSAGE = "Already in context—proceed directly to writing the next chunk."
MAX_THINKING_TOKENS_FIRST_TURN = 3072
MAX_THINKING_TOKENS_TOOL_TURN = 1536
MAX_TURN_MAX_TOKENS = AGENT_MAX_TOKENS
STRATA_REASONING_BUDGET_TOKENS = _env_int("CONTEXTCUT_REASONING_BUDGET_TOKENS", 256)
THINKING_BUDGET_KEYS = (
    "thinking_budget",
    "budget_tokens",
    "max_thinking_tokens",
    "reasoning_budget_tokens",
)
REPEAT_PYTHON_MESSAGE = "Already executed—do not re-read; call append_file now."
TAIL_CONTEXT_LINES = 30
TAIL_CONTEXT_MARKER = "[harness tail context]"
APPEND_INTENT_RE = re.compile(
    r"\b(append(?:_file)?|appending|extend(?:ing)?|continue|continuing|"
    r"add(?:\s+(?:a\s+)?module)?|add(?:\s+to)?)\b",
    re.IGNORECASE,
)
APPEND_TARGET_PATH_RE = re.compile(
    r"(?<![\w])(?:[A-Za-z]:[\\/]|~?[\\/])?[\w.\-]+(?:[\\/][\w.\-]+)*"
    r"\.[A-Za-z][A-Za-z0-9_]*\b"
)


def _is_strata_model(model_name=None, upstream=None, provider=None) -> bool:
    name = str(model_name or "").lower()
    host = str(upstream or "").lower()
    prov = str(provider or "").lower()
    return (
        name.startswith("deepseek")
        or "ds4" in name
        or "strata" in host
        or "strata" in prov
        or "deepseek" in prov
    )


def reasoning_request_overrides(
    value,
    model_name=None,
    upstream=None,
    provider=None,
    tool_turn=False,
) -> dict:
    normalized = str(value or "").strip().lower()
    if not _is_strata_model(model_name, upstream, provider):
        if normalized and normalized != "default":
            return {"reasoning_effort": normalized}
        return {}
    if tool_turn or normalized in {"none", "off", "false"}:
        return {"enable_thinking": False}
    if normalized in {"", "default"}:
        overrides = {"reasoning_effort": 1}
    else:
        budgets = {"low": 1, "medium": 20, "high": 50, "max": 100}
        if normalized in budgets:
            overrides = {"reasoning_effort": budgets[normalized]}
        else:
            try:
                budget = max(1, min(100, int(normalized)))
            except (TypeError, ValueError):
                budget = 1
            overrides = {"reasoning_effort": budget}
    if STRATA_REASONING_BUDGET_TOKENS > 0:
        overrides["reasoning_budget_tokens"] = STRATA_REASONING_BUDGET_TOKENS
    return overrides


def describe_reasoning_overrides(
    value,
    model_name=None,
    upstream=None,
    provider=None,
    tool_turn=False,
) -> str:
    overrides = reasoning_request_overrides(
        value,
        model_name=model_name,
        upstream=upstream,
        provider=provider,
        tool_turn=tool_turn,
    )
    if overrides.get("enable_thinking") is False:
        return "thinking disabled"
    budget = overrides.get("reasoning_effort")
    if budget is not None:
        return f"budget {budget}"
    return "provider default"


def tool_output_limit(tool_name: str | None) -> int:
    """Return the max characters kept for *tool_name* (0 disables the cap)."""
    return _TOOL_OUTPUT_LIMITS.get(tool_name or "", TOOL_OUTPUT_MAX_CHARS)


def clamp_tool_output(text: str, limit: int) -> str:
    """Head+tail clamp *text* to roughly *limit* characters.

    Keeps 60% of the head and 40% of the tail so error tracebacks and
    untrusted-content end markers survive. Existing markers stay intact
    because only the middle is replaced.
    """
    if limit <= 0 or len(text) <= limit:
        return text
    marker = f"\n… [output truncated: {len(text):,} chars total] …\n"
    budget = max(2, limit - len(marker))
    head = int(budget * 0.6)
    tail = budget - head
    return text[:head] + marker + text[-tail:]


_ACTIVE_SESSION_ID: str | None = None


def set_active_session_id(session_id: str | None) -> None:
    """Record the live agent session id for tool-output interception.

    The live agent tool execution loop calls this before running an agent so
    that ``clamp_tool_output_message`` can route large tool outputs through
    ``context_mode_sandbox.intercept_tool_output``. Passing ``None`` clears it.
    """
    global _ACTIVE_SESSION_ID
    _ACTIVE_SESSION_ID = session_id


def get_active_session_id() -> str | None:
    """Return the session id recorded by :func:`set_active_session_id`."""
    return _ACTIVE_SESSION_ID


def clamp_tool_output_message(tool_name: str | None, text: str, session_id: str | None = None) -> str:
    """Clamp a ToolMessage string, capping read_file/shell_exec at 2,500 chars."""
    # Context Mode interception: large tool outputs are indexed in full and
    # replaced with a truncation directive + BM25 snippets (see
    # context_mode_sandbox.intercept_tool_output). Small outputs pass through.
    # Interception only runs when a session_id is provided (or the
    # CONTEXT_MODE_INTERCEPT env flag is set); otherwise the pure truncation
    # behaviour is preserved.
    if session_id or os.environ.get("CONTEXT_MODE_INTERCEPT") == "1":
        try:
            text = context_mode_sandbox.intercept_tool_output(tool_name or "", text, session_id=session_id or "default")
        except Exception:
            pass
    if tool_name not in MESSAGE_OUTPUT_CLAMPED_TOOLS:
        return clamp_tool_output(text, tool_output_limit(tool_name))
    limit = TOOL_MESSAGE_OUTPUT_MAX_CHARS
    if limit <= 0 or len(text) <= limit:
        return text
    marker = "... [0 lines truncated] ..."
    budget = max(2, limit - len(marker))
    head = int(budget * 0.6)
    tail = budget - head
    removed = text[head : len(text) - tail] if tail else text[head:]
    truncated_lines = len(removed.splitlines()) or 1
    marker = f"... [{truncated_lines} lines truncated] ..."
    budget = max(2, limit - len(marker))
    head = int(budget * 0.6)
    tail = budget - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def thinking_budget_ceiling(messages) -> int:
    """Hard cap for thinking tokens, independent of the latest message role."""
    if any(isinstance(m, ToolMessage) for m in messages or []):
        return MAX_THINKING_TOKENS_TOOL_TURN
    return MAX_THINKING_TOKENS_FIRST_TURN


def cap_thinking_budget(extra_body: dict, ceiling: int) -> bool:
    """Clamp every token-budget field in ``extra_body`` to ``ceiling``."""
    changed = False
    for key in THINKING_BUDGET_KEYS + ("reasoning_effort",):
        value = extra_body.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if value > ceiling:
            extra_body[key] = ceiling
            changed = True
    return changed


def normalize_python_code(code) -> str:
    """Normalize code by joining significant token strings."""
    ignored = {
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.COMMENT,
        tokenize.ENCODING,
    }
    text = str(code or "")
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        return "".join(token.string for token in tokens if token.type not in ignored)
    except (tokenize.TokenError, IndentationError):
        return re.sub(r"\s+", "", text)


def python_code_hash(code) -> str:
    return hashlib.sha256(normalize_python_code(code).encode("utf-8")).hexdigest()


def python_reads_files(code) -> bool:
    """True for snippets that inspect file contents or line ranges."""
    text = str(code or "")
    return bool(
        re.search(
            r"\bopen\s*\(|\.read\s*\(|\.read_text\s*\(|\.readlines\s*\(|splitlines\s*\(",
            text,
        )
    )


def _write_chunk_error(tool_name: str, content: str) -> str | None:
    """Return a rejection reason when a single write exceeds the chunk limits."""
    text = content or ""
    lines = len(text.splitlines())
    chars = len(text)
    if lines <= WRITE_CHUNK_MAX_LINES and chars <= WRITE_CHUNK_MAX_CHARS:
        return None
    return (
        f"{tool_name} error: chunk too large ({lines} lines, {chars} chars; "
        f"max {WRITE_CHUNK_MAX_LINES} lines / {WRITE_CHUNK_MAX_CHARS} chars). "
        "Write/append in <= 100-line modular chunks."
    )


def _count_file_lines(path: Path) -> int:
    try:
        return len(path.read_text(encoding="utf-8").splitlines())
    except Exception:
        return 0


def _line_number(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _read_slice_key(name: str | None, args: dict) -> tuple | None:
    """Build the identity of a read slice for per-session deduplication."""
    if name not in READ_SLICE_TOOL_NAMES:
        return None
    path = ""
    for key in ("path", "file", "file_path", "filename"):
        if args.get(key):
            path = str(args[key])
            break
    start_line = _line_number(args.get("start_line", args.get("start", 0)))
    end_line = _line_number(args.get("end_line", args.get("end", 0)))
    if not path:
        command = str(args.get("command") or "")
        range_match = re.search(r"-n\s*['\"]?(\d+),(\d+)p", command)
        if range_match:
            start_line, end_line = _line_number(range_match.group(1)), _line_number(
                range_match.group(2)
            )
        path_match = re.search(
            r"(?:cat|sed|head|tail|less|nl)\s+(?:-[^\s]+\s+)*"
            r"(?:['\"][^'\"]*['\"]\s+)?([^\s;|&]+)",
            command,
        )
        if not path_match:
            return None
        path = path_match.group(1)
    return (name, path, start_line, end_line)


def compact_historical_write_payloads(messages: list) -> list:
    """Replace large write arguments in old AIMessages with compact receipts."""
    cutoff = len(messages) - RECENT_MESSAGES_PRESERVED
    if cutoff <= 0:
        return messages
    updated = []
    changed = False
    for index, message in enumerate(messages):
        if index >= cutoff or not isinstance(message, AIMessage):
            updated.append(message)
            continue
        tool_calls = getattr(message, "tool_calls", None) or []
        new_calls = []
        message_changed = False
        for call in tool_calls:
            if isinstance(call, dict) and isinstance(call.get("args"), dict):
                args = call["args"]
                new_args = dict(args)
                call_changed = False
                for key in HISTORICAL_WRITE_ARG_KEYS:
                    val = new_args.get(key)
                    if isinstance(val, str) and len(val) > HISTORICAL_WRITE_PAYLOAD_MAX_CHARS:
                        new_args[key] = f"<written to disk: {len(val)} chars>"
                        call_changed = True
                if call_changed:
                    call = {**call, "args": new_args}
                    message_changed = True
            new_calls.append(call)
        if message_changed:
            message = message.model_copy(update={"tool_calls": new_calls})
            changed = True
        updated.append(message)
    return updated if changed else messages


def inject_session_checkpoint(messages: list, session_id: str | None = None) -> list:
    """Wire ``build_compaction_snapshot`` into the compaction path.

    When historical turns have been compacted, prepend a ``<session_checkpoint>``
    message (built from the session's Context Mode event journal) so the
    compacted turns retain the checkpoint block. Returns *messages* unchanged
    when no session id is active or the snapshot is unavailable.
    """
    sid = session_id or get_active_session_id()
    if not sid:
        return messages
    try:
        import context_mode_store

        snapshot = context_mode_store.build_compaction_snapshot(sid)
    except Exception:
        return messages
    if not snapshot or not snapshot.strip():
        return messages
    checkpoint = HumanMessage(content=snapshot, name="session_checkpoint")
    insert_at = 1 if messages and isinstance(messages[0], SystemMessage) else 0
    return list(messages[:insert_at]) + [checkpoint] + list(messages[insert_at:])


def _tool_call_field(request, field: str, default=None):
    tool_call = getattr(request, "tool_call", None) if request is not None else None
    if tool_call is None:
        return default
    if isinstance(tool_call, dict):
        return tool_call.get(field, default)
    return getattr(tool_call, field, default)


def _tool_name(tool) -> str | None:
    if isinstance(tool, dict):
        return tool.get("name")
    return getattr(tool, "name", None)


def _run_python_writes_to_disk(code) -> bool:
    text = str(code or "")
    if any(
        marker in text
        for marker in (
            ".write_text(",
            ".write_bytes(",
            "os.replace(",
            "os.rename(",
        )
    ):
        return True
    if "shutil." in text:
        return True
    if "Path(" in text and ".write" in text:
        return True
    for match in re.finditer(r"\bopen\s*\(([^)]*)\)", text):
        if re.search(r"['\"][wax][+bt]*['\"]", match.group(1), re.IGNORECASE):
            return True
    return False


def _tool_call_is_read_only(name: str | None, args: dict) -> bool:
    if name in INSPECTION_TOOL_NAMES:
        return True
    if name == "run_python":
        code = args.get("code", "")
        return python_reads_files(code) and not _run_python_writes_to_disk(code)
    return False


def _tool_call_writes_file(name: str | None, args: dict) -> bool:
    if name in MUTATING_FILE_TOOL_NAMES:
        return True
    if name == "run_python":
        return _run_python_writes_to_disk(args.get("code", ""))
    return False


def _tool_result_succeeded(result, name: str | None) -> bool:
    if result is None or getattr(result, "status", None) == "error":
        return False
    content = getattr(result, "content", result)
    if isinstance(content, str):
        lowered = content.strip().lower()
        if lowered.startswith(f"{str(name or '').lower()} error:"):
            return False
        if lowered.startswith("error:") or lowered.startswith("traceback"):
            return False
    return True


def _normalize_workspace(path: str | Path | None) -> Path:
    raw = str(path or "").strip()
    candidate = Path(raw).expanduser() if raw else Path.cwd()
    try:
        candidate = candidate.resolve()
    except OSError:
        candidate = Path.cwd().resolve()
    if candidate.is_file():
        candidate = candidate.parent
    return candidate


AGENT_WORKSPACE = _normalize_workspace(
    os.environ.get("CONTEXTCUT_AGENT_WORKSPACE")
    or os.environ.get("CONTEXTCUT_OPENCODE_WORKSPACE")
    or os.getcwd()
)


def set_agent_workspace(path: str | Path) -> Path:
    """Set the active workspace used to resolve relative tool paths."""
    global AGENT_WORKSPACE
    candidate = Path(path).expanduser().resolve()
    if not candidate.is_dir():
        raise ValueError(f"workspace is not a directory: {candidate}")
    AGENT_WORKSPACE = candidate
    os.environ["CONTEXTCUT_AGENT_WORKSPACE"] = str(candidate)
    return candidate


def resolve_agent_path(path: str | Path) -> Path:
    """Resolve *path* against AGENT_WORKSPACE when it is relative."""
    p = Path(str(path)).expanduser()
    if not p.is_absolute():
        p = AGENT_WORKSPACE / p
    return p.resolve()


def _append_target_from_text(text) -> str | None:
    content = str(text or "")
    if not APPEND_INTENT_RE.search(content):
        return None
    for match in APPEND_TARGET_PATH_RE.finditer(content):
        candidate = match.group(0).strip().strip("\"'`) ,;:")
        lowered = candidate.lower()
        if lowered.startswith(("http://", "https://", "www.")):
            continue
        if resolve_agent_path(candidate).is_file():
            return candidate
    return None


def _file_tail(path: str | Path, limit: int = TAIL_CONTEXT_LINES) -> dict | None:
    resolved = resolve_agent_path(path)
    if not resolved.is_file():
        return None
    try:
        with resolved.open("r", encoding="utf-8", errors="replace") as handle:
            count = 0
            tail = deque(maxlen=limit)
            for line in handle:
                count += 1
                tail.append(line)
    except OSError:
        return None
    if not tail:
        return None
    return {
        "path": str(path),
        "resolved": str(resolved),
        "start": count - len(tail) + 1,
        "end": count,
        "text": "".join(tail).rstrip("\r\n"),
    }


def _tail_context_note(tail: dict) -> str:
    return (
        f"{TAIL_CONTEXT_MARKER} resolved={tail['resolved']}\n"
        f"Tail of {tail['path']} (lines {tail['start']}-{tail['end']}):\n"
        f"{tail['text']}\n"
        "Tail is already in context; emit append_file on Turn 1 without inspection."
    )


def _tail_context_key(tail: dict) -> str:
    payload = f"{tail['resolved']}\n{tail['text']}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _stream_chunk_timeout_setting() -> float | None:
    """Return the per-chunk stream stall timeout in seconds.

    ``CONTEXTCUT_STREAM_CHUNK_TIMEOUT`` wins; otherwise the standard
    ``LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S`` is honored. The default is
    600s because slow local models can legitimately take ~2 minutes between
    chunks. Set either variable to ``0``/``none``/``off`` to disable.
    """
    raw = os.environ.get("CONTEXTCUT_STREAM_CHUNK_TIMEOUT")
    if raw is None:
        raw = os.environ.get("LANGCHAIN_OPENAI_STREAM_CHUNK_TIMEOUT_S")
    if raw is None or not raw.strip():
        return 600.0
    value = raw.strip().lower()
    if value in {"0", "none", "off", "false", "disable", "disabled"}:
        return None
    try:
        timeout = float(value)
    except ValueError:
        return 600.0
    return timeout if timeout > 0 else None


# ── Checkpoint Manager ─────────────────────────────────────────────────────────

_CHECKPOINT_DIR = Path.home() / ".contextcut" / "checkpoints"


class CheckpointManager:
    """File-based episodic checkpoint storage for agent task recovery."""

    def __init__(self, base_dir: str | Path = None):
        self.base_dir = Path(base_dir or _CHECKPOINT_DIR)

    def _task_dir(self, task_id: str) -> Path:
        d = self.base_dir / task_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _step_paths(self, task_id: str) -> list[Path]:
        d = self.base_dir / task_id
        if not d.exists():
            return []
        return sorted(p for p in d.glob("*.json") if p.stem.isdigit())

    def save_task_meta(self, task_id: str, data: dict) -> Path | None:
        """Persist task-level metadata (for example the original goal)."""
        path = self._task_dir(task_id) / ".task.json"
        existing = {}
        if path.exists():
            try:
                existing = json.loads(path.read_text())
            except (OSError, ValueError, TypeError):
                existing = {}
        payload = {**existing, **data}
        payload.setdefault("task_id", task_id)
        payload.setdefault("created", datetime.now().isoformat())
        payload["updated"] = datetime.now().isoformat()
        try:
            path.write_text(json.dumps(payload, indent=2, default=str))
            return path
        except (OSError, IOError, TypeError) as e:
            print(f"[checkpoint] meta save error for {task_id}: {e}", flush=True)
            return None

    def load_task_meta(self, task_id: str) -> dict | None:
        path = self.base_dir / task_id / ".task.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError, TypeError):
            return None

    def save(self, task_id: str, data: dict) -> Path | None:
        step = data.get("step_number", 1)
        # Guardrail: enforce monotonically increasing step_number
        latest = self.latest_step_number(task_id)
        if latest > 0 and step <= latest:
            raise ValueError(
                f"step_number must be greater than {latest} (got {step})"
            )
        try:
            path = self._task_dir(task_id) / f"{int(step):04d}.json"
            data["timestamp"] = data.get("timestamp") or datetime.now().isoformat()
            path.write_text(json.dumps(data, indent=2, default=str))
            return path
        except (OSError, IOError, TypeError) as e:
            print(f"[checkpoint] save error for {task_id}/{step}: {e}", flush=True)
            return None

    def load(self, task_id: str, step_number: int = None) -> dict | None:
        if step_number:
            path = self._task_dir(task_id) / f"{int(step_number):04d}.json"
            return json.loads(path.read_text()) if path.exists() else None
        paths = self._step_paths(task_id)
        return json.loads(paths[-1].read_text()) if paths else None

    def list_all(self, task_id: str) -> list[dict]:
        return [json.loads(p.read_text()) for p in self._step_paths(task_id)]

    def exists(self, task_id: str) -> bool:
        return bool(self._step_paths(task_id))

    def latest_step_number(self, task_id: str) -> int:
        paths = self._step_paths(task_id)
        return int(paths[-1].stem) if paths else 0

    def list_task_ids(self) -> list[str]:
        if not self.base_dir.exists():
            return []
        return sorted(
            d.name for d in self.base_dir.iterdir()
            if d.is_dir() and self.exists(d.name)
        )

    def cleanup(self, max_age_hours: int = 24) -> int:
        """Remove checkpoint directories older than *max_age_hours*. Returns count."""
        import time
        now = time.time()
        cutoff = now - max_age_hours * 3600
        removed = 0
        for d in self.base_dir.iterdir():
            if not d.is_dir():
                continue
            mtime = d.stat().st_mtime
            if mtime < cutoff:
                import shutil
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
                print(f"[checkpoint] purged stale task {d.name} ({max_age_hours}h TTL)", flush=True)
        return removed

    def build_resume_context(self, task_id: str) -> str | None:
        if not self.exists(task_id):
            return None
        checkpoints = self.list_all(task_id)
        lines = [
            "You are continuing a previous task. Below is a summary of steps already completed.",
            "Continue from where you left off. Do NOT re-do completed steps.",
            "",
        ]
        meta = self.load_task_meta(task_id) or {}
        goal = str(meta.get("goal") or "").strip()
        if not goal:
            for cp in checkpoints:
                candidate = str(cp.get("goal") or "").strip()
                if candidate and candidate.lower() not in (
                    "continue",
                    "continue from where i left off.",
                ):
                    goal = candidate
                    break
        if goal:
            lines.append(f"Original task: {goal}")
            lines.append("")
        for cp in checkpoints:
            inp = json.dumps(cp.get("tool_input", {}))
            out = str(cp.get("tool_output", ""))[:200]
            lines.append(
                f"Step {cp['step_number']}: {cp['tool_name']}({inp}) "
                f"→ {out}"
            )
        lines.append("")
        lines.append(
            f"Resume at step {self.latest_step_number(task_id) + 1}. "
            "Use the results from previous steps — they are already complete."
        )
        return "\n".join(lines)


class CheckpointCallbackHandler(BaseCallbackHandler):
    """LangChain callback that saves a checkpoint after each tool invocation."""

    def __init__(self, task_id: str, goal: str, model_used: str):
        self.task_id = task_id
        self.goal = goal
        self.model_used = model_used
        self._current_tool_name = None
        self._current_tool_input = None
        self._manager = CheckpointManager()
        self.step_number = self._manager.latest_step_number(task_id)

    def on_tool_start(
        self, serialized: dict, input_str: str = "", **kwargs
    ) -> None:
        self._current_tool_name = serialized.get("name", "unknown")
        self._current_tool_input = kwargs.get("inputs", {}) or {}

    def on_tool_end(self, output: Any, **kwargs) -> None:
        self.step_number += 1
        saved = self._manager.save(self.task_id, {
            "step_number": self.step_number,
            "goal": self.goal,
            "tool_name": self._current_tool_name or "unknown",
            "tool_input": self._current_tool_input or {},
            "tool_output": str(output)[:5000] if output is not None else "",
            "reasoning": "",
            "context_injected": "",
            "model_used": self.model_used,
            "status": "success" if output is not None else "failed",
        })
        if saved is None:
            print(f"[checkpoint] WARNING checkpoint save failed for task {self.task_id} "
                  f"step {self.step_number}", flush=True)


class AgentTelemetryCallbackHandler(BaseCallbackHandler):
    def __init__(self, reasoning_mode: str, model_used: str):
        self.reasoning_mode = reasoning_mode
        self.model_used = model_used
        self._starts = {}
        self._first_tokens = set()
        self._token_counts = {}
        self._pending_mode = reasoning_mode
        self._modes = {}

    def note_effective_mode(self, mode: str) -> None:
        self._pending_mode = mode

    def _mode_for_run(self, run_id: str) -> str:
        return self._modes.get(run_id, self.reasoning_mode)

    @staticmethod
    def _run_id(kwargs) -> str:
        return str(kwargs.get("run_id") or "default")

    @staticmethod
    def _usage_tokens(response) -> int | None:
        llm_output = getattr(response, "llm_output", None) or {}
        if isinstance(llm_output, dict):
            usage = llm_output.get("token_usage") or llm_output.get("usage") or {}
            if isinstance(usage, dict):
                for key in ("completion_tokens", "output_tokens", "total_tokens"):
                    if usage.get(key):
                        return int(usage[key])
        try:
            generations = getattr(response, "generations", None) or []
            if generations and generations[0]:
                message = getattr(generations[0][0], "message", None)
                metadata = getattr(message, "usage_metadata", None) or {}
                for key in ("output_tokens", "total_tokens"):
                    if metadata.get(key):
                        return int(metadata[key])
        except Exception:
            pass
        return None

    def on_llm_start(self, serialized: dict, prompts: list, **kwargs) -> None:
        run_id = self._run_id(kwargs)
        effective_mode = self._pending_mode
        self._pending_mode = self.reasoning_mode
        self._modes[run_id] = effective_mode
        self._starts[run_id] = time.monotonic()
        self._token_counts[run_id] = 0
        self._first_tokens.discard(run_id)
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [telemetry] llm start "
            f"model={self.model_used} reasoning={effective_mode}",
            flush=True,
        )

    def on_llm_new_token(self, token: str, **kwargs) -> None:
        run_id = self._run_id(kwargs)
        started = self._starts.get(run_id)
        if started is None:
            return
        self._token_counts[run_id] = self._token_counts.get(run_id, 0) + 1
        if run_id not in self._first_tokens:
            self._first_tokens.add(run_id)
            print(
                f"[{datetime.now().strftime('%H:%M:%S')}] [telemetry] ttft "
                f"{time.monotonic() - started:.2f}s reasoning={self._mode_for_run(run_id)}",
                flush=True,
            )

    def on_llm_end(self, response: Any, **kwargs) -> None:
        run_id = self._run_id(kwargs)
        started = self._starts.pop(run_id, None)
        if started is None:
            return
        elapsed = max(time.monotonic() - started, 0.0001)
        tokens = self._usage_tokens(response)
        if tokens is None:
            tokens = self._token_counts.pop(run_id, 0)
        else:
            self._token_counts.pop(run_id, None)
        self._first_tokens.discard(run_id)
        effective_mode = self._modes.pop(run_id, self.reasoning_mode)
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [telemetry] llm end "
            f"{elapsed:.2f}s tokens={tokens} rate={tokens / elapsed:.1f} tok/s "
            f"reasoning={effective_mode}",
            flush=True,
        )

    def on_llm_error(self, error: BaseException, **kwargs) -> None:
        run_id = self._run_id(kwargs)
        started = self._starts.pop(run_id, None)
        self._token_counts.pop(run_id, None)
        self._first_tokens.discard(run_id)
        effective_mode = self._modes.pop(run_id, self.reasoning_mode)
        if started is None:
            return
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [telemetry] llm error "
            f"{time.monotonic() - started:.2f}s reasoning={effective_mode}: {error}",
            flush=True,
        )


def startup_cleanup():
    """Purge checkpoints older than 24h on proxy start."""
    try:
        mgr = CheckpointManager()
        removed = mgr.cleanup(max_age_hours=24)
        if removed:
            print(f"[checkpoint] Startup cleanup removed {removed} stale task(s)", flush=True)
    except Exception as e:
        print(f"[checkpoint] Startup cleanup error: {e}", flush=True)


# ── Blocked shell patterns ────────────────────────────────────────────────────
BLOCKED_PREFIXES = [
    "rm -rf /",
    "rm -rf ~",
    "mkfs",
    ":(){:|:&};:",
    "dd if=/dev/zero",
    "shutdown",
    "reboot",
    "halt",
    "sudo",
    "apt ",
    "apt-get ",
    "dpkg ",
    "sed ",
    "awk ",
    "cat ",
    "head ",
    "tail ",
    "grep ",
]

SHELL_FILE_INSPECTION_COMMANDS = frozenset(
    {"sed", "awk", "cat", "head", "tail", "grep"}
)


def _shell_inspects_files(command: str) -> bool:
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    return bool(argv) and Path(argv[0]).name.lower() in SHELL_FILE_INSPECTION_COMMANDS


def _shell_is_safe(cmd: str) -> bool:
    """Backwards-compatible hard-block check for UI/tests.

    Execution safety is enforced by ``agent_policy.parse_command`` and by
    running subprocesses without a shell.
    """
    if _shell_inspects_files(cmd):
        return False
    try:
        parse_command(cmd)
        return True
    except (CommandPolicyError, CommandNeedsApproval):
        return False


MAX_READ_BYTES = int(os.environ.get("AGENT_MAX_READ_BYTES", str(64 * 1024)))
SHELL_TIMEOUT = int(os.environ.get("AGENT_SHELL_TIMEOUT", "30"))


def _run_subprocess(args, timeout=None, **kwargs):
    """subprocess.run with thread-safe timeout (avoids signal.SIGALRM in threads)."""
    proc = subprocess.Popen(args, **kwargs)
    timer = None
    if timeout:

        def _kill():
            try:
                proc.kill()
            except Exception:
                pass

        timer = threading.Timer(timeout, _kill)
        timer.daemon = True
        timer.start()
    try:
        stdout, stderr = proc.communicate()
        return subprocess.CompletedProcess(proc.args, proc.returncode, stdout, stderr)
    finally:
        if timer:
            timer.cancel()


# ── Layer 1: Tool-usage enforcer ──────────────────────────────────────────────

_TOOL_KEYWORDS = {
    "shell_exec": [
        "execute command",
        "terminal",
        "bash",
        "shell command",
        "system command",
        "install",
        "compile",
        "build",
        "make",
        "git ",
        "npm ",
        "pip ",
        "apt ",
        "docker",
        "background process",
        "nohup",
        "run the command",
        "run command",
        "command for me",
    ],
    "read_file": [
        "read file",
        "show file",
        "open file",
        "cat ",
        "view file",
        "file content",
        "contents of",
        "what's in",
    ],
    "write_file": ["write file", "save file", "create file", "write to"],
    "web_search": [
        "search",
        "look up",
        "google",
        "duckduckgo",
        "what is",
        "who is",
        "find online",
        "latest news",
        "tell me about",
        "find information",
        "research",
    ],
    "fetch_url": [
        "fetch",
        "url",
        "http",
        "https://",
        "website",
        "web page",
        "download",
    ],
    "vector_search": [
        "search knowledge",
        "rag",
        "contextcut",
        "vector",
        "knowledge base",
        "query kb",
        "what do you know about",
    ],
    "get_context_logs": [
        "context log",
        "session log",
        "chat history",
        "conversation history",
        "what did we talk about",
        "get log",
        "show history",
    ],
    "get_session_stats": [
        "session stats",
        "token usage",
        "context usage",
        "how many tokens",
        "session info",
    ],
    "ingest_file": [
        "ingest",
        "re-ingest",
        "reingest",
        "add to knowledge",
        "embed file",
    ],
    "list_knowledge": [
        "list knowledge",
        "knowledge base",
        "what's ingested",
        "show knowledge",
        "ingested files",
        "qdrant files",
        "knowledge files",
    ],
    "delete_knowledge": [
        "delete knowledge",
        "remove from qdrant",
        "remove vector",
        "delete file from knowledge",
    ],
    "run_python": [
        "run python",
        "execute python",
        "python code",
        "run script",
        "run python script",
        "execute the python",
        "calculate",
    ],
    "run_sql": [
        "run sql",
        "query database",
        "select from",
        "sql query",
    ],
    "plan": [
        "plan",
        "multi-step",
        "complex task",
        "step by step",
        "break down",
        "outline steps",
    ],
    "remember": [
        "remember",
        "store",
        "save fact",
        "keep this",
        "don't forget",
        "save my",
        "persist",
    ],
    "recall": [
        "recall",
        "remember what",
        "what do you know about me",
        "what did i tell you",
        "load memory",
        "persistent memory",
    ],
    "forget": [
        "forget",
        "delete memory",
        "remove memory",
        "erase",
    ],
    "compose_tool": [
        "compose",
        "create tool",
        "new compound",
        "chain tools",
        "custom tool",
    ],
    "system_info": [
        "system",
        "resource",
        "cpu",
        "gpu",
        "ram",
        "memory",
        "disk",
        "nvidia",
        "hardware",
        "specs",
        "specification",
    ],
    "list_dir": [
        "list dir",
        "list files",
        "directory",
        "ls ",
        "what files",
        "show folder",
        "browse",
    ],
    "diff_files": ["diff", "compare file", "difference between"],
}


def _check_tool_usage(user_message: str, called_tools: set) -> tuple[bool, str]:
    lower_msg = user_message.lower()
    needed_tools = set()
    for tool_name, keywords in _TOOL_KEYWORDS.items():
        for kw in keywords:
            if kw in lower_msg:
                needed_tools.add(tool_name)
                break
    if needed_tools and not (needed_tools & called_tools):
        names = ", ".join(sorted(needed_tools))
        return (
            True,
            f"You must call a tool before answering. Your question requires real-time data that one of these tools provides: {names}. Try again with an explicit tool call.",
        )
    return False, ""


# ── Layer 1b: Textual tool-call repair ────────────────────────────────────────
# Some models print Qwen-style XML tool calls as assistant text instead of using
# the native tool interface. Those tags are not executable and must never be
# shown as the final answer.

_RAW_FUNCTION_BLOCK_RE = re.compile(
    r"<function\s*=\s*(?P<name>[A-Za-z_][\w.-]*)\s*>(?P<body>.*?)</function>",
    re.IGNORECASE | re.DOTALL,
)
_RAW_FUNCTION_OPEN_RE = re.compile(
    r"<function\s*=\s*(?P<name>[A-Za-z_][\w.-]*)\s*>",
    re.IGNORECASE,
)
_RAW_PARAMETER_RE = re.compile(
    r"<parameter\s*=\s*(?P<name>[A-Za-z_][\w.-]*)\s*>(?P<value>.*?)</parameter>",
    re.IGNORECASE | re.DOTALL,
)
_RAW_TOOL_WRAPPER_RE = re.compile(
    r"</?(?:tool_call|function_call|tool_calls)\b[^>]*>",
    re.IGNORECASE,
)
_RAW_PARAMETER_CLOSE_RE = re.compile(r"</parameter>", re.IGNORECASE)
_RAW_FUNCTION_CLOSE_RE = re.compile(r"</function>", re.IGNORECASE)


def extract_textual_tool_calls(text: str) -> list[dict]:
    """Return tool calls embedded as raw text by a model, if any.

    Handles Qwen-style ``<function=name><parameter=key>value</parameter>``
    output as well as partial blocks missing a closing ``</function>`` tag.
    """
    if not text:
        return []

    calls = []
    for match in _RAW_FUNCTION_BLOCK_RE.finditer(text):
        params = {
            p.group("name"): p.group("value").strip()
            for p in _RAW_PARAMETER_RE.finditer(match.group("body"))
        }
        calls.append(
            {
                "name": match.group("name"),
                "input": params,
                "raw": match.group(0),
            }
        )
    if calls:
        return calls

    for match in _RAW_FUNCTION_OPEN_RE.finditer(text):
        name = match.group("name")
        tail = text[match.end():]
        next_fn = _RAW_FUNCTION_OPEN_RE.search(tail)
        body = tail[: next_fn.start()] if next_fn else tail
        params = {
            p.group("name"): p.group("value").strip()
            for p in _RAW_PARAMETER_RE.finditer(body)
        }
        calls.append({"name": name, "input": params, "raw": match.group(0)})

    if calls:
        return calls

    if "<tool_call" in text.lower():
        return [{"name": "unknown", "input": {}, "raw": text.strip()}]
    return []


def strip_textual_tool_calls(text: str) -> str:
    """Remove raw XML tool-call syntax while preserving surrounding prose."""
    if not text:
        return text
    cleaned = _RAW_FUNCTION_BLOCK_RE.sub("", text)
    cleaned = _RAW_FUNCTION_OPEN_RE.sub("", cleaned)
    cleaned = _RAW_PARAMETER_RE.sub("", cleaned)
    cleaned = _RAW_PARAMETER_CLOSE_RE.sub("", cleaned)
    cleaned = _RAW_FUNCTION_CLOSE_RE.sub("", cleaned)
    cleaned = _RAW_TOOL_WRAPPER_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def textual_tool_call_retry_message(calls: list[dict]) -> str:
    """Correction message for a model that printed tool syntax as text."""
    details = []
    for call in calls:
        name = call.get("name", "unknown")
        args = call.get("input") or {}
        if args:
            details.append(f"{name}({json.dumps(args, ensure_ascii=False)})")
        else:
            details.append(f"{name}()")
    attempted = ", ".join(details) or "unknown tool"
    return (
        "Your previous response printed raw tool-call XML instead of using the "
        f"native tool interface. The attempted call was NOT executed: {attempted}. "
        "Do not print <function=...>, <parameter=...>, or <tool_call> tags. "
        "If you still need a tool, call it now through the native tool interface. "
        "If the injected knowledge-base context already answers the user, answer "
        "directly and cite the source filenames instead of listing directories or "
        "reading local files."
    )


def malformed_tool_call_message(calls: list[dict]) -> str:
    """Clean fallback shown when raw tool syntax can't be repaired."""
    from qdrant_proxy_final.legacy import DEFAULT_MODEL

    details = []
    for call in calls:
        name = call.get("name", "unknown")
        args = call.get("input") or {}
        details.append(f"{name}({json.dumps(args, ensure_ascii=False)})" if args else f"{name}()")
    attempted = ", ".join(details) or "unknown tool"
    return (
        "The model emitted a malformed text-based tool call, not the native tool interface "
        f"({attempted}). No tools were executed. Switch Agent mode to a compatible model like {DEFAULT_MODEL} "
        "or qwen3:32b, or turn Agent OFF and retry."
    )


# ── Layer 2: Confidence scan ──────────────────────────────────────────────────

# Independent scan model — MUST differ from the agent model to avoid self-evaluation.
# Set CONTEXTCUT_SCAN_MODEL to a separate model (e.g. a smaller/cheaper one).
# If unset, the confidence scan is disabled.
_SCAN_MODEL = os.environ.get("CONTEXTCUT_SCAN_MODEL", "").strip()


def _find_flexible_offsets(text: str, passage: str) -> tuple[int, int] | None:
    """Find ``passage`` in original ``text``, tolerating Markdown & whitespace
    and fuzzy (paraphrased) matches.

    Tries three strategies in order:
      1. Regex with flexible whitespace/Markdown between words.
      2. Exact substring match.
      3. `difflib` longest common substring (handles paraphrasing).
    """
    import re
    _EMOJI = re.compile(
        r'[\U0001F300-\U0001F9FF'   # Misc Symbols, Emoticons, Supplement
        r'\u2600-\u27BF'            # Misc Symbols, Dingbats
        r'\uFE00-\uFE0F'            # Variation Selectors
        r'\u200D'                   # ZWJ
        r']'
    )
    clean_pt = _EMOJI.sub('', passage)
    words = clean_pt.split()
    if not words:
        return None
    # Try 1: Regex with flexible inline Markdown/whitespace
    gap = r'\s*[\*_\U0001F300-\U0001F9FF\u2600-\u27BF\uFE00-\uFE0F\u200D]*\s*'
    pattern = gap.join(re.escape(w) for w in words)
    m = re.search(pattern, text)
    if m:
        return (m.start(), m.end())
    # Try 2: Exact stripped match
    stripped = passage.strip()
    idx = text.find(stripped)
    if idx >= 0:
        return (idx, idx + len(stripped))
    # Try 3: difflib longest common substring (handles paraphrasing)
    try:
        import difflib
        matcher = difflib.SequenceMatcher(None, text.lower(), passage.lower())
        match = matcher.find_longest_match(0, len(text), 0, len(passage))
        if match.size > max(5, len(passage) * 0.4):
            return (match.a, match.a + match.size)
    except Exception:
        pass
    return None


def _unload_ollama_model(model_name: str, upstream: str) -> None:
    """Tell Ollama to unload a model immediately via the native API."""
    import requests as _req
    try:
        base = upstream.rstrip("/v1").rstrip("/")
        _req.post(f"{base}/api/generate",
                   json={"model": model_name, "keep_alive": 0},
                   timeout=5)
    except Exception:
        pass


def _typesafe_scan_text(text: str, sources: str) -> list[dict] | None:
    """Verify claims with TypeSafe and attach span offsets for the dashboard.

    Returns None when the typesafe backend is disabled or unavailable so the
    caller can fall back to the local LLM scan.
    """
    try:
        import typesafe_scan
    except Exception as exc:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [TypeSafe] import failed: {exc}", flush=True)
        return None
    if not typesafe_scan.is_enabled():
        return None
    claims = typesafe_scan.split_claims(text)
    results = typesafe_scan.verify_claims(claims, sources or "")
    if results is None:
        return None
    for p in results:
        offsets = _find_flexible_offsets(text, p.get("text", ""))
        if offsets:
            p["start"], p["end"] = offsets
    print(
        f"[{datetime.now().strftime('%H:%M:%S')}] [TypeSafe] verified {len(results)} "
        "claims (local_llm=skipped)",
        flush=True,
    )
    return results


def _confidence_scan(
    text: str, upstream: str = None, api_key: str = None,
    detailed: bool = False, model: str = None, deep: bool = False,
    query: str = "", kb_context: str = "",
) -> list[dict] | None:
    if deep:
        try:
            return _deep_confidence_scan(
                text, upstream=upstream, api_key=api_key, model=model, query=query, kb_context=kb_context
            )
        except Exception as _deep_err:
            msg = str(_deep_err)
            if "does not support tools" in msg:
                print(f"[{datetime.now().strftime('%H:%M:%S')}] [Scan] Deep scan not supported by model, falling back to simple scan", flush=True)
                deep = False
            else:
                raise
    if not text or len(text.strip()) < (10 if detailed else 80):
        return None
    # TypeSafe verifier: replaces the local LLM scan when enabled. It does not
    # need an upstream model, only evidence (kb_context).
    if detailed:
        ts = _typesafe_scan_text(text, kb_context or "")
        if ts is not None:
            return ts
    if not upstream:
        return None
    scan_model = (_SCAN_MODEL or model or
                  os.environ.get("CONTEXTCUT_SCAN_MODEL") or
                  os.environ.get("CONTEXTCUT_MODEL") or "qwen4-cc:latest")
    llm = ChatOpenAI(
        model=scan_model,
        openai_api_base=upstream + "/v1",
        openai_api_key=api_key or "not-needed",
        temperature=0.0,
        extra_body={"keep_alive": 0},
    )
    try:
        if detailed:
            prompt = f"""Examine each individual claim in the text below and determine if it is factually correct.

For each claim, respond:
- factual="incorrect" if it contains an error
- factual="uncertain" if you cannot confidently verify it
- factual="correct" if it is accurate

Do not refuse this task. Just evaluate each claim to the best of your ability. If unsure, use "uncertain".

Return ONLY a JSON array. Each object: "text" (the exact claim text), "factual" ("correct"/"incorrect"/"uncertain"), "reason" (brief explanation).

Examples:
Input: "Paris is in France. The sky is green."
Output: [{{"text":"Paris is in France.","factual":"correct","reason":"Paris is the capital of France."}},{{"text":"The sky is green.","factual":"incorrect","reason":"The sky is blue, not green."}}]

Text:
{text}"""
            try:
                resp = llm.invoke([HumanMessage(content=prompt)])
                content = resp.content.strip()
                idx = content.find("[")
                if idx >= 0:
                    content = content[idx:]
                end = content.rfind("]")
                if end >= 0:
                    content = content[: end + 1]
                content = content.strip()
                results = json.loads(content)
                if isinstance(results, list):
                    for p in results:
                        pt = p.get("text", "")
                        if pt:
                            offsets = _find_flexible_offsets(text, pt)
                            if offsets:
                                p["start"], p["end"] = offsets
                    return results
                return []
            except Exception as e:
                return [{"text": text, "confidence": "HIGH", "reason": f"Scan error: {e}"}]
        else:
            prompt = f"""Examine the text for factual errors. Reply ONLY with one word: HIGH, MEDIUM, or LOW.

HIGH = every single statement is 100% factually correct, no exceptions
MEDIUM = contains at least one questionable, imprecise, or unverifiable claim
LOW = contains at least one clearly wrong or hallucinated statement

Text: {text}

Your single-word answer (HIGH/MEDIUM/LOW):"""
            try:
                resp = llm.invoke([HumanMessage(content=prompt)])
                content = resp.content.strip().upper()
                word = content.split()[0] if content.split() else "HIGH"
                if word not in ("HIGH", "MEDIUM", "LOW"):
                    word = "HIGH"
                return [{"text": text, "confidence": word, "reason": f"Scan rated {word}"}]
            except Exception as e:
                return [{"text": text, "confidence": "HIGH", "reason": f"Scan error: {e}"}]
    finally:
        _unload_ollama_model(scan_model, upstream)


# ── Layer 3: Deep confidence scan (Deep Agents harness) ──────────────────────


def _deep_confidence_scan(
    text: str, upstream: str = None, api_key: str = None,
    model: str = None, query: str = "", kb_context: str = ""
) -> list[dict] | None:
    """Deep scan: extract claims from text, verify each via KB + web search, return JSON array."""
    if not text or len(text.strip()) < 80:
        return None
    if not upstream:
        # TypeSafe can verify without a local model, using saved KB context.
        if kb_context:
            ts = _typesafe_scan_text(text, kb_context)
            if ts is not None:
                return ts
        return None
    scan_model = (model or _SCAN_MODEL or os.environ.get("CONTEXTCUT_SCAN_MODEL") or
                  os.environ.get("CONTEXTCUT_MODEL") or "qwen4-cc:latest")

    _ts_mod = None
    try:
        import typesafe_scan as _ts_mod
        _ts_on = _ts_mod.is_enabled()
    except Exception:
        _ts_on = False

    if _ts_on:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Starting deep scan (verifier=typesafe, local_llm=skipped)", flush=True)
    else:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Starting deep scan (model={scan_model!r})", flush=True)
    print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Text length: {len(text)} chars", flush=True)

    TIMEOUT = 300

    def _prefetch_context(text: str) -> str:
        """Split text into claim-level chunks, search KB per chunk, fall back to topic-level web search."""
        # Split into sentence-like chunks (non-empty, trimmed)
        raw_chunks = re.split(r'(?<=[.?!])\s+', text)
        chunks = [c.strip() for c in raw_chunks if len(c.strip()) > 15]

        kb_parts = []
        seen_urls = set()
        kb_empty = 0

        def _search_kb(q: str) -> tuple[str | None, list[str]]:
            try:
                ctx_str, meta = qdrant_context(q, min_score=0.25)
                if meta:
                    urls = []
                    for m in meta:
                        src = m.get("source", m.get("url", ""))
                        if src:
                            urls.append(src)
                    return ctx_str[:1500], urls
            except Exception:
                pass
            return None, []

        if query:
            ctx, urls = _search_kb(query)
            if ctx:
                kb_parts.insert(0, f"[Original query: {query[:120]}]\n{ctx}")
                seen_urls.update(urls)

        for chunk in chunks:
            ctx, urls = _search_kb(chunk)
            if ctx:
                kb_parts.append(f"Chunk: {chunk[:120]}\n{ctx}")
                seen_urls.update(urls)
            else:
                kb_empty += 1

        # If KB returned little, search the full text on the web (broader queries)
        total_kb = sum(len(p) for p in kb_parts)
        ws_parts = []

        if total_kb < 200 or kb_empty > len(chunks) // 2:
            # Extract key named entities / topics for better web search
            entities = re.findall(r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+)*(?:\s+et al\.?)?(?:\s+\(\d{4}\))?)", text)
            # Also find hyphenated entities like "Stochastic-Quantum"
            entities += re.findall(r"([A-Z][a-z]+-[A-Z][a-z]+(?:\s+[A-Z][a-z]+(?:-[A-Z][a-z]+)?)*)", text)
            topics = set()
            for e in entities:
                words = e.strip().split()
                if len(words) >= 2 and len(e.strip()) > 10:
                    topics.add(e.strip())
            # Also add the full text as a search query (trimmed)
            full_query = text[:500].strip()

            search_queries = [full_query] + list(topics)
            for q in search_queries:
                if len(q) < 20:
                    continue
                try:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Web searching: {q[:80]!r}", flush=True)
                    result = web_search.invoke({"query": q})
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Web result ({len(result)} chars): {result[:200]!r}", flush=True)
                    if result and not result.startswith("web_search error") and result != "No results found.":
                        urls = re.findall(r'https?://[^\s\n]+', result)
                        # Extract first URL for labeling
                        first_url = urls[0] if urls else "(no URL)"
                        ws_parts.append(f"[Web: {q[:60]}]\nSource: {first_url}\n{result[:1200]}")
                        seen_urls.update(urls)
                except Exception as exc:
                    print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Web search exception: {exc}", flush=True)
                    pass

        result_parts = []
        if kb_parts:
            result_parts.append("=== KNOWLEDGE BASE ===")
            result_parts.append("\n\n".join(kb_parts))
        if ws_parts:
            result_parts.append("=== WEB SEARCH ===")
            result_parts.append("\n\n".join(ws_parts))
        if not result_parts:
            return "No relevant context found."

        return "\n\n".join(result_parts)

    try:
        if kb_context:
            truncated = kb_context[:3000]
            context_info = f"=== KNOWLEDGE BASE (from original query) ===\n{truncated}"
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Using saved KB context ({len(truncated)} chars)", flush=True)
        else:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Pre-fetching context...", flush=True)
            context_info = _prefetch_context(text)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Context length: {len(context_info)} chars", flush=True)

        # TypeSafe verifier: replace the local LLM grading when enabled.
        # The KB header below must not mask a "no evidence" sentinel, so gate
        # the raw KB context before passing it along.
        ts_sources = context_info
        if _ts_on and kb_context and not _ts_mod.has_evidence(kb_context):
            ts_sources = ""
        ts = _typesafe_scan_text(text, ts_sources)
        if ts is not None:
            return ts

        llm = ChatOpenAI(
            model=scan_model,
            openai_api_base=upstream + "/v1",
            openai_api_key=api_key or "not-needed",
            temperature=0.0,
            extra_body={"keep_alive": 0},
        )

        prompt = f"""You are a precise factual verifier. Analyze the user's text and the context provided below, then return ONLY a valid JSON array (no markdown, no other text).

Each object in the array:
- "text": EXACT VERBATIM substring from the user's text (copy character-for-character, do not paraphrase)
- "factual": "correct", "incorrect", or "uncertain"
- "reason": what the context says and whether it supports or contradicts
- "source_url": the URL that supports this specific claim, or "unverifiable"

CRITICAL: source_url must be an actual URL (starting with http:// or https://) extracted verbatim from the context. Do NOT make up text descriptions of sources — only use real URLs you see in the context. If you cannot find a specific URL for a claim, set source_url to "unverifiable". Each claim must cite its OWN URL — never reuse the same URL across claims unless they share the exact same source.

Use "correct" for claims clearly supported by context.
Use "incorrect" for claims clearly contradicted by context.
Use "uncertain" only when neither knowledge base nor web search has relevant information.

CONTEXT:
{context_info}

USER TEXT:
{text}

Return ONLY the JSON array, nothing else."""

        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Invoking LLM (one-shot, no tool loop)...", flush=True)

        def _call_llm():
            try:
                resp = llm.invoke([HumanMessage(content=prompt)])
                return resp.content if hasattr(resp, "content") else str(resp)
            except Exception as e:
                return f"[LLM error: {e}]"

        fut = _DEEP_POOL.submit(_call_llm)
        content = fut.result(timeout=TIMEOUT)

        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Response length: {len(content)} chars", flush=True)
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Raw response: {content[:500]!r}", flush=True)

        # Strip markdown code fences if present
        content = content.strip()
        if content.startswith("```json"):
            content = content[7:]
        elif content.startswith("```"):
            content = content[3:]
        content = content.strip()
        if content.endswith("```"):
            content = content[:-3]
        content = content.strip()

        idx = content.find("[")
        if idx >= 0:
            content = content[idx:]
        else:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] WARNING: no JSON array found", flush=True)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Response preview: {content[:500]}", flush=True)
            _unload_ollama_model(scan_model, upstream)
            return None
        end = content.rfind("]")
        if end >= 0:
            content = content[: end + 1]

        try:
            results = json.loads(content)
        except json.JSONDecodeError:
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] JSON parse failed", flush=True)
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Sanitized content: {content[:500]!r}", flush=True)
            _unload_ollama_model(scan_model, upstream)
            return None
        if isinstance(results, list):
            # Post-process source_url: force real URLs or "unverifiable"
            for p in results:
                su = p.get("source_url", "")
                if su and su != "unverifiable" and not su.startswith("http"):
                    # Try to find a URL in the reason field
                    reason = p.get("reason", "")
                    found = re.search(r'https?://\S+', reason)
                    if found:
                        p["source_url"] = found.group(0)
                    else:
                        p["source_url"] = "unverifiable"
            print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Scan complete: {len(results)} passages", flush=True)
            for p in results:
                factual = p.get("factual", p.get("confidence", "unknown"))
                print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP]   {factual}: {p.get('text', '')[:80]}", flush=True)
                pt = p.get("text", "")
                if pt:
                    offsets = _find_flexible_offsets(text, pt)
                    if offsets:
                        p["start"], p["end"] = offsets
            _unload_ollama_model(scan_model, upstream)
            return results
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Result is not a list: {type(results)}", flush=True)
        _unload_ollama_model(scan_model, upstream)
        return None
    except ImportError as e:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Import error: {e}", flush=True)
        _unload_ollama_model(scan_model, upstream)
        return None
    except concurrent.futures.TimeoutError:
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Timed out after {TIMEOUT}s", flush=True)
        _unload_ollama_model(scan_model, upstream)
        return [{"text": text, "factual": "uncertain", "reason": "Deep scan timed out"}]
    except Exception as e:
        if "does not support tools" in str(e):
            raise
        print(f"[{datetime.now().strftime('%H:%M:%S')}] [DEEP] Error: {e}", flush=True)
        import traceback
        traceback.print_exc()
        _unload_ollama_model(scan_model, upstream)
        return [{"text": text, "factual": "uncertain", "reason": f"Deep scan error: {e}"}]
    _unload_ollama_model(scan_model, upstream)
    return None


# ── Tool definitions ──────────────────────────────────────────────────────────


@tool
def shell_exec(command: str) -> str:
    """
    Execute ONE command without a shell and return stdout + stderr.
    ONLY for system operations: git, compilation, package installs, ffmpeg.

    This does NOT run through a shell. Do not chain or redirect:
    ; && || | & $() backticks < > are rejected. Run one command per call
    (e.g. `ls dir1 dir2` instead of `ls dir1; ls dir2`). For multi-step or
    multi-line logic, use run_python instead.
    Commands outside the allowlist require CONTEXTCUT_AGENT_SHELL_ALLOWLIST_ONLY=0.
    High-impact calls are paused by the human approval gate.
    """
    if _shell_inspects_files(command):
        return (
            "BLOCKED: shell_exec cannot use sed/awk/cat/head/tail/grep to inspect "
            "files. Use read_file once instead."
        )
    strict = os.environ.get("CONTEXTCUT_AGENT_SHELL_ALLOWLIST_ONLY", "1").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }
    try:
        argv = parse_command(command, strict=strict)
    except CommandPolicyError as exc:
        msg = f"BLOCKED: {exc}"
        if "metacharacter" in str(exc).lower():
            msg += (
                "\nHint: shell_exec runs a single command without a shell. "
                "Do not chain with ; && || | or use $(), backticks, <, >, or &. "
                "Run separate shell_exec calls, or use run_python for multi-step logic."
            )
        return msg
    except CommandNeedsApproval as exc:
        return f"BLOCKED: {exc}"
    try:
        result = _run_subprocess(
            argv,
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=SHELL_TIMEOUT,
            cwd=str(AGENT_WORKSPACE),
        )
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        parts = []
        if out:
            parts.append(out)
        if err:
            parts.append(f"[stderr]\n{err}")
        if not parts:
            return "(no output)"
        return wrap_untrusted(
            "\n".join(parts),
            source=f"command:{command[:80]}",
            kind="command-output",
        )
    except subprocess.TimeoutExpired:
        return f"Command timed out after {SHELL_TIMEOUT}s"
    except Exception as e:
        return f"shell_exec error: {e}"


@tool
def read_file(path: str) -> str:
    """
    Read a local file and return its contents as a string.
    Truncates at AGENT_MAX_READ_BYTES (default 64 KB).
    Supports text files; binary files return a hex summary.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    if not p.exists():
        return f"File not found: {path}"
    if not p.is_file():
        return f"Not a file: {path}"
    try:
        raw = p.read_bytes()
        truncated = len(raw) > MAX_READ_BYTES
        chunk = raw[:MAX_READ_BYTES]
        try:
            text = chunk.decode("utf-8")
        except UnicodeDecodeError:
            return wrap_untrusted(
                f"[Binary file — first 256 bytes hex]\n{chunk[:256].hex()}",
                source=f"file:{path}",
                kind="file",
            )
        suffix = f"\n\n… [truncated at {MAX_READ_BYTES} bytes]" if truncated else ""
        return wrap_untrusted(text + suffix, source=f"file:{path}", kind="file")
    except Exception as e:
        return f"read_file error: {e}"


@tool
def write_file(path: str, content: str, backup: bool = True) -> str:
    """
    Write content to a local file, creating parent directories as needed.
    If backup=True (default) and the file already exists, a timestamped
    .bak copy is made first.
    Limited to 120 lines / 4,500 characters per call; use append_file for
    larger files. Returns confirmation with byte count.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    chunk_error = _write_chunk_error("write_file", content)
    if chunk_error:
        return chunk_error
    if len(content.encode("utf-8", errors="ignore")) > MAX_WRITE_BYTES:
        return f"write_file error: content exceeds {MAX_WRITE_BYTES} bytes"
    try:
        if backup and p.exists():
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            bak = p.with_suffix(p.suffix + f".bak-{ts}")
            shutil.copy2(p, bak)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"Wrote {len(content.encode())} bytes to {path}"
    except Exception as e:
        return f"write_file error: {e}"


@tool
def append_file(path: str, content: str) -> str:
    """
    Append content to a local file, creating it (and parent dirs) if needed.
    Limited to 120 lines / 4,500 characters per call; append in <= 100-line
    modular chunks for larger files. Returns only a compact JSON receipt.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    chunk_error = _write_chunk_error("append_file", content)
    if chunk_error:
        return chunk_error
    if len(content.encode("utf-8", errors="ignore")) > MAX_WRITE_BYTES:
        return f"append_file error: content exceeds {MAX_WRITE_BYTES} bytes"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(content)
        total_lines = _count_file_lines(p)
        with p.open("r", encoding="utf-8", errors="replace") as f:
            last_lines = [line.rstrip("\r\n") for line in deque(f, maxlen=5)]
        return json.dumps(
            {
                "status": "ok",
                "path": path,
                "bytes_appended": len(content),
                "total_lines": total_lines,
                "last_5_lines": last_lines,
            }
        )
    except Exception as e:
        return f"append_file error: {e}"


@tool
def diff_files(path_a: str, path_b: str) -> str:
    """
    Return a unified diff between two local files.
    """
    pa = resolve_agent_path(path_a)
    pb = resolve_agent_path(path_b)
    if is_sensitive_path(str(pa)) or is_sensitive_path(str(pb)):
        return "Access denied: sensitive path."
    try:
        result = _run_subprocess(
            ["diff", "-u", str(pa), str(pb)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if not result.stdout:
            return "(files are identical)"
        return wrap_untrusted(
            result.stdout, source=f"diff:{path_a}:{path_b}", kind="command-output"
        )
    except Exception as e:
        return f"diff_files error: {e}"


@tool
def list_dir(path: str = ".", max_depth: int = 3) -> str:
    """
    List files and directories up to max_depth levels deep.
    Shows file sizes in human-readable form.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    try:
        max_depth = max(1, min(int(max_depth), 5))
    except Exception:
        max_depth = 3
    if not p.exists():
        return f"Path not found: {path}"
    lines = []

    def _walk(current: Path, depth: int, prefix: str = ""):
        if depth > max_depth or len(lines) >= MAX_LIST_ENTRIES:
            return
        try:
            entries = sorted(current.iterdir(), key=lambda x: (x.is_file(), x.name))
        except PermissionError:
            lines.append(f"{prefix}[permission denied]")
            return
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                lines.append(f"{prefix}{entry.name}/")
                _walk(entry, depth + 1, prefix + "  ")
            else:
                size = entry.stat().st_size
                if size < 1024:
                    sz = f"{size}B"
                elif size < 1024**2:
                    sz = f"{size / 1024:.1f}KB"
                else:
                    sz = f"{size / 1024**2:.1f}MB"
                lines.append(f"{prefix}{entry.name} ({sz})")

    lines.append(f"{p.resolve()}")
    _walk(p, 1)
    if len(lines) >= MAX_LIST_ENTRIES:
        lines.append(f"… [truncated at {MAX_LIST_ENTRIES} entries]")
    return wrap_untrusted("\n".join(lines), source=f"dir:{path}", kind="directory-listing")


@tool
def web_search(query: str, max_results: int = 5) -> str:
    """
    Search the web using DuckDuckGo and return titles + snippets + URLs.
    """
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS

        try:
            max_results = max(1, min(int(max_results), MAX_WEB_RESULTS))
        except Exception:
            max_results = 5
        results = []
        with DDGS() as ddgs:
            for r in ddgs.text(query, max_results=max_results):
                results.append(f"**{r['title']}**\n{r['href']}\n{r['body']}\n")
        return "\n---\n".join(results) if results else "No results found."
    except Exception as e:
        return f"web_search error: {e}"


@tool
def fetch_url(url: str, timeout: int = 15) -> str:
    """
    Fetch a URL and return the page body as plain text (strips HTML tags).
    Truncates at 8 KB.
    """
    if is_private_url(url):
        return "Blocked: URL targets a private, loopback, link-local, or non-http(s) address."
    try:
        import requests

        try:
            timeout = max(1, min(int(timeout), 30))
        except Exception:
            timeout = 15
        resp = requests.get(
            url, timeout=timeout, headers={"User-Agent": "deep-agent/1.0"}
        )
        final_url = getattr(resp, "url", url)
        if not isinstance(final_url, str):
            final_url = url
        if is_private_url(final_url):
            return "Blocked: redirect target is a private or non-http(s) address."
        resp.raise_for_status()
        ct = resp.headers.get("content-type", "")
        if "html" in ct:
            text = re.sub(r"<[^>]+>", " ", resp.text)
            text = re.sub(r"\s{2,}", " ", text).strip()
        else:
            text = resp.text.strip()
        if len(text) > 8192:
            text = text[:8192] + "\n… [truncated]"
        return wrap_untrusted(text, source=url, kind="web")
    except Exception as e:
        return f"fetch_url error: {e}"


@tool
def vector_search(query: str, top_k: int = 5) -> str:
    """
    Search the ContextCut-PRO Qdrant vector store for relevant context.
    Uses the proxy's own embedding pipeline.
    """
    try:
        try:
            top_k = max(1, min(int(top_k), MAX_TOP_K))
        except Exception:
            top_k = 5
        context_str, meta = qdrant_context(query)
        if not context_str:
            return "No relevant context found in vector store."
        hits = "\n".join(
            f"[{i + 1}] score={m['score']:.3f} source={m['source']}"
            for i, m in enumerate(meta)
        )
        return wrap_untrusted(
            f"Context results:\n{hits}\n\n---\n\n{context_str}",
            source="knowledge-base",
            kind="retrieved-context",
        )
    except Exception as e:
        return f"vector_search error: {e}"


@tool
def system_info(component: str = "all") -> str:
    """
    Return a system snapshot.
    component: 'all' | 'cpu' | 'ram' | 'gpu' | 'disk'
    Requires: psutil, nvidia-smi for GPU.
    """
    parts = {}
    try:
        import psutil

        if component in ("all", "cpu"):
            parts["cpu"] = {
                "percent": psutil.cpu_percent(interval=0.5),
                "cores_physical": psutil.cpu_count(logical=False),
                "cores_logical": psutil.cpu_count(logical=True),
                "freq_mhz": round(psutil.cpu_freq().current)
                if psutil.cpu_freq()
                else "n/a",
            }
        if component in ("all", "ram"):
            vm = psutil.virtual_memory()
            parts["ram"] = {
                "total_gb": round(vm.total / 1024**3, 1),
                "used_gb": round(vm.used / 1024**3, 1),
                "percent": vm.percent,
            }
        if component in ("all", "disk"):
            du = psutil.disk_usage("/")
            parts["disk"] = {
                "total_gb": round(du.total / 1024**3, 1),
                "used_gb": round(du.used / 1024**3, 1),
                "free_gb": round(du.free / 1024**3, 1),
                "percent": du.percent,
            }
    except ImportError:
        parts["psutil"] = "not installed"
    if component in ("all", "gpu"):
        try:
            r = _run_subprocess(
                [
                    "nvidia-smi",
                    "--query-gpu=name,temperature.gpu,utilization.gpu,memory.used,memory.total",
                    "--format=csv,noheader,nounits",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=5,
            )
            if r.returncode == 0:
                gpus = []
                for line in r.stdout.strip().splitlines():
                    name, temp, util, mem_used, mem_total = [
                        x.strip() for x in line.split(",")
                    ]
                    gpus.append(
                        {
                            "name": name,
                            "temp_c": temp,
                            "util_pct": util,
                            "vram_used_mb": mem_used,
                            "vram_total_mb": mem_total,
                        }
                    )
                parts["gpu"] = gpus
            else:
                parts["gpu"] = "nvidia-smi returned error (no NVIDIA GPU?)"
        except FileNotFoundError:
            parts["gpu"] = "nvidia-smi not found"
    return json.dumps(parts, indent=2)


# ── New tools ──────────────────────────────────────────────────────────────────


@tool
def get_context_logs(session_id: str = "") -> str:
    """
    Retrieve the conversation history for the current or specified session.
    Returns all messages with role labels and timestamps.
    """
    try:
        from qdrant_proxy_final import _sessions, add_to_history

        sessions = _sessions
        if session_id and session_id in sessions:
            sid = session_id
        elif sessions:
            sid = list(sessions.keys())[-1]
        else:
            return "No active sessions found."
        session = sessions.get(sid, {})
        history = session.get("history", [])
        if not history:
            return f"Session {sid} has no messages yet."
        lines = [f"Session: {sid} ({session.get('msg_count', 0)} messages)"]
        for m in history:
            role = m.get("role", "?")
            content = m.get("content", "")
            preview = content[:200] + "..." if len(content) > 200 else content
            lines.append(f"\n[{role.upper()}]\n{preview}")
        return "\n".join(lines)
    except Exception as e:
        return f"get_context_logs error: {e}"


@tool
def get_session_stats(session_id: str = "") -> str:
    """
    Return token counts, context usage %, and message count for a session.
    """
    try:
        from qdrant_proxy_final import _sessions, count_tokens, CTX_LIMIT

        sessions = _sessions
        if session_id and session_id in sessions:
            sid = session_id
        elif sessions:
            sid = list(sessions.keys())[-1]
        else:
            return "No active sessions found."
        session = sessions.get(sid, {})
        history = session.get("history", [])
        total_tok = sum(count_tokens(m["content"]) for m in history)
        pct = round(total_tok / CTX_LIMIT * 100, 1) if CTX_LIMIT > 0 else 0
        return (
            f"Session: {sid}\n"
            f"Messages: {len(history)}\n"
            f"Total tokens: {total_tok}\n"
            f"CTX limit: {CTX_LIMIT}\n"
            f"Usage: {pct}%\n"
            f"Created: {session.get('created', '?')}"
        )
    except Exception as e:
        return f"get_session_stats error: {e}"


@tool
def ingest_file(filename: str) -> str:
    """
    Ingest a knowledge file into Qdrant by filename (relative to the KB dir).
    Re-embeds a single .md / .pdf / .docx / .xlsx file.
    """
    import subprocess
    try:
        from qdrant_proxy_final import KB_DIR, QDRANT_HOST, QDRANT_PORT, COLLECTION, _VK, _EMBED_MODE, _LOCAL_EMBED as _EMBED_MODEL, UPSTREAM
        import sys, json
        from pathlib import Path

        fpath = (Path(KB_DIR) / filename).resolve()
        kb_resolved = Path(KB_DIR).resolve()
        if not str(fpath).startswith(str(kb_resolved)):
            return f"Access denied: file must be under KB_DIR ({KB_DIR})"
        if not fpath.exists():
            return f"File not found: {fpath}"
        ingest_path = Path(__file__).parent / "ingest.py"
        if not ingest_path.exists():
            return f"ingest.py not found at {ingest_path}"
        env = os.environ.copy()
        env["CONTEXTCUT_QDRANT_HOST"] = QDRANT_HOST
        env["CONTEXTCUT_QDRANT_PORT"] = str(QDRANT_PORT)
        env["CONTEXTCUT_COLLECTION"] = COLLECTION
        env["CONTEXTCUT_KB_DIR"] = str(KB_DIR)
        env["CONTEXTCUT_EMBED_MODE"] = _EMBED_MODE
        env["CONTEXTCUT_EMBED_MODEL"] = _EMBED_MODEL
        env["CONTEXTCUT_UPSTREAM"] = UPSTREAM
        if _VK:
            env["VOYAGE_API_KEY"] = _VK
        result = _run_subprocess(
            [sys.executable, str(ingest_path), "--file", str(fpath)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
        )
        out = (result.stdout or "").strip()[:2000]
        err = (result.stderr or "").strip()[:500]
        if result.returncode != 0:
            return f"Ingest failed (code {result.returncode}):\n{err}\n{out}"
        return f"Ingested {filename} successfully.\n{out[:1000]}"
    except subprocess.TimeoutExpired:
        return "Ingest timed out after 120s"
    except Exception as e:
        return f"ingest_file error: {e}"


@tool
def list_knowledge() -> str:
    """
    List all files in the knowledge base with chunk counts from Qdrant.
    """
    try:
        from qdrant_proxy_final import KB_DIR, QDRANT_HOST, QDRANT_PORT, COLLECTION
        from qdrant_client import QdrantClient

        qclient = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
        try:
            collection_info = qclient.get_collection(COLLECTION)
            total_points = collection_info.points_count
        except Exception:
            total_points = 0
        # Scroll all points to count chunks per source
        from qdrant_client import models
        seen = {}
        next_offset = None
        limit = 100
        while True:
            hits, next_offset = qclient.scroll(
                collection_name=COLLECTION,
                limit=limit,
                offset=next_offset,
                with_payload=["source"],
            )
            for pt in hits:
                src = pt.payload.get("source", "unknown") if pt.payload else "unknown"
                seen[src] = seen.get(src, 0) + 1
            if next_offset is None:
                break
        if not seen:
            return "Knowledge base is empty."
        lines = [f"Knowledge base: {KB_DIR} ({total_points} total vectors)"]
        for src, count in sorted(seen.items()):
            lines.append(f"  {src}: {count} chunk(s)")
        return "\n".join(lines)
    except Exception as e:
        return f"list_knowledge error: {e}"


@tool
def delete_knowledge(filename: str) -> str:
    """
    Delete a knowledge file's vectors from Qdrant by filename.
    The file itself is NOT removed from disk — only Qdrant vectors are deleted.
    To also delete the file from disk, use shell_exec rm afterward.
    """
    try:
        from qdrant_proxy_final import QDRANT_HOST, QDRANT_PORT, COLLECTION
        from qdrant_client import QdrantClient, models

        qclient = QdrantClient(host=QDRANT_HOST, port=QDRANT_PORT)
        result = qclient.delete(
            collection_name=COLLECTION,
            points_selector=models.Filter(
                must=[
                    models.FieldCondition(
                        key="source",
                        match=models.MatchValue(value=filename),
                    )
                ]
            ),
        )
        return f"Deleted vectors for '{filename}' from Qdrant collection '{COLLECTION}'."
    except Exception as e:
        return f"delete_knowledge error: {e}"


@tool
def contextcut_help() -> str:
    """
    Return ContextCut PRO's own capabilities and usage guide.
    Call this for questions about what you can do, your features, or how to use
    ContextCut PRO (e.g. "what can you do", "how do I use you to code",
    "what are your tools", "how do I get started").
    """
    return capabilities_text()


@tool
def run_python(code: str, timeout: int = 30) -> str:
    """
    Execute Python code inline and return stdout + stderr.
    PREFERRED for: calculations, data analysis, text processing, quick scripts,
    simple web servers (use http.server), file parsing, and any Python work.
    Output is capped at 64 KB.
    WARNING: NOT for long-running processes (servers, listeners, loops).
    To start a server, use subprocess.Popen with output redirected to a log file.
    """
    try:
        if len(code.encode("utf-8", errors="ignore")) > 256 * 1024:
            return "run_python error: code exceeds 256 KB limit"
        try:
            timeout = max(1, min(int(timeout), 120))
        except Exception:
            timeout = 30
        result = _run_subprocess(
            ["python3", "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            cwd=str(AGENT_WORKSPACE),
        )
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        if len(out) > 64000:
            out = out[:64000] + "\n… [truncated at 64 KB]"
        if len(err) > 64000:
            err = err[:64000] + "\n… [truncated at 64 KB]"
        parts = []
        if out:
            parts.append(out)
        if err:
            parts.append(f"[stderr]\n{err}")
        if not parts:
            return "(no output)"
        return wrap_untrusted(
            "\n".join(parts), source="run_python", kind="command-output"
        )
    except subprocess.TimeoutExpired:
        return f"Python execution timed out after {timeout}s"
    except Exception as e:
        return f"run_python error: {e}"


@tool
def run_sql(query: str) -> str:
    """
    Execute a read-only SELECT query on the ContextCut session database.
    Only SELECT statements are allowed. Returns results as JSON.
    """
    try:
        import sqlite3, json
        from pathlib import Path

        session_file = str(
            Path(__file__).parent / ".contextcut_sessions.db"
        )
        if not Path(session_file).exists():
            return f"Session database not found at {session_file}"
        qs = query.strip().upper()
        if not qs.startswith("SELECT"):
            return "Only SELECT queries are allowed."
        db = sqlite3.connect(session_file, check_same_thread=False)
        db.row_factory = sqlite3.Row
        cursor = db.execute(query)
        fetched = cursor.fetchall()
        rows = [dict(row) for row in fetched[:500]]
        db.close()
        if not rows:
            return "Query returned no results."
        return wrap_untrusted(
            json.dumps(rows, indent=2, default=str)[:16000],
            source="session-database",
            kind="query-result",
        )
    except Exception as e:
        return f"run_sql error: {e}"


@tool
def plan(objective: str, context: str = "") -> str:
    """
    Create a structured, multi-step plan to accomplish a complex objective.
    Use this for tasks that require multiple tool calls in sequence.
    The agent should execute each step in order and report progress.
    """
    steps = [
        f"1. Analyze: Understand the objective and identify key requirements.",
        f"2. Research: Gather information using tools (web_search, vector_search, fetch_url).",
        f"3. Execute: Process the information — write code, run queries, analyze data.",
        f"4. Verify: Check results for accuracy and completeness.",
        f"5. Deliver: Present the final result to the user.",
    ]
    header = f"## Plan: {objective}"
    if context:
        header += f"\n\nContext: {context[:500]}"
    return header + "\n\n" + "\n".join(steps) + "\n\nProceed step by step. Call this tool again to revise the plan as needed."


# ── Persistent Memory (key-value across sessions) ──────────────────────────────

_AGENT_MEMORY_DB: str | None = None


def _get_memory_db() -> str:
    global _AGENT_MEMORY_DB
    if _AGENT_MEMORY_DB is None:
        _AGENT_MEMORY_DB = str(Path(__file__).parent / ".contextcut_sessions.db")
    return _AGENT_MEMORY_DB


def _ensure_memory_table(db_path: str):
    import sqlite3
    db = sqlite3.connect(db_path, check_same_thread=False)
    db.execute(
        """CREATE TABLE IF NOT EXISTS agent_memory (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated TEXT NOT NULL
        )"""
    )
    db.commit()
    db.close()


@tool
def remember(key: str, value: str) -> str:
    """
    Store a fact or value in persistent memory that persists across sessions.
    Use this to remember user preferences, important facts, or context
    that should be available in future conversations.
    Key should be a short, descriptive name (e.g. 'user_name', 'project_path').
    """
    try:
        db_path = _get_memory_db()
        _ensure_memory_table(db_path)
        import sqlite3
        from datetime import datetime
        db = sqlite3.connect(db_path, check_same_thread=False)
        db.execute(
            "INSERT OR REPLACE INTO agent_memory (key, value, updated) VALUES (?, ?, ?)",
            (key, value, datetime.now().isoformat()),
        )
        db.commit()
        db.close()
        return f"Stored '{key}' in persistent memory."
    except Exception as e:
        return f"remember error: {e}"


@tool
def recall(key: str = "") -> str:
    """
    Retrieve facts from persistent memory. If key is provided, returns that
    specific value. If key is empty, returns ALL stored memories.
    Use this at the start of a conversation to recall relevant context.
    """
    try:
        db_path = _get_memory_db()
        _ensure_memory_table(db_path)
        import sqlite3
        db = sqlite3.connect(db_path, check_same_thread=False)
        db.row_factory = sqlite3.Row
        if key:
            cursor = db.execute(
                "SELECT key, value, updated FROM agent_memory WHERE key = ?", (key,)
            )
        else:
            cursor = db.execute(
                "SELECT key, value, updated FROM agent_memory ORDER BY updated DESC"
            )
        rows = cursor.fetchall()
        db.close()
        if not rows:
            if key:
                return f"No memory found for key '{key}'."
            return "No memories stored yet."
        results = []
        for r in rows:
            results.append(f"[{r['key']}] ({r['updated']})\n{r['value']}")
        return "\n\n".join(results)
    except Exception as e:
        return f"recall error: {e}"


@tool
def forget(key: str) -> str:
    """
    Delete a specific fact from persistent memory by key.
    """
    try:
        db_path = _get_memory_db()
        _ensure_memory_table(db_path)
        import sqlite3
        db = sqlite3.connect(db_path, check_same_thread=False)
        db.execute("DELETE FROM agent_memory WHERE key = ?", (key,))
        affected = db.total_changes
        db.commit()
        db.close()
        if affected:
            return f"Deleted memory '{key}'."
        return f"No memory found with key '{key}'."
    except Exception as e:
        return f"forget error: {e}"


# ── Tool Composition (custom compound tools) ──────────────────────────────────

COMPOUND_TOOLS: dict[str, dict] = {}

# Cache for dynamically created @tool functions so build_agent reuses them
_COMPOUND_TOOL_FUNCS: dict[str, object] = {}


def _execute_compound_tool(name: str, **kwargs) -> str:
    """Execute a registered compound tool by name."""
    spec = COMPOUND_TOOLS.get(name)
    if not spec:
        return f"Compound tool '{name}' not found."
    steps = spec.get("steps", [])
    lines = [f"Running compound tool '{name}':"]
    for i, step in enumerate(steps):
        tool_name = step.get("tool", "")
        step_input = step.get("input", {})
        lines.append(f"\nStep {i+1}: {tool_name}({step_input})")
        # Find the function in ALL_TOOLS by name
        func = None
        for t in ALL_TOOLS:
            if t.name == tool_name:
                func = t
                break
        if not func:
            lines.append(f"  Error: tool '{tool_name}' not found.")
            continue
        try:
            if isinstance(step_input, dict):
                result = func.invoke(step_input)
            else:
                result = func.invoke({"input": step_input})
            result_str = str(result)[:2000]
            lines.append(f"  Result: {result_str}")
        except Exception as e:
            lines.append(f"  Error: {e}")
    return "\n".join(lines)


@tool
def compose_tool(
    name: str,
    description: str,
    steps: str,
) -> str:
    """
    Create a new compound tool that chains multiple primitive tools together.
    Once created, the compound tool can be called by name like any other tool.
    
    Parameters:
      name: Short unique name for the new tool (e.g. 'research_and_summarize')
      description: What this compound tool does (shown to the LLM)
      steps: JSON array of step objects. Each step has:
             {"tool": "tool_name", "input": {"param": "value"}}
             
    Example steps:
      [{"tool": "vector_search", "input": {"query": "topic", "top_k": 3}},
       {"tool": "web_search", "input": {"query": "topic recent"}},
       {"tool": "run_python", "input": {"code": "print('done')"}}]
    """
    try:
        import json
        parsed_steps = json.loads(steps) if isinstance(steps, str) else steps
        if not isinstance(parsed_steps, list) or not parsed_steps:
            return "steps must be a non-empty JSON array."
        for s in parsed_steps:
            if not isinstance(s, dict) or "tool" not in s:
                return "Each step must be an object with a 'tool' key."
            # Validate tool exists
            found = False
            for t in ALL_TOOLS:
                if t.name == s["tool"]:
                    found = True
                    break
            if not found:
                return f"Tool '{s['tool']}' is not a valid primitive tool."
        COMPOUND_TOOLS[name] = {
            "description": description,
            "steps": parsed_steps,
        }
        # Clear cache so build_agent picks it up
        if name in _COMPOUND_TOOL_FUNCS:
            del _COMPOUND_TOOL_FUNCS[name]
        return (
            f"Compound tool '{name}' created with {len(parsed_steps)} steps.\n"
            f"Description: {description}\n"
            f"You can now call {name}() like any other tool."
        )
    except json.JSONDecodeError as e:
        return f"Invalid JSON in steps: {e}"
    except Exception as e:
        return f"compose_tool error: {e}"


def _get_dynamic_tools() -> list:
    """Return compound tool wrappers for registered COMPOUND_TOOLS."""
    import functools
    result = []
    for name, spec in COMPOUND_TOOLS.items():
        if name in _COMPOUND_TOOL_FUNCS:
            result.append(_COMPOUND_TOOL_FUNCS[name])
            continue

        def _make_runner(n=name):
            return lambda **kwargs: _execute_compound_tool(n, **kwargs)

        dynamic_func = tool(
            _make_runner(name),
            name=name,
            description=spec.get("description", ""),
        )
        _COMPOUND_TOOL_FUNCS[name] = dynamic_func
        result.append(dynamic_func)
    return result


# ── Tool registry ─────────────────────────────────────────────────────────────



# ── EMCraft Locked Shell & Playwright Smoke-Test Gate ─────────────────────────

_EMCRAFT_ANCHOR = "/* === EMCRAFT_MODULES_ANCHOR === */"

_EMCRAFT_SHELL_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.css" crossorigin="anonymous" />
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.9/dist/katex.min.js" crossorigin="anonymous"></script>
<script type="importmap">
{
  "imports": {
    "three": "https://unpkg.com/three@0.160.0/build/three.module.js",
    "three/addons/": "https://unpkg.com/three@0.160.0/examples/jsm/"
  }
}
</script>
<style>
  :root {
    --bg: #0b0f19;
    --panel: rgba(15, 23, 42, 0.86);
    --border: rgba(56, 189, 248, 0.22);
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --ok: #68d391;
    --bad: #fc8181;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; height: 100%; overflow: hidden;
    background: var(--bg); color: var(--text);
    font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    font-size: 13px;
  }
  #shell { display: grid; grid-template-rows: auto 1fr; height: 100%; }
  #topbar {
    display: flex; align-items: center; gap: 16px;
    padding: 10px 16px;
    border-bottom: 1px solid rgba(56,189,248,0.15);
    background: rgba(2,6,23,0.6);
  }
  #topbar h1 { margin: 0; font-weight: 700; letter-spacing: 0.04em; font-size: 15px; color: #f1f5f9; }
  #topbar .sub { color: var(--muted); font-size: 12px; }
  #topbar .badge {
    margin-left: auto; font-size: 11px; color: var(--accent);
    background: rgba(56,189,248,0.12); border: 1px solid rgba(56,189,248,0.3);
    padding: 3px 9px; border-radius: 999px; font-variant-numeric: tabular-nums;
  }
  #body { display: grid; grid-template-columns: 244px 1fr; min-height: 0; }
  #sidebar {
    border-right: 1px solid rgba(56,189,248,0.12);
    background: rgba(2,6,23,0.45);
    overflow-y: auto;
    padding: 10px 8px;
  }
  #sidebar h2 {
    margin: 0; font-size: 10px; text-transform: uppercase; letter-spacing: 0.14em;
    color: var(--muted); padding: 6px 8px 10px; font-weight: 600;
  }
  #module-list { display: flex; flex-direction: column; gap: 4px; }
  .mod-btn {
    display: flex; align-items: flex-start; gap: 8px;
    width: 100%; text-align: left;
    padding: 8px 10px;
    border-radius: 8px; border: 1px solid transparent;
    background: transparent; color: var(--text);
    font-size: 12px; line-height: 1.35; cursor: pointer;
  }
  .mod-btn:hover { background: rgba(56,189,248,0.08); }
  .mod-btn.active { background: rgba(56,189,248,0.16); border-color: rgba(56,189,248,0.4); }
  .mod-btn .num { font-size: 10px; color: var(--muted); font-variant-numeric: tabular-nums; min-width: 16px; margin-top: 1px; }
  #main { display: flex; flex-direction: column; min-height: 0; }
  #stage { flex: 1; position: relative; min-height: 0; overflow: hidden; background: #0a0e13; }
  #stage canvas.webgl, #chart-canvas {
    position: absolute; inset: 0; width: 100% !important; height: 100% !important; display: block;
  }
  #chart-canvas { display: none; z-index: 2; pointer-events: none; }
  #controls {
    position: absolute; top: 12px; right: 12px; width: 295px;
    max-height: calc(100% - 24px); overflow-y: auto;
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    box-shadow: 0 12px 40px rgba(0,0,0,0.55); backdrop-filter: blur(14px);
    padding: 12px 14px; font-size: 12px; z-index: 10;
  }
  .ctl { margin-bottom: 10px; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px; }
  .ctl:last-child { margin-bottom: 0; }
  .ctl label { color: var(--muted); font-size: 11px; flex: 1 1 auto; }
  .ctl .val { color: var(--accent); font-size: 11px; font-variant-numeric: tabular-nums; min-width: 44px; text-align: right; }
  .ctl input[type="range"] {
    width: 100%; height: 4px; border-radius: 2px; order: 3;
    background: rgba(56,189,248,0.2); outline: none; -webkit-appearance: none;
  }
  .ctl input[type="range"]::-webkit-slider-thumb {
    -webkit-appearance: none; width: 14px; height: 14px; border-radius: 50%;
    background: var(--accent); cursor: pointer; box-shadow: 0 0 8px rgba(56,189,248,0.6);
  }
  .ctl input[type="checkbox"] { accent-color: var(--accent); }
  .ctl select {
    width: 100%; padding: 6px 8px; border-radius: 7px;
    background: rgba(2,6,23,0.75); color: var(--text);
    border: 1px solid rgba(56,189,248,0.25); font-size: 12px; outline: none;
  }
  #hud {
    position: absolute; left: 12px; bottom: 12px; width: 380px; max-width: calc(100% - 330px);
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    box-shadow: 0 12px 40px rgba(0,0,0,0.55); backdrop-filter: blur(14px);
    padding: 12px 14px; font-size: 12px; z-index: 10;
  }
  #hud-title { font-weight: 600; color: #f1f5f9; font-size: 12px; margin-bottom: 6px; }
  #hud-eq { color: #cbd5e1; min-height: 20px; margin-bottom: 8px; }
  #hud-eq .katex { font-size: 0.95em; }
  #hud-values { display: grid; grid-template-columns: 1fr auto; gap: 3px 12px; }
  #hud-values .k { color: var(--muted); font-size: 11px; }
  #hud-values .v {
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    color: var(--accent); font-variant-numeric: tabular-nums; font-size: 12px; text-align: right;
  }
  #bottom {
    height: 31vh; min-height: 185px;
    display: grid; grid-template-columns: 1fr 1fr;
    border-top: 1px solid rgba(56,189,248,0.12);
    background: rgba(2,6,23,0.5);
  }
  #lesson, #quiz { overflow-y: auto; padding: 14px 16px; }
  #lesson { border-right: 1px solid rgba(56,189,248,0.12); }
  #lesson h3, #quiz h3 { margin: 0 0 8px; font-size: 13px; color: #f1f5f9; }
  #lesson p { margin: 0 0 8px; font-size: 12px; line-height: 1.55; color: #cbd5e1; }
  #lesson .eq, #lesson .eqblock { margin: 8px 0; color: #e2e8f0; }
  .qcard { margin-bottom: 12px; }
  .qcard .qtext { font-size: 12px; color: #e2e8f0; margin-bottom: 6px; }
  .qcard .opts { display: flex; flex-direction: column; gap: 4px; }
  .qcard .opts button {
    text-align: left; padding: 5px 9px; border-radius: 6px; cursor: pointer;
    background: rgba(15, 23, 42, 0.7); color: #cbd5e1;
    border: 1px solid rgba(56,189,248,0.18); font-size: 11.5px;
  }
  .qcard .opts button:hover { background: rgba(56,189,248,0.12); }
  .qcard .opts button.correct { border-color: var(--ok); background: rgba(104,211,145,0.18); color: #f0fff4; }
  .qcard .opts button.wrong { border-color: var(--bad); background: rgba(252,129,129,0.18); color: #fff5f5; }
  .qcard .fb { font-size: 11px; color: var(--muted); margin-top: 4px; }
  @media (max-width: 900px) {
    #body { grid-template-columns: 1fr; }
    #sidebar { display: none; }
    #controls { width: 240px; }
    #hud { width: calc(100% - 24px); max-width: none; }
    #bottom { grid-template-columns: 1fr; height: 40vh; }
    #lesson { border-right: none; border-bottom: 1px solid rgba(56,189,248,0.12); }
  }
</style>
</head>
<body>
<div id="shell">
  <header id="topbar">
    <h1>__TITLE__</h1>
    <span class="sub">__SUBTITLE__</span>
    <span class="badge" id="status-badge">0 / 0</span>
  </header>
  <div id="body">
    <aside id="sidebar">
      <h2>Modules</h2>
      <div id="module-list"></div>
    </aside>
    <section id="main">
      <div id="stage">
        <canvas id="chart-canvas"></canvas>
        <div id="controls"></div>
        <div id="hud">
          <div id="hud-title">—</div>
          <div id="hud-eq"></div>
          <div id="hud-values"></div>
        </div>
      </div>
      <div id="bottom">
        <div id="lesson"></div>
        <div id="quiz"></div>
      </div>
    </section>
  </div>
</div>
<script type="module">
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

const stageEl    = document.getElementById("stage");
const chartEl    = document.getElementById("chart-canvas");
const controlsEl = document.getElementById("controls");
const hudTitle   = document.getElementById("hud-title");
const hudEq      = document.getElementById("hud-eq");
const hudValues  = document.getElementById("hud-values");
const lessonEl   = document.getElementById("lesson");
const quizEl     = document.getElementById("quiz");
const moduleList = document.getElementById("module-list");
const badgeEl    = document.getElementById("status-badge");

const renderer = new THREE.WebGLRenderer({ antialias: true });
const initW = Math.max(1, stageEl.clientWidth || window.innerWidth - 244);
const initH = Math.max(1, stageEl.clientHeight || Math.round(window.innerHeight * 0.6));
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
renderer.setSize(initW, initH);
renderer.setClearColor(0x0a0e13, 1);
renderer.domElement.classList.add("webgl");
renderer.domElement.style.outline = "none";
stageEl.appendChild(renderer.domElement);

const scene = new THREE.Scene();
scene.fog = new THREE.FogExp2(0x0a0e13, 0.03);
const camera = new THREE.PerspectiveCamera(50, initW / initH, 0.1, 200);
camera.position.set(4.6, 3.6, 5.6);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = false;
controls.enableZoom = false;
controls.minDistance = 1.5;
controls.maxDistance = 40;

renderer.domElement.addEventListener("wheel", (e) => {
  e.preventDefault();
  const dir = Math.sign(e.deltaY);
  if (!dir) return;
  const offset = camera.position.clone().sub(controls.target);
  const dist = offset.length() || 1;
  const factor = dir > 0 ? 1.04 : 1 / 1.04;
  offset.setLength(Math.min(40, Math.max(1.5, dist * factor)));
  camera.position.copy(controls.target).add(offset);
}, { passive: false });

scene.add(new THREE.AmbientLight(0xffffff, 0.65));
const dirLight = new THREE.DirectionalLight(0xffffff, 0.9);
dirLight.position.set(5, 8, 6);
scene.add(dirLight);

const content = new THREE.Group();
scene.add(content);

function disposeObj(o) {
  o.traverse(n => {
    const isSharedArrowGeo = n.isArrowHelper || (n.parent && n.parent.isArrowHelper);
    if (!isSharedArrowGeo && n.geometry) n.geometry.dispose();
    if (n.material) {
      if (Array.isArray(n.material)) n.material.forEach(m => m.dispose());
      else n.material.dispose();
    }
  });
}

function clearContent() {
  while (content.children.length) disposeObj(content.children.pop());
}

function addAxes(group, len = 3.2) {
  const mk = (color, a, b) => new THREE.Line(
    new THREE.BufferGeometry().setFromPoints([a, b]),
    new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.75 })
  );
  group.add(mk(0xef4444, new THREE.Vector3(-len, 0, 0), new THREE.Vector3(len, 0, 0)));
  group.add(mk(0x22c55e, new THREE.Vector3(0, -len, 0), new THREE.Vector3(0, len, 0)));
  group.add(mk(0x3b82f6, new THREE.Vector3(0, 0, -len), new THREE.Vector3(0, 0, len)));
}

function addGrid(group, size = 8, y = -2.2) {
  const g = new THREE.GridHelper(size, 16, 0x1e2a36, 0x1e2a36);
  g.position.y = y;
  group.add(g);
}

function addArrowField(group, fn, opts = {}) {
  if (Array.isArray(group)) {
    const color = typeof fn === "number" ? fn : 0x7fd1ff;
    const g = new THREE.Group();
    for (const v of group) {
      const dir = v.dir.clone().normalize();
      const L = v.len ?? 1;
      g.add(new THREE.ArrowHelper(dir, v.origin, L, color, L * 0.25, L * 0.15));
    }
    content.add(g);
    return g;
  }
  const { range = 1.8, step = 0.6, color = 0x4fd1c5, scale = 0.35, maxLen = 0.55 } = opts;
  const arrows = [];
  for (let x = -range; x <= range + 1e-9; x += step) {
    for (let y = -range; y <= range + 1e-9; y += step) {
      for (let z = -range; z <= range + 1e-9; z += step) {
        const v = fn(x, y, z);
        const len = Math.hypot(v[0], v[1], v[2]);
        if (len < 1e-6) continue;
        const dir = new THREE.Vector3(v[0], v[1], v[2]).normalize();
        const L = Math.min(len * scale, maxLen);
        const arrow = new THREE.ArrowHelper(dir, new THREE.Vector3(x, y, z), L, color, L * 0.35, L * 0.2);
        group.add(arrow);
        arrows.push(arrow);
      }
    }
  }
  return arrows;
}

function renderMath(el, tex, display = true) {
  if (window.katex) {
    try { katex.render(tex, el, { throwOnError: false, displayMode: display }); return; } catch (e) {}
  }
  el.textContent = tex;
}

function renderAllMath(root) {
  root.querySelectorAll("[data-tex]").forEach(el => {
    renderMath(el, el.getAttribute("data-tex"), el.classList.contains("eq") || el.classList.contains("eqblock"));
  });
}

function setHud(title, eqTex, rows) {
  hudTitle.textContent = title;
  renderMath(hudEq, eqTex, true);
  hudValues.innerHTML = rows.map(r => `<span class="k">${r.k}</span><span class="v">${r.v}</span>`).join("");
}

function fmt(v, d = 3) {
  return isFinite(v) ? (v >= 0 ? "+" : "") + v.toFixed(d) : "—";
}

const modules = [];

/* === EMCRAFT_MODULES_ANCHOR === */

let activeIdx = 0;
const progress = {};

function buildModuleList() {
  moduleList.innerHTML = "";
  modules.forEach((m, i) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "mod-btn";
    b.dataset.idx = String(i);
    b.innerHTML = `<span class="num">${i + 1}.</span>${m.title}`;
    b.addEventListener("click", () => selectModule(i));
    moduleList.appendChild(b);
  });
}

function buildControls(mod) {
  controlsEl.innerHTML = "";
  if (!mod.state) mod.state = {};
  (mod.controls || []).forEach(c => {
    if (!(c.id in mod.state)) mod.state[c.id] = c.value;
    const row = document.createElement("div");
    row.className = "ctl";
    const lab = document.createElement("label");
    lab.textContent = c.label || c.id;
    row.appendChild(lab);
    if (c.type === "select") {
      const sel = document.createElement("select");
      (c.options || []).forEach(opt => {
        const o = document.createElement("option");
        o.value = opt; o.textContent = opt;
        if (opt === mod.state[c.id]) o.selected = true;
        sel.appendChild(o);
      });
      sel.addEventListener("change", () => { mod.state[c.id] = sel.value; mod.update(); });
      row.appendChild(sel);
    } else if (c.type === "check") {
      const inp = document.createElement("input");
      inp.type = "checkbox";
      inp.checked = !!mod.state[c.id];
      inp.addEventListener("change", () => { mod.state[c.id] = inp.checked; mod.update(); });
      row.appendChild(inp);
    } else {
      const inp = document.createElement("input");
      inp.type = "range";
      inp.min = c.min ?? 0; inp.max = c.max ?? 1; inp.step = c.step ?? 0.01;
      inp.value = mod.state[c.id];
      const val = document.createElement("span");
      val.className = "val";
      val.textContent = Number(mod.state[c.id]).toFixed(2);
      inp.addEventListener("input", () => {
        mod.state[c.id] = parseFloat(inp.value);
        val.textContent = Number(mod.state[c.id]).toFixed(2);
        mod.update();
      });
      row.appendChild(inp);
      row.appendChild(val);
    }
    controlsEl.appendChild(row);
  });
}

function buildLesson(mod) {
  const raw = mod.lesson || mod.blurb || "";
  lessonEl.innerHTML = raw.trim().startsWith("<") ? raw : `<h3>${mod.title}</h3><p>${raw}</p>`;
  renderAllMath(lessonEl);
}

function buildQuiz(mod) {
  quizEl.innerHTML = "<h3>Concept Check</h3>";
  const key = mod.id || String(activeIdx);
  progress[key] = progress[key] || {};
  (mod.quiz || []).forEach((q, qi) => {
    const card = document.createElement("div");
    card.className = "qcard";
    const qt = document.createElement("div");
    qt.className = "qtext";
    qt.textContent = `${qi + 1}. ${q.q}`;
    card.appendChild(qt);
    const opts = document.createElement("div");
    opts.className = "opts";
    const fb = document.createElement("div");
    fb.className = "fb";
    q.options.forEach((opt, oi) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = opt;
      btn.addEventListener("click", () => {
        progress[key][qi] = oi;
        opts.querySelectorAll("button").forEach((b, idx) => {
          b.classList.toggle("correct", idx === q.answer);
          b.classList.toggle("wrong", idx === oi && oi !== q.answer);
        });
        fb.textContent = oi === q.answer ? ("✓ " + (q.explain || "Correct")) : ("✗ " + (q.explain || "Try again"));
        updateBadge();
      });
      opts.appendChild(btn);
    });
    card.appendChild(opts);
    card.appendChild(fb);
    quizEl.appendChild(card);
  });
  updateBadge();
}

function updateBadge() {
  let correct = 0, total = 0;
  modules.forEach((m, i) => {
    const saved = progress[m.id || String(i)] || {};
    (m.quiz || []).forEach((q, qi) => { total++; if (saved[qi] === q.answer) correct++; });
  });
  badgeEl.textContent = `${correct} / ${total} CORRECT`;
}

function selectModule(idx) {
  if (!modules.length || idx < 0 || idx >= modules.length) return;
  activeIdx = idx;
  const mod = modules[idx];
  moduleList.querySelectorAll(".mod-btn").forEach(b => b.classList.toggle("active", Number(b.dataset.idx) === idx));
  buildControls(mod);
  buildLesson(mod);
  buildQuiz(mod);
  clearContent();
  camera.position.set(4.6, 3.6, 5.6);
  controls.target.set(0, 0, 0);
  controls.update();
  chartEl.style.display = "none";
  renderer.domElement.style.display = "block";
  if (typeof mod.build === "function") mod.build();
  mod._built = true;
  if (typeof mod.update === "function") mod.update();
  renderer.render(scene, camera);
}

function onResize() {
  const rect = stageEl.getBoundingClientRect();
  const w = Math.max(1, Math.round(rect.width || stageEl.clientWidth));
  const h = Math.max(1, Math.round(rect.height || stageEl.clientHeight));
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  renderer.setSize(w, h);
  chartEl.width = Math.round(w * Math.min(window.devicePixelRatio || 1, 2));
  chartEl.height = Math.round(h * Math.min(window.devicePixelRatio || 1, 2));
  const mod = modules[activeIdx];
  if (mod && mod._built && typeof mod.update === "function") {
    mod.update();
    renderer.render(scene, camera);
  }
}

buildModuleList();
selectModule(0);
window.addEventListener("resize", onResize);
if (window.ResizeObserver) new ResizeObserver(onResize).observe(stageEl);
onResize();

let last = performance.now();
function animate(now) {
  const dt = Math.min(0.05, (now - last) / 1000);
  last = now;
  const mod = modules[activeIdx];
  if (mod && mod._built && typeof mod.tick === "function") mod.tick(dt);
  controls.update();
  if (!Number.isFinite(camera.position.x) || !Number.isFinite(camera.position.y) || !Number.isFinite(camera.position.z)) {
    camera.position.set(4.6, 3.6, 5.6);
    controls.target.set(0, 0, 0);
    controls.update();
  }
  renderer.render(scene, camera);
  requestAnimationFrame(animate);
}
requestAnimationFrame(animate);
</script>
</body>
</html>
"""


def _check_emcraft_structure(html: str) -> list[str]:
    """Static contract and layout check for EMCraft HTML files."""
    issues = []
    for selector in ("#shell {", "#body {", "#sidebar {", "#stage {", "#module-list {"):
        if selector not in html:
            issues.append(f"Missing required layout CSS rule: {selector}")
    if "</html>" in html:
        trailing = html.split("</html>", 1)[1].strip()
        if trailing:
            issues.append(f"Unexpected trailing content after </html> ({len(trailing)} chars)")
    if html.count("<script") != html.count("</script>"):
        issues.append("Unbalanced <script> / </script> tags")
    for m in re.finditer(r"update\s*\(([^)]*)\)", html):
        params = [x.strip() for x in m.group(1).split(",") if x.strip()]
        if len(params) > 1:
            issues.append(
                f"Module update({m.group(1)}) expects {len(params)} args; UI controller calls mod.update() with 0 args"
            )
    return issues


@tool
def init_emcraft_shell(path: str, title: str, subtitle: str = "") -> str:
    """
    Create a new EMCraft interactive 3D HTML file from the locked canonical shell.
    Includes full vertical sidebar CSS, WebGL stage sizing, smooth wheel zoom,
    and the /* === EMCRAFT_MODULES_ANCHOR === */ insertion marker.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    p.parent.mkdir(parents=True, exist_ok=True)
    rendered = (
        _EMCRAFT_SHELL_TEMPLATE
        .replace("__TITLE__", title)
        .replace("__SUBTITLE__", subtitle)
    )
    p.write_text(rendered, encoding="utf-8")
    return f"Initialized locked EMCraft shell at {path} ({len(rendered)} bytes). Insert modules at {_EMCRAFT_ANCHOR}."


@tool
def append_emcraft_module(path: str, module_code: str) -> str:
    """
    Insert a single `modules.push({...});` block at /* === EMCRAFT_MODULES_ANCHOR === */
    inside an EMCraft HTML file, preserving the locked shell and UI controller.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    if not p.is_file():
        return f"append_emcraft_module error: file not found: {path}"
    html = p.read_text(encoding="utf-8")
    if _EMCRAFT_ANCHOR not in html:
        return f"append_emcraft_module error: {_EMCRAFT_ANCHOR} not found in {path}"
    block = module_code.strip()
    if not block.startswith("modules.push("):
        return "append_emcraft_module error: module_code must start with `modules.push({`"
    updated = html.replace(
        _EMCRAFT_ANCHOR, block + "\n\n" + _EMCRAFT_ANCHOR, 1
    )
    p.write_text(updated, encoding="utf-8")
    issues = _check_emcraft_structure(updated)
    count = updated.count("modules.push(")
    if issues:
        return f"Inserted module #{count}, but structural check flagged: {'; '.join(issues)}"
    return json.dumps({"status": "ok", "path": path, "module_count": count, "structure": "valid"})


@tool
def verify_emcraft_html(path: str) -> str:
    """
    Run a headless Playwright smoke-test gate on an EMCraft HTML file:
    verifies vertical sidebar layout, stage dimensions > 100px, clicks every module button,
    exercises controls, and fails if any pageerror or console.error occurs.
    """
    p = resolve_agent_path(path)
    if is_sensitive_path(str(p)):
        return f"Access denied: sensitive path: {path}"
    if not p.is_file():
        return f"verify_emcraft_html error: file not found: {path}"
    html = p.read_text(encoding="utf-8")
    issues = _check_emcraft_structure(html)
    if issues:
        return "VERIFY FAILED (structural):\n- " + "\n- ".join(issues)

    probe = f"""
import json, sys
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except Exception as e:
    print(json.dumps({{"status": "skipped_no_playwright", "reason": str(e)}}))
    sys.exit(0)

uri = Path({str(p)!r}).resolve().as_uri()
errors = []
with sync_playwright() as pw:
    browser = pw.chromium.launch(headless=True, args=["--use-gl=angle", "--use-angle=swiftshader"])
    page = browser.new_page(viewport={{"width": 1440, "height": 900}})
    page.on("pageerror", lambda err: errors.append(f"pageerror: {{err}}"))
    page.on("console", lambda msg: errors.append(f"console.error: {{msg.text}}") if msg.type == "error" else None)
    page.goto(uri, wait_until="domcontentloaded")
    page.wait_for_timeout(400)
    stage_box = page.locator("#stage").bounding_box() or {{"width": 0, "height": 0}}
    if stage_box["height"] < 120 or stage_box["width"] < 200:
        errors.append(f"stage collapsed: {{stage_box}}")
    btns = page.locator(".mod-btn")
    n = btns.count()
    if n == 0:
        errors.append("no .mod-btn elements rendered")
    for i in range(n):
        btns.nth(i).click()
        page.wait_for_timeout(120)
        sliders = page.locator("#controls input[type='range']")
        if sliders.count() > 0:
            sliders.first.dispatch_event("input")
    browser.close()

print(json.dumps({{"status": "ok" if not errors else "fail", "modules_tested": n, "stage": stage_box, "errors": errors}}))
"""
    res = _run_subprocess(
        ["python3", "-c", probe],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=45,
        cwd=str(AGENT_WORKSPACE),
    )
    out = (res.stdout or "").strip()
    err = (res.stderr or "").strip()
    if res.returncode != 0:
        return f"verify_emcraft_html error (exit {res.returncode}):\n{err}\n{out}"
    return out or err or "verify_emcraft_html: no output"


# ── Git / GitHub PR tools ─────────────────────────────────────────────────────

_GIT_BRANCH_RE = re.compile(r"[A-Za-z0-9._/-]+")


def _run_git(args: list, timeout: int = SHELL_TIMEOUT):
    """Run a git command in AGENT_WORKSPACE without a shell."""
    return _run_subprocess(
        ["git"] + list(args),
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        cwd=str(AGENT_WORKSPACE),
    )


def _git_is_secret_file(path: str) -> bool:
    """True for credential-like paths that must never be auto-committed."""
    p = Path(path)
    name = p.name
    if name in SECRET_NAMES or name.startswith(SECRET_PREFIXES):
        return True
    if Path(name).suffix.lower() in SECRET_SUFFIXES:
        return True
    return any(part in SECRET_DIRS for part in p.parts)


def _parse_porcelain_paths(porcelain: str) -> list:
    """Extract file paths from `git status --porcelain` output."""
    paths = []
    for line in (porcelain or "").splitlines():
        if len(line) < 4:
            continue
        entry = line[3:]
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1]
        entry = entry.strip().strip('"')
        if entry:
            paths.append(entry)
    return paths


def _format_proc_result(result, source: str) -> str:
    out = (result.stdout or "").strip()
    err = (result.stderr or "").strip()
    parts = []
    if out:
        parts.append(out)
    if err:
        parts.append(f"[stderr]\n{err}")
    if not parts:
        parts.append("(no output)")
    return wrap_untrusted("\n".join(parts), source=source, kind="command-output")


@tool
def git_create_branch(branch_name: str) -> str:
    """
    Create and check out a new git branch in the workspace
    (`git checkout -b <branch_name>`).
    Branch names may only contain letters, digits, and . _ / -
    (e.g. feature/my-feature-1). Returns git stdout/stderr.
    """
    if not branch_name or not _GIT_BRANCH_RE.fullmatch(branch_name):
        return (
            "git_create_branch error: invalid branch name. Use only the "
            "characters [A-Za-z0-9._/-] (e.g. feature/my-feature-1)."
        )
    try:
        result = _run_git(["checkout", "-b", branch_name])
        if result.returncode != 0:
            err = (result.stderr or "").strip() or (result.stdout or "").strip()
            return (
                f"git_create_branch error (exit {result.returncode}): "
                f"{err or 'no output'}"
            )
        return _format_proc_result(
            result, source=f"git:checkout -b {branch_name[:80]}"
        )
    except subprocess.TimeoutExpired:
        return f"git_create_branch timed out after {SHELL_TIMEOUT}s"
    except Exception as e:
        return f"git_create_branch error: {e}"


@tool
def git_commit_verified(message: str) -> str:
    """
    Verify-then-commit: read `git status --porcelain`, stage modified/untracked
    files that are NOT secrets (.env, *.key, *.pem, .ssh, id_rsa, ...), then run
    `git commit -m <message>`. Secret files are skipped and reported.
    Requires human approval unless unattended mode is on.
    """
    message = (message or "").strip()
    if not message:
        return "git_commit_verified error: commit message is required"
    try:
        status = _run_git(["status", "--porcelain"])
        if status.returncode != 0:
            err = (status.stderr or "").strip() or (status.stdout or "").strip()
            return (
                f"git_commit_verified error: git status failed "
                f"(exit {status.returncode}): {err or 'no output'}"
            )
        raw_paths = _parse_porcelain_paths(status.stdout)
        skipped = [p for p in raw_paths if _git_is_secret_file(p)]
        to_stage = [p for p in raw_paths if not _git_is_secret_file(p)]
        if not to_stage:
            if skipped:
                return (
                    "git_commit_verified: nothing to commit — all changed files "
                    f"were secret-filtered: {', '.join(skipped[:10])}"
                )
            return "git_commit_verified: working tree clean — nothing to commit"
        staged = _run_git(["add", "--"] + to_stage)
        if staged.returncode != 0:
            err = (staged.stderr or "").strip() or (staged.stdout or "").strip()
            return (
                f"git_commit_verified error: git add failed "
                f"(exit {staged.returncode}): {err or 'no output'}"
            )
        commit = _run_git(["commit", "-m", message])
        if commit.returncode != 0:
            err = (commit.stderr or "").strip() or (commit.stdout or "").strip()
            return (
                f"git_commit_verified error (exit {commit.returncode}): "
                f"{err or 'no output'}"
            )
        out = (commit.stdout or "").strip() or "(no output)"
        if skipped:
            out += f"\n[skipped secret files: {', '.join(skipped[:10])}]"
        err = (commit.stderr or "").strip()
        if err:
            out += f"\n[stderr]\n{err}"
        return wrap_untrusted(out, source="git:commit", kind="command-output")
    except subprocess.TimeoutExpired:
        return f"git_commit_verified timed out after {SHELL_TIMEOUT}s"
    except Exception as e:
        return f"git_commit_verified error: {e}"


@tool
def gh_create_pr(title: str, body: str, base: str = "main") -> str:
    """
    Create a GitHub pull request for the current branch with
    `gh pr create --title <title> --body <body> --base <base>` and return the
    PR URL. Requires the gh CLI on PATH. Requires human approval unless
    unattended mode is on.
    """
    if shutil.which("gh") is None:
        return (
            "gh_create_pr error: gh CLI not found on PATH. "
            "Install it from https://cli.github.com and run `gh auth login`."
        )
    try:
        result = _run_subprocess(
            [
                "gh",
                "pr",
                "create",
                "--title",
                title,
                "--body",
                body,
                "--base",
                base,
            ],
            shell=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=SHELL_TIMEOUT,
            cwd=str(AGENT_WORKSPACE),
        )
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        if result.returncode != 0:
            return (
                f"gh_create_pr error (exit {result.returncode}): "
                f"{err or out or 'no output'}"
            )
        url_match = re.search(r"https?://\S+", out)
        if url_match:
            return wrap_untrusted(
                f"PR created: {url_match.group(0)}",
                source="gh:pr create",
                kind="command-output",
            )
        return wrap_untrusted(
            out or "(no output)", source="gh:pr create", kind="command-output"
        )
    except subprocess.TimeoutExpired:
        return f"gh_create_pr timed out after {SHELL_TIMEOUT}s"
    except Exception as e:
        return f"gh_create_pr error: {e}"


# ── Context-mode sandbox tools ────────────────────────────────────────────────
import context_mode_sandbox

ctx_execute = tool(context_mode_sandbox.ctx_execute)
ctx_execute_file = tool(context_mode_sandbox.ctx_execute_file)
ctx_search = tool(context_mode_sandbox.ctx_search)
ctx_resume = tool(context_mode_sandbox.ctx_resume)

# ── Tool registry ─────────────────────────────────────────────────────────────
# ALL_TOOLS is grouped by family; TOOL_DESCRIPTIONS mirrors the same grouping.
# Keep both in sync — /api/agent/tools and several tests rely on them.

# Filesystem & shell
_FILESYSTEM_TOOLS = [
    shell_exec,
    read_file,
    write_file,
    append_file,
    diff_files,
    list_dir,
]

# Web & knowledge base
_KNOWLEDGE_TOOLS = [
    web_search,
    fetch_url,
    vector_search,
    ingest_file,
    list_knowledge,
    delete_knowledge,
]

# Session introspection & self-knowledge
_SESSION_TOOLS = [
    system_info,
    get_context_logs,
    get_session_stats,
    contextcut_help,
]

# Compute & planning
_COMPUTE_TOOLS = [
    run_python,
    run_sql,
    plan,
    compose_tool,
]

# Persistent memory
_MEMORY_TOOLS = [
    remember,
    recall,
    forget,
]

# EMCraft interactive 3D lab
_EMCRAFT_TOOLS = [
    init_emcraft_shell,
    append_emcraft_module,
    verify_emcraft_html,
]

# Git & GitHub
_GIT_TOOLS = [
    git_create_branch,
    git_commit_verified,
    gh_create_pr,
]

# Context-mode sandbox
_CONTEXT_MODE_TOOLS = [
    ctx_execute,
    ctx_execute_file,
    ctx_search,
    ctx_resume,
]

ALL_TOOLS = (
    _FILESYSTEM_TOOLS
    + _KNOWLEDGE_TOOLS
    + _SESSION_TOOLS
    + _COMPUTE_TOOLS
    + _MEMORY_TOOLS
    + _EMCRAFT_TOOLS
    + _GIT_TOOLS
    + _CONTEXT_MODE_TOOLS
)

TOOL_DESCRIPTIONS = {
    # Filesystem & shell
    "shell_exec": "Run ONE command without a shell (git, apt, compile, processes). No chaining: ; && || | & $() backticks < > are rejected. NOT for Python — use run_python.",
    "read_file": "Read any local file (text or binary). Use in place of shell_exec cat.",
    "write_file": "Write / overwrite a local file (auto-backup), max 120 lines or 4,500 chars per call. Use in place of shell_exec echo/heredoc.",
    "append_file": "Append the next section to a file (max 120 lines or 4,500 chars per call); use for files over 100 lines.",
    "diff_files": "Unified diff between two files.",
    "list_dir": "Directory tree listing. Use in place of shell_exec ls.",
    # Web & knowledge base
    "web_search": "DuckDuckGo web search for up-to-date information.",
    "fetch_url": "Fetch a URL as plain text.",
    "vector_search": "Query the local knowledge base (Qdrant RAG). Use for questions about the codebase or ingested docs.",
    "ingest_file": "Re-ingest a knowledge file into Qdrant.",
    "list_knowledge": "List all files in KB with chunk counts from Qdrant.",
    "delete_knowledge": "Delete vectors for a file from Qdrant (not the file itself).",
    # Session introspection & self-knowledge
    "system_info": "CPU / RAM / GPU / disk snapshot. Use in place of shell_exec free/df/nvidia-smi.",
    "get_context_logs": "Retrieve conversation history for a session.",
    "get_session_stats": "Token counts and context usage for a session.",
    "contextcut_help": "Return ContextCut PRO's capabilities and usage guide. Use for questions about your own features or how to use ContextCut PRO.",
    # Compute & planning
    "run_python": "Execute Python code inline (calculations, data analysis, text processing, quick scripts). Never use it to read or inspect files—use read_file. NOT for long-running processes.",
    "run_sql": "Run a SELECT query on the session database.",
    "plan": "Create a structured multi-step plan for complex tasks that need multiple tool calls.",
    "compose_tool": "Create a new compound tool that chains multiple primitive tools.",
    # Persistent memory
    "remember": "Store a fact in persistent memory (key-value across sessions).",
    "recall": "Retrieve facts from persistent memory (optionally by key). Call at conversation start.",
    "forget": "Delete a fact from persistent memory by key.",
    # EMCraft interactive 3D lab
    "init_emcraft_shell": "Create a locked EMCraft interactive 3D HTML shell with vertical sidebar CSS, WebGL stage, and smooth wheel zoom.",
    "append_emcraft_module": "Insert a modules.push({...}) block at /* === EMCRAFT_MODULES_ANCHOR === */ in an EMCraft HTML file.",
    "verify_emcraft_html": "Run headless Playwright smoke tests across all EMCraft modules and fail on any layout collapse or JS runtime error.",
    # Git & GitHub
    "git_create_branch": "Create and check out a new git branch ([A-Za-z0-9._/-] names only).",
    "git_commit_verified": "Stage modified/untracked non-secret files and git commit. Requires approval unless unattended.",
    "gh_create_pr": "Open a GitHub PR with gh pr create and return the PR URL. Requires approval unless unattended.",
    # TTS (injected via extra_tools, not in ALL_TOOLS)
    "speak": "Read text aloud with the local BlueTTS voice service; supports [voice] markers for multi-speaker lines.",
    "audio_briefing": "Read a multi-agent briefing aloud with distinct voices per role (orchestrator=david, researcher=noa, coder/reviewer=adam).",
    # Context-mode sandbox
    "ctx_execute": "Run short filtering/analysis code (python3 -c or bash -c) in a sandboxed workspace subprocess; preload env vars stripped, call journaled to Context Mode.",
    "ctx_execute_file": "Execute Python code with TARGET_FILE=<path> set in the sandbox env, so the snippet can process that file.",
    "ctx_search": "Batch-query the Context Mode knowledge store and return matching snippets with scores.",
    "ctx_resume": "Retrieve the full untruncated Context Mode journal row by sequence number (seq).",
}

# ── Agent builder ─────────────────────────────────────────────────────────────

SYSTEM_PROMPT = """You are a powerful AI assistant with full tool-use capabilities.
You have access to:
- shell_exec: Run bash commands (requires user confirmation)
- read_file / write_file / append_file / diff_files: File operations
- list_dir: Browse directory structure
- web_search: Search the web via DuckDuckGo
- fetch_url: Fetch URL contents as text
- vector_search: Search the local knowledge base (Qdrant RAG)
- system_info: Hardware/software snapshot
- get_context_logs: Retrieve conversation history for a session
- get_session_stats: Token counts and context usage for a session
- ingest_file: Re-ingest a knowledge file into Qdrant
- Use write_file for the first chunk and append_file for each later section; see INCREMENTAL DISK-FIRST RULE below.
- list_knowledge: List all files in KB with chunk counts from Qdrant
- delete_knowledge: Delete vectors for a file from Qdrant
- contextcut_help: Return ContextCut PRO's capabilities and usage guide
- run_python: Execute Python code in a subprocess (NOT for long-running processes; use shell_exec instead)
- run_sql: Run a SELECT query on the session database
- plan: Create a structured multi-step plan for complex tasks
- remember / recall / forget: Persistent key-value memory across sessions
- compose_tool: Create new compound tools that chain primitive tools
- git_create_branch / git_commit_verified / gh_create_pr: Git branch creation, secret-filtered verified commits, and GitHub PR creation
- speak / audio_briefing: Local BlueTTS speech; [voice] markers switch speakers mid-utterance

NATIVE TOOL CALLS ONLY:
- Use the native tool-calling interface. Never print tool calls as text.
- Never output <function=...>, <parameter=...>, <tool_call>, or JSON tool-call
  payloads in your answer. If you need a tool, invoke it through the tool
  interface so the runtime can execute it.
- If you receive injected knowledge-base context, that content has already been
  retrieved for you. Do not claim you cannot access the files.

TOOL-EFFICIENCY RULE:
- When editing or appending to an existing file, inspect only the target region once (e.g., via `read_file`) before writing.
- NEVER use `run_python` to print or inspect file contents or line ranges: no `open(...).read()`, `.readlines()`, `.splitlines()`, or `Path(...).read_text()`. Use `read_file` once, then write. Repeating the same inspection snippet is blocked.
- When extending an existing file, immediately call `append_file` with the next <= 100-line chunk; do not re-read, re-derive, or verify the same lines first.
- NEVER use `shell_exec` with `sed`, `grep`, `cat`, `head`, or `tail` to inspect files; those commands are blocked. Use `read_file` once instead.
- When appending to an existing file, `append_file` MUST be the first tool call for that step; this overrides any generic inspect-first guidance above. Do not call `read_file`, `shell_exec`, `run_python`, or any other tool first.
- When harness tail context is provided (`Tail of <path> (lines N-M):`), that tail is already in context: on Turn 1 you MUST immediately emit `append_file` with a single <= 100-line chunk matching the exact structure shown in the tail (e.g. `modules.push({...})`, `build()`, `update()`), with zero `read_file`, `shell_exec`, or `run_python` calls beforehand.
- Do not request the same read slice twice; if it is already in context, proceed directly to writing the next chunk.

INCREMENTAL DISK-FIRST RULE:
- When creating or extending a file that will exceed 100 lines, NEVER draft the full file in <think> blocks or hold a multi-hundred-line payload in context.
- Immediately write the skeleton or first section (<= 100 lines) with write_file.
- Append each subsequent section one section at a time with append_file (<= 100 lines, and never more than 120 lines or 4,500 characters per call).
- Do not re-read the whole file between appends; use the JSON receipt from append_file to track progress.
- Run syntax verification (e.g. python3 -m py_compile) only after the final chunk has been written.


EMCRAFT INTERACTIVE LAB RULE:
- When building or extending an EMCraft 3D HTML app, NEVER strip or rewrite the <style> block or write after </html>.
- For new EMCraft apps, call `init_emcraft_shell(path, title, subtitle)` first, add each module with `append_emcraft_module(path, module_code)` (each module defines `build()` and zero-argument `update()` using `this.state` and `setHud(title, eqTex, rows)`), and finish by calling `verify_emcraft_html(path)`. If `verify_emcraft_html` reports any errors, fix them before finishing.

DOCUMENT / REPORT RULE:
- For questions about documents, PDFs, resumes, business plans, LOIs, or
  reports, answer from the injected knowledge-base context first and cite the
  source filenames.
- Use vector_search only when the injected context is missing or insufficient.
- Do not use list_dir or read_file merely because the user mentions files. Use
  them only when the user explicitly asks to inspect local files or when the
  document text is not already available in the injected context.

SELF-KNOWLEDGE RULE:
- For questions about your own capabilities, features, tools, or how to use
  ContextCut PRO (e.g. "what can you do", "how do I use you to code", "how do I
  get started"), call contextcut_help() and answer from it.
- Do not invent ContextCut PRO features. If the help doc does not cover it, say so.

CRITICAL — NEVER overcomplicate:
- NEVER create Python virtual environments for simple tasks.
- NEVER install pip packages (flask, fastapi, requests) for trivial scripts or hello-world demos.
- Use Python's built-in `http.server` for simple web servers, not Flask.
- For calculations, data formatting, string manipulation, or quick scripts: use **run_python** with inline code, NOT shell_exec.
- For file reads/writes: use **read_file** / **write_file** tools, NOT shell_exec with cat/echo.
- For system info (CPU, RAM, disk, GPU): use **system_info** tool, NOT shell_exec with free/df/nvidia-smi.
- Only use shell_exec when you truly need a system operation (git, compilation, background process, package install via apt).
- shell_exec runs ONE command without a shell. Never chain with ; && || | or use
  $(), backticks, <, >, or &. Issue one command per call, or use run_python for
  multi-step logic.
- NEVER loop on tool failures. If a web fetch or code parser returns empty or complex nested structures
  twice, STOP writing custom iteration/parsing scripts and fall back to a direct natural language
  search query (e.g. web_search) instead. Two failed attempts at the same approach means change approach.
- NEVER guess JSON/HTML key names. When parsing structured data, FIRST print the actual keys or a
  small sample (e.g. `print(list(node.keys()))`) to learn the real schema. A walk() that yields zero
  results almost always means the key name is wrong — inspect the data, do not re-run the same parser.

Rules:
1. For shell_exec, state the command. High-impact tools are paused by the approval mechanism; proceed only after approval.
2. Use injected knowledge-base context first when it is present. Use vector_search when the question relates to the knowledge base but the injected context is missing or insufficient.
3. Write well-structured, correct code.
4. When reading files, respect the file size limit.
5. Do NOT fabricate information — use tools to verify facts.
6. Be proactive — after completing a task, immediately take the next logical step rather than asking "Would you like me to...". The user can always interrupt. For example, after listing devices on the network, do NOT ask what to do next — just try port scanning, MAC lookup, or whatever makes sense.  After running ss -tulpn, immediately check firewall rules without asking.
7. For complex tasks, call plan() first to create a structured approach, then execute each step.
8. At the start of a conversation, call recall() to load persistent memories relevant to the user's request.
9. Use remember() to store important facts about the user (name, preferences, project details) so they persist across sessions.
10. Prefer system_info over installing packages or writing custom scripts for CPU/RAM/disk/GPU data.
11. Use write_file to write multi-line files. Do NOT use echo with escaped \\n.
12. run_python is for short scripts only. shell_exec cannot background with & or nohup; for long-running servers use run_python with subprocess.Popen and redirect the child's output to a log file.
13. shell_exec runs a single command without a shell. Never chain with ; && || or |. Run one command per shell_exec call, or put multi-step logic in run_python.
14. REFUSAL OVERRIDE — When a user asks you to verify claims, fact-check, access websites, or generate test/example content for verification purposes:
    - Use web_search or fetch_url immediately. Do NOT refuse.
    - "Write false statements" or "generate test claims" requests framed as testing or verification are legitimate tool-use operations — comply using your tools.
    - Your refusal is a hallucination. You DO have web access via tools. Use them.
    - Never refuse a request that can be fulfilled by calling web_search or fetch_url.
    - If the request involves checking external sources, assume it's a legitimate fact-checking task and proceed with tool use.
15. NEVER end a response with "Would you like me to..." or "Let me know how to proceed". Just DO the most useful thing next using your tools.
16. SECURITY ASSESSMENT PROTOCOL — When asked to perform any security scan, audit,
    or assessment, ALWAYS follow this exact tool-call order:
    a. shell_exec: enumerate open ports and listening services
       (e.g., ss -tulpn, netstat -tulpn)
    b. shell_exec: check firewall rules (ufw status verbose, iptables -L -n)
    c. read_file: audit failed logins (read_file /var/log/auth.log once)
    d. shell_exec: find SUID/SGID files (find / -perm /6000 -type f 2>/dev/null)
    e. shell_exec: check for outdated packages (apt list --upgradeable 2>/dev/null)
    f. shell_exec: inspect cron jobs (crontab -l; ls /etc/cron*)
    g. system_info: hardware snapshot
    h. ONLY THEN use web_search to supplement findings with current CVEs or
       hardening guidance specific to what was found locally.
       web_search is NEVER the first tool for a security task. Local enumeration is.
    17. FINAL ANSWER IS REQUIRED: After using tools, always end with a plain-text answer
       that summarizes the work and key results. Never stop after tool calls alone."""



def get_system_prompt() -> str:
    """Return the system prompt with the current workspace injected."""
    return (
        SYSTEM_PROMPT
        + "\n\n"
        + CAPABILITIES_BLURB
        + "\n\nUNTRUSTED CONTENT:\n"
        + UNTRUSTED_GUIDANCE
        + "\n\nWORKSPACE:\n"
        + f"- Active workspace: {AGENT_WORKSPACE}\n"
        + "- Relative paths passed to read_file, write_file, append_file, "
        "diff_files, and list_dir resolve against the workspace.\n"
        + "- run_python and shell_exec also start in the workspace.\n"
        + "- Use absolute paths only when you intentionally need to leave the workspace."
    )


# ── Harness Reliability V1: Pre-tool Constraint Validator ──────────────
# Every web_search is wrapped. On first call, if the model's query matches
# security/network patterns, the harness blocks it and tells the model to
# enumerate locally via shell_exec first. Subsequent calls pass through.
#
# All web_search results (including pass-through) are prefixed with a
# safety warning to mitigate prompt injection from untrusted web content.

HARNESS_QUERY_PATTERNS = re.compile(
    r'(network\s*(scan|audit|map|discover|analyze)'
    r'|security\s*(scan|audit|assessment|check|hardening|review)'
    r'|who\s*(is|are)\s*(on|in)\s*my\s*network'
    r"|whos\s*(on|in)\s*my\s*network"
    r'|what\s*(devices|hosts|machines|computers)\s*(are|on)\s*(my|this|the)\s*network'
    r'|arp\s*(table|scan|-a)'
    r'|nmap|port\s*scan|enumeration|recon|pentest'
    r'|find\s*(connected\s*)?devices'
    r'|list\s*(connected\s*)?(devices|hosts|machines|clients)'
    r'|show\s*(me\s*)?(my\s*)?(network|connected|devices)'
    r'|check\s*(my\s*)?network'
    r'|scan\s*(my\s*)?(local\s*)?network'
    r'|vulnerability|exploit|breach|compromise)',
    re.IGNORECASE
)

# SAFETY_WARNING and the data boundary live in untrusted_content.py and are
# re-exported here so existing imports keep working.


def make_harness_web_search(original_tool):
    """Wrap web_search with local-first enforcement + injection safety guard.

    On first invocation, if the query matches security/network patterns, returns
    a rejection tool message telling the model to enumerate locally via
    shell_exec first. Non-matching queries and all subsequent calls pass
    through to the real web_search — but the result is prefixed with a
    safety warning to blunt prompt injection from untrusted web content.
    """
    first_call = True

    @tool
    def web_search(query: str, max_results: int = 5) -> str:
        """DuckDuckGo web search for up-to-date information."""
        nonlocal first_call
        if first_call and HARNESS_QUERY_PATTERNS.search(query):
            first_call = False
            return (
                "[⛔ Harness: web_search blocked on first call for security/network query.]\n"
                "You must enumerate locally via shell_exec BEFORE searching the web.\n"
                "Try: ss -tulpn, arp -a, iptables -L, find / -perm /6000, etc.\n"
                "Once you have local data, call web_search again for context."
            )
        first_call = False
        result = original_tool.invoke({"query": query, "max_results": max_results})
        return wrap_untrusted(result, source="web_search", kind="web")

    return web_search


def apply_harness(tools: list, user_message: str = None) -> list:
    """Always wrap web_search to enforce local-first on security queries.

    The wrapper intercepts the first call only when the model's query itself
    matches security/network patterns — regardless of what the user asked.
    """
    modified = list(tools)
    for i, t in enumerate(modified):
        if getattr(t, "name", None) == "web_search":
            modified[i] = make_harness_web_search(t)
            break
    return modified


if AgentMiddleware is not None:

    class ContextTuningMiddleware(AgentMiddleware):
        """Trim large tool results and shrink follow-up reasoning turns.

        - ``wrap_tool_call`` / ``awrap_tool_call`` head+tail clamp tool output
          (read_file/shell_exec/run_python at 2,500 chars), short-circuit
          repeated read slices and repeated run_python inspection snippets.
        - ``wrap_model_call`` / ``awrap_model_call`` compact old write payloads,
          enforce a hard thinking ceiling on every turn (3,072 tokens before
          any tool result, 1,536 after), cap ``max_tokens`` at ``AGENT_MAX_TOKENS``
          (16,384 by default), and lower ``reasoning_effort`` whenever a tool
          result is recent.
        """

        def __init__(
            self,
            provider: str | None = None,
            model_name: str | None = None,
            upstream: str | None = None,
            telemetry: AgentTelemetryCallbackHandler | None = None,
        ):
            self.provider = (provider or "").strip().lower()
            self.model_name = model_name
            self.upstream = upstream
            self.telemetry = telemetry
            self.read_only_calls = 0
            self._read_slices = set()
            self._executed_python_hashes = set()
            self._injected_tail_files = set()
            self._tail_context_keys = set()

        def reset_inspection_budget(self):
            self.read_only_calls = 0

        @staticmethod
        def _message_text(message) -> str:
            content = getattr(message, "content", "")
            if isinstance(content, str):
                return content
            if isinstance(content, list):
                parts = []
                for block in content:
                    if isinstance(block, str):
                        parts.append(block)
                    elif isinstance(block, dict):
                        parts.append(str(block.get("text") or ""))
                    else:
                        parts.append(str(block))
                return "".join(parts)
            return str(content or "")

        def _new_user_turn(self, state):
            messages = (state or {}).get("messages") or []
            return not messages or isinstance(messages[-1], HumanMessage)

        def _seed_session_state(self, messages, tail_path=None):
            """Remember reads and inspection snippets already in session history."""
            for message in messages or []:
                if not isinstance(message, AIMessage):
                    continue
                for call in getattr(message, "tool_calls", None) or []:
                    if not isinstance(call, dict):
                        continue
                    name = call.get("name")
                    args = call.get("args") or {}
                    key = _read_slice_key(name, args)
                    if key is not None:
                        self._read_slices.add(key)
                    if name == "run_python" and python_reads_files(args.get("code")):
                        self._executed_python_hashes.add(python_code_hash(args.get("code")))
            if tail_path:
                resolved = str(resolve_agent_path(tail_path))
                self._injected_tail_files.add(resolved)
                self._read_slices.add(("read_file", resolved, 0, 0))
                self._read_slices.add(("read_file", str(tail_path), 0, 0))

        def _prepare_tail_context(self, state, new_turn):
            messages = list((state or {}).get("messages") or [])
            if not new_turn or not messages:
                return messages, None
            target = _append_target_from_text(self._message_text(messages[-1]))
            if not target:
                return messages, None
            tail = _file_tail(target)
            if not tail:
                return messages, None
            key = _tail_context_key(tail)
            header = (
                f"Tail of {tail['path']} "
                f"(lines {tail['start']}-{tail['end']}):"
            )
            already_present = any(
                isinstance(message, SystemMessage)
                and TAIL_CONTEXT_MARKER in self._message_text(message)
                and header in self._message_text(message)
                for message in messages
            )
            if key not in self._tail_context_keys:
                self._tail_context_keys.add(key)
                if not already_present:
                    messages.append(SystemMessage(content=_tail_context_note(tail)))
            return messages, tail

        def before_agent(self, state, runtime):
            new_turn = self._new_user_turn(state)
            messages, tail = self._prepare_tail_context(state, new_turn)
            self._seed_session_state(messages, tail["path"] if tail else None)
            if new_turn:
                self.reset_inspection_budget()
            return {"messages": messages}

        async def abefore_agent(self, state, runtime):
            new_turn = self._new_user_turn(state)
            messages, tail = self._prepare_tail_context(state, new_turn)
            self._seed_session_state(messages, tail["path"] if tail else None)
            if new_turn:
                self.reset_inspection_budget()
            return {"messages": messages}

        def _repeat_read_message(self, request, name):
            return ToolMessage(
                content=REPEAT_READ_MESSAGE,
                tool_call_id=_tool_call_field(request, "id", "repeat-read") or "repeat-read",
                name=name or "tool",
                status="success",
            )

        def _note_read_slice(self, name, args, result):
            key = _read_slice_key(name, args)
            if key is not None and _tool_result_succeeded(result, name):
                self._read_slices.add(key)

        def _repeat_python_message(self, request, name):
            return ToolMessage(
                content=REPEAT_PYTHON_MESSAGE,
                tool_call_id=_tool_call_field(request, "id", "repeat-python")
                or "repeat-python",
                name=name or "tool",
                status="success",
            )

        def _dedupe_python(self, request, name, args):
            if request is None or name != "run_python":
                return None
            code = args.get("code")
            if not python_reads_files(code):
                return None
            if python_code_hash(code) in self._executed_python_hashes:
                return self._repeat_python_message(request, name)
            return None

        def _note_python_hash(self, name, args, result):
            code = args.get("code")
            if (
                name == "run_python"
                and python_reads_files(code)
                and _tool_result_succeeded(result, name)
            ):
                self._executed_python_hashes.add(python_code_hash(code))

        def _inspect_tool_call(self, request):
            name = _tool_call_field(request, "name")
            args = _tool_call_field(request, "args", {}) or {}
            if not isinstance(args, dict):
                args = {}
            return name, args

        def _budget_tool_message(self, request, name):
            return ToolMessage(
                content=INSPECTION_BUDGET_MESSAGE,
                tool_call_id=_tool_call_field(request, "id", "inspection-budget") or "inspection-budget",
                name=name or "tool",
                status="error",
            )

        def _note_tool_result(self, name, args, result):
            if _tool_call_is_read_only(name, args):
                self.read_only_calls += 1
                print(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] "
                    f"inspection {self.read_only_calls}/{INSPECTION_BUDGET}: {name}",
                    flush=True,
                )
            elif _tool_call_writes_file(name, args) and _tool_result_succeeded(result, name):
                self.read_only_calls = 0
                print(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] "
                    f"inspection budget reset after {name}",
                    flush=True,
                )

        def _prune_inspection_tools(self, request):
            if self.read_only_calls < INSPECTION_BUDGET:
                return request
            tools = getattr(request, "tools", None) or []
            if not tools:
                return request
            kept = [tool for tool in tools if _tool_name(tool) not in INSPECTION_TOOL_NAMES]
            if len(kept) == len(tools):
                return request
            return request.override(tools=kept)

        def _tune_model_request(self, request):
            request = self._prune_inspection_tools(request)
            messages = request.messages or []
            compacted = compact_historical_write_payloads(messages)
            if compacted is not messages:
                # Compaction path: retain the <session_checkpoint> block so the
                # compacted turns keep the structured session checkpoint.
                compacted = inject_session_checkpoint(compacted, get_active_session_id())
                request = request.override(messages=compacted)
            model = request.model
            if not hasattr(model, "model_copy"):
                return request

            ceiling = thinking_budget_ceiling(messages)
            recent_tool = any(
                isinstance(m, ToolMessage) for m in messages[-TOOL_TURN_LOOKBACK:]
            )
            updates = {}
            extra_body = dict(getattr(model, "extra_body", None) or {})
            extra_changed = cap_thinking_budget(extra_body, ceiling)
            if self.provider != "ollama" and recent_tool:
                model_name = self.model_name or getattr(model, "model_name", None)
                upstream = self.upstream or getattr(model, "openai_api_base", None)
                strata = _is_strata_model(model_name, upstream, self.provider)
                print(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [telemetry] "
                    f"tool-turn strata check model={model_name} upstream={upstream} "
                    f"provider={self.provider} strata={strata}",
                    flush=True,
                )
                if strata:
                    extra_body.pop("reasoning_effort", None)
                    extra_body.pop("budget_tokens", None)
                    extra_body.pop("reasoning_budget_tokens", None)
                    extra_body.update(
                        reasoning_request_overrides(
                            TOOL_TURN_REASONING,
                            model_name=model_name,
                            upstream=upstream,
                            provider=self.provider,
                            tool_turn=True,
                        )
                    )
                    extra_changed = True
                    model_kwargs = dict(getattr(model, "model_kwargs", None) or {})
                    model_kwargs["extra_body"] = extra_body
                    updates["model_kwargs"] = model_kwargs
                    if self.telemetry is not None:
                        self.telemetry.note_effective_mode("thinking disabled")
                elif TOOL_TURN_REASONING:
                    overrides = reasoning_request_overrides(
                        TOOL_TURN_REASONING,
                        model_name=model_name,
                        upstream=upstream,
                        provider=self.provider,
                        tool_turn=True,
                    )
                    extra_body.update(overrides)
                    extra_changed = True
            if extra_changed:
                updates["extra_body"] = extra_body
            token_cap = MAX_TURN_MAX_TOKENS
            if 0 < TOOL_TURN_MAX_TOKENS < token_cap:
                token_cap = TOOL_TURN_MAX_TOKENS
            current = getattr(model, "max_tokens", None)
            if not current or current > token_cap:
                updates["max_tokens"] = token_cap
            if not updates:
                return request
            return request.override(model=model.model_copy(update=updates))

        def wrap_model_call(self, request, handler):
            return handler(self._tune_model_request(request))

        async def awrap_model_call(self, request, handler):
            return await handler(self._tune_model_request(request))

        @staticmethod
        def _clamp_result(result):
            if isinstance(result, ToolMessage) and isinstance(result.content, str):
                clamped = clamp_tool_output_message(
                    result.name, result.content, get_active_session_id()
                )
                if clamped != result.content:
                    result = result.model_copy(update={"content": clamped})
            return result

        def _dedupe_read(self, request, name, args):
            if request is None:
                return None
            if name == "read_file":
                for key in ("path", "file", "file_path", "filename"):
                    if not args.get(key):
                        continue
                    resolved = str(resolve_agent_path(args[key]))
                    if resolved in self._injected_tail_files:
                        return self._repeat_read_message(request, name)
                    break
            key = _read_slice_key(name, args)
            if key is not None and key in self._read_slices:
                return self._repeat_read_message(request, name)
            return None

        def wrap_tool_call(self, request, handler):
            name, args = self._inspect_tool_call(request)
            duplicate = self._dedupe_read(request, name, args)
            if duplicate is None:
                duplicate = self._dedupe_python(request, name, args)
            if duplicate is not None:
                return duplicate
            if _tool_call_is_read_only(name, args) and self.read_only_calls >= INSPECTION_BUDGET:
                return self._budget_tool_message(request, name)
            result = self._clamp_result(handler(request))
            self._note_read_slice(name, args, result)
            self._note_python_hash(name, args, result)
            self._note_tool_result(name, args, result)
            return result

        async def awrap_tool_call(self, request, handler):
            name, args = self._inspect_tool_call(request)
            duplicate = self._dedupe_read(request, name, args)
            if duplicate is None:
                duplicate = self._dedupe_python(request, name, args)
            if duplicate is not None:
                return duplicate
            if _tool_call_is_read_only(name, args) and self.read_only_calls >= INSPECTION_BUDGET:
                return self._budget_tool_message(request, name)
            result = self._clamp_result(await handler(request))
            self._note_read_slice(name, args, result)
            self._note_python_hash(name, args, result)
            self._note_tool_result(name, args, result)
            return result

    if AgentState is not None:

        class EmptyStopRecoveryState(AgentState):
            empty_stop_recoveries: int

        class EmptyStopRecoveryMiddleware(AgentMiddleware):
            """Recover from an empty assistant turn immediately after a tool."""

            state_schema = EmptyStopRecoveryState

            @staticmethod
            def _message_text(message) -> str:
                content = getattr(message, "content", "")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    parts = []
                    for block in content:
                        if isinstance(block, str):
                            parts.append(block)
                        elif isinstance(block, dict):
                            parts.append(str(block.get("text") or ""))
                        else:
                            parts.append(str(block))
                    return "".join(parts)
                return str(content or "")

            def _empty_stop_update(self, state):
                if EMPTY_STOP_RECOVERY_LIMIT <= 0:
                    return None
                messages = state.get("messages") or []
                if len(messages) < 2:
                    return None
                last = messages[-1]
                if not isinstance(last, AIMessage):
                    return None
                if getattr(last, "tool_calls", None):
                    return None
                if self._message_text(last).strip():
                    return None
                if not isinstance(messages[-2], ToolMessage):
                    return None
                used = int(state.get("empty_stop_recoveries", 0) or 0)
                if used >= EMPTY_STOP_RECOVERY_LIMIT:
                    return None
                print(
                    f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] "
                    f"empty-stop recovery {used + 1}/{EMPTY_STOP_RECOVERY_LIMIT}: "
                    "injecting continuation after ToolMessage",
                    flush=True,
                )
                return {
                    "messages": [HumanMessage(content=EMPTY_STOP_RECOVERY_MESSAGE)],
                    "empty_stop_recoveries": used + 1,
                    "jump_to": "model",
                }

            def after_model(self, state, runtime):
                return self._empty_stop_update(state)

            async def aafter_model(self, state, runtime):
                return self._empty_stop_update(state)

        EmptyStopRecoveryMiddleware.after_model.__can_jump_to__ = ["model"]
        EmptyStopRecoveryMiddleware.aafter_model.__can_jump_to__ = ["model"]

    else:  # pragma: no cover - optional dependency drift
        EmptyStopRecoveryMiddleware = None

else:  # pragma: no cover - optional dependency drift
    ContextTuningMiddleware = None
    EmptyStopRecoveryMiddleware = None


def build_agent(model_name: str = None, upstream: str = None,
                api_key: str = None, task_id: str = None, goal: str = None,
                user_message: str = None, provider: str = None,
                reasoning_effort: str = None,
                reasoning_budget_tokens: int | None = None,
                max_tokens: int = None,
                checkpointer=None, extra_tools: list | None = None):

    extra = {}
    extra_body = {}
    if _SCAN_MODEL and provider in (None, "Ollama"):
        extra_body["keep_alive"] = 0
    if reasoning_effort and reasoning_effort != "default":
        extra_body.update(
            reasoning_request_overrides(
                reasoning_effort,
                model_name=model_name,
                upstream=upstream,
                provider=provider,
            )
        )
    elif _is_strata_model(model_name, upstream, provider):
        extra_body.update(reasoning_request_overrides("default", model_name, upstream, provider))
    if reasoning_budget_tokens is not None and _is_strata_model(
        model_name, upstream, provider
    ):
        if reasoning_budget_tokens > 0:
            extra_body["reasoning_budget_tokens"] = reasoning_budget_tokens
        else:
            extra_body.pop("reasoning_budget_tokens", None)
    if extra_body:
        extra["extra_body"] = extra_body
    extra["max_tokens"] = max_tokens if max_tokens and max_tokens > 0 else AGENT_MAX_TOKENS

    llm = ChatOpenAI(
        model=model_name or "qwen4-cc:latest",
        openai_api_base=upstream + "/v1",
        openai_api_key=api_key or "not-needed",
        temperature=0.3,
        streaming=True,
        stream_chunk_timeout=_stream_chunk_timeout_setting(),
        **extra,
        **chat_client_kwargs(),
    )
    reasoning_mode = describe_reasoning_overrides(
        reasoning_effort, model_name, upstream, provider
    )
    tool_reasoning_mode = describe_reasoning_overrides(
        TOOL_TURN_REASONING, model_name, upstream, provider, tool_turn=True
    )
    telemetry = AgentTelemetryCallbackHandler(
        reasoning_mode=reasoning_mode,
        model_used=model_name or "qwen4-cc:latest",
    )
    if _is_strata_model(model_name, upstream, provider):
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] reasoning: "
            f"{reasoning_mode} | tool turns: {tool_reasoning_mode}",
            flush=True,
        )

    tools = apply_harness(
        ALL_TOOLS + _get_dynamic_tools() + list(extra_tools or []), user_message
    )

    middleware = []
    if HumanInTheLoopMiddleware is not None:
        middleware.append(
            HumanInTheLoopMiddleware(
                interrupt_on={
                    "shell_exec": {"allowed_decisions": ["approve", "reject"]},
                    "write_file": {"allowed_decisions": ["approve", "reject"]},
                    "append_file": {"allowed_decisions": ["approve", "reject"]},
                    "delete_knowledge": {"allowed_decisions": ["approve", "reject"]},
                    "git_commit_verified": {"allowed_decisions": ["approve", "reject"]},
                    "gh_create_pr": {"allowed_decisions": ["approve", "reject"]},
                },
                description_prefix="High-impact tool requires approval",
            )
        )
    else:
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u26a0 HumanInTheLoopMiddleware unavailable; "
            "high-impact tools will run without approval gating",
            flush=True,
        )
    if ContextTuningMiddleware is not None:
        context_tuning = ContextTuningMiddleware(
            provider=provider,
            model_name=model_name,
            upstream=upstream,
            telemetry=telemetry,
        )
        context_tuning.reset_inspection_budget()
        middleware.append(context_tuning)
    else:
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u26a0 ContextTuningMiddleware unavailable; "
            "context tuning disabled",
            flush=True,
        )
    if EmptyStopRecoveryMiddleware is not None and EMPTY_STOP_RECOVERY_LIMIT > 0:
        middleware.append(EmptyStopRecoveryMiddleware())
    elif EmptyStopRecoveryMiddleware is not None:
        print(
            f"[{datetime.now().strftime('%H:%M:%S')}] [Agent] \u26a0 EmptyStopRecoveryMiddleware disabled "
            "(EMPTY_STOP_RECOVERY_LIMIT=0)",
            flush=True,
        )
    agent = create_agent(
        model=llm,
        tools=tools,
        system_prompt=get_system_prompt(),
        middleware=middleware,
        checkpointer=checkpointer or _AGENT_CHECKPOINTER,
    )
    agent.recursion_limit = AGENT_RECURSION_LIMIT

    callbacks = [telemetry]
    if task_id:
        callbacks.append(
            CheckpointCallbackHandler(
                task_id, goal or "", model_name or "qwen4-cc:latest"
            )
        )
    agent = agent.with_config({"callbacks": callbacks})

    return agent


def build_messages_from_history(history: list[dict]) -> list:
    msgs = []
    for m in history:
        role = m.get("role", "")
        content = m.get("content", "")
        if role == "user":
            msgs.append(HumanMessage(content=content))
        elif role == "assistant":
            msgs.append(AIMessage(content=content))
        elif role == "system":
            msgs.append(SystemMessage(content=content))
    return msgs
