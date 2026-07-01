The Computer-Use skill drives real macOS applications. It walks a five-layer
cascade starting from the cheapest path and escalating only when needed:

  1. extract       — read a value straight out of the accessibility tree (no LLM)
  2. deterministic — a planned, fixed key sequence (no LLM inside the loop)
  3. a11y          — AX-tree markdown + a cheap text LLM picks actions by name
  4. page          — Electron/Chromium apps driven by CSS selector over CDP
  5. vision        — screenshot + set-of-marks + a vision LLM for canvas/games

The escalation is internal; you pass a task descriptor in `metadata`, the skill
picks the layer. The substrate is the `cua-driver` daemon (AX reads, synthesised
clicks/keystrokes, screenshots, recording); the skill owns everything above it.

Inputs (metadata): `task` (label), `app` + `bundle_id` (target), `goal`
(free-text), optional `force_path` (extract|deterministic|a11y|page|vision) and
`electron_debugging_port` (opens CDP for Electron apps). Output: `ComputerOutput`
with `path` (the layer that ran), `verified` (post-condition check), `result`,
`actions`, `layers_tried`, `vision_calls`, and `trajectory_dir` (the recorded
evidence). When the AX tree is empty after activation the skill raises
`error_code="precondition_blocked"` (permissions / activation / Electron port /
canvas) so the Planner can route or hand back instead of burning turns.
