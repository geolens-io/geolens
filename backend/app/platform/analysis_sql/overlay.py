"""Overlay statements: clip, intersect and select by location.

The family that combines the source with a SECOND input — a mask layer or a
drawn polygon — and cuts or filters the source geometry by it. They share
mask handling, the ``ST_Dimension = 2`` polygonal guard and the
``_mask_pieces`` subdivide path.

A spatial join also reads a second layer but belongs in ``spatial_join``: it
adds columns and hands the source geometry back untouched, so it has no
mask, no polygonal guard and nothing to subdivide.

Import via the ``app.platform.analysis_sql`` façade, never from here.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from .shared import render_bbox_predicate, render_mask_expr

# Vertex ceiling per mask piece in the preview shape below. 256 is the
# PostGIS-documented sweet spot where per-piece index rebuild overhead and
# per-pair intersection cost balance.
MASK_SUBDIVIDE_MAX_VERTICES = 256


def render_clip_layer_join(
    src_table_ref: str,
    mask_table_ref: str,
    *,
    src_columns: Sequence[str] = (),
    bbox: list[float] | None = None,
    preview_precision: int | None = None,
) -> str:
    """One clipped geometry per source row, with already quoted attributes.

    Previews aggregate per source row so ORDER BY gid and the sandbox limit
    can stop an ordered scan early. Probe the raw mask index first so rows
    outside the mask skip the scan of the subdivided pieces.

    Bulk jobs join pieces before deduplicating. PostgreSQL can probe a
    spatial index or materialize an unindexed source once. Join the clipped
    shapes back by exact geometry equality to preserve repeated or null gids
    and identical shapes with different attributes, including json and xml.
    A volatile source view stays materialized even with NOT MATERIALIZED.

    Repair both inputs, discard nonpolygonal mask remnants and extract only
    intersections of the source dimension. ST_Union dissolves polygon seams
    but leaves adjacent lines fragmented. Sew single LineStrings only, since
    touching components of a MultiLineString must remain separate.
    """
    cols = "".join(f", _src.{col}" for col in src_columns)
    viewport = f" WHERE {render_bbox_predicate(bbox, src='_src')}" if bbox else ""
    # Without a gid index, sort the source before computing any intersections.
    order = " ORDER BY _src.gid OFFSET 0" if preview_precision is not None else ""
    inputs = (
        f"WITH _source AS NOT MATERIALIZED ("
        f"SELECT _src.gid, _src.geom_4326{cols} FROM {src_table_ref} AS _src{viewport}{order}),"
        f" _mask AS NOT MATERIALIZED (SELECT geom_4326 FROM {mask_table_ref} AS _mk),"
        f" _mask_pieces AS MATERIALIZED ("
        f"SELECT ST_Subdivide(geom, {MASK_SUBDIVIDE_MAX_VERTICES}) AS geom"
        f" FROM (SELECT ST_CollectionExtract(ST_MakeValid(geom_4326), 3) AS geom"
        f" FROM _mask WHERE geom_4326 IS NOT NULL OFFSET 0) AS _p"
        f" WHERE NOT ST_IsEmpty(geom))"
    )
    part = (
        "ST_CollectionExtract(ST_Intersection(_valid.g, _m.geom),"
        " ST_Dimension(_src.geom_4326) + 1)"
    )
    valid = "LATERAL (SELECT ST_MakeValid(_src.geom_4326) AS g OFFSET 0) AS _valid"
    merged = (
        "CASE WHEN GeometryType(_src.geom_4326) = 'LINESTRING'"
        " THEN ST_LineMerge(_clips.clipped) ELSE _clips.clipped END AS geom"
    )
    nonempty = "geom IS NOT NULL AND NOT ST_IsEmpty(geom)"
    if preview_precision is not None:
        # Keep ORDER BY alongside the lateral and the mask probe correlated.
        # Sorting outside this WITH can force every intersection before LIMIT.
        return (
            f"{inputs}"
            f" SELECT _src.gid, ST_AsGeoJSON(geom, {preview_precision}) AS geometry_json"
            f" FROM _source AS _src"
            f" CROSS JOIN LATERAL (SELECT ST_Union({part}) AS clipped"
            f" FROM {valid} JOIN _mask_pieces AS _m ON _src.geom_4326 && _m.geom"
            f" AND ST_Intersects(_m.geom, _valid.g)) AS _clips"
            f" CROSS JOIN LATERAL (SELECT {merged} OFFSET 0) AS _out"
            f" WHERE EXISTS (SELECT 1 FROM _mask WHERE geom_4326 && _src.geom_4326 OFFSET 0)"
            f" AND {nonempty}"
            f" ORDER BY gid"
        )
    return (
        f"{inputs},"
        # Keep mask order inside the union so multipart components keep
        # their order across the sort. Sort only the cut, never a copy of
        # the entire mask piece for every hit.
        f" _clips AS ("
        f"SELECT geom_4326, ST_Union(part ORDER BY n) AS clipped"
        f" FROM (SELECT DISTINCT _src.geom_4326, _m.n, {part} AS part"
        f" FROM (SELECT geom, row_number() OVER () AS n FROM _mask_pieces) AS _m"
        f" JOIN _source AS _src ON _src.geom_4326 && _m.geom"
        f" CROSS JOIN {valid}"
        f" WHERE ST_Intersects(_m.geom, _valid.g) OFFSET 0) AS _parts"
        f" GROUP BY geom_4326)"
        f" SELECT * FROM (SELECT _src.gid{cols}, {merged}"
        f" FROM _source AS _src JOIN _clips USING (geom_4326) OFFSET 0) AS _out"
        f" WHERE {nonempty}"
    )


# Overlay rows don't map 1:1 to source rows, so the CTAS uses a
# generated gid (like dissolve) and carries the source gid as an ordinary
# attribute, traceable back to the source feature it came from.
INTERSECT_SOURCE_GID_COLUMN = "source_gid"
INTERSECT_OUTPUT_COLUMNS = (INTERSECT_SOURCE_GID_COLUMN,)


def render_intersect_pairs(
    src_table_ref: str,
    mask_table_ref: str,
    *,
    src_columns: Sequence[str] = (),
    mask_columns: Sequence[str] = (),
    bbox: list[float] | None = None,
) -> str:
    """One row per intersecting (source feature, overlay feature) PAIR.

    This is what separates an overlay from a clip: ``render_clip_layer_join``
    aggregates every mask piece back to ONE geometry per source row, but an
    overlay wants one row per zone crossed, each carrying that zone's
    attributes ("how many acres of THIS parcel fall in THAT zone").

    ``src_columns``/``mask_columns`` arrive ALREADY QUOTED (caller's
    responsibility per this module's rule) and are guaranteed non-colliding —
    the router rejects a collision at enqueue (duplicate column fails the
    CTAS with an opaque "column specified more than once").

    Load-bearing shape notes:

    - The mask is subdivided by ``_mask_pieces`` as in
      ``render_clip_layer_join``, but grouped by mask ``gid``, not collapsed
      across the layer — grouping by piece instead of feature would
      quadruple output for a mask polygon split into four pieces.
    - ``ST_MakeValid`` on the source is hoisted into an ``OFFSET 0`` lateral
      to run once per source row, not once per candidate pair (28.4s vs 0.2s
      measured), which matters more here since this shape probes every piece
      of every overlapping mask feature.
    - The aggregate groups by the two gids, and everything else it reads
      from the source is an aggregate too. Source and overlay attributes are
      joined back by gid afterwards: a registered table's gid can be unique
      without being its primary key, which Postgres won't take as a
      functional dependency, and ``json``/``xml`` columns have no equality
      operator to GROUP BY (SQLSTATE 42883). gid is unique in both tables,
      so neither join multiplies rows, and every gid came from that same
      table in this statement, so neither misses. Each join is rendered only
      when its columns are requested, so the columnless preview has none.
    - ``ST_LineMerge`` on single-part LineString sources only, for the same
      reason as ``render_clip_layer_join``.
    - ``row_number()`` runs after ``WHERE``, so generated gids stay
      contiguous over the surviving rows.

    Cost: the generated key means neither the preview nor the CTAS can stop
    early — a window function must see every row, so the preview pays the
    full overlay before its cap applies, bounded by the sandbox statement
    timeout rather than the row limit.

    ``bbox`` is PREVIEW-ONLY: it filters which ``_src`` rows enter the join,
    so the materialize worker must never pass it — a saved dataset is the
    whole overlay, not what was on screen.
    Applied inside the inner subquery before ``GROUP BY``, so it also
    shrinks the ``_mask_pieces`` join's candidate set.
    """
    outer_cols = "".join(f", _s.{c}" for c in src_columns)
    outer_cols += "".join(f", _mo.{c}" for c in mask_columns)
    src_join = (
        f" JOIN {src_table_ref} AS _s ON _s.gid = _p.{INTERSECT_SOURCE_GID_COLUMN}"
        if src_columns
        else ""
    )
    mask_join = (
        f" LEFT JOIN {mask_table_ref} AS _mo ON _mo.gid = _p._gl_mask_gid"
        if mask_columns
        else ""
    )
    bbox_where = f" WHERE {render_bbox_predicate(bbox, src='_src')}" if bbox else ""
    return (
        f"WITH _mask_pieces AS MATERIALIZED ("
        f"SELECT _o.gid AS _gl_mask_gid,"
        f" ST_Subdivide(_o._gl_g, {MASK_SUBDIVIDE_MAX_VERTICES}) AS geom"
        f" FROM (SELECT gid,"
        f" ST_CollectionExtract(ST_MakeValid(geom_4326), 3) AS _gl_g"
        f" FROM {mask_table_ref} AS _mk WHERE geom_4326 IS NOT NULL OFFSET 0) AS _o"
        f" WHERE NOT ST_IsEmpty(_o._gl_g))"
        f" SELECT (row_number() OVER ())::integer AS gid,"
        f" _p.{INTERSECT_SOURCE_GID_COLUMN}{outer_cols},"
        f" CASE WHEN _p._gl_src_type = 'LINESTRING'"
        f" THEN ST_LineMerge(_p.geom) ELSE _p.geom END AS geom"
        f" FROM (SELECT _src.gid AS {INTERSECT_SOURCE_GID_COLUMN},"
        f" min(GeometryType(_src.geom_4326)) AS _gl_src_type,"
        f" _mp._gl_mask_gid,"
        f" ST_Union(ST_CollectionExtract("
        f"ST_Intersection(_sv.g, _mp.geom),"
        f" ST_Dimension(_src.geom_4326) + 1)) AS geom"
        f" FROM {src_table_ref} AS _src"
        f" CROSS JOIN LATERAL (SELECT"
        f" ST_MakeValid(_src.geom_4326) AS g"
        f" OFFSET 0) AS _sv"
        f" JOIN _mask_pieces AS _mp"
        f" ON _mp.geom && _src.geom_4326"
        f" AND ST_Intersects(_mp.geom, _sv.g)"
        f"{bbox_where}"
        f" GROUP BY _src.gid, _mp._gl_mask_gid) AS _p"
        f"{src_join}{mask_join}"
        f" WHERE _p.geom IS NOT NULL AND NOT ST_IsEmpty(_p.geom)"
    )


def render_intersect_preview(
    src_table_ref: str,
    mask_table_ref: str,
    *,
    geojson_precision: int,
    bbox: list[float] | None = None,
) -> str:
    """The preview projection over ``render_intersect_pairs``.

    An overlay is a JOIN with a GROUP BY, not a per-row expression, so it
    doesn't fit the lateral template the other operations share — it renders
    whole and the preview selects from it.

    Only ``gid`` and ``source_gid`` are carried as properties; the saved
    dataset carries the full attributes.

    ``match_count`` is a WINDOW over this same statement, not a second one:
    ``row_number()`` in the pairs query already forces every row to
    materialize, so ``count(*) OVER ()`` is free versus running the
    expensive part twice. Selected last, outside the caller's extra-column
    list, so it never lands in the properties zip.

    ``bbox`` passes through to ``render_intersect_pairs`` so viewport
    scoping applies here too; without it a capped preview clusters in gid
    order.
    """
    pairs = render_intersect_pairs(src_table_ref, mask_table_ref, bbox=bbox)
    return (
        f"SELECT gid,"
        f" ST_AsGeoJSON(geom, {geojson_precision}) AS geometry_json,"
        f" {INTERSECT_SOURCE_GID_COLUMN},"
        f" count(*) OVER () AS match_count"
        f" FROM ({pairs}) AS _ov"
        f" ORDER BY gid"
    )


def render_select_by_location_where(mask_table_ref: str, *, src: str) -> str:
    """Row filter for select-by-location against a mask LAYER.

    A selection keeps whole source geometries — no intersection lateral
    downstream — so this EXISTS is the entire operation and has to be exact
    on its own.

    The bounding box alone would select features sitting in the notch
    of an L-shaped mask. Keep ``&&`` as the index prefilter alongside
    ``ST_Intersects``.

    Both operands are RAW columns: ``ST_Intersects`` accepts invalid geometry
    (unlike ``ST_Intersection``) and agrees with the repaired answer, so no
    ``ST_MakeValid`` is needed. Adding one would hurt: inside a correlated
    subquery it re-evaluates per candidate pair (28.4s vs 0.2s measured), and
    there is nothing here to hoist it to.

    ``ST_Dimension(...) = 2`` keeps the mask polygonal per ROW. Though
    ``_load_mask_dataset`` already rejects a non-polygonal mask DATASET, the
    catalog classifies ``geometry_type`` from the first feature, so a
    "POLYGON" layer can still hold point/line rows, which clip drops in
    ``_mask_pieces``. Without this term, select and clip would disagree
    about what the mask is. It does not catch a degenerate polygon
    ``ST_MakeValid`` would shed to a line — that needs the per-row repair
    ruled out above.

    NULL geometry on either side falls out of ``&&`` by three-valued logic,
    not an explicit guard.
    """
    return (
        f" WHERE EXISTS (SELECT 1 FROM {mask_table_ref} AS _sel"
        f" WHERE _sel.geom_4326 && {src}.geom_4326"
        f" AND ST_Intersects(_sel.geom_4326, {src}.geom_4326)"
        f" AND ST_Dimension(_sel.geom_4326) = 2)"
    )


def render_select_by_location_count(
    src_table_ref: str, *, mask_table_ref: str | None, mask: dict[str, Any] | None
) -> str:
    """Exact selected-record total, uncapped by the preview's 500-row limit.

    Rebuilds the filter by calling the SAME renderer the preview uses for
    whichever mask path is in play, rather than restating the predicate, so
    the count and the features on the map can't describe different sets.

    The trailing not-NULL/not-empty pair mirrors ``NOT_EMPTY_PREDICATE``,
    restated against the source column since a selection's lateral is the
    identity. A test pins the total against the feature list directly.
    """
    if mask_table_ref is not None:
        where = render_select_by_location_where(mask_table_ref, src="_src")
    else:
        _, where = render_select_by_location_expr(mask)
    return (
        f"SELECT count(*)::bigint AS match_count"
        f" FROM {src_table_ref} AS _src{where}"
        f" AND _src.geom_4326 IS NOT NULL AND NOT ST_IsEmpty(_src.geom_4326)"
    )


def render_clip_expr(mask: dict[str, Any] | None) -> tuple[str, str]:
    """The INLINE drawn-mask clip: ``(geometry expression, WHERE clause)``.

    Clipping against a mask LAYER is a join, not an expression — see
    ``render_clip_layer_join``, which both the preview and the materialize
    worker use.
    """
    mask_expr = render_mask_expr(mask or {})
    # A boundary-grazing clip intersects at a lower dimension (polygon ∩
    # polygon edge -> LineString); extracting only components matching the
    # source's dimension keeps output homogeneous — grazing rows become
    # EMPTY, dropped by the preview and deleted by the materialize worker.
    # Bare `geom_4326 &&` keeps the GIST index usable; wrapping it in
    # ST_MakeValid inside ST_Intersects would defeat the index.
    return (
        "ST_CollectionExtract("
        f"ST_Intersection(ST_MakeValid(geom_4326), {mask_expr}),"
        " ST_Dimension(geom_4326) + 1)",
        f" WHERE geom_4326 && {mask_expr}"
        f" AND ST_Intersects(ST_MakeValid(geom_4326), {mask_expr})",
    )


def render_select_by_location_expr(mask: dict[str, Any] | None) -> tuple[str, str]:
    """The drawn-mask half of select-by-location.

    Geometry is the source feature verbatim (NOT ST_MakeValid'd, like
    spatial_join and measure), so the operation is entirely its WHERE.

    Unlike clip, ST_MakeValid is left off the source side: clip needs it
    because its expression feeds ``ST_Intersection``, which raises on
    invalid input, but a selection computes nothing and ``ST_Intersects``
    accepts invalid geometry directly. This also keeps this path's row set
    identical to the mask-LAYER path, where the repair is unaffordable (see
    ``render_select_by_location_where``).

    ``render_select_by_location_count`` calls this directly rather than
    through ``render_geometry_expr``, so count and preview render the same
    predicate via the family that owns it.
    """
    mask_expr = render_mask_expr(mask or {})
    return (
        "geom_4326",
        f" WHERE geom_4326 && {mask_expr} AND ST_Intersects(geom_4326, {mask_expr})",
    )
