"""FazerCards v2. Идентификаторы категорий и пакетов берём из каталога продавца."""
import os
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote

import requests


AUTO = "pubg_mobile_auto"
RESERVE = "pubg_mobile_reserve"
UC_CATEGORIES = (AUTO, RESERVE)


def uc_packages(catalog):
    if catalog["category_id"] not in UC_CATEGORIES or field_key(catalog["fields"]) != "player_id":
        raise Review("Проверьте категорию и поле Player ID в PUBG Mobile.")
    packages = {}
    for value in ("60", "325"):
        matches = [o for o in catalog["offers"] if o["offer_id"] == value + "_uc"
                   and o["name"].strip().upper() == value + " UC"]
        if len(matches) != 1:
            raise Review(f"Не найден однозначный пакет {value} UC в каталоге.")
        packages[value] = matches[0]
    return packages


class Retry(Exception):
    def __init__(self, seconds=15):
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


def split_uc(total):
    if not isinstance(total, int) or total <= 0:
        raise ValueError("Нужно положительное целое количество UC.")
    for big in range(total // 325, -1, -1):
        small, rest = divmod(total - big * 325, 60)
        if not rest:
            return [325] * big + [60] * small
    raise ValueError("Эту сумму нельзя точно собрать из 60 и 325 UC.")


def field_key(fields):
    if len(fields) != 1 or fields[0].get("type", "text") != "text" or not fields[0].get("key"):
        raise Review("Для этой категории нужны дополнительные поля. Проверьте каталог.")
    return fields[0]["key"]


class Provider:
    def __init__(self):
        self.token = key()
        if not self.token:
            raise Review("Укажите FAZER_API_KEY или задайте ключ в /stars.")

    def request(self, path, *, payload=None, params=None, idem=None):
        headers = {"X-API-Key": self.token}
        if idem:
            headers["Idempotency-Key"] = idem
        response = requests.request(
            "GET" if payload is None else "POST", "https://api.fzr.cards/api/v2/" + path,
            headers=headers, json=payload, params=params, timeout=(5, 20), allow_redirects=False,
        )
        if response.status_code == 422 and path == "topups/validate-id":
            return {"valid": False}
        if response.status_code in (429, 502, 503, 504):
            delay = response.headers.get("Retry-After", "")
            raise Retry(max(5, int(delay)) if delay.isdecimal() else 30)
        if not 200 <= response.status_code < 300:
            raise Review(f"FazerCards вернул HTTP {response.status_code}.")
        data = response.json()
        if data.get("ok") is not True:
            raise Review("FazerCards не подтвердил операцию.")
        return data

    def games(self):
        return [g for g in self.request("topups/validate-id")["items"]
                if "pubg" in g["name"].lower() and g["category_id"] != "pubg_new_state"]

    def catalog(self, category):
        data = self.request("topups/offers", params={"category_id": category})
        if data["category_id"] != category or "pubg" not in data["name"].lower():
            raise Review("Не совпадает категория PUBG.")
        return data

    def validate(self, config, uid):
        data = self.request("topups/validate-id", payload={
            "category_id": config["category"], "fields": {config["validate_key"]: uid},
        })
        if data.get("valid") is False:
            return False
        if (data.get("valid") is not True or data.get("category_id") != config["category"]
                or data.get("player_id") not in (None, uid)):
            raise Review("Не удалось однозначно проверить ID.")
        return True

    def check_setup(self, config):
        games = [g for g in self.games() if g["category_id"] == config["category"]]
        if len(games) != 1 or field_key(games[0]["fields"]) != config["validate_key"]:
            raise Review("Проверка ID недоступна или её поля изменились. Проверьте категорию.")
        self.prepare(config, [])

    def prepare(self, config, parts):
        data = self.catalog(config["category"])
        if field_key(data["fields"]) != config["order_key"]:
            raise Review("Изменились поля пополнения.")
        offers = {o["offer_id"]: o for o in data["offers"] if o["offer_id"]}
        if config["category"] in UC_CATEGORIES:
            expected = uc_packages(data)
            if any(config["offers"][size]["offer_id"] != offer["offer_id"]
                   for size, offer in expected.items()):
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
        return self.request("topups/order", idem=idem, payload={
            "category_id": config["category"], "offer_id": config["offers"][str(size)]["offer_id"],
            "fields": {config["order_key"]: uid},
        })["order"]

    def status(self, order_id):
        return self.request("orders/" + quote(order_id, safe=""))["order"]
