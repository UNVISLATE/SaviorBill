"""Проверка флага доступности check для админского списка платежей."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.payment_capabilities import check_available_by_provider

pytestmark = pytest.mark.unit


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def all(self):
        return self._rows


@pytest.mark.asyncio
async def test_check_available_by_provider_uses_active_script_actions() -> None:
    providers = [
        SimpleNamespace(slug="empty", script_id=1),
        SimpleNamespace(slug="check", script_id=2),
        SimpleNamespace(slug="no-check", script_id=3),
        SimpleNamespace(slug="inactive", script_id=4),
        SimpleNamespace(slug="missing", script_id=None),
    ]
    scripts = [
        SimpleNamespace(id=1, is_active=True, actions=[]),
        SimpleNamespace(id=2, is_active=True, actions=["check"]),
        SimpleNamespace(id=3, is_active=True, actions=["callback"]),
        SimpleNamespace(id=4, is_active=False, actions=["check"]),
    ]
    session = AsyncMock()
    session.scalars = AsyncMock(
        side_effect=[_Rows(providers), _Rows(scripts)]
    )

    flags = await check_available_by_provider(
        session, ["empty", "check", "no-check", "inactive", "missing"]
    )

    assert flags == {
        "empty": True,
        "check": True,
        "no-check": False,
        "inactive": False,
        "missing": False,
    }
