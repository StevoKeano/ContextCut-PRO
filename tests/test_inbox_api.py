"""
Unit tests for the unified ``GET/POST /api/inbox`` endpoint in
qdrant_proxy_final.py: aggregation of live agent approvals, experiment
approvals, and scheduled runs awaiting review.
"""

import json
import threading
import time

import pytest

import qdrant_proxy_final as qp
import scheduler as scheduler_mod
from scheduler import JobScheduler


class FakeApprovals:
    def __init__(self):
        self.resolved = []

    def list(self, status=None, limit=50):
        if status != "pending":
            return []
        return [
            {
                "id": "ap-exp-1",
                "experiment_id": "exp-7",
                "action": "publish_content",
                "requested_at": "2026-12-04T09:00:00+00:00",
                "payload": {"slug": "launch-post"},
                "status": "pending",
            }
        ]

    def resolve(self, approval_id, *, decision, message="", resolved_by="dashboard"):
        self.resolved.append((approval_id, decision, resolved_by))
        return {"id": approval_id, "status": decision + "d"}


class FakeSupervisor:
    def __init__(self):
        self.approvals = FakeApprovals()


@pytest.fixture
def fake_supervisor(monkeypatch):
    sup = FakeSupervisor()
    monkeypatch.setattr(
        qp.DashboardHandler, "_experiment_supervisor", lambda self: sup
    )
    return sup


@pytest.fixture
def live_gate():
    gate = {
        "event": threading.Event(),
        "decisions": None,
        "created": time.time() - 30,
        "approval_id": "ap-live-1",
        "actions": [
            {"name": "shell_exec", "args": {"command": "rm -rf build"}},
            {"name": "content_write", "args": {"path": "post.md"}},
        ],
    }
    with qp._APPROVALS_LOCK:
        qp._APPROVALS["task-live"] = gate
    yield gate
    with qp._APPROVALS_LOCK:
        qp._APPROVALS.pop("task-live", None)


@pytest.fixture
def tmp_scheduler(tmp_path, monkeypatch):
    sched = JobScheduler(db_path=tmp_path / "inbox-test.db")
    monkeypatch.setattr(scheduler_mod, "get_scheduler", lambda **kwargs: sched)
    return sched


def _insert_run(sched, job_id, started, finished, exit_code, name=None):
    db = sched._get_db()
    try:
        if name is not None and not db.execute(
            "SELECT 1 FROM scheduled_jobs WHERE job_id = ?", (job_id,)
        ).fetchone():
            db.execute(
                "INSERT INTO scheduled_jobs (job_id, name, workspace, prompt, "
                "trigger, interval_seconds, enabled, last_run, created) "
                "VALUES (?, ?, '/ws', 'p', 'cron', 0, 1, ?, ?)",
                (job_id, name, started, started),
            )
        db.execute(
            "INSERT INTO scheduled_runs (job_id, trigger, started, finished, "
            "exit_code) VALUES (?, 'cron', ?, ?, ?)",
            (job_id, started, finished, exit_code),
        )
        db.commit()
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]
    finally:
        db.close()


def _json(raw):
    return json.loads(raw.split(b"\r\n\r\n", 1)[-1] if b"\r\n\r\n" in raw else raw)


class TestInboxAggregation:
    def test_aggregates_agent_experiments_and_runs(
        self, make_handler, live_gate, fake_supervisor, tmp_scheduler
    ):
        now = time.time()
        failed_run = _insert_run(
            tmp_scheduler, "job-1", now - 100, now - 40, 1, name="nightly build"
        )
        ok_run = _insert_run(tmp_scheduler, "job-2", now - 90, now - 60, 0)

        status, raw = make_handler("/api/inbox", "GET")
        data = _json(raw)
        assert status == 200
        assert data["ok"] is True
        kinds = {item["kind"] for item in data["items"]}
        assert kinds == {"agent_approval", "experiment_approval", "scheduled_run"}
        assert data["counts"] == {
            "agent_approvals": 1,
            "experiment_approvals": 1,
            "scheduled_runs": 2,
        }
        assert data["unread"] == 4
        assert data["errors"] == []

        agent = next(i for i in data["items"] if i["kind"] == "agent_approval")
        assert agent["task_id"] == "task-live"
        assert agent["approval_id"] == "ap-live-1"
        assert agent["actions"][0]["name"] == "shell_exec"
        assert "rm -rf build" in agent["actions"][0]["args_preview"]

        experiment = next(
            i for i in data["items"] if i["kind"] == "experiment_approval"
        )
        assert experiment["id"] == "ap-exp-1"
        assert experiment["action"] == "publish_content"

        runs = {i["run_id"]: i for i in data["items"] if i["kind"] == "scheduled_run"}
        assert runs[failed_run]["failed"] is True
        assert runs[failed_run]["name"] == "nightly build"
        assert runs[ok_run]["failed"] is False

    def test_answered_gates_are_not_listed(self, make_handler, live_gate,
                                           fake_supervisor, tmp_scheduler):
        live_gate["decisions"] = [{"type": "reject"}]
        live_gate["event"].set()
        data = _json(make_handler("/api/inbox", "GET")[1])
        assert not [i for i in data["items"] if i["kind"] == "agent_approval"]

    def test_old_successful_runs_drop_out_failed_persist(
        self, make_handler, tmp_scheduler, fake_supervisor
    ):
        now = time.time()
        old_ok = _insert_run(tmp_scheduler, "job-a", now - 10 * 86400, now - 10 * 86400 + 5, 0)
        old_failed = _insert_run(tmp_scheduler, "job-b", now - 10 * 86400, now - 10 * 86400 + 5, 2)
        data = _json(make_handler("/api/inbox", "GET")[1])
        run_ids = {i["run_id"] for i in data["items"] if i["kind"] == "scheduled_run"}
        assert old_failed in run_ids
        assert old_ok not in run_ids

    def test_source_failure_degrades_to_error_list(
        self, make_handler, monkeypatch, live_gate
    ):
        def boom():
            raise RuntimeError("scheduler offline")

        monkeypatch.setattr(scheduler_mod, "get_scheduler", boom)
        status, raw = make_handler("/api/inbox", "GET")
        data = _json(raw)
        assert status == 200
        assert data["ok"] is True
        assert any("scheduled runs" in e for e in data["errors"])
        assert data["counts"]["agent_approvals"] == 1


class TestInboxActions:
    def test_agent_decision_approve_sets_gate(self, make_handler, live_gate):
        status, raw = make_handler(
            "/api/inbox",
            "POST",
            json.dumps(
                {
                    "action": "agent_decision",
                    "task_id": "task-live",
                    "approval_id": "ap-live-1",
                    "decision": "approve",
                }
            ).encode(),
        )
        assert status == 200
        assert _json(raw)["ok"] is True
        assert live_gate["event"].is_set()
        assert live_gate["decisions"] == [{"type": "approve"}] * 2

    def test_agent_decision_reject_messages(self, make_handler, live_gate):
        make_handler(
            "/api/inbox",
            "POST",
            json.dumps(
                {
                    "action": "agent_decision",
                    "task_id": "task-live",
                    "approval_id": "ap-live-1",
                    "decision": "reject",
                    "message": "nope",
                }
            ).encode(),
        )
        assert all(d["type"] == "reject" and d["message"] == "nope"
                   for d in live_gate["decisions"])

    def test_agent_decision_stale_approval_id(self, make_handler, live_gate):
        status, raw = make_handler(
            "/api/inbox",
            "POST",
            json.dumps(
                {
                    "action": "agent_decision",
                    "task_id": "task-live",
                    "approval_id": "stale-id",
                    "decision": "approve",
                }
            ).encode(),
        )
        assert status == 409
        assert not live_gate["event"].is_set()

    def test_agent_decision_unknown_task(self, make_handler):
        status, raw = make_handler(
            "/api/inbox",
            "POST",
            json.dumps(
                {
                    "action": "agent_decision",
                    "task_id": "nope",
                    "decision": "approve",
                }
            ).encode(),
        )
        assert status == 404

    def test_experiment_decision_resolves(self, make_handler, fake_supervisor):
        status, raw = make_handler(
            "/api/inbox",
            "POST",
            json.dumps(
                {
                    "action": "experiment_decision",
                    "approval_id": "ap-exp-1",
                    "decision": "approve",
                }
            ).encode(),
        )
        assert status == 200
        assert _json(raw)["approval"]["status"] == "approved"
        assert fake_supervisor.approvals.resolved == [
            ("ap-exp-1", "approve", "inbox")
        ]

    def test_ack_run_clears_inbox_entry(self, make_handler, tmp_scheduler):
        now = time.time()
        run_id = _insert_run(tmp_scheduler, "job-c", now - 50, now - 10, 1)
        before = _json(make_handler("/api/inbox", "GET")[1])
        assert run_id in {
            i["run_id"] for i in before["items"] if i["kind"] == "scheduled_run"
        }
        status, raw = make_handler(
            "/api/inbox",
            "POST",
            json.dumps({"action": "ack_run", "run_id": run_id}).encode(),
        )
        assert status == 200
        after = _json(make_handler("/api/inbox", "GET")[1])
        assert not [
            i for i in after["items"]
            if i["kind"] == "scheduled_run" and i["run_id"] == run_id
        ]

    def test_ack_unknown_run_404(self, make_handler, tmp_scheduler):
        status, _ = make_handler(
            "/api/inbox",
            "POST",
            json.dumps({"action": "ack_run", "run_id": 999}).encode(),
        )
        assert status == 404

    def test_unknown_action_400(self, make_handler):
        status, raw = make_handler(
            "/api/inbox",
            "POST",
            json.dumps({"action": "frobnicate"}).encode(),
        )
        assert status == 400
        assert "unknown inbox action" in _json(raw)["error"]


class TestInboxArtifacts:
    def test_artifacts_lookup_with_report(self, make_handler, tmp_scheduler,
                                          tmp_path, monkeypatch):
        now = time.time()
        run_id = _insert_run(tmp_scheduler, "job-art", now - 200, now - 100, 0)
        artifact_root = tmp_path / "orchestrations"
        artifact_dir = artifact_root / "orch-123"
        artifact_dir.mkdir(parents=True)
        (artifact_dir / "report.md").write_text("# Final report\nAll green.",
                                                encoding="utf-8")
        (artifact_dir / "git_info.json").write_text("{}", encoding="utf-8")
        import os

        os.utime(artifact_dir, (now - 150, now - 150))
        monkeypatch.setenv("CONTEXTCUT_ORCH_ARTIFACTS_DIR", str(artifact_root))

        status, raw = make_handler(f"/api/inbox/artifacts?run_id={run_id}", "GET")
        data = _json(raw)
        assert status == 200
        assert data["run"]["run_id"] == run_id
        artifact = data["artifact"]
        assert artifact["dir"] == "orch-123"
        names = {f["name"] for f in artifact["files"]}
        assert names == {"report.md", "git_info.json"}
        assert "All green." in artifact["report_preview"]

    def test_artifacts_in_main_inbox_payload(self, make_handler, tmp_scheduler,
                                             tmp_path, monkeypatch):
        now = time.time()
        _insert_run(tmp_scheduler, "job-art2", now - 300, now - 200, 1)
        artifact_root = tmp_path / "orchestrations"
        artifact_dir = artifact_root / "orch-999"
        artifact_dir.mkdir(parents=True)
        import os

        os.utime(artifact_dir, (now - 250, now - 250))
        monkeypatch.setenv("CONTEXTCUT_ORCH_ARTIFACTS_DIR", str(artifact_root))
        data = _json(make_handler("/api/inbox", "GET")[1])
        run_item = next(i for i in data["items"] if i["kind"] == "scheduled_run")
        assert run_item["artifact"]["dir"] == "orch-999"

    def test_missing_run_id_400(self, make_handler):
        status, _ = make_handler("/api/inbox/artifacts", "GET")
        assert status == 400

    def test_unknown_run_404(self, make_handler, tmp_scheduler):
        status, _ = make_handler("/api/inbox/artifacts?run_id=4242", "GET")
        assert status == 404


class TestDashboardUi:
    def test_dashboard_has_inbox_button_and_polling(self, make_handler):
        status, raw = make_handler("/", "GET")
        assert status == 200
        html = raw.decode()
        assert "📥 Inbox" in html
        assert 'id="inboxCount"' in html
        assert "setInterval(pollInbox, 5000);" in html
        assert "/api/inbox" in html
        assert 'id="inboxModal"' in html
