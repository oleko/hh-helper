"""
Дешёвые сигналы «мёртвой»/сомнительной вакансии — без похода в LLM.

Считаются на лету по данным из базы и ничего не хранят, поэтому работают и на
старых вакансиях. Это подсказки, а не приговор: повтор может быть честным
набором нескольких человек, а вилка — просто широкой.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

STALE_AFTER_DAYS = 30
WIDE_SALARY_RATIO = 0.5  # (to - from) / from — правило из career-ops

_AGENCY_RE = re.compile(
    r"кадров|рекрут|подбор персонала|агентств\w* по подбору|hr[- ]?агентств|staffing|recruit|headhunt",
    re.IGNORECASE,
)


def is_agency(employer: str | None) -> bool:
    """Эвристика по названию работодателя — источники не отдают флаг агентства
    (у trudvsem он есть, но только в сыром ответе, и только там)."""
    return bool(_AGENCY_RE.search(employer or ""))


def repost_key(employer: str | None, name: str | None) -> tuple[str, str]:
    return ((employer or "").strip().lower(), (name or "").strip().lower())


def quality_signals(row, repost_count: int = 0) -> list[str]:
    """`repost_count` — сколько вакансий с тем же работодателем и названием есть
    в базе всего (включая эту), см. Storage.repost_counts."""
    signals: list[str] = []

    if repost_count > 1:
        signals.append(f"повторяется {repost_count} раз(а)")

    published = row["published_at"]
    if published:
        try:
            dt = datetime.fromisoformat(published)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = (datetime.now(timezone.utc) - dt).days
            if age_days > STALE_AFTER_DAYS:
                signals.append(f"опубликована {age_days} дн. назад")
        except ValueError:
            pass

    lo, hi = row["salary_from"], row["salary_to"]
    if lo and hi and lo > 0 and (hi - lo) > WIDE_SALARY_RATIO * lo:
        signals.append("очень широкая вилка")

    if is_agency(row["employer"]):
        signals.append("кадровое агентство")

    return signals
