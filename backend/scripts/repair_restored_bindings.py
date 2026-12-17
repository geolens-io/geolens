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
one. ``--as-service <dataset_id>`` does the same for a service copy, whose
recorded service must match its format. Each prints what it would change and
changes nothing unless ``--apply`` is given; see ``bind_as_upload`` and
``bind_as_service``. Exits 0 when the dataset can be or was bound, or already
was, and 1 when it is refused, with the reason, or held by another change.

With ``--kept-versions`` it checks every kept version the 1.27 upgrade
recorded with no source and stamps the format the dataset's creation recorded
on each it can show, so a delete drops its table; see
``stamp_migrated_kept_versions``. It prints what it would stamp and what it
leaves, by reason, and changes nothing unless ``--apply`` is given. Exits 1
when another change held a dataset or changed its kept version during the
run, or when a stamp raised.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid


async def _run(
    as_upload: uuid.UUID | None = None,
    apply: bool = False,
    as_service: uuid.UUID | None = None,
    kept_versions: bool = False,
) -> int:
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
        BIND_SETTLED,
        bind_as_service,
        bind_as_upload,
        exit_status,
        repair_restored_bindings,
        stamp_migrated_kept_versions,
    )

    try:
        await bootstrap(app=None)
        assert_enterprise_ports_resolved()
    except RuntimeError as exc:
        print(f"Startup check failed: {exc}", file=sys.stderr)
        return 2
    schema = tenant_data_schema(None)
    async with db_module.async_session() as db:
        if as_upload is not None or as_service is not None:
            if as_upload is not None:
                result = await bind_as_upload(db, as_upload, schema=schema, apply=apply)
            else:
                result = await bind_as_service(
                    db, as_service, schema=schema, apply=apply
                )
            print(result.message)
            return 0 if result.outcome in BIND_SETTLED else 1
        if kept_versions:
            report = await stamp_migrated_kept_versions(db, schema=schema, apply=apply)
        else:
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
    chosen = parser.add_mutually_exclusive_group()
    chosen.add_argument(
        "--as-upload",
        type=uuid.UUID,
        metavar="DATASET_ID",
        help=(
            "Instead, treat this dataset's live data, restored from a version "
            "kept before 1.27, as its upload. Prints what would change."
        ),
    )
    chosen.add_argument(
        "--as-service",
        type=uuid.UUID,
        metavar="DATASET_ID",
        help=(
            "Instead, treat this dataset's live data, restored from a version "
            "kept before 1.27, as a copy of the service it records. Prints "
            "what would change."
        ),
    )
    chosen.add_argument(
        "--kept-versions",
        action="store_true",
        help=(
            "Instead, record the format of each kept version 1 the 1.27 "
            "upgrade recorded with none, where the dataset's creation "
            "recorded it. Prints what would change."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="With --as-upload, --as-service or --kept-versions, make the change.",
    )
    args = parser.parse_args(argv)
    if args.apply and not (args.as_upload or args.as_service or args.kept_versions):
        parser.error("--apply goes with --as-upload, --as-service or --kept-versions")
    return asyncio.run(
        _run(args.as_upload, args.apply, args.as_service, args.kept_versions)
    )


if __name__ == "__main__":
    raise SystemExit(main())
