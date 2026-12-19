# Статусы и actions SaviorBill

Справочник для владельца проекта: где какой статус живёт, кто его ставит,
кто читает и что он значит. Черновик после Stage 4; обновлять при изменении
контрактов.

## 1. Платежи (`PayStatus`)

| Статус | Кто ставит | Кто читает | Значение |
|---|---|---|---|
| `pending` | `PayMngr.create_pending` + worker `payment.create` | админка, recheck, callback, пользователь | Счёт создан, оплата ещё не подтверждена. |
| `paid` | `_settle` после проверки суммы/валюты и промо | выдача, refund, аналитика | Провайдер подтвердил оплату. |
| `review` | `_settle` (валюта/недоплата/промо/ошибка выдачи), missing-service policy, `recheck` | admin operations queue | Нужно ручное решение. |
| `refunding` | `claim_refund` | админка, callback refund, retry | Возврат инициирован, ждём подтверждения провайдера. |
| `refunded` | `_apply_refund` | админка, аналитика | Провайдер подтвердил возврат. |
| `failed` | `PayMngr.create` при ошибке провайдера | админка | Счёт не создан/провайдер отказал. |
| `cancelled` | callback `cancelled`, явный `paid=false` после лимита recheck | админка | Платёж отменён провайдером или закрыт как неоплаченный. |

После `billing.pay_recheck.max_attempts` безрезультатных `check` платёж
переходит в `review` с задачей `payment_review` (`recheck_exhausted`), кроме явного
`ok=true, paid=false`: такой счёт закрывается как `cancelled`
(`close_reason=unpaid_after_rechecks`) вместе с pending-заказом. Ошибка или
таймаут `check` дают `review`/`check_error`, отсутствие действия `check` —
`review`/`check_unsupported`. Отдельного статуса `wait` больше нет.

### Переходы

```text
pending -> paid -> refunding -> refunded
pending -> failed
pending -> cancelled
pending -> review
paid -> review (ошибка выдачи/promo)
```

### Где используется

- `_settle` — `src/dependencies/payment.py`.
- `claim_refund`/`refund`/`_apply_refund` — там же.
- `recheck`/`callback` — там же.
- `BillingExecutor` — `src/services/billing_executor.py`.
- Админка — `src/api/v1/admin/purchases.py`, `src/api/v1/admin/operations.py`.
- Асинхронные операции — `models/operations.py`, `services/operations.py`, `services/operation_flows.py`; админ-просмотр `/operations/jobs` (`GET /api/v1/admin/operations/jobs`), пользователь — `GET /api/v1/user/operations/{id}`.

## 2. Услуги (`UsvcStatus`)

| Статус | Кто ставит | Кто читает | Значение |
|---|---|---|---|
| `pending` | `UserServicesMngr.create`, retry async delivery | выдача, polling клиента, админка | Создана, ждёт оплаты/доставки или следующей попытки выдачи. |
| `provisioning` | Lua issuer (`state=provisioning`) | `exec_svc_provision_poll_split`, админка | Внешний ресурс создаётся асинхронно. |
| `active` | `deliver`/async delivery после успешной выдачи | каталог/профиль, expire, auto-renew | Услуга действует. |
| `frozen` | `ServiceAction.FREEZE` | профиль, lifecycle | Временно заморожена. |
| `stopped` | `ServiceAction.STOP` | профиль, lifecycle | Остановлена без отмены срока. |
| `expired` | `BillingExecutor`/`expire` | профиль, lifecycle | Срок истёк. |
| `failed` | терминальная ошибка выдачи, provisioning failed | админка/review | Выдача не удалась; при retry статус остаётся `pending`. |
| `cancelled` | `revoke` при refund, `cancel_unpaid` | админка, audit | Услуга отменена. |

### Где используется

- `src/models/user_services.py` — `deliver`, `run_action`, `apply_renew`,
  `apply_upgrade`, `expire`, `revoke`.
- `src/services/billing_executor.py` — `exec_service_delivery`,
  `exec_svc_provision_poll_split`, `exec_svc_expire_split`,
  `exec_svc_apply_config_split`, `exec_svc_auto_renew_split`; операции `service.action/renew/upgrade/auto_renew/retry` — `src/services/service_operations.py`.
- `src/api/v1/user/services.py` — пользовательские действия.
- `src/api/v1/admin/orders.py` — ручная выдача.

## 3. Действия услуг (`ServiceAction`)

| Action | Где вызывается | Что делает | Кто может |
|---|---|---|---|
| `create` | `deliver`/Lua context | Создать внешний ресурс. | Система при оплате/выдаче. |
| `poll` | `exec_svc_provision_poll` | Проверить асинхронное создание. | Система. |
| `renew` | `apply_renew`, auto-renew | Продлить услугу. | Система/пользователь после оплаты. |
| `stop` | `expire`, `revoke`, пользователь | Остановить ресурс. | Владелец/система. |
| `start` | пользователь | Запустить остановленный ресурс. | Владелец. |
| `delete` | пользователь/админ | Удалить ресурс. | Владелец/админ. |
| `freeze` | пользователь | Заморозить. | Владелец. |
| `unfreeze` | пользователь | Разморозить. | Владелец. |
| `reconfigure` | `apply_renew`/config change | Сменить конфиг. | Система. |
| `upgrade` | `apply_upgrade`, refund revert | Сменить тариф. | Система после оплаты. |

`ServiceModel.actions`/`Order.actions` удалены: перечень действий больше не
хранится снимком в услуге. Источник истины для Lua — `lua_scripts.actions`;
жизненный цикл ядра задаётся `ServiceAction`.

## 4. Действия платежей (`PayAction`)

| Action | Где вызывается | Что делает |
|---|---|---|
| `create` | worker `payment.create` (`operation_flows`) | Создать счёт у провайдера, вернуть `pay_url`. |
| `callback` | `callback` | Проверить подпись/статус вебхука. |
| `check` | `recheck`, scheduler | Перепроверить статус у провайдера. |
| `refund` | `refund` | Инициировать возврат. |

`MANDATORY = (create, callback)`; `check/refund` опциональны.

## 5. OAuth (`AuthAction`)

| Action | Где | Что делает |
|---|---|---|
| `start` | `OAuthSvc.start` | Сформировать authorize URL/state. |
| `callback` | `OAuthSvc.finish` | Обменять код на профиль. |

## 6. Промокоды

- `PromoKind`: `bonus`, `discount`, `service`.
- `DiscountType`: `percent`, `fixed`.
- `PromoCodesModel.used_count`, `max_uses`, `valid_to`, `is_active`.
- `PromoUseModel` — подтверждённый факт использования; `order_id` связывает с услугой.
- `PromoReservationsModel` — активный резерв pending-заказа:
  `promocode_id`, `account_id`, `order_id`, `expires_at`.
- `reserve()` занимает квоту (`used_count += 1`) на время оплаты; повторный
  checkout того же заказа продлевает TTL, другой заказ того же пользователя
  получает `409`.
- Истечение (`promo_expire`) или fail/cancel платежа освобождают резерв;
  подтверждённая оплата превращает его в `PromoUseModel` без повторного
  увеличения `used_count`.

## 7. Ключи

- `ServiceKeysModel.is_used`, `used_at`, `order_id`,
  `reserved_order_id`, `reserved_until`, `pool_key` (`""` для fixed, код
  тарифа для tiered).
- `reserved_until` — мягкий резерв pending-заказа; истёкший резерв снова
  доступен. Резерв и выдача выбирают ключ только из пула тарифа заказа.
- Использованный/выданный ключ нельзя удалить (`409`).
- `user_services.digikey_id` удалён; источник — `digi_keys.order_id` и
  `private_data["digikey_id"]`.
- Остатки по пулам для отображения: снимки `cache:stock:{service_id}:{pool}`
  (TTL ≤ `cache.stock.ttl_sec` и ≤ ближайшего активного `reserved_until`),
  пост-коммит инвалидация при резерве/освобождении/выдаче/админских
  изменениях. Статусы публичного каталога: `stock_status`
  (`in_stock|low_stock|out_of_stock`) и `stock_status_by_tier` для tiered.

## 8. Админ-очередь (`admin_tasks`)

| Статус | Значение |
|---|---|
| `open` | Задача ждёт исполнителя. |
| `in_progress` | Задача взята в работу. |
| `resolved` | Закрыта с результатом. |
| `ignored` | Закрыта без действий. |

Типы задач: `payment_review`, `payment_refund_required`,
`payment_fulfillment_error`, `payment_refunding`, `delivery_review`,
`delivery_refund_required`, `plugin_migration_failed` (план).

Причины в `payload.reason` / ветках создания:
- `service_not_found`, `catalog_service_not_found` — платёж подтверждён, услуги уже нет.
- `currency_mismatch`, `invalid_paid_amount`, `underpayment` — провайдер вернул неожиданную сумму/валюту.
- `promo_already_used`, `promo_per_user_exhausted`, `promo_exhausted` — промокод не удалось погасить после оплаты.
- `recheck_exhausted` — callback не подтвердил оплату, а автоматические
  сверки через `action=check` не дали финального статуса; платёж переведён
  в `REVIEW`.
- `check_unsupported` — в активном платёжном скрипте нет действия `check`;
  автоматическая сверка невозможна, платёж переведён в `REVIEW`.
- `check_error` — сверка через API провайдера падала или не отвечала;
  после лимита попыток платёж переведён в `REVIEW`.
- `fulfillment_error` — оплата прошла, выдача упала.
- `key_shortage` / `delivery_retry_exhausted` — исчерпаны попытки выдачи.
- `refund_unconfirmed` — провайдер не подтвердил возврат.

`check` — необязательное действие платёжного скрипта. Если его нет, платёж
после первой плановой сверки переводится в `REVIEW` с задачей
`check_unsupported`; кнопка «Проверить платёж» для такого платежа не
показывается.

Если `check` успешно вернул `ok=true, paid=false`, платёж считается
неоплаченным, но остаётся `pending` до исчерпания попыток. После последней
попытки он закрывается как `CANCELLED` с `close_reason=unpaid_after_rechecks`,
pending-заказ отменяется, резерв ключа освобождается, задачи в очереди нет.
В `REVIEW`/`recheck_exhausted` он попадает только если
последняя сверка не дала определённого ответа (`ok=false`, ошибка/таймаут).

Админ-страница «Очередь» `/operations`
(`adminui/src/pages/operations/OperationsPage.tsx`)
читает `GET /v1/admin/operations` (Page + контекст клиента/услуги/платежа:
провайдер, назначение, даты создания/оплаты, базовая сумма и external id)
и `GET /v1/admin/operations/summary` (счётчики для бейджа).
Диалог задачи использует общий `TabbedDialog`: «Общее», «Платёж», «Заказ».
Причина показывается полным текстом с иконкой `?` и tooltip; payload — в
постоянно видимой карточке «Технические данные» под блоком информации:
key-value строки и кнопка «Скопировать JSON». Если у задачи есть
`last_error` (передаётся при открытии задачи или подтягивается из
`payments.private_data`/`user_services.error`/payload.error), конкретный текст
ошибки показывается в строке причины и отдельным блоком «Ошибка» в карточке;
ошибка активной операции по тому же платежу/заказу также дублируется в
карточке.
Задачи закрываются через `resolve/ignore` (`operations.read`/`operations.resolve`).
Для `ref_type=payment` доступны `recheck` и единое меню возврата:
`refund` (провайдер) или `refund-to-balance` (только для service-платежей без
активной услуги). Для `ref_type=user_service` — переход в заказ. Действия заказа:
`POST /v1/admin/orders/{id}/action` (`stop`, `start`, `freeze`, `unfreeze`) и
`POST /v1/admin/orders/{id}/retry` для `failed`/`provisioning` (право
`orders.action`).

### Хранение очереди

Задачи лежат в PostgreSQL, таблица `public.admin_tasks`. При закрытии запись
не удаляется: `resolve` ставит `status=resolved`, `resolution`, `notes`,
`resolved_by`, `resolved_at`; `ignore` — `status=ignored`.
Действия по платежу (`recheck`, `refund`, `refund_to_balance`) дополнительно
пишут `handled_at`, `handled_by`, `handled_action` — что именно сделали, кто и
когда; при новом обновлении задачи эти поля сбрасываются. Список по умолчанию
отдаёт только `open`/`in_progress`; закрытые можно получить через параметр
`?status=open,in_progress,resolved,ignored` или включить чекбоксом
«Показать закрытые» в интерфейсе.
Зелёная метка «обработано» в UI строится из `handled_*`: действие выполнено,
но задача ещё не закрыта, пока администратор не нажмёт «Закрыть». Статус
`resolved` отдельно показывается как «решено».

Политики биллинга (`/settings/billing`, `settings.billing.read/edit`):
`billing.settlement.*`, `billing.pay_recheck.*`, `orders.delivery.*`,
`keys.reservation.*`, `keys.shortage.*`.

### Realtime WS

- `/api/ws/v1/events?channels=...` — общий админский сокет. Каналы:
  `operations` (`opened/updated/resolved/ignored`, snapshot счётчиков) и
  `tasks:media`/`tasks:lua` (backlog + live-события журнала тасков).
  Несколько каналов можно запросить через запятую.
- `/api/ws/v1/tasks/{media|lua}` — старые отдельные хвосты журнала тасков
  (оставлены для совместимости), право `system.tasks.tail.read`.
- Страница `/system/tasks` по умолчанию показывает «Все» и использует каналы
  `tasks:*` общего `/events`; REST-опрос остаётся fallback'ом при разрыве WS.
- `/api/ws/v1/system/stats` — CPU/RSS/heartbeat инстансов.
- `/api/media/mine` (mediaworker) — статус/прогресс загрузок пользователя.
- `/api/media/jobs/{job_id}/tail` — realtime-лог ffmpeg, `logs.read`.
- `/api/media/jobs/{job_id}/progress/tail` — realtime-прогресс ffmpeg.

REST-опрос в админке остаётся fallback'ом на случай разрыва WS/пропущенного
события; WS даёт мгновенную реакцию, polling — eventual consistency. Пока WS
подключён, список и счётчики сверяются раз в 60 секунд; при разрыве интервал
снижается до 15 секунд и возвращается обратно после переподключения.

## 9. Планировщик (`scheduled_tasks`)

- `pending` — ждёт `run_at`.
- `dispatched` — отправлена в Valkey, ждёт consumer.
- `processing` — взята billing-consumer.
- `dead` — исчерпаны попытки/DLQ.
- `cancelled` — отменена.

`DispatchBatch` обязан проверять `run_at <= now()` (исправлено).

## 10. Mediaworker

- Основной статус: `processing`, `ready`, `failed`.
- Операционные статусы (`media:opstatus:{token}:{op}`): `processing`,
  `ready`, `failed`; не перетирают основной статус.
- `preview_add`/`thumb_replace` имеют отдельные счётчики попыток и лимит
  previews.

## 11. Bootstrap-миграции

Таблица `bootstrap_migrations`:

| Поле | Значение |
|---|---|
| `name` | Имя шага; сейчас только `legacy_2026_12_cleanup`. |
| `checksum` | SHA-256 версии кода миграции; несовпадение = fail closed. |
| `applied_at` | Когда шаг успешно применён. |
| `details` | Счётчики/метаданные без секретов. |

`python -m bootstrap.legacy --check` — dry-run, `--apply` — применить.
Entrypoint запускает `--apply` после `alembic upgrade head` и до старта
приложения. Повторный запуск с тем же checksum возвращает `skipped`.

## 12. Где смотреть дальше

- `docs/payments.md` — платёжный контур.
- `docs/services.md` — услуги и выдача.
- `docs/security.md` — auth/RBAC.
- `docs/lua/scripts.md` — Lua-контракт.
- `docs/audit/2026-12-12-fix-plan.md` — текущий план и прогресс.
