"""Из корня бота: python -m tools.export_stars --hours 6 > stars.csv. Диагностика идёт в stderr."""
import argparse
import csv
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

from core.fazer_api import key

MSK = timezone(timedelta(hours=3))


def pick(data, *names):
    return next((data[n] for n in names if data.get(n) is not None), None)


def timestamp(value):
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, MSK)
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo:
                return dt.astimezone(MSK)
        except ValueError:
            pass


def orders(session):
    page = 1
    seen = set()
    while True:
        response = session.get("https://api.fzr.cards/api/v2/orders",
                               params={"page": page, "limit": 100},
                               allow_redirects=False, timeout=(5, 30))
        response.raise_for_status()
        data = response.json()
        if data.get("ok") is not True or data["page"] != page:
            raise SystemExit("Неожиданный ответ FazerCards")
        for item in data["items"]:
            oid = pick(item, "id", "order_id", "orderId")
            if not oid:
                raise SystemExit("Нет ID заказа. Поля: " + ", ".join(item))
            if oid not in seen:
                seen.add(oid)
                yield oid, item
        if page * data["limit"] >= data["total"]:
            break
        if not data["items"]:
            raise SystemExit("Получена пустая страница до конца списка")
        page += 1
        time.sleep(0.25)


def export(session, end, output, hours=4):
    start = end - timedelta(hours=hours)
    print(f"МСК {start:%d.%m %H:%M:%S} — {end:%d.%m %H:%M:%S}", file=sys.stderr)
    rows = []
    skipped = 0
    fields = set()
    for oid, item in orders(session):
        fields.update(item)
        kind = str(pick(item, "kind", "type", "product_type", "productType", "service")).lower()
        if kind == "none" or not item.get("status"):
            skipped += 1
            continue
        if kind not in ("telegram_stars", "telegramstars", "telegram-stars", "stars"):
            continue
        if str(item["status"]).lower() != "completed":
            continue
        when = timestamp(pick(item, "completed_at", "completedAt", "delivered_at", "deliveredAt"))
        if not when:
            skipped += 1
            continue
        if start <= when <= end:
            details = dict(item)
            for name in ("data", "details", "payload", "metadata", "params", "input"):
                if isinstance(item.get(name), dict):
                    details.update(item[name])
            user = pick(details, "telegram_username", "telegramUsername", "username", "recipient")
            qty = pick(details, "stars_quantity", "quantity", "stars", "stars_count", "starsCount")
            charge = item.get("chargedUsd")
            if (qty is None or charge is None) and re.fullmatch(r"ord-[0-9]+", str(oid)):
                # В списке заказов может быть меньше полей, чем в карточке.
                time.sleep(0.25)
                response = session.get(f"https://api.fzr.cards/api/v2/orders/{oid}",
                                       allow_redirects=False, timeout=(5, 30))
                response.raise_for_status()
                result = response.json()
                order = result.get("order") or {}
                if result.get("ok") is not True or order.get("id") != oid:
                    raise SystemExit(f"Не удалось подтвердить данные заказа {oid}")
                qty = order.get("stars_quantity", qty)
                charge = order.get("chargedUsd", charge)
            usd = str(charge).strip()
            if not re.fullmatch(r"[0-9]+(?:[.][0-9]+)?", usd):
                usd = ""
            if not usd or not str(qty).isdigit():
                print(f"{oid}: нет суммы или количества Stars", file=sys.stderr)
            user = user.lstrip("@") if isinstance(user, str) else ""
            rows.append((when.isoformat(timespec="seconds"), str(oid), user,
                         str(qty) if str(qty).isdigit() else "", usd.replace(".", ",")))
    if skipped or (fields and not rows):
        print(f"Не удалось классифицировать или определить время для {skipped} заказов. "
              "Поля API: " + ", ".join(sorted(fields)), file=sys.stderr)
        if not rows:
            raise SystemExit("Нет подтверждённых совпадений. Проверьте формат ответа API.")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["\ufeffЗавершён (МСК)", "ID FazerCards", "Telegram", "Stars", "Списано FazerCards (USD)"])
    for row in sorted(rows, reverse=True):
        writer.writerow(["'" + v if v.startswith(("=", "+", "-", "@", "\t", "\r", "\n")) else v for v in row])
    print(f"Заказов в CSV: {len(rows)}", file=sys.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Выгрузка завершённых заказов Telegram Stars")
    parser.add_argument("--hours", type=int, default=4, help="Период в часах (по умолчанию 4)")
    args = parser.parse_args()
    if args.hours <= 0:
        parser.error("--hours должен быть положительным")
    token = key()
    if not token:
        raise SystemExit("Не найден ключ FazerCards в окружении или базе бота")
    with requests.Session() as session:
        session.headers["X-API-Key"] = token
        export(session, datetime.now(MSK), sys.stdout, args.hours)
