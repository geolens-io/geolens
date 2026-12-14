"""Carry one set of OCI indexes through platform checks, smoke and promotion."""

import hashlib
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from release_tag import validate_tag

IMAGES = ("api", "worker", "frontend", "backup")
ARCHES = ("amd64", "arm64")


def image_name(image):
    return f"ghcr.io/{os.environ['GITHUB_REPOSITORY_OWNER'].lower()}/geolens-{image}"


def digest(value):
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", value):
        raise ValueError("Invalid OCI digest")
    return value


def read_index(raw):
    manifests = json.loads(raw)["manifests"]
    platforms = {
        item["platform"]["architecture"]: digest(item["digest"])
        for item in manifests
        if item["platform"]["os"] == "linux"
    }
    if (
        len(manifests) != 2
        or set(platforms) != set(ARCHES)
        or len(set(platforms.values())) != 2
    ):
        raise ValueError(
            "Expected distinct linux/amd64 and linux/arm64 image manifests"
        )
    return {"index": "sha256:" + hashlib.sha256(raw).hexdigest(), **platforms}


def inspect(image, reference, *, missing_ok=False):
    ref = image_name(image) + reference
    try:
        raw = subprocess.check_output(
            ["docker", "buildx", "imagetools", "inspect", "--raw", ref],
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as error:
        # Only the resolver's exact 404 for this reference permits a first write.
        if (
            missing_ok
            and error.returncode == 1
            and error.stderr.strip() == f"ERROR: {ref}: not found".encode()
        ):
            return None
        sys.stderr.buffer.write(error.stderr)
        raise
    return read_index(raw)


def check_index(image, entry):
    if inspect(image, "@" + digest(entry["index"])) != entry:
        raise ValueError(f"Index or platform digest mismatch for {image}")


def candidates():
    images = {}
    for image in IMAGES:
        entry = json.loads(Path(f"{image}.json").read_text())
        check_index(image, entry)
        for arch in ARCHES:
            expected = {"index": entry["index"], "manifest": entry[arch]}
            if json.loads(Path(f"{image}-{arch}.json").read_text()) != expected:
                raise ValueError(f"Stale scan or inventory for {image}/{arch}")
        images[image] = entry
    return images


def compose(images):
    services = {}
    for service in ("api", "migrate", "worker", "frontend", "backup"):
        # Production runs migrate and worker with the API image.
        image = "api" if service in ("worker", "migrate") else service
        services[service] = {"image": image_name(image) + "@" + images[image]["index"]}
    return {"services": services}


def smoked(record, tag, sha, run, attempt):
    expected = {"tag": tag, "sha": sha, "run": run, "attempt": attempt}
    if record != {**expected, "images": record["images"]} or set(
        record["images"]
    ) != set(IMAGES):
        raise ValueError(
            "Smoke evidence does not match this tag, commit and run attempt"
        )
    return record["images"]


def aliases(tag, latest):
    validate_tag(tag)
    if "-" in tag:
        return []
    validate_tag(latest)
    if "-" in latest:
        raise ValueError("Expected a stable latest release")
    if tag != latest:
        return []
    major, minor, _ = tag[1:].split(".")
    return [f"{major}.{minor}", major, "latest"]


def promote(images, tags, *, mutable=False):
    for image in IMAGES:
        check_index(image, images[image])
    # A partial promotion may have left version tags without a GitHub Release.
    pending = []
    for image in IMAGES:
        for tag in tags:
            current = None if mutable else inspect(image, ":" + tag, missing_ok=True)
            if current is None:
                pending.append((image, tag))
            elif current != images[image]:
                raise ValueError(f"Refusing to replace {image_name(image)}:{tag}")

    for image, tag in pending:
        name = image_name(image)
        subprocess.run(
            [
                "docker",
                "buildx",
                "imagetools",
                "create",
                "-t",
                f"{name}:{tag}",
                name + "@" + images[image]["index"],
            ],
            check=True,
        )
        if inspect(image, ":" + tag) != images[image]:
            raise ValueError(f"{name}:{tag} did not retain the verified digest")


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True).strip()


def check_release(tag, sha, images):
    """Classify a retry only after checking the tag and any existing evidence."""
    repo = os.environ["GITHUB_REPOSITORY"]
    validate_tag(tag)
    if gh("api", f"repos/{repo}/commits/tags/{tag}", "--jq", ".sha") != sha:
        raise ValueError("Tag no longer points at the smoked commit")
    project = gh(
        "api",
        f"repos/{repo}/contents/backend/pyproject.toml?ref={sha}",
        "-H",
        "Accept: application/vnd.github.raw+json",
    )
    core = validate_tag(tag, tomllib.loads(project)["project"]["version"])
    version = tuple(map(int, core.split(".")))
    pages = json.loads(
        gh("api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100")
    )
    if not pages or not all(isinstance(page, list) for page in pages):
        raise ValueError("Cannot determine published releases")
    state = "new"
    newer = False
    for page in pages:
        for release in page:
            previous = release["tag_name"]
            if previous == tag:
                if state != "new" or release["prerelease"] != ("-" in tag):
                    raise ValueError("Ambiguous or inconsistent release for this tag")
                record = json.loads(
                    gh(
                        "release",
                        "download",
                        tag,
                        "-p",
                        "image-digests.json",
                        "-O",
                        "-",
                    )
                )
                if (
                    record["images"] != images
                    or record["sha"] != sha
                    or record["tag"] != tag
                ):
                    raise ValueError("Refusing to replace an existing release")
                state = "draft" if release["draft"] else "published"
            if not release["draft"] and not release["prerelease"]:
                stable = tuple(map(int, validate_tag(previous).split(".")))
                if stable > version or (stable == version and "-" in tag):
                    newer = True
    if newer:
        if state != "published":
            raise ValueError("A newer stable release is already published")
        return "repair"
    return state


def publish_version(tag, images):
    validate_tag(tag)
    state = os.environ["RELEASE_STATE"]
    attempt = os.environ["CLASSIFIED_ATTEMPT"]
    if attempt != os.environ["GITHUB_RUN_ATTEMPT"] or state not in (
        "new",
        "draft",
        "published",
        "repair",
    ):
        raise ValueError(
            "Missing or stale release classification. Re-run all Release jobs."
        )
    if state == "repair":
        for image in IMAGES:
            check_index(image, images[image])
            if inspect(image, ":" + tag[1:]) != images[image]:
                raise ValueError(f"Numbered tag mismatch for {image}")
    else:
        promote(images, [tag[1:]])


def main(command):
    env = os.environ
    if command == "capture":
        image = env["IMAGE"]
        index = digest(env["INDEX"])
        entry = inspect(image, "@" + index)
        if entry["index"] != index:
            raise ValueError("Registry index differs from the build output")
        Path(f"{image}.json").write_text(json.dumps(entry))
    elif command == "smoke":
        if env["CANDIDATE"] == "true":
            validate_tag(env["GITHUB_REF_NAME"])
            images = candidates()
        elif (
            env["CANDIDATE"] == "false"
            and env["GITHUB_EVENT_NAME"] == "workflow_dispatch"
        ):
            version = env["VERSION"]
            if version != "latest" and not re.fullmatch(
                r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))?", version
            ):
                validate_tag("v" + version)
            images = {image: inspect(image, ":" + version) for image in IMAGES}
        else:
            raise ValueError("A tag push requires candidate evidence")
        record = {
            "tag": env["GITHUB_REF_NAME"],
            "sha": env["GITHUB_SHA"],
            "run": env["GITHUB_RUN_ID"],
            "attempt": env["GITHUB_RUN_ATTEMPT"],
            "images": images,
        }
        print(json.dumps(record, indent=2))
        Path("image-digests.json").write_text(json.dumps(record))
        Path("pinned.json").write_text(json.dumps(compose(images)))
    elif command in ("classify", "version", "aliases"):
        tag = env["TAG"]
        record = json.loads(Path("image-digests.json").read_text())
        images = smoked(
            record, tag, env["SMOKED_SHA"], env["SMOKE_RUN"], env["SMOKE_ATTEMPT"]
        )
        if command == "version":
            publish_version(tag, images)
            return
        state = check_release(tag, env["SMOKED_SHA"], images)
        if command == "classify":
            with Path(env["GITHUB_OUTPUT"]).open("a") as output:
                print("manifest=" + json.dumps(record), file=output)
                print("state=" + state, file=output)
                print("attempt=" + env["GITHUB_RUN_ATTEMPT"], file=output)
        else:
            latest = gh(
                "api",
                f"repos/{env['GITHUB_REPOSITORY']}/releases/latest",
                "--jq",
                ".tag_name",
            )
            tags = aliases(tag, latest)
            if state != "published" or not tags:
                raise ValueError(
                    "Cannot confirm this release is the latest stable release"
                )
            promote(images, tags, mutable=True)
    else:
        raise ValueError("Unknown image operation")


if __name__ == "__main__":
    main(sys.argv[1])
