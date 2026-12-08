"""学习动力：连续天数、每日目标、记忆保持率、下一个到期词。

只读聚合，首页动力条 / 复习完成页 / 统计页共用。「天」一律按用户时区切，
与 get_stats 的「今日已复习」同一口径（review_logs.ts 是 naive UTC）。
连续天数只认真正的复习动作（review_logs 任一来源：复习、Bark、造句），
不认阅读滚动之类的被动行为，避免「打开就算打卡」。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import text

from app.extensions import db
from app.models.user import User
from app.models.word import ReviewLog, Word, WordList
from app.services.timeutil import today_local_start_utc, utc_now

DEFAULT_DAILY_GOAL = 10
MIN_DAILY_GOAL = 1
MAX_DAILY_GOAL = 500
# 连续天数最多回看这么多天；超过的老用户按此封顶显示，查询成本固定。
STREAK_LOOKBACK_DAYS = 400
RETENTION_WINDOW_DAYS = 30
RETENTION_MIN_REVIEWS = 5      # 样本太少时不显示保持率，避免 1/1=100% 的误导


@dataclass(frozen=True)
class Momentum:
    streak_days: int            # 当前连续天数（今天或昨天仍有复习才算延续）
    best_streak: int
    studied_today: bool
    reviewed_today: int
    daily_goal: int
    due_count: int              # 当前语言已到期
    retention: float | None     # 近 30 天「非遗忘」比例；样本不足为 None
    next_due_at: datetime | None  # 当前语言下一个未来到期时间（naive UTC）

    @property
    def goal_met(self) -> bool:
        return self.reviewed_today >= self.daily_goal

    @property
    def goal_percent(self) -> int:
        if self.daily_goal <= 0:
            return 100
        return min(100, round(self.reviewed_today * 100 / self.daily_goal))

    @property
    def streak_at_risk(self) -> bool:
        """有连续记录、但今天还没复习：首页提示「今天复习一个词就能续上」。"""
        return self.streak_days > 0 and not self.studied_today


def get_daily_goal(user_id: int) -> int:
    user = db.session.get(User, user_id)
    cfg = (user.settings.daily_task_config if user and user.settings else None) or {}
    goal = cfg.get("review")
    if isinstance(goal, int) and MIN_DAILY_GOAL <= goal <= MAX_DAILY_GOAL:
        return goal
    return DEFAULT_DAILY_GOAL


def set_daily_goal(user_id: int, goal) -> int:
    """写入 daily_task_config["review"]（不 commit）。非法值抛 ValueError。"""
    try:
        goal = int(goal)
    except (TypeError, ValueError) as exc:
        raise ValueError("daily goal must be an integer") from exc
    if not MIN_DAILY_GOAL <= goal <= MAX_DAILY_GOAL:
        raise ValueError("daily goal out of range")
    user = db.session.get(User, user_id)
    if user is None or user.settings is None:
        raise ValueError("user settings missing")
    # JSONB 原地改字典不会被 SQLAlchemy 侦测，整体替换。
    cfg = dict(user.settings.daily_task_config or {})
    cfg["review"] = goal
    user.settings.daily_task_config = cfg
    return goal


def _study_days(user_id: int, tz: str) -> list[date]:
    since = utc_now() - timedelta(days=STREAK_LOOKBACK_DAYS + 1)
    rows = db.session.execute(text(
        "SELECT DISTINCT to_char((ts AT TIME ZONE 'UTC') AT TIME ZONE :tz, 'YYYY-MM-DD') d"
        " FROM review_logs WHERE user_id = :u AND ts >= :since"
    ), {"tz": tz, "u": user_id, "since": since}).all()
    return sorted(date.fromisoformat(r[0]) for r in rows)


def _local_today(tz: str) -> date:
    # 与 _study_days 用同一个 DB 时钟，避免跨午夜时 Python/DB 判断不一致。
    raw = db.session.execute(text(
        "SELECT to_char((now() AT TIME ZONE 'UTC') AT TIME ZONE :tz, 'YYYY-MM-DD')"
    ), {"tz": tz}).scalar()
    return date.fromisoformat(raw)


def compute_streaks(days: list[date], today: date) -> tuple[int, int]:
    """纯函数：给定升序去重的学习日，返回 (当前连续, 历史最长)。

    今天没学但昨天学了 → 连续仍有效（今天还有机会续上）。
    """
    if not days:
        return 0, 0
    best = run = 1
    for prev, cur in zip(days, days[1:]):
        run = run + 1 if (cur - prev).days == 1 else 1
        best = max(best, run)
    last = days[-1]
    if (today - last).days > 1:
        return 0, best
    current = 1
    for i in range(len(days) - 1, 0, -1):
        if (days[i] - days[i - 1]).days == 1:
            current += 1
        else:
            break
    return current, best


def _retention(user_id: int) -> float | None:
    since = utc_now() - timedelta(days=RETENTION_WINDOW_DAYS)
    row = db.session.execute(text(
        "SELECT count(*) AS n, count(*) FILTER (WHERE grade >= 3) AS ok"
        " FROM review_logs WHERE user_id = :u AND ts >= :since AND source = 'review'"
    ), {"u": user_id, "since": since}).one()
    if row.n < RETENTION_MIN_REVIEWS:
        return None
    return row.ok / row.n


def _due_count(user_id: int, language_code: str | None, now: datetime) -> int:
    q = Word.query.join(WordList).filter(WordList.user_id == user_id,
                                         Word.due_date <= now)
    if language_code:
        q = q.filter(WordList.language_code == language_code)
    return q.count()


def _next_due_at(user_id: int, language_code: str | None, now: datetime) -> datetime | None:
    q = (db.session.query(db.func.min(Word.due_date))
         .join(WordList)
         .filter(WordList.user_id == user_id, Word.due_date > now))
    if language_code:
        q = q.filter(WordList.language_code == language_code)
    return q.scalar()


def get_momentum(user_id: int, language_code: str | None = None) -> Momentum:
    user = db.session.get(User, user_id)
    tz = (user.timezone if user else None) or "Asia/Shanghai"
    now = utc_now()
    today = _local_today(tz)
    days = _study_days(user_id, tz)
    streak, best = compute_streaks(days, today)
    reviewed_today = (ReviewLog.query
                      .filter(ReviewLog.user_id == user_id,
                              ReviewLog.ts >= today_local_start_utc(tz))
                      .count())
    return Momentum(
        streak_days=streak,
        best_streak=best,
        studied_today=bool(days) and days[-1] == today,
        reviewed_today=reviewed_today,
        daily_goal=get_daily_goal(user_id),
        due_count=_due_count(user_id, language_code, now),
        retention=_retention(user_id),
        next_due_at=_next_due_at(user_id, language_code, now),
    )


def humanize_until(target: datetime | None, now: datetime | None = None,
                   locale: str = "zh") -> str | None:
    """「下一个词 3 小时后到期」里的时长部分。"""
    if target is None:
        return None
    from app.services.srs import humanize_interval
    delta = target - (now or utc_now())
    if delta.total_seconds() < 60:
        delta = timedelta(minutes=1)
    return humanize_interval(delta, locale)
