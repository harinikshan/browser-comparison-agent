"""Session 10: the Computer-Use skill.

Drops into the S9 catalogue next to `browser/`. Same cascade discipline —
cheapest-correct-path-first — but the target is the real macOS desktop rather
than a web page, and the perception/action substrate is the `cua-driver`
daemon (trycua/cua) instead of Playwright.

    Layer 1  — extract        AX text / clipboard read, no LLM        ($0)
    Layer 2a — deterministic  planned hotkey / key sequence, no loop  ($0)
    Layer 2b — a11y           AX tree markdown + cheap text LLM       (cents)
    Layer 2* — page           Electron/CDP DOM via the `page` tool    (cents)
    Layer 3  — vision         screenshot + set-of-marks + vision LLM  (dollars)

`ComputerSkill.run(NodeSpec)` owns the cascade and returns a typed
`ComputerOutput` whose `path` names the layer that actually ran — mirroring the
Browser skill's `output.path`.
"""
from .skill import ComputerSkill

__all__ = ["ComputerSkill"]
