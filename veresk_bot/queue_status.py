"""Понятное объяснение, почему рассылка ещё не ушла (для админки).

Чистая функция без обращений к БД: данные собирает admin_api, диспетчер
пишет своё состояние в таблицу dispatcher_state.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

# Диспетчер пишет «пульс» каждые несколько секунд; тишина дольше — он не работает.
HEARTBEAT_STALE_SECONDS = 300
# Запись о блокировке свежая, пока диспетчер её обновляет на каждом круге.
BLOCK_FRESH_SECONDS = 300
# Запас на поиск получателя, паузы и сетевые задержки поверх интервала отправки.
PER_MESSAGE_OVERHEAD_SECONDS = 2.0


def _age_seconds(stamp: str | None, now: datetime) -> float | None:
    try:
        return (now - datetime.fromisoformat(str(stamp))).total_seconds()
    except (TypeError, ValueError):
        return None


def format_duration(seconds: float) -> str:
    """«около 5 мин», «около 2 ч 10 мин» — грубая оценка для людей."""
    minutes = max(1, round(seconds / 60))
    if minutes < 60:
        return f"около {minutes} мин"
    hours, rest = divmod(minutes, 60)
    return f"около {hours} ч" + (f" {rest} мин" if rest else "")


def _note(code: str, level: str, title: str, text: str, eta: float | None = None) -> dict[str, Any]:
    return {
        "code": code,
        "level": level,
        "title": title,
        "text": text,
        "eta_seconds": int(eta) if eta else None,
    }


def _account_note(channel: str, avail: dict[str, Any]) -> dict[str, Any] | None:
    """Причина, по которой в канале нет аккаунта для отправки (None — всё в порядке)."""
    if avail.get("available"):
        return None
    name = "Telegram" if channel == "tg" else "MAX"
    reason = avail.get("reason")
    sent, limit = avail.get("sent_today"), avail.get("effective_daily_limit")
    if reason == "no_account":
        return _note(
            "no_account",
            "err",
            f"Нет готового аккаунта {name}",
            f"Рассылка ждёт: ни один аккаунт {name} не подключён или не готов. "
            "Подключите аккаунт в разделе аккаунтов рассылки — очередь продолжится сама.",
        )
    if reason in ("daily_limit", "warmup_limit"):
        warm = reason == "warmup_limit"
        why = (
            "Аккаунт на прогреве, поэтому лимит ниже обычного"
            if warm
            else "Дневной лимит аккаунта исчерпан"
        )
        count = f" ({sent} из {limit} за сегодня)" if sent is not None and limit else ""
        return _note(
            reason,
            "warn",
            f"Лимит отправки {name} на сегодня достигнут",
            f"{why}{count}. Это защита от блокировки. Остаток уйдёт завтра после 00:00 "
            "автоматически; чтобы отправить быстрее, подключите ещё один аккаунт.",
        )
    return _note(
        "account_unavailable",
        "warn",
        f"Аккаунт {name} сейчас недоступен",
        "Диспетчер ждёт, пока аккаунт снова станет готов к отправке.",
    )


def _block_note(error: str | None) -> dict[str, Any] | None:
    """Блокировка, о которой сообщил сам диспетчер (то, чего нет в БД аккаунтов)."""
    if not error:
        return None
    if error.startswith("FloodWait"):
        wait = "".join(ch for ch in error if ch.isdigit())
        tail = f" (примерно {wait} сек.)" if wait else ""
        return _note(
            "flood_wait",
            "warn",
            "Telegram просит подождать",
            f"Telegram временно ограничил отправку{tail}. Диспетчер подождёт и "
            "продолжит сам, делать ничего не нужно.",
        )
    if "MAX" in error:
        return _note(
            "no_max",
            "err",
            "MAX не подключён",
            "Для отправки в MAX нужен личный аккаунт MAX или MAX-бот, но ни того, "
            "ни другого нет. Подключите один из них — очередь продолжится сама.",
        )
    return _note("blocked", "warn", "Отправка приостановлена", error)


def explain_queue(
    campaign: dict[str, Any],
    *,
    pending: int,
    now: datetime,
    heartbeat_at: str | None,
    block_error: str | None,
    block_at: str | None,
    channel_avail: dict[str, dict[str, Any]],
    ahead: int,
    send_interval: float,
) -> dict[str, Any] | None:
    """Главная причина ожидания рассылки или None, если пояснять нечего.

    Порядок важен: от «сообщения не идут совсем» к «идут, но не сразу».
    channel_avail: {"tg": explain_mailing_account_availability(...), ...}.
    """
    status = campaign.get("status")
    if status == "scheduled":
        when = campaign.get("scheduled_at")
        return _note(
            "scheduled",
            "info",
            "Ждёт времени старта",
            "Рассылка запланирована, до назначенного времени ничего не отправляется"
            + (f" (старт {str(when).replace('T', ' ')[:16]})." if when else "."),
        )
    if status != "sending" or pending <= 0:
        return None

    age = _age_seconds(heartbeat_at, now)
    if age is None or age > HEARTBEAT_STALE_SECONDS:
        return _note(
            "dispatcher_offline",
            "err",
            "Сервис отправки не отвечает",
            "Сообщения сейчас не уходят. Очередь сохранена и продолжится, когда сервис "
            "отправки снова запустится. Если так дольше нескольких минут — сообщите администратору.",
        )

    channels = [c.strip() for c in str(campaign.get("delivery_channels") or campaign.get("channels") or "tg").split(",") if c.strip()]
    for channel in channels:
        note = _account_note(channel, channel_avail.get(channel) or {"available": True})
        if note:
            return note

    block_age = _age_seconds(block_at, now)
    if block_error and block_age is not None and block_age <= BLOCK_FRESH_SECONDS:
        note = _block_note(block_error)
        if note:
            return note

    eta = pending * (send_interval + PER_MESSAGE_OVERHEAD_SECONDS)
    if ahead > 0:
        wait = (ahead + pending) * (send_interval + PER_MESSAGE_OVERHEAD_SECONDS)
        return _note(
            "queued_behind",
            "info",
            "Стоит в очереди за другими рассылками",
            f"Перед этой рассылкой ещё {ahead} сообщений из других рассылок. Они уходят "
            "по порядку, по одному, чтобы Telegram не заблокировал аккаунт. "
            f"Ожидаемое завершение: {format_duration(wait)}.",
            wait,
        )
    return _note(
        "sending",
        "info",
        "Идёт отправка",
        f"Сообщения уходят по одному с паузой (защита от блокировки). "
        f"Осталось {pending}, это {format_duration(eta)}.",
        eta,
    )
