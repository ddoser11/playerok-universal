"""Playerok Universal 2.1 — пополнение Mobile Legends RU через FazerCards."""
import asyncio

from playerokapi import Router

from .meta import AUTHORS, DESCRIPTION, LINKS, NAME, PREFIX, VERSION
from .service import mlbb
from .telegram import router, register_command


async def enable(module):
    await asyncio.to_thread(mlbb.initialize)
    mlbb.active = True
    # ON_PLAYEROK_BOT_INIT вызывается один раз за жизнь хендлера.
    if mlbb.bot is not None:
        await start(mlbb.bot)


async def disable(module):
    mlbb.active = False
    mlbb.stop.set()


async def accept(bot, event):
    if mlbb.active:
        await asyncio.to_thread(mlbb.enqueue, bot, event)


# Ядро само выбирает исполнителя и проверяет его историю при повторе события.
accept.matches_item = mlbb.matches
accept.recovery = mlbb.recovery
accept.reserve_delivery = True  # SENT выставляет модуль после ответа FazerCards
playerok_router = Router(name=NAME)
playerok_router.fulfillment = accept


async def start(bot):
    if mlbb.active:
        mlbb.start(bot)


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
    if mlbb.active:
        await asyncio.to_thread(mlbb.receive, event)
