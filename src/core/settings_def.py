"""Реестр настроек, хранимых в таблице ``settings`` (key-value в БД)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable


# Кастеры строкового значения настройки к нужному типу.
def _to_bool(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _to_int(raw: str) -> int:
    return int(raw)


_CASTERS: dict[str, Callable[[str], Any]] = {
    "str": str,
    "int": _to_int,
    "bool": _to_bool,
    "json": json.loads,
}


@dataclass(frozen=True)
class SettingDef:
    """Описание одной настройки в БД."""

    key: str
    source: str | None
    type: str = "str"
    secret: bool = False
    system: bool = False
    protected: bool = False
    group: str = "general"
    desc: str = ""
    default: str | None = None

    def cast(self, raw: str) -> Any:
        """Привести строковое значение из БД к типу настройки."""
        return _CASTERS[self.type](raw)


DEFAULT_ADMIN_THEME: dict[str, str] = {
    "primary": "#009080",
    "primaryDark": "#0C5E53",
    "surface": "#0D504B",
}

DEFAULT_CLIENT_THEME: dict[str, str] = {
    "primary": "#009080",
    "accentHover": "#00A896",
    "primaryDark": "#0C5E53",
    "background": "#0A0A0B",
    "surface": "#171719",
}

DEFAULT_THEMES: dict[str, dict[str, str]] = {
    "admin": DEFAULT_ADMIN_THEME,
    "client": DEFAULT_CLIENT_THEME,
}


# --- Каталог настроек --------------------------------------------------------
# Увеличивать при добавлении новых SettingDef, чтобы существующие БД
# досинхронизировали недостающие ключи на старте.
SETTINGS_SEED_VERSION = "2"

SETTINGS: tuple[SettingDef, ...] = (
    # SMTP
    SettingDef("smtp.host", "SMTP_HOST", group="smtp", desc="SMTP сервер"),
    SettingDef("smtp.port", "SMTP_PORT", type="int", group="smtp", desc="SMTP порт"),
    SettingDef("smtp.user", "SMTP_USER", group="smtp", desc="SMTP логин"),
    SettingDef("smtp.pass", "SMTP_PASS", secret=True, group="smtp", desc="SMTP пароль"),
    SettingDef("smtp.from", "SMTP_FROM", group="smtp", desc="Адрес отправителя"),
    SettingDef("smtp.from_name", "SMTP_FROM_NAME", group="smtp", desc="Имя отправителя"),
    SettingDef(
        "smtp.tls", "SMTP_TLS", type="bool", group="smtp", desc="Использовать TLS"
    ),
    SettingDef(
        "smtp.encryption",
        "SMTP_ENCRYPTION",
        group="smtp",
        default="starttls",
        desc="Режим шифрования SMTP (ssl, starttls, none)",
    ),
    SettingDef(
        "smtp.timeout",
        "SMTP_TIMEOUT",
        type="int",
        group="smtp",
        default="10",
        desc="Таймаут подключения к SMTP (сек)",
    ),
    # Почтовый транспорт (SMTP / Lua)
    SettingDef(
        "mail.driver",
        "MAIL_DRIVER",
        group="mail",
        default="smtp",
        desc="Почтовый транспорт: smtp или lua",
    ),
    SettingDef(
        "mail.lua_script_id",
        "MAIL_LUA_SCRIPT_ID",
        type="int",
        group="mail",
        desc="ID Lua-скрипта почтового транспорта",
    ),
    SettingDef(
        "mail.lua_script_version",
        "MAIL_LUA_SCRIPT_VERSION",
        group="mail",
        desc="Версия Lua-скрипта почтового транспорта",
    ),
    # Цифровые ключи и услуги
    SettingDef(
        "service.keys_low_threshold",
        "KEYS_LOW_THRESHOLD",
        type="int",
        group="services",
        desc="Порог малого остатка цифровых ключей",
    ),
    # Почтовые коды (подтверждение email / сброс пароля)
    SettingDef(
        "mail.code_ttl",
        "VERIFY_TOKEN_TTL",
        type="int",
        group="mail",
        desc="TTL кода подтверждения email и сброса пароля, секунды",
    ),
    SettingDef(
        "mail.code_digits",
        None,
        type="int",
        group="mail",
        desc="Длина числового кода подтверждения email, цифр",
    ),
    SettingDef(
        "password.reset.method",
        None,
        group="mail",
        desc="Способ сброса пароля: 'code' (числовой код по email), "
        "'token' (ссылка с временным токеном по email), 'authenticated' "
        "(email-сброс выключен, только смена пароля в профиле по старому "
        "паролю) или 'disabled' (сброс пароля недоступен вообще)",
    ),
    # Имена базовых ролей больше НЕ хранятся здесь: Role.name уже пишется в
    # БД при первом запуске (см. utils/init/role.py), а settings-копия имени
    # никогда не перечитывается после инициализации — она была мёртвым
    # "украшением" в admin Raw Settings (выглядит редактируемым, но правка
    # ни на что не влияет). Имя роли теперь читается только из ENV в момент
    # инициализации (см. utils/init/__init__.py::_role_names) и нигде не
    # дублируется в settings.
    # Реферальная программа
    SettingDef(
        "referral.percent",
        "REFERRAL_PERCENT",
        type="int",
        group="referral",
        desc="Глобальный процент отчислений рефереру (бонусный баланс), %",
    ),
    # Флаги состояния системы (выставляются bootstrap-проверками/инициализацией,
    # не подлежат ручной правке или удалению через admin settings API — см.
    # SettingDef.system).
    SettingDef(
        "system.initialized",
        None,
        type="bool",
        group="system",
        system=True,
        desc="Первичная инициализация уже выполнена (единый флаг; выставляется "
        "utils/init один раз и больше не должен трогаться вручную)",
    ),
    SettingDef(
        "system.settings_seed_version",
        None,
        group="system",
        system=True,
        desc="Версия seed-каталога настроек; при смене версии недостающие "
        "настройки досинхронизируются из ENV/default",
    ),
    SettingDef(
        "system.fs_insecure",
        None,
        type="bool",
        group="system",
        system=True,
        desc="Небезопасные права на файлы data/* (выставляется access-проверкой)",
    ),
    # Триггеры: анти-петля и повторные попытки
    SettingDef(
        "triggers.max_retries",
        None,
        type="int",
        group="triggers",
        desc="Максимум попыток выполнения одного действия триггера",
    ),
    SettingDef(
        "triggers.max_fires_per_event_per_minute",
        None,
        type="int",
        group="triggers",
        desc="Анти-петля: лимит срабатываний одного события в минуту",
    ),
    # Анти-брутфорс логина (доп. блокировка поверх общего rate_limit)
    SettingDef(
        "auth.lockout.max_attempts",
        None,
        type="int",
        group="auth",
        desc="Порог неудачных попыток входа (по логину/IP) до временной блокировки",
    ),
    SettingDef(
        "auth.lockout.window_sec",
        None,
        type="int",
        group="auth",
        desc="Длительность блокировки/окна счётчика неудачных попыток входа, секунды",
    ),
    SettingDef(
        "auth.2fa.required_for_admin",
        None,
        type="bool",
        group="auth",
        desc="Требовать TOTP-двухфакторку от ролей, допущенных в админку: пока "
        "фактор не включён, такие аккаунты не могут выполнять админские "
        "действия (кроме самой настройки 2FA)",
    ),
    SettingDef(
        "auth.registration_enabled",
        None,
        type="bool",
        group="auth",
        default="true",
        desc="Разрешить самостоятельную регистрацию новых пользователей (по умолчанию включено)",
    ),
    SettingDef(
        "auth.2fa.email_reset_enabled",
        None,
        type="bool",
        group="auth",
        default="false",
        desc="Разрешить сброс 2FA по одноразовому коду на подтверждённую почту "
        "(по умолчанию выключено)",
    ),
    SettingDef(
        "auth.security_mail.first_verified_only",
        None,
        type="bool",
        group="auth",
        default="false",
        desc="Отправлять критичные письма (сброс пароля / сброс 2FA) только на "
        "первую подтверждённую почту аккаунта",
    ),
    # GDPR (по умолчанию полностью выключен — включается отдельно по юрисдикции)
    SettingDef(
        "gdpr.enabled",
        None,
        type="bool",
        group="gdpr",
        default="false",
        desc="Включить модуль соответствия GDPR (по умолчанию выключен)",
    ),
    SettingDef(
        "gdpr.export.enabled",
        None,
        type="bool",
        group="gdpr",
        default="false",
        desc="Разрешить пользователям запрашивать выгрузку персональных данных (GDPR Art. 15/20)",
    ),
    SettingDef(
        "gdpr.erasure.enabled",
        None,
        type="bool",
        group="gdpr",
        default="false",
        desc="Разрешить пользователям запрашивать удаление/анонимизацию аккаунта (GDPR Art. 17)",
    ),
    SettingDef(
        "gdpr.export.security_cooldown_hours",
        None,
        type="int",
        group="gdpr",
        default="24",
        desc="Кулдаун (в часах) на выгрузку данных после смены email или пароля (0 — отключить)",
    ),
    SettingDef(
        "gdpr.export.allow_cooldown_bypass_with_2fa",
        None,
        type="bool",
        group="gdpr",
        default="false",
        desc="Разрешить обход кулдауна выгрузки при подтверждении свежим 2FA-кодом",
    ),
    SettingDef(
        "gdpr.export.rate_limit_hours",
        None,
        type="int",
        group="gdpr",
        default="24",
        desc="Минимальный интервал (в часах) между повторными выгрузками данных GDPR",
    ),
    # Lua: таймаут вызова, ретраи и диагностика памяти
    SettingDef(
        "lua.call_timeout_sec",
        "LUA_CALL_TIMEOUT",
        type="int",
        group="lua",
        desc="Таймаут одного вызова к LuaWorker, секунды",
    ),
    SettingDef(
        "lua.memory_warn_mb",
        "LUA_MEMORY_WARN_MB",
        type="int",
        group="lua",
        default="64",
        desc="Мягкий порог памяти Lua-скрипта, МБ (по умолчанию 64)",
    ),
    SettingDef(
        "lua.diagnostics_retention_days",
        "LUA_DIAGNOSTICS_RETENTION_DAYS",
        type="int",
        group="lua",
        default="7",
        desc="Срок хранения диагностических дампов Lua, дней (по умолчанию 7)",
    ),
    SettingDef(
        "lua.max_retries",
        None,
        type="int",
        group="lua",
        desc="Сколько раз повторить вызов LuaWorker при таймауте, прежде чем "
        "вернуть ошибку",
    ),
    SettingDef(
        "lua.retry_backoff_sec",
        None,
        type="int",
        group="lua",
        desc="Пауза перед повтором вызова LuaWorker, секунды",
    ),
    # Медиа: грейс-период очистки "осиротевших" записей (анти-TOCTOU)
    SettingDef(
        "media.cleanup_grace_sec",
        None,
        type="int",
        group="media",
        desc="Не удалять при очистке медиа-записи младше этого возраста, секунды "
        "(защита от удаления только что загруженного, ещё не привязанного файла)",
    ),
    # Медиа: лимиты загрузки — редактируются из админки без передеплоя
    # mediaworker (он читает те же ключи из settings/Valkey-кэша, см.
    # mediaworker/src/utils/settings.py).
    SettingDef(
        "media.small_max_bytes",
        "MEDIA_SMALL_MAX_BYTES",
        type="int",
        group="media",
        desc="Лимит байт для аккаунтов без media.upload.video",
    ),
    SettingDef(
        "media.max_bytes",
        "MEDIA_MAX_BYTES",
        type="int",
        group="media",
        desc="Лимит байт для аккаунтов с media.upload.video",
    ),
    SettingDef(
        "media.uploads_per_hour",
        "MEDIA_UPLOADS_PER_HOUR",
        type="int",
        group="media",
        desc="Загрузок в час для аккаунтов без media.upload.video "
        "(у media.upload.video часовой лимит не применяется)",
    ),
    SettingDef(
        "user.media.limit",
        "USER_MEDIA_LIMIT",
        type="int",
        group="media",
        desc="Максимум медиа-файлов на аккаунт (без media.upload.video/"
        "admin.media.upload — у них лимит не применяется)",
    ),
    SettingDef(
        "media.quota.image_bytes",
        "MEDIA_QUOTA_IMAGE_BYTES",
        type="int",
        group="media",
        desc="Суммарный объём хранимых медиа на аккаунт без media.upload.video "
        "(SUM(size) по всем его system_media)",
    ),
    SettingDef(
        "media.quota.video_bytes",
        "MEDIA_QUOTA_VIDEO_BYTES",
        type="int",
        group="media",
        desc="Суммарный объём хранимых медиа на аккаунт с media.upload.video "
        "(раньше такого потолка не было вообще — HIGH-2)",
    ),
    SettingDef(
        "media.avatar_attach_deadline_sec",
        None,
        type="int",
        group="media",
        desc="Сколько секунд ждать подтверждения загруженного кандидата "
        "аватарки (PUT /me/avatar), прежде чем автоматически удалить его — "
        "иначе брошенные попытки подбора фото навсегда съедают слот "
        "user.media.limit",
    ),
    SettingDef(
        "media.auto_cleanup_interval_sec",
        None,
        type="int",
        group="media",
        desc="Как часто billing сам прогоняет очистку осиротевших медиа "
        "(тот же orphans(), что и ручной POST /admin/media/cleanup)",
    ),
    # Валюта инстанса и конвертация зачислений
    SettingDef(
        "billing.currency",
        None,
        group="billing",
        desc="Базовая валюта инстанса (ISO-код). Баланс аккаунта ведётся "
        "только в ней; платежи в других валютах конвертируются при зачислении",
    ),
    SettingDef(
        "billing.fx.source",
        None,
        group="billing",
        desc="Источник курсов: 'manual' (только billing.fx.rates) или 'api' "
        "(провайдер из billing.fx.provider; ручные курсы имеют приоритет)",
    ),
    SettingDef(
        "billing.fx.sources",
        None,
        type="json",
        group="billing",
        desc="Упорядоченный список источников курсов валют (приоритеты 0..N): "
        '[{"id": "...", "type": "provider"|"lua"|"manual", "name": "...", "enabled": true}, ...]',
    ),
    SettingDef(
        "billing.fx.rates",
        None,
        type="json",
        group="billing",
        desc='Ручные курсы вида {"USD": "95.5"} — сколько базовой валюты стоит '
        "одна единица указанной",
    ),
    SettingDef(
        "billing.fx.provider",
        None,
        group="billing",
        desc="Готовый источник курсов (cbr/frankfurter/erapi/exchangerate_api/"
        "openexchangerates) либо 'lua' — курсы отдаёт скрипт billing.fx.lua_slug",
    ),
    SettingDef(
        "billing.fx.api_key",
        None,
        secret=True,
        group="billing",
        desc="Ключ доступа к провайдеру курсов (нужен не всем)",
    ),
    SettingDef(
        "billing.fx.lua_slug",
        None,
        group="billing",
        desc="Slug Lua-скрипта, отдающего курсы (для billing.fx.provider=lua). "
        'Скрипт должен вернуть { public = { rates = { USD = "95.5" } } }',
    ),
    SettingDef(
        "billing.fx.cache_ttl_sec",
        None,
        type="int",
        group="billing",
        desc="TTL кэша курсов, полученных от провайдера, секунды",
    ),
    SettingDef(
        "billing.fx.markup_percent",
        None,
        type="int",
        group="billing",
        desc="Спред при конвертации, % — на столько уменьшается зачисляемая "
        "сумма (0 — конвертация по курсу без наценки)",
    ),
    SettingDef(
        "billing.fx.fail_open",
        None,
        type="bool",
        group="billing",
        desc="Использовать последние сохранённые курсы из БД при сбое внешнего источника (Fail-Open)",
    ),
    SettingDef(
        "billing.settlement.missing_service_policy",
        None,
        group="billing",
        default="balance",
        desc="Что делать с подтверждённым платежом, если услуга не найдена: "
        "balance (зачислить на баланс), review (ручной разбор) или refund "
        "(вернуть через провайдера; при недоступности — fallback)",
    ),
    SettingDef(
        "billing.settlement.refund_fallback",
        None,
        group="billing",
        default="balance",
        desc="Fallback для missing_service_policy=refund, если refund недоступен: "
        "balance или review",
    ),
    SettingDef(
        "billing.pay_recheck.after_sec",
        "BILLING_PAY_RECHECK_AFTER",
        type="int",
        group="billing",
        default="900",
        desc="Пауза до первой/следующей плановой сверки pending-платежа, секунды",
    ),
    SettingDef(
        "billing.pay_recheck.interval_sec",
        "BILLING_PAY_RECHECK_INTERVAL",
        type="int",
        group="billing",
        default="300",
        desc="Пауза между автоматическими повторными сверками платежа, секунды",
    ),
    SettingDef(
        "billing.pay_recheck.max_attempts",
        "BILLING_PAY_RECHECK_MAX",
        type="int",
        group="billing",
        default="5",
        desc="Максимум автоматических сверок платежа до REVIEW/отмены",
    ),
    # Заказы: повтор выдачи и компенсация при окончательном провале
    SettingDef(
        "orders.delivery.max_attempts",
        None,
        type="int",
        group="orders",
        desc="Сколько раз повторить выдачу услуги после ошибки, прежде чем "
        "признать её проваленной и вернуть сумму на внутренний баланс",
    ),
    SettingDef(
        "orders.delivery.retry_backoff_sec",
        None,
        type="int",
        group="orders",
        desc="Пауза между повторами выдачи услуги, секунды",
    ),
    SettingDef(
        "orders.delivery.failure_policy",
        None,
        group="orders",
        default="balance",
        desc="Что делать после исчерпания retry выдачи не-key услуги: "
        "balance, review или refund",
    ),
    SettingDef(
        "keys.reservation.mode",
        None,
        group="orders",
        default="none",
        desc="Резервировать ли цифровой ключ при создании pending-платежа: "
        "none или ttl",
    ),
    SettingDef(
        "keys.reservation.ttl_sec",
        None,
        type="int",
        group="orders",
        default="1800",
        desc="TTL резерва ключа для pending-заказа, секунды",
    ),
    SettingDef(
        "keys.shortage.policy",
        None,
        group="orders",
        default="balance",
        desc="Что делать, если к моменту выдачи ключей не осталось: "
        "balance, review или refund",
    ),
    # Аналитика: продвинутый уровень (Polars) — кэш и параметры расчётов
    SettingDef(
        "analytics.advanced.cache_ttl_sec",
        None,
        type="int",
        group="analytics",
        desc="TTL кэша сводки продвинутой аналитики в Valkey, секунды",
    ),
    SettingDef(
        "analytics.churn.inactive_days",
        None,
        type="int",
        group="analytics",
        desc="Порог неактивности (дней без paid-платежа) для расчёта churn-rate",
    ),
    # UI/брендинг: admin-панель и клиентское приложение.
    # ``name`` — единственная настройка, которая гарантированно сидится при
    # первом запуске (см. utils/init/settings.py) — public-роут
    # api/v1/branding.py читает её как есть, не изобретая дефолт "на лету".
    # ``protected`` — можно менять, но нельзя удалить: без неё branding
    # эндпоинт остался бы без названия (в таблице кроме name ничего гарантированно
    # нет — logo/favicon/theme опциональны и заполняются вручную из админки).
    SettingDef(
        "ui.admin.name",
        "UI_ADMIN_NAME",
        group="ui",
        protected=True,
        desc="Название в шапке/тайтле admin UI",
    ),
    SettingDef(
        "ui.admin.login_notice",
        None,
        group="ui",
        desc="Кастомный текст / оповещение на экране входа в admin UI",
    ),
    SettingDef("ui.admin.logo", None, group="ui", desc="Токен медиа логотипа admin UI"),
    SettingDef(
        "ui.admin.favicon", None, group="ui", desc="Токен медиа favicon admin UI"
    ),
    SettingDef(
        "ui.admin.theme",
        None,
        type="json",
        group="ui",
        desc="Произвольная JSON-тема admin UI",
        default=json.dumps(DEFAULT_ADMIN_THEME),
    ),
    # Настройки frontend админ-панели (ui.admin.settings.*)
    SettingDef(
        "ui.admin.settings.mediadialog.enabled",
        None,
        type="bool",
        group="ui",
        desc="Включить модальный диалог настройки загрузки медиа",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.gif_format",
        None,
        group="ui",
        desc="Формат GIF по умолчанию (gif/webm/webp)",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.video_format",
        None,
        group="ui",
        desc="Формат видео по умолчанию (webm/original/mp4)",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.video_codec",
        None,
        group="ui",
        desc="Видеокодек по умолчанию",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.audio_codec",
        None,
        group="ui",
        desc="Аудиокодек по умолчанию",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.scale",
        None,
        group="ui",
        desc="Разрешение видео по умолчанию",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.poster_scale",
        None,
        group="ui",
        desc="Разрешение постера видео по умолчанию",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.crf",
        None,
        type="int",
        group="ui",
        desc="CRF видео по умолчанию",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.video_preset",
        None,
        group="ui",
        desc="Пресет скорости/сжатия видео по умолчанию (veryfast, medium...)",
    ),
    SettingDef(
        "ui.admin.settings.mediadialog.default.audio_bitrate",
        None,
        group="ui",
        desc="Битрейт аудио по умолчанию (128k, 192k...)",
    ),
    SettingDef(
        "ui.client.name",
        "UI_CLIENT_NAME",
        group="ui",
        protected=True,
        desc="Название клиентского приложения",
    ),
    SettingDef(
        "ui.client.login_notice",
        None,
        group="ui",
        desc="Кастомный текст / оповещение на экране входа клиента",
    ),
    SettingDef("ui.client.logo", None, group="ui", desc="Токен медиа логотипа клиента"),
    SettingDef(
        "ui.client.favicon", None, group="ui", desc="Токен медиа favicon клиента"
    ),
    SettingDef(
        "ui.client.mascot", None, group="ui", desc="Токен медиа маскота входа клиента"
    ),
    SettingDef(
        "ui.client.mascot_not_found",
        None,
        group="ui",
        desc="Токен медиа маскота страницы 404 клиента",
    ),
    SettingDef(
        "ui.client.catalog_banner",
        None,
        group="ui",
        desc="Токен медиа баннера каталога клиента",
    ),
    SettingDef(
        "ui.client.theme",
        None,
        type="json",
        group="ui",
        desc="Произвольная JSON-тема клиента",
        default=json.dumps(DEFAULT_CLIENT_THEME),
    ),
    SettingDef(
        "ui.client.settings.support_link",
        None,
        group="ui",
        desc="Ссылка на поддержку в клиентском UI",
    ),
    SettingDef(
        "ui.client.settings.telegram_channel",
        None,
        group="ui",
        desc="Ссылка на Telegram-канал в клиентском UI",
    ),
    SettingDef(
        "ui.client.settings.telegram_chat",
        None,
        group="ui",
        desc="Ссылка на Telegram-чат в клиентском UI",
    ),
    SettingDef(
        "ui.client.settings.discord_link",
        None,
        group="ui",
        desc="Ссылка на Discord в клиентском UI",
    ),
    # Rate limiting: переопределения правил по категории (см.
    # dependencies/ratelimit.py). Значение — JSON {"max_hits": N, "window": N}.
    # Создаётся только через admin/settings/ratelimits.py (не сидится из ENV —
    # ENV-дефолт применяется в коде, когда строки в settings нет вообще).
    # Есть также ``ratelimit.scope.<scope>`` — точечные override по конкретному
    # роуту (``scope`` — открытый набор строк из вызовов ``rate_limit(scope, ...)``
    # по всему коду, поэтому в каталог заранее не заносится: SystemSettingsMngr
    # умеет читать/писать незарегистрированные ключи).
    SettingDef(
        "ratelimit.kind.default",
        None,
        type="json",
        group="ratelimit",
        desc="Override лимита категории 'default': {max_hits, window}",
    ),
    SettingDef(
        "ratelimit.kind.auth",
        None,
        type="json",
        group="ratelimit",
        desc="Override лимита категории 'auth': {max_hits, window}",
    ),
    SettingDef(
        "ratelimit.kind.mail",
        None,
        type="json",
        group="ratelimit",
        desc="Override лимита категории 'mail': {max_hits, window}",
    ),
    SettingDef(
        "ratelimit.kind.sensitive",
        None,
        type="json",
        group="ratelimit",
        desc="Override лимита категории 'sensitive': {max_hits, window}",
    ),
    # Сессии (см. services/auth.py::TokenSvc) — TTL записи об активной
    # сессии (ip/device) в Valkey, не путать с REFRESH_TOKEN_TTL самого
    # токена. Не сидится из ENV — дефолт применяется в коде, если строки нет.
    SettingDef(
        "session.ttl",
        None,
        type="int",
        group="session",
        desc="TTL записи об активной сессии в секундах (по умолчанию 86400)",
    ),
    SettingDef(
        "session.max_active",
        None,
        type="int",
        group="session",
        desc="Максимальное количество активных refresh-сессий на аккаунт",
    ),
    # Публичный каталог и пагинация
    SettingDef(
        "notifications.retention_days",
        None,
        type="int",
        group="notifications",
        default="3",
        desc="Срок хранения серверных in-app уведомлений по умолчанию (дней)",
    ),
    SettingDef(
        "notifications.system_events",
        None,
        type="json",
        group="notifications",
        desc="Карта включённых системных событий (эфемерные уведомления клиента)",
    ),
    SettingDef(
        "email_domains.mode",
        None,
        type="str",
        group="security",
        desc="Режим email-доменов: blacklist (запрещённые) или whitelist (разрешённые)",
    ),
    # Настройки каталога и лимитов
    SettingDef(
        "catalog.access_mode",
        None,
        type="str",
        group="catalog",
        desc="Доступ к каталогу: public (все) или authenticated (только авторизованные)",
    ),
    SettingDef(
        "catalog.limit_max_guest",
        None,
        type="int",
        group="catalog",
        desc="Максимальный размер страницы (limit) для гостей / неавторизованных запросов (по умолч. 20)",
    ),
    SettingDef(
        "catalog.limit_max_auth",
        None,
        type="int",
        group="catalog",
        desc="Максимальный размер страницы (limit) для авторизованных клиентов (по умолч. 100)",
    ),
    SettingDef(
        "catalog.public.limit_step",
        None,
        type="int",
        group="catalog",
        desc="Шаг квантования limit для всех запросов (5 или 10)",
    ),
    # Кэширование каталога
    SettingDef(
        "catalog.cache.enabled",
        "1",
        type="bool",
        group="cache",
        desc="Включить кэширование публичного каталога в Valkey (1 - включено, 0 - выключено)",
    ),
    SettingDef(
        "cache.catalog.ttl_sec",
        "3600",
        type="int",
        group="cache",
        desc="TTL кэша публичного каталога в Valkey (секунды, по умолчанию 3600)",
    ),
    SettingDef(
        "cache.stock.ttl_sec",
        None,
        type="int",
        group="cache",
        default="30",
        desc="Максимальный TTL снимка остатков ключей в Valkey (секунды, по умолчанию 30; дополнительно ограничивается ближайшим reserved_until)",
    ),
    # Защита от перебора и автоматический бан (Auto-Ban)
    SettingDef(
        "security.autoban.enabled",
        None,
        type="bool",
        group="security",
        desc="Автоматическая временная блокировка IP при превышении лимитов",
    ),
    SettingDef(
        "security.autoban.threshold",
        None,
        type="int",
        group="security",
        desc="Количество нарушений лимитов для срабатывания автобана (по умолчанию 5)",
    ),
    SettingDef(
        "security.autoban.window_sec",
        None,
        type="int",
        group="security",
        desc="Окно отслеживания нарушений лимитов в секундах (по умолчанию 60)",
    ),
    SettingDef(
        "security.autoban.duration_sec",
        None,
        type="int",
        group="security",
        desc="Длительность блокировки IP в секундах (по умолчанию 900 — 15 минут)",
    ),
    # Гостевой чекаут и магазин
    SettingDef(
        "shop.guest_checkout.enabled",
        "1",
        type="bool",
        group="shop",
        desc="Разрешить гостевой чекаут без авторизации",
    ),
    SettingDef(
        "shop.guest_checkout.existing_user_policy",
        "allow_require_auth_to_view",
        type="str",
        group="shop",
        desc="Политика при заказе на email существующего пользователя: "
        "allow_require_auth_to_view (разрешить создание, но скрыть чувствительные данные до авторизации) или "
        "require_login (запретить покупку без входа в аккаунт)",
    ),
    SettingDef(
        "shop.guest.claim_code_ttl",
        "600",
        type="int",
        group="shop",
        desc="Время жизни OTP-кода подтверждения гостевого аккаунта в секундах (по умолчанию 600 — 10 минут)",
    ),
    SettingDef(
        "shop.guest.order_token_ttl",
        "86400",
        type="int",
        group="shop",
        desc="Время жизни токена просмотра заказа гостем в секундах (по умолчанию 86400 — 24 часа)",
    ),
)

_BY_KEY: dict[str, SettingDef] = {d.key: d for d in SETTINGS}


def by_key(key: str) -> SettingDef | None:
    """Найти описание настройки по ключу (или ``None``, если не зарегистрирована)."""
    return _BY_KEY.get(key)


def seed_defs() -> tuple[SettingDef, ...]:
    """Настройки, подлежащие сидингу из окружения (у которых задан ``source``)."""
    return tuple(d for d in SETTINGS if d.source is not None)


def default_defs() -> tuple[SettingDef, ...]:
    """Настройки с явным значением по умолчанию (сидятся при отсутствии в БД)."""
    return tuple(d for d in SETTINGS if d.default is not None)


def group_keys(group: str) -> tuple[str, ...]:
    """Ключи настроек заданной группы."""
    return tuple(d.key for d in SETTINGS if d.group == group)


__all__ = [
    "SettingDef",
    "SETTINGS",
    "DEFAULT_ADMIN_THEME",
    "DEFAULT_CLIENT_THEME",
    "DEFAULT_THEMES",
    "by_key",
    "seed_defs",
    "default_defs",
    "group_keys",
]
