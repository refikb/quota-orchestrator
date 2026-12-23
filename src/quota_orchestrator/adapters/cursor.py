"""Cursor CLI adapter using manually entered quota.

Cursor has no official public API for individual usage. ``qo`` therefore NEVER
scrapes browser cookies, session tokens or Cursor's internal databases. Copy
the figure from Cursor's Usage settings and record it with::

    qo provider set-usage cursor --used-percent 42 --resets 2026-07-01T00:00:00Z

Readings older than ``stale_after_hours`` (default 24) are marked ``stale``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from ..models import QuotaReading
from .base import ProviderAdapter


class CursorAdapter(ProviderAdapter):
    binaries = ("cursor-agent", "cursor")

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        reading = self.manual_reading(now)
        reading.source = "manual"
        return reading

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        argv = [self.find_binary() or "cursor-agent", "-p", prompt]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        return argv
