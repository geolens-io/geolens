from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.commit_request import CommitRequest
from ...models.commit_response import CommitResponse
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    job_id: UUID,
    *,
    body: CommitRequest,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/ingest/commit/{job_id}".format(
            job_id=quote(str(job_id), safe=""),
        ),
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> CommitResponse | ProblemDetail | None:
    if response.status_code == 202:
        response_202 = CommitResponse.from_dict(response.json())

        return response_202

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

    if response.status_code == 413:
        response_413 = ProblemDetail.from_dict(response.json())

        return response_413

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
) -> Response[CommitResponse | ProblemDetail]:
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
    body: CommitRequest,
) -> Response[CommitResponse | ProblemDetail]:
    """Commit a staged file for import

     Commit a staged file for ingestion with user-supplied metadata.

    Stores user metadata on the job and queues the ingest task.
    Only callable on jobs with status 'pending'. A 3D Tiles tileset's unpacked
    size and a point cloud's size are checked against the storage quota again
    here. The dataset-count cap is checked here, not at upload: an account at
    its cap gets a 422 and the job stays pending. So does a commit without
    layer_name when the preview listed several layers (code layer_required),
    unless exactly one of them has features; commit-fan-out imports each layer
    as its own dataset.

    Args:
        job_id (UUID):
        body (CommitRequest): Wire-level schema for ``POST /ingest/commit/{job_id}``.

            Preserved as a flat union of all possible commit fields so that the
            FastAPI route signature renders correctly in OpenAPI and so that the
            frontend's ``CommitImportRequest`` TypeScript type stays unchanged.

            The route handler re-validates the body against a subclass chosen by
            ``_pick_commit_subclass(job)`` (see ``app.ingest.router``):

              - ``VectorCommitRequest`` — default for file uploads
              - ``RasterCommitRequest`` — when ``job.user_metadata['file_type'] == 'raster'``
              - ``ServiceCommitRequest`` — when ``job.source_url`` is set and ``job.file_path`` is
            None
              - ``TilesetCommitRequest`` — when ``job.user_metadata['file_type'] == 'tiles3d'``

            For new internal code that constructs a commit view, prefer importing
            the appropriate subclass directly. This flat class is the wire contract,
            not an implementation detail.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[CommitResponse | ProblemDetail]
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
    body: CommitRequest,
) -> CommitResponse | ProblemDetail | None:
    """Commit a staged file for import

     Commit a staged file for ingestion with user-supplied metadata.

    Stores user metadata on the job and queues the ingest task.
    Only callable on jobs with status 'pending'. A 3D Tiles tileset's unpacked
    size and a point cloud's size are checked against the storage quota again
    here. The dataset-count cap is checked here, not at upload: an account at
    its cap gets a 422 and the job stays pending. So does a commit without
    layer_name when the preview listed several layers (code layer_required),
    unless exactly one of them has features; commit-fan-out imports each layer
    as its own dataset.

    Args:
        job_id (UUID):
        body (CommitRequest): Wire-level schema for ``POST /ingest/commit/{job_id}``.

            Preserved as a flat union of all possible commit fields so that the
            FastAPI route signature renders correctly in OpenAPI and so that the
            frontend's ``CommitImportRequest`` TypeScript type stays unchanged.

            The route handler re-validates the body against a subclass chosen by
            ``_pick_commit_subclass(job)`` (see ``app.ingest.router``):

              - ``VectorCommitRequest`` — default for file uploads
              - ``RasterCommitRequest`` — when ``job.user_metadata['file_type'] == 'raster'``
              - ``ServiceCommitRequest`` — when ``job.source_url`` is set and ``job.file_path`` is
            None
              - ``TilesetCommitRequest`` — when ``job.user_metadata['file_type'] == 'tiles3d'``

            For new internal code that constructs a commit view, prefer importing
            the appropriate subclass directly. This flat class is the wire contract,
            not an implementation detail.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        CommitResponse | ProblemDetail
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
    body: CommitRequest,
) -> Response[CommitResponse | ProblemDetail]:
    """Commit a staged file for import

     Commit a staged file for ingestion with user-supplied metadata.

    Stores user metadata on the job and queues the ingest task.
    Only callable on jobs with status 'pending'. A 3D Tiles tileset's unpacked
    size and a point cloud's size are checked against the storage quota again
    here. The dataset-count cap is checked here, not at upload: an account at
    its cap gets a 422 and the job stays pending. So does a commit without
    layer_name when the preview listed several layers (code layer_required),
    unless exactly one of them has features; commit-fan-out imports each layer
    as its own dataset.

    Args:
        job_id (UUID):
        body (CommitRequest): Wire-level schema for ``POST /ingest/commit/{job_id}``.

            Preserved as a flat union of all possible commit fields so that the
            FastAPI route signature renders correctly in OpenAPI and so that the
            frontend's ``CommitImportRequest`` TypeScript type stays unchanged.

            The route handler re-validates the body against a subclass chosen by
            ``_pick_commit_subclass(job)`` (see ``app.ingest.router``):

              - ``VectorCommitRequest`` — default for file uploads
              - ``RasterCommitRequest`` — when ``job.user_metadata['file_type'] == 'raster'``
              - ``ServiceCommitRequest`` — when ``job.source_url`` is set and ``job.file_path`` is
            None
              - ``TilesetCommitRequest`` — when ``job.user_metadata['file_type'] == 'tiles3d'``

            For new internal code that constructs a commit view, prefer importing
            the appropriate subclass directly. This flat class is the wire contract,
            not an implementation detail.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[CommitResponse | ProblemDetail]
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
    body: CommitRequest,
) -> CommitResponse | ProblemDetail | None:
    """Commit a staged file for import

     Commit a staged file for ingestion with user-supplied metadata.

    Stores user metadata on the job and queues the ingest task.
    Only callable on jobs with status 'pending'. A 3D Tiles tileset's unpacked
    size and a point cloud's size are checked against the storage quota again
    here. The dataset-count cap is checked here, not at upload: an account at
    its cap gets a 422 and the job stays pending. So does a commit without
    layer_name when the preview listed several layers (code layer_required),
    unless exactly one of them has features; commit-fan-out imports each layer
    as its own dataset.

    Args:
        job_id (UUID):
        body (CommitRequest): Wire-level schema for ``POST /ingest/commit/{job_id}``.

            Preserved as a flat union of all possible commit fields so that the
            FastAPI route signature renders correctly in OpenAPI and so that the
            frontend's ``CommitImportRequest`` TypeScript type stays unchanged.

            The route handler re-validates the body against a subclass chosen by
            ``_pick_commit_subclass(job)`` (see ``app.ingest.router``):

              - ``VectorCommitRequest`` — default for file uploads
              - ``RasterCommitRequest`` — when ``job.user_metadata['file_type'] == 'raster'``
              - ``ServiceCommitRequest`` — when ``job.source_url`` is set and ``job.file_path`` is
            None
              - ``TilesetCommitRequest`` — when ``job.user_metadata['file_type'] == 'tiles3d'``

            For new internal code that constructs a commit view, prefer importing
            the appropriate subclass directly. This flat class is the wire contract,
            not an implementation detail.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        CommitResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            job_id=job_id,
            client=client,
            body=body,
        )
    ).parsed
