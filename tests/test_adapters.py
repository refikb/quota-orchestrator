import json
from datetime import timedelta

import pytest

from quota_orchestrator.adapters import base, build_adapter, copilot, codex, cursor
from quota_orchestrator.adapters.base import ProcResult
from quota_orchestrator.adapters.copilot import parse_copilot_quota_payload
from quota_orchestrator.ledger import Ledger, ManualUsageStore
from quota_orchestrator.models import ProviderConfig, iso, utcnow

NOW = utcnow()


def make(ptype, **kw):
    kw.setdefault("kind", "subscription")
    return build_adapter(ProviderConfig(id=ptype, type=ptype, **kw))


def fake_which(*names):
    return lambda n: f"/usr/bin/{n}" if n in names else None


# --- Claude ---------------------------------------------------------------
def test_claude_stream(monkeypatch):
    reset = int((NOW + timedelta(hours=2)).timestamp())
    event = {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
        "five_hour": {"utilization": 0.42, "resetsAt": reset},
        "seven_day": {"utilization": 0.1, "resetsAt": reset + 86400}}}}
    out = "\n".join(["not json", json.dumps({"type": "system"}), json.dumps(event)])
    monkeypatch.setattr(base, "which", fake_which("claude"))
    monkeypatch.setattr(base, "run_process", lambda argv, **kw: (
        argv.__contains__("stream-json") and ProcResult(0, out)))
    r = make("claude").read_quota()
    assert r.status == "ok"
    assert {w.key: w.used_percent for w in r.windows} == {"five_hour": 42.0, "seven_day": 10.0}
    assert r.windows[0].resets_at


def test_claude_no_event_and_missing(monkeypatch):
    monkeypatch.setattr(base, "which", fake_which("claude"))
    monkeypatch.setattr(base, "run_process", lambda argv, **kw: ProcResult(0, "{}"))
    assert make("claude").read_quota().status == "unknown"
    monkeypatch.setattr(base, "which", lambda n: None)
    r = make("claude").read_quota()
    assert r.status == "error" and "not found" in r.error


# --- Codex ----------------------------------------------------------------
def test_codex_rate_limits(monkeypatch):
    result = {"rateLimits": {"primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": int(NOW.timestamp()) + 3600},
                             "secondary": {"usedPercent": 60, "windowDurationMins": 10080, "resetsAt": int(NOW.timestamp()) + 86400}}}
    monkeypatch.setattr(base, "which", fake_which("codex"))
    monkeypatch.setattr(codex, "query_app_server", lambda argv, timeout=30.0: result)
    r = make("codex").read_quota()
    assert [w.used_percent for w in r.windows] == [25.0, 60.0]
    assert r.windows[0].label.startswith("primary (5h")


def test_codex_failure(monkeypatch):
    def boom(argv, timeout=30.0):
        raise RuntimeError("x")
    monkeypatch.setattr(base, "which", fake_which("codex"))
    monkeypatch.setattr(codex, "query_app_server", boom)
    assert make("codex").read_quota().status == "error"


# --- Gemini / AGY ---------------------------------------------------------
AGY = {"command": {"data": {"groups": [{"name": "pro", "buckets": [
    {"window": "daily", "remaining_fraction": 0.75, "resets_at": "2030-01-01T00:00:00Z"},
    {"window": "weekly", "remaining_fraction": 0.2, "resets_at": "2030-01-05T00:00:00Z"}]}]}}}


def test_agy_usage(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return ProcResult(0, json.dumps(AGY))
    monkeypatch.setattr(base, "which", fake_which("agy"))
    monkeypatch.setattr(base, "run_process", fake_run)
    r = make("gemini").read_quota()
    assert seen["argv"][1:4] == ["-p", "/usage", "--output-format"]
    assert [(w.key, w.used_percent) for w in r.windows] == [("pro:daily", 25.0), ("pro:weekly", 80.0)]


def test_gemini_cli_only_uses_manual(monkeypatch):
    monkeypatch.setattr(base, "which", fake_which("gemini"))
    r = make("gemini").read_quota()
    assert r.status == "unknown" and any("agy" in n for n in r.notes)


# --- OpenCode -------------------------------------------------------------
def test_opencode_usage(monkeypatch):
    captured = {}
    payload = {"usage": {"rolling": {"usagePercent": 12, "resetInSec": 3600},
                         "weekly": {"usagePercent": 40, "resetInSec": 86400},
                         "monthly": {"usagePercent": 5, "resetInSec": 999999}}}

    def fake_http(url, headers=None, **kw):
        captured.update(url=url, headers=headers)
        return 200, json.dumps(payload)
    monkeypatch.setenv("OPENCODE_API_KEY", "dummy-value-123")
    monkeypatch.setattr(base, "http_request", fake_http)
    r = make("opencode").read_quota()
    assert captured["url"] == "https://opencode.ai/inference/go/v1/usage"
    assert captured["headers"]["User-Agent"] == "curl/8.5.0"
    assert [w.key for w in r.windows] == ["rolling", "weekly", "monthly"]
    assert r.windows[0].resets_at


def test_opencode_custom_env_and_missing_key(monkeypatch):
    r = make("opencode", api_key_env="MY_OC_KEY").read_quota()
    assert r.status == "error" and "MY_OC_KEY" in r.error
    monkeypatch.setenv("MY_OC_KEY", "v")
    monkeypatch.setattr(base, "http_request", lambda *a, **k: (401, ""))
    assert make("opencode", api_key_env="MY_OC_KEY").read_quota().status == "error"


# --- Copilot --------------------------------------------------------------
def snap(entitlement, used, remaining, **extra):
    return {"entitlementRequests": entitlement, "usedRequests": used, "remainingPercentage": remaining,
            "resetDate": "2030-02-01T00:00:00Z", **extra}


def test_copilot_free_plan():
    r = parse_copilot_quota_payload({"quotaSnapshots": {"premium_interactions": snap(0, 0, 0)}})
    assert r.status == "ok" and r.windows[0].used_percent == 100.0
    assert any("free" in n for n in r.notes)


@pytest.mark.parametrize("entitlement,used,remaining", [(300, 75, 75.0), (1500, 300, 80.0), (1000, 900, 10.0)])
def test_copilot_paid_tiers(entitlement, used, remaining):
    r = parse_copilot_quota_payload({"quotaSnapshots": {"premium_interactions": snap(entitlement, used, remaining)}})
    w = r.windows[0]
    assert w.used_percent == pytest.approx(100 - remaining)
    assert w.unit == "requests" and w.limit == entitlement and w.used == used
    assert w.resets_at.startswith("2030-02-01")


def test_copilot_business_overage_and_unit_fallback():
    r = parse_copilot_quota_payload({"quotaSnapshots": {"premium_interactions": {
        "entitlementRequests": 300, "usedRequests": 150, "overage": True}}})
    assert r.windows[0].used_percent == 50.0 and any("overage" in n for n in r.notes)


def test_copilot_ai_credits_and_multiple_snapshots():
    r = parse_copilot_quota_payload({"quotaSnapshots": {
        "ai_credits": snap(5000, 1000, 80.0),
        "chat": {"isUnlimitedEntitlement": True}, "completions": {"entitlementRequests": -1}}})
    by = {w.key: w for w in r.windows}
    assert by["ai_credits"].unit == "credits" and by["ai_credits"].used_percent == 20.0
    assert by["chat"].used_percent == 0.0 and by["completions"].used_percent == 0.0


def test_copilot_wrapped_error_and_garbage():
    wrapped = {"result": {"quotaSnapshots": {"chat": snap(100, 10, 90.0)}}}
    assert parse_copilot_quota_payload(wrapped).windows[0].used_percent == 10.0
    assert parse_copilot_quota_payload({"error": "nope"}).status == "error"
    assert parse_copilot_quota_payload("x").status == "error"
    assert parse_copilot_quota_payload({}).status == "unknown"


def test_copilot_sdk_missing(monkeypatch):
    def missing():
        raise ImportError
    monkeypatch.setattr(copilot, "fetch_quota_payload", missing)
    r = make("copilot").read_quota()
    assert r.status == "unknown" and 'pip install "quota-orchestrator[copilot]"' in r.notes[0]


def test_copilot_sdk_ok_and_failure(monkeypatch):
    monkeypatch.setattr(copilot, "fetch_quota_payload", lambda: {"quotaSnapshots": {"premium_interactions": snap(300, 30, 90.0)}})
    assert make("copilot").read_quota().windows[0].used_percent == 10.0

    def fail():
        raise RuntimeError("auth")
    monkeypatch.setattr(copilot, "fetch_quota_payload", fail)
    assert make("copilot").read_quota().status == "error"


def test_copilot_command_gh_vs_copilot(monkeypatch):
    monkeypatch.setattr(base, "which", fake_which("gh"))
    assert make("copilot").build_command("hi")[1:3] == ["copilot", "-p"]
    monkeypatch.setattr(base, "which", fake_which("copilot"))
    assert make("copilot").build_command("hi")[1] == "-p"


# --- Cursor ---------------------------------------------------------------
def test_cursor_manual_fresh_and_stale():
    store = ManualUsageStore()
    adapter = make("cursor")
    assert adapter.read_quota().status == "unknown"
    store.set_usage("cursor", 30, resets_at=iso(NOW + timedelta(days=3)), now=NOW)
    r = adapter.read_quota(NOW)
    assert r.status == "ok" and r.windows[0].used_percent == 30
    old = adapter.read_quota(NOW + timedelta(hours=25))
    assert old.status == "stale" and "Update it" in old.notes[0]
    assert make("cursor", stale_after_hours=48).read_quota(NOW + timedelta(hours=25)).status == "ok"


def test_cursor_stale_when_window_already_reset():
    ManualUsageStore().set_usage("cursor", 90, resets_at=iso(NOW - timedelta(hours=1)), now=NOW - timedelta(hours=2))
    assert make("cursor").read_quota(NOW).status == "stale"


def test_cursor_live_usage_shared_with_grok(monkeypatch):
    bodies = {"GetCurrentPeriodUsage": {"billingCycleEnd": "1798605597593",
                                        "planUsage": {"autoPercentUsed": 5.72, "totalPercentUsed": 5.72}},
              "GetPlanInfo": {"isMerged": True}}
    monkeypatch.setattr(cursor, "read_access_token", lambda: "t")
    monkeypatch.setattr(base, "http_request",
                        lambda url, **kw: (200, json.dumps(bodies[url.rsplit("/", 1)[-1]])))
    r = make("cursor").read_quota(NOW)
    assert r.status == "ok" and r.windows[0].used_percent == 5.72 and r.windows[0].resets_at
    assert r.notes == ["Quota is shared with Grok."]


def test_cursor_split_pools_and_failed_request(monkeypatch):
    split = cursor.parse_cursor_usage({"planUsage": {"autoPercentUsed": 10, "apiPercentUsed": 90}})
    assert [(w.key, w.used_percent) for w in split.windows] == [("auto", 10.0), ("api", 90.0)]
    monkeypatch.setattr(cursor, "read_access_token", lambda: "t")
    monkeypatch.setattr(base, "http_request", lambda url, **kw: (401, ""))
    r = make("cursor").read_quota()
    assert r.status == "unknown" and any("cursor-agent login" in n for n in r.notes)


def test_set_usage_validation():
    with pytest.raises(ValueError):
        ManualUsageStore().set_usage("cursor", 120)
    with pytest.raises(ValueError):
        ManualUsageStore().set_usage("cursor", 5, resets_at="garbage")


def test_opencode_uses_stored_sign_in(monkeypatch, tmp_path):
    seen = {}

    def request(url, headers=None, **kw):
        seen.update(headers)
        return 200, json.dumps({"usage": {"weekly": {"percent": 2}}})

    monkeypatch.setattr(base, "http_request", request)
    assert make("opencode").read_quota().status == "error"
    folder = tmp_path / "data" / "opencode"
    folder.mkdir(parents=True)
    (folder / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": "stored"}}))
    r = make("opencode").read_quota()
    assert r.status == "ok" and r.windows[0].used_percent == 2
    assert seen["Authorization"] == "Bearer stored"
    assert make("opencode", api_key_env="TEST_API_KEY").read_quota().status == "error"


# --- File access ------------------------------------------------------------
@pytest.mark.parametrize("ptype,binary,flags", [
    ("claude", "claude", ["--permission-mode", "acceptEdits"]),
    ("codex", "codex", ["--sandbox", "workspace-write", "--skip-git-repo-check"]),
    ("cursor", "cursor-agent", ["--trust"]),
    ("gemini", "agy", ["--mode", "accept-edits", "--add-dir"]),
])
def test_write_flags_only_with_workdir(monkeypatch, tmp_path, ptype, binary, flags):
    monkeypatch.setattr(base, "which", fake_which(binary))
    adapter = make(ptype)
    with_dir = adapter.build_command("hi", workdir=str(tmp_path))
    without = adapter.build_command("hi")
    assert all(f in with_dir for f in flags) and not any(f in without for f in flags)


# --- Custom CLI -----------------------------------------------------------
def test_custom_cli_quota_and_run(monkeypatch):
    cfg = dict(quota={"command": ["mytool", "usage"], "windows": [
        {"key": "daily", "used_percent_path": "usage.daily.percent", "resets_at_path": "usage.daily.reset"},
        {"key": "left", "remaining_percent_path": "usage.items.0.left"},
        {"key": "missing", "used_percent_path": "nope.x"}]},
        run={"argv": ["mytool", "ask", "-m", "{model}", "{prompt}"]}, default_model="m1")
    data = {"usage": {"daily": {"percent": 33, "reset": "2030-01-01T00:00:00Z"}, "items": [{"left": 90}]}}
    monkeypatch.setattr(base, "run_process", lambda argv, **kw: ProcResult(0, json.dumps(data)))
    a = make("custom_cli", **cfg)
    r = a.read_quota()
    assert [(w.key, w.used_percent) for w in r.windows] == [("daily", 33.0), ("left", 10.0)]
    assert a.build_command("hello") == ["mytool", "ask", "-m", "m1", "hello"]


def test_custom_cli_manual_and_bad_output(monkeypatch):
    a = make("custom_cli", quota={"manual": True})
    assert a.read_quota().status == "unknown"
    monkeypatch.setattr(base, "run_process", lambda argv, **kw: ProcResult(0, "oops"))
    assert make("custom_cli", quota={"command": ["x"], "windows": []}).read_quota().status == "error"


# --- API ------------------------------------------------------------------
def api_adapter(**kw):
    return make("openai", kind="api", api_key_env="TEST_API_KEY", default_model="gpt-x", **kw)


def test_api_budget_tracking_and_overflow_limits(monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "value-for-test")
    a = api_adapter(monthly_budget_usd=10.0, monthly_token_cap=1000)
    assert a.read_quota().windows[0].used_percent == 0
    Ledger().record("openai", "api", tokens_in=300, tokens_out=200, cost_usd=2.5)
    r = a.read_quota()
    by = {w.key: w.used_percent for w in r.windows}
    assert by == {"monthly_usd": 25.0, "monthly_tokens": 50.0}
    assert r.windows[0].resets_at


def test_api_unknown_without_caps_and_missing_key(monkeypatch):
    assert api_adapter().read_quota().status == "error"
    monkeypatch.setenv("TEST_API_KEY", "v")
    assert api_adapter().read_quota().status == "unknown"


def test_api_execute_openai_and_cost(monkeypatch):
    monkeypatch.setenv("TEST_API_KEY", "value-for-test")
    seen = {}

    def fake_http(url, headers=None, data=None, method=None, timeout=0):
        seen.update(url=url, headers=headers, body=json.loads(data))
        return 200, json.dumps({"choices": [{"message": {"content": "hi"}}],
                                "usage": {"prompt_tokens": 1000, "completion_tokens": 500}})
    monkeypatch.setattr(base, "http_request", fake_http)
    res = api_adapter(price_input_per_mtok=2.0, price_output_per_mtok=10.0).execute("yo")
    assert res.exit_code == 0 and res.stdout == "hi" and (res.tokens_in, res.tokens_out) == (1000, 500)
    assert res.cost_usd == pytest.approx(0.007)
    assert seen["url"].endswith("/chat/completions") and seen["headers"]["Authorization"].startswith("Bearer ")


def test_api_execute_anthropic_and_errors(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "value-for-test")
    seen = {}

    def fake_http(url, headers=None, data=None, method=None, timeout=0):
        seen.update(url=url, headers=headers)
        return 200, json.dumps({"content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 3, "output_tokens": 4}})
    monkeypatch.setattr(base, "http_request", fake_http)
    a = make("anthropic", kind="api", default_model="m")
    assert a.execute("p").stdout == "ok" and seen["headers"]["x-api-key"] == "value-for-test"
    monkeypatch.setattr(base, "http_request", lambda *a, **k: (429, "rate limit"))
    res = a.execute("p")
    assert res.exit_code == 1 and "429" in res.stderr
    assert make("anthropic", kind="api").execute("p").exit_code == 1  # no model


def test_ollama_local_needs_no_key_or_budget():
    a = make("ollama", kind="local", default_model="llama")
    assert a.detect().installed and a.read_quota().status == "ok"
    assert a.describe_run("x", None, None)[1] == "http://localhost:11434/v1/chat/completions"


def test_factory_unknown_type():
    with pytest.raises(ValueError):
        build_adapter(ProviderConfig(id="x", type="nope"))
