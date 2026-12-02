"""Поиск получателя в Telegram и фолбэк на MAX, когда его там нет."""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import types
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


def _stub_telethon() -> None:
    """Минимальные заглушки, чтобы тест шёл без установленного telethon."""
    if "telethon" in sys.modules:
        return
    mods = {
        "telethon": types.ModuleType("telethon"),
        "telethon.tl": types.ModuleType("telethon.tl"),
        "telethon.tl.functions": types.ModuleType("telethon.tl.functions"),
        "telethon.tl.functions.contacts": types.ModuleType("c"),
        "telethon.tl.types": types.ModuleType("t"),
    }
    mods["telethon.tl.functions.contacts"].ImportContactsRequest = lambda c: ("import", c)
    mods["telethon.tl.types"].InputPhoneContact = lambda **kw: SimpleNamespace(**kw)
    sys.modules.update(mods)


_stub_telethon()

from senders import dispatcher  # noqa: E402
from senders.base import SendResult  # noqa: E402
from senders.telegram_userbot import (  # noqa: E402
    IMPORT_LIMIT_ERROR,
    USER_NOT_FOUND_ERROR,
    _resolve_telegram_user,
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
    def _send(self, tg_result, max_result):
        sender = SimpleNamespace(send=AsyncMock(return_value=tg_result))
        calls = []

        async def fake_max(*a, **kw):
            calls.append(1)
            return max_result

        with patch.object(dispatcher, "get_active_discount_text", AsyncMock(return_value="15%")), \
             patch.object(dispatcher, "pick_ready_account", AsyncMock(side_effect=[{"id": 1}, {"id": 2}])), \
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


if __name__ == "__main__":
    unittest.main()
