# Contributing

Thanks for helping! Setup:

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
pytest
```

Guidelines:
- Everything (code, comments, docs, CLI output) is in English; Python 3.10+, type hints, stdlib first.
  The only core dependency is `pyyaml`; do not add more without discussion.
- Never commit secrets, personal data or real account identifiers. Tests must build key-like strings at runtime.
- New adapters: subclass `ProviderAdapter`, expose a pure `parse_*` function for the vendor payload, and test it with fixtures. Network and subprocess calls go through `adapters/base.py` (`run_process`, `http_request`, `which`) so tests can mock them.
- Add or update tests for every behavior change; `pytest` must pass with zero warnings.

## Validating GitHub Copilot on a paid plan

The Copilot adapter parses `account.getQuota` → `quotaSnapshots` via `parse_copilot_quota_payload`. Free and
unlimited shapes are covered by tests; Pro, Pro+, Business and AI-credits shapes still need confirmation from
real accounts. If you have one:

1. `pip install -e ".[dev,copilot]"` and sign in with the Copilot CLI.
2. Run `qo doctor` (SDK should be reported as installed), then `qo status --fresh`.
3. Compare the reported `used_percent`, `unit` (`requests` vs `credits`) and `resets_at` with your GitHub Copilot usage page.
4. If they differ, open an issue or PR with a **redacted** payload: remove account names, emails, tokens and IDs, keep only
   field names and numbers. Add it as a fixture test in `tests/test_adapters.py`.

The same applies to other providers: vendor CLI output formats change, so redacted samples are very welcome.
