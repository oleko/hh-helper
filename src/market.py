"""
«Напряжённость рынка» — сводные показатели по набранной базе (не по одной
профессии): зарплаты, динамика числа вакансий, прозрачность, доля «Подходит»,
концентрация по работодателям, возраст вакансий, агентства против прямых.
Считаются по живым вакансиям; показатель закрытия — по снятым.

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
LIFETIME_MAX_GAP_DAYS = 8  # шире интервал «видели живой → увидели снятой» — срок жизни не считаем


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _start(row) -> datetime | None:
    """Начало поиска сотрудника — самая ранняя из известных дат: started_at (hh:
    initial_created_at — первое создание вакансии) и published_at (дата на момент
    первого сбора). У hh published_at — это дата последней переопубликации, поэтому
    initial_created_at раньше; у SuperJob, наоборот, date_published обновляется при
    продлении, а наша первая дата раньше. Берём минимум, чтобы срок не занижался."""
    dates = [d for d in (_parse(row["started_at"]), _parse(row["published_at"])) if d]
    return min(dates) if dates else None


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
    """Основные показатели считаются по ЖИВЫМ вакансиям (не отмеченным снятыми) —
    снятые уже не отражают текущий рынок. Показатель закрытия (срок жизни, доля
    снятых) — наоборот, только по снятым. Динамика по неделям считает найденные
    вакансии целиком (это приток: живых в старых неделях всегда меньше, потому
    что часть уже закрылась) и рядом — сколько из них живо."""
    now = now or datetime.now(timezone.utc)
    all_total = len(rows)
    if not all_total:
        return {"total": 0}
    live = [r for r in rows if not r["archived"]]
    withdrawn = [r for r in rows if r["archived"]]
    total = len(live)

    salaries = [v for v in (_salary_mid(r) for r in live) if v is not None]
    with_salary = sum(1 for r in live if r["salary_from"] or r["salary_to"])

    scores = [r["score"] for r in live if r["score"] is not None]
    fit = sum(1 for r in live if r["decision"] == "fit")

    # число найденных вакансий и зарплата живых по неделям первого обнаружения
    week_salaries: dict[str, list[float]] = {}
    week_counts: Counter = Counter()
    week_live: Counter = Counter()
    for r in rows:
        dt = _parse(r["fetched_at"])
        if dt is None:
            continue
        y, w, _ = dt.isocalendar()
        key = f"{y}-W{w:02d}"
        week_counts[key] += 1
        if r["archived"]:
            continue
        week_live[key] += 1
        v = _salary_mid(r)
        if v is not None:
            week_salaries.setdefault(key, []).append(v)
    weeks = [
        {
            "week": k,
            "count": week_counts[k],
            "live": week_live[k],
            "mean": statistics.mean(week_salaries[k]) if k in week_salaries else None,
            "median": statistics.median(week_salaries[k]) if k in week_salaries else None,
            "salary_n": len(week_salaries.get(k, [])),
        }
        for k in sorted(week_counts)[-STALE_WEEKS_LIMIT:]
    ]

    # сколько живых вакансий на одного работодателя (по имени, без регистра)
    per_employer = Counter((r["employer"] or "").strip().lower() for r in live if (r["employer"] or "").strip())
    top_employers = [
        {"name": name, "count": n} for name, n in per_employer.most_common(5) if n > 1
    ]

    # возраст живых — сколько уже висят (с published_at)
    live_ages = []
    for r in live:
        pub = _start(r)
        if pub is None:
            continue
        age = (now - pub).total_seconds() / 86400
        if age >= 0:
            live_ages.append(age)

    # показатель закрытия — по снятым. Два варианта:
    # 1) «оценка сверху» — от публикации до проверки, на которой увидели снятой;
    #    считается по всем снятым, но реальное закрытие могло быть сильно раньше;
    # 2) «точный срок жизни» — от публикации до середины интервала между «последний
    #    раз видели живой» и «впервые увидели снятой», только если интервал не шире
    #    LIFETIME_MAX_GAP_DAYS: тогда ошибка не больше половины интервала.
    lifetimes = []
    exact = []
    for r in withdrawn:
        pub, checked = _start(r), _parse(r["archive_checked_at"])
        if pub and checked and checked >= pub:
            lifetimes.append((checked - pub).total_seconds() / 86400)
        alive, detected = _parse(r["last_alive_at"]), _parse(r["archived_at"])
        if pub and alive and detected and alive <= detected and (detected - alive).days <= LIFETIME_MAX_GAP_DAYS:
            end = alive + (detected - alive) / 2
            if end >= pub:
                exact.append((end - pub).total_seconds() / 86400)
    checked_total = sum(1 for r in rows if r["archive_checked_at"])
    lifetime_shares = {
        days: (sum(1 for x in exact if x <= days) / len(exact) if exact else None)
        for days in (7, 14, 30)
    }

    agencies = sum(1 for r in live if is_agency(r["employer"]))

    return {
        "total": total,
        "all_total": all_total,
        "withdrawn": len(withdrawn),
        "checked": checked_total,
        "withdrawn_share": len(withdrawn) / checked_total if checked_total else None,
        "salary": _mean_median(salaries),
        "salary_share": with_salary / total if total else 0,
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
        "lifetime_exact": _mean_median(exact),
        "lifetime_shares": lifetime_shares,
        "agency": agencies,
        "direct": total - agencies,
        "agency_share": agencies / total if total else 0,
        "weeks": weeks,
    }
