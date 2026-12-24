"""Regression tests for production container hardening invariants."""

import json
import os
import re
import shlex
import shutil
import string
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from tests.repo_paths import repo_root

REPO_ROOT = repo_root(__file__)
DOCKERFILE = REPO_ROOT / "Dockerfile"
DEV_COMPOSE = REPO_ROOT / "docker-compose.yml"
PROD_COMPOSE = REPO_ROOT / "docker-compose.prod.yml"
PUBLISH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "publish.yml"
DEP_AUDIT_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "dep-audit.yml"
BACKEND_DOCKERIGNORE = REPO_ROOT / "backend" / ".dockerignore"
FRONTEND_ENTRYPOINT = REPO_ROOT / "frontend" / "docker-entrypoint.sh"
FRONTEND_NGINX = REPO_ROOT / "frontend" / "nginx.conf"
FRONTEND_ENV_TEMPLATE = REPO_ROOT / "frontend" / "public" / "env-config.template.js"
FRONTEND_INDEX = REPO_ROOT / "frontend" / "index.html"
FRONTEND_PUBLIC_APP_URL_SHAPES = (
    REPO_ROOT
    / "frontend"
    / "src"
    / "lib"
    / "__tests__"
    / "public-app-url-shape.cases.json"
)
MAKEFILE = REPO_ROOT / "Makefile"


def _load_compose(path):
    with path.open() as compose_file:
        return yaml.safe_load(compose_file)


def test_test_cov_uses_writable_staging_data_file_and_cleanup(tmp_path):
    target_match = re.search(
        r"(?m)^test-cov: check-api\n(?P<recipe>(?:\t[^\n]*(?:\n|$))+)",
        MAKEFILE.read_text(encoding="utf-8"),
    )
    assert target_match is not None
    recipe = target_match.group("recipe")
    env_prefix, separator, _pytest_args = recipe.partition(" uv run pytest ")

    assert env_prefix.startswith(
        "\tdocker compose exec --user appuser --workdir /app/backend api env "
    ), recipe
    assert separator, recipe
    coverage_match = re.search(r"\bCOVERAGE_FILE=(\S+)", env_prefix)
    assert coverage_match is not None, recipe
    container_data_file = Path(coverage_match.group(1))
    assert container_data_file == Path("/app/staging/.coverage")

    smoke_dir = tmp_path / "staging"
    smoke_dir.mkdir()
    smoke_data_file = smoke_dir / container_data_file.name
    probe = tmp_path / "coverage_probe.py"
    probe.write_text("probe_ran = True\n", encoding="utf-8")
    env = {**os.environ, "COVERAGE_FILE": str(smoke_data_file)}

    subprocess.run(
        [sys.executable, "-m", "coverage", "run", str(probe)],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert smoke_data_file.is_file()
    assert not (tmp_path / ".coverage").exists()

    subprocess.run(
        [sys.executable, "-m", "coverage", "erase"],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert not list(smoke_dir.glob(".coverage*"))


def test_every_publish_scan_blocks_on_vulnerabilities():
    text = PUBLISH_WORKFLOW.read_text()

    assert "scan_exit_code" not in text
    scan = yaml.safe_load(text)["jobs"]["scan"]
    assert scan["strategy"]["matrix"]["arch"] == ["amd64", "arm64"]
    assert set(scan["strategy"]["matrix"]["image"]) == {
        "api",
        "worker",
        "frontend",
        "backup",
    }
    steps = scan["steps"]
    checks = [
        step
        for step in steps
        if step.get("uses", "").startswith("aquasecurity/trivy-action@")
    ]
    assert checks
    for check in checks:
        assert check["with"]["exit-code"] == "1"
        assert check["with"]["image-ref"] == "${{ steps.platform.outputs.ref }}"
        assert "if" not in check and "continue-on-error" not in check
    sboms = [
        step
        for step in steps
        if step.get("uses", "").startswith("anchore/sbom-action@")
    ]
    assert len(sboms) == 2
    assert all(s["with"]["image"] == "${{ steps.platform.outputs.ref }}" for s in sboms)
    assert "continue-on-error" not in sboms[-1]
    attest = next(
        step
        for step in steps
        if step.get("uses", "").startswith("actions/attest-sbom@")
    )
    assert attest["with"]["subject-digest"] == "${{ steps.platform.outputs.digest }}"
    assert "continue-on-error" not in attest


def test_backup_base_is_digest_pinned():
    text = DOCKERFILE.read_text()

    assert re.search(
        r"^FROM postgres:18@sha256:[0-9a-f]{64} AS backup$", text, re.MULTILINE
    )


def test_external_base_images_are_digest_pinned():
    # A FROM that names an earlier stage is local; every other base keeps its
    # tag for Dependabot and pins the multi-arch index digest.
    for dockerfile in (
        DOCKERFILE,
        REPO_ROOT / "db" / "Dockerfile",
        REPO_ROOT / "frontend" / "Dockerfile.dev",
    ):
        text = dockerfile.read_text()
        froms = re.findall(
            r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?\s*$",
            text,
            re.MULTILINE,
        )
        assert len(froms) == len(re.findall(r"^FROM\s", text, re.MULTILINE))
        stages: set[str] = set()
        for image, stage in froms:
            if image not in stages:
                assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), (
                    f"{dockerfile.relative_to(REPO_ROOT)}: pin {image} as "
                    "image:tag@sha256:<index digest>"
                )
            if stage:
                stages.add(stage)


def test_auxiliary_images_are_pinned_and_match_production():
    prod = _load_compose(PROD_COMPOSE)["services"]
    dev = _load_compose(DEV_COMPOSE)["services"]
    for service in ("titiler", "valkey"):
        image = prod[service]["image"]
        assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image)
        assert image == dev[service]["image"]


def test_every_outside_compose_image_is_digest_pinned():
    own = re.compile(
        r"\$\{REGISTRY:-ghcr\.io\}/\$\{IMAGE_OWNER:-geolens-io\}/geolens-[a-z]+"
        r":\$\{GEOLENS_VERSION:-latest\}"
    )
    for path in (DEV_COMPOSE, PROD_COMPOSE):
        for name, service in _load_compose(path)["services"].items():
            image = service.get("image")
            if image is None or own.fullmatch(image):
                continue
            assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", image), (
                f"{path.name} {name}: pin {image} as image:tag@sha256:<index digest>"
            )


def test_db_upgrades_packages_and_checks_privilege_drop():
    db = (REPO_ROOT / "db/Dockerfile").read_text()
    assert "apt-get upgrade -y --no-install-recommends" in db
    assert "setpriv --reuid=postgres --regid=postgres --init-groups" in db
    assert "rm /usr/local/bin/gosu" in db


@pytest.mark.parametrize("server", ["18.6-1.pgdg13+2", "18.7-1.pgdg13+5"])
@pytest.mark.parametrize("mismatch", ["", "native", "scripts"])
def test_db_upgrade_keeps_postgis_pair_at_base_version(tmp_path, mismatch, server):
    dockerfile = (REPO_ROOT / "db/Dockerfile").read_text().replace("\\\n", "")
    layer = next(
        line[4:]
        for line in dockerfile.splitlines()
        if line.startswith("RUN ") and "apt-get upgrade" in line
    )
    # Run the actual layer with PATH restricted to the package manager
    # fixtures and a no-op in place of its cleanup command.
    for tool in ("apt-get", "apt-mark", "dpkg-query", "rm"):
        command = tmp_path / tool
        command.write_text("""#!/bin/sh
set -eu
case "${0##*/}" in
  apt-mark)
    echo "$*" >held ;;
  apt-get)
    if [ "$1" = upgrade ] || [ "$1" = install ]; then
      read -r held <held || exit 1
      case "$held" in "hold "*) ;; *) exit 1 ;; esac
      case " $held " in *" postgresql-18-postgis-3 "*) ;; *) exit 1 ;; esac
      case " $held " in *" postgresql-18-postgis-3-scripts "*) ;; *) exit 1 ;; esac
      if [ "$1" = install ]; then echo "$*" >installed; fi
    fi ;;
  dpkg-query)
    read -r installed <installed || exit 1
    case "$installed" in *postgresql-18-pgvector*) ;; *) exit 1 ;; esac
    case "$MISMATCH:$*" in
      *:*postgresql-18) echo "$SERVER_VERSION" ;;
      native:*postgis-3|scripts:*postgis-3-scripts) echo 3.7.0 ;;
      *) echo "$POSTGIS_VERSION" ;;
    esac ;;
esac
""")
        command.chmod(0o755)
    # Only the upstream part of a Debian version matters for these fixtures.
    dpkg = tmp_path / "dpkg"
    dpkg.write_text(f"""#!{sys.executable}
import sys
flag, left, op, right = sys.argv[1:]
assert flag == "--compare-versions" and op == "ge"
def key(version): return tuple(map(int, version.split("-")[0].split(".")))
sys.exit(key(left) < key(right))
""")
    dpkg.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", "-c", layer],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "PG_MAJOR": "18",
            "POSTGIS_MAJOR": "3",
            "POSTGIS_VERSION": "3.6.4+dfsg-2.pgdg13+1",
            "MISMATCH": mismatch,
            "SERVER_VERSION": server,
        },
        text=True,
        capture_output=True,
    )
    if mismatch or server.startswith("18.6"):
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert (tmp_path / "held").read_text().startswith("unhold ")


def test_docker_audit_matrix_is_derived_not_a_second_literal_copy():
    # dep-audit.yml derives node/python/nginx from the Dockerfile
    # at run time instead of a second literal matrix copy that can drift —
    # assert it stays derived, not reverted.
    workflow = yaml.safe_load(DEP_AUDIT_WORKFLOW.read_text())["jobs"]
    docker_audit = workflow["docker-audit"]

    assert docker_audit["needs"] == "resolve-docker-audit-matrix"
    matrix_include = docker_audit["strategy"]["matrix"]["include"]
    assert isinstance(matrix_include, str) and "fromJson(" in matrix_include, (
        "docker-audit's matrix.include must reference the resolved job "
        "output, not a literal list of images — a literal list is exactly "
        "the second copy that drifted behind the Dockerfile in #1778/#1983"
    )


def test_docker_audit_matrix_resolver_pins_match_dockerfile_from_tags():
    # Runs the real resolve-docker-audit-matrix step against the
    # Dockerfile, so a broken grep pattern or renamed stage fails here
    # instead of silently emitting an empty or stale pin in CI.
    steps = yaml.safe_load(DEP_AUDIT_WORKFLOW.read_text())["jobs"][
        "resolve-docker-audit-matrix"
    ]["steps"]
    matrix_step = next(step for step in steps if step.get("id") == "matrix")

    with tempfile.TemporaryDirectory() as tmp_dir:
        output_file = Path(tmp_dir) / "github_output"
        output_file.touch()
        subprocess.run(
            ["bash", "-c", matrix_step["run"]],
            cwd=REPO_ROOT,
            env={**os.environ, "GITHUB_OUTPUT": str(output_file)},
            check=True,
            capture_output=True,
            text=True,
        )
        output_line = next(
            line
            for line in output_file.read_text().splitlines()
            if line.startswith("include=")
        )
        resolved = json.loads(output_line[len("include=") :])

    enforced_images = {entry["image"] for entry in resolved if entry["enforce"] == "1"}
    assert enforced_images

    dockerfile_text = DOCKERFILE.read_text()
    for image in enforced_images:
        assert re.search(
            rf"^FROM {re.escape(image)}(\s|$)", dockerfile_text, re.MULTILINE
        ), (
            f"{image} (resolved by dep-audit.yml) has no matching FROM line in Dockerfile"
        )

    python_image = re.search(
        r"^FROM (python:\S+) AS backend-system$", dockerfile_text, re.MULTILINE
    )
    assert python_image is not None
    report_only = [entry for entry in resolved if entry["enforce"] == "0"]
    assert report_only == [
        {"image": python_image.group(1), "enforce": "0"},
        {
            "image": re.search(
                r"postgis/postgis:\S+@sha256:[a-f0-9]{64}",
                (REPO_ROOT / "db/Dockerfile").read_text(),
            )[0],
            "enforce": "0",
        },
    ]


def test_python_system_audit_builds_and_enforces_patched_stage():
    jobs = yaml.safe_load(DEP_AUDIT_WORKFLOW.read_text())["jobs"]
    steps = jobs["python-system-audit"]["steps"]
    build_step = next(step for step in steps if "run" in step)
    scan_step = next(
        step for step in steps if "aquasecurity/trivy-action" in step.get("uses", "")
    )

    assert "docker build --pull --no-cache" in build_step["run"]
    assert "--target backend-system" in build_step["run"]
    assert "--tag geolens-python-system:audit" in build_step["run"]
    expected_scan_config = {
        "image-ref": "geolens-python-system:audit",
        "severity": "CRITICAL",
        "exit-code": "1",
        "ignore-unfixed": True,
    }
    assert expected_scan_config.items() <= scan_step["with"].items()


def test_backend_system_layer_removes_pip_and_its_vendored_sbom():
    text = DOCKERFILE.read_text()
    system_stage = text.split(" AS backend-system\n", 1)[1]
    system_stage = system_stage.split("\nFROM ", 1)[0]

    assert "rm -rf /usr/local/lib/python3*/site-packages/pip" in system_stage
    assert "/usr/local/lib/python3*/ensurepip" in system_stage
    assert "pip install" not in system_stage
    assert "FROM backend-system AS backend-base" in text


def test_backend_runtime_does_not_recursively_chown_application_tree():
    text = DOCKERFILE.read_text()

    assert "chown -R appuser:appgroup /app" not in text
    assert "install -d -o appuser -g appgroup" in text


def test_backend_context_excludes_private_key_material():
    patterns = set(BACKEND_DOCKERIGNORE.read_text().splitlines())

    assert {"*.pem", "*.key", "*.crt", "*.p12", "*.pfx"} <= patterns


def test_production_database_init_script_is_read_only():
    services = _load_compose(PROD_COMPOSE)["services"]
    init_mounts = [
        mount for mount in services["db"]["volumes"] if "init-db.sh" in mount
    ]

    assert init_mounts == [
        "./scripts/init-db.sh:/docker-entrypoint-initdb.d/10-init.sh:ro"
    ]


def test_backup_services_override_inherited_postgres_data_volume():
    # postgres 18+ bases declare VOLUME /var/lib/postgresql
    # (PGDATA moved to <major>/docker inside it) — the tmpfs override must
    # target the new path or the anonymous volume comes back.
    for compose_path in (DEV_COMPOSE, PROD_COMPOSE):
        backup = _load_compose(compose_path)["services"]["backup"]
        tmpfs_paths = [mount.split(":", 1)[0] for mount in backup["tmpfs"]]

        assert "/var/lib/postgresql" in tmpfs_paths, compose_path.name


@pytest.mark.parametrize("compose_path", [DEV_COMPOSE, PROD_COMPOSE])
def test_backup_starts_as_root_with_a_writable_home_and_tmp(compose_path):
    backup = _load_compose(compose_path)["services"]["backup"]

    assert backup.get("user") == "0:0"
    assert backup["environment"].get("HOME") == "/home/appuser"
    assert {
        "/tmp:size=256m,mode=1777",
        "/home/appuser:size=64m,uid=1001,gid=1001",
    } <= set(backup["tmpfs"])


def test_production_frontend_has_only_explicit_writable_mounts():
    compose = _load_compose(PROD_COMPOSE)
    frontend = compose["services"]["frontend"]

    assert frontend["read_only"] is True
    assert any(mount.startswith("/tmp:") for mount in frontend["tmpfs"])
    assert frontend["volumes"] == ["frontend_cache:/var/cache/nginx"]
    assert "frontend_cache" in compose["volumes"]


def test_frontend_streams_request_bodies_outside_the_bounded_tmpfs():
    compose = _load_compose(PROD_COMPOSE)
    frontend = compose["services"]["frontend"]
    nginx = FRONTEND_NGINX.read_text()

    tmpfs_mount = next(
        mount for mount in frontend["tmpfs"] if mount.startswith("/tmp:")
    )
    assert "size=64m" in tmpfs_mount
    assert "frontend_cache:/var/cache/nginx" in frontend["volumes"]
    assert "proxy_http_version 1.1;" in nginx
    assert "proxy_request_buffering off;" in nginx
    assert "client_body_temp_path" not in nginx


def test_frontend_runtime_config_is_materialized_in_tmpfs():
    dockerfile = DOCKERFILE.read_text()
    entrypoint = FRONTEND_ENTRYPOINT.read_text()
    nginx = FRONTEND_NGINX.read_text()

    assert "/opt/geolens/html" in dockerfile
    assert "/usr/share/nginx/html" not in dockerfile
    assert "runtime_html=/tmp/geolens-html" in entrypoint
    assert "root /tmp/geolens-html;" in nginx


needs_envsubst = pytest.mark.skipif(
    shutil.which("envsubst") is None, reason="envsubst not installed"
)
_RUNTIME_URL_VARS = ("API_BASE_URL", "TILE_BASE_URL", "PUBLIC_APP_URL")
_OG_IMAGE = 'content="/og-image.png"'
# The punctuation RFC 3986 allows in a URL.
_RFC3986_URL_PUNCTUATION = "-._~:/?#[]@!$&'()*+,;="
# The punctuation a runtime URL may hold besides letters and digits: the RFC
# 3986 set less & (see below), ? and # (a query or fragment, which the API
# ignores in PUBLIC_APP_URL and which cuts off every path joined onto a base
# URL), plus % for percent-encoding. Everything else is refused, among it what
# ends the JavaScript string in env-config.js, the og:image attribute or the
# sed replacement.
_ACCEPTED_URL_PUNCTUATION = "".join(
    sorted(set(_RFC3986_URL_PUNCTUATION) - set("&?#") | {"%"})
)
# The two base URLs also accept & in a path, where env-config.js holds it as
# plain text and %26 could change the route; never in a scheme or host, nor
# anywhere in PUBLIC_APP_URL, whose og:image sed replacement inserts the
# matched text for it.
_BASE_URL_VARS = ("API_BASE_URL", "TILE_BASE_URL")
_PATH_ONLY_URL_PUNCTUATION = "&"
_REFUSED_URL_CHARS = [
    *sorted(set(string.punctuation) - set(_ACCEPTED_URL_PUNCTUATION)),
    *" \t\n\x01\x7f",
    "\u00e9",
]
_REFUSED_PATH_CHARS = {
    name: [
        char
        for char in _REFUSED_URL_CHARS
        if name not in _BASE_URL_VARS or char not in _PATH_ONLY_URL_PUNCTUATION
    ]
    for name in _RUNTIME_URL_VARS
}
_ALPHANUMERIC = string.ascii_letters + string.digits
# The shipped defaults and examples, the root path, a path of every letter and
# digit and a path with a double slash inside for the two base URLs, and every
# PUBLIC_APP_URL shape the API and the SPA accept.
_DOCUMENTED_URLS = {
    "API_BASE_URL": [
        "/api",
        "/",
        f"/{_ALPHANUMERIC}",
        "/a//b",
        "https://api.example.com",
    ],
    "TILE_BASE_URL": [
        "/api",
        "/",
        f"/{_ALPHANUMERIC}",
        "/a//b",
        "https://tiles.example.com",
    ],
    "PUBLIC_APP_URL": [
        "http://localhost:8080",
        *json.loads(FRONTEND_PUBLIC_APP_URL_SHAPES.read_text())["valid"],
    ],
}


def _render_runtime_config(tmp_path, env):
    """Run the entrypoint up to the vhost render on the real SPA files."""
    section = FRONTEND_ENTRYPOINT.read_text().split("\n# Render the nginx vhost", 1)[0]
    built = tmp_path / "built"
    built.mkdir(parents=True)
    shutil.copy(FRONTEND_ENV_TEMPLATE, built / "env-config.template.js")
    shutil.copy(FRONTEND_INDEX, built / "index.html")
    runtime = tmp_path / "runtime"
    for path, local in (
        ("/opt/geolens/html", built),
        ("/tmp/geolens-html", runtime),
        ("/tmp/index.html.new", tmp_path / "index.html.new"),
    ):
        assert path in section
        section = section.replace(path, shlex.quote(str(local)))
    result = subprocess.run(
        ["sh", "-c", section],
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, runtime


def _expected_runtime_config(env):
    env_config = FRONTEND_ENV_TEMPLATE.read_text()
    for name in ("API_BASE_URL", "TILE_BASE_URL"):
        env_config = env_config.replace(f"${{{name}}}", env.get(name, ""))
    index = FRONTEND_INDEX.read_text()
    if env.get("PUBLIC_APP_URL"):
        base = env["PUBLIC_APP_URL"].removesuffix("/")
        index = index.replace(_OG_IMAGE, f'content="{base}/og-image.png"')
    return env_config, index


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"API_BASE_URL": "/api", "TILE_BASE_URL": "/api", "PUBLIC_APP_URL": ""},
        *(
            {name: value}
            for name in _RUNTIME_URL_VARS
            for value in [
                "",
                "https://maps.example.com/geolens",
                "https://maps.example.com:8443/sub/path/",
                "https://[::1]:8443",
                "https://[::1]",
                # A browser skips the extra slashes and reads example.org as the host.
                "https:///example.org/a",
                "https:////example.org/a",
                "https://@maps.example.com",
                "https://:@maps.example.com",
                "https://maps.example.com:",
                # The host ends at the first /, so an @ in the path is no userinfo.
                "https://maps.example.com/a@",
                "http://localhost:8000",
                "HTTPS://maps.example.com",
                "HTTP://maps.example.com",
                f"https://maps.example.com/{_ALPHANUMERIC}",
                *(
                    f"https://maps.example.com/a{char}b"
                    for char in _ACCEPTED_URL_PUNCTUATION
                ),
                *_DOCUMENTED_URLS[name],
            ]
        ),
        *(
            {name: value}
            for name in _BASE_URL_VARS
            for value in [
                "/r&d/api",
                "/&",
                "/a&b&&c/d&",
                "https://tiles.example.com/r&d/tiles",
                "HTTP://maps.example.com/&",
                "https://maps.example.com/a://b&c",
                *(
                    value
                    for char in _ACCEPTED_URL_PUNCTUATION + _PATH_ONLY_URL_PUNCTUATION
                    for value in (
                        f"/a{char}&b",
                        f"https://maps.example.com:8443/a{char}&b",
                    )
                ),
            ]
        ),
    ],
)
@needs_envsubst
def test_frontend_runtime_config_renders_valid_urls_unchanged(tmp_path, env):
    result, runtime = _render_runtime_config(tmp_path, env)

    assert result.returncode == 0, result.stderr
    env_config, index = _expected_runtime_config(env)
    assert (runtime / "env-config.js").read_text() == env_config
    assert (runtime / "index.html").read_text() == index


@needs_envsubst
def test_frontend_og_image_drops_one_trailing_slash_of_public_app_url(tmp_path):
    env = {"PUBLIC_APP_URL": "https://maps.example.com:8443/sub/path/"}
    result, runtime = _render_runtime_config(tmp_path, env)

    assert result.returncode == 0, result.stderr
    index = (runtime / "index.html").read_text()
    assert 'content="https://maps.example.com:8443/sub/path/og-image.png"' in index


@needs_envsubst
def test_frontend_renders_every_url_character_the_api_accepts_in_public_app_url(
    tmp_path,
):
    from app.core.public_urls import is_usable_public_origin

    chars = [
        char
        for char in _RFC3986_URL_PUNCTUATION
        if char != "&" and is_usable_public_origin(f"https://maps.example.com/a{char}b")
    ]
    assert chars
    for char in chars:
        env = {"PUBLIC_APP_URL": f"https://maps.example.com/a{char}b"}
        result, runtime = _render_runtime_config(tmp_path / str(ord(char)), env)

        assert result.returncode == 0, (char, result.stderr)
        assert (runtime / "index.html").read_text() == _expected_runtime_config(env)[1]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("API_BASE_URL", 'https://x"</script>'),
        ("PUBLIC_APP_URL", "https://a|b"),
        *(
            (name, f"https://maps.example.com/a{char}b")
            for name in _RUNTIME_URL_VARS
            for char in _REFUSED_PATH_CHARS[name]
        ),
        *(
            (name, f"/a{char}&b")
            for name in _BASE_URL_VARS
            for char in _REFUSED_PATH_CHARS[name]
        ),
        *(
            (name, value)
            for name in _RUNTIME_URL_VARS
            for char in _REFUSED_URL_CHARS
            for value in (
                f"http{char}://maps.example.com/api",
                f"https://maps.exa{char}mple.com/api",
                f"http://maps.exa{char}mple.com/api",
                f"HTTPS://maps.exa{char}mple.com/api",
                f"https://maps.example.com:84{char}43/api",
                f"https://us{char}er@maps.example.com/api",
                f"hTtPs://us{char}er@maps.example.com/api",
                f"https://maps.example.com{char}",
                f"https://maps.exa{char}mple.com/a://b",
                # A browser skips the extra slashes and reads r{char}d as the host.
                f"http:///r{char}d/api",
                f"HTTPS:////r{char}d/x",
                f"http:///{char}",
            )
        ),
        ("PUBLIC_APP_URL", "https://example.com/r&d"),
        *(
            (name, value)
            for name in _RUNTIME_URL_VARS
            for value in (
                "maps.example.com",
                "ftp://maps.example.com",
                "httpx://maps.example.com",
                "https:/maps.example.com",
                "http://",
                "http:/maps.example.com",
                "httpss://maps.example.com",
                "javascript:void",
                "https://",
                "//",
                "//api",
                "///api",
                # No host after the slashes, the last @ or before the port.
                "https:///",
                "https://:8443",
                "https://:",
                "http://@",
                "http://user@",
                "http://user@:8443",
                "https:///:8443",
                "https:////",
                "https://a@b@:8443",
                "HTTPS://:8443/x",
            )
        ),
        # Invalid UTF-8 first, which busybox ash matches against an empty pattern.
        *(
            (name, os.fsdecode(value))
            for name in _RUNTIME_URL_VARS
            for value in (b"\x80", b"\xc3", b"\xff", b"\x80maps.example.com")
        ),
        *(
            (name, value)
            for name in _RUNTIME_URL_VARS
            for value in (
                'https://ops:pw-canary@maps.example.com/"',
                "https://ops:p#ss@host",
            )
        ),
        ("PUBLIC_APP_URL", "/api"),
        ("PUBLIC_APP_URL", "/"),
    ],
)
def test_frontend_runtime_config_refuses_a_url_outside_the_allowlist(
    tmp_path, name, value
):
    result, runtime = _render_runtime_config(tmp_path / "value", {name: value})
    other, _ = _render_runtime_config(
        tmp_path / "other", {name: "https://maps.example.com/<other>"}
    )

    assert result.returncode != 0
    shapes = "an http:// or https:// URL"
    if name != "PUBLIC_APP_URL":
        shapes += " or a path such as /api"
    listed = ": / . - _ ~ % @ [ ] ! $ ' ( ) * + , ; ="
    assert sorted(listed.split()) == sorted(_ACCEPTED_URL_PUNCTUATION)
    path_only = (
        f", and {_PATH_ONLY_URL_PUNCTUATION} only in an "
        f"{' or '.join(_BASE_URL_VARS)} path"
    )
    assert result.stderr == (
        f"ERROR: {name} must be {shapes}, using only letters, digits and "
        f"{listed}{path_only}\n"
    )
    # A refused value can hold a credential, so the output never depends on it.
    assert (result.stdout, result.stderr) == (other.stdout, other.stderr)
    assert "pw-canary" not in result.stdout + result.stderr
    assert "p#ss" not in result.stdout + result.stderr
    assert not (runtime / "env-config.js").exists()
    index = runtime / "index.html"
    assert not index.exists() or index.read_text() == FRONTEND_INDEX.read_text()


def test_frontend_url_sub_delimiters_are_exactly_the_accepted_ones():
    """busybox ash, the image's sh, matches a backslash that ``_sub`` puts in
    the bracket expression, where dash reads it as an escape, so the dash
    properties above cannot see one there."""
    line = next(
        (
            line.strip()
            for line in FRONTEND_ENTRYPOINT.read_text().splitlines()
            if line.strip().startswith("_sub=")
        ),
        None,
    )
    assert line is not None, "frontend/docker-entrypoint.sh no longer sets _sub"
    result = subprocess.run(
        ["sh", "-c", f'{line}\nprintf %s "$_sub"'],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    assert sorted(result.stdout) == sorted(
        set(_ACCEPTED_URL_PUNCTUATION) - set(":/.-_~%@[]")
    )
    # _amp, which the path branch sets, joins _sub in the same bracket.
    amp = [
        line.strip()
        for line in FRONTEND_ENTRYPOINT.read_text().splitlines()
        if line.strip().startswith("_amp=") and line.strip() != '_amp=""'
    ]
    assert len(amp) == 1, "frontend/docker-entrypoint.sh no longer sets _amp once"
    result = subprocess.run(
        ["sh", "-c", f'{amp[0]}\nprintf %s "$_amp"'],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    assert result.stdout == _PATH_ONLY_URL_PUNCTUATION
    arm = next(
        (
            line.strip()
            for line in FRONTEND_ENTRYPOINT.read_text().splitlines()
            if "${_sub}" in line and line.strip().startswith("*[!]")
        ),
        None,
    )
    assert arm is not None, "no case arm in frontend/docker-entrypoint.sh expands _sub"
    assert not re.search(r"""["']\$\{\w+\}|\$\{\w+\}["']""", arm), (
        f"{arm!r} quotes a variable; quoted inside the bracket, busybox ash "
        "also matches a backslash, so expand it unquoted"
    )


def test_frontend_runtime_url_accepts_an_empty_value_by_a_test_not_a_pattern():
    """busybox ash, the image's sh, matches an empty ``""`` case pattern
    against any value that starts with invalid UTF-8, where dash does not, so
    the dash properties above cannot see what such an arm does to that value
    in the image's shell. Whatever the arm runs, no ``case`` on ``$_value`` may
    have an empty pattern; ``[ -z ]`` tests for emptiness instead.

    bash parses the function and prints it back, so comments, continuations and
    quoting are bash's own reading."""
    function = re.search(
        r"^runtime_url\(\) \{\n(.*?)^\}$",
        FRONTEND_ENTRYPOINT.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    assert function, "frontend/docker-entrypoint.sh no longer defines runtime_url"
    printed = subprocess.run(
        [
            "bash",
            "--norc",
            "--noprofile",
            "-c",
            f"{function[0]}\ndeclare -f runtime_url",
        ],
        env={"PATH": os.environ["PATH"]},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert printed.returncode == 0, f"bash cannot parse runtime_url: {printed.stderr}"

    # bash prints every pattern list and terminator on a line of its own, and
    # ends a case header's line with "in ".
    open_cases, value_patterns, at_pattern = [], [], False
    for line in map(str.lstrip, printed.stdout.splitlines()):
        header = re.match(r".*\bcase (.+) in $", line)
        if re.match(r"esac\b", line):
            assert open_cases, f"esac without a case in:\n{printed.stdout}"
            open_cases.pop()
        elif at_pattern:
            assert open_cases and line.endswith(")"), f"not a pattern: {line!r}"
            if open_cases[-1] in ("$_value", '"$_value"', "${_value}", '"${_value}"'):
                value_patterns.append(line)
        if header:
            open_cases.append(header[1])
        at_pattern = header or line in (";;", ";&", ";;&")
    assert not open_cases, f"case without an esac in:\n{printed.stdout}"
    assert value_patterns, "runtime_url has no case on $_value"
    try:
        empty_arms = [line for line in value_patterns if "" in shlex.split(line[:-1])]
    except ValueError as error:
        pytest.fail(f"cannot read a pattern on $_value: {error} in:\n{printed.stdout}")

    assert empty_arms == [], (
        f"{empty_arms!r} has an empty case pattern on $_value, which busybox ash "
        "matches against a value that starts with invalid UTF-8; test for an "
        "empty value with [ -z ] instead"
    )


def test_frontend_image_healthcheck_uses_ipv4_loopback():
    text = DOCKERFILE.read_text()

    assert "--spider http://127.0.0.1:8080/" in text
    assert "--spider http://localhost:8080/" not in text


def _backup_stage_text() -> str:
    """The `AS backup` build stage's own text, up to the next `FROM` line
    (or EOF) — scoping COPY-line parsing to just that stage so a similarly
    named script elsewhere in the Dockerfile can't cross-contaminate the
    check.
    """
    text = DOCKERFILE.read_text()
    match = re.search(r"^FROM .* AS backup$", text, re.MULTILINE)
    assert match, "no `AS backup` stage found in Dockerfile"
    rest = text[match.end() :]
    next_from = re.search(r"^FROM ", rest, re.MULTILINE)
    return rest[: next_from.start()] if next_from else rest


def test_backup_stage_overrides_postgres_stop_signal():
    # The Postgres base sends SIGINT, which the shell scheduler ignores while
    # waiting for sleep. Require the backup stage to use SIGTERM instead.
    signals = re.findall(r"^STOPSIGNAL\s+(\S+)\s*$", _backup_stage_text(), re.MULTILINE)
    assert signals == ["SIGTERM"]


def _backup_stage_copy_map() -> dict[str, Path]:
    """Every plain `COPY <src...> <dest>` line in the backup stage,
    resolved to {baked destination path: repo source path}. Mirrors
    Docker's own COPY placement rule: a destination ending in "/" (or
    naming more than one source) places each source under it by basename;
    a single source with an exact destination path is placed there
    verbatim. `COPY --from=...` (pulling from another stage/image, not the
    build context) is deliberately excluded — nothing in this stage uses
    it, and a `--from` copy has no single repo source path to map to.
    """
    baked: dict[str, Path] = {}
    for line in _backup_stage_text().splitlines():
        line = line.strip()
        if not line.startswith("COPY ") or "--from=" in line:
            continue
        parts = line.split()[1:]
        assert len(parts) >= 2, f"unparseable COPY line in backup stage: {line!r}"
        *sources, dest = parts
        if dest.endswith("/") or len(sources) > 1:
            for src in sources:
                baked[dest.rstrip("/") + "/" + Path(src).name] = REPO_ROOT / src
        else:
            baked[dest] = REPO_ROOT / sources[0]
    return baked


def test_backup_stage_bakes_every_script_it_sources():
    """restore.sh sources
    `$SCRIPT_DIR/lib/common.sh` (SCRIPT_DIR=/scripts in this baked
    layout) for get_env_value, but the backup stage's COPY line used to
    bring in only backup-entrypoint.sh and restore.sh — the PUBLISHED
    geolens-backup image's baked restore.sh (no dev bind-mount there to
    mask it) hit "No such file or directory" on that `.` and exited
    immediately. Generic sweep, not a common.sh-specific check: for every
    script the backup stage bakes, every bash `. "$SCRIPT_DIR/<path>"`
    source line in the REAL repo file must resolve to something the same
    stage also bakes at that path.
    """
    baked = _backup_stage_copy_map()
    assert baked, "no COPY destinations found in the backup stage"
    assert "chmod 0755 /scripts/*.sh /scripts/lib/*.sh" in _backup_stage_text()

    source_line = re.compile(r'^\s*\.\s+"\$SCRIPT_DIR/([^"]+)"')
    checked_any_source_line = False
    for dest, repo_path in baked.items():
        if repo_path.suffix != ".sh" or not repo_path.is_file():
            continue
        script_dir = dest.rsplit("/", 1)[0]
        for line in repo_path.read_text().splitlines():
            match = source_line.match(line)
            if not match:
                continue
            checked_any_source_line = True
            resolved = f"{script_dir}/{match.group(1)}"
            assert resolved in baked, (
                f"{repo_path.relative_to(REPO_ROOT)} (baked at {dest}) sources "
                f"{resolved!r}, which the backup stage never COPYs — the "
                f'baked script will fail with "No such file or directory" '
                f"in the published image"
            )

    assert checked_any_source_line, (
        'no `. "$SCRIPT_DIR/..."` sourcing line found in any baked script — '
        "if restore.sh's sourcing style changed, update source_line's regex "
        "instead of silently passing with nothing checked"
    )


def _forwarded_proto(peer_trusted: str, header: str) -> str:
    """What the entrypoint's ``geolens_fwd_proto`` map yields, entry by entry."""
    block = re.search(
        r"map [^\n]*\$geolens_fwd_proto \{\n(?P<body>.*?)\n\}",
        FRONTEND_ENTRYPOINT.read_text(encoding="utf-8"),
        re.S,
    )
    assert block is not None
    key = f"{peer_trusted}:{header}"
    for pattern, value in re.findall(r'"([^"]+)"\s+(\w+);', block.group("body")):
        pattern = pattern.rstrip("\\").replace("\\$", "$")
        if pattern.startswith("~"):
            if re.search(pattern[1:], key):
                return value
        elif pattern == key:
            return value
    return "scheme"


def test_forwarded_proto_map_takes_the_first_value_of_a_trusted_chain():
    assert _forwarded_proto("1", "https") == "https"
    assert _forwarded_proto("1", "https, http") == "https"
    assert _forwarded_proto("1", "http,https") == "http"
    assert _forwarded_proto("1", "https , http") == "https"
    assert _forwarded_proto("1", "http\t,https") == "http"
    assert _forwarded_proto("1", "httpx") == "scheme"
    assert _forwarded_proto("0", "https, http") == "scheme"


def test_production_image_scan_covers_built_database_and_both_auxiliary_platforms():
    job = _load_compose(DEP_AUDIT_WORKFLOW)["jobs"]["production-images"]
    matrix = job["strategy"]["matrix"]
    assert set(matrix["service"]) == {"db", "titiler", "valkey"}
    assert set(matrix["arch"]) == {"amd64", "arm64"}
    assert matrix["exclude"] == [{"service": "db", "arch": "arm64"}]
    steps = job["steps"]
    run = next(s["run"] for s in steps if s.get("id") == "image")
    assert "docker build --pull --no-cache" in run and "./db" in run
    assert "docker-compose.prod.yml" in run and ".services[" in run
    scan = next(s for s in steps if "trivy-action" in s.get("uses", ""))
    assert scan["with"]["image-ref"] == "${{ steps.image.outputs.ref }}"
    assert scan["with"]["exit-code"] == "1"
    assert "HIGH,CRITICAL" in scan["with"]["severity"]
    assert "matrix.arch" in scan["env"]["TRIVY_PLATFORM"]
    assert any("--severity HIGH" in step.get("run", "") for step in steps)


def test_unrelated_trivy_targets_cannot_satisfy_dockerfile_coverage(tmp_path):
    steps = _load_compose(DEP_AUDIT_WORKFLOW)["jobs"]["iac-scan"]["steps"]
    check = next(s["run"] for s in steps if s.get("id") == "coverage")
    for first, expected in (("fixture.json", 1), ("db/Dockerfile", 0)):
        rows = [
            {"Target": name, "Type": "dockerfile"}
            for name in ("Dockerfile", "frontend/Dockerfile.dev", first)
        ]
        rows.append({"Target": "db/Dockerfile", "Type": "cloudformation"})
        (tmp_path / "config.json").write_text(json.dumps({"Results": rows}))
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", check],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert result.returncode == expected, result
        assert "db/Dockerfile" in result.stdout + result.stderr


@pytest.mark.parametrize("service", ["api", "valkey", "minio"])
def test_effective_compose_policy_rejects_missing_security_option(service):
    services = _load_compose(PROD_COMPOSE)["services"]
    del services[service]["security_opt"]
    result = subprocess.run(
        [sys.executable, "scripts/check_prod_compose.py", "cloud-dev"],
        input=json.dumps({"services": services}),
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert f"docker-compose.prod.yml (cloud-dev) {service}" in result.stderr
    assert "no-new-privileges" in result.stderr


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("cap_add", [], "requires cap_add"),
        ("read_only", False, "requires read_only"),
    ],
)
def test_effective_compose_policy_requires_the_backup_hardening(field, value, message):
    services = _load_compose(PROD_COMPOSE)["services"]

    def check():
        return subprocess.run(
            [sys.executable, "scripts/check_prod_compose.py", "cloud-dev"],
            input=json.dumps({"services": services}),
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )

    passed = check()
    assert passed.returncode == 0, passed.stderr
    services["backup"][field] = value
    refused = check()
    assert refused.returncode != 0
    assert f"docker-compose.prod.yml (cloud-dev) backup {message}" in refused.stderr
