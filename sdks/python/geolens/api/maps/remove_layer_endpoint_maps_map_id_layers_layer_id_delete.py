from http import HTTPStatus
from typing import Any, cast
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.problem_detail import ProblemDetail
from ...types import Unset
from uuid import UUID
import datetime


def _get_kwargs(
    map_id: UUID,
    layer_id: UUID,
    *,
    expected_updated_at: datetime.datetime | None | Unset = UNSET,
) -> dict[str, Any]:

    params: dict[str, Any] = {}

    json_expected_updated_at: None | str | Unset
    if isinstance(expected_updated_at, Unset):
        json_expected_updated_at = UNSET
    elif isinstance(expected_updated_at, datetime.datetime):
        json_expected_updated_at = expected_updated_at.isoformat()
    else:
        json_expected_updated_at = expected_updated_at
    params["expected_updated_at"] = json_expected_updated_at

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "delete",
        "url": "/maps/{map_id}/layers/{layer_id}".format(
            map_id=quote(str(map_id), safe=""),
            layer_id=quote(str(layer_id), safe=""),
        ),
        "params": params,
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Any | ProblemDetail | None:
    if response.status_code == 204:
        response_204 = cast(Any, None)
        return response_204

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
) -> Response[Any | ProblemDetail]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    map_id: UUID,
    layer_id: UUID,
    *,
    client: AuthenticatedClient,
    expected_updated_at: datetime.datetime | None | Unset = UNSET,
) -> Response[Any | ProblemDetail]:
    """Remove a layer from a map

     Remove a layer from a map.

    Args:
        map_id (UUID):
        layer_id (UUID):
        expected_updated_at (datetime.datetime | None | Unset): The map's `updated_at` the caller
            read. When set and the map has changed since, nothing is written and the answer is 409
            with `detail.code` `stale_write`. Omit it to write unconditionally.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[Any | ProblemDetail]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
        layer_id=layer_id,
        expected_updated_at=expected_updated_at,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    map_id: UUID,
    layer_id: UUID,
    *,
    client: AuthenticatedClient,
    expected_updated_at: datetime.datetime | None | Unset = UNSET,
) -> Any | ProblemDetail | None:
    """Remove a layer from a map

     Remove a layer from a map.

    Args:
        map_id (UUID):
        layer_id (UUID):
        expected_updated_at (datetime.datetime | None | Unset): The map's `updated_at` the caller
            read. When set and the map has changed since, nothing is written and the answer is 409
            with `detail.code` `stale_write`. Omit it to write unconditionally.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Any | ProblemDetail
    """

    return sync_detailed(
        map_id=map_id,
        layer_id=layer_id,
        client=client,
        expected_updated_at=expected_updated_at,
    ).parsed


async def asyncio_detailed(
    map_id: UUID,
    layer_id: UUID,
    *,
    client: AuthenticatedClient,
    expected_updated_at: datetime.datetime | None | Unset = UNSET,
) -> Response[Any | ProblemDetail]:
    """Remove a layer from a map

     Remove a layer from a map.

    Args:
        map_id (UUID):
        layer_id (UUID):
        expected_updated_at (datetime.datetime | None | Unset): The map's `updated_at` the caller
            read. When set and the map has changed since, nothing is written and the answer is 409
            with `detail.code` `stale_write`. Omit it to write unconditionally.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[Any | ProblemDetail]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
        layer_id=layer_id,
        expected_updated_at=expected_updated_at,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    map_id: UUID,
    layer_id: UUID,
    *,
    client: AuthenticatedClient,
    expected_updated_at: datetime.datetime | None | Unset = UNSET,
) -> Any | ProblemDetail | None:
    """Remove a layer from a map

     Remove a layer from a map.

    Args:
        map_id (UUID):
        layer_id (UUID):
        expected_updated_at (datetime.datetime | None | Unset): The map's `updated_at` the caller
            read. When set and the map has changed since, nothing is written and the answer is 409
            with `detail.code` `stale_write`. Omit it to write unconditionally.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Any | ProblemDetail
    """

    return (
        await asyncio_detailed(
            map_id=map_id,
            layer_id=layer_id,
            client=client,
            expected_updated_at=expected_updated_at,
        )
    ).parsed
