"""Secret scanning, output redaction and optional .env loading."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Iterable, Optional

REDACTED = "[REDACTED]"

# (name, compiled pattern). Names are safe to show; matched text never is.
SECRET_PATTERNS: list[tuple[str, "re.Pattern[str]"]] = [
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}")),
    ("openrouter-key", re.compile(r"sk-or-[A-Za-z0-9_\-]{8,}")),
    ("openai-style-key", re.compile(r"sk-[A-Za-z0-9_\-]{16,}")),
    ("google-api-key", re.compile(r"AIza[0-9A-Za-z_\-]{20,}")),
    ("github-token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("github-fine-grained-token", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("slack-token", re.compile(r"xox[abprs]-[A-Za-z0-9\-]{10,}")),
    ("aws-access-key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("bearer-token", re.compile(r"Bearer\s+[A-Za-z0-9._~+/\-]{8,}=*")),
]

# Mapping keys that must never hold a literal value in config.
FORBIDDEN_KEYS = {"api_key", "apikey", "token", "secret", "password", "authorization", "access_token"}

ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class SecretInConfigError(ValueError):
    """Raised when a literal secret is found. Never includes the secret."""


def scan_text(text: str) -> list[str]:
    """Return the names of secret patterns found in text."""
    return [name for name, pat in SECRET_PATTERNS if pat.search(text)]


def contains_secret(text: str) -> bool:
    return bool(scan_text(text))


def redact(text: str, extra_values: Iterable[str] = ()) -> str:
    """Replace secret-looking substrings and any known secret values."""
    if not text:
        return text
    for value in extra_values:
        if value and len(value) >= 8:
            text = text.replace(value, REDACTED)
    for _, pat in SECRET_PATTERNS:
        text = pat.sub(REDACTED, text)
    return text


def redact_obj(obj: Any, extra_values: Iterable[str] = ()) -> Any:
    """Recursively redact all strings in a JSON-like structure."""
    values = list(extra_values)
    if isinstance(obj, str):
        return redact(obj, values)
    if isinstance(obj, dict):
        return {k: redact_obj(v, values) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact_obj(v, values) for v in obj]
    return obj


def known_secret_values(env_names: Iterable[Optional[str]]) -> list[str]:
    """Collect current values of the named environment variables."""
    out = []
    for name in env_names:
        if name and os.environ.get(name):
            out.append(os.environ[name])
    return out


def find_secrets_in_obj(obj: Any, path: str = "") -> list[tuple[str, str]]:
    """Return (location, reason) pairs for literal secrets in a structure."""
    found: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            here = f"{path}.{key}" if path else str(key)
            if str(key).lower() in FORBIDDEN_KEYS and isinstance(value, str) and value.strip():
                found.append((here, "literal value under a secret-bearing key"))
            found.extend(find_secrets_in_obj(value, here))
    elif isinstance(obj, (list, tuple)):
        for i, value in enumerate(obj):
            found.extend(find_secrets_in_obj(value, f"{path}[{i}]"))
    elif isinstance(obj, str):
        for name in scan_text(obj):
            found.append((path or "<root>", f"matches {name} pattern"))
    return found


def ensure_no_secrets(obj: Any, origin: str = "config") -> None:
    """Raise SecretInConfigError (without echoing values) if secrets are found."""
    found = find_secrets_in_obj(obj)
    if found:
        details = "; ".join(f"{loc} ({why})" for loc, why in found)
        raise SecretInConfigError(
            f"Literal secret detected in {origin}: {details}. "
            "Store only environment variable NAMES (e.g. api_key_env: OPENAI_API_KEY) "
            "and put the value in your environment or a 0600 .env file."
        )


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines (supports `export`, quotes, comments)."""
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if ENV_NAME_RE.match(key):
            values[key] = value
    return values


def load_env_file(path: Path) -> list[str]:
    """Load a .env file into os.environ without overriding existing values.

    Returns the names that were set.
    """
    if not path.is_file():
        return []
    set_names = []
    for key, value in parse_env_file(path).items():
        if key not in os.environ:
            os.environ[key] = value
            set_names.append(key)
    return set_names


def env_file_permission_warning(path: Path) -> Optional[str]:
    """On POSIX, warn if the file is accessible by group/others."""
    if os.name != "posix" or not path.exists():
        return None
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return f"{path} has permissions {mode:04o}; run: chmod 600 {path}"
    return None
