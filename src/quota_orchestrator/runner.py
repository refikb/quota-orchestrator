"""Execute a routed task (`qo run`)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from .adapters import build_adapter
from .config import Config
from .ledger import Ledger, ManualUsageStore
from .models import ProviderConfig, QuotaReading, RouteDecision, RunResult, utcnow
from .router import collect_readings, route
from .secrets import known_secret_values, redact

# Output markers that mean "this provider is out of quota or not authorized",
# so the next candidate should be tried.
FALLBACK_PATTERNS = re.compile(
    r"rate.?limit|quota|usage limit|limit reached|too many requests|\b429\b|"
    r"insufficient[_ ]credits?|credit balance|billing|overloaded|"
    r"unauthori[sz]ed|\b401\b|\b403\b|invalid api key|authentication|not logged in|please log ?in|"
    r"is not set|login required",
    re.IGNORECASE,
)


def is_fallback_error(text: str) -> bool:
    return bool(FALLBACK_PATTERNS.search(text or ""))


def _secret_values(config: Config) -> list[str]:
    names = [p.api_key_env for p in config.providers]
    names += ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
              "OPENCODE_API_KEY", "GITHUB_TOKEN", "GH_TOKEN"]
    return known_secret_values(names)


def run_task(config: Config, prompt: str, *, task: str = "general", provider: Optional[str] = None,
             model: Optional[str] = None, workdir: Optional[str] = None, dry_run: bool = False,
             fresh: bool = False, exclude: Optional[list[str]] = None, only: Optional[list[str]] = None,
             ledger: Optional[Ledger] = None, store: Optional[ManualUsageStore] = None) -> RunResult:
    """Route (or use ``provider``), execute, fall back on quota/auth errors, log usage."""
    secrets = _secret_values(config)
    if not prompt or not prompt.strip():
        return RunResult(ok=False, error="Empty prompt: nothing to run (no-op guard).")
    if workdir and not Path(workdir).is_dir():
        return RunResult(ok=False, error=f"workdir does not exist: {workdir}")
    ledger = ledger or Ledger()
    store = store or ManualUsageStore()

    decision: Optional[RouteDecision] = None
    plan: list[tuple[ProviderConfig, Optional[str]]] = []
    if provider:
        cfg = config.get(provider)
        if cfg is None:
            return RunResult(ok=False, error=f"Unknown provider '{provider}'.")
        plan = [(cfg, model or cfg.default_model)]
    else:
        readings: dict[str, QuotaReading] = collect_readings(config, ledger, store, fresh=fresh)
        decision = route(config, readings, ledger, task, exclude, only)
        if decision.action == "pause":
            return RunResult(ok=False, paused=True, resume_at=decision.resume_at,
                             error=decision.explanation, decision=decision)
        for pid in [decision.provider_id, *decision.fallbacks]:
            cfg = config.get(pid or "")
            if cfg is not None:
                plan.append((cfg, model or cfg.default_model or (cfg.models[0] if cfg.models else None)))

    result = RunResult(ok=False, dry_run=dry_run, decision=decision)
    for cfg, chosen_model in plan:
        adapter = build_adapter(cfg, ledger=ledger, store=store)
        command = [redact(a, secrets) for a in adapter.describe_run(prompt, chosen_model, workdir)]
        if command and command[0].startswith("/") and cfg.kind != "api":
            command[0] = Path(command[0]).name  # keep absolute install paths out of output
        if dry_run:
            result.ok, result.provider_id, result.model = True, cfg.id, chosen_model
            result.command = command
            result.attempts.append({"provider": cfg.id, "dry_run": True})
            return result
        exec_res = adapter.execute(prompt, chosen_model, workdir)
        out = redact(exec_res.stdout, secrets)
        err = redact(exec_res.stderr, secrets)
        ok = exec_res.exit_code == 0
        result.attempts.append({"provider": cfg.id, "model": chosen_model,
                                "exit_code": exec_res.exit_code, "ok": ok})
        ledger.record(cfg.id, cfg.kind, model=chosen_model, task=task, tokens_in=exec_res.tokens_in,
                      tokens_out=exec_res.tokens_out, cost_usd=exec_res.cost_usd, ok=ok, now=utcnow())
        result.provider_id, result.model, result.command = cfg.id, chosen_model, command
        result.exit_code, result.stdout, result.stderr = exec_res.exit_code, out, err
        if ok:
            result.ok = True
            return result
        if provider is None and is_fallback_error(err + "\n" + out):
            result.attempts[-1]["fallback"] = True
            continue
        result.error = f"Provider '{cfg.id}' failed with exit code {exec_res.exit_code}."
        return result
    result.error = "All candidate providers failed with quota/auth errors."
    return result
