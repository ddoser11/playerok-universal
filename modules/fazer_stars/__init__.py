"""Playerok Universal 2.1 — продажа Telegram Stars через FazerCards."""
import asyncio

from playerokapi import Router

from . import dialog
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
accept.reserve_delivery = True  # SENT выставляет модуль после ответа FazerCards
playerok_router = Router(name=NAME)
playerok_router.fulfillment = accept


async def start(bot):
    if stars.active:
        stars.start(bot)


BOT_EVENT_HANDLERS = {
    "ON_MODULE_ENABLED": [enable],
    "ON_MODULE_DISABLED": [disable],
    "ON_PLAYEROK_BOT_INIT": [start],
    "ON_TELEGRAM_BOT_INIT": [register_command],
}
PLAYEROK_ROUTERS = [playerok_router]
TELEGRAM_BOT_ROUTERS = [router]


@playerok_router.new_message()
async def on_message(event):
    if stars.active:
        await asyncio.to_thread(dialog.receive, stars, event)
