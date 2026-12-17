"""One-off clear of stored map images whose key carries no dataset stamp.

Run once after upgrading, from ``backend/``, in a single-organization
deployment::

    python -m app.modules.catalog.maps.clear_unstamped_images [--dry-run]

An image stored before images were stamped doesn't record the datasets it
shows, so the read check can't withhold it once the map's layers change.
The command clears every such thumbnail and social card image and deletes
its stored object; the builder captures a stamped one the next time the map
is opened. A stamped image is never touched, so running it again changes
nothing.

Maps are read in batches by id. Each map with an unstamped image is cleared
in a transaction of its own under the lock image uploads take, and its keys
are read again under that lock, so an upload that stamped the image after
the batch was read is kept. A map another change holds is skipped and
named, and the command then exits with status 1; run it again to clear
it. With ``--dry-run`` it counts what it would clear and writes nothing.

Object deletes are best effort: an image counts as cleared once its row is,
and the periodic map image sweep reclaims an object whose delete failed.
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass, field

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.maps.models import Map
from app.modules.catalog.maps.service import (
    clear_map_images,
    discard_map_asset_objects,
    lock_map_for_asset_write,
)
from app.modules.catalog.maps.sharing import captured_fingerprint
from app.modules.catalog.write_recheck import system_write
from app.platform.catalog_locks import CatalogLockConflict
from app.platform.extensions import load_extensions
from app.platform.storage.provider import init_storage

_BATCH_SIZE = 500
_IMAGES = ("thumbnail_uri", "og_image_uri")


@dataclass
class SweepReport:
    """What one run of the sweep did."""

    dry_run: bool = False
    maps_checked: int = 0
    images_cleared: int = 0
    skipped: list[uuid.UUID] = field(default_factory=list)

    def format(self) -> str:
        """The run as printable lines: skipped maps, then the totals."""
        lines = ["Dry run: no changes were written."] if self.dry_run else []
        lines += [
            f"map {map_id}: skipped (another change to the map is in progress)"
            for map_id in self.skipped
        ]
        cleared = "would be cleared" if self.dry_run else "cleared"
        lines.append(
            f"{self.maps_checked} maps checked, "
            f"{self.images_cleared} images {cleared}, "
            f"{len(self.skipped)} maps skipped"
        )
        return "\n".join(lines)


def _unstamped(row) -> list[str]:
    return [
        image
        for image in _IMAGES
        if (key := getattr(row, image)) and captured_fingerprint(key) is None
    ]


async def _clear_map(
    session: AsyncSession, map_id: uuid.UUID, report: SweepReport
) -> None:
    """Clear the map's unstamped images as they stand under the lock, and commit."""
    try:
        with system_write(session, "an operator's sweep of unstamped map images"):
            locked = await lock_map_for_asset_write(session, map_id)
            keys = await clear_map_images(session, map_id, locked, _unstamped(locked))
            await session.commit()
    except CatalogLockConflict:
        await session.rollback()
        report.skipped.append(map_id)
        return
    except HTTPException:
        # The map was deleted after the batch was read, and its images with it.
        await session.rollback()
        return
    report.images_cleared += len(keys)
    await discard_map_asset_objects(session, map_id, keys)


async def clear_unstamped_images(
    session: AsyncSession, *, dry_run: bool = False, batch_size: int = _BATCH_SIZE
) -> SweepReport:
    """Clear every stored map image whose key carries no dataset stamp."""
    report = SweepReport(dry_run=dry_run)
    after: uuid.UUID | None = None
    while True:
        query = select(Map.id, Map.thumbnail_uri, Map.og_image_uri)
        if after is not None:
            query = query.where(Map.id > after)
        rows = (await session.execute(query.order_by(Map.id).limit(batch_size))).all()
        await session.rollback()
        if not rows:
            return report
        after = rows[-1].id
        report.maps_checked += len(rows)
        for row in rows:
            unstamped = _unstamped(row)
            if not unstamped:
                continue
            if dry_run:
                report.images_cleared += len(unstamped)
            else:
                await _clear_map(session, row.id, report)


def main(argv: list[str] | None = None) -> int:
    """Run the sweep, print the report, and return 1 if a map was skipped."""
    import argparse
    import asyncio

    from app.core.tenancy import is_multi_tenant

    parser = argparse.ArgumentParser(
        description="Clear stored map images whose key carries no dataset stamp."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be cleared without writing anything.",
    )
    args = parser.parse_args(argv)
    # Without a tenant in context, deleting a cleared image's object fails
    # after its map has committed, which would orphan the object.
    if is_multi_tenant():
        print(
            "This command supports single-organization installs only.",
            file=sys.stderr,
        )
        return 2
    load_extensions()
    init_storage()

    async def _run() -> SweepReport:
        from app.core.db import async_session  # late-bound

        async with async_session() as session:
            report = await clear_unstamped_images(session, dry_run=args.dry_run)
        print(report.format())
        return report

    return 1 if asyncio.run(_run()).skipped else 0


if __name__ == "__main__":
    sys.exit(main())
