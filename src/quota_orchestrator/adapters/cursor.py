"""Cursor CLI adapter: live quota from the signed-in Cursor session, manual as fallback.

Cursor has no official public API for individual usage. ``qo`` reads the access
token that ``cursor-agent login`` stored on this machine and sends it only to
Cursor's own dashboard service (``api2.cursor.sh``), the same unofficial endpoint
the Cursor tooling uses. It may change without notice. The token is never logged,
cached or written anywhere. Accounts with a merged plan share this quota with Grok.

Set ``quota: {manual: true}`` to disable the live read. When no token or reading
is available, the figure recorded with ``qo provider set-usage cursor`` is used;
readings older than ``stale_after_hours`` (default 24) are marked ``stale``.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from ..models import QuotaReading, QuotaWindow, iso, utcnow
from . import base
from .base import ProviderAdapter, clamp_percent

DASHBOARD = "https://api2.cursor.sh/aiserver.v1.DashboardService/"


def auth_file() -> Path:
    home = Path.home()
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming") / "Cursor" / "auth.json"
    if sys.platform == "darwin":
        return home / ".cursor" / "auth.json"
    return Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config") / "cursor" / "auth.json"


def read_access_token() -> Optional[str]:
    """Token stored by ``cursor-agent login`` (macOS Keychain or auth.json)."""
    if sys.platform == "darwin":
        proc = base.run_process(["/usr/bin/security", "find-generic-password", "-a", "cursor-user",
                                 "-s", "cursor-access-token", "-w"], timeout=5)
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    try:
        token = json.loads(auth_file().read_text(encoding="utf-8")).get("accessToken")
    except (OSError, ValueError, AttributeError):
        return None
    return token if isinstance(token, str) and token else None


def parse_cursor_usage(usage: Any, merged: bool = False, provider_id: str = "cursor",
                       now: Optional[datetime] = None) -> QuotaReading:
    """Parse ``GetCurrentPeriodUsage``. Split plans report auto and API pools separately."""
    now = now or utcnow()
    usage = usage if isinstance(usage, dict) else {}
    plan = usage.get("planUsage")
    plan = plan if isinstance(plan, dict) else {}
    try:  # epoch milliseconds, sent as a string
        resets = iso(datetime.fromtimestamp(int(usage["billingCycleEnd"]) / 1000, tz=timezone.utc))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        resets = None
    pools = [("autoPercentUsed", "auto"), ("apiPercentUsed", "api")]
    if merged or not any(k in plan for k, _ in pools):
        pools = [("totalPercentUsed", "included")]
    label = "Cursor + Grok shared" if merged else "Cursor"
    windows = [
        QuotaWindow(key=key, used_percent=round(clamp_percent(plan[field]), 2),
                    resets_at=resets, label=f"{label} ({key})")
        for field, key in pools if isinstance(plan.get(field), (int, float))
    ]
    if not windows:
        return QuotaReading(provider_id, "unknown", source="cursor-dashboard",
                            notes=["Cursor returned no usage figures."])
    return QuotaReading(provider_id, "ok", windows=windows, updated_at=iso(now),
                        source="cursor-dashboard",
                        notes=["Quota is shared with Grok."] if merged else [])


def _dashboard(method: str, token: str) -> Any:
    status, body = base.http_request(
        DASHBOARD + method, data=b"{}", method="POST", timeout=10,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    if status != 200:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


class CursorAdapter(ProviderAdapter):
    binaries = ("cursor-agent", "cursor")

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        note = None
        token = None if self.config.quota.get("manual") else read_access_token()
        if token:
            usage = _dashboard("GetCurrentPeriodUsage", token)
            if usage is not None:
                info = _dashboard("GetPlanInfo", token)
                merged = bool(isinstance(info, dict) and (info.get("planInfo") or {}).get("isMerged")
                              or isinstance(info, dict) and info.get("isMerged"))
                reading = parse_cursor_usage(usage, merged, self.id, now)
                if reading.status == "ok":
                    return reading
            note = "Live Cursor usage is unavailable (try `cursor-agent login`)."
        reading = self.manual_reading(now)
        reading.source = "manual"
        if note:
            reading.notes.append(note)
        return reading

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        argv = [self.find_binary() or "cursor-agent", "-p", prompt]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        if workdir:  # headless mode refuses an untrusted folder; Cursor remembers this trust
            argv += ["--trust"]
        return argv
