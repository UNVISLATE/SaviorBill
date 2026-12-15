"""Хранилище файлов mediaworker: локальная ФС и S3."""

from __future__ import annotations

import logging
import hashlib
import mimetypes
import os
import asyncio
import shutil
from pathlib import Path
from typing import AsyncIterator

from botocore.exceptions import ClientError

from utils.config import Config

log = logging.getLogger("saviormedia.storage")


class Storage:
    """Абстракция над ФС/S3 для mediaworker."""

    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        os.makedirs(cfg.uploads_dir, exist_ok=True)
        os.makedirs(cfg.media_dir, exist_ok=True)

    def _safe_fs_path(self, base_dir: str, key: str) -> str:
        """Разрешить ``key`` внутри ``base_dir``, отклонив выход за его пределы.

        В нормальном потоке ``key``/``token`` всегда server-generated (см.
        ``convert.py::target_key``, ``upload.py`` — ``uuid4().hex``), но эта
        проверка — защита в глубину на случай бага/будущего изменения, а не
        доверие клиентскому вводу.
        """
        base = Path(base_dir).resolve()
        target = (base / key).resolve()
        try:
            target.relative_to(base)
        except ValueError as exc:
            raise ValueError(f"unsafe storage key: {key!r}") from exc
        return str(target)

    # ---- оригинал (локально при fs, _staging/ в S3 при s3) ----

    def orig_path(self, token: str) -> str:
        """Путь к оригиналу загрузки на локальном диске (или временному файлу при s3)."""
        return self._safe_fs_path(self.cfg.uploads_dir, f"{token}.orig")

    @staticmethod
    def staging_key(token: str) -> str:
        """Ключ временного оригинала в S3 (удаляется после обработки)."""
        return f"_staging/{token}.orig"

    async def stage_orig(self, token: str) -> None:
        """При backend=='s3' выгрузить оригинал в S3 staging и удалить локальный буфер."""
        if self.cfg.backend != "s3":
            return
        local_path = self.orig_path(token)
        await self._s3_upload(self.staging_key(token), local_path, "application/octet-stream")
        self._safe_unlink(local_path)

    async def acquire_orig(self, token: str) -> str:
        """Вернуть локальный путь к оригиналу, скачав его из S3 staging при необходимости."""
        local_path = self.orig_path(token)
        if self.cfg.backend == "s3" and not os.path.exists(local_path):
            try:
                await self.download(self.staging_key(token), local_path)
            except ClientError as exc:
                code = str((getattr(exc, "response", {}) or {}).get("Error", {}).get("Code", ""))
                if code in {"404", "NoSuchKey", "NotFound"}:
                    self._safe_unlink(local_path)
                    return local_path
                raise
        return local_path

    async def release_orig(self, token: str, *, keep_local: bool = False) -> None:
        """Удалить локальный оригинал (и объект в S3 staging при s3)."""
        if not keep_local:
            self._safe_unlink(self.orig_path(token))
        if self.cfg.backend == "s3":
            await self._s3_delete([self.staging_key(token)])

    async def save_stream(
        self, token: str, chunks: AsyncIterator[bytes], max_bytes: int
    ) -> int:
        """Потоково сохранить оригинал, контролируя лимит объёма.

        :arg token: идентификатор медиа.
        :arg chunks: асинхронный итератор кусков тела запроса.
        :arg max_bytes: максимально допустимый объём.
        :return: фактический размер в байтах.
        :raises ValueError: если объём превысил ``max_bytes`` (фейковый заголовок).
        """
        path = self.orig_path(token)
        total = 0
        f = await asyncio.to_thread(open, path, "wb")
        try:
            async for chunk in chunks:
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("upload exceeds allowed size")
                await asyncio.to_thread(f.write, chunk)
        except BaseException:
            await asyncio.to_thread(f.close)
            await asyncio.to_thread(self._safe_unlink, path)
            raise
        await asyncio.to_thread(f.close)
        return total

    # ---- итоговый файл ----

    def media_fs_path(self, key: str) -> str:
        """Путь к итоговому файлу в локальном media-каталоге."""
        return self._safe_fs_path(self.cfg.media_dir, key)

    async def inspect(self, key: str, *, expected_size: int | None = None,
                      expected_hash: str | None = None,
                      expected_mime: str | None = None) -> dict:
        """Inspect one final object without silently treating storage errors as missing."""
        if self.cfg.backend == "s3":
            try:
                session = self._s3_session()
                async with session.client(
                    "s3",
                    endpoint_url=self.cfg.s3_endpoint,
                    region_name=self.cfg.s3_region,
                    aws_access_key_id=self.cfg.s3_key,
                    aws_secret_access_key=self.cfg.s3_secret,
                ) as client:
                    head = await client.head_object(
                        Bucket=self.cfg.s3_bucket, Key=key
                    )
            except ClientError as exc:
                response = getattr(exc, "response", {}) or {}
                code = str(response.get("Error", {}).get("Code", ""))
                if code in {"404", "NoSuchKey", "NotFound"}:
                    return {"status": "missing", "key": key}
                return {"status": "storage_unavailable", "key": key}
            except OSError:
                return {"status": "storage_unavailable", "key": key}
            size = head.get("ContentLength")
            mime = head.get("ContentType")
            if expected_size is not None and size != expected_size:
                return {"status": "corrupt", "key": key, "size": size, "mime": mime}
            if expected_mime and mime and mime != expected_mime:
                return {"status": "corrupt", "key": key, "size": size, "mime": mime}
            return {"status": "ready", "key": key, "size": size, "mime": mime}

        try:
            path = self.media_fs_path(key)
            stat = await asyncio.to_thread(os.stat, path)
        except FileNotFoundError:
            return {"status": "missing", "key": key}
        except (OSError, ValueError):
            return {"status": "storage_unavailable", "key": key}
        mime, _ = mimetypes.guess_type(path)
        if expected_size is not None and stat.st_size != expected_size:
            return {"status": "corrupt", "key": key, "size": stat.st_size, "mime": mime}
        if expected_mime and mime and mime != expected_mime:
            return {"status": "corrupt", "key": key, "size": stat.st_size, "mime": mime}
        if expected_hash:
            try:
                digest = await asyncio.to_thread(self._sha256_path, path)
            except OSError:
                return {"status": "storage_unavailable", "key": key}
            if digest != expected_hash:
                return {
                    "status": "corrupt",
                    "key": key,
                    "size": stat.st_size,
                    "mime": mime,
                }
        return {"status": "ready", "key": key, "size": stat.st_size, "mime": mime}

    @staticmethod
    def _sha256_path(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    async def list_objects(
        self, prefix: str = "", cursor: str | None = None, limit: int = 100
    ) -> tuple[list[dict], str | None]:
        """Ограниченное сканирование физических файлов хранилища с курсором."""
        limit = max(1, min(limit, 500))
        if self.cfg.backend == "s3":
            try:
                session = self._s3_session()
                async with session.client(
                    "s3",
                    endpoint_url=self.cfg.s3_endpoint,
                    region_name=self.cfg.s3_region,
                    aws_access_key_id=self.cfg.s3_key,
                    aws_secret_access_key=self.cfg.s3_secret,
                ) as client:
                    params: dict = {
                        "Bucket": self.cfg.s3_bucket,
                        "Prefix": prefix,
                        "MaxKeys": limit,
                    }
                    if cursor:
                        params["ContinuationToken"] = cursor
                    resp = await client.list_objects_v2(**params)
                    items = []
                    for obj in resp.get("Contents", []):
                        items.append(
                            {
                                "key": obj["Key"],
                                "size": obj["Size"],
                                "mtime": obj["LastModified"].timestamp(),
                            }
                        )
                    next_cursor = resp.get("NextContinuationToken")
                    return items, next_cursor
            except Exception:
                return [], None

        media_dir = os.path.abspath(self.cfg.media_dir)
        if not os.path.exists(media_dir):
            return [], None

        def _scan_fs() -> tuple[list[dict], str | None]:
            all_keys: list[str] = []
            for root, _, files in os.walk(media_dir):
                for f in files:
                    full_p = os.path.join(root, f)
                    rel = os.path.relpath(full_p, media_dir).replace("\\", "/")
                    if not prefix or rel.startswith(prefix):
                        all_keys.append(rel)
            all_keys.sort()
            start_idx = 0
            if cursor:
                for i, k in enumerate(all_keys):
                    if k > cursor:
                        start_idx = i
                        break
                else:
                    return [], None
            slice_keys = all_keys[start_idx : start_idx + limit]
            items = []
            for k in slice_keys:
                try:
                    p = os.path.join(media_dir, k)
                    st = os.stat(p)
                    items.append({"key": k, "size": st.st_size, "mtime": st.st_mtime})
                except OSError:
                    continue
            next_cursor = slice_keys[-1] if (start_idx + limit < len(all_keys)) else None
            return items, next_cursor

        return await asyncio.to_thread(_scan_fs)

    async def put_final(self, key: str, src_path: str, mime: str) -> None:
        """Разместить итоговый файл в хранилище (fs — переместить, s3 — залить)."""
        if self.cfg.backend == "s3":
            await self._s3_upload(key, src_path, mime)
            self._safe_unlink(src_path)
        else:
            dst = self.media_fs_path(key)
            os.replace(src_path, dst)

    async def link_or_copy(self, key: str, src_path: str, existing_key: str) -> bool:
        """Дедуп по содержимому (fs-only): хардлинк вместо копирования новых байт.

        Вызывающий (``worker.py::_publish``) уже проверил, что физический
        файл ``existing_key`` содержит побайтово идентичные данные (тот же
        sha256, см. ``Worker._convert``). Хардлинк — сам по себе
        reference-counted на уровне ФС: удаление одного из имён (``key`` или
        ``existing_key``) не трогает данные, пока жива хотя бы одна ссылка
        (см. ``delete()``) — отдельный счётчик в БД не нужен.

        S3 хардлинков не имеет — там просто ``return False`` (вызывающий
        сохранит обычным ``put_final``, без экономии места; полноценный s3
        дедуп через CopyObject — за рамками этой реализации).

        :return: ``True`` при успехе (``src_path`` уже удалён), ``False`` —
            нужно вызвать ``put_final`` как обычно (иная ФС/файл исчез).
        """
        if self.cfg.backend == "s3":
            return False
        dst = self.media_fs_path(key)
        existing = self.media_fs_path(existing_key)
        try:
            os.link(existing, dst)
        except OSError:
            return False
        self._safe_unlink(src_path)
        return True

    async def delete(self, paths: list[str], *, backend: str | None = None) -> None:
        """Удалить файлы из хранилища (best-effort); backend — из задачи удаления."""
        effective = (backend or self.cfg.backend or "fs").lower()
        if effective == "s3":
            await self._s3_delete(paths)
        else:
            for key in paths:
                self._safe_unlink(self.media_fs_path(key))

    async def presign(
        self,
        key: str,
        expires: int = 3600,
        *,
        response_content_disposition: str | None = None,
    ) -> str | None:
        """Сгенерировать временную ссылку S3 (для отдачи файла)."""
        if self.cfg.backend != "s3":
            return None
        session = self._s3_session()
        async with session.client(
            "s3",
            endpoint_url=self.cfg.s3_endpoint,
            region_name=self.cfg.s3_region,
            aws_access_key_id=self.cfg.s3_key,
            aws_secret_access_key=self.cfg.s3_secret,
        ) as client:
            params: dict = {"Bucket": self.cfg.s3_bucket, "Key": key}
            if response_content_disposition:
                params["ResponseContentDisposition"] = response_content_disposition
            return await client.generate_presigned_url(
                "get_object",
                Params=params,
                ExpiresIn=expires,
            )

    async def download(self, key: str, dst_path: str) -> None:
        """Скачать/скопировать итоговый файл из хранилища во временный локальный путь."""
        if self.cfg.backend == "s3":
            session = self._s3_session()
            async with session.client(
                "s3",
                endpoint_url=self.cfg.s3_endpoint,
                region_name=self.cfg.s3_region,
                aws_access_key_id=self.cfg.s3_key,
                aws_secret_access_key=self.cfg.s3_secret,
            ) as client:
                resp = await client.get_object(Bucket=self.cfg.s3_bucket, Key=key)
                async with resp["Body"] as stream:
                    with open(dst_path, "wb") as f:
                        while True:
                            chunk = await stream.read(65536)
                            if not chunk:
                                break
                            f.write(chunk)
        else:
            shutil.copyfile(self.media_fs_path(key), dst_path)

    # ---- S3 helpers ----

    def _s3_session(self):
        import aioboto3

        return aioboto3.Session()

    async def _s3_upload(self, key: str, src_path: str, mime: str) -> None:
        session = self._s3_session()
        async with session.client(
            "s3",
            endpoint_url=self.cfg.s3_endpoint,
            region_name=self.cfg.s3_region,
            aws_access_key_id=self.cfg.s3_key,
            aws_secret_access_key=self.cfg.s3_secret,
        ) as client:
            with open(src_path, "rb") as f:
                await client.put_object(
                    Bucket=self.cfg.s3_bucket,
                    Key=key,
                    Body=f,
                    ContentType=mime,
                )

    async def _s3_delete(self, keys: list[str]) -> None:
        session = self._s3_session()
        async with session.client(
            "s3",
            endpoint_url=self.cfg.s3_endpoint,
            region_name=self.cfg.s3_region,
            aws_access_key_id=self.cfg.s3_key,
            aws_secret_access_key=self.cfg.s3_secret,
        ) as client:
            for key in keys:
                try:
                    await client.delete_object(Bucket=self.cfg.s3_bucket, Key=key)
                except Exception:  # noqa: BLE001 — best-effort
                    log.warning("s3: failed to delete key=%s", key, exc_info=True)

    @staticmethod
    def _safe_unlink(path: str) -> None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


__all__ = ["Storage"]
