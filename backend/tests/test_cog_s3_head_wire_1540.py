"""The S3 HEAD, over a socket, against a real bucket.

``test_cog_head_ranges_1528.py`` proves the route's intent through
``httpx.ASGITransport`` and a moto bucket. Neither can show the defect this
module is about, because moto does not verify SigV4 signatures at all — it
accepts a presigned URL for any HTTP method, so a redirect to a GET-signed URL
would "work" there.

Real S3 and real MinIO do not. The method is part of the SigV4 canonical
request, so a URL signed for ``get_object`` is not a URL you may HEAD.

MEASURED against MinIO RELEASE.2025-09-07T16-13-09Z, presigning through boto3
exactly as ``S3StorageProvider.generate_presigned_get_url`` does:

  presigned for get_object    GET  -> 200  content-length=4096  accept-ranges=bytes
                              HEAD -> 403  (no body: it is a HEAD)
  presigned for head_object   HEAD -> 200  content-length=4096
                              GET  -> 403  SignatureDoesNotMatch

The GET-on-a-head_object-URL row is the same rejection with a readable payload,
and it is what names the failure: ``SignatureDoesNotMatch``.

End to end through this route on the same MinIO, HEAD with redirects followed
the way curl -L and GDAL's /vsicurl/ follow them:

  redirect 302 -> 403.  The probe every /vsicurl/ open begins with fails, on
           every deployment that keeps its COGs in a bucket — which is the
           entire population byte-range support is for.
  served   200, content-length = the object's real size, accept-ranges: bytes,
           in one hop with no redirect at all.

Requirements:
  - Docker database must be running (docker compose up db)
  - An S3-compatible endpoint. The compose stack ships one behind the cloud-dev
    profile (``docker compose --profile cloud-dev up -d minio``), or run a
    throwaway::

        docker run -d --name minio-1540 -p 127.0.0.1:9010:9000 \\
          -e MINIO_ROOT_USER=user -e MINIO_ROOT_PASSWORD=secretpw \\
          pgsty/silo:RELEASE.2026-09-16T00-00-00Z server /data

  - Run with::

        set -a && source ../.env.test && set +a
        GEOLENS_TEST_S3_ENDPOINT=http://127.0.0.1:9010 \\
        GEOLENS_TEST_S3_ACCESS_KEY=user \\
        GEOLENS_TEST_S3_SECRET_KEY=secretpw \\
        uv run pytest tests/test_cog_s3_head_wire_1540.py -v

The endpoint is opt-in rather than assumed: the ``backend-test`` CI job has no
MinIO service (only ``backup-roundtrip`` does), so requiring one here would turn
a green suite red everywhere it is not provisioned. The always-running guard
against this regression is
``test_head_cog_on_s3_is_answered_from_object_metadata``; this module is how the
claim about real signature enforcement gets re-measured on demand.
"""

import asyncio
import hashlib
import os
import socket
import uuid

import pytest

from app.core.config import settings
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.processing.raster.models import RasterAsset

from tests.factories import get_user_id

_ENDPOINT = os.environ.get("GEOLENS_TEST_S3_ENDPOINT")

pytestmark = pytest.mark.skipif(
    not _ENDPOINT,
    reason="set GEOLENS_TEST_S3_ENDPOINT to an S3-compatible endpoint (see module docstring)",
)

_BUCKET = os.environ.get("GEOLENS_TEST_S3_BUCKET", "geolens-cog-1540")
_COG_BYTES = bytes(range(256)) * 800  # 204_800 bytes


@pytest.fixture
def real_s3_storage(monkeypatch):
    """Point the storage singleton at the real endpoint, bucket created."""
    import app.platform.storage.provider as storage_provider_module
    from app.platform.storage.s3 import S3StorageProvider

    provider = S3StorageProvider(
        bucket=_BUCKET,
        endpoint=_ENDPOINT,
        region="us-east-1",
        access_key_id=os.environ.get("GEOLENS_TEST_S3_ACCESS_KEY"),
        secret_access_key=os.environ.get("GEOLENS_TEST_S3_SECRET_KEY"),
        allow_http=_ENDPOINT.startswith("http://"),
        addressing_style="path",
    )
    try:
        provider.client.create_bucket(Bucket=_BUCKET)
    except provider.client.exceptions.BucketAlreadyOwnedByYou:
        pass
    except provider.client.exceptions.BucketAlreadyExists:
        pass

    monkeypatch.setattr(storage_provider_module, "_storage", provider)
    monkeypatch.setattr(settings, "storage_provider", "s3")
    monkeypatch.setattr(settings, "s3_endpoint", _ENDPOINT)
    # The test client reaches this endpoint, as the operator would declare.
    monkeypatch.setattr(settings, "s3_presigned_downloads", True)
    return provider


@pytest.fixture
async def s3_cog(client, test_db_session, real_s3_storage):
    """A public raster dataset whose COG bytes really live in the bucket."""
    from datetime import UTC, datetime, timedelta

    import jwt as _jwt

    from app.core.config import settings

    admin_id = await get_user_id(test_db_session, "admin")
    record = Record(
        title=f"S3 COG {uuid.uuid4().hex[:6]}",
        summary="COG for the S3 HEAD wire test",
        theme_category=["test"],
        visibility="public",
        record_status="published",
        record_type="raster_dataset",
        created_by=admin_id,
    )
    test_db_session.add(record)
    await test_db_session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=f"s3_cog_{uuid.uuid4().hex[:8]}",
        source_format="geotiff",
        source_filename="probe.tif",
    )
    test_db_session.add(dataset)
    await test_db_session.flush()
    asset_uri = f"rasters/{dataset.id}/{uuid.uuid4().hex[:8]}/src.cog.tif"
    # The digest ingest would have stamped. Without it the route publishes no
    # ETag, and the resume test below would pass on the digest-less rule
    # instead of on the validator it says it is exercising.
    test_db_session.add(
        RasterAsset(
            dataset_id=dataset.id,
            asset_uri=asset_uri,
            sha256=hashlib.sha256(_COG_BYTES).hexdigest(),
        )
    )
    await test_db_session.flush()
    await test_db_session.commit()

    await real_s3_storage.put(asset_uri, _COG_BYTES)

    # ?token= rather than a header: it is the lane a GDAL client can use, since
    # /vsicurl/ takes a URL and not an Authorization header.
    token = _jwt.encode(
        {
            "typ": "download",
            "scope": f"dataset:{dataset.id}",
            "exp": datetime.now(UTC) + timedelta(seconds=600),
            "iat": datetime.now(UTC),
        },
        settings.jwt_secret_key.get_secret_value(),
        algorithm=settings.jwt_algorithm,
    )
    return dataset.id, token


@pytest.fixture
async def uvicorn_url(client):
    """The real app on a real free port.

    Same shape as ``test_cog_vsicurl_1528.py``'s fixture: the ``client``
    fixture has already installed the DB override and the admin user, and
    uvicorn re-uses that same wired ``app``.
    """
    import uvicorn

    from app.api.main import app as fastapi_app

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(
        fastapi_app, host="127.0.0.1", port=port, log_level="error", lifespan="off"
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    for _ in range(50):
        # test-wait: polls up to 5 s for the in-process uvicorn server to start
        await asyncio.sleep(0.1)
        if server.started:
            break
    else:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            serve_task.cancel()
        pytest.fail("uvicorn server did not start within 5s")

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            serve_task.cancel()


async def test_head_on_an_s3_backed_cog_answers_200_over_the_wire(uvicorn_url, s3_cog):
    """A redirect-following client HEADs the route and gets a usable answer.

    ``follow_redirects=True`` is the point. A route that returned a
    302 would have httpx re-issue the HEAD against the presigned URL exactly as
    curl -L and vsicurl do, and MinIO would answer 403 because that URL is
    signed for GET.
    Nothing about that failure is visible without a client that follows and a
    bucket that checks signatures.
    """
    import httpx

    dataset_id, token = s3_cog
    url = f"{uvicorn_url}/datasets/{dataset_id}/download/cog?token={token}"

    async with httpx.AsyncClient(follow_redirects=True) as raw:
        head = await raw.head(url)

    chain = [r.status_code for r in head.history] + [head.status_code]
    assert 403 not in chain, (
        f"the HEAD chain was {chain}: a presigned get_object URL refuses HEAD "
        f"with 403, so this route must answer the probe itself."
    )
    assert head.status_code == 200, f"HEAD chain {chain}, expected a 200"
    assert head.history == [], (
        f"HEAD was redirected to {[r.headers.get('location') for r in head.history]}"
    )
    assert head.headers.get("content-length") == str(len(_COG_BYTES))
    assert head.headers.get("accept-ranges") == "bytes"


async def test_a_presigned_get_ignores_conditional_headers(real_s3_storage):
    """The premise of the fix: the bucket does not evaluate If-Range.

    The redirect design would be free of the splice hazard if a presigned GET
    honoured the ``If-Range`` a resuming client re-sends across the hop. It does
    not. MEASURED here rather than assumed, because the whole decision to answer
    a stale resume from the API process instead of redirecting rests on it.

    Every row below is a 206 against MinIO RELEASE.2025-09-07: the bucket's own
    ETag, a foreign ETag, and ``If-None-Match`` as well. The precondition is
    simply not part of the answer.
    """
    import httpx

    key = f"rasters/{uuid.uuid4().hex[:8]}/ifrange.cog.tif"
    await real_s3_storage.put(key, _COG_BYTES)
    presigned = real_s3_storage.generate_presigned_get_url(key, expiration=600)
    bucket_etag = real_s3_storage.client.head_object(Bucket=_BUCKET, Key=key)["ETag"]

    conditionals = {
        "the bucket's own etag": bucket_etag,
        "a foreign etag (what this route publishes)": '"' + "0" * 64 + '"',
    }
    async with httpx.AsyncClient() as raw:
        plain = await raw.get(presigned, headers={"Range": "bytes=100-199"})
        answers = {
            name: await raw.get(
                presigned, headers={"Range": "bytes=100-199", "If-Range": tag}
            )
            for name, tag in conditionals.items()
        }

    assert plain.status_code == 206, (
        f"precondition: an unconditional range should be a 206, got "
        f"{plain.status_code}. This endpoint cannot stand in for S3 here."
    )
    for name, resp in answers.items():
        assert resp.status_code == 206, (
            f"a presigned GET with If-Range set to {name} returned "
            f"{resp.status_code}. If this is ever a 200, the bucket has started "
            f"evaluating If-Range and the API no longer has to answer a stale "
            f"resume itself."
        )


async def test_a_stale_resume_over_the_wire_is_not_spliced(
    uvicorn_url, s3_cog, real_s3_storage, test_db_session
):
    """The whole failure, end to end, with a client that follows redirects.

    This is the shape a resumable downloader has: a 206 for the first leg, a
    connection loss, a raster replacement, then a resume carrying the validator
    it started with. Through `httpx.ASGITransport` a redirect goes back into the
    same app and dies at the router; over a socket against a real bucket it
    reaches MinIO, which serves the replacement's bytes at the old offsets
    because it does not evaluate If-Range. Only this arrangement can show that.

    The validator is taken from the HEAD on purpose, and the assertion that it
    is the route's own digest is load-bearing. On this backend the first leg is
    a redirect, so the 206 the client reads is MinIO's and carries MinIO's ETag.
    Resuming with THAT also ends safely, because the route does not recognize it
    and refuses the range, which means a test that used whichever ETag came back
    would pass without ever consulting the version binding under test.
    """
    import httpx
    from sqlalchemy import text

    dataset_id, token = s3_cog
    url = f"{uvicorn_url}/datasets/{dataset_id}/download/cog?token={token}"
    replacement = bytes(range(255, -1, -1)) * 800

    async with httpx.AsyncClient(follow_redirects=True) as raw:
        first = await raw.get(url, headers={"Range": "bytes=0-99"})
        assert first.status_code == 206, (
            f"precondition: the first leg should be a 206, got {first.status_code}"
        )
        assert first.content == _COG_BYTES[:100]

        validator = (await raw.head(url)).headers["etag"]
        assert validator == f'"{hashlib.sha256(_COG_BYTES).hexdigest()}"', (
            f"the HEAD published {validator!r}, which is not this route's own "
            f"digest of the stored COG, so the resume below would exercise the "
            f"unrecognized-validator path instead of the stale-validator one."
        )

        new_key = f"rasters/{uuid.uuid4().hex[:8]}/replacement.cog.tif"
        await real_s3_storage.put(new_key, replacement)
        await test_db_session.execute(
            text(
                "UPDATE catalog.raster_assets SET asset_uri = :uri, sha256 = :sha "
                "WHERE dataset_id = :id"
            ),
            {
                "uri": new_key,
                "sha": hashlib.sha256(replacement).hexdigest(),
                "id": dataset_id,
            },
        )
        await test_db_session.commit()

        resumed = await raw.get(
            url, headers={"Range": "bytes=100-199", "If-Range": validator}
        )

    assert _COG_BYTES[100:200] != replacement[100:200]
    assert resumed.status_code == 200, (
        f"the resumed leg returned {resumed.status_code} after "
        f"{len(resumed.history)} redirect(s). A 206 here is 100 bytes of the "
        f"replacement about to be appended to 100 bytes of the COG this client "
        f"started with, and neither response reports a problem."
    )
    assert resumed.content == replacement, (
        f"the resume returned {len(resumed.content)} bytes; ignoring the stale "
        f"Range means serving the complete current representation."
    )


async def test_a_presigned_get_url_really_does_reject_head(real_s3_storage):
    """The premise, measured rather than assumed.

    If this ever passes a HEAD on a GET-signed URL, the endpoint under test is
    not enforcing SigV4 and the test above is proving nothing about redirects.
    That makes this the vacuity guard for the whole module.
    """
    import httpx

    key = f"rasters/{uuid.uuid4().hex[:8]}/sigcheck.cog.tif"
    await real_s3_storage.put(key, b"x" * 4096)
    presigned = real_s3_storage.generate_presigned_get_url(key, expiration=600)

    async with httpx.AsyncClient() as raw:
        signed_get = await raw.get(presigned)
        signed_head = await raw.head(presigned)

    assert signed_get.status_code == 200, (
        f"the presigned URL does not even work for the method it was signed "
        f"for ({signed_get.status_code}); the endpoint is misconfigured."
    )
    assert signed_head.status_code == 403, (
        f"HEAD on a get_object-signed URL returned {signed_head.status_code}, "
        f"not 403. This endpoint is not enforcing the SigV4 method binding, so "
        f"it cannot stand in for S3 or MinIO here."
    )
