"""The sharing a publish's dry run judges maps at instead of the stored one.

A publish takes readers away from its maps before it changes their datasets.
Its dry run writes nothing, so the shared-map guard reads the planned sharing
of those maps here.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, NamedTuple

from sqlalchemy import ColumnElement, Select, and_, exists, false, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.auth.models import GroupMember
from app.modules.catalog.authorization import (
    RESTRICTED_MAP_VISIBILITY,
    SIGNED_IN_MAP_VISIBILITIES,
)
from app.modules.catalog.maps.models import Map

_JUDGED_AS = "geolens.maps_judged_as_planned"


class PlannedSharing(NamedTuple):
    """The level and groups a map ends with, never wider than it has."""

    visibility: str
    group_ids: frozenset[uuid.UUID]


@contextmanager
def judging_maps_as(
    session: AsyncSession, planned: Mapping[uuid.UUID, PlannedSharing]
) -> Iterator[None]:
    """Judge the maps in ``planned`` at that sharing inside the block. For a
    dry run only: a write is judged on the maps as they are stored."""
    session.info[_JUDGED_AS] = dict(planned)
    try:
        yield
    finally:
        del session.info[_JUDGED_AS]


def planned_maps(session: AsyncSession) -> dict[uuid.UUID, PlannedSharing]:
    return session.info.get(_JUDGED_AS, {})


def planned_reach(
    planned: Mapping[uuid.UUID, PlannedSharing], lost: Select[Any], user_id: Any
) -> ColumnElement[bool]:
    """Whether a ``Map`` row is one of ``planned`` whose planned readers
    include one of the accounts ``lost`` selects, whose id is ``user_id``."""
    reached: list[ColumnElement[bool]] = []
    for map_id, sharing in planned.items():
        readers = lost
        if sharing.visibility == RESTRICTED_MAP_VISIBILITY:
            readers = readers.where(
                exists().where(
                    GroupMember.user_id == user_id,
                    GroupMember.group_id.in_(sorted(sharing.group_ids)),
                )
            )
        elif sharing.visibility not in SIGNED_IN_MAP_VISIBILITIES:
            continue
        reached.append(and_(Map.id == map_id, readers.exists()))
    return or_(false(), *reached)
