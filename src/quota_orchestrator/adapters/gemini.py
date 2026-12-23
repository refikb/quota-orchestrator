"""Gemini / Antigravity CLI adapter (quota via ``agy -p /usage``)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from ..models import QuotaReading, QuotaWindow, iso, utcnow
from . import base
from .base import ProviderAdapter, clamp_percent, extract_reset, get_path


def parse_agy_usage(text_or_obj: Any, provider_id: str = "gemini",
                    now: Optional[datetime] = None) -> QuotaReading:
    """Parse ``command.data.groups[].buckets[]`` (remaining_fraction, window, resets_at)."""
    now = now or utcnow()
    data = text_or_obj
    if isinstance(text_or_obj, str):
        try:
            data = json.loads(text_or_obj)
        except ValueError:
            return QuotaReading(provider_id, "error", error="agy returned non-JSON output",
                                source="agy-usage")
    groups = get_path(data, "command.data.groups")
    if not isinstance(groups, list):
        return QuotaReading(provider_id, "unknown", source="agy-usage",
                            notes=["agy /usage output had no command.data.groups."])
    windows = []
    for gi, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        gname = str(group.get("name") or group.get("id") or group.get("label") or f"group{gi}")
        for bi, bucket in enumerate(group.get("buckets") or []):
            if not isinstance(bucket, dict) or not isinstance(bucket.get("remaining_fraction"), (int, float)):
                continue
            used = (1.0 - float(bucket["remaining_fraction"])) * 100.0
            wname = str(bucket.get("window") or bucket.get("name") or f"bucket{bi}")
            windows.append(QuotaWindow(
                key=f"{gname}:{wname}", used_percent=round(clamp_percent(used), 2),
                resets_at=extract_reset(bucket, now), label=f"{gname} / {wname}"))
    if not windows:
        return QuotaReading(provider_id, "unknown", source="agy-usage",
                            notes=["agy /usage returned no buckets."])
    return QuotaReading(provider_id, "ok", windows=windows, updated_at=iso(now), source="agy-usage")


class GeminiAdapter(ProviderAdapter):
    binaries = ("agy", "gemini")

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        path = self.find_binary()
        if not path:
            return self.missing_reading("neither `agy` nor `gemini` found on PATH")
        if path.rsplit("/", 1)[-1].split(".")[0] != "agy":
            reading = self.manual_reading(now)
            reading.notes.append("Only the `gemini` CLI was found; automatic quota needs `agy`.")
            return reading
        proc = base.run_process([path, "-p", "/usage", "--output-format", "json",
                                 "--print-timeout", "60s"], timeout=90)
        if proc.returncode != 0:
            return self.missing_reading(f"agy /usage failed (exit {proc.returncode})")
        return parse_agy_usage(proc.stdout, self.id, now)

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        argv = [self.find_binary() or "agy", "-p", prompt]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        if workdir and argv[0].rsplit("/", 1)[-1].split(".")[0] == "agy":
            argv += ["--mode", "accept-edits", "--add-dir", workdir]
        return argv
