# quota-orchestrator (`qo`)

**Route AI tasks across your existing subscriptions and API keys by live quota pace — no mid-week walls.**

You already pay for Claude, Codex, Gemini, Copilot, Cursor, OpenCode and maybe a few API keys.
`qo` reads how much of each window you have burned, then sends the next task to the provider with the
most headroom — using quota that is about to reset first, and spilling to pay-per-token APIs only
inside a monthly budget you set.

- **Subscription-first**: subscriptions are always ranked before local models, which rank before APIs.
- **Live pace scoring**: remaining quota, reset proximity, task fit and cooldown, all visible in the output.
- **Budget-capped overflow**: API calls are tracked in a local ledger and stop at your monthly USD / token cap.
- **Graceful pause**: if everything is exhausted, `qo` tells you the soonest reset instead of failing.
- **Agent-ready**: a zero-dependency MCP server (`qo mcp`) and a drop-in [`SKILL.md`](SKILL.md).
- **Safe by design**: config holds env var *names* only; secrets are scanned out of config and output.

## Install

```bash
pipx install git+https://github.com/refikb/quota-orchestrator      # or
uv tool install git+https://github.com/refikb/quota-orchestrator   # or, from a checkout:
pip install -e ".[dev]"
```

Optional GitHub Copilot quota support: `pip install "quota-orchestrator[copilot]"`.
Requires Python 3.10+. The only core dependency is `pyyaml`.

## Quickstart

```bash
qo init                      # guided setup, writes ~/.config/qo/config.yaml
qo doctor                    # checks config, permissions, providers
qo status                    # live quota per provider
qo route --task coding       # which provider should take the next task, and why
qo run --task coding --prompt "Refactor utils.py to remove duplication"
qo run --prompt-file task.md --dry-run     # preview without executing
```

`qo init` walks you through setup:

1. It lists the CLIs it detected, adds them to quota tracking and shows the quota each one has left.
2. It asks for any other subscription, local model or API-key model. For API keys it asks for the environment variable **name**, never the key.
3. It asks whether to route automatically, or lets you set your own order per task.
4. It asks how much of a quota may be used before switching to the next provider.

`qo init --non-interactive` only adds the detected CLIs.

## Priorities

Tell `qo` what to use first for each kind of work, and what comes next when quota runs low:

```bash
qo priority set coding claude codex          # claude first, then codex (names like "antigravity" work too)
qo priority set writing claude:opus gemini   # id:model picks the model for that task
qo priority set image codex                  # image/video run only on what you list
qo priority list
qo priority clear coding                     # back to automatic
```

- A provider at or above `low_threshold_percent` (or with unreadable quota) is skipped and the next one in your list is used.
- For text tasks, when everything in your list is unavailable, `qo` continues automatically with your other providers.
- Listing an API provider allows it to spend within its monthly cap, even with `on_all_low: pause`.
- For `image` and `video`, `qo` only sends your prompt to the CLI you listed. It does not check that the tool can make media, so list only ones you know can, and pass `--workdir` so the file can be saved. API and local providers are not allowed here because `qo` only reads text back from them.

Example `qo route --task coding`:

```text
Selected 'codex' (subscription) with score 95.4: 74.0% remaining + 12.4 reset bonus + 9.0 task fit - 0.0 cooldown - 0.0 staleness.
-> provider=codex model=(default) fallbacks=claude
   codex          eligible  reason=ok               score=95.4
   claude         eligible  reason=ok               score=83.0
```

Exit codes: `0` ok, `1` failure, `2` usage error, `3` paused (nothing available; resume time printed).
Use `--json` on `status`, `route`, `run` and `doctor` for machine-readable output.

Add providers (or edit the YAML; see [`examples/config.example.yaml`](examples/config.example.yaml)):

```bash
qo provider add --id openai --type openai --api-key-env OPENAI_API_KEY \
   --model gpt-4o-mini --monthly-budget-usd 20 --non-interactive
qo provider add            # interactive wizard
qo provider set-usage cursor --used-percent 42 --resets 2026-07-01T00:00:00Z
```

Secrets go in your environment or in `~/.config/qo/.env` (`chmod 600`; `qo doctor` warns otherwise).

## File access

`qo run` gives a provider write access only when you pass `--workdir`:

| Provider | Added flags |
| --- | --- |
| Claude Code | `--permission-mode acceptEdits` |
| Codex | `--sandbox workspace-write --skip-git-repo-check` (its sandbox also allows temp dirs) |
| Cursor | `--trust` (Cursor remembers the trusted folder; print mode can already write and run commands) |
| Antigravity (`agy`) | `--mode accept-edits --add-dir <workdir>` |

OpenCode and Copilot get no extra flags; their own permission settings apply. An exit code of `0`
means the CLI finished, not that it changed anything, so read its answer.

## How routing works

For each provider `qo` takes the **tightest window** (highest `used_percent`).

```text
score = remaining_percent + reset_proximity_bonus + task_fit_bonus - cooldown_penalty - staleness_penalty
```

| Term | Meaning |
| --- | --- |
| `remaining_percent` | `100 - tightest used%` |
| `reset_proximity_bonus` | up to `reset_bonus_max` (15) for windows with quota left that reset within `reset_bonus_hours` (6) |
| `task_fit_bonus` | `fit_weight × task_fit[task]`; tasks: `coding`, `writing`, `research`, `reasoning`, `general`, `image`, `video` |
| `cooldown_penalty` | small penalty if the provider was used in the last `cooldown_minutes` |
| `staleness_penalty` | applied to stale manual readings |

Your [priorities](#priorities) come first; the score ranks everything you did not list.

Rules:
1. Providers at or above `low_threshold_percent` (80) are skipped (`low`). `error` / `unknown` quota is never auto-routed (force with `--provider`).
2. Unlisted providers are ordered subscription → local (e.g. Ollama) → API (`routing.order` controls subscription vs local).
3. If none is eligible and `on_all_low: overflow_to_api`, the best API provider **strictly below** its `monthly_budget_usd` / `monthly_token_cap` is used. Otherwise `qo` pauses and reports the soonest reset.
4. `qo run` falls back to the next candidate on quota/auth errors and logs every call to the local ledger (`usage.jsonl`).

## MCP server

`qo mcp` speaks MCP over stdio (JSON-RPC 2.0, protocol `2024-11-05`) with no extra dependencies.
Tools: `qo_status`, `qo_route`, `qo_run`, `qo_providers`, `qo_set_manual_usage`.

```json
{
  "mcpServers": {
    "quota-orchestrator": { "command": "qo", "args": ["mcp"] }
  }
}
```

Use this in Claude Desktop (`claude_desktop_config.json`), Cursor (`.cursor/mcp.json`) or any MCP client.
To let an agent route its own work without MCP, give it [`SKILL.md`](SKILL.md).

## Provider support

| Provider | Detects | Quota source | Notes |
| --- | --- | --- | --- |
| Claude Code (`claude`) | CLI | `rate_limit_event` from a tiny `--model haiku` probe (5h / 7d windows) | probe costs a negligible request; cached 5 min |
| OpenAI Codex (`codex`) | CLI | `codex app-server` JSON-RPC `account/rateLimits/read` | primary / secondary windows |
| Gemini / Antigravity (`agy`, `gemini`) | CLI | `agy -p /usage --output-format json` | `gemini` alone falls back to manual quota |
| OpenCode (`opencode`) | CLI | `GET /inference/go/v1/usage` with `OPENCODE_API_KEY`, else the key saved by OpenCode sign-in | rolling / weekly / monthly |
| GitHub Copilot (`copilot`, or `gh` with Copilot) | CLI | optional `microsoft-copilot-sdk` `account.getQuota` | **Free and error shapes are unit-tested; paid tiers (Pro, Pro+, Business, AI credits) are parsed from the expected response shape and need community validation — see [CONTRIBUTING.md](CONTRIBUTING.md).** |
| Cursor / Grok (`cursor-agent`, `cursor`) | CLI | `GetCurrentPeriodUsage` on Cursor's dashboard service, using the `cursor-agent login` token; manual fallback | Unofficial endpoint, may change. Merged plans share this quota with Grok. `quota: {manual: true}` turns the live read off. |
| Custom CLI | config | any command printing JSON + dot-paths, or manual | `run.argv` template with `{prompt}` / `{model}` |
| OpenAI, Anthropic, Gemini API, OpenRouter, OpenAI-compatible | HTTP | local ledger vs monthly cap | stdlib `urllib`, no SDKs |
| Ollama / local | HTTP | none (always available) | ranked between subscriptions and APIs |

CLI quota formats can change between vendor releases; if a probe stops parsing, `qo status` shows the
provider as `unknown`/`error` and routing skips it rather than guessing.

## Security

- `config.yaml` stores env var **names** (e.g. `api_key_env: OPENAI_API_KEY`). Patterns such as `sk-`, `sk-ant-`, `sk-or-`, `AIza`, `ghp_`, `github_pat_`, `Bearer ` and `xoxb-` are rejected on load **and** save, and the error never echoes the value.
- stdout/stderr of routed tasks, MCP output and dry-run commands are scrubbed of secret patterns and of the actual values of configured key variables.
- No browser cookie access. Two saved sign-ins are read to fetch your usage: the Cursor CLI token (macOS Keychain or `auth.json`), sent only to `api2.cursor.sh`, and OpenCode's key (its `auth.json` or database, read-only), sent only to `opencode.ai`. No telemetry. The only network calls are the quota/usage endpoints and API providers you configure.
- State (`usage.jsonl`, `manual_usage.json`) holds usage numbers only, in `~/.local/share/qo` (`QO_STATE_DIR`). Config lives in `~/.config/qo` (`QO_CONFIG_DIR`).

## Development

```bash
pip install -e ".[dev]" && pytest
```

## License

MIT — see [LICENSE](LICENSE).
