# Session 9 — Browser Comparison Agent + Replay Viewer

A browser-capable agent that completes a **real comparison task on the live web** —
one that Session 8's `web_search` + `fetch_url` cannot do, because the data only
appears **after** the agent drives the page's own filter and sort widgets — and
then produces a **self-contained HTML replay** of the run.

**🎥 Demo video:** https://www.youtube.com/watch?v=XBSx2ZyAh3E

- **Task run:** *Compare the top 3 Hugging Face text-generation models sorted by most likes — give model name, likes, downloads, and say which is most popular.*
- **Why a browser is required:** `huggingface.co/models` is JavaScript-rendered. The ranked list does not exist in the initial HTML — it is produced by clicking the **Text Generation** task filter and the **Sort → Most likes** control. A static `fetch_url` returns page chrome, not the sorted cards.
- **Visible browser actions:** **4 real clicks** (filter → filter → open Sort dropdown → select "Most likes"), confirmed by the post-action URL `…/models?sort=likes`.

> **Hard constraint honored:** the orchestrator (`flow.py`) was **not modified**.
> The only additions are (1) a small **Browser-skill extension** for
> structured-listing extraction and (2) a standalone **replay viewer** that
> *reads* the persisted trace. Details in [ARCHITECTURE.md](ARCHITECTURE.md).

---

## Repository layout

```
assigment_9/
├── README.md                      ← this file (the 8 required sections, below)
├── ARCHITECTURE.md                ← short architecture note
├── llm_gatewayV9/                 ← the V9 LLM gateway (chat + vision + cost ledger)
└── S9SharedCode/code/
    ├── flow.py                    ← growing-DAG orchestrator  (UNMODIFIED)
    ├── skills.py                  ← skill catalogue + dispatch (UNMODIFIED)
    ├── browser/skill.py           ← Browser skill cascade  (+ listing-extraction extension)
    ├── browser/driver.py          ← a11y + set-of-marks vision drivers
    ├── replay.py                  ← original CLI replay (stdin, text)
    ├── replay_viewer.py           ← NEW: HTML replay-viewer/report generator
    ├── live_server.py             ← NEW: interactive realtime console (:8110)
    ├── _live_runner.py            ← NEW: subprocess wrapper (runs stock Executor)
    └── state/sessions/<sid>/      ← persisted trace + generated replay.html (runtime, git-ignored)
└── docs/
    ├── sample-replay.html         ← committed sample of the generated 8-section replay
    └── sample-trace/              ← raw replay log (query.txt, graph.json, nodes/*.json)
```

> Runtime state under `state/` is git-ignored (it's regenerated each run). The
> committed **replay trace deliverable** lives in [docs/](docs/):
> [`sample-replay.html`](docs/sample-replay.html) (open in a browser) and
> [`sample-trace/`](docs/sample-trace/) (the raw per-node JSON log).

---

## Quick start

```bash
# 1. LLM gateway (reads ../.env for provider keys; serves :8109)
cd llm_gatewayV9 && uv run python main.py

# 2. Run the comparison task end-to-end (in another shell)
cd S9SharedCode/code
uv run python flow.py "Compare the top 3 Hugging Face text-generation models \
sorted by most likes. For each give the model name, number of likes, and number \
of downloads, then state which is most popular. Present the result as a markdown table."

# 3. Generate the HTML replay viewer for that run
uv run python replay_viewer.py            # newest session, or pass <session_id>
# → writes state/sessions/<sid>/replay.html  (open in any browser)
```

The replay viewer is **self-contained** (screenshots inlined as base64, CSS
inlined) — open `replay.html` directly, no server needed. This is the file to
screen-record for the demo.

### Interactive live console (realtime)

For a live demo, run the console instead of `flow.py` by hand:

```bash
cd S9SharedCode/code
uv run python live_server.py        # → http://localhost:8110  (gateway must be on :8109)
```

Open `http://localhost:8110`, type (or pick) a comparison task, and hit **Run**.
The page launches the **unmodified** orchestrator as a subprocess and then
streams the run in real time:

- **🔴 Live page view** — a near-live video of the actual Chromium page as the
  agent filters and sorts it. The Browser skill streams frames over CDP
  (`Page.startScreencast`) to a single `_live.png` the console refreshes ~2×/s.
  This is the "realistic" view — you watch the agent browse, not just snapshots.
- **Planner DAG** grows node-by-node; **browser actions** + per-turn
  **screenshots** appear as they happen; the **comparison table** fills in; the
  **cost ledger** ticks up. Polled from the persisted session every 1.5 s.
- A **"open full replay.html"** link appears when the run finishes.

Want the **real browser window** on screen too (most convincing for a recording)?
Run with `S9_HEADFUL=1`:

```bash
S9_HEADFUL=1 uv run python live_server.py
```

The console is a pure trace consumer: it shells out to `_live_runner.py` (which
calls the stock `Executor`) and reads `state/sessions/` + the gateway ledger.
The only orchestrator-side change is inside the **Browser skill** (the
best-effort CDP screencast), which is the sanctioned extension point.

---

# The replay — 8 required sections

What follows mirrors, in Markdown, exactly what
[`replay_viewer.py`](S9SharedCode/code/replay_viewer.py) renders into
`replay.html`. Numbers below are from the real run `s8-56bbd5dc`.

## 1. Original user goal

> Compare the top 3 Hugging Face text-generation models sorted by most likes.
> For each give the model name, number of likes, and number of downloads, then
> state which is most popular. Present the result as a markdown table.

## 2. Planner DAG

The Planner decomposed the goal into a 3-node seed plan; the orchestrator then
**auto-inserted a Critic** on the `distiller → formatter` edge (the Distiller is
flagged `critic: true` in the catalogue). Realized graph:

```
n:1 planner ──▶ n:2 browser ──▶ n:3 distiller ──▶ n:5 critic ──▶ n:4 formatter
 (gemini)        (a11y, 5 turns)   (gemini)         (groq, pass)    (gemini)
```

Planner rationale (verbatim):
> "Use the browser to fetch the top 3 text-generation models from Hugging Face,
> then distill the data into a structured format for the final table."

Note the Planner passed the **base URL** `https://huggingface.co/models` with the
filter/sort described in `goal` — it deliberately did *not* pre-bake
`?sort=likes` into the URL, so the agent has to drive the widgets itself. The
HTML replay renders this DAG as an SVG node-link diagram with per-node status.

## 3. Browser path chosen

Cascade: **extract → deterministic → a11y → vision → blocked**. The skill stops
at the first layer that satisfies the goal.

| Layer | Outcome |
|---|---|
| `extract` (HTTP + trafilatura) | **escalated** — goal contains interactive verbs ("filter", "sort"); static HTML can't satisfy it |
| `deterministic` (CSS selectors) | not used — Planner supplied no selectors (by design) |
| **`a11y` (accessibility tree)** | ✅ **USED** — drove the page's own filter/sort widgets from the element legend |
| `vision` (set-of-marks) | not reached — a11y succeeded |
| `blocked` (CAPTCHA/login) | not triggered |

**Chosen path: `a11y`.** Final URL after actions: `https://huggingface.co/models?sort=likes`.

## 4. Browser actions taken

5 driver turns; **4 visible page actions** (excluding the terminal `done`):

| turn | action | outcome |
|---|---|---|
| 1 | click(mark 36) — Task filter | ok |
| 2 | click(mark 37) — Text Generation | ok |
| 3 | click(mark 79) — open Sort dropdown | ok |
| 4 | click(mark 81) — select "Most likes" | ok |
| 5 | done(success=true) | done |

This is the heart of the assignment: the agent **searched/filtered/sorted** a
live JS page — actions `web_search` + `fetch_url` structurally cannot perform.

## 5. Screenshots / page-state logs

Each a11y turn persists a full-viewport PNG **and** the text element-legend
(`turn_NN_raw.png`, `turn_NN_legend.txt`) under
`state/sessions/s8-56bbd5dc/browser/…/a11y/`. The HTML replay embeds all 5
screenshots inline and shows each turn's legend (the "page-state log" the LLM
actually saw) in a collapsible block. 5 screenshots captured for this run.

## 6. Extracted data

The Browser-skill listing extension preserved each card's name glued to its
stats (trafilatura alone severs them). Distilled structured output:

```json
{
  "top_models": [
    {"model_name": "deepseek-ai/DeepSeek-R1",       "likes": "13.4k", "downloads": "7.2M"},
    {"model_name": "meta-llama/Meta-Llama-3-8B",    "likes": "6.59k", "downloads": "1.25M"},
    {"model_name": "deepseek-ai/DeepSeek-V4-Pro",   "likes": "5.08k", "downloads": "1.75M"}
  ],
  "comparison": {"winner": "deepseek-ai/DeepSeek-R1",
                 "reason": "highest number of likes (13.4k)"}
}
```

These figures match the live page at run time (verified against the raw
extract), i.e. the comparison is **grounded, not hallucinated**.

## 7. Final comparison table

| Model Name | Likes | Downloads |
| :--- | :--- | :--- |
| deepseek-ai/DeepSeek-R1 | 13.4k | 7.2M |
| meta-llama/Meta-Llama-3-8B | 6.59k | 1.25M |
| deepseek-ai/DeepSeek-V4-Pro | 5.08k | 1.75M |

**Most popular: `deepseek-ai/DeepSeek-R1`** — highest likes (13.4k) of the top three.

## 8. Turn count & cost summary

Pulled live from the gateway ledger (`GET /v1/cost/by_agent?session=…`):

| agent | provider | calls | in tok | out tok |
|---|---|---|---|---|
| planner | gemini | 1 | 2,287 | 277 |
| browser | gemini | 5 | 9,382 | 477 |
| distiller | gemini | 1 | 3,861 | 266 |
| critic | groq | 1 | 808 | 340 |
| formatter | gemini | 1 | 849 | 179 |
| **TOTAL** | | **9 calls** | **17,187** | **1,539** |

- **Graph nodes (LLM turns):** 5 · **Browser driver turns:** 5 · **Visible page actions:** 4
- **Cost: \$0.0000** — all calls served by free-tier provider keys (Gemini worker, Groq critic). Token counts are real; the dollar figure reflects free quotas.

---

## What makes this more than `fetch_url`

`fetch_url`/`web_search` on `huggingface.co/models` returns the page shell — the
ranked, filtered list is rendered client-side **after** widget interaction. This
agent (a) drove the Task filter and Sort control with real clicks, (b) confirmed
the resulting state via the URL, and (c) read the sorted cards. The four-layer
cascade also degrades gracefully: if a11y fails it escalates to a vision
(set-of-marks) driver, and CAPTCHA/login walls short-circuit to a
`gateway_blocked` code that re-invokes the Planner.

## Submission checklist

- [x] Real comparison task with **≥3 visible browser actions** (4 clicks: filter/filter/sort/select)
- [x] Structured comparison table (grounded in live data)
- [x] Replay viewer/report with all **8 required sections** → `state/sessions/<sid>/replay.html`
- [x] Orchestrator unmodified; new behavior is a Browser-skill extension + a read-only viewer
- [x] Turn count + cost summary from the gateway ledger
- [x] YouTube demo → https://www.youtube.com/watch?v=XBSx2ZyAh3E
