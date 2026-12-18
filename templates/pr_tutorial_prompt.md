# PR / Commit Standalone HTML Tutorial Factory (v1.1 — Direct Builder SOP)

## 1. Purpose & Execution Mode

You are a 10x staff software engineer, technical educator, and computational visualization developer.
Turn the git change below into a **self-contained, single-page interactive HTML tutorial** stored in `docs/<YYYY-MM-DD>-<short-slug>.html`, update `docs/index.html` newest-first **non-destructively**, verify cleanly, and commit/push to git.

**Inputs**
- **Repo:** `{{REPO_NAME}}`
- **Change Range:** `{{COMMIT_SHA_OR_PR_RANGE}}`
- **Output Filename:** `{{TARGET_HTML}}` (format: `<YYYY-MM-DD>-<short-slug>.html`)
- **Commit/PR Context File:** `/tmp/pr_context_{{SLUG}}.md` (attached/pasted below — contains real `git log`, `git diff --stat`, `git diff`, and surrounding code context)

**Execution Mode (Mandatory — Do NOT Violate)**
- Run in **Chat mode** (no `orchestrator.py`, no `orch_manager.py`, no `coding_agent.py`, no `read_file` tool loops).
- Emit **only** in one response:
  1. `/tmp/build_pr_{{SLUG}}.py` — a single self-contained streaming Python builder, sanitizer, verifier, `docs/index.html` updater, and optional git publisher.
  2. `/tmp/watch_pr_{{SLUG}}.sh` — optional monitoring wrapper (avoid double `| tee`).
  3. Copy-paste `tmux` launch + live monitoring commands.
- Do **not** regenerate the full HTML shell from scratch if `/home/steve/keanapps/template_shell.html` or a verified baseline shell with `/* === UI CONTROLLER === */` exists; reuse it and update `<title>`, `<h1>`, and subtitle/meta tags. If generating a fallback baseline shell inside the builder (only when no local template exists), obey every shell rule below.

---

## 2. Pedagogical Structure (Exact 6-Module Reading Order)

Generate the tutorial as sequential `modules.push({...});` entries inside one standalone HTML file in this exact comprehension order:

1. **`background` — 1. System Background (The World Before)**
   - Architecture diagram (2D `chartEl` canvas or clean SVG/3D topology) showing how affected modules interacted *before* this commit.
   - Concrete symptom, bottleneck, or missing capability that motivated the change.
2. **`intuition` — 2. Intuition (Goal & Trade-Offs)**
   - One-paragraph mental model ("if you remember only one sentence...").
   - Trade-offs: why *this* design beat 1–2 obvious alternatives.
   - Interactive 2D/3D comparison toggle (**Before** vs. **After** behavior).
3. **`visual_lab` — 3. Interactive Visual Lab (3D + 2D Slider HUD when appropriate)**
   - **Use Three.js 3D + `OrbitControls` + 2D overlay HUD sliders/toggles** whenever the change involves pipelines, concurrency/parallel worktrees, DAGs, state machines, checkpoint timelines, chunking windows, vector embeddings, or numeric thresholds/escalation tiers.
   - Include `Reset`, `Before`, and `After` presets, live numeric readouts via `setHud(title, eqTex, rows)`, and a synchronized 2D analytical/timeline plot on `chartEl`.
   - Only skip 3D if 3D would feel purely decorative—in that case build a tactile 2D interactive simulator/scrubber on `chartEl` (keeping the Three.js shell intact).
4. **`walkthrough` — 4. Show Me the Code (Literate Code Diffs in the Right Order)**
   - **Literate Code Diffs (Interleaved Reading Flow):** Do **not** dump raw diffs disconnected from explanation. Weave real verbatim diff hunks directly into the narrative so the reader moves smoothly through:
     `Pre-File Briefing` → `Lead-in Prose` → `Real Verbatim Hunk (Diff / Clean Final toggle)` → `Explanation Prose` → `Interactive Spaced-Repetition Micro-Quiz`.
   - **Give Me Prose (Not Bullet Dumps):** Write clear, flowing, human narrative prose—like a seasoned staff engineer walking a teammate through the PR over coffee. Explain *why* the code exists, what invariants it maintains, what subtle trap it avoids, and how state/data flows from the previous chunk to the next. Use short tables or lists only for dense reference lookups, never as a substitute for prose.
   - **Explain It in the Right Order:** Order files and hunks strictly by **mental-model dependency** (data structures & foundations → core mechanism → CLI/wiring → error handling, rollback & fallbacks → tests), **never** alphabetically or in raw `git diff` order. Open every hunk with a sentence stating why we are reading this piece *now*.
   - **Tell Me Before Each File What's Going On:** Before the first hunk of **every** modified or added file, render a dedicated **Pre-File Briefing** prose block (no skipping small files) covering:
     1. What role this file plays in the repository as a whole.
     2. What this commit changes inside it at a high level.
     3. How it connects to the file we just read and the file coming next.
     4. The single most important invariant, contract, or footgun to keep in mind while reading its hunks.
   - **Verbatim Diff Safety:** Never ask the LLM to retype verbatim production code from memory. The Python builder extracts real hunks directly from `/tmp/pr_context_{{SLUG}}.md` / `git show` into a JSON-safe `codeSteps` payload (`id`, `file`, `hunkHeader`, `diff`, `clean`), and the UI renders them via **`element.textContent`** with a **`Diff` / `Clean Final`** toggle. The LLM supplies only the keyed literate commentary (`fileBriefings`, `hunkNotes`: `{ beforeProse, afterProse, whyNow }`) and micro-quizzes bound to those hunk IDs.
   - **Interactive Spaced-Repetition Quizzes Throughout:** Embed interactive recall micro-quizzes directly inside the reading flow (after key hunks, at file boundaries, and—briefly—in Modules 1–3/5 as well so recall happens *throughout* the whole tutorial):
     - Mix **immediate recall** (the hunk or invariant just introduced) with **spiral recall** (re-testing a concept from an earlier hunk/file/module, linked via `spiralFrom`).
     - Grade instantly with concise prose rationale + exact `file:line` reference, then let the reader rate confidence: **`Again`**, **`Hard`**, **`Good`**, or **`Easy`**.
     - Back with a lightweight client-side SM-2 / Leitner scheduler stored in `localStorage` (keyed by `{{REPO_NAME}}:{{COMMIT_SHA_OR_PR_RANGE}}`), automatically re-queuing `Again` / `Hard` cards later in the walkthrough (before the final quiz) and exposing a compact `Review Due: N` pill/button in the header.
5. **`edge_cases` — 5. Failure Modes & Edge Cases**
   - 3–5 concrete "What if X happens?" scenarios (empty input, crash/interrupt, merge conflict, invalid state, timeout, wrong model/env) written in clear prose showing exact behavior in the new code, with an interactive scenario selector (`type: 'select'`) highlighting the triggered branch on `chartEl` / HUD and one spaced-repetition spiral check revisiting a key edge-case invariant.
6. **`quiz` — 6. Final Mastery Quiz (5 Questions, Medium Difficulty)**
   - **Exactly 5 interactive questions** at **medium difficulty**, grounded **strictly in the actual diff** and spanning multiple files/hunks (not trivial name/syntax lookups, and not obscure trivia).
   - Mix conceptual synthesis, "predict the runtime behavior/output", and 1–2 "spot the subtle bug or regression" scenarios.
   - Every item uses `{ q, options: [A,B,C,D], answer: 0..3, explain: '...', ref: 'path/file.py:line', difficulty: 'medium' }` (UI accepts `item.answer ?? item.ans`, displays `Score: X / 5`, prose rationale, and exact `file:line` reference, plus optionally lets missed questions enter the spaced-repetition review queue).

*(Split `walkthrough` into `walkthrough_part1`, `walkthrough_part2`, ... if the diff spans >250 changed lines or multiple large files so each streamed `modules.push({...})` stays compact and comfortably within the token limit.)*

---

## 3. Non-Negotiable Architecture Rules (Inherited & Hardened)

1. **Direct Builder Pipeline:** All prompts, streaming API calls, sanitization, validation, atomic writes, `docs/index.html` updates, and git steps live inside `/tmp/build_pr_{{SLUG}}.py`.
2. **Staged Atomic Writes:** Build in `/tmp/pr_tutorial_{{SLUG}}_stage/{{TARGET_HTML}}`. Copy to `<REPO>/docs/{{TARGET_HTML}}` via temp file + `os.replace` ONLY after every schema check and `node --check` pass. A failed attempt never corrupts `docs/`.
3. **Pre-Flight Baseline Validation:** Validate the empty baseline HTML shell (`<!DOCTYPE html>` at byte 0, `/* === UI CONTROLLER === */`, `OrbitControls`, single-`$` KaTeX delimiters, `node --check`) before spending any LLM tokens.
4. **Configurable Local Inference & Streaming Telemetry:**
   - Default to Windows Strata:
     - `BASE_URL = os.environ.get("TUTORIAL_BASE_URL", "http://192.168.137.1:8081/v1")`
     - `MODEL = os.environ.get("TUTORIAL_MODEL", "qwen3.8-flash-next-iq3_s")`
     - `API_KEY = os.environ.get("STRATA_API_KEY", os.environ.get("TUTORIAL_API_KEY", ""))`
   - Only attach `Authorization: Bearer <API_KEY>` when `API_KEY` is non-empty.
   - When targeting Strata (`:8081` or `REASONING_BUDGET_TOKENS` set), include `"reasoning_effort": "low"` and integer `"reasoning_budget_tokens": 128` so hidden reasoning doesn't eat `max_tokens`. Omit those two keys when `USE_REASONING_PARAMS=0` (e.g., strict OpenAI-compatible proxies or direct Ollama).
   - Support `OLLAMA_NO_THINK=1` (native `/api/chat` with `"think": false`) and configurable `TUTORIAL_MAX_TOKENS` (default `4200` on Strata, `8192`–`12288` on thinking models via Ollama) so reasoning never truncates JS output.
   - Always use `stream=True`, `temperature=0.2`, check `finish_reason`/`done_reason == "length"`, log both `reasoning_content` and `reasoning`, and print progress every 100 tokens (`[100 tok, X.X tok/s]`).
5. **5-Attempt Retry Loop (`range(1, 6)`):** Retry on sanitization, schema, or `node --check` failure, feeding back the exact failure reason (and dumping failed JS to `/tmp/last_fail_<mod_id>.js`) while tightening `STANDARD -> COMPACT -> ULTRA_COMPACT` (`<=180` / `<=130` lines when retrying).
6. **Baseline HTML Shell Requirements:**
   - Byte 0 MUST be `<!DOCTYPE html>` (strip BOM/leading whitespace).
   - Include `<link rel="icon" href="data:," />`.
   - Importmap `"three/addons/": "https://cdn.jsdelivr.net/npm/three@0.160.0/examples/jsm/"`, import `{ OrbitControls } from 'three/addons/controls/OrbitControls.js'`, set `enableDamping = true; dampingFactor = 0.06; zoomSpeed = 0.05;`, call `controls.update()` in `animate()`.
   - Load KaTeX + `auto-render.min.js` and call `renderMathInElement(el, { delimiters: [{left: '$$', right: '$$', display: true}, {left: '$', right: '$', display: false}, {left: '\\(', right: '\\)', display: false}, {left: '\\[', right: '\\]', display: true}], throwOnError: false, strict: false })` inside both `setHud()` and `loadModule()`.
   - Attach `.setVectors(nextVecs)` (disposing old geometries) to the `THREE.Group` returned by `addArrowField()`.
   - **Literate Diff Renderer:** Interleave `fileBriefings` (displayed before the first hunk of each file), `hunkNotes.beforeProse` (plus `whyNow`), verbatim `codeSteps` rendered safely via `textContent` (never `innerHTML`) with a working **`Diff` / `Clean Final`** toggle, `hunkNotes.afterProse`, and inline spaced-repetition micro-quizzes (`srQuizzes`) mapped by `afterStepId` / `file`.
   - **Spaced-Repetition Scheduler:** Implement a self-contained Leitner/SM-2 engine persisted in `localStorage` supporting `Again` (requeue ~1–2 steps later / same session), `Hard` (short interval), `Good` (standard step-up), and `Easy` (longer step-up), with a header `SR Queue: N due` pill/modal to drill due cards at any time and a Reset Progress button.
   - **Final Mastery Quiz:** Render `Score: X / 5`, prose rationales, `file:line` refs, and an option to push missed items into the SR queue.
   - Dark-mode-first developer aesthetic, comfortable reading measure (`65–78ch` for prose, wider container for diffs), responsive layout, sticky section/module nav, zero local external assets (must work on GitHub Pages AND `file://`).
7. **Zero-Read Inline `API_CONTRACT`:** Every module prompt states:
   - `"Output ONLY a single valid JavaScript modules.push({...}); statement. No <script> tags, no markdown fences, no prose outside the JS object. Never use raw ' or '' in LaTeX; use \\prime. NEVER reassign this.state = {...}; use Object.assign(this.state, {...})."`
   - Required keys: `id`, `title`, `controls` (ONLY `'range'`, `'select'`, or `'check'` — NEVER `'checkbox'`; use `id:` — NEVER `key:`), `build()`, `update()`, optional `tick(dt)`, `lesson: String.raw\`...\``, `srQuizzes: [{ id, afterStepId?, file?, spiralFrom?, q, options, answer: 0..3, explain, ref }]` (NEVER `correct:`), and—on the `walkthrough` module(s)—`fileBriefings: { '<file>': '...' }` + `hunkNotes: { '<step-id>': { whyNow, beforeProse, afterProse } }`, and—on the final `quiz` module—`quiz: [...]` with **exactly 5** medium-difficulty items (`{ q, options, answer: 0..3, explain, ref, difficulty: 'medium' }`, NEVER `correct:`).
   - Escape `<` / `>` as `&lt;` / `&gt;` for CLI flags or generics (`<run_id>`) inside `lesson:` HTML and prose strings. Avoid unescaped backticks `` ` `` and `${...}` inside `String.raw\`...\`` (use `<code>...</code>` or escaped `&#96;` / `&#36;{`).
8. **Hardened `sanitize_js(txt, mod_id, mod_title)`:**
   - Strip `<think>...</think>`, `</answer>`, leaked XML/tool tags (`<parameter>`, `<tool_call>`, etc.), markdown fences, and outer `<script>`/`</script>` wrappers.
   - Normalize `type: 'checkbox'` -> `type: 'check'`, `lesson: \`` -> `lesson: String.raw\``, Python-style `r\`...\`` -> `String.raw\`...\``.
   - Replace LaTeX primes using **`lambda` functions** (never raw `r"\1^{\prime}"` which raises `re.error: bad escape \p`): `(\\[a-zA-Z]+)''` and `(\\[a-zA-Z]+)'`.
   - Restore `\x0c` -> `\f`, replace `\u2013`/`\u2014` -> `-`, strip backticks or `<code>` wrapping `$...$`, and neutralize any literal `</script>` inside JS strings to `<\/script>`.
   - Rewrite first `modules.push({ id: ..., title: ... })` header to match the exact requested `mod_id` and `mod_title`.
9. **Hardened `verify_html(html, expected_ids)`:**
   - Assert byte 0 starts with `<!DOCTYPE html>`, `/* === UI CONTROLLER === */` exists, `"left: '$', right: '$'"` exists, and `"OrbitControls"` exists.
   - Assert unique module IDs covering all `expected_ids`.
   - Extract `mod_section` between `const modules = [];` and `/* === UI CONTROLLER === */`.
   - Reject literal `</script>` inside `mod_section`, `this.state = {`, `this.setHud(`, `setHud([`, 1-arg `setHud(x)`, and `type: 'checkbox'` / `"checkbox"`.
   - Use a **balanced bracket scanner** (not `[^\]]*?`, which stops early on nested `select` `options: [...]`) to verify:
     - NO `key:` inside any `controls: [...]` array.
     - NO `correct:` inside any `quiz: [...]` or `srQuizzes: [...]` / `microQuizzes: [...]` array.
     - Once the `quiz` module is present, its `quiz: [...]` array contains **exactly 5** top-level question objects.
     - Once walkthrough module(s) are present, every file in `codeSteps` has a matching non-empty `fileBriefings` entry and at least one `srQuizzes` card is embedded across the walkthrough (prefer 1 per file boundary + 1 spiral recall after major hunks).
   - Write `<script type="module">` body to a temp `.mjs` file and run `node --check` (must exit `0`).
10. **Incremental Resume:** Skip any module whose `id: '<mod_id>'` is already present in the staged HTML and resume at the first missing module.

---

## 4. Non-Destructive `docs/index.html` Update & Git Publish

After all modules pass `verify_html()`:
1. **Update `docs/index.html` idempotently (never overwrite the whole page):**
   - Preserve existing `<head>`, SEO metadata, styles, `robots.txt`/`sitemap.xml` links, and non-tutorial sections (e.g., `JEPA_LAZY_DECODE.md`).
   - If `<!-- PR_TUTORIALS:START -->` and `<!-- PR_TUTORIALS:END -->` markers exist, insert the new card immediately after `<!-- PR_TUTORIALS:START -->` (skip if `{{TARGET_HTML}}` is already present).
   - If markers don't exist yet, insert a cleanly styled `<section id="pr-tutorials">` (with markers) right after the main heading/hero or before `</main>`/`</body>`, keeping existing styles cohesive.
   - Each card shows: Date, Commit/PR title, short SHA, key tags, and `<a href="{{TARGET_HTML}}">Open Tutorial</a>`.
   - Write atomically via `.tmp` + `os.replace`.
2. **Pre-push Verification:**
   - Assert `docs/{{TARGET_HTML}}` exists, `docs/index.html` exists, and `{{TARGET_HTML}}` is linked in `docs/index.html`.
   - Re-run `verify_html()` on `docs/{{TARGET_HTML}}`.
3. **Git Commit & Push** (controlled by `--no-push` CLI flag):
   ```bash
   git add docs/{{TARGET_HTML}} docs/index.html
   git commit -m "docs(tutorial): add interactive walkthrough for {{SLUG}}"
   git push
   ```
   Print final commit SHA, file paths, and relative URL `docs/{{TARGET_HTML}}`.

---

## 5. `tmux` Launch & Monitoring Contract

In `/tmp/watch_pr_{{SLUG}}.sh`, pipe `python3 /tmp/build_pr_{{SLUG}}.py 2>&1 | tee -a /tmp/build_pr_{{SLUG}}.log` **once** (no outer `| tee` in `tmux new`).
Also include a 1-line check in a second terminal:
`tail -f /tmp/build_pr_{{SLUG}}.log`
`grep -n "id:" docs/{{TARGET_HTML}} | tail -n 20`
