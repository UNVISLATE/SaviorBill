# Lua-скрипты

Внешние интеграции (выдача услуг и работа с платёжками) исполняются изолированно
в отдельном процессе `luaworker/` через шину Redis Streams. Ядро не «зашивает»
конкретные интеграции: их поведение описывается Lua-скриптами, привязанными к
услугам и платёжным провайдерам.

Каждый скрипт — Lua-модуль, возвращающий таблицу с функцией `handle(ctx)`:

```lua
local M = {}
function M.handle(ctx)
  -- ...
  return { public = {...}, private = {...} }
end
return M
```

- `public` — данные, которые ядро отдаёт клиенту по API;
- `private` — внутренние данные (видит только система).

Во всех классах скриптов в контексте присутствует объект самого шаблона:

- `lua.id` / `lua.slug` / `lua.name` / `lua.kind` — метаданные скрипта;
- `lua.actions` — объявленные действия;
- `lua.settings.*` — **настройки шаблона**: общий JSON, заданный один раз на
  скрипт (`PATCH /api/v1/admin/lua/{id}` полем `settings`) и разделяемый всеми
  услугами/провайдерами, которые используют этот скрипт. Удобно для конфигурации,
  одинаковой у многих услуг (например учётных данных внешней панели), чтобы не
  дублировать её в каждой услуге. Для платежей `lua.settings` не пересекается с
  секретами провайдера — те приходят в `payment.provider_data` (см. ниже).

В песочнице доступны: `json` (encode/decode), `http{ url, method, headers, body }
-> { ok, status, headers, body }`, `string`, `table`, `math`, `os.time/os.date`.
Для HTTPS runtime по умолчанию проверяет цепочку сертификата и hostname; ошибка
возвращается как `ok=false`. Приватные корни задаёт оператор через
`LUA_HTTP_CAFILE` (при необходимости — объединённым bundle с публичными CA).
`LUA_HTTP_TLS_VERIFY=0` — только явный dev/test opt-out процесса; скрипт не может
отключить проверку или подменить CA.

### Логи, таймаут и память

- `log(...)` / `log.info/warn/error(...)` пишутся в результат `logs` и при
  успехе, и при ошибке/таймауте; доступны в админке (`/admin/lua/.../logs`,
  `task_archive.logs`) и по `cid`.
- У задачи есть общий дедлайн (`lua.call_timeout_sec`): он проверяется до
  старта, в хуке инструкций, в HTTP-запросах и `cache`-операциях. По истечении
  выполнение прерывается, ответ содержит ошибку таймаута; скрипт не должен
  рассчитывать на побочные эффекты после дедлайна.
- `LUA_MAX_INSTRUCTIONS` ограничивает число инструкций, `memory_warn_mb`
  (`lua.memory_warn_mb`, по умолчанию 64 МБ) — мягкий порог памяти. При
  превышении/ошибке billing сохраняет диагностический дамп формата A
  (traceback/стек, пик памяти, инструкции, время, логи, ctx с замаскированными
  секретами); retention — `lua.diagnostics_retention_days` (7 дней).
- Чанк скрипта кэшируется по sha256, но окружение (`_ENV`) и модуль создаются
  заново на каждый запуск; глобальные переменные между задачами не сохраняются.

Готовые примеры лежат в `examples/lua/` (услуги, платежи, триггеры). Это
справочные шаблоны — они **не** загружаются автоматически. Чтобы задействовать
скрипт, загрузите его через `POST /api/v1/admin/lua/*` (право `lua.*`); файл
попадёт в рабочую папку `data/lua/<kind>/`, откуда его исполняет luaworker.

## Скрипт услуги (`kind = service`)

Управляет жизненным циклом выданной услуги. Ядро вызывает `handle` при выдаче и
при каждом действии ЖЦ, передавая `ctx.action`.

```
ctx = {
  action  = "create" | "renew" | "reconfigure" | "upgrade" | "stop" | "delete" | "freeze" | "poll" | "custom.<key>",
  idempotency_key = "usvc:<id>:create",  -- create: стабилен; остальные операции: usvc:<id>:<action>:op:<operation_id>
  lua     = { id, slug, name, kind, actions, settings },  -- сам шаблон + его настройки
  order   = {
    amount, currency, tier, group, components, form,   -- параметры заказа
    old_config, new_config,                            -- только reconfigure/upgrade
  },
  user    = {
    id, login, email,
    service = { id, status, state, price, params },  -- конкретная выданная услуга
    payment = <id платежа | nil>,                    -- nil при ручной выдаче
  },
  service = { id, slug, name, price, duration, params, settings, actions },  -- эталон из каталога; settings — эффективные
}
```

- `ctx.idempotency_key` — для `action = "create"` равен `usvc:<id>:create` и
  **не меняется** при повторной доставке (retry/reclaim/сбой после внешнего
  side effect). Для действий через durable-операции (`service.action`,
  `renew`, `upgrade`, `auto_renew`) ключ равен
  `usvc:<id>:<action>:op:<operation_id>` и тоже стабилен при повторе задачи.
  Скрипт обязан быть идемпотентным по этому ключу: повторный вызов с тем же
  ключом не должен создавать вторую внешнюю услугу/повторное действие;

- `user.service.*` — конкретная услуга пользователя (её текущее состояние);
- `service.*` — эталонная услуга из каталога; `service.settings.*` — JSON услуги
  (позволяет одним скриптом обслуживать несколько похожих услуг с разными
  настройками, например разным сроком действия);
- `lua.settings.*` — настройки шаблона, общие для всех услуг этого скрипта
  (например общие параметры панели); для одинакового ключа
  `service.settings.*` имеет приоритет как настройка конкретной услуги.
  Наследование допустимо только для явно необязательных ключей; обязательный
  отсутствующий ключ должен завершать скрипт ошибкой, а не получать
  случайный default;
- `user.payment` — id платежа, по которому выдана услуга (может быть `nil`, если
  админ выдал вручную без оплаты);
- `service.actions` — список поддерживаемых действий (отдаётся фронтенду).

При ручном удалении или повреждении файла Lua запись в БД не превращается в
другую версию: запуск должен завершиться ошибкой целостности, а оператор
должен восстановить файл или явно активировать существующую проверенную
версию. UI не должен показывать пустой код как успешный скрипт.

`handle` возвращает `{ public, private }` и опционально поля верхнего уровня,
которые применяет billing-worker после выполнения Lua (вне DB-транзакции):

- `state` — новое состояние услуги (`active` / `frozen` / `stopped` / `cancelled`);
- `expires_at` — unix-время истечения (перепланирует `svc_expire`/`svc_auto_renew`);
- `product_key` / `product_kind` — ключ продукта для отображения/копирования.

Базовый шаблон: [`examples/lua/services/service_lua.lua`](../../examples/lua/services/service_lua.lua).
Минимальный пример выдачи: [`examples/lua/services/demo_service.lua`](../../examples/lua/services/demo_service.lua).
Боевой пример (VPN через Marzban): [`examples/lua/services/marzban_vpn.lua`](../../examples/lua/services/marzban_vpn.lua).

## Скрипты платёжного провайдера (`kind = payment`)

Провайдеру соответствует **один** action-driven скрипт: единое тело
обрабатывает все действия платежа по `ctx.action` (create/callback/check/refund).
Поддерживаемые действия объявляются в `lua_scripts.actions` (create и callback
обязательны). Подробности потока и подключения — в [`docs/payments.md`](../payments.md).

Общий контекст:

```lua
ctx = {
  action  = "create" | "callback" | "check" | "refund",
  idempotency_key = "pay:<id>:<action>", -- стабилен для retry/reclaim операции
  lua     = { id, slug, name, kind, actions, settings },
  user    = { id, login, email, ... },
  payment = {
    id,
    -- Валюта и сумма для внешнего шлюза:
    amount,        -- рассчитанная сумма в валюте провайдера (например "950.00")
    currency,      -- валюта провайдера (например "RUB")
    
    -- Исходные данные счёта в базовой валюте инстанса:
    base_amount,   -- сумма в валюте инстанса (например "10.00")
    base_currency, -- базовая валюта инстанса (например "USD")
    fx_rate,       -- зафиксированный курс конвертации на момент создания счёта
    
    target, user_svc_id, external_id, return_url,
    provider_data = {
      slug,
      currency,
      currencies = { "RUB", "USD", ... },
      secrets = { <секреты> },
      extra = { <несекретное> }
    },
  },
  request = { method, ip, headers, query, body },   -- только для action="callback"
}
```

> **Callback:** `action=callback` выполняется до открытия DB-транзакции, поэтому
> `ctx.payment` — placeholder (`id=0`, пустые поля); платёж определяется по
> телу/query вебхука и возвращается в `private.payment_id` или
> `private.external_id`. Lua `create`/`check`/`refund` исполняются worker'ом
> вне удержания DB-соединения; HTTP отвечает `201`/`202` и `operation_id`.

> **Важно (Курсы и суммы):**
> 1. В `action = "create"` ядро биллинга **автоматически конвертирует** сумму из базовой
>    валюты инстанса в валюту провайдера (`payment.currency`) и **замораживает курс**
>    в счёте (`payment.fx_rate`). Скрипт получает уже готовую сумму в `payment.amount`.
> 2. В `action = "callback"` и `action = "check"` скрипт **обязан вернуть** в `private`
>    фактически подтверждённую шлюзом сумму и валюту:
>    `private = { ok = true, paid = true, paid_amount = "950.00", paid_currency = "RUB", ... }`.
>    Если `paid_amount`/`paid_currency` отсутствуют, ядро использует fallback по
>    сумме/валюте счёта (legacy-совместимость); новые скрипты должны всегда
>    возвращать фактические значения.
> 3. Ядро биллинга **автоматически выполняет обратную конвертацию** фактически оплаченной
>    суммы `paid_amount` в базовую валюту аккаунта по **зафиксированному в счёте курсу**
>    (`payment.fx_rate`). Это гарантирует защиту от колебаний курса и корректную обработку
>    частичных оплат / переплат.
> 4. `ctx.idempotency_key` (`pay:<id>:<action>`) не меняется при retry/reclaim:
>    используйте его в idempotency-заголовке провайдера и для стабильного
>    `external_id`, чтобы повтор не создавал второй платёж/возврат.

Секреты провайдера приходят в `payment.provider_data.secrets` (шифруются),
иные параметры в `payment.provider_data.extra`.

### `action = "create"` — инициализация платежа

Выполняется worker'ом по операции `payment.create` (вне DB-транзакции); HTTP
`POST /user/purchases/create` отвечает `201 pending` + `operation_id`, а
`pay_url` появляется через `GET /user/purchases/{id}`/SSE `payment.updated`.
Возвращает `{ public = { pay_url = ... }, private = { external_id = ... } }`.
Важно прокинуть наш `payment.id` в metadata/payload провайдера, чтобы `callback`
мог найти платёж, и использовать `ctx.idempotency_key` как ключ идемпотентности
провайдера (повторный `create` не должен создавать второй платёж).

### `action = "callback"` — обработка вебхука

Биллинг принимает server-to-server webhook на статичный URL
`GET|POST /api/v1/callback/payment/{slug}`.
`{slug}` — это slug платёжной системы. Lua-проверка выполняется **до** открытия
DB-транзакции, поэтому `ctx.payment` — placeholder (`id=0`); конкретный платёж
скрипт определяет из тела POST-запроса (`ctx.request.body`) либо из параметров
GET-запроса (`ctx.request.query`) и возвращает `private.payment_id` или
`private.external_id`. Текущий HTTP-метод доступен в `ctx.request.method`; query
передаётся декодированным словарём, raw query string в контракт не входит.
Скрипт сам проверяет подпись/секрет, биллинг полагается на его ответ. После
проверки ядро в короткой apply-транзакции блокирует платёж, применяет
settle/выдачу/операции и фиксирует outbox; после commit публикуется SSE
`payment.updated`. Успешный HTTP-ответ общего endpoint содержит JSON модели
`Payment`, поэтому требования provider-specific acknowledgement должны быть
совместимы с этим контрактом.

Возвращает `private = { ok, paid, failed, paid_amount, paid_currency, payment_id, external_id, status }`:

- `ok = false` → отвечает `401`;
- `paid = true` → платёж проводится (баланс/выдача услуги) идемпотентно с обратной конвертацией `paid_amount` по `fx_rate`; для `target=service` создаётся операция `service.create` + outbox `svc_deliver`, для `renew/upgrade` — операция `service.renew`/`service.upgrade`;
- `failed = true` / `cancelled = true` → платёж переводится в `failed`/`cancelled`, резерв промокода освобождается, ставится event-outbox `payment.failed`/`payment.cancelled`;
- `payment_id` / `external_id` — по ним ядро находит наш платёж;
- `paid_amount` / `paid_currency` — фактически оплаченные сумма и валюта (обязательны для новых скриптов; при отсутствии — fallback по счёту).

### `action = "check"` — перепроверка биллингом

Инициируется самим биллингом (плановый `pay_recheck` или ручной recheck админа):
скрипт должен обратиться к API провайдера за актуальным статусом. Возвращает то
же, что `callback`. Выполняется worker'ом вне DB-транзакции; ручной recheck
возвращает `202` + `Operation`.

### `action = "refund"` — возврат средств

Возвращает `private = { ok, refunded, external_id }`.

Пример: [`examples/lua/payments/demo_payment.lua`](../../examples/lua/payments/demo_payment.lua).
Рабочие шаблоны: `yookassa_payment.lua`, `platega_payment.lua`.

## Триггерный скрипт (`kind = trigger`)

Связывает доменное событие (`user.registered`, `service.delivered`,
`payment.paid`, `payment.failed`, `service.auto_renew.failed`, …) с
действием-скриптом. События доставляются через transactional event-outbox
(`scheduled_tasks(task_kind="trigger_event")`): worker исполняет действие вне
DB-транзакции с retry/backoff/DLQ. Получает `ctx = { event, config, data, lua }`
(`lua.settings.*` — настройки шаблона, `lua.secrets.*` — секреты канала, если
заданы) и может, например, отправить webhook-уведомление; при внешней ошибке
скрипт должен вызвать `error(...)`, чтобы событие ушло в повтор, а не потерялось.
Пример: [`examples/lua/triggers/notify.lua`](../../examples/lua/triggers/notify.lua).
