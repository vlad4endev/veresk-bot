"""Заглушка telethon для тестов: в окружении без библиотеки (общая для всех тестов)."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace


def install() -> None:
    try:
        import telethon  # noqa: F401
        return
    except ImportError:
        pass
    mods = {
        name: sys.modules.get(name) or types.ModuleType(name)
        for name in (
            "telethon",
            "telethon.tl",
            "telethon.tl.functions",
            "telethon.tl.functions.contacts",
            "telethon.tl.types",
        )
    }
    mods["telethon.tl.functions.contacts"].ImportContactsRequest = lambda c: ("import", c)
    mods["telethon.tl.types"].InputPhoneContact = lambda **kw: SimpleNamespace(**kw)
    sys.modules.update(mods)
