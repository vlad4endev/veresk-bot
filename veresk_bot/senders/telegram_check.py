"""Фоновая проверка клиентов: есть ли их номера в Telegram.

Нужна, чтобы до рассылки знать, кому писать в Telegram, а кому сразу в MAX.
Проверяем по одному номеру через contacts.resolvePhone со случайными паузами,
не больше дневного лимита на аккаунт (TG_LOOKUP_DAILY_LIMIT) и до первого
FloodWait — массовый поиск с личного аккаунта иначе приводит к ограничениям.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from mailing_db import (
    apply_tg_check,
    block_account_lookups,
    bump_account_lookups,
    customers_for_tg_check,
    lookup_budget_status,
    pick_lookup_account,
)
from senders.telegram_userbot import LOOKUP_PAUSE_RANGE, _normalize_phone

logger = logging.getLogger(__name__)

MAX_PER_RUN = 300
# Номера одного пакета проверяются по одному; между пакетами сохраняем результат.
CHUNK_SIZE = 10
SCOPES = ("unchecked", "absent")

_lock = asyncio.Lock()
_job: dict[str, Any] = {"state": "idle"}


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _until_text(stamp: str | None) -> str:
    if not stamp:
        return "завтра"
    try:
        when = datetime.fromisoformat(stamp)
    except ValueError:
        return "завтра"
    if when.date() == datetime.now().date():
        return f"сегодня после {when:%H:%M}"
    return f"{when:%d.%m} после {when:%H:%M}"


def get_job() -> dict[str, Any]:
    return dict(_job)


def is_running() -> bool:
    return _job.get("state") == "running"


async def run_check(
    scope: str = "unchecked",
    *,
    pause_range: tuple[float, float] = LOOKUP_PAUSE_RANGE,
) -> dict[str, Any]:
    """Проверить клиентов в пределах дневного лимита. Возвращает итоговое состояние."""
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
            await _run(scope, pause_range)
        except Exception:
            logger.exception("Проверка Telegram: сбой")
            _job.update(state="error", message="Не удалось завершить проверку — повторите позже")
        _job["finished_at"] = _now()
        return get_job()


async def _limit_message() -> str:
    budget = await lookup_budget_status("tg_userbot")
    if budget.get("blocked_until"):
        return (
            "Telegram попросил сделать паузу в поиске по номеру. Проверка продолжится "
            f"{_until_text(budget['blocked_until'])} — результаты сохранены"
        )
    return (
        f"Дневной лимит проверок исчерпан ({budget.get('daily_limit')} номеров на аккаунт). "
        "Это защита от ограничений Telegram. Продолжите завтра — результаты сохранены"
    )


async def _run(scope: str, pause_range: tuple[float, float]) -> None:
    from senders.dispatcher import _get_tg_sender

    account = await pick_lookup_account("tg_userbot")
    if not account:
        has_any = (await lookup_budget_status("tg_userbot")).get("accounts")
        if not has_any:
            _job.update(state="error", message="Нет готового Telegram-аккаунта — подключите его в настройках")
        else:
            _job.update(state="limited", message=await _limit_message())
        return
    budget = min(MAX_PER_RUN, int(account["lookups_left"]))
    rows = await customers_for_tg_check(scope, budget)
    _job["total"] = len(rows)
    if not rows:
        _job.update(state="done", message="Нечего проверять")
        return
    sender = await _get_tg_sender(account)
    if not sender:
        _job.update(state="error", message="Нет готового Telegram-аккаунта — подключите его в настройках")
        return
    account_id = int(account["id"])

    for start in range(0, len(rows), CHUNK_SIZE):
        chunk = rows[start : start + CHUNK_SIZE]
        by_phone: dict[str, list[int]] = {}
        names: dict[str, str] = {}
        for row in chunk:
            phone_norm = _normalize_phone(row["phone"])
            by_phone.setdefault(phone_norm, []).append(int(row["id"]))
            names.setdefault(phone_norm, row.get("name") or "")
        batch = await sender.resolve_phones(list(names.items()), pause_range=pause_range)
        await bump_account_lookups(account_id, batch.queried)
        if batch.flood_wait:
            await block_account_lookups(account_id, batch.flood_wait)
        if not batch.found and not batch.flood_wait:
            _job.update(state="error", message="Не удалось связаться с Telegram — проверьте аккаунт и прокси")
            return
        results: list[tuple[int, int | None]] = []
        for phone_norm, tg_id in batch.found.items():
            for cust_id in by_phone.get(phone_norm, []):
                results.append((cust_id, tg_id))
                _job["found" if tg_id is not None else "absent"] += 1
        await apply_tg_check(results)
        _job["done"] += sum(len(by_phone[p]) for p in batch.found)
        if batch.flood_wait:
            _job.update(state="limited", message=await _limit_message())
            return
        if start + CHUNK_SIZE < len(rows) and pause_range[1] > 0:
            await asyncio.sleep(pause_range[1])
    if len(rows) >= budget and budget < MAX_PER_RUN:
        _job.update(state="limited", message=await _limit_message())
        return
    _job.update(state="done", message="")
