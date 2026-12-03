# Work log

Append-only. Newest entries at the bottom.

---

## [2026-12-02] setup | docs/ wiki scaffolded

- Categories: concepts - architecture - subsystems - decisions - reference - operations - history
- Baseline commit: `db2e3fc`
- Created: `docs/{CLAUDE,index,log}.md`, `raw/`, 4 `.claude/commands/docs-*`,
  and `.claude/scripts/docs-lint.py`

- 2026-12-02: запущен в режиме grow. Написана страница [[telegram-recipient-lookup]]
  (поиск получателей в Telegram) по коду `veresk_bot/senders/` и `veresk_bot/mailing_db.py`; остальное не обследовано.
- 2026-12-02: страница [[campaign-status-and-retry]] (статус «Не доставлена»/«Частично», повтор неудачных).
- 2026-12-03: страница [[clients-list]] (наведён порядок в списке клиентов); в [[campaign-status-and-retry]] добавлен раздел «Почему рассылка ждёт».
- 2026-12-03: [[telegram-recipient-lookup]] — поиск по номеру переведён на `contacts.resolvePhone`
  (без импорта в контакты), дневной лимит проверок на аккаунт, пауза до полуночи после FloodWait.
