from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.embed_token_created_response import EmbedTokenCreatedResponse
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    map_id: UUID,
    token_id: UUID,
) -> dict[str, Any]:

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/maps/{map_id}/embed-tokens/{token_id}/rotate/".format(
            map_id=quote(str(map_id), safe=""),
            token_id=quote(str(token_id), safe=""),
        ),
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> EmbedTokenCreatedResponse | ProblemDetail | None:
    if response.status_code == 201:
        response_201 = EmbedTokenCreatedResponse.from_dict(response.json())

        return response_201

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
) -> Response[EmbedTokenCreatedResponse | ProblemDetail]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    map_id: UUID,
    token_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[EmbedTokenCreatedResponse | ProblemDetail]:
    """Rotate an embed token

     Replace an active embed token with one that keeps its name and allowed origins.

    The new token lasts 30 days. Rotated by the account that created the old
    one, it covers the map's current layers. Rotated by anyone else, it stays
    that creator's token and covers no layer the old one didn't, and the
    rotation answers 409 when that creator can no longer sign in. The old one
    stops working in the same transaction, and a refused rotation leaves it as
    it was.

    Args:
        map_id (UUID):
        token_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[EmbedTokenCreatedResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
        token_id=token_id,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    map_id: UUID,
    token_id: UUID,
    *,
    client: AuthenticatedClient,
) -> EmbedTokenCreatedResponse | ProblemDetail | None:
    """Rotate an embed token

     Replace an active embed token with one that keeps its name and allowed origins.

    The new token lasts 30 days. Rotated by the account that created the old
    one, it covers the map's current layers. Rotated by anyone else, it stays
    that creator's token and covers no layer the old one didn't, and the
    rotation answers 409 when that creator can no longer sign in. The old one
    stops working in the same transaction, and a refused rotation leaves it as
    it was.

    Args:
        map_id (UUID):
        token_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        EmbedTokenCreatedResponse | ProblemDetail
    """

    return sync_detailed(
        map_id=map_id,
        token_id=token_id,
        client=client,
    ).parsed


async def asyncio_detailed(
    map_id: UUID,
    token_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[EmbedTokenCreatedResponse | ProblemDetail]:
    """Rotate an embed token

     Replace an active embed token with one that keeps its name and allowed origins.

    The new token lasts 30 days. Rotated by the account that created the old
    one, it covers the map's current layers. Rotated by anyone else, it stays
    that creator's token and covers no layer the old one didn't, and the
    rotation answers 409 when that creator can no longer sign in. The old one
    stops working in the same transaction, and a refused rotation leaves it as
    it was.

    Args:
        map_id (UUID):
        token_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[EmbedTokenCreatedResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
        token_id=token_id,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    map_id: UUID,
    token_id: UUID,
    *,
    client: AuthenticatedClient,
) -> EmbedTokenCreatedResponse | ProblemDetail | None:
    """Rotate an embed token

     Replace an active embed token with one that keeps its name and allowed origins.

    The new token lasts 30 days. Rotated by the account that created the old
    one, it covers the map's current layers. Rotated by anyone else, it stays
    that creator's token and covers no layer the old one didn't, and the
    rotation answers 409 when that creator can no longer sign in. The old one
    stops working in the same transaction, and a refused rotation leaves it as
    it was.

    Args:
        map_id (UUID):
        token_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        EmbedTokenCreatedResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            map_id=map_id,
            token_id=token_id,
            client=client,
        )
    ).parsed
