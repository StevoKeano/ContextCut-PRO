import os

import pytest

import context_mode_store as cms
from context_mode_store import ContextModeStore


@pytest.fixture
def store(tmp_path):
    db_path = tmp_path / "prefs.db"
    store = ContextModeStore("pref-user", db_path=str(db_path))
    yield store, db_path
    store.close()


def test_extract_and_store_preferences(store):
    s, _ = store
    found = s.extract_and_store_preferences(
        "Always use pytest for tests. Never use curl here. Prefer small functions."
    )
    rules = {item["rule_text"].lower() for item in found}
    assert any(rule.startswith("always use pytest") for rule in rules)
    assert any(rule.startswith("never use curl") for rule in rules)
    assert any(rule.startswith("prefer small functions") for rule in rules)


def test_preferences_are_deduplicated_and_hit_counted(store):
    s, _ = store
    text = "Always use pytest for tests."
    first = s.extract_and_store_preferences(text)
    second = s.extract_and_store_preferences(text)
    assert len(first) == 1
    assert len(second) == 1
    prefs = s.list_preferences()
    assert len(prefs) == 1
    assert prefs[0]["hit_count"] == 2


def test_use_instead_of_rule(store):
    s, _ = store
    found = s.extract_and_store_preferences("Use sqlite instead of postgres locally.")
    assert any("instead of postgres" in item["rule_text"] for item in found)


def test_get_relevant_preferences_ranks_overlap(store):
    s, _ = store
    s.extract_and_store_preferences("Always use pytest for tests.")
    s.extract_and_store_preferences("Never use curl.")
    relevant = s.get_relevant_preferences("please use pytest", limit=5)
    assert relevant
    assert "pytest" in relevant[0].lower()


def test_list_and_delete_preferences(store):
    s, _ = store
    created = s.extract_and_store_preferences("Always use pytest for tests.")
    pref_id = created[0]["id"]
    assert s.delete_preference(pref_id) is True
    assert s.list_preferences() == []


def test_build_prompt_recall_injects_preferences(store, monkeypatch):
    s, db_path = store
    s.extract_and_store_preferences("Always use pytest for tests.")
    monkeypatch.setenv("CONTEXTCUT_PREF_MEMORY_ENABLED", "true")
    recall = cms.build_prompt_recall(
        "pref-user",
        "please use pytest",
        db_path=str(db_path),
    )
    assert "<user_preferences>" in recall
    assert "Always use pytest" in recall


def test_build_prompt_recall_respects_disabled_flag(store, monkeypatch):
    s, db_path = store
    s.extract_and_store_preferences("Always use pytest for tests.")
    monkeypatch.setenv("CONTEXTCUT_PREF_MEMORY_ENABLED", "0")
    recall = cms.build_prompt_recall(
        "pref-user",
        "please use pytest",
        db_path=str(db_path),
    )
    assert "<user_preferences>" not in recall


def test_preference_endpoints(make_handler, monkeypatch, tmp_path):
    import qdrant_proxy_final as qp

    monkeypatch.setenv("CONTEXTCUT_CM_DIR", str(tmp_path))
    db_path = cms.db_path_for("default")
    with ContextModeStore("default", db_path=str(db_path)) as s:
        created = s.extract_and_store_preferences("Always use pytest for tests.")

    status, raw = make_handler("/api/preferences", "GET")
    assert status == 200
    import json

    payload = json.loads(raw.split(b"\r\n\r\n", 1)[-1])
    assert any(p["id"] == created[0]["id"] for p in payload["preferences"])

    status, raw = make_handler(f"/api/preferences/{created[0]['id']}", "DELETE")
    assert status == 200
    assert json.loads(raw.split(b"\r\n\r\n", 1)[-1])["ok"] is True
