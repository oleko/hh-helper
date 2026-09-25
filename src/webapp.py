"""
Веб-интерфейс: просмотр уже посчитанного дайджеста и генерация резюме-заметок
+ сопроводительного письма по клику для выбранной вакансии.

Fetch/score внутри самого обработчика запроса сознательно не выполняются —
реальный прогон score может занимать 15+ минут, а Flask здесь однопоточный
(app.run без threaded=True), так что это подвесило бы весь веб-интерфейс для
всех. Ручной запуск («Запустить сейчас» в /settings, см. settings_run_now)
поэтому идёт через отдельный subprocess (`python -m src.main run-all`) — тем
же путём, что и cron, только по клику вместо расписания. Веб-процесс лишь
стартует его и опрашивает прогресс через /api/pipeline-status.

Сессионный логин (страница /login, куки на подписанной сессии Flask) защищает
доступ, т.к. приложение слушает напрямую по IP VPS — см. предупреждение в
README про отсутствие TLS.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import statistics
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import html as _html

import bleach
from flask import Flask, abort, jsonify, redirect, render_template, request, send_file, session, url_for

log = logging.getLogger("webapp")

from .description_format import structure_flat_text
from .docx_export import build_resume_docx, extract_candidate_name
from .filters import EMPLOYMENT_OPTIONS, EXPERIENCE_OPTIONS, SCHEDULE_OPTIONS
from .geo import CITIES, flatten_hh_areas, flatten_superjob_towns
from .habr_client import HabrApiError, HabrClient
from .trudvsem_client import TrudvsemApiError, TrudvsemClient
from .hh_client import HHApiError, HHClient
from .llm_provider import get_provider
from .main import (
    REASSESS_STOP_SETTING,
    get_filter_selection,
    get_gigachat_config,
    get_hh_config,
    get_openai_config,
    get_priority_metro_lines,
    get_employer_blacklist,
    get_search_queries,
    get_stop_words,
    get_superjob_config,
    get_yandex_config,
    load_career_base,
    load_models_config,
    refresh_vacancy_status,
    stale_minus_word_stats,
)
from .hh_user import AccessForbidden, HHUserClient, HHUserError, NotConnected, resume_to_text, summarize_negotiations
from .market import build_market_index
from .quality import quality_signals, repost_key
from .scorer import build_corrections_note, find_block_reason, get_metro, score_vacancy, vacancy_to_text
from .resume_fetch import ResumeFetchError, fetch_resume_text, parse_resume_url
from .sources import get_full_vacancy, get_vacancy_status, parse_vacancy_url
from .storage import Storage
from .superjob_client import SuperJobApiError, SuperJobClient
from .superjob_client import prefixed_id as sj_prefixed_id
from .tailor import generate_career_base_advice, generate_search_queries, score_resume, tailor_for_vacancy

_SOURCE_ERRORS = (HHApiError, SuperJobApiError, HabrApiError, TrudvsemApiError)

TEMPLATE_DIR = Path(__file__).parent / "templates"

# description от HH — HTML, написанный работодателем. Рендерим его как разметку
# (иначе теги видны буквами), но пропускаем через санитайзер: это чужой ввод,
# доверять ему как "safe" в Jinja напрямую — открытая дверь для XSS.
_ALLOWED_DESCRIPTION_TAGS = [
    "p", "br", "ul", "ol", "li", "strong", "b", "em", "i", "span", "div", "a",
    "h1", "h2", "h3", "h4",
]


def _format_rur(value: float) -> str:
    return f"{round(value):,}".replace(",", " ")


_RECOMMEND_LABELS = {"respond": "Подходит", "consider": "Подумай", "skip": "Пропусти"}
_SOURCE_LABELS = {"hh": "hh.ru", "superjob": "SuperJob", "habr": "Хабр Карьера", "trudvsem": "Работа России"}
PAGE_SIZE = 40


def _trudvsem_description(row) -> str:
    raw = json.loads(row["raw_json"] or "{}")
    desc = raw.get("description")
    if desc:
        text = _html.unescape(bleach.clean(desc.replace("</p>", " </p>"), tags=[], strip=True))
    else:
        snippet = raw.get("snippet") or {}
        text = " ".join(filter(None, [snippet.get("responsibility"), snippet.get("requirement")]))
    return structure_flat_text(text)


def _render_description(raw_html: str | None) -> str:
    if not raw_html:
        return "<p><em>Описание отсутствует.</em></p>"
    return bleach.clean(
        raw_html, tags=_ALLOWED_DESCRIPTION_TAGS, attributes={"a": ["href"]}, strip=True
    )


def _format_salary_range(row) -> str | None:
    lo, hi, currency = row["salary_from"], row["salary_to"], row["currency"]
    if not lo and not hi:
        return None
    label = "₽" if currency == "RUR" else (currency or "")
    if lo and hi:
        return f"{_format_rur(lo)}–{_format_rur(hi)} {label}".strip()
    if lo:
        return f"от {_format_rur(lo)} {label}".strip()
    return f"до {_format_rur(hi)} {label}".strip()


def _row_to_view(row, out_dir: Path | None = None, repost_counts: dict | None = None) -> dict:
    has_tailor = bool(out_dir) and (out_dir / row["id"] / "resume_notes.md").exists()
    repost_count = (repost_counts or {}).get(repost_key(row["employer"], row["name"]), 0)
    return {
        "quality_flags": quality_signals(row, repost_count),
        "has_tailor": has_tailor,
        "id": row["id"],
        "name": row["name"],
        "employer": row["employer"],
        "area": row["area"],
        "score": row["score"],
        "track": row["track"],
        "salary_fit": row["salary_fit"],
        "salary_display": _format_salary_range(row),
        "published_at": row["published_at"],
        "red_flags": json.loads(row["red_flags"] or "[]"),
        "rationale": row["rationale"],
        "recommend": row["recommend"] or "consider",
        "recommend_label": _RECOMMEND_LABELS.get(row["recommend"] or "consider", row["recommend"]),
        "status": row["status"],
        "url": row["alternate_url"] or row["url"],
        "metro_station": row["metro_station"],
        "metro_line": row["metro_line"],
        "metro_priority": bool(row["metro_priority"]),
        "liked": bool(row["liked"]),
        "archived": bool(row["archived"]),
        "archive_checked_at": row["archive_checked_at"],
        "decision": row["decision"],
        "decision_reason": row["decision_reason"],
        "source": row["source"] or "hh",
        "source_label": _SOURCE_LABELS.get(row["source"] or "hh", row["source"]),
        "ats_keywords": json.loads(row["ats_keywords"] or "[]"),
        "requirements": json.loads(row["requirements"] or "[]"),
    }


def create_app(cfg: dict) -> Flask:
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR))

    storage = Storage(cfg["paths"]["db"])
    hh = HHClient(get_hh_config(cfg))
    sj_cfg = get_superjob_config(cfg)
    sj = SuperJobClient(sj_cfg) if sj_cfg else None
    habr = HabrClient()
    trudvsem = TrudvsemClient()
    career_base_path = Path(cfg["paths"]["career_base_md"])
    # словарь, а не голая переменная — чтобы правку через /settings/career-base
    # было видно сразу во всех роутах без перезапуска процесса (нужен mutable
    # контейнер, простое переприсваивание в closure тут не сработает)
    career_state = {"text": load_career_base(str(career_base_path))}
    career_state["candidate_name"] = extract_candidate_name(career_state["text"])
    # models.yaml — не секрет, справочник моделей для /settings; читается один раз
    # при старте (перечень моделей меняется редко, в отличие от career_base)
    models_cfg = load_models_config()
    # плоские справочники городов для /tool/areas — тянутся из API один раз и
    # держатся в памяти процесса (справочники регионов меняются очень редко,
    # перечитывать их на каждый запрос смысла нет; сбрасывается перезапуском serve)
    geo_cache: dict[str, list[dict] | None] = {"hh": None, "superjob": None}
    # .resolve() — важно для send_file (см. vacancy_resume_docx): Flask резолвит
    # относительные пути в send_file от root_path пакета (src/), а не от рабочей
    # директории процесса, так что "./out" тихо ломался на скачивании .docx.
    out_dir = Path(cfg["paths"]["out_dir"]).resolve()
    # получаем конфиг модели по умолчанию один раз при старте — просто чтобы
    # процесс упал сразу при запуске serve, если ключ/folder_id не заданы,
    # а не посреди случайного запроса; сам провайдер на каждый tailor-запрос
    # выбирается заново через get_provider(cfg, "tailor", storage) — модель
    # можно сменить в /settings, пока serve уже работает (см. ниже, как и с
    # линиями метро)
    get_provider(cfg, "tailor")
    # линии метро — настройка, которая может поменяться через /settings, пока
    # серверный процесс уже запущен, поэтому читаем её каждый раз заново из
    # storage, а не кэшируем в closure (в отличие от tailor_provider/career_state)

    w = cfg["webapp"]
    login_user = os.environ.get(w["login_user_env"])
    login_password = os.environ.get(w["login_password_env"])
    if not login_user or not login_password:
        raise SystemExit(
            f"Не заданы {w['login_user_env']}/{w['login_password_env']} в .env — "
            "нужны для входа в веб-интерфейс."
        )
    secret_key = os.environ.get("WEBAPP_SECRET_KEY")
    if not secret_key:
        raise SystemExit(
            "Не задан WEBAPP_SECRET_KEY в .env — нужен для подписи сессии логина "
            "(сгенерировать: python -c \"import secrets; print(secrets.token_hex(32))\")."
        )
    app.secret_key = secret_key
    app.permanent_session_lifetime = timedelta(days=30)
    # За TLS-фронтом (nginx+certbot, см. README "Полноценный деплой") кука сессии
    # должна ходить только по HTTPS — без этого браузер её пришлёт и по случайному
    # HTTP. Включается явным webapp.behind_tls, а не автоопределением: неверная
    # догадка здесь тихо ломает логин, лучше явный флаг.
    app.config["SESSION_COOKIE_SECURE"] = bool(w.get("behind_tls", False))

    @app.before_request
    def require_auth():
        if request.endpoint == "login":
            return
        if not session.get("logged_in"):
            return redirect(url_for("login", next=request.path))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            ok = secrets.compare_digest(username, login_user) and secrets.compare_digest(
                password, login_password
            )
            if ok:
                session.permanent = True
                session["logged_in"] = True
                # next — только относительный путь на этот же сайт (защита от open redirect)
                next_url = request.args.get("next") or ""
                if not next_url.startswith("/") or next_url.startswith("//"):
                    next_url = url_for("index")
                return redirect(next_url)
            return render_template("login.html", page="login", error="Неверный логин или пароль."), 401
        return render_template("login.html", page="login", error=None)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.get("/help")
    def help_page():
        return render_template("help.html", metro_lines=get_priority_metro_lines(storage))

    @app.get("/stats")
    def stats_page():
        rows = storage.count_by_day()
        days = [{"day": r["day"], "count": r["cnt"]} for r in rows]
        salary_values = storage.salary_values()
        salary_stats = None
        salary_buckets = []
        if salary_values:
            salary_stats = {
                "avg": _format_rur(statistics.mean(salary_values)),
                "median": _format_rur(statistics.median(salary_values)),
                "count": len(salary_values),
            }
            bucket_size = 50_000
            counts: dict[int, int] = {}
            for v in salary_values:
                b = int(v // bucket_size)
                counts[b] = counts.get(b, 0) + 1
            salary_buckets = [
                {"label": f"{b * bucket_size // 1000}–{(b + 1) * bucket_size // 1000}к", "count": counts[b]}
                for b in sorted(counts)
            ]

        # динамика по неделям — сколько в среднем стоили вакансии, найденные в
        # ту или иную неделю (по дню первого обнаружения, ISO-неделя)
        week_buckets: dict[str, list[float]] = {}
        for fetched_at, value in storage.salary_values_with_date():
            try:
                d = datetime.fromisoformat(fetched_at)
            except ValueError:
                continue
            iso_year, iso_week, _ = d.isocalendar()
            week_buckets.setdefault(f"{iso_year}-W{iso_week:02d}", []).append(value)
        salary_weekly = [
            {
                "week": w,
                "avg": round(statistics.mean(vals)),
                "avg_display": _format_rur(statistics.mean(vals)),
                "count": len(vals),
            }
            for w, vals in sorted(week_buckets.items())
        ]

        token_days = [
            {"day": r["day"], "total": r["total"] or 0, "prompt": r["prompt"] or 0, "completion": r["completion"] or 0}
            for r in storage.token_usage_by_day()
        ]
        token_totals = {r["provider"]: r["total"] or 0 for r in storage.token_usage_totals()}
        fetch_runs = [
            {"date": (r["started_at"] or "")[:16].replace("T", " "), "message": r["message"]}
            for r in storage.recent_fetch_runs(14)
        ]

        def _yield_view(r, label: str) -> dict:
            scored = r["scored"] or 0
            return {
                "label": label,
                "total": r["total"],
                "scored": scored,
                "fit": r["fit"] or 0,
                "not_fit": r["not_fit"] or 0,
                "unsorted": r["unsorted"] or 0,
                "avg_score": round(r["avg_score"]) if r["avg_score"] is not None else None,
                "fit_rate": round((r["fit"] or 0) / scored * 100) if scored else None,
            }

        source_yield = [
            _yield_view(r, _SOURCE_LABELS.get(r["source"], r["source"])) for r in storage.source_stats()
        ]
        query_yield = [
            _yield_view(r, r["query"]) | {"source_label": _SOURCE_LABELS.get(r["source"], r["source"])}
            for r in storage.query_stats()
        ]

        return render_template(
            "stats.html",
            market=build_market_index(storage.market_rows()),
            fmt_rur=_format_rur,
            source_yield=source_yield,
            query_yield=query_yield,
            days=days,
            salary_stats=salary_stats,
            salary_buckets=salary_buckets,
            salary_weekly=salary_weekly,
            token_days=token_days,
            token_totals=token_totals,
            fetch_runs=fetch_runs,
        )

    @app.context_processor
    def inject_nav_counts():
        # до входа (страница /login) даже не ходим в базу — незачем
        if not session.get("logged_in"):
            return {"nav_counts": None, "update_available": False}
        from .updates import check_for_update

        upd = check_for_update(storage, cfg)  # кэшируется в settings, см. updates.py
        return {
            "nav_counts": storage.count_by_decision(),
            "update_available": upd["available"],
            "update_local": upd.get("local"),
            "update_remote": upd.get("remote"),
            "version": upd.get("local"),
        }

    def _render_list(page: str, decision: str | None):
        status = request.args.get("status") or None
        min_score = request.args.get("min_score", type=int)
        sort = request.args.get("sort") or "score"
        search = (request.args.get("search") or "").strip() or None
        # скрытие снятых с публикации вакансий — только на «Архиве», по умолчанию
        # включено; ?show_archived=1 временно показывает всё (ничего не удалено,
        # просто фильтр отображения, см. storage._scored_where)
        show_archived = request.args.get("show_archived") == "1"
        hide_archived = page == "archive" and not show_archived
        total = storage.count_scored(
            status=status, min_score=min_score, decision=decision, hide_archived=hide_archived, search=search,
        )
        total_pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
        page_num = min(max(request.args.get("page", 1, type=int), 1), total_pages)
        rows = storage.list_scored(
            status=status, min_score=min_score, decision=decision, sort=sort,
            limit=PAGE_SIZE, offset=(page_num - 1) * PAGE_SIZE, hide_archived=hide_archived, search=search,
        )
        repost_counts = storage.repost_counts()
        vacancies = [_row_to_view(r, out_dir, repost_counts) for r in rows]
        pipeline_runs = (
            [dict(r) for r in storage.latest_pipeline_runs(3)] if page == "unsorted" else None
        )
        hidden_archived_count = None
        if page == "archive" and not show_archived:
            total_all = storage.count_scored(status=status, min_score=min_score, decision=decision, search=search)
            hidden_archived_count = total_all - total
        return render_template(
            "list.html",
            page=page,
            vacancies=vacancies,
            status=status or "",
            min_score=min_score or "",
            sort=sort,
            search=search or "",
            page_num=page_num,
            total_pages=total_pages,
            total=total,
            pipeline_runs=pipeline_runs,
            show_archived=show_archived,
            hidden_archived_count=hidden_archived_count,
        )

    @app.get("/")
    def index():
        # главная — рабочая очередь: цель разобрать её до нуля (см. /liked, /archive)
        return _render_list("unsorted", "unsorted")

    @app.get("/liked")
    def liked_page():
        return _render_list("liked", "fit")

    @app.post("/liked/check-actuality")
    def liked_check_actuality():
        """Ручная проверка актуальности всех вакансий «Подходит» у источника —
        то же самое, что ночной check-liked, только по клику и на весь список
        сразу (без пагинации). Синхронно: это просто HTTP-запросы к API без LLM,
        на реальных объёмах (десятки вакансий) укладывается в секунды-десятки
        секунд — в отличие от fetch/score, отдельный subprocess не нужен."""
        rows = storage.list_scored(decision="fit")
        archived_count = 0
        moved_count = 0
        error_count = 0
        for row in rows:
            try:
                status = refresh_vacancy_status(hh, sj, storage, row["id"], row["source"], habr=habr, trudvsem=trudvsem)
                if status["archived"]:
                    archived_count += 1
                if status["moved_to_archive"]:
                    moved_count += 1
            except Exception as e:  # noqa: BLE001
                log.warning("check-actuality: не удалось проверить %s: %s", row["id"], e)
                error_count += 1
        return jsonify({
            "ok": True, "total": len(rows), "archived": archived_count,
            "moved": moved_count, "errors": error_count,
        })

    @app.get("/archive")
    def archive_page():
        return _render_list("archive", "not_fit")

    def _pipeline_busy() -> bool:
        """True, если уже идёт фоновый прогон (fetch/score/check-archive/
        reassess/...) и его не стоит запускать поверх — общий guard для всех
        subprocess-запусков (run-now, archive/check-actuality, archive/reassess),
        не только по стадиям, а по последнему прогону в принципе, иначе можно
        случайно запустить переоценку поверх ещё идущего fetch/score."""
        latest = storage.latest_pipeline_runs(1)
        if not latest or latest[0]["status"] != "running":
            return False
        started = latest[0]["started_at"]
        try:
            stale = (datetime.utcnow() - datetime.fromisoformat(started.replace("+00:00", ""))) > timedelta(minutes=30)
        except ValueError:
            stale = False
        return not stale

    def _run_in_background(command: str) -> None:
        project_root = Path(__file__).resolve().parent.parent
        subprocess.Popen(
            [sys.executable, "-m", "src.main", command],
            cwd=str(project_root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @app.post("/archive/check-actuality")
    def archive_check_actuality():
        """Проверка актуальности всего «Архива» у источника — в отличие от
        /liked/check-actuality (синхронный, там ~десятки вакансий), тут их
        тысячи, поэтому фоновый subprocess + pipeline_runs, как run-now, а не
        прямой HTTP-ответ — см. докстринг файла вверху."""
        if _pipeline_busy():
            abort(409, "Прогон уже выполняется.")
        _run_in_background("check-archive")
        return jsonify({"ok": True})

    @app.get("/archive/reassess/estimate")
    def archive_reassess_estimate():
        """Лёгкая синхронная оценка объёма/стоимости переоценки живого архива —
        под кнопку с confirm() на фронте, до запуска дорогого прогона. Реальные
        цифры (COUNT + средний расход токенов по последним score-вызовам), не
        константы — см. avg_task_tokens в storage.py."""
        count = storage.count_scored(decision="not_fit", hide_archived=True)
        avg_tokens = storage.avg_task_tokens("score")
        est_tokens = int(count * avg_tokens) if avg_tokens else None
        # ~8000 токенов/вакансию наблюдалось на практике идёт минуты-полторы на
        # 100 вакансий при одиночном (не batch) скоринге — грубая, но честная
        # прикидка времени, раз точного счётчика "секунд на вакансию" не ведём.
        est_minutes = round(count * 4 / 60) if count else 0
        return jsonify({
            "ok": True,
            "count": count,
            "est_tokens": est_tokens,
            "est_minutes": est_minutes,
        })

    @app.post("/archive/reassess")
    def archive_reassess():
        """Переоценка живого архива — дорогая LLM-операция (см.
        cmd_reassess_archive), запускается тем же фоновым subprocess-паттерном,
        что и check-actuality/run-now, под общим guard'ом на конкурентный
        прогон (не только по своей стадии — нельзя запускать поверх ещё
        идущего fetch/score)."""
        if _pipeline_busy():
            abort(409, "Прогон уже выполняется.")
        _run_in_background("reassess-archive")
        return jsonify({"ok": True})

    @app.post("/archive/reassess/stop")
    def archive_reassess_stop():
        """Просит выполняющуюся переоценку (cmd_reassess_archive) остановиться
        между вакансиями — через флаг в settings, т.к. фоновый прогон это
        отдельный процесс (subprocess.Popen), убить его напрямую из веб-запроса
        нечем. Уже переоценённые до остановки вакансии остаются как есть —
        каждая сохраняется сразу после своего скоринга, не одной транзакцией
        на весь прогон."""
        storage.set_setting(REASSESS_STOP_SETTING, "1")
        return jsonify({"ok": True})

    @app.post("/settings/stop-words/cleanup-stale")
    def settings_cleanup_stale_stop_words():
        """Точечно пересчитывает только вакансии, отклонённые по минус-слову,
        которого больше нет в активном списке (см. /settings, stale_stop_words) —
        тем же фоновым subprocess-паттерном, что и archive/reassess, под общим
        guard'ом на конкурентный прогон. Останавливается той же кнопкой/флагом
        (REASSESS_STOP_SETTING), что и переоценка архива — это тот же
        cmd_reassess_archive под капотом, просто с фильтром по id."""
        if _pipeline_busy():
            abort(409, "Прогон уже выполняется.")
        _run_in_background("cleanup-stale-stop-words")
        return jsonify({"ok": True})

    @app.get("/settings/rescore/estimate")
    def settings_rescore_estimate():
        """Объём/стоимость пересчёта «Разбора» + «Подходит» — под confirm() на
        кнопке «Сбросить и пересчитать», до запуска дорогого прогона."""
        count = storage.count_rescore_candidates()
        avg_tokens = storage.avg_task_tokens("score")
        return jsonify({
            "ok": True,
            "count": count,
            "est_tokens": int(count * avg_tokens) if avg_tokens else None,
            "est_minutes": round(count * 4 / 60) if count else 0,
        })

    @app.post("/settings/rescore")
    def settings_rescore():
        """Забыть накопленные поправки и пересчитать «Разбор» + «Подходит» (см.
        cmd_rescore_current) — фоновый subprocess под общим guard'ом на
        конкурентный прогон. Останавливается через /archive/reassess/stop."""
        if _pipeline_busy():
            abort(409, "Прогон уже выполняется.")
        _run_in_background("rescore-current")
        return jsonify({"ok": True})

    @app.get("/settings")
    def settings_page():
        backup_keep_count = int(storage.get_setting("backup_keep_count", "7"))
        collection_paused = storage.get_setting("collection_paused") == "1"
        source_hh_enabled = storage.get_setting("source_hh_enabled", "1") == "1"
        source_superjob_enabled = storage.get_setting("source_superjob_enabled", "1") == "1"
        source_habr_enabled = storage.get_setting("source_habr_enabled", "0") == "1"
        source_trudvsem_enabled = storage.get_setting("source_trudvsem_enabled", "0") == "1"
        auto_reject_max_score = int(storage.get_setting("auto_reject_max_score", "40"))
        detailed_scoring = storage.detailed_scoring_enabled()
        search_area = storage.get_setting("search_area", "1")
        search_superjob_town = storage.get_setting("superjob_town", "4")
        search_salary_from = int(storage.get_setting("search_salary_from", "0") or 0)
        include_no_salary = storage.get_setting("include_no_salary", "1") == "1"
        metro_lines_text = "\n".join(get_priority_metro_lines(storage))
        search_queries_text = "\n".join(get_search_queries(storage, cfg))
        stop_words_text = "\n".join(get_stop_words(storage))
        employer_blacklist_text = "\n".join(get_employer_blacklist(storage))
        stale_stop_words = stale_minus_word_stats(storage)
        latest_runs = storage.latest_pipeline_runs(3)
        run_in_progress = any(r["status"] == "running" for r in latest_runs)
        return render_template(
            "settings.html",
            page="settings",
            search_queries_text=search_queries_text,
            stop_words_text=stop_words_text,
            employer_blacklist_text=employer_blacklist_text,
            detailed_scoring=detailed_scoring,
            stale_stop_words={w: len(ids) for w, ids in stale_stop_words.items()},
            stale_stop_words_total=sum(len(ids) for ids in stale_stop_words.values()),
            run_in_progress=run_in_progress,
            backup_keep_count=backup_keep_count,
            collection_paused=collection_paused,
            source_hh_enabled=source_hh_enabled,
            source_superjob_enabled=source_superjob_enabled,
            source_habr_enabled=source_habr_enabled,
            source_trudvsem_enabled=source_trudvsem_enabled,
            auto_reject_max_score=auto_reject_max_score,
            cities=CITIES,
            search_area=search_area,
            search_superjob_town=search_superjob_town,
            search_salary_from=search_salary_from,
            include_no_salary=include_no_salary,
            metro_lines_text=metro_lines_text,
            experience_options=EXPERIENCE_OPTIONS,
            employment_options=EMPLOYMENT_OPTIONS,
            schedule_options=SCHEDULE_OPTIONS,
            filter_experience=get_filter_selection(storage, "experience"),
            filter_employment=get_filter_selection(storage, "employment"),
            filter_schedule=get_filter_selection(storage, "schedule"),
            score_models=models_cfg.get("scoring", []),
            tailor_models=models_cfg.get("tailor", []),
            score_choice=storage.get_setting("llm_score_choice") or _default_llm_choice("score"),
            tailor_choice=storage.get_setting("llm_tailor_choice") or _default_llm_choice("tailor"),
            career_base=career_state["text"],
            gigachat_configured=bool(cfg.get("gigachat")),
            openai_configured=bool(cfg.get("openai")),
            # yandex всегда обязателен (см. get_yandex_config) — остальные опциональны,
            # появляются в списке только если их секция реально есть в config.yaml.
            # Драйвит JS (пинг/обновление каталога моделей) без хардкода имён провайдеров.
            configured_providers=["yandex"] + [p for p in ("gigachat", "openai") if cfg.get(p)],
        )

    def _default_llm_choice(task: str) -> str:
        """"provider:model", который реально используется, пока на /settings ничего
        не выбрано — чтобы дропдаун по умолчанию показывал текущее поведение
        (см. get_provider в llm_provider.py — та же логика вычисления модели)."""
        llm_cfg = cfg.get("llm") or {}
        provider = llm_cfg.get(f"{task}_provider") or llm_cfg.get("provider", "yandex")
        model_key = "scorer_model" if task == "score" else f"{task}_model"
        model = cfg["yandex"][model_key] if provider == "yandex" else (cfg.get(provider) or {}).get(model_key, "")
        return f"{provider}:{model}"

    @app.post("/settings/llm")
    def settings_llm():
        # Валидация структурная (provider:model), а не сверка со статичным
        # models.yaml — дропдауны теперь на загрузке страницы подтягивают живой
        # каталог моделей у провайдера (см. JS в settings.html), там могут быть
        # модели, которых нет в models.yaml.
        for task in ("score", "tailor"):
            choice = request.form.get(f"llm_{task}_choice") or ""
            provider, _, model = choice.partition(":")
            if provider not in ("yandex", "gigachat", "openai") or not model:
                abort(400, f"Неизвестный выбор модели для задачи {task!r}.")
            storage.set_setting(f"llm_{task}_choice", choice)
        return redirect(url_for("settings_page"))

    @app.post("/settings/ping/<provider>")
    def settings_ping(provider):
        """Минимальный реальный запрос к провайдеру — чтобы проверить, что ключ/
        доступ реально работают, не дожидаясь первого fetch/score по расписанию.
        Вызывается через fetch() из settings.html — без перезагрузки страницы."""
        if provider not in ("yandex", "gigachat", "openai"):
            abort(404)
        if provider == "yandex":
            from .yandex_client import ping as yandex_ping

            try:
                ycfg = get_yandex_config(cfg, cfg["yandex"]["scorer_model"])
                ok, msg = yandex_ping(ycfg)
            except SystemExit as e:
                ok, msg = False, str(e)
        elif provider == "gigachat":
            from .gigachat_client import ping as gigachat_ping

            try:
                gcfg = get_gigachat_config(cfg)
                model = (cfg.get("gigachat") or {}).get("scorer_model", "GigaChat-2")
                ok, msg = gigachat_ping(gcfg, model)
            except SystemExit as e:
                ok, msg = False, str(e)
        else:
            from .openai_client import ping as openai_ping

            try:
                ocfg = get_openai_config(cfg)
                model = (cfg.get("openai") or {}).get("scorer_model", "gpt-4o-mini")
                ok, msg = openai_ping(ocfg, model)
            except SystemExit as e:
                ok, msg = False, str(e)
        return jsonify({"ok": ok, "msg": msg[:300]})

    @app.post("/settings/models/list/<provider>")
    def settings_models_list(provider):
        """Реальный каталог моделей аккаунта у провайдера — чтобы сверять
        models.yaml с тем, что провайдер отдаёт по факту, а не гадать."""
        if provider not in ("yandex", "gigachat", "openai"):
            abort(404)
        try:
            if provider == "yandex":
                from .yandex_client import list_models as yandex_list_models

                models = yandex_list_models(get_yandex_config(cfg, cfg["yandex"]["scorer_model"]))
            elif provider == "gigachat":
                from .gigachat_client import list_models as gigachat_list_models

                models = gigachat_list_models(get_gigachat_config(cfg))
            else:
                from .openai_client import list_models as openai_list_models

                models = openai_list_models(get_openai_config(cfg))
            return jsonify({"ok": True, "models": models})
        except SystemExit as e:
            return jsonify({"ok": False, "msg": str(e)})
        except Exception as e:
            return jsonify({"ok": False, "msg": str(e)})

    @app.post("/settings/backup-keep")
    def settings_backup_keep():
        try:
            keep = int(request.form.get("backup_keep_count", ""))
        except ValueError:
            abort(400, "Число копий должно быть целым числом.")
        if keep < 1:
            abort(400, "Число копий должно быть не меньше 1.")
        storage.set_setting("backup_keep_count", str(keep))
        return redirect(url_for("settings_page"))

    @app.post("/settings/auto-reject")
    def settings_auto_reject():
        try:
            threshold = int(request.form.get("auto_reject_max_score", ""))
        except ValueError:
            abort(400, "Порог должен быть целым числом.")
        if not (0 <= threshold <= 100):
            abort(400, "Порог должен быть от 0 до 100.")
        storage.set_setting("auto_reject_max_score", str(threshold))
        return redirect(url_for("settings_page"))

    @app.post("/settings/collection")
    def settings_collection():
        action = request.form.get("action")
        if action not in ("pause", "resume"):
            abort(400)
        storage.set_setting("collection_paused", "1" if action == "pause" else "0")
        return redirect(url_for("settings_page"))

    @app.post("/settings/search")
    def settings_search():
        custom_area = (request.form.get("custom_area") or "").strip()
        if custom_area:
            area, town = custom_area, (request.form.get("custom_town") or "").strip()
        else:
            area, _, town = (request.form.get("city") or "").partition("|")
        if not area.isdigit():
            abort(400, "Регион (HH area id) должен быть числом.")
        storage.set_setting("search_area", area)
        storage.set_setting("superjob_town", town if town.isdigit() else "")

        try:
            salary = int(request.form.get("search_salary_from", "0") or 0)
        except ValueError:
            abort(400, "Зарплатный порог должен быть целым числом.")
        if salary < 0:
            abort(400, "Зарплатный порог не может быть отрицательным.")
        storage.set_setting("search_salary_from", str(salary))

        # чекбокс: если галочка снята, браузер поле вообще не пришлёт → "0"
        storage.set_setting("include_no_salary", "1" if request.form.get("include_no_salary") else "0")

        lines = [ln.strip() for ln in (request.form.get("priority_metro_lines") or "").splitlines() if ln.strip()]
        storage.set_setting("priority_metro_lines", json.dumps(lines, ensure_ascii=False))

        queries = [ln.strip() for ln in (request.form.get("search_queries") or "").splitlines() if ln.strip()]
        if queries:
            storage.set_setting("search_queries", json.dumps(queries, ensure_ascii=False))

        # минус-слова: пустой ввод — валидное «фильтра нет», сохраняем [] (в
        # отличие от search_queries, где пустой ввод игнорируется)
        stop_words = [ln.strip() for ln in (request.form.get("stop_words") or "").splitlines() if ln.strip()]
        storage.set_setting("stop_words", json.dumps(stop_words, ensure_ascii=False))

        employer_blacklist = [
            ln.strip() for ln in (request.form.get("employer_blacklist") or "").splitlines() if ln.strip()
        ]
        storage.set_setting("employer_blacklist", json.dumps(employer_blacklist, ensure_ascii=False))

        for category, options in (
            ("experience", EXPERIENCE_OPTIONS),
            ("employment", EMPLOYMENT_OPTIONS),
            ("schedule", SCHEDULE_OPTIONS),
        ):
            valid_keys = {o["key"] for o in options}
            selected = [k for k in request.form.getlist(f"filter_{category}") if k in valid_keys]
            storage.set_setting(f"filter_{category}", json.dumps(selected, ensure_ascii=False))
        return redirect(url_for("settings_page"))

    @app.post("/settings/search-queries/generate")
    def settings_search_queries_generate():
        """Черновик поисковых фраз по карьерной базе через tailor-провайдер (ту
        же тяжёлую модель, что пишет резюме/письма) — результат только
        подставляется в textarea на фронте, не сохраняется автоматически."""
        try:
            provider = get_provider(cfg, "tailor", storage)
            queries = generate_search_queries(provider, career_state["text"])
            storage.record_token_usage(provider.name, "tailor", provider.last_usage)
            return jsonify({"ok": True, "queries": queries})
        except SystemExit as e:
            return jsonify({"ok": False, "msg": str(e)})
        except Exception as e:
            return jsonify({"ok": False, "msg": str(e)})

    @app.post("/settings/run-now")
    def settings_run_now():
        """Запускает fetch→score→digest в отдельном процессе (то же самое, что
        cron), не блокируя веб-запрос — см. докстринг файла вверху."""
        if _pipeline_busy():
            abort(409, "Прогон уже выполняется.")
        _run_in_background("run-all")
        return jsonify({"ok": True})

    @app.get("/api/pipeline-status")
    def api_pipeline_status():
        runs = storage.latest_pipeline_runs(3)
        return jsonify([
            {
                "stage": r["stage"],
                "status": r["status"],
                "done": r["done"],
                "total": r["total"],
                "message": r["message"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
            }
            for r in runs
        ])

    @app.post("/settings/sources")
    def settings_sources():
        source = request.form.get("source")
        action = request.form.get("action")
        if source not in ("hh", "superjob", "habr", "trudvsem") or action not in ("enable", "disable"):
            abort(400)
        storage.set_setting(f"source_{source}_enabled", "1" if action == "enable" else "0")
        return redirect(url_for("settings_page"))

    @app.post("/settings/detailed-scoring")
    def settings_detailed_scoring():
        action = request.form.get("action")
        if action not in ("enable", "disable"):
            abort(400)
        storage.set_setting("detailed_scoring", "1" if action == "enable" else "0")
        return redirect(url_for("settings_page"))

    @app.post("/settings/career-base")
    def settings_career_base():
        text = request.form.get("career_base", "")
        if not text.strip():
            abort(400, "Карьерная база не может быть пустой.")
        career_base_path.write_text(text, encoding="utf-8")
        career_state["text"] = text
        career_state["candidate_name"] = extract_candidate_name(text)
        return redirect(url_for("settings_page"))

    _CAREER_ADVICE_SAMPLE_LIMIT = 40

    @app.post("/settings/career-base/advice")
    def settings_career_base_advice():
        """Совет по правке карьерной базы: обзор вакансий «Подходит» через
        tailor-провайдер (та же тяжёлая модель, что пишет резюме/письма) — как
        и черновик поисковых фраз выше, результат только показывается, ничего
        не сохраняет и не правит в career_base.md автоматически."""
        rows = storage.list_scored(decision="fit")  # sort="score" по умолчанию — сильнейшие вперёд
        if not rows:
            return jsonify({"ok": False, "msg": "Пока нет ни одной вакансии «Подходит» — не с чем сравнивать."})
        sample = rows[:_CAREER_ADVICE_SAMPLE_LIMIT]
        lines = []
        for r in sample:
            red_flags = ", ".join(json.loads(r["red_flags"] or "[]")) or "—"
            rationale = (r["rationale"] or "").strip().replace("\n", " ")
            if len(rationale) > 200:
                rationale = rationale[:200] + "…"
            lines.append(
                f"- {r['name']} ({r['employer'] or '—'}), score={r['score']}, track={r['track'] or '?'}, "
                f"ЗП: {r['salary_fit'] or 'не указана'}, флаги: {red_flags}\n  Обоснование: {rationale}"
            )
        summary = "\n".join(lines)
        try:
            provider = get_provider(cfg, "tailor", storage)
            advice = generate_career_base_advice(provider, career_state["text"], summary)
            storage.record_token_usage(provider.name, "tailor", provider.last_usage)
            return jsonify({
                "ok": True,
                "advice": advice,
                "sample_size": len(sample),
                "total_fit": len(rows),
            })
        except SystemExit as e:
            return jsonify({"ok": False, "msg": str(e)})
        except Exception as e:
            return jsonify({"ok": False, "msg": str(e)})

    @app.get("/tool/areas")
    def areas_lookup():
        q = (request.args.get("q") or "").strip()
        hh_results: list[dict] = []
        sj_results: list[dict] = []
        if q:
            if geo_cache["hh"] is None:
                geo_cache["hh"] = flatten_hh_areas(hh.get_areas())
            if sj is not None and geo_cache["superjob"] is None:
                geo_cache["superjob"] = flatten_superjob_towns(sj.get_towns())
            ql = q.lower()
            hh_results = [a for a in geo_cache["hh"] if ql in a["name"].lower()][:40]
            if geo_cache["superjob"]:
                sj_results = [t for t in geo_cache["superjob"] if ql in t["name"].lower()][:40]
        return render_template("areas.html", page="tool", q=q, hh_results=hh_results, sj_results=sj_results)

    def _generate_tailor_files(vacancy_id: str, text: str) -> bool:
        """Общий код генерации 4 файлов (notes/resume_full/letter/docx) —
        используется и обычной кнопкой на карточке, и инструментом "вакансия
        по ссылке" (см. score_url_submit). Возвращает True, если resume.docx
        тоже успешно перезаписан; False — текст (notes/resume_full/letter,
        уже отрендеренные на странице) сохранён, но .docx не обновился —
        см. try/except ниже, вызывающие превращают это в предупреждение,
        не в падение запроса."""
        provider = get_provider(cfg, "tailor", storage)
        notes, resume_full, letter = tailor_for_vacancy(provider, career_state["text"], text)
        storage.record_token_usage(provider.name, "tailor", provider.last_usage)
        v_out_dir = out_dir / vacancy_id
        v_out_dir.mkdir(parents=True, exist_ok=True)
        (v_out_dir / "resume_notes.md").write_text(notes, encoding="utf-8")
        (v_out_dir / "resume_full.md").write_text(resume_full, encoding="utf-8")
        (v_out_dir / "cover_letter.txt").write_text(letter, encoding="utf-8")
        (v_out_dir / "vacancy.txt").write_text(text, encoding="utf-8")
        try:
            build_resume_docx(resume_full, career_state["candidate_name"]).save(v_out_dir / "resume.docx")
            return True
        except OSError as e:
            # самый частый случай — resume.docx открыт в Word (или похожей
            # программе) на машине, где запущено приложение: Windows держит на
            # открытом файле эксклюзивную блокировку записи, .save() падает с
            # PermissionError. Токены уже потрачены и текст уже сохранён —
            # ронять весь запрос из-за одного не перезаписавшегося .docx
            # не стоит, вызывающие покажут предупреждение вместо падения.
            log.warning("Не удалось перезаписать resume.docx для %s: %s", vacancy_id, e)
            return False

    @app.get("/vacancy/<vacancy_id>")
    def vacancy_detail(vacancy_id: str):
        row = storage.get(vacancy_id)
        if row is None:
            abort(404)
        unavailable_notice = None
        if row["source"] == "trudvsem":
            # у «Работы России» нет карточки по id — полный текст уже лежит в raw_json
            # из выдачи, это штатный путь, а не «вакансия удалена», поэтому без предупреждения
            description_html = _trudvsem_description(row)
        else:
            try:
                full = get_full_vacancy(hh, sj, vacancy_id, row["source"], habr=habr, trudvsem=trudvsem)
                description_html = _render_description(full.get("description"))
            except _SOURCE_ERRORS as e:
                # вакансия могла быть удалена с сайта-источника целиком (не просто
                # в архиве) — тогда карточку по API уже не получить никогда.
                # Показываем то, что уже сохранено, вместо падения с 500.
                log.warning("Не удалось получить %s (%s): %s", vacancy_id, row["source"], e)
                saved_text_path = out_dir / vacancy_id / "vacancy.txt"
                if saved_text_path.exists():
                    saved_text = saved_text_path.read_text(encoding="utf-8")
                    description_html = f"<pre style='white-space:pre-wrap'>{bleach.clean(saved_text)}</pre>"
                else:
                    raw = json.loads(row["raw_json"] or "{}")
                    snippet = raw.get("snippet") or {}
                    snippet_text = " ".join(
                        filter(None, [snippet.get("requirement"), snippet.get("responsibility")])
                    )
                    description_html = (
                        structure_flat_text(snippet_text) if snippet_text else "<p><em>Нет сохранённого текста.</em></p>"
                    )
                unavailable_notice = "Не удалось получить полное описание с источника — вакансия, вероятно, удалена или в архиве. Показан сохранённый вариант."
        notes_path = out_dir / vacancy_id / "resume_notes.md"
        resume_full_path = out_dir / vacancy_id / "resume_full.md"
        letter_path = out_dir / vacancy_id / "cover_letter.txt"
        docx_path = out_dir / vacancy_id / "resume.docx"
        notes = notes_path.read_text(encoding="utf-8") if notes_path.exists() else None
        resume_full = resume_full_path.read_text(encoding="utf-8") if resume_full_path.exists() else None
        letter = letter_path.read_text(encoding="utf-8") if letter_path.exists() else None
        return render_template(
            "detail.html",
            v=_row_to_view(row, out_dir, storage.repost_counts()),
            description_html=description_html,
            unavailable_notice=unavailable_notice,
            docx_warning=request.args.get("docx_warning") == "1",
            notes=notes,
            resume_full=resume_full,
            letter=letter,
            has_docx=docx_path.exists(),
        )

    @app.post("/vacancy/<vacancy_id>/tailor")
    def vacancy_tailor(vacancy_id: str):
        row = storage.get(vacancy_id)
        if row is None:
            abort(404)
        try:
            if row["source"] == "trudvsem":
                full = json.loads(row["raw_json"] or "{}")
            else:
                full = get_full_vacancy(hh, sj, vacancy_id, row["source"], habr=habr, trudvsem=trudvsem)
            text = vacancy_to_text(full, get_priority_metro_lines(storage))
        except _SOURCE_ERRORS as e:
            log.warning("Не удалось получить %s (%s): %s", vacancy_id, row["source"], e)
            saved_text_path = out_dir / vacancy_id / "vacancy.txt"
            if not saved_text_path.exists():
                abort(
                    400,
                    "Вакансия недоступна на источнике (удалена/архив), а сохранённого текста "
                    "нет — резюме и письмо сгенерировать не из чего.",
                )
            text = saved_text_path.read_text(encoding="utf-8")
        docx_ok = _generate_tailor_files(vacancy_id, text)
        return redirect(url_for("vacancy_detail", vacancy_id=vacancy_id, docx_warning=None if docx_ok else "1"))

    @app.get("/vacancy/<vacancy_id>/resume.docx")
    def vacancy_resume_docx(vacancy_id: str):
        row = storage.get(vacancy_id)
        if row is None:
            abort(404)
        docx_path = out_dir / vacancy_id / "resume.docx"
        if not docx_path.exists():
            abort(404, "Резюме ещё не сгенерировано — сначала «Подготовить резюме и письмо».")
        safe_name = "".join(c for c in (row["name"] or "vacancy") if c.isalnum() or c in " -_").strip()
        download_name = f"Резюме_{safe_name}_{vacancy_id}.docx"[:120]
        return send_file(docx_path, as_attachment=True, download_name=download_name)

    @app.post("/vacancy/<vacancy_id>/status")
    def vacancy_status(vacancy_id: str):
        status = request.form.get("status")
        if status not in ("interested", "skip", "applied", "new"):
            abort(400)
        storage.mark_status(vacancy_id, status)
        if status == "applied":
            # откликнулся — значит точно "подходит", нельзя оставлять в очереди
            # разбора или числить в архиве "не подходит"
            storage.set_decision(vacancy_id, "fit")
            storage.set_liked(vacancy_id, True)
        return redirect(url_for("vacancy_detail", vacancy_id=vacancy_id))

    @app.post("/vacancy/<vacancy_id>/decide")
    def vacancy_decide(vacancy_id: str):
        decision = request.form.get("decision")
        if decision not in ("fit", "not_fit", "clear"):
            abort(400)
        reason = (request.form.get("reason") or "").strip() or None
        storage.set_decision(vacancy_id, None if decision == "clear" else decision, reason)
        # "подходит"/"по душе" — одно и то же, не два разных понятия; liked
        # заодно решает, какие вакансии check-liked проверяет на актуальность.
        # skip == "не подходит" по той же логике.
        if decision == "fit":
            storage.set_liked(vacancy_id, True)
        elif decision == "not_fit":
            storage.set_liked(vacancy_id, False)
            storage.mark_status(vacancy_id, "skip")
        # AJAX со списка (кнопки лайк/дизлайк в /) — отдаём JSON, страница сама
        # убирает строку и обновляет счётчики в шапке без перезагрузки.
        if request.form.get("ajax"):
            return jsonify({
                "ok": True,
                "decision": None if decision == "clear" else decision,
                "counts": storage.count_by_decision(),
            })
        # с карточки: «не подходит» → сразу в очередь «Разбор» (к следующей вакансии);
        # «подходит»/«вернуть» → назад туда, откуда пришли (обычно та же карточка).
        if decision == "not_fit":
            return redirect(url_for("index"))
        return redirect(request.referrer or url_for("vacancy_detail", vacancy_id=vacancy_id))

    @app.post("/vacancy/<vacancy_id>/check")
    def vacancy_check(vacancy_id: str):
        row = storage.get(vacancy_id)
        if row is None:
            abort(404)
        refresh_vacancy_status(hh, sj, storage, vacancy_id, row["source"], habr=habr, trudvsem=trudvsem)
        return redirect(url_for("vacancy_detail", vacancy_id=vacancy_id))

    @app.post("/vacancy/<vacancy_id>/reassess")
    def vacancy_reassess(vacancy_id: str):
        """Переоценивает одну конкретную вакансию прямо сейчас — один
        синхронный вызов модели (пара секунд), в отличие от массовой
        /archive/reassess. Для случая "не хочу ждать/оплачивать переоценку
        всего архива ради одной вакансии". Тот же путь, что и cmd_reassess_archive
        построчно: минус-слова бесплатно, иначе score_vacancy(); если вакансия
        была в «Архиве» и новый score перевалил порог — возвращается в «Разбор»."""
        row = storage.get(vacancy_id)
        if row is None:
            abort(404)
        try:
            full = get_full_vacancy(hh, sj, vacancy_id, row["source"], habr=habr, trudvsem=trudvsem)
        except _SOURCE_ERRORS as e:
            log.warning("Переоценка %s: не удалось получить полную карточку (%s), использую сохранённые данные.", vacancy_id, e)
            full = json.loads(row["raw_json"] or "{}")
        priority_lines = get_priority_metro_lines(storage)
        text = vacancy_to_text(full, priority_lines)
        station, line = get_metro(full)
        metro = {"station": station, "line": line, "priority": bool(line and line in priority_lines)}

        stop_words = [w.lower() for w in get_stop_words(storage)]
        hit = find_block_reason(
            text, (full.get("employer") or {}).get("name"), stop_words, get_employer_blacklist(storage)
        )
        returned_to_unsorted = False
        if hit is not None:
            storage.save_score(
                vacancy_id,
                {
                    "fit_score": 0,
                    "track": "B",
                    "salary_fit": "не указана",
                    "red_flags": [hit],
                    "rationale": f"Автоотсев: {hit} (ручная переоценка).",
                    "recommend": "skip",
                    "ats_keywords": [],
                },
                metro,
            )
            if row["decision"] == "not_fit":
                # решение не меняется, но обновляем причину — иначе на карточке
                # так и висело бы старое "минус-слово: X" даже после переоценки
                storage.set_decision(vacancy_id, "not_fit", hit)
        else:
            corrections_note = build_corrections_note(storage.disagreements())
            provider = get_provider(cfg, "score", storage)
            result = score_vacancy(
                provider, career_state["text"], text, corrections_note, detailed=storage.detailed_scoring_enabled()
            )
            storage.record_token_usage(provider.name, "score", provider.last_usage)
            storage.save_score(vacancy_id, result, metro)
            fit_score = result.get("fit_score")
            auto_reject_max = int(storage.get_setting("auto_reject_max_score", "40"))
            if row["decision"] == "not_fit" and fit_score is not None and fit_score > auto_reject_max:
                storage.set_decision(vacancy_id, None, f"переоценка вручную: fit_score {fit_score} > {auto_reject_max}")
                returned_to_unsorted = True
            elif row["decision"] == "not_fit" and fit_score is not None:
                # остаётся в архиве, но причина обновляется на актуальную, а не
                # на текст самой первой оценки (см. комментарий у минус-слова выше)
                storage.set_decision(vacancy_id, "not_fit", f"переоценка вручную: fit_score {fit_score} ≤ {auto_reject_max}")
        if request.form.get("ajax"):
            return jsonify({"ok": True, "returned_to_unsorted": returned_to_unsorted})
        return redirect(url_for("vacancy_detail", vacancy_id=vacancy_id))

    def _manual_url_vacancies() -> list[dict]:
        return [_row_to_view(r, out_dir) for r in storage.list_by_origin("manual_url")]

    @app.get("/tool/score-url")
    def score_url_form():
        return render_template("score_url.html", page="tool", manual_url_vacancies=_manual_url_vacancies())

    @app.post("/tool/score-url")
    def score_url_submit():
        url = (request.form.get("url") or "").strip()
        parsed = parse_vacancy_url(url) if url else None
        if parsed is None:
            return render_template(
                "score_url.html",
                page="tool",
                url=url,
                error="Не распознал ссылку — нужна прямая ссылка на вакансию hh.ru "
                "(hh.ru/vacancy/<id>) или superjob.ru (.../vakansii/...-<id>.html).",
                manual_url_vacancies=_manual_url_vacancies(),
            )
        source, native = parsed
        vacancy_id = native if source == "hh" else sj_prefixed_id(native)
        try:
            full = get_full_vacancy(hh, sj, vacancy_id, source, habr=habr, trudvsem=trudvsem)
        except _SOURCE_ERRORS as e:
            return render_template(
                "score_url.html", page="tool", url=url,
                error=f"Не удалось получить вакансию с {_SOURCE_LABELS.get(source, source)}: {e}",
                manual_url_vacancies=_manual_url_vacancies(),
            )
        row = storage.get(vacancy_id)
        if row is None:
            storage.upsert_vacancy(full, source=source, origin="manual_url")
            row = storage.get(vacancy_id)
        priority_lines = get_priority_metro_lines(storage)
        text = vacancy_to_text(full, priority_lines)
        # тот же путь, что и обычный cmd_score: сначала минус-слова (бесплатно,
        # без похода в LLM), иначе скоринг + автоотсев по тому же порогу —
        # вакансия по ссылке ведёт себя как вакансии из обычного сбора (см.
        # комментарий у origin в storage.py). Пересчитываем ВСЕГДА, а не только
        # для ещё не оценённых — иначе повторная отправка той же ссылки (или
        # ссылки на вакансию, которая уже была подобрана обычным сбором) молча
        # показывала старый результат, посчитанный ещё при старых настройках
        # (например, по минус-слову, которое с тех пор убрали из списка).
        # Существующее решение человека (fit/not_fit) не перезаписываем волюнтаристски
        # автоотсевом — та же защита, что и в vacancy_reassess: автоматика может
        # только вернуть в «Разбор» ранее отклонённую по старым правилам вакансию,
        # но никогда не пометит «не подходит» то, что уже разобрано руками.
        had_decision = row["decision"]
        station, line = get_metro(full)
        metro = {"station": station, "line": line, "priority": bool(line and line in priority_lines)}
        stop_words = [w.lower() for w in get_stop_words(storage)]
        hit = find_block_reason(
            text, (full.get("employer") or {}).get("name"), stop_words, get_employer_blacklist(storage)
        )
        if hit is not None:
            storage.save_score(
                vacancy_id,
                {
                    "fit_score": 0,
                    "track": "B",
                    "salary_fit": "не указана",
                    "red_flags": [hit],
                    "rationale": f"Автоотсев: {hit}.",
                    "recommend": "skip",
                    "ats_keywords": [],
                },
                metro,
            )
            if had_decision is None:
                storage.set_decision(vacancy_id, "not_fit", hit)
                storage.set_liked(vacancy_id, False)
                storage.mark_status(vacancy_id, "skip")
            elif had_decision == "not_fit":
                # решение не меняется (уже было отклонено), но обновляем причину —
                # иначе на карточке так и висело бы старое "минус-слово: X", даже
                # если сейчас сработало другое слово или то же самое
                storage.set_decision(vacancy_id, "not_fit", hit)
        else:
            corrections_note = build_corrections_note(storage.disagreements())
            provider = get_provider(cfg, "score", storage)
            result = score_vacancy(
                provider, career_state["text"], text, corrections_note, detailed=storage.detailed_scoring_enabled()
            )
            storage.record_token_usage(provider.name, "score", provider.last_usage)
            storage.save_score(vacancy_id, result, metro)
            fit_score = result.get("fit_score")
            auto_reject_max = int(storage.get_setting("auto_reject_max_score", "40"))
            if had_decision is None:
                if fit_score is not None and fit_score <= auto_reject_max:
                    storage.set_decision(
                        vacancy_id, "not_fit", f"автоматически: fit_score {fit_score} ≤ {auto_reject_max}"
                    )
                    storage.set_liked(vacancy_id, False)
                    storage.mark_status(vacancy_id, "skip")
            elif had_decision == "not_fit":
                if fit_score is not None and fit_score > auto_reject_max:
                    storage.set_decision(
                        vacancy_id, None, f"переоценка по ссылке: fit_score {fit_score} > {auto_reject_max}"
                    )
                elif fit_score is not None:
                    # остаётся в архиве, но причина обновляется на актуальную —
                    # без этого decision_reason навсегда застревал бы на тексте
                    # причины самой первой оценки (например, давно снятого
                    # минус-слова), даже когда score теперь пересчитан честно
                    storage.set_decision(
                        vacancy_id, "not_fit", f"переоценка по ссылке: fit_score {fit_score} ≤ {auto_reject_max}"
                    )
        return redirect(url_for("vacancy_detail", vacancy_id=vacancy_id))

    def _resume_history_view() -> list[dict]:
        """Полная история проверок для /tool/score-resume — result_json уже
        хранит весь ответ модели (см. storage.save_resume_score), так что
        рекомендации/сильные и слабые стороны прошлых проверок тоже доступны
        сразу, без повторного похода к LLM — просто разворачиваем JSON."""
        rows = storage.list_resume_scores()
        views = []
        for r in rows:
            try:
                parsed = json.loads(r["result_json"] or "{}")
            except json.JSONDecodeError:
                parsed = {}
            views.append({
                "scored_at": r["scored_at"],
                "url": r["url"],
                "overall_score": r["overall_score"],
                "ats_readability": r["ats_readability"],
                "resume_title": parsed.get("resume_title") or "Резюме без названия",
                "strengths": parsed.get("strengths") or [],
                "weaknesses": parsed.get("weaknesses") or [],
                "missing_from_career_base": parsed.get("missing_from_career_base") or [],
                "suggestions": parsed.get("suggestions") or [],
                "red_flags": parsed.get("red_flags") or [],
            })
        return views

    @app.get("/tool/score-resume")
    def score_resume_form():
        return render_template("score_resume.html", page="tool_resume", history=_resume_history_view())

    @app.post("/tool/score-resume")
    def score_resume_submit():
        """Оценка резюме по прямой публичной ссылке hh.ru — без OAuth, страница
        резюме читается как обычный HTML (см. resume_fetch.py: официальный API
        не даёт токеном приложения доступ к чужому/своему резюме, только
        персональная авторизация, которой в проекте нет). Синхронно, один вызов
        модели — как и /tool/score-url, не фоновый пайплайн.

        Каждая отправка добавляет строку в историю (см. storage.save_resume_score),
        не перезаписывает предыдущую — так можно показать прогресс между
        повторными проверками одного и того же резюме (resume_hash из ссылки)."""
        url = (request.form.get("url") or "").strip()
        resume_hash = parse_resume_url(url) if url else None
        if resume_hash is None:
            return render_template(
                "score_resume.html", page="tool_resume", url=url, history=_resume_history_view(),
                error="Не распознал ссылку — нужна прямая ссылка на резюме hh.ru (hh.ru/resume/<hash>).",
            )
        try:
            text = fetch_resume_text(url, cfg["hh"]["user_agent"])
        except ResumeFetchError as e:
            return render_template(
                "score_resume.html", page="tool_resume", url=url, history=_resume_history_view(),
                error=f"Не удалось получить резюме: {e}",
            )
        try:
            provider = get_provider(cfg, "tailor", storage)
            result = score_resume(provider, text, career_state["text"])
            storage.record_token_usage(provider.name, "tailor", provider.last_usage)
        except SystemExit as e:
            return render_template(
                "score_resume.html", page="tool_resume", url=url, history=_resume_history_view(), error=str(e),
            )
        except Exception as e:  # noqa: BLE001 — единичный вызов модели, не фоновый прогон со своим протоколом ошибок
            return render_template(
                "score_resume.html", page="tool_resume", url=url, history=_resume_history_view(), error=str(e),
            )

        storage.save_resume_score(resume_hash, url, result)
        prior_attempts = storage.resume_score_history(resume_hash)  # [0] — только что сохранённая
        progress = None
        if (
            len(prior_attempts) > 1
            and prior_attempts[0]["overall_score"] is not None
            and prior_attempts[1]["overall_score"] is not None
        ):
            progress = prior_attempts[0]["overall_score"] - prior_attempts[1]["overall_score"]
        return render_template(
            "score_resume.html", page="tool_resume", url=url, result=result,
            attempt_number=len(prior_attempts), progress=progress, history=_resume_history_view(),
        )

    # ---- вход через hh.ru и данные пользователя (резюме, отклики) ----

    hh_user = HHUserClient(get_hh_config(cfg), storage)

    def _hh_redirect_uri() -> str:
        # адрес возврата должен один в один совпадать с тем, что записан в приложении на
        # dev.hh.ru; за nginx Flask видит http, поэтому схему берём из behind_tls
        scheme = "https" if w.get("behind_tls") else request.scheme
        return f"{scheme}://{request.host}{url_for('hh_oauth_callback')}"

    @app.get("/auth/hh/login")
    def hh_oauth_login():
        state = secrets.token_urlsafe(24)
        session["hh_oauth_state"] = state
        return redirect(hh_user.authorize_url(_hh_redirect_uri(), state))

    @app.get("/auth/hh/callback")
    def hh_oauth_callback():
        expected = session.pop("hh_oauth_state", None)
        got = request.args.get("state", "")
        if request.args.get("error"):
            return redirect(url_for("hh_page", err=f"hh.ru вернул ошибку: {request.args.get('error')}"))
        if not expected or not hmac.compare_digest(expected, got):
            return redirect(url_for("hh_page", err="Не сошёлся параметр state — начни вход заново."))
        code = request.args.get("code")
        if not code:
            return redirect(url_for("hh_page", err="hh.ru не прислал код авторизации."))
        try:
            hh_user.exchange_code(code, _hh_redirect_uri())
        except HHUserError as e:
            return redirect(url_for("hh_page", err=str(e)))
        return redirect(url_for("hh_page", msg="Вход через hh.ru выполнен."))

    @app.post("/auth/hh/disconnect")
    def hh_oauth_disconnect():
        hh_user.disconnect()
        return redirect(url_for("hh_page", msg="Отключено: токен hh.ru удалён из базы."))

    @app.get("/hh")
    def hh_page():
        ctx: dict = {
            "page": "hh", "connected": hh_user.connected(), "redirect_uri": _hh_redirect_uri(),
            "msg": request.args.get("msg"), "errors": [request.args["err"]] if request.args.get("err") else [],
            "me": None, "resumes": [], "funnel": None, "negotiations": [],
        }
        if ctx["connected"]:
            try:
                ctx["me"] = hh_user.me()
                ctx["resumes"] = hh_user.my_resumes()
            except NotConnected as e:
                ctx["connected"] = False
                ctx["errors"].append(str(e))
            except AccessForbidden:
                ctx["forbidden"] = True
            except HHUserError as e:
                ctx["errors"].append(str(e))
        if ctx["connected"] and not ctx.get("forbidden"):
            try:
                items = hh_user.negotiations()
                ctx["funnel"] = summarize_negotiations(items)
                rows = []
                for it in sorted(items, key=lambda x: x.get("updated_at") or "", reverse=True)[:40]:
                    vac = it.get("vacancy") or {}
                    vid = str(vac.get("id") or "")
                    rows.append({
                        "name": vac.get("name"), "employer": (vac.get("employer") or {}).get("name"),
                        "state": (it.get("state") or {}).get("name") or (it.get("state") or {}).get("id"),
                        "viewed": bool(it.get("viewed_by_opponent")), "updated": (it.get("updated_at") or "")[:10],
                        "known": bool(vid and storage.get(vid)), "id": vid,
                        "url": vac.get("alternate_url"),
                    })
                ctx["negotiations"] = rows
            except AccessForbidden:
                ctx["forbidden"] = True
            except HHUserError as e:
                ctx["errors"].append(f"Отклики: {e}")
        return render_template("hh_account.html", **ctx)

    @app.post("/hh/resume/<resume_id>/score")
    def hh_resume_score(resume_id: str):
        """Оценка своего резюме по данным API (без публичной ссылки, работает и для
        скрытых резюме) — тот же скоринг и та же история, что и на «Оценке резюме»."""
        try:
            data = hh_user.resume(resume_id)
        except HHUserError as e:
            return redirect(url_for("hh_page", err=str(e)))
        url = data.get("alternate_url") or f"https://hh.ru/resume/{resume_id}"
        try:
            provider = get_provider(cfg, "tailor", storage)
            result = score_resume(provider, resume_to_text(data), career_state["text"])
            storage.record_token_usage(provider.name, "tailor", provider.last_usage)
        except Exception as e:  # noqa: BLE001 — единичный вызов модели
            return redirect(url_for("hh_page", err=f"Не удалось оценить резюме: {e}"))
        storage.save_resume_score(resume_id, url, result)
        attempts = storage.resume_score_history(resume_id)
        progress = None
        if len(attempts) > 1 and attempts[0]["overall_score"] is not None and attempts[1]["overall_score"] is not None:
            progress = attempts[0]["overall_score"] - attempts[1]["overall_score"]
        return render_template(
            "score_resume.html", page="tool_resume", url=url, result=result,
            attempt_number=len(attempts), progress=progress, history=_resume_history_view(),
        )

    @app.post("/hh/resume/<resume_id>/publish")
    def hh_resume_publish(resume_id: str):
        try:
            ok, message = hh_user.publish_resume(resume_id)
        except HHUserError as e:
            ok, message = False, str(e)
        return redirect(url_for("hh_page", **({"msg": message} if ok else {"err": message})))

    return app
