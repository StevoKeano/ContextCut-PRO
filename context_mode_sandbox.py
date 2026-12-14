"""
context_mode_sandbox.py — sandboxed execution + search tools for Context Mode.

Built on top of ``context_mode_store.py`` (the local Context Mode store).
Exposes four plain functions that ``agent_handler`` registers as LangChain tools:

  * ``ctx_execute``      — run short filtering/analysis code (python3 -c /
                           bash -c) in a subprocess inside the workspace,
                           journaling the call to the Context Mode store.
  * ``ctx_execute_file`` — ``ctx_execute`` with ``TARGET_FILE=<path>`` set in
                           the child process environment.
  * ``ctx_search``       — batch-query ``context_mode_store.search()`` and
                           format the matching snippets.
  * ``ctx_resume``       — retrieve the full untruncated journal row by ``seq``.
"""

import os
import signal
import subprocess
import json
from pathlib import Path

import context_mode_store

__all__ = [
    "ctx_execute",
    "ctx_execute_file",
    "ctx_search",
    "ctx_resume",
    "ctx_batch",
    "CONTEXT_MODE_TOOLS",
    "intercept_tool_output",
]

# Subprocess sandbox limits (overridable via env / monkeypatch in tests).
SANDBOX_TIMEOUT_S = float(os.environ.get("CONTEXTCUT_SANDBOX_TIMEOUT", "30"))
SANDBOX_OUTPUT_MAX_CHARS = int(
    os.environ.get("CONTEXTCUT_SANDBOX_OUTPUT_MAX", "64000")
)
SANDBOX_STDERR_MAX_CHARS = int(
    os.environ.get("CONTEXTCUT_SANDBOX_STDERR_MAX", "4000")
)

# Tool-output interception thresholds (see intercept_tool_output).
REPLACE_TRIGGER_BYTES = 4096
OUTPUT_CAP = 16384
MAX_SNIPPET_BYTES = 2500

_tool_output_seq = 0

# Preload-related env vars stripped from the sandboxed child process so that
# interactive/user-level interpreter hooks never leak into tool executions.
_STRIPPED_ENV_KEYS = ("PYTHONSTARTUP", "NODE_OPTIONS")


def _workspace_dir() -> Path:
    """Return the directory sandboxed code executes in."""
    raw = (
        os.environ.get("CONTEXTCUT_AGENT_WORKSPACE")
        or os.environ.get("CONTEXTCUT_OPENCODE_WORKSPACE")
    )
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    return Path(__file__).resolve().parent


def _sandbox_env(extra_env: dict | None = None) -> dict:
    """Copy os.environ minus preload hooks, plus any caller-supplied overrides."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in _STRIPPED_ENV_KEYS
    }
    if extra_env:
        env.update({str(k): str(v) for k, v in extra_env.items()})
    return env


def _truncate(text: str, limit: int) -> str:
    if limit > 0 and len(text) > limit:
        return text[:limit] + f"\n… [truncated at {limit:,} chars]"
    return text


def _kill_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL the child's whole process group (start_new_session => pgid=pid)."""
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError):
        try:
            proc.kill()
        except Exception:
            pass


def _run_sandbox(argv: list, env: dict, timeout: float) -> tuple:
    """Run *argv* in the workspace; returns ``(returncode, stdout, stderr)``.

    Raises ``subprocess.TimeoutExpired`` after killing the process group.
    """
    proc = subprocess.Popen(
        argv,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(_workspace_dir()),
        env=env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return proc.returncode, stdout or "", stderr or ""
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            proc.communicate(timeout=5)
        except Exception:
            pass
        raise


def _execute(
    code: str,
    runtime: str,
    intent: str,
    session_id: str,
    extra_env: dict | None = None,
) -> str:
    """Shared implementation behind ctx_execute / ctx_execute_file."""
    if not code or not code.strip():
        return "ctx_execute error: empty code"

    runtime = str(runtime or "python").strip().lower()
    if runtime in {"python", "python3"}:
        argv = ["python3", "-c", code]
    else:
        # Anything else (bash, sh, node, …) runs through the shell interpreter.
        argv = ["bash", "-c", code]

    timeout = SANDBOX_TIMEOUT_S if SANDBOX_TIMEOUT_S > 0 else 30.0
    env = _sandbox_env(extra_env)

    try:
        returncode, stdout, stderr = _run_sandbox(argv, env, timeout)
    except subprocess.TimeoutExpired:
        result = f"ctx_execute timed out after {timeout:g}s"
        context_mode_store.log_event(
            session_id,
            "tool_exec",
            tool_name="ctx_execute",
            target=runtime,
            summary=intent or result,
            raw_bytes=len(code),
            returned_bytes=len(result),
            exit_code=None,
        )
        return result
    except Exception as e:
        return f"ctx_execute error: {e}"

    out = _truncate((stdout or "").strip(), SANDBOX_OUTPUT_MAX_CHARS)
    if returncode != 0:
        err = _truncate((stderr or "").strip(), SANDBOX_STDERR_MAX_CHARS)
        result = f"{out}\n[stderr]\n{err}" if out else f"[stderr]\n{err}"
    else:
        result = out or "(no output)"

    context_mode_store.log_event(
        session_id,
        "tool_exec",
        tool_name="ctx_execute",
        target=runtime,
        summary=intent or None,
        raw_bytes=len(code),
        returned_bytes=len(result),
        exit_code=returncode,
    )
    return result


def ctx_execute(
    code: str,
    runtime: str = "python",
    intent: str = "",
    session_id: str = "default",
    env: dict | None = None,
) -> str:
    """
    Run short filtering/analysis code in a sandboxed workspace subprocess.

    `runtime` selects the interpreter: "python" (default) uses `python3 -c`,
    anything else uses `bash -c`. Preload env vars (PYTHONSTARTUP,
    NODE_OPTIONS) are stripped; the call is journaled to context_mode_store.
    Optional `env` dict is merged into the sandboxed child environment.
    """
    return _execute(code, runtime, intent, session_id, extra_env=env)


def ctx_execute_file(
    path: str,
    code: str,
    intent: str = "",
    session_id: str = "default",
) -> str:
    """
    Execute `code` (python3) with `TARGET_FILE=<path>` set in the child env.
    """
    if not path or not str(path).strip():
        return "ctx_execute_file error: empty path"
    return ctx_execute(
        code,
        runtime="python",
        intent=intent,
        session_id=session_id,
        env={"TARGET_FILE": str(path)},
    )


def ctx_search(
    queries: list[str],
    source: str = None,
    session_id: str = "default",
) -> str:
    """
    Batch-query the Context Mode knowledge store and format matching snippets.
    """
    if not queries:
        return "ctx_search error: no queries provided"
    try:
        results = context_mode_store.search(session_id, queries, top_k=5, source=source)
    except Exception as e:
        return f"ctx_search error: {e}"

    context_mode_store.log_event(
        session_id,
        "search",
        tool_name="ctx_search",
        target=source or None,
        summary="; ".join(str(q) for q in queries)[:400],
        raw_bytes=sum(len(str(q)) for q in queries),
        returned_bytes=sum(len(r.get("snippet", "")) for r in results),
    )

    if not results:
        return "no matches"
    lines = []
    for r in results:
        lines.append(
            f"[{r.get('score', 0):.4f}] {r.get('source', '')} — {r.get('title', '')}\n"
            f"{r.get('snippet', '')}"
        )
    return "\n\n".join(lines)


def ctx_resume(seq: int, session_id: str = "default") -> str:
    """
    Retrieve the full untruncated Context Mode journal row by sequence number.
    """
    try:
        seq = int(seq)
    except (TypeError, ValueError):
        return "ctx_resume error: seq must be an integer"
    row = context_mode_store.get_event(session_id, seq)
    if row is None:
        # Fall back to an indexed content block (spec: "journal row or content block").
        chunk = context_mode_store.get_chunk(session_id, seq)
        if chunk is None:
            return f"ctx_resume: no event with seq={seq}"
        return json.dumps(chunk, indent=2, default=str)
    # If an indexed content block shares this id, merge its full untruncated
    # payload into the journal row so ctx_resume recovers the original output.
    chunk = context_mode_store.get_chunk(session_id, seq)
    if chunk is not None and chunk.get("content"):
        row = dict(row)
        row["content"] = chunk["content"]
    return json.dumps(row, indent=2, default=str)


def ctx_batch(
    commands: list[str] | None = None,
    queries: list[str] | None = None,
    session_id: str = "default",
) -> str:
    """
    Execute multiple safe inspection commands and FTS5 queries in one round-trip.

    * ``commands`` — each entry is run through ``ctx_execute`` (bash runtime)
      as a short inspection command.
    * ``queries`` — each entry is passed to ``ctx_search`` (single-query form)
      against the Context Mode knowledge store.

    Returns a single combined report; returns an error string when neither
    ``commands`` nor ``queries`` is provided.
    """
    commands = [str(c) for c in (commands or []) if str(c).strip()]
    queries = [str(q) for q in (queries or []) if str(q).strip()]
    if not commands and not queries:
        return "ctx_batch error: no commands or queries provided"

    parts: list[str] = []
    for cmd in commands:
        out = ctx_execute(cmd, runtime="bash", intent="ctx_batch", session_id=session_id)
        parts.append(f"### command: {cmd}\n{out}")
    for q in queries:
        out = ctx_search([q], session_id=session_id)
        parts.append(f"### query: {q}\n{out}")

    result = "\n\n".join(parts)
    context_mode_store.log_event(
        session_id,
        "tool_exec",
        tool_name="ctx_batch",
        target=None,
        summary=f"batch: {len(commands)} command(s), {len(queries)} query(ies)",
        raw_bytes=sum(len(c) for c in commands) + sum(len(q) for q in queries),
        returned_bytes=len(result),
    )
    return result


# Registry of Context Mode agent tools (name -> callable) used by tool dispatch.
CONTEXT_MODE_TOOLS = {
    "ctx_execute": ctx_execute,
    "ctx_execute_file": ctx_execute_file,
    "ctx_search": ctx_search,
    "ctx_resume": ctx_resume,
    "ctx_batch": ctx_batch,
}# ---------------------------------------------------------------------------
# Tool-output interception (Context Mode)
# ---------------------------------------------------------------------------

def _next_tool_output_seq() -> int:
    """Monotonic sequence number for indexed tool-output sources."""
    global _tool_output_seq
    _tool_output_seq += 1
    return _tool_output_seq


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Truncate *text* to at most *max_bytes* UTF-8 bytes on a char boundary."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore")


def intercept_tool_output(
    tool_name: str,
    output: str,
    session_id: str = "default",
    query: str = "",
    line_range: bool = False,
) -> str:
    """
    Intercept a raw tool output for Context Mode.

    * ``read_file`` results over ``OUTPUT_CAP`` (16 KB) are replaced with a
      directive to use a line-range read or ``ctx_execute_file``/``ctx_search``
      (unless *line_range* is True).
    * Outputs over ``REPLACE_TRIGGER_BYTES`` (4 KB) are indexed in full into
      the Context Mode store under ``source=f"{tool_name}:{seq}"``, the byte
      savings is journaled, and the top BM25 snippets (under 2,500 bytes
      total) are returned ahead of a truncation directive.
    * Everything else is returned unchanged.
    """
    raw = output if output is not None else ""
    raw_bytes = _utf8_len(raw)

    # OUTPUT_CAP guard: unbounded read_file dumps must be narrowed.
    if tool_name == "read_file" and raw_bytes > OUTPUT_CAP and not line_range:
        return (
            f"[read_file output is {raw_bytes} bytes, over the OUTPUT_CAP "
            f"({OUTPUT_CAP} bytes). Use a line-range read "
            "(start_line/end_line) or ctx_execute_file / ctx_search to fetch "
            "only the relevant portion.]"
        )

    # Small outputs pass through untouched.
    if raw_bytes <= REPLACE_TRIGGER_BYTES:
        return raw

    seq = _next_tool_output_seq()
    source = f"{tool_name}:{seq}"

    # Index the full raw output into the Context Mode store.
    indexed = 0
    try:
        indexed = context_mode_store.index_document(session_id, source, raw)
    except Exception:
        pass

    # Retrieve the top BM25 snippets for the query (<= MAX_SNIPPET_BYTES total).
    query_text = query or raw[:200]
    snippets = []
    total = 0
    try:
        results = context_mode_store.search(
            session_id, [query_text], top_k=3, source=source
        )
    except Exception:
        results = []
    for r in results:
        snippet = str(r.get("snippet", "") or "")
        if not snippet:
            continue
        remaining = MAX_SNIPPET_BYTES - total
        if remaining <= 0:
            break
        snippet = _truncate_utf8_bytes(snippet, remaining)
        snippets.append(snippet)
        total += _utf8_len(snippet)

    directive = (
        f'[Output truncated: {raw_bytes}B indexed as source="{source}". '
        f'Call ctx_search(queries=[...], source="{source}") for specific details.]'
    )

    # Journal the interception with raw/returned byte accounting (savings).
    try:
        context_mode_store.log_event(
            session_id,
            "tool_output_intercepted",
            tool_name=str(tool_name or ""),
            target=source,
            raw_bytes=raw_bytes,
            returned_bytes=_utf8_len(directive),
            summary=f"indexed {indexed} chunk(s); saved {raw_bytes - _utf8_len(directive)}B",
        )
    except Exception:
        pass

    if snippets:
        return "\n\n".join(snippets) + "\n\n" + directive
    return directive