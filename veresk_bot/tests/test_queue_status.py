"""Понятная причина ожидания рассылки: чистая логика и состояние диспетчера."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="veresk-queue-")
os.environ.update(
    BOT_TOKEN="123456789:AAE_test_token",
    POSIFLORA_USERNAME="user",
    POSIFLORA_PASSWORD="pass",
    POSIFLORA_STORE_ID="1",
    DATABASE_PATH=str(Path(_TMP) / "veresk.db"),
)

import mailing_db as m  # noqa: E402
from queue_status import explain_queue, format_duration  # noqa: E402

NOW = datetime(2026, 12, 3, 12, 0, 0)
FRESH = (NOW - timedelta(seconds=5)).isoformat(timespec="seconds")
OK_AVAIL = {"tg": {"available": True}}


def explain(**over):
    args = dict(
        campaign={"status": "sending", "delivery_channels": "tg"},
        pending=10,
        now=NOW,
        heartbeat_at=FRESH,
        block_error=None,
        block_at=None,
        channel_avail=OK_AVAIL,
        ahead=0,
        send_interval=3.0,
    )
    args.update(over)
    return explain_queue(**args)


class ExplainQueueTests(unittest.TestCase):
    def test_scheduled(self):
        n = explain(campaign={"status": "scheduled", "scheduled_at": "2026-12-04T09:30:00"})
        self.assertEqual(n["code"], "scheduled")
        self.assertIn("2026-12-04 09:30", n["text"])

    def test_nothing_to_explain_when_done_or_empty(self):
        self.assertIsNone(explain(campaign={"status": "done"}))
        self.assertIsNone(explain(pending=0))

    def test_dispatcher_offline_when_heartbeat_missing_or_stale(self):
        self.assertEqual(explain(heartbeat_at=None)["code"], "dispatcher_offline")
        old = (NOW - timedelta(minutes=30)).isoformat(timespec="seconds")
        self.assertEqual(explain(heartbeat_at=old)["code"], "dispatcher_offline")

    def test_daily_limit_has_numbers_and_hint(self):
        n = explain(
            channel_avail={
                "tg": {
                    "available": False,
                    "reason": "daily_limit",
                    "sent_today": 200,
                    "effective_daily_limit": 200,
                }
            }
        )
        self.assertEqual(n["code"], "daily_limit")
        self.assertIn("200 из 200", n["text"])
        self.assertIn("завтра", n["text"])

    def test_no_account_and_warmup(self):
        n = explain(channel_avail={"tg": {"available": False, "reason": "no_account"}})
        self.assertEqual((n["code"], n["level"]), ("no_account", "err"))
        n = explain(channel_avail={"tg": {"available": False, "reason": "warmup_limit"}})
        self.assertEqual(n["code"], "warmup_limit")

    def test_only_campaign_channels_are_checked(self):
        # MAX недоступен, но рассылка идёт только в Telegram
        n = explain(channel_avail={"tg": {"available": True}})
        self.assertEqual(n["code"], "sending")

    def test_flood_wait_only_while_fresh(self):
        n = explain(block_error="FloodWait 90s", block_at=FRESH)
        self.assertEqual(n["code"], "flood_wait")
        self.assertIn("90", n["text"])
        stale = (NOW - timedelta(minutes=20)).isoformat(timespec="seconds")
        self.assertEqual(explain(block_error="FloodWait 90s", block_at=stale)["code"], "sending")

    def test_queued_behind_other_campaigns_with_eta(self):
        n = explain(ahead=120, pending=10)
        self.assertEqual(n["code"], "queued_behind")
        self.assertIn("120", n["text"])
        self.assertEqual(n["eta_seconds"], int(130 * 5.0))

    def test_plain_sending_has_eta(self):
        n = explain(pending=60)
        self.assertEqual(n["code"], "sending")
        self.assertEqual(n["eta_seconds"], 300)
        self.assertIn("около 5 мин", n["text"])

    def test_format_duration(self):
        self.assertEqual(format_duration(10), "около 1 мин")
        self.assertEqual(format_duration(3600 + 600), "около 1 ч 10 мин")
        self.assertEqual(format_duration(7200), "около 2 ч")


class DispatcherStateTests(unittest.TestCase):
    def test_state_roundtrip_and_clear(self):
        async def go():
            await m.init_mailing_db()
            await m.set_dispatcher_state("block_campaign", {"error": "FloodWait 5s"})
            got = await m.get_dispatcher_state()
            self.assertEqual(got["block_campaign"]["error"], "FloodWait 5s")
            self.assertIn("updated_at", got["block_campaign"])
            await m.set_dispatcher_state("block_campaign", None)
            self.assertNotIn("block_campaign", await m.get_dispatcher_state())

        asyncio.run(go())

    def test_count_pending_ahead_counts_only_earlier_other_campaigns(self):
        async def go():
            await m.init_mailing_db()
            with m._connect() as db:  # БД общая для всех тестов процесса
                db.execute("DELETE FROM campaign_recipients")
                db.execute("DELETE FROM campaigns")
                db.commit()
            first = await m.create_campaign(title="a", message="x", status="sending")
            second = await m.create_campaign(title="b", message="x", status="sending")
            with m._connect() as db:
                for camp, n in ((first, 3), (second, 2)):
                    for i in range(n):
                        db.execute(
                            "INSERT INTO customers (posiflora_id,name,phone,synced_at)"
                            " VALUES (?,?,?,'x')",
                            (f"q{camp}-{i}", "N", f"+7911{camp}{i:06d}"),
                        )
                        cust = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                        db.execute(
                            "INSERT INTO campaign_recipients (campaign_id,customer_id,status)"
                            " VALUES (?,?,'pending')",
                            (camp, cust),
                        )
                db.commit()
            self.assertEqual(await m.count_pending_ahead(second), 3)
            self.assertEqual(await m.count_pending_ahead(first), 0)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
