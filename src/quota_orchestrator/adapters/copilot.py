"""GitHub Copilot CLI adapter.

Quota comes from the optional ``microsoft-copilot-sdk`` (``account.getQuota``).
Install with ``pip install "quota-orchestrator[copilot]"``. Paid-plan response
shapes are community-validated; see CONTRIBUTING.md.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from ..models import DetectResult, QuotaReading, QuotaWindow, iso, utcnow
from .base import ProviderAdapter, clamp_percent, extract_reset

SDK_HINT = 'Install the Copilot SDK: pip install "quota-orchestrator[copilot]"'


def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _unit_for(name: str, snap: dict[str, Any]) -> str:
    explicit = snap.get("unit")
    if isinstance(explicit, str) and explicit:
        return explicit.lower()
    return "credits" if "credit" in name.lower() else "requests"


def parse_copilot_quota_payload(payload: Any, provider_id: str = "copilot",
                                now: Optional[datetime] = None) -> QuotaReading:
    """Convert an ``account.getQuota`` payload into a QuotaReading.

    Handles free/limited plans (entitlement 0), unlimited entitlement
    (``-1`` or ``isUnlimitedEntitlement``), requests vs credits units,
    and error payloads.
    """
    now = now or utcnow()
    if not isinstance(payload, dict):
        return QuotaReading(provider_id, "error", error="Copilot quota payload was not an object",
                            source="copilot-sdk")
    if payload.get("error"):
        return QuotaReading(provider_id, "error", error="Copilot quota request failed",
                            source="copilot-sdk")
    snapshots = payload.get("quotaSnapshots")
    if snapshots is None and isinstance(payload.get("result"), dict):
        snapshots = payload["result"].get("quotaSnapshots")
    if not isinstance(snapshots, dict) or not snapshots:
        return QuotaReading(provider_id, "unknown", source="copilot-sdk",
                            notes=["Copilot returned no quota snapshots."])

    windows: list[QuotaWindow] = []
    notes: list[str] = []
    for name, snap in snapshots.items():
        if not isinstance(snap, dict):
            continue
        unit = _unit_for(name, snap)
        entitlement = _num(snap.get("entitlementRequests"))
        used = _num(snap.get("usedRequests"))
        remaining_pct = _num(snap.get("remainingPercentage"))
        reset = extract_reset(snap, now)
        unlimited = bool(snap.get("isUnlimitedEntitlement")) or entitlement == -1

        if unlimited:
            pct = 0.0
            notes.append(f"{name}: unlimited entitlement.")
            entitlement = None
        elif entitlement == 0:
            pct = 100.0
            notes.append(f"{name}: no {unit} entitlement on this plan (free/limited); "
                         "not routable for premium work.")
        elif remaining_pct is not None:
            pct = 100.0 - remaining_pct
        elif entitlement and used is not None:
            pct = used / entitlement * 100.0
        else:
            notes.append(f"{name}: could not determine usage; skipped.")
            continue
        if snap.get("overage") and not unlimited:
            notes.append(f"{name}: overage is enabled (may bill beyond the entitlement).")
        windows.append(QuotaWindow(
            key=str(name), used_percent=round(clamp_percent(pct), 2), resets_at=reset, unit=unit,
            label=f"{name} ({unit})", used=used, limit=entitlement))
    if not windows:
        return QuotaReading(provider_id, "unknown", notes=notes or ["No usable snapshots."],
                            source="copilot-sdk")
    return QuotaReading(provider_id, "ok", windows=windows, notes=notes,
                        updated_at=iso(now), source="copilot-sdk")


def _to_plain(obj: Any) -> Any:
    for attr in ("model_dump", "to_dict", "dict"):
        fn = getattr(obj, attr, None)
        if callable(fn):
            try:
                return fn()
            except TypeError:
                continue
    if isinstance(obj, dict):
        return obj
    return getattr(obj, "__dict__", obj)


def sdk_available() -> bool:
    for name in ("copilot", "microsoft_copilot_sdk"):
        try:
            importlib.import_module(name)
            return True
        except ImportError:
            continue
    return False


def fetch_quota_payload() -> dict[str, Any]:
    """Call the SDK's account.getQuota. Isolated so tests can replace it.

    Raises ImportError if the SDK is missing.
    """
    module = None
    for name in ("copilot", "microsoft_copilot_sdk"):
        try:
            module = importlib.import_module(name)
            break
        except ImportError:
            continue
    if module is None:
        raise ImportError("microsoft-copilot-sdk is not installed")

    async def go() -> Any:
        client = module.CopilotClient()
        start = getattr(client, "start", None)
        if start:
            res = start()
            if inspect.isawaitable(res):
                await res
        try:
            account = client.rpc.account
            getter = getattr(account, "get_quota", None) or getattr(account, "getQuota")
            res = getter()
            if inspect.isawaitable(res):
                res = await res
            return res
        finally:
            stop = getattr(client, "stop", None)
            if stop:
                res = stop()
                if inspect.isawaitable(res):
                    await res

    result = _to_plain(asyncio.run(go()))
    return result if isinstance(result, dict) else {"error": "unexpected SDK result"}


class CopilotAdapter(ProviderAdapter):
    binaries = ("copilot", "gh")

    def detect(self) -> DetectResult:
        result = super().detect()
        if not result.installed or self.config.command or Path(result.path or "").stem != "gh":
            return result
        # `gh` alone is not Copilot: require the extension or gh's downloaded Copilot CLI.
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "gh"
        if (data / "extensions" / "gh-copilot").exists() or (data / "copilot").exists():
            return result
        return DetectResult(False, detail="`gh` is installed, but Copilot is not")

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        try:
            payload = fetch_quota_payload()
        except ImportError:
            return QuotaReading(self.id, "unknown", source="copilot-sdk",
                                notes=[f"Copilot SDK not installed. {SDK_HINT}"])
        except Exception as exc:  # SDK/network/auth problems
            return self.missing_reading(f"Copilot SDK call failed: {exc.__class__.__name__}")
        return parse_copilot_quota_payload(payload, self.id, now)

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        path = self.find_binary() or "copilot"
        if path.rsplit("/", 1)[-1].split(".")[0] == "gh":
            argv = [path, "copilot", "-p", prompt]
        else:
            argv = [path, "-p", prompt]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        return argv
