"""
«Напряжённость рынка» — сводные показатели по ВСЕЙ набранной базе (не по одной
профессии): зарплаты, динамика числа вакансий, прозрачность, доля «Подходит»,
концентрация по работодателям, возраст вакансий, агентства против прямых.

Чистая функция над строками из Storage.market_rows(): ничего не пишет и не ходит
в сеть, поэтому считается на лету при каждом заходе на /stats. Везде, где это
имеет смысл, отдаём и среднее, и медиану — среднее тянут вверх редкие огромные
значения (зарплаты, повторные публикации), медиана показывает «типичный» случай.
"""
from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime, timezone

from .quality import is_agency

STALE_WEEKS_LIMIT = 26  # в динамике по неделям показываем не больше полугода


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _mean_median(values: list[float]) -> dict | None:
    if not values:
        return None
    return {"mean": statistics.mean(values), "median": statistics.median(values), "n": len(values)}


def _salary_mid(row) -> float | None:
    """Середина вилки в рублях (если указан только один край — он сам); другие
    валюты не считаем, чтобы не смешивать в одном числе."""
    if row["currency"] != "RUR":
        return None
    lo, hi = row["salary_from"], row["salary_to"]
    if lo and hi:
        return (lo + hi) / 2
    return float(lo or hi) if (lo or hi) else None


def build_market_index(rows, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    total = len(rows)
    if not total:
        return {"total": 0}

    salaries = [v for v in (_salary_mid(r) for r in rows) if v is not None]
    with_salary = sum(1 for r in rows if r["salary_from"] or r["salary_to"])

    scores = [r["score"] for r in rows if r["score"] is not None]
    fit = sum(1 for r in rows if r["decision"] == "fit")

    # зарплата и число новых вакансий по неделям первого обнаружения (ISO-неделя)
    week_salaries: dict[str, list[float]] = {}
    week_counts: Counter = Counter()
    for r in rows:
        dt = _parse(r["fetched_at"])
        if dt is None:
            continue
        y, w, _ = dt.isocalendar()
        key = f"{y}-W{w:02d}"
        week_counts[key] += 1
        v = _salary_mid(r)
        if v is not None:
            week_salaries.setdefault(key, []).append(v)
    weeks = [
        {
            "week": k,
            "count": week_counts[k],
            "mean": statistics.mean(week_salaries[k]) if k in week_salaries else None,
            "median": statistics.median(week_salaries[k]) if k in week_salaries else None,
            "salary_n": len(week_salaries.get(k, [])),
        }
        for k in sorted(week_counts)[-STALE_WEEKS_LIMIT:]
    ]

    # сколько вакансий на одного работодателя (по имени, без регистра)
    per_employer = Counter((r["employer"] or "").strip().lower() for r in rows if (r["employer"] or "").strip())
    top_employers = [
        {"name": name, "count": n} for name, n in per_employer.most_common(5) if n > 1
    ]

    # возраст: живые — сколько уже висят (с published_at), снятые — сколько прожили
    # до момента проверки, где увидели, что вакансия снята (верхняя оценка срока жизни)
    live_ages, lifetimes = [], []
    for r in rows:
        pub = _parse(r["published_at"])
        if pub is None:
            continue
        if r["archived"]:
            checked = _parse(r["archive_checked_at"])
            if checked and checked >= pub:
                lifetimes.append((checked - pub).total_seconds() / 86400)
        else:
            age = (now - pub).total_seconds() / 86400
            if age >= 0:
                live_ages.append(age)

    agencies = sum(1 for r in rows if is_agency(r["employer"]))

    return {
        "total": total,
        "salary": _mean_median(salaries),
        "salary_share": with_salary / total,
        "salary_n": len(salaries),
        "score": _mean_median([float(s) for s in scores]),
        "scored": len(scores),
        "fit": fit,
        "fit_share": fit / len(scores) if scores else None,
        "per_employer": _mean_median([float(n) for n in per_employer.values()]),
        "employers": len(per_employer),
        "top_employers": top_employers,
        "live_age": _mean_median(live_ages),
        "lifetime": _mean_median(lifetimes),
        "agency": agencies,
        "direct": total - agencies,
        "agency_share": agencies / total,
        "weeks": weeks,
    }
