"""What a tile template carries: its signed scope and its cache-key version.

One derivation for every minter and every verifier. A divergence between the
two is a silent authorization bypass rather than a test failure, so this lives
in ``core`` and is imported directly: catalog and processing both reach it
without a port, which no overlay can replace on one side only.
"""

from __future__ import annotations

import uuid
from urllib.parse import urlencode

from app.core.tenancy import tenant_bound_scope


def tile_signature_scope(resource: str, publication_version: int | None) -> str:
    """Return the signed scope binding ``resource`` to its publication version.

    ``resource`` is the dataset id for a raster template and the table name
    for a vector one. Folding in ``publication_version`` binds the capability
    to the state that granted it: a publication-status or visibility
    transition rolls that counter, so an unpublish or a move to private
    retires outstanding signatures with no read on the tile path.

    NOT ``tile_cache_version``, which also rolls on feature edits, column DDL
    and reupload; binding to it would retire every live template on an
    ordinary edit. A NULL counter reads as 0 on both sides.
    """
    return tenant_bound_scope(f"{resource}:p{int(publication_version or 0)}")


_ORIGIN_POLICY_HEX = 16


def bind_scope_to_embed_token(
    scope: str, token_id: uuid.UUID, origin_policy: str
) -> str:
    """Return ``scope`` naming the embed token and origin policy it is minted under.

    The signature covers the scope, so neither can be removed or swapped, and
    the verifier holds the template to that token still being accepted under
    that policy. ``origin_policy`` is a 16-hex-digit fingerprint.
    """
    return f"{scope}:e{token_id.hex}{origin_policy}"


def split_embed_binding(scope: str) -> tuple[str, tuple[uuid.UUID, str] | None]:
    """Split a signed scope into the unbound scope and its embed binding, if any.

    An unbound scope ends in the ``:p<N>`` segment of
    :func:`tile_signature_scope`, so a final ``:e<hex>`` segment of the bound
    length is unambiguous. Any other ``:e`` segment stays part of the scope and
    so fails the verifier's scope comparison.
    """
    base, _, last = scope.rpartition(":")
    if base and last.startswith("e") and len(last) == 33 + _ORIGIN_POLICY_HEX:
        token_hex, policy = last[1:33], last[33:]
        try:
            token_id = uuid.UUID(hex=token_hex)
        except ValueError:
            return scope, None
        if token_id.hex == token_hex and all(c in "0123456789abcdef" for c in policy):
            return base, (token_id, policy)
    return scope, None


def tile_scope_publication_hint(resource: str, scope: str | None) -> int:
    """Return an untrusted refresh hint for this resource, never proof of access.

    Map clients can send the signed scope without the separate ``pv`` parameter.
    """
    if not scope:
        return 0
    base, _ = split_embed_binding(scope)
    raw = base.rpartition(":p")[2]
    if not (0 < len(raw) <= 10 and raw.isascii() and raw.isdigit()):
        return 0
    version = int(raw)
    return version if base == tile_signature_scope(resource, version) else 0


TILE_PUBLICATION_VERSION_PARAM = "pv"


def tile_template_params(
    tile_cache_version: int | None, publication_version: int | None
) -> dict[str, int]:
    """Return the cache-key query params an emitted tile template carries.

    ``v`` is the content version nginx's raster cache already keys on.
    ``pv`` is the publication version: a status or visibility transition rolls
    it, so a template the product emits afterwards cannot read an entry stored
    before the change. Neither can hold a credential, which is what
    makes them safe cache-key segments.

    A falsy ``v`` is omitted, keeping the unversioned form older clients send.
    ``pv`` is always present, because 0 is a real counter value.
    """
    params: dict[str, int] = {}
    if tile_cache_version:
        params["v"] = int(tile_cache_version)
    params[TILE_PUBLICATION_VERSION_PARAM] = int(publication_version or 0)
    return params


def tile_template_query(
    tile_cache_version: int | None, publication_version: int | None
) -> str:
    """:func:`tile_template_params` as the query string of a tile template."""
    return "?" + urlencode(
        tile_template_params(tile_cache_version, publication_version)
    )


def raster_tile_template(dataset_id: uuid.UUID | str) -> str:
    """The unversioned XYZ template for a raster dataset."""
    return f"/raster-tiles/{dataset_id}/tiles/{{z}}/{{x}}/{{y}}.png"


def versioned_raster_tile_template(
    dataset_id: uuid.UUID | str,
    tile_cache_version: int | None,
    publication_version: int | None,
    signature: dict[str, str | int] | None = None,
) -> str:
    """The raster XYZ template with cache versions and optional signature."""
    params = {
        **(signature or {}),
        **tile_template_params(tile_cache_version, publication_version),
    }
    return f"{raster_tile_template(dataset_id)}?{urlencode(params)}"


def _vector_tile_params(
    tile_cache_version: int | None, publication_version: int | None
) -> dict[str, int]:
    """:func:`tile_template_params` as the vector tile route spells them.

    It reads the content version as ``_v``, not the raster cache's ``v``, to
    learn that its metadata snapshot is stale.
    """
    versions = tile_template_params(tile_cache_version, publication_version)
    if "v" in versions:
        versions["_v"] = versions.pop("v")
    return versions


def vector_tile_template(
    table_name: str,
    tile_cache_version: int | None,
    publication_version: int | None,
    signature: dict[str, str | int] | None = None,
) -> str:
    """The vector tile URL template, relative to the API root.

    ``signature`` is the ``sig``, ``exp`` and ``scope`` a private dataset's
    tiles are requested with.
    """
    params = {
        **(signature or {}),
        **_vector_tile_params(tile_cache_version, publication_version),
    }
    return f"/tiles/data.{table_name}/{{z}}/{{x}}/{{y}}.pbf?{urlencode(params)}"


# The vector tile routes a stored distribution row can name. A raster row is
# never stored: ``published_distributions`` synthesizes that entry per request.
_STORED_TILE_TEMPLATE_PREFIXES = ("/tiles/data.", "/tiles/clusters/data.")


def republished_tile_url(
    url: str, publication_version: int | None, tile_cache_version: int | None
) -> str:
    """Return a stored tile template carrying the dataset's CURRENT versions.

    A ``record_distributions`` row is written once at ingest, so it cannot hold
    a value that rolls. A feed republishes the row's template with the
    dataset's counters instead of as stored, which is the same reason the raster
    template is synthesized per request rather than persisted.

    Any other URL, including an operator's own link to another service, is
    returned untouched. Other query params on the row survive; a stale version
    on it does not.
    """
    base, _, query = url.partition("?")
    if not base.startswith(_STORED_TILE_TEMPLATE_PREFIXES):
        return url
    versions = _vector_tile_params(tile_cache_version, publication_version)
    # Split raw rather than decoding: a shared cache reads the name the same
    # way, so a stale `pv` is dropped by exactly the spelling that would key it.
    kept = [
        pair
        for pair in query.split("&")
        if pair and pair.split("=", 1)[0].lower() not in versions
    ]
    kept += [f"{name}={value}" for name, value in versions.items()]
    return f"{base}?{'&'.join(kept)}"
