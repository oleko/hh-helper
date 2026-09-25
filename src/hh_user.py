"""
Работа с hh.ru от имени самого пользователя (OAuth authorization_code) — в отличие
от hh_client.py, который ходит токеном приложения (client_credentials) и видит только
публичное. Здесь нужен вход человека: только так доступны его резюме, отклики и
приглашения.

Токен пользователя лежит в таблице settings (ключ hh_user_token, JSON) и живёт около
двух недель; обновляется по refresh_token, но только когда истёк (HH не даёт обновлять
раньше срока). Секретов в логи не пишем.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import urlencode

import requests

from .hh_client import BASE_URL, HHConfig
from .storage import Storage

log = logging.getLogger("hh_user")

AUTH_URL = "https://hh.ru/oauth/authorize"
TOKEN_SETTING = "hh_user_token"


class HHUserError(RuntimeError):
    pass


class AccessForbidden(HHUserError):
    """hh.ru ответил 403 forbidden уже с валидным токеном пользователя: методам
    соискателя (резюме, отклики, публикация) приложение не допущено — эти права
    hh.ru выдаёт только по отдельному одобрению, обычная регистрация приложения их
    не даёт. Проверено вживую: открыт только /me."""


class NotConnected(HHUserError):
    """Пользователь ещё не входил через hh.ru или токен больше не обновляется."""


class HHUserClient:
    def __init__(self, cfg: HHConfig, storage: Storage):
        self.cfg = cfg
        self.storage = storage
        self._session = requests.Session()
        self._session.headers.update({"HH-User-Agent": cfg.user_agent})

    # ---- вход ----

    def authorize_url(self, redirect_uri: str, state: str) -> str:
        return AUTH_URL + "?" + urlencode(
            {"response_type": "code", "client_id": self.cfg.client_id, "redirect_uri": redirect_uri, "state": state}
        )

    def _token_request(self, data: dict[str, str]) -> dict:
        resp = self._session.post(f"{BASE_URL}/token", data=data, timeout=20)
        if resp.status_code != 200:
            raise HHUserError(f"hh.ru отказал в выдаче токена ({resp.status_code}): {resp.text[:300]}")
        return resp.json()

    def _store(self, payload: dict) -> None:
        self.storage.set_setting(
            TOKEN_SETTING,
            json.dumps({
                "access_token": payload["access_token"],
                "refresh_token": payload.get("refresh_token"),
                # запас в минуту, чтобы не упасть на границе срока
                "expires_at": time.time() + int(payload.get("expires_in", 1209600)) - 60,
            }),
        )

    def exchange_code(self, code: str, redirect_uri: str) -> None:
        self._store(self._token_request({
            "grant_type": "authorization_code",
            "client_id": self.cfg.client_id,
            "client_secret": self.cfg.client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        }))

    def _load(self) -> dict | None:
        raw = self.storage.get_setting(TOKEN_SETTING)
        if not raw:
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    def connected(self) -> bool:
        return self._load() is not None

    def disconnect(self) -> None:
        self.storage.set_setting(TOKEN_SETTING, "")

    def _refresh(self, tok: dict) -> dict:
        if not tok.get("refresh_token"):
            raise NotConnected("Нет refresh_token — войди через hh.ru заново.")
        try:
            payload = self._token_request({"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})
        except HHUserError as e:
            raise NotConnected(f"Не удалось обновить токен: {e}. Войди через hh.ru заново.") from e
        self._store(payload)
        return self._load() or {}

    def _access_token(self) -> str:
        tok = self._load()
        if not tok:
            raise NotConnected("Ты ещё не вошёл через hh.ru.")
        if time.time() >= tok.get("expires_at", 0):
            tok = self._refresh(tok)
        return tok["access_token"]

    # ---- запросы ----

    def request(self, method: str, path: str, params: dict | None = None, json_body: Any = None) -> requests.Response:
        headers = {"Authorization": f"Bearer {self._access_token()}"}
        resp = self._session.request(
            method, f"{BASE_URL}{path}", params=params, json=json_body, headers=headers, timeout=30
        )
        if resp.status_code in (401, 403) and "token" in resp.text.lower() and "expired" in resp.text.lower():
            tok = self._refresh(self._load() or {})
            headers["Authorization"] = f"Bearer {tok['access_token']}"
            resp = self._session.request(
                method, f"{BASE_URL}{path}", params=params, json=json_body, headers=headers, timeout=30
            )
        return resp

    def get_json(self, path: str, params: dict | None = None) -> dict:
        resp = self.request("GET", path, params=params)
        if resp.status_code == 403 and '"forbidden"' in resp.text:
            raise AccessForbidden(f"hh.ru 403 forbidden на {path}")
        if resp.status_code >= 400:
            raise HHUserError(f"hh.ru {resp.status_code} на {path}: {resp.text[:300]}")
        return resp.json()

    # ---- данные ----

    def me(self) -> dict:
        return self.get_json("/me")

    def my_resumes(self) -> list[dict]:
        return self.get_json("/resumes/mine").get("items", [])

    def resume(self, resume_id: str) -> dict:
        return self.get_json(f"/resumes/{resume_id}")

    def negotiations(self, max_pages: int = 10, per_page: int = 100) -> list[dict]:
        items: list[dict] = []
        for page in range(max_pages):
            data = self.get_json("/negotiations", {"page": page, "per_page": per_page})
            items.extend(data.get("items", []))
            if page + 1 >= data.get("pages", 1):
                break
            time.sleep(0.3)
        return items

    def publish_resume(self, resume_id: str) -> tuple[bool, str]:
        """Поднять резюме в поиске — то же, что кнопка «Поднять» на hh.ru; по клику
        человека, не по расписанию. Возвращает (успех, сообщение)."""
        resp = self.request("POST", f"/resumes/{resume_id}/publish")
        if resp.status_code in (200, 201, 204):
            return True, "Резюме поднято."
        return False, f"hh.ru {resp.status_code}: {resp.text[:300]}"


def _line(*parts: Any) -> str:
    return " — ".join(str(p) for p in parts if p)


def resume_to_text(data: dict) -> str:
    """Плоский текст резюме из JSON API для оценки моделью. Контакты и точные
    персональные данные намеренно не включаем: для оценки они не нужны."""
    out: list[str] = []
    title = data.get("title")
    if title:
        out.append(f"Желаемая должность: {title}")
    roles = [r.get("name") for r in (data.get("professional_roles") or []) if r.get("name")]
    if roles:
        out.append("Профессиональные роли: " + ", ".join(roles))
    salary = data.get("salary") or {}
    if salary.get("amount"):
        out.append(f"Желаемая зарплата: {salary['amount']} {salary.get('currency', '')}".strip())
    area = (data.get("area") or {}).get("name")
    if area:
        out.append(f"Город: {area}")
    months = (data.get("total_experience") or {}).get("months")
    if months:
        out.append(f"Общий стаж: {months // 12} л. {months % 12} мес.")
    if data.get("skills"):
        out.append(f"О себе:\n{data['skills']}")
    skill_set = data.get("skill_set") or []
    if skill_set:
        out.append("Ключевые навыки: " + ", ".join(str(s) for s in skill_set))
    exp = data.get("experience") or []
    if exp:
        out.append("Опыт работы:")
        for e in exp:
            head = _line(e.get("position"), e.get("company"), f"{e.get('start', '')} — {e.get('end') or 'по настоящее время'}")
            out.append(f"- {head}")
            if e.get("description"):
                out.append(f"  {e['description']}")
    edu = data.get("education") or {}
    edu_lines = [
        _line(p.get("name"), p.get("organization"), p.get("result"), p.get("year"))
        for group in ("primary", "additional", "attestation")
        for p in (edu.get(group) or [])
    ]
    if edu_lines:
        out.append("Образование и курсы:")
        out.extend(f"- {line}" for line in edu_lines if line)
    langs = [_line(l.get("name"), (l.get("level") or {}).get("name")) for l in (data.get("language") or [])]
    if langs:
        out.append("Языки: " + "; ".join(x for x in langs if x))
    return "\n".join(out)


def summarize_negotiations(items: list[dict]) -> dict:
    """Воронка откликов: сколько всего, в каких состояниях, доля просмотренных
    работодателем, приглашений и отказов. Разбор defensive: формат ответа сверяем
    вживую, поэтому недостающие поля не роняют страницу."""
    total = len(items)
    states: dict[str, int] = {}
    viewed = invited = discarded = unanswered = 0
    for it in items:
        state = it.get("state") or {}
        sid = state.get("id") or "unknown"
        states[state.get("name") or sid] = states.get(state.get("name") or sid, 0) + 1
        is_viewed = bool(it.get("viewed_by_opponent"))
        viewed += is_viewed
        if "invitation" in sid or sid in ("interview", "phone_interview"):
            invited += 1
        elif sid.startswith("discard"):
            discarded += 1
        elif sid == "response" and not is_viewed:
            unanswered += 1
    pct = lambda n: round(n / total * 100, 1) if total else None
    return {
        "total": total, "states": sorted(states.items(), key=lambda kv: -kv[1]),
        "viewed": viewed, "viewed_pct": pct(viewed),
        "invited": invited, "invited_pct": pct(invited),
        "discarded": discarded, "discarded_pct": pct(discarded),
        "unanswered": unanswered, "unanswered_pct": pct(unanswered),
    }
