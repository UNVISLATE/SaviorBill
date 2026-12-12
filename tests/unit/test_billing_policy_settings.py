"""Юнит-тесты API политик биллинга и доступа к очереди операций."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from api.v1.admin.settings.billing import BillingPolicy, _read
from bootstrap.init.role import _BASE_PERMS

pytestmark = pytest.mark.unit


def test_billing_policy_defaults_are_safe():
    policy = BillingPolicy()
    assert policy.missing_service_policy == "balance"
    assert policy.refund_fallback == "balance"
    assert policy.key_reservation_mode == "none"
    assert policy.delivery_max_attempts >= 1


def test_billing_policy_rejects_unknown_values():
    with pytest.raises(ValidationError):
        BillingPolicy(missing_service_policy="explode")
    with pytest.raises(ValidationError):
        BillingPolicy(key_reservation_mode="forever")


@pytest.mark.asyncio
async def test_read_billing_policy_maps_settings_keys():
    settings = SimpleNamespace(
        get=AsyncMock(side_effect=["review", "balance", "refund", "none", "review"]),
        get_int=AsyncMock(side_effect=[5, 120, 600]),
    )

    policy = await _read(settings)

    assert policy.missing_service_policy == "review"
    assert policy.delivery_failure_policy == "refund"
    assert policy.delivery_max_attempts == 5
    assert policy.delivery_retry_backoff_sec == 120
    assert policy.key_reservation_ttl_sec == 600
    assert policy.key_shortage_policy == "review"


def test_admin_and_manager_roles_include_operations_namespace():
    assert _BASE_PERMS["admin"]["operations"] is True
    assert _BASE_PERMS["manager"]["operations"] is True
