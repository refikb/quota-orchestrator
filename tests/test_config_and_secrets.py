import os
import stat

import pytest
import yaml

from quota_orchestrator import secrets
from quota_orchestrator.config import (Config, ConfigError, SecretInConfigError, config_dir, config_path,
                                       load_config, load_dotenv, save_config, state_dir)
from quota_orchestrator.models import ProviderConfig

FAKE = {
    "openai": "sk-" + "a" * 30,
    "anthropic": "sk-ant-" + "b" * 30,
    "openrouter": "sk-or-" + "c" * 30,
    "google": "AIza" + "d" * 30,
    "github": "ghp_" + "e" * 30,
    "github_pat": "github_pat_" + "f" * 30,
    "bearer": "Bearer " + "g" * 20,
    "slack": "xoxb-" + "1" * 20,
}


@pytest.mark.parametrize("name", sorted(FAKE))
def test_scanner_detects_patterns(name):
    assert secrets.contains_secret(f"value {FAKE[name]} end")


def test_scanner_ignores_env_var_names():
    assert not secrets.contains_secret("OPENAI_API_KEY")
    assert not secrets.contains_secret("task-fit sk")


@pytest.mark.parametrize("name", sorted(FAKE))
def test_load_rejects_secret_without_echo(name):
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"providers": [{"id": "x", "type": "openai", "kind": "api",
                                                  "api_key_env": FAKE[name]}]}))
    with pytest.raises(SecretInConfigError) as exc:
        load_config()
    assert FAKE[name] not in str(exc.value)


def test_load_rejects_literal_api_key_field():
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"providers": [{"id": "x", "type": "openai", "api_key": "hunter2hunter2"}]}))
    with pytest.raises(SecretInConfigError) as exc:
        load_config()
    assert "hunter2" not in str(exc.value)


def test_save_rejects_secret_and_writes_nothing():
    cfg = Config(providers=[ProviderConfig(id="x", type="openai", kind="api", base_url=FAKE["openai"])])
    with pytest.raises(SecretInConfigError) as exc:
        save_config(cfg)
    assert FAKE["openai"] not in str(exc.value)
    assert not config_path().exists()


def test_invalid_env_name_rejected_without_echo():
    cfg = Config(providers=[ProviderConfig(id="x", type="openai", kind="api", api_key_env="not a name!")])
    with pytest.raises(ConfigError):
        save_config(cfg)


def test_roundtrip_and_env_dirs(tmp_path):
    cfg = Config(providers=[ProviderConfig(id="oa", type="openai", kind="api", api_key_env="OPENAI_API_KEY",
                                           monthly_budget_usd=5.0, default_model="m")])
    save_config(cfg)
    loaded = load_config()
    assert loaded.providers[0].api_key_env == "OPENAI_API_KEY"
    assert loaded.providers[0].monthly_budget_usd == 5.0
    assert config_dir() == tmp_path / "config" and state_dir() == tmp_path / "state"


def test_duplicate_ids_and_unknown_keys():
    with pytest.raises(ConfigError):
        save_config(Config(providers=[ProviderConfig(id="a", type="claude"), ProviderConfig(id="a", type="codex")]))
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({"providers": [{"id": "a", "type": "claude", "bogus": 1}]}))
    with pytest.raises(ConfigError):
        load_config()


def test_missing_config_message():
    with pytest.raises(ConfigError, match="qo init"):
        load_config()


def test_default_dirs_without_env(monkeypatch):
    monkeypatch.delenv("QO_CONFIG_DIR")
    monkeypatch.delenv("QO_STATE_DIR")
    assert config_dir().parts[-2:] == (".config", "qo")
    assert state_dir().parts[-3:] == (".local", "share", "qo")


def test_dotenv_loading_and_permissions(monkeypatch):
    env = config_dir() / ".env"
    env.parent.mkdir(parents=True)
    env.write_text('# c\nTEST_API_KEY="abc123"\nexport OTHER_QO_VAR=x\n')
    monkeypatch.delenv("OTHER_QO_VAR", raising=False)
    monkeypatch.setenv("OTHER_QO_VAR", "preset")
    names = load_dotenv()
    assert names == ["TEST_API_KEY"]
    assert os.environ["TEST_API_KEY"] == "abc123" and os.environ["OTHER_QO_VAR"] == "preset"
    monkeypatch.delenv("TEST_API_KEY")
    os.chmod(env, 0o644)
    assert "chmod 600" in secrets.env_file_permission_warning(env)
    os.chmod(env, 0o600)
    assert secrets.env_file_permission_warning(env) is None
    assert stat.S_IMODE(env.stat().st_mode) == 0o600


def test_redact_patterns_and_known_values():
    text = f"key {FAKE['openai']} and custom-secret-value"
    out = secrets.redact(text, ["custom-secret-value"])
    assert FAKE["openai"] not in out and "custom-secret-value" not in out
    assert secrets.redact_obj({"a": [FAKE["github"]]}) == {"a": [secrets.REDACTED]}
