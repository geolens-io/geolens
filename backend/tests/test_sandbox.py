"""Tests for SQL sandbox validation, RBAC table allowlist, and execution safety.

Covers:
- SQL validation (unit tests)
- READ ONLY transaction enforcement (integration)
- Row limit truncation (integration)
- RBAC table access (unit + integration)
- Error sanitization and timeout handling (unit + integration)
"""

from __future__ import annotations

import contextlib
import uuid

import pytest
import structlog.testing
from sqlalchemy import select, text

from app.modules.auth.models import User
from app.platform.sandbox import validate_and_execute
from app.platform.sandbox.executor import execute_safe
from app.platform.sandbox.schemas import SandboxError, SandboxResult, ValidatedQuery
from app.platform.sandbox.validator import (
    build_table_allowlist,
    check_table_access,
    validate_sql,
)

from tests.factories import create_dataset, create_raster_dataset


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_user(session, username: str) -> User:
    """Look up a user by username."""
    result = await session.execute(select(User).where(User.username == username))
    return result.scalar_one()


@pytest.fixture
async def tiles3d_table(test_db_session):
    """Commit a tiles3d dataset, yield its table name, and delete it afterwards."""
    admin = await _get_user(test_db_session, "admin")
    table_name = f"tiles3d_{uuid.uuid4().hex[:8]}"
    dataset = await create_dataset(
        test_db_session,
        created_by=admin.id,
        table_name=table_name,
        record_type="tiles3d_dataset",
        source_format="3dtiles",
        geometry_type=None,
        feature_count=None,
    )
    record_id = dataset.record_id
    yield table_name
    # A committed tiles3d row blocks every later downgrade past 0065 in this
    # worker's database (see tests/alembic_helpers.py).
    await test_db_session.rollback()
    await test_db_session.execute(
        text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
    )
    await test_db_session.commit()


# ---------------------------------------------------------------------------
# SQL validation (unit tests, no DB needed)
# ---------------------------------------------------------------------------


class TestValidateSelectOnly:
    """Only SELECT statements should be accepted."""

    def test_valid_select(self):
        result = validate_sql("SELECT * FROM data.cities")
        assert isinstance(result, ValidatedQuery)
        assert ("data", "cities") in result.tables

    def test_reject_insert(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("INSERT INTO data.cities (name) VALUES ('test')")
        assert exc_info.value.category == "invalid_query"

    def test_reject_update(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("UPDATE data.cities SET name = 'test' WHERE id = 1")
        assert exc_info.value.category == "invalid_query"

    def test_reject_delete(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("DELETE FROM data.cities WHERE id = 1")
        assert exc_info.value.category == "invalid_query"

    def test_reject_drop_table(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("DROP TABLE data.cities")
        assert exc_info.value.category == "invalid_query"

    def test_reject_create_table(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("CREATE TABLE data.evil (id int)")
        assert exc_info.value.category == "invalid_query"


class TestValidateSetOperations:
    """UNION, INTERSECT, EXCEPT are valid read queries."""

    def test_union_all(self):
        result = validate_sql(
            "SELECT name FROM data.cities UNION ALL SELECT name FROM data.countries"
        )
        assert isinstance(result, ValidatedQuery)
        assert ("data", "cities") in result.tables
        assert ("data", "countries") in result.tables

    def test_intersect(self):
        result = validate_sql(
            "SELECT name FROM data.cities INTERSECT SELECT name FROM data.countries"
        )
        assert isinstance(result, ValidatedQuery)

    def test_except(self):
        result = validate_sql(
            "SELECT name FROM data.cities EXCEPT SELECT name FROM data.countries"
        )
        assert isinstance(result, ValidatedQuery)


class TestRejectSelectInto:
    """SELECT INTO creates a table and must be rejected."""

    def test_select_into(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("SELECT * INTO new_table FROM data.cities")
        assert exc_info.value.category == "invalid_query"


class TestRejectNestedMutation:
    """The SELECT-only check inspects the root node, so a write
    statement nested inside a CTE or a scalar subquery used to validate. Only
    SET TRANSACTION READ ONLY in execute_safe stopped it from running, which
    made a one-line change to how that transaction opens the difference
    between defense-in-depth and arbitrary writes."""

    @pytest.mark.parametrize(
        "sql",
        [
            # The reported payload.
            "WITH x AS (INSERT INTO data.foo (a) VALUES (1) RETURNING a) "
            "SELECT a FROM x",
            "WITH x AS (UPDATE data.foo SET a = 1 RETURNING a) SELECT a FROM x",
            "WITH x AS (DELETE FROM data.foo RETURNING a) SELECT a FROM x",
            "WITH x AS (MERGE INTO data.foo t USING data.bar s ON t.a = s.a "
            "WHEN MATCHED THEN UPDATE SET a = s.a RETURNING t.a) SELECT a FROM x",
            # DDL nests the same way, and the validator docstring already
            # promises to reject CREATE and DROP.
            "WITH x AS (CREATE TABLE data.evil AS SELECT 1) SELECT 1",
            "WITH x AS (CREATE VIEW data.v AS SELECT 1) SELECT 1",
            "WITH x AS (DROP TABLE data.foo) SELECT 1",
            # Two levels deep: a CTE inside a CTE.
            "WITH outer_cte AS ("
            "WITH inner_cte AS (INSERT INTO data.foo (a) VALUES (1) RETURNING a) "
            "SELECT a FROM inner_cte) SELECT a FROM outer_cte",
            # Not a CTE at all: a scalar subquery in the WHERE clause.
            "SELECT * FROM data.t WHERE id = ("
            "WITH y AS (DELETE FROM data.u RETURNING id) SELECT id FROM y)",
        ],
    )
    def test_rejects_nested_write(self, sql):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql(sql)
        # The sandbox's own refusal, not a database error.
        assert exc_info.value.category == "invalid_query"
        assert exc_info.value.user_message == "Only SELECT queries are allowed"

    def test_allows_ordinary_read_only_cte(self):
        """The guard must not cost the read-only CTEs the generator emits."""
        result = validate_sql(
            "WITH big AS (SELECT name, pop FROM data.cities WHERE pop > 500000) "
            "SELECT COUNT(*) FROM big"
        )
        assert isinstance(result, ValidatedQuery)
        assert result.cte_names == {"big"}

    def test_allows_nested_read_only_ctes(self):
        result = validate_sql(
            "WITH outer_cte AS ("
            "WITH inner_cte AS (SELECT a FROM data.foo) SELECT a FROM inner_cte"
            ") SELECT a FROM outer_cte"
        )
        assert result.cte_names == {"outer_cte", "inner_cte"}


class TestRejectMultiStatement:
    """Multiple statements in one SQL string must be rejected."""

    def test_two_selects(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("SELECT 1; SELECT 2")
        assert exc_info.value.category == "invalid_query"

    def test_select_then_drop(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("SELECT 1; DROP TABLE data.cities")
        assert exc_info.value.category == "invalid_query"


class TestValidateParseError:
    """Malformed SQL should be rejected."""

    def test_garbage_sql(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("NOT VALID SQL AT ALL %%% !!!")
        assert exc_info.value.category == "invalid_query"

    def test_empty_string(self):
        with pytest.raises(SandboxError) as exc_info:
            validate_sql("")
        assert exc_info.value.category == "invalid_query"

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT a FROM data.cities WHERE a = 'unterminated",
            'SELECT a FROM data.cities WHERE a = "unterminated',
            "SELECT a FROM data.cities /* unterminated",
            "SELECT a FROM data.cities WHERE a = $$unterminated",
        ],
    )
    def test_unterminated_literal_is_invalid_query(self, sql):
        """sqlglot raises TokenError, a SIBLING of ParseError.

        Before the fix these four escaped validate_sql entirely, landed in the
        sandbox boundary's broad catch as category ``query_failed`` and came
        back from POST /api/query/ as HTTP 500 instead of 422.
        """
        with pytest.raises(SandboxError) as exc_info:
            validate_sql(sql)
        assert exc_info.value.category == "invalid_query"


class TestTableExtraction:
    """Tables should be extracted from simple and complex queries."""

    def test_simple_select(self):
        result = validate_sql("SELECT * FROM data.cities")
        assert result.tables == {("data", "cities")}

    def test_join(self):
        result = validate_sql(
            "SELECT c.name, co.name FROM data.cities c "
            "JOIN data.countries co ON c.country_id = co.id"
        )
        assert ("data", "cities") in result.tables
        assert ("data", "countries") in result.tables

    def test_subquery(self):
        result = validate_sql(
            "SELECT * FROM data.cities WHERE country_id IN "
            "(SELECT id FROM data.countries WHERE pop > 1000000)"
        )
        assert ("data", "cities") in result.tables
        assert ("data", "countries") in result.tables

    def test_multiple_joins(self):
        result = validate_sql(
            "SELECT a.name, b.name, c.name "
            "FROM data.cities a "
            "JOIN data.countries b ON a.country_id = b.id "
            "JOIN data.regions c ON b.region_id = c.id"
        )
        assert ("data", "cities") in result.tables
        assert ("data", "countries") in result.tables
        assert ("data", "regions") in result.tables


class TestCteAliasNotRejected:
    """CTE aliases should not be treated as unauthorized tables."""

    def test_cte_alias_excluded(self):
        result = validate_sql(
            "WITH summary AS (SELECT * FROM data.cities) SELECT * FROM summary"
        )
        assert "summary" in result.cte_names
        # summary appears as a table reference but is a CTE
        assert ("data", "cities") in result.tables

    def test_cte_check_table_access_passes(self):
        """CTE alias in references should not trigger access denial."""
        result = validate_sql(
            "WITH summary AS (SELECT * FROM data.cities) SELECT * FROM summary"
        )
        # This should NOT raise -- summary is a CTE, cities is allowed
        check_table_access(result.tables, {"cities"}, result.cte_names)

    def test_multiple_ctes(self):
        result = validate_sql(
            "WITH a AS (SELECT * FROM data.cities), "
            "b AS (SELECT * FROM data.countries) "
            "SELECT * FROM a JOIN b ON a.id = b.id"
        )
        assert "a" in result.cte_names
        assert "b" in result.cte_names


# ---------------------------------------------------------------------------
# check_table_access (unit tests, no DB needed)
# ---------------------------------------------------------------------------


class TestCheckTableAccessAllowed:
    """Tables in the allowlist should pass."""

    def test_single_allowed_table(self):
        # Should not raise
        check_table_access(
            {("data", "cities")},
            {"cities", "countries"},
            set(),
        )

    def test_multiple_allowed_tables(self):
        check_table_access(
            {("data", "cities"), ("data", "countries")},
            {"cities", "countries"},
            set(),
        )


class TestCheckTableAccessDenied:
    """Tables not in allowlist should be rejected."""

    def test_table_not_in_allowlist(self):
        with pytest.raises(SandboxError) as exc_info:
            check_table_access(
                {("data", "secret_table")},
                {"cities", "countries"},
                set(),
            )
        assert exc_info.value.category == "table_not_accessible"

    def test_one_allowed_one_denied(self):
        with pytest.raises(SandboxError) as exc_info:
            check_table_access(
                {("data", "cities"), ("data", "secret_table")},
                {"cities"},
                set(),
            )
        assert exc_info.value.category == "table_not_accessible"


class TestCheckTableAccessNonDataSchema:
    """References to schemas other than 'data' should be rejected."""

    def test_pg_catalog_schema(self):
        with pytest.raises(SandboxError) as exc_info:
            check_table_access(
                {("pg_catalog", "pg_tables")},
                {"cities"},
                set(),
            )
        assert exc_info.value.category == "table_not_accessible"

    def test_public_schema(self):
        with pytest.raises(SandboxError) as exc_info:
            check_table_access(
                {("public", "users")},
                {"cities"},
                set(),
            )
        assert exc_info.value.category == "table_not_accessible"

    def test_information_schema(self):
        with pytest.raises(SandboxError) as exc_info:
            check_table_access(
                {("information_schema", "tables")},
                {"cities"},
                set(),
            )
        assert exc_info.value.category == "table_not_accessible"


# ---------------------------------------------------------------------------
# build_table_allowlist (integration test, needs DB)
# ---------------------------------------------------------------------------


class TestBuildTableAllowlist:
    """Integration test: allowlist built from RBAC-visible datasets."""

    async def test_admin_sees_all_datasets(self, client, test_db_session):
        """Admin user should see all datasets in the allowlist."""
        session = test_db_session
        admin = await _get_user(session, "admin")
        tbl = f"sandbox_admin_{uuid.uuid4().hex[:8]}"
        await create_dataset(session, created_by=admin.id, table_name=tbl)

        allowlist = await build_table_allowlist(session, admin)
        assert tbl in allowlist

    async def test_private_dataset_hidden_from_others(self, client, test_db_session):
        """A private dataset should only appear in the owner's allowlist."""
        session = test_db_session
        admin = await _get_user(session, "admin")
        tbl = f"sandbox_priv_{uuid.uuid4().hex[:8]}"
        await create_dataset(
            session, created_by=admin.id, table_name=tbl, visibility="private"
        )

        # Admin (owner) should see it
        allowlist_admin = await build_table_allowlist(session, admin)
        assert tbl in allowlist_admin

        # Anonymous should NOT see it
        allowlist_anon = await build_table_allowlist(session, None)
        assert tbl not in allowlist_anon

    async def test_public_dataset_visible_to_anonymous(self, client, test_db_session):
        """Public datasets should appear in anonymous allowlist."""
        session = test_db_session
        admin = await _get_user(session, "admin")
        tbl = f"sandbox_pub_{uuid.uuid4().hex[:8]}"
        await create_dataset(
            session, created_by=admin.id, table_name=tbl, visibility="public"
        )

        allowlist = await build_table_allowlist(session, None)
        assert tbl in allowlist

    async def test_tiles3d_dataset_excluded(
        self, client, test_db_session, tiles3d_table
    ):
        """A tileset's table_name names no data.<table>, so it's kept out."""
        session = test_db_session
        admin = await _get_user(session, "admin")

        allowlist = await build_table_allowlist(session, admin, queryable_only=True)
        assert tiles3d_table not in allowlist

    async def test_raster_dataset_excluded(self, client, test_db_session):
        """A raster's table_name also names no data.<table>."""
        session = test_db_session
        admin = await _get_user(session, "admin")
        tbl = f"sandbox_raster_{uuid.uuid4().hex[:8]}"
        await create_raster_dataset(session, created_by=admin.id, table_name=tbl)

        allowlist = await build_table_allowlist(session, admin, queryable_only=True)
        assert tbl not in allowlist

    async def test_tiles3d_and_raster_visible_when_not_restricted_to_queryable(
        self, client, test_db_session, tiles3d_table
    ):
        """Without queryable_only, the visibility list still includes them (map chat)."""
        session = test_db_session
        admin = await _get_user(session, "admin")
        raster_tbl = f"sandbox_raster_{uuid.uuid4().hex[:8]}"
        await create_raster_dataset(session, created_by=admin.id, table_name=raster_tbl)

        allowlist = await build_table_allowlist(session, admin)
        assert tiles3d_table in allowlist
        assert raster_tbl in allowlist


# ---------------------------------------------------------------------------
# READ ONLY transaction enforcement (integration, needs DB)
# ---------------------------------------------------------------------------


class TestReadOnlyTransaction:
    """INSERT/UPDATE/DELETE should be blocked at the DB level by READ ONLY."""

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_read_only_blocks_insert(self, client, test_db_session, as_written):
        """Direct INSERT via execute_safe should fail due to READ ONLY transaction."""
        session = test_db_session
        with pytest.raises(SandboxError) as exc_info:
            await execute_safe(
                session,
                "INSERT INTO information_schema.tables VALUES ('x')",
                as_written=as_written,
            )
        # Inside the row-cap wrapper this is a syntax error, the caller's own.
        assert exc_info.value.category == (
            "invalid_query" if as_written else "query_failed"
        )

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_read_only_blocks_create_table(
        self, client, test_db_session, as_written
    ):
        """CREATE TABLE via raw SQL in execute_safe should fail."""
        session = test_db_session
        with pytest.raises(SandboxError) as exc_info:
            await execute_safe(
                session, "CREATE TABLE public.evil (id int)", as_written=as_written
            )
        assert exc_info.value.category == (
            "invalid_query" if as_written else "query_failed"
        )

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_query_runs_in_a_read_only_transaction(
        self, client, test_db_session, as_written
    ):
        """The reader role's missing grants also refuse writes, so the
        transaction mode is read directly."""
        result = await execute_safe(
            test_db_session,
            "SELECT current_setting('transaction_read_only') AS mode",
            as_written=as_written,
        )
        assert result.rows == [["on"]]

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_valid_select_succeeds(self, client, test_db_session, as_written):
        """A simple SELECT should succeed in a READ ONLY transaction."""
        session = test_db_session
        result = await execute_safe(session, "SELECT 1 AS n", as_written=as_written)
        assert isinstance(result, SandboxResult)
        assert result.columns == ["n"]
        assert result.rows == [[1]]
        assert result.row_count == 1
        assert result.truncated is False

    async def test_trailing_line_comment_does_not_break_the_limit_wrapper(
        self, client, test_db_session
    ):
        """A query ending in ``--`` used to comment out the wrapper.

        ``execute_safe`` splices validated SQL into
        ``SELECT * FROM (<sql>) AS _q LIMIT n``. With the tail on the same
        line, ``--`` swallowed ``) AS _q LIMIT 1001`` and PostgreSQL answered
        "syntax error at end of input", which the executor mapped to a bare
        HTTP 500 "Query failed" for a fully authorized query.
        """
        session = test_db_session
        result = await execute_safe(session, "SELECT 1 AS a --x")
        assert result.columns == ["a"]
        assert result.rows == [[1]]
        assert result.truncated is False

    @pytest.mark.parametrize("suffix", [";", ";;", " ; ;"])
    async def test_validated_terminator_run_survives_the_limit_wrapper(
        self, client, test_db_session, suffix
    ):
        """A terminator inside the wrapper's parentheses is a syntax
        error, so the validator strips the whole run. The raw statement is the
        control."""
        from app.platform.sandbox.validator import validate_sql

        session = test_db_session
        raw = f"SELECT 1 AS a{suffix}"
        with pytest.raises(SandboxError) as exc_info:
            await execute_safe(session, raw)
        assert exc_info.value.category == "query_failed"

        result = await execute_safe(session, validate_sql(raw).sql)
        assert result.rows == [[1]]


# ---------------------------------------------------------------------------
# Row limit truncation (integration, needs DB)
# ---------------------------------------------------------------------------


class TestRowLimitTruncation:
    """Queries returning many rows should be truncated at the limit."""

    async def test_truncated_when_over_limit(self, client, test_db_session):
        """Query returning >1000 rows returns exactly 1000 with truncated=True."""
        session = test_db_session
        result = await execute_safe(
            session,
            "SELECT * FROM generate_series(1, 1100) AS t(n)",
        )
        assert result.row_count == 1000
        assert result.truncated is True
        assert len(result.rows) == 1000

    async def test_not_truncated_when_under_limit(self, client, test_db_session):
        """Query returning <1000 rows returns all with truncated=False."""
        session = test_db_session
        result = await execute_safe(
            session,
            "SELECT * FROM generate_series(1, 10) AS t(n)",
        )
        assert result.row_count == 10
        assert result.truncated is False
        assert len(result.rows) == 10

    async def test_exact_limit_not_truncated(self, client, test_db_session):
        """Query returning exactly 1000 rows should NOT be truncated."""
        session = test_db_session
        result = await execute_safe(
            session,
            "SELECT * FROM generate_series(1, 1000) AS t(n)",
        )
        assert result.row_count == 1000
        assert result.truncated is False

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_custom_row_limit(self, client, test_db_session, as_written):
        """Custom row_limit parameter should be honored."""
        session = test_db_session
        result = await execute_safe(
            session,
            "SELECT * FROM generate_series(1, 20) AS t(n)",
            row_limit=5,
            as_written=as_written,
        )
        assert result.row_count == 5
        assert result.truncated is True


# ---------------------------------------------------------------------------
# Error sanitization and timeout handling (unit + integration)
# ---------------------------------------------------------------------------


class TestErrorSanitization:
    """DB errors should return generic user-facing messages."""

    async def test_db_error_returns_generic_message(self, client, test_db_session):
        """An invalid SQL reaching execute_safe should produce a generic error."""
        session = test_db_session
        with pytest.raises(SandboxError) as exc_info:
            await execute_safe(session, "SELECT * FROM nonexistent_table_xyz")
        assert exc_info.value.category == "query_failed"
        assert exc_info.value.user_message == "Query failed"
        # Should NOT contain internal DB details
        assert "nonexistent_table_xyz" not in exc_info.value.user_message

    async def test_error_logged_with_details(self, client, test_db_session):
        """Full error details are logged at WARNING level."""
        session = test_db_session
        with structlog.testing.capture_logs() as captured:
            with pytest.raises(SandboxError):
                await execute_safe(session, "SELECT * FROM nonexistent_table_xyz")
        records = [r for r in captured if r["event"] == "sandbox.execution_error"]
        assert records
        assert records[0]["log_level"] == "warning"
        assert "nonexistent_table_xyz" in records[0]["error"]


class TestTimeoutHandling:
    """Queries exceeding the timeout should be killed and reported."""

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_timeout_with_pg_sleep(self, client, test_db_session, as_written):
        """pg_sleep exceeding timeout should raise query_timeout error."""
        session = test_db_session
        with pytest.raises(SandboxError) as exc_info:
            # Use a very short timeout (100ms) with a 2-second sleep
            await execute_safe(
                session,
                "SELECT pg_sleep(2)",
                timeout_ms=100,
                as_written=as_written,
            )
        assert exc_info.value.category == "query_timeout"
        assert exc_info.value.user_message == "Query timed out"

    async def test_fast_query_no_timeout(self, client, test_db_session):
        """A fast query should complete without timeout."""
        session = test_db_session
        result = await execute_safe(
            session,
            "SELECT 1 AS ok",
            timeout_ms=5000,
        )
        assert result.row_count == 1


@contextlib.contextmanager
def _record_statements():
    """Capture every statement issued on the sandbox execution engine.

    execute_safe takes its own connection from the engine pool rather than the
    caller's session, so a session-level hook would see nothing.
    """
    import app.core.db as db_module
    from sqlalchemy import event

    statements: list[str] = []

    def _on_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _on_execute)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _on_execute)


def _stub_execute_safe(captured: dict[str, object]):
    """Return an execute_safe stand-in that records the kwargs it was given."""

    async def _fake(db, sql, **kwargs):
        captured.update(kwargs)
        captured["sql"] = sql
        return SandboxResult(rows=[], columns=[], row_count=0, truncated=False)

    return _fake


async def _stub_allowlist(db, user, **kwargs):
    return {"cities"}


class TestTimeoutThreading:
    """execute_safe has always taken timeout_ms, but the public
    wrapper did not expose it, so every caller silently got the 10 s default
    and none could ask for less."""

    async def test_explicit_timeout_reaches_statement_timeout(
        self, client, test_db_session
    ):
        with _record_statements() as statements:
            await execute_safe(test_db_session, "SELECT 1 AS ok", timeout_ms=250)
        assert "SET LOCAL statement_timeout = '250'" in statements

    async def test_default_timeout_reaches_statement_timeout(
        self, client, test_db_session
    ):
        from app.platform.sandbox.executor import DEFAULT_TIMEOUT_MS

        with _record_statements() as statements:
            await execute_safe(test_db_session, "SELECT 1 AS ok")
        assert f"SET LOCAL statement_timeout = '{DEFAULT_TIMEOUT_MS}'" in statements

    async def test_wrapper_threads_explicit_timeout(self, monkeypatch):
        """validate_and_execute must hand its timeout_ms to execute_safe."""
        captured: dict[str, object] = {}
        monkeypatch.setattr(
            "app.platform.sandbox.execute_safe", _stub_execute_safe(captured)
        )
        monkeypatch.setattr(
            "app.platform.sandbox.build_table_allowlist", _stub_allowlist
        )

        await validate_and_execute(
            "SELECT name FROM data.cities", None, None, timeout_ms=1500
        )
        assert captured["timeout_ms"] == 1500

    async def test_wrapper_defaults_to_executor_default(self, monkeypatch):
        """Omitting timeout_ms must keep every existing caller byte-identical."""
        from app.platform.sandbox.executor import DEFAULT_TIMEOUT_MS

        captured: dict[str, object] = {}
        monkeypatch.setattr(
            "app.platform.sandbox.execute_safe", _stub_execute_safe(captured)
        )
        monkeypatch.setattr(
            "app.platform.sandbox.build_table_allowlist", _stub_allowlist
        )

        await validate_and_execute("SELECT name FROM data.cities", None, None)
        assert captured["timeout_ms"] == DEFAULT_TIMEOUT_MS
        assert captured["row_limit"] == 1000
        assert captured["concurrency_key"] == "anonymous"


# ---------------------------------------------------------------------------
# validate_and_execute integration (end-to-end pipeline)
# ---------------------------------------------------------------------------


class TestValidateAndExecuteIntegration:
    """Full pipeline: validate -> RBAC -> execute."""

    async def test_tableless_select_rejected_before_execution(
        self, client, test_db_session
    ):
        """AI data queries must be anchored to an authorized dataset."""
        session = test_db_session
        admin = await _get_user(session, "admin")
        with pytest.raises(SandboxError) as exc_info:
            await validate_and_execute("SELECT 1", session, admin)
        assert exc_info.value.category == "invalid_query"

    @pytest.mark.parametrize("as_written", [False, True])
    async def test_per_user_query_lock_is_cross_connection(
        self, client, test_db_session, as_written
    ):
        """A held user lock prevents a second pool connection from running."""
        import app.core.db as db_module

        key = f"geolens:ai-sql:{uuid.uuid4()}"
        async with db_module.engine.connect() as blocker:
            async with blocker.begin():
                await blocker.execute(
                    text(
                        "SELECT pg_advisory_xact_lock("
                        "hashtextextended(:concurrency_key, 0))"
                    ),
                    {"concurrency_key": key},
                )
                with pytest.raises(SandboxError) as exc_info:
                    await execute_safe(
                        test_db_session,
                        "SELECT 1",
                        concurrency_key=key.removeprefix("geolens:ai-sql:"),
                        as_written=as_written,
                    )
        assert exc_info.value.category == "query_busy"

    async def test_invalid_sql_rejected(self, client, test_db_session):
        """Invalid SQL should be rejected at the validation phase."""
        session = test_db_session
        admin = await _get_user(session, "admin")

        with pytest.raises(SandboxError) as exc_info:
            await validate_and_execute("DROP TABLE data.cities", session, admin)
        assert exc_info.value.category == "invalid_query"

    async def test_inaccessible_table_rejected(self, client, test_db_session):
        """Query against a non-existent table should be denied by RBAC."""
        session = test_db_session
        admin = await _get_user(session, "admin")

        with pytest.raises(SandboxError) as exc_info:
            await validate_and_execute(
                "SELECT * FROM data.totally_nonexistent_table",
                session,
                admin,
            )
        assert exc_info.value.category == "table_not_accessible"

    async def test_wrong_schema_rejected(self, client, test_db_session):
        """Query referencing pg_catalog should be denied."""
        session = test_db_session
        admin = await _get_user(session, "admin")

        with pytest.raises(SandboxError) as exc_info:
            await validate_and_execute(
                "SELECT * FROM pg_catalog.pg_tables",
                session,
                admin,
            )
        assert exc_info.value.category == "table_not_accessible"


class _DriverError(Exception):
    def __init__(self, code: str | None) -> None:
        super().__init__("driver error")
        self.sqlstate = code


class TestExecutionErrorClassification:
    """Only data-driven failures may map to a 4xx category. A database that
    could not serve the query is query_unavailable; other faults stay generic."""

    def test_data_and_internal_errors_classify_as_data_error(self):
        from sqlalchemy.exc import DataError, InternalError

        from app.platform.sandbox.executor import _handle_execution_error

        for exc_cls in (DataError, InternalError):
            exc = exc_cls("SELECT 1", None, Exception("GEOSIntersection error"))
            with pytest.raises(SandboxError) as exc_info:
                _handle_execution_error(exc, "SELECT 1")
            assert exc_info.value.category == "query_data_error"

    @pytest.mark.parametrize("code", ["53100", "53200", "08006", None])
    def test_operational_errors_are_unavailable(self, code):
        from sqlalchemy.exc import DBAPIError

        from app.platform.sandbox.executor import _handle_execution_error

        exc = DBAPIError("SELECT 1", None, _DriverError(code))
        with pytest.raises(SandboxError) as exc_info:
            _handle_execution_error(exc, "SELECT 1")
        assert exc_info.value.category == "query_unavailable"
        assert exc_info.value.headers == {"Retry-After": "2"}

    def test_a_refused_connection_is_unavailable(self):
        from app.platform.sandbox.executor import _handle_execution_error

        with pytest.raises(SandboxError) as exc_info:
            _handle_execution_error(ConnectionRefusedError(111, "refused"), "SELECT 1")
        assert exc_info.value.category == "query_unavailable"

    def test_other_database_errors_stay_generic(self):
        from sqlalchemy.exc import DBAPIError

        from app.platform.sandbox.executor import _handle_execution_error

        exc = DBAPIError("SELECT 1", None, _DriverError("42501"))
        with pytest.raises(SandboxError) as exc_info:
            _handle_execution_error(exc, "SELECT 1")
        assert exc_info.value.category == "query_failed"
        assert exc_info.value.headers is None
