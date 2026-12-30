"""Proactive background watcher daemon for ContextCut-PRO.

Watches URL/RSS/git/health targets, stores alerts in SQLite, indexes alerts
into the Context Mode store, and optionally posts webhook notifications.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from context_mode_store import ContextModeStore
except Exception:  # pragma: no cover - defensive
    ContextModeStore = None  # type: ignore


WATCH_TYPES = {"url_diff", "rss", "git_status", "health_check"}


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts or _now()))


def _db_path(path: str | Path | None = None) -> Path:
    raw = path or os.environ.get("CONTEXTCUT_WATCH_DB", ".contextcut_sessions.db")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (Path(__file__).resolve().parent / p).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _connect(path: str | Path | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(_db_path(path)), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_watch_db(path: str | Path | None = None) -> None:
    conn = _connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS proactive_watches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                watch_type TEXT NOT NULL,
                target TEXT NOT NULL,
                interval_sec INTEGER NOT NULL DEFAULT 300,
                last_hash TEXT DEFAULT '',
                last_checked_at REAL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS proactive_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                watch_id INTEGER,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                priority TEXT NOT NULL DEFAULT 'normal',
                source TEXT NOT NULL DEFAULT '',
                timestamp REAL NOT NULL,
                read INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def list_watches(path: str | Path | None = None) -> list[dict[str, Any]]:
    init_watch_db(path)
    conn = _connect(path)
    try:
        rows = conn.execute("SELECT * FROM proactive_watches ORDER BY id DESC").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_watch(payload: dict[str, Any], path: str | Path | None = None) -> dict[str, Any]:
    init_watch_db(path)
    name = str(payload.get("name") or "").strip()
    watch_type = str(payload.get("watch_type") or "").strip()
    target = str(payload.get("target") or "").strip()
    interval_sec = int(payload.get("interval_sec") or 300)
    enabled = 1 if bool(payload.get("enabled", True)) else 0
    if not name or not target or watch_type not in WATCH_TYPES:
        raise ValueError("name, target, and valid watch_type are required")
    if interval_sec < 15:
        interval_sec = 15
    conn = _connect(path)
    try:
        cur = conn.execute(
            """INSERT INTO proactive_watches(name, watch_type, target, interval_sec, last_hash, last_checked_at, enabled)
                 VALUES(?,?,?,?,?,?,?)""",
            (name, watch_type, target, interval_sec, "", 0.0, enabled),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM proactive_watches WHERE id=?", (cur.lastrowid,)).fetchone()
        return dict(row)
    finally:
        conn.close()


def delete_watch(watch_id: int, path: str | Path | None = None) -> bool:
    init_watch_db(path)
    conn = _connect(path)
    try:
        cur = conn.execute("DELETE FROM proactive_watches WHERE id=?", (int(watch_id),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def list_alerts(limit: int = 100, path: str | Path | None = None) -> list[dict[str, Any]]:
    init_watch_db(path)
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT * FROM proactive_alerts ORDER BY timestamp DESC LIMIT ?",
            (max(1, min(int(limit), 500)),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def mark_alerts_read(path: str | Path | None = None) -> int:
    init_watch_db(path)
    conn = _connect(path)
    try:
        cur = conn.execute("UPDATE proactive_alerts SET read=1 WHERE read=0")
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def delete_alerts(ids: list[int], path: str | Path | None = None) -> int:
    init_watch_db(path)
    conn = _connect(path)
    try:
        placeholders = ",".join("?" for _ in ids)
        cur = conn.execute(f"DELETE FROM proactive_alerts WHERE id IN ({placeholders})", ids)
        conn.commit()
        return cur.rowcount or 0
    finally:
        conn.close()


def _fetch_text(target: str, timeout: float = 10.0) -> str:
    req = urllib.request.Request(target, headers={"User-Agent": "ContextCut-ProactiveWatcher/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read(200000)
        return raw.decode("utf-8", errors="replace")


def _git_status(target: str) -> str:
    import subprocess

    proc = subprocess.run(
        ["git", "-C", target, "status", "--porcelain", "--branch"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    return out.strip()


def _health_check(target: str) -> str:
    text = _fetch_text(target)
    return text[:2000]


def _deterministic_delta_summary(
    name: str, watch_type: str, old_hash: str, new_hash: str, content: str
) -> str:
    lines = [ln for ln in content.splitlines() if ln.strip()]
    head = " | ".join(lines[:3])[:500]
    if watch_type == "git_status":
        return f"{name}: git status changed ({len(lines)} lines). {head}".strip()
    if watch_type == "health_check":
        return f"{name}: health endpoint changed/hash {old_hash[:8] or 'none'}->{new_hash[:8]}. {head}".strip()
    if watch_type == "rss":
        return f"{name}: RSS/feed updated ({old_hash[:8] or 'none'}->{new_hash[:8]}). {head}".strip()
    return f"{name}: content changed ({old_hash[:8] or 'none'}->{new_hash[:8]}). {head}".strip()


def _summarize_delta(name: str, watch_type: str, old_hash: str, new_hash: str, content: str) -> str:
    fallback = _deterministic_delta_summary(name, watch_type, old_hash, new_hash, content)
    model = os.environ.get("CONTEXTCUT_PROACTIVE_SUMMARY_MODEL", "").strip() or os.environ.get("CONTEXTCUT_FAST_MODEL", "").strip()
    if not model:
        return fallback
    upstream = os.environ.get("CONTEXTCUT_UPSTREAM", "http://127.0.0.1:11434").rstrip("/")
    endpoint = upstream + "/v1/chat/completions"
    prompt = (
        "Summarize what changed in this watched target in one short sentence. "
        "Return only the summary.\n"
        f"Target: {name}\nType: {watch_type}\nPrevious hash: {old_hash[:12]}\n"
        f"New hash: {new_hash[:12]}\nContent excerpt:\n{content[:3000]}"
    )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 160,
        "stream": False,
    }
    try:
        req = urllib.request.Request(
            endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
        text = str(
            (((data.get("choices") or [{}])[0].get("message") or {}).get("content"))
            or data.get("response")
            or ""
        ).strip()
        return text[:500] if text else fallback
    except Exception:
        return fallback


_WEBHOOK_LAST_SENT: dict[str, float] = {}
_NTFY_PRIORITY_MAP = {
    "min": "1",
    "low": "2",
    "normal": "3",
    "default": "3",
    "high": "4",
    "urgent": "5",
    "critical": "5",
}


def _post_webhook(alert: dict[str, Any]) -> None:
    url = os.environ.get("CONTEXTCUT_ALERT_WEBHOOK_URL", "").strip()
    if not url:
        return

    # Per-watch cooldown so flapping targets don't burn ntfy.sh's 250/day quota
    try:
        cooldown = float(os.environ.get("CONTEXTCUT_ALERT_WEBHOOK_COOLDOWN_SEC", "900"))
    except ValueError:
        cooldown = 900.0
    key = str(alert.get("watch_id") or alert.get("source") or alert.get("title") or "default")
    now = time.time()
    last = _WEBHOOK_LAST_SENT.get(key, 0.0)
    if cooldown > 0 and (now - last) < cooldown:
        return

    title = str(alert.get("title") or "ContextCut alert")
    message = str(alert.get("body") or "")
    prio_raw = str(alert.get("priority") or "normal").lower()

    if "ntfy.sh/" in url or os.environ.get("CONTEXTCUT_ALERT_WEBHOOK_FORMAT", "").lower() == "ntfy":
        prio = _NTFY_PRIORITY_MAP.get(prio_raw, "3")
        req = urllib.request.Request(
            url,
            data=message.encode("utf-8"),
            headers={
                "Title": title[:250],
                "Priority": prio,
                "Content-Type": "text/plain; charset=utf-8",
            },
            method="POST",
        )
    else:
        body = json.dumps(
            {
                "message": message,
                "title": title,
                "body": message,
                "priority": prio_raw,
                "source": alert.get("source", ""),
                "timestamp": alert.get("timestamp"),
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            if 200 <= getattr(resp, "status", 200) < 300:
                _WEBHOOK_LAST_SENT[key] = now
    except Exception as exc:
        print(f"[proactive_daemon] webhook POST failed for {key}: {exc}", flush=True)


def _index_alert(alert: dict[str, Any]) -> None:
    if ContextModeStore is None:
        return
    session_id = "proactive_alerts"
    try:
        text = f"[{alert.get('timestamp')}] {alert.get('title')}\n{alert.get('body')}\nsource={alert.get('source')}"
        with ContextModeStore(session_id) as store:
            store.index_text(source=f"proactive:{alert.get('source','watch')}", text=text)
            store.log_event("proactive_alert", tool_name="proactive_daemon", target=str(alert.get("source","")), summary=str(alert.get("title",""))[:200], raw_bytes=len(text.encode("utf-8")), returned_bytes=0)
    except Exception:
        pass


@dataclass
class ProactiveWatcherDaemon:
    db_path: str | Path | None = None
    poll_interval: float = 5.0
    enabled: bool = True

    def __post_init__(self) -> None:
        self.db_path = _db_path(self.db_path)
        self._stop = threading.Event()
        self._async_stop = asyncio.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        init_watch_db(self.db_path)

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="proactive-watcher", daemon=True)
        self._thread.start()

    async def start_async(self) -> None:
        if not self.enabled:
            return
        self._stop.clear()
        self._async_stop.clear()
        while not self._stop.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._async_stop.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
        try:
            self._async_stop.set()
        except Exception:
            pass
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=2)

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                pass
            self._stop.wait(self.poll_interval)

    def tick(self, now: float | None = None) -> list[dict[str, Any]]:
        now = _now() if now is None else now
        init_watch_db(self.db_path)
        conn = _connect(self.db_path)
        alerts: list[dict[str, Any]] = []
        try:
            rows = conn.execute("SELECT * FROM proactive_watches WHERE enabled=1 ORDER BY id ASC").fetchall()
            for row in rows:
                watch = dict(row)
                interval = max(15, int(watch.get("interval_sec") or 300))
                last_checked = float(watch.get("last_checked_at") or 0)
                if now - last_checked < interval:
                    continue
                alert = self._check_watch(conn, watch, now)
                if alert:
                    alerts.append(alert)
            conn.commit()
        finally:
            conn.close()
        return alerts

    def _check_watch(self, conn: sqlite3.Connection, watch: dict[str, Any], now: float) -> dict[str, Any] | None:
        watch_id = int(watch["id"])
        watch_type = str(watch["watch_type"])
        target = str(watch["target"])
        name = str(watch["name"])
        old_hash = str(watch.get("last_hash") or "")
        content = ""
        error = None
        try:
            if watch_type == "git_status":
                content = _git_status(target)
            elif watch_type in ("url_diff", "rss", "health_check"):
                content = _fetch_text(target)
            else:
                error = f"unsupported watch type: {watch_type}"
        except Exception as e:
            error = str(e)[:500]

        checked_at = now
        if error is not None:
            title = f"Watcher error: {name}"
            body = f"{watch_type} check failed for {target}: {error}"
            new_hash = old_hash
            priority = "high"
            changed = True
        else:
            new_hash = hashlib.sha256(content.encode("utf-8", errors="replace")).hexdigest()
            changed = bool(old_hash) and new_hash != old_hash
            if not old_hash:
                # first observation establishes baseline, no alert spam
                conn.execute(
                    "UPDATE proactive_watches SET last_hash=?, last_checked_at=? WHERE id=?",
                    (new_hash, checked_at, watch_id),
                )
                return None
            if not changed:
                conn.execute("UPDATE proactive_watches SET last_checked_at=? WHERE id=?", (checked_at, watch_id))
                return None
            title = f"Watch changed: {name}"
            body = _summarize_delta(name, watch_type, old_hash, new_hash, content)
            priority = "normal"

        conn.execute(
            "UPDATE proactive_watches SET last_hash=?, last_checked_at=? WHERE id=?",
            (new_hash, checked_at, watch_id),
        )
        cur = conn.execute(
            """INSERT INTO proactive_alerts(watch_id,title,body,priority,source,timestamp,read)
                 VALUES(?,?,?,?,?,?,0)""",
            (watch_id, title, body[:4000], priority, f"{watch_type}:{target}"[:300], checked_at),
        )
        alert = {
            "id": cur.lastrowid,
            "watch_id": watch_id,
            "title": title,
            "body": body[:4000],
            "priority": priority,
            "source": f"{watch_type}:{target}"[:300],
            "timestamp": checked_at,
            "read": 0,
        }
        _index_alert(alert)
        _post_webhook(alert)
        return alert
