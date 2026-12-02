"""Экран «Проверка Telegram»: запросы к БД и фоновая задача."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

_TMP = tempfile.mkdtemp(prefix="veresk-tgcheck-")
os.environ.update(
    BOT_TOKEN="123456789:AAE_test_token",
    POSIFLORA_USERNAME="user",
    POSIFLORA_PASSWORD="pass",
    POSIFLORA_STORE_ID="1",
    DATABASE_PATH=str(Path(_TMP) / "veresk.db"),
)
from tests import _telethon_stub  # noqa: E402

_telethon_stub.install()

import mailing_db as m  # noqa: E402
from senders import telegram_check as tc  # noqa: E402


def run(coro):
    return asyncio.run(coro)


async def _seed():
    await m.init_mailing_db()
    with m._connect() as db:
        db.execute("DELETE FROM customers")
        db.executemany(
            "INSERT INTO customers (posiflora_id,name,phone,tg_user_id,tg_status,synced_at)"
            " VALUES (?,?,?,?,?,'x')",
            [
                ("a", "Анна", "+7(901)000-00-01", None, None),
                ("b", "Борис", "+7(902)000-00-02", 55, "found"),
                ("c", "Вера", "+7(903)000-00-03", None, "none"),
                ("d", "Глеб", "", None, None),
                ("tg:1", "Заглушка", "+7(904)000-00-04", None, None),
            ],
        )
        db.commit()


class DbTests(unittest.TestCase):
    def setUp(self):
        run(_seed())

    def test_counts_exclude_messenger_stubs(self):
        c = run(m.tg_check_counts())
        self.assertEqual(
            (c["found"], c["none"], c["unknown"], c["no_phone"], c["total"]), (1, 1, 1, 1, 4)
        )

    def test_list_filters_and_search(self):
        rows, total = run(m.list_tg_check(status="unknown"))
        self.assertEqual([r["name"] for r in rows], ["Анна"])
        rows, _ = run(m.list_tg_check(search="902"))
        self.assertEqual([r["name"] for r in rows], ["Борис"])
        _, total = run(m.list_tg_check())
        self.assertEqual(total, 4)

    def test_apply_does_not_downgrade_found(self):
        rows = run(m.customers_for_tg_check("unchecked", 10))
        run(m.apply_tg_check([(rows[0]["id"], 777)]))
        with m._connect() as db:
            bid = db.execute("SELECT id FROM customers WHERE name='Борис'").fetchone()[0]
        run(m.apply_tg_check([(bid, None)]))
        with m._connect() as db:
            got = {r["name"]: (r["tg_user_id"], r["tg_status"]) for r in db.execute("SELECT * FROM customers")}
        self.assertEqual(got["Анна"], (777, "found"))
        self.assertEqual(got["Борис"], (55, "found"))


class JobTests(unittest.TestCase):
    def setUp(self):
        run(_seed())

    def _run(self, resolve, account=({"id": 1})):
        sender = SimpleNamespace(resolve_phones=AsyncMock(side_effect=resolve))
        with patch.object(tc, "pick_ready_account", AsyncMock(return_value=account)), \
             patch("senders.dispatcher._get_tg_sender", AsyncMock(return_value=sender if account else None)):
            return run(tc.run_check("unchecked", pause=0)), sender

    def test_done_marks_results(self):
        job, _ = self._run(lambda items: ({"+79010000001": 321}, set()))
        self.assertEqual((job["state"], job["found"], job["absent"], job["done"]), ("done", 1, 0, 1))
        self.assertEqual(run(m.tg_check_counts())["found"], 2)

    def test_limit_stops_and_keeps_unknown(self):
        job, _ = self._run(lambda items: ({}, set()))
        self.assertEqual(job["state"], "error")  # Telegram не ответил вовсе
        job, _ = self._run(lambda items: ({}, {"+79010000001"}))
        self.assertEqual(job["state"], "limited")
        self.assertEqual(run(m.tg_check_counts())["unknown"], 1)  # лимит не помечает «нет в Telegram»
        job, _ = self._run(lambda items: ({"+79010000001": None}, {"+79019999999"}))
        self.assertEqual(job["state"], "limited")
        self.assertEqual(run(m.tg_check_counts())["none"], 2)

    def test_no_account(self):
        job, _ = self._run(lambda items: ({}, set()), account=None)
        self.assertEqual(job["state"], "error")
        self.assertIn("аккаунт", job["message"])


if __name__ == "__main__":
    unittest.main()
