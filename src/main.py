"""
Точка входа. Команды:

  python -m src.main fetch        — тянет вакансии с hh.ru по фильтрам из config.yaml
  python -m src.main score        — оценивает новые вакансии через YandexGPT
  python -m src.main digest       — печатает/сохраняет markdown-дайджест топ-вакансий
  python -m src.main run-all      — fetch → score → digest одним вызовом (то же самое,
                                     что кнопка «Запустить сейчас» в /settings)
  python -m src.main mark <id> <status>   — interested / skip / applied
  python -m src.main tailor <id>          — резюме (md+docx) + сопроводительное письмо
  python -m src.main dictionaries         — сохраняет areas/professional_roles в out/,
                                             чтобы свериться с id для config.yaml
  python -m src.main serve                — веб-интерфейс: список вакансий + tailor по клику
  python -m src.main check-liked          — проверяет актуальность вакансий, отмеченных «по душе»
  python -m src.main check-archive        — то же самое для «Архива» (decision=not_fit)
  python -m src.main reassess-archive     — переоценивает живой (не снятый с публикации) архив,
                                             подходящие по новому score возвращает в «Разбор»
  python -m src.main cleanup-stale-stop-words — точечно пересчитывает только вакансии,
                                             отклонённые по минус-слову, которого больше
                                             нет в активном списке (см. /settings)
  python -m src.main rescore-current      — забыть поправки и пересчитать «Разбор» + «Подходит»
                                             (кнопка «Сбросить и пересчитать» в /settings)
  python -m src.main check-stale          — ночная проверка актуальности «Архива» порциями
                                             (не проверенные / давно проверенные; см. cron)
  python -m src.main backup               — резервная копия БД в ./backups/, хранит последние 7

Типичный сценарий (например, из cron раз в день):
  python -m src.main fetch && python -m src.main score && python -m src.main digest
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

import yaml
from dotenv import load_dotenv

from .filters import (
    EMPLOYMENT_OPTIONS,
    EXPERIENCE_OPTIONS,
    SCHEDULE_OPTIONS,
    hh_values,
    sj_experience_or_employment,
    sj_schedule_params,
)
from .geo import habr_city_for_area, trudvsem_region_for_area
from .habr_client import HabrClient
from .trudvsem_client import TrudvsemClient
from .hh_client import HHClient, HHConfig
from .llm_provider import get_provider
from .storage import Storage, now_iso
from .superjob_client import SuperJobClient, SuperJobConfig
from .sources import get_full_vacancy, get_vacancy_status
from .yandex_client import YandexConfig
from .scorer import DEFAULT_FX_RATES, build_corrections_note, find_block_reason, get_metro, score_vacancy, vacancy_to_text
from .tailor import tailor_for_vacancy
from .digest import build_digest
from .docx_export import build_resume_docx, extract_candidate_name

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("main")


def load_config(path: str = "config.yaml") -> dict:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_models_config(path: str = "models.yaml") -> dict:
    """Список моделей для выбора на /settings (по задачам: scoring/tailor) —
    не секрет, обычный справочник, можно смело коммитить и редактировать."""
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_career_base(path: str) -> str:
    p = Path(path)
    if not p.exists():
        raise SystemExit(
            f"Не найден файл карьерной базы: {path}\n"
            "Скопируй career_base.example.md в career_base.md и заполни своими данными, "
            "или поправь paths.career_base_md в config.yaml."
        )
    return p.read_text(encoding="utf-8")


def get_yandex_config(cfg: dict, model: str) -> YandexConfig:
    y = cfg["yandex"]
    api_key = os.environ.get(y["api_key_env"])
    if not api_key:
        raise SystemExit(
            f"Не задан {y['api_key_env']}. Положи ключ в .env (см. .env.example) "
            "или экспортируй переменную окружения."
        )
    folder_id = y.get("folder_id")
    if not folder_id:
        raise SystemExit("Не задан yandex.folder_id в config.yaml.")
    return YandexConfig(api_key=api_key, folder_id=folder_id, model=model)


def get_hh_config(cfg: dict) -> HHConfig:
    h = cfg["hh"]
    client_id = os.environ.get(h["client_id_env"])
    client_secret = os.environ.get(h["client_secret_env"])
    if not client_id or not client_secret:
        raise SystemExit(
            f"Не заданы {h['client_id_env']}/{h['client_secret_env']} в .env — "
            "нужны для доступа к HH API (см. .env.example, зарегистрировать приложение: "
            "https://dev.hh.ru/admin)."
        )
    return HHConfig(client_id=client_id, client_secret=client_secret, user_agent=h["user_agent"])


def get_gigachat_config(cfg: dict):
    """GigaChat — опциональный второй LLM-провайдер, читается только если реально
    выбран в /settings или в config.yaml (llm.provider/score_provider/tailor_provider),
    см. get_provider() в llm_provider.py. Секция gigachat в config.yaml обязательна
    в этот момент (в отличие от superjob — там источник можно не подключать вовсе)."""
    from .gigachat_client import GigaChatConfig

    g = cfg.get("gigachat")
    if not g:
        raise SystemExit(
            "Выбран провайдер gigachat, но в config.yaml нет секции gigachat "
            "(credentials_env, опционально scope) — см. config.example.yaml."
        )
    credentials = os.environ.get(g["credentials_env"])
    if not credentials:
        raise SystemExit(
            f"Не задан {g['credentials_env']} в .env — нужен Authorization key из личного "
            "кабинета Sber Studio (https://developers.sber.ru/studio/)."
        )
    return GigaChatConfig(credentials=credentials, scope=g.get("scope", "GIGACHAT_API_PERS"))


def get_openai_config(cfg: dict):
    """OpenAI-совместимый провайдер (OpenAI/OpenRouter/локальные модели —
    Ollama, LM Studio, vLLM) — опциональный, читается только если реально
    выбран в /settings или в config.yaml. api_key может быть не задан вовсе
    (пусто/переменная отсутствует) — у локальных серверов ключа обычно нет."""
    from .openai_client import OpenAIConfig

    o = cfg.get("openai")
    if not o or not o.get("base_url"):
        raise SystemExit(
            "Выбран провайдер openai, но в config.yaml нет секции openai с "
            "base_url — см. config.example.yaml."
        )
    api_key = os.environ.get(o.get("api_key_env", ""), "") or None
    return OpenAIConfig(base_url=o["base_url"].rstrip("/"), api_key=api_key)


def get_priority_metro_lines(storage: Storage) -> list[str]:
    """Линии метро, дающие небольшой плюс к score — настраиваются на странице
    «Настройки», не в config.yaml (см. settings_search в webapp.py)."""
    return json.loads(storage.get_setting("priority_metro_lines", "[]"))


def get_search_queries(storage: Storage, cfg: dict) -> list[str]:
    """Поисковые фразы для fetch — настраиваются на странице «Настройки»
    (см. settings_search в webapp.py). Если ещё ничего не сохранено (новый
    инстанс) — фоллбэк на search.queries из config.yaml."""
    raw = storage.get_setting("search_queries")
    if raw:
        return json.loads(raw)
    return list(cfg.get("search", {}).get("queries", []))


def get_filter_selection(storage: Storage, category: str) -> list[str]:
    """category: "experience" | "employment" | "schedule" — список выбранных
    ключей опций (см. src/filters.py), настраивается на странице «Настройки»."""
    return json.loads(storage.get_setting(f"filter_{category}", "[]"))


def get_stop_words(storage: Storage) -> list[str]:
    """Минус-слова: если любое встречается в названии/описании вакансии, она
    сразу уходит в архив без скоринга (см. cmd_score) — экономит токены.
    Настраивается на странице «Настройки»; пусто = фильтр выключен."""
    return json.loads(storage.get_setting("stop_words", "[]"))


def get_fx_rates(storage: Storage) -> dict[str, float]:
    """Курсы валют (₽ за 1 единицу) для перевода нерублёвой зарплаты в тексте
    промпта скоринга (см. scorer.vacancy_to_text) — без этого модель сравнивает
    валютную сумму напрямую с рублёвым порогом из карьерной базы. Настраивается
    на странице «Настройки»; хранятся только переопределённые валюты, остальные
    берутся из DEFAULT_FX_RATES."""
    overrides = json.loads(storage.get_setting("fx_rates", "{}") or "{}")
    return {**DEFAULT_FX_RATES, **overrides}


def get_employer_blacklist(storage: Storage) -> list[str]:
    """Чёрный список работодателей: подстрока в названии работодателя —
    вакансия сразу уходит в архив без скоринга (см. scorer.find_block_reason).
    Настраивается на странице «Настройки»; пусто = фильтр выключен."""
    return json.loads(storage.get_setting("employer_blacklist", "[]"))


def get_superjob_config(cfg: dict) -> SuperJobConfig | None:
    """None, если секции superjob нет в конфиге вовсе — источник полностью опционален."""
    s = cfg.get("superjob")
    if not s:
        return None
    secret_key = os.environ.get(s["secret_key_env"])
    if not secret_key:
        raise SystemExit(
            f"Не задан {s['secret_key_env']} в .env — нужен для SuperJob API "
            "(см. .env.example, получить ключ: https://api.superjob.ru/register/)."
        )
    return SuperJobConfig(secret_key=secret_key, town=s.get("town"))


def get_zarplata_config(cfg: dict) -> dict | None:
    """Каркас под будущий источник Зарплата.ру (OAuth client_credentials, как у hh.ru —
    та же группа компаний, судя по структуре доков github.com/zarplata/api). Секция
    `zarplata` в config.example.yaml закомментирована: `zarplata_client.py` с реальным
    `normalize()` ещё не написан (не проверено вживую, ключей пока нет) — резолвер
    подготовлен заранее, но нигде не вызывается. TODO: реализовать клиент, когда
    появятся ZARPLATA_CLIENT_ID/ZARPLATA_CLIENT_SECRET, и свериться с живым ответом API."""
    z = cfg.get("zarplata")
    if not z:
        return None
    client_id = os.environ.get(z["client_id_env"])
    client_secret = os.environ.get(z["client_secret_env"])
    if not client_id or not client_secret:
        raise SystemExit(
            f"Не заданы {z['client_id_env']}/{z['client_secret_env']} в .env — "
            "нужны для доступа к API Зарплата.ру (см. .env.example, зарегистрировать "
            "приложение: см. документацию на api.zarplata.ru/openapi/redoc)."
        )
    return {"client_id": client_id, "client_secret": client_secret}


def get_rabota_by_config(cfg: dict) -> dict | None:
    """Каркас под будущий источник rabota.by (OAuth) — см. докстринг get_zarplata_config,
    та же логика и то же TODO: `rabota_by_client.py` пока не написан."""
    r = cfg.get("rabota_by")
    if not r:
        return None
    client_id = os.environ.get(r["client_id_env"])
    client_secret = os.environ.get(r["client_secret_env"])
    if not client_id or not client_secret:
        raise SystemExit(
            f"Не заданы {r['client_id_env']}/{r['client_secret_env']} в .env — "
            "нужны для доступа к API rabota.by (см. .env.example, зарегистрировать "
            "приложение: см. dev.rabota.by)."
        )
    return {"client_id": client_id, "client_secret": client_secret}


def cmd_fetch(cfg: dict) -> None:
    storage = Storage(cfg["paths"]["db"])
    if storage.get_setting("collection_paused") == "1":
        log.info("Сбор новых вакансий на паузе (см. /settings в веб-интерфейсе) — fetch пропущен.")
        return
    s = cfg["search"]
    queries = get_search_queries(storage, cfg)
    total_new = 0
    total_found = 0

    # город, зарплатный порог и фильтры опыта/занятости/графика — настраиваются
    # на странице «Настройки» (веб-интерфейс), не в config.yaml, чтобы человек
    # без техфона мог выбрать всё из списков, а не искать значения в доке API.
    search_area = storage.get_setting("search_area", "1")            # 1 = Москва
    superjob_town = storage.get_setting("superjob_town", "4") or None  # 4 = Москва
    salary_from = int(storage.get_setting("search_salary_from", "0") or 0)
    # галочка «учитывать вакансии без указания зарплаты» (по умолчанию — да).
    # У HH это выражается через only_with_salary: не отправляем его → HH оставляет
    # вакансии и без зарплаты, отправляем "true" → только с зарплатой (см. ниже).
    include_no_salary = storage.get_setting("include_no_salary", "1") == "1"
    filter_experience = get_filter_selection(storage, "experience")
    filter_employment = get_filter_selection(storage, "employment")
    filter_schedule = get_filter_selection(storage, "schedule")

    hh_enabled = storage.get_setting("source_hh_enabled", "1") == "1"
    sj_enabled = storage.get_setting("source_superjob_enabled", "1") == "1" and bool(cfg.get("superjob"))
    # Хабр и Работа России по умолчанию выключены (сомнительное качество для
    # непрофильных ролей) — включаются тумблером в /settings
    habr_enabled = storage.get_setting("source_habr_enabled", "0") == "1"
    trudvsem_enabled = storage.get_setting("source_trudvsem_enabled", "0") == "1"
    # прогресс-бар на главной странице (см. /api/pipeline-status) — грубо, по
    # числу запросов×источников, без учёта пагинации внутри одного запроса
    run_id = storage.start_pipeline_run(
        "fetch",
        total=len(queries) * (int(hh_enabled) + int(sj_enabled) + int(habr_enabled) + int(trudvsem_enabled)),
    )
    done = 0
    try:
        if hh_enabled:
            hh = HHClient(get_hh_config(cfg))
            for query in queries:
                log.info("[hh.ru] Поиск: %r", query)
                params = {
                    "text": query,
                    "search_field": s.get("search_field") or None,
                    "area": search_area,
                    "employment": hh_values(EMPLOYMENT_OPTIONS, filter_employment) or None,
                    "schedule": hh_values(SCHEDULE_OPTIONS, filter_schedule) or None,
                    "experience": hh_values(EXPERIENCE_OPTIONS, filter_experience) or None,
                    "salary": salary_from or None,
                    "currency": s.get("currency"),
                    "only_with_salary": None if include_no_salary else "true",
                    "period": s.get("period"),
                    "per_page": s.get("per_page", 50),
                    "max_pages": s.get("max_pages", 4),
                }
                params = {k: v for k, v in params.items() if v not in (None, "")}
                items = hh.search_vacancies(**params)
                new_count = 0
                for v in items:
                    if storage.upsert_vacancy(v, source="hh"):
                        new_count += 1
                    storage.record_hit(v["id"], "hh", query, alive=not v.get("archived"))
                log.info("  всего найдено: %s, новых: %s", len(items), new_count)
                total_new += new_count
                total_found += len(items)
                done += 1
                storage.update_pipeline_run(run_id, done=done)
        else:
            log.info("Источник hh.ru выключен в настройках — пропускаю.")

        if sj_enabled:
            sj = SuperJobClient(get_superjob_config(cfg))
            # SuperJob не поддерживает «или» в этих категориях (см. src/filters.py) —
            # фильтр уходит только если в категории отмечен один пункт; при конфликте на параметре
            # type_of_work (его используют и employment, и часть schedule-вариантов —
            # "сменный график"/"вахта") employment побеждает как более общая категория.
            sj_extra_params: dict = sj_schedule_params(filter_schedule)
            sj_employment = sj_experience_or_employment(EMPLOYMENT_OPTIONS, filter_employment)
            if sj_employment is not None:
                sj_extra_params["type_of_work"] = sj_employment
            sj_extra_params["experience"] = sj_experience_or_employment(EXPERIENCE_OPTIONS, filter_experience)
            for query in queries:
                log.info("[SuperJob] Поиск: %r", query)
                params = {
                    "keyword": query,
                    "town": superjob_town,
                    "payment_from": salary_from or None,
                    # period у SuperJob — не число дней, а перечисление (0=всё время,
                    # 1=сутки, 3=трое суток, 7=неделя, 30=месяц); совпадение с числом
                    # дней из search.period случайно, но пока значение 7 подходит и там,
                    # и там — если сменишь search.period на что-то другое, сверься
                    # с перечислением SuperJob (см. api.superjob.ru).
                    "period": s.get("period"),
                    "count": min(s.get("per_page", 50), 100),
                    "max_pages": s.get("max_pages", 4),
                    **sj_extra_params,
                }
                params = {k: v for k, v in params.items() if v not in (None, "")}
                items = sj.search_vacancies(**params)
                new_count = 0
                for v in items:
                    if storage.upsert_vacancy(v, source="superjob"):
                        new_count += 1
                    storage.record_hit(v["id"], "superjob", query, alive=not v.get("archived"))
                log.info("  всего найдено: %s, новых: %s", len(items), new_count)
                total_new += new_count
                total_found += len(items)
                done += 1
                storage.update_pipeline_run(run_id, done=done)
        else:
            log.info("Источник SuperJob выключен в настройках (или не задан в config.yaml) — пропускаю.")

        if habr_enabled:
            habr = HabrClient()
            # у Хабра свои id городов; фильтры опыта/занятости/графика в v1 не
            # прокидываем (у Хабра иная модель), только запрос + город
            habr_city = habr_city_for_area(search_area)
            for query in queries:
                log.info("[Хабр] Поиск: %r", query)
                # Хабр держим на низком лимите страниц независимо от HH: его каталог
                # для этой ниши уже вычерпан, лишние страницы — только дубли и время.
                habr_max_pages = min(s.get("max_pages", 4), 4)
                items = habr.search_vacancies(query, city_id=habr_city or None, max_pages=habr_max_pages)
                new_count = 0
                for v in items:
                    if storage.upsert_vacancy(v, source="habr"):
                        new_count += 1
                    storage.record_hit(v["id"], "habr", query, alive=not v.get("archived"))
                log.info("  всего найдено: %s, новых: %s", len(items), new_count)
                total_new += new_count
                total_found += len(items)
                done += 1
                storage.update_pipeline_run(run_id, done=done)
        else:
            log.info("Источник Хабр Карьера выключен в настройках — пропускаю.")

        if trudvsem_enabled:
            trudvsem = TrudvsemClient()
            tv_region = trudvsem_region_for_area(search_area)
            for query in queries:
                log.info("[Работа России] Поиск: %r", query)
                items = trudvsem.search_vacancies(query, region_code=tv_region or None, max_pages=s.get("max_pages", 4))
                new_count = 0
                for v in items:
                    if storage.upsert_vacancy(v, source="trudvsem"):
                        new_count += 1
                    storage.record_hit(v["id"], "trudvsem", query, alive=not v.get("archived"))
                log.info("  всего найдено: %s, новых: %s", len(items), new_count)
                total_new += new_count
                total_found += len(items)
                done += 1
                storage.update_pipeline_run(run_id, done=done)
        else:
            log.info("Источник «Работа России» выключен в настройках — пропускаю.")
    except Exception as e:
        storage.finish_pipeline_run(run_id, "error", str(e))
        raise

    log.info("Готово. Новых вакансий за запуск: %s", total_new)
    storage.finish_pipeline_run(run_id, "done", f"новых: {total_new}, найдено: {total_found}")


def cmd_score(cfg: dict) -> None:
    hh = HHClient(get_hh_config(cfg))
    sj_cfg = get_superjob_config(cfg)
    sj = SuperJobClient(sj_cfg) if sj_cfg else None
    habr = HabrClient()
    trudvsem = TrudvsemClient()
    storage = Storage(cfg["paths"]["db"])
    career_base = load_career_base(cfg["paths"]["career_base_md"])
    provider = get_provider(cfg, "score", storage)

    priority_lines = get_priority_metro_lines(storage)
    fx_rates = get_fx_rates(storage)
    stop_words = [w.lower() for w in get_stop_words(storage)]
    employer_blacklist = get_employer_blacklist(storage)
    detailed = storage.detailed_scoring_enabled()
    # реальные расхождения решение/рекомендация — один раз на весь прогон,
    # не на каждую вакансию заново (список меняется не так часто)
    corrections_note = build_corrections_note(storage.disagreements())
    # настраивается на /settings в веб-интерфейсе, не в config.yaml — см. storage.get_setting
    auto_reject_max = int(storage.get_setting("auto_reject_max_score", "40"))

    rows = storage.unscored()
    log.info("К оценке: %s вакансий", len(rows))
    run_id = storage.start_pipeline_run("score", total=len(rows))
    try:
        for i, row in enumerate(rows, 1):
            try:
                # добираем полное описание — в поиске приходит только сниппет
                full = get_full_vacancy(hh, sj, row["id"], row["source"], habr=habr, trudvsem=trudvsem)
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось получить полную карточку %s: %s. Оцениваю по сниппету.", row["id"], e)
                full = json.loads(row["raw_json"])
            text = vacancy_to_text(full, priority_lines, fx_rates)
            station, line = get_metro(full)
            metro = {"station": station, "line": line, "priority": bool(line and line in priority_lines)}

            # минус-слова: если сработали — сразу в архив, без похода в LLM (экономим
            # токены). Пишем синтетический score, иначе unscored() вернёт вакансию снова.
            hit = find_block_reason(text, row["employer"], stop_words, employer_blacklist)
            if hit is not None:
                storage.save_score(
                    row["id"],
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
                storage.set_decision(row["id"], "not_fit", hit)
                storage.set_liked(row["id"], False)
                storage.mark_status(row["id"], "skip")
                log.info("[%s/%s] %s — автоотсев: %s", i, len(rows), row["name"], hit)
                storage.update_pipeline_run(run_id, done=i)
                continue

            result = score_vacancy(provider, career_base, text, corrections_note, detailed=detailed)
            storage.record_token_usage(provider.name, "score", provider.last_usage)
            storage.save_score(row["id"], result, metro)
            fit_score = result.get("fit_score")
            if auto_reject_max is not None and fit_score is not None and fit_score <= auto_reject_max:
                storage.set_decision(row["id"], "not_fit", f"автоматически: fit_score {fit_score} ≤ {auto_reject_max}")
                storage.set_liked(row["id"], False)
                storage.mark_status(row["id"], "skip")
            log.info(
                "[%s/%s] %s — score=%s recommend=%s",
                i, len(rows), row["name"], result.get("fit_score"), result.get("recommend"),
            )
            storage.update_pipeline_run(run_id, done=i)
    except Exception as e:
        storage.finish_pipeline_run(run_id, "error", str(e))
        raise
    storage.finish_pipeline_run(run_id, "done", f"оценено: {len(rows)}")


def cmd_digest(cfg: dict) -> None:
    from datetime import date

    storage = Storage(cfg["paths"]["db"])
    run_id = storage.start_pipeline_run("digest")
    try:
        d = cfg["digest"]
        text = build_digest(storage, d["min_score_to_show"], d["top_n"])

        today = date.today().isoformat()
        out_dir = Path(cfg["paths"]["out_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"digest_{today}.md"
        out_path.write_text(text, encoding="utf-8")
        print(text)
        log.info("Дайджест сохранён: %s", out_path)
    except Exception as e:
        storage.finish_pipeline_run(run_id, "error", str(e))
        raise
    storage.finish_pipeline_run(run_id, "done")


def cmd_run_all(cfg: dict) -> None:
    """fetch → score → digest в одном процессе — то же самое, что делает cron
    тремя строками; вызывается и по расписанию (см. README), и по клику
    «Запустить сейчас» в /settings (см. settings_run_now в webapp.py)."""
    cmd_fetch(cfg)
    cmd_score(cfg)
    cmd_digest(cfg)


def cmd_mark(cfg: dict, vacancy_id: str, status: str) -> None:
    storage = Storage(cfg["paths"]["db"])
    storage.mark_status(vacancy_id, status)
    log.info("Вакансия %s помечена как '%s'", vacancy_id, status)


def cmd_tailor(cfg: dict, vacancy_id: str) -> None:
    hh = HHClient(get_hh_config(cfg))
    sj_cfg = get_superjob_config(cfg)
    sj = SuperJobClient(sj_cfg) if sj_cfg else None
    habr = HabrClient()
    trudvsem = TrudvsemClient()
    storage = Storage(cfg["paths"]["db"])
    career_base = load_career_base(cfg["paths"]["career_base_md"])
    provider = get_provider(cfg, "tailor", storage)

    row = storage.get(vacancy_id)
    if row is None:
        raise SystemExit(f"Вакансия {vacancy_id} не найдена в базе. Сначала fetch/score.")

    priority_lines = get_priority_metro_lines(storage)
    fx_rates = get_fx_rates(storage)
    full = get_full_vacancy(hh, sj, vacancy_id, row["source"], habr=habr, trudvsem=trudvsem)
    text = vacancy_to_text(full, priority_lines, fx_rates)
    notes, resume_full, letter = tailor_for_vacancy(provider, career_base, text)
    storage.record_token_usage(provider.name, "tailor", provider.last_usage)

    out_dir = Path(cfg["paths"]["out_dir"]) / vacancy_id
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "resume_notes.md").write_text(notes, encoding="utf-8")
    (out_dir / "resume_full.md").write_text(resume_full, encoding="utf-8")
    (out_dir / "cover_letter.txt").write_text(letter, encoding="utf-8")
    (out_dir / "vacancy.txt").write_text(text, encoding="utf-8")

    candidate_name = extract_candidate_name(career_base)
    build_resume_docx(resume_full, candidate_name).save(out_dir / "resume.docx")

    log.info("Готово: %s", out_dir)
    print(f"\n--- resume_notes.md ---\n{notes}\n")
    print(f"--- resume_full.md ---\n{resume_full}\n")
    print(f"--- cover_letter.txt ---\n{letter}\n")


def refresh_vacancy_status(
    hh: HHClient, sj: SuperJobClient | None, storage: Storage, vacancy_id: str, source: str = "hh",
    habr: HabrClient | None = None, trudvsem: TrudvsemClient | None = None,
) -> dict:
    """Дёргает источник (hh.ru/SuperJob/Хабр/Работа России) за актуальным статусом вакансии и
    сохраняет в БД. Общий код для ручной кнопки в веб-интерфейсе и для
    cmd_check_liked/cmd_check_actuality.

    Источники не восстанавливают снятые объявления — если вакансия была
    «Подходит» (decision='fit') и оказалась снята с публикации, она уже
    никогда не станет доступна для отклика повторно, поэтому решение
    автоматически переводится в «Архив» (decision='not_fit') вместо того,
    чтобы просто повесить значок 🗄 и оставить её висеть на вкладке «Подходит»
    как будто с ней ещё можно что-то сделать."""
    trudvsem_url = None
    if source == "trudvsem":
        # у API нет проверки по id — используем сохранённую ссылку на страницу
        # вакансии (см. TrudvsemClient.get_vacancy_status)
        row = storage.get(vacancy_id)
        trudvsem_url = row["url"] if row else None
    status = get_vacancy_status(hh, sj, vacancy_id, source, habr=habr, trudvsem=trudvsem, trudvsem_url=trudvsem_url)
    storage.set_archived(vacancy_id, status["archived"], closed_at=status.get("closed_at"))
    if status.get("started_at"):
        storage.set_started_at(vacancy_id, status["started_at"])
    status["moved_to_archive"] = False
    if status["archived"]:
        row = storage.get(vacancy_id)
        if row is not None and row["decision"] == "fit":
            storage.set_decision(
                vacancy_id, "not_fit",
                "автоматически: снята с публикации у источника, повторно недоступна",
            )
            storage.set_liked(vacancy_id, False)
            status["moved_to_archive"] = True
    return status


_ACTUALITY_STAGE = {"fit": "check_liked", "not_fit": "check_archive"}
_ACTUALITY_LABEL = {"fit": "«по душе»/«Подходит»", "not_fit": "«Архив»"}


def cmd_check_actuality(cfg: dict, decision: str) -> None:
    """Проверяет у источника, не сняты ли с публикации вакансии с данным
    decision ('fit' — ночной check-liked/кнопка на «Подходит», 'not_fit' —
    кнопка «Проверить актуальность» на «Архиве»). Только HTTP-запросы к
    источнику, без LLM — быстро даже на тысячах вакансий, но на объёме
    архива (сотни-тысячи) всё равно оборачиваем в pipeline_runs, чтобы
    веб-кнопка могла запускать это в фоне (см. settings_run_now в webapp.py)
    и показывать прогресс, а не держать HTTP-запрос открытым минутами."""
    storage = Storage(cfg["paths"]["db"])
    _run_actuality_check(
        cfg, storage, storage.list_scored(decision=decision), _ACTUALITY_STAGE[decision], _ACTUALITY_LABEL[decision]
    )


STALE_CHECK_BATCH_DEFAULT = 1000
STALE_RECHECK_DAYS_DEFAULT = 7


def cmd_check_stale(cfg: dict) -> None:
    """Ночная проверка актуальности «Архива» порциями. Кнопка «Проверить
    актуальность» на «Архиве» проверяет всё сразу и только по клику — в итоге
    большая часть архива никогда не проверялась, и статистика возраста/срока
    жизни вакансий (см. market.py) была нерепрезентативной.

    Берёт до `stale_check_batch` живых (не отмеченных снятыми) вакансий из
    «Архива»: сначала ни разу не проверенные, потом самые давно проверенные,
    не чаще раза в `stale_recheck_days` дней. Уже снятые не перепроверяем —
    источники не восстанавливают объявления. «Работа России» пропускаем: у неё
    нет эндпоинта проверки по id. Настройки (stale_check_batch,
    stale_recheck_days) живут в settings, дефолты — константы выше."""
    storage = Storage(cfg["paths"]["db"])
    batch = int(storage.get_setting("stale_check_batch", str(STALE_CHECK_BATCH_DEFAULT)) or STALE_CHECK_BATCH_DEFAULT)
    recheck_days = int(
        storage.get_setting("stale_recheck_days", str(STALE_RECHECK_DAYS_DEFAULT)) or STALE_RECHECK_DAYS_DEFAULT
    )
    rows = storage.list_stale_for_check(limit=batch, recheck_days=recheck_days)
    _run_actuality_check(cfg, storage, rows, "check_stale", "«Архива» (ночная порция)")


def _run_actuality_check(cfg: dict, storage: Storage, rows: list, stage: str, label: str) -> None:
    hh = HHClient(get_hh_config(cfg))
    sj_cfg = get_superjob_config(cfg)
    sj = SuperJobClient(sj_cfg) if sj_cfg else None
    habr = HabrClient()
    trudvsem = TrudvsemClient()
    log.info("Проверяю актуальность %s вакансий из %s", len(rows), label)
    run_id = storage.start_pipeline_run(stage, total=len(rows))
    archived_count = 0
    moved_count = 0
    try:
        for i, row in enumerate(rows, 1):
            try:
                status = refresh_vacancy_status(hh, sj, storage, row["id"], row["source"], habr=habr, trudvsem=trudvsem)
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось проверить %s: %s", row["id"], e)
                storage.update_pipeline_run(run_id, done=i)
                continue
            if status["archived"]:
                archived_count += 1
            if status["moved_to_archive"]:
                moved_count += 1
                state = "снята с публикации — перемещена в «Архив»"
            elif status["archived"]:
                state = "в архиве/снята"
            else:
                state = "актуальна"
            log.info("  %s — %s (%s)", row["id"], row["name"], state)
            storage.update_pipeline_run(run_id, done=i)
    except Exception as e:
        storage.finish_pipeline_run(run_id, "error", str(e))
        raise
    message = f"проверено: {len(rows)}, снято с публикации: {archived_count}"
    if moved_count:
        message += f", перемещено в «Архив»: {moved_count}"
    storage.finish_pipeline_run(run_id, "done", message)


def cmd_check_liked(cfg: dict) -> None:
    """CLI-имя и поведение оставлены как есть — уже используется в cron.
    Внутри теперь общая реализация, см. cmd_check_actuality."""
    cmd_check_actuality(cfg, "fit")


REASSESS_STOP_SETTING = "reassess_stop_requested"


def cmd_reassess_archive(cfg: dict, only_ids: set[str] | None = None, stage: str = "reassess") -> None:
    """Переоценивает архив (decision='not_fit'), исключая снятые с публикации
    (см. hide_archived в storage.list_scored — та же логика, что скрывает их
    со страницы «Архив»). Для каждой вакансии — тот же путь, что в обычном
    cmd_score: сначала минус-слова (бесплатно, без похода в LLM), иначе новый
    вызов score_vacancy(). Вакансии, чей новый score перевалил порог
    автоотсечения, возвращаются в «Разбор» (decision=NULL) — остальные
    остаются в архиве, но с обновлённой оценкой/обоснованием.

    `only_ids` — если задано, переоценивает не весь живой архив, а только эти
    id (см. cmd_cleanup_stale_stop_words) — точечный, дешёвый пересчёт вместо
    дорогой переоценки всего архива. `stage` — имя стадии в pipeline_runs, для
    отдельной подписи прогресс-бара на главной (см. stageLabels в list.html).

    Дорогая операция (одиночный скоринг на весь живой архив — тысячи вызовов
    LLM), поэтому запускается только по явному действию из /archive (кнопка
    с подтверждением объёма — см. /archive/reassess/estimate в webapp.py),
    никогда не как часть ночного cron.

    Проверяет флаг REASSESS_STOP_SETTING в settings перед каждой вакансией —
    так кнопка «Остановить» на /archive (см. archive_reassess_stop в webapp.py)
    может прервать прогон между вакансиями. Всё, что уже переоценено до
    остановки, остаётся сохранённым (save_score/set_decision — по одной
    вакансии за раз, не единой транзакцией на весь прогон)."""
    hh = HHClient(get_hh_config(cfg))
    sj_cfg = get_superjob_config(cfg)
    sj = SuperJobClient(sj_cfg) if sj_cfg else None
    habr = HabrClient()
    trudvsem = TrudvsemClient()
    storage = Storage(cfg["paths"]["db"])
    career_base = load_career_base(cfg["paths"]["career_base_md"])
    provider = get_provider(cfg, "score", storage)

    priority_lines = get_priority_metro_lines(storage)
    fx_rates = get_fx_rates(storage)
    stop_words = [w.lower() for w in get_stop_words(storage)]
    employer_blacklist = get_employer_blacklist(storage)
    detailed = storage.detailed_scoring_enabled()
    corrections_note = build_corrections_note(storage.disagreements())
    auto_reject_max = int(storage.get_setting("auto_reject_max_score", "40"))
    storage.set_setting(REASSESS_STOP_SETTING, "0")

    # hide_archived=True здесь означает то же самое, что и на странице «Архив»:
    # только вакансии, ещё не снятые с публикации по последней проверке
    # актуальности (см. cmd_check_actuality/refresh_vacancy_status) — снятые
    # переоценивать смысла нет, их и так не вернуть в «Разбор».
    rows = storage.list_scored(decision="not_fit", hide_archived=True)
    if only_ids is not None:
        rows = [r for r in rows if r["id"] in only_ids]
    log.info("К переоценке: %s живых вакансий из «Архива»", len(rows))
    run_id = storage.start_pipeline_run(stage, total=len(rows))
    returned_count = 0
    try:
        for i, row in enumerate(rows, 1):
            if storage.get_setting(REASSESS_STOP_SETTING) == "1":
                storage.set_setting(REASSESS_STOP_SETTING, "0")
                storage.finish_pipeline_run(
                    run_id, "stopped",
                    f"остановлено пользователем: переоценено {i - 1}/{len(rows)}, "
                    f"возвращено в «Разбор»: {returned_count}",
                )
                log.info("Переоценка архива остановлена пользователем на %s/%s", i - 1, len(rows))
                return
            try:
                full = get_full_vacancy(hh, sj, row["id"], row["source"], habr=habr, trudvsem=trudvsem)
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось получить полную карточку %s: %s. Оцениваю по сниппету.", row["id"], e)
                full = json.loads(row["raw_json"])
            text = vacancy_to_text(full, priority_lines, fx_rates)
            station, line = get_metro(full)
            metro = {"station": station, "line": line, "priority": bool(line and line in priority_lines)}

            hit = find_block_reason(text, row["employer"], stop_words, employer_blacklist)
            if hit is not None:
                # причина автоотсева всё ещё актуальна — вакансия остаётся в архиве,
                # к модели не идём (бесплатно и мгновенно), но обоснование
                # обновляем, чтобы было видно, что переоценка реально прошла
                storage.save_score(
                    row["id"],
                    {
                        "fit_score": 0,
                        "track": "B",
                        "salary_fit": "не указана",
                        "red_flags": [hit],
                        "rationale": f"Автоотсев: {hit} (переоценка архива).",
                        "recommend": "skip",
                        "ats_keywords": [],
                    },
                    metro,
                )
                # решение не меняется (уже был в архиве), но причина обновляется —
                # без этого decision_reason навсегда застревал бы на тексте самой
                # первой оценки, даже если сейчас сработало другое минус-слово
                storage.set_decision(row["id"], "not_fit", f"{hit} (переоценка архива)")
                log.info("[%s/%s] %s — по-прежнему автоотсев: %s", i, len(rows), row["name"], hit)
                storage.update_pipeline_run(run_id, done=i)
                continue

            result = score_vacancy(provider, career_base, text, corrections_note, detailed=detailed)
            storage.record_token_usage(provider.name, "score", provider.last_usage)
            storage.save_score(row["id"], result, metro)
            fit_score = result.get("fit_score")
            if fit_score is not None and fit_score > auto_reject_max:
                # теперь проходит порог — возвращаем в «Разбор» на свежий взгляд
                storage.set_decision(row["id"], None, f"переоценка архива: fit_score {fit_score} > {auto_reject_max}")
                returned_count += 1
            elif fit_score is not None:
                # остаётся в архиве, но причина обновляется на актуальную — та же
                # логика, что и в ветке минус-слова выше
                storage.set_decision(row["id"], "not_fit", f"переоценка архива: fit_score {fit_score} ≤ {auto_reject_max}")
            log.info(
                "[%s/%s] %s — score=%s recommend=%s%s",
                i, len(rows), row["name"], result.get("fit_score"), result.get("recommend"),
                " (возвращена в «Разбор»)" if fit_score is not None and fit_score > auto_reject_max else "",
            )
            storage.update_pipeline_run(run_id, done=i)
    except Exception as e:
        storage.finish_pipeline_run(run_id, "error", str(e))
        raise
    storage.finish_pipeline_run(run_id, "done", f"переоценено: {len(rows)}, возвращено в «Разбор»: {returned_count}")


def stale_minus_word_stats(storage: Storage) -> dict[str, list[str]]:
    """Слова, которых больше нет в активном списке минус-слов (см.
    get_stop_words), но которые всё ещё числятся причиной отклонения у
    вакансий в «Архиве» — правка списка в /settings не пересчитывает уже
    принятые решения задним числом, так что старые отклонения так и висят
    с текстом убранного слова. Возвращает {слово: [id вакансии, ...]} только
    для слов, которых сейчас в активном списке нет — используется и для
    подсказки на /settings, и чтобы cmd_cleanup_stale_stop_words знал, какие
    именно id пересчитывать."""
    active = {w.lower() for w in get_stop_words(storage)}
    prefix = "минус-слово: "
    stale: dict[str, list[str]] = {}
    for row in storage.minus_word_rejections():
        reason = row["decision_reason"] or ""
        if not reason.startswith(prefix):
            continue
        word = reason[len(prefix):].split(" (", 1)[0].strip()
        if word.lower() not in active:
            stale.setdefault(word, []).append(row["id"])
    return stale


def cmd_cleanup_stale_stop_words(cfg: dict) -> None:
    """Точечно пересчитывает только вакансии, отклонённые по минус-слову,
    которого больше нет в активном списке (см. stale_minus_word_stats) —
    дешёвая целевая альтернатива полной переоценке архива специально для
    случая «убрал слово из настроек, а старые отклонения по нему остались
    висеть». Переиспользует cmd_reassess_archive с фильтром по id и отдельным
    именем стадии, чтобы прогресс-бар на главной не путал это с обычной
    переоценкой архива."""
    storage = Storage(cfg["paths"]["db"])
    stale = stale_minus_word_stats(storage)
    all_ids = {vid for ids in stale.values() for vid in ids}
    if not all_ids:
        run_id = storage.start_pipeline_run("cleanup_stop_words", total=0)
        storage.finish_pipeline_run(run_id, "done", "устаревших отклонений по минус-словам не найдено")
        log.info("Нет вакансий с устаревшими минус-словами — нечего пересчитывать.")
        return
    log.info(
        "Устаревшие минус-слова: %s (всего %s вакансий) — пересчитываю",
        ", ".join(f"{w} ({len(ids)})" for w, ids in stale.items()), len(all_ids),
    )
    cmd_reassess_archive(cfg, only_ids=all_ids, stage="cleanup_stop_words")


def cmd_rescore_current(cfg: dict) -> None:
    """Кнопка «Сбросить и пересчитать» (/settings): забывает накопленные
    поправки (corrections_reset_at — см. Storage.disagreements) и заново
    оценивает «Разбор» + «Подходит» по актуальным базе/минус-словам/порогу.

    Оценка перезаписывается на месте по одной вакансии (при остановке/ошибке
    остаётся старая валидная). Решения человека не ломаем: «Разбор» проходит
    полную автотриажку как в cmd_score, а «Подходит» остаётся «Подходит» при
    любом новом score и минус-слова к нему не применяются (синтетический
    score 0 затёр бы реальную оценку вакансии, которую человек отметил сам).
    Останавливается тем же флагом REASSESS_STOP_SETTING, что и переоценка архива."""
    hh = HHClient(get_hh_config(cfg))
    sj_cfg = get_superjob_config(cfg)
    sj = SuperJobClient(sj_cfg) if sj_cfg else None
    habr = HabrClient()
    trudvsem = TrudvsemClient()
    storage = Storage(cfg["paths"]["db"])
    career_base = load_career_base(cfg["paths"]["career_base_md"])
    provider = get_provider(cfg, "score", storage)

    priority_lines = get_priority_metro_lines(storage)
    fx_rates = get_fx_rates(storage)
    stop_words = [w.lower() for w in get_stop_words(storage)]
    employer_blacklist = get_employer_blacklist(storage)
    detailed = storage.detailed_scoring_enabled()
    auto_reject_max = int(storage.get_setting("auto_reject_max_score", "40"))
    storage.set_setting("corrections_reset_at", now_iso())
    corrections_note = build_corrections_note(storage.disagreements())
    storage.set_setting(REASSESS_STOP_SETTING, "0")

    rows = storage.list_rescore_candidates()
    log.info("К пересчёту: %s вакансий из «Разбора» и «Подходит»", len(rows))
    run_id = storage.start_pipeline_run("rescore", total=len(rows))
    auto_rejected = 0
    try:
        for i, row in enumerate(rows, 1):
            if storage.get_setting(REASSESS_STOP_SETTING) == "1":
                storage.set_setting(REASSESS_STOP_SETTING, "0")
                storage.finish_pipeline_run(
                    run_id, "stopped",
                    f"остановлено пользователем: пересчитано {i - 1}/{len(rows)}, "
                    f"отправлено в «Архив»: {auto_rejected}",
                )
                log.info("Пересчёт остановлен пользователем на %s/%s", i - 1, len(rows))
                return
            try:
                full = get_full_vacancy(hh, sj, row["id"], row["source"], habr=habr, trudvsem=trudvsem)
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось получить полную карточку %s: %s. Оцениваю по сниппету.", row["id"], e)
                full = json.loads(row["raw_json"])
            text = vacancy_to_text(full, priority_lines, fx_rates)
            station, line = get_metro(full)
            metro = {"station": station, "line": line, "priority": bool(line and line in priority_lines)}
            is_fit = row["decision"] == "fit"

            hit = None if is_fit else find_block_reason(text, row["employer"], stop_words, employer_blacklist)
            if hit is not None:
                storage.save_score(
                    row["id"],
                    {
                        "fit_score": 0,
                        "track": "B",
                        "salary_fit": "не указана",
                        "red_flags": [hit],
                        "rationale": f"Автоотсев: {hit} (пересчёт).",
                        "recommend": "skip",
                        "ats_keywords": [],
                    },
                    metro,
                )
                storage.set_decision(row["id"], "not_fit", f"{hit} (пересчёт)")
                storage.set_liked(row["id"], False)
                storage.mark_status(row["id"], "skip")
                auto_rejected += 1
                log.info("[%s/%s] %s — автоотсев: %s", i, len(rows), row["name"], hit)
                storage.update_pipeline_run(run_id, done=i)
                continue

            result = score_vacancy(provider, career_base, text, corrections_note, detailed=detailed)
            storage.record_token_usage(provider.name, "score", provider.last_usage)
            storage.save_score(row["id"], result, metro)
            fit_score = result.get("fit_score")
            if not is_fit and fit_score is not None and fit_score <= auto_reject_max:
                storage.set_decision(row["id"], "not_fit", f"автоматически: fit_score {fit_score} ≤ {auto_reject_max} (пересчёт)")
                storage.set_liked(row["id"], False)
                storage.mark_status(row["id"], "skip")
                auto_rejected += 1
            log.info(
                "[%s/%s] %s — score=%s recommend=%s",
                i, len(rows), row["name"], fit_score, result.get("recommend"),
            )
            storage.update_pipeline_run(run_id, done=i)
    except Exception as e:
        storage.finish_pipeline_run(run_id, "error", str(e))
        raise
    storage.finish_pipeline_run(run_id, "done", f"пересчитано: {len(rows)}, отправлено в «Архив»: {auto_rejected}")


def cmd_backup(cfg: dict, keep: int | None = None) -> None:
    """Резервная копия БД через штатный sqlite3 .backup() API (безопасно даже
    если БД в этот момент кем-то читается/пишется — обычный cp так не умеет).
    Хранит только последние `keep` копий, старые удаляет. Если `keep` не
    передан явно — берёт значение из настроек веб-интерфейса (/settings),
    по умолчанию 7."""
    import sqlite3
    from datetime import date

    storage = Storage(cfg["paths"]["db"])
    if keep is None:
        keep = int(storage.get_setting("backup_keep_count", "7"))

    db_path = Path(cfg["paths"]["db"])
    backups_dir = db_path.parent / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    dst_path = backups_dir / f"{db_path.stem}_{date.today().isoformat()}.db"

    src = sqlite3.connect(db_path)
    dst = sqlite3.connect(dst_path)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()

    backups = sorted(backups_dir.glob(f"{db_path.stem}_*.db"))
    for old in backups[:-keep]:
        old.unlink()
        log.info("Удалена старая резервная копия: %s", old)
    log.info("Бэкап БД сохранён: %s (хранится копий: %s)", dst_path, min(len(backups), keep))


def cmd_serve(cfg: dict) -> None:
    from .webapp import create_app  # локальный импорт — избегаем цикла main<->webapp

    w = cfg["webapp"]
    app = create_app(cfg)
    app.run(host=w["host"], port=w["port"])


def cmd_dictionaries(cfg: dict) -> None:
    hh = HHClient(get_hh_config(cfg))
    out_dir = Path(cfg["paths"]["out_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "areas.json").write_text(
        json.dumps(hh.get_areas(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "professional_roles.json").write_text(
        json.dumps(hh.get_professional_roles(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (out_dir / "dictionaries.json").write_text(
        json.dumps(hh.get_dictionaries(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log.info("Справочники сохранены в %s", out_dir)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="hh-helper: поиск и оценка вакансий")
    parser.add_argument("--config", default="config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("fetch")
    sub.add_parser("score")
    sub.add_parser("digest")
    sub.add_parser("run-all")
    p_mark = sub.add_parser("mark")
    p_mark.add_argument("vacancy_id")
    p_mark.add_argument("status", choices=["interested", "skip", "applied", "new"])
    p_tailor = sub.add_parser("tailor")
    p_tailor.add_argument("vacancy_id")
    sub.add_parser("dictionaries")
    sub.add_parser("serve")
    sub.add_parser("check-liked")
    sub.add_parser("check-archive")
    sub.add_parser("check-stale")
    sub.add_parser("reassess-archive")
    sub.add_parser("cleanup-stale-stop-words")
    sub.add_parser("rescore-current")
    sub.add_parser("backup")

    args = parser.parse_args()
    cfg = load_config(args.config)

    if args.command == "fetch":
        cmd_fetch(cfg)
    elif args.command == "score":
        cmd_score(cfg)
    elif args.command == "digest":
        cmd_digest(cfg)
    elif args.command == "run-all":
        cmd_run_all(cfg)
    elif args.command == "mark":
        cmd_mark(cfg, args.vacancy_id, args.status)
    elif args.command == "tailor":
        cmd_tailor(cfg, args.vacancy_id)
    elif args.command == "dictionaries":
        cmd_dictionaries(cfg)
    elif args.command == "serve":
        cmd_serve(cfg)
    elif args.command == "check-liked":
        cmd_check_liked(cfg)
    elif args.command == "check-archive":
        cmd_check_actuality(cfg, "not_fit")
    elif args.command == "check-stale":
        cmd_check_stale(cfg)
    elif args.command == "reassess-archive":
        cmd_reassess_archive(cfg)
    elif args.command == "cleanup-stale-stop-words":
        cmd_cleanup_stale_stop_words(cfg)
    elif args.command == "rescore-current":
        cmd_rescore_current(cfg)
    elif args.command == "backup":
        cmd_backup(cfg)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
