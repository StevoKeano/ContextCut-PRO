"""
scheduler.py — SQLite-backed scheduled + webhook job runner for ContextCut-PRO.

Jobs live in the same ``.contextcut_sessions.db`` the proxy already uses.
A background daemon thread polls every ``poll_interval`` seconds for enabled
recurring jobs whose interval has elapsed and spawns::

    python3 orchestrator.py --mode run --workspace <workspace> --prompt <prompt>

with ``subprocess.Popen`` (never a shell). One-shot webhook triggers
(``github_issue`` / ``ci_failure`` jobs with ``interval_seconds=0``) fire the
same command immediately when ``POST /api/webhooks/trigger`` delivers a
matching ``job_id``; ``cron`` is the trigger label for time-based jobs.

Schema
------
scheduled_jobs(job_id PK, name, workspace, prompt, trigger,
               interval_seconds, enabled, last_run, created)
scheduled_runs(run_id PK AUTOINC, job_id, trigger, started, finished,
               exit_code, pid, log, event_payload, reviewed_at)
"""

from __future__ import annotations

import hmac
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).parent / ".contextcut_sessions.db"
ORCHESTRATOR_PATH = Path(__file__).parent / "orchestrator.py"
LOG_DIR = Path(__file__).parent / "outputs" / "scheduler"

VALID_TRIGGERS = {"cron", "github_issue", "ci_failure"}
WEBHOOK_SECRET_ENV = "CONTEXTCUT_WEBHOOK_SECRET"

_JOB_COLUMNS = (
    "job_id, name, workspace, prompt, trigger, interval_seconds, "
    "enabled, last_run, created"
)


def webhook_secret_ok(supplied: str | None, secret: str | None = None) -> bool:
    """True when *supplied* matches ``CONTEXTCUT_WEBHOOK_SECRET``.

    When no secret is configured (empty env var and no explicit *secret*),
    every request is accepted — the webhook is simply unauthenticated.
    """
    if secret is None:
        secret = os.environ.get(WEBHOOK_SECRET_ENV, "").strip()
    if not secret:
        return True
    return hmac.compare_digest(str(supplied or ""), secret)


class JobScheduler:
    """Persist and run scheduled jobs against ``orchestrator.py``."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        orchestrator_path: str | Path | None = None,
        python_exe: str | None = None,
        poll_interval: float = 15.0,
    ):
        self.db_path = str(db_path or DEFAULT_DB_PATH)
        self.orchestrator_path = Path(orchestrator_path or ORCHESTRATOR_PATH)
        self.python_exe = python_exe or sys.executable or "python3"
        self.poll_interval = max(1.0, float(poll_interval))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()
        self._init_schema()

    # ── storage ────────────────────────────────────────────────────────────

    def _get_db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, check_same_thread=False)

    def _init_schema(self) -> None:
        db = self._get_db()
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS scheduled_jobs (
                job_id           TEXT PRIMARY KEY,
                name             TEXT NOT NULL,
                workspace        TEXT NOT NULL,
                prompt           TEXT NOT NULL,
                trigger          TEXT NOT NULL DEFAULT 'cron',
                interval_seconds INTEGER NOT NULL DEFAULT 0,
                enabled          INTEGER NOT NULL DEFAULT 1,
                last_run         REAL NOT NULL DEFAULT 0,
                created          REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS scheduled_runs (
                run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id        TEXT NOT NULL,
                trigger       TEXT NOT NULL,
                started       REAL NOT NULL,
                finished      REAL,
                exit_code     INTEGER,
                pid           INTEGER,
                log           TEXT,
                event_payload TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_scheduled_runs_job
                ON scheduled_runs(job_id, started DESC);
            """
        )
        try:
            db.execute("ALTER TABLE scheduled_runs ADD COLUMN reviewed_at REAL")
        except sqlite3.OperationalError:
            pass  # column already present
        db.commit()
        db.close()

    @staticmethod
    def _job_to_dict(row: sqlite3.Row | tuple) -> dict:
        (
            job_id,
            name,
            workspace,
            prompt,
            trigger,
            interval_seconds,
            enabled,
            last_run,
            created,
        ) = row
        return {
            "job_id": job_id,
            "name": name,
            "workspace": workspace,
            "prompt": prompt,
            "trigger": trigger,
            "interval_seconds": int(interval_seconds),
            "enabled": bool(enabled),
            "last_run": float(last_run),
            "created": float(created),
        }

    # ── job CRUD ───────────────────────────────────────────────────────────

    def upsert_job(
        self,
        job_id: str,
        name: str,
        workspace: str,
        prompt: str,
        interval_seconds: int = 0,
        enabled: bool = True,
        trigger: str = "cron",
    ) -> dict:
        job_id = str(job_id or "").strip()
        if not job_id:
            raise ValueError("job_id is required")
        if not str(name or "").strip():
            raise ValueError("name is required")
        if not str(workspace or "").strip():
            raise ValueError("workspace is required")
        if not str(prompt or "").strip():
            raise ValueError("prompt is required")
        trigger = str(trigger or "cron").strip()
        if trigger not in VALID_TRIGGERS:
            raise ValueError(
                f"trigger must be one of: {', '.join(sorted(VALID_TRIGGERS))}"
            )
        try:
            interval_seconds = int(interval_seconds)
        except (TypeError, ValueError):
            raise ValueError("interval_seconds must be an integer")
        if interval_seconds < 0:
            raise ValueError("interval_seconds must be >= 0 (0 = webhook-only)")

        db = self._get_db()
        try:
            db.execute(
                """
                INSERT INTO scheduled_jobs
                    (job_id, name, workspace, prompt, trigger,
                     interval_seconds, enabled, last_run, created)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    name             = excluded.name,
                    workspace        = excluded.workspace,
                    prompt           = excluded.prompt,
                    trigger          = excluded.trigger,
                    interval_seconds = excluded.interval_seconds,
                    enabled          = excluded.enabled
                """,
                (
                    job_id,
                    name,
                    workspace,
                    prompt,
                    trigger,
                    interval_seconds,
                    1 if enabled else 0,
                    time.time(),
                ),
            )
            db.commit()
        finally:
            db.close()
        return self.get_job(job_id)

    def get_job(self, job_id: str) -> dict | None:
        db = self._get_db()
        try:
            row = db.execute(
                f"SELECT {_JOB_COLUMNS} FROM scheduled_jobs WHERE job_id = ?",
                (str(job_id),),
            ).fetchone()
        finally:
            db.close()
        return self._job_to_dict(row) if row else None

    def list_jobs(self) -> list[dict]:
        db = self._get_db()
        try:
            rows = db.execute(
                f"SELECT {_JOB_COLUMNS} FROM scheduled_jobs ORDER BY created ASC"
            ).fetchall()
        finally:
            db.close()
        return [self._job_to_dict(r) for r in rows]

    def toggle_job(self, job_id: str, enabled: bool | None = None) -> dict | None:
        job = self.get_job(job_id)
        if job is None:
            return None
        new_state = (not job["enabled"]) if enabled is None else bool(enabled)
        db = self._get_db()
        try:
            db.execute(
                "UPDATE scheduled_jobs SET enabled = ? WHERE job_id = ?",
                (1 if new_state else 0, str(job_id)),
            )
            db.commit()
        finally:
            db.close()
        return self.get_job(job_id)

    def delete_job(self, job_id: str) -> bool:
        db = self._get_db()
        try:
            cur = db.execute(
                "DELETE FROM scheduled_jobs WHERE job_id = ?", (str(job_id),)
            )
            db.commit()
            return cur.rowcount > 0
        finally:
            db.close()

    # ── scheduling ─────────────────────────────────────────────────────────

    def due_jobs(self, now: float | None = None) -> list[dict]:
        """Enabled recurring jobs whose interval has elapsed."""
        now = time.time() if now is None else now
        db = self._get_db()
        try:
            rows = db.execute(
                f"""
                SELECT {_JOB_COLUMNS} FROM scheduled_jobs
                WHERE enabled = 1 AND interval_seconds > 0
                  AND (last_run = 0 OR last_run + interval_seconds <= ?)
                """,
                (now,),
            ).fetchall()
        finally:
            db.close()
        return [self._job_to_dict(r) for r in rows]

    def recent_runs(self, limit: int = 25) -> list[dict]:
        db = self._get_db()
        try:
            rows = db.execute(
                """
                SELECT run_id, job_id, trigger, started, finished, exit_code,
                       pid, log
                FROM scheduled_runs ORDER BY run_id DESC LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        finally:
            db.close()
        return [
            {
                "run_id": r[0],
                "job_id": r[1],
                "trigger": r[2],
                "started": r[3],
                "finished": r[4],
                "exit_code": r[5],
                "pid": r[6],
                "log": r[7],
            }
            for r in rows
        ]

    def get_run(self, run_id: int) -> dict | None:
        db = self._get_db()
        db.row_factory = sqlite3.Row
        try:
            row = db.execute(
                "SELECT * FROM scheduled_runs WHERE run_id = ?", (int(run_id),)
            ).fetchone()
        finally:
            db.close()
        return dict(row) if row else None

    def pending_review_runs(
        self,
        limit: int = 50,
        success_window: float = 86400.0,
        now: float | None = None,
    ) -> list[dict]:
        """Finished runs awaiting human review.

        Failed runs stay pending until acknowledged; successful runs drop out
        of the inbox after ``success_window`` seconds whether or not they are
        acknowledged.  ``reviewed_at`` (set by ``mark_run_reviewed``) clears
        both.
        """
        now = time.time() if now is None else now
        db = self._get_db()
        db.row_factory = sqlite3.Row
        try:
            rows = db.execute(
                """
                SELECT r.run_id, r.job_id, j.name, r.trigger, r.started,
                       r.finished, r.exit_code, r.pid, r.log
                  FROM scheduled_runs r
                  LEFT JOIN scheduled_jobs j ON j.job_id = r.job_id
                 WHERE r.finished IS NOT NULL
                   AND r.reviewed_at IS NULL
                   AND (r.exit_code IS NULL OR r.exit_code <> 0
                        OR r.started >= ?)
                 ORDER BY r.run_id DESC
                 LIMIT ?
                """,
                (now - success_window, int(limit)),
            ).fetchall()
        finally:
            db.close()
        return [dict(row) for row in rows]

    def mark_run_reviewed(self, run_id: int) -> bool:
        db = self._get_db()
        try:
            cursor = db.execute(
                "UPDATE scheduled_runs SET reviewed_at = ? WHERE run_id = ?",
                (time.time(), int(run_id)),
            )
            db.commit()
            return cursor.rowcount > 0
        finally:
            db.close()

    def mark_run(self, job_id: str, when: float | None = None) -> None:
        db = self._get_db()
        try:
            db.execute(
                "UPDATE scheduled_jobs SET last_run = ? WHERE job_id = ?",
                (time.time() if when is None else when, str(job_id)),
            )
            db.commit()
        finally:
            db.close()

    def _is_active(self, job_id: str) -> bool:
        with self._lock:
            proc = self._active.get(job_id)
            if proc is None:
                return False
            if proc.poll() is None:
                return True
            self._active.pop(job_id, None)
            return False

    def trigger_run(
        self,
        job_id: str,
        trigger: str | None = None,
        event_payload: dict | None = None,
    ) -> dict | None:
        """Spawn ``orchestrator.py --mode run`` for *job_id*; log the run."""
        job = self.get_job(job_id)
        if job is None:
            return None
        trigger = str(trigger or job["trigger"] or "webhook")

        prompt = job["prompt"]
        if event_payload:
            prompt += (
                "\n\nWebhook event JSON:\n"
                + json.dumps(event_payload, indent=2, default=str)[:4000]
            )

        db = self._get_db()
        try:
            cur = db.execute(
                """
                INSERT INTO scheduled_runs (job_id, trigger, started, event_payload)
                VALUES (?, ?, ?, ?)
                """,
                (
                    job_id,
                    trigger,
                    time.time(),
                    json.dumps(event_payload, default=str) if event_payload else None,
                ),
            )
            run_id = cur.lastrowid
            db.commit()
        finally:
            db.close()

        LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOG_DIR / f"{job_id}-{run_id}.log"
        cmd = [
            self.python_exe,
            str(self.orchestrator_path),
            "--mode",
            "run",
            "--workspace",
            str(job["workspace"]),
            "--prompt",
            prompt,
        ]
        cwd = (
            str(job["workspace"])
            if Path(str(job["workspace"])).is_dir()
            else str(Path(self.db_path).parent)
        )
        log_fh = open(log_path, "w", encoding="utf-8")
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
            )
        except Exception:
            log_fh.close()
            db = self._get_db()
            try:
                db.execute(
                    "UPDATE scheduled_runs SET finished = ?, exit_code = ?, log = ?"
                    " WHERE run_id = ?",
                    (time.time(), -1, str(log_path), run_id),
                )
                db.commit()
            finally:
                db.close()
            raise

        db = self._get_db()
        try:
            db.execute(
                "UPDATE scheduled_runs SET pid = ?, log = ? WHERE run_id = ?",
                (proc.pid, str(log_path), run_id),
            )
            db.commit()
        finally:
            db.close()
        self.mark_run(job_id)
        with self._lock:
            self._active[job_id] = proc
        threading.Thread(
            target=self._watch,
            args=(run_id, proc, log_fh, job_id),
            daemon=True,
        ).start()
        return {"run_id": run_id, "pid": proc.pid, "log": str(log_path)}

    def _watch(self, run_id: int, proc, log_fh, job_id: str) -> None:
        try:
            code = proc.wait()
        except Exception:
            code = None
        try:
            code = int(code)
        except (TypeError, ValueError):
            code = None
        try:
            log_fh.close()
        except Exception:
            pass
        db = self._get_db()
        try:
            db.execute(
                "UPDATE scheduled_runs SET finished = ?, exit_code = ?"
                " WHERE run_id = ?",
                (time.time(), code, run_id),
            )
            db.commit()
        finally:
            db.close()
        with self._lock:
            if self._active.get(job_id) is proc:
                self._active.pop(job_id, None)

    # ── daemon thread ──────────────────────────────────────────────────────

    def start(self) -> "JobScheduler":
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="JobScheduler", daemon=True
            )
            self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_interval):
            try:
                for job in self.due_jobs():
                    if self._is_active(job["job_id"]):
                        continue
                    self.trigger_run(job["job_id"], trigger=job["trigger"])
            except Exception as exc:  # keep the daemon alive
                print(f"[scheduler] loop error: {exc}", flush=True)


_SCHEDULER: JobScheduler | None = None
_SCHEDULER_LOCK = threading.Lock()


def get_scheduler(**kwargs) -> JobScheduler:
    """Process-wide singleton used by the proxy dashboard."""
    global _SCHEDULER
    with _SCHEDULER_LOCK:
        if _SCHEDULER is None:
            _SCHEDULER = JobScheduler(**kwargs)
    return _SCHEDULER
