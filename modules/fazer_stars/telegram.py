import asyncio
import secrets
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.filters import Command
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BotCommand, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core import access
from tgbot.callback_datas import MenuNavigation
from tgbot.helpful import resolve_item_lines, throw_float_message

from . import manual
from .service import DEFAULT_MESSAGE, stars as service


class StarsStates(StatesGroup):
    manual = State()
    pricing = State()
    pay = State()
    key = State()
    link = State()
    quantity = State()
    confirm = State()
    message = State()


router = Router()
STATUS = {
    "asking": "запрос @username", "waiting": "ждём @username", "reply": "проверяем ответ",
    "queued": "в очереди", "submitting": "создаётся заказ", "pending": "в обработке",
    "delivered": "доставлено, обновляем Playerok", "done": "отправлено", "review": "проверить вручную",
}


def allowed(event):
    return service.active and access.is_private(event) and access.is_owner(event)


router.message.filter(allowed)
router.callback_query.filter(allowed)


async def register_command(tgbot):
    commands = await tgbot.bot.get_my_commands()
    if not any(cmd.command == "stars" for cmd in commands):
        await tgbot.bot.set_my_commands([
            *commands, BotCommand(command="stars", description="⭐ Telegram Stars · FazerCards")
        ])


@router.message(Command("stars", "fazer_stars"))
async def open_menu(message: Message, state: FSMContext):
    await home(message, state)


def button(text, action):
    return InlineKeyboardButton(text=text, callback_data="stars:" + action)


async def show(event, state, text, rows=None):
    callback = event if isinstance(event, CallbackQuery) else None
    await throw_float_message(
        state, callback.message if callback else event, text,
        InlineKeyboardMarkup(inline_keyboard=rows or [[button("⬅️ Назад", "home")]]),
        callback,
    )


async def home(event, state, note=""):
    await state.set_state(None)
    await state.update_data(stars_draft=None)
    stars = service
    count = len(stars.list_lots()) + len(stars.lots)
    enabled = stars.enabled
    text = (
        "<b>⭐ Telegram Stars · FazerCards</b>\n\n"
        f"Автовыдача {'включена' if enabled else 'выключена'}\n"
        f"Ключ API {'подключён' if stars.api_key else 'не задан'}\n"
        f"Привязано товаров · {count}"
    )
    if service.bot is None or service.bot.client is None:
        text += "\n⚠️ PlayerokAPI 2.0 пока не подключён. Очередь ждёт подключения."
    if note:
        text += "\n\n" + escape(note)
    await show(event, state, text, [
        [button("⏸ Приостановить" if enabled else "▶️ Включить", "off" if enabled else "on")],
        [button("⭐ Отправить вручную", "manual"), button("📦 Ручные заказы", "manual_orders")],
        [button("🔑 Ключ API", "key"), button("💰 Баланс", "balance")],
        [button("➕ Добавить товар", "add"), button("🛍 Товары", "lots")],
        [button("📋 История", "history"), button("⚠️ Ошибки", "errors")],
        [button("💬 Сообщение после выдачи", "message")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=MenuNavigation(to="default").pack())],
    ])


async def lots(callback, state, page):
    stars = service
    items = stars.list_lots()
    page = min(page, max(0, (len(items) - 1) // 8))
    rows = [[button(f"{qty} ⭐ · {name[:45]}", f"lot:{row_id}")]
            for row_id, name, qty in items[page * 8:page * 8 + 8]]
    nav = []
    if page:
        nav.append(button("←", f"lots:{page - 1}"))
    if len(items) > (page + 1) * 8:
        nav.append(button("→", f"lots:{page + 1}"))
    if nav:
        rows.append(nav)
    text = "<b>Товары Telegram Stars</b>\nЧтобы изменить количество, добавь ту же ссылку повторно."
    if stars.lots:
        text += f"\nЧерез FAZER_STARS_LOTS на сервере настроено привязок · {len(stars.lots)}"
    rows.extend([[button("➕ Добавить товар", "add")], [button("⬅️ Назад", "home")]])
    await show(callback, state, text, rows)


MANUAL_STATUS = {"done": "✅ Доставлено", "pending": "⏳ В обработке",
                 "unknown": "⚠️ Результат неизвестен", "failed": "❌ Не выполнено"}


async def manual_orders(event, state, note="", page=0):
    await state.set_state(None)
    await state.update_data(stars_draft=None)
    orders = manual.history(service, event.from_user.id, page)
    lines = ["<b>📦 Ручные отправки</b>", escape(note)]
    rows = []
    for token, username, quantity, status, remote in orders[:10]:
        lines.append(f"{username} · {quantity} ⭐ · {MANUAL_STATUS[status]} · {remote or 'без номера'}")
        if remote and status in ("pending", "unknown"):
            rows.append([button(f"🔄 Проверить {remote}", f"check:{token}:{page}")])
    nav = []
    if page:
        nav.append(button("←", f"manual_orders:{page - 1}"))
    if len(orders) > 10:
        nav.append(button("→", f"manual_orders:{page + 1}"))
    if nav:
        rows.append(nav)
    if not orders:
        lines.append("Ручных отправок пока нет.")
    rows.append([button("⬅️ Назад", "home")])
    await show(event, state, "\n".join(lines), rows)


@router.message(StarsStates.manual, F.text, ~F.text.startswith("/"))
async def manual_input(message, state):
    parts = message.text.split()
    if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 6:
        return await show(message, state, "Отправь одним сообщением, например <code>@username 100</code>.")
    await state.set_state(StarsStates.pricing)
    try:
        draft = await asyncio.to_thread(manual.quote, service, message.from_user.id, parts[0], int(parts[1]))
    except manual.ManualError as exc:
        error = str(exc)
    except Exception:
        error = "Не удалось получить цену или баланс. Оплата не отправлена."
    else:
        error = None
    if await state.get_state() != StarsStates.pricing.state:
        return
    if error:
        await state.set_state(StarsStates.manual)
        return await show(message, state, escape(error) + "\nПопробуй ещё раз.")
    text = (f"<b>Отправить {draft['quantity']} ⭐ получателю {draft['username']}?</b>\n\n"
            f"Расчётная стоимость · {draft['cost']} USD\nБаланс · {draft['balance']} USD\n\n"
            "Это отдельная покупка с баланса FazerCards. Статус сделки Playerok не изменится. "
            "Проверь, что заказ ещё не оплачен. Подтверждение действует 2 минуты.")
    if draft["similar"]:
        status, remote = draft["similar"]
        label = STATUS.get(status, MANUAL_STATUS.get(status, status))
        text += f"\n\n⚠️ Есть похожий заказ · {escape(remote or 'без номера')} · {escape(label)}."
    await state.update_data(stars_draft=draft)
    await state.set_state(StarsStates.pay)
    await show(message, state, text, [
        [button(f"Оплатить и отправить {draft['quantity']} ⭐", "pay:" + draft["token"])],
        [button("Отмена", "home")],
    ])


async def pay(callback, state, args):
    draft = (await state.get_data()).get("stars_draft")
    if (await state.get_state() != StarsStates.pay.state or not draft
            or args != [draft.get("token")] or draft.get("owner") != callback.from_user.id):
        return await callback.answer("Подтверждение устарело.", show_alert=True)
    await state.set_state(None)
    await state.update_data(stars_draft=None)
    await callback.answer("Отправляю запрос в FazerCards…")
    try:
        status, remote = await asyncio.to_thread(manual.send, service, callback.from_user.id, draft)
        note = f"{MANUAL_STATUS[status]} · {remote} · {draft['username']} · {draft['quantity']} ⭐"
    except manual.ManualError as exc:
        note = str(exc)
    except Exception:
        note = "Не удалось проверить результат. Сверь оплату перед повтором."
    await manual_orders(callback, state, note)


@router.callback_query(F.data.startswith("stars:"))
async def navigate(callback: CallbackQuery, state: FSMContext):
    stars = service
    accent = (await state.get_data()).get("accent_message_id")
    if accent and callback.message.message_id != accent:
        return await callback.answer("Меню устарело. Открой /stars заново.", show_alert=True)
    _, action, *args = callback.data.split(":")
    if action == "pay":
        return await pay(callback, state, args)
    if action == "manual":
        if not stars.api_key:
            return await home(callback, state, "Сначала укажи ключ API FazerCards.")
        await state.update_data(stars_draft=None)
        await state.set_state(StarsStates.manual)
        return await show(callback, state, "<b>⭐ Ручная отправка</b>\n\nОтправь @username и количество звёзд "
                          "одним сообщением, например <code>@username 100</code>.\n"
                          "От 50 до 100 000 ⭐. Перед списанием бот покажет стоимость и запросит подтверждение.")
    if action == "manual_orders":
        return await manual_orders(callback, state, page=int(args[0]) if args and args[0].isdigit() else 0)
    if action == "check" and len(args) == 2 and args[1].isdigit():
        try:
            status, remote = await asyncio.to_thread(manual.refresh, stars, callback.from_user.id, args[0])
            note = f"{remote} · {MANUAL_STATUS[status]}"
        except Exception:
            note = "Не удалось получить статус. Повтори проверку позже."
        return await manual_orders(callback, state, note, int(args[1]))
    if action == "save":
        draft = (await state.get_data()).get("stars_draft")
        if await state.get_state() != StarsStates.confirm.state or not draft or args != [draft["token"]]:
            return await home(callback, state, "Открой добавление товара заново.")
        try:
            stars.save_lot(draft["item"], draft["quantity"])
        except ValueError as error:
            return await home(callback, state, str(error))
        return await home(callback, state, f"Сохранено · {draft['quantity']} ⭐ за покупку")
    await state.set_state(None)
    if action in ("on", "off"):
        if action == "on" and not stars.api_key:
            return await home(callback, state, "Сначала укажи ключ API.")
        if stars.enabled != (action == "on"):
            stars.configure("enabled", "1" if action == "on" else "0")
    elif action == "key":
        if stars.env_key:
            return await home(callback, state, "Ключ задан на сервере через FAZER_API_KEY.")
        await state.set_state(StarsStates.key)
        return await show(callback, state, "Отправь ключ API FazerCards. Бот удалит сообщение и проверит доступ к балансу.")
    elif action == "balance":
        if not stars.api_key:
            return await home(callback, state, "Сначала укажи ключ API.")
        try:
            balance = await asyncio.to_thread(stars.balance)
        except Exception:
            return await home(callback, state, "Не удалось получить баланс. Проверь ключ и соединение.")
        return await home(callback, state, f"Баланс FazerCards · {balance}")
    elif action == "add":
        await state.set_state(StarsStates.link)
        return await show(callback, state, "Отправь ссылку на своё объявление Playerok.")
    elif action == "lots":
        return await lots(callback, state, int(args[0]) if args and args[0].isdigit() else 0)
    elif action in ("lot", "remove", "name_on", "name_off"):
        item = next((row for row in stars.list_lots() if args == [str(row[0])]), None)
        if not item:
            return await home(callback, state, "Привязка уже удалена.")
        row_id, name, qty = item
        if action == "remove":
            stars.remove_lot(row_id)
            return await home(callback, state, "Привязка удалена. Для новых продаж действуют обычные правила бота.")
        enabled = stars.name_matching(row_id, {"name_on": True, "name_off": False}.get(action))
        text = (f"<b>{escape(name)}</b>\n{qty} ⭐ за покупку\n\n"
                "Если Playerok меняет ID и ссылку, включи поиск по названию. "
                "Тогда любая новая продажа с этим полным названием и полем @username "
                "может списать средства за этот пакет. Используй уникальное название.")
        return await show(callback, state, text, [
            [button("Отключить поиск по названию", f"name_off:{row_id}") if enabled else
             button("Включить поиск по названию", f"name_on:{row_id}")],
            [button("Отвязать от Stars", f"remove:{row_id}")], [button("⬅️ Назад", "lots")],
        ])
    elif action in ("history", "errors"):
        rows = stars.history(action == "errors")
        lines = []
        for deal, qty, status, order, reason in rows:
            link = f'<a href="https://playerok.com/deal/{deal}">{qty} ⭐ · {deal[:8]}</a>'
            line = f'{link} · {STATUS[status]} · {order or "—"}'
            if reason:
                line += "\n" + escape(reason)
            lines.append(line)
        return await show(callback, state, "\n".join(lines) or "Записей пока нет.")
    elif action == "message":
        await state.set_state(StarsStates.message)
        return await show(callback, state, "Отправь новый текст до 1000 символов. Бот подставит число звёзд вместо {quantity}.\n\n"
                          + escape(stars.setting("message", DEFAULT_MESSAGE)))
    await home(callback, state)


@router.message(StarsStates.key, F.text)
async def set_key(message: Message, state: FSMContext):
    try:
        await message.delete()
    except TelegramAPIError:
        return await home(message, state, "Удали сообщение с ключом вручную и повтори ввод.")
    stars = service
    key = message.text.strip()
    if not key or not key.isascii() or not key.isprintable():
        return await home(message, state, "Проверь формат ключа.")
    try:
        balance = await asyncio.to_thread(stars.balance, key)
    except Exception:
        return await home(message, state, "Проверка ключа не прошла. Проверь ключ и соединение.")
    if await state.get_state() != StarsStates.key.state:
        return
    try:
        stars.configure("api_key", key)
    except ValueError as error:
        return await home(message, state, str(error))
    await home(message, state, f"Ключ сохранён. Баланс · {balance}")


@router.message(StarsStates.link, F.text)
async def set_link(message: Message, state: FSMContext):
    try:
        items, _ = await resolve_item_lines([message.text.strip()])
    except Exception:
        return await show(message, state, "Не удалось получить товар. Проверь ссылку и подключение к Playerok.")
    if await state.get_state() != StarsStates.link.state:
        return
    if not items:
        return await show(message, state, "Проверь ссылку на свой товар и отправь её снова.")
    item = items[0]
    await state.update_data(stars_draft={"item": item})
    await state.set_state(StarsStates.quantity)
    await show(message, state, f"<b>{escape(item['name'])}</b>\nСколько звёзд выдавать за покупку? Введи от 50 до 100 000.")


@router.message(StarsStates.quantity, F.text)
async def set_quantity(message: Message, state: FSMContext):
    value = message.text.strip()
    if not value.isdecimal() or len(value) > 6 or not 50 <= int(value) <= 100_000:
        return await show(message, state, "Введи целое число от 50 до 100 000.")
    draft = (await state.get_data())["stars_draft"]
    draft.update(quantity=int(value), token=secrets.token_hex(6))
    await state.update_data(stars_draft=draft)
    await state.set_state(StarsStates.confirm)
    await show(message, state, f"<b>{escape(draft['item']['name'])}</b>\n{value} ⭐ за покупку\n"
               "При включённой выдаче бот будет оплачивать заказы с баланса FazerCards.", [
        [button("✅ Сохранить", "save:" + draft["token"])], [button("Отмена", "home")],
    ])


@router.message(StarsStates.message, F.text)
async def set_message(message: Message, state: FSMContext):
    text = message.text.strip()
    if not text or len(text) > 1000:
        return await show(message, state, "Введи от 1 до 1000 символов.")
    service.configure("message", text)
    await home(message, state, "Сообщение сохранено.")
