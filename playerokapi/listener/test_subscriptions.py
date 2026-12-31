import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .listener import EventListener


class SubscriptionTests(unittest.TestCase):
    def setUp(self):
        self.listener = EventListener(Mock())
        self.listener.ws = Mock()
        clock = self.enterContext(patch("playerokapi.listener.listener.time"))
        self.now = 10.0
        clock.monotonic.side_effect = lambda: self.now
        clock.sleep.side_effect = lambda seconds: setattr(self, "now", self.now + seconds)

    def test_limit_releases_subscription_and_respects_pause(self):
        listener = self.listener
        listener.chat_subscriptions = {"a": "chat", "b": "other"}
        msg = json.dumps({"id": "a", "type": "error", "payload": [
            {"extensions": {"code": "TOO_MANY_REQUESTS", "retryAfterMs": 1500}}
        ]})
        listener.proccess_ws_message(msg, gen=-1)
        self.assertTrue(listener._is_chat_subscribed("chat"))
        listener.proccess_ws_message(msg)
        self.assertFalse(listener._is_chat_subscribed("chat"))
        self.assertTrue(listener._is_chat_subscribed("other"))
        listener._subscribe_chat_message_created("chat")
        listener._subscribe_chat_message_created("chat")
        listener.ws.send.assert_called_once()
        self.assertEqual(self.now, 11.5)

    def test_reconnect_paces_recent_chats(self):
        listener = self.listener
        listener.chats = [SimpleNamespace(id=n, last_message=n) for n in range(100)]
        listener._msg_timestamp = lambda n: n
        listener._subscribe_chat_updated = Mock()
        listener._subscribe_user_updated = Mock()
        listener._on_connection_ack()
        self.assertEqual(list(listener.chat_subscriptions.values()), list(range(99, 75, -1)))
        self.assertAlmostEqual(self.now, 12.3)
