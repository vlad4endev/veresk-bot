"""Telethon userbot: отправка с личных Telegram-аккаунтов."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import uuid
from dataclasses import dataclass, field
from datetime import timezone
from pathlib import Path
from typing import Any

import runtime_settings
from config import SESSIONS_DIR, TELEGRAM_API_HASH, TELEGRAM_API_ID
from senders.base import SendResult

logger = logging.getLogger(__name__)

# phone → pending Telethon client during login flow
_pending_logins: dict[str, Any] = {}
# login_id → pending QR login ({client, qr, session_base, ...})
_pending_qr: dict[str, Any] = {}

TELETHON_MISSING_DETAIL = (
    "Библиотека Telethon не установлена в окружении сервера. "
    "Выполните: pip install telethon==1.36.0 и перезапустите админку."
)


def _telethon_missing_error(**extra: Any) -> dict[str, Any]:
    return {
        "ok": False,
        "error": "telethon_missing",
        "detail": TELETHON_MISSING_DETAIL,
        **extra,
    }


def is_telethon_installed() -> bool:
    try:
        import telethon  # noqa: F401

        return True
    except ImportError:
        return False


def get_api_credentials() -> tuple[int, str]:
    """API ID/Hash: сначала значения из админ-панели, затем fallback на .env."""
    raw_id = runtime_settings.get("telegram_api_id")
    raw_hash = runtime_settings.get("telegram_api_hash")
    api_id = 0
    if raw_id:
        try:
            api_id = int(raw_id)
        except (TypeError, ValueError):
            api_id = 0
    api_hash = str(raw_hash).strip() if raw_hash else ""
    if api_id and api_hash:
        return api_id, api_hash
    return TELEGRAM_API_ID, TELEGRAM_API_HASH


def _normalize_phone(phone: str) -> str:
    """Любой формат (в т.ч. +7(999)999-99-99 из базы) → +79999999999."""
    digits = re.sub(r"\D", "", phone.strip())
    if len(digits) == 10:
        digits = "7" + digits
    if len(digits) == 11 and digits[0] == "8":
        digits = "7" + digits[1:]
    return f"+{digits}" if digits else phone.strip()


def sessions_path() -> Path:
    path = Path(SESSIONS_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def is_telethon_configured() -> bool:
    api_id, api_hash = get_api_credentials()
    return bool(api_id and api_hash)


def make_telegram_client(session_base: str) -> Any:
    """Telethon-клиент с авто-reconnect, чтобы сессия не умирала на сетевом сбое."""
    from telethon import TelegramClient

    from telegram_proxy import ensure_proxy_running, telethon_proxy

    api_id, api_hash = get_api_credentials()
    # Если прокси включён — поднимаем sing-box до connect()
    try:
        ensure_proxy_running()
    except Exception:
        logger.debug("ensure_proxy_running before Telethon failed", exc_info=True)
    proxy = telethon_proxy()
    kwargs: dict[str, Any] = {
        "connection_retries": 5,
        "retry_delay": 1,
        "auto_reconnect": True,
        "request_retries": 3,
        "timeout": 20,
        "flood_sleep_threshold": 60,
    }
    if proxy is not None:
        kwargs["proxy"] = proxy
    return TelegramClient(session_base, api_id, api_hash, **kwargs)


async def start_telegram_login(phone: str) -> dict[str, Any]:
    """Шаг 1: отправить код на номер. Возвращает {ok, phone} или {ok:false, error}."""
    if not is_telethon_configured():
        return {
            "ok": False,
            "error": "TELEGRAM_API_ID / TELEGRAM_API_HASH не заданы — укажите их в настройках",
        }
    try:
        import telethon  # noqa: F401
    except ImportError:
        return _telethon_missing_error()

    phone_norm = _normalize_phone(phone)
    digits_only = re.sub(r"\D", "", phone_norm)
    session_name = sessions_path() / f"acc_{digits_only}"

    # Закрыть предыдущую незавершённую попытку для этого номера
    old = _pending_logins.pop(phone_norm, None)
    if old:
        try:
            await old["client"].disconnect()
        except Exception:
            pass

    client = make_telegram_client(str(session_name))
    await client.connect()
    if await client.is_user_authorized():
        me = await client.get_me()
        session_file = str(sessions_path() / f"acc_{digits_only}.session")
        label = ""
        if me:
            label = " ".join(
                filter(
                    None,
                    [getattr(me, "first_name", None), getattr(me, "last_name", None)],
                )
            ) or phone_norm
        await client.disconnect()
        return {
            "ok": True,
            "phone": phone_norm,
            "already_authorized": True,
            "session_file": session_file,
            "label": label or phone_norm,
            "tg_id": getattr(me, "id", None) if me else None,
        }

    try:
        sent = await client.send_code_request(phone_norm)
    except Exception as exc:
        await client.disconnect()
        logger.exception("Telethon send_code_request failed")
        return {"ok": False, "error": _friendly_telethon_error(exc)}

    phone_code_hash = getattr(sent, "phone_code_hash", None) or ""
    code_type = type(getattr(sent, "type", None)).__name__ if sent else None
    _pending_logins[phone_norm] = {
        "client": client,
        "phone_code_hash": phone_code_hash,
        "code_type": code_type,
    }
    hint = _code_delivery_hint(code_type)
    logger.info("Telegram login code requested for %s via %s", phone_norm, code_type)
    return {
        "ok": True,
        "phone": phone_norm,
        "need_code": True,
        "code_type": code_type,
        "code_hint": hint,
        "detail": hint,
    }


def _code_delivery_hint(code_type: str | None, *, resent: bool = False) -> str:
    """Куда Telegram реально отправил код.

    С 18.02.2023 Telegram не шлёт SMS-коды в сторонние клиенты (Telethon) —
    только в официальное приложение. force_sms / ResendCodeRequest это не обходят.
    """
    name = (code_type or "").lower()
    prefix = "Код отправлен повторно. " if resent else ""
    if "app" in name:
        return (
            f"{prefix}"
            "Откройте Telegram на телефоне → чат «Telegram» (служебные сообщения) — "
            "код там. SMS для входа через админку Telegram больше не присылает "
            "(политика API с 2023 года)."
        )
    if "sms" in name or "fragment" in name or "firebase" in name:
        return f"{prefix}Код отправлен по SMS на этот номер. Проверьте SMS и папку «Спам»."
    if "call" in name or "flash" in name or "missed" in name:
        return (
            f"{prefix}"
            "Код придёт звонком / пропущенным вызовом — последние цифры номера и есть код."
        )
    if "email" in name:
        return f"{prefix}Код отправлен на email, привязанный к аккаунту Telegram."
    return (
        f"{prefix}"
        "Откройте приложение Telegram → чат «Telegram». "
        "SMS с кодом для сторонних клиентов (как эта админка) Telegram не отправляет."
    )


def _friendly_telethon_error(exc: BaseException) -> str:
    name = type(exc).__name__
    msg = str(exc)
    msg_l = msg.lower()
    if (
        "SendCodeUnavailable" in name
        or "all available options" in msg_l
        or "caused by ResendCodeRequest" in msg
    ):
        return (
            "Другой способ доставки недоступен (SMS Telegram не шлёт в админку). "
            "Код уже должен быть в приложении Telegram → чат «Telegram». "
            "Закройте это окно и введите код оттуда — не нажимайте повторную отправку."
        )
    if "PhoneCodeInvalid" in name or "phone code entered was invalid" in msg_l:
        return (
            "Неверный код. Запросите новый кнопкой «Получить код» "
            "и введите свежий код из чата «Telegram» в приложении."
        )
    if "PhoneCodeExpired" in name or "expired" in msg_l:
        return "Код устарел. Нажмите «Получить код» ещё раз и введите новый."
    if "FloodWait" in name:
        wait = getattr(exc, "seconds", None)
        return (
            f"Слишком много попыток. Подождите {wait} сек. и попробуйте снова."
            if wait
            else "Слишком много попыток. Подождите немного и попробуйте снова."
        )
    if "PhoneNumberInvalid" in name:
        return "Неверный номер телефона. Укажите в формате +79001234567."
    if "PhoneNumberBanned" in name:
        return "Этот номер заблокирован в Telegram."
    if "SessionPasswordNeeded" in name:
        return "Нужен пароль 2FA"
    return msg


async def resend_telegram_login_code(phone: str) -> dict[str, Any]:
    """Повторная отправка кода (Telegram сам выбирает канал; SMS в сторонние клиенты обычно недоступны)."""
    if not is_telethon_configured():
        return {
            "ok": False,
            "error": "TELEGRAM_API_ID / TELEGRAM_API_HASH не заданы — укажите их в настройках",
        }
    phone_norm = _normalize_phone(phone)
    pending = _pending_logins.get(phone_norm)
    if not pending:
        return {
            "ok": False,
            "error": "Сначала запросите код для этого номера (кнопка «Получить код»)",
        }
    # Если код уже ушёл в App — повтор почти всегда даёт SendCodeUnavailable.
    prev_type = str(pending.get("code_type") or "").lower()
    if "app" in prev_type:
        return {
            "ok": False,
            "error": (
                "Код уже отправлен в приложение Telegram (чат «Telegram»). "
                "SMS недоступны — введите код из приложения. "
                "Если кода нет: подождите 1–2 минуты или нажмите «Получить код» заново."
            ),
            "code_type": pending.get("code_type"),
            "code_hint": _code_delivery_hint(pending.get("code_type")),
        }
    client = pending["client"]
    phone_code_hash = pending.get("phone_code_hash") or ""
    if not phone_code_hash:
        return {"ok": False, "error": "Нет phone_code_hash — запросите код заново"}
    try:
        from telethon.tl.functions.auth import ResendCodeRequest
    except ImportError:
        return _telethon_missing_error()
    try:
        sent = await client(ResendCodeRequest(phone_norm, phone_code_hash))
    except Exception as exc:
        logger.exception("Telethon ResendCodeRequest failed")
        return {"ok": False, "error": _friendly_telethon_error(exc)}

    new_hash = getattr(sent, "phone_code_hash", None) or phone_code_hash
    code_type = type(getattr(sent, "type", None)).__name__ if sent else None
    pending["phone_code_hash"] = new_hash
    pending["code_type"] = code_type
    hint = _code_delivery_hint(code_type, resent=True)
    logger.info("Telegram login code resent for %s via %s", phone_norm, code_type)
    return {
        "ok": True,
        "phone": phone_norm,
        "need_code": True,
        "code_type": code_type,
        "code_hint": hint,
        "detail": hint,
        "resent": True,
    }


async def confirm_telegram_login(
    phone: str,
    code: str,
    *,
    password: str | None = None,
) -> dict[str, Any]:
    """Шаг 2: подтвердить код (и 2FA пароль при необходимости)."""
    phone_norm = _normalize_phone(phone)
    pending = _pending_logins.get(phone_norm)
    if pending is None:
        return {
            "ok": False,
            "error": "Сначала запросите код для этого номера (кнопка «Получить код»)",
            "need_new_code": True,
        }

    # Совместимость: раньше хранили сам client
    if isinstance(pending, dict):
        client = pending["client"]
        phone_code_hash = pending.get("phone_code_hash") or None
    else:
        client = pending
        phone_code_hash = None

    try:
        from telethon.errors import (
            PhoneCodeExpiredError,
            PhoneCodeInvalidError,
            SessionPasswordNeededError,
        )
    except ImportError:
        return _telethon_missing_error()

    code_clean = re.sub(r"\D", "", (code or "").strip())
    if not code_clean and not password:
        return {"ok": False, "error": "Введите код из Telegram"}

    try:
        if password and not code_clean:
            await client.sign_in(password=password)
        else:
            kwargs: dict[str, Any] = {}
            if phone_code_hash:
                kwargs["phone_code_hash"] = phone_code_hash
            await client.sign_in(phone_norm, code_clean, **kwargs)
    except SessionPasswordNeededError:
        if not password:
            return {"ok": False, "need_2fa": True, "error": "Нужен пароль 2FA"}
        try:
            await client.sign_in(password=password)
        except Exception as exc:
            return {"ok": False, "error": f"2FA: {_friendly_telethon_error(exc)}"}
    except (PhoneCodeInvalidError, PhoneCodeExpiredError) as exc:
        return {
            "ok": False,
            "error": _friendly_telethon_error(exc),
            "need_new_code": True,
        }
    except Exception as exc:
        logger.exception("Telethon sign_in failed")
        return {
            "ok": False,
            "error": _friendly_telethon_error(exc),
            "need_new_code": "invalid" in str(exc).lower() or "expired" in str(exc).lower(),
        }

    me = await client.get_me()
    digits_only = re.sub(r"\D", "", phone_norm)
    session_file = str(sessions_path() / f"acc_{digits_only}.session")
    label = ""
    if me:
        label = " ".join(
            filter(None, [getattr(me, "first_name", None), getattr(me, "last_name", None)])
        ) or phone_norm
    await client.disconnect()
    _pending_logins.pop(phone_norm, None)

    return {
        "ok": True,
        "phone": phone_norm,
        "session_file": session_file,
        "label": label or phone_norm,
        "tg_id": getattr(me, "id", None) if me else None,
    }


async def cancel_telegram_login(phone: str) -> None:
    phone_norm = _normalize_phone(phone)
    pending = _pending_logins.pop(phone_norm, None)
    if not pending:
        return
    client = pending["client"] if isinstance(pending, dict) else pending
    try:
        await client.disconnect()
    except Exception:
        pass


def _qr_expires_iso(expires: Any) -> str | None:
    if expires is None:
        return None
    try:
        if getattr(expires, "tzinfo", None) is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return expires.astimezone(timezone.utc).isoformat()
    except Exception:
        return str(expires)


async def _finalize_authorized_client(
    client: Any,
    *,
    session_base: str,
) -> dict[str, Any]:
    """Сохранить авторизованный клиент как acc_{phone}.session и вернуть метаданные."""
    me = await client.get_me()
    raw_phone = getattr(me, "phone", None) if me else None
    phone_norm = _normalize_phone(f"+{raw_phone}" if raw_phone else "")
    digits_only = re.sub(r"\D", "", phone_norm) or "unknown"
    label = ""
    if me:
        label = " ".join(
            filter(
                None,
                [getattr(me, "first_name", None), getattr(me, "last_name", None)],
            )
        ) or phone_norm
    tg_id = getattr(me, "id", None) if me else None
    await client.disconnect()

    target_base = str(sessions_path() / f"acc_{digits_only}")
    session_file = f"{target_base}.session"
    if session_base != target_base:
        for suffix in (".session", ".session-journal"):
            src = Path(f"{session_base}{suffix}")
            dst = Path(f"{target_base}{suffix}")
            try:
                if src.exists():
                    if dst.exists():
                        dst.unlink()
                    src.replace(dst)
            except OSError:
                logger.warning("Не удалось переименовать session %s → %s", src, dst)

    return {
        "ok": True,
        "phone": phone_norm or None,
        "session_file": session_file,
        "label": label or phone_norm or "Telegram",
        "tg_id": tg_id,
    }


async def _qr_background_wait(login_id: str) -> None:
    """Держим wait() активным, пока пользователь сканирует QR (требование Telethon)."""
    pending = _pending_qr.get(login_id)
    if not pending:
        return
    qr = pending.get("qr")
    client = pending.get("client")
    if not qr or not client:
        pending["status"] = "error"
        pending["error"] = "QR-сессия повреждена"
        return
    try:
        from telethon.errors import SessionPasswordNeededError
    except ImportError:
        pending["status"] = "error"
        pending["error"] = TELETHON_MISSING_DETAIL
        return

    try:
        # timeout=None → ждать до expires токена; handler висит всё это время
        await qr.wait()
        pending["status"] = "ready"
        logger.info("Telegram QR scan accepted id=%s", login_id)
    except SessionPasswordNeededError:
        pending["need_2fa"] = True
        pending["status"] = "need_2fa"
        logger.info("Telegram QR needs 2FA id=%s", login_id)
    except asyncio.TimeoutError:
        pending["status"] = "expired"
        pending["error"] = "QR истёк — нажмите «Обновить QR»"
    except asyncio.CancelledError:
        pending["status"] = "cancelled"
        raise
    except Exception as exc:
        pending["status"] = "error"
        pending["error"] = _friendly_telethon_error(exc)
        logger.exception("Telegram QR background wait failed id=%s", login_id)


def _start_qr_wait_task(login_id: str) -> None:
    pending = _pending_qr.get(login_id)
    if not pending:
        return
    old = pending.get("task")
    if old and not old.done():
        old.cancel()
    pending["status"] = "waiting"
    pending["need_2fa"] = False
    pending["error"] = None
    pending["result"] = None
    pending["task"] = asyncio.create_task(
        _qr_background_wait(login_id), name=f"tg-qr-{login_id}"
    )


async def start_telegram_qr_login() -> dict[str, Any]:
    """Старт входа по QR (без SMS/кода) — как в Telegram Desktop."""
    if not is_telethon_configured():
        return {
            "ok": False,
            "error": "TELEGRAM_API_ID / TELEGRAM_API_HASH не заданы — укажите их в настройках",
        }
    try:
        import telethon  # noqa: F401
    except ImportError:
        return _telethon_missing_error()

    login_id = uuid.uuid4().hex[:16]
    session_base = str(sessions_path() / f"qr_{login_id}")
    client = make_telegram_client(session_base)
    try:
        await client.connect()
        if await client.is_user_authorized():
            result = await _finalize_authorized_client(client, session_base=session_base)
            return {**result, "already_authorized": True, "login_id": login_id}
        qr = await client.qr_login()
    except Exception as exc:
        try:
            await client.disconnect()
        except Exception:
            pass
        remove_session_file(session_base + ".session")
        logger.exception("Telegram QR login start failed")
        return {"ok": False, "error": _friendly_telethon_error(exc)}

    _pending_qr[login_id] = {
        "client": client,
        "qr": qr,
        "session_base": session_base,
        "need_2fa": False,
        "status": "waiting",
        "error": None,
        "result": None,
        "task": None,
    }
    _start_qr_wait_task(login_id)
    logger.info("Telegram QR login started id=%s", login_id)
    return {
        "ok": True,
        "login_id": login_id,
        "url": qr.url,
        "expires_at": _qr_expires_iso(getattr(qr, "expires", None)),
        "detail": (
            "Откройте Telegram на телефоне → Настройки → Устройства → "
            "Подключить устройство → наведите камеру на QR."
        ),
    }


async def refresh_telegram_qr_login(login_id: str) -> dict[str, Any]:
    """Обновить истёкший QR и снова слушать скан."""
    key = str(login_id or "").strip()
    pending = _pending_qr.get(key)
    if not pending:
        return {"ok": False, "error": "QR-сессия не найдена — нажмите «Войти по QR» снова"}
    qr = pending.get("qr")
    if not qr:
        return {"ok": False, "error": "QR-сессия повреждена — начните заново"}
    try:
        await qr.recreate()
    except Exception as exc:
        logger.exception("Telegram QR recreate failed")
        return {"ok": False, "error": _friendly_telethon_error(exc)}
    _start_qr_wait_task(key)
    return {
        "ok": True,
        "login_id": key,
        "url": qr.url,
        "expires_at": _qr_expires_iso(getattr(qr, "expires", None)),
    }


async def poll_telegram_qr_login(login_id: str, *, timeout: float = 2.5) -> dict[str, Any]:
    """Статус QR-входа. wait() идёт в фоне — здесь только читаем результат."""
    del timeout  # совместимость сигнатуры; ожидание больше не здесь
    key = str(login_id or "").strip()
    pending = _pending_qr.get(key)
    if not pending:
        # Возможно, скан уже прошёл, а UI не успел — подхватим qr_*.session с диска
        recovered = await recover_authorized_qr_sessions()
        if recovered:
            return {**recovered[0], "login_id": key, "recovered": True}
        return {"ok": False, "error": "QR-сессия не найдена — нажмите «Войти по QR» снова"}

    client = pending.get("client")
    status = str(pending.get("status") or "waiting")

    # Фоллбек: клиент уже авторизован, а статус ещё waiting
    if status == "waiting" and client is not None:
        try:
            if await client.is_user_authorized():
                pending["status"] = "ready"
                status = "ready"
        except Exception:
            logger.debug("QR poll is_user_authorized check failed", exc_info=True)

    if status == "need_2fa" or pending.get("need_2fa"):
        return {
            "ok": False,
            "need_2fa": True,
            "login_id": key,
            "error": "Нужен пароль двухфакторной защиты Telegram",
        }

    if status == "ready":
        taken = _pending_qr.pop(key, None) or pending
        task = taken.get("task")
        if task and not task.done():
            task.cancel()
        try:
            if taken.get("result"):
                result = taken["result"]
            else:
                result = await _finalize_authorized_client(
                    taken["client"], session_base=taken["session_base"]
                )
                taken["result"] = result
        except Exception as exc:
            logger.exception("Telegram QR finalize failed")
            # вернём pending обратно, чтобы можно было повторить poll/2fa
            _pending_qr[key] = taken
            taken["status"] = "error"
            taken["error"] = _friendly_telethon_error(exc)
            return {"ok": False, "error": _friendly_telethon_error(exc)}
        return {**result, "login_id": key}

    if status in ("expired", "error"):
        return {
            "ok": False,
            "error": pending.get("error")
            or ("QR истёк — нажмите «Обновить QR»" if status == "expired" else "Ошибка QR-входа"),
            "login_id": key,
            "expired": status == "expired",
        }

    qr = pending.get("qr")
    return {
        "ok": True,
        "pending": True,
        "login_id": key,
        "url": getattr(qr, "url", None) if qr else None,
        "expires_at": _qr_expires_iso(getattr(qr, "expires", None)) if qr else None,
    }


async def confirm_telegram_qr_2fa(login_id: str, password: str) -> dict[str, Any]:
    """Подтвердить 2FA после успешного скана QR."""
    key = str(login_id or "").strip()
    pending = _pending_qr.get(key)
    if not pending:
        return {"ok": False, "error": "QR-сессия не найдена — начните вход по QR заново"}
    pwd = (password or "").strip()
    if not pwd:
        return {"ok": False, "need_2fa": True, "error": "Введите пароль 2FA"}
    client = pending["client"]
    try:
        await client.sign_in(password=pwd)
    except Exception as exc:
        return {"ok": False, "need_2fa": True, "error": f"2FA: {_friendly_telethon_error(exc)}"}

    taken = _pending_qr.pop(key, None) or pending
    task = taken.get("task")
    if task and not task.done():
        task.cancel()
    result = await _finalize_authorized_client(
        client, session_base=taken["session_base"]
    )
    return {**result, "login_id": key}


async def cancel_telegram_qr_login(login_id: str | None = None) -> None:
    """Отменить одну или все незавершённые QR-сессии."""
    if login_id:
        keys = [str(login_id).strip()]
    else:
        keys = list(_pending_qr.keys())
    for key in keys:
        pending = _pending_qr.pop(key, None)
        if not pending:
            continue
        task = pending.get("task")
        if task and not task.done():
            task.cancel()
        client = pending.get("client")
        session_base = str(pending.get("session_base") or "")
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass
        if session_base:
            remove_session_file(session_base + ".session")


# Бюджет на один файл при recovery — иначе GET /accounts зависает на мёртвых qr_*.
_RECOVER_CONNECT_TIMEOUT = 8.0
_RECOVER_TOTAL_BUDGET = 20.0


async def recover_authorized_qr_sessions() -> list[dict[str, Any]]:
    """Подхватить qr_/acc_ сессии, уже авторизованные, но не зарегистрированные в UI.

    Каждый connect ограничен таймаутом; общий бюджет — чтобы список аккаунтов
    в админке не зависал на незавершённых QR-файлах.
    """
    if not is_telethon_configured():
        return []
    try:
        from telethon import TelegramClient
    except ImportError:
        return []

    known: set[str] = set()
    try:
        from mailing_db import list_send_accounts

        for row in await list_send_accounts():
            sf = str(row.get("session_file") or "").strip()
            if sf:
                known.add(sf)
                # также без суффикса
                if sf.endswith(".session"):
                    known.add(sf)
                else:
                    known.add(sf + ".session")
    except Exception:
        logger.debug("list_send_accounts for QR recover failed", exc_info=True)

    recovered: list[dict[str, Any]] = []
    paths = list(sessions_path().glob("qr_*.session")) + list(
        sessions_path().glob("acc_*.session")
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _RECOVER_TOTAL_BUDGET
    for path in sorted(set(paths)):
        if loop.time() >= deadline:
            logger.warning(
                "QR session recovery budget exhausted (%ss) — remaining files skipped",
                _RECOVER_TOTAL_BUDGET,
            )
            break
        session_file = str(path)
        if session_file in known:
            continue
        base = session_file[:-8] if session_file.endswith(".session") else session_file
        if f"{base}.session" in known or base in known:
            continue
        client = make_telegram_client(base)
        try:
            await asyncio.wait_for(
                client.connect(), timeout=_RECOVER_CONNECT_TIMEOUT
            )
            if not await asyncio.wait_for(
                client.is_user_authorized(), timeout=_RECOVER_CONNECT_TIMEOUT
            ):
                await client.disconnect()
                # Битый незавершённый qr_ можно оставить — cancel почистит
                continue
            result = await _finalize_authorized_client(client, session_base=base)
            if result.get("ok"):
                recovered.append(result)
                logger.info(
                    "Recovered authorized Telegram session → %s",
                    result.get("session_file"),
                )
        except asyncio.TimeoutError:
            logger.warning(
                "Telegram session recover timed out for %s (>%ss)",
                path.name,
                _RECOVER_CONNECT_TIMEOUT,
            )
            try:
                await client.disconnect()
            except Exception:
                pass
        except Exception:
            logger.exception("Failed recovering Telegram session %s", path)
            try:
                await client.disconnect()
            except Exception:
                pass
    return recovered


def _telegram_auth_error(exc: BaseException) -> str | None:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    if any(
        token in name or token in msg
        for token in (
            "authkeyunregistered",
            "authkeyduplicated",
            "sessionrevoked",
            "sessionexpired",
            "userdeactivated",
        )
    ):
        return "Сессия не авторизована — переподключите аккаунт"
    return None


async def check_telegram_session(session_file: str) -> dict[str, Any]:
    """Проверить, что .session живая и авторизована (полный коннект)."""
    if not is_telethon_configured():
        return {
            "ok": False,
            "authorized": False,
            "fatal": True,
            "error": "TELEGRAM_API_ID / TELEGRAM_API_HASH не заданы",
        }
    if not session_file:
        return {
            "ok": False,
            "authorized": False,
            "fatal": True,
            "error": "session_file пустой",
        }

    session_path = Path(session_file)
    base = str(session_path)
    if base.endswith(".session"):
        base = base[:-8]
    # Telethon пишет рядом .session; без файла коннекта нет
    if not Path(f"{base}.session").exists() and not session_path.exists():
        return {
            "ok": False,
            "authorized": False,
            "fatal": True,
            "error": "Файл сессии не найден — переподключите аккаунт",
        }

    try:
        from senders.telegram_chat import telegram_session
    except ImportError:
        pass
    else:
        try:
            async with telegram_session(session_file) as client:
                me = await asyncio.wait_for(client.get_me(), timeout=20)
                username = getattr(me, "username", None) if me else None
                first = getattr(me, "first_name", None) if me else None
                last = getattr(me, "last_name", None) if me else None
                label = " ".join(filter(None, [first, last])) or None
                return {
                    "ok": True,
                    "authorized": True,
                    "fatal": False,
                    "tg_id": getattr(me, "id", None) if me else None,
                    "username": username,
                    "label": label,
                    "phone": getattr(me, "phone", None) if me else None,
                }
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "authorized": False,
                "fatal": False,
                "error": "Таймаут подключения к Telegram",
            }
        except Exception as exc:
            auth_err = _telegram_auth_error(exc)
            if auth_err or "не авторизована" in str(exc).lower():
                return {
                    "ok": False,
                    "authorized": False,
                    "fatal": True,
                    "error": auth_err or str(exc),
                }
            logger.warning("check_telegram_session pool failed: %s", exc)
            return {"ok": False, "authorized": False, "fatal": False, "error": str(exc)}

    try:
        from telethon import TelegramClient  # noqa: F401
    except ImportError:
        return {
            "ok": False,
            "authorized": False,
            "fatal": True,
            "error": "telethon_missing",
            "detail": TELETHON_MISSING_DETAIL,
        }

    client = make_telegram_client(base)
    try:
        await asyncio.wait_for(client.connect(), timeout=20)
        authorized = await client.is_user_authorized()
        if not authorized:
            return {
                "ok": False,
                "authorized": False,
                "fatal": True,
                "error": "Сессия не авторизована — переподключите аккаунт",
            }
        me = await asyncio.wait_for(client.get_me(), timeout=20)
        username = getattr(me, "username", None) if me else None
        first = getattr(me, "first_name", None) if me else None
        last = getattr(me, "last_name", None) if me else None
        label = " ".join(filter(None, [first, last])) or None
        return {
            "ok": True,
            "authorized": True,
            "fatal": False,
            "tg_id": getattr(me, "id", None) if me else None,
            "username": username,
            "label": label,
            "phone": getattr(me, "phone", None) if me else None,
        }
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "authorized": False,
            "fatal": False,
            "error": "Таймаут подключения к Telegram",
        }
    except Exception as exc:
        auth_err = _telegram_auth_error(exc)
        logger.warning("check_telegram_session failed: %s", exc)
        return {
            "ok": False,
            "authorized": False,
            "fatal": bool(auth_err),
            "error": auth_err or str(exc),
        }
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def remove_session_file(session_file: str) -> None:
    """Удалить файл сессии Telethon (и journal, если есть)."""
    if not session_file:
        return
    path = Path(session_file)
    candidates = [path]
    if path.suffix == ".session":
        candidates.append(Path(str(path) + "-journal"))
    else:
        candidates.append(Path(str(path) + ".session"))
        candidates.append(Path(str(path) + ".session-journal"))
    for p in candidates:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            logger.warning("Не удалось удалить session file %s", p)


NOT_FOUND_STATUS = "not_found"
USER_NOT_FOUND_ERROR = "Не удалось найти пользователя в Telegram"
IMPORT_LIMIT_ERROR = (
    "Не удалось найти пользователя в Telegram: "
    "лимит импорта контактов, повторите позже"
)


# Ответы Telegram «такого номера нет»: номер не зарегистрирован, скрыт
# приватностью или записан неверно. Это не ошибка аккаунта.
_PHONE_ABSENT_ERRORS = frozenset({"PHONE_NOT_OCCUPIED", "PHONE_NUMBER_INVALID"})


class PhoneLookupFlood(Exception):
    """Telegram попросил подождать с поиском по номеру (FloodWait)."""

    def __init__(self, seconds: int):
        super().__init__(f"FloodWait {seconds}s")
        self.seconds = seconds


def _rpc_code(exc: BaseException) -> str:
    return str(getattr(exc, "message", "") or "").upper()


async def lookup_phone(client: Any, phone_norm: str) -> tuple[Any | None, bool]:
    """Найти пользователя по номеру через contacts.resolvePhone.

    Вернуть (user, known): user — найденный пользователь; known=False — ответ
    неоднозначный (неизвестная ошибка), номер нельзя помечать отсутствующим.
    В отличие от ImportContacts ничего не добавляет в контакты аккаунта и не
    уведомляет человека «ваш контакт теперь в Telegram». Telethon кладёт
    access_hash из ответа в кэш сессии, поэтому потом отправка по id работает.
    FloodWait пробрасывается как PhoneLookupFlood.
    """
    from telethon.errors import FloodWaitError
    from telethon.tl.functions.contacts import ResolvePhoneRequest

    try:
        result = await client(ResolvePhoneRequest(phone=phone_norm.lstrip("+")))
    except FloodWaitError as exc:
        raise PhoneLookupFlood(int(getattr(exc, "seconds", 60) or 60)) from exc
    except Exception as exc:
        if _rpc_code(exc) in _PHONE_ABSENT_ERRORS:
            return None, True
        logger.warning("resolvePhone %s: неожиданный ответ %r", phone_norm, exc)
        return None, False
    users = list(getattr(result, "users", None) or [])
    want = getattr(getattr(result, "peer", None), "user_id", None)
    for user in users:
        if want is None or getattr(user, "id", None) == want:
            return user, True
    return None, True


async def _import_contact_lookup(client: Any, phone_norm: str, name: str) -> tuple[Any | None, str]:
    """Старый путь через ImportContacts — только если resolvePhone не дал ответа."""
    from telethon.tl.functions.contacts import ImportContactsRequest
    from telethon.tl.types import InputPhoneContact

    parts = name.split() if name else []
    contact = InputPhoneContact(
        client_id=0,
        phone=phone_norm,
        first_name=parts[0] if parts else "Клиент",
        last_name=" ".join(parts[1:]),
    )
    result = await client(ImportContactsRequest([contact]))
    if result.users:
        return result.users[0], ""
    if getattr(result, "retry_contacts", None):
        logger.warning("Telegram: лимит ImportContacts для %s", phone_norm)
        return None, IMPORT_LIMIT_ERROR
    return None, USER_NOT_FOUND_ERROR


async def _resolve_telegram_user(
    client: Any,
    *,
    phone_norm: str,
    name: str,
    tg_user_id: int | None,
) -> tuple[Any | None, str]:
    """Найти получателя: по id, затем по телефону. Вернуть (user, причина промаха).

    get_entity(id) работает только если access_hash уже в кэше сессии —
    для id, взятых от другого аккаунта/бота, это почти всегда промах,
    поэтому дальше идём по номеру. FloodWait при поиске пробрасывается
    как PhoneLookupFlood: отправка отложится, а не упадёт.
    """
    if tg_user_id is not None:
        try:
            return await client.get_entity(int(tg_user_id)), ""
        except Exception:
            logger.debug(
                "get_entity(tg_user_id=%s) failed, fallback to phone",
                tg_user_id,
                exc_info=True,
            )
    if not phone_norm:
        return None, USER_NOT_FOUND_ERROR

    user, known = await lookup_phone(client, phone_norm)
    if user:
        return user, ""
    # Номер уже в контактах этого аккаунта — берём из них
    try:
        user = await client.get_entity(phone_norm)
        if user:
            return user, ""
    except Exception:
        logger.debug("get_entity(%s) failed", phone_norm, exc_info=True)
    if known:
        return None, USER_NOT_FOUND_ERROR
    return await _import_contact_lookup(client, phone_norm, name)


# Случайная пауза между номерами: равномерный ритм похож на робота.
LOOKUP_PAUSE_RANGE = (1.5, 4.0)


@dataclass
class PhoneLookupBatch:
    """Итог пакетной проверки номеров.

    found: {phone_norm: tg_id | None} — None значит «нет в Telegram».
    unknown: номера без ответа (не проверены или ответ неоднозначный) —
    их нельзя помечать отсутствующими.
    flood_wait: секунды, если Telegram попросил подождать; проверка остановлена.
    """

    found: dict[str, int | None] = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)
    flood_wait: int | None = None

    @property
    def queried(self) -> int:
        """Сколько запросов к Telegram ушло (для дневного лимита)."""
        return len(self.found) + (1 if self.flood_wait else 0)


async def bulk_resolve_phones(
    client: Any,
    contacts: list[tuple[str, str]],
    *,
    pause_range: tuple[float, float] = LOOKUP_PAUSE_RANGE,
) -> PhoneLookupBatch:
    """Проверить номера по одному через resolvePhone со случайными паузами.

    На первом же FloodWait останавливаемся: остальные номера уходят в unknown.
    Импорт контактов больше не используется — он засорял контакты аккаунта и
    чаще приводил к ограничениям.
    """
    batch = PhoneLookupBatch()
    for idx, (phone_norm, _name) in enumerate(contacts):
        if idx and pause_range[1] > 0:
            await asyncio.sleep(random.uniform(*pause_range))
        try:
            user, known = await lookup_phone(client, phone_norm)
        except PhoneLookupFlood as exc:
            logger.warning("Telegram: FloodWait %ss при проверке номеров", exc.seconds)
            batch.flood_wait = exc.seconds
            batch.unknown.update(p for p, _ in contacts[idx:])
            return batch
        if user is not None and getattr(user, "id", None):
            batch.found[phone_norm] = int(user.id)
        elif known:
            batch.found[phone_norm] = None
        else:
            batch.unknown.add(phone_norm)
    return batch


async def _block_lookups_quietly(account_id: int, seconds: int) -> None:
    try:
        from mailing_db import block_account_lookups

        await block_account_lookups(account_id, seconds)
    except Exception:
        logger.debug("block_account_lookups failed", exc_info=True)


class TelegramUserbotSender:
    """Отправка через одну Telethon-сессию."""

    def __init__(self, session_file: str, account_id: int | None = None):
        self.session_file = session_file
        self.account_id = account_id
        self._client = None

    @property
    def available(self) -> bool:
        return is_telethon_configured() and bool(self.session_file)

    async def send(
        self,
        *,
        phone: str,
        name: str,
        text: str,
        tg_user_id: int | None = None,
        media_path: str | None = None,
    ) -> SendResult:
        if not self.available:
            return SendResult(ok=False, status="failed", error="Telethon не настроен")
        try:
            from telethon.errors import FloodWaitError
            from senders.telegram_chat import telegram_session
        except ImportError:
            return SendResult(ok=False, status="failed", error=TELETHON_MISSING_DETAIL)

        phone_norm = _normalize_phone(phone) if phone else ""
        try:
            async with telegram_session(self.session_file, self.account_id) as client:
                user, miss_reason = await _resolve_telegram_user(
                    client,
                    phone_norm=phone_norm,
                    name=name,
                    tg_user_id=tg_user_id,
                )
                if not user:
                    return SendResult(
                        ok=False,
                        status=NOT_FOUND_STATUS,
                        error=miss_reason,
                    )
                media = (media_path or "").strip()
                if media:
                    from pathlib import Path

                    path = Path(media)
                    if not path.is_file():
                        return SendResult(
                            ok=False,
                            status="failed",
                            error="Файл вложения не найден",
                        )
                    # Telegram caption limit for photos ≈ 1024
                    caption = text or ""
                    if len(caption) <= 1024:
                        await client.send_file(user, str(path), caption=caption or None)
                    else:
                        await client.send_file(user, str(path))
                        await client.send_message(user, caption)
                else:
                    await client.send_message(user, text)
                # Допривяжем tg_user_id к карточке, если узнали
                if phone_norm and getattr(user, "id", None):
                    try:
                        from mailing_db import set_customer_tg_by_phone

                        await set_customer_tg_by_phone(phone_norm, int(user.id))
                    except Exception:
                        logger.debug(
                            "auto-bind tg_user_id after send failed",
                            exc_info=True,
                        )
            return SendResult(ok=True, status="sent")
        except (FloodWaitError, PhoneLookupFlood) as exc:
            wait = int(getattr(exc, "seconds", 60))
            logger.warning("FloodWait %ss for account %s", wait, self.account_id)
            if isinstance(exc, PhoneLookupFlood) and self.account_id is not None:
                await _block_lookups_quietly(self.account_id, wait)
            await asyncio.sleep(min(wait, 120))
            # Не failed: диспетчер оставит pending и повторит позже
            return SendResult(
                ok=False,
                status="deferred",
                error=f"FloodWait {wait}s",
            )
        except Exception as exc:
            logger.exception(
                "Telethon send failed to %s / tg_id=%s", phone_norm, tg_user_id
            )
            return SendResult(ok=False, status="failed", error=str(exc))

    async def resolve_phones(
        self,
        contacts: list[tuple[str, str]],
        *,
        pause_range: tuple[float, float] = LOOKUP_PAUSE_RANGE,
    ) -> PhoneLookupBatch:
        """Пакетная проверка номеров (см. bulk_resolve_phones). Ошибки не бросает."""
        if not self.available or not contacts:
            return PhoneLookupBatch(unknown={p for p, _ in contacts})
        try:
            from senders.telegram_chat import telegram_session

            async with telegram_session(self.session_file, self.account_id) as client:
                return await bulk_resolve_phones(client, contacts, pause_range=pause_range)
        except Exception:
            logger.warning("bulk resolve phones failed", exc_info=True)
            return PhoneLookupBatch(unknown={p for p, _ in contacts})

    async def disconnect(self) -> None:
        from senders.telegram_chat import release_session

        await release_session(
            session_file=self.session_file,
            account_id=self.account_id,
        )
        self._client = None
