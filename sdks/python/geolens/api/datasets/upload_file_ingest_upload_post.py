from http import HTTPStatus
from typing import Any

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.body_upload_file_ingest_upload_post import BodyUploadFileIngestUploadPost
from ...models.problem_detail import ProblemDetail
from ...models.upload_response import UploadResponse
from ...types import Unset


def _get_kwargs(
    *,
    body: BodyUploadFileIngestUploadPost,
    manifest_dataset_key: None | str | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    params: dict[str, Any] = {}

    json_manifest_dataset_key: None | str | Unset
    if isinstance(manifest_dataset_key, Unset):
        json_manifest_dataset_key = UNSET
    else:
        json_manifest_dataset_key = manifest_dataset_key
    params["manifest_dataset_key"] = json_manifest_dataset_key

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/ingest/upload",
        "params": params,
    }

    _kwargs["files"] = body.to_multipart()

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ProblemDetail | UploadResponse | None:
    if response.status_code == 201:
        response_201 = UploadResponse.from_dict(response.json())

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
) -> Response[ProblemDetail | UploadResponse]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient,
    body: BodyUploadFileIngestUploadPost,
    manifest_dataset_key: None | str | Unset = UNSET,
) -> Response[ProblemDetail | UploadResponse]:
    """Upload a file for staging

     Upload a geospatial file for staging.

    Preview and commit to import a new dataset. If the upload receives byte
    credit for replacing a raster, only its manifest entry can claim it.

    Args:
        manifest_dataset_key (None | str | Unset): Only this manifest entry can use a credited
            raster upload.
        body (BodyUploadFileIngestUploadPost):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | UploadResponse]
    """

    kwargs = _get_kwargs(
        body=body,
        manifest_dataset_key=manifest_dataset_key,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient,
    body: BodyUploadFileIngestUploadPost,
    manifest_dataset_key: None | str | Unset = UNSET,
) -> ProblemDetail | UploadResponse | None:
    """Upload a file for staging

     Upload a geospatial file for staging.

    Preview and commit to import a new dataset. If the upload receives byte
    credit for replacing a raster, only its manifest entry can claim it.

    Args:
        manifest_dataset_key (None | str | Unset): Only this manifest entry can use a credited
            raster upload.
        body (BodyUploadFileIngestUploadPost):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | UploadResponse
    """

    return sync_detailed(
        client=client,
        body=body,
        manifest_dataset_key=manifest_dataset_key,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient,
    body: BodyUploadFileIngestUploadPost,
    manifest_dataset_key: None | str | Unset = UNSET,
) -> Response[ProblemDetail | UploadResponse]:
    """Upload a file for staging

     Upload a geospatial file for staging.

    Preview and commit to import a new dataset. If the upload receives byte
    credit for replacing a raster, only its manifest entry can claim it.

    Args:
        manifest_dataset_key (None | str | Unset): Only this manifest entry can use a credited
            raster upload.
        body (BodyUploadFileIngestUploadPost):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | UploadResponse]
    """

    kwargs = _get_kwargs(
        body=body,
        manifest_dataset_key=manifest_dataset_key,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient,
    body: BodyUploadFileIngestUploadPost,
    manifest_dataset_key: None | str | Unset = UNSET,
) -> ProblemDetail | UploadResponse | None:
    """Upload a file for staging

     Upload a geospatial file for staging.

    Preview and commit to import a new dataset. If the upload receives byte
    credit for replacing a raster, only its manifest entry can claim it.

    Args:
        manifest_dataset_key (None | str | Unset): Only this manifest entry can use a credited
            raster upload.
        body (BodyUploadFileIngestUploadPost):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | UploadResponse
    """

    return (
        await asyncio_detailed(
            client=client,
            body=body,
            manifest_dataset_key=manifest_dataset_key,
        )
    ).parsed
