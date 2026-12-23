"""Local state: usage ledger, manual usage entries and quota reading cache.

All files live in the state directory (``QO_STATE_DIR`` or ``~/.local/share/qo``)
and never contain secrets.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from .config import state_dir
from .models import QuotaReading, QuotaWindow, UsageLedgerEntry, iso, parse_time, utcnow


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def month_start(now: datetime) -> datetime:
    now = now.astimezone(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def next_month_start(now: datetime) -> datetime:
    start = month_start(now)
    if start.month == 12:
        return start.replace(year=start.year + 1, month=1)
    return start.replace(month=start.month + 1)


class Ledger:
    """Append-only JSONL usage ledger."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = Path(directory) if directory else state_dir()
        self.path = self.directory / "usage.jsonl"

    def append(self, entry: UsageLedgerEntry) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry.to_dict(), sort_keys=True) + "\n")

    def record(self, provider_id: str, kind: str, *, model: Optional[str] = None,
               task: Optional[str] = None, tokens_in: int = 0, tokens_out: int = 0,
               cost_usd: float = 0.0, ok: bool = True,
               now: Optional[datetime] = None) -> UsageLedgerEntry:
        entry = UsageLedgerEntry(
            ts=iso(now or utcnow()) or "", provider_id=provider_id, kind=kind, model=model,
            task=task, tokens_in=tokens_in, tokens_out=tokens_out, cost_usd=cost_usd, ok=ok,
        )
        self.append(entry)
        return entry

    def entries(self) -> list[UsageLedgerEntry]:
        if not self.path.is_file():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(UsageLedgerEntry.from_dict(json.loads(line)))
            except (ValueError, TypeError):
                continue  # skip corrupt lines
        return out

    def _month_entries(self, provider_id: str, now: datetime) -> Iterable[UsageLedgerEntry]:
        start = month_start(now)
        for e in self.entries():
            ts = parse_time(e.ts)
            if e.provider_id == provider_id and ts and ts >= start:
                yield e

    def month_spend_usd(self, provider_id: str, now: Optional[datetime] = None) -> float:
        return sum(e.cost_usd for e in self._month_entries(provider_id, now or utcnow()))

    def month_tokens(self, provider_id: str, now: Optional[datetime] = None) -> int:
        return sum(e.tokens_in + e.tokens_out for e in self._month_entries(provider_id, now or utcnow()))

    def last_used(self, provider_id: str) -> Optional[datetime]:
        latest = None
        for e in self.entries():
            if e.provider_id == provider_id:
                ts = parse_time(e.ts)
                if ts and (latest is None or ts > latest):
                    latest = ts
        return latest

    def last_used_map(self) -> dict[str, datetime]:
        out: dict[str, datetime] = {}
        for e in self.entries():
            ts = parse_time(e.ts)
            if ts and (e.provider_id not in out or ts > out[e.provider_id]):
                out[e.provider_id] = ts
        return out


class ManualUsageStore:
    """Manually entered usage (for providers without a quota API)."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = Path(directory) if directory else state_dir()
        self.path = self.directory / "manual_usage.json"

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def set_usage(self, provider_id: str, used_percent: float, window: str = "default",
                  resets_at: Optional[str] = None, now: Optional[datetime] = None) -> dict[str, Any]:
        if not 0.0 <= used_percent <= 100.0:
            raise ValueError("used_percent must be between 0 and 100")
        if resets_at is not None and parse_time(resets_at) is None:
            raise ValueError("resets_at must be an ISO-8601 timestamp")
        data = self._load()
        entry = data.get(provider_id) or {"windows": {}}
        entry["windows"][window] = {
            "used_percent": float(used_percent),
            "resets_at": iso(parse_time(resets_at)) if resets_at else None,
        }
        entry["updated_at"] = iso(now or utcnow())
        data[provider_id] = entry
        _atomic_write(self.path, json.dumps(data, indent=2, sort_keys=True))
        return entry

    def get(self, provider_id: str) -> Optional[dict[str, Any]]:
        entry = self._load().get(provider_id)
        return entry if isinstance(entry, dict) else None

    def reading(self, provider_id: str, stale_after_hours: float = 24.0,
                now: Optional[datetime] = None, source: str = "manual") -> QuotaReading:
        """Build a reading from manual data, marking it stale when old or past reset."""
        now = now or utcnow()
        entry = self.get(provider_id)
        if not entry or not entry.get("windows"):
            return QuotaReading(
                provider_id, "unknown", source=source,
                notes=[f"No manual usage recorded. Run: qo provider set-usage {provider_id} --used-percent <N>"],
            )
        windows = [
            QuotaWindow(key=key, used_percent=float(w.get("used_percent", 0.0)),
                        resets_at=w.get("resets_at"), label=f"{key} (manual)")
            for key, w in entry["windows"].items()
        ]
        reading = QuotaReading(provider_id, "ok", windows=windows,
                               updated_at=entry.get("updated_at"), source=source)
        updated = parse_time(entry.get("updated_at"))
        age_h = (now - updated).total_seconds() / 3600 if updated else None
        if age_h is None or age_h > stale_after_hours:
            reading.status = "stale"
            shown = "unknown age" if age_h is None else f"{age_h:.0f}h old"
            reading.notes.append(
                f"Manual usage is stale ({shown}, limit {stale_after_hours:g}h). "
                f"Update it: qo provider set-usage {provider_id} --used-percent <N>"
            )
        for w in windows:
            reset = parse_time(w.resets_at)
            if reset and reset < now:
                reading.status = "stale"
                reading.notes.append(f"Window '{w.key}' has reset since the last update; usage is outdated.")
        return reading


class ReadingCache:
    """Short-lived cache of quota readings (some probes cost a tiny request)."""

    def __init__(self, directory: Optional[Path] = None) -> None:
        self.directory = Path(directory) if directory else state_dir()
        self.path = self.directory / "quota_cache.json"

    def load(self) -> dict[str, tuple[datetime, QuotaReading]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except ValueError:
            return {}
        out = {}
        for pid, item in (data or {}).items():
            try:
                fetched = parse_time(item["fetched_at"])
                if fetched:
                    out[pid] = (fetched, QuotaReading.from_dict(item["reading"]))
            except (KeyError, TypeError, ValueError):
                continue
        return out

    def save(self, readings: dict[str, tuple[datetime, QuotaReading]]) -> None:
        data = {pid: {"fetched_at": iso(ts), "reading": r.to_dict()} for pid, (ts, r) in readings.items()}
        _atomic_write(self.path, json.dumps(data, indent=2, sort_keys=True))
