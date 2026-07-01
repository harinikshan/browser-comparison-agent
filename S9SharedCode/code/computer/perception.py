"""Layer 1 + perception interpretation.

Turns a raw `get_window_state` payload into the two things the upper layers
consume: a compact text *legend* of actionable elements (for the a11y LLM), and
the raw values already sitting in the tree (for zero-cost extraction/verify).

Also home to the single highest-value guard in the whole skill (§8): an empty
AX tree has four different causes that all look identical, so we raise one
`PreconditionError` that names all four instead of letting a downstream click
fail with a cryptic cache miss.
"""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from typing import Optional

from .cua_client import PreconditionError


@dataclass
class AXElement:
    """One actionable AX node. `frame` is in screen points (top-left origin);
    the driver clicks by `element_index` so these coords are only needed when we
    fall back to pixel clicks or set-of-marks annotation."""
    element_index: int
    role: str
    label: str
    x: float
    y: float
    w: float
    h: float

    def legend_line(self) -> str:
        # Mirrors browser/dom.py's `[id]<tag role="role">name</tag>` shape so the
        # a11y prompt reads the same whether the target is web or desktop.
        lbl = (self.label or "").strip()
        return f'[{self.element_index}]<{self.role}>{lbl}</{self.role}>'


def parse_elements(state: dict) -> list[AXElement]:
    els: list[AXElement] = []
    for e in state.get("elements", []) or []:
        if e.get("element_index") is None:
            continue
        f = e.get("frame") or {}
        els.append(AXElement(
            element_index=int(e["element_index"]),
            role=str(e.get("role", "")),
            label=str(e.get("label", "") or ""),
            x=float(f.get("x", 0)), y=float(f.get("y", 0)),
            w=float(f.get("w", 0)), h=float(f.get("h", 0)),
        ))
    return els


def legend(elements: list[AXElement], max_chars: int = 12_000) -> str:
    text = "\n".join(e.legend_line() for e in elements)
    if len(text) > max_chars:
        text = text[:max_chars] + "\n[truncated]"
    return text


def precondition_guard(state: dict, *, app_name: str) -> None:
    """§8 guard. An empty tree after activation is unrecoverable at this layer —
    raise with the actionable checklist rather than let a click cache-miss."""
    if int(state.get("element_count", 0)) == 0:
        raise PreconditionError(
            f"cua-driver returned an empty AX tree for {app_name!r}. Check: "
            "(1) Accessibility + Screen Recording granted to com.trycua.driver "
            "(`cua-driver permissions status`); (2) app activated "
            "(osascript activate + settle); (3) Electron app? relaunch with "
            "electron_debugging_port and use the page tool; (4) canvas/game? "
            "there is no AX tree — escalate to Layer 3 vision."
        )


# ── Layer-1 extraction: values already in the tree ──────────────────────────
_STATIC_RE = re.compile(r'AXStaticText\s*=\s*"([^"]*)"')
# Calculator (and other locales) pad the display with LTR/RTL marks; strip them.
_BIDI = dict.fromkeys(map(ord, "‎‏‪‫‬"), None)


def static_texts(state: dict) -> list[str]:
    md = state.get("tree_markdown", "") or ""
    return [m.translate(_BIDI).strip() for m in _STATIC_RE.findall(md)]


def numeric_result(state: dict) -> Optional[float]:
    """Pull the numeric result out of the AX tree. Modern Calculator exposes two
    AXStaticText nodes — the expression tape and the result — so we take the last
    value that parses as a number (commas stripped)."""
    val: Optional[float] = None
    for t in static_texts(state):
        cleaned = t.replace(",", "").replace(" ", "").strip()
        try:
            val = float(cleaned)
        except ValueError:
            continue
    return val


# ── screenshot helpers (Layer 3) ─────────────────────────────────────────────
def screenshot_png(state: dict) -> Optional[bytes]:
    b64 = state.get("screenshot_png_b64")
    if not b64:
        return None
    return base64.b64decode(b64)


def screenshot_dims(state: dict) -> tuple[int, int]:
    return int(state.get("screenshot_width", 0)), int(state.get("screenshot_height", 0))
