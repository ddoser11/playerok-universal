"""Playerok Universal 2.1 — пополнение PUBG Mobile через FazerCards."""
import asyncio

from playerokapi import Router

from .meta import AUTHORS, DESCRIPTION, LINKS, NAME, PREFIX, VERSION
from .service import pubg
from .telegram import router, register_command


async def enable(module):
    await asyncio.to_thread(pubg.initialize)
    pubg.active = True
    # ON_PLAYEROK_BOT_INIT вызывается один раз за жизнь хендлера.
    if pubg.bot is not None:
        await start(pubg.bot)


async def disable(module):
    pubg.active = False
    pubg.stop.set()


async def accept(bot, event):
    if pubg.active:
        await asyncio.to_thread(pubg.enqueue, bot, event)


# Ядро само выбирает исполнителя и проверяет его историю при повторе события.
accept.matches_item = pubg.matches
accept.recovery = pubg.recovery
accept.reserve_delivery = True  # SENT выставляет модуль после ответа FazerCards
playerok_router = Router(name=NAME)
playerok_router.fulfillment = accept


async def start(bot):
    if pubg.active:
        pubg.start(bot)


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
    if pubg.active:
        await asyncio.to_thread(pubg.receive, event)
