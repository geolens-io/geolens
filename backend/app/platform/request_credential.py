"""The API key a request authenticated with, recorded on its database session.

A request's dependencies and handler share one session, so the record made
while resolving the caller is visible to the guards and audit events of the
same request, and to nothing else. Also the routes each dataset-bound key
scope and the map_author scope may call, the refusal a key gets for exceeding its scope, and the marks
the CORS layer reads: whether a request's header key was looked up, whether its
query-string key was looked up and resolved, and whether a limit refused it
before that could happen.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

_SESSION_KEY = "geolens.api_key_credential"
_HEADER_KEY_EVALUATED = "geolens.header_api_key_evaluated"
_REFUSED_BEFORE_AUTH = "geolens.refused_before_auth"
_QUERY_KEY_RESOLVED = "geolens.query_api_key_resolved"


def mark_header_api_key_evaluated(scope: MutableMapping[str, Any]) -> None:
    """Record that the auth layer looked up this request's X-Api-Key header."""
    scope.setdefault("state", {})[_HEADER_KEY_EVALUATED] = True


def mark_query_api_key(scope: MutableMapping[str, Any], *, resolved: bool) -> None:
    """Record that the auth layer looked up this request's ``?api_key=``, and whether it authenticated."""
    scope.setdefault("state", {})[_QUERY_KEY_RESOLVED] = resolved


def query_api_key_resolved(scope: Mapping[str, Any]) -> bool | None:
    """Whether this request's ``?api_key=`` resolved; None if never looked up."""
    return scope.get("state", {}).get(_QUERY_KEY_RESOLVED)


def mark_refused_before_auth(scope: MutableMapping[str, Any]) -> None:
    """Record that a limit refused this request before the auth layer ran."""
    scope.setdefault("state", {})[_REFUSED_BEFORE_AUTH] = True


def refused_before_auth(scope: Mapping[str, Any]) -> bool:
    """Whether a rate or body-size limit refused this request before auth."""
    return bool(scope.get("state", {}).get(_REFUSED_BEFORE_AUTH))


def header_api_key_evaluated(scope: Mapping[str, Any]) -> bool:
    """Whether the auth layer looked up this request's X-Api-Key, valid or not."""
    return bool(scope.get("state", {}).get(_HEADER_KEY_EVALUATED))


# The only routes a dataset_write key authenticates, as exact (METHOD, route
# template) pairs: reading and writing features of the dataset each template
# names in its ``dataset_id`` path parameter. Templates are FastAPI route
# templates, including the generated no-slash aliases.
DATASET_WRITE_KEY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/datasets/{dataset_id}/features/"),
        ("GET", "/datasets/{dataset_id}/features"),
        ("POST", "/datasets/{dataset_id}/features/"),
        ("POST", "/datasets/{dataset_id}/features"),
        ("POST", "/datasets/{dataset_id}/features/dry-run/"),
        ("POST", "/datasets/{dataset_id}/features/dry-run"),
        ("GET", "/datasets/{dataset_id}/features/{gid}"),
        ("PUT", "/datasets/{dataset_id}/features/{gid}"),
        ("PATCH", "/datasets/{dataset_id}/features/{gid}"),
        ("DELETE", "/datasets/{dataset_id}/features/{gid}"),
        ("POST", "/datasets/{dataset_id}/features/delete/"),
        ("POST", "/datasets/{dataset_id}/features/delete"),
        ("GET", "/datasets/{dataset_id}/features.geojson"),
        ("GET", "/collections/{dataset_id}/items"),
        ("GET", "/collections/{dataset_id}/items/"),
        ("GET", "/collections/{dataset_id}/items/{feature_id}"),
    }
)

# A dataset_append key only creates features, one or a FeatureCollection at a
# time, so a leaked one can neither read the dataset back nor change it.
DATASET_APPEND_KEY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/datasets/{dataset_id}/features/"),
        ("POST", "/datasets/{dataset_id}/features"),
    }
)

# The routes each dataset key scope authenticates; any other request treats
# the key as invalid.
DATASET_KEY_SCOPE_ROUTES: dict[str, frozenset[tuple[str, str]]] = {
    "dataset_write": DATASET_WRITE_KEY_ROUTES,
    "dataset_append": DATASET_APPEND_KEY_ROUTES,
}

# Scopes whose keys are bound to the one dataset in ``api_keys.dataset_id``.
DATASET_KEY_SCOPES: frozenset[str] = frozenset(DATASET_KEY_SCOPE_ROUTES)

# A map_author key may read like a read_only key and write only through these
# pairs; each handler also limits the fields it may set and the maps it may
# change to the ones the key created.
MAP_AUTHOR_KEY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/maps/"),
        ("POST", "/maps"),
        ("PUT", "/maps/{map_id}"),
        ("POST", "/maps/{map_id}/layers"),
        ("POST", "/maps/{map_id}/layers/"),
        ("PATCH", "/maps/{map_id}/layers"),
        ("PATCH", "/maps/{map_id}/layers/"),
    }
)


@dataclass(frozen=True, slots=True)
class ApiKeyCredential:
    id: uuid.UUID
    scope: str
    dataset_id: uuid.UUID | None
    expires_at: datetime | None = None


def record_api_key(session: AsyncSession, credential: ApiKeyCredential) -> None:
    session.info[_SESSION_KEY] = credential


def api_key_credential(session: AsyncSession) -> ApiKeyCredential | None:
    """The key that authenticated this session's request, or None."""
    credential = session.info.get(_SESSION_KEY)
    return credential if isinstance(credential, ApiKeyCredential) else None


def api_key_audit_details(session: AsyncSession) -> dict[str, str]:
    """Audit details naming the key that authenticated the request, if any."""
    credential = api_key_credential(session)
    return {"api_key_id": str(credential.id)} if credential is not None else {}


def api_key_scope_refusal(message: str) -> HTTPException:
    """The 403 a request gets for asking more than its key's scope allows."""
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={"code": "api_key_scope", "message": message},
    )


def is_publish_key(session: AsyncSession) -> bool:
    """Whether a publish-scoped key authenticated this session's request."""
    credential = api_key_credential(session)
    return credential is not None and credential.scope == "publish"


def withholds_admin_reads(session: AsyncSession) -> bool:
    """Whether a publish or map_author key authenticated this session's request.

    Neither scope reaches admin routes or admin capabilities, so a read that
    only the owner's admin rights would widen answers as if they had none.
    """
    credential = api_key_credential(session)
    return credential is not None and credential.scope in {"publish", "map_author"}


def publish_key_id(session: AsyncSession) -> uuid.UUID | None:
    """The id of the publish-scoped key that authenticated this session, if one did."""
    credential = api_key_credential(session)
    return (
        credential.id
        if credential is not None and credential.scope == "publish"
        else None
    )


@contextmanager
def acting_with(session: AsyncSession, credential: ApiKeyCredential) -> Iterator[None]:
    """Judge the block as a request ``credential`` authenticated, for work a
    worker does on behalf of the request that queued it."""
    previous = session.info.get(_SESSION_KEY)
    record_api_key(session, credential)
    try:
        yield
    finally:
        if previous is None:
            session.info.pop(_SESSION_KEY, None)
        else:
            session.info[_SESSION_KEY] = previous


def stamp_publish_key(session: AsyncSession, metadata: dict) -> None:
    """Record on a version 2 manifest job the publish key this request queues,
    accepts or retries it with, so the publish holds it to that key's limits."""
    from app.platform.jobs.models import (
        ADMITTED_PUBLISH_KEY_METADATA_KEY,
        MANIFEST_VERSION_METADATA_KEY,
    )

    key_id = publish_key_id(session)
    if key_id is not None and metadata.get(MANIFEST_VERSION_METADATA_KEY) == "2":
        metadata[ADMITTED_PUBLISH_KEY_METADATA_KEY] = str(key_id)


def refuse_publish_key(session: AsyncSession, message: str) -> None:
    """Refuse a write a publish key's route allows but whose effect can't be undone."""
    if is_publish_key(session):
        raise api_key_scope_refusal(message)
