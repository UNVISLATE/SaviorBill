"""Unit-тесты сервиса диагностических дампов Lua (формат A)."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from models.lua_diagnostics import LuaDiagnosticModel
from services.lua_diagnostics import LuaDiagnosticsSvc
from utils.datetime_utils import utc_now

pytestmark = pytest.mark.unit


class _FakeSession:
    def __init__(self, *, existing=None, old_rows=None):
        self.existing = existing
        self.old_rows = old_rows or []
        self.added: list = []
        self.committed = 0
        self.executed = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def scalar(self, _stmt):
        return self.existing

    async def scalars(self, _stmt):
        return list(self.old_rows)

    def add(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = 77
        self.added.append(obj)

    async def commit(self):
        self.committed += 1

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None:
            obj.id = 77

    async def execute(self, _stmt):
        self.executed += 1


def _sm(session: _FakeSession):
    class _Factory:
        def __call__(self):
            return session

    return _Factory()


@pytest.mark.asyncio
async def test_save_writes_private_file_and_metadata(tmp_path):
    session = _FakeSession()
    svc = LuaDiagnosticsSvc(
        SimpleNamespace(
            PRIVATE_DATA_DIR=str(tmp_path),
            LUA_DIAGNOSTICS_RETENTION_DAYS=7,
        ),
        _sm(session),
    )
    snapshot = {
        "format": "A",
        "reason": "memory_threshold",
        "failure_reason": "memory_threshold",
        "script_id": 5,
        "script_version": 2,
        "script_sha256": "a" * 64,
        "cid": "cid-123",
        "peak_memory_kb": 70_000,
        "baseline_memory_kb": 1_000,
        "memory_delta_kb": 69_000,
        "instructions": 1000,
        "duration_ms": 50,
        "logs": [{"level": "info", "msg": "x"}],
        "ctx": {"secret": "***"},
    }
    new_id = await svc.save(snapshot)
    assert new_id == 77
    assert session.committed == 1
    assert len(session.added) == 1
    row = session.added[0]
    assert isinstance(row, LuaDiagnosticModel)
    assert row.script_id == 5 and row.script_version == 2
    assert row.reason == "memory_threshold"
    assert row.cid == "cid-123"
    assert row.peak_memory_kb == 70_000
    assert row.meta["logs_count"] == 1

    file_path = tmp_path / row.file_path
    assert file_path.is_file()
    payload = json.loads(file_path.read_text(encoding="utf-8"))
    assert payload["format"] == "A"
    assert payload["ctx"]["secret"] == "***"
    assert row.size_bytes == file_path.stat().st_size

    # Reading through the safe resolver returns the snapshot.
    assert svc.read_payload(row) == payload
    # Path traversal outside private root is rejected.
    row.file_path = "../outside.json"
    assert svc.read_payload(row) is None


@pytest.mark.asyncio
async def test_save_is_idempotent_by_cid(tmp_path):
    existing = LuaDiagnosticModel(
        id=12,
        created_at=utc_now(),
        script_id=5,
        script_version=2,
        reason="error",
        file_path="lua_diagnostics/5/v2/cid.json",
        size_bytes=1,
    )
    session = _FakeSession(existing=existing)
    svc = LuaDiagnosticsSvc(
        SimpleNamespace(
            PRIVATE_DATA_DIR=str(tmp_path),
            LUA_DIAGNOSTICS_RETENTION_DAYS=7,
        ),
        _sm(session),
    )
    assert await svc.save({"cid": "cid", "reason": "error"}) == 12
    assert session.added == []
    assert not (tmp_path / "lua_diagnostics").exists()


@pytest.mark.asyncio
async def test_cleanup_removes_expired_rows_files_and_orphans(tmp_path):
    svc_root = tmp_path / "lua_diagnostics" / "5" / "v1"
    svc_root.mkdir(parents=True)
    expired_file = svc_root / "old.json"
    expired_file.write_text("{}", encoding="utf-8")
    orphan = tmp_path / "lua_diagnostics" / "orphan.json"
    orphan.write_text("{}", encoding="utf-8")
    import os
    import time

    old_ts = time.time() - 10 * 86400
    os.utime(orphan, (old_ts, old_ts))

    row = LuaDiagnosticModel(
        id=3,
        created_at=utc_now() - timedelta(days=10),
        script_id=5,
        script_version=1,
        reason="error",
        file_path="lua_diagnostics/5/v1/old.json",
        size_bytes=2,
    )
    session = _FakeSession(old_rows=[row])
    svc = LuaDiagnosticsSvc(
        SimpleNamespace(
            PRIVATE_DATA_DIR=str(tmp_path),
            LUA_DIAGNOSTICS_RETENTION_DAYS=7,
        ),
        _sm(session),
    )
    removed = await svc.cleanup_expired(7)
    assert removed == 2
    assert not expired_file.exists()
    assert not orphan.exists()
    assert session.executed == 1
    assert session.committed == 1
