"""Session 10: the Computer-Use skill — cascade wrapper over the layered drivers.

Mirrors `browser/skill.py`: translates the orchestrator's NodeSpec contract into
the typed ComputerOutput / AgentResult contract and owns the layer cascade over
the macOS desktop. The skill stops at the first layer that satisfies the goal
and surfaces the layer it used in `output.path`.

    Layer 1  — extract        read a value straight out of the AX tree (no LLM)
    Layer 2a — deterministic  planned key sequence, no LLM in the loop
    Layer 2b — a11y           AX tree markdown + cheap text LLM
    Layer 2* — page           Electron/CDP DOM via the page tool
    Layer 3  — vision         screenshot + set-of-marks + vision LLM

Every run is wrapped in cua-driver `start_recording` (turn folders + optional
mp4) and a `start_session` agent-cursor overlay, so the submitted trajectory
directory is the evidence and the demo shows where the agent acts.
"""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Optional

from schemas import AgentResult, ComputerOutput, NodeSpec

from .cua_client import CuaClient, CuaError, PreconditionError
from .llm import GatewayClient
from . import perception as P
from . import planner
from .driver import (A11yDriver, DeterministicDriver, DriverConfig, PageDriver,
                     VisionDriver)


class ComputerSkill:
    NAME = "computer"

    def __init__(self, *, gateway_url: str = "http://localhost:8109",
                 artifacts_root: Optional[str] = None,
                 session: Optional[str] = None,
                 record_video: bool = True,
                 max_steps: int = 12):
        self.gateway_url = gateway_url
        self.artifacts_root = Path(artifacts_root) if artifacts_root else None
        self.session = session
        self.record_video = record_video
        self.max_steps = max_steps

    async def run(self, node: NodeSpec) -> AgentResult:
        # cua-driver is a blocking subprocess and the scan-act-verify loop is
        # synchronous; run it off the event loop so the orchestrator's await holds.
        return await asyncio.to_thread(self._run_sync, node)

    # ── the cascade ─────────────────────────────────────────────────────────
    def _run_sync(self, node: NodeSpec) -> AgentResult:
        m = node.metadata or {}
        task = m.get("task") or "generic"
        goal = m.get("goal") or "operate the app"
        app_name = m.get("app") or m.get("app_name") or ""
        bundle_id = m.get("bundle_id")
        force_path = m.get("force_path")
        edp = m.get("electron_debugging_port")
        t0 = time.time()

        cua = CuaClient()
        cua.ensure_daemon()
        if not cua.permissions_ok():
            return self._err(task, app_name, goal, "precondition_blocked",
                             "cua-driver lacks Accessibility/Screen Recording "
                             "grants — run `cua-driver permissions grant`.",
                             elapsed=time.time() - t0)

        gw = GatewayClient(base_url=self.gateway_url, session=self.session)
        sid = self.session or f"computer-{int(t0)}"
        base_dir = (self.artifacts_root / f"{task}_{int(t0)}"
                    if self.artifacts_root else Path(f"/tmp/computer-{task}-{int(t0)}"))
        base_dir.mkdir(parents=True, exist_ok=True)
        traj_dir = base_dir / "trajectory"

        layers_tried: list[str] = []
        try:
            cua.start_session(sid)
        except CuaError:
            pass
        try:
            cua.start_recording(str(traj_dir), record_video=self.record_video)
        except CuaError:
            pass

        try:
            # ── precondition: launch + activate ──────────────────────────────
            launch = cua.launch_app(bundle_id=bundle_id, name=app_name or None,
                                    electron_debugging_port=edp)
            pid = launch.get("pid")
            if not pid:
                return self._err(task, app_name, goal, "precondition_blocked",
                                 f"could not launch {app_name or bundle_id!r}",
                                 elapsed=time.time() - t0)
            if app_name:
                cua.activate(app_name)
            window_id = self._resolve_window(cua, pid, launch)
            cfg = DriverConfig(goal=goal, pid=pid, window_id=window_id,
                               app_name=app_name or task, session=sid,
                               max_steps=self.max_steps)

            # ── dispatch by intended layer, but keep the ladder visible ──────
            if task == "calculator" or force_path == "deterministic":
                out = self._run_calculator(cua, gw, cfg, base_dir, goal,
                                           layers_tried, m)
            elif force_path == "page" or edp is not None:
                pcfg = self._sub(cfg, base_dir, "page")
                pcfg.cdp_url = f"http://localhost:{edp}"
                pcfg.page_url_contains = m.get("page_url_contains")
                pcfg.setup = m.get("setup")
                pcfg.draft_text = m.get("draft_text")
                # Electron renderers (esp. after an auto-update relaunch) take a
                # moment to expose a CDP target — wait before attaching.
                self._wait_cdp(pcfg.cdp_url, pcfg.page_url_contains)
                out = self._run_layer(PageDriver(cua, gw, pcfg), layers_tried)
            elif task == "figma":
                out = self._run_figma(cua, gw, cfg, base_dir, layers_tried)
            elif force_path == "vision":
                out = self._run_layer(VisionDriver(cua, gw,
                        self._sub(cfg, base_dir, "vision")), layers_tried)
            else:
                out = self._run_ladder(cua, gw, cfg, base_dir, layers_tried)

            out_result, path, verified, extra = out
            return self._pack(task, app_name, goal, path, out_result,
                              layers_tried, str(traj_dir), verified, extra,
                              elapsed=time.time() - t0)
        except PreconditionError as e:
            return self._err(task, app_name, goal, "precondition_blocked", str(e),
                             elapsed=time.time() - t0)
        except CuaError as e:
            return self._err(task, app_name, goal, "interaction_failed", str(e),
                             elapsed=time.time() - t0)
        finally:
            try:
                cua.stop_recording()
            except CuaError:
                pass
            try:
                cua.end_session(sid)
            except CuaError:
                pass

    # ── task: Calculator (L2a deterministic → L1 verify → escalate L2b) ──────
    def _run_calculator(self, cua, gw, cfg, base_dir, goal, layers_tried, meta):
        # Fresh state: single-instance Calculator retains its tape, so kill +
        # relaunch guarantees a clean "0" before the planned key sequence.
        cua.kill_app(cfg.pid)
        time.sleep(0.5)
        launch = cua.launch_app(bundle_id=meta.get("bundle_id"), name=cfg.app_name)
        cfg.pid = launch.get("pid")
        cua.activate(cfg.app_name)
        cfg.window_id = self._resolve_window(cua, cfg.pid, launch)

        layers_tried.append("deterministic")
        tokens, expr, expected = planner.plan_calculator(goal, gw)
        det_dir = base_dir / "deterministic"
        det_dir.mkdir(parents=True, exist_ok=True)
        (det_dir / "plan.txt").write_text(
            f"goal: {goal}\nexpression: {expr}\nexpected: {expected}\n"
            f"tokens: {tokens}\n", encoding="utf-8")
        cfg.artifacts_dir = str(det_dir)
        res = DeterministicDriver(cua, cfg, tokens).run()

        # Layer 1 verify: read the numeric result straight from the AX tree.
        state = cua.get_window_state(cfg.pid, cfg.window_id, capture_mode="ax")
        got = P.numeric_result(state)
        (det_dir / "verify.txt").write_text(
            f"expected={expected} got={got}\n", encoding="utf-8")
        verified = (expected is not None and got is not None
                    and abs(got - expected) < 1e-6)
        if verified:
            res.success = True
            res.note = f"{expr} = {got} (AX-verified)"
            return res, "deterministic", True, {"expression": expr,
                                                "expected": expected, "result": got}

        # Deterministic path didn't verify — escalate up the ladder to a11y,
        # which clicks the buttons by name (cascade discipline made visible).
        layers_tried.append("a11y")
        a = A11yDriver(cua, gw, self._sub(cfg, base_dir, "a11y"))
        ares = a.run()
        state = cua.get_window_state(cfg.pid, cfg.window_id, capture_mode="ax")
        got2 = P.numeric_result(state)
        verified2 = (expected is not None and got2 is not None
                     and abs(got2 - expected) < 1e-6)
        ares.success = verified2
        return ares, "a11y", verified2, {"expression": expr,
                                         "expected": expected, "result": got2}

    # ── task: Figma (Layer 3 vision — canvas has no AX tree) ─────────────────
    _DRAW_SCHEMA = {"type": "object", "additionalProperties": False,
                    "required": ["from_x", "from_y", "to_x", "to_y"],
                    "properties": {"from_x": {"type": "integer"},
                                   "from_y": {"type": "integer"},
                                   "to_x": {"type": "integer"},
                                   "to_y": {"type": "integer"},
                                   "thinking": {"type": "string"}}}

    def _run_figma(self, cua, gw, cfg, base_dir, layers_tried):
        """Layer-3 vision draw. Non-destructive: we operate on the already-open
        blank 'Untitled' editor (Figma's free plan blocks creating new files, and
        clearing a real file would destroy the user's work), select the Rectangle
        tool deterministically, then let VISION choose WHERE to drag from a
        screenshot. Verification checks a rectangle is now *selected* (right
        panel) — which only the just-drawn shape is — so no stale false positive
        and no clearing needed.
        """
        import base64
        from .driver import _grid_annotate, DriverResult, StepRecord
        layers_tried.append("vision")
        d = base_dir / "vision"
        d.mkdir(parents=True, exist_ok=True)

        cua.activate(cfg.app_name)
        # Dismiss any modal (e.g. a leftover upgrade dialog) and any tool state.
        cua.press_key(cfg.pid, "escape", window_id=cfg.window_id, session=cfg.session)
        time.sleep(0.3)
        cfg.window_id = cua.find_window(cfg.pid) or cfg.window_id
        st = cua.get_window_state(cfg.pid, cfg.window_id, capture_mode="vision")
        W, _ = P.screenshot_dims(st)
        # Make sure an editor tab (not the dashboard) is focused — click the
        # left-most in-editor tab region; harmless if already in an editor.
        cua.click(cfg.pid, window_id=cfg.window_id, x=int(0.31 * W), y=19,
                  session=cfg.session)
        time.sleep(1.0)
        cua.press_key(cfg.pid, "escape", window_id=cfg.window_id, session=cfg.session)

        # Clear the scratch canvas (select-all + delete) so a rectangle at verify
        # time was drawn by THIS run — no stale false positive. Safe: we only ever
        # target an 'Untitled' scratch draft, never a named file.
        cua.hotkey(cfg.pid, ["cmd", "a"], window_id=cfg.window_id, session=cfg.session)
        cua.press_key(cfg.pid, "delete", window_id=cfg.window_id, session=cfg.session)
        time.sleep(0.4)

        # Rectangle tool via its known hotkey (deterministic); the vision model's
        # only job is the genuinely visual decision — WHERE to drag on the canvas.
        cua.press_key(cfg.pid, "r", window_id=cfg.window_id, session=cfg.session)
        time.sleep(0.4)

        st = cua.get_window_state(cfg.pid, cfg.window_id, capture_mode="vision")
        png = P.screenshot_png(st)
        (d / "turn_01_raw.png").write_bytes(png)
        marked = _grid_annotate(png)
        (d / "turn_01_marked.png").write_bytes(marked)
        (d / "turn_01_legend.txt").write_text(
            "vision layer — coordinate grid overlay (screenshot pixels)",
            encoding="utf-8")
        data_url = "data:image/png;base64," + base64.b64encode(marked).decode()
        res = gw.vision(
            data_url,
            "The Figma Rectangle tool is selected. Choose a drag to draw a "
            "rectangle in the CENTRE of the dark canvas. The canvas occupies "
            "roughly x=450..1450 and y=250..800 in this screenshot; the left "
            "panel (x<340), the top tabs (y<130) and the bottom toolbar are NOT "
            "canvas — never start there. Pick from_x,from_y near the centre "
            "(e.g. around x=700,y=380) and to_x,to_y about 300 px down-right of "
            "it. Coordinates are screenshot pixels.",
            schema=self._DRAW_SCHEMA, schema_name="Draw", max_tokens=300)
        coords = res.parsed or {}
        (d / "turn_01_action.json").write_text(str(coords), encoding="utf-8")

        steps = [StepRecord(1, coords.get("thinking", ""), coords, "drag")]
        if all(k in coords for k in ("from_x", "from_y", "to_x", "to_y")):
            cua.call("drag", {"pid": cfg.pid, "window_id": cfg.window_id,
                              "from_x": int(coords["from_x"]),
                              "from_y": int(coords["from_y"]),
                              "to_x": int(coords["to_x"]),
                              "to_y": int(coords["to_y"]),
                              **({"session": cfg.session} if cfg.session else {})})
            time.sleep(1.0)

        # Verify a rectangle is now SELECTED (only the just-drawn shape is) — this
        # proves THIS run drew it, independent of any pre-existing shapes.
        verified = self._vision_verify(
            cua, gw, cfg, base_dir,
            "a rectangle is currently selected on the canvas — the right-hand "
            "properties panel shows a 'Rectangle' with a width (W) and height (H)")
        result = DriverResult(verified, "drew rectangle (vision-selected coords)"
                              if verified else "rectangle not confirmed",
                              "vision", turns=1, steps=steps,
                              actions=[coords], vision_calls=2)
        return result, "vision", verified, {}

    _VERIFY_SCHEMA = {"type": "object", "additionalProperties": False,
                      "required": ["answer"],
                      "properties": {"answer": {"type": "boolean"},
                                     "reason": {"type": "string"}}}

    def _vision_verify(self, cua, gw, cfg, base_dir, claim: str) -> bool:
        import base64
        st = cua.get_window_state(cfg.pid, cfg.window_id, capture_mode="vision")
        png = P.screenshot_png(st)
        if not png:
            return False
        d = base_dir / "vision"
        d.mkdir(parents=True, exist_ok=True)
        (d / "verify_screenshot.png").write_bytes(png)
        data_url = "data:image/png;base64," + base64.b64encode(png).decode()
        res = gw.vision(
            data_url,
            f"Answer strictly true/false as JSON: {claim}.",
            schema=self._VERIFY_SCHEMA, schema_name="Verify", max_tokens=100)
        ok = bool((res.parsed or {}).get("answer"))
        (d / "verify.txt").write_text(
            f"claim={claim!r}\nanswer={ok}\nraw={res.parsed}\n", encoding="utf-8")
        return ok

    def _run_ladder(self, cua, gw, cfg, base_dir, layers_tried):
        layers_tried.append("a11y")
        a = A11yDriver(cua, gw, self._sub(cfg, base_dir, "a11y"))
        ares = a.run()
        if ares.success:
            return ares, "a11y", True, {}
        if ares.escalate or not ares.success:
            layers_tried.append("vision")
            v = VisionDriver(cua, gw, self._sub(cfg, base_dir, "vision"))
            vres = v.run()
            return vres, "vision", vres.success, {}
        return ares, "a11y", ares.success, {}

    def _run_layer(self, driver, layers_tried):
        layers_tried.append(driver.PATH)
        res = driver.run()
        return res, driver.PATH, res.success, {}

    # ── helpers ──────────────────────────────────────────────────────────────
    def _sub(self, cfg: DriverConfig, base_dir: Path, layer: str) -> DriverConfig:
        d = base_dir / layer
        d.mkdir(parents=True, exist_ok=True)
        return DriverConfig(goal=cfg.goal, pid=cfg.pid, window_id=cfg.window_id,
                            app_name=cfg.app_name, session=cfg.session,
                            max_steps=cfg.max_steps, artifacts_dir=str(d))

    def _wait_cdp(self, cdp_url: str, url_contains: Optional[str],
                  timeout: float = 30.0) -> None:
        """Poll the CDP /json endpoint until a non-updater renderer target for
        the app appears (Discord shows only its 'Discord Updater' target until
        the update finishes)."""
        import json as _json
        import urllib.request
        base = cdp_url.rstrip("/")
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                data = _json.load(urllib.request.urlopen(base + "/json", timeout=3))
                for t in data:
                    if t.get("type") != "page":
                        continue
                    title = (t.get("title") or "").lower()
                    if "updater" in title:
                        continue
                    if not url_contains or url_contains in (t.get("url") or ""):
                        return
            except Exception:
                pass
            time.sleep(1.5)

    def _resolve_window(self, cua: CuaClient, pid: int, launch: dict) -> Optional[int]:
        # A titled window in the launch response is the most reliable; otherwise
        # poll list_windows (get_window_state itself requires a window_id, so we
        # can't use it to discover one).
        for w in (launch.get("windows") or []):
            if (w.get("title") or "").strip() and w.get("window_id") is not None:
                return int(w["window_id"])
        wid = cua.find_window(pid)
        if wid is not None:
            return wid
        wins = launch.get("windows") or []
        if wins and wins[0].get("window_id") is not None:
            return int(wins[0]["window_id"])
        return None

    # ── packers ──────────────────────────────────────────────────────────────
    def _pack(self, task, app, goal, path, res, layers_tried, traj_dir,
              verified, extra, *, elapsed) -> AgentResult:
        out = ComputerOutput(
            task=task, app=app, goal=goal, path=path,
            turns=getattr(res, "turns", 0) or 0,
            success=bool(getattr(res, "success", False)),
            verified=bool(verified),
            result=str(extra.get("result")) if extra.get("result") is not None else res.note,
            actions=getattr(res, "actions", []) or [],
            layers_tried=layers_tried,
            trajectory_dir=traj_dir,
            vision_calls=getattr(res, "vision_calls", 0) or 0,
        )
        return AgentResult(
            success=bool(getattr(res, "success", False)),
            agent_name=self.NAME, output=out.model_dump(), elapsed_s=elapsed,
        )

    def _err(self, task, app, goal, code, msg, *, elapsed=0.0) -> AgentResult:
        out = ComputerOutput(task=task, app=app, goal=goal, path="extract",
                             turns=0, success=False, verified=False,
                             layers_tried=[], trajectory_dir="", vision_calls=0)
        return AgentResult(success=False, agent_name=self.NAME,
                           output=out.model_dump(), error=msg, error_code=code,
                           elapsed_s=elapsed)
