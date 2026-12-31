"""Запуск из корня проекта: python -m unittest modules.fazer_stars.test_stars"""
import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import requests

from core import deals, handlers, modules
from core.fulfillment import Fulfillment, select
from core.storage import store
from playerokapi.enums import EventTypes
from playerokapi.dispatcher.events import NewDealEvent, NewMessageEvent
from playerokapi.models import ChatMessage, Chat
from playerokapi.models.deals import Deal
from playerokapi.models.enums import DealDirection, DealStatus
from utils import _rebind_in_obj

from . import on_message, start, telegram
from .service import NAME, USERNAME_FIELD_ID, stars


class StarsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.enterContext(patch.multiple(stars, path=root / "stars.db", links=str(root / "links.json"),
                                         active=True, env_key="test", lots={}, stop_event=Event(), bot=None))
        self.enterContext(patch.object(next(f for f in deals.SYSTEM_DATA if f.name == "deals"),
                                       "path", str(root / "deals.json")))
        self.module = modules._import_module_object(NAME)
        self.module.enabled = True
        self.enterContext(patch.object(modules, "loaded_modules", [self.module]))
        self.enterContext(patch("core.fulfillment.has_piece", return_value=False))
        self.api = self.enterContext(patch.object(stars, "_request"))
        stars.initialize()
        stars.configure("enabled", "1")
        self.item = Obj(id="item", name="100 Stars", slug="stars")
        stars.save_lot(vars(self.item), 100)
        self.chat = Obj(id="chat")
        self.deal = Obj(id="deal", item=self.item, user=Obj(id="buyer"), chat=self.chat,
                        status=DealStatus.PAID, direction=DealDirection.OUT,
                        has_problem=False, created_at=datetime.now(timezone.utc).isoformat())
        self.bot = Mock(stop_event=Event())
        self.bot.account_id = "seller"
        self.bot.client.get_item = AsyncMock(return_value=self.item)
        self.bot.call = lambda coro: coro
        self.bot.is_blacklisted_deal.return_value = False
        self.bot.fulfillment = Fulfillment(self.bot)
        self.fresh = Deal.model_validate(dict(
            id="deal", status="PAID", direction="OUT", hasProblem=False, user={"id": "buyer"},
            item=dict(vars(self.item), typename="MyItem"), chat={"id": "chat"},
            obtainingFields=[{"id": USERNAME_FIELD_ID, "value": "@buyer"}]))
        self.bot.sync_client.get_deal.return_value = self.fresh
        self.bot.sync_client.update_deal.return_value = Obj(status=DealStatus.SENT)

    def queue(self):
        stars.handle_sale(self.bot, self.deal, self.chat.id)

    def tick(self):
        stars._process_orders(self.bot, stars.stop_event)

    def test_core_dispatch_and_no_duplicate(self):
        async def dispatch():
            event = NewDealEvent(deal=self.deal, chat=self.chat)
            await self.bot.fulfillment.route(event)
            self.assertTrue(event._delivery_reserved)
            await self.bot.fulfillment.issue(event)
        asyncio.run(dispatch())
        asyncio.run(dispatch())
        self.assertEqual(stars.recovery("deal"), (True, True))
        self.api.side_effect = [{"id": "ord-12", "status": "processing"},
                                {"id": "ord-12", "status": "completed"}]
        self.tick()
        self.assertEqual(stars.history()[0][2], "pending")
        self.bot.sync_client.update_deal.assert_not_called()
        self.tick()
        self.tick()
        self.queue()
        self.tick()
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.api.call_args_list[0].kwargs["payload"],
                         {"telegram_username": "@buyer", "quantity": 100})
        self.assertEqual(stars.history()[0][2], "done")
        self.bot.sync_client.update_deal.assert_called_once_with("deal", DealStatus.SENT)
        self.bot.send_message.assert_called_once()

    def test_manual_send_while_queued(self):
        self.queue()
        with closing(sqlite3.connect(stars.path)) as db, db:
            db.execute("""INSERT INTO manual_stars(token,owner,username,quantity,cost,created,account,state)
                          VALUES ('token',1,'@Buyer',100,'1.5',?,'tag','done')""",
                       (datetime.now(timezone.utc).timestamp(),))
        self.tick()
        self.api.assert_not_called()
        self.assertEqual(stars.history()[0][2], "review")

    def test_auto_buy_retries_interrupted_response(self):
        self.queue()
        self.api.side_effect = type(stars)._request.__get__(stars)
        response = Mock(status_code=200, json=lambda: dict(ok=True, order=dict(id="ord-12", status="processing")))
        with patch("requests.request", side_effect=[requests.exceptions.ChunkedEncodingError(), response]) as http, \
                patch("modules.fazer_stars.service.time.sleep"):
            self.tick()
        first, retry = http.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(first.kwargs["headers"]["Idempotency-Key"], "playerok-stars-deal")
        self.assertEqual(stars.history()[0][2], "pending")

    def test_uncertain_payment(self):
        self.queue()
        self.api.side_effect = requests.Timeout()
        self.tick()
        stars.initialize()
        self.queue()
        self.tick()
        self.assertEqual(stars.history()[0][2], "review")
        self.api.assert_called_once()
        self.bot.sync_client.update_deal.assert_not_called()

    def test_migration(self):
        with closing(sqlite3.connect(stars.path)) as db, db:
            db.execute("ALTER TABLE orders DROP COLUMN item_id")
            db.execute("INSERT INTO orders(deal_id,chat_id,quantity,state,updated_at) VALUES ('old','chat',100,'queued',1)")
        stars.initialize()
        self.tick()
        self.assertEqual(stars.history()[0][2], "review")
        self.assertTrue(stars.enabled)
        self.assertTrue(stars.matches_item(self.item))
        self.api.assert_not_called()

    def test_rebind(self):
        with store.edit(stars.links) as settings:
            self.assertEqual(_rebind_in_obj(settings, "item", {"id": "next", "slug": "next"}), 1)
        self.assertFalse(stars.matches_item(self.item))
        self.assertTrue(stars.matches_item(Obj(id="next")))
        stars.initialize()
        self.assertTrue(stars.matches_item(Obj(id="next")))

    def ask(self, field=None):
        stars.bot = self.bot
        self.queue()
        if field is None:
            self.fresh.obtaining_fields = []
        else:
            self.fresh.obtaining_fields[0].value = field
        self.asked = datetime.now(timezone.utc)
        self.bot.send_message.return_value = Obj(created_at=self.asked)
        self.tick()
        self.api.assert_not_called()
        self.assertEqual(stars.history()[0][2], "waiting")
        self.assertIn("100 Telegram Stars", self.bot.send_message.call_args.args[1])

    def reply(self, text, n=1, user="buyer", chat="chat", **kw):
        msg = ChatMessage(id=str(n), text=text, user={"id": user},
                          created_at=self.asked + timedelta(seconds=n), **kw)
        asyncio.run(on_message(NewMessageEvent(message=msg, chat=Chat(id=chat))))
        self.tick()

    def test_wrong_recipient(self):
        self.ask("bad username")
        self.api.return_value = {"id": "ord-1", "status": "completed"}
        self.reply("@right_name")
        self.assertEqual(self.api.call_args.kwargs["payload"], {"telegram_username":"@right_name", "quantity":100})
        self.tick()
        self.assertEqual(stars.history()[0][2], "done")
        self.bot.sync_client.update_deal.assert_called_once_with("deal", DealStatus.SENT)
        self.reply("@right_name")
        self.api.assert_called_once()

    def test_wait_across_restart_and_second_reply(self):
        self.ask("")
        self.reply("hello")
        self.assertEqual(self.bot.send_message.call_count, 2)
        self.assertEqual(stars.history()[0][2], "waiting")
        stars.initialize()
        self.reply("hello")  # дубликат первого сообщения
        self.assertEqual(stars.history()[0][2], "waiting")
        self.api.return_value = {"id": "ord-2", "status": "processing"}
        self.reply("https://t.me/Buyer_Name/", 2)
        self.assertEqual(self.api.call_args.kwargs["payload"]["telegram_username"], "@Buyer_Name")
        self.assertEqual(stars.history()[0][2], "pending")
        self.bot.sync_client.update_deal.assert_not_called()

    def test_invalid_twice(self):
        self.ask()
        self.reply("@first @second")
        self.reply("t.me/someone/123", 2)
        self.reply("@correct", 3)
        self.assertEqual(self.bot.send_message.call_count, 2)
        self.assertEqual(stars.history()[0][2], "review")
        self.bot.log_to_tg.assert_called_once()
        self.api.assert_not_called()

    def test_ignore_unrelated_messages(self):
        self.ask()
        self.reply("@other", -1)
        self.reply("@other", user="other")
        self.reply("@other", user="seller")
        self.reply("@other", chat="other")
        self.reply("@other", deal={"id":"other"})
        self.reply("@other", is_auto_response=True)
        self.reply("@other", deleted_at=self.asked)
        self.assertEqual(stars.history()[0][2], "waiting")
        self.api.assert_not_called()

    def test_refund_while_waiting(self):
        self.ask()
        self.fresh.status = DealStatus.ROLLED_BACK
        self.reply("@correct")
        self.assertEqual(stars.history()[0][2], "review")
        self.api.assert_not_called()

    def test_ambiguous_chat(self):
        self.ask()
        self.deal.id = self.fresh.id = "second"
        self.queue()
        self.tick()
        self.assertEqual([row[2] for row in stars.history()], ["review", "review"])
        self.reply("@correct")
        self.bot.send_message.assert_called_once()
        self.api.assert_not_called()

    def test_field_link_without_dialog(self):
        self.queue()
        self.fresh.obtaining_fields[0].value = "t.me/right_name"
        self.api.return_value = {"id": "ord-3", "status": "processing"}
        self.tick()
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.api.call_args.kwargs["payload"]["telegram_username"], "@right_name")

    def test_no_dialog_after_post_failure(self):
        self.ask()
        self.api.side_effect = requests.ConnectionError()
        self.reply("@correct")
        self.reply("@correct", 2)
        self.assertEqual(stars.history()[0][2], "review")
        self.bot.send_message.assert_called_once()
        self.api.assert_called_once()

    def test_blocked(self):
        self.queue()
        self.bot.is_blacklisted_deal.return_value = True
        self.tick()
        self.api.assert_not_called()
        self.assertEqual(stars.history()[0][2], "review")

    def test_pause(self):
        self.queue()
        stars.configure("enabled", "0")
        self.tick()
        self.api.assert_not_called()
        self.assertEqual(stars.recovery("deal"), (True, False))

    def test_unrelated_lot(self):
        self.assertEqual(select(Obj(id="other", slug="other", name="100 Stars")), (None, None))
        stars.name_matching(1, True)
        self.assertTrue(stars.matches_item(Obj(id="other", slug="other", name="100 Stars")))
        stars.save_lot(dict(id="another", slug="another", name="100 Stars"), 500)
        self.deal.item = Obj(id="other", slug="other", name="100 Stars")
        self.queue()
        self.assertEqual(stars.history(), [])

    def test_old_sale(self):
        self.deal.created_at = "2020-01-01T00:00:00Z"
        self.queue()
        self.assertEqual(stars.history(), [])

    def test_changed_chat(self):
        self.queue()
        self.fresh.chat.id = "different"
        self.tick()
        self.api.assert_not_called()
        self.assertEqual(stars.history()[0][2], "review")

    def test_conflict(self):
        with patch("core.fulfillment.has_piece", return_value=True):
            selected, error = select(self.item)
        self.assertIsNone(selected)
        self.assertIn(NAME, error)

    def test_stop_restart(self):
        self.enterContext(patch.object(handlers, "_playerok_event_handlers", {EventTypes.NEW_DEAL: []}))
        with patch("modules.fazer_stars.service.run_loop") as worker:
            asyncio.run(start(self.bot))
            old = stars.stop_event
            asyncio.run(modules._disable_module(self.module))
            self.assertTrue(old.is_set())
            self.assertFalse(stars.active)
            asyncio.run(modules._enable_module(self.module))
            self.assertTrue(stars.active)
            self.assertEqual(worker.call_count, 2)
            self.assertEqual(handlers.get_playerok_event_handlers()[EventTypes.NEW_DEAL], [])
            asyncio.run(modules._disable_module(self.module))

    def test_stars_command(self):
        message = telegram.Message(message_id=5, date=0, chat={"id": 1, "type": "private"},
                                   from_user={"id": 1, "first_name": "Test", "is_bot": False}, text="/stars")
        with patch("core.access.is_signed", return_value=True), patch.object(telegram, "show", new_callable=AsyncMock) as show:
            asyncio.run(telegram.router.propagate_event("message", message, state=AsyncMock(), bot=Mock()))
            show.assert_awaited_once()
            self.assertIn("FazerCards", show.call_args.args[2])

    def test_access(self):
        with patch("core.access.is_signed", side_effect=lambda uid: uid == 1):
            for uid, chat_type, expected in [(1, "private", True), (2, "private", False), (1, "group", False)]:
                msg = telegram.Message(message_id=1, date=0, chat={"id": 1, "type": chat_type},
                                       from_user={"id": uid, "is_bot": False, "first_name": "Test"})
                self.assertEqual(telegram.allowed(msg), expected)
