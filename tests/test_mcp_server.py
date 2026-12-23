import io
import json

import pytest

from quota_orchestrator import cli, mcp_server
from quota_orchestrator.adapters import base
from quota_orchestrator.mcp_server import handle_message, serve

SECRET = "sk-" + "m" * 30


@pytest.fixture
def configured(capsys, no_binaries):
    cli.main(["init", "--non-interactive"])
    cli.main(["provider", "add", "--id", "cursor", "--type", "cursor", "--non-interactive"])
    capsys.readouterr()


def rpc(method, params=None, id=1):
    msg = {"jsonrpc": "2.0", "method": method}
    if id is not None:
        msg["id"] = id
    if params is not None:
        msg["params"] = params
    return msg


def call(name, args=None):
    resp = handle_message(rpc("tools/call", {"name": name, "arguments": args or {}}))
    result = resp["result"]
    return json.loads(result["content"][0]["text"]) if not result["isError"] else result


def test_initialize_and_notifications():
    resp = handle_message(rpc("initialize", {"protocolVersion": "2024-11-05"}))
    assert resp["result"]["protocolVersion"] == "2024-11-05"
    assert resp["result"]["serverInfo"]["name"] == "quota-orchestrator"
    assert handle_message(rpc("notifications/initialized", id=None)) is None
    assert handle_message(rpc("ping"))["result"] == {}


def test_tools_list_has_five_tools():
    tools = handle_message(rpc("tools/list"))["result"]["tools"]
    assert [t["name"] for t in tools] == ["qo_status", "qo_route", "qo_run", "qo_providers", "qo_set_manual_usage"]
    assert all("inputSchema" in t for t in tools)


def test_errors():
    assert handle_message(rpc("nope"))["error"]["code"] == -32601
    assert handle_message({"id": 1})["error"]["code"] == -32600
    assert handle_message(rpc("tools/call", {}))["error"]["code"] == -32602
    assert handle_message(rpc("tools/call", {"name": "zzz"}))["result"]["isError"] is True


def test_tools_end_to_end(configured):
    assert call("qo_providers")[0]["id"] == "cursor"
    out = call("qo_set_manual_usage", {"provider_id": "cursor", "used_percent": 15})
    assert out["provider_id"] == "cursor"
    assert call("qo_status")[0]["tightest_used_percent"] == 15.0
    assert call("qo_route", {"task": "coding"})["provider_id"] == "cursor"
    run = call("qo_run", {"prompt": "hi", "dry_run": True})
    assert run["ok"] and run["dry_run"]
    assert call("qo_run", {"prompt": ""})["ok"] is False


def test_tool_errors_are_reported(configured):
    assert call("qo_set_manual_usage", {"provider_id": "ghost", "used_percent": 1})["isError"]
    assert call("qo_set_manual_usage", {"provider_id": "cursor"})["isError"]
    assert call("qo_route", {"task": "bad"})["isError"]


def test_no_config_is_error_result():
    assert call("qo_status")["isError"]


def test_output_never_leaks_secrets(monkeypatch):
    monkeypatch.setitem(mcp_server.HANDLERS, "qo_status", lambda a: {"leak": SECRET})
    resp = handle_message(rpc("tools/call", {"name": "qo_status"}))
    assert SECRET not in json.dumps(resp)


def test_serve_stdio_roundtrip():
    lines = [json.dumps(rpc("initialize")), "", "not json", json.dumps(rpc("notifications/initialized", id=None)),
             json.dumps(rpc("tools/list", id=2))]
    out = io.StringIO()
    serve(io.StringIO("\n".join(lines) + "\n"), out)
    responses = [json.loads(l) for l in out.getvalue().splitlines()]
    assert [r.get("id") for r in responses] == [1, None, 2]
    assert responses[1]["error"]["code"] == -32700
