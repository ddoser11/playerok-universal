import asyncio
import secrets
import time
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from core import access
from tgbot.helpful import resolve_item_lines, throw_float_message
from .provider import UC_CATEGORIES, Provider, Review, field_key, uc_packages, split_uc
from .service import pubg


class PubgStates(StatesGroup):
    lot = State()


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
    for value, offer in catalog.get("offers", {}).items():
        text += f"\n{value} UC → {escape(offer['name'])}"
    if note:
        text += "\n\n" + escape(note)
    await show(message, state, text, [
        [("💎 Выбрать пакеты", "catalog"), ("💰 Баланс", "balance")],
        [("➕ Добавить товар", "add"), ("🛍 Товары", "lots")],
        [("📋 Заказы", "jobs"), ("⚠️ Вручную", "manual")],
        [("⏸ Приостановить" if cfg["enabled"] else "▶️ Включить", "toggle")],
    ])


def history(manual):
    with pubg.db() as db:
        rows = db.execute("SELECT * FROM jobs WHERE (?=0 OR state='manual') ORDER BY rowid DESC LIMIT 15",
                          (manual,)).fetchall()
    labels = {"new": "новый", "reply": "проверка ID", "waiting": "ожидает ID", "asking": "запрос ID",
              "paying": "оплата", "poll": "доставка", "done": "выполнен", "manual": "вручную"}
    lines = []
    for job in rows:
        delivered = sum(p["size"] for p in pubg.parts(job["id"]) if p["state"] == "done")
        url = "https://playerok.com/deal/" + escape(job["id"])
        lines.append(f'<a href="{url}">{delivered}/{job["amount"]} UC · {escape(job["id"][:8])}</a>'
                     f' · {labels[job["state"]]} {escape(job["reason"])}')
    return "\n".join(lines) or "Заказов пока нет."


def choose(offers, step):
    return [[(f"{o['name']} · ${o['price_usd']}"[:60], f"{step}:{i}")]
            for i, o in enumerate(offers)]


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
        if action in ("catalog", "game", "small", "big", "save_catalog") and cfg["enabled"]:
            return await home(callback, state, "Приостановите выдачу перед сменой пакетов.")
        if action == "catalog":
            games = await asyncio.to_thread(Provider().games)
            if not games:
                raise Review("В списке игр с проверкой ID нет PUBG Mobile.")
            await state.update_data(pubg_draft={"games": games})
            return await show(callback, state, "Выберите категорию PUBG Mobile.", [
                [(g["name"], f"game:{i}")] for i, g in enumerate(games)])
        if action == "game":
            game = draft["games"][int(args[0])]
            category = game["category_id"]
            catalog = await asyncio.to_thread(Provider().catalog, category)
            offers = [o for o in catalog["offers"] if o.get("offer_id")]
            draft = dict(category=category, name=game["name"], validate_key=field_key(game["fields"]),
                         order_key=field_key(catalog["fields"]), options=offers, offers={})
            if category in UC_CATEGORIES:
                draft["offers"] = uc_packages(catalog)
                await state.update_data(pubg_draft=draft)
                text = "\n".join(f"{n} UC · {escape(str(o['price_usd']))} USD"
                                 for n, o in draft["offers"].items())
                return await show(callback, state, escape(catalog["name"]) + "\n" + text,
                                  [[("Сохранить пакеты", "save_catalog")]])
            await state.update_data(pubg_draft=draft)
            return await show(callback, state, "Выберите пакет на <b>60 UC</b>.", choose(offers, "small"))
        if action in ("small", "big"):
            offer = draft["options"].pop(int(args[0]))
            draft["offers"]["60" if action == "small" else "325"] = offer
            await state.update_data(pubg_draft=draft)
            if action == "small":
                return await show(callback, state, "Выберите пакет на <b>325 UC</b>.", choose(draft["options"], "big"))
            text = "\n".join(f"{size} UC → {escape(o['name'])}" for size, o in draft["offers"].items())
            return await show(callback, state, "Проверьте соответствие номиналов\n" + text,
                              [[("Сохранить пакеты", "save_catalog")]])
        if action == "save_catalog":
            draft.pop("options")
            if len({o["offer_id"] for o in draft["offers"].values()}) != 2:
                raise Review("Выберите два разных пакета.")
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
        parts = split_uc(total)
        items, _ = await resolve_item_lines([link])
        item = items[0]
    except Exception:
        return await show(message, state, "Проверьте ссылку и сумму. Нужна точная комбинация 60 и 325 UC.")
    if await state.get_state() != PubgStates.lot.state:
        return
    await state.set_state(None)
    await state.update_data(pubg_draft=dict(item, uc=total))
    plan = " + ".join(f"{n} × {parts.count(n)}" for n in (325, 60) if n in parts)
    await show(message, state, f"<b>{escape(item['name'])}</b>\n{total} UC = {plan}\n"
               "Каждая продажа оплачивается с баланса FazerCards.", [[("Сохранить товар", "save_lot")]])
