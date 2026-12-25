"""FazerCards — только алмазы Mobile Legends (RU)."""
import logging
import re
from decimal import Decimal, InvalidOperation

from core.fazer_api import Review, TopupProvider

RU = "mobile_legends_ru"
DIAMONDS = (35, 55, 165, 275, 565, 1155, 1765, 2975, 6000)
PAIR = re.compile(r"([0-9]+)\s+([0-9]{4,5})")


def package(size):
    if type(size) is not int or size not in DIAMONDS:
        raise Review("Выберите номинал из каталога Mobile Legends (RU).")
    return f"{size}_diamonds"


def plan(size, offers):
    if offers.get(str(size), {}).get("offer_id") != package(size):
        raise Review("В сохранённом каталоге RU нет такого пакета.")
    return [size]


def price(value):
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise Review("Не удалось определить цену пакета RU.") from None
    if not amount.is_finite() or amount <= 0:
        raise Review("Проверьте цену пакета RU.")
    return amount


class Provider(TopupProvider):
    game = "MLBB RU"
    log = logging.getLogger("universal.fazer_mlbb")
    recipient_errors = TopupProvider.recipient_errors + ("server id", "zone id", "serverid", "zoneid")

    def catalog_config(self):
        data = self.request("topups/offers", params={"category_id": RU})
        fields = data.get("fields") or []
        if (data.get("category_id") != RU or len(fields) != 2 or
                {f.get("key") for f in fields if f.get("type") == "text"} != {"player_id", "server_id"}):
            raise Review("FazerCards вернул другую категорию или изменил поля Mobile Legends RU.")
        offers = {}
        for size in DIAMONDS:
            code = package(size)
            rows = [o for o in data["offers"] if o.get("offer_id") == code]
            if not rows:
                continue
            if len(rows) != 1 or rows[0].get("name") != f"{size} Diamonds":
                raise Review(f"Проверьте пакет {size} Diamonds в каталоге RU.")
            offers[str(size)] = dict(offer_id=code, name=rows[0]["name"], price_usd=str(price(rows[0].get("price_usd"))))
        if not offers:
            raise Review("У FazerCards нет доступных пакетов алмазов RU.")
        return dict(category=RU, name="Mobile Legends (RU)", offers=offers)

    def check_setup(self, config):
        if config.get("category") != RU or not config.get("offers"):
            raise Review("Выберите пакеты Mobile Legends RU.")
        live = self.catalog_config()
        for size in config["offers"]:
            plan(int(size), config["offers"])
            plan(int(size), live["offers"])

    def prepare(self, config, parts):
        if config.get("category") != RU or len(parts) != 1:
            raise Review("Разрешён только один пакет Mobile Legends RU.")
        size, = parts
        plan(size, config["offers"])
        live = self.catalog_config()
        plan(size, live["offers"])
        cost = price(live["offers"][str(size)]["price_usd"])
        balance = self.request("balance")
        if balance["currency"] != "USD" or Decimal(str(balance["balance"])) < cost:
            raise Review("Недостаточно средств на балансе FazerCards.")

    def buy(self, config, uid, size, idem):
        pair = PAIR.fullmatch(uid or "")
        if config.get("category") != RU or not pair or not idem:
            raise Review("Проверьте регион RU и реквизиты заказа.")
        plan(size, config["offers"])
        return self.request("topups/order", idem=idem, payload={
            "category_id": RU,
            "offer_id": package(size),
            "fields": {"player_id": pair[1], "server_id": pair[2]},
        })["order"]
