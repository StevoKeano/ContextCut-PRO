import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_jepa_status_card_dom_present():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    for needle in [
        'id="jepaStatusCard"',
        'id="jepaStatusBadge"',
        'id="jepaIndexedCount"',
        'id="jepaDedupCount"',
        'id="jepaLatencyMs"',
        'id="jepaModelInfo"',
        "/api/jepa/stats",
    ]:
        assert needle in html, f"missing {needle} in index.html"


def test_jepa_status_card_js_wiring():
    js = (ROOT / "app.js").read_text(encoding="utf-8")
    for needle in [
        "/api/jepa/stats",
        "refreshJepaStats",
        "fetchJepaStats",
        "renderJepaStats",
        "jepaStatusCard",
        "jepaStatusBadge",
        "jepaIndexedCount",
        "jepaDedupCount",
        "jepaLatencyMs",
        "ccOpsInitPopovers",
        "jepaInfoTip",
    ]:
        assert needle in js, f"missing {needle} in app.js"
    # must poll on the existing dashboard cadence
    assert "setInterval(fetchJepaStats, CM_POLL_INTERVAL_MS)" in js


def test_jepa_stats_endpoint_contract_declared():
    # Endpoint must remain wired in backend; do not alter payload keys.
    src = "\n".join(f.read_text(encoding="utf-8") for f in sorted((ROOT / "qdrant_proxy_final").glob("*.py")))
    assert 'route == "/api/jepa/stats"' in src
    assert "def _handle_jepa_stats" in src
    proto = (ROOT / "jepa_protocol.py").read_text(encoding="utf-8")
    for key in ["enabled", "filtered_duplicates", "indexed_latents", "lazy_decodes_triggered", "cache_hits"]:
        assert f'"{key}"' in proto or f"'{key}'" in proto


def test_jepa_status_card_embedded_dashboard_wiring():
    # The live dashboard served on :18787 is make_dashboard() in qdrant_proxy_final.py.
    src = "\n".join(f.read_text(encoding="utf-8") for f in sorted((ROOT / "qdrant_proxy_final").glob("*.py")))
    for needle in [
        'id="jepaStatusCard"',
        'id="jepaStatusBadge"',
        'id="jepaIndexedCount"',
        'id="jepaDedupCount"',
        'id="jepaLatencyMs"',
        "/api/jepa/stats",
        "fetchJepaStats",
        "renderJepaStats",
        "setInterval(fetchJepaStats, 5000)",
    ]:
        assert needle in src, f"missing {needle} in qdrant_proxy_final.py dashboard"


def test_app_js_syntax():
    r = subprocess.run(
        ["node", "--check", str(ROOT / "app.js")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, f"node --check app.js failed:\n{r.stdout}\n{r.stderr}"
