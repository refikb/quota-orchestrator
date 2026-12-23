"""Adapter registry and factory."""

from __future__ import annotations

from typing import Optional

from ..ledger import Ledger, ManualUsageStore
from ..models import ProviderConfig
from .api import API_DEFAULTS, ApiAdapter
from .base import ProviderAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .copilot import CopilotAdapter
from .cursor import CursorAdapter
from .custom_cli import CustomCliAdapter
from .gemini import GeminiAdapter
from .opencode import OpenCodeAdapter

REGISTRY: dict[str, type[ProviderAdapter]] = {
    "claude": ClaudeAdapter,
    "codex": CodexAdapter,
    "gemini": GeminiAdapter,
    "opencode": OpenCodeAdapter,
    "copilot": CopilotAdapter,
    "cursor": CursorAdapter,
    "custom_cli": CustomCliAdapter,
    **{name: ApiAdapter for name in API_DEFAULTS},
}


def build_adapter(config: ProviderConfig, ledger: Optional[Ledger] = None,
                  store: Optional[ManualUsageStore] = None) -> ProviderAdapter:
    """Instantiate the adapter for a provider config."""
    try:
        cls = REGISTRY[config.type]
    except KeyError:
        raise ValueError(f"unknown provider type '{config.type}'. Known: {', '.join(sorted(REGISTRY))}") from None
    return cls(config, ledger=ledger, store=store)


__all__ = ["REGISTRY", "build_adapter", "ProviderAdapter"]
