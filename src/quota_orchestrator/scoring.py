"""Live pace scoring.

score = remaining_percent + reset_proximity_bonus + task_fit_bonus
        - cooldown_penalty - staleness_penalty
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from .config import RoutingSettings
from .models import CandidateScore, ProviderConfig, QuotaReading, parse_time, utcnow

# Mild, tunable defaults (0-10). Override per provider with `task_fit:`.
DEFAULT_TASK_FIT: dict[str, dict[str, float]] = {
    "claude": {"coding": 8, "writing": 8, "research": 5, "reasoning": 8, "general": 5},
    "codex": {"coding": 9, "writing": 3, "research": 3, "reasoning": 6, "general": 4},
    "gemini": {"coding": 5, "writing": 5, "research": 8, "reasoning": 6, "general": 6},
    "opencode": {"coding": 6, "writing": 4, "research": 4, "reasoning": 5, "general": 5},
    "copilot": {"coding": 7, "writing": 3, "research": 3, "reasoning": 4, "general": 4},
    "cursor": {"coding": 7, "writing": 3, "research": 2, "reasoning": 4, "general": 3},
    "ollama": {"coding": 3, "writing": 3, "research": 1, "reasoning": 2, "general": 4},
}


def task_fit_value(provider: ProviderConfig, task: str) -> float:
    table = {**DEFAULT_TASK_FIT.get(provider.type, {}), **provider.task_fit}
    return float(table.get(task, 0.0))


def reset_proximity_bonus(reading: QuotaReading, settings: RoutingSettings, now: datetime) -> float:
    """Reward windows that still have quota but reset soon ("use it or lose it")."""
    best = 0.0
    horizon = settings.reset_bonus_hours
    if horizon <= 0:
        return 0.0
    for w in reading.windows:
        reset = parse_time(w.resets_at)
        if reset is None or w.used_percent >= 100.0:
            continue
        hours = (reset - now).total_seconds() / 3600.0
        if hours <= 0 or hours > horizon:
            continue
        closeness = 1.0 - hours / horizon
        remaining_fraction = (100.0 - w.used_percent) / 100.0
        best = max(best, settings.reset_bonus_max * closeness * remaining_fraction)
    return best


def cooldown_penalty(last_used: Optional[datetime], settings: RoutingSettings, now: datetime) -> float:
    if last_used is None or settings.cooldown_minutes <= 0:
        return 0.0
    minutes = (now - last_used).total_seconds() / 60.0
    if minutes < 0 or minutes >= settings.cooldown_minutes:
        return 0.0
    return settings.cooldown_penalty * (1.0 - minutes / settings.cooldown_minutes)


def score_provider(provider: ProviderConfig, reading: QuotaReading, settings: RoutingSettings,
                   task: str, last_used: Optional[datetime] = None,
                   now: Optional[datetime] = None) -> CandidateScore:
    """Score one provider; ``eligible`` and ``reason`` explain the verdict."""
    now = now or utcnow()
    cand = CandidateScore(provider_id=provider.id, kind=provider.kind, eligible=True,
                          notes=list(reading.notes))
    if reading.error:
        cand.notes.append(reading.error)

    if reading.status == "error":
        cand.eligible, cand.reason = False, "error"
    elif reading.status == "unknown":
        cand.eligible, cand.reason = False, "unknown"

    tight = reading.tightest()
    used = tight.used_percent if tight else 0.0
    if tight:
        cand.tightest_used_percent = round(used, 2)
        cand.tightest_window = tight.key
        cand.resets_at = tight.resets_at
    elif cand.eligible:
        cand.tightest_used_percent = 0.0

    if cand.eligible:
        if provider.kind == "api":
            if used >= 100.0:
                cand.eligible, cand.reason = False, "budget_exhausted"
        elif used >= settings.low_threshold_percent:
            cand.eligible, cand.reason = False, "low"

    cand.remaining_percent = round(max(0.0, 100.0 - used), 2)
    cand.reset_proximity_bonus = round(reset_proximity_bonus(reading, settings, now), 2)
    cand.task_fit_bonus = round(settings.fit_weight * task_fit_value(provider, task), 2)
    cand.cooldown_penalty = round(cooldown_penalty(last_used, settings, now), 2)

    if reading.status == "stale":
        cand.staleness_penalty = settings.stale_penalty
        if cand.eligible:
            if settings.stale_policy == "skip":
                cand.eligible, cand.reason = False, "stale"
            else:
                cand.reason = "stale"
        cand.notes.append("Reading is stale; treat this score as an estimate.")

    cand.score = round(
        cand.remaining_percent + cand.reset_proximity_bonus + cand.task_fit_bonus
        - cand.cooldown_penalty - cand.staleness_penalty, 2)
    return cand
