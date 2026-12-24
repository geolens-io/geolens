"""A dataset's time period can't be stored ending before it starts."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from tests.factories import create_dataset, get_user_id

pytestmark = pytest.mark.anyio

_REFUSED = (
    "The time period can't end before it starts. Change the other date first, "
    "or send both dates together."
)


async def _dataset(session: AsyncSession, start: date | None, end: date | None) -> str:
    owner = await get_user_id(session, settings.geolens_admin_username)
    dataset = await create_dataset(
        session, created_by=owner, temporal_start=start, temporal_end=end
    )
    await session.commit()
    return f"/datasets/{dataset.id}"


@pytest.mark.parametrize(
    "body",
    [
        {"data_vintage_start": "2022-01-01"},
        {"data_vintage_end": "2019-12-31"},
        {"data_vintage_start": "2022-01-02", "data_vintage_end": "2022-01-01"},
    ],
)
async def test_a_reversed_time_period_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    body: dict,
) -> None:
    url = await _dataset(test_db_session, date(2020, 1, 1), date(2020, 12, 31))

    resp = await client.patch(url, json=body, headers=admin_auth_header)

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == _REFUSED
    stored = (await client.get(url, headers=admin_auth_header)).json()
    assert stored["data_vintage_start"] == "2020-01-01"
    assert stored["data_vintage_end"] == "2020-12-31"


@pytest.mark.parametrize(
    ("body", "stored"),
    [
        (
            {"data_vintage_start": "2022-01-01", "data_vintage_end": "2022-12-31"},
            ("2022-01-01", "2022-12-31"),
        ),
        ({"data_vintage_start": "2020-12-31"}, ("2020-12-31", "2020-12-31")),
        ({"data_vintage_end": None}, ("2020-01-01", None)),
        (
            {"data_vintage_start": "2022-01-01", "data_vintage_end": None},
            ("2022-01-01", None),
        ),
    ],
)
async def test_a_time_period_in_order_is_saved(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session: AsyncSession,
    body: dict,
    stored: tuple[str | None, str | None],
) -> None:
    url = await _dataset(test_db_session, date(2020, 1, 1), date(2020, 12, 31))

    resp = await client.patch(url, json=body, headers=admin_auth_header)

    assert resp.status_code == 200, resp.text
    saved = resp.json()
    assert (saved["data_vintage_start"], saved["data_vintage_end"]) == stored
