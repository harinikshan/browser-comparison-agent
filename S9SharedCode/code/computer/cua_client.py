"""The single place that speaks to `cua-driver`.

Everything the skill knows about the driver's wire format lives here — if the
CLI surface ever shifts, this is the one file to reconcile. We shell out to
`cua-driver call <tool> '<json-args>'` (the same surface a human operator uses;
the daemon holds the per-window element-index cache behind it).

Two response shapes, learned by probing the 0.6.x CLI:
  * state tools (list_apps, get_window_state, launch_app) print JSON on stdout;
  * action tools (press_key, hotkey, click, type_text) print a human line like
    "✅ Pressed 5 on pid 123." on success or "press_key failed: …" on error.

`call()` normalises both into a dict: parsed JSON when possible, else
`{"ok": bool, "text": <stdout>}`. `ok` is False when the process exits non-zero
or the text carries a failure marker, so callers branch on one field.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any, Optional


class CuaError(RuntimeError):
    """A cua-driver call failed (non-zero exit or an error marker in output)."""


class PreconditionError(RuntimeError):
    """A layer's precondition is unmet — the §8 "traps that look the same"
    guard. Carries the actionable checklist so a failed run explains itself."""


def _find_binary() -> str:
    # Installed by the trycua one-liner into ~/.local/bin; fall back to PATH.
    cand = os.path.expanduser("~/.local/bin/cua-driver")
    if os.path.exists(cand):
        return cand
    found = shutil.which("cua-driver")
    if found:
        return found
    raise CuaError(
        "cua-driver binary not found. Install it:\n"
        '  /bin/bash -c "$(curl -fsSL '
        'https://raw.githubusercontent.com/trycua/cua/main/'
        'libs/cua-driver/scripts/install.sh)"'
    )


# Success lines the action tools emit; anything else with these tokens is a fail.
_ERROR_MARKERS = ("failed:", "error:", "not found", "unknown key", "unavailable")


class CuaClient:
    """Thin, synchronous wrapper. One process per call — fine at desktop
    interaction rates and far simpler than holding the UDS open ourselves."""

    def __init__(self, binary: Optional[str] = None, timeout: float = 60.0):
        self.binary = binary or _find_binary()
        self.timeout = timeout

    # ── daemon lifecycle ────────────────────────────────────────────────────
    def ensure_daemon(self) -> None:
        """§4 shape: start the daemon once per session if it isn't already up.
        The daemon holds the element-index cache; every element-addressed call
        needs it running."""
        r = subprocess.run([self.binary, "status"], capture_output=True, text=True)
        if r.returncode == 0 and "running" in (r.stdout + r.stderr).lower():
            return
        # LaunchServices launch so TCC grants attribute to com.trycua.driver
        # (a terminal-bound grant silently fails later — §8.1).
        subprocess.Popen(["open", "-n", "-g", "-a", "CuaDriver", "--args", "serve"])
        time.sleep(2.0)

    def permissions_ok(self) -> bool:
        r = subprocess.run([self.binary, "permissions", "status", "--json"],
                           capture_output=True, text=True)
        try:
            d = json.loads(r.stdout or "{}")
        except json.JSONDecodeError:
            return False
        return bool(d.get("accessibility")) and bool(d.get("screen_recording"))

    # ── generic call ────────────────────────────────────────────────────────
    def call(self, tool: str, args: Optional[dict] = None) -> dict:
        payload = json.dumps(args or {})
        r = subprocess.run(
            [self.binary, "call", tool, payload],
            capture_output=True, text=True, timeout=self.timeout,
        )
        out = (r.stdout or "").strip()
        err = (r.stderr or "").strip()
        # State tools → JSON.
        try:
            parsed = json.loads(out)
            if isinstance(parsed, dict):
                return parsed
            return {"result": parsed, "ok": True}
        except json.JSONDecodeError:
            pass
        # Action tools → human line. Decide ok/fail.
        blob = (out + "\n" + err).lower()
        ok = r.returncode == 0 and not any(m in blob for m in _ERROR_MARKERS)
        if not ok:
            raise CuaError(f"{tool} failed: {out or err!r}")
        return {"ok": True, "text": out}

    # ── typed helpers (names/shapes verified against `cua-driver describe`) ──
    def list_apps(self) -> list[dict]:
        return self.call("list_apps", {}).get("apps", [])

    def launch_app(self, *, bundle_id: Optional[str] = None,
                   name: Optional[str] = None,
                   electron_debugging_port: Optional[int] = None) -> dict:
        args: dict[str, Any] = {}
        if bundle_id:
            args["bundle_id"] = bundle_id
        if name:
            args["name"] = name
        if electron_debugging_port is not None:
            args["electron_debugging_port"] = electron_debugging_port
        return self.call("launch_app", args)

    def kill_app(self, pid: int) -> dict:
        return self.call("kill_app", {"pid": pid})

    def list_windows(self) -> list[dict]:
        return self.call("list_windows", {}).get("windows", [])

    def find_window(self, pid: int, *, retries: int = 4,
                    delay: float = 0.4) -> Optional[int]:
        """Resolve the main window_id for a pid. get_window_state REQUIRES a
        window_id, and a just-launched (esp. background-launched) window may not
        be realised yet, so retry briefly. Prefer a window with a non-empty
        title (the real UI window) over shadow/helper layers."""
        for _ in range(retries):
            wins = [w for w in self.list_windows() if w.get("pid") == pid]
            titled = [w for w in wins if (w.get("title") or "").strip()]
            pick = (titled or wins)
            if pick:
                return int(pick[0]["window_id"])
            time.sleep(delay)
        return None

    def activate(self, app_name: str) -> None:
        """The §8.2 background-launch workaround: launch_app does NOT steal
        focus, so the window isn't realised in the AX hierarchy yet. AppleScript
        activate + settle. `bring_to_front` is Windows-only and errors here."""
        subprocess.run(
            ["osascript", "-e", f'tell application "{app_name}" to activate'],
            capture_output=True, text=True,
        )
        time.sleep(0.6)

    def get_window_state(self, pid: int, window_id: Optional[int] = None, *,
                         capture_mode: str = "som", query: Optional[str] = None,
                         max_elements: Optional[int] = None) -> dict:
        """One scan == one turn. capture_mode: som=AX+screenshot (default),
        vision=screenshot only, ax=AX only (no screenshot, cheapest)."""
        args: dict[str, Any] = {"pid": pid, "capture_mode": capture_mode}
        if window_id is not None:
            args["window_id"] = window_id
        if query:
            args["query"] = query
        if max_elements is not None:
            args["max_elements"] = max_elements
        return self.call("get_window_state", args)

    def click(self, pid: int, *, window_id: Optional[int] = None,
              element_index: Optional[int] = None,
              x: Optional[float] = None, y: Optional[float] = None,
              session: Optional[str] = None) -> dict:
        args: dict[str, Any] = {"pid": pid}
        if element_index is not None:
            args["element_index"] = element_index
            if window_id is not None:
                args["window_id"] = window_id
        elif x is not None and y is not None:
            args["x"], args["y"] = x, y
            if window_id is not None:
                args["window_id"] = window_id
        if session:
            args["session"] = session
        return self.call("click", args)

    def type_text(self, pid: int, text: str, *, window_id: Optional[int] = None,
                  element_index: Optional[int] = None,
                  session: Optional[str] = None) -> dict:
        args: dict[str, Any] = {"pid": pid, "text": text}
        if element_index is not None:
            args["element_index"] = element_index
            if window_id is not None:
                args["window_id"] = window_id
        if session:
            args["session"] = session
        return self.call("type_text", args)

    def press_key(self, pid: int, key: str, *, modifiers: Optional[list] = None,
                  window_id: Optional[int] = None,
                  element_index: Optional[int] = None,
                  session: Optional[str] = None) -> dict:
        args: dict[str, Any] = {"pid": pid, "key": key}
        if modifiers:
            args["modifiers"] = modifiers
        if window_id is not None:
            args["window_id"] = window_id
        if element_index is not None:
            args["element_index"] = element_index
        if session:
            args["session"] = session
        return self.call("press_key", args)

    def hotkey(self, pid: int, keys: list, *, window_id: Optional[int] = None,
               session: Optional[str] = None) -> dict:
        args: dict[str, Any] = {"pid": pid, "keys": keys}
        if window_id is not None:
            args["window_id"] = window_id
        if session:
            args["session"] = session
        return self.call("hotkey", args)

    def page(self, pid: int, action: str, *, css_selector: Optional[str] = None,
             javascript: Optional[str] = None,
             attributes: Optional[list] = None) -> dict:
        args: dict[str, Any] = {"pid": pid, "action": action}
        if css_selector is not None:
            args["css_selector"] = css_selector
        if javascript is not None:
            args["javascript"] = javascript
        if attributes is not None:
            args["attributes"] = attributes
        return self.call("page", args)

    # ── recording / session ────────────────────────────────────────────────
    def start_session(self, session: str) -> dict:
        return self.call("start_session", {"session": session})

    def end_session(self, session: str) -> dict:
        return self.call("end_session", {"session": session})

    def start_recording(self, output_dir: str, *, record_video: bool = False) -> dict:
        return self.call("start_recording",
                         {"output_dir": output_dir, "record_video": record_video})

    def stop_recording(self) -> dict:
        return self.call("stop_recording", {})

    def replay_trajectory(self, trajectory_dir: str, *, delay_ms: int = 500) -> dict:
        # NB: the driver's arg is `dir` (not `trajectory_dir`).
        return self.call("replay_trajectory",
                         {"dir": trajectory_dir, "delay_ms": delay_ms})
