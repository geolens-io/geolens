from http import HTTPStatus
from typing import Any

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.ogc_feature_collection_response import OGCFeatureCollectionResponse
from ...models.problem_detail import ProblemDetail
from ...models.search_datasets_endpoint_search_datasets_get_spatial_predicate import (
    SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate,
)
from ...types import Unset
from uuid import UUID
import datetime


def _get_kwargs(
    *,
    q: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    keywords: list[str] | None | Unset = UNSET,
    geometry_type: None | str | Unset = UNSET,
    srid: int | None | Unset = UNSET,
    source_organization: None | str | Unset = UNSET,
    record_type: None | str | Unset = UNSET,
    date_from: datetime.date | None | Unset = UNSET,
    date_to: datetime.date | None | Unset = UNSET,
    vintage_start: datetime.date | None | Unset = UNSET,
    vintage_end: datetime.date | None | Unset = UNSET,
    sort_by: str | Unset = "relevance",
    sort_desc: bool | None | Unset = UNSET,
    offset: int | Unset = 0,
    limit: int | Unset = 10,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    datetime_: None | str | Unset = UNSET,
    exclude_synthetic: bool | Unset = True,
    spatial_predicate: SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate
    | Unset = "intersects",
    geometry: None | str | Unset = UNSET,
    collection_id: None | Unset | UUID = UNSET,
    needs_attention: bool | Unset = False,
) -> dict[str, Any]:

    params: dict[str, Any] = {}

    json_q: None | str | Unset
    if isinstance(q, Unset):
        json_q = UNSET
    else:
        json_q = q
    params["q"] = json_q

    json_bbox: None | str | Unset
    if isinstance(bbox, Unset):
        json_bbox = UNSET
    else:
        json_bbox = bbox
    params["bbox"] = json_bbox

    json_keywords: list[str] | None | Unset
    if isinstance(keywords, Unset):
        json_keywords = UNSET
    elif isinstance(keywords, list):
        json_keywords = keywords

    else:
        json_keywords = keywords
    params["keywords"] = json_keywords

    json_geometry_type: None | str | Unset
    if isinstance(geometry_type, Unset):
        json_geometry_type = UNSET
    else:
        json_geometry_type = geometry_type
    params["geometry_type"] = json_geometry_type

    json_srid: int | None | Unset
    if isinstance(srid, Unset):
        json_srid = UNSET
    else:
        json_srid = srid
    params["srid"] = json_srid

    json_source_organization: None | str | Unset
    if isinstance(source_organization, Unset):
        json_source_organization = UNSET
    else:
        json_source_organization = source_organization
    params["source_organization"] = json_source_organization

    json_record_type: None | str | Unset
    if isinstance(record_type, Unset):
        json_record_type = UNSET
    else:
        json_record_type = record_type
    params["record_type"] = json_record_type

    json_date_from: None | str | Unset
    if isinstance(date_from, Unset):
        json_date_from = UNSET
    elif isinstance(date_from, datetime.date):
        json_date_from = date_from.isoformat()
    else:
        json_date_from = date_from
    params["date_from"] = json_date_from

    json_date_to: None | str | Unset
    if isinstance(date_to, Unset):
        json_date_to = UNSET
    elif isinstance(date_to, datetime.date):
        json_date_to = date_to.isoformat()
    else:
        json_date_to = date_to
    params["date_to"] = json_date_to

    json_vintage_start: None | str | Unset
    if isinstance(vintage_start, Unset):
        json_vintage_start = UNSET
    elif isinstance(vintage_start, datetime.date):
        json_vintage_start = vintage_start.isoformat()
    else:
        json_vintage_start = vintage_start
    params["vintage_start"] = json_vintage_start

    json_vintage_end: None | str | Unset
    if isinstance(vintage_end, Unset):
        json_vintage_end = UNSET
    elif isinstance(vintage_end, datetime.date):
        json_vintage_end = vintage_end.isoformat()
    else:
        json_vintage_end = vintage_end
    params["vintage_end"] = json_vintage_end

    params["sort_by"] = sort_by

    json_sort_desc: bool | None | Unset
    if isinstance(sort_desc, Unset):
        json_sort_desc = UNSET
    else:
        json_sort_desc = sort_desc
    params["sort_desc"] = json_sort_desc

    params["offset"] = offset

    params["limit"] = limit

    json_filter_: None | str | Unset
    if isinstance(filter_, Unset):
        json_filter_ = UNSET
    else:
        json_filter_ = filter_
    params["filter"] = json_filter_

    params["filter-lang"] = filter_lang

    json_datetime_: None | str | Unset
    if isinstance(datetime_, Unset):
        json_datetime_ = UNSET
    else:
        json_datetime_ = datetime_
    params["datetime"] = json_datetime_

    params["exclude_synthetic"] = exclude_synthetic

    json_spatial_predicate: str | Unset = UNSET
    if not isinstance(spatial_predicate, Unset):
        json_spatial_predicate = spatial_predicate

    params["spatial_predicate"] = json_spatial_predicate

    json_geometry: None | str | Unset
    if isinstance(geometry, Unset):
        json_geometry = UNSET
    else:
        json_geometry = geometry
    params["geometry"] = json_geometry

    json_collection_id: None | str | Unset
    if isinstance(collection_id, Unset):
        json_collection_id = UNSET
    elif isinstance(collection_id, UUID):
        json_collection_id = str(collection_id)
    else:
        json_collection_id = collection_id
    params["collection_id"] = json_collection_id

    params["needs_attention"] = needs_attention

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/search/datasets/",
        "params": params,
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> OGCFeatureCollectionResponse | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = OGCFeatureCollectionResponse.from_dict(response.json())

        return response_200

    if response.status_code == 400:
        response_400 = ProblemDetail.from_dict(response.json())

        return response_400

    if response.status_code == 401:
        response_401 = ProblemDetail.from_dict(response.json())

        return response_401

    if response.status_code == 422:
        response_422 = ProblemDetail.from_dict(response.json())

        return response_422

    if response.status_code == 429:
        response_429 = ProblemDetail.from_dict(response.json())

        return response_429

    if response.status_code == 500:
        response_500 = ProblemDetail.from_dict(response.json())

        return response_500

    if response.status_code == 503:
        response_503 = ProblemDetail.from_dict(response.json())

        return response_503

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[OGCFeatureCollectionResponse | ProblemDetail]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient | Client,
    q: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    keywords: list[str] | None | Unset = UNSET,
    geometry_type: None | str | Unset = UNSET,
    srid: int | None | Unset = UNSET,
    source_organization: None | str | Unset = UNSET,
    record_type: None | str | Unset = UNSET,
    date_from: datetime.date | None | Unset = UNSET,
    date_to: datetime.date | None | Unset = UNSET,
    vintage_start: datetime.date | None | Unset = UNSET,
    vintage_end: datetime.date | None | Unset = UNSET,
    sort_by: str | Unset = "relevance",
    sort_desc: bool | None | Unset = UNSET,
    offset: int | Unset = 0,
    limit: int | Unset = 10,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    datetime_: None | str | Unset = UNSET,
    exclude_synthetic: bool | Unset = True,
    spatial_predicate: SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate
    | Unset = "intersects",
    geometry: None | str | Unset = UNSET,
    collection_id: None | Unset | UUID = UNSET,
    needs_attention: bool | Unset = False,
) -> Response[OGCFeatureCollectionResponse | ProblemDetail]:
    """Search datasets

     Search datasets with text, spatial, and faceted filters.

    Paging is best effort when a query ranks by meaning (hybrid or semantic
    search). Pages are not a snapshot: a record removed, made private or newly
    embedded between two page requests can repeat or drop a result.
    ``numberMatched`` is exact until the catalog holds more than 5000 usable
    embeddings (those for the current model and configuration); past that it
    counts only the 200 nearest vector matches plus the text matches, so treat
    it as an estimate. A last page with no ``next`` link does not mean every
    semantic match was returned. Matching collections add at most five to
    ``numberMatched``.

    Args:
        q (None | str | Unset): Full-text search query
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        keywords (list[str] | None | Unset): Filter by keywords
        geometry_type (None | str | Unset): Filter by geometry type
        srid (int | None | Unset): Filter by SRID
        source_organization (None | str | Unset): Filter by source organization
        record_type (None | str | Unset): Filter by record type (vector_dataset, raster_dataset)
        date_from (datetime.date | None | Unset): Filter created_at >=
        date_to (datetime.date | None | Unset): Filter created_at <=
        vintage_start (datetime.date | None | Unset): Filter data_vintage_start >=
        vintage_end (datetime.date | None | Unset): Filter data_vintage_end <=
        sort_by (str | Unset): Sort: relevance, date_added, name, last_updated Default:
            'relevance'.
        sort_desc (bool | None | Unset): Sort direction override
        offset (int | Unset): Pagination offset Default: 0.
        limit (int | Unset): Page size. Values above the maximum (200) are clamped to it rather
            than rejected, per OGC API Features Core /req/core/fc-limit-response-1(C). Default: 10.
        filter_ (None | str | Unset): CQL2 filter expression. It can nest at most 50 levels, where
            a run of `AND`s or `OR`s counts as one, and test the geometry at most 20 times. CQL2 text
            takes a geometry collection nested at most 5 levels; CQL2 JSON takes none. In CQL2 JSON, a
            timestamp is a full date, such as `2026-05-01`, or a date and time, such as
            `2026-05-01T12:00:00Z`.
        filter_lang (str | Unset): Filter language: cql2-text or cql2-json Default: 'cql2-text'.
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        exclude_synthetic (bool | Unset): Exclude synthetic/test datasets Default: True.
        spatial_predicate (SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate | Unset):
            Spatial predicate: intersects or within Default: 'intersects'.
        geometry (None | str | Unset): GeoJSON geometry for spatial filter
        collection_id (None | Unset | UUID): Filter by collection membership
        needs_attention (bool | Unset): List only datasets the caller can edit whose source is
            missing or inaccessible or overdue for a refresh, or whose latest refresh failed or was
            blocked. Each result then carries attention_reasons. Anonymous callers get no results.
            Default: False.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[OGCFeatureCollectionResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        q=q,
        bbox=bbox,
        keywords=keywords,
        geometry_type=geometry_type,
        srid=srid,
        source_organization=source_organization,
        record_type=record_type,
        date_from=date_from,
        date_to=date_to,
        vintage_start=vintage_start,
        vintage_end=vintage_end,
        sort_by=sort_by,
        sort_desc=sort_desc,
        offset=offset,
        limit=limit,
        filter_=filter_,
        filter_lang=filter_lang,
        datetime_=datetime_,
        exclude_synthetic=exclude_synthetic,
        spatial_predicate=spatial_predicate,
        geometry=geometry,
        collection_id=collection_id,
        needs_attention=needs_attention,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient | Client,
    q: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    keywords: list[str] | None | Unset = UNSET,
    geometry_type: None | str | Unset = UNSET,
    srid: int | None | Unset = UNSET,
    source_organization: None | str | Unset = UNSET,
    record_type: None | str | Unset = UNSET,
    date_from: datetime.date | None | Unset = UNSET,
    date_to: datetime.date | None | Unset = UNSET,
    vintage_start: datetime.date | None | Unset = UNSET,
    vintage_end: datetime.date | None | Unset = UNSET,
    sort_by: str | Unset = "relevance",
    sort_desc: bool | None | Unset = UNSET,
    offset: int | Unset = 0,
    limit: int | Unset = 10,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    datetime_: None | str | Unset = UNSET,
    exclude_synthetic: bool | Unset = True,
    spatial_predicate: SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate
    | Unset = "intersects",
    geometry: None | str | Unset = UNSET,
    collection_id: None | Unset | UUID = UNSET,
    needs_attention: bool | Unset = False,
) -> OGCFeatureCollectionResponse | ProblemDetail | None:
    """Search datasets

     Search datasets with text, spatial, and faceted filters.

    Paging is best effort when a query ranks by meaning (hybrid or semantic
    search). Pages are not a snapshot: a record removed, made private or newly
    embedded between two page requests can repeat or drop a result.
    ``numberMatched`` is exact until the catalog holds more than 5000 usable
    embeddings (those for the current model and configuration); past that it
    counts only the 200 nearest vector matches plus the text matches, so treat
    it as an estimate. A last page with no ``next`` link does not mean every
    semantic match was returned. Matching collections add at most five to
    ``numberMatched``.

    Args:
        q (None | str | Unset): Full-text search query
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        keywords (list[str] | None | Unset): Filter by keywords
        geometry_type (None | str | Unset): Filter by geometry type
        srid (int | None | Unset): Filter by SRID
        source_organization (None | str | Unset): Filter by source organization
        record_type (None | str | Unset): Filter by record type (vector_dataset, raster_dataset)
        date_from (datetime.date | None | Unset): Filter created_at >=
        date_to (datetime.date | None | Unset): Filter created_at <=
        vintage_start (datetime.date | None | Unset): Filter data_vintage_start >=
        vintage_end (datetime.date | None | Unset): Filter data_vintage_end <=
        sort_by (str | Unset): Sort: relevance, date_added, name, last_updated Default:
            'relevance'.
        sort_desc (bool | None | Unset): Sort direction override
        offset (int | Unset): Pagination offset Default: 0.
        limit (int | Unset): Page size. Values above the maximum (200) are clamped to it rather
            than rejected, per OGC API Features Core /req/core/fc-limit-response-1(C). Default: 10.
        filter_ (None | str | Unset): CQL2 filter expression. It can nest at most 50 levels, where
            a run of `AND`s or `OR`s counts as one, and test the geometry at most 20 times. CQL2 text
            takes a geometry collection nested at most 5 levels; CQL2 JSON takes none. In CQL2 JSON, a
            timestamp is a full date, such as `2026-05-01`, or a date and time, such as
            `2026-05-01T12:00:00Z`.
        filter_lang (str | Unset): Filter language: cql2-text or cql2-json Default: 'cql2-text'.
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        exclude_synthetic (bool | Unset): Exclude synthetic/test datasets Default: True.
        spatial_predicate (SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate | Unset):
            Spatial predicate: intersects or within Default: 'intersects'.
        geometry (None | str | Unset): GeoJSON geometry for spatial filter
        collection_id (None | Unset | UUID): Filter by collection membership
        needs_attention (bool | Unset): List only datasets the caller can edit whose source is
            missing or inaccessible or overdue for a refresh, or whose latest refresh failed or was
            blocked. Each result then carries attention_reasons. Anonymous callers get no results.
            Default: False.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        OGCFeatureCollectionResponse | ProblemDetail
    """

    return sync_detailed(
        client=client,
        q=q,
        bbox=bbox,
        keywords=keywords,
        geometry_type=geometry_type,
        srid=srid,
        source_organization=source_organization,
        record_type=record_type,
        date_from=date_from,
        date_to=date_to,
        vintage_start=vintage_start,
        vintage_end=vintage_end,
        sort_by=sort_by,
        sort_desc=sort_desc,
        offset=offset,
        limit=limit,
        filter_=filter_,
        filter_lang=filter_lang,
        datetime_=datetime_,
        exclude_synthetic=exclude_synthetic,
        spatial_predicate=spatial_predicate,
        geometry=geometry,
        collection_id=collection_id,
        needs_attention=needs_attention,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient | Client,
    q: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    keywords: list[str] | None | Unset = UNSET,
    geometry_type: None | str | Unset = UNSET,
    srid: int | None | Unset = UNSET,
    source_organization: None | str | Unset = UNSET,
    record_type: None | str | Unset = UNSET,
    date_from: datetime.date | None | Unset = UNSET,
    date_to: datetime.date | None | Unset = UNSET,
    vintage_start: datetime.date | None | Unset = UNSET,
    vintage_end: datetime.date | None | Unset = UNSET,
    sort_by: str | Unset = "relevance",
    sort_desc: bool | None | Unset = UNSET,
    offset: int | Unset = 0,
    limit: int | Unset = 10,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    datetime_: None | str | Unset = UNSET,
    exclude_synthetic: bool | Unset = True,
    spatial_predicate: SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate
    | Unset = "intersects",
    geometry: None | str | Unset = UNSET,
    collection_id: None | Unset | UUID = UNSET,
    needs_attention: bool | Unset = False,
) -> Response[OGCFeatureCollectionResponse | ProblemDetail]:
    """Search datasets

     Search datasets with text, spatial, and faceted filters.

    Paging is best effort when a query ranks by meaning (hybrid or semantic
    search). Pages are not a snapshot: a record removed, made private or newly
    embedded between two page requests can repeat or drop a result.
    ``numberMatched`` is exact until the catalog holds more than 5000 usable
    embeddings (those for the current model and configuration); past that it
    counts only the 200 nearest vector matches plus the text matches, so treat
    it as an estimate. A last page with no ``next`` link does not mean every
    semantic match was returned. Matching collections add at most five to
    ``numberMatched``.

    Args:
        q (None | str | Unset): Full-text search query
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        keywords (list[str] | None | Unset): Filter by keywords
        geometry_type (None | str | Unset): Filter by geometry type
        srid (int | None | Unset): Filter by SRID
        source_organization (None | str | Unset): Filter by source organization
        record_type (None | str | Unset): Filter by record type (vector_dataset, raster_dataset)
        date_from (datetime.date | None | Unset): Filter created_at >=
        date_to (datetime.date | None | Unset): Filter created_at <=
        vintage_start (datetime.date | None | Unset): Filter data_vintage_start >=
        vintage_end (datetime.date | None | Unset): Filter data_vintage_end <=
        sort_by (str | Unset): Sort: relevance, date_added, name, last_updated Default:
            'relevance'.
        sort_desc (bool | None | Unset): Sort direction override
        offset (int | Unset): Pagination offset Default: 0.
        limit (int | Unset): Page size. Values above the maximum (200) are clamped to it rather
            than rejected, per OGC API Features Core /req/core/fc-limit-response-1(C). Default: 10.
        filter_ (None | str | Unset): CQL2 filter expression. It can nest at most 50 levels, where
            a run of `AND`s or `OR`s counts as one, and test the geometry at most 20 times. CQL2 text
            takes a geometry collection nested at most 5 levels; CQL2 JSON takes none. In CQL2 JSON, a
            timestamp is a full date, such as `2026-05-01`, or a date and time, such as
            `2026-05-01T12:00:00Z`.
        filter_lang (str | Unset): Filter language: cql2-text or cql2-json Default: 'cql2-text'.
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        exclude_synthetic (bool | Unset): Exclude synthetic/test datasets Default: True.
        spatial_predicate (SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate | Unset):
            Spatial predicate: intersects or within Default: 'intersects'.
        geometry (None | str | Unset): GeoJSON geometry for spatial filter
        collection_id (None | Unset | UUID): Filter by collection membership
        needs_attention (bool | Unset): List only datasets the caller can edit whose source is
            missing or inaccessible or overdue for a refresh, or whose latest refresh failed or was
            blocked. Each result then carries attention_reasons. Anonymous callers get no results.
            Default: False.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[OGCFeatureCollectionResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        q=q,
        bbox=bbox,
        keywords=keywords,
        geometry_type=geometry_type,
        srid=srid,
        source_organization=source_organization,
        record_type=record_type,
        date_from=date_from,
        date_to=date_to,
        vintage_start=vintage_start,
        vintage_end=vintage_end,
        sort_by=sort_by,
        sort_desc=sort_desc,
        offset=offset,
        limit=limit,
        filter_=filter_,
        filter_lang=filter_lang,
        datetime_=datetime_,
        exclude_synthetic=exclude_synthetic,
        spatial_predicate=spatial_predicate,
        geometry=geometry,
        collection_id=collection_id,
        needs_attention=needs_attention,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient | Client,
    q: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    keywords: list[str] | None | Unset = UNSET,
    geometry_type: None | str | Unset = UNSET,
    srid: int | None | Unset = UNSET,
    source_organization: None | str | Unset = UNSET,
    record_type: None | str | Unset = UNSET,
    date_from: datetime.date | None | Unset = UNSET,
    date_to: datetime.date | None | Unset = UNSET,
    vintage_start: datetime.date | None | Unset = UNSET,
    vintage_end: datetime.date | None | Unset = UNSET,
    sort_by: str | Unset = "relevance",
    sort_desc: bool | None | Unset = UNSET,
    offset: int | Unset = 0,
    limit: int | Unset = 10,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    datetime_: None | str | Unset = UNSET,
    exclude_synthetic: bool | Unset = True,
    spatial_predicate: SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate
    | Unset = "intersects",
    geometry: None | str | Unset = UNSET,
    collection_id: None | Unset | UUID = UNSET,
    needs_attention: bool | Unset = False,
) -> OGCFeatureCollectionResponse | ProblemDetail | None:
    """Search datasets

     Search datasets with text, spatial, and faceted filters.

    Paging is best effort when a query ranks by meaning (hybrid or semantic
    search). Pages are not a snapshot: a record removed, made private or newly
    embedded between two page requests can repeat or drop a result.
    ``numberMatched`` is exact until the catalog holds more than 5000 usable
    embeddings (those for the current model and configuration); past that it
    counts only the 200 nearest vector matches plus the text matches, so treat
    it as an estimate. A last page with no ``next`` link does not mean every
    semantic match was returned. Matching collections add at most five to
    ``numberMatched``.

    Args:
        q (None | str | Unset): Full-text search query
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        keywords (list[str] | None | Unset): Filter by keywords
        geometry_type (None | str | Unset): Filter by geometry type
        srid (int | None | Unset): Filter by SRID
        source_organization (None | str | Unset): Filter by source organization
        record_type (None | str | Unset): Filter by record type (vector_dataset, raster_dataset)
        date_from (datetime.date | None | Unset): Filter created_at >=
        date_to (datetime.date | None | Unset): Filter created_at <=
        vintage_start (datetime.date | None | Unset): Filter data_vintage_start >=
        vintage_end (datetime.date | None | Unset): Filter data_vintage_end <=
        sort_by (str | Unset): Sort: relevance, date_added, name, last_updated Default:
            'relevance'.
        sort_desc (bool | None | Unset): Sort direction override
        offset (int | Unset): Pagination offset Default: 0.
        limit (int | Unset): Page size. Values above the maximum (200) are clamped to it rather
            than rejected, per OGC API Features Core /req/core/fc-limit-response-1(C). Default: 10.
        filter_ (None | str | Unset): CQL2 filter expression. It can nest at most 50 levels, where
            a run of `AND`s or `OR`s counts as one, and test the geometry at most 20 times. CQL2 text
            takes a geometry collection nested at most 5 levels; CQL2 JSON takes none. In CQL2 JSON, a
            timestamp is a full date, such as `2026-05-01`, or a date and time, such as
            `2026-05-01T12:00:00Z`.
        filter_lang (str | Unset): Filter language: cql2-text or cql2-json Default: 'cql2-text'.
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        exclude_synthetic (bool | Unset): Exclude synthetic/test datasets Default: True.
        spatial_predicate (SearchDatasetsEndpointSearchDatasetsGetSpatialPredicate | Unset):
            Spatial predicate: intersects or within Default: 'intersects'.
        geometry (None | str | Unset): GeoJSON geometry for spatial filter
        collection_id (None | Unset | UUID): Filter by collection membership
        needs_attention (bool | Unset): List only datasets the caller can edit whose source is
            missing or inaccessible or overdue for a refresh, or whose latest refresh failed or was
            blocked. Each result then carries attention_reasons. Anonymous callers get no results.
            Default: False.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        OGCFeatureCollectionResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            client=client,
            q=q,
            bbox=bbox,
            keywords=keywords,
            geometry_type=geometry_type,
            srid=srid,
            source_organization=source_organization,
            record_type=record_type,
            date_from=date_from,
            date_to=date_to,
            vintage_start=vintage_start,
            vintage_end=vintage_end,
            sort_by=sort_by,
            sort_desc=sort_desc,
            offset=offset,
            limit=limit,
            filter_=filter_,
            filter_lang=filter_lang,
            datetime_=datetime_,
            exclude_synthetic=exclude_synthetic,
            spatial_predicate=spatial_predicate,
            geometry=geometry,
            collection_id=collection_id,
            needs_attention=needs_attention,
        )
    ).parsed
