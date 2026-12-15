"""Consumer задач media:tasks: конвертация, доп. превью, thumb и удаление файлов."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import time

import valkey.asyncio as valkey

from .config import Config
from .convert import (
    ConvertCancelled,
    ConvertError,
    SIGNATURE_READ_BYTES,
    Variant,
    cancel_active_job,
    cancel_process_by_pid,
    clear_cancelled_job,
    convert,
    detect_kind,
    make_preview,
    make_thumb,
    probe_duration,
    probe_media,
    sanitize_paths,
)
from .bus_sign import sign_fields, verify_fields
from .db import DB
from .keys import file_key, integrity_key, job_lock_key, opstatus_key, status_key
from .proclog import ProcLog
from .settings import SettingsResolver
from .storage import Storage
from .task_log import TaskLog
from .telemetry import inject_carrier, span_from_carrier

# Статус побочных операций (доп. превью/thumb) — НАМЕРЕННО отдельный от
# основного статуса медиа (см. ``keys.opstatus_key``): раньше _preview()
# переиспользовал статус ОСНОВНОГО медиа, из-за чего уже готовое видео
# становилось недоступным (425) на время пересборки превью, а при ошибке
# конвертации статус оставался "processing" навсегда (ошибка уходила только
# в stdout).


def _sha256_file(path: str) -> str:
    """Sha256 файла по чанкам (не грузим целиком в память — файл может быть
    видео в сотни MiB, см. media.upload.video)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Worker:
    """Обработчик потока медиа-задач."""

    def __init__(
        self,
        cfg: Config,
        vk: valkey.Valkey,
        storage: Storage,
        settings: SettingsResolver,
        task_log: TaskLog,
        proc_log: ProcLog,
        db: DB,
    ) -> None:
        self.cfg = cfg
        self.vk = vk
        self.storage = storage
        self.settings = settings
        self.task_log = task_log
        self.proc_log = proc_log
        self.db = db
        # Ограничители одновременно обрабатываемых задач (backpressure).
        # "convert" делится на 2 пула по виду медиа — иначе одна долгая
        # видео-конвертация занимает слот, который могла бы использовать
        # мгновенная фото-конвертация.
        # Прочие операции (preview_add/thumb_replace/delete) — общий пул.
        self._sem_image = asyncio.Semaphore(cfg.task_concurrency_image)
        self._sem_video = asyncio.Semaphore(cfg.task_concurrency_video)
        self._sem_other = asyncio.Semaphore(cfg.task_concurrency)
        # Джобы, сейчас реально выполняющиеся этим процессом (не PEL/очередь —
        # только то, что уже прошло лок и находится в _handle) — для heartbeat
        # current_job (см. utils/metrics.py). Ключ — msg_id, не op+token: один
        # и тот же op+token не может обрабатываться этим же процессом
        # параллельно (см. job_lock_key), но msg_id уникален всегда.
        self._active_jobs: dict[str, dict] = {}
        self._in_flight_msgs: set[str] = set()

    @property
    def consumer(self) -> str:
        c = getattr(self.cfg, "consumer", None)
        if callable(c):
            return str(c())
        if c:
            return str(c)
        return getattr(self.cfg, "MEDIA_CONSUMER", "media-1")

    async def _set_status(self, token: str, **fields: str) -> None:
        key = status_key(token)
        if fields.get("state") in ("processing", "ready", "failed"):
            await self.vk.hdel(key, "error", "percent", "eta_sec")
        await self.vk.hset(key, mapping={k: v for k, v in fields.items() if v})
        await self.vk.expire(key, self.cfg.status_ttl)

    async def _set_op_status(self, token: str, op: str, **fields: str) -> None:
        """Статус побочной операции (не трогает статус основного медиа)."""
        key = opstatus_key(token, op)
        if fields.get("state") in ("processing", "ready", "failed"):
            await self.vk.hdel(key, "error", "percent", "eta_sec")
        await self.vk.hset(key, mapping={k: v for k, v in fields.items() if v})
        await self.vk.expire(key, self.cfg.status_ttl)

    def current_job(self) -> dict | None:
        """Одна из активных прямо сейчас джоб (для heartbeat, см.
        ``utils/metrics.py``) — если параллельно обрабатывается несколько
        (несколько семафоров), отдаём самую старую по ``started_at``: она
        интереснее для диагностики "застрял ли воркер"."""
        if not self._active_jobs:
            return None
        return min(self._active_jobs.values(), key=lambda j: j["started_at"])

    def active_jobs_count(self) -> int:
        return len(self._active_jobs)

    async def _control_listener(self) -> None:
        """Слушать сигналы управления (например отмена конвертации)."""
        pubsub = self.vk.pubsub()
        await pubsub.subscribe("media:control")
        try:
            async for msg in pubsub.listen():
                if msg.get("type") != "message":
                    continue
                try:
                    raw_data = msg.get("data")
                    if isinstance(raw_data, bytes):
                        raw_data = raw_data.decode("utf-8")
                    data = json.loads(raw_data)
                    if data.get("action") == "cancel":
                        token = data.get("token")
                        pid = data.get("pid")
                        if token:
                            cancel_active_job(token)
                        if pid:
                            if not cancel_process_by_pid(int(pid)):
                                import psutil
                                try:
                                    p = psutil.Process(int(pid))
                                    if any(name in p.name().lower() for name in ("ffmpeg", "ffprobe")):
                                        p.terminate()
                                except (psutil.NoSuchProcess, psutil.AccessDenied):
                                    pass
                except Exception as exc:  # noqa: BLE001
                    print(f"[mediaworker] control message error: {exc}", flush=True)
        except (asyncio.CancelledError, valkey.ConnectionError, valkey.RedisError):
            pass
        except Exception as exc:  # noqa: BLE001
            print(f"[mediaworker] control listener stopped: {exc}", flush=True)
        finally:
            try:
                await pubsub.unsubscribe("media:control")
            except Exception:
                pass

    async def _ensure_group(self) -> None:
        try:
            await self.vk.xgroup_create(
                self.cfg.task_stream, self.cfg.group, id="0", mkstream=True
            )
        except valkey.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    async def run(self) -> None:
        """Бесконечный цикл чтения и НЕПРЕРЫВНОЙ конкурентной обработки задач.

        Раньше здесь был ``await asyncio.gather(*tasks)`` на каждую пачку —
        цикл не читал следующую пачку из стрима, пока не завершится САМАЯ
        долгая задача текущей. Из-за этого
        раздельные пулы (``_sem_*``) не давали реального выигрыша: лёгкий
        фото-слот освобождался за секунду, но простаивал, пока где-то в той
        же пачке доваривалось видео минуту — новые фото-задачи из стрима не
        подхватывались, хотя свободный слот под них был.

        Теперь задачи диспетчеризуются fire-and-forget в ``self._running`` —
        сам семафор внутри ``_process_one`` (``async with sem:``) регулирует
        фактическую одновременность, а цикл чтения никогда не блокируется на
        их завершении: он продолжает читать стрим, пока где-то в фоне ещё
        доваривается видео.
        """
        await self._ensure_group()
        control_task = asyncio.create_task(
            self._control_listener(), name="media-control-listener"
        )
        running: set[asyncio.Task] = set()
        max_in_flight = max(
            1,
            self.cfg.task_concurrency_image
            + self.cfg.task_concurrency_video
            + self.cfg.task_concurrency,
        )
        try:
            while True:
                if len(running) >= max_in_flight:
                    done, running = await asyncio.wait(
                        running, timeout=1.0, return_when=asyncio.FIRST_COMPLETED
                    )
                    for t in done:
                        exc = t.exception()
                        if exc is not None:
                            print(f"[mediaworker] task crashed: {exc!r}", flush=True)
                    continue

                free_slots = (
                    self._sem_image._value + self._sem_video._value + self._sem_other._value
                )
                count = min(max(1, free_slots), max(1, max_in_flight - len(running)))
                try:
                    resp = await self.vk.xreadgroup(
                        self.cfg.group,
                        self.consumer,
                        {self.cfg.task_stream: ">"},
                        count=count,
                        block=5000,
                    )
                except (valkey.TimeoutError, asyncio.TimeoutError):
                    # Блокирующее чтение истекло без сообщений (гонка block-таймаута
                    # сервера и read-таймаута клиента) — штатная пауза, не ошибка.
                    resp = None
                except Exception as exc:  # noqa: BLE001
                    print(f"[mediaworker] read error: {exc}", flush=True)
                    if "NOGROUP" in str(exc):
                        await self._ensure_group()
                    await asyncio.sleep(2)
                    resp = None
                if resp:
                    for _stream, entries in resp:
                        for msg_id, data in entries:
                            running.add(asyncio.create_task(self._process_one(msg_id, data)))
                if running:
                    # Не блокируем цикл — только подчищаем уже завершённые задачи
                    # (чтобы не расти бесконечно и не терять исключения молча).
                    done, running = await asyncio.wait(running, timeout=0)
                    for t in done:
                        exc = t.exception()
                        if exc is not None:
                            print(f"[mediaworker] task crashed: {exc!r}", flush=True)
        finally:
            control_task.cancel()
            await asyncio.gather(control_task, return_exceptions=True)

    def _pick_semaphore(self, op: str, token: str) -> asyncio.Semaphore:
        """Выбрать пул конкурентности для задачи (см. ``__init__``).

        Для ``convert`` смотрим на сигнатуру уже загруженного оригинала —
        клиент вид медиа не передаёт (см. ``_convert``), поэтому это единственный
        дешёвый способ узнать image/video до старта самой конвертации.
        Если файл ещё не виден (гонка) или сигнатура не распознана —
        консервативно считаем видео (тяжёлый случай), чтобы не переполнить
        лёгкий пул неожиданно долгой задачей.
        """
        if op != "convert":
            return self._sem_other
        try:
            with open(self.storage.orig_path(token), "rb") as f:
                header = f.read(SIGNATURE_READ_BYTES)
            kind = detect_kind(header)
        except Exception:  # noqa: BLE001 — best-effort sniff, any failure -> "unknown"
            kind = None
        return self._sem_image if kind == "image" else self._sem_video

    async def _process_one(self, msg_id: str, data: dict) -> None:
        """Обработать одну задачу под семафором; при ошибке — повтор/DLQ.

        Лок ``job_lock_key(op, token)`` — защита от гонки с reclaim: долгая
        конвертация видео может не успеть ack за ``MEDIA_RECLAIM_MIN_IDLE_MS``,
        хотя обработка ещё жива; без лока reclaim запустил бы дубликат той же
        задачи конкурентно с оригиналом (см. ``reclaim_once``), и то, какой из
        двух результатов "победит" в статусе — гонка. Держатель лока — либо
        этот же процесс (self-reclaim не создаёт дубликата), либо другая
        реплика воркера (если их несколько).
        """
        op = data.get("op", "?")
        token = data.get("token", "unknown")
        sem = self._pick_semaphore(op, token)
        self._in_flight_msgs.add(msg_id)
        try:
            async with sem:
                lock_key = None
                should_ack = False
                try:
                    if not verify_fields(
                        self.cfg.BUS_SIGNING_KEY,
                        data,
                        max_skew=int(
                            getattr(self.cfg, "BUS_SIGN_MAX_SKEW_SEC", 86_400)
                            or 86_400
                        ),
                    ):
                        # Задача с неверной/отсутствующей подписью — не исполняем:
                        # подделка или рассинхронизация BUS_SIGNING_KEY между
                        # сервисами. Ack без повтора (не через _on_failure/reclaim —
                        # иначе честно повторяли бы заведомо поддельное сообщение).
                        print(
                            f"[mediaworker] task {msg_id} rejected: invalid signature",
                            flush=True,
                        )
                        should_ack = True
                        return
                    lock_key = job_lock_key(op, token)
                    got_lock = bool(
                        await self.vk.set(
                            lock_key, self.consumer, nx=True, ex=self.cfg.job_lock_ttl_sec
                        )
                    )
                    if not got_lock:
                        # Уже в обработке (этим же воркером после self-reclaim,
                        # либо другой репликой) — не трогаем и НЕ ack'аем:
                        # держатель лока сам подтвердит (или задача вернётся на
                        # reclaim, если держатель упадёт).
                        print(
                            f"[mediaworker] task {msg_id} skipped: {op}:{token} already in flight",
                            flush=True,
                        )
                        lock_key = None  # не наш — не освобождать в finally
                        return
                    with span_from_carrier(f"media.task.{op}", data):
                        self._active_jobs[msg_id] = {
                            "token": token,
                            "op": op,
                            "started_at": time.time(),
                        }
                        heartbeat = asyncio.create_task(self._lock_heartbeat(lock_key))
                        try:
                            await self._handle(data)
                        finally:
                            heartbeat.cancel()
                            self._active_jobs.pop(msg_id, None)
                    should_ack = True
                except Exception as exc:  # noqa: BLE001
                    print(f"[mediaworker] task error: {exc}", flush=True)
                    await self._on_failure(data)
                    should_ack = True
                finally:
                    if lock_key is not None:
                        await self.vk.delete(lock_key)
                    if should_ack:
                        await self.vk.xack(self.cfg.task_stream, self.cfg.group, msg_id)
        finally:
            self._in_flight_msgs.discard(msg_id)

    async def _lock_heartbeat(self, lock_key: str) -> None:
        """Продлевать job-лок, пока обработка ещё идёт.

        Без этого тяжёлая видео-конвертация (например, пресет "quality"),
        не успевшая уложиться в ``job_lock_ttl_sec``, теряла лок — reclaim
        запускал ДУБЛИКАТ той же задачи (см. reclaim_once), и второй процесс
        падал с FileNotFoundError на уже удалённом первым процессом
        оригинале (либо оба писали в одни и те же временные файлы).
        """
        try:
            while True:
                await asyncio.sleep(self.cfg.job_lock_ttl_sec / 3)
                await self.vk.expire(lock_key, self.cfg.job_lock_ttl_sec)
        except asyncio.CancelledError:
            pass

    async def _on_failure(self, data: dict) -> None:
        """Учесть попытку; до исчерпания — вернуть задачу в стрим, иначе — в DLQ."""
        token = data.get("token", "unknown")
        op = data.get("op", "convert")
        key = f"attempts:media:{op}:{token}"
        n = await self.vk.incr(key)
        await self.vk.expire(key, self.cfg.status_ttl)
        if int(n) >= self.cfg.task_max_attempts:
            await self._to_dlq(data, attempts=int(n), reason="max attempts exceeded")
            await self.vk.delete(key)
        else:
            # Ещё есть попытки — кладём задачу обратно в очередь. Подпись/ts
            # пересобираются заново (не переносим старые ts/sig): к моменту
            # повторной обработки исходный ts может выйти за anti-replay-окно
            # и задача была бы отклонена как "просроченная".
            fresh = {k: v for k, v in data.items() if k not in ("ts", "sig")}
            await self.vk.xadd(
                self.cfg.task_stream,
                sign_fields(self.cfg.BUS_SIGNING_KEY, fresh),
            )

    async def _to_dlq(self, data: dict, *, attempts: int, reason: str) -> None:
        """Переместить задачу в DLQ и пометить связанный токен как failed.

        Общий хвост для двух путей исчерпания попыток: обычного (счётчик в
        ``_on_failure``) и через reclaim мёртвых консьюмеров (``times_delivered``
        из XPENDING, см. ``reclaim_once``).
        """
        token = data.get("token", "unknown")
        op = data.get("op", "?")
        await self.vk.xadd(
            self.cfg.task_dlq_stream,
            {**data, "attempts": str(attempts)},
            maxlen=self.cfg.task_stream_maxlen,
            approximate=True,
        )
        if op == "convert":
            await self._set_status(token, state="failed", error=reason)
        else:
            await self._set_op_status(token, op, state="failed", error=reason)
        await self.task_log.record(
            kind="media",
            op=op,
            token_or_cid=token,
            state="failed",
            detail=reason,
            owner_id=data.get("owner_id") or None,
        )

    async def reclaim_once(self) -> None:
        """Подхватить PEL-записи ``media:tasks``, зависшие у мёртвых консьюмеров.

        Раньше при крахе процесса посреди обработки сообщение навсегда
        оставалось "pending" в consumer-group — никто его не переисполнял.
        ``XPENDING ... IDLE`` отдаёт ``times_delivered`` ДО захвата, поэтому
        решение "reclaim vs DLQ" принимается заранее (в отличие от
        XAUTOCLAIM, который такой информации не даёт).
        """
        try:
            pending = await self.vk.xpending_range(
                self.cfg.task_stream,
                self.cfg.group,
                min="-",
                max="+",
                count=50,
                idle=self.cfg.reclaim_min_idle_ms,
            )
        except valkey.ResponseError:
            return  # стрим/группа ещё не созданы — ничего реклеймить
        reclaimed: list[asyncio.Task] = []
        for item in pending or []:
            msg_id = item["message_id"]
            if msg_id in self._in_flight_msgs:
                continue
            rows = await self.vk.xrange(self.cfg.task_stream, msg_id, msg_id)
            data = dict(rows[0][1]) if rows else {}
            if not data:
                continue
            op = data.get("op", "?")
            token = data.get("token", "unknown")
            # Если job-lock ещё жив, исходный воркер реально работает (его
            # heartbeat продлевает lock) — не забираем сообщение у живого
            # обработчика даже при истёкшем idle.
            if await self.vk.exists(job_lock_key(op, token)):
                continue
            delivery_count = int(item.get("times_delivered", 1))
            if delivery_count > self.cfg.task_max_attempts:
                await self._to_dlq(
                    data, attempts=delivery_count, reason="max attempts exceeded (reclaim)"
                )
                await self.vk.xack(self.cfg.task_stream, self.cfg.group, msg_id)
                continue
            claimed = await self.vk.xclaim(
                self.cfg.task_stream,
                self.cfg.group,
                self.consumer,
                min_idle_time=self.cfg.reclaim_min_idle_ms,
                message_ids=[msg_id],
            )
            for claimed_id, fields in claimed:
                # Диспетчеризуем конкурентно (как в `run()`) — иначе одна
                # зависшая видео-конвертация в этом же sweep'е задержала бы
                # реклейм всех остальных PEL-записей до своего завершения.
                reclaimed.append(asyncio.create_task(self._process_one(claimed_id, fields)))
        if reclaimed:
            await asyncio.gather(*reclaimed, return_exceptions=True)

    async def reclaim_loop(self) -> None:
        """Периодический sweep зависших задач (см. ``reclaim_once``)."""
        while True:
            await asyncio.sleep(self.cfg.reclaim_interval_sec)
            await self.reclaim_once()


    async def _handle(self, data: dict) -> None:
        op = data.get("op")
        if op == "convert":
            await self._convert(data)
        elif op == "preview_add":
            await self._preview_add(data)
        elif op == "thumb_replace":
            await self._thumb_replace(data)
        elif op == "delete":
            await self._delete(data)
        elif op == "integrity":
            await self._integrity(data)

    async def _integrity(self, data: dict) -> None:
        token = data["token"]
        row = await self.db.media_integrity_rows(token)
        if row is None:
            await self.vk.hset(
                integrity_key(token),
                mapping={"state": "metadata_missing", "token": token},
            )
            return
        variants = row.get("variants") or {}
        result: dict[str, str] = {"token": token, "state": row.get("status", "unknown")}
        main = variants.get("media") or {}
        main_key = main.get("key") or row.get("path")
        if main_key:
            result["main"] = (
                await self.storage.inspect(
                    main_key,
                    expected_size=row.get("size"),
                    expected_hash=row.get("content_hash"),
                )
            )["status"]
        thumb = variants.get("thumb") or {}
        if thumb.get("key"):
            result["thumb"] = (
                await self.storage.inspect(
                    thumb["key"],
                    expected_size=thumb.get("size"),
                    expected_mime=thumb.get("mime"),
                )
            )["status"]
        for preview in variants.get("previews") or []:
            url = preview.get("url", "")
            marker = f"/api/media/{token}."
            name = url.split(marker, 1)[-1] if marker in url else ""
            if preview.get("key") and name:
                result[name] = (
                    await self.storage.inspect(
                        preview["key"],
                        expected_size=preview.get("size"),
                        expected_mime=preview.get("mime"),
                    )
                )["status"]
        # Определение итогового статуса целостности
        statuses = [v for k, v in result.items() if k not in ("token", "state")]
        if any(s == "storage_unavailable" for s in statuses):
            result["state"] = "storage_unavailable"
        elif result.get("main") == "missing":
            result["state"] = "artifact_missing"
        elif any(s == "corrupt" for s in statuses):
            result["state"] = "artifact_corrupt"
        elif any(s == "missing" for s in statuses):
            result["state"] = "variant_missing"
        elif statuses and all(s == "ready" for s in statuses):
            result["state"] = "healthy"

        await self.vk.hset(integrity_key(token), mapping=result)
        await self.vk.expire(integrity_key(token), self.cfg.status_ttl)

    async def _publish(
        self, variant: Variant, dedup_of: str | None = None
    ) -> tuple[str, int]:
        """Переместить вариант в хранилище; вернуть ключ и размер.

        :arg dedup_of: ключ уже сохранённого физического файла с ИДЕНТИЧНЫМ
            содержимым (тот же sha256, см. ``_convert``) — вместо копирования
            новых байт создаём хардлинк (``Storage.link_or_copy``), экономя
            место на диске. Ссылка ФС сама выполняет reference counting: при
            удалении одного из токенов остальные хардлинки (и сами байты)
            не затрагиваются — это работает только для backend=fs; s3 просто
            падает обратно на обычную загрузку (``put_final``).
        """
        tmp = os.path.join(self.cfg.uploads_dir, variant.key)
        size = os.path.getsize(tmp)
        linked = dedup_of is not None and await self.storage.link_or_copy(
            variant.key, tmp, dedup_of
        )
        if not linked:
            await self.storage.put_final(variant.key, tmp, variant.mime)
        return variant.key, size

    def _variant_dict(self, token: str, v: Variant, size: int | None) -> dict:
        """Собрать словарь одного варианта (key/mime/size + относительный url)."""
        base = v.key.rsplit(".", 1)[0]  # {token}.thumb.{uuid}.webp -> без .webp
        # URL-суффикс = имя варианта ("thumb" | "preview.<uuid8>") — см.
        # convert.py docstring и serve.py (ключи ищутся по этому же имени
        # в кэше media:file:{token}).
        suffix = f".{v.name}" if v.name != "main" else ""
        return {
            "key": v.key,
            "mime": v.mime,
            "size": size,
            "url": f"/api/media/{token}{suffix}",
        }

    async def _emit_result(self, fields: dict) -> None:
        """Опубликовать результат конверсии в стрим (billing запишет в БД)."""
        await self.vk.xadd(
            self.cfg.result_stream,
            sign_fields(self.cfg.BUS_SIGNING_KEY, inject_carrier(fields)),
        )

    def _cleanup_partial(self, token: str, src: str) -> None:
        """Удалить оригинал и все недоопубликованные варианты после сбоя конверсии.

        ``convert_video`` — многошаговый (main → thumb → preview): если упал не
        первый шаг, предыдущие ffmpeg-выходы уже лежат в ``uploads_dir``, но
        ``variants`` из-за исключения так и не вернулись вызывающей стороне, а
        значит никогда не попадут в ``_publish``/удаление — без явной чистки по
        маске ``{token}.*`` они бы оставались мусором в uploads_dir навсегда.
        """
        import glob

        for path in glob.glob(os.path.join(self.cfg.uploads_dir, f"{token}.*")):
            self.storage._safe_unlink(path)
        self.storage._safe_unlink(src)

    async def _discard_original(self, token: str, src: str | None = None) -> None:
        """Удалить локальный оригинал и staging-объект (S3) после ошибки/отмены."""
        if hasattr(self.storage, "release_orig"):
            await self.storage.release_orig(token)
        elif src:
            self.storage._safe_unlink(src)

    async def _convert(self, data: dict) -> None:
        token = data["token"]
        tag = data.get("tag") or None
        owner_id = data.get("owner_id")
        video_allowed = data.get("video_allowed") == "1"
        # admin.media.upload — единственное по-настоящему безлимитное право
        #, пробрасывается через очередь так же, как
        # video_allowed (см. upload.py::upload_file) — квота на общий объём
        # (см. ниже, перед emit_result) для него не проверяется вовсе.
        is_unlimited = data.get("unlimited") == "1"
        video_codec = data.get("video_codec") or "copy"
        audio_codec = data.get("audio_codec") or "copy"
        format_choice = data.get("format") or "original"
        scale = data.get("scale") or "original"
        poster_scale = data.get("poster_scale") or "original"
        video_preset = data.get("video_preset") or None
        audio_bitrate = data.get("audio_bitrate") or None
        crf_raw = data.get("crf") or ""
        crf = int(crf_raw) if crf_raw.isdigit() else None
        keep_animation = data.get("keep_animation") != "0"
        src = (
            await self.storage.acquire_orig(token)
            if hasattr(self.storage, "acquire_orig")
            else self.storage.orig_path(token)
        )

        # Идемпотентность: at-least-once доставка (crash/redelivery) может
        # прислать эту задачу повторно ПОСЛЕ того, как оригинал уже был
        # успешно сконвертирован и удалён (см. финал функции). Раньше это
        # падало с FileNotFoundError и (что хуже) не трогало status — но
        # если статус уже "ready", просто подтверждаем повтор без ошибки,
        # вместо загрязнения логов и лишних попыток/DLQ.
        if not os.path.exists(src):
            status = await self.vk.hgetall(status_key(token))
            if (status or {}).get("state") == "ready":
                print(
                    f"[mediaworker] convert {token}: original already gone, "
                    f"status already ready — skipping duplicate delivery",
                    flush=True,
                )
                return
            await self._set_status(token, state="failed", error="original file missing")
            await self.task_log.record(
                kind="media", op="convert", token_or_cid=token, state="failed",
                detail="original file missing", owner_id=owner_id or None,
            )
            return

        # Право на kind файла проверяется здесь, не на приёме (HTTP) — сам
        # kind определяется по сигнатуре файла только сейчас, в фоне (см.
        # ). media.upload — только фото;
        # media.upload.video/admin.media.upload разрешают video (флаг
        # video_allowed прокинут из upload.py при приёме файла).
        if not video_allowed:
            try:
                with open(src, "rb") as f:
                    header = f.read(SIGNATURE_READ_BYTES)
                sniffed_kind = detect_kind(header)
            except Exception:  # noqa: BLE001 — best-effort sniff
                sniffed_kind = None
            if sniffed_kind == "video":
                await self._set_status(
                    token,
                    state="failed",
                    error="video not allowed for this account tier",
                )
                await self.task_log.record(
                    kind="media",
                    op="convert",
                    token_or_cid=token,
                    state="failed",
                    detail="video not allowed for this account tier",
                    owner_id=owner_id or None,
                )
                await self._discard_original(token, src)
                return

        await self._set_status(token, state="processing", worker_id=self.consumer, instance_id=self.consumer)
        await self.task_log.record(
            kind="media", op="convert", token_or_cid=token, state="processing",
            owner_id=owner_id or None, worker_id=self.consumer,
        )
        job_id = await self.proc_log.start_job(op="convert", token=token)

        if hasattr(self.vk, "exists") and await self.vk.exists(f"media:cancel:{token}"):
            cancel_active_job(token)

        async def sink(chunk: str) -> None:
            # Маскируем абсолютные пути — stderr ffmpeg
            # обычно содержит полный путь к input/output на сервере.
            await self.proc_log.append(
                job_id, sanitize_paths(chunk, self.cfg.uploads_dir, self.cfg.media_dir)
            )

        async def progress_sink(snapshot) -> None:  # noqa: ANN001 — ProgressSnapshot
            try:
                if hasattr(self.vk, "exists") and await self.vk.exists(f"media:cancel:{token}"):
                    cancel_active_job(token)
                await self.proc_log.set_progress(
                    job_id,
                    percent=snapshot.percent,
                    eta_sec=snapshot.eta_sec,
                    fps=snapshot.fps,
                    speed=snapshot.speed,
                    frame=snapshot.frame,
                    out_time_sec=snapshot.out_time_sec,
                    done=snapshot.done,
                )
                if snapshot.percent is not None:
                    await self._set_status(
                        token,
                        percent=str(round(snapshot.percent, 1)),
                        eta_sec=str(round(snapshot.eta_sec, 1)) if snapshot.eta_sec is not None else "",
                    )
            except Exception as exc:  # noqa: BLE001
                print(f"[mediaworker] progress sink error (non-fatal): {exc}", flush=True)

        if hasattr(self.settings, "convert_timeout_sec"):
            timeout = await self.settings.convert_timeout_sec()
        else:
            timeout = 1800.0

        try:
            # Вид медиа (image/video) больше не приходит от клиента — сервер
            # определяет его сам по сигнатуре файла (см. utils/convert.py).
            kind, variants = await convert(
                self.cfg,
                src,
                self.cfg.uploads_dir,
                token,
                video_codec=video_codec,
                audio_codec=audio_codec,
                format_choice=format_choice,
                scale=scale,
                poster_scale=poster_scale,
                crf=crf,
                keep_animation=keep_animation,
                video_preset=video_preset,
                audio_bitrate=audio_bitrate,
                timeout=timeout,
                on_output=sink,
                on_progress=progress_sink,
                on_stage=lambda stage: self.proc_log.set_stage(job_id, stage),
            )
        except ConvertCancelled:
            await self._set_status(token, state="cancelled", error="Cancelled by administrator", worker_id=self.consumer)
            await self.task_log.record(
                kind="media",
                op="convert",
                token_or_cid=token,
                state="cancelled",
                detail="Cancelled by administrator",
                owner_id=owner_id or None,
                worker_id=self.consumer,
            )
            await self.proc_log.finish_job(job_id, "cancelled")
            self._cleanup_partial(token, src)
            await self._discard_original(token, src)
            clear_cancelled_job(token)
            return
        except ConvertError as exc:
            await self._set_status(token, state="failed", error=str(exc))
            await self.task_log.record(
                kind="media",
                op="convert",
                token_or_cid=token,
                state="failed",
                detail=str(exc),
                owner_id=owner_id or None,
            )
            await self.proc_log.finish_job(job_id, "failed")
            # Видео конвертируется в несколько шагов (main -> thumb -> preview);
            # если упал не первый шаг, предыдущие уже созданы в uploads_dir, но
            # никогда не были опубликованы (put_final) и не попали в variants —
            # без явной чистки они бы остались висеть мусором навсегда.
            self._cleanup_partial(token, src)
            await self._discard_original(token, src)
            return

        sizes: dict = {}
        await self.proc_log.set_stage(job_id, "publish")
        # Метаданные (§5.7) — снимаем ДО _publish: тот перемещает временный
        # файл в целевое хранилище (fs/s3), после чего локального пути может
        # не быть вовсе (s3). Пробуем именно только что созданный main-файл,
        # а не оригинал src — интересует то, что реально отдаётся клиенту.
        main_tmp = os.path.join(self.cfg.uploads_dir, variants[0].key)
        meta = await probe_media(main_tmp)

        # Дедуп по содержимому (global, см. PLAN.md): если где-то уже лежит
        # готовый файл с тем же sha256 (тот же backend), делаем хардлинк
        # вместо повторной записи байт на диск (см. _publish/Storage.link_or_copy).
        # Только для main-варианта — thumb/preview генерируются заново каждый
        # раз и почти никогда не совпадают побайтово даже для одинаковых
        # исходников (случайный кадр превью, разный список параметров сжатия).
        content_hash: str | None = None
        dedup_path: str | None = None
        if self.db is not None:
            try:
                content_hash = await asyncio.to_thread(_sha256_file, main_tmp)
                hit = await self.db.find_by_hash(content_hash, self.cfg.backend)
                if hit:
                    dedup_path = hit["path"]
            except Exception:  # noqa: BLE001 — дедуп best-effort, не должен ронять конвертацию
                content_hash = content_hash or None
                dedup_path = None

        for v in variants:
            key, size = await self._publish(
                v, dedup_of=dedup_path if v is variants[0] else None
            )
            sizes[key] = size
            # Кэш ключей вариантов для serve() — как для s3, так и для fs.
            await self.vk.hset(file_key(token), mapping={v.name: v.key})

        # Фото тумбим только если результат больше media.small_max_bytes И thumb
        # ещё не создан конвертером (например, анимированный GIF уже получил thumb).
        if kind == "image" and not any(v.name == "thumb" for v in variants):
            main = variants[0]
            small_max = await self.settings.small_max_bytes()
            if sizes.get(main.key, 0) > small_max:
                await self.proc_log.set_stage(job_id, "thumb")
                thumb = await make_thumb(self.cfg, src, self.cfg.uploads_dir, token)
                key, size = await self._publish(thumb)
                sizes[key] = size
                await self.vk.hset(file_key(token), mapping={thumb.name: thumb.key})
                variants.append(thumb)

        main = variants[0]
        thumb_v = next((v for v in variants if v.name == "thumb"), None)
        preview_vs = [v for v in variants if v.name.startswith("preview.")]

        # Финальная (точная) проверка суммарной квоты — до сих пор знали
        # только заявленный клиентом Content-Length, а не реальный размер
        # ПОСЛЕ конвертации. admin.media.upload (is_unlimited) не проверяем
        # вовсе; media.upload.video/media.upload.image — по своим потолкам
        # ( HIGH-2 — раньше media.upload.video не имел
        # потолка на общий объём вообще).
        if owner_id and self.db is not None and not is_unlimited:
            quota = (
                await self.settings.quota_video_bytes()
                if video_allowed
                else await self.settings.quota_image_bytes()
            )
            try:
                used_before = await self.db.bytes_used_for_owner(int(owner_id))
            except Exception:  # noqa: BLE001 — best-effort, не должно ронять конвертацию
                used_before = 0
            new_total = sum(sizes.values())
            if used_before + new_total > quota:
                await self.storage.delete(list(sizes.keys()))
                await self.vk.delete(file_key(token))
                await self._set_status(
                    token, state="failed", error="storage quota exceeded"
                )
                await self.task_log.record(
                    kind="media", op="convert", token_or_cid=token, state="failed",
                    detail="storage quota exceeded", owner_id=owner_id or None,
                )
                await self.proc_log.finish_job(job_id, "failed")
                self._cleanup_partial(token, src)
                await self._discard_original(token, src)
                return

        result_variants = {
            "media": self._variant_dict(token, main, sizes.get(main.key)),
            "thumb": self._variant_dict(token, thumb_v, sizes.get(thumb_v.key)) if thumb_v else None,
            "previews": [self._variant_dict(token, v, sizes.get(v.key)) for v in preview_vs],
        }
        result = {
            "op": "convert",
            "token": token,
            "kind": kind,
            "path": main.key,
            "backend": self.cfg.backend,
            "mime": main.mime,
            "status": "ready",
            "variants": json.dumps(result_variants),
        }
        if meta:
            result["meta"] = json.dumps(meta)
        if tag:
            result["tag"] = tag
        if main.key in sizes:
            result["size"] = str(sizes[main.key])
        if content_hash:
            result["content_hash"] = content_hash
        if owner_id:
            result["owner_id"] = str(owner_id)
        await self._emit_result(result)
        await self._set_status(
            token, state="ready", url=f"/api/media/{token}", mime=main.mime, tag=tag, worker_id=self.consumer
        )
        await self.task_log.record(
            kind="media", op="convert", token_or_cid=token, state="ready",
            owner_id=owner_id or None, worker_id=self.consumer,
        )
        await self.proc_log.finish_job(job_id, "ready")
        await self.vk.delete(f"attempts:media:convert:{token}")
        clear_cancelled_job(token)

        if hasattr(self.storage, "release_orig"):
            await self.storage.release_orig(token, keep_local=self.cfg.keep_original)
        elif not self.cfg.keep_original:
            self.storage._safe_unlink(src)

    async def _preview_add(self, data: dict) -> None:
        """Добавить ОДНО новое превью (не трогая уже существующие)."""
        token = data["token"]
        source = data.get("source", "random")
        await self.task_log.record(
            kind="media", op="preview_add", token_or_cid=token, state="processing"
        )
        job_id = await self.proc_log.start_job(op="preview_add", token=token)

        async def sink(chunk: str) -> None:
            await self.proc_log.append(
                job_id, sanitize_paths(chunk, self.cfg.uploads_dir, self.cfg.media_dir)
            )

        tmp_downloaded: str | None = None
        try:
            if source == "upload":
                src = (
                    await self.storage.acquire_orig(f"{token}.preview_src")
                    if hasattr(self.storage, "acquire_orig")
                    else self.storage.orig_path(f"{token}.preview_src")
                )
                if not os.path.exists(src):
                    raise ConvertError("исходный кадр для превью не найден")
                # Defense-in-depth: kind уже проверен на приёме (serve.py,
                #) — повторная дешёвая проверка на случай
                # гонки/повторной постановки задачи из старой очереди.
                with open(src, "rb") as f:
                    header = f.read(SIGNATURE_READ_BYTES)
                if detect_kind(header) != "image":
                    raise ConvertError("исходный кадр для превью не является изображением")
                at = None
            else:
                main_key = await self.vk.hget(file_key(token), "main")
                if not main_key and self.db is not None:
                    row = await self.db.media_variants(token)
                    if row:
                        media_var = (row.get("variants") or {}).get("media") or {}
                        main_key = media_var.get("key") or row.get("path")
                if not main_key:
                    raise ConvertError("main-файл недоступен для случайного кадра")

                if self.cfg.backend == "s3":
                    ext = os.path.splitext(main_key)[1] or ".mp4"
                    tmp_downloaded = os.path.join(
                        self.cfg.uploads_dir, f"{token}.preview_main{ext}"
                    )
                    try:
                        await self.storage.download(main_key, tmp_downloaded)
                    except Exception as exc:  # noqa: BLE001
                        raise ConvertError(f"не удалось скачать main-файл: {exc}") from exc
                    src = tmp_downloaded
                else:
                    src = self.storage.media_fs_path(main_key)
                    if not os.path.exists(src):
                        raise ConvertError("main-файл недоступен для случайного кадра")

                duration = await probe_duration(src)
                at = random.uniform(0, duration) if duration else None

            preview = await make_preview(
                self.cfg, src, self.cfg.uploads_dir, token, at=at, on_output=sink
            )
        except ConvertError as exc:
            await self._set_op_status(token, "preview", state="failed", error=str(exc))
            await self.task_log.record(
                kind="media",
                op="preview_add",
                token_or_cid=token,
                state="failed",
                detail=str(exc),
            )
            await self.proc_log.finish_job(job_id, "failed")
            if source == "upload":
                if hasattr(self.storage, "release_orig"):
                    await self.storage.release_orig(f"{token}.preview_src")
                else:
                    self.storage._safe_unlink(self.storage.orig_path(f"{token}.preview_src"))
            return
        finally:
            if tmp_downloaded:
                self.storage._safe_unlink(tmp_downloaded)

        key, size = await self._publish(preview)
        await self.vk.hset(file_key(token), mapping={preview.name: preview.key})
        await self._emit_result(
            {
                "op": "preview_add",
                "token": token,
                "variant": json.dumps(self._variant_dict(token, preview, size)),
            }
        )
        await self._set_op_status(token, "preview", state="ready")
        await self.task_log.record(
            kind="media", op="preview_add", token_or_cid=token, state="ready"
        )
        await self.proc_log.finish_job(job_id, "ready")
        if source == "upload":
            if hasattr(self.storage, "release_orig"):
                await self.storage.release_orig(f"{token}.preview_src")
            else:
                self.storage._safe_unlink(self.storage.orig_path(f"{token}.preview_src"))

    async def _thumb_replace(self, data: dict) -> None:
        """Перегенерировать (заменить) единственный thumb медиа.

        Старый физический файл удаляется из хранилища после успешной замены
        (кэш ``media:file:{token}`` перезаписывается тем же полем ``thumb``).
        """
        token = data["token"]
        await self.task_log.record(
            kind="media", op="thumb_replace", token_or_cid=token, state="processing"
        )
        job_id = await self.proc_log.start_job(op="thumb_replace", token=token)

        async def sink(chunk: str) -> None:
            await self.proc_log.append(
                job_id, sanitize_paths(chunk, self.cfg.uploads_dir, self.cfg.media_dir)
            )

        src = (
            await self.storage.acquire_orig(f"{token}.thumb_src")
            if hasattr(self.storage, "acquire_orig")
            else self.storage.orig_path(f"{token}.thumb_src")
        )
        old_key = await self.vk.hget(file_key(token), "thumb")
        try:
            if not os.path.exists(src):
                raise ConvertError("исходный файл для thumb не найден")
            # Defense-in-depth: kind уже проверен на приёме (serve.py, см.
            # ) — повторная дешёвая проверка на случай гонки/
            # повторной постановки задачи из старой очереди.
            with open(src, "rb") as f:
                header = f.read(SIGNATURE_READ_BYTES)
            if detect_kind(header) != "image":
                raise ConvertError("исходный файл для thumb не является изображением")
            thumb = await make_thumb(self.cfg, src, self.cfg.uploads_dir, token, on_output=sink)
        except ConvertError as exc:
            await self._set_op_status(token, "thumb", state="failed", error=str(exc))
            await self.task_log.record(
                kind="media",
                op="thumb_replace",
                token_or_cid=token,
                state="failed",
                detail=str(exc),
            )
            await self.proc_log.finish_job(job_id, "failed")
            if hasattr(self.storage, "release_orig"):
                await self.storage.release_orig(f"{token}.thumb_src")
            else:
                self.storage._safe_unlink(src)
            return

        key, size = await self._publish(thumb)
        await self.vk.hset(file_key(token), mapping={thumb.name: thumb.key})
        await self._emit_result(
            {
                "op": "thumb_replace",
                "token": token,
                "variant": json.dumps(self._variant_dict(token, thumb, size)),
            }
        )
        await self._set_op_status(token, "thumb", state="ready")
        await self.task_log.record(
            kind="media", op="thumb_replace", token_or_cid=token, state="ready"
        )
        await self.proc_log.finish_job(job_id, "ready")
        if hasattr(self.storage, "release_orig"):
            await self.storage.release_orig(f"{token}.thumb_src")
        else:
            self.storage._safe_unlink(src)
        if old_key and old_key != thumb.key:
            await self.storage.delete([old_key])

    async def _delete(self, data: dict) -> None:
        payload = json.loads(data.get("payload", "{}"))
        paths = [str(p) for p in payload.get("paths", []) if isinstance(p, str) and p]
        if not paths:
            return
        backend = data.get("backend") or None
        if backend and hasattr(self.storage, "delete"):
            try:
                await self.storage.delete(paths, backend=backend)
            except TypeError:  # тестовые/упрощённые storage без backend-параметра
                await self.storage.delete(paths)
        else:
            await self.storage.delete(paths)


__all__ = ["Worker"]
