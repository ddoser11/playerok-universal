"""Разовые покупки Stars в личке владельца, без действий в Playerok."""
import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from decimal import Decimal, InvalidOperation


class ManualError(Exception):
    """Сообщение без ключей и необработанных ответов поставщика."""


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS manual_stars (
        token TEXT PRIMARY KEY, owner INTEGER NOT NULL, username TEXT NOT NULL,
        quantity INTEGER NOT NULL, cost TEXT NOT NULL, created REAL NOT NULL,
        account TEXT NOT NULL, state TEXT NOT NULL, order_id TEXT UNIQUE
    )""")


def account_tag(key):
    return hashlib.sha256(key.encode()).hexdigest()


def quote(service, owner, username, quantity):
    from .dialog import USERNAME_PATTERN

    if not USERNAME_PATTERN.fullmatch(username) or type(quantity) is not int or not 50 <= quantity <= 100_000:
        raise ManualError("Проверь @username и количество от 50 до 100 000.")
    username = "@" + username.lstrip("@")
    key = service.api_key
    if not key:
        raise ManualError("Сначала укажи ключ FazerCards в /stars.")
    try:
        rate = service._request("GET", "/telegram/stars", key=key)
        if rate["kind"] != "telegram_stars" or not rate["min_amount"] <= quantity <= rate["max_amount"]:
            raise ManualError("Количество вне текущих лимитов FazerCards.")
        cost = Decimal(str(rate["price_per_star"])) * quantity
        funds = service._request("GET", "/balance", key=key)
        balance = Decimal(str(funds["balance"]))
        if funds["currency"] != "USD" or not cost.is_finite() or cost <= 0 or not balance.is_finite():
            raise ManualError("Проверь валюту и курс FazerCards.")
    except (InvalidOperation, KeyError, TypeError) as exc:
        raise ManualError("Не удалось проверить курс или баланс FazerCards.") from exc
    if balance < cost:
        raise ManualError(f"Недостаточно средств. Нужно около {cost:f} USD, доступно {balance:f} USD.")
    with closing(sqlite3.connect(service.path)) as db:
        recent = db.execute("""
            SELECT state, order_id FROM manual_stars
            WHERE username=? COLLATE NOCASE AND quantity=?
            AND (created>? OR state IN ('unknown','pending'))
            ORDER BY created DESC LIMIT 1
        """, (username, quantity, time.time() - 600)).fetchone()
        auto = db.execute("""
            SELECT state, order_id FROM orders WHERE username=? COLLATE NOCASE AND quantity=?
            AND (updated_at>? OR state IN ('submitting','pending','review','delivered'))
            ORDER BY updated_at DESC LIMIT 1
        """, (username, quantity, time.time() - 600)).fetchone()
    return dict(token=secrets.token_hex(16), owner=owner, username=username, quantity=quantity,
                cost=f"{cost:f}", balance=f"{balance:f}", account=account_tag(key),
                created=time.time(), similar=auto or recent)


def record(service, token, order):
    from .service import ORDER_ID_PATTERN

    remote = order.get("id")
    if not isinstance(remote, str) or not ORDER_ID_PATTERN.fullmatch(remote):
        raise ManualError("Не получен номер заказа. Проверь списание перед повтором.")
    status = order.get("status")
    if status == "completed":
        state = "done"
    elif status in ("created", "pending", "processing"):
        state = "pending"
    elif status in ("failed", "rejected", "refund", "refunded"):
        state = "failed"
    else:
        state = "unknown"
    with closing(sqlite3.connect(service.path)) as db, db:
        db.execute("""UPDATE manual_stars SET state=?, order_id=? WHERE token=?
                      AND (order_id IS NULL OR order_id=?) AND state IN ('unknown','pending')""",
                   (state, remote, token, remote))
    return state, remote


def send(service, owner, draft):
    # Резервируем подтверждение до POST. Повторный клик или рестарт не должны запускать новую покупку.
    with closing(sqlite3.connect(service.path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        key = service.api_key
        if not service.active or draft["owner"] != owner or not 0 <= time.time() - draft["created"] <= 120:
            raise ManualError("Подтверждение устарело. Открой ручную отправку заново.")
        if not key or account_tag(key) != draft["account"]:
            raise ManualError("Ключ FazerCards изменился. Открой ручную отправку заново.")
        args = draft["username"], draft["quantity"]
        if db.execute("""SELECT 1 FROM orders WHERE username=? COLLATE NOCASE AND quantity=?
                         AND state IN ('submitting','pending','delivered')""", args).fetchone():
            raise ManualError("Автозаказ на этого получателя уже обрабатывается. Проверь историю.")
        if db.execute("""SELECT 1 FROM manual_stars WHERE username=? COLLATE NOCASE AND quantity=?
                         AND (created>? OR state='pending')""", (*args, time.time() - 120)).fetchone():
            raise ManualError("Такая отправка уже была или ещё выполняется. Проверь ручные заказы.")
        if not db.execute("""INSERT OR IGNORE INTO manual_stars
                (token,owner,username,quantity,cost,created,account,state)
                VALUES (?,?,?,?,?,?,?,'unknown')""",
                (draft["token"], owner, *args, draft["cost"], time.time(), draft["account"])).rowcount:
            raise ManualError("Это подтверждение уже использовано. Проверь ручные заказы.")
    try:
        order = service._request("POST", "/telegram/stars/buy", key=key,
                                 deal_id="manual-" + draft["token"],
                                 payload={"telegram_username": args[0], "quantity": args[1]})
        return record(service, draft["token"], order)
    except Exception as exc:
        raise ManualError("Результат оплаты неизвестен. Не отправляй повторно до сверки с FazerCards.") from exc


def history(service, owner, page=0):
    with closing(sqlite3.connect(service.path)) as db:
        return db.execute("""SELECT token, username, quantity, state, order_id FROM manual_stars
                             WHERE owner=? ORDER BY created DESC LIMIT 11 OFFSET ?""",
                          (owner, page * 10)).fetchall()


def refresh(service, owner, token):
    with closing(sqlite3.connect(service.path)) as db:
        row = db.execute("SELECT order_id, account FROM manual_stars WHERE token=? AND owner=?",
                         (token, owner)).fetchone()
    key = service.api_key
    if not row or not row[0] or not key or account_tag(key) != row[1]:
        raise ManualError("Проверь номер заказа и ключ FazerCards.")
    order = service._request("GET", "/orders/" + row[0], key=key)
    if order.get("id") != row[0]:
        raise ManualError("FazerCards вернул другой номер заказа.")
    return record(service, token, order)
