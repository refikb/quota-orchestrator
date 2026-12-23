"""Claude Code CLI adapter.

Quota is read from the ``rate_limit_event`` emitted in stream-json output of a
tiny probe request (``claude -p "Reply with OK" --model haiku``). The probe
consumes a negligible amount of quota; results are cached for a few minutes.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from ..models import QuotaReading, QuotaWindow, iso, utcnow
from . import base
from .base import ProviderAdapter, clamp_percent, extract_percent, extract_reset

PROBE_MODEL = "haiku"


def parse_claude_stream(text: str, provider_id: str = "claude",
                        now: Optional[datetime] = None) -> QuotaReading:
    """Parse stream-json lines and extract rate-limit windows."""
    now = now or utcnow()
    windows: dict[str, QuotaWindow] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info") or {}
        unified = info.get("unifiedWindows", info.get("unified_windows"))
        items: list[tuple[str, Any]] = []
        if isinstance(unified, dict):
            items = list(unified.items())
        elif isinstance(unified, list):
            items = [(str(w.get("type") or w.get("name") or w.get("key") or f"window{i}"), w)
                     for i, w in enumerate(unified) if isinstance(w, dict)]
        elif info.get("rateLimitType"):
            items = [(str(info["rateLimitType"]), info)]
        for key, win in items:
            if not isinstance(win, dict):
                continue
            used = extract_percent(win)
            if used is None:
                status = str(win.get("status", ""))
                used = 100.0 if status in ("rejected", "blocked", "exceeded") else None
            if used is None:
                continue
            windows[key] = QuotaWindow(
                key=key, used_percent=round(clamp_percent(used), 2),
                resets_at=extract_reset(win, now), label=key.replace("_", " "))
    if not windows:
        return QuotaReading(provider_id, "unknown", source="claude-cli",
                            notes=["No rate_limit_event with usage windows was found in CLI output."])
    return QuotaReading(provider_id, "ok", windows=list(windows.values()),
                        updated_at=iso(now), source="claude-cli")


class ClaudeAdapter(ProviderAdapter):
    binaries = ("claude",)

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        if not self.find_binary():
            return self.missing_reading("`claude` not found on PATH")
        argv = [self.find_binary() or "claude", "-p", "Reply with OK", "--model", PROBE_MODEL,
                "--output-format", "stream-json", "--verbose"]
        proc = base.run_process(argv, timeout=90)
        reading = parse_claude_stream(proc.stdout, self.id, now)
        if reading.status != "ok" and proc.returncode != 0:
            reading.status = "error"
            reading.error = f"claude probe failed (exit {proc.returncode}): {proc.stderr.strip()[:200]}"
        return reading

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        argv = [self.find_binary() or "claude", "-p", prompt]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        if workdir:  # headless runs cannot answer prompts: allow edits inside the given folder
            argv += ["--permission-mode", "acceptEdits"]
        return argv
