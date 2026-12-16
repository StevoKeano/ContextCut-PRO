import hashlib
import json
import sqlite3

import pytest

import proactive_daemon as pd


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "watches.db"


def test_watch_crud(db_path):
    watch = pd.create_watch(
        {
            "name": "docs",
            "watch_type": "url_diff",
            "target": "https://example.com/index.html",
            "interval_sec": 300,
        },
        path=db_path,
    )
    assert watch["name"] == "docs"
    watches = pd.list_watches(path=db_path)
    assert len(watches) == 1
    assert pd.delete_watch(watch["id"], path=db_path) is True
    assert pd.list_watches(path=db_path) == []


def test_watch_rejects_unknown_type(db_path):
    with pytest.raises(ValueError):
        pd.create_watch({"name": "x", "watch_type": "bogus", "target": "x"}, path=db_path)


def test_tick_baseline_then_change_creates_alert(db_path, monkeypatch):
    watch = pd.create_watch(
        {"name": "feed", "watch_type": "rss", "target": "https://example.com/rss"},
        path=db_path,
    )
    monkeypatch.setattr(pd, "_fetch_text", lambda target: "<rss>one</rss>")
    daemon = pd.ProactiveWatcherDaemon(db_path=db_path, poll_interval=60, enabled=True)

    assert daemon.tick(now=1000) == []
    monkeypatch.setattr(pd, "_fetch_text", lambda target: "<rss>two</rss>")
    alerts = daemon.tick(now=2000)

    assert len(alerts) == 1
    assert alerts[0]["watch_id"] == watch["id"]
    assert "feed" in alerts[0]["title"]
    rows = pd.list_alerts(path=db_path)
    assert len(rows) == 1
    assert rows[0]["read"] == 0


def test_tick_uses_sha256_hash(db_path, monkeypatch):
    pd.create_watch(
        {"name": "health", "watch_type": "health_check", "target": "https://example.com/health"},
        path=db_path,
    )
    content = '{"ok":true}'
    monkeypatch.setattr(pd, "_fetch_text", lambda target: content)
    daemon = pd.ProactiveWatcherDaemon(db_path=db_path, poll_interval=60, enabled=True)
    daemon.tick(now=400)

    conn = sqlite3.connect(str(db_path))
    try:
        stored = conn.execute("SELECT last_hash FROM proactive_watches").fetchone()[0]
    finally:
        conn.close()
    assert stored == hashlib.sha256(content.encode("utf-8")).hexdigest()


def test_alert_indexes_into_context_mode(db_path, monkeypatch):
    pd.create_watch(
        {"name": "site", "watch_type": "url_diff", "target": "https://example.com"},
        path=db_path,
    )
    indexed = []
    monkeypatch.setattr(pd, "_index_alert", lambda alert: indexed.append(alert))
    monkeypatch.setattr(pd, "_fetch_text", lambda target: "a")
    daemon = pd.ProactiveWatcherDaemon(db_path=db_path, poll_interval=60, enabled=True)
    daemon.tick(now=1)
    monkeypatch.setattr(pd, "_fetch_text", lambda target: "b")
    alerts = daemon.tick(now=2)
    assert indexed == alerts


def test_webhook_payload_shape(db_path, monkeypatch):
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        captured["data"] = json.loads(req.data.decode("utf-8"))
        captured["method"] = req.get_method()
        return FakeResponse()

    monkeypatch.setenv("CONTEXTCUT_ALERT_WEBHOOK_URL", "https://hooks.example.com/cc")
    monkeypatch.setattr(pd.urllib.request, "urlopen", fake_urlopen)
    pd._post_webhook(
        {
            "title": "changed",
            "body": "new content",
            "priority": "normal",
            "source": "url_diff:x",
            "timestamp": 123,
        }
    )
    assert captured["method"] == "POST"
    assert captured["data"]["title"] == "changed"
    assert captured["data"]["message"] == "new content"
    assert captured["data"]["body"] == "new content"


def test_deterministic_summary_fallback():
    summary = pd._summarize_delta("site", "url_diff", "a" * 12, "b" * 12, "line one\nline two")
    assert "site" in summary
    assert "line one" in summary


def test_dashboard_watch_and_alert_routes(make_handler, monkeypatch, db_path):
    monkeypatch.setenv("CONTEXTCUT_WATCH_DB", str(db_path))
    status, raw = make_handler(
        "/api/watches",
        "POST",
        json.dumps(
            {
                "name": "repo",
                "watch_type": "git_status",
                "target": "/tmp/repo",
                "interval_sec": 60,
            }
        ).encode(),
    )
    assert status == 200
    created = json.loads(raw.split(b"\r\n\r\n", 1)[-1])["watch"]

    status, raw = make_handler("/api/watches", "GET")
    assert status == 200
    assert json.loads(raw.split(b"\r\n\r\n", 1)[-1])["watches"][0]["id"] == created["id"]

    status, raw = make_handler(f"/api/watches/{created['id']}", "DELETE")
    assert status == 200

    status, raw = make_handler("/api/alerts", "GET")
    assert status == 200
    payload = json.loads(raw.split(b"\r\n\r\n", 1)[-1])
    assert payload["alerts"] == []
    assert payload["unread"] == 0


def test_async_daemon_schedules_tick(db_path, monkeypatch):
    import asyncio

    calls = []
    daemon = pd.ProactiveWatcherDaemon(db_path=db_path, poll_interval=0.01, enabled=True)
    monkeypatch.setattr(daemon, "tick", lambda: calls.append(1))

    async def run():
        task = asyncio.create_task(daemon.start_async())
        await asyncio.sleep(0.05)
        daemon.stop()
        await asyncio.sleep(0.02)
        task.cancel()

    asyncio.run(run())
    assert calls
