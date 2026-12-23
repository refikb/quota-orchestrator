from datetime import timedelta

import pytest

from conftest import make_config
from quota_orchestrator.ledger import Ledger
from quota_orchestrator.models import ProviderConfig, QuotaReading, QuotaWindow, iso, utcnow
from quota_orchestrator.router import route
from quota_orchestrator.scoring import score_provider
from quota_orchestrator.config import RoutingSettings

NOW = utcnow()


def reading(pid, used, resets_in_h=None, status="ok", unit="percent"):
    reset = iso(NOW + timedelta(hours=resets_in_h)) if resets_in_h is not None else None
    return QuotaReading(pid, status, [QuotaWindow("w", used, reset)] if used is not None else [])


def sub(pid, **kw):
    return ProviderConfig(id=pid, type="custom_cli", kind="subscription", **kw)


def api(pid, **kw):
    return ProviderConfig(id=pid, type="openai", kind="api", monthly_budget_usd=10, **kw)


def test_score_formula_components():
    s = RoutingSettings(reset_bonus_max=15, reset_bonus_hours=6, fit_weight=1.0)
    p = ProviderConfig(id="c", type="custom_cli", task_fit={"coding": 7})
    c = score_provider(p, reading("c", 40, resets_in_h=3), s, "coding", None, NOW)
    assert c.remaining_percent == 60
    assert c.reset_proximity_bonus == pytest.approx(15 * 0.5 * 0.6, abs=0.01)
    assert c.task_fit_bonus == 7
    assert c.score == pytest.approx(60 + c.reset_proximity_bonus + 7, abs=0.01)


def test_cooldown_and_staleness_penalties():
    s = RoutingSettings(cooldown_minutes=10, cooldown_penalty=5, stale_penalty=20)
    p = sub("a")
    c = score_provider(p, reading("a", 10), s, "general", NOW - timedelta(minutes=5), NOW)
    assert c.cooldown_penalty == 2.5
    stale = score_provider(p, reading("a", 10, status="stale"), s, "general", None, NOW)
    assert stale.eligible and stale.staleness_penalty == 20 and stale.score == 70
    skip = score_provider(p, reading("a", 10, status="stale"), RoutingSettings(stale_policy="skip"), "general", None, NOW)
    assert not skip.eligible and skip.reason == "stale"


def test_threshold_low_and_unknown_error():
    s = RoutingSettings()
    assert score_provider(sub("a"), reading("a", 80), s, "general", None, NOW).reason == "low"
    assert score_provider(sub("a"), reading("a", 79.9), s, "general", None, NOW).eligible
    assert score_provider(sub("a"), reading("a", None, status="unknown"), s, "general", None, NOW).reason == "unknown"
    assert score_provider(sub("a"), reading("a", None, status="error"), s, "general", None, NOW).reason == "error"


def test_tightest_window_is_used():
    r = QuotaReading("a", "ok", [QuotaWindow("5h", 10), QuotaWindow("7d", 90)])
    c = score_provider(sub("a"), r, RoutingSettings(), "general", None, NOW)
    assert c.reason == "low" and c.tightest_window == "7d"


def test_subscription_before_api_even_if_api_scores_higher():
    cfg = make_config(api("oa"), sub("s1"))
    d = route(cfg, {"oa": reading("oa", 0), "s1": reading("s1", 70)}, Ledger(), now=NOW)
    assert d.provider_id == "s1" and d.fallbacks == ["oa"]


def test_best_score_among_subscriptions_and_local_order():
    local = ProviderConfig(id="loc", type="ollama", kind="local")
    cfg = make_config(sub("a"), sub("b"), local)
    d = route(cfg, {"a": reading("a", 50), "b": reading("b", 20), "loc": reading("loc", 0)}, Ledger(), now=NOW)
    assert d.provider_id == "b" and d.fallbacks == ["a", "loc"]
    d2 = route(cfg, {"a": reading("a", 95), "b": reading("b", 90), "loc": reading("loc", 0)}, Ledger(), now=NOW)
    assert d2.provider_id == "loc" and d2.kind == "local"


def test_overflow_to_api_within_budget_and_pause_when_exhausted():
    cfg = make_config(sub("s"), api("oa"))
    r = {"s": reading("s", 95, resets_in_h=2), "oa": reading("oa", 50)}
    d = route(cfg, r, Ledger(), now=NOW)
    assert d.action == "run" and d.provider_id == "oa" and "overflowing" in d.explanation
    r["oa"] = reading("oa", 100)
    d = route(cfg, r, Ledger(), now=NOW)
    assert d.action == "pause" and d.resume_at == r["s"].windows[0].resets_at
    assert "exhausted" in d.explanation


def test_on_all_low_pause_never_uses_api():
    cfg = make_config(sub("s"), api("oa"), on_all_low="pause")
    d = route(cfg, {"s": reading("s", 99, resets_in_h=1), "oa": reading("oa", 0)}, Ledger(), now=NOW)
    assert d.action == "pause" and d.resume_at and "pause" in d.explanation


def test_exclude_only_and_task_validation():
    cfg = make_config(sub("a"), sub("b"))
    r = {"a": reading("a", 10), "b": reading("b", 50)}
    assert route(cfg, r, Ledger(), exclude=["a"], now=NOW).provider_id == "b"
    assert route(cfg, r, Ledger(), only=["b"], now=NOW).provider_id == "b"
    with pytest.raises(ValueError):
        route(cfg, r, Ledger(), task="nonsense", now=NOW)


def test_recent_use_cooldown_shifts_choice():
    cfg = make_config(sub("a"), sub("b"))
    r = {"a": reading("a", 20), "b": reading("b", 22)}
    ledger = Ledger()
    ledger.record("a", "subscription", now=NOW)
    assert route(cfg, r, ledger, now=NOW).provider_id == "b"


def test_stale_warning_surfaces():
    cfg = make_config(sub("a"))
    r = {"a": QuotaReading("a", "stale", [QuotaWindow("w", 10)], notes=["Manual usage is stale (30h)"])}
    d = route(cfg, r, Ledger(), now=NOW)
    assert d.action == "run" and any("stale" in w for w in d.warnings)


def test_no_providers_pauses():
    d = route(make_config(), {}, Ledger(), now=NOW)
    assert d.action == "pause" and "no providers" in d.explanation
