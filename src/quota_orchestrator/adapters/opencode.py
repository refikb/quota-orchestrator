"""OpenCode CLI adapter (quota via the OpenCode inference usage endpoint)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Optional

from ..models import QuotaReading, QuotaWindow, iso, utcnow
from . import base
from .base import ProviderAdapter, clamp_percent, extract_percent, extract_reset

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
USER_AGENT = "curl/8.5.0"
DEFAULT_KEY_ENV = "OPENCODE_API_KEY"


def parse_opencode_usage(payload: Any, provider_id: str = "opencode",
                         now: Optional[datetime] = None) -> QuotaReading:
    """Parse ``usage.rolling`` / ``usage.weekly`` / ``usage.monthly``."""
    now = now or utcnow()
    usage = payload.get("usage") if isinstance(payload, dict) else None
    if not isinstance(usage, dict):
        return QuotaReading(provider_id, "unknown", source="opencode-api",
                            notes=["Usage response had no `usage` object."])
    windows = []
    for name in ("rolling", "weekly", "monthly"):
        win = usage.get(name)
        if not isinstance(win, dict):
            continue
        used = extract_percent(win)
        if used is None:
            continue
        windows.append(QuotaWindow(key=name, used_percent=round(clamp_percent(used), 2),
                                   resets_at=extract_reset(win, now), label=name))
    if not windows:
        return QuotaReading(provider_id, "unknown", source="opencode-api",
                            notes=["Usage response had no recognizable windows."])
    return QuotaReading(provider_id, "ok", windows=windows, updated_at=iso(now), source="opencode-api")


class OpenCodeAdapter(ProviderAdapter):
    binaries = ("opencode",)

    @property
    def key_env(self) -> str:
        return self.config.api_key_env or DEFAULT_KEY_ENV

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        key = os.environ.get(self.key_env)
        if not key:
            return self.missing_reading(f"environment variable {self.key_env} is not set")
        status, body = base.http_request(
            self.config.base_url or USAGE_URL,
            headers={"Authorization": f"Bearer {key}", "User-Agent": USER_AGENT,
                     "Accept": "application/json"})
        if status != 200:
            return self.missing_reading(f"usage endpoint returned HTTP {status}")
        try:
            payload = json.loads(body)
        except ValueError:
            return self.missing_reading("usage endpoint returned non-JSON")
        return parse_opencode_usage(payload, self.id, now)

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        argv = [self.find_binary() or "opencode", "run"]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        argv.append(prompt)
        return argv
