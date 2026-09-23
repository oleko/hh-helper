"""
Курированный список городов для настройки поиска через веб-интерфейс — без
этого пользователю пришлось бы руками лезть в `dictionaries` и искать числовой
id региона в JSON. Покрывает Москву/Питер и города-миллионники РФ плюс
"вся Россия"; для городов, которых здесь нет, на странице «Настройки» есть
отдельное поле "свой id" (см. settings.html) — hh.ru, SuperJob и Хабр Карьера
используют разные системы id одного и того же города, поэтому один пункт списка
хранит все сразу.

habr_city_id: числовой id из career.habr.com/api/frontend/cities?term=<город>
(поле value вида "c_678" → "678"). Заполнены проверенные вживую; где пусто —
поиск по Хабру идёт без фильтра города (по всей России), это рабочий фолбэк,
можно дозаполнить позже тем же эндпоинтом.

trudvsem_region_code: 13-значный код региона trudvsem.ru (не города — у портала
нет города точнее региона), взят из window.regionsList на странице
trudvsem.ru/opendata/apidesc, сверен вживую (region_code=7700000000000 реально
сужает выдачу до Москвы). Где пусто — поиск без фильтра региона (вся Россия),
как и у Хабра.
"""
from __future__ import annotations

CITIES = [
    {"name": "Москва", "hh_area": "1", "superjob_town": "4", "habr_city_id": "678", "trudvsem_region_code": "7700000000000"},
    {"name": "Санкт-Петербург", "hh_area": "2", "superjob_town": "14", "habr_city_id": "679", "trudvsem_region_code": "7800000000000"},
    {"name": "Новосибирск", "hh_area": "4", "superjob_town": "13", "habr_city_id": "717", "trudvsem_region_code": "5400000000000"},
    {"name": "Екатеринбург", "hh_area": "3", "superjob_town": "33", "habr_city_id": "693", "trudvsem_region_code": "6600000000000"},
    {"name": "Казань", "hh_area": "88", "superjob_town": "55", "habr_city_id": "698", "trudvsem_region_code": "1600000000000"},
    {"name": "Нижний Новгород", "hh_area": "66", "superjob_town": "12", "habr_city_id": "", "trudvsem_region_code": "5200000000000"},
    {"name": "Челябинск", "hh_area": "104", "superjob_town": "106", "habr_city_id": "", "trudvsem_region_code": "7400000000000"},
    {"name": "Красноярск", "hh_area": "54", "superjob_town": "130", "habr_city_id": "", "trudvsem_region_code": "2400000000000"},
    {"name": "Самара", "hh_area": "78", "superjob_town": "5", "habr_city_id": "", "trudvsem_region_code": "6300000000000"},
    {"name": "Уфа", "hh_area": "99", "superjob_town": "173", "habr_city_id": "", "trudvsem_region_code": "0200000000000"},
    {"name": "Ростов-на-Дону", "hh_area": "76", "superjob_town": "73", "habr_city_id": "", "trudvsem_region_code": "6100000000000"},
    {"name": "Омск", "hh_area": "68", "superjob_town": "17", "habr_city_id": "", "trudvsem_region_code": "5500000000000"},
    {"name": "Краснодар", "hh_area": "53", "superjob_town": "25", "habr_city_id": "", "trudvsem_region_code": "2300000000000"},
    {"name": "Воронеж", "hh_area": "26", "superjob_town": "42", "habr_city_id": "", "trudvsem_region_code": "3600000000000"},
    {"name": "Пермь", "hh_area": "72", "superjob_town": "119", "habr_city_id": "", "trudvsem_region_code": "5900000000000"},
    {"name": "Волгоград", "hh_area": "24", "superjob_town": "89", "habr_city_id": "", "trudvsem_region_code": "3400000000000"},
    {"name": "Вся Россия", "hh_area": "113", "superjob_town": "", "habr_city_id": "", "trudvsem_region_code": ""},
]


def habr_city_for_area(hh_area: str) -> str:
    """habr_city_id для города, выбранного через hh_area в /settings; пусто —
    поиск по Хабру без фильтра города (см. cmd_fetch)."""
    c = find_by_area(hh_area)
    return (c or {}).get("habr_city_id", "") if c else ""


def trudvsem_region_for_area(hh_area: str) -> str:
    """trudvsem_region_code для региона, выбранного через hh_area в /settings;
    пусто — поиск по «Работе России» без фильтра региона (см. cmd_fetch)."""
    c = find_by_area(hh_area)
    return (c or {}).get("trudvsem_region_code", "") if c else ""


def find_by_area(hh_area: str) -> dict | None:
    return next((c for c in CITIES if c["hh_area"] == hh_area), None)


def flatten_hh_areas(nodes: list[dict], parent_name: str | None = None, depth: int = 0) -> list[dict]:
    """HH отдаёт дерево страна → регион → город (глубже 2 уровней редко нужно
    для поиска id). depth 0-1 (страны и их прямые дети — регионы/федеральные
    города) показываем без родителя; глубже — дописываем родителя в скобках
    для однозначности (в одной области может быть несколько похожих названий)."""
    result = []
    for n in nodes:
        label = n["name"] if depth <= 1 else f"{n['name']} ({parent_name})"
        result.append({"id": n["id"], "name": label})
        result.extend(flatten_hh_areas(n.get("areas", []), parent_name=n["name"], depth=depth + 1))
    return result


def flatten_superjob_towns(objects: list[dict]) -> list[dict]:
    return [{"id": str(o["id"]), "name": o["title"]} for o in objects]
