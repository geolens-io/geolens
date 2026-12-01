from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.get_collection_items_collections_dataset_id_items_get_ogc_feature_items_response import (
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse,
)
from ...models.get_collection_items_collections_dataset_id_items_get_response_202 import (
    GetCollectionItemsCollectionsDatasetIdItemsGetResponse202,
)
from ...models.problem_detail import ProblemDetail
from ...types import Unset
from uuid import UUID


def _get_kwargs(
    dataset_id: UUID,
    *,
    limit: int | Unset = 10,
    offset: int | Unset = 0,
    startindex: int | None | Unset = UNSET,
    after_gid: int | None | Unset = UNSET,
    sortby: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    datetime_: None | str | Unset = UNSET,
    f: None | str | Unset = UNSET,
    include_geometry: bool | Unset = True,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    filter_crs: None | str | Unset = UNSET,
    crs: None | str | Unset = UNSET,
    bbox_crs: None | str | Unset = UNSET,
) -> dict[str, Any]:

    params: dict[str, Any] = {}

    params["limit"] = limit

    params["offset"] = offset

    json_startindex: int | None | Unset
    if isinstance(startindex, Unset):
        json_startindex = UNSET
    else:
        json_startindex = startindex
    params["startindex"] = json_startindex

    json_after_gid: int | None | Unset
    if isinstance(after_gid, Unset):
        json_after_gid = UNSET
    else:
        json_after_gid = after_gid
    params["after_gid"] = json_after_gid

    json_sortby: None | str | Unset
    if isinstance(sortby, Unset):
        json_sortby = UNSET
    else:
        json_sortby = sortby
    params["sortby"] = json_sortby

    json_bbox: None | str | Unset
    if isinstance(bbox, Unset):
        json_bbox = UNSET
    else:
        json_bbox = bbox
    params["bbox"] = json_bbox

    json_datetime_: None | str | Unset
    if isinstance(datetime_, Unset):
        json_datetime_ = UNSET
    else:
        json_datetime_ = datetime_
    params["datetime"] = json_datetime_

    json_f: None | str | Unset
    if isinstance(f, Unset):
        json_f = UNSET
    else:
        json_f = f
    params["f"] = json_f

    params["include_geometry"] = include_geometry

    json_filter_: None | str | Unset
    if isinstance(filter_, Unset):
        json_filter_ = UNSET
    else:
        json_filter_ = filter_
    params["filter"] = json_filter_

    params["filter-lang"] = filter_lang

    json_filter_crs: None | str | Unset
    if isinstance(filter_crs, Unset):
        json_filter_crs = UNSET
    else:
        json_filter_crs = filter_crs
    params["filter-crs"] = json_filter_crs

    json_crs: None | str | Unset
    if isinstance(crs, Unset):
        json_crs = UNSET
    else:
        json_crs = crs
    params["crs"] = json_crs

    json_bbox_crs: None | str | Unset
    if isinstance(bbox_crs, Unset):
        json_bbox_crs = UNSET
    else:
        json_bbox_crs = bbox_crs
    params["bbox-crs"] = json_bbox_crs

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/collections/{dataset_id}/items".format(
            dataset_id=quote(str(dataset_id), safe=""),
        ),
        "params": params,
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> (
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse
    | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202
    | ProblemDetail
    | None
):
    if response.status_code == 200:
        response_200 = GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse.from_dict(
            response.json()
        )

        return response_200

    if response.status_code == 202:
        response_202 = (
            GetCollectionItemsCollectionsDatasetIdItemsGetResponse202.from_dict(
                response.json()
            )
        )

        return response_202

    if response.status_code == 400:
        response_400 = ProblemDetail.from_dict(response.json())

        return response_400

    if response.status_code == 401:
        response_401 = ProblemDetail.from_dict(response.json())

        return response_401

    if response.status_code == 404:
        response_404 = ProblemDetail.from_dict(response.json())

        return response_404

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
) -> Response[
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse
    | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202
    | ProblemDetail
]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 10,
    offset: int | Unset = 0,
    startindex: int | None | Unset = UNSET,
    after_gid: int | None | Unset = UNSET,
    sortby: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    datetime_: None | str | Unset = UNSET,
    f: None | str | Unset = UNSET,
    include_geometry: bool | Unset = True,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    filter_crs: None | str | Unset = UNSET,
    crs: None | str | Unset = UNSET,
    bbox_crs: None | str | Unset = UNSET,
) -> Response[
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse
    | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202
    | ProblemDetail
]:
    r"""List OGC features

     OGC API Features items endpoint -- returns GeoJSON FeatureCollection for a dataset.

    Note: a well-formed ``datetime`` is accepted per OGC API Features Core but
    acts as a no-op for per-dataset feature queries.  Per-dataset feature
    tables contain user-uploaded data with no standard temporal column, so the
    spec provision \"if the collection does not include temporal information,
    the datetime parameter SHALL be ignored\" applies (OGC 17-069r4 §7.15.5).
    A malformed ``datetime`` is refused with 400.

    Args:
        dataset_id (UUID):
        limit (int | Unset): Page size for bulk GeoJSON export. The maximum is an admin-
            configurable ceiling (default 5000; Network settings tab, `ogc_items_max_page_size`)
            rather than the 200 used by offset-paged list endpoints, because this route pages via the
            constant-time `after_gid` keyset cursor. Per OGC API Features Core /req/core/fc-limit-
            response-1(C) a value above the ceiling is clamped to it, not rejected. Default: 10.
        offset (int | Unset): Legacy offset-based pagination. Prefer `after_gid` keyset cursor
            (via the `next` link) — offset is retained for backward compatibility but is O(N) at high
            values. Default: 0.
        startindex (int | None | Unset): Alias of `offset`, the name ArcGIS clients send. When
            both are given, a non-zero `offset` must equal it.
        after_gid (int | None | Unset): Keyset cursor: returns features with gid > after_gid. The
            preferred pagination path; use the rel=next link for follow-up pages. Not accepted with
            `sortby`, whose pages use `offset`.
        sortby (None | str | Unset): Comma-separated properties to order the features by, each
            ascending or prefixed with `-` for descending. A leading `+` or space reads as ascending,
            so an unencoded `+` works. The sortable properties are `id`, the feature id, and the
            collection's queryables other than geometry; a queryable named `id` takes its place, while
            an `id` property that isn't queryable, such as a JSON column, leaves `id` sorting by the
            feature id. Any other name is refused with 400. Features with equal keys are ordered by
            id, NULLs sort last in both directions, and pages link by `offset`. A collection whose
            source isn't a table with a unique feature id, such as a registered view or materialized
            view, refuses `sortby` with 400. Deprecated: until 2027-03-05, on a collection whose table
            has a column named `sortby` this parameter still filters that column for equality and
            doesn't sort. Filter it with CQL2 instead: `filter=sortby = 'value'` for text,
            `filter=sortby = 42` for a number.
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        f (None | str | Unset):
        include_geometry (bool | Unset): Include geometry in response. Set to false for attribute-
            only queries. Default: True.
        filter_ (None | str | Unset): CQL2 filter expression evaluated server-side against this
            collection's OGC Features Part 3 queryables document. Combines with bbox and property
            filters by AND.
        filter_lang (str | Unset): Filter language: cql2-text (default) or cql2-json. Default:
            'cql2-text'.
        filter_crs (None | str | Unset): CRS of filter geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84) is supported.
        crs (None | str | Unset): CRS of the returned geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84, its https form or [OGC:CRS84]) is
            supported; any other value is refused with 400.
        bbox_crs (None | str | Unset): CRS of `bbox`. Only CRS84 is supported, as for `crs`.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202 | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        limit=limit,
        offset=offset,
        startindex=startindex,
        after_gid=after_gid,
        sortby=sortby,
        bbox=bbox,
        datetime_=datetime_,
        f=f,
        include_geometry=include_geometry,
        filter_=filter_,
        filter_lang=filter_lang,
        filter_crs=filter_crs,
        crs=crs,
        bbox_crs=bbox_crs,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 10,
    offset: int | Unset = 0,
    startindex: int | None | Unset = UNSET,
    after_gid: int | None | Unset = UNSET,
    sortby: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    datetime_: None | str | Unset = UNSET,
    f: None | str | Unset = UNSET,
    include_geometry: bool | Unset = True,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    filter_crs: None | str | Unset = UNSET,
    crs: None | str | Unset = UNSET,
    bbox_crs: None | str | Unset = UNSET,
) -> (
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse
    | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202
    | ProblemDetail
    | None
):
    r"""List OGC features

     OGC API Features items endpoint -- returns GeoJSON FeatureCollection for a dataset.

    Note: a well-formed ``datetime`` is accepted per OGC API Features Core but
    acts as a no-op for per-dataset feature queries.  Per-dataset feature
    tables contain user-uploaded data with no standard temporal column, so the
    spec provision \"if the collection does not include temporal information,
    the datetime parameter SHALL be ignored\" applies (OGC 17-069r4 §7.15.5).
    A malformed ``datetime`` is refused with 400.

    Args:
        dataset_id (UUID):
        limit (int | Unset): Page size for bulk GeoJSON export. The maximum is an admin-
            configurable ceiling (default 5000; Network settings tab, `ogc_items_max_page_size`)
            rather than the 200 used by offset-paged list endpoints, because this route pages via the
            constant-time `after_gid` keyset cursor. Per OGC API Features Core /req/core/fc-limit-
            response-1(C) a value above the ceiling is clamped to it, not rejected. Default: 10.
        offset (int | Unset): Legacy offset-based pagination. Prefer `after_gid` keyset cursor
            (via the `next` link) — offset is retained for backward compatibility but is O(N) at high
            values. Default: 0.
        startindex (int | None | Unset): Alias of `offset`, the name ArcGIS clients send. When
            both are given, a non-zero `offset` must equal it.
        after_gid (int | None | Unset): Keyset cursor: returns features with gid > after_gid. The
            preferred pagination path; use the rel=next link for follow-up pages. Not accepted with
            `sortby`, whose pages use `offset`.
        sortby (None | str | Unset): Comma-separated properties to order the features by, each
            ascending or prefixed with `-` for descending. A leading `+` or space reads as ascending,
            so an unencoded `+` works. The sortable properties are `id`, the feature id, and the
            collection's queryables other than geometry; a queryable named `id` takes its place, while
            an `id` property that isn't queryable, such as a JSON column, leaves `id` sorting by the
            feature id. Any other name is refused with 400. Features with equal keys are ordered by
            id, NULLs sort last in both directions, and pages link by `offset`. A collection whose
            source isn't a table with a unique feature id, such as a registered view or materialized
            view, refuses `sortby` with 400. Deprecated: until 2027-03-05, on a collection whose table
            has a column named `sortby` this parameter still filters that column for equality and
            doesn't sort. Filter it with CQL2 instead: `filter=sortby = 'value'` for text,
            `filter=sortby = 42` for a number.
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        f (None | str | Unset):
        include_geometry (bool | Unset): Include geometry in response. Set to false for attribute-
            only queries. Default: True.
        filter_ (None | str | Unset): CQL2 filter expression evaluated server-side against this
            collection's OGC Features Part 3 queryables document. Combines with bbox and property
            filters by AND.
        filter_lang (str | Unset): Filter language: cql2-text (default) or cql2-json. Default:
            'cql2-text'.
        filter_crs (None | str | Unset): CRS of filter geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84) is supported.
        crs (None | str | Unset): CRS of the returned geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84, its https form or [OGC:CRS84]) is
            supported; any other value is refused with 400.
        bbox_crs (None | str | Unset): CRS of `bbox`. Only CRS84 is supported, as for `crs`.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202 | ProblemDetail
    """

    return sync_detailed(
        dataset_id=dataset_id,
        client=client,
        limit=limit,
        offset=offset,
        startindex=startindex,
        after_gid=after_gid,
        sortby=sortby,
        bbox=bbox,
        datetime_=datetime_,
        f=f,
        include_geometry=include_geometry,
        filter_=filter_,
        filter_lang=filter_lang,
        filter_crs=filter_crs,
        crs=crs,
        bbox_crs=bbox_crs,
    ).parsed


async def asyncio_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 10,
    offset: int | Unset = 0,
    startindex: int | None | Unset = UNSET,
    after_gid: int | None | Unset = UNSET,
    sortby: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    datetime_: None | str | Unset = UNSET,
    f: None | str | Unset = UNSET,
    include_geometry: bool | Unset = True,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    filter_crs: None | str | Unset = UNSET,
    crs: None | str | Unset = UNSET,
    bbox_crs: None | str | Unset = UNSET,
) -> Response[
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse
    | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202
    | ProblemDetail
]:
    r"""List OGC features

     OGC API Features items endpoint -- returns GeoJSON FeatureCollection for a dataset.

    Note: a well-formed ``datetime`` is accepted per OGC API Features Core but
    acts as a no-op for per-dataset feature queries.  Per-dataset feature
    tables contain user-uploaded data with no standard temporal column, so the
    spec provision \"if the collection does not include temporal information,
    the datetime parameter SHALL be ignored\" applies (OGC 17-069r4 §7.15.5).
    A malformed ``datetime`` is refused with 400.

    Args:
        dataset_id (UUID):
        limit (int | Unset): Page size for bulk GeoJSON export. The maximum is an admin-
            configurable ceiling (default 5000; Network settings tab, `ogc_items_max_page_size`)
            rather than the 200 used by offset-paged list endpoints, because this route pages via the
            constant-time `after_gid` keyset cursor. Per OGC API Features Core /req/core/fc-limit-
            response-1(C) a value above the ceiling is clamped to it, not rejected. Default: 10.
        offset (int | Unset): Legacy offset-based pagination. Prefer `after_gid` keyset cursor
            (via the `next` link) — offset is retained for backward compatibility but is O(N) at high
            values. Default: 0.
        startindex (int | None | Unset): Alias of `offset`, the name ArcGIS clients send. When
            both are given, a non-zero `offset` must equal it.
        after_gid (int | None | Unset): Keyset cursor: returns features with gid > after_gid. The
            preferred pagination path; use the rel=next link for follow-up pages. Not accepted with
            `sortby`, whose pages use `offset`.
        sortby (None | str | Unset): Comma-separated properties to order the features by, each
            ascending or prefixed with `-` for descending. A leading `+` or space reads as ascending,
            so an unencoded `+` works. The sortable properties are `id`, the feature id, and the
            collection's queryables other than geometry; a queryable named `id` takes its place, while
            an `id` property that isn't queryable, such as a JSON column, leaves `id` sorting by the
            feature id. Any other name is refused with 400. Features with equal keys are ordered by
            id, NULLs sort last in both directions, and pages link by `offset`. A collection whose
            source isn't a table with a unique feature id, such as a registered view or materialized
            view, refuses `sortby` with 400. Deprecated: until 2027-03-05, on a collection whose table
            has a column named `sortby` this parameter still filters that column for equality and
            doesn't sort. Filter it with CQL2 instead: `filter=sortby = 'value'` for text,
            `filter=sortby = 42` for a number.
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        f (None | str | Unset):
        include_geometry (bool | Unset): Include geometry in response. Set to false for attribute-
            only queries. Default: True.
        filter_ (None | str | Unset): CQL2 filter expression evaluated server-side against this
            collection's OGC Features Part 3 queryables document. Combines with bbox and property
            filters by AND.
        filter_lang (str | Unset): Filter language: cql2-text (default) or cql2-json. Default:
            'cql2-text'.
        filter_crs (None | str | Unset): CRS of filter geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84) is supported.
        crs (None | str | Unset): CRS of the returned geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84, its https form or [OGC:CRS84]) is
            supported; any other value is refused with 400.
        bbox_crs (None | str | Unset): CRS of `bbox`. Only CRS84 is supported, as for `crs`.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202 | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        limit=limit,
        offset=offset,
        startindex=startindex,
        after_gid=after_gid,
        sortby=sortby,
        bbox=bbox,
        datetime_=datetime_,
        f=f,
        include_geometry=include_geometry,
        filter_=filter_,
        filter_lang=filter_lang,
        filter_crs=filter_crs,
        crs=crs,
        bbox_crs=bbox_crs,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 10,
    offset: int | Unset = 0,
    startindex: int | None | Unset = UNSET,
    after_gid: int | None | Unset = UNSET,
    sortby: None | str | Unset = UNSET,
    bbox: None | str | Unset = UNSET,
    datetime_: None | str | Unset = UNSET,
    f: None | str | Unset = UNSET,
    include_geometry: bool | Unset = True,
    filter_: None | str | Unset = UNSET,
    filter_lang: str | Unset = "cql2-text",
    filter_crs: None | str | Unset = UNSET,
    crs: None | str | Unset = UNSET,
    bbox_crs: None | str | Unset = UNSET,
) -> (
    GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse
    | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202
    | ProblemDetail
    | None
):
    r"""List OGC features

     OGC API Features items endpoint -- returns GeoJSON FeatureCollection for a dataset.

    Note: a well-formed ``datetime`` is accepted per OGC API Features Core but
    acts as a no-op for per-dataset feature queries.  Per-dataset feature
    tables contain user-uploaded data with no standard temporal column, so the
    spec provision \"if the collection does not include temporal information,
    the datetime parameter SHALL be ignored\" applies (OGC 17-069r4 §7.15.5).
    A malformed ``datetime`` is refused with 400.

    Args:
        dataset_id (UUID):
        limit (int | Unset): Page size for bulk GeoJSON export. The maximum is an admin-
            configurable ceiling (default 5000; Network settings tab, `ogc_items_max_page_size`)
            rather than the 200 used by offset-paged list endpoints, because this route pages via the
            constant-time `after_gid` keyset cursor. Per OGC API Features Core /req/core/fc-limit-
            response-1(C) a value above the ceiling is clamped to it, not rejected. Default: 10.
        offset (int | Unset): Legacy offset-based pagination. Prefer `after_gid` keyset cursor
            (via the `next` link) — offset is retained for backward compatibility but is O(N) at high
            values. Default: 0.
        startindex (int | None | Unset): Alias of `offset`, the name ArcGIS clients send. When
            both are given, a non-zero `offset` must equal it.
        after_gid (int | None | Unset): Keyset cursor: returns features with gid > after_gid. The
            preferred pagination path; use the rel=next link for follow-up pages. Not accepted with
            `sortby`, whose pages use `offset`.
        sortby (None | str | Unset): Comma-separated properties to order the features by, each
            ascending or prefixed with `-` for descending. A leading `+` or space reads as ascending,
            so an unencoded `+` works. The sortable properties are `id`, the feature id, and the
            collection's queryables other than geometry; a queryable named `id` takes its place, while
            an `id` property that isn't queryable, such as a JSON column, leaves `id` sorting by the
            feature id. Any other name is refused with 400. Features with equal keys are ordered by
            id, NULLs sort last in both directions, and pages link by `offset`. A collection whose
            source isn't a table with a unique feature id, such as a registered view or materialized
            view, refuses `sortby` with 400. Deprecated: until 2027-03-05, on a collection whose table
            has a column named `sortby` this parameter still filters that column for equality and
            doesn't sort. Filter it with CQL2 instead: `filter=sortby = 'value'` for text,
            `filter=sortby = 42` for a number.
        bbox (None | str | Unset): Bounding box: minx,miny,maxx,maxy
        datetime_ (None | str | Unset): OGC datetime interval: instant, start/end, ../end,
            start/..
        f (None | str | Unset):
        include_geometry (bool | Unset): Include geometry in response. Set to false for attribute-
            only queries. Default: True.
        filter_ (None | str | Unset): CQL2 filter expression evaluated server-side against this
            collection's OGC Features Part 3 queryables document. Combines with bbox and property
            filters by AND.
        filter_lang (str | Unset): Filter language: cql2-text (default) or cql2-json. Default:
            'cql2-text'.
        filter_crs (None | str | Unset): CRS of filter geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84) is supported.
        crs (None | str | Unset): CRS of the returned geometries. Only CRS84
            (http://www.opengis.net/def/crs/OGC/1.3/CRS84, its https form or [OGC:CRS84]) is
            supported; any other value is refused with 400.
        bbox_crs (None | str | Unset): CRS of `bbox`. Only CRS84 is supported, as for `crs`.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        GetCollectionItemsCollectionsDatasetIdItemsGetOGCFeatureItemsResponse | GetCollectionItemsCollectionsDatasetIdItemsGetResponse202 | ProblemDetail
    """

    return (
        await asyncio_detailed(
            dataset_id=dataset_id,
            client=client,
            limit=limit,
            offset=offset,
            startindex=startindex,
            after_gid=after_gid,
            sortby=sortby,
            bbox=bbox,
            datetime_=datetime_,
            f=f,
            include_geometry=include_geometry,
            filter_=filter_,
            filter_lang=filter_lang,
            filter_crs=filter_crs,
            crs=crs,
            bbox_crs=bbox_crs,
        )
    ).parsed
