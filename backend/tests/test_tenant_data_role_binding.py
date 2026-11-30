"""Least-privilege statement and GDAL role binding for tenant data schemas."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_TENANT_A = "00000000-0000-0000-0000-000000000001"
_TENANT_B = "00000000-0000-0000-0000-000000000002"
_SCHEMA_A = "data_t_00000000_0000_0000_0000_000000000001"
_SCHEMA_B = "data_t_00000000_0000_0000_0000_000000000002"
_READER_A = "geolens_reader_t_00000000_0000_0000_0000_000000000001"
_WRITER_A = "geolens_writer_t_00000000_0000_0000_0000_000000000001"


def _bind(monkeypatch, statement: str, parameters: object = ()):
    from app.core.db.tenant_session import (
        _before_tenant_cursor_execute,
        current_tenant_var,
    )

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    cursor = MagicMock()
    context = SimpleNamespace()
    token = current_tenant_var.set(_TENANT_A)
    try:
        _before_tenant_cursor_execute(
            object(), cursor, statement, parameters, context, False
        )
    finally:
        current_tenant_var.reset(token)
    return cursor, context


def test_select_uses_tenant_reader_and_resets_after_statement(monkeypatch):
    from app.core.db.tenant_session import _after_tenant_cursor_execute

    cursor, context = _bind(
        monkeypatch,
        f'SELECT * FROM "{_SCHEMA_A}"."roads"',
    )
    connection = MagicMock()
    reset_cursor = connection.connection.cursor.return_value

    cursor.execute.assert_called_once_with(f'SET LOCAL ROLE "{_READER_A}"')
    _after_tenant_cursor_execute(connection, cursor, "", (), context, False)

    # The SELECT cursor must remain untouched so SQLAlchemy can still consume
    # its result metadata and rows after the event returns.
    cursor.execute.assert_called_once_with(f'SET LOCAL ROLE "{_READER_A}"')
    reset_cursor.execute.assert_called_once_with("SET LOCAL ROLE NONE")
    reset_cursor.close.assert_called_once_with()
    assert context._geolens_tenant_role_bound is False


def test_role_reset_closes_sibling_cursor_when_reset_fails(monkeypatch):
    from app.core.db.tenant_session import _after_tenant_cursor_execute

    cursor, context = _bind(
        monkeypatch,
        f'SELECT * FROM "{_SCHEMA_A}"."roads"',
    )
    connection = MagicMock()
    reset_cursor = connection.connection.cursor.return_value
    reset_cursor.execute.side_effect = RuntimeError("reset failed")

    with pytest.raises(RuntimeError, match="reset failed"):
        _after_tenant_cursor_execute(connection, cursor, "", (), context, False)

    cursor.execute.assert_called_once_with(f'SET LOCAL ROLE "{_READER_A}"')
    reset_cursor.close.assert_called_once_with()
    assert context._geolens_tenant_role_bound is False


@pytest.mark.parametrize(
    "statement",
    [
        f'INSERT INTO "{_SCHEMA_A}"."roads" (gid) VALUES (1)',
        f'UPDATE "{_SCHEMA_A}"."roads" SET gid = 2',
        f'ALTER TABLE "{_SCHEMA_A}"."roads" ADD COLUMN name text',
        f'WITH changed AS (DELETE FROM "{_SCHEMA_A}"."roads" RETURNING gid) '
        "SELECT gid FROM changed",
        f'SELECT xmin FROM "{_SCHEMA_A}"."roads" WHERE gid = 1 FOR UPDATE',
        f'SELECT gid FROM "{_SCHEMA_A}"."roads" FOR NO KEY UPDATE',
        f'SELECT gid FROM "{_SCHEMA_A}"."roads" for key share',
        f'LOCK TABLE "{_SCHEMA_A}"."roads" IN ACCESS EXCLUSIVE MODE',
    ],
)
def test_mutating_sql_uses_tenant_writer(monkeypatch, statement):
    cursor, _context = _bind(monkeypatch, statement)
    cursor.execute.assert_called_once_with(f'SET LOCAL ROLE "{_WRITER_A}"')


@pytest.mark.anyio
async def test_a_replacement_takes_its_live_table_under_the_tenant_roles(monkeypatch):
    """The existence check reads as the tenant reader; the lock runs as its writer."""
    from app.processing.ingest.tasks_reupload import _hold_live_table

    executed: list[tuple[str, dict]] = []

    class _Session:
        no_autoflush = contextlib.nullcontext()

        async def scalar(self, statement, parameters=None):
            executed.append((str(statement), parameters or {}))
            return "0" if "current_setting" in str(statement) else True

        async def execute(self, statement, parameters=None):
            executed.append((str(statement), parameters or {}))

        async def refresh(self, *args, **kwargs):
            return None

    await _hold_live_table(
        _Session(), SimpleNamespace(table_name="roads"), schema=_SCHEMA_A
    )

    roles = []
    for statement, parameters in executed:
        cursor, _context = _bind(monkeypatch, statement, parameters)
        if cursor.execute.call_args is not None:
            roles.append(cursor.execute.call_args.args[0])
    assert roles == [
        f'SET LOCAL ROLE "{_READER_A}"',
        f'SET LOCAL ROLE "{_WRITER_A}"',
    ]


async def test_a_sort_check_reads_the_table_under_the_tenant_roles(monkeypatch):
    """The lock runs as the tenant writer and the gid lookup as its reader."""
    from app.core.db.tenant_session import current_tenant_var
    from app.modules.catalog.features.service import lock_if_feature_ids_unique

    executed: list[tuple[str, dict]] = []

    class _Session:
        def begin_nested(self):
            return contextlib.nullcontext()

        async def execute(self, statement, parameters=None):
            executed.append((str(statement), parameters or {}))
            return SimpleNamespace(scalar_one_or_none=lambda: True)

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    token = current_tenant_var.set(_TENANT_A)
    try:
        assert await lock_if_feature_ids_unique(_Session(), "roads") is True
    finally:
        current_tenant_var.reset(token)

    roles = []
    for statement, parameters in executed:
        cursor, _context = _bind(monkeypatch, statement, parameters)
        roles += [call.args[0] for call in cursor.execute.call_args_list]
    assert roles == [
        f'SET LOCAL ROLE "{_WRITER_A}"',
        f'SET LOCAL ROLE "{_READER_A}"',
    ]


def test_bound_schema_parameter_triggers_reader_binding(monkeypatch):
    cursor, _context = _bind(
        monkeypatch,
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = %(schema)s",
        {"schema": _SCHEMA_A},
    )
    cursor.execute.assert_called_once_with(f'SET LOCAL ROLE "{_READER_A}"')


def test_catalog_payload_tenant_shaped_string_does_not_trigger_binding(monkeypatch):
    from app.core.db.tenant_session import (
        _before_tenant_cursor_execute,
        current_tenant_var,
    )

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    cursor = MagicMock()
    token = current_tenant_var.set(_TENANT_A)
    try:
        _before_tenant_cursor_execute(
            object(),
            cursor,
            "UPDATE catalog.records SET properties = %(payload)s",
            {"payload": {"note": f"migration from {_SCHEMA_B}"}},
            SimpleNamespace(),
            False,
        )
    finally:
        current_tenant_var.reset(token)
    cursor.execute.assert_not_called()


@pytest.mark.parametrize(
    "statement",
    [
        f'SELECT \'UPDATE {_SCHEMA_B}.roads\' FROM "{_SCHEMA_A}"."roads"',
        f'-- UPDATE "{_SCHEMA_B}"."roads"\nSELECT * FROM "{_SCHEMA_A}"."roads"',
        f'/* UPDATE "{_SCHEMA_B}"."roads" */ SELECT * FROM "{_SCHEMA_A}"."roads"',
        f'SELECT \'FOR UPDATE\' FROM "{_SCHEMA_A}"."roads" -- FOR SHARE',
    ],
)
def test_update_in_literal_or_comment_remains_reader_only(monkeypatch, statement):
    cursor, _context = _bind(monkeypatch, statement)
    cursor.execute.assert_called_once_with(f'SET LOCAL ROLE "{_READER_A}"')


def test_legacy_shared_data_schema_is_rejected_in_multi_tenant(monkeypatch):
    from app.core.db.tenant_session import (
        _before_tenant_cursor_execute,
        current_tenant_var,
    )

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    cursor = MagicMock()
    token = current_tenant_var.set(_TENANT_A)
    try:
        with pytest.raises(RuntimeError, match="shared data schema is forbidden"):
            _before_tenant_cursor_execute(
                object(),
                cursor,
                'SELECT * FROM "data"."roads"',
                (),
                SimpleNamespace(),
                False,
            )
    finally:
        current_tenant_var.reset(token)
    cursor.execute.assert_not_called()


def test_cross_tenant_schema_is_rejected_before_execution(monkeypatch):
    from app.core.db.tenant_session import (
        _before_tenant_cursor_execute,
        current_tenant_var,
    )

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    cursor = MagicMock()
    token = current_tenant_var.set(_TENANT_A)
    try:
        with pytest.raises(RuntimeError, match="outside the active tenant"):
            _before_tenant_cursor_execute(
                object(),
                cursor,
                f'SELECT * FROM "{_SCHEMA_B}"."roads"',
                (),
                SimpleNamespace(),
                False,
            )
    finally:
        current_tenant_var.reset(token)
    cursor.execute.assert_not_called()


def test_unscoped_tenant_schema_is_rejected(monkeypatch):
    from app.core.db.tenant_session import _before_tenant_cursor_execute

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    cursor = MagicMock()
    with pytest.raises(RuntimeError, match="active tenant context"):
        _before_tenant_cursor_execute(
            object(),
            cursor,
            f'SELECT * FROM "{_SCHEMA_A}"."roads"',
            (),
            SimpleNamespace(),
            False,
        )
    cursor.execute.assert_not_called()


def test_single_tenant_statement_binder_is_hard_noop(monkeypatch):
    from app.core.db.tenant_session import _before_tenant_cursor_execute

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: False)
    cursor = MagicMock()
    _before_tenant_cursor_execute(
        object(),
        cursor,
        f'UPDATE "{_SCHEMA_A}"."roads" SET gid = 2',
        (),
        SimpleNamespace(),
        False,
    )
    cursor.execute.assert_not_called()


def test_ogr_role_envs_are_tenant_scoped_and_preserve_options(monkeypatch):
    from app.core.db.tenant_session import current_tenant_var
    from app.processing.ingest.ogr import (
        _tenant_reader_subprocess_env,
        _tenant_writer_subprocess_env,
    )

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    token = current_tenant_var.set(_TENANT_A)
    try:
        reader_env = _tenant_reader_subprocess_env(
            _SCHEMA_A, base_env={"PGOPTIONS": "-c statement_timeout=1000"}
        )
        writer_env = _tenant_writer_subprocess_env(_SCHEMA_A, base_env={})
    finally:
        current_tenant_var.reset(token)

    assert reader_env == {"PGOPTIONS": f"-c statement_timeout=1000 -c role={_READER_A}"}
    assert writer_env == {"PGOPTIONS": f"-c role={_WRITER_A}"}


def test_ogr_writer_rejects_cross_tenant_schema(monkeypatch):
    from app.core.db.tenant_session import current_tenant_var
    from app.processing.ingest.ogr import _tenant_writer_subprocess_env

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    token = current_tenant_var.set(_TENANT_A)
    try:
        with pytest.raises(RuntimeError, match="does not match"):
            _tenant_writer_subprocess_env(_SCHEMA_B, base_env={})
    finally:
        current_tenant_var.reset(token)


def test_writer_role_name_rejects_invalid_tenant(monkeypatch):
    from app.core.db.tenant_schema import tenant_writer_role

    monkeypatch.setattr("app.core.tenancy.is_multi_tenant", lambda: True)
    assert tenant_writer_role(_TENANT_B).endswith(
        "00000000_0000_0000_0000_000000000002"
    )
    with pytest.raises(ValueError, match="invalid tenant_id"):
        tenant_writer_role("tenant-b; SET ROLE postgres")
