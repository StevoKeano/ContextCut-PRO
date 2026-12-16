import email.message

import pytest

import qdrant_proxy_final as qp


@pytest.fixture
def router(monkeypatch):
    monkeypatch.setattr(qp, "FAST_ROUTER_ENABLED", True)
    monkeypatch.setattr(qp, "FAST_MODEL", "small:1b")
    monkeypatch.setattr(qp, "FAST_MAX_TOKENS", 1200)
    monkeypatch.setattr(qp, "_selected_model", "big:14b")
    monkeypatch.setattr(qp, "DEFAULT_MODEL", "big:14b")
    monkeypatch.setattr(qp, "_estimate_prompt_tokens", lambda body: 100)
    yield qp


def test_lightweight_turn_routes_to_fast_model(router):
    model, reason = router.select_routed_model(
        {"model": "big:14b", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert model == "small:1b"
    assert reason.startswith("fast:lightweight")


def test_deep_keywords_stay_on_requested_model(router):
    model, reason = router.select_routed_model(
        {
            "model": "big:14b",
            "messages": [{"role": "user", "content": "refactor this module"}],
        }
    )
    assert model == "big:14b"
    assert reason.startswith("deep:")


def test_tool_result_turn_routes_to_fast_model(router):
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(router, "_estimate_prompt_tokens", lambda body: 9000)
    try:
        model, reason = router.select_routed_model(
            {
                "model": "big:14b",
                "messages": [
                    {"role": "user", "content": "run tests"},
                    {"role": "tool", "content": "x" * 20000},
                ],
            }
        )
        assert model == "small:1b"
        assert "last_role=tool" in reason
    finally:
        monkeypatch.undo()


def test_model_lock_header_bypasses_routing(router):
    headers = email.message.Message()
    headers["X-ContextCut-Model-Lock"] = "true"
    model, reason = router.select_routed_model(
        {"model": "big:14b", "messages": [{"role": "user", "content": "hi"}]},
        headers,
    )
    assert model == "big:14b"
    assert reason == "locked_header"


def test_explicit_non_default_model_bypasses_routing(router):
    model, reason = router.select_routed_model(
        {"model": "custom:32b", "messages": [{"role": "user", "content": "hi"}]}
    )
    assert model == "custom:32b"
    assert reason == "explicit_model_override"


def test_auto_selects_smallest_ollama_model(monkeypatch):
    monkeypatch.setattr(qp, "FAST_ROUTER_ENABLED", True)
    monkeypatch.setattr(qp, "FAST_MODEL", "")
    monkeypatch.setattr(qp, "_selected_model", "big:14b")
    monkeypatch.setattr(qp, "DEFAULT_MODEL", "big:14b")
    monkeypatch.setattr(qp, "_provider_name", "Ollama")
    monkeypatch.setattr(qp, "get_current_upstream", lambda: "http://127.0.0.1:11434")
    monkeypatch.setattr(qp, "_pick_smallest_ollama_model", lambda upstream: "tiny:1b")
    monkeypatch.setattr(qp, "_estimate_prompt_tokens", lambda body: 100)
    model, reason = qp.select_routed_model(
        {"model": "big:14b", "messages": [{"role": "user", "content": "hello"}]}
    )
    assert model == "tiny:1b"
    assert reason.startswith("fast:lightweight")


def test_route_counters_in_context_mode_stats(monkeypatch, make_handler):
    monkeypatch.setattr(qp, "_ROUTE_STATS", {
        "fast_routed": 3,
        "deep_routed": 2,
        "last_route_reason": "fast:lightweight(tokens=10,last_role=user)",
    })
    status, raw = make_handler("/api/context-mode/stats", "GET")
    payload = __import__("json").loads(raw.split(b"\r\n\r\n", 1)[-1])
    assert status == 200
    assert payload["fast_routed"] == 3
    assert payload["deep_routed"] == 2
    assert "fast:lightweight" in payload["last_route_reason"]
