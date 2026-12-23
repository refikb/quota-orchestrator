"""Adapter base class plus small, monkeypatchable process/HTTP helpers."""

from __future__ import annotations

import abc
import shutil
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from ..ledger import Ledger, ManualUsageStore
from ..models import DetectResult, ProviderConfig, QuotaReading, iso, parse_time, utcnow


@dataclass
class ProcResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass
class ExecResult:
    """Result of executing a prompt through a provider."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


def which(name: str) -> Optional[str]:
    return shutil.which(name)


def run_process(argv: list[str], timeout: float = 60.0, input_text: Optional[str] = None,
                cwd: Optional[str] = None) -> ProcResult:
    """Run a command without a shell. Never raises on timeout/missing binary."""
    try:
        stdin = {"input": input_text} if input_text is not None else {"stdin": subprocess.DEVNULL}
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                              cwd=cwd, check=False, **stdin)
    except subprocess.TimeoutExpired:
        return ProcResult(124, "", f"timed out after {timeout:g}s")
    except OSError as exc:
        return ProcResult(127, "", f"cannot execute {argv[0]}: {exc.__class__.__name__}")
    return ProcResult(proc.returncode, proc.stdout or "", proc.stderr or "")


def http_request(url: str, headers: Optional[dict[str, str]] = None, data: Optional[bytes] = None,
                 method: Optional[str] = None, timeout: float = 30.0) -> tuple[int, str]:
    """Stdlib HTTP call returning (status, body). Status 0 means network failure."""
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (user-configured URL)
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:  # pragma: no cover
            body = ""
        return exc.code, body
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, f"{exc.__class__.__name__}"


def extract_percent(obj: dict[str, Any]) -> Optional[float]:
    """Find a used-percent in a dict, accepting several common key spellings."""
    for key in ("used_percent", "usedPercent", "usagePercent", "usage_percent", "percent",
                "percentUsed", "percent_used"):
        if isinstance(obj.get(key), (int, float)) and not isinstance(obj.get(key), bool):
            return float(obj[key])
    for key in ("utilization", "used_fraction", "usedFraction"):
        if isinstance(obj.get(key), (int, float)):
            return float(obj[key]) * 100.0
    for key in ("remaining_fraction", "remainingFraction"):
        if isinstance(obj.get(key), (int, float)):
            return (1.0 - float(obj[key])) * 100.0
    for key in ("remaining_percent", "remainingPercent", "percentRemaining"):
        if isinstance(obj.get(key), (int, float)):
            return 100.0 - float(obj[key])
    return None


def extract_reset(obj: dict[str, Any], now: Optional[datetime] = None) -> Optional[str]:
    """Find a reset time (absolute or relative-seconds) and return ISO-8601."""
    now = now or utcnow()
    for key in ("resets_at", "resetsAt", "reset_at", "resetAt", "resetDate", "reset_date"):
        parsed = parse_time(obj.get(key))
        if parsed:
            return iso(parsed)
    for key in ("resetInSec", "reset_in_sec", "resetInSeconds", "reset_in_seconds", "resets_in_seconds"):
        val = obj.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return iso(now + timedelta(seconds=float(val)))
    return None


def clamp_percent(value: float) -> float:
    return max(0.0, min(100.0, float(value)))


def get_path(obj: Any, path: str) -> Any:
    """Dot-path lookup supporting dict keys and list indexes (``a.b.0.c``)."""
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


class ProviderAdapter(abc.ABC):
    """Interface every provider adapter implements."""

    #: executable names probed by the default ``detect``
    binaries: tuple[str, ...] = ()

    def __init__(self, config: ProviderConfig, ledger: Optional[Ledger] = None,
                 store: Optional[ManualUsageStore] = None) -> None:
        self.config = config
        self.ledger = ledger or Ledger()
        self.store = store or ManualUsageStore()

    @property
    def id(self) -> str:
        return self.config.id

    def find_binary(self) -> Optional[str]:
        names = [self.config.command] if self.config.command else list(self.binaries)
        for name in names:
            if name:
                found = which(name)
                if found:
                    return found
        return None

    def detect(self) -> DetectResult:
        path = self.find_binary()
        if not path:
            names = self.config.command or " / ".join(self.binaries)
            return DetectResult(False, detail=f"`{names}` not found on PATH")
        return DetectResult(True, path=path, detail="found")

    @abc.abstractmethod
    def read_quota(self, now: Optional[datetime] = None) -> QuotaReading:
        """Return current quota. Must not raise for expected failures."""

    def list_models(self) -> list[str]:
        cfg = self.config
        out = list(cfg.models)
        if cfg.default_model and cfg.default_model not in out:
            out.insert(0, cfg.default_model)
        return out

    @abc.abstractmethod
    def build_command(self, prompt: str, model: Optional[str] = None,
                      workdir: Optional[str] = None) -> Optional[list[str]]:
        """Return argv used to run a prompt, or None for non-CLI providers."""

    def describe_run(self, prompt: str, model: Optional[str], workdir: Optional[str]) -> list[str]:
        """Human-safe description of what would run (for --dry-run)."""
        argv = self.build_command(prompt, model, workdir)
        return argv or []

    def execute(self, prompt: str, model: Optional[str] = None, workdir: Optional[str] = None,
                timeout: Optional[float] = None) -> ExecResult:
        argv = self.build_command(prompt, model, workdir)
        if not argv:
            return ExecResult(1, "", f"provider '{self.id}' cannot be executed")
        if workdir and not Path(workdir).is_dir():
            return ExecResult(1, "", f"workdir does not exist: {workdir}")
        proc = run_process(argv, timeout=timeout or self.config.timeout_seconds, cwd=workdir)
        return ExecResult(proc.returncode, proc.stdout, proc.stderr)

    # helpers -------------------------------------------------------------
    def missing_reading(self, detail: str) -> QuotaReading:
        return QuotaReading(self.id, "error", error=detail, source=type(self).__name__)

    def manual_reading(self, now: Optional[datetime] = None) -> QuotaReading:
        return self.store.reading(self.id, self.config.stale_after_hours, now)
