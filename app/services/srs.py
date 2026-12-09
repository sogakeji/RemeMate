"""SM-2 间隔重复调度（产品心脏）。

三按钮 → SM-2 质量分映射（见 docs/arch/v0.1-direction-and-constraints.md §3.6）：
- 没记住 forgot → q=2（视为 lapse）
- 有点模糊 fuzzy → q=3（通过偏难）
- 秒记起   easy  → q=5（通过容易）

FSRS 字段（stability/difficulty）P1 留空，P2 切换时本映射改 FSRS 评分。
"""
from datetime import datetime, timedelta

from app.services.timeutil import utc_now

EASE_FLOOR = 1.3
BUTTON_TO_QUALITY = {"forgot": 2, "fuzzy": 3, "easy": 5}

# lapse 后不复位到 now（否则 `due_date=now` + /review limit=1 会让同一张牌立刻再现，
# 形成「死循环感」——review 2026-06-23 M8）。给一个最小区间把它从「即时到期」
# 队列队首移开，让本轮先转去复习其他到期词，稍后再回到这张 lapse 牌。
LAPSE_MIN_DELAY = timedelta(minutes=10)

# 「秒记起」毕业奖励：标准 SM-2 前两次通过固定 1 天 / 6 天，与按哪个按钮无关，
# 导致从阅读里收进来的熟词也要明天、6 天后各刷一遍。easy 直接跳到更长的毕业区间；
# 第三次起仍按 interval × ease 增长（easy 本身已抬高 ease）。
EASY_FIRST_INTERVAL = 4
EASY_SECOND_INTERVAL = 10


def quality_from_button(button: str) -> int:
    try:
        return BUTTON_TO_QUALITY[button]
    except KeyError:
        raise ValueError(f"未知复习按钮：{button!r}")


def _next_ease(ease: float, quality: int) -> float:
    # 标准 SM-2：EF' = EF + (0.1 - (5-q)*(0.08 + (5-q)*0.02))，下限 1.3
    delta = 0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02)
    return max(EASE_FLOOR, ease + delta)


def grade(word, quality: int, now: datetime | None = None):
    """按质量分更新 word 的 SM-2 字段（原地修改，不 commit）。返回 word。"""
    now = now or utc_now()
    word.ease = _next_ease(word.ease, quality)  # ease 每次都更新（含 lapse）

    if quality < 3:
        # lapse：重置，给最小区间推迟（见 LAPSE_MIN_DELAY），避免立即再现死循环。
        word.reps = 0
        word.interval = 1
        word.lapses = (word.lapses or 0) + 1
        word.due_date = now + LAPSE_MIN_DELAY
    else:
        word.interval = _pass_interval(word.reps, word.interval, word.ease, quality)
        word.reps += 1
        word.due_date = now + timedelta(days=word.interval)

    word.last_review = now
    return word


def _pass_interval(reps: int, interval: int, ease: float, quality: int) -> int:
    """通过（quality >= 3）后的新区间（天）。ease 须为本次更新后的值。"""
    if reps == 0:
        return EASY_FIRST_INTERVAL if quality >= 5 else 1
    if reps == 1:
        return EASY_SECOND_INTERVAL if quality >= 5 else 6
    return max(1, round(interval * ease))


def preview(word) -> dict[str, timedelta]:
    """不修改 word，返回三个按钮各自的下次到期间隔，供按钮上预告。"""
    out = {}
    for button, quality in BUTTON_TO_QUALITY.items():
        if quality < 3:
            out[button] = LAPSE_MIN_DELAY
            continue
        ease = _next_ease(word.ease, quality)
        days = _pass_interval(word.reps or 0, word.interval or 1, ease, quality)
        out[button] = timedelta(days=days)
    return out


def humanize_interval(delta: timedelta, locale: str = "zh") -> str:
    """把间隔压成按钮角标：10分 / 1天 / 3周 / 2月 / 1.5年。"""
    # 四舍五入而非截断：「距到期还有 3 天 23 小时 59 分」应显示 4 天。
    seconds = delta.total_seconds()
    minutes = max(1, round(seconds / 60))
    zh = locale == "zh"
    if minutes < 60:
        return f"{minutes}分钟" if zh else f"{minutes}m"
    if minutes < 60 * 24 - 30:
        hours = max(1, round(minutes / 60))
        return f"{hours}小时" if zh else f"{hours}h"
    days = max(1, round(seconds / 86400))
    if days < 14:
        return f"{days}天" if zh else f"{days}d"
    if days < 60:
        weeks = round(days / 7)
        return f"{weeks}周" if zh else f"{weeks}w"
    if days < 365:
        months = round(days / 30)
        return f"{months}个月" if zh else f"{months}mo"
    years = round(days / 365, 1)
    years_txt = f"{years:g}"
    return f"{years_txt}年" if zh else f"{years_txt}y"
