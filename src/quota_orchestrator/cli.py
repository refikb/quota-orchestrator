"""Command-line interface for quota-orchestrator (`qo`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Optional, Sequence

from . import __version__
from .adapters import REGISTRY, build_adapter
from .config import (KIND_BY_TYPE, KINDS, TASKS, Config, ConfigError, SecretInConfigError, config_dir,
                     config_path, load_config, load_dotenv, save_config, state_dir)
from .ledger import Ledger, ManualUsageStore
from .onboarding import format_priorities, resolve_names, run_wizard
from .models import ProviderConfig
from .router import collect_readings, route, status_report
from .runner import run_task
from .secrets import env_file_permission_warning, redact

CLI_TYPES = ["claude", "codex", "gemini", "opencode", "copilot", "cursor"]


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def _fmt_pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0f}%"


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    answer = input(f"{prompt}{suffix}: ").strip()
    return answer or default


def _load_or_exit() -> Config:
    return load_config()


# --- init -----------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> int:
    path = config_path()
    if path.exists() and not args.force:
        print(f"Config already exists at {path}. Use --force to overwrite.", file=sys.stderr)
        return 1
    detected: list[ProviderConfig] = []
    for t in CLI_TYPES:
        cfg = ProviderConfig(id=t, type=t, kind="subscription")
        if build_adapter(cfg).detect().installed:
            detected.append(cfg)
    if args.non_interactive:
        config = Config(providers=detected)
        if not detected:
            print("No supported CLIs detected; writing an empty config. Add providers with `qo provider add`.")
    else:
        config = run_wizard(detected, _ask)
    save_config(config, path)
    config_dir().mkdir(parents=True, exist_ok=True)
    if args.non_interactive:
        print(f"Wrote {path} with {len(config.providers)} provider(s).")
        print("Next: `qo status`, `qo route --task coding`. API keys go in env vars or "
              f"{config_dir() / '.env'} (chmod 600) - never in config.yaml.")
    else:
        print(f"\nSaved to {path}. Try these next:")
        print("  qo status                see the quota you have left")
        print("  qo route --task coding   see who would take your next coding task")
        print("  qo priority set coding claude codex    change your order any time")
        if any(p.api_key_env for p in config.providers):
            print(f"Put API keys in env vars or {config_dir() / '.env'} (chmod 600), never in config.yaml.")
    return 0


# --- provider -------------------------------------------------------------

def cmd_provider_list(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    rows = []
    for p in cfg.providers:
        d = build_adapter(p).detect()
        rows.append({"id": p.id, "type": p.type, "kind": p.kind, "enabled": p.enabled,
                     "installed": d.installed, "detail": d.detail})
    if getattr(args, "json", False):
        _print_json(rows)
        return 0
    if not rows:
        print("No providers configured. Run `qo init` or `qo provider add`.")
    for r in rows:
        flag = "ok " if r["installed"] else "-- "
        print(f"{flag}{r['id']:<14} {r['type']:<18} {r['kind']:<13} "
              f"{'enabled' if r['enabled'] else 'disabled':<9} {r['detail']}")
    return 0


def cmd_provider_add(args: argparse.Namespace) -> int:
    cfg = load_config() if config_path().exists() else Config()
    pid, ptype = args.id, args.type
    interactive = not args.non_interactive and (not pid or not ptype)
    if interactive:
        print(f"Known types: {', '.join(sorted(REGISTRY))}")
        ptype = ptype or _ask("Provider type")
        pid = pid or _ask("Provider id", ptype)
    if not pid or not ptype:
        print("--id and --type are required with --non-interactive.", file=sys.stderr)
        return 2
    if ptype not in REGISTRY:
        print(f"Unknown type '{ptype}'. Known: {', '.join(sorted(REGISTRY))}", file=sys.stderr)
        return 2
    kind = args.kind or KIND_BY_TYPE.get(ptype, "subscription")
    entry = ProviderConfig(id=pid, type=ptype, kind=kind)
    if interactive and kind == "api":
        entry.api_key_env = args.api_key_env or _ask("Env var NAME holding the API key")
        entry.default_model = args.model or _ask("Default model")
        budget = args.monthly_budget_usd if args.monthly_budget_usd is not None else _ask("Monthly budget USD (blank=none)")
        entry.monthly_budget_usd = float(budget) if budget not in ("", None) else None
    else:
        entry.api_key_env = args.api_key_env
        entry.default_model = args.model
        entry.monthly_budget_usd = args.monthly_budget_usd
    entry.base_url = args.base_url
    entry.command = args.command
    entry.monthly_token_cap = args.monthly_token_cap
    if cfg.get(pid):
        print(f"Provider '{pid}' already exists.", file=sys.stderr)
        return 1
    cfg.providers.append(entry)
    save_config(cfg)
    print(f"Added provider '{pid}' ({ptype}, {kind}).")
    return 0


def cmd_provider_set_usage(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    if cfg.get(args.id) is None:
        print(f"Unknown provider '{args.id}'.", file=sys.stderr)
        return 1
    try:
        ManualUsageStore().set_usage(args.id, args.used_percent, args.window, args.resets)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Recorded {args.used_percent:g}% used for '{args.id}' (window: {args.window}).")
    return 0


# --- priority -------------------------------------------------------------

def cmd_priority_list(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    if args.json:
        _print_json(cfg.priorities)
        return 0
    for line in format_priorities(cfg):
        print(line)
    return 0


def cmd_priority_set(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    entries, unknown = resolve_names(" ".join(args.providers), cfg.providers)
    if unknown:
        print(f"Error: unknown provider '{' '.join(unknown)}'. Known: {', '.join(p.id for p in cfg.providers)}",
              file=sys.stderr)
        return 1
    if not entries:
        print("Name at least one provider, or use `qo priority clear`.", file=sys.stderr)
        return 2
    cfg.priorities[args.task] = entries
    save_config(cfg)
    print(f"{args.task}: {' -> '.join(entries)}")
    return 0


def cmd_priority_clear(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    cfg.priorities.pop(args.task, None)
    save_config(cfg)
    print(f"Cleared your {args.task} priorities.")
    return 0


# --- status / route -------------------------------------------------------

def cmd_status(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    rows = status_report(cfg, collect_readings(cfg, fresh=args.fresh))
    if args.json:
        _print_json(rows)
        return 0
    if not rows:
        print("No providers configured.")
    for r in rows:
        print(f"{r['id']:<14} {r['kind']:<13} {r['status']:<8} used {_fmt_pct(r['tightest_used_percent']):>5} "
              f"({r['tightest_window'] or '-'})  resets {r['resets_at'] or '-'}")
        for note in r["notes"]:
            print(f"    note: {note}")
    return 0


def cmd_route(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    readings = collect_readings(cfg, fresh=args.fresh)
    decision = route(cfg, readings, Ledger(), args.task, args.exclude, args.only)
    if args.json:
        _print_json(decision.to_dict())
        return 0 if decision.action == "run" else 3
    print(decision.explanation)
    if decision.action == "run":
        print(f"-> provider={decision.provider_id} model={decision.model or '(default)'} "
              f"fallbacks={','.join(decision.fallbacks) or '-'}")
    for c in decision.candidates:
        print(f"   {c.provider_id:<14} {'eligible' if c.eligible else 'skipped ':<9} reason={c.reason:<16} score={c.score}")
    for w in decision.warnings:
        print(f"   warning: {w}")
    return 0 if decision.action == "run" else 3


# --- run ------------------------------------------------------------------

def cmd_run(args: argparse.Namespace) -> int:
    cfg = _load_or_exit()
    prompt = args.prompt
    if args.prompt_file:
        try:
            with open(args.prompt_file, encoding="utf-8") as fh:
                prompt = fh.read()
        except OSError as exc:
            print(f"Cannot read prompt file: {exc.__class__.__name__}", file=sys.stderr)
            return 2
    elif prompt is None and not sys.stdin.isatty():
        prompt = sys.stdin.read()
    result = run_task(cfg, prompt or "", task=args.task, provider=args.provider, model=args.model,
                      workdir=args.workdir, dry_run=args.dry_run, fresh=args.fresh)
    if args.json:
        _print_json(result.to_dict())
    else:
        if result.dry_run and result.ok:
            print(f"[qo] dry run: provider={result.provider_id} model={result.model or '(default)'}")
            print("[qo] would run: " + " ".join(redact(c) if len(c) < 80 else c[:77] + "..." for c in result.command))
        else:
            if result.stdout:
                sys.stdout.write(result.stdout if result.stdout.endswith("\n") else result.stdout + "\n")
            if result.stderr:
                sys.stderr.write(result.stderr if result.stderr.endswith("\n") else result.stderr + "\n")
            if not result.ok:
                print(f"[qo] {result.error}", file=sys.stderr)
            elif result.provider_id:
                print(f"[qo] ran via {result.provider_id}", file=sys.stderr)
    if result.paused:
        return 3
    return 0 if result.ok else 1


# --- doctor ---------------------------------------------------------------

def run_doctor() -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        checks.append({"check": name, "status": status, "detail": detail})

    add("python", "ok" if sys.version_info >= (3, 10) else "fail", sys.version.split()[0])
    add("config_dir", "ok", str(config_dir()))
    add("state_dir", "ok", str(state_dir()))
    cfg: Optional[Config] = None
    try:
        cfg = load_config()
        add("config", "ok", f"{config_path()} ({len(cfg.providers)} providers)")
    except SecretInConfigError as exc:
        add("config", "fail", str(exc))
    except ConfigError as exc:
        add("config", "warn", str(exc))
    env_path = config_dir() / ".env"
    if env_path.exists():
        warn = env_file_permission_warning(env_path)
        add("env_file", "warn" if warn else "ok", warn or f"{env_path} permissions OK")
    else:
        add("env_file", "ok", "no .env file (optional)")
    try:
        state_dir().mkdir(parents=True, exist_ok=True)
        probe = state_dir() / ".write_test"
        probe.write_text("ok")
        probe.unlink()
        add("state_writable", "ok", "state directory is writable")
    except OSError:
        add("state_writable", "fail", "state directory is not writable")
    if cfg:
        for p in cfg.providers:
            d = build_adapter(p).detect()
            add(f"provider:{p.id}", "ok" if d.installed else "warn", d.detail)
            if p.api_key_env and not os.environ.get(p.api_key_env):
                add(f"env:{p.api_key_env}", "warn", "environment variable is not set")
        if any(p.type == "copilot" for p in cfg.providers):
            from .adapters.copilot import SDK_HINT, sdk_available
            add("copilot_sdk", "ok" if sdk_available() else "warn",
                "installed" if sdk_available() else SDK_HINT)
    return checks


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = run_doctor()
    if args.json:
        _print_json(checks)
    else:
        for c in checks:
            print(f"[{c['status']:<4}] {c['check']:<22} {c['detail']}")
    return 1 if any(c["status"] == "fail" for c in checks) else 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import serve
    serve()
    return 0


# --- parser ---------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qo", description="Route AI tasks across your subscriptions and API keys by live quota pace.")
    parser.add_argument("--version", action="version", version=f"qo {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="guided setup: detected CLIs, extra providers, priorities")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    prov = sub.add_parser("provider", help="manage providers")
    psub = prov.add_subparsers(dest="provider_command", required=True)
    p = psub.add_parser("list", help="list providers")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_provider_list)
    p = psub.add_parser("add", help="add a provider (wizard if flags omitted)")
    p.add_argument("--id")
    p.add_argument("--type", choices=sorted(REGISTRY))
    p.add_argument("--kind", choices=KINDS)
    p.add_argument("--api-key-env", help="NAME of the env var holding the key (never the key itself)")
    p.add_argument("--base-url")
    p.add_argument("--model")
    p.add_argument("--command")
    p.add_argument("--monthly-budget-usd", type=float)
    p.add_argument("--monthly-token-cap", type=int)
    p.add_argument("--non-interactive", action="store_true")
    p.set_defaults(func=cmd_provider_add)
    p = psub.add_parser("set-usage", help="record manually read usage (e.g. for cursor)")
    p.add_argument("id")
    p.add_argument("--used-percent", type=float, required=True)
    p.add_argument("--window", default="default")
    p.add_argument("--resets", help="ISO-8601 reset time")
    p.set_defaults(func=cmd_provider_set_usage)

    prio = sub.add_parser("priority", help="choose which provider to use first for each task")
    prsub = prio.add_subparsers(dest="priority_command", required=True)
    p = prsub.add_parser("list", help="show priorities")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_priority_list)
    p = prsub.add_parser("set", help="e.g. `qo priority set coding claude codex` (id or id:model)")
    p.add_argument("task", choices=TASKS)
    p.add_argument("providers", nargs="+")
    p.set_defaults(func=cmd_priority_set)
    p = prsub.add_parser("clear", help="go back to automatic routing for a task")
    p.add_argument("task", choices=TASKS)
    p.set_defaults(func=cmd_priority_clear)

    p = sub.add_parser("status", help="show live quota per provider")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fresh", action="store_true", help="bypass the quota cache")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("route", help="decide which provider to use")
    p.add_argument("--task", choices=TASKS, default="general")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fresh", action="store_true")
    p.add_argument("--exclude", action="append", help="provider id(s), comma-separated or repeated")
    p.add_argument("--only", action="append", help="restrict to provider id(s)")
    p.set_defaults(func=cmd_route)

    p = sub.add_parser("run", help="route and execute a prompt")
    p.add_argument("--task", choices=TASKS, default="general")
    p.add_argument("--provider")
    p.add_argument("--model")
    p.add_argument("--workdir")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--prompt")
    g.add_argument("--prompt-file")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--fresh", action="store_true")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("mcp", help="start the stdio MCP server")
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("doctor", help="diagnose configuration and providers")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_doctor)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        load_dotenv()
        return int(args.func(args))
    except (ConfigError, SecretInConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except EOFError:
        print("Error: no interactive input available; pass --non-interactive.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
