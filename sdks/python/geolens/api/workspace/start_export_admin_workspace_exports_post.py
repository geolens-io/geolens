from http import HTTPStatus
from typing import Any

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.problem_detail import ProblemDetail
from ...models.start_export_admin_workspace_exports_post_workspace_export_request import (
    StartExportAdminWorkspaceExportsPostWorkspaceExportRequest,
)
from ...models.workspace_export_estimate import WorkspaceExportEstimate
from ...models.workspace_export_started import WorkspaceExportStarted
from ...types import Unset


def _get_kwargs(
    *,
    body: StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/admin/workspace/exports",
    }

    if not isinstance(body, Unset):
        _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted | None:
    if response.status_code == 200:
        response_200 = WorkspaceExportEstimate.from_dict(response.json())

        return response_200

    if response.status_code == 202:
        response_202 = WorkspaceExportStarted.from_dict(response.json())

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
) -> Response[ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted]:
    return Response(
        status_code=HTTPStatus(response.status_code),
        content=response.content,
        headers=response.headers,
        parsed=_parse_response(client=client, response=response),
    )


def sync_detailed(
    *,
    client: AuthenticatedClient,
    body: StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset = UNSET,
) -> Response[ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted]:
    """Estimate or start a workspace export

     Start an export of the chosen datasets, maps and stories, or of the
    whole workspace when ``selection`` is left out. ``dry_run`` answers with
    the estimate alone and starts nothing. The optional JSON body may be
    up to 1 MiB. An empty body requests a full export with originals.

    All workspace operations require an administrator with
    ``transfer_workspace``. API keys must have full scope and be sent in
    ``X-Api-Key``.

    Args:
        body (StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted]
    """

    kwargs = _get_kwargs(
        body=body,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    *,
    client: AuthenticatedClient,
    body: StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset = UNSET,
) -> ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted | None:
    """Estimate or start a workspace export

     Start an export of the chosen datasets, maps and stories, or of the
    whole workspace when ``selection`` is left out. ``dry_run`` answers with
    the estimate alone and starts nothing. The optional JSON body may be
    up to 1 MiB. An empty body requests a full export with originals.

    All workspace operations require an administrator with
    ``transfer_workspace``. API keys must have full scope and be sent in
    ``X-Api-Key``.

    Args:
        body (StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted
    """

    return sync_detailed(
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    *,
    client: AuthenticatedClient,
    body: StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset = UNSET,
) -> Response[ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted]:
    """Estimate or start a workspace export

     Start an export of the chosen datasets, maps and stories, or of the
    whole workspace when ``selection`` is left out. ``dry_run`` answers with
    the estimate alone and starts nothing. The optional JSON body may be
    up to 1 MiB. An empty body requests a full export with originals.

    All workspace operations require an administrator with
    ``transfer_workspace``. API keys must have full scope and be sent in
    ``X-Api-Key``.

    Args:
        body (StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted]
    """

    kwargs = _get_kwargs(
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    *,
    client: AuthenticatedClient,
    body: StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset = UNSET,
) -> ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted | None:
    """Estimate or start a workspace export

     Start an export of the chosen datasets, maps and stories, or of the
    whole workspace when ``selection`` is left out. ``dry_run`` answers with
    the estimate alone and starts nothing. The optional JSON body may be
    up to 1 MiB. An empty body requests a full export with originals.

    All workspace operations require an administrator with
    ``transfer_workspace``. API keys must have full scope and be sent in
    ``X-Api-Key``.

    Args:
        body (StartExportAdminWorkspaceExportsPostWorkspaceExportRequest | Unset):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        ProblemDetail | WorkspaceExportEstimate | WorkspaceExportStarted
    """

    return (
        await asyncio_detailed(
            client=client,
            body=body,
        )
    ).parsed
