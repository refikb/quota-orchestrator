import pytest

from conftest import make_config
from quota_orchestrator.adapters import base
from quota_orchestrator.adapters.base import ExecResult, ProcResult
from quota_orchestrator.ledger import Ledger
from quota_orchestrator.models import ProviderConfig, QuotaReading, QuotaWindow
from quota_orchestrator.runner import is_fallback_error, run_task

FAKE_KEY = "sk-" + "Z9y8X7w6" * 4


def custom(pid, used=10, **kw):
    return ProviderConfig(id=pid, type="custom_cli", kind="subscription",
                          quota={"manual": True}, run={"argv": [pid, "{prompt}"]}, **kw)


@pytest.fixture
def manual(monkeypatch):
    """Give custom providers fresh manual usage."""
    from quota_orchestrator.ledger import ManualUsageStore

    def setter(pid, used):
        ManualUsageStore().set_usage(pid, used)
    return setter


def test_empty_prompt_is_noop(monkeypatch):
    monkeypatch.setattr(base, "run_process", lambda *a, **k: pytest.fail("must not run"))
    res = run_task(make_config(custom("a")), "   ")
    assert not res.ok and "Empty prompt" in res.error


def test_dry_run_does_not_execute(manual, monkeypatch):
    manual("a", 10)
    monkeypatch.setattr(base, "run_process", lambda *a, **k: pytest.fail("must not run"))
    res = run_task(make_config(custom("a")), "hello", dry_run=True)
    assert res.ok and res.dry_run and res.command == ["a", "hello"] and res.provider_id == "a"
    assert Ledger().entries() == []


def test_success_logs_ledger_and_scrubs(manual, monkeypatch):
    manual("a", 10)
    monkeypatch.setattr(base, "run_process",
                        lambda argv, **k: ProcResult(0, f"answer {FAKE_KEY}", f"warn {FAKE_KEY}"))
    res = run_task(make_config(custom("a")), "q")
    assert res.ok and FAKE_KEY not in res.stdout + res.stderr and "[REDACTED]" in res.stdout
    assert [e.provider_id for e in Ledger().entries()] == ["a"]


def test_scrubs_env_secret_values(manual, monkeypatch):
    manual("a", 10)
    monkeypatch.setenv("TEST_API_KEY", "plain-secret-value")
    cfg = make_config(custom("a"), ProviderConfig(id="x", type="openai", kind="api", api_key_env="TEST_API_KEY"))
    monkeypatch.setattr(base, "run_process", lambda argv, **k: ProcResult(0, "leak plain-secret-value"))
    assert "plain-secret-value" not in run_task(cfg, "q", provider="a").stdout


def test_fallback_on_quota_error(manual, monkeypatch):
    manual("a", 10)
    manual("b", 50)
    calls = []

    def fake(argv, **k):
        calls.append(argv[0])
        return ProcResult(1, "", "429 rate limit exceeded") if argv[0] == "a" else ProcResult(0, "from b")
    monkeypatch.setattr(base, "run_process", fake)
    res = run_task(make_config(custom("a"), custom("b")), "q")
    assert res.ok and calls == ["a", "b"] and res.provider_id == "b"
    assert res.attempts[0]["fallback"] is True


def test_no_fallback_on_ordinary_failure_or_forced(manual, monkeypatch):
    manual("a", 10)
    manual("b", 50)
    calls = []
    monkeypatch.setattr(base, "run_process", lambda argv, **k: calls.append(argv[0]) or ProcResult(2, "", "syntax bug"))
    res = run_task(make_config(custom("a"), custom("b")), "q")
    assert not res.ok and calls == ["a"] and res.exit_code == 2
    monkeypatch.setattr(base, "run_process", lambda argv, **k: ProcResult(1, "", "rate limit"))
    forced = run_task(make_config(custom("a"), custom("b")), "q", provider="b")
    assert not forced.ok and len(forced.attempts) == 1


def test_all_fail_and_unknown_provider(manual, monkeypatch):
    manual("a", 10)
    monkeypatch.setattr(base, "run_process", lambda argv, **k: ProcResult(1, "", "quota exceeded"))
    res = run_task(make_config(custom("a")), "q")
    assert not res.ok and "quota/auth" in res.error
    assert "Unknown provider" in run_task(make_config(custom("a")), "q", provider="zz").error


def test_pause_result(manual):
    manual("a", 95)
    res = run_task(make_config(custom("a")), "q")
    assert res.paused and not res.ok and res.decision.action == "pause"


def test_bad_workdir(manual):
    assert "workdir" in run_task(make_config(custom("a")), "q", workdir="/nonexistent-dir-qo").error


def test_api_overflow_logged_with_cost(manual, monkeypatch):
    manual("a", 95)
    monkeypatch.setenv("TEST_API_KEY", "value-for-test")
    api = ProviderConfig(id="oa", type="openai", kind="api", api_key_env="TEST_API_KEY",
                         default_model="m", monthly_budget_usd=10.0)
    monkeypatch.setattr("quota_orchestrator.adapters.api.ApiAdapter.execute",
                        lambda self, *a, **k: ExecResult(0, "done", "", 100, 50, 0.25))
    res = run_task(make_config(custom("a"), api), "q")
    assert res.ok and res.provider_id == "oa"
    assert Ledger().month_spend_usd("oa") == pytest.approx(0.25)
    assert Ledger().month_tokens("oa") == 150


def test_budget_exhaustion_blocks_overflow(manual, monkeypatch):
    manual("a", 95)
    monkeypatch.setenv("TEST_API_KEY", "value-for-test")
    api = ProviderConfig(id="oa", type="openai", kind="api", api_key_env="TEST_API_KEY",
                         default_model="m", monthly_budget_usd=1.0)
    Ledger().record("oa", "api", cost_usd=1.0)
    assert run_task(make_config(custom("a"), api), "q").paused


@pytest.mark.parametrize("text,expected", [("HTTP 429 too many", True), ("Invalid API key", True),
                                            ("segfault", False)])
def test_fallback_detection(text, expected):
    assert is_fallback_error(text) is expected
