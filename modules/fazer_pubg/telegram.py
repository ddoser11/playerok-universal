import asyncio
import re
import secrets
import time
from collections import Counter
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core import access
from tgbot.helpful import resolve_item_lines, throw_float_message
from .provider import AUTO, Provider, Review, field_key, uc_packages, split_uc
from .service import DEFAULT_MESSAGE, pubg


class PubgStates(StatesGroup):
    lot = State()
    message = State()


def owner(event):
    return pubg.active and access.is_private(event) and access.is_owner(event)


router = Router()
router.message.filter(owner)
router.callback_query.filter(owner)


async def register_command(tgbot):
    commands = await tgbot.bot.get_my_commands()
    if not any(c.command == "pubg" for c in commands):
        await tgbot.bot.set_my_commands([*commands, BotCommand(command="pubg", description="🎮 PUBG Mobile UC")])


async def show(event, state, text, rows=None):
    callback = event if isinstance(event, CallbackQuery) else None
    token = secrets.token_hex(4)
    await state.update_data(pubg_token=token)
    keyboard = [[InlineKeyboardButton(text=label, callback_data=f"pubg:{token}:{action}")
                 for label, action in row] for row in (rows or [])]
    if not rows or rows[-1][0][1] != "toggle":
        keyboard.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"pubg:{token}:home")])
    await throw_float_message(state, callback.message if callback else event, text,
                              InlineKeyboardMarkup(inline_keyboard=keyboard), callback)


@router.message(Command("pubg", "fazer_pubg"))
async def home(message, state, note=""):
    await state.set_state(None)
    await state.update_data(pubg_draft=None)
    cfg = pubg.config()
    catalog = cfg["catalog"]
    status = "включена" if cfg["enabled"] else "выключена"
    text = (f"<b>🎮 PUBG Mobile UC · FazerCards</b>\n\nАвтовыдача {status}\n"
            f"Товаров · {len(cfg['items'])}\nКаталог · {escape(catalog.get('name', 'не настроен'))}")
    if catalog and catalog.get("category") != AUTO:
        text += "\n⚠️ Сохраните пакеты Auto перед включением выдачи."
    for value, offer in catalog.get("offers", {}).items():
        text += f"\n{value} UC → {escape(offer['name'])}"
    if note:
        text += "\n\n" + escape(note)
    await show(message, state, text, [
        [("💎 Выбрать пакеты", "catalog"), ("💰 Баланс", "balance")],
        [("➕ Добавить товар", "add"), ("🛍 Товары", "lots")],
        [("📋 Заказы", "jobs"), ("⚠️ Вручную", "manual")],
        [("💬 Сообщение после выдачи", "message")],
        [("⏸ Приостановить" if cfg["enabled"] else "▶️ Включить", "toggle")],
    ])


JOB_LABELS = {"new": "новый", "reply": "получен ID", "waiting": "ожидает ID", "asking": "запрос ID",
              "paying": "оплата", "poll": "доставка", "done": "выполнен", "manual": "вручную"}

PART_LABELS = {"sending": "отправка", "pending": "проверка доставки", "retry": "ожидает повтора",
               "done": "доставлено", "rejected": "отклонено", "review": "требует сверки"}


def details(deal_id):
    with pubg.db() as db:
        job = db.execute("SELECT * FROM jobs WHERE id=?", (deal_id,)).fetchone()
    if not job:
        return "Сделка не найдена в локальной истории PUBG."
    parts = pubg.parts(deal_id)
    delivered = sum(p["size"] for p in parts if p["state"] == "done")
    lines = [f"PUBG · {deal_id}", f"{JOB_LABELS[job['state']]} · подтверждено {delivered}/{job['amount']} UC"]
    if job["reason"]:
        lines.append(job["reason"])
    for part in parts:
        line = f"№{part['idx']} · {part['size']} UC · {PART_LABELS.get(part['state'], part['state'])}"
        if part["tries"]:
            line += f" · POST × {part['tries']}"
        if part["remote"]:
            line += f" · {part['remote']}"
        if part["error"]:
            line += " · " + part["error"]
        if part["state"] == "retry" and job["state"] == "poll":
            line += f" · через ~{max(0, round(part['due'] - time.time()))} с"
        lines.append(line)
    return "\n".join(lines)


@router.message(Command("ucstatus"))
async def order_details(message, command):
    value = (command.args or "").strip()
    match = re.fullmatch(r"(?:https://playerok\.com/deals?/)?([a-zA-Z0-9_-]{1,100})/?", value)
    if not match:
        return await message.answer("Отправьте /ucstatus и ID или ссылку на сделку через пробел.")
    text = await asyncio.to_thread(details, match[1])
    while text:
        end = len(text) if len(text) <= 3500 else max(1, text.rfind("\n", 0, 3500))
        await message.answer(text[:end], parse_mode=None)
        text = text[end:].lstrip("\n")


def history(manual):
    with pubg.db() as db:
        rows = db.execute("SELECT * FROM jobs WHERE (?=0 OR state='manual') ORDER BY rowid DESC LIMIT 15",
                          (manual,)).fetchall()
    lines = []
    for job in rows:
        delivered = sum(p["size"] for p in pubg.parts(job["id"]) if p["state"] == "done")
        url = "https://playerok.com/deal/" + escape(job["id"])
        lines.append(f'<a href="{url}">{delivered}/{job["amount"]} UC · {escape(job["id"][:8])}</a>'
                     f' · {JOB_LABELS[job["state"]]} {escape(job["reason"][:90])}')
    return "\n".join(lines + ["\nПодробнее · /ucstatus и ID сделки"]) if lines else "Заказов пока нет."


@router.callback_query(F.data.startswith("pubg:"))
async def navigate(callback, state):
    data = await state.get_data()
    _, token, action, *args = callback.data.split(":")
    if token != data.get("pubg_token"):
        return await callback.answer("Откройте /pubg заново.", show_alert=True)
    await state.set_state(None)
    draft = data.get("pubg_draft") or {}
    cfg = pubg.config()
    try:
        if action == "message":
            await state.set_state(PubgStates.message)
            text = ("<b>💬 Сообщение после выдачи</b>\n\n"
                    + escape(cfg.get("message") or DEFAULT_MESSAGE)
                    + "\n\nОтправьте новый текст до 1000 символов. Вместо <code>{quantity}</code> "
                      "бот подставит общее количество UC в заказе.")
            return await show(callback, state, text, [[("Вернуть стандартный текст", "reset_message")]])
        if action == "reset_message":
            with pubg.edit() as current:
                current.pop("message", None)
            return await home(callback, state, "Стандартный текст восстановлен.")
        if action == "balance":
            result = await asyncio.to_thread(Provider().request, "balance")
            return await home(callback, state, f"Баланс · {result['balance']} USD")
        if action == "toggle":
            if not cfg["enabled"]:
                if not cfg["catalog"] or not cfg["items"]:
                    return await home(callback, state, "Сначала выберите пакеты и добавьте товар.")
                await asyncio.to_thread(Provider().check_setup, cfg["catalog"])
            with pubg.edit() as current:
                current["enabled"] = not cfg["enabled"]
                if current["enabled"]:
                    current["since"] = time.time()
            return await home(callback, state)
        if action in ("catalog", "save_catalog") and cfg["enabled"]:
            return await home(callback, state, "Приостановите выдачу перед сменой пакетов.")
        if action == "catalog":
            catalog = await asyncio.to_thread(Provider().catalog)
            draft = dict(category=AUTO, name=catalog["name"], order_key=field_key(catalog["fields"]),
                         offers=uc_packages(catalog))
            await state.update_data(pubg_draft=draft)
            text = "\n".join(f"{n} UC · {escape(str(o['price_usd']))} USD"
                             for n, o in draft["offers"].items())
            return await show(callback, state, escape(catalog["name"]) + "\n" + text,
                              [[("Сохранить пакеты", "save_catalog")]])
        if action == "save_catalog":
            if draft.get("category") != AUTO or not draft.get("offers"):
                raise Review("Откройте каталог заново.")
            with pubg.edit() as current:
                current["catalog"] = draft
            return await home(callback, state, "Пакеты сохранены.")
        if action == "add":
            await state.set_state(PubgStates.lot)
            return await show(callback, state, "Отправьте ссылку на товар и количество UC через пробел.\n"
                              "Например, https://playerok.com/products/… 180")
        if action == "save_lot":
            with pubg.edit() as current:
                current["items"] = [i for i in current["items"] if i["id"] != draft["id"]]
                current["items"].append(dict(draft, since=time.time()))
            return await home(callback, state, "Товар сохранён.")
        if action == "lots":
            items = cfg["items"]
            await state.update_data(pubg_draft={"items": items})
            return await show(callback, state, "Нажмите на товар для отвязки.", [
                [(f"✕ {i['uc']} UC · {i['name'][:42]}", f"remove:{n}")] for n, i in enumerate(items)])
        if action == "remove":
            lot = draft["items"][int(args[0])]
            with pubg.edit() as current:
                if lot in current["items"]:
                    current["items"].remove(lot)
            return await home(callback, state, "Список обновлён.")
        if action in ("jobs", "manual"):
            return await show(callback, state, await asyncio.to_thread(history, action == "manual"))
    except Review as error:
        return await home(callback, state, str(error))
    except Exception:
        return await home(callback, state, "Не удалось выполнить действие. Проверьте подключение и ключ FazerCards.")
    await home(callback, state)


@router.message(PubgStates.lot, F.text)
async def add_lot(message, state):
    try:
        link, value = message.text.strip().rsplit(maxsplit=1)
        if not value.isdecimal() or len(value) > 6:
            raise ValueError
        total = int(value)
        offers = pubg.config()["catalog"].get("offers")
        if not offers:
            return await home(message, state, "Сначала выберите пакеты UC.")
        try:
            parts = split_uc(total, offers)
        except ValueError as error:
            return await show(message, state, str(error))
        items, _ = await resolve_item_lines([link])
        item = items[0]
    except Exception:
        return await show(message, state, "Проверьте ссылку и укажите целое количество UC через пробел.")
    if await state.get_state() != PubgStates.lot.state:
        return
    await state.set_state(None)
    await state.update_data(pubg_draft=dict(item, uc=total))
    plan = " + ".join(f"{n} × {count}" for n, count in Counter(parts).items())
    await show(message, state, f"<b>{escape(item['name'])}</b>\n{total} UC = {plan}\n"
               "Каждая продажа оплачивается с баланса FazerCards.", [[("Сохранить товар", "save_lot")]])


@router.message(PubgStates.message, F.text, ~F.text.startswith("/"))
async def set_message(message, state):
    text = message.text.strip()
    if not text or len(text) > 1000:
        return await show(message, state, "Отправьте от 1 до 1000 символов.")
    with pubg.edit() as cfg:
        cfg["message"] = text
    await home(message, state, "Сообщение после выдачи сохранено.")
