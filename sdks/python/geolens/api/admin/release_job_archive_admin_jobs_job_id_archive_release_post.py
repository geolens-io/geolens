from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.archive_hold_response import ArchiveHoldResponse
from ...models.archive_release_request import ArchiveReleaseRequest
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    job_id: UUID,
    *,
    body: ArchiveReleaseRequest,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/admin/jobs/{job_id}/archive/release".format(
            job_id=quote(str(job_id), safe=""),
        ),
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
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
    body: ArchiveReleaseRequest,
) -> Response[ArchiveHoldResponse | ProblemDetail]:
    """Release the staged upload of a job held for review

     Accept that a held job's original may be lost, and stop keeping its upload.

    `confirm_title` must be the dataset's title (400 `title_mismatch`). The
    request deletes nothing and changes nothing else about the dataset. Once
    it commits, the stale-job sweep and the retention purge stop keeping the
    job's staged upload and delete it as they would any other job's. Audited
    as `job.archive_release`.

    Storage is checked first. A whole archive under the job's key is
    confirmed instead, answering `archived`. An upload a retry could archive
    gets 409 `original_readable`. Any other upload storage can still read
    gets 409 `upload_readable` with its `locations`, each saying whether the
    cleanup sweeps delete it, and a `token`; send that token back as
    `readable_upload_token` to release it. A token that no longer matches the
    files gets 409 `upload_readable` again. A job not held for review answers its
    state with `already` true, or 409 `archive_owed` while its archive is
    owed. A store or filesystem that can't say whether a file is there gets
    503 `archive_storage_unavailable`; a staging volume that isn't mounted
    looks empty, so check the mount before releasing an `original_missing`
    job.

    Args:
        job_id (UUID):
        body (ArchiveReleaseRequest):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ArchiveHoldResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        job_id=job_id,
        body=body,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: ArchiveReleaseRequest,
) -> ArchiveHoldResponse | ProblemDetail | None:
    """Release the staged upload of a job held for review

     Accept that a held job's original may be lost, and stop keeping its upload.

    `confirm_title` must be the dataset's title (400 `title_mismatch`). The
    request deletes nothing and changes nothing else about the dataset. Once
    it commits, the stale-job sweep and the retention purge stop keeping the
    job's staged upload and delete it as they would any other job's. Audited
    as `job.archive_release`.

    Storage is checked first. A whole archive under the job's key is
    confirmed instead, answering `archived`. An upload a retry could archive
    gets 409 `original_readable`. Any other upload storage can still read
    gets 409 `upload_readable` with its `locations`, each saying whether the
    cleanup sweeps delete it, and a `token`; send that token back as
    `readable_upload_token` to release it. A token that no longer matches the
    files gets 409 `upload_readable` again. A job not held for review answers its
    state with `already` true, or 409 `archive_owed` while its archive is
    owed. A store or filesystem that can't say whether a file is there gets
    503 `archive_storage_unavailable`; a staging volume that isn't mounted
    looks empty, so check the mount before releasing an `original_missing`
    job.

    Args:
        job_id (UUID):
        body (ArchiveReleaseRequest):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ArchiveHoldResponse | ProblemDetail
    """

    return sync_detailed(
        job_id=job_id,
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: ArchiveReleaseRequest,
) -> Response[ArchiveHoldResponse | ProblemDetail]:
    """Release the staged upload of a job held for review

     Accept that a held job's original may be lost, and stop keeping its upload.

    `confirm_title` must be the dataset's title (400 `title_mismatch`). The
    request deletes nothing and changes nothing else about the dataset. Once
    it commits, the stale-job sweep and the retention purge stop keeping the
    job's staged upload and delete it as they would any other job's. Audited
    as `job.archive_release`.

    Storage is checked first. A whole archive under the job's key is
    confirmed instead, answering `archived`. An upload a retry could archive
    gets 409 `original_readable`. Any other upload storage can still read
    gets 409 `upload_readable` with its `locations`, each saying whether the
    cleanup sweeps delete it, and a `token`; send that token back as
    `readable_upload_token` to release it. A token that no longer matches the
    files gets 409 `upload_readable` again. A job not held for review answers its
    state with `already` true, or 409 `archive_owed` while its archive is
    owed. A store or filesystem that can't say whether a file is there gets
    503 `archive_storage_unavailable`; a staging volume that isn't mounted
    looks empty, so check the mount before releasing an `original_missing`
    job.

    Args:
        job_id (UUID):
        body (ArchiveReleaseRequest):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ArchiveHoldResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        job_id=job_id,
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: ArchiveReleaseRequest,
) -> ArchiveHoldResponse | ProblemDetail | None:
    """Release the staged upload of a job held for review

     Accept that a held job's original may be lost, and stop keeping its upload.

    `confirm_title` must be the dataset's title (400 `title_mismatch`). The
    request deletes nothing and changes nothing else about the dataset. Once
    it commits, the stale-job sweep and the retention purge stop keeping the
    job's staged upload and delete it as they would any other job's. Audited
    as `job.archive_release`.

    Storage is checked first. A whole archive under the job's key is
    confirmed instead, answering `archived`. An upload a retry could archive
    gets 409 `original_readable`. Any other upload storage can still read
    gets 409 `upload_readable` with its `locations`, each saying whether the
    cleanup sweeps delete it, and a `token`; send that token back as
    `readable_upload_token` to release it. A token that no longer matches the
    files gets 409 `upload_readable` again. A job not held for review answers its
    state with `already` true, or 409 `archive_owed` while its archive is
    owed. A store or filesystem that can't say whether a file is there gets
    503 `archive_storage_unavailable`; a staging volume that isn't mounted
    looks empty, so check the mount before releasing an `original_missing`
    job.

    Args:
        job_id (UUID):
        body (ArchiveReleaseRequest):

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
            body=body,
        )
    ).parsed
