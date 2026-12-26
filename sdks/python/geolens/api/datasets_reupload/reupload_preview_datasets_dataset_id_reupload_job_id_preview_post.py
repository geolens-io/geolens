from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.problem_detail import ProblemDetail
from ...models.reupload_preview_request import ReuploadPreviewRequest
from ...models.reupload_preview_response import ReuploadPreviewResponse
from ...types import Unset
from uuid import UUID


def _get_kwargs(
    dataset_id: UUID,
    job_id: UUID,
    *,
    body: None | ReuploadPreviewRequest | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/datasets/{dataset_id}/reupload/{job_id}/preview".format(
            dataset_id=quote(str(dataset_id), safe=""),
            job_id=quote(str(job_id), safe=""),
        ),
    }

    if isinstance(body, ReuploadPreviewRequest):
        _kwargs["json"] = body.to_dict()
    elif not isinstance(body, Unset):
        _kwargs["json"] = body

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ProblemDetail | ReuploadPreviewResponse | None:
    if response.status_code == 200:
        response_200 = ReuploadPreviewResponse.from_dict(response.json())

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
) -> Response[ProblemDetail | ReuploadPreviewResponse]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    dataset_id: UUID,
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: None | ReuploadPreviewRequest | Unset = UNSET,
) -> Response[ProblemDetail | ReuploadPreviewResponse]:
    """Preview a re-upload

     Preview the schema diff between old dataset and new upload.

    When the uploaded file contains multiple layers, the response includes
    ``all_layers`` (for frontend layer-select UI) and ``previous_source_layer``,
    the layer this dataset's data came from. Pass ``layer_name`` in the request
    body to target a specific layer. Without it the preview describes that
    previous layer if the file has it with features, else the first layer with
    features, else the first. A commit without ``layer_name`` replaces the data
    only from the previous layer, and its job fails otherwise.

    Args:
        dataset_id (UUID):
        job_id (UUID):
        body (None | ReuploadPreviewRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | ReuploadPreviewResponse]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        job_id=job_id,
        body=body,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    dataset_id: UUID,
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: None | ReuploadPreviewRequest | Unset = UNSET,
) -> ProblemDetail | ReuploadPreviewResponse | None:
    """Preview a re-upload

     Preview the schema diff between old dataset and new upload.

    When the uploaded file contains multiple layers, the response includes
    ``all_layers`` (for frontend layer-select UI) and ``previous_source_layer``,
    the layer this dataset's data came from. Pass ``layer_name`` in the request
    body to target a specific layer. Without it the preview describes that
    previous layer if the file has it with features, else the first layer with
    features, else the first. A commit without ``layer_name`` replaces the data
    only from the previous layer, and its job fails otherwise.

    Args:
        dataset_id (UUID):
        job_id (UUID):
        body (None | ReuploadPreviewRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | ReuploadPreviewResponse
    """

    return sync_detailed(
        dataset_id=dataset_id,
        job_id=job_id,
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    dataset_id: UUID,
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: None | ReuploadPreviewRequest | Unset = UNSET,
) -> Response[ProblemDetail | ReuploadPreviewResponse]:
    """Preview a re-upload

     Preview the schema diff between old dataset and new upload.

    When the uploaded file contains multiple layers, the response includes
    ``all_layers`` (for frontend layer-select UI) and ``previous_source_layer``,
    the layer this dataset's data came from. Pass ``layer_name`` in the request
    body to target a specific layer. Without it the preview describes that
    previous layer if the file has it with features, else the first layer with
    features, else the first. A commit without ``layer_name`` replaces the data
    only from the previous layer, and its job fails otherwise.

    Args:
        dataset_id (UUID):
        job_id (UUID):
        body (None | ReuploadPreviewRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | ReuploadPreviewResponse]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        job_id=job_id,
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    dataset_id: UUID,
    job_id: UUID,
    *,
    client: AuthenticatedClient,
    body: None | ReuploadPreviewRequest | Unset = UNSET,
) -> ProblemDetail | ReuploadPreviewResponse | None:
    """Preview a re-upload

     Preview the schema diff between old dataset and new upload.

    When the uploaded file contains multiple layers, the response includes
    ``all_layers`` (for frontend layer-select UI) and ``previous_source_layer``,
    the layer this dataset's data came from. Pass ``layer_name`` in the request
    body to target a specific layer. Without it the preview describes that
    previous layer if the file has it with features, else the first layer with
    features, else the first. A commit without ``layer_name`` replaces the data
    only from the previous layer, and its job fails otherwise.

    Args:
        dataset_id (UUID):
        job_id (UUID):
        body (None | ReuploadPreviewRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | ReuploadPreviewResponse
    """

    return (
        await asyncio_detailed(
            dataset_id=dataset_id,
            job_id=job_id,
            client=client,
            body=body,
        )
    ).parsed
