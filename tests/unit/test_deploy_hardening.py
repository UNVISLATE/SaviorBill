"""Регрессии deploy-конфигурации: compose, dockerignore, setup.sh."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]


def test_prod_compose_has_no_fixed_container_names_and_uses_readiness():
    text = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "container_name:" not in text
    assert "/api/health/ready" in text
    assert "/api/media/health/ready" in text
    assert "/readyz" in text
    assert "VALKEY_DB: ${VALKEY_DB:-0}" in text
    assert "CADDY_SCHEME: ${CADDY_SCHEME:-}" in text


def test_dockerignore_excludes_env_and_private_data():
    lines = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    }
    assert ".env" in lines
    assert "data-private" in lines
    assert "**/.env" in lines


def test_dockerignore_keeps_adminui_build_inputs():
    lines = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    }
    assert "adminui" not in lines
    assert "vendor" not in lines


def test_setup_wizard_preserves_existing_secrets():
    text = (ROOT / "deploy" / "setup.sh").read_text(encoding="utf-8")
    assert 'existing_db_pass="$(get_env_var "DB_PASS")"' in text
    assert 'existing_bus_key="$(get_env_var "BUS_SIGNING_KEY")"' in text
    assert 'existing_owner_pass="$(get_env_var "OWNER_PASS")"' in text
    assert "Keeping existing PostgreSQL password" in text
