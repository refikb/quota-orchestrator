"""Shared fixtures: isolated config/state dirs and fake-secret builders."""

from __future__ import annotations

import pytest

from quota_orchestrator.adapters import base, cursor
from quota_orchestrator.config import Config, RoutingSettings
from quota_orchestrator.models import ProviderConfig


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    cfg, state = tmp_path / "config", tmp_path / "state"
    monkeypatch.setenv("QO_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("QO_STATE_DIR", str(state))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))  # no real OpenCode sign-in
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY",
                 "OPENCODE_API_KEY", "TEST_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    # never read this machine's real Cursor login from a test
    monkeypatch.setattr(cursor, "read_access_token", lambda: None)
    return cfg, state


@pytest.fixture
def fake_openai_key():
    """A syntactically key-like string built at runtime (not a real credential)."""
    return "sk-" + "A1b2C3d4" * 4


@pytest.fixture
def no_binaries(monkeypatch):
    monkeypatch.setattr(base, "which", lambda name: None)


def make_config(*providers: ProviderConfig, **routing) -> Config:
    return Config(providers=list(providers), routing=RoutingSettings(**routing))
