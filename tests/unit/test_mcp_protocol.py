"""Unit tests for MCP tool validation and JSON-RPC 2.0 protocol framing."""
import pytest


def test_add_words_rejects_unsupported_language():
    from app.services.mcp_tools import MCPToolError, add_words

    with pytest.raises(MCPToolError, match="language_code"):
        add_words(1, language_code="de", items=[{"word": "Haus", "meaning": "house"}])


def test_add_words_rejects_empty_and_oversized_batches():
    from app.services.mcp_tools import MCPToolError, add_words

    with pytest.raises(MCPToolError, match="items"):
        add_words(1, language_code="fr", items=[])

    too_many = [{"word": f"w{i}", "meaning": f"m{i}"} for i in range(21)]
    with pytest.raises(MCPToolError, match="items"):
        add_words(1, language_code="fr", items=too_many)


def test_add_words_rejects_invalid_item_fields():
    from app.services.mcp_tools import MCPToolError, add_words

    with pytest.raises(MCPToolError):
        add_words(1, language_code="fr", items=[{"word": "   ", "meaning": "ok"}])

    with pytest.raises(MCPToolError):
        add_words(1, language_code="fr", items=[{"word": "ok", "meaning": "   "}])

    with pytest.raises(MCPToolError):
        add_words(1, language_code="fr", items=[{"word": "x" * 201, "meaning": "ok"}])

    with pytest.raises(MCPToolError):
        add_words(1, language_code="fr", items=[{"word": "ok", "meaning": "m" * 2001}])

    with pytest.raises(MCPToolError):
        add_words(
            1,
            language_code="fr",
            items=[{"word": "ok", "meaning": "ok", "part_of_speech": "p" * 51}],
        )

    with pytest.raises(MCPToolError):
        add_words(
            1,
            language_code="fr",
            items=[{"word": "ok", "meaning": "ok"}],
            append_definition_if_exists="yes",  # type: ignore[arg-type]
        )

    with pytest.raises(MCPToolError):
        add_words(
            1,
            language_code="fr",
            items=[{"word": "ok", "meaning": "ok"}],
            source_label="s" * 201,
        )


def test_search_words_rejects_invalid_arguments():
    from app.services.mcp_tools import MCPToolError, search_words

    with pytest.raises(MCPToolError, match="language_code"):
        search_words(1, language_code="xx")

    with pytest.raises(MCPToolError, match="due_only"):
        search_words(1, due_only="true")  # type: ignore[arg-type]

    with pytest.raises(MCPToolError, match="limit"):
        search_words(1, limit=True)  # type: ignore[arg-type]


def test_jsonrpc_parse_error_and_invalid_request():
    from app.blueprints.mcp.routes import handle_raw_jsonrpc

    status, body = handle_raw_jsonrpc(b"{not-json", user_id=1)
    assert status == 400
    assert body == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }

    for raw in [
        b"[]",
        b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]',
        b'{"jsonrpc":"1.0","id":1,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":1,"method":""}',
        b'{"jsonrpc":"2.0","id":1}',
        b'{"jsonrpc":"2.0","id":[1],"method":"ping"}',
        b'{"jsonrpc":"2.0","id":true,"method":"ping"}',
    ]:
        status, body = handle_raw_jsonrpc(raw, user_id=1)
        assert status == 400
        assert body["error"]["code"] == -32600


def test_jsonrpc_notifications_and_null_id():
    from app.blueprints.mcp.routes import handle_raw_jsonrpc

    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}', user_id=1
    )
    assert status == 202
    assert body is None

    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","method":"notifications/other"}', user_id=1
    )
    assert status == 202
    assert body is None

    # Explicit "id": null is a request, not a notification, and echoes "id": null.
    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":null,"method":"ping"}', user_id=1
    )
    assert status == 200
    assert body == {"jsonrpc": "2.0", "id": None, "result": {}}


def test_jsonrpc_initialize_ping_tools_list_and_unknown_method():
    from app.blueprints.mcp.routes import handle_raw_jsonrpc

    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":1,"method":"initialize"}', user_id=1
    )
    assert status == 200
    assert body["id"] == 1
    assert body["result"]["protocolVersion"] == "2025-03-26"
    assert body["result"]["capabilities"] == {"tools": {}}
    assert body["result"]["serverInfo"]["name"] == "rememate-mcp"

    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":"req-2","method":"ping"}', user_id=1
    )
    assert status == 200
    assert body == {"jsonrpc": "2.0", "id": "req-2", "result": {}}

    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":3,"method":"tools/list"}', user_id=1
    )
    assert status == 200
    names = [t["name"] for t in body["result"]["tools"]]
    assert names == ["get_profile", "search_words", "add_words"]
    for tool in body["result"]["tools"]:
        assert isinstance(tool["description"], str) and tool["description"]
        assert tool["inputSchema"]["type"] == "object"

    status, body = handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":4,"method":"does/not/exist"}', user_id=1
    )
    assert status == 200
    assert body["id"] == 4
    assert body["error"]["code"] == -32601


def test_jsonrpc_tools_call_invalid_params_and_errors(monkeypatch):
    from app.blueprints.mcp import routes as mcp_routes
    from app.services.mcp_tools import MCPToolError

    for raw in [
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":"bad"}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":[]}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":123}}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_profile","arguments":"bad"}}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_profile","arguments":[]}}',
        b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"no_such_tool","arguments":{}}}',
    ]:
        status, body = mcp_routes.handle_raw_jsonrpc(raw, user_id=1)
        assert status == 200
        assert body["id"] == 1
        assert body["error"]["code"] == -32602

    def fake_tool_error(uid, **kwargs):
        raise MCPToolError("bad argument")

    monkeypatch.setitem(mcp_routes._TOOL_HANDLERS, "get_profile", fake_tool_error)
    status, body = mcp_routes.handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"get_profile","arguments":{}}}',
        user_id=1,
    )
    assert status == 200
    assert body == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {
            "content": [{"type": "text", "text": "bad argument"}],
            "isError": True,
        },
    }

    rolled_back = []

    def fake_boom(uid, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setitem(mcp_routes._TOOL_HANDLERS, "get_profile", fake_boom)
    status, body = mcp_routes.handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_profile"}}',
        user_id=1,
        on_internal_error=lambda: rolled_back.append(True),
    )
    assert status == 500
    assert rolled_back == [True]
    assert body == {
        "jsonrpc": "2.0",
        "id": 3,
        "error": {"code": -32603, "message": "Internal error"},
    }


def test_jsonrpc_rejects_user_id_argument_as_invalid_params(monkeypatch):
    from app.blueprints.mcp import routes as mcp_routes

    called = []

    def spy_search(uid, **kwargs):
        called.append((uid, kwargs))
        return {"count": 0, "words": []}

    monkeypatch.setitem(mcp_routes._TOOL_HANDLERS, "search_words", spy_search)
    status, body = mcp_routes.handle_raw_jsonrpc(
        b'{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"search_words","arguments":{"user_id":2}}}',
        user_id=1,
    )
    assert status == 200
    assert body["id"] == 9
    assert body["error"]["code"] == -32602
    assert called == []


def test_jsonrpc_deeply_nested_json_returns_parse_error():
    from app.blueprints.mcp.routes import handle_raw_jsonrpc

    deep = b"[" * 100_000 + b"]" * 100_000
    status, body = handle_raw_jsonrpc(deep, user_id=1)
    assert status == 400
    assert body == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32700, "message": "Parse error"},
    }
