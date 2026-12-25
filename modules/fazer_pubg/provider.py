"""Пакеты PUBG Mobile (Auto)."""
import logging
from decimal import Decimal

from core.fazer_api import Rejected, Retry, Review, TopupProvider, key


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


class Provider(TopupProvider):
    game = "PUBG"
    log = logging.getLogger("universal.fazer_pubg")

    def get_key(self):
        return key()

    def catalog(self):
        data = self.request("topups/offers", params={"category_id": AUTO})
        if data["category_id"] != AUTO or "pubg" not in data["name"].lower():
            raise Review("Не совпадает категория PUBG.")
        return data

    def catalog_config(self):
        data = self.catalog()
        return dict(category=AUTO, name=data["name"], order_key=field_key(data["fields"]),
                    offers=uc_packages(data))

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
