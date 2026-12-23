"""Playerok Universal 2.0.2 — продажа Telegram Stars через FazerCards."""
import asyncio

from core.handlers import add_playerok_event_handler, remove_playerok_event_handlers
from playerokapi import Router
from playerokapi.enums import EventTypes

from .meta import AUTHORS, DESCRIPTION, LINKS, NAME, PREFIX, VERSION
from .service import stars
from .telegram import router, register_command


async def enable(module):
    await asyncio.to_thread(stars.initialize)
    stars.active = True
    # ON_PLAYEROK_BOT_INIT вызывается один раз за жизнь хендлера.
    if stars.bot is not None:
        await start(stars.bot)


async def disable(module):
    stars.stop()


async def accept(bot, event):
    if stars.active:
        await asyncio.to_thread(stars.handle_sale, bot, event.deal, event.chat.id)


# Ядро само выбирает исполнителя и проверяет его историю при повторе события.
accept.matches_item = stars.matches_item
accept.recovery = stars.recovery
playerok_router = Router(name=NAME)
playerok_router.fulfillment = accept


async def reserve(bot, event):
    # Штатное автоподтверждение выполняется между fulfillment.route и issue.
    # Не отмечаем товар отправленным до подтверждения поставщика.
    selected = getattr(event, "_fulfillment", None)
    if selected and selected[1] is accept:
        event._delivery_reserved = True
    elif not selected and not getattr(event, "_item_loaded", False) and event.deal.item:
        if await asyncio.to_thread(stars.matches_item, event.deal.item):
            event._delivery_reserved = True


reserve.observer = True
PLAYEROK_EVENT_HANDLERS = {EventTypes.NEW_DEAL: [reserve]}


async def start(bot):
    if stars.active:
        remove_playerok_event_handlers(PLAYEROK_EVENT_HANDLERS)
        add_playerok_event_handler(EventTypes.NEW_DEAL, reserve, 0)
        stars.start(bot)


BOT_EVENT_HANDLERS = {
    "ON_MODULE_ENABLED": [enable],
    "ON_MODULE_DISABLED": [disable],
    "ON_PLAYEROK_BOT_INIT": [start],
    "ON_TELEGRAM_BOT_INIT": [register_command],
}
PLAYEROK_ROUTERS = [playerok_router]
TELEGRAM_BOT_ROUTERS = [router]
