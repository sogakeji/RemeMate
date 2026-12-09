"""复习卡渲染上下文：首页、/review、评分后的 HTMX 片段共用一份。

把「按钮间隔预告 / 阅读原句出处 / 动力条」集中在这里，
避免三个路由各拼一遍、彼此漂移。
"""
from __future__ import annotations

from app.i18n import get_ui_locale
from app.services import momentum as momentum_svc
from app.services import srs
from app.services import words as words_svc


def card_context(user_id: int, word, language_code: str | None) -> dict:
    locale = "zh" if get_ui_locale().startswith("zh") else "en"
    ctx: dict = {
        "interval_labels": None,
        "reading_source": None,
        "momentum": momentum_svc.get_momentum(user_id, language_code),
        "next_due_label": None,
    }
    if word is not None:
        ctx["interval_labels"] = {
            button: srs.humanize_interval(delta, locale)
            for button, delta in srs.preview(word).items()
        }
        source = words_svc.get_reading_sources_for_words(user_id, [word.id]).get(word.id)
        if source and source.get("source_example"):
            examples = {(d.example or "").strip() for d in word.definitions}
            # 释义里已经存了同一句原句时不再重复展示，只补出处标题。
            source = dict(source, duplicate=source["source_example"].strip() in examples)
        ctx["reading_source"] = source
    else:
        ctx["next_due_label"] = momentum_svc.humanize_until(
            ctx["momentum"].next_due_at, locale=locale)
    return ctx
