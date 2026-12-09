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

With ``--as-upload <dataset_id>`` it checks one dataset instead: an upload
whose live data was restored from a version kept before 1.27, which the
upgrade recorded with no source, so GeoLens took its table for a registered
one. It prints what it would change and changes nothing unless ``--apply`` is
given; see ``bind_as_upload``. Exits 0 when the dataset can be or was bound,
or already was, and 1 when it is refused, with the reason, or held by another
change.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid


async def _run(as_upload: uuid.UUID | None = None, apply: bool = False) -> int:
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
        AS_UPLOAD_SETTLED,
        bind_as_upload,
        exit_status,
        repair_restored_bindings,
    )

    try:
        await bootstrap(app=None)
        assert_enterprise_ports_resolved()
    except RuntimeError as exc:
        print(f"Startup check failed: {exc}", file=sys.stderr)
        return 2
    schema = tenant_data_schema(None)
    async with db_module.async_session() as db:
        if as_upload is not None:
            result = await bind_as_upload(db, as_upload, schema=schema, apply=apply)
            print(result.message)
            return 0 if result.outcome in AS_UPLOAD_SETTLED else 1
        report = await repair_restored_bindings(db, schema=schema)
    print(report.format())
    return exit_status(report)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Bind as registered every registered table that a restore before "
            "1.36 left bound as an upload."
        )
    )
    parser.add_argument(
        "--as-upload",
        type=uuid.UUID,
        metavar="DATASET_ID",
        help=(
            "Instead, treat this dataset's live data, restored from a version "
            "kept before 1.27, as its upload. Prints what would change."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="With --as-upload, make the change.",
    )
    args = parser.parse_args(argv)
    if args.apply and args.as_upload is None:
        parser.error("--apply goes with --as-upload")
    return asyncio.run(_run(args.as_upload, args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
