"""Shared search filters and filter query helpers."""

from __future__ import annotations

import uuid as uuid_mod
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Literal, TypedDict

from fastapi import HTTPException, status
from sqlalchemy import and_, exists, func, literal_column, or_, select, union_all
from sqlalchemy.orm import aliased

from app.core.geo import (
    make_bbox_filter,
    wrap_geometry_longitudes,
    wrapped_spatial_filter,
)
from app.core.identity import Identity
from app.core.text import escape_ilike
from app.modules.catalog.authorization import visible_extent_match
from app.modules.catalog.collections.models import CollectionDataset
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    Record,
    RecordContact,
    RecordKeyword,
    RecordTranslation,
)
from app.modules.catalog.search.temporal_bounds import (
    _bound,
    parse_ogc_timestamps,
)
from app.standards.ogc.utils import validate_rfc3339_datetime


class FacetCounts(TypedDict):
    record_type: dict
    keywords: list[dict]
    source_organization: list[dict]
    srid: list[dict]
    collections: list[dict]


@dataclass(frozen=True, slots=True)
class SearchFilters:
    """Common filter parameters shared by search and facet queries."""

    # Text / spatial
    q: str | None = None
    bbox: list[float] | None = None
    keywords: list[str] | None = None
    geometry_type: str | None = None
    srid: int | None = None
    source_organization: str | None = None
    record_type: str | None = None
    record_ids: tuple[uuid_mod.UUID, ...] | None = None
    external_ids: tuple[str, ...] | None = None
    public_resource_types: tuple[str, ...] | None = None
    standards_query_params: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    date_from: date | None = None
    date_to: date | None = None
    vintage_start: date | None = None
    vintage_end: date | None = None
    datetime_param: str | None = None
    exclude_synthetic: bool = True
    collection_id: uuid_mod.UUID | None = None
    spatial_predicate: Literal["intersects", "within"] = "intersects"
    geometry_geojson: str | None = None
    needs_attention: bool = False

    # search_datasets-only fields
    cql2_filter: str | None = None
    cql2_filter_lang: str = "cql2-text"
    sort_by: str = "relevance"
    sort_desc: bool | None = None
    skip: int = 0
    limit: int = 10


def _build_text_filter(q: str):
    """Return the candidate predicate and the matching expressions used for rank."""
    query_text = q.strip()
    # Generic prepared plans can match the GIN expressions only when the
    # configurations, separators and null substitutes are constants.
    english = literal_column("'english'::regconfig")
    simple = literal_column("'simple'::regconfig")
    empty = literal_column("''")
    space = literal_column("' '")
    ts_query_en = func.websearch_to_tsquery(english, query_text)
    ts_query_simple = func.websearch_to_tsquery(simple, query_text)
    ts_query = ts_query_en.bool_op("||")(ts_query_simple)
    record_simple_vector = func.to_tsvector(
        simple,
        func.coalesce(Record.title, empty)
        + space
        + func.coalesce(Record.summary, empty)
        + space
        + func.coalesce(Record.lineage_summary, empty)
        + space
        + func.coalesce(
            literal_column("catalog.immutable_text_array_join(theme_category, ' ')"),
            empty,
        ),
    )

    # catalog.immutable_unaccent (IMMUTABLE) matches the trigram GIN
    # indexes; a plain func.unaccent() resolves to public.unaccent (STABLE)
    # via search_path and forces a seq scan instead.
    # escape_ilike() keeps user %, _, \ literal; escape="\\" on every .like()
    # makes the ESCAPE character explicit.
    unaccented_like = func.concat(
        "%", func.catalog.immutable_unaccent(escape_ilike(query_text).lower()), "%"
    )
    english_vector_match = Record.search_vector.bool_op("@@")(ts_query)
    simple_vector_match = record_simple_vector.bool_op("@@")(ts_query_simple)
    vector_match = or_(english_vector_match, simple_vector_match)
    title_match = func.lower(func.catalog.immutable_unaccent(Record.title)).like(
        unaccented_like, escape="\\"
    )
    summary_match = func.lower(
        func.catalog.immutable_unaccent(func.coalesce(Record.summary, empty))
    ).like(unaccented_like, escape="\\")

    translation_vector = func.to_tsvector(
        simple,
        func.coalesce(RecordTranslation.title, empty)
        + space
        + func.coalesce(RecordTranslation.summary, empty),
    )
    translation_fts_sel = select(RecordTranslation.record_id).where(
        translation_vector.bool_op("@@")(ts_query_simple)
    )
    translation_like_sel = select(RecordTranslation.record_id).where(
        or_(
            func.lower(func.catalog.immutable_unaccent(RecordTranslation.title)).like(
                unaccented_like, escape="\\"
            ),
            func.lower(
                func.catalog.immutable_unaccent(
                    func.coalesce(RecordTranslation.summary, empty)
                )
            ).like(unaccented_like, escape="\\"),
        ),
    )

    def child_matches(record_id, value):
        vector = func.to_tsvector(english, value).bool_op("||")(
            func.to_tsvector(simple, value)
        )
        normalized = func.lower(func.catalog.immutable_unaccent(value))
        return (
            select(record_id).where(vector.bool_op("@@")(ts_query)),
            select(record_id).where(normalized.like(unaccented_like, escape="\\")),
        )

    kw_fts_sel, kw_like_sel = child_matches(
        RecordKeyword.record_id, RecordKeyword.keyword
    )
    ct_fts_sel, ct_like_sel = child_matches(
        RecordContact.record_id,
        func.coalesce(RecordContact.name, empty)
        + space
        + func.coalesce(RecordContact.organization, empty),
    )
    # An OR across tables forces a scan of the parent. Each branch can use
    # its own index; membership counts a record once across all matches.
    clause = Record.id.in_(
        union_all(
            select(Record.id).where(english_vector_match),
            select(Record.id).where(simple_vector_match),
            select(Record.id).where(title_match),
            select(Record.id).where(summary_match),
            kw_fts_sel,
            kw_like_sel,
            ct_fts_sel,
            ct_like_sel,
            translation_fts_sel,
            translation_like_sel,
        )
    )

    return clause, {
        "ts_query": ts_query,
        "ts_query_simple": ts_query_simple,
        "vector_match": vector_match,
        "english_vector_match": english_vector_match,
        "simple_vector_match": simple_vector_match,
        "record_simple_vector": record_simple_vector,
        "title_match": title_match,
        "summary_match": summary_match,
        "keyword_exists": Record.id.in_(kw_fts_sel),
        "keyword_partial_exists": Record.id.in_(kw_like_sel),
        "contact_exists": Record.id.in_(ct_fts_sel),
        "contact_partial_exists": Record.id.in_(ct_like_sel),
        "translation_exists": Record.id.in_(translation_fts_sel),
        "translation_partial_exists": Record.id.in_(translation_like_sel),
    }


class YearZero(Enum):
    """A bound in year 0000, before every date Python or PostgreSQL holds here."""

    BOUND = "0000"


YEAR_ZERO = YearZero.BOUND


def _parse_year_zero(datetime_str: str) -> tuple[date | None, date | YearZero | None]:
    sides = validate_rfc3339_datetime(datetime_str, allow_date=True).split("/")
    start, end = sides[0], sides[-1]
    dt_start = None if start == ".." or start.startswith("0000") else _bound(start)[0]
    if end == "..":
        return dt_start, None
    if end.startswith("0000"):
        return dt_start, YEAR_ZERO
    return dt_start, _bound(end)[0]


def open_start_temporal():
    """Records whose temporal extent is open at the start: the only ones a
    year-0000 end or instant reaches."""
    return Record.temporal_start.is_(None) & Record.temporal_end.isnot(None)


def parse_ogc_datetime(datetime_str: str) -> tuple[date | None, date | YearZero | None]:
    """Parse an OGC datetime interval string into (start, end) dates.

    Supports an instant, a bounded interval, or ``../end``/``start/..``. Each
    bound is its UTC day.
    A value with a year-0000 bound must be strict RFC 3339 throughout. Such a
    start reads as open; such an end or instant reads as ``YEAR_ZERO``.
    Raises HTTP 400 on a value that is not RFC 3339 (a bare date is allowed); the single chokepoint for
    collection_items, search_datasets, and facets.
    """
    if any(side.startswith("0000") for side in datetime_str.split("/", 1)):
        return _parse_year_zero(datetime_str)
    datetime_str = validate_rfc3339_datetime(datetime_str.strip(), allow_date=True)
    try:
        if "/" in datetime_str:
            left, right = datetime_str.split("/", 1)
            dt_start = None if left == ".." else _bound(left)[0]
            dt_end = None if right == ".." else _bound(right)[0]
            return dt_start, dt_end
        instant = _bound(datetime_str)[0]
        return instant, instant
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid datetime value: {e}",
        )


def _apply_common_filters(
    stmt,
    filters: SearchFilters,
    *,
    user: Identity | None,
    user_roles: set[str],
    skip_text: bool = False,
):
    """Apply the shared filter stack used by both search and facets.

    Pass ``skip_text=True`` when the caller already handles text search with
    custom ranking (e.g. ``search_datasets``). Spatial filters match each
    VRT by the extent ``user`` sees.
    """
    if not skip_text and filters.q and filters.q.strip():
        text_clause, _parts = _build_text_filter(filters.q)
        stmt = stmt.where(text_clause)
    if filters.geometry_geojson:
        geom = wrap_geometry_longitudes(
            func.ST_SetSRID(func.ST_GeomFromGeoJSON(filters.geometry_geojson), 4326)
        )
        stmt = stmt.where(
            wrapped_spatial_filter(
                Record,
                geom,
                filters.spatial_predicate,
                extent_match=lambda candidate, test: visible_extent_match(
                    user, user_roles, test, record=candidate
                ),
            )
        )
    elif filters.bbox and len(filters.bbox) == 4:
        bbox = filters.bbox
        stmt = stmt.where(
            visible_extent_match(
                user,
                user_roles,
                lambda extent: make_bbox_filter(
                    extent, bbox, predicate=filters.spatial_predicate
                ),
            )
        )
    if filters.keywords:
        _RK = aliased(RecordKeyword)
        for kw in filters.keywords:
            stmt = stmt.where(
                exists(
                    select(_RK.id)
                    .where(
                        _RK.record_id == Record.id,
                        func.lower(_RK.keyword) == kw.lower(),
                    )
                    .correlate(Record)
                )
            )
    if filters.geometry_type:
        stmt = stmt.where(Dataset.geometry_type == filters.geometry_type)
    if filters.srid:
        stmt = stmt.where(Dataset.srid == filters.srid)
    if filters.source_organization:
        stmt = stmt.where(Record.source_organization == filters.source_organization)
    if filters.datetime_param is not None:
        dt_start, dt_end = parse_ogc_datetime(filters.datetime_param)
        ts_start, ts_end = parse_ogc_timestamps(filters.datetime_param)
        # Fully null-temporal records compare against created_at (mirrors
        # stac/router.py's _apply_datetime_filter); a bare `.is_(None)` would
        # match every null-temporal record for ANY datetime filter.
        # One-bound-set records keep the open-ended reading on the other
        # bound.
        null_temporal = Record.temporal_start.is_(None) & Record.temporal_end.is_(None)
        if dt_end is YEAR_ZERO:
            stmt = stmt.where(open_start_temporal())
            dt_end = None
        if dt_start is not None:
            stmt = stmt.where(
                or_(
                    Record.temporal_end >= dt_start,
                    and_(
                        Record.temporal_end.is_(None), Record.temporal_start.isnot(None)
                    ),
                    and_(null_temporal, Record.created_at >= ts_start),
                )
            )
        if dt_end is not None:
            stmt = stmt.where(
                or_(
                    Record.temporal_start <= dt_end,
                    and_(
                        Record.temporal_start.is_(None), Record.temporal_end.isnot(None)
                    ),
                    and_(null_temporal, Record.created_at < ts_end),
                )
            )
    if filters.collection_id is not None:
        stmt = stmt.where(
            exists(
                select(CollectionDataset.dataset_id).where(
                    CollectionDataset.dataset_id == Dataset.id,
                    CollectionDataset.collection_id == filters.collection_id,
                )
            )
        )
    if filters.exclude_synthetic:
        _RKS = aliased(RecordKeyword)
        stmt = stmt.where(
            ~exists(
                select(_RKS.id)
                .where(
                    _RKS.record_id == Record.id,
                    func.lower(_RKS.keyword) == "synthetic",
                )
                .correlate(Record)
            )
        )
    return stmt
