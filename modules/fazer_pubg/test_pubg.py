import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import requests
from aiogram.types import Message

from core import deals, modules
from core.fulfillment import Fulfillment
from playerokapi.dispatcher.events import NewMessageEvent
from playerokapi.models import ChatMessage, Chat, Deal
from playerokapi.models.enums import DealStatus

from . import on_message
from .telegram import panel as telegram
from .provider import AUTO, Provider, Rejected, Retry, split_uc
from .service import CORRECTION, NAME, PROMPT, pubg


class PubgTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        bot = self.bot = Mock(stop_event=Event())
        bot.account_id = "seller"
        bot.is_blacklisted_deal.return_value = False
        bot.fulfillment = Fulfillment(bot)
        self.enterContext(patch.multiple(pubg, path=root / "jobs.db", settings=str(root / "config.json"),
                                         active=True, bot=bot, stop=Event()))
        self.enterContext(patch.object(next(f for f in deals.SYSTEM_DATA if f.name == "deals"),
                                       "path", str(root / "deals.json")))
        module = modules._import_module_object(NAME)
        module.enabled = True
        self.enterContext(patch.object(modules, "loaded_modules", [module]))
        self.enterContext(patch("core.fulfillment.has_piece", return_value=False))
        self.enterContext(patch.dict("os.environ", {"PUBG_PLAYEROK_FIELD_ID": ""}))
        self.api = self.enterContext(patch("modules.fazer_pubg.service.Provider")).return_value
        self.api.account_tag = "test-account"
        self.api.buy.side_effect = lambda cfg, uid, size, idem: {"id": idem, "status": "completed"}
        pubg.initialize()
        self.now = datetime.now(timezone.utc)
        self.item = dict(id="item", slug="pubg", name="180 UC")
        with pubg.edit() as cfg:
            cfg.update(enabled=True, items=[dict(self.item, uc=180, since=0)],
                       catalog={"category": AUTO, "offers": {str(n): {"name": f"{n} UC", "offer_id": f"{n}_uc"}
                                                               for n in (60, 325)}})
        self.deal = Deal.model_validate(dict(
            id="deal", status="PAID", direction="OUT", hasProblem=False, user={"id": "buyer"},
            item=dict(self.item, typename="MyItem"), chat={"id": "chat"}, createdAt=self.now,
            obtainingFields=[{"id": "1ee447d5-4362-6760-9bfb-8e2ccfee79e0", "label": "Игровой ID", "value": ""}]))
        bot.client.get_item = AsyncMock(return_value=self.deal.item)
        bot.call = lambda coro: coro
        bot.sync_client.get_deal.return_value = self.deal
        bot.sync_client.update_deal.return_value = Obj(status=DealStatus.SENT)
        bot.send_message.return_value = Obj(created_at=self.now)
        self.event = Obj(deal=self.deal, chat=self.deal.chat)

    def job(self):
        with pubg.db() as db:
            return db.execute("SELECT * FROM jobs WHERE id='deal'").fetchone()

    def tick(self):
        pubg.tick(pubg.stop)

    def begin(self, value=""):
        self.deal.obtaining_fields[0].value = value
        pubg.enqueue(self.bot, self.event)
        self.tick()

    def reply(self, text, n=1, user="buyer", chat="chat", before=False, **kwargs):
        msg = ChatMessage(id=str(n), text=text, user={"id": user},
                          created_at=self.now + timedelta(seconds=-1 if before else n), **kwargs)
        asyncio.run(on_message(NewMessageEvent(message=msg, chat=Chat(id=chat))))
        self.tick()

    def test_two_bad_then_ignore_forever(self):
        self.begin()
        self.reply("привет")
        self.reply("привет")
        self.assertEqual(self.job()["attempts"], 1)
        pubg.initialize()
        self.reply("ошибка", 2)
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual(self.job()["attempts"], 2)
        pubg.initialize()
        self.reply("5123456789", 3)
        self.begin("5123456789")
        self.assertEqual([c.args[1] for c in self.bot.send_message.call_args_list], [PROMPT, PROMPT])
        self.api.buy.assert_not_called()
        self.bot.sync_client.update_deal.assert_not_called()
        self.bot.log_to_tg.assert_called_once()

    def test_same_label_wrong_field_requests_chat(self):
        self.deal.obtaining_fields[0].id = "other"
        self.begin("5123456789")
        self.assertEqual(self.job()["state"], "waiting")
        self.bot.send_message.assert_called_once_with("chat", PROMPT, max_attempts=1)
        self.api.buy.assert_not_called()

    def test_exact_field_over_similar_label(self):
        field = self.deal.obtaining_fields[0]
        self.deal.obtaining_fields.append(field.model_copy(update={"id": "other", "value": "9999999999"}))
        field.label = "Player number"
        self.begin("5123456789")
        self.assertEqual(self.api.buy.call_args.args[1], "5123456789")
        self.bot.send_message.assert_not_called()

    def test_second_valid(self):
        self.begin("ошибка")
        self.reply(None, 1)
        self.reply("ID: 5123456789", 2)
        self.tick()
        self.assertEqual(self.job()["state"], "done")
        self.assertEqual(self.api.buy.call_count, 3)
        self.assertEqual(self.api.buy.call_args.args[1], "5123456789")

    def test_concurrent_parts(self):
        barrier = Barrier(3, timeout=3)

        def buy(config, uid, size, idem):
            barrier.wait()
            return {"id": idem, "status": "processing" if idem.endswith("-1") else "completed"}

        self.api.buy.side_effect = buy
        self.begin("5123456789")
        self.assertEqual([p["state"] for p in pubg.parts("deal")], ["pending", "done", "done"])
        self.assertEqual(len({c.args[-1] for c in self.api.buy.call_args_list}), 3)
        self.bot.send_message.assert_not_called()
        self.bot.sync_client.update_deal.assert_not_called()
        self.api.status.return_value = {"id": "playerok-pubg-deal-1", "status": "completed"}
        pubg.initialize()
        self.tick()
        self.begin("5123456789")
        self.assertEqual(self.api.buy.call_count, 3)
        self.bot.sync_client.update_deal.assert_called_once_with("deal", DealStatus.SENT)

        self.bot.send_message.assert_called_once_with(
            "chat", pubg.default_message.replace("{quantity}", "180"), max_attempts=1)

    def test_custom_message(self):
        state = AsyncMock()
        with patch.object(telegram, "show", new_callable=AsyncMock):
            asyncio.run(telegram.set_message(Obj(text="Готово!\n{quantity} UC ❤️"), state))
        pubg.initialize()
        self.begin("5123456789")
        self.tick()
        self.tick()
        self.bot.send_message.assert_called_once_with("chat", "Готово!\n180 UC ❤️", max_attempts=1)

    def test_message_editor(self):
        state = AsyncMock()
        state.get_data.return_value = {"pubg_token": "test"}
        with patch.object(telegram, "show", new_callable=AsyncMock) as show:
            asyncio.run(telegram.set_message(Obj(text="<текст> & {quantity}"), state))
            asyncio.run(telegram.navigate(Obj(data="pubg:test:message"), state))
            self.assertIn("&lt;текст&gt; &amp; {quantity}", show.call_args.args[2])
            asyncio.run(telegram.set_message(Obj(text="x" * 1001), state))
            self.assertEqual(pubg.config()["message"], "<текст> & {quantity}")
            asyncio.run(telegram.navigate(Obj(data="pubg:test:reset_message"), state))
            self.assertNotIn("message", pubg.config())
            self.assertTrue(pubg.config()["enabled"])

    def test_ignore_unrelated(self):
        self.begin()
        self.reply("123", user="other")
        self.reply("123", user="seller")
        self.reply("123", chat="other")
        self.reply("123", before=True)
        self.reply("123", deleted_at=self.now)
        self.assertEqual(self.job()["state"], "waiting")
        self.api.buy.assert_not_called()
        self.bot.send_message.assert_called_once()

    def test_retry_not_attempt(self):
        self.api.prepare.side_effect = Retry(100)
        self.begin()
        self.reply("5123456789")
        self.assertEqual(self.job()["attempts"], 0)
        self.assertEqual(self.job()["state"], "reply")
        self.assertGreater(self.job()["due"], self.now.timestamp())
        self.bot.send_message.assert_called_once()

    def due_now(self):
        with pubg.db() as db:
            db.execute("UPDATE jobs SET due=0")
            db.execute("UPDATE parts SET due=0")

    def test_only_lost_part_replayed_after_restart(self):
        calls = []

        def lost(cfg, uid, size, idem):
            if idem.endswith("-2"):
                calls.append((cfg, uid, size, idem))
                if len(calls) == 1:
                    raise requests.ReadTimeout()
            return {"id": idem, "status": "completed"}

        self.api.buy.side_effect = lost
        self.begin("5123456789")
        pubg.initialize()
        self.tick()
        self.assertEqual(self.api.buy.call_count, 3)
        self.assertEqual([p["state"] for p in pubg.parts("deal")], ["done", "retry", "done"])
        report = telegram.details("deal")
        self.assertIn("120/180 UC", report)
        self.assertIn("№2 · 60 UC · ожидает повтора", report)
        self.assertIn("ReadTimeout", report)
        self.assertNotIn("5123456789", report)
        self.due_now()
        self.tick()
        self.assertEqual(self.job()["state"], "done")
        self.assertEqual(self.api.buy.call_count, 4)
        self.assertEqual(calls[0], calls[1])
        self.bot.sync_client.update_deal.assert_called_once()

    def test_lost_payment_response(self):
        self.api.buy.side_effect = requests.Timeout()
        self.begin("5123456789")
        for _ in range(5):
            self.due_now()
            self.tick()
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual(self.api.buy.call_count, 15)
        self.assertIn("Timeout", self.job()["reason"])
        self.bot.sync_client.update_deal.assert_not_called()

    def test_refund_blocks_replay(self):
        self.api.buy.side_effect = requests.ReadTimeout()
        self.begin("5123456789")
        self.deal.status = DealStatus.ROLLED_BACK
        self.due_now()
        self.tick()
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual(self.api.buy.call_count, 3)

    def test_different_api_key(self):
        self.api.buy.side_effect = requests.ReadTimeout()
        self.begin("5123456789")
        self.api.account_tag = "changed"
        self.due_now()
        self.tick()
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual(self.api.buy.call_count, 3)

    def test_expired_replay(self):
        self.api.buy.side_effect = requests.Timeout()
        self.begin("5123456789")
        with pubg.db() as db:
            db.execute("UPDATE parts SET started=0, due=0")
        self.tick()
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual(self.api.buy.call_count, 3)

    def test_poll_timeout_does_not_repeat_purchase_or_block_other_parts(self):
        self.api.buy.side_effect = lambda cfg, uid, size, idem: {"id": idem, "status": "processing"}
        self.api.status.side_effect = [requests.ReadTimeout(),
                                       {"id": "playerok-pubg-deal-2", "status": "completed"},
                                       {"id": "playerok-pubg-deal-3", "status": "completed"},
                                       {"id": "playerok-pubg-deal-1", "status": "completed"}]
        self.begin("5123456789")
        self.tick()
        self.assertEqual([p["state"] for p in pubg.parts("deal")], ["pending", "done", "done"])
        self.due_now()
        self.tick()
        self.assertEqual(self.api.buy.call_count, 3)
        self.assertEqual(self.job()["state"], "done")

    def test_http_diagnostics(self):
        with patch("modules.fazer_pubg.provider.key", return_value="secret-token"), patch("requests.request") as request:
            api = Provider("deal")
            request.return_value.status_code = 429
            request.return_value.headers = {"Retry-After": "75"}
            request.return_value.json.return_value = {"code": "RATE_LIMIT", "error": "secret-token"}
            with self.assertLogs("universal.fazer_pubg") as messages, self.assertRaises(Retry) as retry:
                api.request("topups/order", payload={"offer_id": "60_uc", "fields": {"player_id": "5123456789"}},
                            idem="playerok-pubg-deal-2")
            self.assertEqual(retry.exception.seconds, 75)
            logs = " ".join(messages.output)
            for detail in ("POST /topups/order", "HTTP 429", "RATE_LIMIT", "60_uc"):
                self.assertIn(detail, logs)
            self.assertNotIn("secret-token", logs)
            self.assertNotIn("5123456789", logs)

    def test_refund(self):
        self.begin()
        self.deal.status = DealStatus.ROLLED_BACK
        self.reply("5123456789")
        self.assertEqual(self.job()["state"], "manual")
        self.api.buy.assert_not_called()

    def test_dispatch(self):
        async def route():
            await self.bot.fulfillment.route(self.event)
            self.assertTrue(self.event._delivery_reserved)
            await self.bot.fulfillment.issue(self.event)
        asyncio.run(route())
        self.assertTrue(pubg.recovery("deal")[0])

    def test_item_timeout_keeps_bound_delivery_reserved(self):
        self.bot.client.get_item.side_effect = TimeoutError()
        asyncio.run(self.bot.fulfillment.route(self.event))
        self.assertTrue(self.event._delivery_reserved)
        self.assertIsNone(self.job())
        self.api.buy.assert_not_called()

    def test_missing_item_defers_auto_confirmation(self):
        self.deal.item = None
        asyncio.run(self.bot.fulfillment.route(self.event))
        self.assertTrue(self.event._confirm_later)
        self.assertIsNone(self.job())

    def test_unrelated_item_keeps_normal_delivery(self):
        self.deal.item.id = self.deal.item.slug = "other"
        self.deal.item.name = "Other product"
        asyncio.run(self.bot.fulfillment.route(self.event))
        self.assertFalse(getattr(self.event, "_delivery_reserved", False))
        self.assertIsNone(self.event._fulfillment)

    def test_command(self):
        message = Message(message_id=5, date=0, chat={"id": 1, "type": "private"},
                          from_user={"id": 1, "first_name": "Test", "is_bot": False}, text="/pubg")
        with patch("core.access.is_signed", return_value=True), patch.object(telegram, "show", new_callable=AsyncMock) as show:
            asyncio.run(telegram.router.propagate_event("message", message, state=AsyncMock(), bot=Mock()))
            show.assert_awaited_once()

    def test_exact(self):
        self.assertEqual(split_uc(120), [60, 60])
        self.assertEqual(split_uc(180), [60, 60, 60])
        self.assertEqual(split_uc(385), [325, 60])
        with self.assertRaises(ValueError):
            split_uc(100)

    def test_provider(self):
        with patch("modules.fazer_pubg.provider.key", return_value="test"), patch("requests.request") as request:
            api = Provider()
            request.return_value.status_code = 400
            cfg = dict(category=AUTO, order_key="uid",
                       offers={"325": {"offer_id": "big"}})
            request.return_value.json.return_value = {"ok": False, "error": "Invalid player_id"}
            with self.assertRaises(Rejected):
                api.buy(cfg, "123", 325, "wrong")
            request.return_value.status_code = 200
            request.return_value.json.return_value = {"ok": True, "order": {"id": "order"}}
            api.buy(cfg, "123", 325, "unique")
            self.assertEqual(request.call_args.kwargs["headers"]["Idempotency-Key"], "unique")
            self.assertEqual(request.call_args.kwargs["json"], dict(category_id="pubg_mobile_auto", offer_id="big", fields={"uid": "123"}))

    def test_removed_while_waiting(self):
        self.begin()
        with pubg.edit() as cfg:
            cfg["items"] = []
        self.reply("5123456789")
        self.api.buy.assert_not_called()
        self.assertEqual(self.job()["state"], "manual")

    def test_correct_after_rejection(self):
        def buy(cfg, uid, size, idem):
            if uid == "1111111111":
                raise Rejected()
            return {"id": idem, "status": "completed"}

        self.api.buy.side_effect = buy
        self.begin("1111111111")
        self.tick()
        self.bot.send_message.assert_called_once_with("chat", CORRECTION, max_attempts=1)
        self.assertEqual(self.job()["attempts"], 1)
        pubg.initialize()
        self.reply("2222222222")
        self.tick()
        self.assertEqual(self.job()["state"], "done")
        self.assertEqual(len({c.args[-1] for c in self.api.buy.call_args_list}), 6)
        self.bot.sync_client.update_deal.assert_called_once_with("deal", DealStatus.SENT)

    def test_repeated_rejection_after_poll(self):
        self.api.buy.side_effect = lambda cfg, uid, size, idem: {"id": idem, "status": "processing"}
        self.api.status.side_effect = lambda remote: {"id": remote, "status": "refunded"}
        self.begin("1111111111")
        self.tick()
        self.reply("2222222222")
        pubg.initialize()
        self.tick()
        self.reply("3333333333", 2)
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual(self.api.buy.call_count, 6)
        self.bot.send_message.assert_called_once_with("chat", CORRECTION, max_attempts=1)
        self.bot.sync_client.update_deal.assert_not_called()

    def test_missing_then_rejected_then_bad_text(self):
        self.api.buy.side_effect = Rejected()
        self.begin()
        self.reply("1111111111")
        self.tick()
        self.reply("опечатка", 2)
        self.assertEqual(self.job()["state"], "manual")
        self.assertEqual([c.args[1] for c in self.bot.send_message.call_args_list], [PROMPT, CORRECTION])
        self.assertEqual(self.api.buy.call_count, 3)

    def test_multiple_jobs_in_chat(self):
        self.begin()
        self.deal.id = "second"
        self.begin()
        self.reply("5123456789")
        self.api.buy.assert_not_called()
        with pubg.db() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE state='manual'").fetchone()[0], 2)

    def test_split_failure(self):
        self.api.buy.side_effect = lambda cfg, uid, size, idem: {
            "id": idem, "status": "refund" if idem.endswith("-1") else "completed"}
        self.begin("5123456789")
        self.tick()
        self.assertEqual(self.job()["state"], "manual")
        self.assertIn("120/180", self.job()["reason"])
        self.bot.sync_client.update_deal.assert_not_called()

    def test_price_check(self):
        with patch("modules.fazer_pubg.provider.key", return_value="test"):
            api = Provider()
        cfg = {"category": AUTO, "order_key": "player_id", "offers": {"60": {"offer_id": "60_uc", "name": "60 UC"}}}
        api.request = Mock(side_effect=[
            dict(category_id=AUTO, name="PUBG", fields=[{"key": "player_id"}],
                 offers=[dict(offer_id="60_uc", name="60 UC", price_usd="0.85"), dict(offer_id="325_uc", name="325 UC", price_usd="4")]),
            dict(currency="USD", balance="2.54")])
        from .provider import Review
        with self.assertRaises(Review):
            api.prepare(cfg, [60, 60, 60])

    def test_reserve_blocked(self):
        from .provider import Review
        with patch("modules.fazer_pubg.provider.key", return_value="test"):
            api = Provider()
        api.request = Mock()
        cfg = {"category": "pubg_mobile_reserve"}
        with self.assertRaises(Review):
            api.check_setup(cfg)
        with self.assertRaises(Review):
            api.buy(cfg, "123", 60, "test")
        api.request.assert_not_called()

    def test_old_reserve_job(self):
        with pubg.edit() as cfg:
            cfg["catalog"]["category"] = "pubg_mobile_reserve"
        pubg.enqueue(self.bot, self.event)
        pubg.initialize()
        self.assertFalse(pubg.config()["enabled"])
        self.tick()
        self.assertEqual(self.job()["state"], "manual")
        self.api.buy.assert_not_called()

    def test_setup_without_validation(self):
        with patch("modules.fazer_pubg.provider.key", return_value="test"):
            api = Provider()
        offers = {n: dict(name=n+" UC", offer_id=n+"_uc", price_usd="1") for n in ("60", "325")}
        api.request = Mock(side_effect=[
            dict(category_id=AUTO, name="PUBG Mobile", fields=[{"key": "player_id"}],
                 offers=list(offers.values())), dict(currency="USD", balance="10")])
        api.check_setup(dict(category=AUTO, offers=offers, order_key="player_id"))
        self.assertEqual([c.args[0] for c in api.request.call_args_list], ["topups/offers", "balance"])

    def test_auto_excludes_wow_coins(self):
        from .provider import AUTO, Review, uc_packages
        catalog = dict(category_id=AUTO, fields=[dict(key="player_id", type="text")],
                       offers=[dict(offer_id=f"{n}_{unit.lower().replace(' ', '_')}", name=f"{n} {unit}")
                               for unit in ("WOW Coins", "UC") for n in (60, 325)])
        self.assertEqual([o["offer_id"] for o in uc_packages(catalog).values()], ["60_uc", "325_uc"])
        catalog["offers"][-1]["name"] = "325 WOW Coins"
        with self.assertRaises(Review):
            uc_packages(catalog)

    def test_large_uc_packages(self):
        from .provider import uc_packages
        sizes = (60, 325, 660, 1800, 3850, 8100)
        catalog = dict(category_id=AUTO, fields=[dict(key="player_id")],
                       offers=[dict(offer_id=f"{n}_uc", name=f"{n} UC") for n in sizes])
        packages = uc_packages(catalog)
        for n in sizes:
            self.assertEqual(split_uc(n, packages), [n])
        self.assertEqual(split_uc(16200), [8100, 8100])
        self.assertEqual(split_uc(8760), [8100, 660])
        self.assertEqual(split_uc(975), [325, 325, 325])
        self.assertEqual(split_uc(660, {"60": {}, "325": {}}), [60] * 11)

    def test_8100_single_purchase(self):
        with pubg.edit() as cfg:
            cfg["items"][0]["uc"] = 8100
            cfg["catalog"]["offers"]["8100"] = {"offer_id": "8100_uc"}
        self.begin("5123456789")
        self.tick()
        self.api.buy.assert_called_once()
        self.assertEqual(self.api.buy.call_args.args[2], 8100)
        self.assertEqual(self.job()["state"], "done")

    def test_legacy_parts_not_replayed(self):
        self.begin("5123456789")
        with pubg.db() as db:
            db.execute("DROP TABLE parts")
            db.execute("""CREATE TABLE parts(job TEXT, idx INTEGER, size INTEGER, state TEXT,
                          remote TEXT UNIQUE, PRIMARY KEY(job, idx))""")
            db.execute("INSERT INTO parts VALUES ('deal',1,60,'done','ord-1')")
            db.execute("INSERT INTO parts VALUES ('deal',2,60,'review',NULL)")
            db.execute("INSERT INTO parts VALUES ('deal',3,60,'sending',NULL)")
        pubg.initialize()
        self.api.buy.reset_mock()
        self.tick()
        self.api.buy.assert_not_called()
        self.assertEqual(self.job()["state"], "manual")
        self.assertIn("ord-1", telegram.details("deal"))

    def test_ucstatus_telegram(self):
        self.begin("5123456789")
        msg = Message(message_id=7, date=0, chat={"id": 1, "type": "private"},
                      from_user={"id": 1, "first_name": "Test", "is_bot": False},
                      text="/ucstatus https://playerok.com/deal/deal")
        with patch("core.access.is_signed", return_value=True), patch.object(Message, "answer", new_callable=AsyncMock) as answer:
            asyncio.run(telegram.router.propagate_event("message", msg, state=AsyncMock(), bot=Mock()))
            answer.assert_awaited_once()
            self.assertIn("180/180 UC", answer.call_args.args[0])
