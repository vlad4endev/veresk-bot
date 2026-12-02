"""Фоновая проверка клиентов: есть ли их номера в Telegram.

Нужна, чтобы до рассылки знать, кому писать в Telegram, а кому сразу в MAX.
Проверяем небольшими пакетами с паузой и останавливаемся при лимите Telegram —
массовый импорт контактов с личного аккаунта иначе может привести к ограничениям.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from mailing_db import apply_tg_check, customers_for_tg_check, pick_ready_account
from senders.telegram_userbot import BULK_CHUNK, _normalize_phone

logger = logging.getLogger(__name__)

MAX_PER_RUN = 300
CHUNK_PAUSE_SECONDS = 3.0
SCOPES = ("unchecked", "absent")

_lock = asyncio.Lock()
_job: dict[str, Any] = {"state": "idle"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def get_job() -> dict[str, Any]:
    return dict(_job)


def is_running() -> bool:
    return _job.get("state") == "running"


async def run_check(scope: str = "unchecked", *, pause: float = CHUNK_PAUSE_SECONDS) -> dict[str, Any]:
    """Проверить до MAX_PER_RUN клиентов. Возвращает итоговое состояние задачи."""
    if scope not in SCOPES:
        scope = "unchecked"
    if _lock.locked():
        return get_job()
    async with _lock:
        _job.clear()
        _job.update(
            state="running", scope=scope, total=0, done=0, found=0, absent=0,
            message="", started_at=_now(), finished_at=None,
        )
        try:
            await _run(scope, pause)
        except Exception:
            logger.exception("Проверка Telegram: сбой")
            _job.update(state="error", message="Не удалось завершить проверку — повторите позже")
        _job["finished_at"] = _now()
        return get_job()


async def _run(scope: str, pause: float) -> None:
    from senders.dispatcher import _get_tg_sender

    rows = await customers_for_tg_check(scope, MAX_PER_RUN)
    _job["total"] = len(rows)
    if not rows:
        _job.update(state="done", message="Нечего проверять")
        return
    account = await pick_ready_account("tg_userbot")
    sender = await _get_tg_sender(account) if account else None
    if not sender:
        _job.update(state="error", message="Нет готового Telegram-аккаунта — подключите его в настройках")
        return

    for start in range(0, len(rows), BULK_CHUNK):
        chunk = rows[start : start + BULK_CHUNK]
        by_phone: dict[str, list[int]] = {}
        names: dict[str, str] = {}
        for row in chunk:
            phone_norm = _normalize_phone(row["phone"])
            by_phone.setdefault(phone_norm, []).append(int(row["id"]))
            names.setdefault(phone_norm, row.get("name") or "")
        found, limited = await sender.resolve_phones(list(names.items()))
        if not found and not limited:
            _job.update(state="error", message="Не удалось связаться с Telegram — проверьте аккаунт и прокси")
            return
        results: list[tuple[int, int | None]] = []
        for phone_norm, tg_id in found.items():
            for cust_id in by_phone.get(phone_norm, []):
                results.append((cust_id, tg_id))
                _job["found" if tg_id is not None else "absent"] += 1
        await apply_tg_check(results)
        _job["done"] += sum(len(by_phone[p]) for p in found)
        if limited:
            _job.update(
                state="limited",
                message="Telegram ограничил проверку номеров. Продолжите позже — результаты сохранены",
            )
            return
        if start + BULK_CHUNK < len(rows):
            await asyncio.sleep(pause)
    _job.update(state="done", message="")
