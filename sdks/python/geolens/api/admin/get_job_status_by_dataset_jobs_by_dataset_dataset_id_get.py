from http import HTTPStatus
from typing import Any, cast
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.job_status_response import JobStatusResponse
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    dataset_id: UUID,
) -> dict[str, Any]:

    _kwargs: dict[str, Any] = {
        "method": "get",
        "url": "/jobs/by-dataset/{dataset_id}".format(
            dataset_id=quote(str(dataset_id), safe=""),
        ),
    }

    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> JobStatusResponse | None | ProblemDetail | None:
    if response.status_code == 200:

        def _parse_response_200(data: object) -> JobStatusResponse | None:
            if data is None:
                return data
            try:
                if not isinstance(data, dict):
                    raise TypeError()
                response_200_type_0 = JobStatusResponse.from_dict(data)

                return response_200_type_0
            except (TypeError, ValueError, AttributeError, KeyError):
                pass
            return cast(JobStatusResponse | None, data)

        response_200 = _parse_response_200(response.json())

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
) -> Response[JobStatusResponse | None | ProblemDetail]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[JobStatusResponse | None | ProblemDetail]:
    r"""Get a dataset's latest ingest job

     Look up the most recent ingest job for a dataset.

    Used by the dataset detail page to surface ingest warnings permanently
    (S3 completion) — the job is the source of truth for
    ``reserved_rename`` / ``dbf_truncation_collision`` / ``mercator_clip`` /
    ``archive_failed`` / ``temporal_parse_errors`` metadata.

    Returns the most recently created job for the dataset, leaving out a
    publish manifest job that changed only the dataset's sharing. When the
    dataset is visible but has no ingest job (e.g. registered from an existing
    table, or a remote/STAC dataset), returns ``200`` with a ``null`` body
    instead of 404 — a \"no job\" outcome is normal for these datasets and a
    404 would needlessly pollute the browser console on the dataset detail
    page. A genuine 404 is still raised when the dataset is not visible to the
    user, to avoid leaking job existence (see visibility check below).

    Not every caller gets every field. Seeing the dataset decides whether there
    is an answer at all; who ran the job decides how much of the answer is
    filled in. The dataset's owner, an admin, and the job's own creator get the
    full payload. Any other reader of a visible dataset gets the job id, its
    status and its timestamps, with the run's own detail nulled: no
    ``error_message``, ``source_filename``, warnings, step, row counts or
    retry hint. That is the redaction ``GET /datasets/{dataset_id}/refresh-runs``
    already applies to the same failure text, and ``_redacted_job_status``
    documents the decision field by field.

    Args:
        dataset_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[JobStatusResponse | None | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
) -> JobStatusResponse | None | ProblemDetail | None:
    r"""Get a dataset's latest ingest job

     Look up the most recent ingest job for a dataset.

    Used by the dataset detail page to surface ingest warnings permanently
    (S3 completion) — the job is the source of truth for
    ``reserved_rename`` / ``dbf_truncation_collision`` / ``mercator_clip`` /
    ``archive_failed`` / ``temporal_parse_errors`` metadata.

    Returns the most recently created job for the dataset, leaving out a
    publish manifest job that changed only the dataset's sharing. When the
    dataset is visible but has no ingest job (e.g. registered from an existing
    table, or a remote/STAC dataset), returns ``200`` with a ``null`` body
    instead of 404 — a \"no job\" outcome is normal for these datasets and a
    404 would needlessly pollute the browser console on the dataset detail
    page. A genuine 404 is still raised when the dataset is not visible to the
    user, to avoid leaking job existence (see visibility check below).

    Not every caller gets every field. Seeing the dataset decides whether there
    is an answer at all; who ran the job decides how much of the answer is
    filled in. The dataset's owner, an admin, and the job's own creator get the
    full payload. Any other reader of a visible dataset gets the job id, its
    status and its timestamps, with the run's own detail nulled: no
    ``error_message``, ``source_filename``, warnings, step, row counts or
    retry hint. That is the redaction ``GET /datasets/{dataset_id}/refresh-runs``
    already applies to the same failure text, and ``_redacted_job_status``
    documents the decision field by field.

    Args:
        dataset_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        JobStatusResponse | None | ProblemDetail
    """

    return sync_detailed(
        dataset_id=dataset_id,
        client=client,
    ).parsed


async def asyncio_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
) -> Response[JobStatusResponse | None | ProblemDetail]:
    r"""Get a dataset's latest ingest job

     Look up the most recent ingest job for a dataset.

    Used by the dataset detail page to surface ingest warnings permanently
    (S3 completion) — the job is the source of truth for
    ``reserved_rename`` / ``dbf_truncation_collision`` / ``mercator_clip`` /
    ``archive_failed`` / ``temporal_parse_errors`` metadata.

    Returns the most recently created job for the dataset, leaving out a
    publish manifest job that changed only the dataset's sharing. When the
    dataset is visible but has no ingest job (e.g. registered from an existing
    table, or a remote/STAC dataset), returns ``200`` with a ``null`` body
    instead of 404 — a \"no job\" outcome is normal for these datasets and a
    404 would needlessly pollute the browser console on the dataset detail
    page. A genuine 404 is still raised when the dataset is not visible to the
    user, to avoid leaking job existence (see visibility check below).

    Not every caller gets every field. Seeing the dataset decides whether there
    is an answer at all; who ran the job decides how much of the answer is
    filled in. The dataset's owner, an admin, and the job's own creator get the
    full payload. Any other reader of a visible dataset gets the job id, its
    status and its timestamps, with the run's own detail nulled: no
    ``error_message``, ``source_filename``, warnings, step, row counts or
    retry hint. That is the redaction ``GET /datasets/{dataset_id}/refresh-runs``
    already applies to the same failure text, and ``_redacted_job_status``
    documents the decision field by field.

    Args:
        dataset_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[JobStatusResponse | None | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
) -> JobStatusResponse | None | ProblemDetail | None:
    r"""Get a dataset's latest ingest job

     Look up the most recent ingest job for a dataset.

    Used by the dataset detail page to surface ingest warnings permanently
    (S3 completion) — the job is the source of truth for
    ``reserved_rename`` / ``dbf_truncation_collision`` / ``mercator_clip`` /
    ``archive_failed`` / ``temporal_parse_errors`` metadata.

    Returns the most recently created job for the dataset, leaving out a
    publish manifest job that changed only the dataset's sharing. When the
    dataset is visible but has no ingest job (e.g. registered from an existing
    table, or a remote/STAC dataset), returns ``200`` with a ``null`` body
    instead of 404 — a \"no job\" outcome is normal for these datasets and a
    404 would needlessly pollute the browser console on the dataset detail
    page. A genuine 404 is still raised when the dataset is not visible to the
    user, to avoid leaking job existence (see visibility check below).

    Not every caller gets every field. Seeing the dataset decides whether there
    is an answer at all; who ran the job decides how much of the answer is
    filled in. The dataset's owner, an admin, and the job's own creator get the
    full payload. Any other reader of a visible dataset gets the job id, its
    status and its timestamps, with the run's own detail nulled: no
    ``error_message``, ``source_filename``, warnings, step, row counts or
    retry hint. That is the redaction ``GET /datasets/{dataset_id}/refresh-runs``
    already applies to the same failure text, and ``_redacted_job_status``
    documents the decision field by field.

    Args:
        dataset_id (UUID):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        JobStatusResponse | None | ProblemDetail
    """

    return (
        await asyncio_detailed(
            dataset_id=dataset_id,
            client=client,
        )
    ).parsed
