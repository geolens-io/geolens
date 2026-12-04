from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.embed_token_response import EmbedTokenResponse
from ...models.embed_token_update import EmbedTokenUpdate
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    map_id: UUID,
    token_id: UUID,
    *,
    body: EmbedTokenUpdate,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "patch",
        "url": "/maps/{map_id}/embed-tokens/{token_id}/".format(
            map_id=quote(str(map_id), safe=""),
            token_id=quote(str(token_id), safe=""),
        ),
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> EmbedTokenResponse | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = EmbedTokenResponse.from_dict(response.json())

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
) -> Response[EmbedTokenResponse | ProblemDetail]:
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
    body: EmbedTokenUpdate,
) -> Response[EmbedTokenResponse | ProblemDetail]:
    """Update an embed token

     Update embed token allowed_origins.

    Null or an empty list clears restrictions; omitting the field leaves them
    unchanged. Non-empty origin restrictions require advanced sharing controls.

    Args:
        map_id (UUID):
        token_id (UUID):
        body (EmbedTokenUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[EmbedTokenResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
        token_id=token_id,
        body=body,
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
    body: EmbedTokenUpdate,
) -> EmbedTokenResponse | ProblemDetail | None:
    """Update an embed token

     Update embed token allowed_origins.

    Null or an empty list clears restrictions; omitting the field leaves them
    unchanged. Non-empty origin restrictions require advanced sharing controls.

    Args:
        map_id (UUID):
        token_id (UUID):
        body (EmbedTokenUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        EmbedTokenResponse | ProblemDetail
    """

    return sync_detailed(
        map_id=map_id,
        token_id=token_id,
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    map_id: UUID,
    token_id: UUID,
    *,
    client: AuthenticatedClient,
    body: EmbedTokenUpdate,
) -> Response[EmbedTokenResponse | ProblemDetail]:
    """Update an embed token

     Update embed token allowed_origins.

    Null or an empty list clears restrictions; omitting the field leaves them
    unchanged. Non-empty origin restrictions require advanced sharing controls.

    Args:
        map_id (UUID):
        token_id (UUID):
        body (EmbedTokenUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[EmbedTokenResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        map_id=map_id,
        token_id=token_id,
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    map_id: UUID,
    token_id: UUID,
    *,
    client: AuthenticatedClient,
    body: EmbedTokenUpdate,
) -> EmbedTokenResponse | ProblemDetail | None:
    """Update an embed token

     Update embed token allowed_origins.

    Null or an empty list clears restrictions; omitting the field leaves them
    unchanged. Non-empty origin restrictions require advanced sharing controls.

    Args:
        map_id (UUID):
        token_id (UUID):
        body (EmbedTokenUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        EmbedTokenResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            map_id=map_id,
            token_id=token_id,
            client=client,
            body=body,
        )
    ).parsed
