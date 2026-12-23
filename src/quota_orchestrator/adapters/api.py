"""HTTP API providers (OpenAI, Anthropic, Gemini, OpenRouter, Ollama, OpenAI-compatible).

Only the *name* of the API-key environment variable is configured. Spend and
token usage are tracked in the local ledger and capped by ``monthly_budget_usd``
and ``monthly_token_cap``. Uses only the standard library.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Optional

from ..ledger import next_month_start
from ..models import DetectResult, QuotaReading, QuotaWindow, iso, utcnow
from . import base
from .base import ExecResult, ProviderAdapter, clamp_percent

# type -> (base_url, default key env or None, protocol)
API_DEFAULTS: dict[str, tuple[str, Optional[str], str]] = {
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", "openai"),
    "anthropic": ("https://api.anthropic.com/v1", "ANTHROPIC_API_KEY", "anthropic"),
    "gemini_api": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY", "openai"),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", "openai"),
    "ollama": ("http://localhost:11434/v1", None, "openai"),
    "openai_compatible": ("", None, "openai"),
}
ANTHROPIC_VERSION = "2023-06-01"
MAX_TOKENS = 4096


class ApiAdapter(ProviderAdapter):
    @property
    def base_url(self) -> str:
        default = API_DEFAULTS.get(self.config.type, ("", None, "openai"))[0]
        return (self.config.base_url or default).rstrip("/")

    @property
    def key_env(self) -> Optional[str]:
        return self.config.api_key_env or API_DEFAULTS.get(self.config.type, ("", None, ""))[1]

    @property
    def protocol(self) -> str:
        return API_DEFAULTS.get(self.config.type, ("", None, "openai"))[2]

    def _key(self) -> Optional[str]:
        env = self.key_env
        return os.environ.get(env) if env else None

    def detect(self) -> DetectResult:
        if not self.base_url:
            return DetectResult(False, detail="base_url is required")
        if self.key_env and not self._key():
            return DetectResult(False, detail=f"environment variable {self.key_env} is not set")
        return DetectResult(True, detail=f"endpoint {self.base_url}")

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        now = now or utcnow()
        cfg = self.config
        if not self.base_url:
            return self.missing_reading("base_url is required")
        if self.key_env and not self._key():
            return self.missing_reading(f"environment variable {self.key_env} is not set")
        resets = iso(next_month_start(now))
        windows: list[QuotaWindow] = []
        if cfg.monthly_budget_usd:
            spend = self.ledger.month_spend_usd(cfg.id, now)
            windows.append(QuotaWindow(
                key="monthly_usd", used_percent=round(clamp_percent(spend / cfg.monthly_budget_usd * 100), 2),
                resets_at=resets, unit="usd", label="monthly budget (USD)", used=round(spend, 6),
                limit=cfg.monthly_budget_usd))
        if cfg.monthly_token_cap:
            tokens = self.ledger.month_tokens(cfg.id, now)
            windows.append(QuotaWindow(
                key="monthly_tokens", used_percent=round(clamp_percent(tokens / cfg.monthly_token_cap * 100), 2),
                resets_at=resets, unit="tokens", label="monthly tokens", used=float(tokens),
                limit=float(cfg.monthly_token_cap)))
        if not windows:
            if cfg.kind == "local":
                return QuotaReading(cfg.id, "ok", updated_at=iso(now), source="local",
                                    notes=["Local model: no quota limits."])
            return QuotaReading(
                cfg.id, "unknown", source="ledger",
                notes=["Set monthly_budget_usd or monthly_token_cap to allow API overflow."])
        return QuotaReading(cfg.id, "ok", windows=windows, updated_at=iso(now), source="ledger")

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        return None

    def describe_run(self, prompt: str, model: Optional[str], workdir: Optional[str]) -> list[str]:
        path = "/messages" if self.protocol == "anthropic" else "/chat/completions"
        return ["POST", self.base_url + path, f"model={model or self.config.default_model or '<unset>'}"]

    def _request(self, prompt: str, model: str) -> tuple[str, dict[str, str], bytes]:
        key = self._key()
        if self.protocol == "anthropic":
            headers = {"x-api-key": key or "", "anthropic-version": ANTHROPIC_VERSION,
                       "content-type": "application/json"}
            body = {"model": model, "max_tokens": MAX_TOKENS,
                    "messages": [{"role": "user", "content": prompt}]}
            return self.base_url + "/messages", headers, json.dumps(body).encode()
        headers = {"content-type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
        return self.base_url + "/chat/completions", headers, json.dumps(body).encode()

    def execute(self, prompt: str, model: Optional[str] = None, workdir: Optional[str] = None,
                timeout: Optional[float] = None) -> ExecResult:
        model = model or self.config.default_model or (self.config.models[0] if self.config.models else None)
        if not model:
            return ExecResult(1, "", f"provider '{self.id}' needs default_model or --model")
        if not self.base_url:
            return ExecResult(1, "", "base_url is required")
        if self.key_env and not self._key():
            return ExecResult(1, "", f"environment variable {self.key_env} is not set")
        url, headers, data = self._request(prompt, model)
        status, text = base.http_request(url, headers=headers, data=data, method="POST",
                                         timeout=timeout or self.config.timeout_seconds)
        if status != 200:
            return ExecResult(1, "", f"HTTP {status} from {self.config.type}: {text[:300]}")
        try:
            payload = json.loads(text)
        except ValueError:
            return ExecResult(1, "", "API returned non-JSON response")
        return self._parse_response(payload)

    def _parse_response(self, payload: dict[str, Any]) -> ExecResult:
        usage = payload.get("usage") or {}
        if self.protocol == "anthropic":
            content = "".join(b.get("text", "") for b in payload.get("content", [])
                              if isinstance(b, dict))
            tin, tout = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        else:
            try:
                content = payload["choices"][0]["message"]["content"] or ""
            except (KeyError, IndexError, TypeError):
                return ExecResult(1, "", "API response had no message content")
            tin, tout = usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0)
        tin, tout = int(tin or 0), int(tout or 0)
        cost = usage.get("cost") if isinstance(usage.get("cost"), (int, float)) else None
        if cost is None:
            cost = (tin * (self.config.price_input_per_mtok or 0.0)
                    + tout * (self.config.price_output_per_mtok or 0.0)) / 1_000_000
        return ExecResult(0, content, "", tin, tout, float(cost))
