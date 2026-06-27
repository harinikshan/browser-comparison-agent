# Architecture note — Browser Comparison Agent + Replay Viewer

## The pipeline

```
User goal
  │
  ▼
Planner ──────────────► seed DAG (NetworkX DiGraph that GROWS at runtime)
  │   names skills, never tools; passes base URL + filter/sort goal to Browser
  ▼
Browser skill ────────► four-layer cascade, cheapest-first:
  │     1. extract        HTTP + trafilatura, no browser, no LLM
  │     2. deterministic  caller-supplied CSS selectors via Playwright
  │     3. a11y           accessibility-tree legend → text LLM picks actions
  │     4. vision         set-of-marks: annotated screenshot → vision LLM
  │     (gateway-blocked  CAPTCHA/login wall → error_code, re-plan)
  ▼
Distiller ────────────► raw page text → structured fields  (critic: true)
  │
Critic (auto-inserted)─► pass/fail vs USER_QUERY; fail → Planner re-invocation
  ▼
Formatter ────────────► final comparison table  (terminal node)
  │
  ▼
replay_viewer.py ─────► reads the persisted trace → self-contained replay.html
```

Every node's prompt, result, timing and retries are persisted to
`state/sessions/<sid>/` (`graph.json` + `nodes/n_*.json`); the Browser skill
additionally writes per-turn screenshots and a11y legends under `…/browser/`.
The V9 gateway logs every LLM call to a SQLite ledger keyed by `session`, so
cost/turn data is queryable after the fact via `/v1/cost/by_agent`.

## The constraint: orchestrator unmodified

> "The orchestrator must not be modified. Any new behavior must plug in through
> the skill catalogue or as a Browser skill extension."

Two surgical additions, both inside the sanctioned extension points:

1. **Browser-skill extension — structured-listing extraction**
   ([`browser/skill.py`](S9SharedCode/code/browser/skill.py), function
   `_card_listing`). On a card/grid page (≥3 `<article>` elements that each
   carry a primary link), the skill emits one clean row per card — *name glued
   to its stat line* — and prepends it to the trafilatura extract. trafilatura
   alone is prose-oriented and severs a card's title from its numbers, which is
   exactly the failure mode on the listing pages this skill exists to read. The
   heuristic keys off the generic `<article>`+`<a>` structure, not any one site,
   and returns `""` on non-listing pages so prose extraction is untouched. This
   lives entirely in the Browser skill; `flow.py`, `skills.py`, and the schemas
   are byte-for-byte unchanged.

2. **Replay viewer — a read-only consumer**
   ([`replay_viewer.py`](S9SharedCode/code/replay_viewer.py)). A standalone
   script that *reads* `query.txt`, `graph.json`, `nodes/*.json`, the browser
   artifacts, and the gateway ledger, then renders the 8-section `replay.html`.
   It imports nothing from the orchestrator's execution path and runs after the
   session is complete, so it cannot affect agent behavior.

Why this is the right seam: the orchestrator already persists a complete,
typed trace (`NodeState.prompt_sent` is "the exact bytes that hit the gateway,
not a reconstruction"). A replay viewer is therefore a *pure function of the
trace* — it belongs outside the agent, as a post-hoc tool, not as a feature
bolted into the run loop.

## Why the four-layer cascade (cheapest correct path)

The cascade is an explicit cost/capability ladder. Each rung is strictly more
powerful and more expensive than the last, and the skill stops at the first
rung that satisfies the goal:

| Layer | Cost | When it wins |
|---|---|---|
| extract | ~free (no LLM) | static prose pages |
| deterministic | 1 page load | caller knows the exact selectors |
| **a11y** | N text-LLM calls | interactive widgets the LLM can pick by *name* |
| vision | N vision-LLM calls | canvas/visual layouts with no useful a11y names |

For the HF task the goal contained interactive verbs ("filter", "sort"), so the
`extract` rung self-escalated (`_is_useful_extract` returns `False` for
interaction goals), `deterministic` was skipped (no selectors supplied — by
design, so the agent drives the widgets itself), and **`a11y` succeeded in 5
turns / 4 clicks**. Vision was never needed — which is the point: the cheapest
*correct* path was taken, and the more expensive vision rung is held in reserve
for pages where element names aren't enough.

## Failure handling (demonstrated in a second run)

- **Critic auto-insertion.** Because the Distiller is `critic: true`, the
  orchestrator splices a Critic onto its outgoing edge. A Critic *fail*
  re-invokes the Planner with the prior successes wired in by id (amnesia-free
  recovery), which then retries only the failing step. An earlier run of the
  same task (`s8-995cce3e`) exercised exactly this path:
  `planner → browser → distiller → critic(FAIL) → planner → browser → distiller → critic(PASS) → formatter`.
- **gateway_blocked.** If Layer 1 (or the rendered page) shows a
  CAPTCHA/Cloudflare/login marker, the skill returns `error_code="gateway_blocked"`
  immediately and the Planner routes around it (different source, or honest
  hand-back) instead of burning turns on a wall it cannot pass.

## Cost model

All worker calls run on **free-tier provider keys** (Gemini for most cognitive
roles, Groq for the deterministic Critic), so the dollar figure is \$0.00 while
token counts remain real and auditable per session. The a11y driver is
deliberately the default interactive layer precisely because it skips the
~1k-token-per-turn screenshot that the vision layer carries — same actions,
lower cost.
