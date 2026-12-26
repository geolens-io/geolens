from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response
from ... import errors

from ...models.dataset_groups_response import DatasetGroupsResponse
from ...models.dataset_groups_update import DatasetGroupsUpdate
from ...models.problem_detail import ProblemDetail
from uuid import UUID


def _get_kwargs(
    dataset_id: UUID,
    *,
    body: DatasetGroupsUpdate,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    _kwargs: dict[str, Any] = {
        "method": "put",
        "url": "/datasets/{dataset_id}/groups/".format(
            dataset_id=quote(str(dataset_id), safe=""),
        ),
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> DatasetGroupsResponse | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = DatasetGroupsResponse.from_dict(response.json())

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
) -> Response[DatasetGroupsResponse | ProblemDetail]:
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
    body: DatasetGroupsUpdate,
) -> Response[DatasetGroupsResponse | ProblemDetail]:
    """Set the sharing groups for a dataset

     Share a dataset with exactly these sharing groups (owner or admin).

    An owner may add only groups they belong to (403); an admin may add any.
    A private dataset shared with a group becomes restricted, and a restricted
    one left with no group or role grant becomes private; internal and public
    datasets keep their audience. 404 for an unknown group, and 422 when the
    change would hide the dataset from viewers of the owner's shared maps or
    let a VRT reach people who cannot see all of its sources. With
    `expected_group_ids` and `expected_visibility`, a dataset with other
    groups or another visibility by now answers 409 `stale_write` and nothing
    is written.

    Args:
        dataset_id (UUID):
        body (DatasetGroupsUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[DatasetGroupsResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        body=body,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
    body: DatasetGroupsUpdate,
) -> DatasetGroupsResponse | ProblemDetail | None:
    """Set the sharing groups for a dataset

     Share a dataset with exactly these sharing groups (owner or admin).

    An owner may add only groups they belong to (403); an admin may add any.
    A private dataset shared with a group becomes restricted, and a restricted
    one left with no group or role grant becomes private; internal and public
    datasets keep their audience. 404 for an unknown group, and 422 when the
    change would hide the dataset from viewers of the owner's shared maps or
    let a VRT reach people who cannot see all of its sources. With
    `expected_group_ids` and `expected_visibility`, a dataset with other
    groups or another visibility by now answers 409 `stale_write` and nothing
    is written.

    Args:
        dataset_id (UUID):
        body (DatasetGroupsUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        DatasetGroupsResponse | ProblemDetail
    """

    return sync_detailed(
        dataset_id=dataset_id,
        client=client,
        body=body,
    ).parsed


async def asyncio_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
    body: DatasetGroupsUpdate,
) -> Response[DatasetGroupsResponse | ProblemDetail]:
    """Set the sharing groups for a dataset

     Share a dataset with exactly these sharing groups (owner or admin).

    An owner may add only groups they belong to (403); an admin may add any.
    A private dataset shared with a group becomes restricted, and a restricted
    one left with no group or role grant becomes private; internal and public
    datasets keep their audience. 404 for an unknown group, and 422 when the
    change would hide the dataset from viewers of the owner's shared maps or
    let a VRT reach people who cannot see all of its sources. With
    `expected_group_ids` and `expected_visibility`, a dataset with other
    groups or another visibility by now answers 409 `stale_write` and nothing
    is written.

    Args:
        dataset_id (UUID):
        body (DatasetGroupsUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[DatasetGroupsResponse | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        body=body,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
    body: DatasetGroupsUpdate,
) -> DatasetGroupsResponse | ProblemDetail | None:
    """Set the sharing groups for a dataset

     Share a dataset with exactly these sharing groups (owner or admin).

    An owner may add only groups they belong to (403); an admin may add any.
    A private dataset shared with a group becomes restricted, and a restricted
    one left with no group or role grant becomes private; internal and public
    datasets keep their audience. 404 for an unknown group, and 422 when the
    change would hide the dataset from viewers of the owner's shared maps or
    let a VRT reach people who cannot see all of its sources. With
    `expected_group_ids` and `expected_visibility`, a dataset with other
    groups or another visibility by now answers 409 `stale_write` and nothing
    is written.

    Args:
        dataset_id (UUID):
        body (DatasetGroupsUpdate):

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        DatasetGroupsResponse | ProblemDetail
    """

    return (
        await asyncio_detailed(
            dataset_id=dataset_id,
            client=client,
            body=body,
        )
    ).parsed
