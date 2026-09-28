"""
Клиент для портала «Работа России» (trudvsem.ru) — четвёртый источник вакансий.

Открытые данные, без ключей и авторизации: GET /vacancies?text=...&region_code=...
&limit=...&offset=... Проверено вживую (curl с прода) перед написанием этого файла —
структура ответа {"status", "meta": {"total", "limit"}, "results": {"vacancies":
[{"vacancy": {...}}, ...]}}, каждый элемент завёрнут в ключ "vacancy". У API нет
отдельного эндпоинта «вакансия по id» (проверено: /vacancies/{id} и /vacancy/{id}
оба отдают 404) — зато список уже отдаёт полный текст (duty/requirements), а не
сниппет, как у HH. Поэтому get_vacancy() всегда бросает TrudvsemApiError — вызывающий
код (get_full_vacancy → main.py/webapp.py) в этом случае откатывается на уже
сохранённый raw_json, а он у trudvsem и так полный (см. normalize()).

Проверка актуальности по API-id тоже невозможна, но у каждой вакансии есть своя
публичная страница (raw_json.url = vac_url, вида /vacancy/card/<company>/<id>) —
проверено вживую: снятая вакансия отдаёт на ней настоящий HTTP 404 (страница-заглушка
редиректит на /error/602), живая — 200. Поэтому get_vacancy_status() принимает
опциональный `url` (вызывающий код берёт его из сохранённой строки, см.
main.refresh_vacancy_status) — без него, как раньше, всегда возвращает
found=True/archived=False. Портал не любит частые запросы (видели 429 при нескольких
запросах подряд) — небольшая пауза перед каждым запросом страницы.

normalize() приводит вакансию к форме HH API — тот же приём, что и у
superjob_client/habr_client, чтобы scorer/storage/docx не знали про четвёртый формат.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

import requests

log = logging.getLogger("trudvsem_client")

BASE_URL = "http://opendata.trudvsem.ru/api/v1"
ID_PREFIX = "tv"
# обычный браузерный UA для запроса страницы вакансии (не API) — тот же приём,
# что и в habr_client.py
_PAGE_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0 Safari/537.36"


class TrudvsemApiError(RuntimeError):
    pass


@dataclass
class TrudvsemConfig:
    # ключей нет — конфиг оставлен для единообразия с остальными источниками
    region_code: str | None = None


def prefixed_id(raw_id: str) -> str:
    return f"{ID_PREFIX}{raw_id}"


def is_trudvsem_id(vacancy_id: str) -> bool:
    return vacancy_id.startswith(ID_PREFIX)


def native_id(vacancy_id: str) -> str:
    return vacancy_id[len(ID_PREFIX):] if is_trudvsem_id(vacancy_id) else vacancy_id


def _to_html(*parts: str | None) -> str | None:
    paragraphs = [p for p in parts if p]
    return "".join(f"<p>{p}</p>" for p in paragraphs) if paragraphs else None


def normalize(raw: dict) -> dict:
    """Элемент results.vacancies[i]["vacancy"] → форма HH. Список уже содержит
    duty/requirements целиком (не сниппет), поэтому description заполняется сразу
    здесь, без отдельного похода за карточкой (его у trudvsem и нет, см. докстринг)."""
    company = raw.get("company") or {}
    region = raw.get("region") or {}
    requirement = raw.get("requirement") or {}
    duty = raw.get("duty")
    requirements = raw.get("requirements")
    qualification = raw.get("qualification")
    skills = list(dict.fromkeys(raw.get("skills") or []))  # список приходит с дублями
    exp_years = requirement.get("experience")
    return {
        "id": prefixed_id(raw["id"]),
        "name": raw.get("job-name"),
        "employer": {"name": company.get("name")},
        "area": {"name": region.get("name")},
        "salary": (
            {"from": raw.get("salary_min"), "to": raw.get("salary_max"), "currency": "RUR", "gross": True}
            if (raw.get("salary_min") or raw.get("salary_max"))
            else None
        ),
        "url": raw.get("vac_url"),
        "alternate_url": raw.get("vac_url"),
        "published_at": raw.get("creation-date"),
        "snippet": {"requirement": requirements, "responsibility": duty},
        # метро портал не отдаёт — как и у части вакансий других источников
        "address": {},
        "schedule": {"name": raw.get("schedule")} if raw.get("schedule") else {},
        "experience": {"name": f"от {exp_years} лет"} if exp_years else {},
        "key_skills": [{"name": s} for s in skills],
        "description": _to_html(
            f"Обязанности: {duty}" if duty else None,
            f"Требования: {requirements}" if requirements else None,
            f"Квалификация: {qualification}" if qualification else None,
        ),
        # нет флага архива в этом API — see get_vacancy_status
        "archived": False,
    }


class TrudvsemClient:
    def __init__(self, cfg: TrudvsemConfig | None = None):
        self.cfg = cfg or TrudvsemConfig()
        self._session = requests.Session()

    def search_vacancies(self, query: str, region_code: str | None = None, max_pages: int = 4) -> list[dict]:
        """Поиск по одному запросу, постраничный проход через limit/offset.
        Возвращает НОРМАЛИЗОВАННЫЕ (в форме HH) вакансии."""
        limit = 100
        results: list[dict] = []
        page = 0
        while page < max_pages:
            params: dict[str, Any] = {"text": query, "limit": limit, "offset": page * limit}
            if region_code:
                params["region_code"] = region_code
            resp = self._session.get(f"{BASE_URL}/vacancies", params=params, timeout=20)
            if resp.status_code >= 400:
                raise TrudvsemApiError(f"Работа России API {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            items = [v["vacancy"] for v in (data.get("results") or {}).get("vacancies", []) if v.get("vacancy")]
            results.extend(normalize(v) for v in items)
            total = (data.get("meta") or {}).get("total", 0)
            log.info("  страница %s, найдено на странице: %s из %s всего", page + 1, len(items), total)
            page += 1
            if page * limit >= total or not items:
                break
            time.sleep(0.3)
        return results

    def get_vacancy(self, vacancy_native_id: str) -> dict:
        """У API нет эндпоинта «вакансия по id» (см. докстринг модуля) — вызывающий
        код (sources.get_full_vacancy) в ответ на эту ошибку откатывается на уже
        сохранённый raw_json, который у trudvsem и так полный."""
        raise TrudvsemApiError(
            "У «Работа России» нет отдельного API по id вакансии — используется сохранённая карточка."
        )

    def get_vacancy_status(self, vacancy_native_id: str, url: str | None = None) -> dict:
        """Без `url` — старое поведение (нет способа проверить, всегда «жива»).
        С `url` (сохранённая карточка вакансии) — реальная проверка: 404 на
        странице означает, что вакансию сняли (см. докстринг модуля)."""
        if not url:
            return {"found": True, "archived": False}
        time.sleep(0.3)  # портал отвечает 429 на частые запросы подряд
        resp = self._session.get(url, headers={"User-Agent": _PAGE_USER_AGENT}, timeout=20)
        if resp.status_code == 404:
            return {"found": False, "archived": True}
        if resp.status_code >= 400:
            raise TrudvsemApiError(f"Работа России {resp.status_code} на странице вакансии: {url}")
        return {"found": True, "archived": False}
