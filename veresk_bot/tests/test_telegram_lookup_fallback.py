"""Поиск получателя в Telegram и фолбэк на MAX, когда его там нет."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TMP = tempfile.mkdtemp(prefix="veresk-lookup-")
os.environ.update(
    BOT_TOKEN="123456789:AAE_test_token",
    POSIFLORA_USERNAME="user",
    POSIFLORA_PASSWORD="pass",
    POSIFLORA_STORE_ID="1",
    DATABASE_PATH=str(Path(_TMP) / "veresk.db"),
)


from tests import _telethon_stub  # noqa: E402

_telethon_stub.install()

from senders import dispatcher  # noqa: E402
from senders.base import SendResult  # noqa: E402
from senders.telegram_userbot import (  # noqa: E402
    IMPORT_LIMIT_ERROR,
    USER_NOT_FOUND_ERROR,
    _resolve_telegram_user,
    bulk_resolve_phones,
)


def _client(*, entity=None, imported=None, retry=None):
    async def call(_req):
        return SimpleNamespace(users=imported or [], retry_contacts=retry or [])

    client = AsyncMock(side_effect=call)
    if entity is None:
        client.get_entity = AsyncMock(side_effect=ValueError("no entity"))
    else:
        client.get_entity = AsyncMock(return_value=entity)
    return client


def run(coro):
    return asyncio.run(coro)


class ResolveUserTests(unittest.TestCase):
    def test_import_returns_user(self):
        user = SimpleNamespace(id=7)
        got, why = run(
            _resolve_telegram_user(
                _client(imported=[user]), phone_norm="+79990000000", name="Анна", tg_user_id=5
            )
        )
        self.assertIs(got, user)
        self.assertEqual(why, "")

    def test_already_in_contacts_found_by_phone(self):
        user = SimpleNamespace(id=9)
        client = _client()
        client.get_entity = AsyncMock(side_effect=[ValueError("id"), user])
        got, _ = run(
            _resolve_telegram_user(client, phone_norm="+79990000000", name="", tg_user_id=5)
        )
        self.assertIs(got, user)

    def test_not_registered(self):
        got, why = run(
            _resolve_telegram_user(
                _client(), phone_norm="+79990000000", name="Анна", tg_user_id=None
            )
        )
        self.assertIsNone(got)
        self.assertEqual(why, USER_NOT_FOUND_ERROR)

    def test_import_limit_is_reported_separately(self):
        got, why = run(
            _resolve_telegram_user(
                _client(retry=[0]), phone_norm="+79990000000", name="Анна", tg_user_id=None
            )
        )
        self.assertIsNone(got)
        self.assertEqual(why, IMPORT_LIMIT_ERROR)

    def test_no_phone_no_id_match(self):
        got, why = run(
            _resolve_telegram_user(_client(), phone_norm="", name="", tg_user_id=5)
        )
        self.assertIsNone(got)
        self.assertEqual(why, USER_NOT_FOUND_ERROR)


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.absent = AsyncMock()
        self.picks = []

        async def pick(kind="tg_userbot", exclude_ids=None):
            self.picks.append(set(exclude_ids or ()))
            for acc_id in (1, 2, 3, 4):
                if acc_id not in (exclude_ids or ()):
                    return {"id": acc_id}
            return None

        self._pick = pick

    def _send(self, tg_result, max_result):
        sender = SimpleNamespace(send=AsyncMock(return_value=tg_result))
        calls = []

        async def fake_max(*a, **kw):
            calls.append(1)
            return max_result

        with patch.object(dispatcher, "get_active_discount_text", AsyncMock(return_value="15%")), \
             patch.object(dispatcher, "pick_ready_account", self._pick), \
             patch.object(dispatcher, "set_customer_tg_absent_by_phone", self.absent), \
             patch.object(dispatcher, "_get_tg_sender", AsyncMock(return_value=sender)), \
             patch.object(dispatcher, "bump_account_sent", AsyncMock()), \
             patch.object(dispatcher, "resolve_max_user_id_sync", lambda **kw: None), \
             patch.object(dispatcher, "_get_max_userbot_sender", AsyncMock(return_value=SimpleNamespace(
                 available=True, send=AsyncMock(side_effect=fake_max)))):
            out = run(dispatcher._send_via_channel("tg", phone="+79990000000", name="Анна", text="hi"))
        return out, calls

    def test_not_found_falls_back_to_max(self):
        out, calls = self._send(
            SendResult(ok=False, status="not_found", error=USER_NOT_FOUND_ERROR),
            SendResult(ok=True, status="sent"),
        )
        self.assertEqual(out, (True, "sent", None))
        self.assertEqual(len(calls), 1)
        # три TG-аккаунта опробованы, прежде чем идти в MAX
        self.assertEqual(self.picks[:3], [set(), {1}, {1, 2}])
        self.absent.assert_awaited_once()

    def test_failed_max_keeps_telegram_error_and_not_deferred(self):
        out, _ = self._send(
            SendResult(ok=False, status="not_found", error=USER_NOT_FOUND_ERROR),
            SendResult(ok=False, status="failed", error="max down"),
        )
        self.assertEqual(out, (False, "failed", USER_NOT_FOUND_ERROR))

    def test_other_tg_errors_do_not_fall_back(self):
        out, calls = self._send(
            SendResult(ok=False, status="failed", error="boom"),
            SendResult(ok=True, status="sent"),
        )
        self.assertEqual(out, (False, "failed", "boom"))
        self.assertEqual(calls, [])


class BulkAndCacheTests(unittest.TestCase):
    def test_bulk_maps_found_none_and_limited(self):
        imported = [SimpleNamespace(client_id=1, user_id=111)]
        client = AsyncMock(
            side_effect=lambda _r: SimpleNamespace(imported=imported, retry_contacts=[3])
        )
        found, limited = run(
            bulk_resolve_phones(
                client,
                [("+7901", "А"), ("+7902", "Б"), ("+7903", "В")],
            )
        )
        self.assertEqual(found, {"+7901": 111, "+7902": None})
        self.assertEqual(limited, {"+7903"})

    def test_known_absent_respects_ttl_and_id(self):
        from datetime import datetime, timedelta

        fresh = datetime.now().isoformat(timespec="seconds")
        old = (datetime.now() - timedelta(days=30)).isoformat(timespec="seconds")
        self.assertTrue(dispatcher.tg_known_absent({"tg_status": "none", "tg_checked_at": fresh}))
        self.assertFalse(dispatcher.tg_known_absent({"tg_status": "none", "tg_checked_at": old}))
        self.assertFalse(
            dispatcher.tg_known_absent({"tg_status": "none", "tg_checked_at": fresh, "tg_user_id": 5})
        )

    def test_auto_greeting_absent_in_telegram_goes_to_max_only(self):
        from datetime import datetime, timedelta

        old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")
        absent = {"tg_status": "none", "tg_checked_at": old, "customer_phone": "+79010000001"}
        with patch.object(dispatcher, "pick_ready_account", AsyncMock(return_value=None)), \
             patch.object(dispatcher, "resolve_max_user_id_sync", return_value=None):
            self.assertIsNone(run(dispatcher._auto_greeting_channel(absent)))
        with patch.object(dispatcher, "pick_ready_account", AsyncMock(return_value=None)), \
             patch.object(dispatcher, "resolve_max_user_id_sync", return_value=7):
            self.assertEqual(run(dispatcher._auto_greeting_channel(absent)), "max")
            found = {**absent, "tg_user_id": 5}
            self.assertEqual(run(dispatcher._auto_greeting_channel(found)), "max" if dispatcher.prefer_auto_channel_when_both() == "max" else "tg")

    def test_messenger_status_marks_absent_without_hiding_phone_route(self):
        from senders.matching import customer_messenger_status

        base = {"phone": "+79010000001"}
        unknown = customer_messenger_status(base)["tg"]
        self.assertTrue(unknown["by_phone"])
        self.assertFalse(unknown["absent"])
        absent = customer_messenger_status({**base, "tg_status": "none"})["tg"]
        self.assertTrue(absent["absent"])
        self.assertFalse(absent["by_phone"])
        self.assertTrue(absent["reachable"])  # обычная рассылка ещё попробует MAX
        found = customer_messenger_status({**base, "tg_status": "none", "tg_user_id": 5})["tg"]
        self.assertTrue(found["linked"])
        self.assertFalse(found["absent"])

    def test_prefetch_binds_found_and_marks_absent(self):
        rows = [
            {"customer_phone": "8 (901) 000-00-01", "customer_name": "А", "channel": "tg"},
            {"customer_phone": "+7 902 000 00 02", "customer_name": "Б", "channel": "tg"},
            {"customer_phone": "+79030000003", "channel": "tg", "tg_user_id": 9},
        ]
        sender = SimpleNamespace(
            resolve_phones=AsyncMock(
                return_value=({"+79010000001": 42, "+79020000002": None}, set())
            )
        )
        bind, absent = AsyncMock(), AsyncMock()
        with patch.object(dispatcher, "pick_ready_account", AsyncMock(return_value={"id": 1})), \
             patch.object(dispatcher, "_get_tg_sender", AsyncMock(return_value=sender)), \
             patch.object(dispatcher, "set_customer_tg_by_phone", bind), \
             patch.object(dispatcher, "set_customer_tg_absent_by_phone", absent):
            run(dispatcher.prefetch_telegram_ids(rows))
        sender.resolve_phones.assert_awaited_once()
        self.assertEqual(len(sender.resolve_phones.await_args.args[0]), 2)
        bind.assert_awaited_once_with("+79010000001", 42)
        absent.assert_awaited_once_with("+79020000002")
        self.assertEqual(rows[0]["tg_user_id"], 42)
        self.assertEqual(rows[1]["tg_status"], "none")


if __name__ == "__main__":
    unittest.main()
