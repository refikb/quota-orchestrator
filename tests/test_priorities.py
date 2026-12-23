import pytest

from quota_orchestrator import cli, onboarding
from quota_orchestrator.adapters import base, build_adapter
from quota_orchestrator.config import ConfigError, config_from_dict, config_path, load_config
from quota_orchestrator.models import ProviderConfig, QuotaReading, QuotaWindow
from quota_orchestrator.router import route
from quota_orchestrator.runner import run_task

from conftest import make_config


def sub(pid, **kw):
    return ProviderConfig(id=pid, type=pid, **kw)


def reading(pid, used, status="ok"):
    return QuotaReading(pid, status, windows=[QuotaWindow("weekly", used)])


def config(priorities, *providers, **routing):
    cfg = make_config(*(providers or (sub("claude"), sub("codex"), sub("cursor"))), **routing)
    cfg.priorities = priorities
    cfg.validate()
    return cfg


def test_priority_beats_score_and_switches_when_low():
    cfg = config({"coding": ["claude:opus", "codex"]})
    readings = {"claude": reading("claude", 60), "codex": reading("codex", 10), "cursor": reading("cursor", 0)}
    first = route(cfg, readings, task="coding")
    assert (first.provider_id, first.model, first.fallbacks) == ("claude", "opus", ["codex", "cursor"])

    readings["claude"] = reading("claude", 85)
    second = route(cfg, readings, task="coding")
    assert second.provider_id == "codex" and "claude (low)" in second.explanation

    readings["codex"] = reading("codex", 90)
    rest = route(cfg, readings, task="coding")
    assert rest.provider_id == "cursor" and "None of your coding priorities" in rest.explanation


def test_media_uses_only_listed_providers():
    readings = {p: reading(p, 10) for p in ("claude", "codex", "cursor")}
    unset = route(config({}), readings, task="image")
    assert unset.action == "pause" and "qo priority set image" in unset.explanation

    cfg = config({"image": ["codex"]})
    picked = route(cfg, readings, task="image")
    assert picked.provider_id == "codex" and picked.fallbacks == []
    readings["codex"] = reading("codex", 95)
    assert route(cfg, readings, task="image").action == "pause"


@pytest.mark.parametrize("priorities, message", [
    ({"dance": ["claude"]}, "unknown task"),
    ({"coding": ["ghost"]}, "unknown provider"),
    ({"coding": ["claude", "claude:opus"]}, "twice"),
    ({"video": ["oa"]}, "only gets text"),
    ({"coding": "claude"}, "must be a list"),
])
def test_bad_priorities_are_rejected(priorities, message):
    with pytest.raises(ConfigError, match=message):
        config_from_dict({"providers": [{"id": "claude", "type": "claude"},
                                        {"id": "oa", "type": "openai", "kind": "api"}],
                          "priorities": priorities})


def test_run_uses_task_model(monkeypatch):
    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/" + n)
    cfg = config({"coding": ["claude:opus"]}, sub("claude"))
    result = run_task(cfg, "hi", task="coding", provider="claude", dry_run=True)
    assert result.model == "opus" and "opus" in result.command


@pytest.fixture
def wizard(monkeypatch):
    """Run `qo init` with scripted answers: a substring of the question -> answer."""
    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/" + n if n in ("claude", "codex") else None)
    monkeypatch.setattr(onboarding, "collect_readings", lambda cfg, fresh=False: {
        p.id: reading(p.id, 25) for p in cfg.providers})

    def run(*script):
        remaining = list(script)

        def answer(prompt=""):
            expected, value = remaining.pop(0)
            assert expected in prompt
            return value

        monkeypatch.setattr("builtins.input", answer)
        code = cli.main(["init"])
        assert not remaining
        return code

    return run


def test_wizard_automatic(wizard, capsys):
    assert wizard(("leave out", ""), ("other", ""), ("automatically", ""), ("image", "2"),
                  ("video", ""), ("Switch", "")) == 0
    cfg = load_config()
    assert [p.id for p in cfg.providers] == ["claude", "codex"]
    assert cfg.priorities == {"image": ["codex"]}
    out = capsys.readouterr().out
    assert "Welcome to Quota Orchestrator" in out and "Claude Code: 75% of quota left" in out


def test_wizard_own_order_and_api_model(wizard):
    assert wizard(("leave out", ""), ("other", "y"), ("number of the provider type", "openai"), ("Name for it", "oa"),
                  ("variable", "OPENAI_API_KEY"), ("Model", "m"), ("budget", "5"), ("input", "1"),
                  ("output", "2"), ("token cap", ""), ("another", "n"), ("automatically", "n"),
                  ("coding", "ghost"), ("coding", "1 2"), ("writing", "1:opus, 3"),
                  ("research", ""), ("reasoning", ""), ("general", ""), ("image", "oa"), ("image", ""),
                  ("video", ""), ("Switch", "70")) == 0
    cfg = load_config()
    assert cfg.priorities == {"coding": ["claude", "codex"], "writing": ["claude:opus", "oa"]}
    assert cfg.routing.low_threshold_percent == 70 and cfg.get("oa").monthly_budget_usd == 5


def test_wizard_never_saves_a_pasted_key(wizard, fake_openai_key, capsys):
    assert wizard(("leave out", ""), ("other", "y"), ("number of the provider type", "openai"), ("Name for it", "oa"),
                  ("variable", fake_openai_key), ("another", "n"), ("automatically", "y"),
                  ("image", ""), ("video", ""), ("Switch", "")) == 0
    assert load_config().get("oa") is None
    out = capsys.readouterr()
    assert fake_openai_key not in out.out + out.err + config_path().read_text()


def test_priority_commands(monkeypatch, capsys):
    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/" + n if n in ("claude", "codex") else None)
    assert cli.main(["init", "--non-interactive"]) == 0
    assert cli.main(["priority", "set", "coding", "codex", "claude"]) == 0
    assert load_config().priorities == {"coding": ["codex", "claude"]}
    assert cli.main(["priority", "set", "coding", "ghost"]) == 1
    assert cli.main(["priority", "clear", "coding"]) == 0
    assert load_config().priorities == {}


def test_gh_alone_is_not_copilot(monkeypatch, tmp_path):
    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/gh" if n == "gh" else None)
    adapter = build_adapter(sub("copilot"))
    assert not adapter.detect().installed
    (tmp_path / "data" / "gh" / "extensions" / "gh-copilot").mkdir(parents=True)
    assert adapter.detect().installed


def test_wizard_lists_installed_first(monkeypatch, capsys):
    monkeypatch.setattr(base, "which", lambda n: "/usr/bin/" + n if n in ("claude", "aider", "gh") else None)
    monkeypatch.setattr(onboarding, "collect_readings", lambda cfg, fresh=False: {})
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    assert cli.main(["init"]) == 0
    out = capsys.readouterr().out
    assert out.index("Claude Code") < out.index("aider") < out.index("Not installed")
    assert "GitHub Copilot" in out.split("Not installed")[1]
    assert [p.id for p in load_config().providers] == ["claude"]


@pytest.mark.parametrize("text, entries", [
    ("1 2", ["claude", "gemini"]),
    ("Google Gemini", ["gemini"]),
    ("Anti Gravity, claude code", ["gemini", "claude"]),
    ("claude:opus > agy", ["claude:opus", "gemini"]),
    ("2 gemini", ["gemini"]),
])
def test_names_and_numbers_are_understood(text, entries):
    assert onboarding.resolve_names(text, [sub("claude"), sub("gemini")]) == (entries, [])


def test_unknown_name_is_reported():
    assert onboarding.resolve_names("7 foo", [sub("claude")]) == ([], ["7", "foo"])
