import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import requests
from aiogram.types import Message

from core import deals, modules
from core.fazer_api import Rejected, Review
from core.fulfillment import Fulfillment
from playerokapi.dispatcher.events import NewDealEvent, NewMessageEvent
from playerokapi.models import ChatMessage, Deal
from playerokapi.models.enums import DealStatus
from . import on_message
from .provider import DIAMONDS, RU, Provider, plan
from .service import NAME, USER_ID, ZONE_ID, mlbb, recipient
from .telegram import panel


def catalog():
    offers = [dict(offer_id=f"{n}_diamonds", name=f"{n} Diamonds", price_usd="1.00") for n in DIAMONDS]
    offers.append(dict(offer_id="weekly_pass", name="Weekly Pass", price_usd="1.87"))
    return dict(ok=True, category_id="mobile_legends_ru", offers=offers,
                fields=[dict(key=k, type="text") for k in ("server_id", "player_id")])


class MlbbTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime.now(timezone.utc)
        self.bot = Mock(account_id="seller", stop_event=Event())
        self.bot.is_blacklisted_deal.return_value = False
        self.bot.fulfillment = Fulfillment(self.bot)
        self.bot.call = lambda coro: coro
        self.bot.send_message.return_value = Obj(created_at=self.now)
        self.enterContext(patch.multiple(mlbb, path=root/"queue.db", settings=str(root/"config.json"),
                                         active=True, bot=self.bot, stop=Event()))
        self.enterContext(patch.object(next(f for f in deals.SYSTEM_DATA if f.name == "deals"),
                                       "path", str(root/"deals.json")))
        module = modules._import_module_object(NAME)
        module.enabled = True
        self.enterContext(patch.object(modules, "loaded_modules", [module]))
        self.enterContext(patch("core.fulfillment.has_piece", return_value=False))
        self.enterContext(patch.dict("os.environ", {"FAZER_API_KEY": "test-key"}))
        self.http = self.enterContext(patch("requests.request", side_effect=self.request))
        self.posts = []
        self.data = catalog()
        self.pending = False
        self.timeout = False
        self.item = dict(id="item", name="55 Diamonds", slug="mlbb-ru")
        self.deal = Deal.model_validate(dict(
            id="deal", status="PAID", direction="OUT", user={"id": "buyer"}, chat={"id": "chat"},
            item=dict(self.item, typename="MyItem"), createdAt=self.now, hasProblem=False,
            obtainingFields=[dict(id=ZONE_ID, value="0123"), dict(id=USER_ID, value="1234567890")]))
        self.bot.client.get_item = AsyncMock(return_value=self.deal.item)
        self.bot.sync_client.get_deal.return_value = self.deal
        self.bot.sync_client.update_deal.return_value = Obj(status=DealStatus.SENT)
        mlbb.initialize()
        self.assertFalse(mlbb.config()["enabled"])
        with mlbb.edit() as cfg:
            cfg.update(enabled=True, catalog=Provider().catalog_config(),
                       items=[dict(self.item, diamonds=55, since=0)])

    def request(self, method, url, **kwargs):
        if url.endswith("/topups/offers"):
            self.assertEqual(kwargs["params"], {"category_id": "mobile_legends_ru"})
            data = self.data
        elif url.endswith("/balance"):
            data = dict(ok=True, currency="USD", balance="100")
        elif url.endswith("/topups/order") and method == "POST":
            self.posts.append((kwargs["json"], kwargs["headers"]["Idempotency-Key"]))
            if self.timeout:
                raise requests.ReadTimeout()
            data = dict(ok=True, order=dict(id="ord-55", status="processing" if self.pending else "completed"))
        elif url.endswith("/orders/ord-55"):
            data = dict(ok=True, order=dict(id="ord-55", status="completed"))
        else:
            self.fail(url)
        return Mock(status_code=200, json=lambda: data)

    def start(self):
        async def route():
            event = NewDealEvent(deal=self.deal, chat=self.deal.chat)
            await self.bot.fulfillment.route(event)
            self.assertTrue(event._delivery_reserved)
            await self.bot.fulfillment.issue(event)
        asyncio.run(route())
        self.tick()

    def tick(self):
        mlbb.tick(mlbb.stop)

    def reply(self, text, n=1, buyer="buyer"):
        msg = ChatMessage(id=str(n), text=text, user={"id": buyer},
                          created_at=self.now + timedelta(seconds=n))
        asyncio.run(on_message(NewMessageEvent(message=msg, chat=self.deal.chat)))
        self.tick()

    def test_only_exact_ru_diamonds(self):
        offers = mlbb.config()["catalog"]["offers"]
        self.assertEqual(list(offers), "35 55 165 275 565 1155 1765 2975 6000".split())
        for size in DIAMONDS:
            self.assertEqual(plan(size, offers), [size])
        with self.assertRaises(Review):
            plan(110, offers)
        self.data["category_id"] = "mobile_legends_global"
        with self.assertRaises(Review):
            Provider().catalog_config()
        self.start()
        self.assertFalse(self.posts)
        self.assertIn("вручную", panel.details("deal"))

    def test_tampered_config_never_pays(self):
        config = mlbb.config()["catalog"]
        api = Provider()
        for bad in [dict(config, category="mobile_legends"), dict(config, offers={"55": {"offer_id":"weekly_pass"}})]:
            with self.assertRaises(Review):
                api.buy(bad, "12345678 1234", 55, "idem")
        self.assertFalse(self.posts)

    def test_fields_changed(self):
        self.data["fields"][0]["key"] = "zone_id"
        self.start()
        self.assertFalse(self.posts)
        self.assertIn("вручную", panel.details("deal"))

    def test_paid_once_and_sent_after_completion(self):
        self.pending = True
        self.start()
        self.bot.sync_client.update_deal.assert_not_called()
        self.start()
        self.tick()
        self.assertEqual(self.posts, [({"category_id": "mobile_legends_ru", "offer_id": "55_diamonds",
                                       "fields": {"player_id": "1234567890", "server_id": "0123"}},
                                      "playerok-mlbb-deal-1")])
        self.bot.sync_client.update_deal.assert_called_once_with("deal", DealStatus.SENT)
        self.assertIn("55", self.bot.send_message.call_args.args[1])

    def test_missing_zone_chat(self):
        self.deal.obtaining_fields.pop(0)
        self.start()
        self.reply("11111111 1234", buyer="other")
        self.reply("bad", 2)
        self.assertFalse(self.posts)
        self.reply("12345678 12345", 3)
        self.assertEqual(self.posts[0][0]["fields"], dict(player_id="12345678", server_id="12345"))

    def test_duplicate_fields_and_two_bad_replies(self):
        self.deal.obtaining_fields.append(self.deal.obtaining_fields[1])
        self.assertIsNone(recipient(self.deal.obtaining_fields))
        self.start()
        self.reply("12345678")
        self.reply("12345678 123", 2)
        self.reply("12345678 1234", 3)
        self.assertIn("вручную", panel.details("deal"))
        self.assertFalse(self.posts)
        self.assertEqual(self.bot.send_message.call_count, 2)

    def test_timeout_keeps_pair_and_key(self):
        self.timeout = True
        self.start()
        self.timeout = False
        mlbb.initialize()
        self.deal.obtaining_fields[0].value = "9999"
        with mlbb.db() as db:
            db.execute("UPDATE parts SET due=0")
            db.execute("UPDATE jobs SET due=0")
        self.tick()
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.posts[0], self.posts[1])

    def test_telegram(self):
        msg = Message(message_id=7, date=0, chat={"id": 1, "type": "private"},
                      from_user={"id": 1, "first_name": "Test", "is_bot": False}, text="/mlbb")
        with patch("core.access.is_signed", return_value=True), patch.object(panel, "show") as show:
            asyncio.run(panel.router.propagate_event("message", msg, state=AsyncMock(), bot=Mock()))
            self.assertIn("Mobile Legends RU", show.call_args.args[2])

    def test_setup_in_telegram(self):
        from aiogram.fsm.context import FSMContext
        from aiogram.fsm.storage.base import StorageKey
        from aiogram.fsm.storage.memory import MemoryStorage

        async def setup():
            state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))

            async def click(action):
                token = (await state.get_data())["mlbb_token"]
                await panel.navigate(Obj(data=f"mlbb:{token}:{action}"), state)

            with mlbb.edit() as cfg:
                cfg.update(enabled=False, items=[], catalog={})
            with patch("core.fazer_panel.throw_float_message", new_callable=AsyncMock), \
                 patch("core.fazer_panel.resolve_item_lines", return_value=([self.item], [])):
                await panel.home(Obj(), state)
                await click("catalog")
                await click("save_catalog")
                await click("add")
                await panel.add_lot(Obj(text="https://playerok.com/products/mlbb-ru 55"), state)
                await click("save_lot")
                await click("toggle")
                self.assertTrue(mlbb.config()["enabled"])
                self.assertEqual(mlbb.config()["items"][0]["diamonds"], 55)
                await click("lots")
                await click("remove:0")
                self.assertFalse(mlbb.config()["items"])
                self.assertFalse(self.posts)

        asyncio.run(setup())

    def test_reject_wrong_server(self):
        self.http.side_effect = None
        self.http.return_value = Mock(status_code=422, json=lambda: dict(ok=False, code="INVALID_SERVER_ID"))
        with self.assertRaises(Rejected):
            Provider().buy(mlbb.config()["catalog"], "12345678 1234", 55, "idem")

    def test_no_access_from_group(self):
        msg = Message(message_id=7, date=0, chat={"id": -1, "type": "group"},
                      from_user={"id": 1, "first_name": "Test", "is_bot": False}, text="/mlbb")
        with patch("core.access.is_signed", return_value=True), patch.object(panel, "show") as show:
            asyncio.run(panel.router.propagate_event("message", msg, state=AsyncMock(), bot=Mock()))
            show.assert_not_called()
