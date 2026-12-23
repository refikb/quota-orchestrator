"""Load and save config.yaml. Config holds env var names only, never secrets."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Optional

import yaml

from .models import ProviderConfig
from .secrets import ENV_NAME_RE, SecretInConfigError, ensure_no_secrets, load_env_file

KINDS = ("subscription", "local", "api")
TASKS = ("coding", "writing", "research", "reasoning", "general", "image", "video")
# qo never guesses which tool can make media: these run only on providers the user lists.
MEDIA_TASKS = ("image", "video")
ON_ALL_LOW = ("overflow_to_api", "pause")
CONFIG_VERSION = 1

__all__ = ["Config", "ConfigError", "SecretInConfigError", "RoutingSettings"]


class ConfigError(ValueError):
    """Raised for invalid or missing configuration."""


def config_dir() -> Path:
    env = os.environ.get("QO_CONFIG_DIR")
    return Path(env).expanduser() if env else Path.home() / ".config" / "qo"


def state_dir() -> Path:
    env = os.environ.get("QO_STATE_DIR")
    return Path(env).expanduser() if env else Path.home() / ".local" / "share" / "qo"


def config_path() -> Path:
    return config_dir() / "config.yaml"


def load_dotenv() -> list[str]:
    """Load <config_dir>/.env (does not override real environment)."""
    return load_env_file(config_dir() / ".env")


@dataclass
class RoutingSettings:
    order: list[str] = field(default_factory=lambda: ["subscription", "local", "api"])
    low_threshold_percent: float = 80.0
    on_all_low: str = "overflow_to_api"
    reset_bonus_max: float = 15.0
    reset_bonus_hours: float = 6.0
    fit_weight: float = 1.0
    cooldown_minutes: float = 10.0
    cooldown_penalty: float = 5.0
    stale_penalty: float = 20.0
    stale_policy: str = "penalize"  # penalize | skip
    cache_ttl_seconds: float = 300.0

    def validate(self) -> None:
        for kind in self.order:
            if kind not in KINDS:
                raise ConfigError(f"routing.order contains unknown kind '{kind}'")
        if self.on_all_low not in ON_ALL_LOW:
            raise ConfigError(f"routing.on_all_low must be one of {ON_ALL_LOW}")
        if self.stale_policy not in ("penalize", "skip"):
            raise ConfigError("routing.stale_policy must be 'penalize' or 'skip'")
        if not 0 < self.low_threshold_percent <= 100:
            raise ConfigError("routing.low_threshold_percent must be in (0, 100]")


@dataclass
class Config:
    providers: list[ProviderConfig] = field(default_factory=list)
    routing: RoutingSettings = field(default_factory=RoutingSettings)
    version: int = CONFIG_VERSION
    # task -> provider ids in the user's order, each optionally "id:model"
    priorities: dict[str, list[str]] = field(default_factory=dict)

    def priority(self, task: str) -> dict[str, Optional[str]]:
        """Listed providers for ``task`` in order, mapped to the model to use (or None)."""
        out: dict[str, Optional[str]] = {}
        for entry in self.priorities.get(task, []):
            pid, _, model = entry.partition(":")
            out[pid] = model or None
        return out

    def get(self, provider_id: str) -> Optional[ProviderConfig]:
        for p in self.providers:
            if p.id == provider_id:
                return p
        return None

    def to_dict(self) -> dict[str, Any]:
        defaults = RoutingSettings()
        routing = {
            f.name: getattr(self.routing, f.name)
            for f in fields(RoutingSettings)
            if f.name == "order" or getattr(self.routing, f.name) != getattr(defaults, f.name)
            or f.name in ("low_threshold_percent", "on_all_low")
        }
        data: dict[str, Any] = {"version": self.version, "routing": routing}
        if self.priorities:
            data["priorities"] = {task: list(entries) for task, entries in self.priorities.items()}
        data["providers"] = [p.to_dict() for p in self.providers]
        return data

    def validate(self) -> None:
        self.routing.validate()
        seen: set[str] = set()
        for p in self.providers:
            if not p.id or not isinstance(p.id, str):
                raise ConfigError("every provider needs a string 'id'")
            if p.id in seen:
                raise ConfigError(f"duplicate provider id '{p.id}'")
            seen.add(p.id)
            if p.kind not in KINDS:
                raise ConfigError(f"provider '{p.id}': kind must be one of {KINDS}")
            if p.api_key_env is not None and not ENV_NAME_RE.match(p.api_key_env):
                raise ConfigError(
                    f"provider '{p.id}': api_key_env must be an environment variable NAME "
                    "(letters, digits, underscore)"
                )
            for task in p.task_fit:
                if task not in TASKS:
                    raise ConfigError(f"provider '{p.id}': unknown task category '{task}'")
        for task, entries in self.priorities.items():
            self.validate_priority(task, entries)

    def validate_priority(self, task: str, entries: Any) -> None:
        if task not in TASKS:
            raise ConfigError(f"priorities: unknown task category '{task}'")
        if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
            raise ConfigError(f"priorities.{task} must be a list of provider ids (or id:model)")
        seen: set[str] = set()
        for entry in entries:
            pid = entry.partition(":")[0]
            provider = self.get(pid)
            if provider is None:
                raise ConfigError(f"priorities.{task}: unknown provider '{pid}'")
            if pid in seen:
                raise ConfigError(f"priorities.{task}: provider '{pid}' is listed twice")
            seen.add(pid)
            if task in MEDIA_TASKS and provider.kind != "subscription":
                raise ConfigError(f"priorities.{task}: '{pid}' cannot be used; qo only gets text back "
                                  "from API and local providers")


def _provider_from_dict(raw: dict[str, Any]) -> ProviderConfig:
    if not isinstance(raw, dict):
        raise ConfigError("each provider entry must be a mapping")
    known = {f.name for f in fields(ProviderConfig)}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"provider '{raw.get('id', '?')}': unknown keys {unknown}")
    if "id" not in raw or "type" not in raw:
        raise ConfigError("each provider needs 'id' and 'type'")
    return ProviderConfig(**raw)


def config_from_dict(data: dict[str, Any]) -> Config:
    if not isinstance(data, dict):
        raise ConfigError("config root must be a mapping")
    ensure_no_secrets(data)
    routing_raw = data.get("routing") or {}
    known = {f.name for f in fields(RoutingSettings)}
    unknown = sorted(set(routing_raw) - known)
    if unknown:
        raise ConfigError(f"unknown routing keys {unknown}")
    cfg = Config(
        providers=[_provider_from_dict(p) for p in data.get("providers") or []],
        routing=RoutingSettings(**routing_raw),
        version=int(data.get("version", CONFIG_VERSION)),
        priorities=data.get("priorities") or {},
    )
    if not isinstance(cfg.priorities, dict):
        raise ConfigError("priorities must be a mapping of task to a list of providers")
    cfg.validate()
    return cfg


def load_config(path: Optional[Path] = None) -> Config:
    """Load config; raises SecretInConfigError if a literal secret is present."""
    path = path or config_path()
    if not path.is_file():
        raise ConfigError(f"No config at {path}. Run `qo init` first.")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc.__class__.__name__}") from None
    return config_from_dict(data)


def save_config(cfg: Config, path: Optional[Path] = None) -> Path:
    """Validate, scan for secrets, then write config atomically."""
    path = path or config_path()
    cfg.validate()
    data = cfg.to_dict()
    ensure_no_secrets(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(data, sort_keys=False, default_flow_style=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


KIND_BY_TYPE = {
    "claude": "subscription",
    "codex": "subscription",
    "gemini": "subscription",
    "opencode": "subscription",
    "copilot": "subscription",
    "cursor": "subscription",
    "custom_cli": "subscription",
    "ollama": "local",
    "openai": "api",
    "gemini_api": "api",
    "anthropic": "api",
    "openrouter": "api",
    "openai_compatible": "api",
}
