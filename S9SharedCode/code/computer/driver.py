"""The scan-act-verify loop (§7) and one driver per layer.

Every interactive layer obeys the two invariants that make cua-driver safe:
  1. `get_window_state` exactly once per turn, BEFORE any element-indexed action
     — that scan builds the element_index→AX-node cache.
  2. re-scan after every state-changing action — indices are turn-scoped tokens;
     a reflow (menu opens, list re-sorts) silently shifts them.

The a11y LLM emits a two-verdict action (act / done / escalate) — the desktop
analogue of Browser's `output.path` discipline: a layer that can't make progress
escalates rather than flailing, and the skill catches the escalation and moves
up the ladder.

Artifacts are written with the same `turn_NN_(raw|marked|legend)` names the
Browser skill uses, so the existing S9 replay viewer renders desktop runs with
no special-casing.
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from .cua_client import CuaClient, CuaError
from .llm import GatewayClient
from . import perception as P


# ── action schemas (structured output the gateway enforces) ──────────────────
_A11Y_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["thinking", "verdict"],
    "properties": {
        "thinking": {"type": "string"},
        "verdict": {"type": "string", "enum": ["act", "done", "escalate"]},
        "type": {"type": "string", "enum": ["click", "type", "key"]},
        "element_index": {"type": "integer"},
        "text": {"type": "string"},
        "key": {"type": "string"},
        "modifiers": {"type": "array", "items": {"type": "string"}},
        "success": {"type": "boolean"},
        "reason": {"type": "string"},
    },
}

_VISION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["thinking", "verdict"],
    "properties": {
        "thinking": {"type": "string"},
        "verdict": {"type": "string", "enum": ["act", "done", "escalate"]},
        "type": {"type": "string",
                 "enum": ["click", "double_click", "drag", "key", "hotkey"]},
        "x": {"type": "integer"}, "y": {"type": "integer"},
        "from_x": {"type": "integer"}, "from_y": {"type": "integer"},
        "to_x": {"type": "integer"}, "to_y": {"type": "integer"},
        "key": {"type": "string"},
        "keys": {"type": "array", "items": {"type": "string"}},
        "success": {"type": "boolean"},
        "reason": {"type": "string"},
    },
}

_A11Y_SYSTEM = (
    "You are a macOS desktop agent. Each turn you get a text legend of the "
    "focused window's actionable accessibility elements, formatted "
    "[element_index]<AXRole>label</AXRole>, plus the goal and recent history. "
    "There is NO screenshot. Emit ONE action as JSON:\n"
    "  verdict=act with type=click + element_index — press the element\n"
    "  verdict=act with type=type + element_index + text — type into a field\n"
    "  verdict=act with type=key + key (+ optional modifiers) — a keystroke\n"
    "  verdict=done + success=true — the goal's post-condition is visible\n"
    "  verdict=escalate + reason — the tree lacks what you need (canvas/opaque)\n"
    "Pick the element whose label best matches the next step. element_index "
    "values are only valid for THIS turn's legend. Be terse in thinking."
)

_VISION_SYSTEM = (
    "You are a macOS desktop agent driving a pixel-rendered surface (canvas / "
    "game / design tool) that has NO usable accessibility tree. Each turn you "
    "get a screenshot with a numbered coordinate grid overlaid; each label sits "
    "at that grid point's (x,y) in SCREENSHOT PIXELS (top-left origin). Emit ONE "
    "action as JSON:\n"
    "  verdict=act type=click x y — click that screenshot pixel\n"
    "  verdict=act type=double_click x y\n"
    "  verdict=act type=drag from_x from_y to_x to_y — press-drag-release "
    "(use this to DRAW a shape on a canvas)\n"
    "  verdict=act type=key key — a keystroke (e.g. 'r' for Figma's rectangle "
    "tool, 'return','escape')\n"
    "  verdict=act type=hotkey keys — a combo (e.g. ['cmd','z'])\n"
    "  verdict=done success=true — the goal is visibly achieved\n"
    "Estimate coordinates from the grid; you may pick any (x,y), not only grid "
    "points. To draw a rectangle in Figma: first key 'r' to pick the Rectangle "
    "tool, then drag across an empty area of the canvas. Be terse in thinking."
)


@dataclass
class StepRecord:
    turn: int
    thinking: str
    action: dict
    outcome: str
    provider: str = ""
    model: str = ""
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class DriverResult:
    success: bool
    note: str
    path: str                       # extract|deterministic|a11y|page|vision
    escalate: bool = False
    turns: int = 0
    steps: list[StepRecord] = field(default_factory=list)
    actions: list[dict] = field(default_factory=list)
    vision_calls: int = 0


@dataclass
class DriverConfig:
    goal: str
    pid: int
    window_id: Optional[int] = None
    app_name: str = ""
    session: Optional[str] = None
    max_steps: int = 12
    artifacts_dir: Optional[str] = None
    # Electron page-path (Playwright connect_over_cdp) fields:
    cdp_url: Optional[str] = None            # http://localhost:<electron_debugging_port>
    page_url_contains: Optional[str] = None  # pick the app's renderer target by URL
    setup: Optional[str] = None              # deterministic pre-step, e.g. "discord_dm"
    draft_text: Optional[str] = None         # text to compose (draft tasks)


def _history(steps: list[StepRecord]) -> str:
    if not steps:
        return "(no actions yet)"
    return "\n".join(
        f"turn {s.turn}: {json.dumps(s.action)} -> {s.outcome}" for s in steps[-5:]
    )


# ─── Layer 2a — deterministic key sequence (no LLM in the loop) ──────────────
class DeterministicDriver:
    """Executes a pre-planned, fixed sequence of press_key / hotkey tokens. The
    *plan* may come from an LLM (goal → key order), but the execution loop has
    zero model calls — the cheapest interactive path. Tokens:
        {"kind":"press_key","key":"5"} | {"kind":"hotkey","keys":["shift","8"]}
    """
    PATH = "deterministic"

    def __init__(self, cua: CuaClient, cfg: DriverConfig, tokens: list[dict]):
        self.cua, self.cfg, self.tokens = cua, cfg, tokens
        self.steps: list[StepRecord] = []

    def run(self) -> DriverResult:
        c, pid, wid = self.cua, self.cfg.pid, self.cfg.window_id
        for i, tok in enumerate(self.tokens, start=1):
            try:
                if tok["kind"] == "hotkey":
                    c.hotkey(pid, tok["keys"], window_id=wid, session=self.cfg.session)
                else:
                    c.press_key(pid, tok["key"], modifiers=tok.get("modifiers"),
                                window_id=wid, session=self.cfg.session)
                self.steps.append(StepRecord(i, "", tok, "ok"))
            except CuaError as e:
                self.steps.append(StepRecord(i, "", tok, f"error: {e}"))
                return DriverResult(False, f"key {tok!r} failed: {e}", self.PATH,
                                    turns=len(self.steps), steps=self.steps,
                                    actions=[s.action for s in self.steps])
        return DriverResult(True, f"sent {len(self.tokens)} keys", self.PATH,
                            turns=len(self.steps), steps=self.steps,
                            actions=[s.action for s in self.steps])


# ─── shared scan-act-verify base for the LLM-driven layers ───────────────────
class _LoopDriver:
    PATH = "base"

    def __init__(self, cua: CuaClient, gw: GatewayClient, cfg: DriverConfig):
        self.cua, self.gw, self.cfg = cua, gw, cfg
        self.steps: list[StepRecord] = []
        self.vision_calls = 0

    def _decide(self, turn: int):
        raise NotImplementedError

    def _dispatch(self, parsed: dict) -> str:
        raise NotImplementedError

    def run(self) -> DriverResult:
        for turn in range(1, self.cfg.max_steps + 1):
            parsed, res = self._decide(turn)
            if not parsed:
                self.steps.append(StepRecord(turn, "", {}, "error: no parsed output"))
                return self._result(False, "model returned no parseable action")
            verdict = parsed.get("verdict")
            thinking = parsed.get("thinking", "")
            if verdict == "done":
                self.steps.append(StepRecord(turn, thinking, parsed, "done",
                                             res.provider, res.model,
                                             res.input_tokens, res.output_tokens))
                return self._result(bool(parsed.get("success", True)),
                                    parsed.get("reason", "goal reached"))
            if verdict == "escalate":
                self.steps.append(StepRecord(turn, thinking, parsed, "escalate",
                                             res.provider, res.model,
                                             res.input_tokens, res.output_tokens))
                r = self._result(False, parsed.get("reason", "escalated"))
                r.escalate = True
                return r
            try:
                outcome = self._dispatch(parsed)
            except (CuaError, KeyError, ValueError) as e:
                outcome = f"error: {type(e).__name__}: {e}"
            self.steps.append(StepRecord(turn, thinking, parsed, outcome,
                                         res.provider, res.model,
                                         res.input_tokens, res.output_tokens))
        return self._result(False, f"step cap reached ({self.cfg.max_steps})")

    def _result(self, ok: bool, note: str) -> DriverResult:
        return DriverResult(ok, note, self.PATH, turns=len(self.steps),
                            steps=self.steps,
                            actions=[s.action for s in self.steps],
                            vision_calls=self.vision_calls)

    def _artifacts(self) -> Optional[Path]:
        if not self.cfg.artifacts_dir:
            return None
        d = Path(self.cfg.artifacts_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d


# ─── Layer 2b — a11y tree + cheap text LLM ───────────────────────────────────
class A11yDriver(_LoopDriver):
    PATH = "a11y"

    def _scan(self):
        state = self.cua.get_window_state(self.cfg.pid, self.cfg.window_id,
                                          capture_mode="som")
        P.precondition_guard(state, app_name=self.cfg.app_name)
        return state

    def _decide(self, turn: int):
        state = self._scan()
        self._last_state = state
        els = P.parse_elements(state)
        self._els = els
        d = self._artifacts()
        if d:
            (d / f"turn_{turn:02d}_legend.txt").write_text(
                P.legend(els), encoding="utf-8")
            png = P.screenshot_png(state)
            if png:
                (d / f"turn_{turn:02d}_raw.png").write_bytes(png)
        prompt = (
            f"GOAL: {self.cfg.goal}\n\n"
            f"APP: {self.cfg.app_name}\n"
            f"ACTIONABLE ELEMENTS ({len(els)}):\n{P.legend(els)}\n\n"
            f"RECENT ACTIONS:\n{_history(self.steps)}\n\n"
            f"What is the single next action?"
        )
        res = self.gw.chat(prompt, system=_A11Y_SYSTEM, schema=_A11Y_SCHEMA,
                           schema_name="AgentAction", max_tokens=512)
        return res.parsed, res

    def _dispatch(self, p: dict) -> str:
        t = p.get("type")
        pid, wid = self.cfg.pid, self.cfg.window_id
        if t == "click":
            self.cua.click(pid, window_id=wid, element_index=int(p["element_index"]),
                           session=self.cfg.session)
        elif t == "type":
            self.cua.type_text(pid, p.get("text", ""), window_id=wid,
                               element_index=int(p["element_index"]),
                               session=self.cfg.session)
        elif t == "key":
            self.cua.press_key(pid, p["key"], modifiers=p.get("modifiers"),
                               window_id=wid, session=self.cfg.session)
        else:
            return f"error: unknown type {t!r}"
        return "ok"


# ─── Layer 2* — Electron page path (CDP via Playwright connect_over_cdp) ─────
# JS enumerator: index the actionable/editable DOM nodes with their on-screen
# centre, so the LLM addresses elements by index (no selector guessing) and we
# click the centre to place the caret (Slate/contenteditable need a real click).
_ENUM_JS = r"""
() => {
  const sel = 'a[href],button,input,textarea,select,[role=textbox],[role=button],'
    + '[role=menuitem],[role=tab],[contenteditable="true"],[data-slate-editor="true"]';
  const out = [];
  const seen = new Set();
  document.querySelectorAll(sel).forEach(e => {
    const r = e.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return;
    if (r.bottom < 0 || r.top > innerHeight || r.right < 0 || r.left > innerWidth) return;
    const key = Math.round(r.x)+'_'+Math.round(r.y)+'_'+e.tagName;
    if (seen.has(key)) return; seen.add(key);
    const role = e.getAttribute('role') || (e.getAttribute('data-slate-editor') ? 'textbox' : '');
    const label = (e.getAttribute('aria-label') || e.getAttribute('placeholder')
                   || e.value || e.innerText || '').trim().slice(0, 60);
    out.push({i: out.length, tag: e.tagName.toLowerCase(), role,
              label, cx: Math.round(r.x + r.width/2), cy: Math.round(r.y + r.height/2)});
  });
  return out.slice(0, 80);
}
"""


class PageDriver:
    """Electron page path. The renderer is one opaque AXWebArea to the AX tree,
    so — exactly as the charter says the S9 Browser CDP cascade "borrows
    directly" — we attach to the app's remote-debugging port with Playwright
    `connect_over_cdp` and drive its DOM. (cua-driver's own `page` tool wedges
    the daemon on heavy Electron apps like Discord, so we use the CDP path the
    browser stack already proved.)

    A cheap text LLM reads a compact DOM legend and picks the next action by
    index (Layer-2b judgment over the DOM); dispatch is a real mouse click at
    the element centre + keystrokes, which is what a Slate composer needs.
    """
    PATH = "page"

    def __init__(self, cua, gw: GatewayClient, cfg: DriverConfig):
        self.cua, self.gw, self.cfg = cua, gw, cfg
        self.steps: list[StepRecord] = []

    def run(self) -> DriverResult:
        return asyncio.run(self._arun())

    async def _pick_page(self, browser):
        want = self.cfg.page_url_contains or ""
        for ctx in browser.contexts:
            for pg in ctx.pages:
                if want and want in pg.url and "updater" not in (await pg.title()).lower():
                    return pg
        # fall back to the first non-updater page
        for ctx in browser.contexts:
            for pg in ctx.pages:
                if "updater" not in (await pg.title()).lower():
                    return pg
        return None

    async def _arun(self) -> DriverResult:
        from playwright.async_api import async_playwright
        d = Path(self.cfg.artifacts_dir) if self.cfg.artifacts_dir else None
        if d:
            d.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as p:
            try:
                browser = await p.chromium.connect_over_cdp(self.cfg.cdp_url)
            except Exception as e:
                return DriverResult(False, f"CDP connect failed: {e}", self.PATH)
            pg = await self._pick_page(browser)
            if pg is None:
                return DriverResult(False, "no renderer target on CDP endpoint",
                                    self.PATH)

            # Deterministic setup: some apps need a view opened before the target
            # widget exists (Discord: open a DM so the composer mounts). Discord's
            # SPA is timing-sensitive, so retry across the first few DMs until the
            # composer actually appears.
            if self.cfg.setup == "discord_dm":
                composer_ok = False
                for attempt in range(6):
                    await pg.evaluate("""(i) => {
                      const links = Array.from(document.querySelectorAll('a[href^="/channels/@me/"]'))
                        .filter(a => /\\/channels\\/@me\\/\\d+/.test(a.getAttribute('href')));
                      if (links[i]) links[i].click();
                    }""", min(attempt, 3))
                    try:
                        await pg.wait_for_selector('[role=textbox]', timeout=6000)
                        composer_ok = True
                        break
                    except Exception:
                        await asyncio.sleep(1.5)
                if not composer_ok:
                    return DriverResult(False, "discord: no message composer "
                                        "appeared after opening DMs", self.PATH)
                await asyncio.sleep(1.0)

            # Focused judgment: ONE cheap LLM call reads the DOM legend and picks
            # WHICH element is the message composer (Layer-2b judgment over the
            # DOM). Then we type deterministically — a real mouse click at the
            # element centre places the Slate caret, then keystrokes — which
            # removes the multi-turn variance that made the plain loop flaky. A
            # CSS `[role=textbox]` fallback guarantees the draft lands.
            els = await pg.evaluate(_ENUM_JS)
            legend = "\n".join(
                f'[{e["i"]}]<{e["tag"]} role="{e["role"]}">{e["label"]}</{e["tag"]}>'
                for e in els)
            if d:
                (d / "turn_01_legend.txt").write_text(legend, encoding="utf-8")
                try:
                    (d / "turn_01_raw.png").write_bytes(await pg.screenshot())
                except Exception:
                    pass
            res = self.gw.chat(
                f"GOAL: {self.cfg.goal}\nAPP (Electron): {self.cfg.app_name}\n"
                f"DOM ELEMENTS ({len(els)}):\n{legend}\n\n"
                "Return the element_index of the MESSAGE COMPOSER — the editable "
                "text box where a chat message is typed (role=\"textbox\"). "
                "verdict=act, type=type.",
                system=("You identify the message composer in an Electron chat "
                        "app's DOM. Return JSON: verdict=act, type=type, "
                        "element_index=<the composer's index from the legend>."),
                schema=_A11Y_SCHEMA, schema_name="AgentAction", max_tokens=200)
            parsed = res.parsed or {}
            idx = parsed.get("element_index")
            el = next((e for e in els if e["i"] == idx), None)
            draft = self.cfg.draft_text or ""
            if el:
                await pg.mouse.click(el["cx"], el["cy"])     # place Slate caret
                await pg.keyboard.type(draft, delay=15)
            self.steps.append(StepRecord(
                1, parsed.get("thinking", ""), parsed,
                f"typed into element_index={idx}" if el else "no composer index",
                res.provider, res.model, res.input_tokens, res.output_tokens))
            await asyncio.sleep(0.6)

            # Fallback: if the LLM's pick didn't land the text, click the CSS
            # composer centre and type.
            cur = await pg.evaluate(
                "() => { const e=document.querySelector('[role=textbox]');"
                " return e ? (e.innerText||'').trim() : ''; }")
            if draft.strip() and draft.strip() not in cur:
                box = await pg.evaluate(
                    "() => { const e=document.querySelector('[role=textbox]');"
                    " if(!e) return null; const r=e.getBoundingClientRect();"
                    " return {x:r.x+r.width/2, y:r.y+r.height/2}; }")
                if box:
                    await pg.mouse.click(box["x"], box["y"])
                    await pg.keyboard.type(draft, delay=15)
                    self.steps.append(StepRecord(
                        2, "css fallback", {"type": "type", "selector": "[role=textbox]"},
                        "css fallback type"))
                    await asyncio.sleep(0.6)

            # Verify: read ONLY the composer's own text (never the conversation).
            composer_text = await pg.evaluate(
                "() => { const e=document.querySelector('[role=textbox]');"
                " return e ? (e.innerText||'').trim() : ''; }")
            draft = (self.cfg.draft_text or "").strip()
            ok = bool(draft) and draft in composer_text
            if d:
                (d / "verify.txt").write_text(
                    f"draft={draft!r}\ncomposer={composer_text!r}\nverified={ok}\n",
                    encoding="utf-8")
            # connect_over_cdp: closing only detaches Playwright; the app keeps running.
            await browser.close()
            note = (f"composer holds draft (verified)" if ok
                    else "draft not confirmed in composer")
            return DriverResult(ok, note, self.PATH, turns=len(self.steps),
                                steps=self.steps,
                                actions=[s.action for s in self.steps])


# ─── Layer 3 — vision (set-of-marks over a coordinate grid) ──────────────────
def _grid_annotate(png: bytes, step: int = 160) -> bytes:
    """Overlay a labelled coordinate grid — the canvas has no AX elements to
    mark, so the grid gives the VLM anchors to estimate click pixels from."""
    img = Image.open(BytesIO(png)).convert("RGB")
    draw = ImageDraw.Draw(img, "RGBA")
    W, H = img.size
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 16)
    except (OSError, IOError):
        font = ImageFont.load_default()
    for x in range(0, W, step):
        draw.line([(x, 0), (x, H)], fill=(255, 0, 0, 90), width=1)
    for y in range(0, H, step):
        draw.line([(0, y), (W, y)], fill=(255, 0, 0, 90), width=1)
    for x in range(0, W, step):
        for y in range(0, H, step):
            lbl = f"{x},{y}"
            draw.rectangle((x, y, x + 46, y + 16), fill=(0, 0, 0, 150))
            draw.text((x + 2, y + 1), lbl, fill=(255, 255, 0), font=font)
    out = BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


class VisionDriver(_LoopDriver):
    PATH = "vision"

    def _decide(self, turn: int):
        state = self.cua.get_window_state(self.cfg.pid, self.cfg.window_id,
                                          capture_mode="vision")
        png = P.screenshot_png(state)
        if not png:
            return None, _empty_res()
        marked = _grid_annotate(png)
        self.vision_calls += 1
        d = self._artifacts()
        if d:
            (d / f"turn_{turn:02d}_raw.png").write_bytes(png)
            (d / f"turn_{turn:02d}_marked.png").write_bytes(marked)
            (d / f"turn_{turn:02d}_legend.txt").write_text(
                "vision layer — coordinate grid overlay (screenshot pixels)",
                encoding="utf-8")
        import base64
        data_url = "data:image/png;base64," + base64.b64encode(marked).decode()
        prompt = (
            f"GOAL: {self.cfg.goal}\n\nAPP: {self.cfg.app_name}\n"
            f"The image is a screenshot with a coordinate grid (labels are "
            f"screenshot pixels). RECENT ACTIONS:\n{_history(self.steps)}\n\n"
            f"What is the single next action?"
        )
        res = self.gw.vision(data_url, prompt, system=_VISION_SYSTEM,
                             schema=_VISION_SCHEMA, schema_name="AgentAction",
                             max_tokens=512)
        if d:
            import json as _j
            (d / f"turn_{turn:02d}_action.json").write_text(
                _j.dumps(res.parsed or {"raw": res.text}), encoding="utf-8")
        return res.parsed, res

    def _dispatch(self, p: dict) -> str:
        t = p.get("type")
        pid, wid = self.cfg.pid, self.cfg.window_id
        if t in ("click", "double_click"):
            self.cua.call("double_click" if t == "double_click" else "click", {
                "pid": pid, "window_id": wid,
                "x": int(p["x"]), "y": int(p["y"]),
                **({"session": self.cfg.session} if self.cfg.session else {}),
            })
        elif t == "drag":
            self.cua.call("drag", {
                "pid": pid, "window_id": wid,
                "from_x": int(p["from_x"]), "from_y": int(p["from_y"]),
                "to_x": int(p["to_x"]), "to_y": int(p["to_y"]),
                **({"session": self.cfg.session} if self.cfg.session else {}),
            })
        elif t == "key":
            self.cua.press_key(pid, p["key"], window_id=wid, session=self.cfg.session)
        elif t == "hotkey":
            self.cua.hotkey(pid, p["keys"], window_id=wid, session=self.cfg.session)
        else:
            return f"error: unknown type {t!r}"
        return "ok"


def _empty_res():
    from .llm import GatewayResult
    return GatewayResult(None, "", "", "", 0, 0, 0)
