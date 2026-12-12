"""Юнит-тесты валидации схем услуги: delivery-реестр, а не enum."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from enums import PriceType
from lifecycle.delivery import known_delivery_kinds
from models.service import ServiceMngr
from schemas.service import (
    ServiceCreate,
    ServicePatch,
    validate_pricing_config,
)

pytestmark = pytest.mark.unit


def test_known_delivery_kinds_contains_key_and_lua():
    kinds = known_delivery_kinds()
    assert "key" in kinds
    assert "lua" in kinds


def test_service_create_accepts_known_delivery():
    sc = ServiceCreate(slug="abc", name="Товар", delivery="key")
    assert sc.delivery == "key"
    sc2 = ServiceCreate(slug="abd", name="Товар2", delivery="lua")
    assert sc2.delivery == "lua"


def test_service_create_rejects_unknown_delivery():
    with pytest.raises(ValidationError):
        ServiceCreate(slug="abc", name="Товар", delivery="unknown-kind")


def test_custom_pricing_preserves_markup_fields():
    cfg = validate_pricing_config(
        PriceType.CUSTOM,
        {
            "min": "10",
            "max": "100",
            "markup_percent": "5.5",
            "markup_fixed": "2",
            "allow_sub_nominal_discount": True,
            "max_loss_percent": "7.5",
        },
    )

    assert cfg["markup_percent"] == "5.5"
    assert cfg["markup_fixed"] == "2"
    assert cfg["allow_sub_nominal_discount"] is True
    assert cfg["max_loss_percent"] == "7.5"


def test_custom_pricing_rejects_invalid_markup():
    with pytest.raises(ValidationError):
        validate_pricing_config(
            PriceType.CUSTOM,
            {"min": "10", "max": "100", "markup_percent": "-1"},
        )


def test_service_patch_allows_none_delivery():
    sp = ServicePatch()
    assert sp.delivery is None


def test_service_patch_rejects_unknown_delivery():
    with pytest.raises(ValidationError):
        ServicePatch(delivery="unknown-kind")


def test_service_patch_accepts_known_delivery():
    sp = ServicePatch(delivery="lua")
    assert sp.delivery == "lua"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, {}),
        ({"name": "renamed"}, {"name": "renamed"}),
        ({"settings": None}, {"settings": {}}),
        ({"settings": {}}, {"settings": {}}),
    ],
)
def test_service_patch_dump_distinguishes_omitted_settings(payload, expected):
    assert ServicePatch(**payload).model_dump(exclude_unset=True) == expected


@pytest.mark.asyncio
async def test_service_patch_without_settings_preserves_stored_settings():
    stored_settings = {"instructions_md": "keep me", "allow_auto_renew": True}
    svc = SimpleNamespace(
        settings=stored_settings.copy(),
        delivery="key",
        lua_script_id=None,
        is_active=True,
        price_type="fixed",
        pricing_config={},
    )
    session = AsyncMock()
    session.get.return_value = svc
    mngr = ServiceMngr(session)
    body = ServicePatch(name="renamed")

    await mngr.update(1, body.model_dump(exclude_unset=True))

    assert svc.name == "renamed"
    assert svc.settings == stored_settings
    session.flush.assert_awaited_once()
