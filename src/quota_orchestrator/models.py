"""Plain dataclasses shared across quota-orchestrator."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional


def utcnow() -> datetime:
    """Return the current timezone-aware UTC time."""
    return datetime.now(timezone.utc)


def parse_time(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 string or epoch seconds/milliseconds into aware UTC."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 1e11:  # milliseconds
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if text.replace(".", "", 1).isdigit():
            return parse_time(float(text))
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def iso(value: Optional[datetime]) -> Optional[str]:
    """Format a datetime as an ISO-8601 UTC string."""
    if value is None:
        return None
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class QuotaWindow:
    """One usage window (for example a 5-hour or weekly limit)."""

    key: str
    used_percent: float
    resets_at: Optional[str] = None
    unit: str = "percent"
    label: str = ""
    used: Optional[float] = None
    limit: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QuotaWindow":
        return cls(
            key=str(data.get("key", "default")),
            used_percent=float(data.get("used_percent", 0.0)),
            resets_at=data.get("resets_at"),
            unit=str(data.get("unit", "percent")),
            label=str(data.get("label", "")),
            used=data.get("used"),
            limit=data.get("limit"),
        )


@dataclass
class QuotaReading:
    """A provider's quota state. status: ok | stale | unknown | error."""

    provider_id: str
    status: str = "unknown"
    windows: list[QuotaWindow] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    error: Optional[str] = None
    updated_at: Optional[str] = None
    source: str = ""

    def tightest(self) -> Optional[QuotaWindow]:
        """Return the window with the highest used_percent, if any."""
        if not self.windows:
            return None
        return max(self.windows, key=lambda w: w.used_percent)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["windows"] = [w.to_dict() for w in self.windows]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "QuotaReading":
        return cls(
            provider_id=str(data.get("provider_id", "")),
            status=str(data.get("status", "unknown")),
            windows=[QuotaWindow.from_dict(w) for w in data.get("windows", [])],
            notes=list(data.get("notes", [])),
            error=data.get("error"),
            updated_at=data.get("updated_at"),
            source=str(data.get("source", "")),
        )


@dataclass
class DetectResult:
    """Result of probing whether a provider is usable on this machine."""

    installed: bool
    path: Optional[str] = None
    version: Optional[str] = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ProviderConfig:
    """One configured provider. Holds env var NAMES only, never secrets."""

    id: str
    type: str
    kind: str = "subscription"  # subscription | local | api
    enabled: bool = True
    command: Optional[str] = None
    api_key_env: Optional[str] = None
    base_url: Optional[str] = None
    default_model: Optional[str] = None
    models: list[str] = field(default_factory=list)
    monthly_budget_usd: Optional[float] = None
    monthly_token_cap: Optional[int] = None
    price_input_per_mtok: Optional[float] = None
    price_output_per_mtok: Optional[float] = None
    stale_after_hours: float = 24.0
    task_fit: dict[str, float] = field(default_factory=dict)
    quota: dict[str, Any] = field(default_factory=dict)
    run: dict[str, Any] = field(default_factory=dict)
    timeout_seconds: float = 600.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize, omitting unset optional values."""
        defaults = ProviderConfig(id=self.id, type=self.type)
        out: dict[str, Any] = {"id": self.id, "type": self.type, "kind": self.kind}
        for key, value in asdict(self).items():
            if key in ("id", "type", "kind"):
                continue
            if value != getattr(defaults, key):
                out[key] = value
        return out


@dataclass
class CandidateScore:
    """Transparent scoring record for one provider."""

    provider_id: str
    kind: str
    eligible: bool
    reason: str = "ok"  # ok | low | error | unknown | stale | budget_exhausted | excluded | not_listed | no_media
    score: float = 0.0
    remaining_percent: float = 0.0
    reset_proximity_bonus: float = 0.0
    task_fit_bonus: float = 0.0
    cooldown_penalty: float = 0.0
    staleness_penalty: float = 0.0
    tightest_used_percent: Optional[float] = None
    tightest_window: Optional[str] = None
    resets_at: Optional[str] = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RouteDecision:
    """Outcome of routing. action: run | pause."""

    action: str
    task: str
    provider_id: Optional[str] = None
    model: Optional[str] = None
    kind: Optional[str] = None
    score: Optional[float] = None
    fallbacks: list[str] = field(default_factory=list)
    candidates: list[CandidateScore] = field(default_factory=list)
    explanation: str = ""
    resume_at: Optional[str] = None
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["candidates"] = [c.to_dict() for c in self.candidates]
        return data


@dataclass
class RunResult:
    """Outcome of `qo run`."""

    ok: bool
    provider_id: Optional[str] = None
    model: Optional[str] = None
    exit_code: Optional[int] = None
    stdout: str = ""
    stderr: str = ""
    dry_run: bool = False
    command: list[str] = field(default_factory=list)
    attempts: list[dict[str, Any]] = field(default_factory=list)
    error: Optional[str] = None
    paused: bool = False
    resume_at: Optional[str] = None
    decision: Optional[RouteDecision] = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["decision"] = self.decision.to_dict() if self.decision else None
        return data


@dataclass
class UsageLedgerEntry:
    """One local usage record (append-only JSON lines)."""

    ts: str
    provider_id: str
    kind: str = "subscription"
    model: Optional[str] = None
    task: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "UsageLedgerEntry":
        return cls(
            ts=str(data.get("ts", "")),
            provider_id=str(data.get("provider_id", "")),
            kind=str(data.get("kind", "subscription")),
            model=data.get("model"),
            task=data.get("task"),
            tokens_in=int(data.get("tokens_in", 0) or 0),
            tokens_out=int(data.get("tokens_out", 0) or 0),
            cost_usd=float(data.get("cost_usd", 0.0) or 0.0),
            ok=bool(data.get("ok", True)),
        )
