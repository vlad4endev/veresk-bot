# veresk-bot -- documentation

Бот и админка цветочного салона Veresk: клиенты из Posiflora, рассылки и автопоздравления через Telegram и MAX.

This directory is a wiki maintained by an LLM: linked markdown pages, nothing outside the
repository. The rules are in [`CLAUDE.md`](CLAUDE.md).

## Start here

1. [[telegram-recipient-lookup]] -- как рассылка находит получателей и что делать, если их нет в Telegram

Wiki растёт по мере работы: страницы появляются там, где меняется код.

---

## concepts

_Пока пусто._

## architecture

_Пока пусто._

## subsystems

- [[telegram-recipient-lookup]] -- поиск получателей в Telegram, фолбэк на MAX, экран проверки
- [[campaign-status-and-retry]] -- статусы рассылки, повтор неудачных, почему рассылка ждёт
- [[clients-list]] -- список клиентов: фильтры, порядок, «Показать ещё», вёрстка

## decisions

_Пока пусто._

## reference

_Пока пусто._

## operations

_Пока пусто._

## history

_Пока пусто._

---

## Using this wiki

```
/docs-sync     right after a deploy or release -- reads only what changed since verified_at
/docs-lint     integrity check (orphans, broken links, broken sources, stale, unverified)
/docs-query    ask the docs. If it is not there, the answer says so
/docs-status   commits not yet reflected, stale pages, recent work
```

Every page carries `verified_at`, the commit it was checked against. Change code, run
`/docs-sync`.
