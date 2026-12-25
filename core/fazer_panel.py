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
from core.fazer_api import Review


JOB_LABELS = {"new": "новый", "reply": "получен ID", "waiting": "ожидает ID", "asking": "запрос ID",
              "paying": "оплата", "poll": "доставка", "done": "выполнен", "manual": "вручную"}

PART_LABELS = {"sending": "отправка", "pending": "проверка доставки", "retry": "ожидает повтора",
               "done": "доставлено", "rejected": "отклонено", "review": "требует сверки"}


class TopupPanel:
    """Раздельные команды, состояния и кнопки для каждой игры."""

    def __init__(self, queue, title, example):
        self.queue = queue
        self.title = title
        self.example = example
        self.cmd = queue.prefix
        self.token = self.cmd + "_token"
        self.draft = self.cmd + "_draft"
        self.states = type(self.cmd.title() + "States", (StatesGroup,), {"lot": State(), "message": State()})
        self.router = Router()
        self.router.message.filter(self.owner)
        self.router.callback_query.filter(self.owner)
        self.router.message.register(self.home, Command(self.cmd, queue.name))
        self.router.message.register(self.order_details, Command(queue.status_command))
        self.router.callback_query.register(self.navigate, F.data.startswith(self.cmd + ":"))
        self.router.message.register(self.add_lot, self.states.lot, F.text, ~F.text.startswith("/"))
        self.router.message.register(self.set_message, self.states.message, F.text, ~F.text.startswith("/"))

    def owner(self, event):
        return self.queue.active and access.is_private(event) and access.is_owner(event)

    async def register_command(self, tgbot):
        commands = await tgbot.bot.get_my_commands()
        if not any(c.command == self.cmd for c in commands):
            await tgbot.bot.set_my_commands([*commands, BotCommand(command=self.cmd, description=self.title)])

    async def show(self, event, state, text, rows=None):
        callback = event if isinstance(event, CallbackQuery) else None
        token = secrets.token_hex(4)
        await state.update_data(**{self.token: token})
        keyboard = [[InlineKeyboardButton(text=label, callback_data=f"{self.cmd}:{token}:{action}")
                     for label, action in row] for row in (rows or [])]
        if not rows or rows[-1][0][1] != "toggle":
            keyboard.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"{self.cmd}:{token}:home")])
        await throw_float_message(state, callback.message if callback else event, text,
                                  InlineKeyboardMarkup(inline_keyboard=keyboard), callback)

    async def home(self, message, state, note=""):
        await state.set_state(None)
        await state.update_data(**{self.draft: None})
        cfg = self.queue.config()
        catalog = cfg["catalog"]
        status = "включена" if cfg["enabled"] else "выключена"
        text = (f"<b>{self.title} · FazerCards</b>\n\nАвтовыдача {status}\n"
                f"Товаров · {len(cfg['items'])}\nКаталог · {escape(catalog.get('name', 'не настроен'))}")
        if catalog and catalog.get("category") != self.queue.category:
            text += "\n⚠️ Сохраните пакеты заново перед включением выдачи."
        for value, offer in catalog.get("offers", {}).items():
            text += f"\n{value} {self.queue.unit} → {escape(offer['name'])}"
        if note:
            text += "\n\n" + escape(note)
        await self.show(message, state, text, [
            [("💎 Выбрать пакеты", "catalog"), ("💰 Баланс", "balance")],
            [("➕ Добавить товар", "add"), ("🛍 Товары", "lots")],
            [("📋 Заказы", "jobs"), ("⚠️ Вручную", "manual")],
            [("💬 Сообщение после выдачи", "message")],
            [("⏸ Приостановить" if cfg["enabled"] else "▶️ Включить", "toggle")],
        ])

    def details(self, deal_id):
        with self.queue.db() as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (deal_id,)).fetchone()
        if not job:
            return f"Сделка не найдена в локальной истории {self.queue.game}."
        parts = self.queue.parts(deal_id)
        delivered = sum(p["size"] for p in parts if p["state"] == "done")
        lines = [f"{self.queue.game} · {deal_id}", f"{JOB_LABELS[job['state']]} · подтверждено {delivered}/{job['amount']} {self.queue.unit}"]
        if job["reason"]:
            lines.append(job["reason"])
        for part in parts:
            line = f"№{part['idx']} · {part['size']} {self.queue.unit} · {PART_LABELS.get(part['state'], part['state'])}"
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

    async def order_details(self, message, command):
        value = (command.args or "").strip()
        match = re.fullmatch(r"(?:https://playerok\.com/deals?/)?([a-zA-Z0-9_-]{1,100})/?", value)
        if not match:
            return await message.answer(f"Отправьте /{self.queue.status_command} и ID или ссылку на сделку через пробел.")
        text = await asyncio.to_thread(self.details, match[1])
        while text:
            end = len(text) if len(text) <= 3500 else max(1, text.rfind("\n", 0, 3500))
            await message.answer(text[:end], parse_mode=None)
            text = text[end:].lstrip("\n")

    def history(self, manual):
        with self.queue.db() as db:
            rows = db.execute("SELECT * FROM jobs WHERE (?=0 OR state='manual') ORDER BY rowid DESC LIMIT 15",
                              (manual,)).fetchall()
        lines = []
        for job in rows:
            delivered = sum(p["size"] for p in self.queue.parts(job["id"]) if p["state"] == "done")
            url = "https://playerok.com/deal/" + escape(job["id"])
            lines.append(f'<a href="{url}">{delivered}/{job["amount"]} {self.queue.unit} · {escape(job["id"][:8])}</a>'
                         f' · {JOB_LABELS[job["state"]]} {escape(job["reason"][:90])}')
        return "\n".join(lines + [f"\nПодробнее · /{self.queue.status_command} и ID сделки"]) if lines else "Заказов пока нет."

    async def navigate(self, callback, state):
        data = await state.get_data()
        _, token, action, *args = callback.data.split(":")
        if token != data.get(self.token):
            return await callback.answer(f"Откройте /{self.cmd} заново.", show_alert=True)
        await state.set_state(None)
        draft = data.get(self.draft) or {}
        cfg = self.queue.config()
        try:
            if action == "message":
                await state.set_state(self.states.message)
                text = ("<b>💬 Сообщение после выдачи</b>\n\n"
                        + escape(cfg.get("message") or self.queue.default_message)
                        + "\n\nОтправьте новый текст до 1000 символов. Вместо <code>{quantity}</code> "
                          "бот подставит количество в заказе.")
                return await self.show(callback, state, text, [[("Вернуть стандартный текст", "reset_message")]])
            if action == "reset_message":
                with self.queue.edit() as current:
                    current.pop("message", None)
                return await self.home(callback, state, "Стандартный текст восстановлен.")
            if action == "balance":
                result = await asyncio.to_thread(self.queue.provider("-").request, "balance")
                return await self.home(callback, state, f"Баланс · {result['balance']} USD")
            if action == "toggle":
                if not cfg["enabled"]:
                    if not cfg["catalog"] or not cfg["items"]:
                        return await self.home(callback, state, "Сначала выберите пакеты и добавьте товар.")
                    for lot in cfg["items"]:
                        self.queue.plan(lot[self.queue.amount_key], cfg["catalog"]["offers"])
                    await asyncio.to_thread(self.queue.provider("-").check_setup, cfg["catalog"])
                with self.queue.edit() as current:
                    current["enabled"] = not cfg["enabled"]
                    if current["enabled"]:
                        current["since"] = time.time()
                return await self.home(callback, state)
            if action in ("catalog", "save_catalog") and cfg["enabled"]:
                return await self.home(callback, state, "Приостановите выдачу перед сменой пакетов.")
            if action == "catalog":
                draft = await asyncio.to_thread(self.queue.provider("-").catalog_config)
                await state.update_data(**{self.draft: draft})
                text = "\n".join(f"{n} {self.queue.unit} · {escape(str(o['price_usd']))} USD"
                                 for n, o in draft["offers"].items())
                return await self.show(callback, state, escape(draft["name"]) + "\n" + text,
                                  [[("Сохранить пакеты", "save_catalog")]])
            if action == "save_catalog":
                if draft.get("category") != self.queue.category or not draft.get("offers"):
                    raise Review("Откройте каталог заново.")
                with self.queue.edit() as current:
                    current["catalog"] = draft
                return await self.home(callback, state, "Пакеты сохранены.")
            if action == "add":
                await state.set_state(self.states.lot)
                return await self.show(callback, state, f"Отправьте ссылку на товар и количество через пробел.\n"
                                  f"Например, https://playerok.com/products/… {self.example}")
            if action == "save_lot":
                with self.queue.edit() as current:
                    current["items"] = [i for i in current["items"] if i["id"] != draft["id"]]
                    current["items"].append(dict(draft, since=time.time()))
                return await self.home(callback, state, "Товар сохранён.")
            if action == "lots":
                items = cfg["items"]
                await state.update_data(**{self.draft: {"items": items}})
                return await self.show(callback, state, "Нажмите на товар для отвязки.", [
                    [(f"✕ {i[self.queue.amount_key]} {self.queue.unit} · {i['name'][:42]}", f"remove:{n}")] for n, i in enumerate(items)])
            if action == "remove":
                lot = draft["items"][int(args[0])]
                with self.queue.edit() as current:
                    if lot in current["items"]:
                        current["items"].remove(lot)
                return await self.home(callback, state, "Список обновлён.")
            if action in ("jobs", "manual"):
                return await self.show(callback, state, await asyncio.to_thread(self.history, action == "manual"))
        except Review as error:
            return await self.home(callback, state, str(error))
        except Exception:
            return await self.home(callback, state, "Не удалось выполнить действие. Проверьте подключение и ключ FazerCards.")
        await self.home(callback, state)

    async def add_lot(self, message, state):
        try:
            link, value = message.text.strip().rsplit(maxsplit=1)
            if not value.isdecimal() or len(value) > 6:
                raise ValueError
            total = int(value)
            offers = self.queue.config()["catalog"].get("offers")
            if not offers:
                return await self.home(message, state, "Сначала выберите пакеты.")
            try:
                parts = self.queue.plan(total, offers)
            except (ValueError, Review) as error:
                return await self.show(message, state, str(error))
            items, _ = await resolve_item_lines([link])
            item = items[0]
        except Exception:
            return await self.show(message, state, "Проверьте ссылку и укажите целое количество через пробел.")
        if await state.get_state() != self.states.lot.state:
            return
        await state.set_state(None)
        draft = {**item, self.queue.amount_key: total}
        await state.update_data(**{self.draft: draft})
        plan = " + ".join(f"{n} × {count}" for n, count in Counter(parts).items())
        await self.show(message, state, f"<b>{escape(item['name'])}</b>\n{total} {self.queue.unit} = {plan}\n"
                   "Каждая продажа оплачивается с баланса FazerCards.", [[("Сохранить товар", "save_lot")]])

    async def set_message(self, message, state):
        text = message.text.strip()
        if not text or len(text) > 1000:
            return await self.show(message, state, "Отправьте от 1 до 1000 символов.")
        with self.queue.edit() as cfg:
            cfg["message"] = text
        await self.home(message, state, "Сообщение после выдачи сохранено.")
