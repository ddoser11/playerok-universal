"""FazerCards v2. Идентификаторы категорий и пакетов берём из каталога продавца."""
import hashlib
import logging
import os
import re
import time
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import requests


log = logging.getLogger("universal.fazer_pubg")
AUTO = "pubg_mobile_auto"
UC_SIZES = (60, 325, 660, 1800, 3850, 8100)


def uc_packages(catalog):
    if catalog["category_id"] != AUTO or field_key(catalog["fields"]) != "player_id":
        raise Review("Проверьте категорию и поле Player ID в PUBG Mobile.")
    packages = {}
    for size in UC_SIZES:
        value = str(size)
        matches = [o for o in catalog["offers"] if o["offer_id"] == value + "_uc"
                   and o["name"].strip().upper() == value + " UC"]
        if not matches and size not in (60, 325):
            continue
        if len(matches) != 1:
            raise Review(f"Не найден однозначный пакет {value} UC в каталоге.")
        packages[value] = matches[0]
    return packages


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


def split_uc(total, offers=None):
    """Минимум пакетов с точной суммой из сохранённого каталога."""
    if not isinstance(total, int) or total <= 0:
        raise ValueError("Нужно положительное целое количество UC.")
    sizes = [n for n in reversed(UC_SIZES) if offers is None or str(n) in offers]
    if total in sizes:
        return [total]
    # Все номиналы кратны пяти. Выбор самого крупного пакета не всегда даёт точную сумму.
    unreachable = total + 1
    counts = [0] + [unreachable] * (total // 5)
    choice = [0] * len(counts)
    for i in range(1, len(counts)):
        for size in sizes:
            prev = i - size // 5
            if prev >= 0 and counts[prev] + 1 < counts[i]:
                counts[i] = counts[prev] + 1
                choice[i] = size
    if total % 5 or not choice[-1]:
        raise ValueError("Эту сумму нельзя точно собрать из выбранных пакетов UC.")
    parts = []
    while total:
        size = choice[total // 5]
        parts.append(size)
        total -= size
    return parts


def field_key(fields):
    if len(fields) != 1 or fields[0].get("type", "text") != "text" or not fields[0].get("key"):
        raise Review("Для этой категории нужны дополнительные поля. Проверьте каталог.")
    return fields[0]["key"]


class Provider:
    def __init__(self, deal_id="-"):
        self.deal_id = deal_id
        self.token = key()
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
        trace = f"PUBG {self.deal_id} · {method} /{path}"
        if idem:
            trace += f" · {payload['offer_id']} · {idem}"
        started = time.monotonic()
        log.info("%s · отправка", trace)
        try:
            response = requests.request(
                method, "https://api.fzr.cards/api/v2/" + path,
                headers=headers, json=payload, params=params, timeout=(5, 20), allow_redirects=False,
            )
        except requests.RequestException as exc:
            log.warning("%s · %s за %.2f с", trace, type(exc).__name__, time.monotonic() - started)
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
        log.log(logging.WARNING if response.status_code >= 400 else logging.INFO,
                "%s · HTTP %s%s за %.2f с", trace, response.status_code, code, elapsed)
        if path == "topups/order" and response.status_code in (400, 422):
            error = response.json()
            details = f"{error.get('code', '')} {error.get('error', '')}".lower().replace("_", " ")
            if (error.get("ok") is False and not error.get("order") and not error.get("order_id")
                    and any(word in details for word in ("player id", "playerid", "invalid id", "user id",
                                                        "uid", "игровой id", "invalid recipient", "player not found"))):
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

    def catalog(self):
        data = self.request("topups/offers", params={"category_id": AUTO})
        if data["category_id"] != AUTO or "pubg" not in data["name"].lower():
            raise Review("Не совпадает категория PUBG.")
        return data

    def check_setup(self, config):
        self.prepare(config, [])

    def prepare(self, config, parts):
        if config.get("category") != AUTO:
            raise Review("Сохраните пакеты PUBG Mobile (Auto) в /pubg.")
        data = self.catalog()
        if field_key(data["fields"]) != config["order_key"]:
            raise Review("Изменились поля пополнения.")
        offers = {o["offer_id"]: o for o in data["offers"] if o["offer_id"]}
        expected = uc_packages(data)
        # Появление новых пакетов у поставщика не меняет ранее сохранённый план.
        required = {str(n) for n in parts} if parts else set(config["offers"])
        if any(size not in expected or size not in config["offers"]
               or config["offers"][size]["offer_id"] != expected[size]["offer_id"]
               for size in required):
            raise Review("Выберите пакеты UC заново.")
        total = Decimal(0)
        for size in parts:
            saved = config["offers"][str(size)]
            offer = offers.get(saved["offer_id"])
            if not offer or offer["name"] != saved["name"]:
                raise Review("Номинал изменился. Проверьте каталог в /pubg.")
            price = Decimal(offer["price_usd"])
            if not price.is_finite() or price <= 0:
                raise Review("Не удалось определить цену пакета.")
            total += price
        balance = self.request("balance")
        if balance["currency"] != "USD" or Decimal(balance["balance"]) < total:
            raise Review("Недостаточно средств на весь заказ.")

    def buy(self, config, uid, size, idem):
        if config.get("category") != AUTO:
            raise Review("Оплата разрешена только через PUBG Mobile (Auto).")
        return self.request("topups/order", idem=idem, payload={
            "category_id": AUTO, "offer_id": config["offers"][str(size)]["offer_id"],
            "fields": {config["order_key"]: uid},
        })["order"]

    def status(self, order_id):
        return self.request("orders/" + quote(order_id, safe=""))["order"]
