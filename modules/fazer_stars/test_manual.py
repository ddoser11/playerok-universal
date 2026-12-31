import asyncio
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch
import sqlite3

import requests
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from . import manual, telegram
from .service import stars


class ManualTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(stars, path=root/"stars.db", links=str(root/"links.json"),
                                         active=True, env_key="test-key", bot=None, lots={}))
        stars.initialize()
        self.http = self.enterContext(patch("requests.request", side_effect=self.request))
        self.posts = []
        self.timeout = False
        self.funds = "10"

    def request(self, method, url, **kwargs):
        if url.endswith("/telegram/stars"):
            data = dict(kind="telegram_stars", min_amount=50, max_amount=100000, price_per_star="0.015")
        elif url.endswith("/balance"):
            data = dict(balance=self.funds, currency="USD")
        elif url.endswith("/telegram/stars/buy"):
            self.assertEqual(method, "POST")
            self.posts.append(kwargs)
            if self.timeout:
                raise requests.ReadTimeout()
            data = dict(order=dict(id="ord-55", status="processing"))
        elif url.endswith("/orders/ord-55"):
            self.assertEqual(method, "GET")
            data = dict(order=dict(id="ord-55", status="completed"))
        else:
            self.fail(url)
        return Mock(status_code=200, json=lambda: dict(ok=True, **data))

    def quote(self):
        return manual.quote(stars, 1, "buyer", 100)

    def test_confirm_and_refresh(self):
        self.assertFalse(stars.enabled)
        draft = self.quote()
        self.assertEqual(draft["cost"], "1.500")
        self.assertFalse(self.posts)
        self.assertEqual(manual.send(stars, 1, draft), ("pending", "ord-55"))
        self.assertEqual(self.posts[0]["json"], {"telegram_username":"@buyer", "quantity":100})
        self.assertTrue(self.posts[0]["headers"]["Idempotency-Key"].startswith("playerok-stars-manual-"))
        stars.initialize()
        self.assertEqual(manual.history(stars, 2), [])
        with self.assertRaises(manual.ManualError):
            manual.refresh(stars, 2, draft["token"])
        self.assertEqual(manual.refresh(stars, 1, draft["token"]), ("done", "ord-55"))
        self.assertEqual(manual.history(stars, 1)[0][3], "done")
        self.assertEqual(stars.history(), [])
        self.assertEqual(len(self.posts), 1)

    @patch("modules.fazer_stars.service.time.sleep")
    def test_connection_retry(self, sleep):
        draft = self.quote()
        self.http.reset_mock()
        self.http.side_effect = [requests.ConnectionError(), Mock(
            status_code=200, json=lambda: dict(ok=True, order=dict(id="ord-55", status="processing"))
        )]
        self.assertEqual(manual.send(stars, 1, draft), ("pending", "ord-55"))
        sleep.assert_called_once_with(1)
        first, retry = self.http.call_args_list
        self.assertEqual(first, retry)
        self.assertEqual(first.kwargs["headers"]["Idempotency-Key"], "playerok-stars-manual-" + draft["token"])

    def test_http_error_no_retry(self):
        draft = self.quote()
        self.http.reset_mock()
        self.http.side_effect = [Mock(status_code=503)]
        with self.assertRaises(manual.ManualError):
            manual.send(stars, 1, draft)
        self.http.assert_called_once()

    @patch("modules.fazer_stars.service.time.sleep")
    def test_timeout_retry_only_once_even_after_restart(self, sleep):
        draft = self.quote()
        self.timeout = True
        with self.assertRaises(manual.ManualError):
            manual.send(stars, 1, draft)
        stars.initialize()
        self.assertEqual(manual.history(stars, 1)[0][3], "unknown")
        with self.assertRaises(manual.ManualError):
            manual.send(stars, 1, draft)
        sleep.assert_called_once_with(1)
        first, retry = self.posts
        self.assertEqual(first, retry)

    def test_concurrent_clicks(self):
        draft = self.quote()
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(manual.send, stars, 1, draft) for _ in range(2)]
        self.assertEqual(sum(isinstance(r.exception(), manual.ManualError) for r in results), 1)
        self.assertEqual(len(self.posts), 1)

    def test_validation(self):
        for name, quantity in [("@bad name", 100), ("buyer", 49), ("buyer", 100001)]:
            with self.assertRaises(manual.ManualError):
                manual.quote(stars, 1, name, quantity)
        self.http.assert_not_called()
        draft = self.quote()
        for bad in [dict(draft, owner=2), dict(draft, created=0), dict(draft, account="other")]:
            with self.assertRaises(manual.ManualError):
                manual.send(stars, 1, bad)
        self.funds = "1"
        with self.assertRaises(manual.ManualError):
            self.quote()
        self.assertFalse(self.posts)

    def test_auto_pending(self):
        draft = self.quote()
        with closing(sqlite3.connect(stars.path)) as db, db:
            db.execute("""INSERT INTO orders(deal_id,chat_id,quantity,state,updated_at,username)
                          VALUES ('deal','chat',100,'pending',0,'@BUYER')""")
        with self.assertRaises(manual.ManualError):
            manual.send(stars, 1, draft)
        self.assertFalse(self.posts)

    def test_ui_cancel_and_pay(self):
        async def run():
            state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))
            msg = Obj(text="@buyer 100", from_user=Obj(id=1))
            async def click(action):
                cb = Obj(from_user=msg.from_user, data="stars:" + action, answer=AsyncMock())
                await telegram.navigate(cb, state)
            with patch.object(telegram, "show") as show:
                await click("manual")
                await telegram.manual_input(msg, state)
                self.assertIn("1.500 USD", show.call_args.args[2])
                token = (await state.get_data())["stars_draft"]["token"]
                await click("home")
                await click("pay:" + token)
                self.assertFalse(self.posts)
                await click("manual")
                await telegram.manual_input(msg, state)
                token = (await state.get_data())["stars_draft"]["token"]
                await click("pay:" + token)
                self.assertIn("ord-55", show.call_args.args[2])
                await click("pay:" + token)
                self.assertEqual(len(self.posts), 1)
        asyncio.run(run())
