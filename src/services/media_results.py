"""Консьюмер результатов конвертации медиа (mediaworker → billing)."""

from __future__ import annotations

import asyncio
import json
import logging

import valkey.asyncio as valkey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.system_media import SystemMediaMngr
from core.config import AppConfig
from utils.idempotency import once, release_once
from messaging.mediabus import MediaBus
from utils.retry import attempts, clear_attempts
from telemetry.otel import span_from_carrier
from telemetry.metrics import bus_signature_rejected_total
from security.sec.bus_sign import verify_fields
from dependencies.sec import make_secbox
from models.system_settings import SystemSettingsMngr
from services.scheduler_outbox import schedule_media_expire
from utils.datetime_utils import utc_now
from datetime import timedelta

log = logging.getLogger("saviorbill.media")

# Тот же префикс, что и ``billing_loop._MED`` — общая ZSET-очередь биллинга,
# один "словарь" префиксов на всю систему (см. billing_loop.py).
_MED_PREFIX = "med:"


class MediaResults:
    """Фоновый консьюмер стрима результатов конвертации медиа."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        vk: valkey.Valkey,
        cfg: AppConfig,
    ) -> None:
        self.sm = sessionmaker
        self.vk = vk
        self.cfg = cfg
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def _ensure_group(self) -> None:
        try:
            await self.vk.xgroup_create(
                self.cfg.MEDIA_RESULT_STREAM,
                self.cfg.MEDIA_RESULT_GROUP,
                id="0",
                mkstream=True,
            )
        except valkey.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def start(self) -> None:
        """Создать группу и запустить фоновый цикл чтения."""
        await self._ensure_group()
        self._task = asyncio.create_task(self._run(), name="media-results")
        log.info("media-results the consumer is launched")

    async def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _safe_ack(self, msg_id: object) -> None:
        try:
            await self.vk.xack(
                self.cfg.MEDIA_RESULT_STREAM,
                self.cfg.MEDIA_RESULT_GROUP,
                msg_id,
            )
        except Exception:  # noqa: BLE001 — claim не снимаем, PEL повторит
            log.exception("media-results: xack failed for msg=%s", msg_id)

    async def _process_entry(self, msg_id: object, data: dict) -> None:
        if not verify_fields(
            self.cfg.BUS_SIGNING_KEY,
            data,
            max_skew=int(
                getattr(self.cfg, "BUS_SIGN_MAX_SKEW_SEC", 86_400) or 86_400
            ),
        ):
            # Результат с неверной/отсутствующей подписью — не доверяем
            # содержимому: не пишем в БД, ack и лог.
            bus_signature_rejected_total.labels(bus="media_results").inc()
            log.warning(
                "media-results: сообщение %s отклонено — неверная подпись",
                msg_id,
            )
            await self._safe_ack(msg_id)
            return
        try:
            with span_from_carrier("media.result.consume", data):
                await self._handle(msg_id, data)
        except Exception:  # noqa: BLE001 — одна запись не валит цикл
            log.exception("media-results: recording error msg=%s", msg_id)
            try:
                exhausted = await self._on_failure(msg_id, data)
            except Exception:  # noqa: BLE001 — оставляем в PEL
                log.exception(
                    "media-results: failed to record failure msg=%s", msg_id
                )
                return
            if exhausted:
                await self._safe_ack(msg_id)
            return
        await self._safe_ack(msg_id)

    async def _reclaim_pending(self, consumer: str) -> None:
        """Повторно забрать зависшие в PEL сообщения после временного сбоя."""
        try:
            res = await self.vk.xautoclaim(
                self.cfg.MEDIA_RESULT_STREAM,
                self.cfg.MEDIA_RESULT_GROUP,
                consumer,
                min_idle_time=15_000,
                start_id="0-0",
                count=10,
            )
            entries = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else []
            for msg_id, data in entries or []:
                await self._process_entry(msg_id, data)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("media-results: reclaim_pending error")

    async def _run(self) -> None:
        consumer = self.cfg.instance_id
        while not self._stopped:
            await self._reclaim_pending(consumer)
            try:
                resp = await self.vk.xreadgroup(
                    self.cfg.MEDIA_RESULT_GROUP,
                    consumer,
                    {self.cfg.MEDIA_RESULT_STREAM: ">"},
                    count=10,
                    block=5000,
                )
            except asyncio.CancelledError:
                raise
            except (valkey.TimeoutError, asyncio.TimeoutError):
                # Блокирующее чтение истекло без сообщений (гонка block-таймаута
                # сервера и read-таймаута клиента) — это штатная пауза, не ошибка.
                continue
            except Exception as exc:  # noqa: BLE001 — цикл не должен падать
                log.exception("media-results: reading error")
                if "NOGROUP" in str(exc):
                    await self._ensure_group()
                await asyncio.sleep(2)
                continue
            for _stream, entries in resp or []:
                for msg_id, data in entries:
                    await self._process_entry(msg_id, data)

    async def _on_failure(self, msg_id: str, data: dict) -> bool:
        """Учесть попытку; при исчерпании отправить результат в DLQ.

        :return: True если лимит попыток исчерпан и сообщение отправлено в DLQ.
        """
        token = data.get("token", "unknown")
        op = data.get("op", "convert")
        key = f"media:result:{token}:{op}:{msg_id}"
        n, exhausted = await attempts(self.vk, key, self.cfg.MEDIA_RESULT_MAX_ATTEMPTS)
        if exhausted:
            await self.vk.xadd(self.cfg.MEDIA_RESULT_DLQ, {**data, "attempts": str(n)})
            await clear_attempts(self.vk, key)
            return True
        else:
            # Снять idem-claim, чтобы повторная доставка могла обработаться заново.
            await release_once(self.vk, key)
            return False

    async def _handle(self, msg_id: str, data: dict) -> None:
        op = data.get("op")
        token = data.get("token", "")
        # Идемпотентность — на конкретное СООБЩЕНИЕ стрима (msg_id), а не
        # просто на (token, op): "convert" на токен и правда бывает ровно
        # раз, но "preview_add"/"thumb_replace" — многократно повторяемые
        # операции. Раньше ключ был только ``{token}:{op}`` без msg_id — это
        # значило, что ЛЮБОЙ второй preview_add/thumb_replace на тот же токен
        # в течение TTL (1 час) тихо отбрасывался как "уже обработанный
        # дубликат", хотя это было совершенно новое сообщение с новым
        # вариантом. Пользователь жал "Случайный кадр" второй раз — в БД
        # ничего не добавлялось, без единой ошибки в логах.
        key = f"media:result:{token}:{op}:{msg_id}"
        if token and not await once(self.vk, key, ttl=3600):
            return
        async with self.sm() as session:
            mngr = SystemMediaMngr(session)
            if op == "preview_add":
                # Доп. превью — только добавление в конец previews[]
                variant = json.loads(data.get("variant") or "{}")
                await mngr.append_preview(token, variant)
            elif op == "thumb_replace":
                # Замена thumb целиком — старый файл нужно удалить из
                # хранилища (иначе останется висеть мусором в media_dir/s3).
                variant = json.loads(data.get("variant") or "{}")
                old_thumb = await mngr.set_thumb(token, variant)
                if old_thumb and old_thumb.get("key"):
                    media = await mngr.by_token(token)
                    if media is not None:
                        bus = MediaBus(
                            self.vk,
                            self.cfg.MEDIA_TASK_STREAM,
                            self.cfg.MEDIA_TASK_STREAM_MAXLEN,
                            signing_key=self.cfg.BUS_SIGNING_KEY,
                        )
                        await bus.enqueue_delete(media.backend, [old_thumb["key"]])
            else:  # convert
                variants = json.loads(data.get("variants") or "{}")
                owner = data.get("owner_id")
                meta = json.loads(data.get("meta") or "{}")
                kind = data.get("kind", "image")
                status_ = data.get("status", "ready")
                tag = data.get("tag") or None
                expires_at = None
                if tag == "avatar" and kind == "image" and status_ == "ready":
                    # Кандидат аватарки: не подтвердят через PUT /me/avatar в
                    # течение дедлайна — авто-удалит BillingLoop (см.
                    # , слот квоты не должен вечно занимать
                    # брошенную попытку подбора фото).
                    settings = SystemSettingsMngr(
                        session, self.vk, make_secbox(self.cfg), self.cfg.SETTINGS_CACHE_TTL
                    )
                    deadline = await settings.get_int(
                        "media.avatar_attach_deadline_sec", 900
                    )
                    expires_at = utc_now() + timedelta(seconds=deadline or 900)
                media_row = await mngr.upsert(
                    token=data["token"],
                    kind=kind,
                    path=data["path"],
                    backend=data.get("backend", "fs"),
                    mime=data.get("mime") or None,
                    size=int(data["size"]) if data.get("size") else None,
                    owner_id=int(owner) if owner else None,
                    variants=variants,
                    meta=meta or None,
                    status=status_,
                    tag=tag,
                    content_hash=data.get("content_hash") or None,
                    expires_at=expires_at,
                )
                if expires_at is not None:
                    await schedule_media_expire(session, media_row.id, expires_at)
            await session.commit()
        await clear_attempts(self.vk, key)


__all__ = ["MediaResults"]
