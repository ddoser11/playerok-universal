import json
import logging
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from threading import Event, Lock

import requests

from core.storage import store
from core.utils import run_loop
from playerokapi.models.enums import DealDirection, DealStatus
from .meta import NAME
from .provider import AUTO, Provider, Rejected, Retry, Review, split_uc


log = logging.getLogger("universal.fazer_pubg")
BUY_DELAYS = (10, 30, 60, 120)
REPLAY_WINDOW = 600


def reason(exc):
    return str(exc) if isinstance(exc, (Retry, Review)) else type(exc).__name__


PLAYEROK_FIELD_ID = "1ee447d5-4362-6760-9bfb-8e2ccfee79e0"
PROMPT = "Напишите ваш игровой ID PUBG Mobile для отправки UC. Отправьте только цифры одним сообщением."
CORRECTION = "Не удалось отправить UC. Проверьте ваш игровой ID PUBG Mobile и отправьте его ещё раз одним сообщением, только цифрами."
DEFAULT_MESSAGE = """✅ Ваш заказ успешно выполнен!

💎 Начислено: {quantity} UC

Пожалуйста, проверьте поступление валюты и подтвердите получение заказа на Playerok.

Будем благодарны за положительный отзыв ❤️

Спасибо за покупку! Ждём вас снова!"""
DEFAULT = {"enabled": False, "items": [], "catalog": {}, "since": 0}


def timestamp(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.timestamp() if value and value.tzinfo else 0


def parse_id(text):
    # Не склеиваем два разных ID и не принимаем числа из произвольного текста.
    match = re.fullmatch(r"(?:(?:мой\s+)?(?:player\s*id|игровой\s+id|uid|id|айди)\s*[:№-]?\s*)?([0-9]+)",
                         (text or "").strip(), re.I)
    return match[1] if match else None


def obtaining_id(fields):
    field_id = os.getenv("PUBG_PLAYEROK_FIELD_ID", "").strip() or PLAYEROK_FIELD_ID
    candidates = [f for f in fields if f and f.id == field_id]
    return parse_id(candidates[0].value) if len(candidates) == 1 else None


class Pubg:
    def __init__(self):
        self.path = Path("bot_data/fazer_pubg.sqlite3")
        self.settings = str(Path(__file__).parent / "module_settings" / "config.json")
        self.bot = None
        self.active = False
        self.stop = Event()
        self.lock = Lock()

    @contextmanager
    def db(self):
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs(
                    id TEXT PRIMARY KEY, seller TEXT, buyer TEXT, chat TEXT, item TEXT,
                    amount INTEGER, lot_since REAL, catalog TEXT, state TEXT, uid TEXT, attempts INTEGER DEFAULT 0,
                    asked REAL DEFAULT 0, due REAL DEFAULT 0, reason TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS replies(message TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS parts(
                    job TEXT, idx INTEGER, size INTEGER, state TEXT, remote TEXT UNIQUE,
                    PRIMARY KEY(job, idx)
                );
            """)
            columns = {r["name"] for r in db.execute("PRAGMA table_info(parts)")}
            for name, spec in (("tries", "INTEGER DEFAULT 0"), ("due", "REAL DEFAULT 0"),
                               ("started", "REAL DEFAULT 0"), ("account_tag", "TEXT"),
                               ("error", "TEXT DEFAULT ''")):
                if name not in columns:
                    db.execute(f"ALTER TABLE parts ADD COLUMN {name} {spec}")
        with self.edit() as cfg:
            if cfg["catalog"].get("category") != AUTO:
                cfg["enabled"] = False

    def config(self):
        return store.get(self.settings, DEFAULT)

    def edit(self):
        return store.edit(self.settings, DEFAULT)

    def start(self, bot):
        self.bot = bot
        self.stop.set()
        stop = self.stop = Event()
        run_loop(NAME, lambda: self.tick(stop), 2, stop)

    def binding(self, item):
        matches = [lot for lot in self.config()["items"] if
                   (item.id and lot["id"] == item.id) or
                   (getattr(item, "slug", None) and lot.get("slug") == item.slug)]
        if len(matches) > 1:
            raise Review("Несколько привязок PUBG к одному товару.")
        return matches[0] if matches else None

    def matches(self, item):
        try:
            return bool(item and self.binding(item))
        except Review:
            return True

    def recovery(self, deal_id):
        if not self.active:
            return None
        with self.db() as db:
            known = db.execute("SELECT 1 FROM jobs WHERE id=?", (deal_id,)).fetchone()
        return bool(known), self.config()["enabled"]

    def enqueue(self, bot, event):
        deal = event.deal
        cfg = self.config()
        lot = self.binding(deal.item)
        if not self.active or not cfg["enabled"] or not lot or not event.chat or not event.chat.id:
            return
        if not deal.user or not deal.user.id or not deal.id:
            return
        late = timestamp(deal.created_at) < max(cfg["since"], lot["since"])
        with self.db() as db:
            result = db.execute("""
                INSERT OR IGNORE INTO jobs(id,seller,buyer,chat,item,amount,lot_since,catalog,state)
                VALUES (?,?,?,?,?,?,?,?, 'new')""",
                (deal.id, bot.account_id, deal.user.id, event.chat.id, deal.item.id,
                 lot["uc"], lot["since"], json.dumps(cfg["catalog"], sort_keys=True)))
            if result.rowcount and late:
                db.execute("UPDATE jobs SET state='manual',reason='Старая сделка' WHERE id=?", (deal.id,))
        if result.rowcount and late:
            self.notify(deal.id, "Старая сделка, проверьте вручную.")

    def receive(self, event):
        msg = event.message
        if (not self.active or not self.bot or not msg.id or not msg.user or not msg.user.id
                or msg.event or msg.deleted_at or msg.moderator or not event.chat
                or msg.user.id == self.bot.account_id or not self.config()["enabled"]):
            return
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("""SELECT * FROM jobs WHERE seller=? AND buyer=? AND chat=?
                               AND state='waiting'""", (self.bot.account_id, msg.user.id, event.chat.id)).fetchall()
            if len(rows) != 1 or timestamp(msg.created_at) <= rows[0]["asked"]:
                return
            row = rows[0]
            if msg.deal and msg.deal.id and msg.deal.id != row["id"]:
                return
            if not db.execute("INSERT OR IGNORE INTO replies VALUES (?)", (msg.id,)).rowcount:
                return
            db.execute("UPDATE jobs SET state='reply', uid=?, due=0 WHERE id=?", (parse_id(msg.text), row["id"]))

    def change(self, job, state, **fields):
        fields.update(state=state, due=fields.get("due", 0))
        fields.setdefault("reason", "")
        with self.db() as db:
            db.execute("UPDATE jobs SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
                       (*fields.values(), job["id"]))

    def notify(self, deal_id, reason):
        try:
            self.bot.log_to_tg(f"PUBG UC · https://playerok.com/deal/{deal_id}\n{reason}\n/ucstatus {deal_id}")
        except Exception:
            log.warning("Не удалось уведомить о сделке %s", deal_id)

    def manual(self, job, reason):
        self.change(job, "manual", reason=reason)
        self.notify(job["id"], reason)

    def fresh(self, job, finishing=False):
        log.info("PUBG %s · Playerok · проверка сделки", job["id"])
        deal = self.bot.sync_client.get_deal(job["id"])
        allowed = (DealStatus.PAID, DealStatus.SENT) if finishing else (DealStatus.PAID,)
        if (not deal or deal.id != job["id"] or deal.status not in allowed
                or deal.direction != DealDirection.OUT or not deal.user or deal.user.id != job["buyer"]
                or str(self.bot.account_id) != job["seller"]
                or not self.bot.fulfillment.can_issue(deal, NAME, job["item"], job["chat"])):
            raise Review("Статус, покупатель или привязка сделки изменились.")
        return deal

    def prompt(self, job, rejected=False):
        attempts = job["attempts"] + int(rejected or job["state"] == "reply")
        if attempts >= 2:
            self.change(job, "manual", attempts=attempts, uid=None, reason="Две неудачные попытки")
            self.notify(job["id"], "Две неудачные попытки. Требуется ручная выдача.")
            return
        with self.db() as db:
            other = db.execute("""SELECT id FROM jobs WHERE chat=? AND seller=? AND id<>?
                                AND state IN ('waiting','reply','asking')""",
                               (job["chat"], job["seller"], job["id"])).fetchone()
        if other:
            # Ответ без номера заказа в одном чате нельзя безопасно распределить.
            self.manual(other, "В чате несколько заказов без ID.")
            self.manual(job, "В чате несколько заказов без ID.")
            return
        self.change(job, "asking", attempts=attempts, uid=None)
        sent = self.bot.send_message(job["chat"], CORRECTION if rejected else PROMPT, max_attempts=1)
        if not sent:
            raise Review("Не подтверждена отправка запроса ID.")
        self.change(job, "waiting", asked=timestamp(sent.created_at) or time.time())

    def buy_part(self, api, job, config, uid, idx, size, stop, tries=0):
        if stop.is_set() or not self.active or self.bot.stop_event.is_set() or not self.config()["enabled"]:
            return
        attempt = tries + 1
        with self.db() as db:
            # При падении между POST и записью ответа повторим только с прежним ключом.
            if not db.execute("""UPDATE parts SET state='sending',tries=?,due=?
                              WHERE job=? AND idx=? AND tries=? AND state IN ('sending','retry')
                              AND remote IS NULL AND account_tag=?""",
                              (attempt, time.time() + 60, job["id"], idx, tries, api.account_tag)).rowcount:
                return
        state, remote, error, due = "review", None, "", 0
        log.info("PUBG %s · часть %s · %s UC · попытка %s", job["id"], idx, size, attempt)
        try:
            order = api.buy(config, uid, size, f"playerok-pubg-{job['id']}-{idx}")
            remote = order.get("id")
            if isinstance(remote, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", remote):
                state = self.part_status(order)
                if state == "review":
                    error = "Неизвестный статус заказа"
            else:
                remote, error = None, "Нет ID заказа в ответе"
        except Rejected:
            # После таймаута отказ повторного запроса не доказывает отказ первого.
            state = "review" if tries else "rejected"
            error = "Отклонён ID"
        except (Retry, requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            error = reason(exc)
            if tries < len(BUY_DELAYS):
                delay = max(BUY_DELAYS[tries], getattr(exc, "seconds", 0))
                state, due = "retry", time.time() + delay
                log.warning("PUBG %s · часть %s · %s · повтор через %s с", job["id"], idx, error, delay)
        except Exception as exc:
            error = reason(exc)
        log.log(logging.WARNING if error else logging.INFO,
                "PUBG %s · часть %s · %s UC · заказ %s · %s %s",
                job["id"], idx, size, remote or "—", state, error)
        with self.db() as db:
            db.execute("""UPDATE parts SET state=?,remote=?,due=?,error=? WHERE job=? AND idx=?
                          AND state='sending' AND tries=?""",
                       (state, remote, due, error, job["id"], idx, attempt))

    def resume(self, job, api, parts, stop):
        config = json.loads(job["catalog"])
        current = self.config()
        if not current["enabled"] or stop.is_set():
            return
        if (not job["uid"] or config.get("category") != AUTO or current["catalog"] != config
                or not any(i["since"] == job["lot_since"] and i["uc"] == job["amount"]
                           for i in current["items"])):
            raise Review("Изменилась привязка. Сверьте оплату в FazerCards.")
        self.fresh(job)
        with ThreadPoolExecutor(max_workers=min(16, len(parts))) as pool:
            futures = []
            for part in parts:
                if (not part["account_tag"] or part["account_tag"] != api.account_tag
                        or not 0 <= time.time() - part["started"] <= REPLAY_WINDOW
                        or part["tries"] > len(BUY_DELAYS) or part["remote"]):
                    with self.db() as db:
                        db.execute("""UPDATE parts SET state='review',error='Повтор небезопасен'
                                      WHERE job=? AND idx=? AND state IN ('retry','sending')""",
                                   (job["id"], part["idx"]))
                    continue
                futures.append(pool.submit(self.buy_part, api, job, config, job["uid"], part["idx"],
                                           part["size"], stop, part["tries"]))
            for future in futures:
                future.result()

    @staticmethod
    def part_status(order):
        if order.get("status") == "completed":
            return "done"
        if order.get("status") in ("rejected", "failed", "refund", "refunded"):
            return "rejected"
        return "pending" if order.get("status") in ("created", "processing", "pending") else "review"

    def submit(self, job, config, api, uid, stop):
        try:
            parts = split_uc(job["amount"], config["offers"])
        except ValueError as exc:
            raise Review(str(exc)) from exc
        api.prepare(config, parts)
        self.fresh(job)
        current = self.config()
        if stop.is_set() or not self.active or not current["enabled"]:
            return
        if not any(lot["since"] == job["lot_since"] and lot["uc"] == job["amount"]
                   for lot in current["items"]):
            raise Review("Привязка товара изменилась до оплаты.")
        if current["catalog"] != config:
            raise Review("Настройки номиналов изменились.")
        with self.db() as db:
            if not db.execute("UPDATE jobs SET state='paying',uid=? WHERE id=? AND state=?",
                              (uid, job["id"], job["state"])).rowcount:
                return
            # Сохраняем историю отклонённых пакетов. Новому ID нужны новые ключи оплаты.
            offset = db.execute("SELECT COALESCE(MAX(idx),0) FROM parts WHERE job=?", (job["id"],)).fetchone()[0]
            if offset:
                if db.execute("SELECT 1 FROM parts WHERE job=? AND state!='rejected'", (job["id"],)).fetchone():
                    raise Review("Предыдущая оплата не отклонена полностью.")
                db.execute("UPDATE parts SET state='previous' WHERE job=?", (job["id"],))
            db.executemany("""INSERT INTO parts(job,idx,size,state,started,account_tag)
                              VALUES (?,?,?,'sending',?,?)""",
                           [(job["id"], i, size, time.time(), api.account_tag)
                            for i, size in enumerate(parts, offset + 1)])
        # Каждый POST создаёт заказ. Не ждём доставки предыдущего пакета.
        with ThreadPoolExecutor(max_workers=min(16, len(parts))) as pool:
            futures = [pool.submit(self.buy_part, api, job, config, uid, i, size, stop)
                       for i, size in enumerate(parts, offset + 1)]
            for future in futures:
                future.result()
        self.change(job, "poll")

    def parts(self, job_id):
        with self.db() as db:
            return db.execute("SELECT * FROM parts WHERE job=? AND state!='previous' ORDER BY idx", (job_id,)).fetchall()

    def poll(self, job, api, stop):
        parts = self.parts(job["id"])
        if any(p["account_tag"] and p["account_tag"] != api.account_tag for p in parts):
            raise Review("Ключ FazerCards изменён. Сверьте оплату вручную.")
        retry = [p for p in parts if p["state"] in ("sending", "retry") and p["due"] <= time.time()]
        if retry:
            self.resume(job, api, retry, stop)
        for part in parts:
            if part["state"] != "pending" or part["due"] > time.time():
                continue
            try:
                order = api.status(part["remote"])
                if order.get("id") != part["remote"]:
                    raise Review("Не совпадает номер заказа FazerCards.")
                state, error, delay = self.part_status(order), "", 10
            except (Retry, requests.RequestException) as exc:
                state, error, delay = "pending", reason(exc), max(10, getattr(exc, "seconds", 0))
            except Review as exc:
                state, error, delay = "review", reason(exc), 0
            log.log(logging.WARNING if error else logging.INFO,
                    "PUBG %s · часть %s · проверка %s · %s %s", job["id"], part["idx"],
                    part["remote"], state, error)
            with self.db() as db:
                db.execute("UPDATE parts SET state=?,due=?,error=? WHERE job=? AND idx=?",
                           (state, time.time() + delay, error, job["id"], part["idx"]))
        parts = self.parts(job["id"])
        delivered = sum(p["size"] for p in parts if p["state"] == "done")
        waiting = [p for p in parts if p["state"] in ("sending", "retry", "pending")]
        if waiting:
            due = min(p["due"] for p in waiting)
            self.change(job, "poll", due=max(time.time() + 2, due))
        elif (parts and sum(p["size"] for p in parts) == job["amount"]
              and all(p["state"] == "rejected" for p in parts)):
            self.fresh(job)
            self.prompt(job, rejected=True)
        elif not parts or delivered != job["amount"] or any(p["state"] != "done" for p in parts):
            errors = [f"№{p['idx']} · {p['size']} UC · {p['remote'] or 'без ID'} · "
                      f"{p['error'] or p['state']} · попыток {p['tries']}" for p in parts if p["state"] != "done"]
            self.manual(job, f"Подтверждено {delivered}/{job['amount']} UC. Сверьте заказы в FazerCards.\n"
                        + "\n".join(errors[:10]))
        else:
            deal = self.fresh(job, finishing=True)
            if deal.status == DealStatus.PAID:
                updated = self.bot.sync_client.update_deal(job["id"], DealStatus.SENT)
                if not updated or updated.status != DealStatus.SENT:
                    raise Retry()
            self.change(job, "done")
            template = self.config().get("message") or DEFAULT_MESSAGE
            self.bot.send_message(job["chat"], template.replace("{quantity}", str(delivered)), max_attempts=1)

    def process(self, job, stop):
        if job["state"] == "asking":
            raise Review("Отправка запроса ID прервалась.")
        if job["state"] in ("paying", "poll"):
            self.poll(job, Provider(job["id"]), stop)
            return
        config = json.loads(job["catalog"])
        if config.get("category") != AUTO:
            raise Review("Старый заказ вне Auto. Проверьте вручную.")
        if not self.config()["enabled"]:
            return
        deal = self.fresh(job)
        uid = job["uid"] if job["state"] == "reply" else obtaining_id(deal.obtaining_fields or [])
        if not uid:
            return self.prompt(job)
        api = Provider(job["id"])
        self.submit(job, config, api, uid, stop)

    def tick(self, stop):
        if not self.lock.acquire(blocking=False):
            return
        try:
            with self.db() as db:
                jobs = db.execute("""SELECT * FROM jobs WHERE seller=? AND due<=?
                    AND state NOT IN ('waiting','done','manual') ORDER BY rowid""",
                    (self.bot.account_id, time.time())).fetchall()
            for job in jobs:
                if stop.is_set() or self.bot.stop_event.is_set() or not self.active:
                    return
                try:
                    self.process(job, stop)
                except Review as exc:
                    self.manual(job, str(exc))
                except Exception as exc:
                    delay = max(5, exc.seconds) if isinstance(exc, Retry) else 30
                    log.warning("PUBG %s · этап %s · %s · повтор через %s с",
                                job["id"], job["state"], reason(exc), delay)
                    with self.db() as db:
                        db.execute("""UPDATE jobs SET due=?,reason=? WHERE id=? AND state=?
                                      AND state NOT IN ('done','manual')""",
                                   (time.time() + delay, f"{reason(exc)} · повтор через {delay} с",
                                    job["id"], job["state"]))
        finally:
            self.lock.release()


pubg = Pubg()
