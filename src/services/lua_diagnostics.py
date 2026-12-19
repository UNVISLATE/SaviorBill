"""Сохранение, чтение и retention диагностических дампов Lua (формат A)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import AppConfig
from models.lua_diagnostics import LuaDiagnosticModel
from models.system_settings import SystemSettingsModel
from utils.datetime_utils import utc_now

log = logging.getLogger("saviorbill.lua.diagnostics")

_SAFE_SEG = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_segment(raw: Any, fallback: str) -> str:
    seg = _SAFE_SEG.sub("_", str(raw)).strip("._")[:80]
    return seg or fallback


class LuaDiagnosticsSvc:
    """Файлы дампов — в PRIVATE_DATA_DIR/lua_diagnostics, метаданные — в БД."""

    def __init__(
        self,
        cfg: AppConfig,
        sessionmaker: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self.cfg = cfg
        self.sm = sessionmaker
        self.private_dir = Path(cfg.PRIVATE_DATA_DIR)
        self.root = self.private_dir / "lua_diagnostics"

    def _resolve_safe(self, rel_path: str) -> Path | None:
        try:
            full = (self.private_dir / rel_path).resolve()
            full.relative_to(self.root.resolve())
            return full
        except (ValueError, OSError):
            return None

    def _target_rel_path(self, snapshot: dict[str, Any], cid: str) -> str:
        script_id = snapshot.get("script_id")
        version = snapshot.get("script_version")
        script_seg = _safe_segment(script_id, "adhoc") if script_id is not None else "adhoc"
        version_seg = f"v{_safe_segment(version, '0')}" if version is not None else "v0"
        cid_seg = _safe_segment(cid, uuid.uuid4().hex)
        return str(Path("lua_diagnostics") / script_seg / version_seg / f"{cid_seg}.json")

    async def save(self, snapshot: dict[str, Any]) -> int | None:
        if self.sm is None or not isinstance(snapshot, dict):
            return None
        cid_raw = str(snapshot.get("cid") or "").strip()
        async with self.sm() as session:
            if cid_raw:
                existing = await session.scalar(
                    select(LuaDiagnosticModel)
                    .where(LuaDiagnosticModel.cid == cid_raw[:64])
                    .order_by(LuaDiagnosticModel.id.desc())
                    .limit(1)
                )
                if existing is not None:
                    return int(existing.id)

            script_id = snapshot.get("script_id")
            script_version = snapshot.get("script_version")
            try:
                script_id_int = int(script_id) if script_id is not None else None
            except (TypeError, ValueError):
                script_id_int = None
            try:
                version_int = int(script_version) if script_version is not None else None
            except (TypeError, ValueError):
                version_int = None

            cid = cid_raw[:64] if cid_raw else uuid.uuid4().hex
            rel_path = self._target_rel_path(snapshot, cid)
            full = self._resolve_safe(rel_path)
            if full is None:
                raise RuntimeError("unsafe lua diagnostics path")
            payload = json.dumps(snapshot, ensure_ascii=False, indent=2)
            encoded = payload.encode("utf-8")
            full.parent.mkdir(parents=True, exist_ok=True)
            tmp = full.with_name(f"{full.name}.{uuid.uuid4().hex}.tmp")
            tmp.write_bytes(encoded)
            tmp.replace(full)

            logs = snapshot.get("logs")
            meta = {
                "format": snapshot.get("format"),
                "failure_reason": snapshot.get("failure_reason"),
                "script": snapshot.get("script"),
                "instructions": snapshot.get("instructions"),
                "duration_ms": snapshot.get("duration_ms"),
                "memory_delta_kb": snapshot.get("memory_delta_kb"),
                "baseline_memory_kb": snapshot.get("baseline_memory_kb"),
                "logs_count": len(logs) if isinstance(logs, list) else 0,
            }
            peak = snapshot.get("peak_memory_kb")
            try:
                peak_int = int(peak) if peak is not None else None
            except (TypeError, ValueError):
                peak_int = None
            row = LuaDiagnosticModel(
                script_id=script_id_int,
                script_version=version_int,
                script_sha256=(
                    str(snapshot.get("script_sha256"))[:64]
                    if snapshot.get("script_sha256")
                    else None
                ),
                cid=cid,
                reason=str(snapshot.get("reason") or "error")[:32],
                file_path=rel_path,
                size_bytes=len(encoded),
                peak_memory_kb=peak_int,
                meta=meta,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return int(row.id)

    def read_payload(self, row: LuaDiagnosticModel) -> dict[str, Any] | None:
        full = self._resolve_safe(row.file_path)
        if full is None or not full.is_file():
            return None
        try:
            data = json.loads(full.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    async def retention_days(self) -> int:
        if self.sm is not None:
            try:
                async with self.sm() as session:
                    row = await session.get(
                        SystemSettingsModel, "lua.diagnostics_retention_days"
                    )
                    if row is not None and row.value:
                        return max(1, int(row.value))
            except Exception:  # noqa: BLE001 - fallback на ENV/default
                log.exception("failed to read lua.diagnostics_retention_days")
        return max(1, int(getattr(self.cfg, "LUA_DIAGNOSTICS_RETENTION_DAYS", 7) or 7))

    async def cleanup_expired(self, retention_days: int | None = None) -> int:
        if self.sm is None:
            return 0
        days = max(1, int(retention_days or await self.retention_days()))
        cutoff = utc_now() - timedelta(days=days)
        removed = 0
        async with self.sm() as session:
            rows = list(
                await session.scalars(
                    select(LuaDiagnosticModel).where(
                        LuaDiagnosticModel.created_at < cutoff
                    )
                )
            )
            for row in rows:
                full = self._resolve_safe(row.file_path)
                if full is not None:
                    try:
                        full.unlink(missing_ok=True)
                    except OSError:
                        log.warning("failed to remove Lua diagnostics file %s", full)
                removed += 1
            if rows:
                await session.execute(
                    delete(LuaDiagnosticModel).where(
                        LuaDiagnosticModel.id.in_([r.id for r in rows])
                    )
                )
                await session.commit()

        # Подчистить осиротевшие файлы старше retention (например, после сбоя БД).
        if self.root.exists():
            cutoff_ts = cutoff.timestamp()
            for path in self.root.rglob("*.json"):
                try:
                    if path.stat().st_mtime < cutoff_ts:
                        path.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
        return removed


class LuaDiagnosticsCleaner:
    """Периодическая очистка дампов по retention-настройке."""

    def __init__(self, svc: LuaDiagnosticsSvc, interval_sec: int = 3600) -> None:
        self.svc = svc
        self.interval_sec = max(30, int(interval_sec))
        self._task: asyncio.Task | None = None
        self._stopped = False

    async def start(self) -> None:
        self._task = asyncio.create_task(
            self._run(), name="lua-diagnostics-cleaner"
        )

    async def stop(self) -> None:
        self._stopped = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _run(self) -> None:
        while not self._stopped:
            try:
                removed = await self.svc.cleanup_expired()
                if removed:
                    log.info("lua diagnostics cleanup removed %d entries", removed)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("lua diagnostics cleanup failed")
            try:
                await asyncio.sleep(self.interval_sec)
            except asyncio.CancelledError:
                raise


__all__ = ["LuaDiagnosticsCleaner", "LuaDiagnosticsSvc"]
