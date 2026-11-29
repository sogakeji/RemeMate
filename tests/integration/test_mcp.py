"""PostgreSQL FORCE RLS integration tests for the experimental MCP server."""
from datetime import timedelta

from app.extensions import db
from app.models.intake import IntakeSource, WordCandidate
from app.models.word import Definition, Word
from app.services import tasks as tasks_svc
from app.services import words as words_svc
from app.services.rls import bind_rls_user
from app.services.timeutil import utc_now
from tests.helpers import provision_user


def test_mcp_tools_get_profile(app):
    from app.services import mcp_tools

    uid = provision_user(app, email="profile@t.com", name="Soga", tz="Asia/Shanghai")
    with app.test_request_context():
        bind_rls_user(uid)
        words_svc.set_learning_languages(uid, ["fr", "en"])
        words_svc.set_current_language(uid, "fr")
        words_svc.set_feedback_language(uid, "zh")

        profile = mcp_tools.get_profile(uid)
        assert profile["user_id"] == uid
        assert profile["display_name"] == "Soga"
        assert profile["timezone"] == "Asia/Shanghai"
        assert profile["current_language"] == "fr"
        assert profile["learning_languages"] == ["fr", "en"]
        assert profile["feedback_language"] == "zh"
        assert set(profile["supported_languages"]) == {"zh", "en", "fr", "ja", "ko", "es"}


def test_mcp_tools_add_words_create_dedup_append_and_task_card(app):
    from app.services import mcp_tools

    uid = provision_user(app, email="add@t.com", name="Adder")
    with app.test_request_context():
        bind_rls_user(uid)
        before_progress = tasks_svc._import_progress(uid)

        res1 = mcp_tools.add_words(
            uid,
            language_code="fr",
            source_label="Discord",
            items=[
                {
                    "word": " se débrouiller ",
                    "part_of_speech": "v.pr.",
                    "meaning": "to manage / get by",
                    "example": "Je vais me débrouiller.",
                },
                {
                    "word": "SE DÉBROUILLER",
                    "meaning": "to manage / get by",
                    "example": "je vais me débrouiller.",
                },
                {
                    "word": "se débrouiller",
                    "meaning": "to figure things out",
                    "example": "Tu vas te débrouiller.",
                },
            ],
        )

        assert res1["language_code"] == "fr"
        assert res1["summary"] == {
            "created": 1,
            "definition_appended": 1,
            "already_exists": 1,
        }
        assert [r["status"] for r in res1["results"]] == [
            "created",
            "already_exists",
            "definition_appended",
        ]

        source = db.session.get(IntakeSource, res1["source_id"])
        assert source is not None
        assert source.source_type == "mcp"
        assert source.original_name == "Discord"
        assert source.status == "done"
        assert source.accepted_count == 1

        candidates = WordCandidate.query.filter_by(source_id=source.id).all()
        assert len(candidates) == 1
        assert candidates[0].status == "accepted"

        # Daily task card import progress reflects the newly created word.
        assert tasks_svc._import_progress(uid) == before_progress + 1
        card = tasks_svc.get_today_task_card(uid)
        import_item = next(i for i in card.items if i.slug == "import")
        assert import_item.progress == before_progress + 1

        # Same-batch duplicate definitions for an already-existing word must not both append.
        res2 = mcp_tools.add_words(
            uid,
            language_code="fr",
            items=[
                {"word": "se débrouiller", "meaning": "to cope", "example": "On se débrouille."},
                {"word": "SE DÉBROUILLER", "meaning": " TO COPE ", "example": "on se débrouille."},
            ],
        )
        assert res2["summary"] == {
            "created": 0,
            "definition_appended": 1,
            "already_exists": 1,
        }
        # Existing word case must not create WordCandidate rows or inflate accepted_count.
        assert WordCandidate.query.filter_by(source_id=res2["source_id"]).count() == 0
        assert tasks_svc._import_progress(uid) == before_progress + 1

        # append_definition_if_exists=False reports already_exists without adding definitions.
        res3 = mcp_tools.add_words(
            uid,
            language_code="fr",
            append_definition_if_exists=False,
            items=[{"word": "se débrouiller", "meaning": "another meaning"}],
        )
        assert res3["summary"] == {
            "created": 0,
            "definition_appended": 0,
            "already_exists": 1,
        }
        word = Word.query.filter_by(word="se débrouiller").one()
        assert len(word.definitions) == 3


def test_mcp_tools_search_words_escaping_and_limit_counts_words(app):
    from app.services import mcp_tools

    uid = provision_user(app, email="search@t.com", name="Searcher")
    with app.test_request_context():
        bind_rls_user(uid)
        mcp_tools.add_words(
            uid,
            language_code="en",
            items=[
                {"word": "100% legit", "meaning": "completely real", "example": "100% true"},
                {"word": "1000 legit", "meaning": "not a percent"},
                {"word": "foo_bar", "meaning": "underscore word"},
                {"word": "fooxbar", "meaning": "no underscore"},
                {"word": "multi", "meaning": "alpha one", "example": "alpha ex 1"},
                {"word": "multi", "meaning": "alpha two", "example": "alpha ex 2"},
                {"word": "other", "meaning": "alpha three"},
            ],
        )

        # Literal % and _ must be escaped in ilike.
        pct = mcp_tools.search_words(uid, query="100%")
        assert [w["word"] for w in pct["words"]] == ["100% legit"]

        und = mcp_tools.search_words(uid, query="foo_bar")
        assert [w["word"] for w in und["words"]] == ["foo_bar"]

        # Multi-definition matches must not cause limit to count definition rows instead of words.
        limited = mcp_tools.search_words(uid, query="alpha", limit=2)
        assert limited["count"] == 2
        assert {w["word"] for w in limited["words"]} == {"multi", "other"}

        # due_only excludes future words.
        other_word = Word.query.filter_by(word="other").one()
        other_word.due_date = utc_now() + timedelta(days=5)
        db.session.commit()
        due = mcp_tools.search_words(uid, query="alpha", due_only=True)
        assert [w["word"] for w in due["words"]] == ["multi"]


def test_mcp_tools_rls_third_layer_blocks_cross_user_service_call(app):
    """Binding RLS to User A blocks mcp_tools.search_words(user_id=B) at the DB layer."""
    from app.services import mcp_tools

    uid_a = provision_user(app, email="rls-svc-a@t.com", name="A")
    uid_b = provision_user(app, email="rls-svc-b@t.com", name="B")

    with app.test_request_context():
        bind_rls_user(uid_b)
        mcp_tools.add_words(
            uid_b,
            language_code="fr",
            items=[{"word": "secret", "meaning": "private to B"}],
        )

    with app.test_request_context():
        bind_rls_user(uid_a)
        res = mcp_tools.search_words(uid_b)
        assert res["count"] == 0
        assert res["words"] == []


def _mcp_headers(token: str, content_type: str = "application/json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": content_type,
    }


def test_mcp_http_disabled_auth_user_and_check_order(app, client, bypass_engine):
    from sqlalchemy import text

    token = "t" * 40
    uid = provision_user(app, email="Owner@Example.com", name="Owner")

    # 1. Disabled: both POST and GET return 404 (not Werkzeug HTML 405).
    app.config["MCP_API_TOKEN"] = None
    resp_post = client.post("/mcp", data="{}", content_type="application/json")
    assert resp_post.status_code == 404
    assert resp_post.get_json() == {"error": "not_found"}

    resp_get = client.get("/mcp")
    assert resp_get.status_code == 404
    assert resp_get.get_json() == {"error": "not_found"}

    # 2. Enabled, bad/missing auth -> 401 with WWW-Authenticate: Bearer (even on GET).
    app.config["MCP_API_TOKEN"] = token
    app.config["MCP_USER_ID"] = None
    app.config["MCP_USER_EMAIL"] = "owner@example.com"

    for headers in [
        {},
        {"Authorization": f"Token {token}"},
        {"Authorization": f"Bearer {'x' * 40}"},
        {"Authorization": "Bearer " + "é" * 40},
    ]:
        r = client.post("/mcp", data="{}", content_type="application/json", headers=headers)
        assert r.status_code == 401
        assert r.headers.get("WWW-Authenticate") == "Bearer"
        assert r.get_json() == {"error": "unauthorized"}

    # Configured token containing non-ASCII also compares cleanly without TypeError.
    non_ascii_token = "t" * 35 + "café!"
    app.config["MCP_API_TOKEN"] = non_ascii_token
    r_non_ascii_bad = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers("x" * 40),
    )
    assert r_non_ascii_bad.status_code == 401
    r_non_ascii_ok = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers(non_ascii_token),
    )
    assert r_non_ascii_ok.status_code == 200
    app.config["MCP_API_TOKEN"] = token

    r_get_unauth = client.get("/mcp")
    assert r_get_unauth.status_code == 401
    assert r_get_unauth.headers.get("WWW-Authenticate") == "Bearer"

    # 3. Target user unavailable -> 503.
    app.config["MCP_USER_EMAIL"] = None
    app.config["MCP_USER_ID"] = None
    r_no_user = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers(token),
    )
    assert r_no_user.status_code == 503
    assert r_no_user.get_json() == {"error": "mcp_user_unavailable"}

    app.config["MCP_USER_ID"] = "not-an-int"
    r_bad_id = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers(token),
    )
    assert r_bad_id.status_code == 503

    app.config["MCP_USER_ID"] = "999999"
    r_missing_id = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers(token),
    )
    assert r_missing_id.status_code == 503
    assert r_missing_id.get_json() == {"error": "mcp_user_unavailable"}

    # Inactive user -> 503.
    app.config["MCP_USER_ID"] = str(uid)
    with bypass_engine.begin() as conn:
        conn.execute(text("UPDATE users SET is_active = false WHERE id = :u"), {"u": uid})
    r_inactive = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers(token),
    )
    assert r_inactive.status_code == 503

    with bypass_engine.begin() as conn:
        conn.execute(text("UPDATE users SET is_active = true WHERE id = :u"), {"u": uid})

    # 4. GET /mcp after auth + user -> 405 with Allow: POST.
    r_get_auth = client.get("/mcp", headers={"Authorization": f"Bearer {token}"})
    assert r_get_auth.status_code == 405
    assert r_get_auth.headers.get("Allow") == "POST"

    # 5. Non-JSON Content-Type -> 415.
    r_ct = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
        headers=_mcp_headers(token, content_type="text/plain"),
    )
    assert r_ct.status_code == 415

    # 6. Payload > 256 KB -> 413 (both with Content-Length and chunked bounded read).
    big_body = b"x" * (262_144 + 1)
    r_big = client.post("/mcp", data=big_body, headers=_mcp_headers(token))
    assert r_big.status_code == 413

    from io import BytesIO

    class CountingStream:
        def __init__(self, payload: bytes):
            self._buf = BytesIO(payload)
            self.bytes_read = 0

        def read(self, size: int = -1) -> bytes:
            chunk = self._buf.read(size)
            self.bytes_read += len(chunk)
            return chunk

    # 1 MB chunked payload must stop reading at MAX_BODY_BYTES + 1 (not buffer the whole body).
    stream = CountingStream(b"x" * (1024 * 1024))
    r_chunked_big = client.post(
        "/mcp",
        headers=_mcp_headers(token),
        environ_overrides={
            "CONTENT_LENGTH": "",
            "wsgi.input": stream,
            "wsgi.input_terminated": True,
            "HTTP_TRANSFER_ENCODING": "chunked",
        },
    )
    assert r_chunked_big.status_code == 413
    assert stream.bytes_read <= 262_145

    # 7. Malformed JSON & deeply nested JSON -> 400 with JSON-RPC -32700 (not HTML 400/500).
    r_bad_json = client.post(
        "/mcp",
        data=b"{bad",
        headers=_mcp_headers(token, content_type="application/json; charset=utf-8"),
    )
    assert r_bad_json.status_code == 400
    assert r_bad_json.get_json()["error"]["code"] == -32700

    deep_json = b"[" * 100_000 + b"]" * 100_000
    r_deep_json = client.post(
        "/mcp",
        data=deep_json,
        headers=_mcp_headers(token),
    )
    assert r_deep_json.status_code == 400
    assert r_deep_json.get_json()["error"]["code"] == -32700

    # 8. Tool argument named user_id must return HTTP 200 / -32602 (not HTTP 500 / -32603).
    r_uid_arg = client.post(
        "/mcp",
        data='{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"search_words","arguments":{"user_id":2}}}',
        headers=_mcp_headers(token),
    )
    assert r_uid_arg.status_code == 200
    assert r_uid_arg.get_json()["error"]["code"] == -32602


def test_mcp_csrf_exemption_with_csrf_enabled(app):
    """TestingConfig disables CSRF; verify non-exempt POST fails while /mcp succeeds."""
    token = "c" * 40
    uid = provision_user(app, email="csrf@t.com", name="CSRF")
    app.config["WTF_CSRF_ENABLED"] = True
    app.config["MCP_API_TOKEN"] = token
    app.config["MCP_USER_ID"] = str(uid)

    with app.test_client() as csrf_client:
        # Proof that CSRF protection is actually active on this app.
        non_exempt = csrf_client.post(
            "/login",
            data={"email": "csrf@t.com", "password": "pw12345678"},
        )
        assert non_exempt.status_code == 400

        # /mcp is exempt and succeeds without a CSRF token.
        resp = csrf_client.post(
            "/mcp",
            data='{"jsonrpc":"2.0","id":1,"method":"ping"}',
            headers=_mcp_headers(token),
        )
        assert resp.status_code == 200
        assert resp.get_json() == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_mcp_tools_add_words_handles_concurrent_integrity_error_race(app, bypass_engine):
    """Exercise the IntegrityError re-query fallback when a concurrent insert wins."""
    from sqlalchemy import event, text
    from app.services import mcp_tools

    uid = provision_user(app, email="race@t.com", name="Racer")
    with app.test_request_context():
        bind_rls_user(uid)
        wl = words_svc.get_or_create_language_list(uid, "fr")
        injected = {"done": False, "word_id": None}

        def inject_concurrent_word(session, flush_context, instances):
            if injected["done"]:
                return
            if any(
                isinstance(obj, Word) and obj.word == "raceword"
                for obj in session.new
            ):
                injected["done"] = True
                with bypass_engine.begin() as conn:
                    wid = conn.execute(
                        text(
                            "INSERT INTO words(list_id, word, marked, due_date, "
                            "interval, ease, reps, lapses) "
                            "VALUES (:lid, 'raceword', false, now(), 1, 2.5, 0, 0) "
                            "RETURNING id"
                        ),
                        {"lid": wl.id},
                    ).scalar_one()
                    conn.execute(
                        text(
                            "INSERT INTO definitions(word_id, meaning) "
                            "VALUES (:wid, 'concurrent meaning')"
                        ),
                        {"wid": wid},
                    )
                    injected["word_id"] = wid

        event.listen(db.session, "before_flush", inject_concurrent_word)
        try:
            res = mcp_tools.add_words(
                uid,
                language_code="fr",
                items=[{"word": "raceword", "meaning": "our meaning"}],
            )
        finally:
            event.remove(db.session, "before_flush", inject_concurrent_word)

        assert injected["done"] is True
        assert res["summary"] == {
            "created": 0,
            "definition_appended": 1,
            "already_exists": 0,
        }
        assert res["results"][0]["status"] == "definition_appended"
        assert res["results"][0]["word_id"] == injected["word_id"]
        assert WordCandidate.query.filter_by(source_id=res["source_id"]).count() == 0

        word = db.session.get(Word, injected["word_id"])
        assert word is not None
        assert {d.meaning for d in word.definitions} == {
            "concurrent meaning",
            "our meaning",
        }


def test_mcp_http_end_to_end_and_rls_isolation(app, client, bypass_engine):
    import json
    from sqlalchemy import text

    token = "e" * 40
    uid_a = provision_user(app, email="user-a@t.com", name="User A")
    uid_b = provision_user(app, email="user-b@t.com", name="User B")

    # Seed User B with a word via service + RLS.
    with app.test_request_context():
        from app.services import mcp_tools

        bind_rls_user(uid_b)
        b_res = mcp_tools.add_words(
            uid_b,
            language_code="fr",
            items=[{"word": "secret", "meaning": "private to B", "example": "B only"}],
        )
        b_word_id = b_res["results"][0]["word_id"]

    # Configure MCP for User A by email (case-insensitive).
    app.config["MCP_API_TOKEN"] = token
    app.config["MCP_USER_ID"] = None
    app.config["MCP_USER_EMAIL"] = "USER-A@T.COM"

    def rpc(payload: dict):
        return client.post(
            "/mcp",
            data=json.dumps(payload),
            headers=_mcp_headers(token),
        )

    # initialize + notifications/initialized
    r_init = rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r_init.status_code == 200
    assert r_init.get_json()["result"]["protocolVersion"] == "2025-03-26"

    r_notif = rpc({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r_notif.status_code == 202
    assert r_notif.data == b""

    # get_profile returns User A
    r_prof = rpc({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "get_profile", "arguments": {}},
    })
    assert r_prof.status_code == 200
    prof_result = r_prof.get_json()["result"]
    assert prof_result["isError"] is False
    assert prof_result["structuredContent"]["user_id"] == uid_a
    assert prof_result["structuredContent"]["display_name"] == "User A"

    # search_words cannot see User B's word
    r_search_empty = rpc({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "search_words", "arguments": {"query": "secret"}},
    })
    assert r_search_empty.status_code == 200
    assert r_search_empty.get_json()["result"]["structuredContent"] == {
        "count": 0,
        "words": [],
    }

    # add_words creates User A's own "secret" without touching User B's rows
    r_add = rpc({
        "jsonrpc": "2.0",
        "id": 4,
        "method": "tools/call",
        "params": {
            "name": "add_words",
            "arguments": {
                "language_code": "fr",
                "items": [{"word": "secret", "meaning": "A meaning"}],
            },
        },
    })
    assert r_add.status_code == 200
    add_res = r_add.get_json()["result"]
    assert add_res["isError"] is False
    assert add_res["structuredContent"]["summary"]["created"] == 1
    assert add_res["structuredContent"]["results"][0]["word_id"] != b_word_id

    # Verify User B's rows are untouched
    with bypass_engine.connect() as conn:
        b_defs = conn.execute(
            text("SELECT meaning, example FROM definitions WHERE word_id = :wid"),
            {"wid": b_word_id},
        ).fetchall()
    assert b_defs == [("private to B", "B only")]

    # search_words for User A now returns only User A's word
    r_search_a = rpc({
        "jsonrpc": "2.0",
        "id": 5,
        "method": "tools/call",
        "params": {"name": "search_words", "arguments": {"query": "secret"}},
    })
    assert r_search_a.status_code == 200
    found = r_search_a.get_json()["result"]["structuredContent"]
    assert found["count"] == 1
    assert found["words"][0]["definitions"][0]["meaning"] == "A meaning"

    # Domain error returns HTTP 200 with isError: true
    r_err = rpc({
        "jsonrpc": "2.0",
        "id": 6,
        "method": "tools/call",
        "params": {
            "name": "add_words",
            "arguments": {"language_code": "xx", "items": [{"word": "a", "meaning": "b"}]},
        },
    })
    assert r_err.status_code == 200
    assert r_err.get_json()["result"]["isError"] is True
