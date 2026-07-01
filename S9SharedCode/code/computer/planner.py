"""Goal decomposition for the deterministic layer (Layer-2a's cost knob).

The charter is explicit that Layer 2a still wants "some LLM pushing these hotkeys
in order" — the model plans, the loop just fires keys. So: a cheap text LLM
turns the natural-language goal into a normalised infix arithmetic string; a
deterministic tokenizer maps that string to the verified macOS-Calculator
keymap; and Python evaluates the same string to get the expected result for
zero-cost verification. No model call happens inside the press loop.

Keymap verified empirically against Calculator on macOS 15:
    digits/·      press_key           +  →  shift+=
    -             press_key '-'        ×  →  shift+8
    /             press_key '/'        =  →  press_key 'return'
"""
from __future__ import annotations

import re
from typing import Optional

from .llm import GatewayClient

_EXPR_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["expression"],
    "properties": {
        "expression": {
            "type": "string",
            "description": "Normalised infix arithmetic, digits and + - * / . only",
        },
    },
}

_EXPR_SYSTEM = (
    "Extract the arithmetic the user wants computed and return it as a single "
    "normalised infix expression using only digits, a decimal point, and the "
    "operators + - * / (use * for multiply, / for divide). No spaces, no "
    "equals sign, no words. Example: goal 'twelve times thirty-four plus 56' "
    "-> '12*34+56'."
)

# token char -> keymap entry
_KEYMAP = {
    "+": {"kind": "hotkey", "keys": ["shift", "="]},
    "-": {"kind": "press_key", "key": "-"},
    "*": {"kind": "hotkey", "keys": ["shift", "8"]},
    "/": {"kind": "press_key", "key": "/"},
    ".": {"kind": "press_key", "key": "."},
}
_EQUALS = {"kind": "press_key", "key": "return"}

_VALID = re.compile(r"^[0-9.+\-*/]+$")


def plan_calculator(goal: str, gw: GatewayClient) -> tuple[list[dict], str, Optional[float]]:
    """Return (key_tokens, expression, expected_value). Raises ValueError if the
    LLM emits something that isn't a clean arithmetic expression."""
    res = gw.chat(f"GOAL: {goal}", system=_EXPR_SYSTEM, schema=_EXPR_SCHEMA,
                  schema_name="Expr", max_tokens=64)
    expr = ((res.parsed or {}).get("expression") or "").replace(" ", "")
    expr = expr.replace("x", "*").replace("×", "*").replace("÷", "/")
    if not expr or not _VALID.match(expr):
        raise ValueError(f"planner returned non-arithmetic expression: {expr!r}")

    tokens: list[dict] = []
    for ch in expr:
        if ch.isdigit():
            tokens.append({"kind": "press_key", "key": ch})
        elif ch in _KEYMAP:
            tokens.append(_KEYMAP[ch])
        else:
            raise ValueError(f"unexpected char {ch!r} in expression {expr!r}")
    tokens.append(_EQUALS)

    try:
        # Safe: expr passed the digits/operators-only whitelist above.
        expected = float(eval(expr, {"__builtins__": {}}, {}))
    except (ZeroDivisionError, SyntaxError):
        expected = None
    return tokens, expr, expected
