import json

import pytest

from quota_orchestrator import cli, onboarding
from quota_orchestrator.adapters import base
from quota_orchestrator.adapters.base import ProcResult
from quota_orchestrator.config import config_path, load_config


def test_init_without_input_fails_cleanly(monkeypatch, capsys):
    def no_input(_prompt=""):
        raise EOFError

    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/claude" if n == "claude" else None)
    monkeypatch.setattr("builtins.input", no_input)
    monkeypatch.setattr(onboarding, "collect_readings", lambda cfg, fresh=False: {})
    assert cli.main(["init"]) == 2
    assert "--non-interactive" in capsys.readouterr().err


def qo(*args, capsys=None):
    code = cli.main(list(args))
    out = capsys.readouterr() if capsys else None
    return code, out


@pytest.fixture
def with_claude(monkeypatch):
    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/" + n if n == "cursor-agent" else None)


def test_init_non_interactive_and_force(capsys, with_claude):
    code, out = qo("init", "--non-interactive", capsys=capsys)
    assert code == 0 and "cursor" in {p.id for p in load_config().providers}
    code, out = qo("init", "--non-interactive", capsys=capsys)
    assert code == 1 and "--force" in out.err
    assert qo("init", "--non-interactive", "--force", capsys=capsys)[0] == 0


def test_init_with_nothing_detected(capsys, no_binaries):
    assert qo("init", "--non-interactive", capsys=capsys)[0] == 0
    assert load_config().providers == []


def test_provider_add_list_and_set_usage(capsys, no_binaries, monkeypatch):
    qo("init", "--non-interactive", capsys=capsys)
    code, _ = qo("provider", "add", "--id", "oa", "--type", "openai", "--api-key-env", "OPENAI_API_KEY",
                 "--model", "m", "--monthly-budget-usd", "5", "--non-interactive", capsys=capsys)
    assert code == 0 and load_config().get("oa").kind == "api"
    qo("provider", "add", "--id", "cursor", "--type", "cursor", "--non-interactive", capsys=capsys)
    code, out = qo("provider", "list", "--json", capsys=capsys)
    assert {r["id"] for r in json.loads(out.out)} == {"oa", "cursor"}
    code, out = qo("provider", "set-usage", "cursor", "--used-percent", "42", "--resets", "2030-01-01T00:00:00Z", capsys=capsys)
    assert code == 0
    code, out = qo("status", "--json", capsys=capsys)
    rows = {r["id"]: r for r in json.loads(out.out)}
    assert rows["cursor"]["tightest_used_percent"] == 42.0 and rows["oa"]["status"] == "error"
    assert qo("provider", "set-usage", "ghost", "--used-percent", "1", capsys=capsys)[0] == 1
    assert qo("provider", "set-usage", "cursor", "--used-percent", "400", capsys=capsys)[0] == 2


def test_provider_add_rejects_secret_as_env_name(capsys, no_binaries):
    qo("init", "--non-interactive", capsys=capsys)
    secret = "sk-" + "q" * 30
    code, out = qo("provider", "add", "--id", "x", "--type", "openai", "--api-key-env", secret,
                   "--non-interactive", capsys=capsys)
    assert code == 1 and secret not in out.out + out.err
    assert secret not in config_path().read_text()


def test_provider_add_requires_flags_non_interactive(capsys, no_binaries):
    qo("init", "--non-interactive", capsys=capsys)
    assert qo("provider", "add", "--non-interactive", capsys=capsys)[0] == 2


def test_provider_add_wizard(capsys, no_binaries, monkeypatch):
    qo("init", "--non-interactive", capsys=capsys)
    answers = iter(["openai", "myoa", "OPENAI_API_KEY", "gpt-x", "7.5"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert qo("provider", "add", capsys=capsys)[0] == 0
    p = load_config().get("myoa")
    assert p.monthly_budget_usd == 7.5 and p.default_model == "gpt-x"


def test_route_and_run_flow(capsys, no_binaries):
    qo("init", "--non-interactive", capsys=capsys)
    qo("provider", "add", "--id", "cursor", "--type", "cursor", "--non-interactive", capsys=capsys)
    qo("provider", "set-usage", "cursor", "--used-percent", "10", capsys=capsys)
    code, out = qo("route", "--task", "coding", "--json", capsys=capsys)
    data = json.loads(out.out)
    assert code == 0 and data["provider_id"] == "cursor" and data["candidates"][0]["score"] > 0
    code, out = qo("run", "--prompt", "hi", "--dry-run", capsys=capsys)
    assert code == 0 and "dry run" in out.out
    code, out = qo("run", "--prompt", "", "--dry-run", "--json", capsys=capsys)
    assert code == 1 and "Empty prompt" in json.loads(out.out)["error"]


def test_run_prompt_file_and_real_exec(capsys, no_binaries, monkeypatch, tmp_path):
    qo("init", "--non-interactive", capsys=capsys)
    qo("provider", "add", "--id", "cursor", "--type", "cursor", "--non-interactive", capsys=capsys)
    qo("provider", "set-usage", "cursor", "--used-percent", "10", capsys=capsys)
    pf = tmp_path / "p.txt"
    pf.write_text("from file")
    monkeypatch.setattr(base, "which", lambda n: "/bin/cursor-agent")
    seen = []
    monkeypatch.setattr(base, "run_process", lambda argv, **k: seen.append(argv) or ProcResult(0, "OUT"))
    code, out = qo("run", "--prompt-file", str(pf), capsys=capsys)
    assert code == 0 and "OUT" in out.out and seen[0][2] == "from file"
    assert qo("run", "--prompt-file", str(tmp_path / "nope"), capsys=capsys)[0] == 2


def test_route_pause_exit_code(capsys, no_binaries):
    qo("init", "--non-interactive", capsys=capsys)
    qo("provider", "add", "--id", "cursor", "--type", "cursor", "--non-interactive", capsys=capsys)
    qo("provider", "set-usage", "cursor", "--used-percent", "99", "--resets", "2999-01-01T00:00:00Z", capsys=capsys)
    code, out = qo("route", capsys=capsys)
    assert code == 3 and "2999-01-01" in out.out


def test_missing_config_errors(capsys):
    code, out = qo("status", capsys=capsys)
    assert code == 1 and "qo init" in out.err


def test_secret_in_config_reports_error(capsys):
    config_path().parent.mkdir(parents=True)
    config_path().write_text("providers:\n  - {id: x, type: openai, api_key: abcdefghijkl}\n")
    code, out = qo("status", capsys=capsys)
    assert code == 1 and "abcdefghijkl" not in out.err
    code, out = qo("doctor", "--json", capsys=capsys)
    assert code == 1 and "abcdefghijkl" not in out.out


def test_doctor(capsys, no_binaries):
    qo("init", "--non-interactive", capsys=capsys)
    qo("provider", "add", "--id", "oa", "--type", "openai", "--api-key-env", "OPENAI_API_KEY", "--non-interactive", capsys=capsys)
    qo("provider", "add", "--id", "copilot", "--type", "copilot", "--non-interactive", capsys=capsys)
    (config_path().parent / ".env").write_text("X_QO=1\n")
    (config_path().parent / ".env").chmod(0o644)
    code, out = qo("doctor", "--json", capsys=capsys)
    checks = {c["check"]: c for c in json.loads(out.out)}
    assert code == 0 and checks["env_file"]["status"] == "warn"
    assert checks["env:OPENAI_API_KEY"]["status"] == "warn" and "copilot_sdk" in checks
    assert qo("doctor", capsys=capsys)[0] == 0


def test_version_and_help(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0 and "qo 0.1.0" in capsys.readouterr().out
