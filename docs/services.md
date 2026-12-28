# Услуги и ценообразование (Service Engine 2.0)

Архитектура каталога услуг, моделей ценообразования, валидации параметров заказа и интеграции с исполнителем Lua.

## Модели ценообразования (`price_type`)

Каждая услуга в таблице `services` объявляет тип расчёта стоимости (`price_type`) и конфигурацию (`pricing_config`):

| Тип (`PriceType`) | Описание | Параметры клиента | Что валидирует сервер |
|---|---|---|---|
| `fixed` | Фиксированная стоимость | Не требуются | Использует базовую цену `service.price` и длительность `service.duration`. |
| `custom` | Произвольная сумма (Steam-пополнения, донаты) | `custom_amount: Decimal`, опционально `form: dict` | `min <= custom_amount <= max`, кратность `step`, валидация полей `form`. |
| `tiered` | Тарифные планы и ступени (например, дни подписки, слоты) | `tier_code: str` | Существование `tier_code` в `pricing_config.tiers`, цена и длительность берутся из выбранного тарифа. |
| `configurable` | Конфигуратор ресурсов (слайдеры, переключатели, мультипликаторы) | `components: dict[str, Any]` | Значения компонентов в диапазонах `min`..`max`, расчёт формулы: базовая цена + сумма компонентных цен. |

## Цифровые ключи и пулы по тарифам

- `delivery=key` разрешён только для `price_type` `fixed` и `tiered`.
  `custom`/`configurable` ключами не обслуживаются (нужен внешний ресурс/Lua).
- `digi_keys.pool_key` — стабильный ключ пула: `""` для `fixed`, `code` тарифа
  для `tiered`. Админские API (`/api/v1/admin/services/{id}/keys*`,
  `/api/v1/admin/service-keys*`) принимают `pool_key` или `tier_code` (алиас),
  для `tiered` требуют существующий тариф при импорте и возвращают `pool_key`
  и разбивку остатков `pools`.
- Резерв (`reserve_for_order`) и выдача (`KeyService.issue`) идут строго из
  пула выбранного тарифа (`order_config.tier.code`). Фактическое наличие
  решает PostgreSQL под блокировкой; кэш — только отображение.
- Публичный каталог отдаёт `stock_status`
  (`in_stock | low_stock | out_of_stock`, порог `service.keys_low_threshold`) и
  для `tiered` — `stock_status_by_tier` по кодам тарифов. Точное число ключей
  клиенту не отдаётся; `out_of_stock` = `stock_status == "out_of_stock"`.
- Снимки остатков в Valkey: `cache:stock:{service_id}:{pool_key}` (число
  доступных ключей, без активного `reserved_until`). TTL —
  `min(cache.stock.ttl_sec, секунд до ближайшего активного reserved_until)`.
  Снимок инвалидируется после commit при резерве/освобождении/выдаче и
  админских импорте/удалении. Статические карточки каталога
  (`cache:catalog:service:v2`) хранятся без динамических stock-полей, overlay
  накладывается на чтении; страницы с key-товарами готовым JSON не кэшируются.

## Авторитетный серверный расчёт (Zero Trust to Client)

Расчёт стоимости заказа **никогда не доверяется клиенту**:
* В схеме `PaymentCreate` прямое поле `amount` для `target=service` **запрещено** (вызывает ошибку валидации).
* Перед созданием заказа или счёта на оплату вызывается авторитарный серверный метод:
  `src/services/pricing.py::resolve_service_order(service, custom_amount=..., tier_code=..., components=..., form=...)`
* Метод возвращает `ResolvedOrder`:
  - `price`: итоговая цена (с учётом компонентов, тарифов или произвольной суммы).
  - `duration`: срок действия услуги в днях (или `None` для бессрочных/одноразовых).
  - `effective_settings`: результирующие настройки услуги (глубокое слияние базовых настроек услуги и настроек выбранных компонентов/тарифов).
  - `order_config`: снимок конфигурации заказа для истории.

## Применение промокодов

Скидки применяются сервером строго к авторитетной цене `resolved.price`:
- Процентная скидка или фиксированная сумма.
- Если скидка составляет 100%, создание платежа отклоняется с указанием оформить бесплатную выдачу через `POST /api/v1/user/services/create`.

## Клиентский манифест (`manifest`)

Снимок манифеста Lua-скрипта хранится в `services.settings.manifest`; источник —
`lua_scripts.settings.manifest`. Публичные ответы каталога
(`GET /api/v1/catalog/services` и `GET /api/v1/catalog/services/{id}`) отдают его
отдельным полем `service.manifest`. В `pricing_config.manifest` манифеста больше
нет.

### Публичные slug-маршруты каталога

- `GET /api/v1/catalog/services/by-slug/{slug}` — возвращает активную услугу по
  её `slug` (тот же ответ `Service`, что и `GET /catalog/services/{id}`; для
  неактивной/неизвестной услуги — `404`).
- Плоские маршруты витрины (вложенность каталогов в URL не отражается):
  - `/catalog` — корневая страница каталога;
  - `/catalog/{catalog_slug}` — страница каталога;
  - `/catalog/{service_slug}` — страница корневого товара (`catalog_id = null`);
  - `/catalog/{catalog_slug}/{service_slug}` — страница товара в каталоге
    (проверяется `service.catalog_id === catalog.id`).
- `slug` глобально уникален среди каталогов и услуг: реестр `storefront_slugs`
  и триггеры на `svc_catalogs`/`services` не позволяют двум сущностям занять
  один `slug` (включая неактивные/архивные записи). Админские API при коллизии
  возвращают `409`.
- `GET /api/v1/catalog/services?catalog_id=<id>&include_children=true` — фильтр
  по каталогу вместе со всеми вложенными подкаталогами (по умолчанию
  `include_children=false` — только точный `catalog_id`).
- Параметр `q` в `GET /api/v1/catalog/services` ищет по `name`, `description`
  и `slug` активных услуг.

Витрина использует `manifest` для формы заказа (`client_order_form`), SDUI-макета
(`layout`), просмотра выданной услуги (`view_layout` / `view_manifest` /
`view_form`) и кастомных действий (`custom_actions`). Публикуются только
клиентские поля; админские `settings_form`, `prefill` и `media_download`
остаются в `settings`.

Сервер валидирует присланный `form` строго по `client_order_form` из
`settings.manifest`: обязательные поля должны быть отрисованы витриной и
отправлены при оформлении заказа.

## Передача параметров заказа в Lua (`ctx.order`)

При доставке и исполнении жизненного цикла услуги (`create`, `renew`, `reconfigure`, `upgrade`, `freeze`, `unfreeze`, `stop`, `delete`, `poll`, `custom.*`) исполнитель LuaWorker получает полный контекст заказа:
```lua
ctx.action = "create" | "renew" | "reconfigure" | "upgrade" | "stop" | "delete" | "freeze" | "poll" | "custom.<key>"
ctx.idempotency_key = "usvc:123:create" -- или usvc:<id>:<action>:op:<operation_id>
ctx.lua = { id, slug, name, kind, actions, settings }
ctx.order = {
    amount = "500.00",
    currency = "RUB",
    tier = { code = "pro_month", title = "Pro", duration_seconds = 2592000 },
    group = { code = "vps", title = "VPS" },
    components = { vcpu = 4, ram_gb = 16 },   -- нормализованные значения
    form = { steam_login = "player1" },
    old_config = { ... },                     -- только при reconfigure/upgrade
    new_config = { ... },                     -- только при reconfigure/upgrade
}
ctx.service = {
    id, slug, name, price, duration, params,
    settings = { ... },   -- эффективные настройки услуги (после слияния с тарифом/компонентами)
    actions = { ... },    -- действия, объявленные Lua-скриптом
}
ctx.user = { id, login, email, service = { ... }, payment = <id | nil> }
```

Скрипт Lua может безопасно использовать поля `ctx.order.form` и `ctx.order.components` для автоматического провижининга во внешних API (Pterodactyl, Proxmox, панели хостинга, игровые боты).

## Асинхронные операции ЖЦ (v0.4.0)

HTTP-контракт услуг переведён на единый durable-контур операций: таблица
`operations` + transactional outbox `scheduled_tasks(task_kind="operation")`.
HTTP-обработчик никогда не вызывает LuaWorker синхронно и не удерживает
DB-транзакцию на время внешнего вызова.

| Эндпоинт | Ответ | Что происходит |
|---|---|---|
| `POST /api/v1/user/services/create` | `201 Created`, `Location`, `Order` (`status=pending`, `operation_id`) | Под `lock_account` списывается цена/резервируется промокод, создаётся заказ `pending`, операция `service.create` и outbox `svc_deliver`; `Idempotency-Key` возвращает тот же заказ. |
| `POST /api/v1/user/services/{id}/action` | `202 Accepted`, `Location: /api/v1/user/operations/{op}`, `Operation` | Валидация статуса/прав/step-up (`custom.*`), затем операция `service.action` + outbox. Поддерживается `Idempotency-Key`. Worker выполняет Lua вне DB, применяет `state/expires_at/product_key`, отменяет/перепланирует `svc_expire`/`svc_auto_renew`/`cfg:*`, публикует `order.updated`/`operation.updated` и event-outbox `service.custom_action`. |
| `POST /api/v1/user/services/{id}/renew` | `202 Accepted`, `Location`, `Operation` | В accept-транзакции под `lock_account`: расчёт quote, списание баланса/бонусов (`charged_bonus`/`charged_balance` в `request_payload`), резерв промокода, операция `service.renew` + outbox. Worker выполняет Lua `renew` (+`reconfigure` при смене конфигурации) вне DB, затем применяет продление и перепланирует истечение/автопродление. При терминальной ошибке компенсатор возвращает списание и снимает резерв промокода; для provider-paid renew платёж переводится в `review` + admin-задача. |
| `POST /api/v1/user/services/{id}/upgrade` | `202 Accepted`, `Location`, `Operation` | Prorated delta списывается в accept-транзакции; worker применяет Lua `upgrade` и новый `order_config`/цену. Ошибка → возврат списания (или `review` для provider-paid). |
| `PATCH /api/v1/user/services/{id}/auto-renew` | `200 OK`, `Order` | Синхронно меняет флаг и планирует/отменяет `svc_auto_renew`. Само продление — split-задача worker'а: проверка, списание и операция `service.auto_renew` + outbox; недостаток баланса увеличивает `auto_renew_attempts`, перепланирует повтор и ставит event-outbox `service.auto_renew.failed`. Успех сбрасывает attempts и ставит `service.auto_renew.success`. |
| `POST /api/v1/promocodes/redeem` (`kind=service`) | `201 Created`, `Location`, `PromoResult` (`operation_id`, `status=pending`) | Создаёт pending-заказ, резервирует код, операцию `promo.redeem_service` и outbox `svc_deliver`; выдача идёт worker'ом. |
| `POST /api/v1/admin/orders/{id}/action` | `202 Accepted`, `OperationAdmin` | Операция `service.action` с `actor_id=admin`. |
| `POST /api/v1/admin/orders/{id}/retry` | `202 Accepted`, `OperationAdmin` | Операция `service.retry`: `provisioning` → `svc_provision_poll`; `failed` → `svc_deliver` с `force=true` (доставка не блокируется прежним `delivery_credit`, попытки сбрасываются). |
| `POST /api/v1/admin/orders/quote` | `200 OK`, `OrderGrantQuoteOut` | Серверный preview ручной выдачи через `resolve_service_order`: валидирует `custom_amount`/`tier_code`/`components`/`form` и возвращает цену, длительность и `order_config` для формы админки. |
| `POST /api/v1/admin/orders/grant` | `201 Created`, `Location` | Pending-заказ, операция `service.create` + outbox `svc_deliver`; принимает параметры прайсинга (`custom_amount`, `tier_code`, `components`, `form`) с той же валидацией, что quote; при `charge=true` списание идёт в accept-транзакции. |

Общие правила контура:

- Одна активная операция (`pending`/`processing`) на `(target_type, target_id)`;
  повторный запрос без `Idempotency-Key` во время активной операции получает
  `409`. С `Idempotency-Key` возвращается существующая операция (при другом
  теле запроса — `409`).
- `BillingTaskConsumer` забирает `operation`-задачи с lease + heartbeat,
  выполняет `prepare -> Lua/внешний вызов вне DB -> apply`, фиксирует
  `result_payload`/`error_*`. Ошибки Lua/провайдера ретраятся с backoff до
  `max_attempts`; после `dead` операция переводится в `failed`/`review` и
  компенсируется в транзакции consumer'а.
- SSE-события `order.updated`, `operation.updated`, `payment.updated` —
  best-effort подсказки; источник истины — `GET`-эндпоинты заказа, платежа и
  `GET /api/v1/user/operations/{id}` / `GET /api/v1/admin/operations/jobs/{id}`.
- `Idempotency-Key` из `POST /user/services/create` сохраняется в операции
  `service.create`; разрешить ключ в `payment_id`/`order_id`/`operation_id`
  можно через `GET /api/v1/user/idempotency/{key}` (см. `docs/payments.md`).
- Триггеры (`order.created`, `payment.paid`, `service.delivered`,
  `service.auto_renew.*` и т.д.) пишутся в event-outbox
  (`scheduled_tasks(task_kind="trigger_event")`) в той же транзакции, что и
  бизнес-изменение; worker исполняет Lua/email-действия вне DB с retry/DLQ.
  Каталог событий — `src/lifecycle/triggers/events.py`.

## In-app уведомления (серверные)

Помимо эфемерных SSE-статусов (`payment.updated`, `order.created`,
`order.updated`, `operation.updated`), клиент показывает серверные
уведомления из БД. Они хранятся в `notifications` (определения рассылок) и
`account_notifications` (снимок для конкретного аккаунта, `seen_at`/`read_at`,
`expires_at`).

- Админ API: `GET/POST /api/v1/admin/notifications`,
  `GET/DELETE /api/v1/admin/notifications/{id}`,
  `POST /api/v1/admin/notifications/{id}/cancel`,
  `POST /api/v1/admin/notifications/audience/preview`,
  `GET/PUT /api/v1/admin/notifications/settings` (права
  `notifications.read` / `notifications.manage`).
- Аудитория: `all`, `roles`, `accounts` или `filters` (роли,
  `email_verified`, даты регистрации, `custom_public`).
- Расписание: сейчас, один раз в дату/время или ежедневно до
  `repeat_until`; доставка идёт фоновой задачей `scheduled_tasks`
  `task_kind="notif_send"`. При повторе задача перепланируется на следующий
  день; уникальный `dedup_key` не даёт продублировать доставку при retry.
- Retention по умолчанию `notifications.retention_days = 3`; у конкретного
  уведомления можно задать свой `expires_at`. Просроченные
  `account_notifications` удаляет `NotificationCleaner`.
- Пользователь API: `GET /api/v1/user/notifications`,
  `POST /api/v1/user/notifications/read-all`,
  `POST /api/v1/user/notifications/{id}/seen`,
  `POST /api/v1/user/notifications/{id}/read`.
- Новое серверное уведомление публикуется в account SSE событием
  `notification.created` (best-effort; REST остаётся источником истины).
- Системные события (`payment.updated` и др.) в БД не записываются: карта их
  включения хранится в `notifications.system_events`, отдаётся в
  `/api/v1/branding/client` и фильтрует локальные уведомления клиента.
- Email-канал уведомлений и отправка писем/кодов в этом этапе не менялись.
