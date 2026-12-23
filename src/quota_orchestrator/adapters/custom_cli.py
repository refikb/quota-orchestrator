"""User-defined CLI provider, fully described in config.yaml.

Example::

    - id: mytool
      type: custom_cli
      command: mytool
      quota:
        command: ["mytool", "usage", "--json"]
        windows:
          - key: daily
            used_percent_path: usage.daily.percent     # or remaining_percent_path
            resets_at_path: usage.daily.resets_at
      run:
        argv: ["mytool", "ask", "--model", "{model}", "{prompt}"]
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from ..models import DetectResult, QuotaReading, QuotaWindow, iso, parse_time, utcnow
from . import base
from .base import ProviderAdapter, clamp_percent, get_path


class CustomCliAdapter(ProviderAdapter):
    def detect(self) -> DetectResult:
        argv = self.config.run.get("argv") or self.config.quota.get("command") or []
        exe = self.config.command or (argv[0] if argv else None)
        if not exe:
            return DetectResult(False, detail="no command configured")
        path = base.which(exe)
        return DetectResult(bool(path), path=path, detail="found" if path else f"`{exe}` not found")

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        now = now or utcnow()
        quota = self.config.quota or {}
        if quota.get("manual") or not quota.get("command"):
            return self.manual_reading(now)
        argv = [str(a) for a in quota["command"]]
        proc = base.run_process(argv, timeout=float(quota.get("timeout", 60)))
        if proc.returncode != 0:
            return self.missing_reading(f"quota command failed (exit {proc.returncode})")
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return self.missing_reading("quota command did not print JSON")
        return parse_custom_quota(data, quota.get("windows") or [], self.id, now)

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        template = self.config.run.get("argv")
        if not template:
            return None
        model = model or self.config.default_model or ""
        return [str(a).replace("{prompt}", prompt).replace("{model}", model) for a in template]


def parse_custom_quota(data: Any, specs: list[dict[str, Any]], provider_id: str,
                       now: datetime) -> QuotaReading:
    windows = []
    for i, spec in enumerate(specs):
        used: Optional[Any] = None
        if spec.get("used_percent_path"):
            used = get_path(data, spec["used_percent_path"])
        elif spec.get("remaining_percent_path"):
            rem = get_path(data, spec["remaining_percent_path"])
            used = 100.0 - rem if isinstance(rem, (int, float)) else None
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        windows.append(QuotaWindow(
            key=str(spec.get("key", f"window{i}")), used_percent=round(clamp_percent(used), 2),
            resets_at=iso(parse_time(get_path(data, spec["resets_at_path"])))
            if spec.get("resets_at_path") else None))
    if not windows:
        return QuotaReading(provider_id, "unknown", source="custom-cli",
                            notes=["No configured quota path matched the command output."])
    return QuotaReading(provider_id, "ok", windows=windows, updated_at=iso(now), source="custom-cli")
