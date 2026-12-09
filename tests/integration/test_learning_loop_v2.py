"""学习闭环 v2：首页动力条、复习卡间隔预告/原句出处、每日目标、阅读器立即学习。"""
import re
from contextlib import contextmanager

from flask import g
from sqlalchemy import text

from app.extensions import db
from app.services import srs
from app.services.reading import service as reading_svc
from app.services.reading.dictionary import DictionaryResult
from tests.helpers import (login, make_review_log, provision_user,
                           review_attempt_version)

PW = "pw12345678"
DOC_TEXT = "First sentence. The cat purrs softly by the window. Last sentence."


class StubDictionary:
    def lookup(self, language_code, term):
        normalized = term.strip().lower()
        return DictionaryResult(
            term=term, normalized_term=normalized, language_code=language_code,
            part_of_speech="noun", meanings=[f"meaning for {normalized}"],
            examples=[], source="stub", confidence=0.9, found=True,
        )


@contextmanager
def _rls_context(app, user_id):
    with app.test_request_context("/"):
        g.rls_uid = user_id
        try:
            yield
        finally:
            db.session.remove()


def _csrf(client, path="/"):
    return re.search(r'name="csrf_token"[^>]*value="([^"]+)"',
                     client.get(path).get_data(as_text=True)).group(1)


def _switch_lang(client, code):
    client.post("/language/switch",
                data={"language_code": code, "csrf_token": _csrf(client)})


def _add_word(client, language_code, word, meaning="m"):
    return client.post("/words/add", json={
        "language_code": language_code, "word": word,
        "definitions": [{"meaning": meaning}],
    })


def _word_id(bypass_engine, word):
    with bypass_engine.connect() as c:
        return c.execute(text("SELECT id FROM words WHERE word=:w"),
                         {"w": word}).scalar_one()


def _learner(app, client, email, lang="en"):
    uid = provision_user(app, email, PW)
    login(client, email, PW)
    _switch_lang(client, lang)
    return uid


def _strip(body):
    m = re.search(r'<div class="momentum-strip.*?</div>', body, re.S)
    assert m, "home should render the momentum strip"
    return m.group(0)


# ---- 首页动力条 ----

def test_home_strip_shows_own_progress_not_other_users(app, client, bypass_engine):
    uid_a = provision_user(app, "strip-a@t.com", PW)
    with bypass_engine.begin() as c:
        list_id = c.execute(text(
            "INSERT INTO word_lists(user_id,name,language_code,created_at) "
            "VALUES (:u,'L','en',now()) RETURNING id"), {"u": uid_a}).scalar()
        wid = c.execute(text(
            "INSERT INTO words(list_id,word,marked,due_date,interval,ease,reps,lapses) "
            "VALUES (:l,'busy',false,now(),1,2.5,0,0) RETURNING id"), {"l": list_id}).scalar()
    for _ in range(5):
        make_review_log(bypass_engine, uid_a, wid)

    _learner(app, client, "strip-b@t.com")
    strip = _strip(client.get("/").get_data(as_text=True))

    assert 'aria-valuenow="0"' in strip          # B 自己的今日进度
    assert 'aria-valuenow="5"' not in strip      # 不泄露 A 的进度
    assert "task-card" not in strip              # 仍然不是任务卡


def test_streak_counts_consecutive_local_days(app, client, bypass_engine):
    uid = _learner(app, client, "streak@t.com")
    _add_word(client, "en", "habit")
    wid = _word_id(bypass_engine, "habit")
    with bypass_engine.begin() as c:
        for days_ago in (0, 1, 2, 5):
            c.execute(text(
                "INSERT INTO review_logs(word_id,user_id,ts,grade,source,interval_after) "
                "VALUES (:w,:u,(now() AT TIME ZONE 'UTC') - make_interval(days => :d),"
                "4,'review',1)"), {"w": wid, "u": uid, "d": days_ago})

    strip = _strip(client.get("/").get_data(as_text=True))
    assert re.search(r"🔥</span>\s*<strong>3</strong>", strip)


def test_grade_buttons_preview_next_interval(app, client, bypass_engine):
    _learner(app, client, "preview@t.com")
    _add_word(client, "en", "fresh")

    body = client.get("/").get_data(as_text=True)
    labels = re.findall(r'<small class="srs-interval">([^<]+)</small>', body)
    assert labels == ["10分钟", "1天", f"{srs.EASY_FIRST_INTERVAL}天"]
    assert "review-reveal-btn" in body
    assert "data-review-key=\"3\"" in body


def test_grading_updates_strip_and_done_card_suggests_next_steps(app, client, bypass_engine):
    _learner(app, client, "done@t.com")
    _add_word(client, "en", "only")
    wid = _word_id(bypass_engine, "only")

    resp = client.post(f"/review/{wid}/grade", data={
        "button": "easy",
        "expected_due_at": review_attempt_version(bypass_engine, wid),
    })
    body = resp.get_data(as_text=True)

    assert resp.status_code == 200
    assert 'aria-valuenow="1"' in _strip(body)
    assert "今日复习完成" in body
    assert 'href="/reading"' in body and 'href="/practice"' in body
    assert f"下一个词约 {srs.EASY_FIRST_INTERVAL}天后到期" in body
    assert "开始复习" not in body


# ---- 每日目标 ----

def test_daily_goal_setting_round_trip_and_validation(app, client, bypass_engine):
    uid = _learner(app, client, "goal@t.com")
    csrf = _csrf(client, "/settings")

    ok = client.post("/settings", data={
        "csrf_token": csrf, "languages": ["en"], "feedback_language": "zh",
        "daily_goal": "25",
    })
    assert ok.status_code == 302
    assert "/ 25" in _strip(client.get("/").get_data(as_text=True))

    for bad in ("0", "501", "abc"):
        client.post("/settings", data={
            "csrf_token": csrf, "languages": ["en"], "feedback_language": "zh",
            "daily_goal": bad,
        })
        with bypass_engine.connect() as c:
            cfg = c.execute(text(
                "SELECT daily_task_config FROM user_settings WHERE user_id=:u"),
                {"u": uid}).scalar_one()
        assert cfg["review"] == 25


# ---- 阅读器立即学习 ----

def _doc_and_lookup(app, uid, term="cat"):
    with _rls_context(app, uid):
        doc = reading_svc.create_document(
            uid, language_code="en", title="Cat Story", source_filename="cat.pdf",
            content_text=DOC_TEXT, content_hash=f"hash-{uid}", page_count=1)
        start = DOC_TEXT.index(term)
        lookup = reading_svc.lookup_term(uid, doc.id, term, start, start + len(term),
                                         dictionary=StubDictionary())
        return doc.id, lookup.id


def test_learn_now_creates_due_word_with_source_sentence(app, client, bypass_engine):
    uid = _learner(app, client, "learn@t.com")
    _, lookup_id = _doc_and_lookup(app, uid)

    resp = client.post(f"/reading/lookups/{lookup_id}/learn",
                       data={"csrf_token": _csrf(client)},
                       headers={"X-Requested-With": "XMLHttpRequest"})
    data = resp.get_json()
    assert resp.status_code == 200
    assert data["ok"] is True and data["state"] == "learned"

    with bypass_engine.connect() as c:
        row = c.execute(text(
            "SELECT w.id, w.due_date <= now() AS due, d.meaning, d.example "
            "FROM words w JOIN definitions d ON d.word_id = w.id WHERE w.word='cat'"
        )).one()
        cand = c.execute(text(
            "SELECT status, word_id FROM word_candidates WHERE user_id=:u"),
            {"u": uid}).one()
    assert row.due
    assert row.meaning == "meaning for cat"
    assert row.example == "The cat purrs softly by the window."
    assert cand.status == "accepted" and cand.word_id == row.id

    # 立刻出现在首页复习卡，并带阅读出处。
    home = client.get("/").get_data(as_text=True)
    assert ">cat</p>" in home
    assert "出自《Cat Story》" in home

    again = client.post(f"/reading/lookups/{lookup_id}/learn",
                        data={"csrf_token": _csrf(client)},
                        headers={"X-Requested-With": "XMLHttpRequest"}).get_json()
    assert again["ok"] is False and again["state"] == "existing-word"
    with bypass_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM words")).scalar_one() == 1


class MissDictionary:
    def lookup(self, language_code, term):
        return DictionaryResult(
            term=term, normalized_term=term.strip().lower(), language_code=language_code,
            part_of_speech=None, meanings=[], examples=[], source="stub",
            confidence=0.0, found=False,
        )


def test_dictionary_miss_word_does_not_render_none_on_card(app, client, bypass_engine):
    uid = _learner(app, client, "miss@t.com")
    with _rls_context(app, uid):
        doc = reading_svc.create_document(
            uid, language_code="en", title="Miss", source_filename="miss.pdf",
            content_text=DOC_TEXT, content_hash="hash-miss", page_count=1)
        start = DOC_TEXT.index("purrs")
        lookup_id = reading_svc.lookup_term(uid, doc.id, "purrs", start, start + 5,
                                            dictionary=MissDictionary()).id
    client.post(f"/reading/lookups/{lookup_id}/learn",
                data={"csrf_token": _csrf(client)},
                headers={"X-Requested-With": "XMLHttpRequest"})

    home = client.get("/").get_data(as_text=True)
    assert ">purrs</p>" in home
    assert "None" not in home
    assert "The cat purrs softly by the window." in home


def test_learn_now_is_owner_only(app, client, bypass_engine):
    owner = provision_user(app, "owner@t.com", PW)
    _, lookup_id = _doc_and_lookup(app, owner)

    _learner(app, client, "intruder@t.com")
    resp = client.post(f"/reading/lookups/{lookup_id}/learn",
                       data={"csrf_token": _csrf(client)},
                       headers={"X-Requested-With": "XMLHttpRequest"})
    assert resp.status_code == 404
    with bypass_engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM words")).scalar_one() == 0


def test_lookup_card_offers_learn_now_and_shadowing(app, client, bypass_engine):
    uid = _learner(app, client, "card@t.com")
    doc_id, _ = _doc_and_lookup(app, uid)
    start = DOC_TEXT.index("window")
    body = client.post(f"/reading/{doc_id}/lookup", data={
        "csrf_token": _csrf(client), "term": "window",
        "selection_start": start, "selection_end": start + len("window"),
    }).get_data(as_text=True)
    assert "data-learn-lookup-id" in body
    assert 'data-shadow="record"' in body
    assert "立即学习" in body


def test_stats_page_shows_streak_and_retention(app, client, bypass_engine):
    _learner(app, client, "stats@t.com")
    body = client.get("/stats").get_data(as_text=True)
    assert "连续复习天数" in body
    assert "近 30 天记住率" in body
