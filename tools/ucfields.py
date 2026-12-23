"""Разовая диагностика полей получения через личный чат с ботом."""
import asyncio
import re
from html import escape

from aiogram import Router
from aiogram.filters import Command

from core import access
from playerokapi.enums import ItemDealDirections, ItemDealStatuses

NAME = "ucfields"
PREFIX = "🔎 UC"
VERSION = "1.0"
DESCRIPTION = "Названия и технические ID полей получения без значений. Команда /ucfields."
AUTHORS = "ddoser11"
LINKS = "https://github.com/ddoser11/playerok-universal"
router = Router()
TELEGRAM_BOT_ROUTERS = [router]
module = None


async def enabled(current):
    global module
    module = current


BOT_EVENT_HANDLERS = {"ON_MODULE_ENABLED": [enabled]}


def inspect_fields(account, arg):
    if arg:
        match = re.fullmatch(r"(?:https://(?:www\.)?playerok\.com/deals?/)?([a-zA-Z0-9_-]{6,80})/?(?:[?#].*)?", arg)
        if not match:
            return "Пришлите /ucfields и ссылку на сделку Playerok через пробел."
        ids = [match[1]]
    else:
        page = account.get_deals(direction=ItemDealDirections.OUT, count=24,
                                 statuses=[ItemDealStatuses.CONFIRMED, ItemDealStatuses.CONFIRMED_AUTOMATICALLY])
        ids = [d.id for d in page.deals if d and d.item and
               re.search(r"pubg|пубг|uc(?![a-z])|юс", d.item.name or "", re.I)][:3]
    if not ids:
        return "Среди последних 24 завершённых продаж UC не нашёл. Отправьте /ucfields и ссылку на сделку через пробел."
    lines = []
    for n, deal_id in enumerate(ids, 1):
        try:
            deal = account.get_deal(deal_id)
            if not deal or deal.id != deal_id or deal.direction != ItemDealDirections.OUT:
                lines.append(f"Продажа {n} · недоступна")
                continue
            fields = [f for f in deal.obtaining_fields or [] if f]
            lines.append(f"<b>Продажа {n}</b>")
            for field in fields:
                lines.append(f"{escape(field.label or 'Без названия')} — <code>{escape(field.id or 'нет ID')}</code>")
            if not fields:
                lines.append("Playerok не вернул поля получения.")
        except Exception:
            lines.append(f"Продажа {n} · не удалось получить данные")
    return "\n".join(lines)


@router.message(Command("ucfields"))
async def show(message, command):
    if not module or not module.enabled or not access.is_private(message) or not access.is_owner(message):
        return
    from plbot.playerokbot import get_playerok_bot
    account = getattr(get_playerok_bot(), "account", None)
    if not account:
        return await message.answer("Playerok пока не подключён.")
    try:
        text = await asyncio.to_thread(inspect_fields, account, (command.args or "").strip())
    except Exception:
        text = "Не удалось получить список продаж. Попробуйте /ucfields и ссылку на сделку."
    await message.answer(text, parse_mode="HTML")
