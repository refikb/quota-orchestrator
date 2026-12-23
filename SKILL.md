---
name: quota-orchestrator
description: Route AI tasks to the subscription or API with the most remaining quota using the `qo` CLI or MCP server. Use before starting large or delegable tasks, or when a provider hits a rate limit.
---

# Quota-aware routing with `qo`

Use `qo` to decide *where* work should run so no subscription hits a wall mid-week.
Works with any agent that can run shell commands or call MCP tools.

## When to use
- Before delegating a large, parallelizable or long-running task.
- When you hit a rate/usage limit and need another provider.
- When the user asks about remaining quota or which model to use.

## Workflow
1. **Check**: `qo status --json` (MCP: `qo_status`). `status` is `ok`, `stale`, `unknown` or `error`.
2. **Route**: `qo route --task <coding|writing|research|reasoning|general|image|video> --json` (MCP: `qo_route`).
   - The user's own order per task (`qo priority list`) wins over the score.
   - `action: "run"` → use `provider_id` (and `model`); `fallbacks` lists next choices.
   - `action: "pause"` → do not retry; tell the user `explanation` and `resume_at`.
3. **Run**: `qo run --task <task> --prompt-file task.md [--workdir DIR] --json` (MCP: `qo_run`).
   Pass `--workdir` when the task must change files. Use `--dry-run` first if unsure. `qo` falls back automatically on quota/auth errors.
4. **Report** the provider used and any `warnings` (for example stale readings).

## Rules
- For first-time setup, ask which providers the user wants first for each task, then run
  `qo init --non-interactive` and `qo priority set <task> <first> <next>`.
- `image` and `video` run only on providers the user listed; never list one on a guess.
- Never put API keys in prompts, config or commands; `qo` reads them from environment variable names.
- Never bypass the router by guessing a provider unless the user names one (`--provider <id>`).
- If a provider is `stale` (manual quota, e.g. Cursor), ask the user for the current usage, then run
  `qo provider set-usage <id> --used-percent <N> [--resets <ISO>]` (MCP: `qo_set_manual_usage`).
- API overflow spends real money within a monthly cap; mention it when `kind` is `api`.
- Exit code `3` means paused, `1` means failure; read the JSON `error` field.

## Setup (once)
`pipx install git+https://github.com/refikb/quota-orchestrator && qo init && qo doctor`. MCP: `{"command": "qo", "args": ["mcp"]}`.
