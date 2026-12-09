"""连续天数纯函数（不依赖 DB）。"""
from datetime import date, timedelta

from app.services.momentum import compute_streaks

TODAY = date(2026, 12, 8)


def _days(*offsets):
    return sorted(TODAY - timedelta(days=o) for o in offsets)


def test_no_days():
    assert compute_streaks([], TODAY) == (0, 0)


def test_streak_including_today():
    assert compute_streaks(_days(0, 1, 2), TODAY) == (3, 3)


def test_streak_alive_when_last_day_was_yesterday():
    # 今天还没复习，但昨天复习了：连续仍算 2，今天复习后续成 3。
    assert compute_streaks(_days(1, 2), TODAY) == (2, 2)


def test_streak_broken_after_gap():
    assert compute_streaks(_days(2, 3, 4), TODAY) == (0, 3)


def test_best_streak_from_history():
    days = _days(0, 1, 10, 11, 12, 13, 14)
    assert compute_streaks(days, TODAY) == (2, 5)
