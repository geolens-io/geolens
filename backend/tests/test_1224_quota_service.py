"""Unit tests for the quota service module.

These are pure unit tests — they patch the DB execute result and
PersistentConfig.get so no real database is needed.

Run: cd backend && set -a && source ../.env.test && set +a &&
     uv run pytest tests/test_1224_quota_service.py -x -v
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException, Request


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_db(
    bytes_used: int = 0,
    dataset_count: int = 0,
    expected_user_id: uuid.UUID | None = None,
) -> AsyncMock:
    """Return a mock AsyncSession whose execute() returns the given aggregate.

    The aggregate parameters must name ``expected_user_id``; querying any
    other owner fails the test instead of returning the configured usage
    for the wrong user.
    """

    def execute(_statement, params):
        result = MagicMock()
        assert params["user_ids"] == [str(expected_user_id)]
        if bytes_used or dataset_count:
            row = MagicMock()
            row.user_id = expected_user_id
            row.bytes_used = bytes_used
            row.dataset_count = dataset_count
            result.all.return_value = [row]
        else:
            result.all.return_value = []
        return result

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=execute)
    return db


def _make_request() -> Request:
    """Return a minimal mock Request for enforce_limit calls."""
    req = MagicMock(spec=Request)
    req.state = MagicMock()
    return req


# ---------------------------------------------------------------------------
# Tests for get_user_quota_usage
# ---------------------------------------------------------------------------


class TestGetUserQuotaUsage:
    async def test_returns_correct_usage(self) -> None:
        """get_user_quota_usage returns bytes_used and dataset_count from SQL."""
        user_id = uuid.uuid4()

        db = _make_mock_db(
            bytes_used=1_000_000,
            dataset_count=3,
            expected_user_id=user_id,
        )

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10_000_000,
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10,
            ),
        ):
            from app.modules.quota.service import get_user_quota_usage

            usage = await get_user_quota_usage(db, user_id)

        assert usage.bytes_used == 1_000_000
        assert usage.dataset_count == 3
        assert usage.storage_cap == 10_000_000
        assert usage.count_cap == 10
        db.execute.assert_awaited_once()
        assert db.execute.await_args.args[1]["user_ids"] == [str(user_id)]
        assert "GROUP BY r.created_by" in str(db.execute.await_args.args[0])

    async def test_no_uploads_returns_zeros(self) -> None:
        """A user with no uploads returns bytes_used=0, dataset_count=0."""
        user_id = uuid.uuid4()

        db = _make_mock_db(bytes_used=0, dataset_count=0, expected_user_id=user_id)

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=500,
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=7,
            ),
        ):
            from app.modules.quota.service import get_user_quota_usage

            usage = await get_user_quota_usage(db, user_id)

        assert usage.bytes_used == 0
        assert usage.dataset_count == 0
        assert usage.storage_cap == 500
        assert usage.count_cap == 7

    async def test_ownerless_usage_preserves_caps_without_an_aggregate(self) -> None:
        db = _make_mock_db()
        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=500,
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=7,
            ),
        ):
            from app.modules.quota.service import get_user_quota_usage

            usage = await get_user_quota_usage(db, None)

        assert usage.bytes_used == 0
        assert usage.dataset_count == 0
        assert usage.storage_cap == 500
        assert usage.count_cap == 7
        db.execute.assert_not_awaited()


# ---------------------------------------------------------------------------
# Tests for check_upload_quota
# ---------------------------------------------------------------------------


class TestCheckUploadQuota:
    async def test_under_cap_does_not_raise(self) -> None:
        """under_cap: bytes=5MB, cap=10MB → no raise."""
        user_id = uuid.uuid4()

        db = _make_mock_db(
            bytes_used=5_000_000,
            dataset_count=2,
            expected_user_id=user_id,
        )
        request = _make_request()

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10_000_000,
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10,
            ),
            patch(
                "app.modules.quota.service.enforce_limit",
                new_callable=AsyncMock,
            ),
        ):
            from app.modules.quota.service import check_upload_quota

            # Should not raise
            await check_upload_quota(db, user_id, 1_000_000, request)

    async def test_byte_cap_exceeded_raises_413(self) -> None:
        """byte_cap_exceeded: bytes=9MB, incoming=2MB, cap=10MB → HTTP 413."""
        user_id = uuid.uuid4()

        db = _make_mock_db(
            bytes_used=9_000_000,
            dataset_count=2,
            expected_user_id=user_id,
        )
        request = _make_request()

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10_000_000,
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10,
            ),
            patch(
                "app.modules.quota.service.enforce_limit",
                new_callable=AsyncMock,
            ),
        ):
            from app.modules.quota.service import check_upload_quota

            with pytest.raises(HTTPException) as exc_info:
                await check_upload_quota(db, user_id, 2_000_000, request)

        assert exc_info.value.status_code == 413
        assert "Storage quota exceeded" in exc_info.value.detail

    async def test_count_cap_is_not_an_upload_refusal(self) -> None:
        """count=5, cap=5 → the upload check passes and charges bytes only."""
        user_id = uuid.uuid4()

        db = _make_mock_db(bytes_used=1_000, dataset_count=5, expected_user_id=user_id)
        request = _make_request()

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=10_000_000,
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=5,
            ),
            patch(
                "app.modules.quota.service.enforce_limit",
                new_callable=AsyncMock,
            ) as enforce,
        ):
            from app.modules.quota.service import check_upload_quota

            await check_upload_quota(db, user_id, 100, request)

        enforce.assert_awaited_once_with(request, "storage_bytes", 1_100)

    async def test_default_unlimited_never_raises(self) -> None:
        """default_unlimited: cap=0 for both → never raises even with large values.

        Default 0 = unlimited, zero change for existing self-hosters.
        """
        user_id = uuid.uuid4()

        db = _make_mock_db(
            bytes_used=500_000_000,
            dataset_count=99_999,
            expected_user_id=user_id,
        )
        request = _make_request()

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=0,  # default unlimited
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=0,  # default unlimited
            ),
            patch(
                "app.modules.quota.service.enforce_limit",
                new_callable=AsyncMock,
            ),
        ):
            from app.modules.quota.service import check_upload_quota

            # Must NOT raise even with huge values
            await check_upload_quota(db, user_id, 999_999_999, request)

    async def test_reupload_also_checked(self) -> None:
        """reupload_also_checked: same function works for both upload and reupload.

        check_upload_quota is path-agnostic — it is called from both the
        upload and reupload routes.  This test verifies the byte cap is
        applied regardless of the call site.
        """
        user_id = uuid.uuid4()

        db = _make_mock_db(bytes_used=0, dataset_count=0, expected_user_id=user_id)
        request = _make_request()

        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=1,  # 1-byte cap
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=0,
            ),
            patch(
                "app.modules.quota.service.enforce_limit",
                new_callable=AsyncMock,
            ),
        ):
            from app.modules.quota.service import check_upload_quota

            # Simulating a reupload call — same function, different call site
            with pytest.raises(HTTPException) as exc_info:
                await check_upload_quota(db, user_id, 100, request)

        assert exc_info.value.status_code == 413
        assert "Storage quota exceeded" in exc_info.value.detail


# ---------------------------------------------------------------------------
# Tests for check_dataset_count_quota
# ---------------------------------------------------------------------------


class TestCheckDatasetCountQuota:
    async def _check(
        self, *, dataset_count: int, cap: int, admitted: int = 0
    ) -> AsyncMock:
        user_id = uuid.uuid4()
        db = _make_mock_db(
            bytes_used=9_000_000,
            dataset_count=dataset_count,
            expected_user_id=user_id,
        )
        request = _make_request()
        with (
            patch(
                "app.modules.quota.service.MAX_STORAGE_BYTES_PER_USER.get",
                new_callable=AsyncMock,
                return_value=1,  # over the byte cap, which this check ignores
            ),
            patch(
                "app.modules.quota.service.MAX_DATASETS_PER_USER.get",
                new_callable=AsyncMock,
                return_value=cap,
            ),
            patch(
                "app.modules.quota.service.enforce_limit",
                new_callable=AsyncMock,
            ) as enforce,
        ):
            from app.modules.quota.service import check_dataset_count_quota

            await check_dataset_count_quota(db, user_id, request, admitted=admitted)
        assert enforce.await_args.args[0] is request
        return enforce

    async def test_at_the_cap_raises_422(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await self._check(dataset_count=5, cap=5)

        assert exc_info.value.status_code == 422
        assert exc_info.value.detail == "Dataset quota exceeded: 5 of 5 datasets used"

    async def test_below_the_cap_charges_one_more_dataset(self) -> None:
        enforce = await self._check(dataset_count=4, cap=5)

        assert enforce.await_args.args[1:] == ("dataset_count", 5)
        enforce.assert_awaited_once()

    async def test_unlimited_never_raises(self) -> None:
        enforce = await self._check(dataset_count=99_999, cap=0)

        assert enforce.await_args.args[1:] == ("dataset_count", 100_000)

    async def test_datasets_admitted_earlier_in_the_request_count(self) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await self._check(dataset_count=3, cap=5, admitted=2)

        assert exc_info.value.detail == "Dataset quota exceeded: 5 of 5 datasets used"
        enforce = await self._check(dataset_count=3, cap=5, admitted=1)
        assert enforce.await_args.args[1:] == ("dataset_count", 5)
