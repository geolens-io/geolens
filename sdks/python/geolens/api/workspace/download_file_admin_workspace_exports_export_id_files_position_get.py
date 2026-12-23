from http import HTTPStatus
from typing import Any, cast
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.problem_detail import ProblemDetail
from ...types import File
from ...types import Unset
from io import BytesIO
from uuid import UUID


def _get_kwargs(
    export_id: UUID,
    position: int,
    *,
    range_: str | Unset = UNSET,
    if_range: str | Unset = UNSET,
    if_match: str | Unset = UNSET,
    if_none_match: str | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}
    if not isinstance(range_, Unset):
        headers["Range"] = range_

    if not isinstance(if_range, Unset):
        headers["If-Range"] = if_range

    if not isinstance(if_match, Unset):
        headers["If-Match"] = if_match

    if not isinstance(if_none_match, Unset):
        headers["If-None-Match"] = if_none_match

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/admin/workspace/exports/{export_id}/files/{position}".format(
            export_id=quote(str(export_id), safe=""),
            position=quote(str(position), safe=""),
        ),
    }

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Any | File | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = File(payload=BytesIO(response.content))

        return response_200

    if response.status_code == 206:
        response_206 = File(payload=BytesIO(response.content))

        return response_206

    if response.status_code == 304:
        response_304 = cast(Any, None)
        return response_304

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

    if response.status_code == 410:
        response_410 = ProblemDetail.from_dict(response.json())

        return response_410

    if response.status_code == 412:
        response_412 = ProblemDetail.from_dict(response.json())

        return response_412

    if response.status_code == 416:
        response_416 = ProblemDetail.from_dict(response.json())

        return response_416

    if response.status_code == 422:
        response_422 = ProblemDetail.from_dict(response.json())

        return response_422

    if response.status_code == 429:
        response_429 = ProblemDetail.from_dict(response.json())

        return response_429

    if response.status_code == 500:
        response_500 = ProblemDetail.from_dict(response.json())

        return response_500

    if response.status_code == 502:
        response_502 = ProblemDetail.from_dict(response.json())

        return response_502

    if response.status_code == 503:
        response_503 = ProblemDetail.from_dict(response.json())

        return response_503

    if client.raise_on_unexpected_status:
        raise errors.UnexpectedStatus(response.status_code, response.content)
    else:
        return None


def _build_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> Response[Any | File | ProblemDetail]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    export_id: UUID,
    position: int,
    *,
    client: AuthenticatedClient,
    range_: str | Unset = UNSET,
    if_range: str | Unset = UNSET,
    if_match: str | Unset = UNSET,
    if_none_match: str | Unset = UNSET,
) -> Response[Any | File | ProblemDetail]:
    """Download a file from a workspace export

     One file of a ready export, by its position in ``workspace.json``'s
    ``files``. Only the administrator who asked for the export may download
    it. The approval rule is asked before every request, ranges included.
    Complete files and byte ranges use ``application/octet-stream``, including
    JSON files. The ETag is the file's SHA-256. Use ``Range`` and ``If-Range``
    to resume a download.

    Args:
        export_id (UUID):
        position (int):
        range_ (str | Unset):
        if_range (str | Unset):
        if_match (str | Unset):
        if_none_match (str | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[Any | File | ProblemDetail]
    """

    kwargs = _get_kwargs(
        export_id=export_id,
        position=position,
        range_=range_,
        if_range=if_range,
        if_match=if_match,
        if_none_match=if_none_match,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    export_id: UUID,
    position: int,
    *,
    client: AuthenticatedClient,
    range_: str | Unset = UNSET,
    if_range: str | Unset = UNSET,
    if_match: str | Unset = UNSET,
    if_none_match: str | Unset = UNSET,
) -> Any | File | ProblemDetail | None:
    """Download a file from a workspace export

     One file of a ready export, by its position in ``workspace.json``'s
    ``files``. Only the administrator who asked for the export may download
    it. The approval rule is asked before every request, ranges included.
    Complete files and byte ranges use ``application/octet-stream``, including
    JSON files. The ETag is the file's SHA-256. Use ``Range`` and ``If-Range``
    to resume a download.

    Args:
        export_id (UUID):
        position (int):
        range_ (str | Unset):
        if_range (str | Unset):
        if_match (str | Unset):
        if_none_match (str | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Any | File | ProblemDetail
    """

    return sync_detailed(
        export_id=export_id,
        position=position,
        client=client,
        range_=range_,
        if_range=if_range,
        if_match=if_match,
        if_none_match=if_none_match,
    ).parsed


async def asyncio_detailed(
    export_id: UUID,
    position: int,
    *,
    client: AuthenticatedClient,
    range_: str | Unset = UNSET,
    if_range: str | Unset = UNSET,
    if_match: str | Unset = UNSET,
    if_none_match: str | Unset = UNSET,
) -> Response[Any | File | ProblemDetail]:
    """Download a file from a workspace export

     One file of a ready export, by its position in ``workspace.json``'s
    ``files``. Only the administrator who asked for the export may download
    it. The approval rule is asked before every request, ranges included.
    Complete files and byte ranges use ``application/octet-stream``, including
    JSON files. The ETag is the file's SHA-256. Use ``Range`` and ``If-Range``
    to resume a download.

    Args:
        export_id (UUID):
        position (int):
        range_ (str | Unset):
        if_range (str | Unset):
        if_match (str | Unset):
        if_none_match (str | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[Any | File | ProblemDetail]
    """

    kwargs = _get_kwargs(
        export_id=export_id,
        position=position,
        range_=range_,
        if_range=if_range,
        if_match=if_match,
        if_none_match=if_none_match,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    export_id: UUID,
    position: int,
    *,
    client: AuthenticatedClient,
    range_: str | Unset = UNSET,
    if_range: str | Unset = UNSET,
    if_match: str | Unset = UNSET,
    if_none_match: str | Unset = UNSET,
) -> Any | File | ProblemDetail | None:
    """Download a file from a workspace export

     One file of a ready export, by its position in ``workspace.json``'s
    ``files``. Only the administrator who asked for the export may download
    it. The approval rule is asked before every request, ranges included.
    Complete files and byte ranges use ``application/octet-stream``, including
    JSON files. The ETag is the file's SHA-256. Use ``Range`` and ``If-Range``
    to resume a download.

    Args:
        export_id (UUID):
        position (int):
        range_ (str | Unset):
        if_range (str | Unset):
        if_match (str | Unset):
        if_none_match (str | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Any | File | ProblemDetail
    """

    return (
        await asyncio_detailed(
            export_id=export_id,
            position=position,
            client=client,
            range_=range_,
            if_range=if_range,
            if_match=if_match,
            if_none_match=if_none_match,
        )
    ).parsed
