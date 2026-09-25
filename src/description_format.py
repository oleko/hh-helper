"""Восстановление структуры у «плоского» текста вакансии.

«Работа России» (и иногда другие источники) отдаёт описание одной строкой без
переносов и разметки: заголовки разделов («Вам предстоит», «Мы ожидаем от
вас», «Мы предлагаем») и пункты списков склеены пробелами. Разбиваем это
эвристически: сначала по известным заголовкам, затем по началу нового пункта
(слово с заглавной кириллической буквы после слова, которое не предлог).
"""
from __future__ import annotations

import html
import re

_HEADINGS = [
    "Вам предстоит", "Что предстоит делать", "Чем предстоит заниматься", "Чем вы будете заниматься",
    "Мы ожидаем от вас", "Мы ожидаем от Вас", "Мы ждём от вас", "Мы ждем от вас", "Ждём от вас", "Ждем от вас",
    "Что мы ожидаем", "Наши ожидания",
    "Мы предлагаем", "Что мы предлагаем", "Что предлагаем", "Предлагаем", "Условия работы", "Условия",
    "Обязанности", "Требования", "Квалификация", "Задачи", "О компании", "О вакансии",
]
_HEADING_RE = re.compile(
    r"(?<![\wА-Яа-яЁё])(" + "|".join(sorted((re.escape(h) for h in _HEADINGS), key=len, reverse=True)) + r")(?![\wА-Яа-яЁё])\s*:?",
)

# после этих слов заглавная буква — обычно часть предложения (имя собственное), а не новый пункт
_GLUE_WORDS = {
    "в", "во", "на", "с", "со", "к", "ко", "по", "из", "за", "от", "до", "для", "при", "под", "над",
    "о", "об", "и", "а", "но", "или", "не", "как", "что", "у", "без", "через", "между", "около",
}
_UPPER_CYR_WORD = re.compile(r"[А-ЯЁ][а-яё]")


def _split_items(text: str) -> list[str]:
    words = text.split()
    items: list[list[str]] = []
    for word in words:
        if not items:
            items.append([word])
            continue
        prev = items[-1][-1]
        cur = items[-1]
        prev_bare = prev.lower().strip(".,;:!?()«»\"'")
        starts_item = bool(_UPPER_CYR_WORD.match(word))
        core = prev.strip(".,;:!?()«»\"'")
        prev_is_abbr = len(core) >= 2 and core.isascii() and core.isalpha() and core.isupper()  # OTC, KPI, SOP
        prev_is_lower_or_paren = prev[:1].islower() or prev.endswith(")") or prev.endswith("»") or prev_is_abbr
        # «Ноутбук Комфортный …»: заглавное после заглавного, если пункт пока из одного слова
        prev_is_single_word_item = len(cur) == 1
        # запятая/двоеточие в конце прошлого слова — продолжение фразы, не новый пункт
        continues = prev.endswith((",", ":", ";", "-", "—")) or prev_bare in _GLUE_WORDS
        if starts_item and not continues and (prev_is_lower_or_paren or prev_is_single_word_item):
            items.append([word])
        else:
            items[-1].append(word)
    return [" ".join(i) for i in items]


def structure_flat_text(text: str) -> str:
    """Возвращает безопасный HTML (<h4>, <ul>/<li>, <p>) либо <p> с исходным текстом,
    если структуру найти не удалось."""
    text = " ".join((text or "").split())
    if not text:
        return "<p><em>Описание отсутствует.</em></p>"
    parts = _HEADING_RE.split(text)
    # split с группой: [до, заголовок, тело, заголовок, тело, ...]
    preamble = parts[0].strip()
    sections: list[tuple[str | None, str]] = []
    if preamble:
        sections.append((None, preamble))
    for i in range(1, len(parts), 2):
        sections.append((parts[i], parts[i + 1].strip() if i + 1 < len(parts) else ""))

    out: list[str] = []
    for heading, body in sections:
        if heading is None:
            out.append(f"<p>{html.escape(body)}</p>")
            continue
        if not body:
            continue  # пустой заголовок сразу перед следующим («Обязанности: Вам предстоит…»)
        out.append(f"<h4>{html.escape(heading)}</h4>")
        items = _split_items(body)
        if len(items) > 1:
            out.append("<ul>" + "".join(f"<li>{html.escape(it)}</li>" for it in items) + "</ul>")
        else:
            out.append(f"<p>{html.escape(body)}</p>")
    return "".join(out) or f"<p>{html.escape(text)}</p>"
