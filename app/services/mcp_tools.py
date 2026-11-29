"""Domain logic for the experimental single-user MCP tools.

All functions take ``user_id: int`` explicitly (second defense layer) and
never read ``flask.request`` or ``flask_login.current_user``.
"""
from __future__ import annotations

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.intake import IntakeSource, WordCandidate
from app.models.user import User
from app.models.word import Definition, Word, WordList
from app.services import words as words_svc
from app.services.languages import AI_LANGUAGE_NAMES, KNOWN_LANGUAGE_NAMES
from app.services.timeutil import utc_now

MAX_ADD_WORDS_ITEMS = 20
MAX_WORD_LEN = 200
MAX_MEANING_LEN = 2000
MAX_POS_LEN = 50
MAX_EXAMPLE_LEN = 2000
MAX_NOTE_LEN = 2000
MAX_SOURCE_LABEL_LEN = 200


class MCPToolError(ValueError):
    """Domain or input validation error surfaced as an MCP tool error."""


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _def_identity(meaning: str | None, example: str | None) -> tuple[str, str]:
    return (
        (meaning or "").strip().lower(),
        (example or "").strip().lower(),
    )


def _validate_optional_str(
    value: object, field_name: str, max_len: int
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise MCPToolError(f"{field_name} must be a string.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise MCPToolError(f"{field_name} must be at most {max_len} characters.")
    return cleaned


def _validate_required_str(
    value: object, field_name: str, max_len: int
) -> str:
    if not isinstance(value, str):
        raise MCPToolError(f"{field_name} is required and must be a string.")
    cleaned = value.strip()
    if not cleaned:
        raise MCPToolError(f"{field_name} must not be empty.")
    if len(cleaned) > max_len:
        raise MCPToolError(f"{field_name} must be at most {max_len} characters.")
    return cleaned


def get_profile(user_id: int) -> dict:
    """Return the user's language preferences, timezone, and supported languages."""
    user = db.session.get(User, int(user_id))
    if user is None:
        raise MCPToolError("User not found.")
    return {
        "user_id": user.id,
        "display_name": user.display_name,
        "timezone": words_svc.get_timezone(user.id),
        "current_language": words_svc.get_current_language(user.id),
        "learning_languages": words_svc.get_learning_languages(user.id),
        "feedback_language": words_svc.get_feedback_language(user.id),
        "supported_languages": list(AI_LANGUAGE_NAMES.keys()),
    }


def search_words(
    user_id: int,
    *,
    query: str | None = None,
    language_code: str | None = None,
    due_only: bool = False,
    limit: int = 20,
) -> dict:
    """Search the user's vocabulary by substring, language, and due status."""
    cleaned_query: str | None = None
    if query is not None:
        if not isinstance(query, str):
            raise MCPToolError("query must be a string.")
        cleaned_query = query.strip() or None

    cleaned_lang: str | None = None
    if language_code is not None:
        if not isinstance(language_code, str):
            raise MCPToolError("language_code must be a string.")
        cleaned_lang = language_code.strip()
        if cleaned_lang not in KNOWN_LANGUAGE_NAMES:
            raise MCPToolError(f"Unsupported language_code: {language_code!r}.")

    if not isinstance(due_only, bool):
        raise MCPToolError("due_only must be a boolean.")

    if isinstance(limit, bool) or not isinstance(limit, int):
        raise MCPToolError("limit must be an integer.")
    clamped_limit = max(1, min(50, limit))

    q = (
        Word.query.join(WordList, Word.list_id == WordList.id)
        .options(
            joinedload(Word.word_list),
            selectinload(Word.definitions),
        )
        .filter(WordList.user_id == int(user_id))
    )

    if cleaned_lang is not None:
        q = q.filter(WordList.language_code == cleaned_lang)

    if due_only:
        q = q.filter(Word.due_date <= utc_now())

    if cleaned_query is not None:
        pattern = f"%{_escape_like(cleaned_query)}%"
        q = q.filter(
            or_(
                Word.word.ilike(pattern, escape="\\"),
                Word.definitions.any(
                    or_(
                        Definition.meaning.ilike(pattern, escape="\\"),
                        Definition.example.ilike(pattern, escape="\\"),
                    )
                ),
            )
        )

    rows = q.order_by(Word.id.desc()).limit(clamped_limit).all()

    words_out = [
        {
            "word_id": w.id,
            "word": w.word,
            "language_code": w.word_list.language_code,
            "marked": bool(w.marked),
            "due_date": (
                w.due_date.isoformat(timespec="seconds")
                if w.due_date is not None
                else None
            ),
            "reps": w.reps,
            "lapses": w.lapses,
            "definitions": [
                {
                    "id": d.id,
                    "part_of_speech": d.part_of_speech,
                    "meaning": d.meaning,
                    "example": d.example,
                    "note": d.note,
                }
                for d in sorted(w.definitions, key=lambda item: item.id)
            ],
        }
        for w in rows
    ]
    return {"count": len(words_out), "words": words_out}


def add_words(
    user_id: int,
    *,
    language_code: str,
    items: list[dict],
    append_definition_if_exists: bool = True,
    source_label: str = "MCP",
) -> dict:
    """Validate and add vocabulary items through the IntakeSource + Word path."""
    if not isinstance(language_code, str) or language_code.strip() not in AI_LANGUAGE_NAMES:
        raise MCPToolError(f"Unsupported language_code: {language_code!r}.")
    cleaned_lang = language_code.strip()

    if not isinstance(append_definition_if_exists, bool):
        raise MCPToolError("append_definition_if_exists must be a boolean.")

    if source_label is None:
        cleaned_label = "MCP"
    elif not isinstance(source_label, str):
        raise MCPToolError("source_label must be a string.")
    else:
        cleaned_label = source_label.strip() or "MCP"
        if len(cleaned_label) > MAX_SOURCE_LABEL_LEN:
            raise MCPToolError(
                f"source_label must be at most {MAX_SOURCE_LABEL_LEN} characters."
            )

    if not isinstance(items, list) or not (1 <= len(items) <= MAX_ADD_WORDS_ITEMS):
        raise MCPToolError(
            f"items must be a list of 1 to {MAX_ADD_WORDS_ITEMS} objects."
        )

    normalized_items: list[dict[str, str | None]] = []
    for idx, raw_item in enumerate(items):
        if not isinstance(raw_item, dict):
            raise MCPToolError(f"items[{idx}] must be an object.")
        normalized_items.append(
            {
                "word": _validate_required_str(
                    raw_item.get("word"), f"items[{idx}].word", MAX_WORD_LEN
                ),
                "meaning": _validate_required_str(
                    raw_item.get("meaning"), f"items[{idx}].meaning", MAX_MEANING_LEN
                ),
                "part_of_speech": _validate_optional_str(
                    raw_item.get("part_of_speech"),
                    f"items[{idx}].part_of_speech",
                    MAX_POS_LEN,
                ),
                "example": _validate_optional_str(
                    raw_item.get("example"), f"items[{idx}].example", MAX_EXAMPLE_LEN
                ),
                "note": _validate_optional_str(
                    raw_item.get("note"), f"items[{idx}].note", MAX_NOTE_LEN
                ),
            }
        )

    uid = int(user_id)
    # Called after validation and before adding anything else to db.session
    # because get_or_create_language_list commits on its own.
    wl = words_svc.get_or_create_language_list(uid, cleaned_lang)

    source = IntakeSource(
        user_id=uid,
        source_type="mcp",
        language_code=cleaned_lang,
        word_list_id=wl.id,
        original_name=cleaned_label,
        status="done",
        total_segments=len(normalized_items),
        total_candidates=len(normalized_items),
        accepted_count=0,
        completed_at=utc_now(),
    )
    db.session.add(source)
    db.session.flush()

    summary = {
        "created": 0,
        "definition_appended": 0,
        "already_exists": 0,
    }
    results: list[dict] = []
    seen_defs: set[tuple[int, str, str]] = set()

    for item in normalized_items:
        display_word = item["word"]
        assert display_word is not None
        identity = words_svc.normalize_word_identity(display_word)

        existing = (
            Word.query.options(selectinload(Word.definitions))
            .filter(
                Word.list_id == wl.id,
                func.lower(func.btrim(Word.word)) == identity,
            )
            .first()
        )

        if existing is None:
            try:
                with db.session.begin_nested():
                    word = Word(
                        list_id=wl.id,
                        word=display_word,
                        due_date=utc_now(),
                        interval=1,
                        ease=2.5,
                        reps=0,
                        lapses=0,
                    )
                    db.session.add(word)
                    db.session.flush()

                    defn = Definition(
                        word_id=word.id,
                        part_of_speech=item["part_of_speech"],
                        meaning=item["meaning"],
                        example=item["example"],
                        note=item["note"],
                    )
                    word.definitions.append(defn)

                    cand = WordCandidate(
                        source_id=source.id,
                        user_id=uid,
                        word=display_word,
                        part_of_speech=item["part_of_speech"],
                        meaning=item["meaning"],
                        example=item["example"],
                        note=item["note"],
                        status="accepted",
                        word_id=word.id,
                    )
                    db.session.add(cand)
                    db.session.flush()
            except IntegrityError:
                existing = (
                    Word.query.options(selectinload(Word.definitions))
                    .filter(
                        Word.list_id == wl.id,
                        func.lower(func.btrim(Word.word)) == identity,
                    )
                    .first()
                )
                if existing is None:
                    raise
            else:
                source.accepted_count += 1
                m_norm, e_norm = _def_identity(item["meaning"], item["example"])
                seen_defs.add((word.id, m_norm, e_norm))
                summary["created"] += 1
                results.append(
                    {
                        "word": display_word,
                        "status": "created",
                        "word_id": word.id,
                        "definition_id": defn.id,
                    }
                )
                continue

        # Case B: Existing word (either found initially or after IntegrityError race).
        # Do not create a WordCandidate here.
        if not append_definition_if_exists:
            summary["already_exists"] += 1
            results.append(
                {
                    "word": display_word,
                    "status": "already_exists",
                    "word_id": existing.id,
                }
            )
            continue

        m_norm, e_norm = _def_identity(item["meaning"], item["example"])
        is_duplicate = (existing.id, m_norm, e_norm) in seen_defs or any(
            _def_identity(d.meaning, d.example) == (m_norm, e_norm)
            for d in existing.definitions
        )
        if is_duplicate:
            summary["already_exists"] += 1
            results.append(
                {
                    "word": display_word,
                    "status": "already_exists",
                    "word_id": existing.id,
                }
            )
        else:
            defn = Definition(
                word_id=existing.id,
                part_of_speech=item["part_of_speech"],
                meaning=item["meaning"],
                example=item["example"],
                note=item["note"],
            )
            existing.definitions.append(defn)
            db.session.flush()
            seen_defs.add((existing.id, m_norm, e_norm))
            summary["definition_appended"] += 1
            results.append(
                {
                    "word": display_word,
                    "status": "definition_appended",
                    "word_id": existing.id,
                    "definition_id": defn.id,
                }
            )

    db.session.commit()
    return {
        "source_id": source.id,
        "language_code": cleaned_lang,
        "summary": summary,
        "results": results,
    }
