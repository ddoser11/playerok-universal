"""FazerCards v2. Идентификаторы категорий и пакетов берём из каталога продавца."""
import hashlib
import logging
import os
import re
import time
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

import requests


class Rejected(Exception):
    """Поставщик отклонил данные до создания заказа."""


class Retry(Exception):
    def __init__(self, seconds=15, reason="повтор запроса"):
        super().__init__(reason)
        self.seconds = seconds


class Review(Exception):
    """Безопасное для отправки администратору описание проблемы."""


def key():
    value = os.getenv("FAZER_API_KEY", "").strip()
    if value:
        return value
    path = Path("bot_data/fazer_stars.sqlite3")
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            row = db.execute("SELECT value FROM settings WHERE key='api_key'").fetchone()
            return row[0] if row else ""
    return ""


class TopupProvider:
    recipient_errors = ("player id", "playerid", "invalid id", "user id", "uid",
                        "игровой id", "invalid recipient", "player not found")

    def get_key(self):
        return key()

    def __init__(self, deal_id="-"):
        self.deal_id = deal_id
        self.token = self.get_key()
        if not self.token:
            raise Review("Укажите FAZER_API_KEY или задайте ключ в /stars.")

    @property
    def account_tag(self):
        # Не воспроизводим покупку под другим API-ключом.
        return hashlib.sha256(self.token.encode()).hexdigest()

    def request(self, path, *, payload=None, params=None, idem=None):
        headers = {"X-API-Key": self.token}
        if idem:
            headers["Idempotency-Key"] = idem
        method = "GET" if payload is None else "POST"
        trace = f"{self.game} {self.deal_id} · {method} /{path}"
        if idem:
            trace += f" · {payload['offer_id']} · {idem}"
        started = time.monotonic()
        self.log.info("%s · отправка", trace)
        try:
            response = requests.request(
                method, "https://api.fzr.cards/api/v2/" + path,
                headers=headers, json=payload, params=params, timeout=(5, 20), allow_redirects=False,
            )
        except requests.RequestException as exc:
            self.log.warning("%s · %s за %.2f с", trace, type(exc).__name__, time.monotonic() - started)
            raise
        elapsed = time.monotonic() - started
        code = ""
        if response.status_code >= 400:
            try:
                value = response.json().get("code")
                if isinstance(value, str) and re.fullmatch(r"[A-Z][A-Z_]{1,63}", value):
                    code = " · " + value
            except (ValueError, AttributeError):
                pass
        self.log.log(logging.WARNING if response.status_code >= 400 else logging.INFO,
                "%s · HTTP %s%s за %.2f с", trace, response.status_code, code, elapsed)
        if path == "topups/order" and response.status_code in (400, 422):
            error = response.json()
            details = f"{error.get('code', '')} {error.get('error', '')}".lower().replace("_", " ")
            if (error.get("ok") is False and not error.get("order") and not error.get("order_id")
                    and any(word in details for word in self.recipient_errors)):
                raise Rejected
        if response.status_code in (408, 429, 500, 502, 503, 504):
            delay = response.headers.get("Retry-After", "")
            raise Retry(max(5, int(delay)) if delay.isdecimal() else 0,
                        f"HTTP {response.status_code}{code}")
        if not 200 <= response.status_code < 300:
            raise Review(f"FazerCards вернул HTTP {response.status_code}{code}.")
        data = response.json()
        if data.get("ok") is not True:
            raise Review("FazerCards не подтвердил операцию.")
        return data

    def status(self, order_id):
        return self.request("orders/" + quote(order_id, safe=""))["order"]
