"""Policy checks look up the last other export on every file and range request."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.dialects import postgresql

from app.modules.workspace.models import WorkspaceExport
from app.modules.workspace.server import last_export
from app.platform.extensions import LastWorkspaceExport


@pytest.mark.anyio
@pytest.mark.xdist_group("workspace_export")
async def test_last_export_reads_the_previous_start_in_index_order(test_db_session):
    session = test_db_session
    await session.execute(
        text("""
            INSERT INTO catalog.workspace_exports (status, started_at)
            SELECT 'expired', now() - n * interval '1 hour'
            FROM generate_series(1, 4096) AS n
        """)
    )
    started = datetime(2099, 1, 1, tzinfo=timezone.utc)
    failed = started + timedelta(minutes=1)
    current = WorkspaceExport(status="ready", started_at=failed + timedelta(minutes=1))
    session.add_all(
        [
            WorkspaceExport(status="failed", started_at=started, failed_at=failed),
            current,
            WorkspaceExport(status="refused"),
        ]
    )
    await session.flush()
    await session.execute(text("ANALYZE catalog.workspace_exports"))

    with patch.object(session, "execute", wraps=session.execute) as execute:
        previous = await last_export(session, other_than=current.id)
    assert previous == LastWorkspaceExport(started_at=started, failed_at=failed)

    query = execute.await_args.args[0].compile(
        dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
    )
    plan = await session.scalar(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}"))
    scan = plan[0]["Plan"]["Plans"][0]
    assert scan.get("Index Name") == "ix_workspace_exports_started_at", plan
    assert scan["Actual Rows"] == 1
    assert scan["Rows Removed by Filter"] == 1
