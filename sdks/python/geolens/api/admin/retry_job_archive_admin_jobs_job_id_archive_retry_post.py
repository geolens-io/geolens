from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.archive_hold_response import ArchiveHoldResponse
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    job_id: UUID,
) -> dict[str, Any]:

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/admin/jobs/{job_id}/archive/retry".format(
            job_id=quote(str(job_id), safe=""),
        ),
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ArchiveHoldResponse | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = ArchiveHoldResponse.from_dict(response.json())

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
) -> Response[ArchiveHoldResponse | ProblemDetail]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[ArchiveHoldResponse | ProblemDetail]:
    """Retry the archive of a job held for review

     Owe the archive of a job held for review again, and try it now.

    Only when the job's row names the archive key and its staged upload, or a
    whole archive, is there; otherwise the job stays held, unchanged. Answers
    the job's archive state, with `already` true when nothing changed: a job
    no longer held answers `not_held` or `released`, and one whose archive is
    owed answers `owed`. After the archive runs the job answers `archived`, or
    `owed` when the copy failed; 404 when the job or its dataset went
    meanwhile. A store that can't answer gets 503
    `archive_storage_unavailable`.

    Args:
        job_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ArchiveHoldResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        job_id=job_id,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
) -> ArchiveHoldResponse | ProblemDetail | None:
    """Retry the archive of a job held for review

     Owe the archive of a job held for review again, and try it now.

    Only when the job's row names the archive key and its staged upload, or a
    whole archive, is there; otherwise the job stays held, unchanged. Answers
    the job's archive state, with `already` true when nothing changed: a job
    no longer held answers `not_held` or `released`, and one whose archive is
    owed answers `owed`. After the archive runs the job answers `archived`, or
    `owed` when the copy failed; 404 when the job or its dataset went
    meanwhile. A store that can't answer gets 503
    `archive_storage_unavailable`.

    Args:
        job_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ArchiveHoldResponse | ProblemDetail
    """

    return sync_detailed(
        job_id=job_id,
        client=client,
    ).parsed


async def asyncio_detailed(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[ArchiveHoldResponse | ProblemDetail]:
    """Retry the archive of a job held for review

     Owe the archive of a job held for review again, and try it now.

    Only when the job's row names the archive key and its staged upload, or a
    whole archive, is there; otherwise the job stays held, unchanged. Answers
    the job's archive state, with `already` true when nothing changed: a job
    no longer held answers `not_held` or `released`, and one whose archive is
    owed answers `owed`. After the archive runs the job answers `archived`, or
    `owed` when the copy failed; 404 when the job or its dataset went
    meanwhile. A store that can't answer gets 503
    `archive_storage_unavailable`.

    Args:
        job_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ArchiveHoldResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        job_id=job_id,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
) -> ArchiveHoldResponse | ProblemDetail | None:
    """Retry the archive of a job held for review

     Owe the archive of a job held for review again, and try it now.

    Only when the job's row names the archive key and its staged upload, or a
    whole archive, is there; otherwise the job stays held, unchanged. Answers
    the job's archive state, with `already` true when nothing changed: a job
    no longer held answers `not_held` or `released`, and one whose archive is
    owed answers `owed`. After the archive runs the job answers `archived`, or
    `owed` when the copy failed; 404 when the job or its dataset went
    meanwhile. A store that can't answer gets 503
    `archive_storage_unavailable`.

    Args:
        job_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ArchiveHoldResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            job_id=job_id,
            client=client,
        )
    ).parsed
