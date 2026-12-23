from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.problem_detail import ProblemDetail
from ...models.share_token_rotated_response import ShareTokenRotatedResponse
from uuid import UUID


def _get_kwargs(
    map_id: UUID,
) -> dict[str, Any]:

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/maps/{map_id}/share/rotate/".format(
            map_id=quote(str(map_id), safe=""),
        ),
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ProblemDetail | ShareTokenRotatedResponse | None:
    if response.status_code == 200:
        response_200 = ShareTokenRotatedResponse.from_dict(response.json())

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
) -> Response[ProblemDetail | ShareTokenRotatedResponse]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    map_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[ProblemDetail | ShareTokenRotatedResponse]:
    """Rotate a map share link

     Replace a public map's active share link and, if it has one, its active embed token.

    The link keeps an expiry that hasn't passed and loses one that has. The embed
    token is replaced as rotating it alone would replace it: the new one keeps its
    name and allowed origins and lasts 30 days. The old tokens stop working in the
    same transaction, and a refused rotation leaves both as they were.

    Args:
        map_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | ShareTokenRotatedResponse]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    map_id: UUID,
    *,
    client: AuthenticatedClient,
) -> ProblemDetail | ShareTokenRotatedResponse | None:
    """Rotate a map share link

     Replace a public map's active share link and, if it has one, its active embed token.

    The link keeps an expiry that hasn't passed and loses one that has. The embed
    token is replaced as rotating it alone would replace it: the new one keeps its
    name and allowed origins and lasts 30 days. The old tokens stop working in the
    same transaction, and a refused rotation leaves both as they were.

    Args:
        map_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | ShareTokenRotatedResponse
    """

    return sync_detailed(
        map_id=map_id,
        client=client,
    ).parsed


async def asyncio_detailed(
    map_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[ProblemDetail | ShareTokenRotatedResponse]:
    """Rotate a map share link

     Replace a public map's active share link and, if it has one, its active embed token.

    The link keeps an expiry that hasn't passed and loses one that has. The embed
    token is replaced as rotating it alone would replace it: the new one keeps its
    name and allowed origins and lasts 30 days. The old tokens stop working in the
    same transaction, and a refused rotation leaves both as they were.

    Args:
        map_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | ShareTokenRotatedResponse]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    map_id: UUID,
    *,
    client: AuthenticatedClient,
) -> ProblemDetail | ShareTokenRotatedResponse | None:
    """Rotate a map share link

     Replace a public map's active share link and, if it has one, its active embed token.

    The link keeps an expiry that hasn't passed and loses one that has. The embed
    token is replaced as rotating it alone would replace it: the new one keeps its
    name and allowed origins and lasts 30 days. The old tokens stop working in the
    same transaction, and a refused rotation leaves both as they were.

    Args:
        map_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | ShareTokenRotatedResponse
    """

    return (
        await asyncio_detailed(
            map_id=map_id,
            client=client,
        )
    ).parsed
