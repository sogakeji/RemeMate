"""Stateless Streamable HTTP MCP endpoint (/mcp) using JSON-RPC 2.0."""
from __future__ import annotations

import hmac
import json
import logging
from typing import Callable

from flask import Blueprint, current_app, g, jsonify, request
from sqlalchemy import func

from app.extensions import db
from app.models.user import User
from app.services import mcp_tools
from app.services.languages import AI_LANGUAGE_NAMES, KNOWN_LANGUAGE_NAMES
from app.services.mcp_tools import MCPToolError
from app.services.rls import bind_rls_user

logger = logging.getLogger(__name__)

bp = Blueprint("mcp", __name__)

MAX_BODY_BYTES = 262_144
PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "rememate-mcp", "version": "0.1.0"}

TOOL_DEFINITIONS: list[dict] = [
    {
        "name": "get_profile",
        "description": (
            "Return the owner's language preferences, timezone, and supported languages."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "search_words",
        "description": (
            "Search the owner's vocabulary by case-insensitive substring across "
            "word, meaning, and example, with optional language and due filters."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "language_code": {
                    "type": "string",
                    "enum": list(KNOWN_LANGUAGE_NAMES.keys()),
                },
                "due_only": {"type": "boolean", "default": False},
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 20,
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "add_words",
        "description": (
            "Add up to 20 vocabulary items to the owner's language list, "
            "appending new definitions to existing words when enabled."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["language_code", "items"],
            "properties": {
                "language_code": {
                    "type": "string",
                    "enum": list(AI_LANGUAGE_NAMES.keys()),
                },
                "items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 20,
                    "items": {
                        "type": "object",
                        "required": ["word", "meaning"],
                        "properties": {
                            "word": {"type": "string", "minLength": 1, "maxLength": 200},
                            "meaning": {"type": "string", "minLength": 1, "maxLength": 2000},
                            "part_of_speech": {"type": "string", "maxLength": 50},
                            "example": {"type": "string", "maxLength": 2000},
                            "note": {"type": "string", "maxLength": 2000},
                        },
                        "additionalProperties": False,
                    },
                },
                "append_definition_if_exists": {"type": "boolean", "default": True},
                "source_label": {"type": "string", "maxLength": 200, "default": "MCP"},
            },
            "additionalProperties": False,
        },
    },
]


def _check_allowed_keys(arguments: dict, allowed: set[str]) -> None:
    extra = set(arguments.keys()) - allowed
    if extra:
        raise MCPToolError(f"Unexpected argument(s): {', '.join(sorted(extra))}.")


def _run_get_profile(user_id: int, **kwargs) -> dict:
    _check_allowed_keys(kwargs, set())
    return mcp_tools.get_profile(user_id)


def _run_search_words(user_id: int, **kwargs) -> dict:
    _check_allowed_keys(kwargs, {"query", "language_code", "due_only", "limit"})
    return mcp_tools.search_words(
        user_id,
        query=kwargs.get("query"),
        language_code=kwargs.get("language_code"),
        due_only=kwargs.get("due_only", False),
        limit=kwargs.get("limit", 20),
    )


def _run_add_words(user_id: int, **kwargs) -> dict:
    _check_allowed_keys(
        kwargs,
        {"language_code", "items", "append_definition_if_exists", "source_label"},
    )
    if "language_code" not in kwargs:
        raise MCPToolError("language_code is required.")
    if "items" not in kwargs:
        raise MCPToolError("items is required.")
    return mcp_tools.add_words(
        user_id,
        language_code=kwargs["language_code"],
        items=kwargs["items"],
        append_definition_if_exists=kwargs.get("append_definition_if_exists", True),
        source_label=kwargs.get("source_label", "MCP"),
    )


_TOOL_HANDLERS: dict[str, Callable[..., dict]] = {
    "get_profile": _run_get_profile,
    "search_words": _run_search_words,
    "add_words": _run_add_words,
}


def _rpc_result(req_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _is_valid_id(value: object) -> bool:
    if value is None or isinstance(value, str):
        return True
    return isinstance(value, int) and not isinstance(value, bool)


def handle_raw_jsonrpc(
    raw_body: bytes,
    *,
    user_id: int,
    on_internal_error: Callable[[], None] | None = None,
) -> tuple[int, dict | None]:
    """Parse and dispatch one JSON-RPC 2.0 message.

    Returns ``(http_status, response_dict_or_none)``.
    """
    try:
        msg = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        return 400, _rpc_error(None, -32700, "Parse error")

    if not isinstance(msg, dict):
        return 400, _rpc_error(None, -32600, "Invalid Request")

    has_id = "id" in msg
    req_id = msg.get("id")
    if has_id and not _is_valid_id(req_id):
        return 400, _rpc_error(None, -32600, "Invalid Request")

    method = msg.get("method")
    if (
        msg.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
        or not method.strip()
    ):
        return 400, _rpc_error(req_id if has_id else None, -32600, "Invalid Request")

    # Notifications omit the "id" key; explicit "id": null is a request.
    if not has_id:
        return 202, None

    if method == "initialize":
        return 200, _rpc_result(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )

    if method == "ping":
        return 200, _rpc_result(req_id, {})

    if method == "tools/list":
        return 200, _rpc_result(req_id, {"tools": TOOL_DEFINITIONS})

    if method == "tools/call":
        params = msg.get("params")
        if not isinstance(params, dict):
            return 200, _rpc_error(req_id, -32602, "Invalid params")

        tool_name = params.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return 200, _rpc_error(req_id, -32602, "Invalid params")

        if "arguments" in params:
            arguments = params["arguments"]
            if not isinstance(arguments, dict):
                return 200, _rpc_error(req_id, -32602, "Invalid params")
        else:
            arguments = {}

        handler = _TOOL_HANDLERS.get(tool_name)
        if handler is None:
            return 200, _rpc_error(req_id, -32602, f"Unknown tool: {tool_name}")

        if "user_id" in arguments:
            return 200, _rpc_error(req_id, -32602, "Invalid params")

        try:
            payload = handler(user_id, **arguments)
        except MCPToolError as exc:
            return 200, _rpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": str(exc)}],
                    "isError": True,
                },
            )
        except Exception:
            if on_internal_error is not None:
                on_internal_error()
            logger.exception("Unhandled error in MCP tool %s", tool_name)
            return 500, _rpc_error(req_id, -32603, "Internal error")

        compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return 200, _rpc_result(
            req_id,
            {
                "content": [{"type": "text", "text": compact}],
                "structuredContent": payload,
                "isError": False,
            },
        )

    return 200, _rpc_error(req_id, -32601, "Method not found")


def _unauthorized():
    return (
        jsonify({"error": "unauthorized"}),
        401,
        {"WWW-Authenticate": "Bearer"},
    )


def _resolve_target_user() -> User | None:
    raw_id = current_app.config.get("MCP_USER_ID")
    if raw_id is not None and str(raw_id).strip() != "":
        try:
            uid = int(str(raw_id).strip())
        except (TypeError, ValueError):
            return None
        if uid <= 0:
            return None
        return db.session.get(User, uid)

    raw_email = current_app.config.get("MCP_USER_EMAIL")
    if raw_email is not None and str(raw_email).strip() != "":
        email = str(raw_email).strip().lower()
        return User.query.filter(func.lower(User.email) == email).first()

    return None


@bp.before_request
def _mcp_auth_and_rls():
    # 1. Disabled check
    configured_token = current_app.config.get("MCP_API_TOKEN")
    if not configured_token:
        return jsonify({"error": "not_found"}), 404

    # 2. Bearer check (header only, constant-time UTF-8 byte compare)
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return _unauthorized()
    provided_token = auth_header[len("Bearer "):]
    if not provided_token:
        return _unauthorized()
    try:
        provided_bytes = provided_token.encode("utf-8")
        configured_bytes = str(configured_token).encode("utf-8")
    except UnicodeEncodeError:
        return _unauthorized()
    if not hmac.compare_digest(provided_bytes, configured_bytes):
        return _unauthorized()

    # 3. Target user resolution + RLS binding
    user = _resolve_target_user()
    if user is None or not user.is_active:
        return jsonify({"error": "mcp_user_unavailable"}), 503

    bind_rls_user(user.id)
    g.mcp_user_id = user.id
    return None


def _read_bounded_body(stream, limit: int) -> bytes:
    """Read at most ``limit + 1`` bytes from a WSGI request stream."""
    chunks: list[bytes] = []
    remaining = limit + 1
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


@bp.route("/mcp", methods=["GET", "POST"])
def mcp_endpoint():
    # 4. Method check (registered for GET + POST so before_request runs first)
    if request.method == "GET":
        return jsonify({"error": "method_not_allowed"}), 405, {"Allow": "POST"}

    # 5. Content-Type check
    if request.mimetype != "application/json":
        return jsonify({"error": "unsupported_media_type"}), 415

    # 6. Body size limit (check Content-Length and read at most MAX_BODY_BYTES + 1)
    if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
        return jsonify({"error": "payload_too_large"}), 413
    raw_body = _read_bounded_body(request.stream, MAX_BODY_BYTES)
    if len(raw_body) > MAX_BODY_BYTES:
        return jsonify({"error": "payload_too_large"}), 413

    # 7. JSON parse + JSON-RPC 2.0 dispatch
    status, payload = handle_raw_jsonrpc(
        raw_body,
        user_id=g.mcp_user_id,
        on_internal_error=db.session.rollback,
    )
    if payload is None:
        return "", status
    return jsonify(payload), status
