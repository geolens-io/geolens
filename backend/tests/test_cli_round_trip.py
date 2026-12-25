"""Round-trip integration test for the CLI.

Mirrors backend/tests/test_sdks_round_trip.py's discipline exactly:

  * Module-level skip when ``sdks/python/`` or ``cli/`` source trees are absent
    (the docker ``api`` container case — its volume mounts include only
    ``backend/{app,alembic,tests}``). Host pytest and full-checkout CI runners
    exercise this module.
  * Mocked OS keyring via ``monkeypatch`` so tests never touch the host
    keychain.

**Transport choice:** Option C —
*uvicorn-on-free-port*. The sketch proposed Option B (sync
``httpx.Client(transport=ASGITransport(app=app))``) but the spike showed it
is structurally infeasible: ``httpx.ASGITransport`` (in httpx 0.28.1, the
SDK's pinned range) implements only ``handle_async_request`` and the async
context-manager protocol — there is no ``handle_request`` or ``__enter__``
on ASGITransport, so a sync ``httpx.Client`` over it raises
``AttributeError`` on construction (``__enter__``) and on ``.get()``
(``handle_request``). The CLI's command bodies use
``client.get_httpx_client()`` (sync) for every SDK call; rerouting them
through an async ASGI bridge would require monkey-patching every
``sync_detailed`` call site.

Option C — ``uvicorn`` bound to a free port on 127.0.0.1 — is the same
proven pattern the TypeScript half uses
(``test_typescript_round_trip`` in test_sdks_round_trip.py:300-391). Pros:
the CLI's ``sync_detailed`` calls go over a real socket exactly as in
production; the test isomorphism is one-to-one. Cons: ~2-3 s of test
startup; the CliRunner.invoke call must run in a worker thread so the
asyncio event loop can keep serving uvicorn while the CLI's blocking httpx
calls fire (same pattern used for ``subprocess.run``).

Tests use Typer's ``CliRunner`` to invoke ``geolens`` commands and assert
on exit codes + output. The unit slices in ``cli/tests/`` already cover
each command's logic with mocked SDKs; this module is the smoke gate that
proves the pieces compose end-to-end.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import sys as _sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

# ---------- Module-level skip guards (PATTERNS.md §`backend/tests/test_cli_round_trip.py`) ----------

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_SDK_PY_PATH = _REPO_ROOT / "sdks" / "python"
_CLI_PATH = _REPO_ROOT / "cli"

if not (_SDK_PY_PATH / "geolens" / "auth.py").is_file():
    # pytest.skip kept inline: allow_module_level=True is required at module
    # scope to abort the rest of the import chain (the SDK + CLI imports below
    # would fail) before any test functions are defined.
    pytest.skip(
        "geolens source tree not present at "
        f"{_SDK_PY_PATH} (expected when running inside the api container; "
        "host pytest and full-checkout CI runners exercise this module)",
        allow_module_level=True,
    )
if not (_CLI_PATH / "geolens_cli" / "main.py").is_file():
    # pytest.skip kept inline: allow_module_level=True — same reason as above,
    # CLI tree absence is checked at module scope before geolens_cli import.
    pytest.skip(
        "geolens_cli source tree not present at "
        f"{_CLI_PATH} (expected when running inside the api container; "
        "host pytest and full-checkout CI runners exercise this module)",
        allow_module_level=True,
    )

for p in (_SDK_PY_PATH, _CLI_PATH):
    if str(p) not in _sys.path:
        _sys.path.insert(0, str(p))

# The geolens_cli import chain pulls in `keyring` (a CLI dep, not a backend
# dep). Guard the import so Backend Tests CI — which only installs
# backend/pyproject.toml deps — skips this module cleanly when the CLI's
# transitive deps aren't available. CLI Tests CI installs both trees and
# exercises this module fully.
try:
    from geolens_cli.main import app  # noqa: E402
except ImportError as _import_err:
    # pytest.skip kept inline: skip is inside try/except (cannot model the
    # exception path with a decorator) and the reason f-string interpolates
    # the live ImportError message; allow_module_level=True is required at
    # module scope.
    pytest.skip(
        f"geolens_cli imports failed (likely missing optional dep: {_import_err}); "
        "Backend Tests CI doesn't install CLI deps. Host pytest and the "
        "CLI Tests CI runner exercise this module.",
        allow_module_level=True,
    )


# ---------- Fixtures ----------


@pytest.fixture
def in_memory_keyring(monkeypatch):
    """Monkeypatch ``keyring`` to an in-memory dict.

    Mirrors test_sdks_round_trip's discipline of never touching host state.
    The CLI's ``geolens_cli.auth`` module imports ``keyring`` at module
    level; patching the canonical attribute redirects every call site.
    """
    store: dict[tuple[str, str], str] = {}

    def set_password(svc, user, pwd):
        store[(svc, user)] = pwd

    def get_password(svc, user):
        return store.get((svc, user))

    def delete_password(svc, user):
        store.pop((svc, user), None)

    monkeypatch.setattr("keyring.set_password", set_password)
    monkeypatch.setattr("keyring.get_password", get_password)
    monkeypatch.setattr("keyring.delete_password", delete_password)
    return store


@pytest.fixture
def cli_xdg_home(monkeypatch, tmp_path):
    """Isolate CLI login and subsequent commands from the developer's profile."""
    monkeypatch.delenv("GEOLENS_INSTANCE", raising=False)
    monkeypatch.delenv("GEOLENS_TOKEN", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def runner():
    """Typer's CliRunner for in-process command invocation."""
    return CliRunner()


@pytest.fixture
async def uvicorn_url(client, admin_auth_header):
    """Spin up the FastAPI app on a real free port via uvicorn.

    Mirrors test_sdks_round_trip.py:300-391's TypeScript-half pattern. The
    ``client`` fixture has already configured DB overrides + admin user +
    storage stub; uvicorn re-uses that fully wired ``app`` instance.
    Yields ``(base_url, token)`` so each test can run ``geolens login
    <base_url> --token <token>`` to wire credentials.
    """
    import uvicorn

    from app.api.main import app as fastapi_app

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(
        fastapi_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())

    # Wait for server-up (mirrors test_sdks_round_trip.py:341-353 verbatim).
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

    base_url = f"http://127.0.0.1:{port}"
    token = admin_auth_header["Authorization"].removeprefix("Bearer ")
    try:
        yield base_url, token
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(serve_task, timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            serve_task.cancel()


async def _invoke(runner: CliRunner, args: list[str]):
    """Run CliRunner.invoke in a worker thread.

    The CLI's commands call ``sync_detailed`` which blocks on an httpx HTTP
    request to the uvicorn server. If we ran ``runner.invoke`` directly on
    the asyncio event loop, the loop would block — uvicorn would stop
    serving — the CLI's request would hang — deadlock. Running invoke in a
    worker thread keeps the loop free to serve while the CLI thread drives
    the test. Same pattern as test_sdks_round_trip.py:371-379.
    """
    return await asyncio.to_thread(runner.invoke, app, args)


# ---------- Tests ----------


class TestLoginRoundTrip:
    """``geolens login`` round-trips against a real backend."""

    @pytest.mark.anyio
    async def test_login_with_token_flag_no_keyring(
        self, runner, cli_xdg_home, in_memory_keyring, uvicorn_url
    ) -> None:
        """``--token <jwt> --no-keyring`` writes to credentials.toml."""
        base_url, token = uvicorn_url
        result = await _invoke(
            runner,
            ["login", base_url, "--token", token, "--no-keyring"],
        )
        assert result.exit_code == 0, result.output
        # Verify credentials.toml round-tripped via the public loader.
        # Login canonicalizes the instance to <url>/api (the app's
        # root_path="/api"), so creds are stored + loaded under that key.
        from geolens_cli import auth as _auth
        from geolens_cli.config import normalize_instance_url

        loaded = _auth.load_bearer_token(normalize_instance_url(base_url))
        assert loaded is not None
        assert loaded.value == token

    @pytest.mark.anyio
    async def test_login_with_token_flag_keyring(
        self, runner, cli_xdg_home, in_memory_keyring, uvicorn_url
    ) -> None:
        """``--token <jwt>`` (no --no-keyring) lands in the keyring."""
        base_url, token = uvicorn_url
        result = await _invoke(
            runner,
            ["login", base_url, "--token", token],
        )
        assert result.exit_code == 0, result.output
        # The mocked keyring stores the token under (service, instance). The CLI
        # canonicalizes the instance to <url>/api (root_path="/api"), so that is
        # the storage/lookup key.
        from geolens_cli.config import normalize_instance_url

        assert (
            in_memory_keyring.get(("geolens", normalize_instance_url(base_url)))
            == token
        )

    def test_login_token_and_api_key_mutually_exclusive(
        self, runner, cli_xdg_home
    ) -> None:
        """Misuse of mutually-exclusive auth flags exits 2 (EXIT_USAGE)."""
        result = runner.invoke(
            app,
            ["login", "http://test", "--token", "x", "--api-key", "y"],
        )
        assert result.exit_code == 2, result.output


class TestWhoamiRoundTrip:
    """``GET /auth/me`` round-trip after login."""

    @pytest.mark.anyio
    async def test_whoami_after_login(
        self, runner, cli_xdg_home, in_memory_keyring, uvicorn_url
    ) -> None:
        base_url, token = uvicorn_url
        # First login (puts token in mocked keyring + writes config.toml)
        login_result = await _invoke(runner, ["login", base_url, "--token", token])
        assert login_result.exit_code == 0, login_result.output
        # Then whoami: hits /auth/me on the live uvicorn instance
        result = await _invoke(runner, ["whoami"])
        assert result.exit_code == 0, result.output
        # Admin user is seeded by conftest; output should contain admin or @
        out_lower = result.output.lower()
        assert "admin" in out_lower or "@" in result.output, result.output


class TestScanDryRun:
    """``geolens scan`` is pure local I/O; no SDK or backend."""

    def test_scan_classifies_geojson(self, runner, tmp_path) -> None:
        fixture_src = (
            _REPO_ROOT
            / "backend"
            / "tests"
            / "fixtures"
            / "ingest"
            / "basic_attrs.geojson"
        )
        target = tmp_path / "data.geojson"
        target.write_bytes(fixture_src.read_bytes())
        result = runner.invoke(app, ["scan", str(tmp_path), "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        paths = {item["path"]: item for item in payload}
        data_item = next(v for k, v in paths.items() if k.endswith("data.geojson"))
        assert data_item["format"] == "geojson"
        assert data_item["ingest"] is True


class TestPublishRoundTrip:
    """Upload, preview, and commit a file over a real HTTP connection."""

    @pytest.mark.anyio
    async def test_publish_geojson_runs_three_step_flow(
        self, runner, cli_xdg_home, in_memory_keyring, uvicorn_url, tmp_path
    ) -> None:
        from procrastinate.jobs import JobDeferrer

        from app.processing.ingest.tasks import ingest_file

        if shutil.which("ogrinfo") is None:
            pytest.fail(
                "Install the GDAL command-line tools (ogrinfo) to test publishing."
            )

        base_url, token = uvicorn_url
        login = await _invoke(runner, ["login", base_url, "--token", token])
        assert login.exit_code == 0, login.output

        fixture_src = (
            _REPO_ROOT
            / "backend"
            / "tests"
            / "fixtures"
            / "ingest"
            / "basic_attrs.geojson"
        )
        target = tmp_path / "cities.geojson"
        target.write_bytes(fixture_src.read_bytes())

        # Stop at queue submission so the test can run without a worker.
        with patch.object(
            JobDeferrer, "defer_async", autospec=True, return_value=1
        ) as defer:
            result = await _invoke(runner, ["publish", str(target), "--no-wait"])

        assert result.exit_code == 0, result.output
        defer.assert_awaited_once()
        (deferrer,) = defer.await_args.args
        assert deferrer.job.task_name == ingest_file.name
        job_id = defer.await_args.kwargs["job_id"]
        assert (
            f"Import queued as job {job_id}. "
            f"Check it with: geolens status --job {job_id}"
            in result.output.splitlines()
        )


def _write_first_catalog_manifest(tmp_path: Path) -> Path:
    source_root = _REPO_ROOT / "examples" / "manifests" / "first-catalog"
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    (staging / "city-parks.geojson").write_bytes(
        (source_root / "city-parks.geojson").read_bytes()
    )
    manifest = tmp_path / "geolens.yaml"
    manifest.write_text(
        (source_root / "geolens.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return manifest


async def _search_live_catalog(base_url: str, token: str, query: str) -> dict:
    from geolens import GeolensClient

    sdk = GeolensClient(base_url=base_url, bearer_token=token)
    http_client = sdk.client.get_httpx_client()
    try:
        response = await asyncio.to_thread(
            http_client.get,
            "/search/datasets/",
            params={"q": query},
        )
        assert response.status_code == 200, response.text
        return response.json()
    finally:
        await asyncio.to_thread(http_client.close)


class TestManifestApplyRoundTrip:
    """Live CLI manifest apply smoke over uvicorn."""

    @pytest.mark.anyio
    async def test_apply_dry_run_reaches_manifest_endpoint(
        self,
        runner,
        cli_xdg_home,
        in_memory_keyring,
        uvicorn_url,
        tmp_path,
        monkeypatch,
    ) -> None:
        base_url, token = uvicorn_url
        await _invoke(runner, ["login", base_url, "--token", token])
        manifest = _write_first_catalog_manifest(tmp_path)
        monkeypatch.chdir(tmp_path)

        result = await _invoke(
            runner,
            ["--json", "apply", "--dry-run", str(manifest)],
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["dry_run"] is True
        assert payload["counts"]["create"] >= 1
        results = {entry["dataset_key"]: entry for entry in payload["results"]}
        assert results["city-parks"]["action"] == "create"

    @pytest.mark.anyio
    @pytest.mark.requires_ogr2ogr
    async def test_apply_write_mode_creates_browsable_first_catalog_dataset(
        self,
        runner,
        cli_xdg_home,
        in_memory_keyring,
        uvicorn_url,
        tmp_path,
        monkeypatch,
    ) -> None:
        from app.processing.ingest.tasks_vector import ingest_file
        from sqlalchemy import inspect as sa_inspect

        base_url, token = uvicorn_url
        await _invoke(runner, ["login", base_url, "--token", token])
        manifest = _write_first_catalog_manifest(tmp_path)
        monkeypatch.chdir(tmp_path)
        queued: dict[str, str] = {}

        async def _capture_vector_ingest(job, user_id, *, db, token=None) -> None:
            queued["job_id"] = str(sa_inspect(job).identity[0])
            queued["attempt_id"] = str(job.attempt_id)
            queued["file_path"] = job.__dict__.get("file_path") or (
                "staging/city-parks.geojson"
            )
            queued["user_id"] = str(user_id)

        with patch(
            "app.processing.ingest.manifest_service.queue_ingest_job",
            new=_capture_vector_ingest,
        ):
            result = await _invoke(
                runner,
                ["--json", "apply", str(manifest)],
            )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        results = {entry["dataset_key"]: entry for entry in payload["results"]}
        city_parks = results["city-parks"]
        assert city_parks["action"] == "create"
        assert city_parks["job_id"]
        assert city_parks["job_id"] == queued["job_id"]

        async def _fake_run_ogrinfo(file_path, layer_name=None, original_filename=None):
            return {
                "columns": [{"name": "name", "type": "String"}],
                "geometry_type": "Point",
                "srid": 4326,
            }

        async def _fake_run_ogr2ogr(
            file_path,
            table_name,
            db_conn_str,
            source_srid=None,
            geometry_type=None,
            layer_name=None,
            *,
            schema,
            effective_srid=None,
            original_filename=None,
        ):
            from app.core.db import async_session
            from sqlalchemy import text

            async with async_session() as session:
                await session.execute(
                    text(
                        f'CREATE TABLE "{schema}"."{table_name}" ('
                        "gid serial PRIMARY KEY, "
                        "name text, "
                        "geom geometry(Point, 4326)"
                        ")"
                    )
                )
                await session.execute(
                    text(
                        f'INSERT INTO "{schema}"."{table_name}" (name, geom) VALUES '
                        "('Riverfront Park', ST_SetSRID(ST_Point(-77.0365, 38.8977), 4326)), "
                        "('Market Square', ST_SetSRID(ST_Point(-77.0091, 38.8895), 4326))"
                    )
                )
                await session.commit()

        with (
            patch("app.processing.ingest.ogr.run_ogrinfo", new=_fake_run_ogrinfo),
            patch("app.processing.ingest.ogr.run_ogr2ogr", new=_fake_run_ogr2ogr),
            patch(
                "app.processing.ingest.publish_followups.invalidate_catalog_cache",
                new=AsyncMock(),
            ),
            patch(
                "app.processing.embeddings.helpers.defer_embedding",
                new=AsyncMock(),
            ),
        ):
            await ingest_file.func(
                job_id=queued["job_id"],
                attempt_id=queued["attempt_id"],
                file_path=queued["file_path"],
                user_id=queued["user_id"],
            )

        search = await _search_live_catalog(base_url, token, "City parks")
        assert search["numberMatched"] >= 1
        feature = search["features"][0]
        assert feature["id"]
        assert feature["properties"]["title"] == "City parks"


class TestExportStacRoundTrip:
    """Vector rejection works end-to-end; raster smoke skipped."""

    @pytest.mark.anyio
    async def test_export_stac_unknown_dataset_id(
        self, runner, cli_xdg_home, in_memory_keyring, uvicorn_url
    ) -> None:
        """Exporting STAC for a non-existent dataset id surfaces a
        user-friendly error (exit 1 = not_found OR exit 2 = vector
        rejection on a default-vector record_type)."""
        base_url, token = uvicorn_url
        await _invoke(runner, ["login", base_url, "--token", token])
        result = await _invoke(
            runner,
            ["export", "stac", "00000000-0000-0000-0000-000000000000"],
        )
        # Acceptance criteria — accept either exit 1 (not_found
        # branch in main.py:472-473) or exit 2 (vector rejection branch
        # in main.py:474-476). The CLI's strict raster/vector branching
        # is unit-tested separately in cli/tests/test_export_stac.py.
        assert result.exit_code in (1, 2), result.output


class TestStoryMapDocumentRoundTrip:
    """A story document `geolens arcgis migrate` writes reads back from the
    real routes with the same `shape`, which a lost save's adoption relies
    on, and a later update at the read revision goes through."""

    @staticmethod
    def _sync(map1: str, layer: str, map2: str):
        from types import SimpleNamespace

        from geolens_cli.arcgis_migrate_state import ItemState
        from geolens_cli.arcgis_migrate_stories import _Sync
        from geolens_cli.arcgis_story_convert import convert_storymap

        data = json.loads(
            (_CLI_PATH / "tests/fixtures/arcgis_story/storymap_scenes.json").read_text()
        )
        # Spaces the server might trim, which would make the shapes differ.
        data["nodes"]["n-intro"]["data"]["text"] = (
            "  Read   the <strong>report</strong>.  "
        )
        data["nodes"]["n-img"]["data"]["alt"] = "  A lake   at dawn "
        conversion = convert_storymap(data, "c2" * 16)
        sync = object.__new__(_Sync)
        sync.chapters = conversion.chapters
        sync.losses = []
        sync.block_images = {
            b.id: "sha" for c in sync.chapters for b in c.blocks if b.kind == "image"
        }
        sync.unreadable = set()
        sync._views = {}
        sync.link = lambda item_id: f"https://example.test/{item_id}"
        sync.ctx = SimpleNamespace(
            items={
                "b1" * 16: ItemState(
                    status="done", map_id=map1, layer_ids={"parcels-op": layer}
                ),
                "b3" * 16: ItemState(status="done", map_id=map2),
            }
        )
        return sync

    @pytest.mark.anyio
    async def test_cli_story_document_round_trips_and_updates(
        self, client, admin_auth_header, test_db_session
    ) -> None:
        import uuid

        from geolens.models.story_draft_response import StoryDraftResponse
        from geolens.models.story_response import StoryResponse
        from geolens_cli.arcgis_migrate_stories import shape

        from tests.factories import create_dataset, create_user
        from tests.test_stories import _story
        from tests.test_story_assets import _uploaded

        owner, owner_id = await create_user(client, admin_auth_header, "editor")
        maps = []
        for _ in range(2):
            made = await client.post(
                "/maps/", json={"name": f"rt-{uuid.uuid4().hex[:8]}"}, headers=owner
            )
            assert made.status_code == 201, made.text
            maps.append(made.json()["id"])
        dataset = await create_dataset(test_db_session, created_by=uuid.UUID(owner_id))
        await test_db_session.commit()
        added = await client.post(
            f"/maps/{maps[0]}/layers",
            json={"dataset_id": str(dataset.id)},
            headers=owner,
        )
        assert added.status_code == 201, added.text
        layer = added.json()["id"]
        story = await _story(
            client, owner, title="Open Space", summary="arcgis-storymap:x"
        )
        fresh = StoryDraftResponse.from_dict(
            (await client.get(f"/stories/{story['id']}/draft", headers=owner)).json()
        )
        # An untouched story, as adopting a lost create checks it.
        assert fresh.revision == 1 and fresh.updated_at == fresh.created_at
        asset = (await _uploaded(client, owner, story["id"]))["id"]

        sync = self._sync(maps[0], layer, maps[1])
        document = sync._document(lambda sha: asset)
        sync._fit(document, report=False)
        assert any(
            c.get("scene", {}).get("layer_visibility") for c in document["chapters"]
        )

        put = await client.put(
            f"/stories/{story['id']}/draft",
            json={"revision": story["revision"], "document": document},
            headers=owner,
        )
        assert put.status_code == 200, put.text
        saved = StoryDraftResponse.from_dict(put.json())
        got = await client.get(f"/stories/{story['id']}/draft", headers=owner)
        found = StoryDraftResponse.from_dict(got.json())

        assert shape(found.document.to_dict()) == shape(document), json.dumps(
            got.json()["document"], indent=1
        )[:4000]
        assert shape(saved.document.to_dict()) == shape(document)
        assert found.revision == saved.revision == story["revision"] + 1
        assert found.updated_at.isoformat() == saved.updated_at.isoformat()

        # The marker summary's replacement: its updated_at is what a GET reads.
        patched = await client.patch(
            f"/stories/{story['id']}", json={"summary": "Real summary"}, headers=owner
        )
        assert patched.status_code == 200, patched.text
        after = StoryDraftResponse.from_dict(
            (await client.get(f"/stories/{story['id']}/draft", headers=owner)).json()
        )
        assert (
            StoryResponse.from_dict(patched.json()).updated_at.isoformat()
            == after.updated_at.isoformat()
        )

        # A later run's update: the StoryMap's text changed.
        sync.chapters[1].blocks[1].text = "Streams, lakes and wetlands."
        changed = sync._document(lambda sha: asset)
        update = await client.put(
            f"/stories/{story['id']}/draft",
            json={"revision": after.revision, "document": changed},
            headers=owner,
        )
        assert update.status_code == 200, update.text
        final = StoryDraftResponse.from_dict(
            (await client.get(f"/stories/{story['id']}/draft", headers=owner)).json()
        )
        assert shape(final.document.to_dict()) == shape(changed)
        assert final.revision == after.revision + 1
