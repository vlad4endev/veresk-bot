"""Повтор неудачных получателей и честный статус завершённой рассылки."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="veresk-retry-")
os.environ.update(
    BOT_TOKEN="123456789:AAE_test_token",
    POSIFLORA_USERNAME="user",
    POSIFLORA_PASSWORD="pass",
    POSIFLORA_STORE_ID="1",
    DATABASE_PATH=str(Path(_TMP) / "veresk.db"),
)

import mailing_db as m  # noqa: E402

try:
    import admin_api
except ImportError:  # aiohttp не установлен в окружении тестов
    admin_api = None


def run(coro):
    return asyncio.run(coro)


def _make(statuses: list[str], camp_status: str = "done") -> int:
    async def go() -> int:
        await m.init_mailing_db()
        cid = await m.create_campaign(title="t", message="hi", status=camp_status)
        with m._connect() as db:
            for i, st in enumerate(statuses):
                db.execute(
                    "INSERT INTO customers (posiflora_id,name,phone,synced_at) VALUES (?,?,?,'x')",
                    (f"c{cid}-{i}", f"N{i}", f"+7900000{i:04d}"),
                )
                cust = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                db.execute(
                    "INSERT INTO campaign_recipients (campaign_id,customer_id,status,error)"
                    " VALUES (?,?,?,?)",
                    (cid, cust, st, "boom" if st == "failed" else None),
                )
            db.commit()
        return cid

    return run(go())


def _counts(cid: int) -> dict[str, int]:
    with m._connect() as db:
        rows = db.execute(
            "SELECT status, COUNT(*) c FROM campaign_recipients WHERE campaign_id=? GROUP BY status",
            (cid,),
        ).fetchall()
    return {r["status"]: r["c"] for r in rows}


class RetryTests(unittest.TestCase):
    def test_requeues_only_failed_and_reopens_campaign(self):
        cid = _make(["sent", "failed", "failed", "cancelled"])
        code, moved = run(m.retry_failed_recipients(cid))
        self.assertEqual((code, moved), ("ok", 2))
        self.assertEqual(_counts(cid), {"sent": 1, "pending": 2, "cancelled": 1})
        camp = run(m.get_campaign(cid))
        self.assertEqual(camp["status"], "sending")
        self.assertEqual((camp["sent_count"], camp["failed_count"]), (1, 0))
        with m._connect() as db:
            errs = db.execute(
                "SELECT COUNT(*) FROM campaign_recipients WHERE campaign_id=? AND error IS NOT NULL",
                (cid,),
            ).fetchone()[0]
        self.assertEqual(errs, 0)

    def test_second_call_is_a_noop(self):
        cid = _make(["failed", "failed"])
        self.assertEqual(run(m.retry_failed_recipients(cid))[0], "ok")
        self.assertEqual(run(m.retry_failed_recipients(cid)), ("not_retryable", 0))

    def test_nothing_to_retry_and_wrong_state(self):
        self.assertEqual(run(m.retry_failed_recipients(_make(["sent"]))), ("nothing_to_retry", 0))
        self.assertEqual(
            run(m.retry_failed_recipients(_make(["failed"], camp_status="sending"))),
            ("not_retryable", 0),
        )
        self.assertEqual(run(m.retry_failed_recipients(999999)), ("not_found", 0))


@unittest.skipIf(admin_api is None, "aiohttp не установлен")
class StatusLabelTests(unittest.TestCase):
    def _pub(self, **kw):
        base = {"id": 1, "title": "t", "message": "m", "segment": "all", "status": "done",
                "total_count": 16, "sent_count": 0, "failed_count": 0, "delivered_count": 0,
                "updated_at": "2026-11-30T11:23:00"}
        return admin_api._campaign_public({**base, **kw})

    def test_all_failed_is_not_reported_as_sent(self):
        c = self._pub(failed_count=16)
        self.assertEqual((c["status_label"], c["status_class"]), ("Не доставлена", "err"))
        self.assertTrue(c["can_retry_failed"])

    def test_partial(self):
        c = self._pub(sent_count=10, failed_count=6)
        self.assertEqual((c["status_label"], c["status_class"]), ("Частично", "plan"))

    def test_clean_success_and_running(self):
        c = self._pub(sent_count=16)
        self.assertEqual(c["status_label"], "Отправлено")
        self.assertFalse(c["can_retry_failed"])
        self.assertFalse(self._pub(status="sending", failed_count=2)["can_retry_failed"])


if __name__ == "__main__":
    unittest.main()
