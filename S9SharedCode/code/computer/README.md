# Session 10 — Computer-Use Skill

**▶️ Demo video:** https://youtu.be/qesaYTXRyLs

A Computer-Use skill that drops into the Session 9 catalogue next to `browser/`
and drives **real macOS apps** through the same cheapest-correct-path cascade.
Perception and action come from the **`cua-driver`** daemon (trycua/cua); the
five layers above it are this package. Every run is recorded with cua-driver
`start_recording`, and the trajectory directory is the submitted evidence.

Integration is one line — the dispatch branch in `skills.py` (`if skill.name ==
"computer"`), a catalogue entry in `agent_config.yaml`, and a prompt in
`prompts/computer.md`. The interesting work is the layers.

## The five layers (built on top of cua-driver)

cua-driver gives raw perception/action (`get_window_state`, `click`,
`press_key`, `hotkey`, `page`, screenshots, recording). These five layers are
ours (`computer/`):

| Layer | What it does | Where |
|---|---|---|
| **Goal decomposition** | NL goal → ordered app-level steps / key plan | `planner.py`, `skill.py` |
| **Perception interpretation** | AX-tree markdown / DOM → compact legend; empty-tree guard | `perception.py` |
| **Action sequencing** | scan → act → verify loop, re-scan invariant | `driver.py` |
| **Error recovery** | precondition guard, retries, cascade escalation | `skill.py`, `driver.py` |
| **Vision fallback** | screenshot → set-of-marks → V9 `/v1/vision` → click/drag | `driver.py`, `skill.py` |

### The cascade (mirrors the S9 Browser skill's `output.path`)

```
Layer 1  extract        read a value straight out of the AX tree        $0
Layer 2a deterministic  planned hotkey / key sequence (no LLM in loop)   $0
Layer 2b a11y           AX-tree markdown + cheap text LLM (Gemini)       cents
Layer 2* page           Electron/Chromium DOM over CDP                   cents
Layer 3  vision         screenshot + set-of-marks + vision LLM           dollars
```

`ComputerSkill.run(NodeSpec)` owns the cascade and returns a typed
`ComputerOutput` whose `path` names the layer that actually ran, `layers_tried`
records the ladder, `verified` is the post-condition check, and
`trajectory_dir` points at the cua-driver recording.

## The three tasks

| Task | Layer | Vision? | Verification |
|---|---|---|---|
| **Calculator** — compute `12 × 34 + 56` | 2a deterministic | **0 calls** | Layer-1 AX read of the result field == Python-evaluated expected (`464`) |
| **Discord** — draft a DM message (no send) | 2* Electron page (CDP) | **0 calls** | DOM read: the composer's own text == the draft |
| **Figma** — draw a rectangle on the canvas | 3 vision | 2 calls | vision check: a Rectangle is *selected* (right-panel W/H) |

**Constraints satisfied:** ≥1 vision (Figma) · ≥1 Electron page path (Discord) ·
≥1 zero-vision completion (Calculator **and** Discord).

### Task 1 — Calculator (Layer 2a, zero vision, zero LLM in the loop)
`planner.plan_calculator` makes **one** cheap LLM call to turn the NL goal into a
normalised infix expression (`12*34+56`); a deterministic tokenizer maps it to
the verified macOS-Calculator keymap and `DeterministicDriver` fires the keys —
no model call inside the press loop. Verification is Layer 1: read the result
`AXStaticText` straight from the tree and compare to `eval`. If it didn't match
we escalate to Layer 2b (click the buttons by name) — the ladder stays visible.

Keymap (verified empirically on macOS 15 — the "boring hotkey" traps are real):
`+` → `shift+=`, `×` → `shift+8`, `=` → `return`; `-` `/` `.` and digits are
direct `press_key`. `press_key "*"` fails (`Unknown key name`).

### Task 2 — Discord (Electron page path, zero vision)
Launched with `electron_debugging_port`; driven over **CDP via Playwright
`connect_over_cdp`** — exactly the "the S9 Browser cascade already understands
CDP, borrow it directly" path. A deterministic setup opens a DM (so the composer
mounts, with retries), then **one** cheap LLM call reads the DOM legend and picks
which element is the composer (Layer-2b judgment); the draft is typed
deterministically (a real mouse-click at the element centre places the Slate
caret, then keystrokes) with a CSS `[role=textbox]` fallback. It **never** emits
Enter, so nothing is sent; verification reads the composer's own text.

### Task 3 — Figma (Layer 3 vision)
Figma's canvas paints its own pixels — `get_window_state` returns
`element_count: 0`, so there is nothing to click by name and vision is forced.
The Rectangle tool is selected with its known hotkey (`r`); then **vision** picks
the drag coordinates from a grid-annotated screenshot; the drag draws the
rectangle; a second vision call verifies a Rectangle is now *selected*. The
scratch canvas is cleared first (select-all + delete) so the verified rectangle
is provably from this run, not a leftover.

## Failure modes encountered (the traps this assignment is about)

- **`get_window_state` requires `window_id`.** A just-launched (background)
  window isn't realised yet, so `find_window` polls `list_windows` for the
  titled window before any element-indexed call (§8.2 background-launch trap).
- **Antigravity & Claude Desktop compile out remote-debugging.** `launch_app
  --electron_debugging_port` never opens a CDP port on their production builds —
  the page path is impossible there. (Confirmed by polling `/json/version`.)
- **Discord's auto-updater strips the debug-port flag.** First launch runs
  "Discord Updater" (the only CDP target) and relaunches the real app on a new
  pid *without* the flag; once already up-to-date it honours the flag. The skill
  waits for a non-updater renderer target before attaching.
- **cua-driver's own `page` tool wedges the daemon** on heavy Electron apps
  (120s proxy timeout on Discord). Playwright `connect_over_cdp` against the same
  port is reliable — so the Electron path uses that.
- **Slate/contenteditable composers ignore `.focus()`/`fill`.** Only a real
  mouse click at the element centre places the caret; then keystrokes land.
- **Figma free plan blocks new files** ("Need more files?" modal) and clearing a
  *named* file would destroy real work — so the vision task only ever targets an
  `Untitled` scratch draft and clears just that.
- **Small VLM (Gemini Flash-Lite) can't reliably sequence key-then-drag** from a
  cluttered set-of-marks grid, and hallucinates modals. Fix: make the
  deterministic part deterministic (select the tool by hotkey) and let vision do
  only the one genuinely visual thing — choose *where* to drag.

## Running it

```bash
# Prereqs (one-time)
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/trycua/cua/main/libs/cua-driver/scripts/install.sh)"
open -n -g -a CuaDriver --args serve && cua-driver permissions grant   # TCC: Accessibility + Screen Recording
cd ../../llm_gatewayV9 && uv run main.py                                # V9 gateway on :8109 (keys in ~/.env)

# Run the three tasks (records a trajectory per task under state/sessions/<sid>/computer/)
cd S9SharedCode/code
./.venv/bin/python computer_demo.py                    # all three
./.venv/bin/python computer_demo.py calculator         # one by name

# Replay
./.venv/bin/python replay_viewer.py <sid>              # HTML report (DAG + layer + screenshots)
cua-driver call replay_trajectory '{"dir":"<abs trajectory dir>"}'   # re-execute the recorded run
```

## Files

```
computer/
  cua_client.py   the ONLY place that speaks cua-driver (subprocess `call`)
  perception.py   AX-tree parsing, legend, empty-tree precondition guard, Layer-1 reads
  llm.py          sync V9 gateway client (/v1/chat, /v1/vision), agent="computer"
  planner.py      NL goal → arithmetic expression → verified key plan (Layer 2a)
  driver.py       DeterministicDriver, A11yDriver, PageDriver (CDP), VisionDriver + scan-act-verify
  skill.py        ComputerSkill — owns the cascade, recording, per-task flows
  tasks.py        the three task NodeSpecs
../computer_demo.py   runner; records trajectories + persists a graph for replay
```

Evidence per run: `state/sessions/<sid>/computer/<task>_<ts>/` — cua-driver
`trajectory/` (per-turn `action.json` + `screenshot.png`, `click.png`, and
`recording.mp4`) plus per-layer replay artifacts (`turn_NN_{raw,marked,legend}`,
`plan.txt`, `verify.txt`).
