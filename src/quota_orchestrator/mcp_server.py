"""Minimal stdio MCP server (JSON-RPC 2.0, newline-delimited), stdlib only."""

from __future__ import annotations

import json
import sys
from typing import Any, Callable, Optional, TextIO

from . import __version__
from .config import TASKS, Config, ConfigError, SecretInConfigError, load_config
from .ledger import Ledger, ManualUsageStore
from .router import collect_readings, route, status_report
from .runner import run_task
from .secrets import redact_obj

PROTOCOL_VERSION = "2024-11-05"

_STR = {"type": "string"}
_TASK = {"type": "string", "enum": list(TASKS)}
TOOLS: list[dict[str, Any]] = [
    {"name": "qo_status", "description": "Show live quota status for all configured providers.",
     "inputSchema": {"type": "object", "properties": {"fresh": {"type": "boolean"}}}},
    {"name": "qo_route", "description": "Decide which provider should handle the next task.",
     "inputSchema": {"type": "object", "properties": {
         "task": _TASK, "fresh": {"type": "boolean"},
         "exclude": {"type": "array", "items": _STR}, "only": {"type": "array", "items": _STR}}}},
    {"name": "qo_run", "description": "Route and execute a prompt (with fallback). Use dry_run to preview.",
     "inputSchema": {"type": "object", "required": ["prompt"], "properties": {
         "prompt": _STR, "task": _TASK, "provider": _STR, "model": _STR, "workdir": _STR,
         "dry_run": {"type": "boolean"}}}},
    {"name": "qo_providers", "description": "List configured providers and whether they are installed.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "qo_set_manual_usage",
     "description": "Record manually read usage for a provider without a quota API (e.g. cursor).",
     "inputSchema": {"type": "object", "required": ["provider_id", "used_percent"], "properties": {
         "provider_id": _STR, "used_percent": {"type": "number", "minimum": 0, "maximum": 100},
         "window": _STR, "resets_at": _STR}}},
]


def _load() -> Config:
    return load_config()


def tool_qo_status(args: dict[str, Any]) -> Any:
    cfg = _load()
    return status_report(cfg, collect_readings(cfg, fresh=bool(args.get("fresh"))))


def tool_qo_route(args: dict[str, Any]) -> Any:
    cfg = _load()
    readings = collect_readings(cfg, fresh=bool(args.get("fresh")))
    return route(cfg, readings, Ledger(), args.get("task", "general"),
                 args.get("exclude"), args.get("only")).to_dict()


def tool_qo_run(args: dict[str, Any]) -> Any:
    cfg = _load()
    res = run_task(cfg, str(args.get("prompt", "")), task=args.get("task", "general"),
                   provider=args.get("provider"), model=args.get("model"),
                   workdir=args.get("workdir"), dry_run=bool(args.get("dry_run")))
    return res.to_dict()


def tool_qo_providers(args: dict[str, Any]) -> Any:
    from .adapters import build_adapter
    cfg = _load()
    rows = []
    for p in cfg.providers:
        d = build_adapter(p).detect()
        rows.append({"id": p.id, "type": p.type, "kind": p.kind, "enabled": p.enabled,
                     "installed": d.installed, "detail": d.detail, "models": build_adapter(p).list_models()})
    return rows


def tool_qo_set_manual_usage(args: dict[str, Any]) -> Any:
    cfg = _load()
    pid = str(args.get("provider_id", ""))
    if cfg.get(pid) is None:
        raise ValueError(f"unknown provider '{pid}'")
    entry = ManualUsageStore().set_usage(pid, float(args["used_percent"]),
                                         str(args.get("window") or "default"), args.get("resets_at"))
    return {"provider_id": pid, "entry": entry}


HANDLERS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "qo_status": tool_qo_status, "qo_route": tool_qo_route, "qo_run": tool_qo_run,
    "qo_providers": tool_qo_providers, "qo_set_manual_usage": tool_qo_set_manual_usage,
}


def _result(msg_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    try:
        data = handler(args or {})
        text = json.dumps(redact_obj(data), indent=2)
        return {"content": [{"type": "text", "text": text}], "isError": False}
    except (ConfigError, SecretInConfigError, ValueError, KeyError) as exc:
        message = redact_obj(str(exc)) if not isinstance(exc, KeyError) else f"missing argument {exc}"
        return {"content": [{"type": "text", "text": f"Error: {message}"}], "isError": True}
    except Exception as exc:  # never crash the server
        return {"content": [{"type": "text", "text": f"Error: {type(exc).__name__}"}], "isError": True}


def handle_message(msg: Any) -> Optional[dict[str, Any]]:
    """Handle one JSON-RPC message; returns a response or None for notifications."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method, msg_id = msg["method"], msg.get("id")
    is_notification = "id" not in msg
    params = msg.get("params") or {}
    if method == "initialize":
        return _result(msg_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "quota-orchestrator", "version": __version__},
        })
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        if not isinstance(params, dict) or "name" not in params:
            return _error(msg_id, -32602, "tools/call requires a tool name")
        return _result(msg_id, call_tool(str(params["name"]), params.get("arguments") or {}))
    if is_notification:
        return None  # notifications/initialized, notifications/cancelled, ...
    return _error(msg_id, -32601, f"Method not found: {method}")


def serve(stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None) -> None:
    """Read newline-delimited JSON-RPC from stdin and answer on stdout."""
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            response: Optional[dict[str, Any]] = _error(None, -32700, "Parse error")
        else:
            response = handle_message(msg)
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()
