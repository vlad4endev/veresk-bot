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


def _batch(found=None, unknown=(), flood=None):
    from senders.telegram_userbot import PhoneLookupBatch

    return PhoneLookupBatch(found=dict(found or {}), unknown=set(unknown), flood_wait=flood)


async def _seed_account(**cols):
    with m._connect() as db:
        db.execute("DELETE FROM send_accounts")
        db.execute(
            "INSERT INTO send_accounts (id, kind, session_file, status, created_at) "
            "VALUES (1, 'tg_userbot', 's', 'ready', 'x')"
        )
        for key, val in cols.items():
            db.execute(f"UPDATE send_accounts SET {key} = ? WHERE id = 1", (val,))
        db.commit()


class JobTests(unittest.TestCase):
    def setUp(self):
        run(_seed())
        run(_seed_account())

    def _run(self, resolve, *, sender_ok=True):
        sender = SimpleNamespace(resolve_phones=AsyncMock(side_effect=lambda items, **kw: resolve(items)))
        with patch("senders.dispatcher._get_tg_sender", AsyncMock(return_value=sender if sender_ok else None)):
            return run(tc.run_check("unchecked", pause_range=(0, 0))), sender

    def _account(self):
        with m._connect() as db:
            return dict(db.execute("SELECT * FROM send_accounts WHERE id = 1").fetchone())

    def test_done_marks_results_and_counts_lookups(self):
        job, _ = self._run(lambda items: _batch({"+79010000001": 321}))
        self.assertEqual((job["state"], job["found"], job["absent"], job["done"]), ("done", 1, 0, 1))
        self.assertEqual(run(m.tg_check_counts())["found"], 2)
        self.assertEqual(self._account()["lookups_today"], 1)

    def test_no_answer_is_error_and_keeps_unknown(self):
        job, _ = self._run(lambda items: _batch(unknown={"+79010000001"}))
        self.assertEqual(job["state"], "error")
        self.assertEqual(run(m.tg_check_counts())["unknown"], 1)

    def test_flood_wait_saves_results_and_blocks_until_tomorrow(self):
        job, _ = self._run(lambda items: _batch({"+79010000001": None}, {"+79019999999"}, flood=30))
        self.assertEqual(job["state"], "limited")
        self.assertIn("паузу", job["message"])
        self.assertEqual(run(m.tg_check_counts())["none"], 2)
        acc = self._account()
        tomorrow = (m.datetime.now().date() + m.timedelta(days=1)).isoformat()
        self.assertGreaterEqual(acc["lookup_blocked_until"], tomorrow)
        self.assertIsNone(run(m.pick_lookup_account("tg_userbot")))
        # повторный запуск не трогает Telegram
        job, sender = self._run(lambda items: _batch({"+79010000001": 1}))
        self.assertEqual(job["state"], "limited")
        sender.resolve_phones.assert_not_awaited()

    def test_daily_budget_limits_run(self):
        today = m.datetime.now().date().isoformat()
        run(_seed_account(lookups_today=m.TG_LOOKUP_DAILY_LIMIT, lookups_day=today))
        job, sender = self._run(lambda items: _batch({"+79010000001": 1}))
        self.assertEqual(job["state"], "limited")
        self.assertIn("лимит", job["message"])
        sender.resolve_phones.assert_not_awaited()
        # вчерашний счётчик не мешает
        run(_seed_account(lookups_today=m.TG_LOOKUP_DAILY_LIMIT, lookups_day="2000-01-01"))
        left = run(m.pick_lookup_account("tg_userbot"))["lookups_left"]
        self.assertEqual(left, m.TG_LOOKUP_DAILY_LIMIT)

    def test_budget_caps_number_of_customers(self):
        today = m.datetime.now().date().isoformat()
        with m._connect() as db:
            db.execute("UPDATE customers SET tg_status = NULL, tg_user_id = NULL WHERE phone != ''")
            db.commit()
        run(_seed_account(lookups_today=m.TG_LOOKUP_DAILY_LIMIT - 1, lookups_day=today))
        seen = []
        job, _ = self._run(lambda items: (seen.extend(items), _batch({p: None for p, _ in items}))[1])
        self.assertEqual(len(seen), 1)
        self.assertEqual(job["state"], "limited")

    def test_no_account(self):
        with m._connect() as db:
            db.execute("DELETE FROM send_accounts")
            db.commit()
        job, _ = self._run(lambda items: _batch())
        self.assertEqual(job["state"], "error")
        self.assertIn("аккаунт", job["message"])


if __name__ == "__main__":
    unittest.main()
