"""Synchronous V9 gateway client for the Computer-Use skill.

Same two endpoints and body shapes as `browser/client.py`'s async `V9Client`
(`/v1/chat` for Layer-2b text judgment, `/v1/vision` for Layer-3), but sync —
the cua-driver substrate is a blocking subprocess, so the whole scan-act-verify
loop is synchronous and a sync client keeps it readable. `ComputerSkill.run`
offloads the loop to a thread so the orchestrator's `await` contract holds.

All calls carry `agent="computer"` so the gateway ledger tags cost under this
skill, and pin the free-tier provider (Gemini) so no paid API is touched.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

import httpx


@dataclass
class GatewayResult:
    parsed: Optional[dict]
    text: str
    provider: str
    model: str
    latency_ms: int
    input_tokens: int
    output_tokens: int


class GatewayClient:
    def __init__(self, base_url: str = "http://localhost:8109",
                 agent: str = "computer", timeout: float = 120.0,
                 session: Optional[str] = None):
        self.base_url = base_url.rstrip("/")
        self.agent = agent
        self.timeout = timeout
        self.session = session

    @staticmethod
    def _normalise(d: dict) -> GatewayResult:
        return GatewayResult(
            parsed=d.get("parsed"),
            text=d.get("text") or "",
            provider=d.get("provider", ""),
            model=d.get("model", ""),
            latency_ms=int(d.get("latency_ms") or 0),
            input_tokens=int(d.get("input_tokens") or 0),
            output_tokens=int(d.get("output_tokens") or 0),
        )

    def chat(self, prompt: str, *, schema: Optional[dict] = None,
             schema_name: str = "out", system: Optional[str] = None,
             max_tokens: int = 1024, provider: Optional[str] = "gemini") -> GatewayResult:
        body: dict[str, Any] = {
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens, "temperature": 0.0, "agent": self.agent,
        }
        if schema:
            body["response_format"] = {"type": "json_schema", "schema": schema,
                                       "name": schema_name, "strict": True}
        if system:
            body["system"] = system
        if self.session:
            body["session"] = self.session
        if provider:
            body["provider"] = provider
        with httpx.Client(timeout=self.timeout) as c:
            r = c.post(f"{self.base_url}/v1/chat", json=body)
            r.raise_for_status()
            return self._normalise(r.json())

    def vision(self, image_data_url: str, prompt: str, *,
               schema: Optional[dict] = None, schema_name: str = "out",
               system: Optional[str] = None, max_tokens: int = 1024,
               provider: Optional[str] = "gemini") -> GatewayResult:
        body: dict[str, Any] = {
            "image": image_data_url, "prompt": prompt,
            "max_tokens": max_tokens, "temperature": 0.0, "agent": self.agent,
        }
        if schema:
            body["schema"] = schema
            body["schema_name"] = schema_name
        if system:
            body["system"] = system
        if self.session:
            body["session"] = self.session
        if provider:
            body["provider"] = provider
        with httpx.Client(timeout=self.timeout) as c:
            r = c.post(f"{self.base_url}/v1/vision", json=body)
            r.raise_for_status()
            return self._normalise(r.json())
