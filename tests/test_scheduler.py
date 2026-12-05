"""
Unit tests for scheduler.py: job persistence, interval triggering, and
webhook secret validation. ``subprocess.Popen`` is mocked so no real
``orchestrator.py`` runs are spawned.
"""

import json
import subprocess
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

import scheduler
from scheduler import JobScheduler, webhook_secret_ok


def _json(raw):
    """Decode a make_handler response body (strips HTTP headers)."""
    return json.loads(raw.split(b"\r\n\r\n", 1)[-1] if b"\r\n\r\n" in raw else raw)


@pytest.fixture
def sched(tmp_path, monkeypatch):
    monkeypatch.setattr(scheduler, "LOG_DIR", tmp_path / "logs")
    s = JobScheduler(
        db_path=tmp_path / "jobs.db",
        orchestrator_path=tmp_path / "orchestrator.py",
        poll_interval=1.0,
    )
    yield s
    s.stop()


@pytest.fixture
def mock_popen():
    with patch("scheduler.subprocess.Popen") as m:
        m.return_value = MagicMock(pid=4321)
        m.return_value.poll.return_value = None
        yield m


class TestJobPersistence:
    def test_upsert_returns_full_job(self, sched):
        job = sched.upsert_job(
            "nightly", "Nightly build", "/srv/app", "run the tests",
            interval_seconds=3600,
        )
        assert job["job_id"] == "nightly"
        assert job["name"] == "Nightly build"
        assert job["workspace"] == "/srv/app"
        assert job["prompt"] == "run the tests"
        assert job["interval_seconds"] == 3600
        assert job["enabled"] is True
        assert job["last_run"] == 0
        assert job["trigger"] == "cron"

    def test_job_survives_new_scheduler_instance(self, sched, tmp_path):
        sched.upsert_job(
            "keepme", "Keep", "/srv", "p", interval_seconds=120, trigger="ci_failure"
        )
        sched.mark_run("keepme", 123.0)
        reopened = JobScheduler(db_path=tmp_path / "jobs.db")
        job = reopened.get_job("keepme")
        assert job is not None
        assert job["name"] == "Keep"
        assert job["trigger"] == "ci_failure"
        assert job["last_run"] == 123.0

    def test_upsert_updates_but_keeps_last_run(self, sched):
        sched.upsert_job("j", "v1", "/srv", "p", interval_seconds=10)
        sched.mark_run("j", 999.0)
        updated = sched.upsert_job("j", "v2", "/srv2", "p2", interval_seconds=20)
        assert updated["name"] == "v2"
        assert updated["last_run"] == 999.0

    def test_toggle_flips_and_explicit_state(self, sched):
        sched.upsert_job("t", "T", "/srv", "p", interval_seconds=60)
        assert sched.toggle_job("t")["enabled"] is False
        assert sched.toggle_job("t")["enabled"] is True
        assert sched.toggle_job("t", enabled=False)["enabled"] is False

    def test_toggle_unknown_job_returns_none(self, sched):
        assert sched.toggle_job("nope") is None

    def test_delete_job(self, sched):
        sched.upsert_job("d", "D", "/srv", "p")
        assert sched.delete_job("d") is True
        assert sched.get_job("d") is None
        assert sched.delete_job("d") is False

    @pytest.mark.parametrize(
        "kwargs, fragment",
        [
            ({"name": ""}, "name"),
            ({"workspace": ""}, "workspace"),
            ({"prompt": ""}, "prompt"),
            ({"trigger": "email"}, "trigger"),
            ({"interval_seconds": -5}, "interval_seconds"),
            ({"interval_seconds": "abc"}, "interval_seconds"),
        ],
    )
    def test_validation_errors(self, sched, kwargs, fragment):
        base = dict(
            job_id="v", name="V", workspace="/srv", prompt="p", interval_seconds=60
        )
        base.update(kwargs)
        with pytest.raises(ValueError) as exc:
            sched.upsert_job(**base)
        assert fragment in str(exc.value)

    def test_empty_job_id_rejected(self, sched):
        with pytest.raises(ValueError):
            sched.upsert_job("  ", "N", "/srv", "p")


class TestIntervalTriggering:
    def test_due_only_enabled_recurring(self, sched):
        sched.upsert_job("cron1", "C", "/srv", "p", interval_seconds=60)
        sched.upsert_job("webhook1", "W", "/srv", "p", interval_seconds=0,
                         trigger="github_issue")
        sched.upsert_job("off", "O", "/srv", "p", interval_seconds=60, enabled=False)
        due = {j["job_id"] for j in sched.due_jobs()}
        assert due == {"cron1"}

    def test_trigger_run_spawns_orchestrator(self, sched, mock_popen):
        sched.upsert_job("nightly", "N", "/srv/app", "fix the flaky test",
                         interval_seconds=3600)
        result = sched.trigger_run("nightly")
        assert result is not None and result["run_id"] >= 1
        assert mock_popen.call_count == 1
        cmd = mock_popen.call_args[0][0]
        assert cmd[0] == sched.python_exe
        assert cmd[1] == str(sched.orchestrator_path)
        assert cmd[2:4] == ["--mode", "run"]
        assert cmd[4:6] == ["--workspace", "/srv/app"]
        assert cmd[6:8] == ["--prompt", "fix the flaky test"]
        assert any(c not in cmd for c in (";", "&&"))
        assert mock_popen.call_args[1]["stdout"] is not subprocess.PIPE

    def test_trigger_run_unknown_job(self, sched, mock_popen):
        assert sched.trigger_run("ghost") is None
        mock_popen.assert_not_called()

    def test_run_logged_with_pid_and_last_run_updated(self, sched, mock_popen):
        sched.upsert_job("nightly", "N", "/srv", "p", interval_seconds=3600)
        before = time.time()
        sched.trigger_run("nightly", trigger="cron")
        runs = sched.recent_runs()
        assert len(runs) == 1
        assert runs[0]["job_id"] == "nightly"
        assert runs[0]["trigger"] == "cron"
        assert runs[0]["pid"] == 4321
        assert runs[0]["started"] >= before
        job = sched.get_job("nightly")
        assert job["last_run"] >= before

    def test_not_due_again_until_interval_elapses(self, sched, mock_popen):
        sched.upsert_job("fast", "F", "/srv", "p", interval_seconds=30)
        assert any(j["job_id"] == "fast" for j in sched.due_jobs())
        sched.trigger_run("fast")
        assert not any(j["job_id"] == "fast" for j in sched.due_jobs())
        sched.mark_run("fast", time.time() - 45)
        assert any(j["job_id"] == "fast" for j in sched.due_jobs())

    def test_event_payload_appended_to_prompt(self, sched, mock_popen):
        sched.upsert_job("ci", "CI", "/srv", "investigate", interval_seconds=0,
                         trigger="ci_failure")
        sched.trigger_run("ci", event_payload={"build": 42, "status": "failed"})
        cmd = mock_popen.call_args[0][0]
        prompt = cmd[cmd.index("--prompt") + 1]
        assert prompt.startswith("investigate")
        assert "Webhook event JSON:" in prompt
        assert '"build": 42' in prompt
        run = sched.recent_runs()[0]
        assert run["trigger"] == "ci_failure"

    def test_active_job_not_double_spawned(self, sched, mock_popen):
        gate = threading.Event()
        mock_popen.return_value.wait.side_effect = lambda: gate.wait(5)
        sched.upsert_job("slow", "S", "/srv", "p", interval_seconds=1)
        sched.trigger_run("slow")
        assert sched._is_active("slow") is True
        sched.mark_run("slow", time.time() - 60)
        assert sched._is_active("slow") is True
        mock_popen.return_value.poll.return_value = 0
        assert sched._is_active("slow") is False
        gate.set()

    def test_daemon_thread_triggers_due_job(self, sched, mock_popen):
        sched.upsert_job("auto", "Auto", "/srv", "do it", interval_seconds=60)
        sched.upsert_job("webonly", "Web", "/srv", "never", interval_seconds=0,
                         trigger="github_issue")
        sched.start()
        deadline = time.time() + 8
        while time.time() < deadline and not sched.recent_runs():
            time.sleep(0.2)
        runs = sched.recent_runs()
        assert runs, "daemon thread did not trigger the due job"
        assert {r["job_id"] for r in runs} == {"auto"}


class TestWebhookSecret:
    def test_no_secret_configured_accepts_everything(self, monkeypatch):
        monkeypatch.delenv("CONTEXTCUT_WEBHOOK_SECRET", raising=False)
        assert webhook_secret_ok("") is True
        assert webhook_secret_ok(None) is True
        assert webhook_secret_ok("whatever") is True

    def test_secret_required_when_configured(self, monkeypatch):
        monkeypatch.setenv("CONTEXTCUT_WEBHOOK_SECRET", "s3cret")
        assert webhook_secret_ok("s3cret") is True
        assert webhook_secret_ok("wrong") is False
        assert webhook_secret_ok("") is False
        assert webhook_secret_ok(None) is False

    def test_explicit_secret_argument(self):
        assert webhook_secret_ok("tok", secret="tok") is True
        assert webhook_secret_ok("tok", secret="other") is False


def _patched_sched(tmp_path, monkeypatch):
    s = JobScheduler(db_path=tmp_path / "sched-api.db")
    monkeypatch.setattr(scheduler, "_SCHEDULER", s)
    monkeypatch.setattr(scheduler, "LOG_DIR", tmp_path / "logs")
    return s


class TestDashboardEndpoints:
    def test_get_schedules_lists_jobs_and_runs(self, make_handler, tmp_path,
                                               monkeypatch):
        s = _patched_sched(tmp_path, monkeypatch)
        s.upsert_job("nightly", "N", "/srv", "p", interval_seconds=3600)
        status, raw = make_handler("/api/schedules", "GET")
        payload = _json(raw)
        assert status == 200
        assert payload["jobs"][0]["job_id"] == "nightly"
        assert payload["runs"] == []

    def test_post_create_then_get(self, make_handler, tmp_path, monkeypatch):
        s = _patched_sched(tmp_path, monkeypatch)
        body = json.dumps({
            "job_id": "j1", "name": "One", "workspace": "/srv",
            "prompt": "hello", "interval_seconds": 60,
            "trigger": "github_issue",
        }).encode()
        status, raw = make_handler("/api/schedules", "POST", body)
        payload = _json(raw)
        assert status == 200 and payload["ok"] is True
        assert payload["job"]["trigger"] == "github_issue"
        assert s.get_job("j1")["name"] == "One"

    def test_post_toggle(self, make_handler, tmp_path, monkeypatch):
        s = _patched_sched(tmp_path, monkeypatch)
        s.upsert_job("j1", "One", "/srv", "hello", interval_seconds=60)
        status, raw = make_handler(
            "/api/schedules", "POST",
            json.dumps({"action": "toggle", "job_id": "j1"}).encode(),
        )
        assert status == 200
        assert _json(raw)["job"]["enabled"] is False
        status, raw = make_handler(
            "/api/schedules", "POST",
            json.dumps({"action": "toggle", "job_id": "ghost"}).encode(),
        )
        assert status == 404

    def test_post_create_invalid_returns_400(self, make_handler, tmp_path,
                                             monkeypatch):
        _patched_sched(tmp_path, monkeypatch)
        body = json.dumps({"job_id": "bad", "name": "B", "workspace": "/srv",
                           "prompt": "", "interval_seconds": 60}).encode()
        status, raw = make_handler("/api/schedules", "POST", body)
        assert status == 400
        assert "prompt" in _json(raw)["error"]

    def test_webhook_trigger_missing_secret_rejected(self, make_handler,
                                                     tmp_path, monkeypatch):
        _patched_sched(tmp_path, monkeypatch)
        monkeypatch.setenv("CONTEXTCUT_WEBHOOK_SECRET", "s3cret")
        body = json.dumps({"job_id": "j1", "event_payload": {"a": 1}}).encode()
        status, raw = make_handler("/api/webhooks/trigger", "POST", body)
        assert status == 401
        assert "webhook secret" in _json(raw)["error"]

    def test_webhook_trigger_valid_secret_in_body_runs_job(
        self, make_handler, tmp_path, monkeypatch, mock_popen
    ):
        s = _patched_sched(tmp_path, monkeypatch)
        monkeypatch.setenv("CONTEXTCUT_WEBHOOK_SECRET", "s3cret")
        s.upsert_job("ci", "CI", "/srv", "fix", interval_seconds=0,
                     trigger="ci_failure")
        body = json.dumps({
            "secret": "s3cret",
            "job_id": "ci",
            "event_payload": {"build": 7},
        }).encode()
        status, raw = make_handler("/api/webhooks/trigger", "POST", body)
        payload = _json(raw)
        assert status == 200 and payload["ok"] is True
        assert payload["run"]["run_id"] >= 1
        assert mock_popen.call_count == 1
        assert s.recent_runs()[0]["job_id"] == "ci"

    def test_webhook_trigger_unknown_job_404(self, make_handler, tmp_path,
                                             monkeypatch, mock_popen):
        monkeypatch.delenv("CONTEXTCUT_WEBHOOK_SECRET", raising=False)
        _patched_sched(tmp_path, monkeypatch)
        body = json.dumps({"job_id": "ghost"}).encode()
        status, raw = make_handler("/api/webhooks/trigger", "POST", body)
        assert status == 404
        mock_popen.assert_not_called()
