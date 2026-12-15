"""Регрессии mediaworker: delete backend, cleanup staging, reclaim lock."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from utils.convert import ConvertError
from utils.worker import Worker

pytestmark = pytest.mark.asyncio


def _cfg(tmp_path):
    return SimpleNamespace(
        task_concurrency=2,
        task_concurrency_image=1,
        task_concurrency_video=1,
        backend="fs",
        uploads_dir=str(tmp_path / "uploads"),
        media_dir=str(tmp_path / "media"),
        status_ttl=3600,
        keep_original=False,
    )


async def test_delete_task_uses_requested_backend(tmp_path):
    storage = SimpleNamespace(delete=AsyncMock())
    worker = Worker(
        cfg=_cfg(tmp_path),
        vk=MagicMock(),
        storage=storage,
        settings=None,
        task_log=None,
        proc_log=None,
        db=None,
    )

    await worker._delete(
        {
            "op": "delete",
            "token": "delete-1",
            "backend": "s3",
            "payload": '{"paths": ["a.webp", "b.webp"]}',
        }
    )

    storage.delete.assert_awaited_once_with(["a.webp", "b.webp"], backend="s3")


async def test_convert_error_releases_staged_original(tmp_path, monkeypatch):
    import utils.worker as worker_mod

    cfg = _cfg(tmp_path)
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    orig = uploads / "tok.orig"
    orig.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)

    storage = SimpleNamespace(
        orig_path=lambda t: str(uploads / f"{t}.orig"),
        release_orig=AsyncMock(),
        _safe_unlink=lambda p: __import__("os").unlink(p) if __import__("os").path.exists(p) else None,
    )
    vk = SimpleNamespace(hset=AsyncMock(), hdel=AsyncMock(), expire=AsyncMock(), get=AsyncMock(return_value=None), exists=AsyncMock(return_value=0))
    task_log = SimpleNamespace(record=AsyncMock())
    proc_log = SimpleNamespace(start_job=AsyncMock(return_value="j1"), append=AsyncMock(), set_progress=AsyncMock(), finish_job=AsyncMock(), set_stage=AsyncMock())
    settings = SimpleNamespace(convert_timeout_sec=AsyncMock(return_value=10))
    worker = Worker(
        cfg=cfg,
        vk=vk,
        storage=storage,
        settings=settings,
        task_log=task_log,
        proc_log=proc_log,
        db=None,
    )

    monkeypatch.setattr(worker_mod, "convert", AsyncMock(side_effect=ConvertError("boom")))

    await worker._convert({"token": "tok", "owner_id": "1"})

    storage.release_orig.assert_awaited_once_with("tok")
    assert not orig.exists()
