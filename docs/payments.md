# Платёжные провайдеры

Биллинг не «зашивает» конкретные платёжки в код: каждая платёжная система
описывается записью в таблице `pay_providers` и **одним** action-driven
Lua-скриптом, который изолирует её особенности. Это позволяет добавлять
провайдеров без изменения ядра.

Полный общий контракт Lua-скриптов находится в
[`docs/lua/scripts.md`](lua/scripts.md), а краткая инструкция для ИИ — в
[`docs/lua/llms.txt`](lua/llms.txt).

## Архитектура

У провайдера один скрипт, обрабатывающий все действия платежа по `ctx.action`:

| Действие (`action`) | Что делает |
|---------------------|------------|
| `create`   | Создаёт платёж у провайдера в worker'е (вне HTTP/DB-транзакции), возвращает ссылку оплаты (`public.pay_url`) и `external_id` транзакции |
| `callback` | Принимает серверный вебхук провайдера, проверяет его и сообщает результат (доверенный канал) |
| `check`    | Перепроверка статуса ядром (плановый recheck / ручной recheck) запросом к API провайдера |
| `refund`   | Возврат средств по платежу (асинхронная операция worker'а) |

Скрипт объявляет поддерживаемые действия в `lua_scripts.actions`. Обязательны
`create` и `callback`; `check` и `refund` — опциональны.

Поток данных (v0.4.0 — асинхронный контур операций):

1. `POST /api/v1/user/purchases/create` (и `POST /api/v1/public/purchases/create`
   для гостей) в одной короткой транзакции создаёт `UserPayment` в `pending`,
   (для `target=service`) pending-заказ и операцию `payment.create` + outbox
   `scheduled_tasks(task_kind="operation")`. HTTP сразу отвечает `201 Created`,
   `Location: /api/v1/user/purchases/{id}`, `operation_id` и `payment_url=null`.
   Повтор с тем же `Idempotency-Key` возвращает существующий платёж без
   повторного списания/создания. Lua `create` исполняет billing-worker:
   по завершении он сохраняет `public_data.pay_url`/`external_id`, планирует
   `pay_recheck` и публикует SSE `payment.updated` + `operation.updated`.
   Клиент получает ссылку оплаты через `GET /api/v1/user/purchases/{id}`
   (или SSE `payment.updated`; polling — источник истины) и `GET
   /api/v1/user/operations/{id}`.

   Сумма платежа определяется строго сервером:
   - Для `target=balance` (пополнение баланса): `amount` задаётся клиентом (произвольная сумма > 0 в базовой валюте).
   - Для `target=service` (покупка услуги): прямое поле `amount` запрещено схемой `PaymentCreate` (422/ValidationError). Авторитетный расчёт стоимости, длительности и эффективных настроек выполняется сервером (`services.pricing.resolve_service_order`) на основе модели услуги (`price_type`: `fixed`, `custom`, `tiered`, `configurable`), параметров заказа (`custom_amount`, `tier_code`, `components`, `form`) и скидки по промокоду. Клиент не может навязать произвольную сумму в обход серверной валидации схемы ценообразования.
2. Пользователь оплачивает на стороне провайдера.
3. Провайдер дёргает `POST` или `GET /api/v1/callback/payment/{slug}` (только
   server-to-server webhook; страниц success/fail ядро не обслуживает) → ядро
   запускает Lua-скрипт `action=callback` **до открытия DB-транзакции**
   (проверка подписи/статуса у провайдера не удерживает соединение с БД).
   POST-данные доступны в `ctx.request.body`, GET-параметры — в
   `ctx.request.query`. Скрипт возвращает
   `private = { ok, paid, failed, payment_id, external_id }`.
4. Если `ok=false` → ядро отвечает `401`. Если `paid=true` → ядро в короткой
   apply-транзакции блокирует платёж, проводит его идемпотентно и фиксирует
   outbox-задачи; после commit — SSE `payment.updated`, триггеры через
   event-outbox. Для `target=balance` баланс начисляется под
   `lock_account FOR UPDATE` в той же транзакции. Для `target=service`
   создаётся операция `service.create` + outbox `svc_deliver` (pending-заказ
   выдаётся worker'ом). Для `target=renew|upgrade` создаётся операция
   `service.renew`/`service.upgrade`; повторное продление/апгрейд выполняет
   Lua вне DB-транзакции. Если provider-paid fulfill упал терминально,
   платёж переводится в `review`, открывается admin-задача.
5. Любые изменения статуса платежа/заказа/операции — это PostgreSQL +
   best-effort SSE (`payment.updated`, `order.updated`, `operation.updated`).
   Подписка на SSE — подсказка для мгновенной реакции; клиент обязан уметь
   сходиться polling'ом `GET /user/purchases/{id}`, `GET /user/services/{id}`,
   `GET /user/operations/{id}`.

> **Доверие вебхуку.** Колбэк — доверенный канал: скрипт сам проверяет
> подпись/секрет (или перепроверяет статус у API), а ядро полагается на его
> ответ. Инициируемая ядром перепроверка выполняется отдельным действием
> `check`.

> **GET и ответ провайдеру.** `ctx.request.query` — декодированный словарь
> параметров, а не исходная raw query string. Если подпись вычисляется по точному
> порядку/кодированию параметров, нужна независимая перепроверка через API либо
> отдельное расширение контракта. Успешный общий endpoint возвращает JSON модели
> `Payment`; перед подключением провайдера необходимо проверить, совместим ли этот
> ответ с требуемым им acknowledgement.

> **Действие `check` и асинхронные операции.** Долгие `pending`-платежи
> перепроверяются worker'ом по outbox-задаче `pay_recheck`: Lua `check`
> вызывается вне DB-транзакции, затем результат применяется в короткой
> транзакции. Если `check` явно вернул `paid=false` и лимит
> `billing.pay_recheck.max_attempts` исчерпан — счёт закрывается как `cancelled`
> (`close_reason=unpaid_after_rechecks`), pending-заказ отменяется и его резерв
> ключа освобождается, без админской задачи. Если последняя
> сверка не дала определённого ответа (`ok=false`) — платёж переводится в
> `review` с `recheck_exhausted`; если же `check` падал/таймаутил —
> `review` с `check_error`. Если в скрипте нет `check` — `review` с
> `check_unsupported`.
>
> Ручные действия администратора асинхронны и возвращают `202 Accepted` +
> `Location: /api/v1/admin/operations/jobs/{id}` + `OperationAdmin`:
> - `POST /api/v1/admin/purchases/{id}/recheck` (право `purchases.recheck`) —
>   операция `payment.recheck`;
> - `POST /api/v1/admin/purchases/{id}/refund` (право `purchases.refund`) —
>   сначала атомарный claim `PAID|REVIEW -> REFUNDING`, затем операция
>   `payment.refund` (Lua `refund` вне DB-транзакции; успех/отказ применяются
>   в короткой транзакции; при неопределённом ответе/исчерпании попыток
>   операция уходит в `review` + admin-задача `payment_refunding`);
> - `POST /api/v1/admin/purchases/{id}/refund-to-balance` — операция
>   `payment.refund_to_balance` (зачисление на баланс под `lock_account`,
>   отмена pending/failed-заказа и активных операций цели).
>
> Статус операций: `GET /api/v1/admin/operations/jobs/{id}` и список
> `GET /api/v1/admin/operations/jobs` (право `operations.read`); пользователь
> видит свои операции через `GET /api/v1/user/operations/{id}`. Админский UI
> показывает очередь операций на `/operations/jobs` и опрашивает активные
> операции до терминального статуса.
>
> **Разрешение `Idempotency-Key`.** `POST /user/purchases/create` и
> `POST /user/services/create` сохраняют ключ идемпотентности в `operations`
> (и в `idempotency_keys` для повторов create-запросов). Авторизованный
> эндпоинт `GET /api/v1/user/idempotency/{key}` (право `user.profile.read`,
> только в рамках текущего аккаунта) возвращает
> `{payment_id, order_id, operation_id, target_type, target_id, status}` по
> ключу; отсутствующие связи — `null`. Неизвестный/чужой ключ — `404`,
> невалидный формат — `400`, ключ, использованный в разных операциях с разными
> целями, — `409`. Это позволяет клиенту передавать в `return_url` страницу с
> ключом (например `/profile/order?idem=<key>`) и после возврата с оплаты
> заменять его на канонический `?id=<payment_id>` / `?id=<order_id>`.
>
> Задержки и лимит — настройки `billing.pay_recheck.after_sec`,
> `billing.pay_recheck.interval_sec`, `billing.pay_recheck.max_attempts`
> (страница `/settings/billing`, RAW Settings). Первичный seed — из ENV
> `BILLING_PAY_RECHECK_AFTER/INTERVAL/MAX`; недостающие ключи досинхронизируются
> на старте при смене `SETTINGS_SEED_VERSION`.

### Контракт скрипта

Скрипт получает `ctx`:

```lua
ctx.action  = "create" | "callback" | "check" | "refund"
ctx.idempotency_key = "pay:<id>:<action>" -- стабилен при retry/reclaim операции
ctx.lua     = { id, slug, name, kind, actions, settings }
ctx.user    = { id, login, email, ... }
ctx.payment = {
  id,
  amount,        -- рассчитанная сумма в валюте провайдера (например "950.00")
  currency,      -- валюта провайдера (например "RUB")
  base_amount,   -- сумма в базовой валюте инстанса (например "10.00")
  base_currency, -- базовая валюта инстанса (например "USD")
  fx_rate,       -- зафиксированный курс обмена на момент создания счёта
  target, user_svc_id, external_id, return_url,
  provider_data = {
    slug, currency,
    currencies = { "RUB", "USD", ... },
    secrets = {<секреты>},
    extra = {<несекретное>}
  },
}
ctx.request = { method, ip, headers, query, body }   -- только для action="callback"
```

> **Callback и пустой платёж.** Для `action=callback` ядро ещё не знает, о каком
> платеже речь, поэтому в `ctx.payment` передаётся placeholder (`id=0`), а
> скрипт обязан определить платёж по телу/query вебхука и вернуть
> `private.payment_id` или `private.external_id`. После успешной проверки ядро
> находит и блокирует платёж в БД и применяет результат.

> **Курсы валют и обратная конвертация (Rate Lock):**
> 1. В `action=create` ядро биллинга конвертирует сумму заказа/пополнения из базовой
>    валюты инстанса в валюту провайдера и фиксирует курс (`payment.fx_rate`).
> 2. В `action=callback` и `action=check` скрипт **обязательно** сообщает
>    подтверждённую шлюзом сумму и валюту:
>    `private = { ok = true, paid = true, paid_amount = "950.00", paid_currency = "RUB", ... }`.
>    Если `paid_amount`/`paid_currency` не возвращены, ядро использует fallback
>    по сумме/валюте счёта (legacy-совместимость); новые скрипты должны всегда
>    возвращать фактические значения.
> 3. Ядро биллинга выполняет обратную конвертацию оплаченной суммы в базовую валюту
>    инстанса по зафиксированному курсу счёта.

Возврат `{ public = {...}, private = {...} }`:

- `create`   → `public.pay_url`, `private.external_id`;
- `callback` → `private.ok`, `private.paid`|`failed`, `private.paid_amount`, `private.paid_currency`, `private.payment_id` | `external_id`;
- `check`    → `private.ok`, `private.paid`|`failed`, `private.paid_amount`, `private.paid_currency`, `private.external_id`;
- `refund`   → `private.ok`, `private.refunded`.

> **Идемпотентность.** `ctx.idempotency_key` стабилен для конкретной операции
> (`pay:<id>:create`, `pay:<id>:refund`, `pay:<id>:check`) и не меняется при
> retry/reclaim'е задачи или повторе HTTP-запроса. Передавайте его в
> idempotency-заголовок провайдера и не генерируйте новый `external_id` на
> повторном `create`/`refund`.

> **Безопасность.** Готовые шаблоны ЮKassa/Platega не доверяют телу вебхука: они
> **повторно запрашивают статус** платежа у провайдера по его API
> (server-to-server) с мерчант-секретами. Это надёжнее проверки подписи и
> устойчиво к подделке уведомления. HTTPS-запросы LuaWorker при этом проверяют
> цепочку сертификата и hostname, поэтому повторная проверка не принимает ответ
> сервера с неподходящим TLS-сертификатом.

В Lua-песочнице доступны: `json` (encode/decode), `http{ url, method, headers,
body } -> { ok, status, headers, body }`, `string`, `table`, `math`,
`os.time/os.date`.

## Как подключить провайдера

1. **Загрузить скрипт** через `POST /api/v1/admin/lua/*` (право `lua.*`),
   `kind=payment`, `actions=["create","callback","check","refund"]`. Запомнить
   выданный `id` скрипта.
2. **Создать провайдера** `POST /api/v1/admin/purchases/providers`
   (право `purchases.providers.create`):

   ```json
   {
     "slug": "yookassa",
     "title": "ЮKassa",
     "enabled": true,
     "currency": "RUB",
     "secrets": { "...": "..." },
     "extra": { "...": "..." },
     "script_id": 10
   }
   ```

   - `secrets` — шифруется (SecBox) и попадает в скрипт как
     `payment.provider_data.secrets`.
   - `extra` — несекретные параметры, попадает как `payment.provider_data.extra`.
3. **Указать в ЛК провайдера** URL вебхука:
   `https://<PUBLIC_URL>/api/v1/callback/payment/<slug>`.

Готовые тела скриптов лежат в `examples/lua/payments/`:
`yookassa_payment.lua`, `platega_payment.lua` (и `demo_payment.lua` для тестов).

## Скидочные промокоды (kind=discount)

`POST /api/v1/user/services/create` и `POST /api/v1/user/purchases/create`
принимают опциональный `promocode` (второй — только для `target=service`).
Код должен быть каталога `kind=discount`; для `kind=bonus`/`kind=service`
используется отдельный `POST /api/v1/promocodes/redeem`.

- **Оплата с баланса** (`services/create`): скидка применяется сразу; заказ
  создаётся в `pending`, списание и резерв кода выполняются в той же
  транзакции, а выдача ставится в outbox `svc_deliver` под операцией
  `service.create`. Код погашается после успешной выдачи и освобождается при
  терминальной ошибке/refund.
- **Оплата через провайдера** (`purchases/create`): скидка уменьшает
  `amount` платежа немедленно, но погашение кода (запись в
  `promocode_use`, инкремент `used_count`) откладывается до подтверждённой
  оплаты — в `PayMngr._settle`, вызываемого из `action=callback`/`check`.
  Если платёж так и не будет оплачен, код остаётся непотраченным. Между
  созданием платежа и подтверждением оплаты промокод хранится в
  `user_services.private_data.promocode_id` — временная связка, не
  отдельная колонка.

**Предпоказ скидки** (не мутирует состояние, ничего не резервирует):

- `GET /api/v1/promocodes/{code}/quote?service_id=<id>` — отдельный
  эндпойнт;
- `GET /api/v1/catalog/services/{id}?promo=<code>` — тот же расчёт как
  дополнительное поле `promo_quote` в ответе о услуге.

Оба варианта работают без авторизации, но без аккаунта не проверяются
лимиты "на пользователя" (`per_user`, повторное использование того же
кода) — только общая валидность кода (активен/не просрочен/лимит
активаций/`kind=discount`). С Bearer-токеном проверяются оба уровня.
