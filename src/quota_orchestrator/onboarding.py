"""Guided `qo init`: detected CLIs, extra providers, per-task priorities."""

from __future__ import annotations

import re
from typing import Callable, Optional

from .adapters import REGISTRY, base
from .config import KIND_BY_TYPE, MEDIA_TASKS, TASKS, Config, ConfigError
from .models import ProviderConfig
from .router import collect_readings, status_report
from .secrets import ENV_NAME_RE, SecretInConfigError, ensure_no_secrets

Ask = Callable[..., str]
LABELS = {
    "claude": "Claude Code",
    "codex": "OpenAI Codex (ChatGPT)",
    "gemini": "Google Gemini / Antigravity",
    "opencode": "OpenCode",
    "copilot": "GitHub Copilot",
    "cursor": "Cursor + Grok (one shared quota)",
}

# Extra words people type for a tool (compared without spaces, dots or dashes).
ALIASES = {
    "claude": ("claudecode",),
    "codex": ("openaicodex", "chatgpt", "openai"),
    "gemini": ("googlegemini", "google", "antigravity", "googleantigravity", "geminiantigravity", "agy"),
    "copilot": ("githubcopilot",),
    "cursor": ("grok", "cursorgrok", "cursor+grok"),
}

# Other AI CLIs qo can point out but cannot track yet: command -> name.
OTHER_CLIS = {
    "aider": "Aider", "amp": "Amp", "auggie": "Augment", "cline": "Cline", "codebuff": "Codebuff",
    "crush": "Crush", "droid": "Factory Droid", "goose": "Goose", "grok": "Grok CLI", "kimi": "Kimi CLI",
    "kiro-cli": "Kiro", "llm": "llm", "ollama": "Ollama (local models)", "qwen": "Qwen Code",
    "vibe": "Mistral Vibe",
}

WELCOME = """
Welcome to Quota Orchestrator!

I help you get the most out of your AI subscriptions. I keep an eye on how much
quota each one has left, send your tasks to the one you prefer, and move on to the
next one before you hit a limit.

Setup has 4 short steps. Press Enter to accept the suggested answer.
I will never ask you to type a password or an API key.
"""


def _key(text: str) -> str:
    return re.sub(r"[\s._()/-]+", "", text.lower())


def resolve_names(text: str, providers: list[ProviderConfig]) -> tuple[list[str], list[str]]:
    """Turn numbers, ids or product names into entries; also return what was not understood."""
    names: dict[str, str] = {}
    for p in providers:
        for alias in ALIASES.get(p.type, ()):
            names.setdefault(alias, p.id)
    for number, p in enumerate(providers, 1):
        names[str(number)] = p.id
    for p in providers:  # a real id always wins over an alias
        names[_key(p.id)] = p.id

    entries: list[str] = []
    unknown: list[str] = []
    for chunk in re.split(r"->|[,>]", text):
        words = chunk.split()
        i = 0
        while i < len(words):
            for end in range(len(words), i, -1):  # longest match first: "anti gravity"
                head, colon, model = " ".join(words[i:end]).partition(":")
                if _key(head) in names:
                    entry = names[_key(head)] + colon + model
                    if entry not in entries:
                        entries.append(entry)
                    i = end
                    break
            else:
                unknown.append(words[i])
                i += 1
    return entries, unknown


def _print_choices(providers: list[ProviderConfig]) -> None:
    print()
    for number, p in enumerate(providers, 1):
        print(f"  {number}  {p.id:<10} {LABELS.get(p.type, p.type)}")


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


def _step(number: int, title: str) -> None:
    print(f"\nStep {number} of 4: {title}")


def _print_quota(providers: list[ProviderConfig], start: int = 1) -> list[ProviderConfig]:
    """Print numbered quota lines and return the providers in the printed order."""
    config = Config(providers=providers)
    rows = status_report(config, collect_readings(config, fresh=True))
    # readable quotas first
    ordered = sorted(rows, key=lambda r: r["status"] not in ("ok", "stale"))
    for number, row in enumerate(ordered, start):
        label = LABELS.get(row["type"], row["type"])
        used = row["tightest_used_percent"]
        if row["status"] in ("ok", "stale") and used is not None:
            state = f"{100 - used:.0f}% of quota left"
        elif row["status"] == "ok":
            state = "ready, no limit set"
        else:
            note = row["notes"][-1] if row["notes"] else "no reading"
            state = f"I could not read the quota: {note}"
        print(f"  {number}  {row['id']:<10} {label}: {state}")
    by_id = {p.id: p for p in providers}
    shown = [by_id[row["id"]] for row in ordered]
    return shown + [p for p in providers if p not in shown]


def _print_others(detected: list[ProviderConfig]) -> None:
    """After the installed tools: ones qo cannot track, then ones that are missing."""
    others = [(cmd, name) for cmd, name in OTHER_CLIS.items() if base.which(cmd)]
    if others:
        print("\nAlso installed, but I cannot track their quota yet:")
        for cmd, name in others:
            print(f"  {cmd:<10} {name}")
    found = {p.type for p in detected}
    missing = [name for ptype, name in LABELS.items() if ptype not in found]
    if missing:
        print(f"\nNot installed on this computer: {', '.join(missing)}")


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
    for number, name in enumerate(types, 1):
        print(f"  {number}  {name}")
    print("  (For your own command-line tool, edit the config file afterwards.)")
    ptype = ask("Type the number of the provider type (Enter = cancel)")
    if not ptype:
        return None
    if ptype.isdigit() and 0 < int(ptype) <= len(types):
        ptype = types[int(ptype) - 1]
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
        text = ask(f"{task}: type the number(s), first choice first (Enter = {blank})")
        entries, unknown = resolve_names(text, config.providers)
        if unknown:
            print(f"  I did not understand: {' '.join(unknown)}. Type the number shown in the list.")
            continue
        if not entries:
            return
        try:
            config.validate_priority(task, entries)
            ensure_no_secrets({"priorities": entries})
        except (ConfigError, SecretInConfigError) as exc:
            print(f"  {exc}")
            continue
        config.priorities[task] = entries
        print(f"  -> {' then '.join(entries)}")
        return


def run_wizard(detected: list[ProviderConfig], ask: Ask) -> Config:
    """Ask the setup questions and return the config to save."""
    config = Config()
    print(WELCOME)
    _step(1, "Your subscriptions")
    if detected:
        print("Looking at your computer and checking quotas, this can take a few seconds...")
        print("\nI found these AI subscription tools on your computer:\n")
        detected = _print_quota(detected)
        _print_others(detected)
        print("\nI will track the quota of the tools in the first list.")
        leave_out = set(resolve_names(ask("Press Enter to keep them all, or type the numbers to leave out"),
                                      detected)[0])
        config.providers = [p for p in detected if p.id not in leave_out]
    else:
        print("I did not find any AI subscription tools on your computer. You can add one next.")
        _print_others(detected)

    _step(2, "Anything I missed?")
    print("For example another subscription, a model running on your computer, or a model you")
    print("pay for with an API key.")
    added: list[ProviderConfig] = []
    prompt = "Do you have any other to add?"
    while _yes(ask, prompt, "n"):
        entry = _ask_provider(config, ask)
        if entry:
            config.providers.append(entry)
            added.append(entry)
            print(f"  Added {entry.id}.")
        prompt = "Add another?"
    if added:
        first_new = len(config.providers) - len(added)
        config.providers[first_new:] = _print_quota(added, first_new + 1)

    if not config.providers:
        print("\nNothing to set up yet. Add one later with `qo provider add`.")
        return config

    _step(3, "Who should do what?")
    print("I can choose for you, based on the quota left and what each tool is good at.")
    print("Or you can set your own order for each kind of work: first choice, then the backup.")
    if _yes(ask, "Should I choose automatically for you?", "y"):
        tasks: tuple[str, ...] = MEDIA_TASKS
        print("\nOne exception: I never guess who can make images or video.")
        print("Name a tool only if you know it can, or press Enter to skip.")
    else:
        tasks = TASKS
        print("\nType the numbers in order. For example, 1 2 means: use 1 first, then 2.")
        print("To pick a specific model, add it after a colon, for example: 1:opus")
    if any(p.kind == "subscription" for p in config.providers) or tasks == TASKS:
        _print_choices(config.providers)
        for task in tasks:
            _ask_priority(config, ask, task)

    _step(4, "When should I switch?")
    print("When your first choice has used this much of its quota, I move to the next one.")
    while True:
        text = ask("Switch to the next one at what % used",
                   f"{config.routing.low_threshold_percent:g}")
        try:
            value = float(text.rstrip("%"))
        except ValueError:
            value = 0.0
        if 0 < value <= 100:
            config.routing.low_threshold_percent = value
            break
        print("  Enter a number from 1 to 100.")

    print("\nAll set! Here is how I will route your work:")
    print("\n".join(format_priorities(config)))
    return config
