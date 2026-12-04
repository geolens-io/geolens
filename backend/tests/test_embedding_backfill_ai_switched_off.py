"""A running embedding backfill stops at the next batch once AI is switched off."""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient

from app.modules.admin.backfill_jobs import (
    EMBEDDING_BACKFILL_METADATA_KEY,
    run_embedding_backfill,
)
from app.platform.jobs.models import IngestJob
from tests.test_embedding_backfill import (
    _make_query_result,
    _make_record,
    _patch_backfill_gates,
)

pytestmark = pytest.mark.anyio

_FORCE_URL = "/admin/backfill-embeddings/?force=true"


async def test_switching_ai_off_between_batches_stops_the_provider_calls():
    import app.processing.embeddings.backfill as backfill_module
    from app.processing.embeddings.backfill import (
        AIDisabledDuringRun,
        backfill_embeddings,
    )

    records = [_make_record(title=f"Dataset {i}") for i in range(3)]
    session = AsyncMock()
    session.execute = AsyncMock(return_value=_make_query_result(records))
    ai = {"enabled": True}

    async def _ai_enabled(_session) -> bool:
        return ai["enabled"]

    async def _switch_off_after_first_batch(processed: int, _total: int) -> None:
        if processed:
            ai["enabled"] = False

    with ExitStack() as stack:
        _patch_backfill_gates(stack)
        stack.enter_context(patch.object(backfill_module, "_BATCH_SIZE", 1))
        stack.enter_context(
            patch.object(backfill_module.AI_ENABLED, "get_uncached", _ai_enabled)
        )
        provider = stack.enter_context(
            patch.object(
                backfill_module, "generate_embeddings_batch", new_callable=AsyncMock
            )
        )
        provider.return_value = [[0.1] * 3]
        with pytest.raises(AIDisabledDuringRun, match="AI features were switched off"):
            await backfill_embeddings(
                session, on_progress=_switch_off_after_first_batch
            )

    assert provider.await_count == 1


async def test_the_job_says_ai_was_switched_off(
    client: AsyncClient, admin_auth_header: dict, test_db_session, monkeypatch
):
    import app.processing.embeddings.backfill as backfill_module
    from app.modules.admin import router as admin_router
    from app.processing.embeddings.backfill import AIDisabledDuringRun

    async def _stopped_backfill(session, **_kwargs):
        raise AIDisabledDuringRun(3)

    monkeypatch.setattr(backfill_module, "backfill_embeddings", _stopped_backfill)
    with patch.object(
        admin_router, "defer_async_with_tenant", AsyncMock()
    ) as mock_defer:
        resp = await client.post(_FORCE_URL, headers=admin_auth_header)
    assert resp.status_code == 200, resp.text

    await run_embedding_backfill(**mock_defer.await_args.kwargs)

    job = await test_db_session.get(IngestJob, uuid.UUID(resp.json()["job_id"]))
    assert job is not None
    assert job.status == "failed"
    backfill = (job.user_metadata or {})[EMBEDDING_BACKFILL_METADATA_KEY]
    assert backfill["error_code"] == "ai_disabled"
    assert "AI features were switched off" in (job.error_message or "")


async def test_a_force_run_rechecks_ai_before_its_preflight_request(
    test_db_session, monkeypatch
):
    import app.processing.embeddings.backfill as backfill_module
    from app.processing.embeddings.backfill import AIDisabledDuringRun
    from tests.test_embedding_backfill_force_guard import _pin_model, _seed_embedding

    await _seed_embedding(test_db_session, "Force After AI Off")
    _pin_model(monkeypatch, "force-ai-off-model")
    # The cached gate still says on; the setting itself is already off.
    monkeypatch.setattr(backfill_module.AI_ENABLED, "get", AsyncMock(return_value=True))
    monkeypatch.setattr(
        backfill_module.AI_ENABLED, "get_uncached", AsyncMock(return_value=False)
    )
    provider = AsyncMock(return_value=[[1.0] + [0.0] * 1535])
    monkeypatch.setattr(backfill_module, "generate_embeddings_batch", provider)

    with pytest.raises(AIDisabledDuringRun):
        await backfill_module.backfill_embeddings(test_db_session, force=True)

    provider.assert_not_awaited()


@pytest.mark.parametrize("dispatch", ["batch", "per_record"])
async def test_ai_switched_off_during_endpoint_resolution_sends_nothing(dispatch):
    import app.processing.embeddings.backfill as backfill_module
    from app.processing.embeddings.backfill import (
        AIDisabledDuringRun,
        backfill_embeddings,
    )

    records = [_make_record(title=f"Dataset {i}") for i in range(2)]
    session = AsyncMock()
    session.execute = AsyncMock(return_value=_make_query_result(records))
    ai = {"enabled": True}
    in_drift_check = {"now": False}
    real_drift = backfill_module._pinned_config_drift
    real_resolve = backfill_module.resolve_embedding_base_url

    async def _ai_enabled(_session) -> bool:
        return ai["enabled"]

    async def _drift(*args, **kwargs):
        in_drift_check["now"] = True
        try:
            return await real_drift(*args, **kwargs)
        finally:
            in_drift_check["now"] = False

    provider = AsyncMock()

    async def _resolve_endpoint(*args, **kwargs):
        # The batch case switches off before the first send; the per-record
        # case after the batch send fails, before its retries.
        armed = dispatch == "batch" or provider.await_count >= 1
        if in_drift_check["now"] and armed:
            ai["enabled"] = False
        return await real_resolve(*args, **kwargs)

    if dispatch == "batch":
        provider.return_value = [[0.1] * 3, [0.2] * 3]
    else:
        provider.side_effect = [RuntimeError("batch refused"), [[0.1] * 3]]

    with ExitStack() as stack:
        _patch_backfill_gates(stack)
        stack.enter_context(
            patch.object(backfill_module.AI_ENABLED, "get_uncached", _ai_enabled)
        )
        stack.enter_context(
            patch.object(backfill_module, "_pinned_config_drift", _drift)
        )
        stack.enter_context(
            patch.object(
                backfill_module, "resolve_embedding_base_url", _resolve_endpoint
            )
        )
        stack.enter_context(
            patch.object(backfill_module, "generate_embeddings_batch", provider)
        )
        with pytest.raises(AIDisabledDuringRun):
            await backfill_embeddings(session)

    assert provider.await_count == (0 if dispatch == "batch" else 1)


async def test_ai_switched_off_during_the_call_keeps_that_batch():
    """A batch embedded while AI is switched off commits; the next call never goes out."""
    import app.processing.embeddings.backfill as backfill_module
    from app.processing.embeddings.backfill import (
        AIDisabledDuringRun,
        backfill_embeddings,
    )

    records = [_make_record(title=f"Dataset {i}") for i in range(2)]
    session = AsyncMock()
    session.execute = AsyncMock(return_value=_make_query_result(records))
    ai = {"enabled": True}

    async def _ai_enabled(_session) -> bool:
        return ai["enabled"]

    async def _provider_while_switched_off(texts, *_args, **_kwargs):
        ai["enabled"] = False
        return [[0.1] * 3 for _ in texts]

    with ExitStack() as stack:
        _patch_backfill_gates(stack)
        stack.enter_context(patch.object(backfill_module, "_BATCH_SIZE", 1))
        stack.enter_context(
            patch.object(backfill_module.AI_ENABLED, "get_uncached", _ai_enabled)
        )
        stack.enter_context(
            patch.object(
                backfill_module,
                "_replace_current_embeddings",
                AsyncMock(side_effect=lambda _s, rows, *_a, **_k: len(rows)),
            )
        )
        provider = stack.enter_context(
            patch.object(
                backfill_module,
                "generate_embeddings_batch",
                AsyncMock(side_effect=_provider_while_switched_off),
            )
        )
        with pytest.raises(AIDisabledDuringRun, match="stopped after 1 records"):
            await backfill_embeddings(session)

    assert provider.await_count == 1
    session.commit.assert_awaited()
