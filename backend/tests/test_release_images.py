"""Offline registry and release fixtures for the image publishing pipeline."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.repo_paths import repo_root

ROOT = repo_root(__file__)
WORKFLOWS = ROOT / ".github/workflows"
TAG = "v1.37.0"
SHA = "a" * 40


@pytest.fixture
def release(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repo")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "example")
    import release_images

    return release_images


@pytest.mark.parametrize(
    ("tag", "accepted"),
    [
        (TAG, True),
        (TAG + "-rc.1", True),
        ("v1.37.1", False),
        ("v1.37.1-rc.1", False),
        ("v01.37.0", False),
        (TAG + "-rc..1", False),
        (TAG + "-rc.01", False),
        (TAG + "-$(id)", False),
        (TAG + "\nother=tag", False),
    ],
)
def test_tag_requires_canonical_version(release, tag, accepted):
    if accepted:
        assert release.validate_tag(tag, "1.37.0") == "1.37.0"
    else:
        with pytest.raises(ValueError):
            release.validate_tag(tag, "1.37.0")


def _index(arches=("amd64", "arm64"), salt=""):
    return json.dumps(
        {
            "schemaVersion": 2,
            "manifests": [
                {
                    "platform": {"os": "linux", "architecture": arch},
                    "digest": "sha256:"
                    + hashlib.sha256((arch + salt).encode()).hexdigest(),
                }
                for arch in arches
            ],
        }
    ).encode()


@pytest.mark.parametrize(
    "arches", [("amd64",), ("arm64", "arm64"), ("amd64", "arm64", "386")]
)
def test_rejects_incomplete_or_ambiguous_platforms(release, arches):
    with pytest.raises(ValueError):
        release.read_index(_index(arches))


def _evidence(release, monkeypatch):
    raw = _index()
    monkeypatch.setattr(release, "inspect", lambda *_: release.read_index(raw))
    for image in release.IMAGES:
        entry = release.read_index(raw)
        Path(f"{image}.json").write_text(json.dumps(entry))
        for arch in release.ARCHES:
            Path(f"{image}-{arch}.json").write_text(
                json.dumps({"index": entry["index"], "manifest": entry[arch]})
            )
    return entry


def test_smoke_requires_both_inventories_for_the_current_build(release, monkeypatch):
    entry = _evidence(release, monkeypatch)
    failed = Path("backup-arm64.json")
    failed.unlink()
    with pytest.raises(FileNotFoundError):
        release.candidates()
    failed.write_text(Path("backup-amd64.json").read_text())
    with pytest.raises(ValueError):
        release.candidates()
    failed.write_text(json.dumps({"index": entry["index"], "manifest": entry["arm64"]}))
    assert release.candidates()["backup"] == entry
    replacement = release.read_index(_index(salt="rebuilt"))
    Path("backup.json").write_text(json.dumps(replacement))
    monkeypatch.setattr(
        release,
        "inspect",
        lambda image, ref: replacement if image == "backup" else entry,
    )
    with pytest.raises(ValueError, match="Stale"):
        release.candidates()


def test_smoke_pins_every_compose_consumer(release, monkeypatch):
    entry = _evidence(release, monkeypatch)
    services = release.compose(release.candidates())["services"]
    for service in ("api", "migrate", "worker", "frontend", "backup"):
        image = service if service in ("frontend", "backup") else "api"
        assert (
            services[service]["image"]
            == f"ghcr.io/example/geolens-{image}@{entry['index']}"
        )


def test_mismatched_release_evidence_blocks_every_tag(release, monkeypatch):
    _evidence(release, monkeypatch)
    images = release.candidates()
    images["backup"] = release.read_index(_index(salt="different"))
    with pytest.raises(ValueError):
        release.promote(images, ["1.37.0"])


@pytest.mark.parametrize("tag", ["v1.36.9", "v1.9.0", "v1.37.0-rc.1", "v1.38.0-rc.1"])
def test_no_aliases_for_an_older_retry_or_prerelease(release, tag):
    assert release.aliases(tag, TAG) == []


def test_only_the_latest_ga_can_move_aliases(release):
    assert release.aliases(TAG, TAG) == ["1.37", "1", "latest"]
    with pytest.raises(ValueError):
        release.aliases(TAG, "")


def test_handoff_rejects_other_attempt_tag_or_commit(release, monkeypatch):
    _evidence(release, monkeypatch)
    record = {
        "tag": TAG,
        "sha": SHA,
        "run": "12",
        "attempt": "2",
        "images": release.candidates(),
    }
    assert release.smoked(record, TAG, SHA, "12", "2") == record["images"]
    for field, value in (
        ("attempt", "1"),
        ("run", "14"),
        ("sha", "b" * 40),
        ("tag", TAG + "-rc.1"),
    ):
        with pytest.raises(ValueError):
            release.smoked({**record, field: value}, TAG, SHA, "12", "2")


def test_workflow_routes_only_successful_uploads():
    for workflow, targets in {
        "cli": ["cli"],
        "mcp": ["mcp"],
        "sdks": ["python", "typescript"],
    }.items():
        jobs = yaml.safe_load((WORKFLOWS / f"publish-{workflow}.yml").read_text())[
            "jobs"
        ]
        for target in targets:
            publisher = jobs[f"publish-{target}"]
            job = jobs[f"verify-{target}"]
            assert job["needs"] == f"publish-{target}"
            assert job["with"]["version"] == "${{ github.ref_name }}"
            assert job["with"]["scope"] == target
            assert "outputs.published == 'true'" in job["if"]
            assert (
                "steps.upload.outcome == 'success'" in publisher["outputs"]["published"]
            )
            upload = next(s for s in publisher["steps"] if s.get("id") == "upload")
            assert "!inputs.dry_run" in upload["if"]
            if target == "mcp":
                assert "!inputs.registry_only" in upload["if"]


def test_release_verification_is_bound_to_a_real_release():
    jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
    assert "release" in jobs["verify"]["needs"]
    assert jobs["verify"]["with"]["version"] == "${{ needs.release.outputs.tag }}"
    assert "needs.release.result == 'success'" in jobs["verify"]["if"]


def test_never_overwrite_an_existing_release(release, monkeypatch):
    _evidence(release, monkeypatch)
    current = release.candidates()
    earlier = {**current, "backup": release.read_index(_index(salt="first"))}
    previous_tag = TAG
    commit = SHA

    def fake_gh(*args):
        if args[:2] == ("release", "download"):
            return json.dumps({"tag": TAG, "sha": SHA, "images": earlier})
        if args[1] == "--paginate":
            return json.dumps(
                [[{"tag_name": previous_tag, "draft": False, "prerelease": False}]]
            )
        if "/commits/" in args[1]:
            return commit
        if "/contents/" in args[1]:
            return '[project]\nversion = "1.37.0"'
        raise AssertionError(args)

    monkeypatch.setattr(release, "gh", fake_gh)
    with pytest.raises(ValueError, match="replace"):
        release.check_release(TAG, SHA, current)
    release.check_release(TAG, SHA, earlier)
    previous_tag = "v1.40.0"
    with pytest.raises(ValueError, match="newer"):
        release.check_release(TAG, SHA, current)
    previous_tag = "v1.9.0"
    release.check_release(TAG, SHA, current)
    commit = "b" * 40
    with pytest.raises(ValueError, match="smoked commit"):
        release.check_release(TAG, SHA, current)


@pytest.mark.parametrize("version", ["1", "1.37", "latest", "1.37.0-rc.1"])
def test_manual_smoke_pins_published_aliases(release, monkeypatch, version):
    looked_up = []
    for key, value in {
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REF_NAME": "main",
        "GITHUB_SHA": SHA,
        "GITHUB_RUN_ID": "12",
        "GITHUB_RUN_ATTEMPT": "1",
        "CANDIDATE": "false",
        "VERSION": version,
    }.items():
        monkeypatch.setenv(key, value)

    def inspect(image, ref):
        looked_up.append((image, ref))
        return release.read_index(_index())

    monkeypatch.setattr(release, "inspect", inspect)
    release.main("smoke")
    assert looked_up == [(image, ":" + version) for image in release.IMAGES]
    assert "@sha256:" in Path("pinned.json").read_text()
    if version in ("1", "1.37"):
        with pytest.raises(ValueError):
            release.validate_tag("v" + version)


def _retry(
    release, monkeypatch, *, draft, stable=None, tag=TAG, conflict=False, missing=False
):
    jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
    classifier = next(
        job
        for job in jobs.values()
        if any(
            "release_images.py classify" in step.get("run", "")
            for step in job.get("steps", [])
        )
    )
    can_see_drafts = classifier["permissions"]["contents"] == "write"
    images = dict.fromkeys(release.IMAGES, release.read_index(_index()))
    record = {"tag": tag, "sha": SHA, "images": images, "run": "12", "attempt": "1"}
    Path("image-digests.json").write_text(json.dumps(record))
    for key, value in {
        "TAG": tag,
        "SMOKED_SHA": SHA,
        "SMOKE_RUN": "12",
        "SMOKE_ATTEMPT": "1",
        "GITHUB_OUTPUT": "output",
        "GITHUB_RUN_ATTEMPT": "2",
    }.items():
        monkeypatch.setenv(key, value)

    def fake_gh(*args):
        if args[:2] == ("release", "download"):
            if missing:
                raise subprocess.CalledProcessError(1, args)
            return json.dumps({**record, "sha": "b" * 40} if conflict else record)
        if args[1] == "--paginate":
            pages = [[]]
            if not draft or can_see_drafts:
                pages[0].append(
                    {"tag_name": tag, "draft": draft, "prerelease": "-" in tag}
                )
            if stable:
                pages.insert(
                    0, [{"tag_name": stable, "draft": False, "prerelease": False}]
                )
            return json.dumps(pages)
        if "/commits/" in args[1]:
            return SHA
        if "/contents/" in args[1]:
            return '[project]\nversion = "1.37.0"'
        raise AssertionError(args)

    monkeypatch.setattr(release, "gh", fake_gh)
    monkeypatch.setattr(release, "inspect", lambda image, ref, **kw: images[image])
    monkeypatch.setattr(
        release.subprocess, "run", lambda *a, **kw: pytest.fail("tag write")
    )


@pytest.mark.parametrize("draft", [True, False])
def test_retry_rejects_conflicting_evidence_before_tag_writes(
    release, monkeypatch, draft
):
    _retry(
        release,
        monkeypatch,
        draft=draft,
        stable=None if draft else "v1.38.0",
        conflict=True,
    )
    with pytest.raises(ValueError, match="replace"):
        release.main("classify")
    assert not Path("output").exists()


def test_draft_must_have_evidence_before_tag_writes(release, monkeypatch):
    _retry(release, monkeypatch, draft=True, missing=True)
    with pytest.raises(subprocess.CalledProcessError):
        release.main("classify")
    assert not Path("output").exists()


@pytest.mark.parametrize(
    ("tag", "stable"),
    [
        (TAG, "v1.38.0"),
        (TAG + "-rc.1", "v1.38.0"),
        (TAG + "-rc.1", TAG),
    ],
)
def test_retry_never_publishes_a_superseded_draft(release, monkeypatch, tag, stable):
    _retry(release, monkeypatch, draft=True, tag=tag, stable=stable)
    with pytest.raises(ValueError, match="newer"):
        release.main("classify")


def _classify(release, monkeypatch):
    release.main("classify")
    output = dict(
        line.split("=", 1) for line in Path("output").read_text().splitlines()
    )
    monkeypatch.setenv("CLASSIFIED_ATTEMPT", output["attempt"])
    monkeypatch.setenv("RELEASE_STATE", output["state"])
    Path("image-digests.json").write_text(output["manifest"])
    return output


@pytest.mark.parametrize(("attempt", "state"), [("1", "new"), ("2", "")])
def test_promotion_requires_current_classification(
    release, monkeypatch, attempt, state
):
    _retry(release, monkeypatch, draft=True)
    monkeypatch.setenv("CLASSIFIED_ATTEMPT", attempt)
    monkeypatch.setenv("RELEASE_STATE", state)
    monkeypatch.setattr(
        release, "inspect", lambda *a, **kw: pytest.fail("registry access")
    )
    with pytest.raises(ValueError, match="classification"):
        release.main("version")


def test_older_release_repair_never_recreates_a_missing_tag(release, monkeypatch):
    _retry(release, monkeypatch, draft=False, stable="v1.38.0")

    def inspect(image, ref, *, missing_ok=False):
        if ref == ":" + TAG[1:]:
            if missing_ok:
                return None
            raise subprocess.CalledProcessError(1, ["docker", "inspect", ref])
        return release.read_index(_index())

    monkeypatch.setattr(release, "inspect", inspect)
    _classify(release, monkeypatch)
    with pytest.raises(subprocess.CalledProcessError):
        release.main("version")


@pytest.mark.parametrize(
    ("draft", "tag", "stable"),
    [
        (True, TAG, None),
        (True, TAG + "-rc.1", "v1.36.9"),
        (False, TAG, "v1.38.0"),
        (False, TAG + "-rc.1", "v1.38.0"),
        (False, TAG + "-rc.1", TAG),
    ],
)
def test_release_retry_finishes_a_draft_or_repairs_missing_assets(
    release, monkeypatch, tmp_path, draft, tag, stable
):
    import os

    with monkeypatch.context() as patch:
        _retry(release, patch, draft=draft, tag=tag, stable=stable)
        output = _classify(release, patch)
        release.main("version")
    jobs = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]
    steps = {step.get("name"): step for step in jobs["release"]["steps"]}
    _stub(tmp_path, "sha256sum", 'echo "checksum  install.sh"')
    _stub(
        tmp_path,
        "gh",
        """echo "$@" >> calls
case "$1 $2" in
  "release view") printf '%s\\n' image-digests.json SHA256SUMS install.sh.intoto.jsonl ;;
  "release download") cat SHA256SUMS ;;
esac""",
    )
    Path("scripts").mkdir()
    Path("scripts/install.sh").write_text("installer")
    env = {
        "TAG": tag,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RELEASE_STATE": output["state"],
        "PROMOTED_ATTEMPT": output["attempt"],
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_OUTPUT": "created",
    }
    subprocess.run(
        ["bash", "-eo", "pipefail", "-c", steps["Create release"]["run"]],
        env=env,
        check=True,
    )
    calls = Path("calls").read_text()
    assert "release create" not in calls
    assert f"tag={tag}" in Path("created").read_text()
    if draft:
        assert f"release edit {tag}" in calls and "--draft=false" in calls
        assert "image-digests.json" not in calls
        return

    assert "release edit" not in calls
    assert "has_SHA256SUMS=true" in Path("created").read_text()
    assert "has_install_sh_intoto_jsonl=true" in Path("created").read_text()
    assert "has_install_sh=true" not in Path("created").read_text()
    assert "has_SHA256SUMS" in steps["Generate + upload SHA256SUMS"]["if"]
    assert (
        "has_install_sh_intoto_jsonl"
        in steps["Attach the install script's provenance"]["if"]
    )
    assert "needs.promote.outputs.state != 'repair'" in jobs["aliases"]["if"]
    assert (
        "needs.promote.outputs.state != 'repair'" in jobs["release"]["env"]["CLOBBER"]
    )
    assert (
        "needs.promote.outputs.state != 'repair'"
        in steps["Notify downstream targets of the release"]["if"]
    )
    subprocess.run(
        ["bash", "-e", "-c", steps["Upload install script"]["run"]],
        env={**env, "CLOBBER": "false"},
        check=True,
    )
    assert (
        Path("calls").read_text().splitlines()[-1]
        == f"release upload {tag} scripts/install.sh --clobber=false"
    )


def test_interrupted_version_publish_never_replaces_an_existing_tag(
    release, monkeypatch
):
    version = TAG[1:]
    raw = _index()
    rebuilt = _index(salt="rebuilt")
    images = dict.fromkeys(release.IMAGES, release.read_index(raw))
    replacement = release.read_index(rebuilt)
    registry = {
        release.image_name(image) + "@" + entry["index"]: data
        for image in release.IMAGES
        for entry, data in ((images[image], raw), (replacement, rebuilt))
    }
    targets = [f"{release.image_name(image)}:{version}" for image in release.IMAGES]
    writes = []

    def inspect(args, **kwargs):
        ref = args[-1]
        if ref in registry:
            return registry[ref]
        assert kwargs["stderr"] == subprocess.PIPE
        raise subprocess.CalledProcessError(
            1, args, stderr=f"ERROR: {ref}: not found\n".encode()
        )

    def copy(args, check):
        target, source = args[-2:]
        if target == targets[-1] and len(writes) == 3:
            raise subprocess.CalledProcessError(1, args)
        writes.append(target)
        registry[target] = registry[source]

    monkeypatch.setattr(subprocess, "check_output", inspect)
    monkeypatch.setattr(subprocess, "run", copy)
    with pytest.raises(subprocess.CalledProcessError):
        release.promote(images, [version])
    assert writes == targets[:-1]
    writes.clear()
    with pytest.raises(ValueError, match="replace"):
        release.promote({**images, "frontend": replacement}, [version])
    assert writes == []
    release.promote(images, [version])
    assert writes == targets[-1:]
    writes.clear()
    with pytest.raises(ValueError, match="replace"):
        release.promote({**images, "backup": replacement}, [version])
    assert writes == []
    assert all(registry[target] == raw for target in targets)


@pytest.mark.parametrize(
    "failure",
    [
        "ERROR: denied",
        "ERROR: ghcr.io/example/geolens-other:1.37.0: not found",
        "ERROR: ghcr.io/example/geolens-backup:1.37.0: network timeout",
    ],
)
def test_version_lookup_error_stops_before_first_write(release, monkeypatch, failure):
    raw = _index()
    images = dict.fromkeys(release.IMAGES, release.read_index(raw))

    def inspect(args, **kwargs):
        ref = args[-1]
        if "@" in ref:
            return raw
        message = failure if "backup" in ref else f"ERROR: {ref}: not found"
        raise subprocess.CalledProcessError(1, args, stderr=message.encode())

    monkeypatch.setattr(subprocess, "check_output", inspect)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("wrote tag"))
    with pytest.raises(subprocess.CalledProcessError) as error:
        release.promote(images, ["1.37.0"])
    assert error.value.stderr == failure.encode()


def test_inspect_after_copy_detects_changed_index(release, monkeypatch):
    _evidence(release, monkeypatch)
    images = release.candidates()
    copied = []

    def inspect(image, ref, *, missing_ok=False):
        if missing_ok and not copied:
            return None
        return (
            images[image]
            if ref.startswith("@")
            else release.read_index(_index(salt="changed"))
        )

    monkeypatch.setattr(release, "inspect", inspect)
    monkeypatch.setattr(subprocess, "run", lambda args, check: copied.append(args))
    with pytest.raises(ValueError, match="retain"):
        release.promote(images, ["1.37.0"])
    assert len(copied) == 1
    assert copied[0][-1] == f"ghcr.io/example/geolens-api@{images['api']['index']}"


def _verification_step(tmp_path, name, **env):
    import os
    import shutil

    if env.get("SCOPE") in {"release", "all"} and shutil.which("jq") is None:
        if os.environ.get("CI"):
            raise RuntimeError("jq missing on a CI runner")
        pytest.skip("jq is not installed")

    steps = yaml.safe_load((WORKFLOWS / "verify-published.yml").read_text())["jobs"][
        "verify"
    ]["steps"]
    step = next(s for s in steps if s.get("name") == name)
    return subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={
            "PATH": f"{tmp_path}:{Path(sys.executable).parent}:{os.environ['PATH']}",
            "GITHUB_ENV": str(tmp_path / "env"),
            "GITHUB_OUTPUT": str(tmp_path / "output"),
            "GITHUB_REPOSITORY_OWNER": "example",
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            "REPOSITORY": "example/repo",
            "MAX_ATTEMPTS": "1",
            "RETRY_DELAY": "0",
            **env,
        },
        capture_output=True,
        text=True,
    )


def _stub(tmp_path, name, body):
    path = tmp_path / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o700)


def test_cli_verification_does_not_require_another_approval(tmp_path):
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    _stub(tmp_path, "gh", "exit 1")
    _stub(tmp_path, "docker", 'echo "$@" > docker-args')
    resolve = _verification_step(
        tmp_path, "Resolve one exact version", REQUESTED=TAG, SCOPE="cli"
    )
    assert resolve.returncode == 0, resolve.stderr
    assert (tmp_path / "env").read_text().strip() == f"VERSION={TAG}"
    cli = _verification_step(tmp_path, "Verify the CLI", VERSION=TAG)
    assert cli.returncode == 0
    args = (tmp_path / "docker-args").read_text()
    assert "geolens-cli==1.37.0" in args
    assert "geolens==" not in args and "geolens-mcp" not in args
    summary = _verification_step(
        tmp_path,
        "Summarize verified and outstanding outputs",
        VERSION=TAG,
        SCOPE="cli",
        RESOLUTION="success",
        CLI="success",
        MCP="skipped",
    )
    assert summary.returncode == 0
    report = (tmp_path / "summary").read_text()
    assert "Verified PyPI geolens-cli" in report
    assert "Unverified PyPI geolens-mcp (skipped)" in report


@pytest.mark.parametrize("other", [None, TAG + "-rc.1", TAG])
def test_release_lookup_requires_the_exact_published_tag(tmp_path, other):
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    data = json.dumps(
        {"tagName": other, "isDraft": False, "isPrerelease": False, "assets": []}
    )
    _stub(
        tmp_path,
        "gh",
        'echo "$@" >> calls\n' + (f"echo '{data}'" if other else "exit 1"),
    )
    result = _verification_step(
        tmp_path, "Resolve one exact version", REQUESTED=TAG, SCOPE="release"
    )
    assert (result.returncode == 0) == (other == TAG), result.stderr
    assert (tmp_path / "calls").read_text().startswith(f"release view {TAG} ")


def test_tag_push_cannot_fall_back_to_smoking_version_tags(release, monkeypatch):
    monkeypatch.setenv("CANDIDATE", "false")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("VERSION", TAG[1:])
    monkeypatch.setattr(release, "inspect", lambda *_: pytest.fail("used mutable tag"))
    with pytest.raises(ValueError):
        release.main("smoke")


@pytest.mark.parametrize(
    ("version", "scope", "published", "legacy"),
    [
        (TAG, "all", "2026-12-12T15:21:05Z", True),
        (TAG, "release", "2026-12-12T15:21:05Z", False),
        ("v1.37.1", "all", "2026-12-13T00:00:00Z", False),
        ("v1.38.0-rc.1", "all", "2026-12-12T15:21:05Z", False),
        ("v1.36.1", "all", "2026-12-15T00:00:00Z", False),
        (TAG, "all", None, False),
    ],
)
def test_missing_image_record_only_allows_historical_pulls(
    tmp_path, version, scope, published, legacy
):
    metadata = {"tagName": version, "publishedAt": published, "assets": []}
    (tmp_path / "release.json").write_text(json.dumps(metadata))
    _stub(tmp_path, "gh", "exit 1")
    _stub(tmp_path, "docker", 'echo "$@" >> calls')
    result = _verification_step(
        tmp_path,
        "Verify the public GHCR images against the release",
        VERSION=version,
        SCOPE=scope,
    )
    assert (result.returncode == 0) == legacy, result.stderr
    if not legacy:
        assert not (tmp_path / "calls").exists()
        assert not (tmp_path / "output").exists()
        return
    assert (tmp_path / "output").read_text().strip() == "evidence=legacy"
    assert (tmp_path / "calls").read_text().splitlines() == [
        f"pull ghcr.io/example/geolens-{image}:1.37.0"
        for image in ("api", "frontend", "backup")
    ]
    summary = _verification_step(
        tmp_path,
        "Summarize verified and outstanding outputs",
        VERSION=version,
        SCOPE=scope,
        RESOLUTION="success",
        IMAGES="success",
    )
    assert summary.returncode == 0, summary.stderr
    report = (tmp_path / "summary").read_text()
    assert "Pulled GHCR api, frontend and backup" in report
    assert "digests unverified" in report
    assert "Verified GHCR" not in report


def test_failed_digest_download_cannot_grant_a_legacy_check(tmp_path):
    metadata = {
        "tagName": TAG,
        "publishedAt": "2026-12-12T15:21:05Z",
        "assets": [{"name": "image-digests.json"}],
    }
    (tmp_path / "release.json").write_text(json.dumps(metadata))
    _stub(tmp_path, "gh", "exit 1")
    _stub(tmp_path, "docker", 'echo "$@" >> calls')
    result = _verification_step(
        tmp_path,
        "Verify the public GHCR images against the release",
        VERSION=TAG,
        SCOPE="all",
    )
    assert result.returncode != 0
    assert not (tmp_path / "output").exists()
    assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize("matches", [True, False])
def test_full_verification_compares_image_digests(tmp_path, matches):
    version = "v1.38.0"
    metadata = {"tagName": version, "assets": [{"name": "image-digests.json"}]}
    (tmp_path / "release.json").write_text(json.dumps(metadata))
    images = {
        image: {"index": "sha256:" + hashlib.sha256(image.encode()).hexdigest()}
        for image in ("api", "frontend", "backup")
    }
    if not matches:
        images["backup"] = images["api"]
    (tmp_path / "asset").write_text(json.dumps({"tag": version, "images": images}))
    _stub(tmp_path, "gh", "cp asset image-digests.json")
    _stub(
        tmp_path,
        "docker",
        """
        echo "$@" >> calls
        if [ "$1" = pull ]; then exit 0; fi
        image=${5##*-}
        printf %s "${image%%:*}"
    """,
    )
    result = _verification_step(
        tmp_path,
        "Verify the public GHCR images against the release",
        VERSION=version,
        SCOPE="all",
    )
    assert (result.returncode == 0) == matches, result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == [
        call
        for image, record in images.items()
        for call in (
            f"pull ghcr.io/example/geolens-{image}@{record['index']}",
            f"buildx imagetools inspect --raw ghcr.io/example/geolens-{image}:1.38.0",
        )
    ]
    outputs = (tmp_path / "output").read_text().splitlines()
    assert "evidence=recorded" in outputs
    assert ("digests=verified" in outputs) == matches
    if matches:
        summary = _verification_step(
            tmp_path,
            "Summarize verified and outstanding outputs",
            VERSION=version,
            SCOPE="all",
            RESOLUTION="success",
            IMAGES="success",
            DIGESTS="verified",
        )
        assert summary.returncode == 0, summary.stderr
        assert (
            "Verified GHCR api, frontend and backup"
            in (tmp_path / "summary").read_text()
        )
