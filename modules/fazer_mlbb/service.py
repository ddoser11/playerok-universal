import re

from core.fazer_queue import TopupQueue
from .meta import NAME
from .provider import PAIR, RU, Provider, plan

USER_ID = "1ee72af1-22e9-64f0-ef45-0f7180ffc1ca"
ZONE_ID = "1ee72af1-70d6-60a0-c0c9-e75b944e4adf"
PROMPT = ("Для отправки алмазов Mobile Legends RU пришлите User ID и Zone ID "
          "одним сообщением через пробел. Например, 12345678 1234")
DEFAULT_MESSAGE = """✅ Ваш заказ успешно выполнен!

💎 Начислено алмазов в Mobile Legends RU: {quantity}

Пожалуйста, проверьте баланс в игре и подтвердите получение заказа на Playerok.
Буду благодарен за отзыв о покупке ❤️

Спасибо за заказ! Жду вас снова!"""


def parse_reply(text):
    pair = PAIR.fullmatch((text or "").strip())
    return f"{pair[1]} {pair[2]}" if pair else None


def recipient(fields):
    values = []
    for field_id in (USER_ID, ZONE_ID):
        rows = [f for f in fields if f and f.id == field_id]
        if len(rows) != 1:
            return None
        value = (rows[0].value or "").strip()
        if not re.fullmatch(r"[0-9]+", value):
            return None
        values.append(value)
    return parse_reply(" ".join(values))


class MobileLegends(TopupQueue):
    name = NAME
    category = RU
    game = "MLBB RU"
    unit = "💎"
    amount_key = "diamonds"
    prefix = "mlbb"
    status_command = "mlbbstatus"
    prompt_text = PROMPT
    correction = "Пополнение отклонено. Проверьте оба ID. " + PROMPT
    default_message = DEFAULT_MESSAGE
    plan = staticmethod(plan)
    parse_reply = staticmethod(parse_reply)
    recipient = staticmethod(recipient)
    provider = Provider


mlbb = MobileLegends(__file__)
