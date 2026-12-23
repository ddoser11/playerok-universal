"""Диагностика каталога PUBG Mobile для Playerok Universal 1.26.3 и 2.0.2."""
import asyncio
import os
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import requests
from aiogram import Router
from aiogram.filters import Command

from core import access

NAME = "fazertest"
VERSION = "1.2"
PREFIX = "🔎 FazerCards"
DESCRIPTION = "Категории PUBG, цены, номиналы и поля получения. Команда /fazertest в личке."
AUTHORS = "ddoser11"
LINKS = "https://github.com/ddoser11/playerok-universal"
router = Router()
TELEGRAM_BOT_ROUTERS = [router]
module = None
busy = False


async def enabled(current):
    global module
    module = current


BOT_EVENT_HANDLERS = {"ON_MODULE_ENABLED": [enabled]}


def saved_key():
    key = os.getenv("FAZER_API_KEY", "").strip()
    if key:
        return key
    path = Path("bot_data/fazer_stars.sqlite3")
    if not path.is_file():
        return ""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT value FROM settings WHERE key='api_key'").fetchone()
        return row[0].strip() if row else ""


class CatalogError(Exception):
    pass


def read(key, endpoint, **params):
    if endpoint not in ("topups", "topups/validate-id", "topups/offers"):
        raise ValueError("Недопустимый запрос")
    for attempt in range(3):
        delay = 2 ** attempt
        try:
            response = requests.get("https://api.fzr.cards/api/v2/" + endpoint,
                                    headers={"X-API-Key": key}, params=params,
                                    allow_redirects=False, timeout=(8, 30))
            if response.status_code == 200:
                result = response.json()
                if not isinstance(result, dict) or result.get("ok") is not True:
                    raise CatalogError(f"{endpoint} · данные недоступны")
                return result
            reason = f"HTTP {response.status_code}"
            if response.status_code not in (429, 500, 502, 503, 504):
                break
            wait = response.headers.get("Retry-After")
            if wait:
                if not wait.isdecimal() or int(wait) > 30:
                    reason += " · повторите позже"
                    break
                delay = max(delay, int(wait))
        except requests.Timeout:
            reason = "время ожидания истекло"
        except requests.exceptions.SSLError:
            reason = "ошибка TLS"
            break
        except ValueError:
            reason = "ответ не в формате JSON"
        except requests.RequestException as exc:
            reason = type(exc).__name__
        if attempt < 2:
            time.sleep(delay)
    raise CatalogError(f"{endpoint} · {reason}")


def fields(rows):
    if not rows:
        return ["  Поля не указаны"]
    lines = []
    for field in rows:
        required = field.get("required", field.get("is_required"))
        note = {True: "обязательное", False: "необязательное"}.get(required, "обязательность не указана")
        lines.append(f"  {field.get('label') or 'Без названия'} · key={field.get('key')} · "
                     f"{field.get('type') or '?'} · {note}")
        for option in field.get("options") or []:
            if isinstance(option, dict):
                parts = [f"{k}={option[k]}" for k in ("key", "label", "value", "name", "id") if k in option]
                lines.append("    " + (" · ".join(parts) or "формат варианта неизвестен"))
    return lines


def report(key, short=False):
    games, validation = {}, {}
    lines = ["🎮 PUBG Mobile · каталог FazerCards"]
    pattern = re.compile(r"pubg|пубг|playerunknown", re.I)
    if short:
        games.update(pubg_mobile_auto="PUBG Mobile (Auto)", pubg_mobile_reserve="PUBG Mobile (Reserve)")
    try:
        cursors = set()
        params = {"limit": 500}
        while not short:
            page = read(key, "topups", **params)
            for game in page["items"]:
                if pattern.search(game["name"]):
                    games[game["category_id"]] = game["name"]
            meta = page["meta"]
            if not meta["has_more"]:
                break
            cursor = meta.get("next_cursor")
            if not cursor or cursor in cursors:
                lines.append("Не все страницы каталога доступны.")
                break
            cursors.add(cursor)
            params["cursor"] = cursor
    except CatalogError as error:
        lines.append(str(error))
    try:
        for game in read(key, "topups/validate-id")["items"]:
            cid = game["category_id"]
            if cid in games or (not short and pattern.search(game["name"])):
                games.setdefault(cid, game["name"])
                validation[cid] = game["fields"]
    except CatalogError as error:
        lines.append(str(error))
    if not games:
        lines.append("В полученных данных категорий PUBG не найдено.")
    for cid, name in games.items():
        lines.extend(["", name, f"category_id={cid}", "Проверка игрового ID"])
        lines.extend(fields(validation[cid]) if cid in validation else ["  Нет данных о проверке"])
        try:
            catalog = read(key, "topups/offers", category_id=cid)
            if catalog.get("category_id") != cid:
                raise CatalogError("Категория в ответе не совпадает. Пакеты пропущены.")
        except CatalogError as error:
            lines.append(str(error))
            continue
        lines.append("Поля пополнения")
        lines.extend(fields(catalog["fields"]))
        lines.append("Пакеты · цена в USD · offer_id")
        if not catalog["offers"]:
            lines.append("  Пакетов нет")
        for offer in catalog["offers"]:
            lines.append(f"{offer['name']} · {offer['price_usd']} · {offer.get('offer_id') or 'нет ID'}")
    return "\n".join(lines).replace(key, "[скрыто]")


def validation_report(key):
    try:
        games = read(key, "topups/validate-id")["items"]
    except CatalogError as error:
        return str(error)
    lines = [f"Проверка ID · категорий: {len(games)}"]
    for game in games:
        lines.append(f"{game['name']} · {game['category_id']}")
        if re.search(r"pubg|пубг|playerunknown|battleground", lines[-1], re.I):
            lines.extend(fields(game["fields"]))
    return "\n".join(lines).replace(key, "[скрыто]")


def diagnose(short=False, ids=False):
    try:
        key = saved_key()
        if not key:
            return "Ключ FazerCards не найден. Проверьте настройку ключа в Stars или FAZER_API_KEY."
        return validation_report(key) if ids else report(key, short)
    except sqlite3.Error:
        return "Не удалось прочитать настройки Stars."
    except Exception:
        return "Не удалось разобрать каталог FazerCards. Проверьте доступность API."


@router.message(Command("fazertest"))
async def show(message, command):
    global busy
    if not module or not module.enabled or not access.is_private(message) or not access.is_owner(message):
        return
    if busy:
        return await message.answer("Проверка уже идёт.")
    busy = True
    try:
        mode = (command.args or "").strip().lower()
        text = await asyncio.to_thread(diagnose, mode == "pubg", mode == "ids")
        while text:
            end = 1900
            if len(text) > end:
                end = text.rfind("\n", 0, end) or end
                if end < 0:
                    end = 1900
            await message.answer(text[:end], parse_mode=None)
            text = text[end:].lstrip("\n")
    finally:
        busy = False
