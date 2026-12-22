from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.dataset_rows_response import DatasetRowsResponse
from ...models.get_dataset_rows_endpoint_datasets_dataset_id_rows_get_order import (
    GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder,
)
from ...models.problem_detail import ProblemDetail
from ...types import Unset
from uuid import UUID


def _get_kwargs(
    dataset_id: UUID,
    *,
    limit: int | Unset = 50,
    after: int | Unset = 0,
    sort: None | str | Unset = UNSET,
    order: GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset = "asc",
    filter_: None | str | Unset = UNSET,
    gid: int | None | Unset = UNSET,
    with_bbox: bool | Unset = False,
    with_feature_versions: bool | Unset = False,
    x_embed_token: None | str | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}
    if not isinstance(x_embed_token, Unset):
        headers["X-Embed-Token"] = x_embed_token

    params: dict[str, Any] = {}

    params["limit"] = limit

    params["after"] = after

    json_sort: None | str | Unset
    if isinstance(sort, Unset):
        json_sort = UNSET
    else:
        json_sort = sort
    params["sort"] = json_sort

    json_order: str | Unset = UNSET
    if not isinstance(order, Unset):
        json_order = order

    params["order"] = json_order

    json_filter_: None | str | Unset
    if isinstance(filter_, Unset):
        json_filter_ = UNSET
    else:
        json_filter_ = filter_
    params["filter"] = json_filter_

    json_gid: int | None | Unset
    if isinstance(gid, Unset):
        json_gid = UNSET
    else:
        json_gid = gid
    params["gid"] = json_gid

    params["with_bbox"] = with_bbox

    params["with_feature_versions"] = with_feature_versions

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/datasets/{dataset_id}/rows/".format(
            dataset_id=quote(str(dataset_id), safe=""),
        ),
        "params": params,
    }

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> DatasetRowsResponse | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = DatasetRowsResponse.from_dict(response.json())

        return response_200

    if response.status_code == 400:
        response_400 = ProblemDetail.from_dict(response.json())

        return response_400

    if response.status_code == 401:
        response_401 = ProblemDetail.from_dict(response.json())

        return response_401

    if response.status_code == 403:
        response_403 = ProblemDetail.from_dict(response.json())

        return response_403

    if response.status_code == 404:
        response_404 = ProblemDetail.from_dict(response.json())

        return response_404

    if response.status_code == 409:
        response_409 = ProblemDetail.from_dict(response.json())

        return response_409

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
) -> Response[DatasetRowsResponse | ProblemDetail]:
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
    limit: int | Unset = 50,
    after: int | Unset = 0,
    sort: None | str | Unset = UNSET,
    order: GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset = "asc",
    filter_: None | str | Unset = UNSET,
    gid: int | None | Unset = UNSET,
    with_bbox: bool | Unset = False,
    with_feature_versions: bool | Unset = False,
    x_embed_token: None | str | Unset = UNSET,
) -> Response[DatasetRowsResponse | ProblemDetail]:
    """List dataset rows

     Get keyset-paginated rows from a dataset's data table.

    Uses cursor-based pagination: pass ``after`` (the ``next_cursor`` gid) to
    fetch the next page, with or without ``sort``.
    Supports column filtering via query params: ``filter[column_name]=value``.
    An optional CQL2-JSON ``filter`` expression ANDs with them.

    Anonymous callers can read public, published datasets, and a signed-in
    caller reads what their own permissions allow; an embed token that doesn't
    cover the dataset changes neither. This route also answers an
    ``X-Embed-Token`` for datasets in the token's scope while the token's map
    has ``show_attribute_table`` on. That flag only decides whether viewers
    offer the table: tiles, ``features.geojson`` and ``aggregate`` return the
    same allowlisted values to the token either way. Any other caller gets 404.

    A request only the embed token authorizes reads only the columns in the
    dataset's tile column allowlist, when it has one: any other column is
    treated as one the table lacks, in the returned columns, ``sort``,
    ``filter`` and ``filter[column]``. ``gid`` is kept even when the allowlist
    leaves it out: it stays in the rows, in ``sortable_columns`` and, when the
    stored metadata lists it, in ``columns``.

    Args:
        dataset_id (UUID):
        limit (int | Unset):  Default: 50.
        after (int | Unset):  Default: 0.
        sort (None | str | Unset): Column to order rows by, then by gid. NULLs sort last in both
            directions. An unknown or unsortable column returns 400.
        order (GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset): Sort direction;
            applies only with `sort`. Default: 'asc'.
        filter_ (None | str | Unset): Optional CQL2-JSON filter expression (as the OGC items
            route's ``filter-lang=cql2-json``). ANDs with the ``filter[column]`` ILIKE filters;
            malformed expressions and unknown columns return 400.
        gid (int | None | Unset): Return at most the row with this gid, ANDed with `filter` and
            the `filter[column]` filters. The total counts it like a filter.
        with_bbox (bool | Unset): Also return `bboxes`, each row's bounding box in EPSG:4326.
            Default: False.
        with_feature_versions (bool | Unset): Include feature versions for an editor's conditional
            writes. Default: False.
        x_embed_token (None | str | Unset): Optional embed token. This route answers it for
            datasets in the token's scope while the token's map has `show_attribute_table` on. A
            caller who can read the dataset is served by their own permissions whatever the token
            covers.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[DatasetRowsResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        limit=limit,
        after=after,
        sort=sort,
        order=order,
        filter_=filter_,
        gid=gid,
        with_bbox=with_bbox,
        with_feature_versions=with_feature_versions,
        x_embed_token=x_embed_token,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 50,
    after: int | Unset = 0,
    sort: None | str | Unset = UNSET,
    order: GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset = "asc",
    filter_: None | str | Unset = UNSET,
    gid: int | None | Unset = UNSET,
    with_bbox: bool | Unset = False,
    with_feature_versions: bool | Unset = False,
    x_embed_token: None | str | Unset = UNSET,
) -> DatasetRowsResponse | ProblemDetail | None:
    """List dataset rows

     Get keyset-paginated rows from a dataset's data table.

    Uses cursor-based pagination: pass ``after`` (the ``next_cursor`` gid) to
    fetch the next page, with or without ``sort``.
    Supports column filtering via query params: ``filter[column_name]=value``.
    An optional CQL2-JSON ``filter`` expression ANDs with them.

    Anonymous callers can read public, published datasets, and a signed-in
    caller reads what their own permissions allow; an embed token that doesn't
    cover the dataset changes neither. This route also answers an
    ``X-Embed-Token`` for datasets in the token's scope while the token's map
    has ``show_attribute_table`` on. That flag only decides whether viewers
    offer the table: tiles, ``features.geojson`` and ``aggregate`` return the
    same allowlisted values to the token either way. Any other caller gets 404.

    A request only the embed token authorizes reads only the columns in the
    dataset's tile column allowlist, when it has one: any other column is
    treated as one the table lacks, in the returned columns, ``sort``,
    ``filter`` and ``filter[column]``. ``gid`` is kept even when the allowlist
    leaves it out: it stays in the rows, in ``sortable_columns`` and, when the
    stored metadata lists it, in ``columns``.

    Args:
        dataset_id (UUID):
        limit (int | Unset):  Default: 50.
        after (int | Unset):  Default: 0.
        sort (None | str | Unset): Column to order rows by, then by gid. NULLs sort last in both
            directions. An unknown or unsortable column returns 400.
        order (GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset): Sort direction;
            applies only with `sort`. Default: 'asc'.
        filter_ (None | str | Unset): Optional CQL2-JSON filter expression (as the OGC items
            route's ``filter-lang=cql2-json``). ANDs with the ``filter[column]`` ILIKE filters;
            malformed expressions and unknown columns return 400.
        gid (int | None | Unset): Return at most the row with this gid, ANDed with `filter` and
            the `filter[column]` filters. The total counts it like a filter.
        with_bbox (bool | Unset): Also return `bboxes`, each row's bounding box in EPSG:4326.
            Default: False.
        with_feature_versions (bool | Unset): Include feature versions for an editor's conditional
            writes. Default: False.
        x_embed_token (None | str | Unset): Optional embed token. This route answers it for
            datasets in the token's scope while the token's map has `show_attribute_table` on. A
            caller who can read the dataset is served by their own permissions whatever the token
            covers.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        DatasetRowsResponse | ProblemDetail
    """

    return sync_detailed(
        dataset_id=dataset_id,
        client=client,
        limit=limit,
        after=after,
        sort=sort,
        order=order,
        filter_=filter_,
        gid=gid,
        with_bbox=with_bbox,
        with_feature_versions=with_feature_versions,
        x_embed_token=x_embed_token,
    ).parsed


async def asyncio_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 50,
    after: int | Unset = 0,
    sort: None | str | Unset = UNSET,
    order: GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset = "asc",
    filter_: None | str | Unset = UNSET,
    gid: int | None | Unset = UNSET,
    with_bbox: bool | Unset = False,
    with_feature_versions: bool | Unset = False,
    x_embed_token: None | str | Unset = UNSET,
) -> Response[DatasetRowsResponse | ProblemDetail]:
    """List dataset rows

     Get keyset-paginated rows from a dataset's data table.

    Uses cursor-based pagination: pass ``after`` (the ``next_cursor`` gid) to
    fetch the next page, with or without ``sort``.
    Supports column filtering via query params: ``filter[column_name]=value``.
    An optional CQL2-JSON ``filter`` expression ANDs with them.

    Anonymous callers can read public, published datasets, and a signed-in
    caller reads what their own permissions allow; an embed token that doesn't
    cover the dataset changes neither. This route also answers an
    ``X-Embed-Token`` for datasets in the token's scope while the token's map
    has ``show_attribute_table`` on. That flag only decides whether viewers
    offer the table: tiles, ``features.geojson`` and ``aggregate`` return the
    same allowlisted values to the token either way. Any other caller gets 404.

    A request only the embed token authorizes reads only the columns in the
    dataset's tile column allowlist, when it has one: any other column is
    treated as one the table lacks, in the returned columns, ``sort``,
    ``filter`` and ``filter[column]``. ``gid`` is kept even when the allowlist
    leaves it out: it stays in the rows, in ``sortable_columns`` and, when the
    stored metadata lists it, in ``columns``.

    Args:
        dataset_id (UUID):
        limit (int | Unset):  Default: 50.
        after (int | Unset):  Default: 0.
        sort (None | str | Unset): Column to order rows by, then by gid. NULLs sort last in both
            directions. An unknown or unsortable column returns 400.
        order (GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset): Sort direction;
            applies only with `sort`. Default: 'asc'.
        filter_ (None | str | Unset): Optional CQL2-JSON filter expression (as the OGC items
            route's ``filter-lang=cql2-json``). ANDs with the ``filter[column]`` ILIKE filters;
            malformed expressions and unknown columns return 400.
        gid (int | None | Unset): Return at most the row with this gid, ANDed with `filter` and
            the `filter[column]` filters. The total counts it like a filter.
        with_bbox (bool | Unset): Also return `bboxes`, each row's bounding box in EPSG:4326.
            Default: False.
        with_feature_versions (bool | Unset): Include feature versions for an editor's conditional
            writes. Default: False.
        x_embed_token (None | str | Unset): Optional embed token. This route answers it for
            datasets in the token's scope while the token's map has `show_attribute_table` on. A
            caller who can read the dataset is served by their own permissions whatever the token
            covers.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[DatasetRowsResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        limit=limit,
        after=after,
        sort=sort,
        order=order,
        filter_=filter_,
        gid=gid,
        with_bbox=with_bbox,
        with_feature_versions=with_feature_versions,
        x_embed_token=x_embed_token,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient | Client,
    limit: int | Unset = 50,
    after: int | Unset = 0,
    sort: None | str | Unset = UNSET,
    order: GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset = "asc",
    filter_: None | str | Unset = UNSET,
    gid: int | None | Unset = UNSET,
    with_bbox: bool | Unset = False,
    with_feature_versions: bool | Unset = False,
    x_embed_token: None | str | Unset = UNSET,
) -> DatasetRowsResponse | ProblemDetail | None:
    """List dataset rows

     Get keyset-paginated rows from a dataset's data table.

    Uses cursor-based pagination: pass ``after`` (the ``next_cursor`` gid) to
    fetch the next page, with or without ``sort``.
    Supports column filtering via query params: ``filter[column_name]=value``.
    An optional CQL2-JSON ``filter`` expression ANDs with them.

    Anonymous callers can read public, published datasets, and a signed-in
    caller reads what their own permissions allow; an embed token that doesn't
    cover the dataset changes neither. This route also answers an
    ``X-Embed-Token`` for datasets in the token's scope while the token's map
    has ``show_attribute_table`` on. That flag only decides whether viewers
    offer the table: tiles, ``features.geojson`` and ``aggregate`` return the
    same allowlisted values to the token either way. Any other caller gets 404.

    A request only the embed token authorizes reads only the columns in the
    dataset's tile column allowlist, when it has one: any other column is
    treated as one the table lacks, in the returned columns, ``sort``,
    ``filter`` and ``filter[column]``. ``gid`` is kept even when the allowlist
    leaves it out: it stays in the rows, in ``sortable_columns`` and, when the
    stored metadata lists it, in ``columns``.

    Args:
        dataset_id (UUID):
        limit (int | Unset):  Default: 50.
        after (int | Unset):  Default: 0.
        sort (None | str | Unset): Column to order rows by, then by gid. NULLs sort last in both
            directions. An unknown or unsortable column returns 400.
        order (GetDatasetRowsEndpointDatasetsDatasetIdRowsGetOrder | Unset): Sort direction;
            applies only with `sort`. Default: 'asc'.
        filter_ (None | str | Unset): Optional CQL2-JSON filter expression (as the OGC items
            route's ``filter-lang=cql2-json``). ANDs with the ``filter[column]`` ILIKE filters;
            malformed expressions and unknown columns return 400.
        gid (int | None | Unset): Return at most the row with this gid, ANDed with `filter` and
            the `filter[column]` filters. The total counts it like a filter.
        with_bbox (bool | Unset): Also return `bboxes`, each row's bounding box in EPSG:4326.
            Default: False.
        with_feature_versions (bool | Unset): Include feature versions for an editor's conditional
            writes. Default: False.
        x_embed_token (None | str | Unset): Optional embed token. This route answers it for
            datasets in the token's scope while the token's map has `show_attribute_table` on. A
            caller who can read the dataset is served by their own permissions whatever the token
            covers.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        DatasetRowsResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            dataset_id=dataset_id,
            client=client,
            limit=limit,
            after=after,
            sort=sort,
            order=order,
            filter_=filter_,
            gid=gid,
            with_bbox=with_bbox,
            with_feature_versions=with_feature_versions,
            x_embed_token=x_embed_token,
        )
    ).parsed
