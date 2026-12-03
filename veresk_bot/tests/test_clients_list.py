"""Список клиентов: порядок и счётчики сегментов для фильтров."""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="veresk-clients-")
os.environ.update(
    BOT_TOKEN="123456789:AAE_test_token",
    POSIFLORA_USERNAME="user",
    POSIFLORA_PASSWORD="pass",
    POSIFLORA_STORE_ID="1",
    DATABASE_PATH=str(Path(_TMP) / "veresk.db"),
)

import mailing_db as m  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class ClientsListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        async def seed():
            await m.init_mailing_db()
            with m._connect() as db:  # БД общая для всех тестов процесса
                db.execute("DELETE FROM customers")
                db.commit()
            rows = [
                ("Борис", "regular", "2026-11-01T10:00:00", "2025-01-01T00:00:00"),
                ("анна", "inactive", None, "2026-10-01T00:00:00"),
                ("Вера", "regular", "2026-12-01T10:00:00", None),
                ("Глеб", "new", "2026-06-01T10:00:00", "2026-11-20T00:00:00"),
            ]
            for i, (name, seg, lo, created) in enumerate(rows):
                await m.upsert_customer(
                    posiflora_id=f"cl{i}",
                    name=name,
                    phone=f"91600011{i:02d}",
                    segment=seg,
                    last_order_at=lo,
                    created_in_pf_at=created,
                )
            # Заглушки мессенджеров в список клиентов не попадают
            await m.upsert_customer(posiflora_id="tg:1", name="Стаб", phone="", segment="new")

        run(seed())

    def names(self, **kw):
        rows, _total = run(m.list_customers(page_size=50, **kw))
        return [r["name"] for r in rows]

    def test_default_sort_by_name_case_insensitive(self):
        self.assertEqual(self.names(), ["анна", "Борис", "Вера", "Глеб"])

    def test_sort_by_last_order_recent_first_empty_last(self):
        self.assertEqual(self.names(sort="last_order"), ["Вера", "Борис", "Глеб", "анна"])

    def test_sort_by_recent_in_base(self):
        self.assertEqual(self.names(sort="recent"), ["Глеб", "анна", "Борис", "Вера"])

    def test_unknown_sort_falls_back_to_name(self):
        self.assertEqual(self.names(sort="1; DROP TABLE customers"), ["анна", "Борис", "Вера", "Глеб"])

    def test_paging_has_no_gaps_or_duplicates(self):
        first, total = run(m.list_customers(page=1, page_size=3))
        second, _ = run(m.list_customers(page=2, page_size=3))
        ids = [r["id"] for r in first + second]
        self.assertEqual(total, 4)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 4)

    def test_segment_counts_respect_search(self):
        self.assertEqual(
            run(m.customer_segment_counts()),
            {"all": 4, "regular": 2, "new": 1, "inactive": 1},
        )
        self.assertEqual(
            run(m.customer_segment_counts("Вера")),
            {"all": 1, "regular": 1, "new": 0, "inactive": 0},
        )


if __name__ == "__main__":
    unittest.main()
