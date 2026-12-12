"""Alembic version_num — varchar(32); revision id не должен его перерастать."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


def test_all_migration_revision_ids_fit_alembic_version_column():
    versions = Path(__file__).resolve().parents[2] / "migrations" / "versions"
    too_long: list[tuple[str, str]] = []
    for path in versions.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.Assign):
                continue
            if not any(
                isinstance(target, ast.Name) and target.id == "revision"
                for target in node.targets
            ):
                continue
            value = ast.literal_eval(node.value)
            if len(value) > 32:
                too_long.append((path.name, value))
    assert too_long == []
