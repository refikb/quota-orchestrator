"""OpenAI Codex CLI adapter (quota via ``codex app-server`` JSON-RPC)."""

from __future__ import annotations

import json
import queue
import subprocess
import threading
from datetime import datetime
from typing import Any, Optional

from ..models import QuotaReading, QuotaWindow, iso, utcnow
from .base import ProviderAdapter, clamp_percent, extract_percent, extract_reset


def parse_codex_rate_limits(result: dict[str, Any], provider_id: str = "codex",
                            now: Optional[datetime] = None) -> QuotaReading:
    """Parse an ``account/rateLimits/read`` result (``rateLimits.primary/secondary``)."""
    now = now or utcnow()
    limits = result.get("rateLimits", result) if isinstance(result, dict) else {}
    windows = []
    for name in ("primary", "secondary"):
        win = limits.get(name) if isinstance(limits, dict) else None
        if not isinstance(win, dict):
            continue
        used = extract_percent(win)
        if used is None:
            continue
        mins = win.get("windowDurationMins", win.get("window_duration_mins"))
        label = name
        if isinstance(mins, (int, float)) and mins:
            label = f"{name} ({mins / 60:g}h)" if mins < 2880 else f"{name} ({mins / 1440:g}d)"
        windows.append(QuotaWindow(key=name, used_percent=round(clamp_percent(used), 2),
                                   resets_at=extract_reset(win, now), label=label))
    if not windows:
        return QuotaReading(provider_id, "unknown", source="codex-app-server",
                            notes=["Codex returned no rate-limit windows (API-key login?)."])
    return QuotaReading(provider_id, "ok", windows=windows, updated_at=iso(now),
                        source="codex-app-server")


def query_app_server(argv: list[str], timeout: float = 30.0) -> dict[str, Any]:
    """Drive `codex app-server` over stdio and return the rateLimits result."""
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True)
    lines: "queue.Queue[Optional[str]]" = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()

    def send(msg: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def wait_for(msg_id: int) -> dict[str, Any]:
        while True:
            try:
                line = lines.get(timeout=timeout)
            except queue.Empty:
                raise TimeoutError("codex app-server timed out") from None
            if line is None:
                raise RuntimeError("codex app-server closed unexpectedly")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == msg_id:
                if "error" in msg:
                    raise RuntimeError("codex app-server returned an error")
                return msg.get("result") or {}

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"clientInfo": {"name": "quota-orchestrator", "version": "0.1.0"}}})
        wait_for(1)
        send({"jsonrpc": "2.0", "method": "initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"})
        return wait_for(2)
    finally:
        try:
            proc.kill()
        except OSError:
            pass
        proc.wait(timeout=5)


class CodexAdapter(ProviderAdapter):
    binaries = ("codex",)

    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        path = self.find_binary()
        if not path:
            return self.missing_reading("`codex` not found on PATH")
        try:
            result = query_app_server([path, "app-server"])
        except (OSError, RuntimeError, TimeoutError) as exc:
            return self.missing_reading(f"codex app-server failed: {exc.__class__.__name__}")
        return parse_codex_rate_limits(result, self.id, now)

    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        argv = [self.find_binary() or "codex", "exec"]
        model = model or self.config.default_model
        if model:
            argv += ["--model", model]
        if workdir:
            # exec is read-only by default; a given folder opts in to writing there
            argv += ["--cd", workdir, "--sandbox", "workspace-write", "--skip-git-repo-check"]
        argv.append(prompt)
        return argv
