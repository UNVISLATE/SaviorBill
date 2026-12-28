"""Консьюмер готовых задач от Go-планировщика ``scheduler`` (Valkey Stream)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

import valkey.asyncio as valkey
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import AppConfig
from models.scheduled_tasks import ScheduledTaskModel
from security.sec.bus_sign import verify_fields
from services.audit import audit
from services.billing_executor import BillingExecutor
from telemetry.metrics import bus_signature_rejected_total
from telemetry.task_log import TaskLog
from utils.datetime_utils import utc_now

log = logging.getLogger("saviorbill.billing.consumer")

_RETRY_BASE_SEC = 15


def _s(v: object) -> str:
    return v.decode("utf-8", errors="replace") if isinstance(v, bytes) else str(v)


class BillingTaskConsumer:
    """Читает ``BILLING_READY_STREAM`` через Consumer Group и исполняет задачи."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        vk: valkey.Valkey,
        cfg: AppConfig,
        task_log: TaskLog | None = None,
        diagnostics_sink=None,  # noqa: ANN001
    ) -> None:
        self.sm = sessionmaker
        self.vk = vk
        self.cfg = cfg
        self.executor = BillingExecutor(
            vk, cfg, task_log=task_log, diagnostics_sink=diagnostics_sink
        )
        self._sem = asyncio.Semaphore(max(1, cfg.BILLING_CONCURRENCY))
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def _ensure_group(self) -> None:
        try:
            await self.vk.xgroup_create(
                self.cfg.BILLING_READY_STREAM,
                self.cfg.BILLING_READY_GROUP,
                id="0",
                mkstream=True,
            )
        except valkey.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def start(self) -> None:
        if not self.cfg.BILLING_EXECUTOR_ENABLED:
            log.info("billing-consumer is disabled (BILLING_EXECUTOR_ENABLED=false)")
            return
        await self._ensure_group()
        self._task = asyncio.create_task(self._run(), name="billing-task-consumer")
        log.info("billing-consumer launched (stream=%s)", self.cfg.BILLING_READY_STREAM)

    async def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _reclaim_pending(
        self, consumer: str, count: int | None = None
    ) -> list[tuple[object, dict]]:
        """Забрать из PEL сообщения, зависшие после падения процесса."""
        try:
            res = await self.vk.xautoclaim(
                self.cfg.BILLING_READY_STREAM,
                self.cfg.BILLING_READY_GROUP,
                consumer,
                min_idle_time=getattr(
                    self.cfg, "BILLING_RECLAIM_IDLE_MS", 120_000
                ),
                start_id="0-0",
                count=max(1, count if count is not None else self.cfg.BILLING_CONCURRENCY),
            )
            entries = res[1] if isinstance(res, (list, tuple)) and len(res) >= 2 else []
            return list(entries or [])
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("billing-consumer: reclaim_pending error")
            return []

    @staticmethod
    def _log_task_result(task: asyncio.Task) -> None:
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001
            log.exception("billing-consumer: background task failed")

    async def _run(self) -> None:
        consumer = self.cfg.instance_id
        cap = max(1, int(self.cfg.BILLING_CONCURRENCY))
        inflight: set[asyncio.Task] = set()
        try:
            while not self._stopped:
                for task in list(inflight):
                    if task.done():
                        inflight.discard(task)
                        self._log_task_result(task)
                while len(inflight) >= cap:
                    done, _ = await asyncio.wait(
                        inflight, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        inflight.discard(task)
                        self._log_task_result(task)

                free = cap - len(inflight)
                if free > 0:
                    for msg_id, raw_data in await self._reclaim_pending(
                        consumer, count=free
                    ):
                        if len(inflight) >= cap:
                            break
                        task = asyncio.create_task(
                            self._process_entry(msg_id, raw_data),
                            name=f"billing-consumer-{msg_id}",
                        )
                        inflight.add(task)
                    free = cap - len(inflight)
                    if free <= 0:
                        continue

                try:
                    resp = await self.vk.xreadgroup(
                        self.cfg.BILLING_READY_GROUP,
                        consumer,
                        {self.cfg.BILLING_READY_STREAM: ">"},
                        count=max(1, free),
                        block=5000,
                    )
                except asyncio.CancelledError:
                    raise
                except (valkey.TimeoutError, asyncio.TimeoutError):
                    continue
                except Exception as exc:  # noqa: BLE001
                    log.exception("billing-consumer: read error")
                    if "NOGROUP" in str(exc):
                        await self._ensure_group()
                    await asyncio.sleep(2)
                    continue

                for _stream, entries in resp or []:
                    for msg_id, raw_data in entries:
                        if len(inflight) >= cap:
                            break
                        task = asyncio.create_task(
                            self._process_entry(msg_id, raw_data),
                            name=f"billing-consumer-{msg_id}",
                        )
                        inflight.add(task)
        finally:
            for task in inflight:
                task.cancel()
            if inflight:
                await asyncio.gather(*inflight, return_exceptions=True)

    async def _process_entry(self, msg_id: object, raw_data: dict) -> None:
        data = {_s(k): _s(v) for k, v in raw_data.items()}
        async with self._sem:
            ack = False
            try:
                if not verify_fields(
                    self.cfg.BUS_SIGNING_KEY,
                    data,
                    max_skew=int(
                        getattr(self.cfg, "BUS_SIGN_MAX_SKEW_SEC", 86_400) or 86_400
                    ),
                ):
                    bus_signature_rejected_total.labels(bus="billing_ready").inc()
                    log.warning("billing-consumer: message %s rejected (bad sig)", msg_id)
                    ack = True
                else:
                    ack = await self.handle_message(data)
            except Exception as exc:  # noqa: BLE001
                log.exception("billing-consumer: unhandled error for msg=%s", msg_id)
                try:
                    task_id = int(data.get("task_id") or "")
                    msg_version = int(data.get("version") or 1)
                except ValueError:
                    task_id = None
                    msg_version = None
                if task_id is not None:
                    try:
                        ack = await self._handle_failure(
                            task_id, exc, msg_version=msg_version
                        )
                    except Exception:  # noqa: BLE001
                        log.exception(
                            "billing-consumer: failure handler crashed for msg=%s",
                            msg_id,
                        )
                        ack = False
                else:
                    # Cron/мусор без задачи: повтор не поможет, фиксируем как обработанное.
                    ack = True
            if not ack:
                log.warning(
                    "billing-consumer: leaving msg=%s in PEL after failed failure-persist",
                    msg_id,
                )
                return
            try:
                await self.vk.xack(
                    self.cfg.BILLING_READY_STREAM,
                    self.cfg.BILLING_READY_GROUP,
                    msg_id,
                )
            except Exception:  # noqa: BLE001
                log.exception("billing-consumer: xack failed for msg=%s", msg_id)

    async def handle_message(self, data: dict[str, str]) -> bool:
        task_kind = data.get("task_kind", "")
        task_id_raw = data.get("task_id")

        # Периодические cron-события без строки в scheduled_tasks.
        if not task_id_raw:
            await self._handle_cron(task_kind)
            return True

        try:
            task_id = int(task_id_raw)
            msg_version = int(data.get("version") or 1)
        except ValueError:
            log.warning("billing-consumer: invalid task_id/version in %r", data)
            return True

        if task_kind in (
            "svc_deliver",
            "dlv_retry",
            "svc_provision_poll",
            "svc_expire",
            "svc_apply_config",
            "svc_auto_renew",
            "pay_recheck",
            "operation",
            "trigger_event",
            "notif_send",
        ):
            return await self._handle_split_task(task_id, msg_version)

        media_deletes: list[tuple[str, list[str]]] = []
        try:
            async with self.sm() as session:
                task = await session.scalar(
                    select(ScheduledTaskModel)
                    .where(ScheduledTaskModel.id == task_id)
                    .with_for_update(skip_locked=True)
                )
                if task is None:
                    return True
                if task.status not in ("dispatched", "pending"):
                    return True
                if task.version != msg_version:
                    # Устаревший таймер — актуальная задача уже перепланирована/отменена.
                    return True

                task.status = "processing"
                task.locked_until = utc_now() + timedelta(
                    seconds=max(
                        30, int(getattr(self.cfg, "BILLING_TASK_LEASE_SEC", 180))
                    )
                )
                task.updated_at = utc_now()
                await session.flush()

                media_deletes = await self._dispatch_kind(
                    session, task.task_kind, task.ref_id
                )

                # Хендлеры (exec_pay_recheck / exec_delivery_retry / exec_svc_expire)
                # могут перепланировать задачу через Core upsert (в обход identity map).
                await session.refresh(task)
                if task.status == "processing":
                    task.status = "done"
                    task.locked_until = None
                    task.last_error = None
                    task.updated_at = utc_now()

                await session.commit()
        except Exception as exc:  # noqa: BLE001
            log.exception("billing-consumer: task %s (%s) failed", task_id, task_kind)
            return await self._handle_failure(
                task_id, exc, msg_version=msg_version
            )

        if media_deletes:
            bus = self.executor.media_bus()
            for backend, keys in media_deletes:
                await bus.enqueue_delete(backend, keys)
        return True

    async def _heartbeat_lease(self, task_id: int, version: int) -> None:
        """Продлевать lease processing-задачи, пока идёт долгий executor/Lua."""
        lease = max(30, int(getattr(self.cfg, "BILLING_TASK_LEASE_SEC", 180)))
        interval = max(5.0, lease / 3.0)
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    async with self.sm() as session:
                        await session.execute(
                            update(ScheduledTaskModel)
                            .where(
                                ScheduledTaskModel.id == task_id,
                                ScheduledTaskModel.status == "processing",
                                ScheduledTaskModel.version == version,
                            )
                            .values(
                                locked_until=utc_now() + timedelta(seconds=lease),
                                updated_at=utc_now(),
                            )
                        )
                        await session.commit()
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - heartbeat best-effort
                    log.exception(
                        "billing-consumer: lease heartbeat failed task=%s", task_id
                    )
        except asyncio.CancelledError:
            return

    async def _handle_split_task(self, task_id: int, msg_version: int) -> bool:
        """Claim + lease в короткой транзакции, затем выполнение без удержания БД."""
        payload: dict = {}
        ref_id: int | None = None
        stored_kind = ""
        async with self.sm() as session:
            task = await session.scalar(
                select(ScheduledTaskModel)
                .where(ScheduledTaskModel.id == task_id)
                .with_for_update(skip_locked=True)
            )
            if task is None or task.status not in ("dispatched", "pending"):
                return True
            if task.version != msg_version:
                return True
            stored_kind = str(task.task_kind or "")
            if task.ref_id is None and stored_kind != "trigger_event":
                return True
            task.status = "processing"
            task.locked_until = utc_now() + timedelta(
                seconds=max(30, int(getattr(self.cfg, "BILLING_TASK_LEASE_SEC", 180)))
            )
            task.updated_at = utc_now()
            payload = dict(task.payload or {})
            ref_id = int(task.ref_id) if task.ref_id is not None else 0
            await session.commit()

        if ref_id is None:
            return True
        heartbeat = asyncio.create_task(
            self._heartbeat_lease(task_id, msg_version),
            name=f"billing-lease-{task_id}",
        )
        try:
            if stored_kind in ("svc_deliver", "dlv_retry"):
                await self.executor.exec_service_delivery(
                    self.sm, ref_id, payload=payload
                )
            elif stored_kind == "svc_provision_poll":
                await self.executor.exec_svc_provision_poll_split(self.sm, ref_id)
            elif stored_kind == "svc_expire":
                await self.executor.exec_svc_expire_split(self.sm, ref_id)
            elif stored_kind == "svc_apply_config":
                await self.executor.exec_svc_apply_config_split(self.sm, ref_id)
            elif stored_kind == "svc_auto_renew":
                await self.executor.exec_svc_auto_renew_split(self.sm, ref_id)
            elif stored_kind == "pay_recheck":
                await self.executor.exec_pay_recheck_split(self.sm, ref_id)
            elif stored_kind == "operation":
                operation_id = payload.get("operation_id")
                if operation_id is None:
                    return True
                await self.executor.exec_operation(self.sm, int(operation_id))
            elif stored_kind == "trigger_event":
                await self.executor.exec_trigger_event(self.sm, payload)
            elif stored_kind == "notif_send":
                await self.executor.exec_notification_send(self.sm, int(ref_id), payload)
            else:
                return True
        except Exception as exc:  # noqa: BLE001 - unexpected -> retry/dead
            log.exception(
                "billing-consumer: split task %s (kind=%s ref=%s) failed",
                task_id,
                stored_kind,
                ref_id,
            )
            return await self._handle_failure(
                task_id, exc, msg_version=msg_version
            )
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

        # Executor could reschedule the same row (status=pending/version+1);
        # only mark done when this claim is still processing.
        try:
            async with self.sm() as session:
                task = await session.scalar(
                    select(ScheduledTaskModel)
                    .where(ScheduledTaskModel.id == task_id)
                    .with_for_update()
                )
                if task is None:
                    return True
                if task.status == "processing":
                    task.status = "done"
                    task.locked_until = None
                    task.last_error = None
                    task.updated_at = utc_now()
                    await session.commit()
        except Exception:  # noqa: BLE001 - leave in PEL; lease recovery will retry
            log.exception(
                "billing-consumer: failed to finalize split task=%s", task_id
            )
            return False
        return True

    async def _handle_cron(self, task_kind: str) -> None:
        media_deletes: list[tuple[str, list[str]]] = []
        async with self.sm() as session:
            if task_kind == "cron_media_cleanup":
                media_deletes = await self.executor.exec_cron_media_cleanup(session)
            elif task_kind == "cron_media_sweep":
                await self.executor.exec_cron_media_sweep_stale(session)
            await session.commit()
        if media_deletes:
            bus = self.executor.media_bus()
            for backend, keys in media_deletes:
                await bus.enqueue_delete(backend, keys)

    async def _dispatch_kind(
        self, session: AsyncSession, task_kind: str, ref_id: int | None
    ) -> list[tuple[str, list[str]]]:
        if task_kind == "svc_expire" and ref_id is not None:
            await self.executor.exec_svc_expire(session, ref_id)
            return []
        if task_kind == "svc_provision_poll" and ref_id is not None:
            await self.executor.exec_svc_provision_poll(session, ref_id)
            return []
        if task_kind == "svc_apply_config" and ref_id is not None:
            await self.executor.exec_svc_apply_config(session, ref_id)
            return []
        if task_kind == "pay_recheck" and ref_id is not None:
            await self.executor.exec_pay_recheck(session, ref_id)
            return []
        if task_kind == "promo_expire" and ref_id is not None:
            await self.executor.exec_promo_expire(session, ref_id)
            return []
        if task_kind == "dlv_retry" and ref_id is not None:
            await self.executor.exec_delivery_retry(session, ref_id)
            return []
        if task_kind == "med_expire" and ref_id is not None:
            return await self.executor.exec_media_expire(session, ref_id)
        if task_kind == "cron_media_cleanup":
            return await self.executor.exec_cron_media_cleanup(session)
        if task_kind == "cron_media_sweep":
            await self.executor.exec_cron_media_sweep_stale(session)
            return []
        log.warning("billing-consumer: unknown task_kind=%s ref_id=%s", task_kind, ref_id)
        return []

    async def _handle_failure(
        self, task_id: int, exc: Exception, *, msg_version: int | None = None
    ) -> bool:
        err_text = f"{type(exc).__name__}: {exc}"[:1000]
        dlq_payload: dict | None = None
        failed_operation = None
        try:
            async with self.sm() as session:
                task = await session.scalar(
                    select(ScheduledTaskModel)
                    .where(ScheduledTaskModel.id == task_id)
                    .with_for_update()
                )
                if task is None:
                    return True
                # Терминальную/уже перепланированную задачу не трогаем: ошибка
                # post-commit side-effect или устаревшего сообщения не должна
                # возвращать done/dead-задачу в retry.
                if task.status not in ("dispatched", "processing", "pending"):
                    return True
                if msg_version is not None and task.version != msg_version:
                    return True
                task.attempts += 1
                task.last_error = err_text
                task.locked_until = None
                task.version += 1
                now = utc_now()
                task.updated_at = now

                if task.attempts >= task.max_attempts:
                    task.status = "dead"
                    payload = dict(getattr(task, "payload", None) or {})
                    operation_id = payload.get("operation_id")
                    if operation_id is not None and task.task_kind == "operation":
                        failed_operation = await self.executor.fail_operation_in_session(
                            session, int(operation_id), err_text
                        )
                    dlq_payload = {
                        "task_id": str(task.id),
                        "dedup_key": task.dedup_key or "",
                        "task_kind": task.task_kind,
                        "ref_id": str(task.ref_id or ""),
                        "member": task.dedup_key or f"task:{task.id}",
                        "attempts": str(task.attempts),
                        "error": err_text,
                        "at": now.isoformat(),
                    }
                else:
                    backoff = _RETRY_BASE_SEC * (2 ** min(task.attempts - 1, 5))
                    task.status = "pending"
                    task.run_at = now + timedelta(seconds=backoff)
                    await session.commit()
                    return True

                try:
                    await audit(
                        session,
                        action="tasks.dlq.enqueued",
                        target_type="dlq",
                        target_id=task.dedup_key or str(task.id),
                        result="warn",
                        meta={"task_id": task.id, "attempts": task.attempts, "queue": "billing"},
                    )
                except Exception:  # noqa: BLE001
                    log.exception("billing-consumer: failed to audit DLQ")
                await session.commit()
        except Exception:  # noqa: BLE001
            log.exception("billing-consumer: failed to persist failure for task=%s", task_id)
            return False

        if failed_operation is not None:
            from services.operations import publish_operation_updated

            await publish_operation_updated(self.vk, failed_operation)
        if dlq_payload is not None:
            try:
                await self.vk.xadd(
                    self.cfg.BILLING_QUEUE_DLQ,
                    dlq_payload,
                    maxlen=1000,
                    approximate=True,
                )
            except Exception:  # noqa: BLE001 - not acked; will be retried/reclaimed
                log.exception(
                    "billing-consumer: failed to publish DLQ task=%s", task_id
                )
                return False
        return True


__all__ = ["BillingTaskConsumer"]
