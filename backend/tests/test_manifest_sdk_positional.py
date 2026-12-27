"""The Python SDK's manifest request keeps the positional order callers already use."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from app.processing.ingest.manifest_schemas import ManifestApplyRequest

_SDK_PY_PATH = Path(__file__).resolve().parents[2] / "sdks" / "python"
# The api container mounts backend/ only; host and CI checkouts have the SDK.
if not (_SDK_PY_PATH / "geolens" / "auth.py").is_file():
    pytest.skip("geolens SDK source tree not present", allow_module_level=True)
if str(_SDK_PY_PATH) not in sys.path:
    sys.path.insert(0, str(_SDK_PY_PATH))

from geolens.models.manifest_apply_request import (  # noqa: E402
    ManifestApplyRequest as SdkManifestApplyRequest,
)
from geolens.models.manifest_catalog import ManifestCatalog  # noqa: E402
from geolens.models.manifest_dataset import ManifestDataset  # noqa: E402
from geolens.models.manifest_publication import ManifestPublication  # noqa: E402
from geolens.models.manifest_source import ManifestSource  # noqa: E402


def test_the_fourth_positional_argument_is_still_dry_run():
    dataset = ManifestDataset.from_dict(
        {
            "key": "roads",
            "title": "Roads",
            "sources": [{"type": "vector", "uri": "https://example.com/roads.fgb"}],
            "publication": {"intent": "draft"},
        }
    )

    body = SdkManifestApplyRequest(
        "1", ManifestCatalog(title="Catalog"), [dataset], True
    ).to_dict()

    assert body["dry_run"] is True
    assert "client" not in body
    assert ManifestApplyRequest.model_validate(body).dry_run is True


def test_the_fourth_positional_dataset_argument_is_still_publication():
    dataset = ManifestDataset(
        "roads",
        "Roads",
        [
            ManifestSource.from_dict(
                {"type": "vector", "uri": "https://example.com/r.fgb"}
            )
        ],
        ManifestPublication(intent="draft"),
    )

    assert dataset.to_dict()["publication"] == {"intent": "draft"}
    assert "create_only" not in dataset.to_dict()


_CONTRACT = json.loads(
    (Path(__file__).parent / "fixtures/publish_contract_v2.json").read_text()
)


@pytest.mark.parametrize("create_only", [True, False])
def test_the_sdk_preserves_explicit_create_only_on_datasets_and_maps(create_only):
    example = next(e for e in _CONTRACT["valid"] if e["name"] == "create")
    manifest = deepcopy(example["manifest"])
    for section in ("datasets", "maps"):
        manifest[section][0]["create_only"] = create_only

    sent = SdkManifestApplyRequest.from_dict(manifest).to_dict()
    for section in ("datasets", "maps"):
        assert sent[section][0]["create_only"] is create_only


@pytest.mark.parametrize("example", _CONTRACT["valid"], ids=lambda e: e["name"])
def test_the_sdk_request_round_trips_every_valid_contract_example(example):
    manifest = example["manifest"]
    assert SdkManifestApplyRequest.from_dict(manifest).to_dict() == manifest
