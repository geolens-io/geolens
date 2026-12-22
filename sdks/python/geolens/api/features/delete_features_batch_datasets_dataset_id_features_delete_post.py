from http import HTTPStatus
from typing import Any
from urllib.parse import quote

import httpx

from ...client import AuthenticatedClient, Client
from ...types import Response, UNSET
from ... import errors

from ...models.feature_batch_delete import FeatureBatchDelete
from ...models.feature_batch_deleted import FeatureBatchDeleted
from ...models.problem_detail import ProblemDetail
from ...types import Unset
from uuid import UUID


def _get_kwargs(
    dataset_id: UUID,
    *,
    body: FeatureBatchDelete,
    table_id: str | Unset = UNSET,
) -> dict[str, Any]:
    headers: dict[str, Any] = {}

    params: dict[str, Any] = {}

    params["table_id"] = table_id

    params = {k: v for k, v in params.items() if v is not UNSET and v is not None}

    _kwargs: dict[str, Any] = {
        "method": "post",
        "url": "/datasets/{dataset_id}/features/delete/".format(
            dataset_id=quote(str(dataset_id), safe=""),
        ),
        "params": params,
    }

    _kwargs["json"] = body.to_dict()

    headers["Content-Type"] = "application/json"

    _kwargs["headers"] = headers
    return _kwargs


def _parse_response(
    *, client: AuthenticatedClient | Client, response: httpx.Response
) -> FeatureBatchDeleted | ProblemDetail | None:
    if response.status_code == 200:
        response_200 = FeatureBatchDeleted.from_dict(response.json())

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
) -> Response[FeatureBatchDeleted | ProblemDetail]:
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
    body: FeatureBatchDelete,
    table_id: str | Unset = UNSET,
) -> Response[FeatureBatchDeleted | ProblemDetail]:
    """Delete several features

     Delete up to 1,000 features by gid in one transaction (hard delete).

    Either every listed feature is deleted or none is. Send
    `expected_feature_versions` with distinct gids to refuse the whole batch
    with 409 and code `feature_changed` if a row changed, disappeared or no
    longer has a unique gid.

    Without versions, a repeated gid in the request is deleted once. A missing
    gid returns 404 with `detail.code` `feature_not_found` and the missing ids
    in `detail.gids`. Otherwise a gid matching several rows returns 409 with
    `detail.code` `feature_ids_repeat` and those ids in `detail.gids`.

    Takes the checks and the `table_id` a single delete takes, and writes one
    `feature.bulk_delete` audit entry.

    Args:
        dataset_id (UUID):
        table_id (str | Unset): The `table_id` the feature was read with. If the dataset's data
            has been replaced since, the request is refused with 409 and code `dataset_replaced`, and
            nothing is written.
        body (FeatureBatchDelete): The features a batch delete removes.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[FeatureBatchDeleted | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        body=body,
        table_id=table_id,
    )

    response = client.get_httpx_client().request(
        **kwargs,
    )

    return _build_response(client=client, response=response)


def sync(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
    body: FeatureBatchDelete,
    table_id: str | Unset = UNSET,
) -> FeatureBatchDeleted | ProblemDetail | None:
    """Delete several features

     Delete up to 1,000 features by gid in one transaction (hard delete).

    Either every listed feature is deleted or none is. Send
    `expected_feature_versions` with distinct gids to refuse the whole batch
    with 409 and code `feature_changed` if a row changed, disappeared or no
    longer has a unique gid.

    Without versions, a repeated gid in the request is deleted once. A missing
    gid returns 404 with `detail.code` `feature_not_found` and the missing ids
    in `detail.gids`. Otherwise a gid matching several rows returns 409 with
    `detail.code` `feature_ids_repeat` and those ids in `detail.gids`.

    Takes the checks and the `table_id` a single delete takes, and writes one
    `feature.bulk_delete` audit entry.

    Args:
        dataset_id (UUID):
        table_id (str | Unset): The `table_id` the feature was read with. If the dataset's data
            has been replaced since, the request is refused with 409 and code `dataset_replaced`, and
            nothing is written.
        body (FeatureBatchDelete): The features a batch delete removes.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        FeatureBatchDeleted | ProblemDetail
    """

    return sync_detailed(
        dataset_id=dataset_id,
        client=client,
        body=body,
        table_id=table_id,
    ).parsed


async def asyncio_detailed(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
    body: FeatureBatchDelete,
    table_id: str | Unset = UNSET,
) -> Response[FeatureBatchDeleted | ProblemDetail]:
    """Delete several features

     Delete up to 1,000 features by gid in one transaction (hard delete).

    Either every listed feature is deleted or none is. Send
    `expected_feature_versions` with distinct gids to refuse the whole batch
    with 409 and code `feature_changed` if a row changed, disappeared or no
    longer has a unique gid.

    Without versions, a repeated gid in the request is deleted once. A missing
    gid returns 404 with `detail.code` `feature_not_found` and the missing ids
    in `detail.gids`. Otherwise a gid matching several rows returns 409 with
    `detail.code` `feature_ids_repeat` and those ids in `detail.gids`.

    Takes the checks and the `table_id` a single delete takes, and writes one
    `feature.bulk_delete` audit entry.

    Args:
        dataset_id (UUID):
        table_id (str | Unset): The `table_id` the feature was read with. If the dataset's data
            has been replaced since, the request is refused with 409 and code `dataset_replaced`, and
            nothing is written.
        body (FeatureBatchDelete): The features a batch delete removes.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        Response[FeatureBatchDeleted | ProblemDetail]
    """

    kwargs = _get_kwargs(
        dataset_id=dataset_id,
        body=body,
        table_id=table_id,
    )

    response = await client.get_async_httpx_client().request(**kwargs)

    return _build_response(client=client, response=response)


async def asyncio(
    dataset_id: UUID,
    *,
    client: AuthenticatedClient,
    body: FeatureBatchDelete,
    table_id: str | Unset = UNSET,
) -> FeatureBatchDeleted | ProblemDetail | None:
    """Delete several features

     Delete up to 1,000 features by gid in one transaction (hard delete).

    Either every listed feature is deleted or none is. Send
    `expected_feature_versions` with distinct gids to refuse the whole batch
    with 409 and code `feature_changed` if a row changed, disappeared or no
    longer has a unique gid.

    Without versions, a repeated gid in the request is deleted once. A missing
    gid returns 404 with `detail.code` `feature_not_found` and the missing ids
    in `detail.gids`. Otherwise a gid matching several rows returns 409 with
    `detail.code` `feature_ids_repeat` and those ids in `detail.gids`.

    Takes the checks and the `table_id` a single delete takes, and writes one
    `feature.bulk_delete` audit entry.

    Args:
        dataset_id (UUID):
        table_id (str | Unset): The `table_id` the feature was read with. If the dataset's data
            has been replaced since, the request is refused with 409 and code `dataset_replaced`, and
            nothing is written.
        body (FeatureBatchDelete): The features a batch delete removes.

    Raises:
        errors.UnexpectedStatus: If the server returns an undocumented status code and Client.raise_on_unexpected_status is True.
        httpx.TimeoutException: If the request takes longer than Client.timeout.

    Returns:
        FeatureBatchDeleted | ProblemDetail
    """

    return (
        await asyncio_detailed(
            dataset_id=dataset_id,
            client=client,
            body=body,
            table_id=table_id,
        )
    ).parsed
