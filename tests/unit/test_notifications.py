"""Unit tests for notification policy helpers."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from schemas.notifications import NotificationCreate
from services.notifications import (
    DEFAULT_SYSTEM_EVENTS,
    _validate_schedule,
    ensure_utc,
    get_notification_settings,
    get_retention_days,
    get_system_events,
    notification_event_payload,
)

pytestmark = pytest.mark.unit


def _settings(values=None, bools=None):
    values = dict(values or {})

    async def _get(key, default=None):
        return values.get(key, default)

    return SimpleNamespace(get=AsyncMock(side_effect=_get))


def test_ensure_utc_treats_naive_as_utc():
    naive = datetime(2026, 1, 2, 3, 4, 5)
    assert ensure_utc(naive) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert ensure_utc(None) is None


def test_retention_default_and_clamp():
    import asyncio

    assert asyncio.run(get_retention_days(_settings())) == 3
    assert asyncio.run(get_retention_days(_settings({"notifications.retention_days": "10"}))) == 10
    assert asyncio.run(get_retention_days(_settings({"notifications.retention_days": "0"}))) == 1
    assert asyncio.run(get_retention_days(_settings({"notifications.retention_days": "bad"}))) == 3


def test_system_events_partial_merge():
    import asyncio

    settings = _settings({"notifications.system_events": '{"payment.updated": false}'})
    events = asyncio.run(get_system_events(settings))
    assert events["payment.updated"] is False
    assert events["order.created"] is True
    assert set(DEFAULT_SYSTEM_EVENTS).issubset(events)


def test_notification_settings_shape():
    import asyncio

    cfg = asyncio.run(get_notification_settings(_settings()))
    assert cfg["retention_days"] == 3
    assert cfg["available_events"] == [
        "payment.updated",
        "order.created",
        "order.updated",
        "operation.updated",
    ]


def test_validate_schedule_rejects_bad_combinations():
    now = datetime.now(timezone.utc)
    with pytest.raises(HTTPException):
        _validate_schedule(None, "none", now + timedelta(days=1), None)
    with pytest.raises(HTTPException):
        _validate_schedule(now + timedelta(days=2), "daily", now + timedelta(days=1), None)
    with pytest.raises(HTTPException):
        _validate_schedule(None, "none", None, now - timedelta(seconds=1))

    sched, until, expires = _validate_schedule(
        now + timedelta(days=1),
        "daily",
        now + timedelta(days=5),
        now + timedelta(days=10),
    )
    assert sched and until and expires


def test_notification_create_validates_link_and_text():
    with pytest.raises(ValidationError):
        NotificationCreate(title="x", body="y", link="javascript:alert(1)")
    with pytest.raises(ValidationError):
        NotificationCreate(title="   ", body="y")
    item = NotificationCreate(title="Title", body="Body", link="/profile")
    assert item.link == "/profile"
    assert item.audience.mode == "all"
    assert item.toast is True


def test_notification_event_payload_contains_fields():
    now = datetime(2026, 1, 2, tzinfo=timezone.utc)
    row = SimpleNamespace(
        id=7,
        account_id=42,
        title="T",
        body="B",
        link="/x",
        category="info",
        toast=True,
        created_at=now,
        expires_at=now + timedelta(days=3),
        seen_at=None,
        read_at=None,
    )
    payload = notification_event_payload(row)
    assert payload["id"] == 7
    assert payload["toast"] is True
    assert payload["created_at"].startswith("2026-01-02")
    assert payload["read_at"] is None
