"""
Локальное хранилище вакансий на SQLite. Без внешних сервисов —
одна файловая база, которая живёт рядом со скриптом на VPS.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator

from .quality import repost_key

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
    id              TEXT PRIMARY KEY,
    name            TEXT,
    employer        TEXT,
    area            TEXT,
    salary_from     INTEGER,
    salary_to       INTEGER,
    currency        TEXT,
    url             TEXT,
    alternate_url   TEXT,
    published_at    TEXT,
    snippet         TEXT,
    raw_json        TEXT,
    fetched_at      TEXT,
    -- поля скоринга, заполняются позже
    score           INTEGER,
    track           TEXT,       -- 'A' (межд. фарма) / 'B' (крупная РФ-корп + катч-олл "другое")
    salary_fit      TEXT,
    red_flags       TEXT,
    rationale       TEXT,
    recommend       TEXT,       -- 'respond' / 'consider' / 'skip'
    scored_at       TEXT,
    -- статус по решению человека
    status          TEXT DEFAULT 'new',  -- new -> digested -> interested/skip -> applied
    -- метро вакансии (заполняется вместе со скорингом)
    metro_station   TEXT,
    metro_line      TEXT,
    metro_priority  INTEGER DEFAULT 0,   -- 1, если metro_line — приоритетная линия кандидата
    -- отметка "по душе" — независима от status, пока не влияет на скоринг
    liked           INTEGER DEFAULT 0,
    -- актуальность на hh.ru: заполняется при ручной/автопроверке, не при fetch/score
    archived            INTEGER DEFAULT 0,  -- 1 = снята с публикации/в архиве по данным HH
    archive_checked_at  TEXT,               -- когда последний раз проверяли актуальность
    -- решение человека "подходит/не подходит" — отдельно от status/liked.
    -- NULL у всех новых вакансий. 'not_fit' по умолчанию прячет вакансию из
    -- списков (дальше не отслеживаем), 'fit' — просто положительная метка.
    decision            TEXT,
    decision_reason     TEXT,  -- необязательное объяснение решения, для промпта скоринга
    -- источник вакансии: 'hh' (по умолчанию, для обратной совместимости со
    -- старыми строками) или 'superjob'. id вакансий SuperJob хранится с
    -- префиксом "sj", чтобы не столкнуться с числовыми id hh.ru.
    source              TEXT DEFAULT 'hh',
    -- 'search' — обычный сбор по фильтрам (fetch); 'manual_url' — добавлена
    -- через инструмент "вакансия по ссылке". Чисто информационная метка —
    -- ни на что не влияет: вакансия по ссылке проходит те же скоринг/
    -- автоотсев/триаж, что и обычные, и попадает в те же три списка
    -- (Разбор/Подходит/Архив), см. score_url_submit в webapp.py.
    origin              TEXT DEFAULT 'search',
    -- ключевые слова для HR/ATS-систем, которые выделила модель при скоринге
    -- (см. scorer.py) — JSON-список строк, показывается чипами на карточке
    ats_keywords        TEXT,
    -- разбор требований вакансии (JSON-список), только если при скоринге был
    -- включён тумблер «Подробная оценка» — иначе '[]'; см. scorer.DETAILED_ADDENDUM
    requirements        TEXT,
    -- для «срока жизни» вакансии (см. market.py): последний момент, когда точно
    -- видели её живой (нашёл поиск / проверка актуальности), и момент, когда
    -- впервые увидели снятой. Реальную дату закрытия источники не отдают, так что
    -- закрытие лежит где-то между этими двумя моментами.
    last_alive_at       TEXT,
    archived_at         TEXT,
    -- настоящее начало поиска (hh: initial_created_at); пусто — берём published_at
    started_at          TEXT
);

CREATE TABLE IF NOT EXISTS daily_comments (
    day         TEXT PRIMARY KEY,  -- YYYY-MM-DD
    comment     TEXT,
    created_at  TEXT
);

-- простое key-value хранилище для настроек, которые меняются из веб-интерфейса
-- (число хранимых бэкапов, пауза сбора новых вакансий) — не трогаем config.yaml
-- программно, чтобы не потерять комментарии в нём при перезаписи.
CREATE TABLE IF NOT EXISTS settings (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

-- лог токенов LLM-запросов (score/tailor/digest) — по одной строке на вызов
-- provider.complete(), для счётчика в статистике. day хранится отдельной
-- колонкой (не парсим created_at на каждый SELECT), группировка по дням —
-- как у count_by_day().
CREATE TABLE IF NOT EXISTS token_usage (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at         TEXT,
    day                TEXT,
    provider           TEXT,   -- 'yandex' | 'gigachat'
    task               TEXT,   -- 'score' | 'tailor' | 'digest'
    prompt_tokens      INTEGER,
    completion_tokens  INTEGER,
    total_tokens       INTEGER
);

-- один этап (fetch/score/digest) одного прогона пайплайна — и от cron, и от
-- ручного "Запустить сейчас" в /settings (см. cmd_run_all в main.py). Питает
-- прогресс-бар на главной странице (см. /api/pipeline-status в webapp.py).
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    stage        TEXT,       -- 'fetch' | 'score' | 'digest'
    started_at   TEXT,
    finished_at  TEXT,
    status       TEXT,       -- 'running' | 'done' | 'error'
    total        INTEGER,
    done         INTEGER DEFAULT 0,
    message      TEXT
);

-- история оценок резюме (см. /tool/score-resume) — каждая отправка ссылки
-- добавляет строку, а не перезаписывает: resume_hash группирует повторные
-- проверки одного и того же резюме для показа прогресса (score сейчас vs.
-- в прошлый раз), result_json хранит весь ответ модели целиком, чтобы историю
-- можно было показать без повторного похода к LLM.
CREATE TABLE IF NOT EXISTS resume_scores (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    resume_hash      TEXT,
    url              TEXT,
    scored_at        TEXT,
    overall_score    INTEGER,
    ats_readability  TEXT,
    result_json      TEXT
);

-- какой поисковой фразой и на каком источнике нашли вакансию — по строке на
-- (вакансия, источник, фраза): одну вакансию могут находить несколько фраз, а
-- upsert_vacancy запоминает только первое обнаружение. Питает статистику
-- «По поисковым фразам» на /stats; копится с момента появления таблицы.
CREATE TABLE IF NOT EXISTS vacancy_hits (
    vacancy_id     TEXT,
    source         TEXT,
    query          TEXT,
    first_seen_at  TEXT,
    PRIMARY KEY (vacancy_id, source, query)
);
"""

# Колонки, добавленные после первого релиза схемы — для уже существующих БД
# (например, на проде) CREATE TABLE IF NOT EXISTS их не добавит, поэтому
# _init_schema() докатывает недостающие через ALTER TABLE.
_MIGRATION_COLUMNS = {
    "metro_station": "TEXT",
    "metro_line": "TEXT",
    "metro_priority": "INTEGER DEFAULT 0",
    "liked": "INTEGER DEFAULT 0",
    "archived": "INTEGER DEFAULT 0",
    "archive_checked_at": "TEXT",
    "decision": "TEXT",
    "decision_reason": "TEXT",
    "source": "TEXT DEFAULT 'hh'",
    "origin": "TEXT DEFAULT 'search'",
    "ats_keywords": "TEXT",
    "requirements": "TEXT",
    "last_alive_at": "TEXT",
    "archived_at": "TEXT",
    "started_at": "TEXT",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        # SQLite's built-in LIKE/LOWER only case-fold ASCII (no ICU extension
        # here) — регистрируем питоновский LOWER для поиска по названию/
        # работодателю на кириллице (см. _scored_where search=).
        conn.create_function("lower_ru", 1, lambda s: s.lower() if s is not None else None)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(SCHEMA)
            existing = {row["name"] for row in conn.execute("PRAGMA table_info(vacancies)")}
            for col, coltype in _MIGRATION_COLUMNS.items():
                if col not in existing:
                    conn.execute(f"ALTER TABLE vacancies ADD COLUMN {col} {coltype}")
            if "last_alive_at" not in existing:
                # разовая инициализация при появлении колонок. Для не снятых вакансий
                # «последний раз видели живой» — момент последней проверки актуальности,
                # а если её не было — момент, когда их нашёл поиск. Для уже снятых
                # last_alive_at остаётся пустым НАМЕРЕННО: когда именно они были ещё живы,
                # неизвестно, а подставлять дату первого сбора нельзя — в выборку тогда
                # попали бы только закрывшиеся вскоре после находки (перекос в короткие).
                # archived_at для них — момент проверки, на которой увидели снятой.
                conn.execute(
                    "UPDATE vacancies SET last_alive_at = COALESCE(archive_checked_at, fetched_at) "
                    "WHERE archived = 0 OR archived IS NULL"
                )
                conn.execute("UPDATE vacancies SET archived_at = archive_checked_at WHERE archived = 1")

    def upsert_vacancy(self, v: dict[str, Any], source: str = "hh", origin: str = "search") -> bool:
        """Возвращает True, если это новая вакансия (не было в базе).

        `source`: 'hh' | 'superjob' — кто отдал данные (v уже нормализован под
        форму HH, см. superjob_client.normalize). `origin`: 'search' (обычный
        fetch) | 'manual_url' (добавлена через инструмент "вакансия по ссылке") —
        информационная метка, на скоринг/триаж/списки не влияет."""
        salary = v.get("salary") or {}
        employer = (v.get("employer") or {}).get("name")
        area = (v.get("area") or {}).get("name")
        snippet = " ".join(
            filter(None, [
                (v.get("snippet") or {}).get("requirement"),
                (v.get("snippet") or {}).get("responsibility"),
            ])
        )
        with self._conn() as conn:
            existing = conn.execute("SELECT id FROM vacancies WHERE id = ?", (v["id"],)).fetchone()
            conn.execute(
                """
                INSERT INTO vacancies (id, name, employer, area, salary_from, salary_to, currency,
                                        url, alternate_url, published_at, snippet, raw_json, fetched_at,
                                        source, origin, last_alive_at)
                VALUES (:id, :name, :employer, :area, :salary_from, :salary_to, :currency,
                        :url, :alternate_url, :published_at, :snippet, :raw_json, :fetched_at,
                        :source, :origin, :fetched_at)
                ON CONFLICT(id) DO NOTHING
                """,
                {
                    "id": v["id"],
                    "name": v.get("name"),
                    "employer": employer,
                    "area": area,
                    "salary_from": salary.get("from"),
                    "salary_to": salary.get("to"),
                    "currency": salary.get("currency"),
                    "url": v.get("url"),
                    "alternate_url": v.get("alternate_url"),
                    "published_at": v.get("published_at"),
                    "snippet": snippet,
                    "raw_json": json.dumps(v, ensure_ascii=False),
                    "fetched_at": now_iso(),
                    "source": source,
                    "origin": origin,
                },
            )
        return existing is None

    def list_stale_for_check(self, limit: int, recheck_days: int) -> list[sqlite3.Row]:
        """Кандидаты на ночную проверку актуальности «Архива» (см. cmd_check_stale):
        живые вакансии decision='not_fit', ни разу не проверенные или проверенные
        больше `recheck_days` дней назад; сначала непроверенные, затем самые
        давно проверенные. «Работа России» проверяется наравне с остальными
        (по странице вакансии, см. TrudvsemClient.get_vacancy_status)."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=recheck_days)).isoformat()
        with self._conn() as conn:
            return conn.execute(
                """
                SELECT * FROM vacancies
                WHERE decision = 'not_fit' AND score IS NOT NULL
                  AND (archived = 0 OR archived IS NULL)
                  AND (archive_checked_at IS NULL OR archive_checked_at < ?)
                ORDER BY archive_checked_at IS NOT NULL, archive_checked_at ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()

    def market_rows(self) -> list[sqlite3.Row]:
        """Колонки, нужные для индекса «Напряжённость рынка» (см. market.py), по
        всей базе одним запросом."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT employer, published_at, fetched_at, salary_from, salary_to, currency, "
                "score, decision, archived, archive_checked_at, last_alive_at, archived_at, started_at FROM vacancies"
            ).fetchall()

    def repost_counts(self) -> dict[tuple[str, str], int]:
        """{(работодатель, название) в нижнем регистре: сколько раз встречается в
        базе} — только пары, повторяющиеся больше одного раза. Для сигнала
        «повторная публикация» (см. quality.quality_signals)."""
        with self._conn() as conn:
            rows = conn.execute("SELECT employer, name FROM vacancies").fetchall()
        counts = Counter(repost_key(r["employer"], r["name"]) for r in rows)
        return {k: n for k, n in counts.items() if n > 1 and k[0] and k[1]}

    def record_hit(self, vacancy_id: str, source: str, query: str, alive: bool = True) -> None:
        """Запоминает, что `query` на `source` нашла эту вакансию (в том числе
        уже известную) — см. vacancy_hits в SCHEMA. Раз поиск её отдал, она сегодня
        жива: обновляем last_alive_at (для «срока жизни», см. market.py), если только
        источник сам не пометил найденное как архивное (`alive=False`)."""
        now = now_iso()
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO vacancy_hits (vacancy_id, source, query, first_seen_at) "
                "VALUES (?, ?, ?, ?)",
                (vacancy_id, source, query, now),
            )
            if alive:
                conn.execute(
                    "UPDATE vacancies SET last_alive_at = ? WHERE id = ? AND (archived = 0 OR archived IS NULL)",
                    (now, vacancy_id),
                )

    _STATS_COLUMNS = """
        COUNT(*) AS total,
        SUM(CASE WHEN v.score IS NOT NULL THEN 1 ELSE 0 END) AS scored,
        SUM(CASE WHEN v.decision = 'fit' THEN 1 ELSE 0 END) AS fit,
        SUM(CASE WHEN v.decision = 'not_fit' THEN 1 ELSE 0 END) AS not_fit,
        SUM(CASE WHEN v.score IS NOT NULL AND v.decision IS NULL THEN 1 ELSE 0 END) AS unsorted,
        AVG(v.score) AS avg_score
    """

    def source_stats(self) -> list[sqlite3.Row]:
        """Сколько вакансий каждого источника и чем они закончились (Подходит /
        Не подходит / ещё в Разборе) — считается по всей истории, колонка
        source есть у каждой вакансии."""
        with self._conn() as conn:
            return conn.execute(
                f"SELECT COALESCE(v.source, 'hh') AS source, {self._STATS_COLUMNS} "
                "FROM vacancies v GROUP BY COALESCE(v.source, 'hh') ORDER BY total DESC"
            ).fetchall()

    def query_stats(self) -> list[sqlite3.Row]:
        """То же по поисковым фразам (vacancy_hits) — только за время, что
        хиты копятся; вакансия, найденная несколькими фразами, считается у каждой."""
        with self._conn() as conn:
            return conn.execute(
                f"SELECT h.source AS source, h.query AS query, {self._STATS_COLUMNS} "
                "FROM vacancy_hits h JOIN vacancies v ON v.id = h.vacancy_id "
                "GROUP BY h.source, h.query ORDER BY total DESC"
            ).fetchall()

    def unscored(self) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM vacancies WHERE score IS NULL ORDER BY published_at DESC"
            ).fetchall()

    def save_score(self, vacancy_id: str, score: dict[str, Any], metro: dict[str, Any] | None = None) -> None:
        metro = metro or {}
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE vacancies SET score=?, track=?, salary_fit=?, red_flags=?,
                                      rationale=?, recommend=?, scored_at=?,
                                      metro_station=?, metro_line=?, metro_priority=?,
                                      ats_keywords=?, requirements=?
                WHERE id=?
                """,
                (
                    score.get("fit_score"),
                    score.get("track"),
                    score.get("salary_fit"),
                    json.dumps(score.get("red_flags", []), ensure_ascii=False),
                    score.get("rationale"),
                    score.get("recommend"),
                    now_iso(),
                    metro.get("station"),
                    metro.get("line"),
                    int(bool(metro.get("priority"))),
                    json.dumps(score.get("ats_keywords", []), ensure_ascii=False),
                    json.dumps(score.get("requirements") or [], ensure_ascii=False),
                    vacancy_id,
                ),
            )

    def detailed_scoring_enabled(self) -> bool:
        """Тумблер «Подробная оценка» в /settings (по умолчанию выключен): модель
        дополнительно разбирает требования вакансии по строкам, ~2× токенов."""
        return self.get_setting("detailed_scoring", "0") == "1"

    def top_for_digest(self, min_score: int, limit: int) -> list[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                """
                SELECT * FROM vacancies
                WHERE score IS NOT NULL AND score >= ? AND status IN ('new', 'digested')
                ORDER BY score DESC
                LIMIT ?
                """,
                (min_score, limit),
            ).fetchall()

    SORT_OPTIONS = {
        "score": "score DESC",
        "fit_first": "(CASE WHEN decision = 'fit' THEN 0 ELSE 1 END), score DESC",
        "new_first": "fetched_at DESC",
        "old_unreviewed": "(CASE WHEN decision IS NULL THEN 0 ELSE 1 END), fetched_at ASC",
    }

    def _scored_where(
        self,
        status: str | None,
        min_score: int | None,
        decision: str | None,
        hide_archived: bool = False,
        search: str | None = None,
    ) -> tuple[str, list[Any]]:
        """Общий WHERE для list_scored/count_scored — держим условие в одном месте,
        чтобы счётчик страниц никогда не разъехался с самим списком."""
        where = "WHERE score IS NOT NULL"
        params: list[Any] = []
        if status:
            where += " AND status = ?"
            params.append(status)
        if min_score is not None:
            where += " AND score >= ?"
            params.append(min_score)
        if decision == "unsorted":
            where += " AND decision IS NULL"
        elif decision in ("fit", "not_fit"):
            where += " AND decision = ?"
            params.append(decision)
        if hide_archived:
            # снятые с публикации у источника (по последней проверке актуальности,
            # см. refresh_vacancy_status) — по умолчанию скрываем из «Архива»,
            # не захламляют список; сами данные никуда не деваются, см. ?show_archived=1
            where += " AND (archived = 0 OR archived IS NULL)"
        if search:
            # lower_ru — питоновский LOWER (см. _conn) вместо родного SQL LOWER/LIKE,
            # которые у SQLite без ICU не сворачивают регистр кириллицы
            where += " AND (lower_ru(name) LIKE ? OR lower_ru(employer) LIKE ?)"
            like = f"%{search.lower()}%"
            params += [like, like]
        return where, params

    def list_scored(
        self,
        status: str | None = None,
        min_score: int | None = None,
        decision: str | None = None,
        sort: str = "score",
        limit: int | None = None,
        offset: int = 0,
        hide_archived: bool = False,
        search: str | None = None,
    ) -> list[sqlite3.Row]:
        """Для веб-интерфейса: все оценённые вакансии, в любом статусе (в отличие от
        top_for_digest, которая намеренно ограничена статусами new/digested).
        `decision`: None — без фильтра; "unsorted" — ещё не разобранные
        (decision IS NULL, это и есть главная страница-очередь); "fit"/"not_fit" —
        точное значение (страницы «Подходит»/«Архив»).

        Вакансии с origin='manual_url' (добавлены через инструмент "вакансия
        по ссылке") участвуют в этих списках наравне с обычными — origin ни на
        что не фильтруется, см. комментарий у колонки origin в SCHEMA.

        `hide_archived` — исключить вакансии, снятые с публикации у источника
        (см. `_scored_where`); используется страницей «Архив» по умолчанию.

        `search` — подстрока в названии вакансии или работодателе (регистронезависимо,
        включая кириллицу), для текстового фильтра на списках.

        `limit`/`offset` — пагинация для веб-списков; None (по умолчанию) —
        без ограничения, как раньше (используется там, где нужен весь список)."""
        where, params = self._scored_where(status, min_score, decision, hide_archived, search)
        query = f"SELECT * FROM vacancies {where} ORDER BY " + self.SORT_OPTIONS.get(
            sort, self.SORT_OPTIONS["score"]
        )
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            params = params + [limit, offset]
        with self._conn() as conn:
            return conn.execute(query, params).fetchall()

    def count_scored(
        self,
        status: str | None = None,
        min_score: int | None = None,
        decision: str | None = None,
        hide_archived: bool = False,
        search: str | None = None,
    ) -> int:
        """То же условие, что и list_scored, но COUNT(*) — для пагинации (сколько всего
        страниц) без вытягивания всех строк целиком."""
        where, params = self._scored_where(status, min_score, decision, hide_archived, search)
        with self._conn() as conn:
            return conn.execute(f"SELECT COUNT(*) AS cnt FROM vacancies {where}", params).fetchone()["cnt"]

    def count_by_decision(self) -> dict[str, int]:
        """Для навигации: сколько вакансий не разобрано / подходит / не подходит."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT decision, COUNT(*) AS cnt FROM vacancies "
                "WHERE score IS NOT NULL GROUP BY decision"
            ).fetchall()
        counts = {"unsorted": 0, "fit": 0, "not_fit": 0}
        for r in rows:
            key = r["decision"] if r["decision"] in ("fit", "not_fit") else "unsorted"
            counts[key] = counts.get(key, 0) + r["cnt"]
        return counts

    def list_by_origin(self, origin: str) -> list[sqlite3.Row]:
        """Все вакансии с данным origin, в любом состоянии score/decision — для
        списка "что присылали по ссылке" на /tool/score-url. Независим от
        _scored_where: по своему decision такая вакансия и так попадает в
        Разбор/Подходит/Архив наравне с обычными (см. комментарий у origin в
        SCHEMA), а этот список — просто история, что через инструмент прошло,
        безотносительно того, куда её отсортировали."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM vacancies WHERE origin = ? ORDER BY fetched_at DESC", (origin,)
            ).fetchall()

    def minus_word_rejections(self) -> list[sqlite3.Row]:
        """Вакансии в «Архиве», отклонённые по минус-слову (decision_reason
        начинается с "минус-слово: ") — используется, чтобы найти те, чьё
        слово с тех пор убрали из активного списка (см. get_stop_words в
        main.py), для точечного пересчёта именно этой группы вместо дорогой
        переоценки всего архива (см. cmd_cleanup_stale_stop_words)."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT id, name, decision_reason FROM vacancies "
                "WHERE decision = 'not_fit' AND decision_reason LIKE 'минус-слово: %'"
            ).fetchall()

    def save_resume_score(self, resume_hash: str, url: str, result: dict) -> None:
        """Добавляет строку в историю оценок резюме (/tool/score-resume) — не
        перезаписывает предыдущую оценку этого же резюме (resume_hash), каждая
        отправка ссылки — новая запись, чтобы можно было показать прогресс."""
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO resume_scores (resume_hash, url, scored_at, overall_score, "
                "ats_readability, result_json) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    resume_hash,
                    url,
                    now_iso(),
                    result.get("overall_score"),
                    result.get("ats_readability"),
                    json.dumps(result, ensure_ascii=False),
                ),
            )

    def resume_score_history(self, resume_hash: str, limit: int = 20) -> list[sqlite3.Row]:
        """Все прошлые оценки ОДНОГО резюме (самые новые первыми) — для расчёта
        прогресса (score сейчас vs. в прошлый раз)."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM resume_scores WHERE resume_hash = ? ORDER BY id DESC LIMIT ?",
                (resume_hash, limit),
            ).fetchall()

    def list_resume_scores(self, limit: int = 100) -> list[sqlite3.Row]:
        """Все оценки резюме по всем ссылкам (самые новые первыми) — для общей
        истории «что и когда оценивали» на /tool/score-resume."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM resume_scores ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def record_token_usage(self, provider: str, task: str, usage: dict | None) -> None:
        """usage — LLMProvider.last_usage после provider.complete() (None, если
        вызов упал до получения ответа — тогда просто ничего не пишем)."""
        if not usage:
            return
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO token_usage (created_at, day, provider, task, "
                "prompt_tokens, completion_tokens, total_tokens) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    now_iso(),
                    now_iso()[:10],
                    provider,
                    task,
                    usage.get("prompt_tokens", 0),
                    usage.get("completion_tokens", 0),
                    usage.get("total_tokens", 0),
                ),
            )

    def token_usage_by_day(self) -> list[sqlite3.Row]:
        """Суммарные токены по дням — для графика в /stats."""
        with self._conn() as conn:
            return conn.execute(
                """
                SELECT day,
                       SUM(total_tokens) AS total,
                       SUM(prompt_tokens) AS prompt,
                       SUM(completion_tokens) AS completion
                FROM token_usage
                GROUP BY day
                ORDER BY day
                """
            ).fetchall()

    def token_usage_totals(self) -> list[sqlite3.Row]:
        """Итого токенов по провайдеру — для сводной строки над графиком."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT provider, SUM(total_tokens) AS total FROM token_usage GROUP BY provider"
            ).fetchall()

    def avg_task_tokens(self, task: str, sample: int = 200) -> float | None:
        """Средний total_tokens за один вызов на задачу ('score'/'tailor') по
        последним `sample` записям — для оценки стоимости дорогих массовых
        операций (см. /archive/reassess/estimate) до их запуска. None, если по
        задаче ещё нет ни одной записи (ничего не считали в этом провайдере)."""
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT AVG(total_tokens) AS avg_tokens FROM (
                    SELECT total_tokens FROM token_usage WHERE task = ?
                    ORDER BY id DESC LIMIT ?
                )
                """,
                (task, sample),
            ).fetchone()
        return row["avg_tokens"] if row and row["avg_tokens"] is not None else None

    def start_pipeline_run(self, stage: str, total: int | None = None) -> int:
        """Отмечает начало этапа (fetch/score/digest) — для прогресс-бара на
        главной странице. Возвращает id строки для последующих update/finish."""
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO pipeline_runs (stage, started_at, status, total, done) VALUES (?, ?, 'running', ?, 0)",
                (stage, now_iso(), total),
            )
            return cur.lastrowid

    def update_pipeline_run(self, run_id: int, done: int, total: int | None = None) -> None:
        with self._conn() as conn:
            if total is not None:
                conn.execute("UPDATE pipeline_runs SET done = ?, total = ? WHERE id = ?", (done, total, run_id))
            else:
                conn.execute("UPDATE pipeline_runs SET done = ? WHERE id = ?", (done, run_id))

    def finish_pipeline_run(self, run_id: int, status: str, message: str = "") -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE pipeline_runs SET status = ?, finished_at = ?, message = ? WHERE id = ?",
                (status, now_iso(), message, run_id),
            )

    def latest_pipeline_runs(self, limit: int = 3) -> list[sqlite3.Row]:
        """Последние N записей (обычно fetch/score/digest одного прогона) —
        для прогресс-бара и кнопки "Запустить сейчас" в /settings."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()

    def recent_fetch_runs(self, limit: int = 14) -> list[sqlite3.Row]:
        """Последние завершённые прогоны fetch — "найдено" (все совпадения по
        API, включая уже виденные) рядом с "новых" (что реально попало в базу
        и показано на графике "Вакансий по дням") — см. /stats."""
        with self._conn() as conn:
            return conn.execute(
                "SELECT started_at, message FROM pipeline_runs "
                "WHERE stage = 'fetch' AND status = 'done' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    def count_by_day(self) -> list[sqlite3.Row]:
        """Сколько вакансий было стянуто (fetch) в каждый день — для графика."""
        with self._conn() as conn:
            return conn.execute(
                """
                SELECT substr(fetched_at, 1, 10) AS day, COUNT(*) AS cnt
                FROM vacancies
                GROUP BY day
                ORDER BY day
                """
            ).fetchall()

    def salary_values(self) -> list[float]:
        """Значения зарплаты (в рублях) там, где HH её указал — сырьё для статистики.
        Если указаны и from, и to — берём середину вилки; если только одно значение —
        его. Не-рублёвые вакансии не считаем, чтобы не мешать валюты в одном числе."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT salary_from, salary_to FROM vacancies "
                "WHERE currency = 'RUR' AND (salary_from IS NOT NULL OR salary_to IS NOT NULL)"
            ).fetchall()
        values: list[float] = []
        for r in rows:
            lo, hi = r["salary_from"], r["salary_to"]
            if lo is not None and hi is not None:
                values.append((lo + hi) / 2)
            else:
                values.append(lo if lo is not None else hi)
        return values

    def salary_values_with_date(self) -> list[tuple[str, float]]:
        """То же самое, что salary_values(), но вместе с fetched_at — сырьё для
        недельной динамики. Группировка по ISO-неделям делается в Python
        (SQLite strftime не умеет ISO-недели, только %Y/%m/%d/%w и т.п.)."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT fetched_at, salary_from, salary_to FROM vacancies "
                "WHERE currency = 'RUR' AND (salary_from IS NOT NULL OR salary_to IS NOT NULL)"
            ).fetchall()
        result: list[tuple[str, float]] = []
        for r in rows:
            lo, hi = r["salary_from"], r["salary_to"]
            value = (lo + hi) / 2 if (lo is not None and hi is not None) else (lo if lo is not None else hi)
            result.append((r["fetched_at"], value))
        return result

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def disagreements(self, limit: int = 8) -> list[sqlite3.Row]:
        """Вакансии, где твоё решение (fit/not_fit) разошлось с рекомендацией
        модели — сырьё для few-shot подсказки в промпте скоринга.

        Если задана настройка corrections_reset_at (кнопка «Сбросить и пересчитать»
        в /settings), расхождения со scored_at не позже этого момента «забыты»."""
        reset_at = self.get_setting("corrections_reset_at")
        since_sql = " AND scored_at > ?" if reset_at else ""
        params: list[Any] = [reset_at] if reset_at else []
        with self._conn() as conn:
            return conn.execute(
                f"""
                SELECT * FROM vacancies
                WHERE ((decision = 'fit' AND recommend != 'respond')
                   OR (decision = 'not_fit' AND recommend != 'skip')){since_sql}
                ORDER BY scored_at DESC
                LIMIT ?
                """,
                (*params, limit),
            ).fetchall()

    _RESCORE_WHERE = (
        "WHERE score IS NOT NULL AND (decision IS NULL OR decision = 'fit') "
        "AND (archived = 0 OR archived IS NULL)"
    )

    def list_rescore_candidates(self) -> list[sqlite3.Row]:
        """«Разбор» + «Подходит», не снятые с публикации — то, что пересчитывает
        кнопка «Сбросить и пересчитать» (cmd_rescore_current)."""
        with self._conn() as conn:
            return conn.execute(
                f"SELECT * FROM vacancies {self._RESCORE_WHERE} ORDER BY published_at DESC"
            ).fetchall()

    def count_rescore_candidates(self) -> int:
        with self._conn() as conn:
            return conn.execute(f"SELECT COUNT(*) AS cnt FROM vacancies {self._RESCORE_WHERE}").fetchone()["cnt"]

    def mark_status(self, vacancy_id: str, status: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE vacancies SET status=? WHERE id=?", (status, vacancy_id))

    def set_liked(self, vacancy_id: str, liked: bool) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE vacancies SET liked=? WHERE id=?", (int(liked), vacancy_id))

    def set_started_at(self, vacancy_id: str, started_at: str) -> None:
        """Настоящее начало поиска сотрудника (hh: initial_created_at; published_at
        у hh — дата последней переопубликации). Используется в market.py как начало
        срока жизни вакансии вместо published_at."""
        with self._conn() as conn:
            conn.execute("UPDATE vacancies SET started_at = ? WHERE id = ?", (started_at, vacancy_id))

    def set_archived(self, vacancy_id: str, archived: bool, closed_at: str | None = None) -> None:
        """Результат проверки актуальности. Живая — обновляем last_alive_at (и
        сбрасываем archived_at, если вакансия «воскресла»); снятая — при первом
        обнаружении фиксируем archived_at, повторные проверки его не двигают.
        Если источник сам назвал момент закрытия (`closed_at`, SuperJob date_archived) —
        он точнее нашего «увидели снятой»: ставим его и как archived_at, и как
        last_alive_at (интервал нулевой — срок жизни считается точно)."""
        now = now_iso()
        with self._conn() as conn:
            if archived and closed_at:
                conn.execute(
                    "UPDATE vacancies SET archived = 1, archived_at = ?, last_alive_at = ?, "
                    "archive_checked_at = ? WHERE id = ?",
                    (closed_at, closed_at, now, vacancy_id),
                )
            elif archived:
                conn.execute(
                    "UPDATE vacancies SET archived_at = CASE WHEN archived = 1 AND archived_at IS NOT NULL "
                    "THEN archived_at ELSE ? END, archived = 1, archive_checked_at = ? WHERE id = ?",
                    (now, now, vacancy_id),
                )
            else:
                conn.execute(
                    "UPDATE vacancies SET archived = 0, archived_at = NULL, archive_checked_at = ?, "
                    "last_alive_at = ? WHERE id = ?",
                    (now, now, vacancy_id),
                )

    def set_decision(self, vacancy_id: str, decision: str | None, reason: str | None = None) -> None:
        """decision: 'fit' | 'not_fit' | None (сброс решения). reason — необязательное
        объяснение, попадает в подсказку скоринга (см. disagreements())."""
        with self._conn() as conn:
            conn.execute(
                "UPDATE vacancies SET decision=?, decision_reason=? WHERE id=?",
                (decision, reason or None, vacancy_id),
            )

    def mark_digested(self, ids: list[str]) -> None:
        with self._conn() as conn:
            conn.executemany(
                "UPDATE vacancies SET status='digested' WHERE id=? AND status='new'",
                [(i,) for i in ids],
            )

    def get(self, vacancy_id: str) -> sqlite3.Row | None:
        with self._conn() as conn:
            return conn.execute("SELECT * FROM vacancies WHERE id=?", (vacancy_id,)).fetchone()
