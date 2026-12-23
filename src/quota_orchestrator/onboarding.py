"""Guided `qo init`: detected CLIs, extra providers, per-task priorities."""

from __future__ import annotations

import re
from typing import Callable, Optional

from .adapters import REGISTRY
from .config import KIND_BY_TYPE, MEDIA_TASKS, TASKS, Config, ConfigError
from .models import ProviderConfig
from .router import collect_readings, status_report
from .secrets import ENV_NAME_RE, SecretInConfigError, ensure_no_secrets

Ask = Callable[..., str]
LABELS = {"cursor": "cursor (includes Grok: one shared quota)"}


def parse_priority(text: str) -> list[str]:
    """Split "claude, codex" / "claude > codex" / "claude codex" into entries."""
    return [e for e in re.split(r"->|[\s,>]+", text) if e]


def format_priorities(config: Config) -> list[str]:
    lines = []
    for task in TASKS:
        entries = config.priorities.get(task)
        if entries:
            text = " -> ".join(entries)
        else:
            text = "not set (not routed)" if task in MEDIA_TASKS else "automatic"
        lines.append(f"  {task:<10} {text}")
    return lines


def _yes(ask: Ask, prompt: str, default: str) -> bool:
    return ask(f"{prompt} (y/n)", default).lower().startswith("y")


def _print_quota(config: Config) -> None:
    if not config.providers:
        return
    print("\nReading quotas...")
    for row in status_report(config, collect_readings(config, fresh=True)):
        label = LABELS.get(row["type"], row["id"])
        used = row["tightest_used_percent"]
        if row["status"] in ("ok", "stale") and used is not None:
            state = f"{100 - used:.0f}% left ({row['tightest_window']})"
        elif row["status"] == "ok":
            state = "ready, no limit set"
        else:
            note = row["notes"][-1] if row["notes"] else "no reading"
            state = f"quota not readable: {note}"
        print(f"  {label}: {state}")


def _number(ask: Ask, prompt: str) -> Optional[float]:
    while True:
        text = ask(f"{prompt} (blank = none)")
        if not text:
            return None
        try:
            value = float(text)
        except ValueError:
            value = -1.0
        if 0 < value < float("inf"):
            return value
        print("  Enter a number above 0.")


def _ask_provider(config: Config, ask: Ask) -> Optional[ProviderConfig]:
    types = sorted(t for t in REGISTRY if t != "custom_cli")
    print(f"  Types: {', '.join(types)} (for your own CLI, edit the config file afterwards)")
    ptype = ask("Provider type (blank = cancel)")
    if not ptype:
        return None
    if ptype not in types:
        print("  Unknown type.")
        return None
    pid = ask("Name for it", ptype)
    if config.get(pid) or not re.fullmatch(r"[\w.-]+", pid):
        print("  That name is taken or has spaces or symbols.")
        return None
    entry = ProviderConfig(id=pid, type=ptype, kind=KIND_BY_TYPE.get(ptype, "subscription"))
    if entry.kind in ("api", "local"):
        if entry.kind == "api":
            env = ask("NAME of the environment variable holding the key (never paste the key)")
            if env and not ENV_NAME_RE.match(env):
                print("  That is not a variable name, so nothing was saved.")
                return None
            entry.api_key_env = env or None
        if ptype == "openai_compatible":
            entry.base_url = ask("Base URL") or None
        entry.default_model = ask("Model name") or None
    if entry.kind == "api":
        entry.monthly_budget_usd = _number(ask, "Monthly budget in USD")
        if entry.monthly_budget_usd:
            entry.price_input_per_mtok = _number(ask, "Price in USD per million input tokens")
            entry.price_output_per_mtok = _number(ask, "Price in USD per million output tokens")
            if not (entry.price_input_per_mtok and entry.price_output_per_mtok):
                print("  Without both prices qo may not count spend; add a token cap to be safe.")
        cap = _number(ask, "Monthly token cap")
        entry.monthly_token_cap = int(cap) if cap else None
        if not (entry.monthly_budget_usd or entry.monthly_token_cap):
            print("  With no budget or cap, this provider is never picked automatically.")
    try:
        ensure_no_secrets(entry.to_dict())
    except SecretInConfigError:
        print("  That looked like a secret key, so nothing was saved. Enter only names.")
        return None
    return entry


def _ask_priority(config: Config, ask: Ask, task: str) -> None:
    blank = "skip" if task in MEDIA_TASKS else "automatic"
    while True:
        entries = parse_priority(ask(f"{task}: first choice, then the next (blank = {blank})"))
        if not entries:
            return
        try:
            config.validate_priority(task, entries)
            ensure_no_secrets({"priorities": entries})
        except (ConfigError, SecretInConfigError) as exc:
            print(f"  {exc}")
            continue
        config.priorities[task] = entries
        return


def run_wizard(detected: list[ProviderConfig], ask: Ask) -> Config:
    """Ask the setup questions and return the config to save."""
    config = Config()
    if detected:
        print("I detected these and am adding them to quota tracking:")
        for p in detected:
            print(f"  {LABELS.get(p.type, p.id)}")
        leave_out = set(parse_priority(ask("Names to leave out (blank = keep all)")))
        config.providers = [p for p in detected if p.id not in leave_out]
        _print_quota(config)
    else:
        print("No supported CLIs detected.")

    added = False
    prompt = "\nAny other subscription, local model or API-key model to add?"
    while _yes(ask, prompt, "n"):
        entry = _ask_provider(config, ask)
        if entry:
            config.providers.append(entry)
            added = True
            print(f"  Added {entry.id}.")
        prompt = "Add another?"
    if added:
        _print_quota(config)

    if not config.providers:
        return config

    print(f"\nYour providers: {', '.join(p.id for p in config.providers)}")
    if _yes(ask, "Should I route automatically for you?", "y"):
        tasks: tuple[str, ...] = MEDIA_TASKS
        print("Images and video are never guessed. Name only tools you know can make them.")
    else:
        tasks = TASKS
        print("For each task type names in order, e.g. `claude codex`. Use id:model to pick a model.")
    if any(p.kind == "subscription" for p in config.providers) or tasks == TASKS:
        for task in tasks:
            _ask_priority(config, ask, task)

    while True:
        text = ask("\nSwitch to the next one when this % of a quota is used",
                   f"{config.routing.low_threshold_percent:g}")
        try:
            value = float(text.rstrip("%"))
        except ValueError:
            value = 0.0
        if 0 < value <= 100:
            config.routing.low_threshold_percent = value
            break
        print("  Enter a number from 1 to 100.")

    print("\nYour routing:")
    print("\n".join(format_priorities(config)))
    return config
