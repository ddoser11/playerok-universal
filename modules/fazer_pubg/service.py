import os
import re

from core.fazer_queue import TopupQueue
from .meta import NAME
from .provider import AUTO, Provider, split_uc


PLAYEROK_FIELD_ID = "1ee447d5-4362-6760-9bfb-8e2ccfee79e0"
PROMPT = "Напишите ваш игровой ID PUBG Mobile для отправки UC. Отправьте только цифры одним сообщением."
CORRECTION = "Не удалось отправить UC. Проверьте ваш игровой ID PUBG Mobile и отправьте его ещё раз одним сообщением, только цифрами."
DEFAULT_MESSAGE = """✅ Ваш заказ успешно выполнен!

💎 Начислено: {quantity} UC

Пожалуйста, проверьте поступление валюты и подтвердите получение заказа на Playerok.

Будем благодарны за положительный отзыв ❤️

Спасибо за покупку! Ждём вас снова!"""


def parse_id(text):
    # Не склеиваем два разных ID и не принимаем числа из произвольного текста.
    match = re.fullmatch(r"(?:(?:мой\s+)?(?:player\s*id|игровой\s+id|uid|id|айди)\s*[:№-]?\s*)?([0-9]+)",
                         (text or "").strip(), re.I)
    return match[1] if match else None


def obtaining_id(fields):
    field_id = os.getenv("PUBG_PLAYEROK_FIELD_ID", "").strip() or PLAYEROK_FIELD_ID
    candidates = [f for f in fields if f and f.id == field_id]
    return parse_id(candidates[0].value) if len(candidates) == 1 else None


class Pubg(TopupQueue):
    name = NAME
    category = AUTO
    game = "PUBG"
    unit = "UC"
    amount_key = "uc"
    prefix = "pubg"
    status_command = "ucstatus"
    prompt_text = PROMPT
    correction = CORRECTION
    default_message = DEFAULT_MESSAGE
    plan = staticmethod(split_uc)
    parse_reply = staticmethod(parse_id)
    recipient = staticmethod(obtaining_id)

    def provider(self, deal_id):
        return Provider(deal_id)


pubg = Pubg(__file__)
