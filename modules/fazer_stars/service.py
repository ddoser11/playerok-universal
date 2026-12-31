import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from logging import getLogger
from pathlib import Path
from threading import Event, RLock

import requests

from core.storage import store
from core.utils import run_loop
from playerokapi.models.enums import DealDirection, DealStatus
from .meta import NAME
from . import dialog, manual


logger = getLogger("universal.fazer_stars")
API_URL = "https://api.fzr.cards/api/v2"
USERNAME_FIELD_ID = "1f08f3fc-591e-6570-1108-e98baa64df0c"
ORDER_ID_PATTERN = re.compile(r"ord-[0-9]+")
DEFAULT_MESSAGE = "Отправлено {quantity} Telegram Stars. Проверьте баланс звёзд в Telegram."


class AmbiguousLot(Exception):
    """Несколько привязок подходят к одной продаже."""


class FazerStars:
    def __init__(self):
        self.lots = json.loads(os.getenv("FAZER_STARS_LOTS", "{}"))
        if not isinstance(self.lots, dict) or any(
            not lot or type(quantity) is not int or not 50 <= quantity <= 100_000
            for lot, quantity in self.lots.items()
        ):
            raise ValueError("FAZER_STARS_LOTS должен содержать пары ID или slug лота и количества звёзд")
        self.env_key = os.getenv("FAZER_API_KEY", "").strip()
        self.path = Path("bot_data/fazer_stars.sqlite3")
        self.active = False
        self.bot = None
        self.stop_event = Event()
        self.lock = RLock()
        self.dialog_lock = RLock()
        self._last_links = None
        self.links = str(Path(__file__).parent / "module_settings" / "links.json")

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.path.chmod(0o600)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS lots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, item_id TEXT UNIQUE NOT NULL,
                    slug TEXT, name TEXT NOT NULL, quantity INTEGER NOT NULL, since REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    deal_id TEXT PRIMARY KEY, chat_id TEXT NOT NULL, quantity INTEGER NOT NULL,
                    state TEXT NOT NULL, order_id TEXT, updated_at REAL NOT NULL
                )
            """)
            if "name_since" not in {row[1] for row in db.execute("PRAGMA table_info(lots)")}:
                db.execute("ALTER TABLE lots ADD COLUMN name_since REAL")
            db.execute("CREATE TABLE IF NOT EXISTS activation (id INTEGER PRIMARY KEY, since REAL NOT NULL)")
            columns = {row[1] for row in db.execute("PRAGMA table_info(orders)")}
            manual.initialize(db)
            dialog.initialize(db, columns)
            if "sale_created_at" not in columns:
                db.execute("ALTER TABLE orders ADD COLUMN sale_created_at REAL")
                db.execute("UPDATE orders SET sale_created_at=updated_at WHERE state='queued'")
            if "username" not in columns:
                db.execute("ALTER TABLE orders ADD COLUMN username TEXT")
            if "lot_id" not in columns:
                db.execute("ALTER TABLE orders ADD COLUMN lot_id INTEGER")
            if "reason" not in columns:
                db.execute("ALTER TABLE orders ADD COLUMN reason TEXT")
            if "matched_name" not in columns:
                db.execute("ALTER TABLE orders ADD COLUMN matched_name TEXT")
            db.execute("INSERT OR IGNORE INTO activation VALUES (1, ?)", (time.time(),))
            self.enabled_at = db.execute("SELECT since FROM activation WHERE id = 1").fetchone()[0]
            db.execute("INSERT OR IGNORE INTO settings VALUES ('enabled', ?)", ("1" if self.lots else "0",))
            db.execute("INSERT OR IGNORE INTO settings VALUES ('links_id', ?)", (secrets.token_hex(16),))
            self.links_id = db.execute("SELECT value FROM settings WHERE key='links_id'").fetchone()[0]
            if "item_id" not in columns:
                db.execute("ALTER TABLE orders ADD COLUMN item_id TEXT")
        self.sync_links()

    def start(self, bot):
        self.bot = bot
        self.stop_event.set()
        stop = self.stop_event = Event()
        run_loop(NAME, lambda: self._process_orders(bot, stop), 10, stop)

    def stop(self):
        self.active = False
        self.stop_event.set()

    def recovery(self, deal_id):
        if not self.active:
            return None
        with closing(sqlite3.connect(self.path)) as db:
            known = db.execute("SELECT 1 FROM orders WHERE deal_id=?", (deal_id,)).fetchone()
        return bool(known), bool(self.enabled and self.api_key)

    def matches_item(self, item):
        try:
            return bool(item and self.binding(item))
        except AmbiguousLot:
            return True  # не передаём неоднозначный заказ обычной выдаче


    def setting(self, key, default=""):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    @property
    def api_key(self):
        return self.env_key or self.setting("api_key")

    @property
    def enabled(self):
        return self.setting("enabled") == "1"

    def configure(self, key, value):
        with closing(sqlite3.connect(self.path)) as db, db:
            if key == "api_key":
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM orders WHERE state IN ('queued','reply','submitting','pending') LIMIT 1").fetchone():
                    raise ValueError("Дождись завершения текущих заказов перед заменой ключа.")
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, value))
            if key == "enabled" and value == "1":
                self.enabled_at = time.time()
                db.execute("UPDATE activation SET since = ?", (self.enabled_at,))

    def list_lots(self):
        self.sync_links()
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT id, name, quantity FROM lots ORDER BY id").fetchall()

    def save_lot(self, item, quantity):
        self.sync_links()
        if not 50 <= quantity <= 100_000:
            raise ValueError("Укажи от 50 до 100 000 звёзд")
        if item["id"] in self.lots or item["slug"] in self.lots:
            raise ValueError("Лот уже задан в FAZER_STARS_LOTS на сервере")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO lots (item_id, slug, name, quantity, since) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET slug=excluded.slug, name=excluded.name,
                    quantity=excluded.quantity, since=excluded.since
            """, (item["id"], item["slug"], item["name"], quantity, time.time()))
        self.sync_links()

    def remove_lot(self, row_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM lots WHERE id = ?", (row_id,))
        self.sync_links()

    def name_matching(self, row_id, enabled=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            if enabled is not None:
                db.execute("UPDATE lots SET name_since=? WHERE id=?", (time.time() if enabled else None, row_id))
            return bool(db.execute("SELECT 1 FROM lots WHERE id=? AND name_since IS NOT NULL", (row_id,)).fetchone())

    def sync_links(self, *, refresh=False):
        # rebind_item ядра обновляет списки items в module_settings/*.json.
        # Номер строки SQLite сохраняется при пересоздании объявления.
        with self.lock:
            if refresh and self._last_links == store.get(self.links, {"items": []}):
                return
            self._update_links()

    def _update_links(self):
        with store.edit(self.links, {"items": []}) as links:
            with closing(sqlite3.connect(self.path)) as db, db:
                if links.get("database") != self.links_id:
                    links.update(database=self.links_id, items=[])
                for link in links["items"]:
                    db.execute("""
                        UPDATE lots SET item_id=?, slug=?, name=?
                        WHERE id=? AND item_id<>?
                    """, (link["id"], link.get("slug"), link["name"], link["row"], link["id"]))
                links["items"] = [
                    dict(row=row, id=item, slug=slug, name=name)
                    for row, item, slug, name in db.execute("SELECT id,item_id,slug,name FROM lots ORDER BY id")
                ]

        self._last_links = links

    def history(self, errors=False):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""
                SELECT deal_id, quantity, state, order_id, reason FROM orders
                WHERE ? = 0 OR state = 'review' ORDER BY updated_at DESC LIMIT 10
            """, (errors,)).fetchall()

    def binding(self, item):
        self.sync_links(refresh=True)
        slug = getattr(item, "slug", None)
        name = " ".join((getattr(item, "name", None) or "").split())
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT quantity, since, id FROM lots WHERE item_id=?", (item.id,)).fetchone()
            if row:
                return row
            quantity = self.lots.get(item.id) or self.lots.get(slug)
            if quantity:
                return quantity, self.enabled_at, None
            if slug:
                rows = db.execute("SELECT quantity, since, id FROM lots WHERE slug=?", (slug,)).fetchall()
                if len(rows) > 1:
                    raise AmbiguousLot
                if rows:
                    return rows[0]
            if name:
                matches = [
                    row for row in db.execute("SELECT quantity, since, id, name_since, name FROM lots")
                    if " ".join(row[4].split()) == name
                ]
                if any(row[3] is not None for row in matches):
                    if len(matches) != 1:
                        raise AmbiguousLot
                    quantity, since, row_id, name_since, _ = matches[0]
                    logger.info("FazerCards: товар %s найден по полному названию, привязка %s", item.id, row_id)
                    return quantity, max(since, name_since), row_id, name
        return None

    def handle_sale(self, bot, deal, chat_id):
        try:
            match = self.binding(deal.item)
        except AmbiguousLot:
            self._notify(bot, deal.id, "подходит несколько привязок Stars, проверь сделку вручную")
            return True
        if match:
            self.enqueue(bot, deal, chat_id, *match)
            return True
        if self.enabled:
            logger.info("FazerCards: сделка %s, нет привязки для ID товара %s", deal.id, deal.item.id)
        return False

    def enqueue(self, bot, deal, chat_id, quantity, since, lot_id, matched_name=None):
        if not self.enabled or not self.api_key:
            self._notify(bot, deal.id, "автовыдача отключена или нет ключа, обработай вручную")
            return
        if (not chat_id or getattr(deal.status, "name", None) != "PAID"
                or getattr(deal.direction, "name", None) == "IN" or deal.has_problem):
            logger.warning("FazerCards: сделка %s пропущена, статус %s", deal.id, deal.status)
            return
        try:
            created_at = deal.created_at
            if isinstance(created_at, str):
                created_at = datetime.fromisoformat(created_at)
            if created_at.tzinfo is None or created_at.timestamp() < max(self.enabled_at, since):
                self._notify(bot, deal.id, "сделка создана до подключения автовыдачи, проверь вручную")
                return
        except (AttributeError, TypeError, ValueError):
            self._notify(bot, deal.id, "не удалось проверить время создания сделки")
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO orders (deal_id, chat_id, quantity, state, updated_at, lot_id, matched_name, item_id, sale_created_at) "
                "VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)",
                (deal.id, chat_id, quantity, time.time(), lot_id, matched_name, deal.item.id, created_at.timestamp()),
            ).rowcount
        logger.info("FazerCards: сделка %s, %s", deal.id, "добавлена в очередь" if inserted else "уже в базе")

    def _set_state(self, deal_id, state, order_id=None, reason=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE orders SET state = ?, order_id = COALESCE(?, order_id), updated_at = ?, reason = ? WHERE deal_id = ?",
                (state, order_id, time.time(), reason, deal_id),
            )

    def _notify(self, bot, deal_id, reason):
        message = f"FazerCards · сделка {deal_id}: {reason}"
        logger.warning(message)
        try:
            bot.log_to_tg(message)
        except Exception:
            logger.warning("FazerCards: уведомление в Telegram недоступно")

    def _review(self, bot, deal_id, reason):
        self._set_state(deal_id, "review", reason=reason)
        self._notify(bot, deal_id, reason)

    def balance(self, key=None):
        result = self._request("GET", "/balance", key=key)
        return f"{result['balance']} {result.get('currency', 'USD')}"

    def _request(self, method, path, *, deal_id=None, payload=None, key=None):
        headers = {"X-API-Key": key or self.api_key}
        if deal_id:
            headers["Idempotency-Key"] = f"playerok-stars-{deal_id}"

        def send():
            return requests.request(
                method, API_URL + path, headers=headers, json=payload,
                timeout=(5, 15), allow_redirects=False,
            )

        try:
            response = send()
        except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
            if "Idempotency-Key" not in headers:
                raise
            logger.warning("Stars %s · %s · повтор через 1 с", deal_id, type(exc).__name__)
            time.sleep(1)
            response = send()
        if not 200 <= response.status_code < 300:
            raise ValueError(f"HTTP {response.status_code}")
        result = response.json()
        if result.get("ok") is not True:
            raise ValueError("API не подтвердил запрос")
        return result if path in ("/balance", "/telegram/stars") else result["order"]

    def _record_order(self, bot, deal_id, order_id, status):
        if status == "completed":
            self._set_state(deal_id, "delivered", order_id)
        elif status in ("created", "processing", "pending"):
            self._set_state(deal_id, "pending", order_id)
        else:
            reason = f"заказ {order_id} требует проверки в кабинете FazerCards"
            self._set_state(deal_id, "review", order_id, reason)
            self._notify(bot, deal_id, reason)

    def _submit(self, bot, row, stop):
        deal_id, quantity, state = row["deal_id"], row["quantity"], row["state"]
        item_id, chat_id = row["item_id"], row["chat_id"]
        lot_id, matched_name = row["lot_id"], row["matched_name"]
        deal = bot.sync_client.get_deal(deal_id)
        if stop.is_set():
            return
        if (not deal or deal.id != deal_id or deal.status is not DealStatus.PAID
                or deal.direction is not DealDirection.OUT or deal.has_problem or not item_id
                or (state == "reply" and (bot.account_id != row["seller"] or not deal.user or deal.user.id != row["buyer"]))
                or not bot.fulfillment.can_issue(deal, NAME, item_id, chat_id)):
            self._review(bot, deal_id, "сделка больше не подходит для автовыдачи")
            return
        # При пересоздании объявления ID товара меняется, ID привязки сохраняется.
        if lot_id is None or matched_name:
            try:
                binding = self.binding(deal.item) if deal.item else None
            except AmbiguousLot:
                binding = None
            valid = binding and binding[0] == quantity and binding[2] == lot_id
            if matched_name and valid:
                valid = " ".join((deal.item.name or "").split()) == matched_name
        else:
            with closing(sqlite3.connect(self.path)) as db:
                valid = db.execute("SELECT 1 FROM lots WHERE id=? AND quantity=?", (lot_id, quantity)).fetchone()
        if not self.enabled or not valid:
            self._review(bot, deal_id, "выдача приостановлена или привязка изменена, проверь заказ вручную")
            return
        if state == "reply":
            username = dialog.parse_username(row["username"], chat=True)
        else:
            fields = [f for f in (deal.obtaining_fields or []) if f and f.id == USERNAME_FIELD_ID]
            username = dialog.parse_username(fields[0].value) if len(fields) == 1 else None
        if not username:
            return dialog.ask(self, bot, deal, chat_id, quantity, state, stop)
        # Резервируем отправку атомарно даже при перезагрузке модуля.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if stop.is_set() or bot.stop_event.is_set() or not self.active or not self.enabled:
                return
            # Пока автоматический заказ ждал в очереди, владелец мог выдать его вручную.
            overlap = db.execute("""
                SELECT 1 FROM manual_stars m JOIN orders o ON o.deal_id=?
                WHERE m.username=? COLLATE NOCASE AND m.quantity=o.quantity
                AND m.created>=o.sale_created_at AND m.state!='failed' LIMIT 1
            """, (deal_id, username)).fetchone()
            status = "review" if overlap else "submitting"
            reason = "Есть ручная отправка на этого получателя. Проверь ручные заказы." if overlap else None
            if not db.execute(
                "UPDATE orders SET state=?, username=?, updated_at=?, reason=? WHERE deal_id=? AND state=? AND order_id IS NULL",
                (status, username, time.time(), reason, deal_id, state),
            ).rowcount:
                return
        if overlap:
            self._notify(bot, deal_id, reason)
            return
        try:
            order = self._request(
                "POST", "/telegram/stars/buy", deal_id=deal_id,
                payload={"telegram_username": username, "quantity": quantity},
            )
            order_id = order.get("id")
            if not isinstance(order_id, str) or not ORDER_ID_PATTERN.fullmatch(order_id):
                raise ValueError("нет ID заказа")
        except (requests.RequestException, ValueError, KeyError, AttributeError) as error:
            detail = str(error) if type(error) is ValueError and str(error).startswith("HTTP ") else type(error).__name__
            self._review(bot, deal_id, f"не удалось подтвердить создание заказа ({detail}), сверь его в FazerCards перед повтором")
            return
        self._record_order(bot, deal_id, order_id, order.get("status"))

    def _finish(self, bot, deal_id, chat_id, quantity):
        deal = bot.sync_client.get_deal(deal_id)
        if (not deal or deal.id != deal_id or deal.direction is not DealDirection.OUT
                or not deal.chat or str(deal.chat.id) != str(chat_id) or deal.has_problem
                or deal.status not in (DealStatus.PAID, DealStatus.SENT)):
            self._review(bot, deal_id, "звёзды доставлены, проверь статус сделки на Playerok")
            return
        if deal.status is DealStatus.PAID:
            updated = bot.sync_client.update_deal(deal_id, DealStatus.SENT)
            if not updated or updated.status is not DealStatus.SENT:
                raise RuntimeError("Playerok не подтвердил отправку")
        self._set_state(deal_id, "done")
        logger.info("FazerCards: сделка %s, отправлено звёзд: %s", deal_id, quantity)
        bot.send_message(
            chat_id,
            self.setting("message", DEFAULT_MESSAGE).replace("{quantity}", str(quantity)),
            max_attempts=1,
        )

    def _process_orders(self, bot, stop):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            orders = db.execute("""
                SELECT * FROM orders
                WHERE state IN ('queued', 'asking', 'reply', 'submitting', 'pending', 'delivered')
                ORDER BY updated_at LIMIT 12
            """).fetchall()
        for row in orders:
            deal_id, state, order_id = row["deal_id"], row["state"], row["order_id"]
            if stop.is_set() or bot.stop_event.is_set():
                return
            try:
                if state == "asking":
                    self._review(bot, deal_id, "отправка запроса @username прервалась, проверь чат")
                elif state == "submitting":
                    self._review(bot, deal_id, "отправка запроса прервалась, проверь заказ в FazerCards")
                elif state == "delivered":
                    self._finish(bot, deal_id, row["chat_id"], row["quantity"])
                elif not self.api_key:
                    self._review(bot, deal_id, "не задан FAZER_API_KEY")
                elif state in ("queued", "reply") and not row["item_id"]:
                    self._review(bot, deal_id, "старый заказ без ID товара, проверь вручную")
                elif state in ("queued", "reply"):
                    self._submit(bot, row, stop)
                elif state == "pending":
                    order = self._request("GET", f"/orders/{order_id}")
                    if order.get("id") != order_id:
                        raise ValueError("FazerCards вернул другой заказ")
                    self._record_order(bot, deal_id, order_id, order.get("status"))
            except Exception as error:
                logger.warning("FazerCards: проверка сделки %s отложена (%s)", deal_id, type(error).__name__)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute("UPDATE orders SET updated_at = ? WHERE deal_id = ?", (time.time(), deal_id))


stars = FazerStars()
