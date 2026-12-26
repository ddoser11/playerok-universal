"""Запрос получателя в чате Playerok до первой попытки оплаты."""
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime

USERNAME_PATTERN = re.compile(r"@?[A-Za-z][A-Za-z0-9_]{3,31}")
LINK = re.compile(r"(?:https?://)?t\.me/([a-z][a-z0-9_]{3,31})/?", re.I | re.ASCII)
PROMPT = ("⭐ Для отправки {quantity} Telegram Stars пришлите юзернейм получателя "
          "одним сообщением в формате @username. Подойдёт и ссылка на профиль Telegram. "
          "Пожалуйста, проверьте написание перед отправкой.")


def parse_username(text, *, chat=False):
    value = (text or "").strip()
    link = LINK.fullmatch(value)
    if link:
        return "@" + link[1]
    # В чате обычное слово вроде hello не должно становиться получателем.
    if chat and not value.startswith("@"):
        return None
    if USERNAME_PATTERN.fullmatch(value):
        return "@" + value.lstrip("@")
    return None


def initialize(db, columns):
    for name, spec in (("seller", "TEXT"), ("buyer", "TEXT"), ("asked_at", "REAL"),
                       ("bad_replies", "INTEGER NOT NULL DEFAULT 0")):
        if name not in columns:
            db.execute(f"ALTER TABLE orders ADD COLUMN {name} {spec}")
    db.execute("CREATE TABLE IF NOT EXISTS stars_replies (message_id TEXT PRIMARY KEY)")


def ask(service, bot, deal, chat_id, quantity, state, stop):
    if not deal.user or not deal.user.id or not bot.account_id:
        service._review(bot, deal.id, "не удалось определить участников чата")
        return
    with service.dialog_lock:
        if stop.is_set() or bot.stop_event.is_set() or not service.active or not service.enabled:
            return
        with closing(sqlite3.connect(service.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("""UPDATE orders SET state='asking', seller=?, buyer=?, updated_at=?
                    WHERE deal_id=? AND state=? AND order_id IS NULL""",
                    (bot.account_id, deal.user.id, time.time(), deal.id, state)).rowcount:
                return
            others = db.execute("""SELECT deal_id FROM orders WHERE seller=? AND chat_id=?
                    AND deal_id<>? AND state IN ('asking','waiting','reply')""",
                    (bot.account_id, chat_id, deal.id)).fetchall()
            if others:
                reason = "в чате несколько заказов Stars без однозначного получателя"
                db.execute("""UPDATE orders SET state='review', reason=?, updated_at=?
                              WHERE seller=? AND chat_id=? AND state IN ('asking','waiting','reply')""",
                           (reason, time.time(), bot.account_id, chat_id))
        if others:
            for (deal_id,) in others + [(deal.id,)]:
                service._notify(bot, deal_id, reason)
            return
        prompt = PROMPT.format(quantity=quantity)
        if state == "reply":
            prompt = "Не удалось распознать юзернейм. " + prompt
        try:
            sent = bot.send_message(chat_id, prompt, max_attempts=1)
        except Exception:
            sent = None
        if not sent:
            service._review(bot, deal.id, "не удалось подтвердить отправку запроса @username")
            return
        created = getattr(sent, "created_at", None)
        asked = created.timestamp() if isinstance(created, datetime) and created.tzinfo else time.time()
        with closing(sqlite3.connect(service.path)) as db, db:
            db.execute("""UPDATE orders SET state='waiting', asked_at=?, updated_at=?
                          WHERE deal_id=? AND state='asking'""", (asked, time.time(), deal.id))


def receive(service, event):
    bot, msg = service.bot, event.message
    if (not bot or not event.chat or not event.chat.id or not msg.id or not msg.user or not msg.user.id
            or msg.user.id == bot.account_id or msg.event or msg.deleted_at or msg.moderator
            or msg.is_auto_response or msg.is_bulk_messaging or not msg.text or not msg.text.strip()
            or not isinstance(msg.created_at, datetime) or not msg.created_at.tzinfo):
        return
    with service.dialog_lock, closing(sqlite3.connect(service.path)) as db, db:
        if not service.active or not service.enabled:
            return
        rows = db.execute("""SELECT deal_id, asked_at, bad_replies FROM orders
                WHERE state='waiting' AND seller=? AND buyer=? AND chat_id=?""",
                (bot.account_id, msg.user.id, event.chat.id)).fetchall()
        if len(rows) != 1:
            return
        deal_id, asked, failures = rows[0]
        if msg.created_at.timestamp() <= asked or (msg.deal and msg.deal.id and msg.deal.id != deal_id):
            return
        if not db.execute("INSERT OR IGNORE INTO stars_replies VALUES (?)", (msg.id,)).rowcount:
            return
        username = parse_username(msg.text, chat=True)
        failures += int(not username)
        reason = "два неверных ответа на запрос @username, выдай вручную" if failures >= 2 else None
        db.execute("""UPDATE orders SET state=?, username=?, bad_replies=?, reason=?, updated_at=?
                      WHERE deal_id=? AND state='waiting'""",
                   ("review" if reason else "reply", username, failures, reason, time.time(), deal_id))
    if reason:
        service._notify(bot, deal_id, reason)
