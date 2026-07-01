"""The three assignment tasks, as NodeSpec metadata.

Constraint coverage:
  * calculator — Layer 2a deterministic hotkeys, ZERO vision (and zero LLM in
                 the press loop; the planner call is one-shot goal decomposition)
  * discord    — Electron page path via electron_debugging_port + CDP, ZERO vision;
                 also a message-draft-composition task with strong verification
  * figma      — Layer 3 vision (canvas paints its own pixels; AX is empty)

At least one uses vision (figma), at least one uses the Electron page path
(discord), at least one completes with zero vision calls (calculator, discord).

Note on the Electron target: Antigravity and Claude Desktop both compile
remote-debugging out of their production builds, so they cannot expose CDP;
Discord's auto-updater strips the flag on its first launch but honours it once
already up to date. Discord is the one installed Electron app that reliably
exposes CDP here — see README "Failure modes".
"""
from __future__ import annotations

from schemas import NodeSpec

CALCULATOR = NodeSpec(skill="computer", metadata={
    "task": "calculator",
    "app": "Calculator",
    "bundle_id": "com.apple.calculator",
    "goal": "Compute 12 times 34 plus 56 and read the result.",
    "force_path": "deterministic",
})

DISCORD = NodeSpec(skill="computer", metadata={
    "task": "discord",
    "app": "Discord",
    "bundle_id": "com.hnc.Discord",
    "electron_debugging_port": 9223,
    "goal": ("Open a Discord DM and type a draft message into the composer "
             "WITHOUT sending it, then finish."),
    "force_path": "page",
    "page_url_contains": "discord.com",
    "setup": "discord_dm",
    "draft_text": "Draft from the S10 Computer-Use agent (not sent)",
})

FIGMA = NodeSpec(skill="computer", metadata={
    "task": "figma",
    "app": "Figma",
    "bundle_id": "com.figma.Desktop",
    "goal": ("On the open Figma canvas, select the Rectangle tool and draw a "
             "rectangle near the centre of the canvas."),
    "force_path": "vision",
})

ALL = {"calculator": CALCULATOR, "discord": DISCORD, "figma": FIGMA}
