"""Regression tests for KaTeX rendering and stray font-tag sanitization."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

MATH_SNIPPET = (
    r'<font color="red">$\Phi_n(x)$ and '
    r'$$\Phi_n(x) = \prod_{\gcd(k,n)=1} (x - \zeta^k)$$</font>'
)


def _extract(html: str, start: str, end: str) -> str:
    begin = html.index(start)
    finish = html.index(end, begin)
    return html[begin:finish]


def _run_render_harness(html: str) -> dict:
    pro_js = _extract(html, "function esc(s) {", "function protectCodeFences(")
    pro_js += _extract(html, "function linkCitations(text) {", "function appendMsg(")

    harness = r"""
const window = {
  renderMathInElement(el, opts) {
    globalThis.__opts = opts;
    el.innerHTML = el.innerHTML
      .replace(/\$\$([\s\S]*?)\$\$/g, (m, tex) => '<span class="katex display">' + tex + '</span>')
      .replace(/\$([^$]+)\$/g, (m, tex) => '<span class="katex inline">' + tex + '</span>');
  }
};
globalThis.fetch = () => Promise.reject(new Error('offline'));
__PRO_JS__
const raw = __RAW__;
const el = {innerHTML: ''};
setAssistantHtml(el, raw, false);
const streamed = el.innerHTML;
setAssistantHtml(el, raw, true);
const final = el.innerHTML;
const opts = globalThis.__opts;
if (!opts || opts.throwOnError !== false) throw new Error('throwOnError not false');
const flags = opts.delimiters.map(d => d.display).join(',');
if (flags !== 'true,false,true,false') throw new Error('bad display flags: ' + flags);
const sides = opts.delimiters.map(d => d.left + '|' + d.right).join(';');
if (sides !== '$$|$$;$|$;\\[|\\];\\(|\\)') throw new Error('bad delimiters: ' + sides);
if (/<\/?font\b/i.test(final) || /&lt;\/?font\b/i.test(final)) throw new Error('font tag leaked');
if (final.includes('CTXMATHPLACEHOLDER')) throw new Error('math placeholder leaked');
if (!final.includes('<span class="katex inline">')) throw new Error('inline math not rendered');
if (!final.includes('<span class="katex display">')) throw new Error('display math not rendered');
if (final.includes('<em>')) throw new Error('underscore converted to emphasis');
console.log(JSON.stringify({streamed, final, delimiters: opts.delimiters}));
"""
    harness = harness.replace("__PRO_JS__", pro_js).replace(
        "__RAW__", json.dumps(MATH_SNIPPET)
    )
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available")
    result = subprocess.run(
        [node, "-e", harness], capture_output=True, text=True, timeout=20
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def test_dashboard_loads_katex_assets(make_handler):
    status, raw = make_handler("/", "GET")
    assert status == 200
    html = raw.decode("utf-8", errors="replace")
    assert "katex@0.16.9/dist/katex.min.css" in html
    assert "katex@0.16.9/dist/katex.min.js" in html
    assert "katex@0.16.9/dist/contrib/auto-render.min.js" in html
    assert "Content-Security-Policy" not in html
    for call in (
        "setAssistantHtml(bubble, fullText, false);",
        "setAssistantHtml(bubble, fullText, true);",
        "renderMathInBubble(bubble);",
    ):
        assert call in html


def test_free_dashboard_loads_katex_assets():
    source = (ROOT / "cc-free.py").read_text(encoding="utf-8")
    html = source.split('DASHBOARD_HTML = r"""', 1)[1].split('"""', 1)[0]
    assert "katex@0.16.9/dist/katex.min.css" in html
    assert "katex@0.16.9/dist/katex.min.js" in html
    assert "katex@0.16.9/dist/contrib/auto-render.min.js" in html
    assert "renderMathInBubble(msgEl)" in html
    assert "renderMathInBubble(d)" in html


def test_python_pipeline_strips_font_tags_but_keeps_latex():
    import qdrant_proxy_final as qpf

    assert qpf._strip_font_tags(MATH_SNIPPET) == MATH_SNIPPET.replace(
        '<font color="red">', ""
    ).replace("</font>", "")
    cleaned = qpf._clean_font_tags({"token": MATH_SNIPPET, "n": 3})
    assert cleaned["n"] == 3
    assert "<font" not in cleaned["token"]
    assert r"\gcd(k,n)=1" in cleaned["token"]


@pytest.mark.skipif(not shutil.which("node"), reason="node not available")
def test_streamed_and_final_render_preserve_math_and_strip_font_tags(make_handler):
    status, raw = make_handler("/", "GET")
    assert status == 200
    result = _run_render_harness(raw.decode("utf-8", errors="replace"))
    assert "<em>" not in result["streamed"]
    assert "<font" not in result["streamed"]
    assert r"\prod_{\gcd(k,n)=1}" in result["final"]
