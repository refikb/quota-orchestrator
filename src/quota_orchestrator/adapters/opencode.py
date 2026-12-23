"""OpenCode CLI adapter (quota via the OpenCode inference usage endpoint)."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..models import QuotaReading, QuotaWindow, iso, utcnow
from . import base
from .base import ProviderAdapter, clamp_percent, extract_percent, extract_reset

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
USER_AGENT = "curl/8.5.0"
DEFAULT_KEY_ENV = "OPENCODE_API_KEY"


def data_dir() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "opencode"


def read_stored_key() -> Optional[str]:
    """API key saved by OpenCode's own sign-in (``auth.json`` or its database, read-only)."""
    entries: list[Any] = []
    try:
        auth = json.loads((data_dir() / "auth.json").read_text(encoding="utf-8"))
        entries += [auth.get("opencode-go"), auth.get("opencode")]
    except (OSError, ValueError, AttributeError):
        pass
    database = data_dir() / "opencode.db"
    if database.is_file():
        try:
            connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=1)
            try:
                rows = connection.execute(
                    "SELECT value FROM credential WHERE integration_id IN ('opencode-go', 'opencode') "
                    "AND active IS NOT 0 ORDER BY integration_id DESC").fetchall()
            finally:
                connection.close()
            for (value,) in rows:
                entries.append(json.loads(value))
        except (sqlite3.Error, ValueError, TypeError):
            pass
    for entry in entries:
        key = entry.get("key") if isinstance(entry, dict) else None
        if isinstance(key, str) and key.strip():
            return key.strip()
    return None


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
        # an explicitly configured variable or endpoint never falls back to the stored key
        if not key and not self.config.api_key_env and not self.config.base_url:
            key = read_stored_key()
        if not key:
            return self.missing_reading(
                f"no key: set {self.key_env} or sign in with `opencode auth login`")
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
