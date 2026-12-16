"""
ContextCut-PRO - Context Mode local store.

Self-contained module (built on Python's built-in ``sqlite3`` + FTS5) that
implements Context Mode's local indexing and session journal architecture:

1. A per-session SQLite database (``/tmp/contextcut_cm_{session_id}.db`` or a
   configurable directory) holding:
     * ``events``  - the session journal (prompts, file edits, commands,
       tool errors, index writes) with raw/returned byte accounting.
     * ``chunks``  - structure-aware chunk metadata.
     * ``chunks_porter``  - FTS5 virtual table (``porter unicode61``) for
       natural-language / stem matching.
     * ``chunks_trigram`` - FTS5 virtual table (``trigram``) for exact file
       paths, function names, stack traces and substrings.

2. Structure-aware chunking (<= 4,096 UTF-8 bytes per chunk):
     * Markdown is split on heading boundaries and the heading hierarchy
       path is carried as the chunk ``title``.
     * Code/logs keep fenced code blocks intact when under 4,096 bytes;
       larger blocks are split on blank lines while preserving syntax fences.

3. Hybrid search: BM25 ranking against both FTS5 tables merged with
   Reciprocal Rank Fusion (``score = 1/(60 + rank_porter) + 1/(60 + rank_trigram)``),
   with a fuzzy/prefix (substring) fallback over indexed content when the
   FTS path returns zero hits, and UTF-8-safe snippet capping.

4. Telemetry: ``get_stats(session_id)`` returning total raw_bytes,
   returned_bytes, bytes_saved, compression_ratio and a per-tool breakdown.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "ContextModeStore",
    "build_compaction_snapshot",
    "build_prompt_recall",
    "chunk_text",
    "db_path_for",
    "index_document",
    "log_event",
    "search",
    "get_event",
    "get_chunk",
    "get_stats",
    "get_session_savings",
    "MAX_CHUNK_BYTES",
]

# Hard cap per chunk: 4,096 UTF-8 bytes.
MAX_CHUNK_BYTES = 4096

# Snippet caps: 800 bytes for prose, up to 2,048 bytes for an intact code block.
_SNIPPET_PROSE_BYTES = 800
_SNIPPET_CODE_BYTES = 2048

# RRF constant (k = 60).
_RRF_K = 60.0

# Default byte budget for compaction snapshots (spec: < 2,048 bytes).
COMPACTION_SNAPSHOT_MAX_BYTES = 2048

# Priority-tier classification sets for compaction snapshots.
_GOAL_EVENT_KEYS = frozenset({"task_goal", "goal", "user_goal"})
_FILE_WRITE_EVENT_KEYS = frozenset(
    {"write_file", "append_file", "edit_file", "create_file", "file_write", "file_edit"}
)
_ERROR_EVENT_KEYS = frozenset({"tool_error", "error"})
_DECISION_EVENT_KEYS = frozenset({"decision", "key_decision"})
_FINDING_TOOL_KEYS = frozenset({"ctx_search", "ctx_execute", "ctx_execute_file"})

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$", re.MULTILINE)
_FENCE_RE = re.compile(r"(```[^\n]*\n.*?(?:```|\Z))", re.DOTALL)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL,
    session_id TEXT,
    event_type TEXT,
    tool_name TEXT,
    target TEXT,
    raw_bytes INTEGER,
    returned_bytes INTEGER,
    exit_code INTEGER,
    summary TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id);

CREATE TABLE IF NOT EXISTS chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    source TEXT,
    title TEXT,
    content TEXT,
    byte_len INTEGER
);
CREATE INDEX IF NOT EXISTS idx_chunks_session ON chunks(session_id);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_porter USING fts5(
    chunk_id UNINDEXED,
    title,
    content,
    tokenize='porter unicode61'
);
"""

# Trigram DDL is kept separate so older SQLite builds without the ``trigram``
# tokenizer can degrade gracefully (see ``_ensure_trigram_table``).
_SCHEMA_TRIGRAM = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_trigram USING fts5(
    chunk_id UNINDEXED,
    title,
    content,
    tokenize='trigram'
);
"""


def _ensure_trigram_table(conn: sqlite3.Connection) -> bool:
    """Create the trigram FTS5 virtual table if the build supports it.

    Returns True when ``chunks_trigram`` is available for querying, False when
    the SQLite build rejects the trigram tokenizer (older builds) — callers
    must then fall back to porter-only retrieval without crashing.
    """
    try:
        conn.execute(_SCHEMA_TRIGRAM)
        conn.commit()
        return True
    except sqlite3.OperationalError:
        return False


def _blen(text: str) -> int:
    """Length of *text* in UTF-8 bytes."""
    return len(text.encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate *text* to at most *max_bytes* UTF-8 bytes on a whole-character boundary."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", errors="ignore")


def _safe_session_id(session_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "default")


def db_path_for(session_id: str, db_dir: Optional[str] = None) -> str:
    """Resolve the per-session database path.

    Defaults to ``/tmp/contextcut_cm_{session_id}.db``; a configurable
    directory may be supplied (or via the ``CONTEXTCUT_CM_DIR`` environment
    variable, e.g. ``~/.contextcut/context_mode``).
    """
    directory = db_dir or os.environ.get("CONTEXTCUT_CM_DIR") or "/tmp"
    return os.path.join(directory, f"contextcut_cm_{_safe_session_id(session_id)}.db")


# ---------------------------------------------------------------------------
# Structure-aware chunking
# ---------------------------------------------------------------------------

def _paragraphs(text: str) -> List[str]:
    return [p for p in re.split(r"\n\s*\n", text) if p.strip()]


def _hard_split(text: str) -> List[str]:
    """Split an oversized block on UTF-8 byte boundaries (last resort)."""
    out: List[str] = []
    while _blen(text) > MAX_CHUNK_BYTES:
        cut = text.encode("utf-8")[:MAX_CHUNK_BYTES].decode("utf-8", errors="ignore")
        out.append(cut)
        text = text[len(cut):]
    if text.strip():
        out.append(text)
    return out


def _split_fenced(text: str) -> List[str]:
    """Split an oversized fenced block on blank lines, preserving syntax fences."""
    lines = text.splitlines()
    open_fence = lines[0] if lines else "```"
    close_fence = "```"
    body_lines = lines[1:]
    # Drop a trailing closing fence line if present.
    if body_lines and body_lines[-1].strip().startswith("```"):
        close_fence = body_lines[-1].strip()
        body_lines = body_lines[:-1]
    body = "\n".join(body_lines)
    # Leave headroom so re-attached fence lines keep every fragment under the cap.
    budget = max(1, MAX_CHUNK_BYTES - _blen(open_fence) - _blen(close_fence) - 2)
    fragments = _pack_blocks(_paragraphs(body), budget=budget)
    # Re-attach fences: opening fence on the first fragment, closing fence on the last.
    if fragments:
        fragments[0] = open_fence + "\n" + fragments[0]
        fragments[-1] = fragments[-1] + "\n" + close_fence
    return fragments


def _pack_blocks(blocks: List[str], budget: int = MAX_CHUNK_BYTES) -> List[str]:
    """Greedily pack blocks into <= *budget*-byte chunks, splitting oversized ones."""
    chunks: List[str] = []
    current = ""
    for block in blocks:
        if _blen(block) > budget:
            if current:
                chunks.append(current)
                current = ""
            chunks.extend(_split_fenced(block) if block.lstrip().startswith("```") else _hard_split(block))
            continue
        candidate = (current + "\n" + block) if current else block
        if _blen(candidate) <= budget:
            current = candidate
        else:
            chunks.append(current)
            current = block
    if current:
        chunks.append(current)
    return chunks


def _looks_like_markdown(source: str, text: str) -> bool:
    if source.lower().endswith((".md", ".markdown")):
        return True
    return len(_HEADING_RE.findall(text)) >= 2


def _chunk_markdown(text: str) -> List[Tuple[str, str]]:
    """Split markdown on heading boundaries, carrying the heading hierarchy path as title."""
    lines = text.splitlines()
    stack: List[Tuple[int, str]] = []
    sections: List[Tuple[str, str]] = []
    buf: List[str] = []

    def flush() -> None:
        body = "".join(buf)
        if body.strip():
            title = " > ".join(t for _, t in stack)
            sections.append((title, body))
        buf.clear()

    for line in lines:
        m = _HEADING_RE.match(line)
        if m:
            flush()
            level = len(m.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, m.group(2).strip()))
            buf.append(line + "\n")
        else:
            buf.append(line + "\n")
    flush()

    # Enforce the size cap inside oversized sections.
    result: List[Tuple[str, str]] = []
    for title, body in sections:
        if _blen(body) <= MAX_CHUNK_BYTES:
            result.append((title, body))
        else:
            for piece in _pack_blocks(_paragraphs(body)):
                result.append((title, piece))
    return result


def chunk_text(text: str, source: str = "") -> List[Tuple[str, str]]:
    """Structure-aware chunking.

    Returns a list of ``(title, content)`` pairs where each ``content`` is at
    most 4,096 UTF-8 bytes.  Markdown is split on heading boundaries with the
    heading hierarchy path as the title; code/logs keep fenced blocks intact
    when under the cap, splitting larger blocks on blank lines while
    preserving syntax fences.
    """
    if not text or not text.strip():
        return []
    if _looks_like_markdown(source, text):
        return _chunk_markdown(text)
    blocks: List[str] = []
    pos = 0
    for m in _FENCE_RE.finditer(text):
        if m.start() > pos:
            blocks.extend(_paragraphs(text[pos:m.start()]))
        blocks.append(m.group(1))
        pos = m.end()
    if pos < len(text):
        blocks.extend(_paragraphs(text[pos:]))
    blocks = [b for b in blocks if b.strip()]
    title = source or ""
    return [(title, piece) for piece in _pack_blocks(blocks)]


# ---------------------------------------------------------------------------
# Snippets
# ---------------------------------------------------------------------------

def _is_intact_code_block(text: str) -> bool:
    stripped = text.strip()
    return stripped.startswith("```") and stripped.endswith("```") and len(stripped.splitlines()) >= 2


def _make_snippet(content: str) -> str:
    """Cap a snippet on whole UTF-8 character boundaries.

    Up to 2,048 bytes when the content is an intact fenced code block,
    otherwise 800 bytes for prose.
    """
    if _is_intact_code_block(content) and _blen(content) <= _SNIPPET_CODE_BYTES:
        return content
    return _truncate_utf8(content, _SNIPPET_PROSE_BYTES)


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

class ContextModeStore:
    """Per-session Context Mode index + event journal backed by sqlite3/FTS5."""

    def __init__(self, session_id: str, db_path: Optional[str] = None):
        self.session_id = session_id
        self.db_path = db_path or db_path_for(session_id)
        directory = os.path.dirname(self.db_path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.executescript(_SCHEMA)
        # Dual FTS5: the trigram table is best-effort; older SQLite builds
        # without the trigram tokenizer degrade to porter-only retrieval.
        self.trigram_supported = _ensure_trigram_table(self.conn)
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "ContextModeStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # -- journal ---------------------------------------------------------

    def log_event(
        self,
        event_type: str,
        tool_name: str = "",
        target: str = "",
        raw_bytes: int = 0,
        returned_bytes: int = 0,
        exit_code: Optional[int] = None,
        summary: str = "",
    ) -> int:
        """Append one row to the events journal; returns the sequence number."""
        cur = self.conn.execute(
            "INSERT INTO events (ts, session_id, event_type, tool_name, target,"
            " raw_bytes, returned_bytes, exit_code, summary) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                time.time(),
                self.session_id,
                event_type,
                tool_name,
                target,
                int(raw_bytes),
                int(returned_bytes),
                exit_code,
                summary,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    # -- indexing ---------------------------------------------------------

    def index_text(self, source: str, text: str) -> int:
        """Structure-aware chunk *text* for *source* and index every chunk.

        Returns the number of chunks written.
        """
        chunks = chunk_text(text, source)
        if not chunks:
            return 0
        rows = [
            (self.session_id, source, title, content, _blen(content))
            for title, content in chunks
        ]
        chunk_ids: List[int] = []
        for row in rows:
            cur = self.conn.execute(
                "INSERT INTO chunks (session_id, source, title, content, byte_len)"
                " VALUES (?, ?, ?, ?, ?)",
                row,
            )
            chunk_ids.append(int(cur.lastrowid or 0))
        self.conn.executemany(
            "INSERT INTO chunks_porter (chunk_id, title, content) VALUES (?, ?, ?)",
            [(cid, rows[i][2], rows[i][3]) for i, cid in enumerate(chunk_ids)],
        )
        if self.trigram_supported:
            self.conn.executemany(
                "INSERT INTO chunks_trigram (chunk_id, title, content) VALUES (?, ?, ?)",
                [(cid, rows[i][2], rows[i][3]) for i, cid in enumerate(chunk_ids)],
            )
        self.conn.commit()
        self.log_event(
            event_type="index_write",
            tool_name="context_mode",
            target=source,
            raw_bytes=sum(r[4] for r in rows),
            returned_bytes=0,
            summary=f"indexed {len(rows)} chunk(s)",
        )
        return len(rows)

    def index_output(self, source: str, text: str) -> int:
        """Index one raw tool-output block verbatim; returns its chunk_id.

        Unlike :meth:`index_text` this stores the payload as a single chunk
        and does not journal an ``index_write`` event, so the returned id can
        be used directly with :meth:`get_chunk` (and ``ctx_resume``) to
        retrieve the full untruncated payload.
        """
        if text is None:
            text = ""
        cur = self.conn.execute(
            "INSERT INTO chunks (session_id, source, title, content, byte_len)"
            " VALUES (?, ?, ?, ?, ?)",
            (self.session_id, source, source, text, _blen(text)),
        )
        chunk_id = int(cur.lastrowid or 0)
        self.conn.execute(
            "INSERT INTO chunks_porter (chunk_id, title, content) VALUES (?, ?, ?)",
            (chunk_id, source, text),
        )
        if self.trigram_supported:
            self.conn.execute(
                "INSERT INTO chunks_trigram (chunk_id, title, content) VALUES (?, ?, ?)",
                (chunk_id, source, text),
            )
        self.conn.commit()
        return chunk_id

    # -- search -----------------------------------------------------------

    def _fts_query(self, table: str, query: str, limit: int, source: Optional[str] = None) -> List[int]:
        escaped = '"' + query.replace('"', '""') + '"'
        sql = f"SELECT chunk_id FROM {table} WHERE {table} MATCH ? ORDER BY rank LIMIT ?"
        params: List[Any] = [escaped, limit]
        if source:
            sql = (
                f"SELECT chunk_id FROM {table} WHERE {table} MATCH ?"
                " AND chunk_id IN (SELECT chunk_id FROM chunks WHERE session_id = ? AND source = ?)"
                " ORDER BY rank LIMIT ?"
            )
            params = [escaped, self.session_id, source, limit]
        try:
            cur = self.conn.execute(sql, params)
            return [int(r[0]) for r in cur.fetchall()]
        except sqlite3.Error:
            return []

    def _fuzzy_fallback(self, queries: List[str], top_k: int, source: Optional[str] = None) -> List[Dict[str, Any]]:
        """Simple fuzzy/prefix (substring) fallback over indexed content."""
        seen: set = set()
        results: List[Dict[str, Any]] = []
        for query in queries:
            for token in re.findall(r"[A-Za-z0-9_./-]{2,}", query):
                pattern = f"%{token}%"
                sql = (
                    "SELECT chunk_id, source, title, content FROM chunks"
                    " WHERE session_id = ? AND (content LIKE ? OR title LIKE ?)"
                )
                params: List[Any] = [self.session_id, pattern, pattern]
                if source:
                    sql += " AND source = ?"
                    params.append(source)
                params.append(top_k)
                sql += " LIMIT ?"
                try:
                    cur = self.conn.execute(sql, params)
                except sqlite3.Error:
                    cur = []
                for chunk_id, source, title, content in cur.fetchall():
                    if chunk_id in seen:
                        continue
                    seen.add(chunk_id)
                    results.append(
                        {
                            "chunk_id": chunk_id,
                            "source": source,
                            "title": title,
                            "snippet": _make_snippet(content),
                            "score": 0.0,
                            "match": "fuzzy",
                        }
                    )
                    if len(results) >= top_k:
                        return results
        return results

    def search(self, queries: List[str], top_k: int = 5, source: Optional[str] = None) -> List[Dict[str, Any]]:
        """Hybrid search: BM25 over chunks_porter + chunks_trigram, merged via RRF.

        When *source* is given, results are restricted to chunks whose ``source``
        matches exactly (e.g. a specific file path).
        """
        if top_k <= 0:
            return []
        scores: Dict[int, float] = {}
        ranks: Dict[int, Dict[str, int]] = {}
        for query in queries or []:
            if not query or not query.strip():
                continue
            porter_hits = self._fts_query("chunks_porter", query, top_k, source=source)
            trigram_hits = (
                self._fts_query("chunks_trigram", query, top_k, source=source)
                if self.trigram_supported
                else []
            )
            for rank, chunk_id in enumerate(porter_hits, start=1):
                scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (_RRF_K + rank)
                ranks.setdefault(chunk_id, {})["rank_porter"] = rank
            for rank, chunk_id in enumerate(trigram_hits, start=1):
                scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (_RRF_K + rank)
                ranks.setdefault(chunk_id, {})["rank_trigram"] = rank

        if not scores:
            return self._fuzzy_fallback(queries or [], top_k, source=source)

        ordered = sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]
        results: List[Dict[str, Any]] = []
        for chunk_id, score in ordered:
            cur = self.conn.execute(
                "SELECT source, title, content FROM chunks WHERE chunk_id = ?",
                (chunk_id,),
            )
            row = cur.fetchone()
            if row is None:
                continue
            source, title, content = row
            entry: Dict[str, Any] = {
                "chunk_id": chunk_id,
                "source": source,
                "title": title,
                "snippet": _make_snippet(content),
                "score": score,
                "match": "hybrid",
            }
            entry.update(ranks.get(chunk_id, {}))
            results.append(entry)
        return results

    def get_event(self, seq: int) -> Optional[Dict[str, Any]]:
        """Return the full journal row with sequence number *seq*, or None."""
        cur = self.conn.execute(
            "SELECT seq, ts, session_id, event_type, tool_name, target,"
            " raw_bytes, returned_bytes, exit_code, summary"
            " FROM events WHERE seq = ? AND session_id = ?",
            (int(seq), self.session_id),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(
            zip(
                ("seq", "ts", "session_id", "event_type", "tool_name", "target",
                 "raw_bytes", "returned_bytes", "exit_code", "summary"),
                row,
            )
        )

    def get_chunk(self, chunk_id: int) -> Optional[Dict[str, Any]]:
        """Return the full indexed chunk content block by chunk_id, or None."""
        cur = self.conn.execute(
            "SELECT chunk_id, session_id, source, title, content, byte_len"
            " FROM chunks WHERE chunk_id = ? AND session_id = ?",
            (int(chunk_id), self.session_id),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return dict(
            zip(
                ("chunk_id", "session_id", "source", "title", "content", "byte_len"),
                row,
            )
        )

    # -- telemetry ----------------------------------------------------------

    def get_stats(self) -> Dict[str, Any]:
        """Telemetry over the events journal for this session."""
        cur = self.conn.execute(
            "SELECT COALESCE(SUM(raw_bytes), 0), COALESCE(SUM(returned_bytes), 0), COUNT(*)"
            " FROM events WHERE session_id = ?",
            (self.session_id,),
        )
        raw_total, returned_total, event_count = cur.fetchone()
        per_tool: Dict[str, Dict[str, Any]] = {}
        cur = self.conn.execute(
            "SELECT COALESCE(tool_name, ''), COUNT(*),"
            " COALESCE(SUM(raw_bytes), 0), COALESCE(SUM(returned_bytes), 0)"
            " FROM events WHERE session_id = ? GROUP BY tool_name",
            (self.session_id,),
        )
        for tool_name, count, raw, returned in cur.fetchall():
            per_tool[tool_name] = {
                "events": count,
                "raw_bytes": raw,
                "returned_bytes": returned,
                "bytes_saved": raw - returned,
            }
        returned_total = int(returned_total or 0)
        raw_total = int(raw_total or 0)
        return {
            "session_id": self.session_id,
            "events": int(event_count or 0),
            "raw_bytes": raw_total,
            "returned_bytes": returned_total,
            "bytes_saved": raw_total - returned_total,
            "compression_ratio": (raw_total / returned_total) if returned_total else 0.0,
            "per_tool": per_tool,
        }

    def get_session_savings(self) -> Dict[str, Any]:
        """Aggregated Context Mode savings telemetry for this session.

        Keys: ``raw_bytes_total``, ``sent_bytes_total``, ``bytes_saved``,
        ``compression_ratio``, ``indexed_chunks`` and
        ``tool_calls_intercepted`` — all aggregated from the events journal.
        """
        cur = self.conn.execute(
            "SELECT COALESCE(SUM(raw_bytes), 0), COALESCE(SUM(returned_bytes), 0)"
            " FROM events WHERE session_id = ?",
            (self.session_id,),
        )
        raw_total, sent_total = cur.fetchone()
        raw_total = int(raw_total or 0)
        sent_total = int(sent_total or 0)

        # indexed_chunks: total chunks journaled via index_write events.
        # Each event contributes its parsed count ("indexed N chunk(s)");
        # events whose summary is unparseable fall back to a count of 1.
        indexed_chunks = 0
        cur = self.conn.execute(
            "SELECT summary FROM events"
            " WHERE session_id = ? AND event_type = 'index_write'",
            (self.session_id,),
        )
        for (summary,) in cur.fetchall():
            match = re.search(r"indexed (\d+) chunk", summary or "")
            if match:
                indexed_chunks += int(match.group(1))
            else:
                indexed_chunks += 1

        cur = self.conn.execute(
            "SELECT COUNT(*) FROM events"
            " WHERE session_id = ? AND event_type = 'tool_output_intercepted'",
            (self.session_id,),
        )
        tool_calls_intercepted = int(cur.fetchone()[0] or 0)

        return {
            "raw_bytes_total": raw_total,
            "sent_bytes_total": sent_total,
            "bytes_saved": raw_total - sent_total,
            "compression_ratio": (raw_total / sent_total) if sent_total else 0.0,
            "indexed_chunks": indexed_chunks,
            "tool_calls_intercepted": tool_calls_intercepted,
        }



    # ------------------------------------------------------------------
    # Implicit behavioral preference memory
    # ------------------------------------------------------------------
    def ensure_preferences_table(self) -> None:
        self.conn.execute("""CREATE TABLE IF NOT EXISTS user_preferences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_text TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                confidence REAL NOT NULL DEFAULT 0.7,
                hit_count INTEGER NOT NULL DEFAULT 1,
                updated_at REAL NOT NULL
            )""")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_user_prefs_updated ON user_preferences(updated_at DESC)")
        self.conn.commit()

    @staticmethod
    def _normalize_preference_rule(text: str) -> str:
        t = re.sub(r"\s+", " ", (text or "").strip().lower())
        t = re.sub(r"[^a-z0-9_ ]+", "", t)
        return t.strip()

    def extract_and_store_preferences(self, user_text: str):
        self.ensure_preferences_table()
        if not user_text or not str(user_text).strip():
            return []
        text = str(user_text).strip()
        found = []
        for m in re.finditer(r"\b(?:always|never|prefer|do not|don't|avoid|use)\b[^.!?\n]{3,160}", text, flags=re.IGNORECASE):
            rule = re.sub(r"\s+", " ", m.group(0)).strip(" -:\t")
            low = rule.lower()
            if not any(low.startswith(p) or (" " + p + " ") in (" " + low + " ") for p in ("always","never","prefer","do not","don't","avoid","use")):
                continue
            if len(rule) < 8:
                continue
            found.append(rule[:200])
        for m in re.finditer(r"\buse\s+[^.!?\n]{2,80}\s+instead\s+of\s+[^.!?\n]{2,80}", text, flags=re.IGNORECASE):
            found.append(re.sub(r"\s+", " ", m.group(0)).strip()[:200])
        out = []
        seen = set()
        now = time.time()
        for rule in found:
            norm = self._normalize_preference_rule(rule)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            row = self.conn.execute("SELECT id, hit_count FROM user_preferences WHERE lower(rule_text)=lower(?)", (rule,)).fetchone()
            if row:
                self.conn.execute("UPDATE user_preferences SET hit_count=?, updated_at=?, confidence=MIN(1.0, confidence+0.05) WHERE id=?", (int(row[1]) + 1, now, int(row[0])))
                pid = int(row[0])
            else:
                cur = self.conn.execute("INSERT INTO user_preferences(rule_text, category, confidence, hit_count, updated_at) VALUES(?,?,?,?,?)", (rule, "directive", 0.7, 1, now))
                pid = int(cur.lastrowid)
            out.append({"id": pid, "rule_text": rule})
        if out:
            self.conn.commit()
        return out

    def add_preference(self, rule_text: str, category: str = "style", source: str = "explicit", confidence: float = 1.0) -> dict:
        self.ensure_preferences_table()
        rule = re.sub(r"\s+", " ", str(rule_text or "")).strip()
        if not rule:
            raise ValueError("rule_text is required")
        now = time.time()
        cat = (category or "style").strip() or "style"
        conf = max(0.0, min(1.0, float(confidence)))
        row = self.conn.execute("SELECT id, hit_count FROM user_preferences WHERE lower(rule_text)=lower(?)", (rule,)).fetchone()
        if row:
            self.conn.execute("UPDATE user_preferences SET category=?, confidence=?, updated_at=? WHERE id=?", (cat, conf, now, int(row[0])))
            pid = int(row[0])
            hit_count = int(row[1] or 0)
        else:
            cur = self.conn.execute(
                "INSERT INTO user_preferences(rule_text, category, confidence, hit_count, updated_at) VALUES(?,?,?,?,?)",
                (rule, cat, conf, 0, now),
            )
            pid = int(cur.lastrowid)
            hit_count = 0
        self.conn.commit()
        return {"id": pid, "rule_text": rule, "category": cat, "confidence": conf, "hit_count": hit_count, "updated_at": now, "source": source}

    def get_relevant_preferences(self, query: str, limit: int = 5):
        self.ensure_preferences_table()
        q = (query or "").lower()
        toks = [t for t in re.findall(r"[a-z0-9_]+", q) if len(t) >= 3]
        rows = self.conn.execute("SELECT id, rule_text, category, confidence, hit_count, updated_at FROM user_preferences ORDER BY updated_at DESC LIMIT 200").fetchall()
        scored = []
        for rid, rule_text, category, confidence, hit_count, updated_at in rows:
            low = str(rule_text).lower()
            overlap = sum(1 for t in toks if t in low)
            recency = float(updated_at or 0)
            score = overlap * 2.0 + float(confidence or 0) + min(int(hit_count or 0), 10) * 0.1 + min(recency / 1000000000.0, 2.0)
            if overlap > 0 or not toks:
                scored.append((score, recency, str(rule_text)))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [r for _, _, r in scored[: max(1, int(limit))]]

    def list_preferences(self, limit: int = 100):
        self.ensure_preferences_table()
        rows = self.conn.execute("SELECT id, rule_text, category, confidence, hit_count, updated_at FROM user_preferences ORDER BY updated_at DESC LIMIT ?", (max(1, min(int(limit), 500)),)).fetchall()
        return [{"id": int(r[0]), "rule_text": str(r[1]), "category": str(r[2]), "confidence": float(r[3] or 0), "hit_count": int(r[4] or 0), "updated_at": float(r[5] or 0)} for r in rows]

    def delete_preference(self, pref_id: int) -> bool:
        self.ensure_preferences_table()
        cur = self.conn.execute("DELETE FROM user_preferences WHERE id=?", (int(pref_id),))
        self.conn.commit()
        return cur.rowcount > 0

# ---------------------------------------------------------------------------
# Module-level convenience API (spec signatures)
# ---------------------------------------------------------------------------

def index_document(session_id: str, source: str, text: str, db_path: Optional[str] = None) -> int:
    with ContextModeStore(session_id, db_path=db_path) as store:
        return store.index_text(source, text)


def search(session_id: str, queries: List[str], top_k: int = 5, db_path: Optional[str] = None, source: Optional[str] = None) -> List[Dict[str, Any]]:
    with ContextModeStore(session_id, db_path=db_path) as store:
        return store.search(queries, top_k=top_k, source=source)


def get_event(session_id: str, seq: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Return the full untruncated journal row by sequence number, or None."""
    with ContextModeStore(session_id, db_path=db_path) as store:
        return store.get_event(seq)


def get_chunk(session_id: str, chunk_id: int, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Return the full untruncated indexed content block by chunk_id, or None."""
    with ContextModeStore(session_id, db_path=db_path) as store:
        return store.get_chunk(chunk_id)


def get_stats(session_id: str, db_path: Optional[str] = None) -> Dict[str, Any]:
    with ContextModeStore(session_id, db_path=db_path) as store:
        return store.get_stats()


def get_session_savings(session_id: str = None) -> dict:
    """Aggregated Context Mode savings telemetry for a session.

    Returns a dict with ``raw_bytes_total``, ``sent_bytes_total``,
    ``bytes_saved``, ``compression_ratio``, ``indexed_chunks`` and
    ``tool_calls_intercepted`` aggregated from the events journal.
    ``session_id=None`` falls back to the ``default`` session.
    """
    with ContextModeStore(session_id or "default") as store:
        return store.get_session_savings()


def log_event(session_id: str, event_type: str, db_path: Optional[str] = None, **kwargs: Any) -> int:
    with ContextModeStore(session_id, db_path=db_path) as store:
        return store.log_event(event_type, **kwargs)


# ---------------------------------------------------------------------------
# Compaction snapshots (<session_checkpoint>)
# ---------------------------------------------------------------------------

def _classify_event(event_type: str, tool_name: str) -> str:
    """Map an events-journal row onto a compaction priority category.

    Returns one of ``goal`` / ``file`` / ``error`` (Priority 1, never dropped),
    ``decision`` / ``finding`` (Priority 2, dropped first when over budget) or
    ``routine`` (Priority 3, collapsed into the indexed-events placeholder).
    """
    for key in ((event_type or "").lower(), (tool_name or "").lower()):
        if key in _GOAL_EVENT_KEYS:
            return "goal"
        if key in _FILE_WRITE_EVENT_KEYS:
            return "file"
        if key in _ERROR_EVENT_KEYS:
            return "error"
        if key in _DECISION_EVENT_KEYS:
            return "decision"
        if key in _FINDING_TOOL_KEYS:
            return "finding"
    return "routine"


def _event_label(event_type: str, tool_name: str, target: str, summary: str) -> str:
    """One-line Markdown label for a journal row."""
    name = (target or tool_name or event_type or "event").strip()
    detail = (summary or "").strip()
    label = f"{name}: {detail}" if detail else name
    return _truncate_utf8(label, 160)


def _render_checkpoint(goal: List[str], files: List[str], errors: List[str],
                       decisions: List[str], dropped_note: str) -> str:
    """Render the priority-tiered ``<session_checkpoint>`` Markdown block."""
    parts = ["<session_checkpoint>"]
    for title, lines in (
        ("## Active task goal", goal),
        ("## Modified/created files", files),
        ("## Unresolved errors", errors),
        ("## Key decisions & findings", decisions),
    ):
        if lines:
            parts.append(title)
            parts.extend("- " + line for line in lines)
    if dropped_note:
        parts.append("## Earlier events")
        parts.append("- " + dropped_note)
    if len(parts) == 2:
        parts.append("(empty session journal)")
    parts.append("</session_checkpoint>")
    return "\n".join(parts)


def build_compaction_snapshot(
    session_id: str,
    max_bytes: int = COMPACTION_SNAPSHOT_MAX_BYTES,
    db_path: Optional[str] = None,
) -> str:
    """Build (and journal) a compacted ``<session_checkpoint>`` snapshot.

    Queries the ``events`` journal for *session_id* and renders a structured
    Markdown checkpoint under *max_bytes* UTF-8 bytes using priority tiers:

      * Priority 1 (never dropped): active task goal, modified/created files,
        unresolved errors.
      * Priority 2 (dropped first when over budget): key decisions and
        ``ctx_search`` / ``ctx_execute`` findings.
      * Priority 3 (dropped first of all): routine read/list events, collapsed
        into a single ``N earlier events indexed — call ctx_resume(seq) or
        ctx_search(...)`` placeholder line.

    The snapshot is stored as a ``compaction`` event row whose ``target``
    carries the ``seq`` pointer of the last journaled event it covers, so the
    compacted context can be recovered with ``ctx_resume(seq)``.  Returns the
    snapshot Markdown string (always strictly under *max_bytes* UTF-8 bytes).
    """
    max_bytes = max(1, int(max_bytes))
    with ContextModeStore(session_id, db_path=db_path) as store:
        rows = store.conn.execute(
            "SELECT seq, event_type, tool_name, target, summary FROM events"
            " WHERE session_id = ? AND COALESCE(event_type, '') != 'compaction'"
            " ORDER BY seq ASC",
            (session_id,),
        ).fetchall()

    goal: List[str] = []
    files: List[str] = []
    errors: List[str] = []
    decisions: List[str] = []
    routine_count = 0
    for _seq, event_type, tool_name, target, summary in rows:
        category = _classify_event(event_type, tool_name)
        label = _event_label(event_type, tool_name, target, summary)
        if category == "goal":
            goal.append(label)
        elif category == "file":
            files.append(label)
        elif category == "error":
            errors.append(label)
        elif category in ("decision", "finding"):
            decisions.append(label)
        else:
            routine_count += 1

    dropped_note = (
        f"{routine_count} earlier events indexed — call ctx_resume(seq) or ctx_search(...)"
        if routine_count
        else ""
    )

    snapshot = _render_checkpoint(goal, files, errors, decisions, dropped_note)
    # Priority 2 items are dropped first (oldest first) until under the cap.
    while _blen(snapshot) >= max_bytes and decisions:
        decisions.pop(0)
        snapshot = _render_checkpoint(goal, files, errors, decisions, dropped_note)
    # Priority 1 is never dropped; as a last resort truncate on a whole
    # UTF-8 character boundary so the hard byte cap always holds.
    if _blen(snapshot) >= max_bytes:
        snapshot = _truncate_utf8(snapshot, max(0, max_bytes - 1))

    pointer_seq = int(rows[-1][0]) if rows else 0
    with ContextModeStore(session_id, db_path=db_path) as store:
        store.conn.execute(
            "INSERT INTO events (ts, session_id, event_type, tool_name, target,"
            " raw_bytes, returned_bytes, exit_code, summary)"
            " VALUES (?, ?, 'compaction', 'context_mode', ?, 0, ?, NULL, ?)",
            (time.time(), session_id, f"seq:{pointer_seq}", _blen(snapshot), snapshot),
        )
        store.conn.commit()
    return snapshot

# ---------------------------------------------------------------------------
# Per-turn BM25 <session_recall> injection
# ---------------------------------------------------------------------------

# Event types eligible for per-turn recall (spec: error, decision,
# edit_file, write_file, task_goal).
_RECALL_EVENT_TYPES = ("error", "decision", "edit_file", "write_file", "task_goal")

# Minimum keyword length when extracting search terms from a user prompt.
_RECALL_MIN_KEYWORD_LEN = 3

# Maximum number of distinct keywords probed per recall build.
_RECALL_MAX_KEYWORDS = 8


def build_prompt_recall(
    session_id: str,
    user_prompt: str,
    max_bytes: int = 1536,
    db_path: Optional[str] = None,
) -> str:
    """Build a per-turn ``<session_recall>`` block for the current user prompt.

    Searches the session's journaled events (``error``, ``decision``,
    ``edit_file``, ``write_file``, ``task_goal``) for entries matching
    keywords extracted from *user_prompt* and returns a bounded
    ``<session_recall>...</session_recall>`` block of at most *max_bytes*
    UTF-8 bytes. Returns ``""`` when no events match (or the session has no
    journal yet). Also injects matching implicit behavioral preferences when enabled.
    """
    pref_block = ""
    if os.environ.get("CONTEXTCUT_PREF_MEMORY_ENABLED", "true").strip().lower() in ("1","true","yes","on"):
        try:
            with ContextModeStore(session_id or "default", db_path=db_path) as _ps:
                prefs = _ps.get_relevant_preferences(user_prompt, limit=5)
            if prefs:
                lines = ["<user_preferences>"]
                for p in prefs:
                    lines.append(f"- {p}")
                lines.append("</user_preferences>")
                pref_block = "\n".join(lines)
        except Exception:
            pref_block = ""
    if not session_id or max_bytes <= 0:
        return pref_block
    keywords = [
        tok
        for tok in re.findall(r"[A-Za-z0-9_]+", user_prompt or "")
        if len(tok) >= _RECALL_MIN_KEYWORD_LEN
    ]
    if not keywords:
        return pref_block

    path = db_path or db_path_for(session_id)
    if not os.path.exists(path):
        return pref_block

    placeholders = ",".join("?" for _ in _RECALL_EVENT_TYPES)
    seen: set = set()
    rows: List[Tuple[int, str, str, str]] = []
    try:
        conn = sqlite3.connect(path)
        try:
            for kw in keywords[:_RECALL_MAX_KEYWORDS]:
                like = f"%{kw}%"
                cur = conn.execute(
                    "SELECT seq, event_type, COALESCE(summary, ''), COALESCE(target, '')"
                    " FROM events"
                    f" WHERE session_id = ? AND event_type IN ({placeholders})"
                    " AND (summary LIKE ? OR target LIKE ?)"
                    " ORDER BY seq DESC LIMIT 5",
                    [session_id, *_RECALL_EVENT_TYPES, like, like],
                )
                for seq, event_type, summary, target in cur.fetchall():
                    if seq in seen:
                        continue
                    seen.add(seq)
                    rows.append((int(seq), event_type, summary, target))
        finally:
            conn.close()
    except sqlite3.Error:
        return pref_block

    if not rows:
        return pref_block

    # Most recent first, then cap the body to the byte budget.
    rows.sort(key=lambda r: r[0], reverse=True)

    open_tag = "<session_recall>\n"
    close_tag = "\n</session_recall>"
    budget = max_bytes - _blen(open_tag) - _blen(close_tag)
    if budget <= 0:
        return pref_block

    lines: List[str] = []
    used = 0
    for seq, event_type, summary, target in rows:
        detail = summary if summary else target
        line = f"[seq:{seq}] {event_type}: {detail}"
        line = _truncate_utf8(line, max(0, budget - used - 1))
        if not line.strip() or _blen(line) == 0:
            break
        candidate = used + _blen(line) + (1 if lines else 0)
        if candidate > budget:
            break
        lines.append(line)
        used = candidate

    if not lines:
        return pref_block

    recall = open_tag + "\n".join(lines) + close_tag
    if pref_block:
        return (pref_block + "\n" + recall)[:max_bytes + 512]
    return recall