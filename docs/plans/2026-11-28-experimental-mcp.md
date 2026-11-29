# Experimental Single-User MCP Server — Implementation Spec & Ticket Plan

- **Status:** Deployed on production as `838938b` and enabled for one configured user. Later commits on `feature/experimental-mcp` only change the test runner and GitHub Actions. Not yet merged to `master`.
- **Date:** 2026-11-28
- **Scope:** Experimental, single-user (owner only) MCP endpoint inside the existing RemeMate Flask app so an external AI agent (e.g., in Discord) can add vocabulary and example sentences without manual web login/typing.

---

## 1. Goals & Explicit Non-Goals

### Goals
1. Expose a stateless **Streamable HTTP MCP** endpoint (`POST /mcp`) inside the existing Flask + Gunicorn/`gevent` process.
2. Authenticate requests using environment-configured Bearer auth (`MCP_API_TOKEN` + `MCP_USER_EMAIL` or `MCP_USER_ID`) with zero database migrations.
3. Preserve all three RemeMate isolation layers, including PostgreSQL **`FORCE RLS`** (`app.current_user_id`), on every MCP transaction.
4. Provide three focused tools: `add_words`, `search_words`, and `get_profile`.
5. Write new vocabulary through RemeMate’s existing `IntakeSource` + `WordCandidate` + `Word` + `Definition` path so provenance and daily task card counts stay consistent, and support appending new definitions/examples to existing words.

### Explicit Non-Goals (Out of Scope)
- No database migrations, no `mcp_tokens` table, no `words.created_at` column, no new indexes.
- No `/settings` UI, no i18n copy changes, no CLI token management commands.
- No daily-learning sync or reading-lookup tools (`get_daily_learning`, `get_reading_lookups`, `promote_lookup_to_word`).
- No `candidate` review-queue staging mode; `add_words` commits directly to vocabulary.
- No multi-user token table or cross-user access.
- No new runtime Python dependencies, no ASGI sidecar, no new systemd service.
- Do not consume RemeMate LLM quota or re-enable any disabled online dictionary API.

---

## 2. Files to Add or Edit

### Edit
- `config.py` — expose `MCP_API_TOKEN`, `MCP_USER_EMAIL`, `MCP_USER_ID` on `BaseConfig` and `ProductionConfig`.
- `.env.example` — document the optional `MCP_*` variables (commented out / placeholder).
- `app/services/rls.py` — extract `bind_rls_user(user_id: int)` helper and reuse it in `set_request_rls_user()`.
- `app/__init__.py` — register `mcp_bp` and exempt it from CSRF (`csrf.exempt(mcp_bp)`).
- `tests/unit/test_config.py` — add `ProductionConfig` tests for optional `MCP_API_TOKEN` and `< 32`-char rejection.
- `tests/integration/test_rls.py` — add a `bind_rls_user` integration check.

### Add
- `app/services/mcp_tools.py` — domain logic for `get_profile`, `search_words`, and `add_words`.
- `app/blueprints/mcp/__init__.py` — blueprint export (`bp`).
- `app/blueprints/mcp/routes.py` — Bearer auth + RLS binding `before_request`, stateless JSON-RPC 2.0 Streamable HTTP `/mcp` handler (`methods=["GET", "POST"]`), and MCP tool schemas.
- `tests/unit/test_mcp_protocol.py` — unit tests for JSON-RPC/MCP framing, error codes, and input validation.
- `tests/integration/test_mcp.py` — PostgreSQL integration tests covering auth, CSRF exemption, `FORCE RLS` isolation, `add_words` (create/dedup/append-definition), `search_words`, `get_profile`, and daily task card consistency.

---

## 3. Configuration, Auth, and RLS Behavior

### 3.1 Configuration (`config.py`)
Add to `BaseConfig`:
```python
MCP_API_TOKEN = optional_configured("MCP_API_TOKEN")
MCP_USER_EMAIL = optional_configured("MCP_USER_EMAIL")
MCP_USER_ID = optional_configured("MCP_USER_ID")
```
Mirror the same three attributes in `ProductionConfig.__init__` using `optional_configured(...)`.
- If `MCP_API_TOKEN` is set in `ProductionConfig` and `len(self.MCP_API_TOKEN) < 32`, raise `RuntimeError` at startup (matching `SECRET_KEY` hardening).
- If `MCP_API_TOKEN` is `None` (unset or placeholder), the MCP feature is **disabled**.

### 3.2 Authentication & Target User Resolution (`mcp_bp.before_request`)
1. **Disabled check:** If `current_app.config.get("MCP_API_TOKEN")` is falsy, abort with HTTP `404` (`{"error": "not_found"}`).
2. **Bearer check:** Read `Authorization` header. Require exact prefix `"Bearer "` and constant-time match via `hmac.compare_digest(provided_token, configured_token)`. On missing/malformed/mismatched token, return HTTP `401` (`{"error": "unauthorized"}`) with header `WWW-Authenticate: Bearer`.
3. **Target user resolution** (deterministic precedence, queried on `users` which has no RLS):
   - If `MCP_USER_ID` is configured: parse as positive `int` and load `db.session.get(User, uid)`.
   - Else if `MCP_USER_EMAIL` is configured: query `User.query.filter(func.lower(User.email) == email.lower()).first()`.
   - If neither is configured, parsing fails, user does not exist, or `not user.is_active`: return HTTP `503` (`{"error": "mcp_user_unavailable"}`).
4. **RLS binding:** Call `bind_rls_user(user.id)` and store `g.mcp_user_id = user.id`.
5. **Interaction with existing hooks:**
   - `app.before_request(set_request_rls_user)` runs first and sets `g.rls_uid = None` (no session cookie). `mcp_bp.before_request` then overwrites `g.rls_uid` and sets the transaction-local GUC via `bind_rls_user(user.id)`.
   - `enforce_initial_password` in `app/__init__.py` checks `current_user.is_authenticated`, which is `False` for Bearer requests, so it does not redirect.
   - Tokens are only accepted in the `Authorization` header (never query params or URL paths), so Gunicorn access logs will not record them.

### 3.3 `bind_rls_user` (`app/services/rls.py`)
```python
def bind_rls_user(user_id: int) -> None:
    uid = int(user_id)
    g.rls_uid = uid
    db.session.execute(
        text("SELECT set_config('app.current_user_id', :u, true)"),
        {"u": str(uid)},
    )
```
`set_request_rls_user()` calls `bind_rls_user(uid)` when `uid is not None`, and sets `g.rls_uid = None` otherwise. Subsequent transactions in the same request are covered by the existing `Session` `after_begin` listener.

---

## 4. HTTP & MCP Streamable HTTP Protocol Contract

### 4.1 Endpoint, Check Order & HTTP Rules
- **Route:** `/mcp` registered with `methods=["GET", "POST"]` (CSRF-exempt).
  - Registering both `GET` and `POST` ensures Werkzeug routes `GET /mcp` into the blueprint so `mcp_bp.before_request` runs first. Otherwise a POST-only route causes Werkzeug to return an HTML `405` before `before_request` runs (`request.blueprint is None`), leaking `405` instead of `404` when MCP is disabled.
- **Deterministic check order:**
  1. **Disabled check** (`before_request`): HTTP `404` (`{"error": "not_found"}`).
  2. **Auth check** (`before_request`): HTTP `401` (`{"error": "unauthorized"}`) with `WWW-Authenticate: Bearer`.
  3. **Target user check** (`before_request`): HTTP `503` (`{"error": "mcp_user_unavailable"}`), followed by `bind_rls_user(user.id)`.
  4. **Method check** (view): `GET /mcp` returns HTTP `405` (`{"error": "method_not_allowed"}`) with header `Allow: POST` (stateless mode; no server-initiated SSE stream).
  5. **Content-Type check:** Require `application/json` (allowing `; charset=utf-8`). Otherwise return HTTP `415` (`{"error": "unsupported_media_type"}`).
  6. **Body size limit:** Reject payloads larger than `262_144` bytes (256 KB) with HTTP `413` (`{"error": "payload_too_large"}`). Check both `request.content_length` (when present) and the actual byte length `len(raw_body)` from `request.get_data()`, because chunked transfer-encoded bodies have no `Content-Length`.
  7. **JSON parse:** Parse `raw_body` with `json.loads` (never plain `request.get_json()`, which raises Flask's HTML `400` instead of JSON-RPC `-32700`).
- **Response Content-Type:** `application/json`.

### 4.2 JSON-RPC 2.0 Dispatch
Validate that the parsed body is a JSON object (`dict`) with `jsonrpc == "2.0"` and `method` as a non-empty `str`.
- **Invalid JSON:** HTTP `400`, JSON-RPC error `-32700` (`Parse error`), `"id": null`.
- **Invalid JSON-RPC envelope (non-object, batch arrays, missing/invalid `jsonrpc` or `method`, or non-scalar `id` such as list/dict/bool):** HTTP `400`, JSON-RPC error `-32600` (`Invalid Request`), `"id": null` (or the request's valid scalar `id` if present).
- **Notifications (no `"id"` key in the JSON object):**
  - `notifications/initialized` → HTTP `202` with empty body.
  - Other notifications → HTTP `202` with empty body.
- **`"id": null` behavior:**
  - Presence of the `"id"` key with value `null` is treated as a **request** (not a notification). The JSON-RPC response echoes `"id": null`. Only messages omitting the `"id"` key are notifications.
- **Requests (with `"id"` key present):**
  - `initialize` → HTTP `200`:
    ```json
    {
      "jsonrpc": "2.0",
      "id": "<id>",
      "result": {
        "protocolVersion": "2025-03-26",
        "capabilities": { "tools": {} },
        "serverInfo": { "name": "rememate-mcp", "version": "0.1.0" }
      }
    }
    ```
  - `ping` → HTTP `200`: `{"jsonrpc": "2.0", "id": "<id>", "result": {}}`.
  - `tools/list` → HTTP `200`: `{"jsonrpc": "2.0", "id": "<id>", "result": {"tools": [...]}}` (see Section 5).
  - `tools/call` → expects `params` to be a JSON object `{"name": "<tool_name>", "arguments": {...}}` (`arguments` defaults to `{}` if omitted).
    - Non-object `params`, missing/non-string `name`, non-object `arguments`, or unknown tool name → HTTP `200` with JSON-RPC error `-32602` (`Invalid params` / `Unknown tool`).
    - Domain/validation error (`MCPToolError`) → HTTP `200` with MCP tool error payload:
      ```json
      {
        "jsonrpc": "2.0",
        "id": "<id>",
        "result": {
          "content": [{ "type": "text", "text": "<error message>" }],
          "isError": true
        }
      }
      ```
    - Success → HTTP `200` with:
      ```json
      {
        "jsonrpc": "2.0",
        "id": "<id>",
        "result": {
          "content": [{ "type": "text", "text": "<compact JSON of payload>" }],
          "structuredContent": { ... },
          "isError": false
        }
      }
      ```
  - Unknown method → HTTP `200` with JSON-RPC error `-32601` (`Method not found`).
  - Unexpected exception → rollback `db.session`, log exception without secrets, return HTTP `500` with JSON-RPC error `-32603` (`Internal error`).

---

## 5. Tool Contracts (`app/services/mcp_tools.py`)

All service functions take `user_id: int` explicitly (second defense layer) and never read `flask.request` or `current_user`.

### 5.1 `get_profile`
- **Input schema:** `{ "type": "object", "properties": {}, "additionalProperties": false }`
- **Response payload:**
  ```json
  {
    "user_id": 1,
    "display_name": "Soga",
    "timezone": "Asia/Shanghai",
    "current_language": "fr",
    "learning_languages": ["fr", "en"],
    "feedback_language": "zh",
    "supported_languages": ["zh", "en", "fr", "ja", "ko", "es"]
  }
  ```
- **Implementation:** Reuses `words_svc.get_current_language`, `words_svc.get_learning_languages`, `words_svc.get_feedback_language`, `words_svc.get_timezone`, and `list(AI_LANGUAGE_NAMES.keys())`.

### 5.2 `search_words`
- **Input schema:**
  - `query` (`string`, optional): case-insensitive substring match against `Word.word`, `Definition.meaning`, and `Definition.example`.
  - `language_code` (`string`, optional): must be in `KNOWN_LANGUAGE_NAMES` if provided; if omitted, searches across all of the user’s `WordList`s.
  - `due_only` (`boolean`, optional, default `false`): if `true`, filters `Word.due_date <= utc_now()`.
  - `limit` (`integer`, optional, default `20`): clamped to `1..50`.
- **Response payload:**
  ```json
  {
    "count": 1,
    "words": [
      {
        "word_id": 42,
        "word": "se débrouiller",
        "language_code": "fr",
        "marked": false,
        "due_date": "2026-11-28T14:00:00",
        "reps": 2,
        "lapses": 0,
        "definitions": [
          {
            "id": 99,
            "part_of_speech": "v.pr.",
            "meaning": "to manage / get by",
            "example": "Ne t'inquiète pas, je vais me débrouiller.",
            "note": null
          }
        ]
      }
    ]
  }
  ```
- **Implementation:** Queries `Word` joined with `WordList` (`WordList.user_id == user_id`), `selectinload(Word.definitions)`, ordered by `Word.id.desc()`.
  - Must **not** join `Definition` in a way that duplicates `Word` rows per matching definition (which would make `limit` count definition rows instead of words). Use `Word.definitions.any(...)` (or an `EXISTS` subquery) for matching `Definition.meaning` / `Definition.example`.
  - Escape `\`, `%`, and `_` in `query` before passing to `ilike(..., escape="\\")` so literal wildcard characters match literally.

### 5.3 `add_words`
- **Input schema:**
  - `language_code` (`string`, required): must be in `AI_LANGUAGE_NAMES` (`zh`, `en`, `fr`, `ja`, `ko`, `es`).
  - `items` (`array`, required, `minItems: 1`, `maxItems: 20`): each item is an object:
    - `word` (`string`, required, trimmed, `1..200` chars)
    - `meaning` (`string`, required, trimmed, `1..2000` chars)
    - `part_of_speech` (`string`, optional, trimmed, max `50` chars)
    - `example` (`string`, optional, trimmed, max `2000` chars)
    - `note` (`string`, optional, trimmed, max `2000` chars)
  - `append_definition_if_exists` (`boolean`, optional, default `true`)
  - `source_label` (`string`, optional, default `"MCP"`, trimmed, max `200` chars)
- **Write path & duplicate / append-definition behavior:**
  1. Validate `language_code` and all items up front; raise `MCPToolError` before writing anything if any item is invalid.
  2. Resolve the implicit word list via `wl = words_svc.get_or_create_language_list(user_id, language_code)` **after validation and before adding anything else to `db.session`**. Note that `get_or_create_language_list` commits on its own (and rolls back on an `IntegrityError` race), so the language list may already be committed if the rest of the call fails.
  3. Create one `IntakeSource` and call `db.session.flush()` immediately so `source.id` is available before processing items:
     - `user_id=user_id`, `source_type="mcp"`, `language_code=language_code`, `word_list_id=wl.id`, `original_name=source_label`, `status="done"`, `total_segments=len(items)`, `total_candidates=len(items)`, `accepted_count=0`, `completed_at=utc_now()`.
  4. Track per-batch state for existing/created definitions (and append new `Definition` instances via `existing.definitions.append(defn)` or a per-batch `seen_defs` set of `(word_id, normalized_meaning, normalized_example)`) so two identical meanings for the same word within one batch do not both append.
  5. Process `items` sequentially:
     - Compute `identity = words_svc.normalize_word_identity(item["word"])`.
     - Look up existing `Word` in `wl.id` where `func.lower(func.btrim(Word.word)) == identity` (with `selectinload(Word.definitions)`).
     - **Case A — New word:**
       - Inside `with db.session.begin_nested():`:
         - Create `Word(list_id=wl.id, word=display_word, due_date=utc_now(), interval=1, ease=2.5, reps=0, lapses=0)`, add to session, and `db.session.flush()` so `word.id` exists (matching `commit_intake_source`).
         - Create `Definition(word_id=word.id, part_of_speech=..., meaning=..., example=..., note=...)` (attached to `word.definitions` or added to session), and create one `WordCandidate(source_id=source.id, user_id=user_id, word=display_word, part_of_speech=..., meaning=..., example=..., note=..., status="accepted", word_id=word.id)` — at most **one accepted candidate per identity per source**, respecting `uq_word_candidates_active_source_word`.
         - `db.session.flush()` so `defn.id` is populated.
       - Increment `source.accepted_count += 1` and record `(word.id, normalized_meaning, normalized_example)` in the per-batch definition set.
       - Record result: `{"word": display_word, "status": "created", "word_id": word.id, "definition_id": defn.id}`.
       - *(Because `uq_words_list_normalized_word` is a hand-managed unique expression index rather than a named constraint, catch `IntegrityError` generically—do not match on a constraint name—and re-query the conflicting `Word`, falling through to Case B, matching `commit_intake_source`.)*
     - **Case B — Existing word:**
       - Do **not** create a `WordCandidate` in the existing-word case (preserves `uq_word_candidates_active_source_word` and avoids inflating `accepted_count`).
       - If `append_definition_if_exists` is `False`: record `{"word": display_word, "status": "already_exists", "word_id": existing.id}`.
       - If `append_definition_if_exists` is `True`: check both `existing.definitions` and the per-batch `(word_id, normalized_meaning, normalized_example)` set (case-insensitive trimmed `(meaning, example)`).
         - If duplicate definition exists: record `{"word": display_word, "status": "already_exists", "word_id": existing.id}`.
         - Otherwise: append a new `Definition` via `existing.definitions.append(defn)`, `db.session.flush()` to get `defn.id`, add the tuple to the per-batch set, and record `{"word": display_word, "status": "definition_appended", "word_id": existing.id, "definition_id": defn.id}`.
  6. Commit the intake/word/definition transaction (`db.session.commit()`) and return:
     ```json
     {
       "source_id": 12,
       "language_code": "fr",
       "summary": {
         "created": 1,
         "definition_appended": 1,
         "already_exists": 0
       },
       "results": [
         { "word": "se débrouiller", "status": "created", "word_id": 42, "definition_id": 99 },
         { "word": "quand même", "status": "definition_appended", "word_id": 17, "definition_id": 100 }
       ]
     }
     ```
- **Why this fits RemeMate:**
  - `WordCandidate(status="accepted")` rows make newly added MCP words count toward the daily “Import words” task card (`app/services/tasks.py::_import_progress`).
  - Appending a definition to an existing word does **not** inflate `accepted_count` or create duplicate `WordCandidate` rows.
  - No LLM call or `quota_svc` deduction is performed.

---

## 6. Ticketed Implementation Plan (Sequential Order)

### Ticket 1: Config & `bind_rls_user` Helper
- **Goal:** Add optional `MCP_API_TOKEN`, `MCP_USER_EMAIL`, and `MCP_USER_ID` configuration and extract `bind_rls_user(user_id)` in `app/services/rls.py`.
- **Files:** `config.py`, `.env.example`, `app/services/rls.py`, `tests/unit/test_config.py`, `tests/integration/test_rls.py`.
- **Acceptance Checks:**
  - `DevelopmentConfig`, `TestingConfig`, and `ProductionConfig` expose `MCP_API_TOKEN`, `MCP_USER_EMAIL`, `MCP_USER_ID` (defaulting to `None` when unset or placeholder).
  - `ProductionConfig` rejects a configured `MCP_API_TOKEN` shorter than 32 characters, and allows it to be omitted (tested in `tests/unit/test_config.py` using `_set_production_env`).
  - `bind_rls_user(user_id)` sets `g.rls_uid` and executes `set_config('app.current_user_id', :u, true)` (verified in `tests/integration/test_rls.py`).
  - Existing RLS tests pass unchanged.
- **Must Not Do:**
  - Do not add any database migration or touch `.env`.
  - Do not change Flask-Login session behavior.

### Ticket 2: MCP Domain Tools Service (`get_profile`, `search_words`, `add_words`)
- **Goal:** Implement `app/services/mcp_tools.py` with input validation, `MCPToolError`, and the three tool functions.
- **Files:** `app/services/mcp_tools.py`.
- **Acceptance Checks:**
  - `get_profile(user_id)` returns language preferences, timezone, and `supported_languages`.
  - `search_words(user_id, ...)` filters by `query` (using `Word.definitions.any(...)` / `EXISTS` with escaped `%` and `_` in `ilike` so `limit` counts words, not definitions), `language_code`, `due_only`, and clamps `limit` to `1..50`.
  - `add_words(user_id, ...)` validates `language_code` and `items` (1..20) before calling `get_or_create_language_list`, flushes `IntakeSource` and `Word` inside `begin_nested()`, creates at most one accepted `WordCandidate` per identity per source (none for existing words), handles generic `IntegrityError` re-query on race, deduplicates identical definitions within the same batch, and never calls `llm` or `quota_svc`.
  - All functions explicitly scope queries by `user_id`.
- **Must Not Do:**
  - Do not import `flask.request` or `flask_login.current_user` in `mcp_tools.py`.
  - Do not add daily-learning, reading-lookup, or candidate-staging tools.

### Ticket 3: Stateless Streamable HTTP MCP Blueprint
- **Goal:** Implement `/mcp` (`methods=["GET", "POST"]`, JSON-RPC 2.0) with Bearer auth, target user resolution, `bind_rls_user`, and register it in `create_app`.
- **Files:** `app/blueprints/mcp/__init__.py`, `app/blueprints/mcp/routes.py`, `app/__init__.py`.
- **Acceptance Checks:**
  - Check order is strictly: disabled (`404`) → auth (`401`) → user (`503`) → `GET` (`405`, `Allow: POST`) → content-type (`415`) → size (`413`, checking both `request.content_length` and actual byte length) → JSON parse (`400` / `-32700` via `request.get_data()` + `json.loads`).
  - `initialize`, `notifications/initialized`, `ping`, `tools/list`, and `tools/call` conform to Section 4, including HTTP `200` for `-32601` / `-32602`, `-32602` for non-object `params` or `arguments` in `tools/call`, and `"id": null` treated as a request echoing `"id": null`.
  - `mcp_bp` is exempted from CSRF (`csrf.exempt(mcp_bp)`).
  - Tool errors return `isError: true`; unexpected errors roll back `db.session` and return HTTP `500` with `-32603`.
- **Must Not Do:**
  - Do not add SSE streaming, session state, or new third-party dependencies.
  - Do not accept tokens via query string or URL path.

### Ticket 4: Unit & PostgreSQL RLS Integration Tests
- **Goal:** Add thorough unit and PostgreSQL `FORCE RLS` integration tests and run the suite.
- **Files:** `tests/unit/test_config.py`, `tests/unit/test_mcp_protocol.py`, `tests/integration/test_rls.py`, `tests/integration/test_mcp.py`.
- **Acceptance Checks:**
  - Because `BaseConfig` attributes are frozen at import time, MCP tests set `app.config["MCP_API_TOKEN"]` and `MCP_USER_ID` / `MCP_USER_EMAIL` after `create_app("testing")` (rather than via `monkeypatch.setenv`).
  - Unit tests verify JSON-RPC framing (`-32700`, `-32600`, HTTP `200` for `-32601` and `-32602`, non-object `params`/`arguments`, `"id": null`), `initialize`, `notifications/initialized`, `ping`, `tools/list`, and `add_words` validation bounds.
  - Integration tests verify:
    1. Disabled (`404` for both `POST` and `GET`), bad/missing Bearer (`401`), inactive/missing target user (`503`), and CSRF exemption with `app.config["WTF_CSRF_ENABLED"] = True`.
    2. `FORCE RLS` isolation: User A’s MCP calls cannot read User B’s words and leave User B’s rows unchanged when adding the same word; third-layer check binds RLS to User A and calls `mcp_tools.search_words(user_id=user_b_id)`, expecting no results.
    3. `add_words` creates `Word` + `Definition` + `IntakeSource(source_type="mcp")` + `WordCandidate(status="accepted")`, increments `tasks._import_progress` (and `tasks.get_today_task_card` under `app.test_request_context()`), and handles `already_exists` vs. `definition_appended` (including duplicate definitions for the same existing word in the same batch).
    4. `search_words` (including literal `%`/`_` escaping and multi-definition `limit` counting) and `get_profile` return accurate data for the configured user.
  - Targeted tests and `pytest -q` pass.
- **Must Not Do:**
  - Do not modify `tests/conftest.py` `_TABLES` (no new tables exist).
  - Do not touch production data or `.env`.

---

## 7. Open Notes & Residual Risks (Intentionally Deferred)

The following items were noted during spec review and are intentionally left out of this experimental single-user scope:

- **Learning-language enforcement:** `add_words` accepts any supported `AI_LANGUAGE_NAMES` code without requiring it to already be in `User.learning_languages` (matching implicit language list creation).
- **Account lock state:** Target user resolution checks `user.is_active` only and does not check `user.locked_until`.
- **Intake UI routes:** Existing `/intake` views are unchanged; `source_type="mcp"` records are stored as standard `IntakeSource` rows without custom intake-route handling.
- **Protocol-version negotiation:** `initialize` returns a fixed `protocolVersion` (`"2025-03-26"`) without negotiating older/newer client versions.
- **Import quota / rate limiting:** `add_words` does not deduct from `UserQuota.imports_today` or enforce per-day MCP rate limits beyond the 20-item batch cap and 256 KB payload limit.
- **Concurrent definition append:** Two overlapping `add_words` calls can both load the same existing word, pass the duplicate check, and insert the same new definition. Neither the model nor the migrations enforce definition uniqueness. Accepted as a residual risk for this single-user experiment; no row lock is added. Source: Codex P2 review on PR #2, `app/services/mcp_tools.py`.
- **Disabled-route method disclosure:** `PUT`, `DELETE`, and `PATCH` on `/mcp` still receive Werkzeug's HTML 405 when MCP is disabled, so they reveal that the route exists. Authenticated `HEAD` falls through to the content-type check. Recorded as a minor leftover, not fixed in this slice.
