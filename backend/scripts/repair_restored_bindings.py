#!/usr/bin/env python3
"""Bind as registered every registered table a restore before 1.36 left bound as an upload.

Usage, in a single-organization deployment:
    docker compose exec api /app/.venv/bin/python -m scripts.repair_restored_bindings

Behaviour:

- Repairs only a dataset whose version rows and restore audit entry show its
  live data was restored from a version recorded while it was registered; see
  ``app.processing.ingest.restored_bindings``. Anything else is left as it is
  and counted as skipped, by reason.
- Loads extensions and checks the required ports as the worker does, since a
  restore runs there. Exits 2 when that startup check fails, or in
  multi-tenant mode.
- Prints one summary line. Exits 1 when another change held a dataset or
  changed its binding during the run, which a rerun picks up, or when a
  dataset's repair raised, which is logged with its id and goes on to the rest.
"""

from __future__ import annotations

import argparse
import asyncio
import sys


async def _run() -> int:
    import app.core.db as db_module
    from app.core.db.tenant_schema import tenant_data_schema
    from app.core.tenancy import is_multi_tenant
    from app.platform.extensions.bootstrap import (
        assert_enterprise_ports_resolved,
        bootstrap,
    )

    if is_multi_tenant():
        print(
            "This command needs a tenant id in multi-tenant mode, which it "
            "does not support yet.",
            file=sys.stderr,
        )
        return 2

    # The mapper registry must be complete before a flush sorts the catalog
    # rows, as the worker ensures before its own bootstrap.
    import app.modules.audit.models  # noqa: F401
    import app.modules.auth.models  # noqa: F401
    import app.modules.catalog.collections.models  # noqa: F401
    import app.modules.catalog.datasets.domain.models  # noqa: F401
    import app.processing.embeddings.models  # noqa: F401
    from app.processing.ingest.restored_bindings import (
        exit_status,
        repair_restored_bindings,
    )

    try:
        await bootstrap(app=None)
        assert_enterprise_ports_resolved()
    except RuntimeError as exc:
        print(f"Startup check failed: {exc}", file=sys.stderr)
        return 2
    async with db_module.async_session() as db:
        report = await repair_restored_bindings(db, schema=tenant_data_schema(None))
    print(report.format())
    return exit_status(report)


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(
        description=(
            "Bind as registered every registered table that a restore before "
            "1.36 left bound as an upload."
        )
    ).parse_args(argv)
    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
