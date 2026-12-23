"""Subscription-first routing with local models and budget-capped API overflow."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from .adapters import build_adapter
from .config import TASKS, Config
from .ledger import Ledger, ManualUsageStore, ReadingCache
from .models import CandidateScore, ProviderConfig, QuotaReading, RouteDecision, iso, parse_time, utcnow
from .scoring import score_provider


def split_ids(values: Optional[Iterable[str]]) -> list[str]:
    """Flatten repeated/comma-separated id arguments."""
    out: list[str] = []
    for v in values or []:
        out.extend(p.strip() for p in str(v).split(",") if p.strip())
    return out


def collect_readings(config: Config, ledger: Optional[Ledger] = None,
                     store: Optional[ManualUsageStore] = None, fresh: bool = False,
                     now: Optional[datetime] = None,
                     provider_ids: Optional[Iterable[str]] = None) -> dict[str, QuotaReading]:
    """Read quota for each enabled provider, using a short cache unless ``fresh``."""
    now = now or utcnow()
    ledger = ledger or Ledger()
    store = store or ManualUsageStore()
    cache = ReadingCache()
    cached = {} if fresh else cache.load()
    ttl = timedelta(seconds=config.routing.cache_ttl_seconds)
    wanted = set(provider_ids) if provider_ids is not None else None
    readings: dict[str, QuotaReading] = {}
    dirty = False
    for p in config.providers:
        if not p.enabled or (wanted is not None and p.id not in wanted):
            continue
        hit = cached.get(p.id)
        if hit and now - hit[0] < ttl and hit[1].status == "ok" and p.kind == "subscription" \
                and p.type not in ("cursor",) and not p.quota.get("manual"):
            readings[p.id] = hit[1]
            continue
        adapter = build_adapter(p, ledger=ledger, store=store)
        try:
            reading = adapter.read_quota(now=now)
        except Exception as exc:  # adapters should not raise, but never crash routing
            reading = QuotaReading(p.id, "error", error=f"{type(exc).__name__} while reading quota")
        reading.provider_id = p.id
        readings[p.id] = reading
        if reading.status == "ok" and p.kind == "subscription":
            cached[p.id] = (now, reading)
            dirty = True
    if dirty:
        try:
            cache.save(cached)
        except OSError:
            pass
    return readings


def _pause_resume_at(cands: list[CandidateScore], config: Config, readings: dict[str, QuotaReading],
                     now: datetime) -> Optional[str]:
    """Soonest reset among subscription/local windows that block routing."""
    threshold = config.routing.low_threshold_percent
    times = []
    for c in cands:
        if c.kind == "api":
            continue
        reading = readings.get(c.provider_id)
        if not reading:
            continue
        for w in reading.windows:
            reset = parse_time(w.resets_at)
            if reset and reset > now and w.used_percent >= threshold:
                times.append(reset)
    return iso(min(times)) if times else None


def route(config: Config, readings: dict[str, QuotaReading], ledger: Optional[Ledger] = None,
          task: str = "general", exclude: Optional[Iterable[str]] = None,
          only: Optional[Iterable[str]] = None, now: Optional[datetime] = None) -> RouteDecision:
    """Pick a provider. Subscriptions rank first, then local, then API overflow."""
    now = now or utcnow()
    ledger = ledger or Ledger()
    if task not in TASKS:
        raise ValueError(f"task must be one of {', '.join(TASKS)}")
    exclude_set = set(split_ids(exclude))
    only_set = set(split_ids(only))
    last_used = ledger.last_used_map()
    settings = config.routing

    cands: list[CandidateScore] = []
    by_id: dict[str, ProviderConfig] = {}
    for p in config.providers:
        if not p.enabled:
            continue
        if p.id in exclude_set or (only_set and p.id not in only_set):
            continue
        by_id[p.id] = p
        reading = readings.get(p.id) or QuotaReading(p.id, "unknown", notes=["No reading available."])
        cands.append(score_provider(p, reading, settings, task, last_used.get(p.id), now))

    group_rank = {k: i for i, k in enumerate(k for k in settings.order if k != "api")}
    non_api = sorted(
        (c for c in cands if c.kind != "api" and c.eligible),
        key=lambda c: (group_rank.get(c.kind, 99), -c.score, c.provider_id))
    api_ok = sorted((c for c in cands if c.kind == "api" and c.eligible),
                    key=lambda c: (-c.score, c.provider_id))
    allow_api = settings.on_all_low == "overflow_to_api" or bool(only_set)
    ranked = non_api + (api_ok if allow_api else [])

    warnings = [f"{c.provider_id}: {n}" for c in cands for n in c.notes if "stale" in n.lower()]
    decision = RouteDecision(action="pause", task=task, candidates=cands, warnings=warnings)

    if not ranked:
        decision.resume_at = _pause_resume_at(cands, config, readings, now)
        blockers = ", ".join(f"{c.provider_id} ({c.reason})" for c in cands) or "no providers configured"
        msg = f"No provider is available: {blockers}."
        if any(c.kind == "api" for c in cands) and settings.on_all_low == "pause":
            msg += " API overflow is disabled (on_all_low: pause)."
        if any(c.reason == "budget_exhausted" for c in cands):
            msg += " API budgets are exhausted for this month."
        msg += f" Resume after {decision.resume_at}." if decision.resume_at else " No reset time is known."
        decision.explanation = msg
        return decision

    top = ranked[0]
    provider = by_id[top.provider_id]
    decision.action = "run"
    decision.provider_id = top.provider_id
    decision.kind = top.kind
    decision.score = top.score
    decision.model = provider.default_model or (provider.models[0] if provider.models else None)
    decision.fallbacks = [c.provider_id for c in ranked[1:]]
    if top.kind == "api" and not non_api:
        decision.explanation = (
            f"All subscription/local providers are unavailable; overflowing to API provider "
            f"'{top.provider_id}' (within its monthly budget).")
    else:
        decision.explanation = (
            f"Selected '{top.provider_id}' ({top.kind}) with score {top.score}: "
            f"{top.remaining_percent}% remaining + {top.reset_proximity_bonus} reset bonus + "
            f"{top.task_fit_bonus} task fit - {top.cooldown_penalty} cooldown - "
            f"{top.staleness_penalty} staleness.")
    return decision


def status_report(config: Config, readings: dict[str, QuotaReading]) -> list[dict[str, Any]]:
    """Flat per-provider status rows for `qo status` / MCP."""
    rows = []
    for p in config.providers:
        r = readings.get(p.id)
        tight = r.tightest() if r else None
        rows.append({
            "id": p.id, "type": p.type, "kind": p.kind, "enabled": p.enabled,
            "status": r.status if r else "disabled",
            "tightest_used_percent": round(tight.used_percent, 2) if tight else None,
            "tightest_window": tight.key if tight else None,
            "resets_at": tight.resets_at if tight else None,
            "windows": [w.to_dict() for w in r.windows] if r else [],
            "notes": (r.notes if r else []) + ([r.error] if r and r.error else []),
            "updated_at": r.updated_at if r else None,
        })
    return rows
