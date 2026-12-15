"""Static-analysis tests for Dockerfile + frontend image hardening.

Pins multi-stage builds, BuildKit cache mounts, frontend/Dockerfile deletion,
nginx mime types, python pin cross-comments and the non-root node USER.
"""

import re

from tests.repo_paths import repo_root

REPO_ROOT = repo_root(__file__)
DOCKERFILE = REPO_ROOT / "Dockerfile"
FRONTEND_DOCKERFILE_DEV = REPO_ROOT / "frontend" / "Dockerfile.dev"
FRONTEND_DOCKERFILE_LEGACY = REPO_ROOT / "frontend" / "Dockerfile"
FRONTEND_NGINX_CONF = REPO_ROOT / "frontend" / "nginx.conf"
PYPROJECT = REPO_ROOT / "backend" / "pyproject.toml"


# ---------------------------------------------------------------------------
# True multi-stage Dockerfile
# ---------------------------------------------------------------------------


class TestInf06MultiStage:
    def test_dockerfile_has_builder_stage(self):
        text = DOCKERFILE.read_text()
        assert re.search(
            r"^FROM\s+backend-system\s+AS\s+backend-builder\s*$", text, re.M
        ), (
            "Dockerfile must derive backend-builder from the patched backend-system stage"
        )

    def test_dockerfile_has_runtime_stage(self):
        text = DOCKERFILE.read_text()
        assert re.search(
            r"^FROM\s+backend-system\s+AS\s+backend-base\s*$", text, re.M
        ), "Dockerfile must derive backend-base from the patched backend-system stage"

    def test_backend_system_enforces_perl_security_floor(self):
        text = DOCKERFILE.read_text()
        system_stage = text.split("FROM backend-system AS backend-builder", 1)[0]
        assert "apt-get upgrade -y --no-install-recommends" in system_stage
        assert re.search(
            r"dpkg\s+--compare-versions\s+.*perl-base.*"
            r"ge\s+['\"]5\.40\.1-6\+deb13u1['\"]",
            system_stage,
            re.S,
        ), "backend-system must fail if perl-base is below the fixed Debian version"

    def test_backend_system_owns_shared_runtime_packages(self):
        text = DOCKERFILE.read_text()
        system_stage, following_stages = text.split(
            "FROM backend-system AS backend-builder", 1
        )
        backend_stages = following_stages.split("FROM postgres:", 1)[0]
        for package in ("gdal-bin", "libexpat1", "xmlsec1", "libxmlsec1-openssl"):
            assert package in system_stage
        assert "apt-get install" not in backend_stages, (
            "backend packages must be installed once in backend-system"
        )

    def test_runtime_copies_venv_from_builder(self):
        text = DOCKERFILE.read_text()
        assert "COPY --from=backend-builder" in text, (
            "Runtime stage must copy /app from backend-builder, not rebuild"
        )

    def test_uv_kept_in_runtime_with_explanatory_comment(self):
        """Disposition: uv is intentionally kept in runtime; comment must explain."""
        text = DOCKERFILE.read_text()
        assert re.search(
            r"^FROM ghcr\.io/astral-sh/uv:[\d.]+@sha256:[0-9a-f]{64} AS uv$",
            text,
            re.MULTILINE,
        )
        for stage in ("backend-builder", "backend-base"):
            body = text.split(f" AS {stage}\n", 1)[1].split("\nFROM ", 1)[0]
            assert "COPY --from=uv /uv /uvx /bin/" in body
        # Comment naming the constraint
        assert "enterprise" in text.lower() and "overlay" in text.lower(), (
            "Dockerfile runtime should comment on the enterprise overlay constraint "
            "(why uv is kept in runtime). Per 272-RESEARCH-NOTES.md §INF-06."
        )


# ---------------------------------------------------------------------------
# BuildKit npm cache mounts
# ---------------------------------------------------------------------------


class TestInf09BuildkitNpmCache:
    def test_root_dockerfile_frontend_uses_cache_mount(self):
        text = DOCKERFILE.read_text()
        # Frontend stage starts with "FROM node:... AS frontend-build"
        # and should have RUN --mount=type=cache for npm
        assert re.search(
            r"RUN\s+--mount=type=cache,target=/root/\.npm\s+.*npm ci",
            text,
            re.S,
        ), "Root Dockerfile frontend stage missing BuildKit npm cache mount"

    def test_dockerfile_dev_uses_cache_mount(self):
        text = FRONTEND_DOCKERFILE_DEV.read_text()
        assert "--mount=type=cache,target=/root/.npm" in text, (
            "frontend/Dockerfile.dev missing BuildKit npm cache mount"
        )

    def test_dockerfile_dev_has_syntax_directive(self):
        text = FRONTEND_DOCKERFILE_DEV.read_text()
        # First non-blank line must be the syntax directive
        first = next(line for line in text.splitlines() if line.strip())
        assert first.strip() == "# syntax=docker/dockerfile:1", (
            "frontend/Dockerfile.dev must start with `# syntax=docker/dockerfile:1` "
            "for BuildKit features"
        )


# ---------------------------------------------------------------------------
# frontend/Dockerfile deleted
# ---------------------------------------------------------------------------


class TestInf10FrontendDockerfileDeleted:
    def test_legacy_frontend_dockerfile_does_not_exist(self):
        assert not FRONTEND_DOCKERFILE_LEGACY.exists(), (
            "frontend/Dockerfile must be deleted (drift target — no current consumer; "
            "see 272-PATTERNS.md §10)"
        )


# ---------------------------------------------------------------------------
# Nginx mime types
# ---------------------------------------------------------------------------


class TestInf14NginxMime:
    def test_nginx_conf_has_default_type(self):
        text = FRONTEND_NGINX_CONF.read_text()
        assert "default_type application/octet-stream" in text, (
            "nginx.conf server block must declare `default_type application/octet-stream`"
        )

    def test_nginx_conf_includes_mime_types(self):
        text = FRONTEND_NGINX_CONF.read_text()
        assert "include /etc/nginx/mime.types" in text, (
            "nginx.conf server block must `include /etc/nginx/mime.types`"
        )


# ---------------------------------------------------------------------------
# Python pin cross-comments
# ---------------------------------------------------------------------------


class TestInf15PythonPinReconciliation:
    def test_dockerfile_pins_python_consistently(self):
        """The shared backend system stage pins python:x.y.z-slim.

        Dependabot bumps the concrete patch; builder and runtime both derive
        from this stage so their Python and patched Debian packages stay aligned.
        """
        text = DOCKERFILE.read_text()
        match = re.search(
            r"^FROM\s+(python:\d+\.\d+\.\d+-slim)@sha256:[0-9a-f]{64}\s+AS\s+backend-system\s*$",
            text,
            re.M,
        )
        assert match, "backend-system stage must pin a concrete python:x.y.z-slim base"

    def test_pyproject_requires_python_at_least_3_13(self):
        text = PYPROJECT.read_text()
        assert re.search(r'requires-python\s*=\s*">=3\.13"', text), (
            "backend/pyproject.toml must specify requires-python = '>=3.13'"
        )

    def test_pyproject_has_cross_comment(self):
        """A comment near requires-python referencing the Docker pin."""
        text = PYPROJECT.read_text()
        # Find the requires-python line and check the preceding lines for a comment block
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if "requires-python" in line and "=" in line:
                # Look at preceding 5 lines for a comment about Dockerfile / 3.14-slim
                preceding = "\n".join(lines[max(0, i - 5) : i])
                assert any(
                    kw in preceding for kw in ("3.14-slim", "Dockerfile", "INF-15")
                ), (
                    f"backend/pyproject.toml requires-python at line {i + 1} "
                    f"missing cross-comment about Docker pin (3.14.3-slim or INF-15)"
                )
                return
        raise AssertionError("requires-python line not found in pyproject.toml")


# ---------------------------------------------------------------------------
# Vite non-root user
# ---------------------------------------------------------------------------


class TestInf16ViteNonRoot:
    def test_dockerfile_dev_has_user_node(self):
        text = FRONTEND_DOCKERFILE_DEV.read_text()
        # Find the USER node directive — must come BEFORE EXPOSE / CMD
        assert re.search(r"^USER node\s*$", text, re.M), (
            "frontend/Dockerfile.dev must declare `USER node` for non-root runtime"
        )

    def test_dockerfile_dev_user_node_before_cmd(self):
        text = FRONTEND_DOCKERFILE_DEV.read_text()
        # Find the first USER node directive (skipping comments)
        user_match = re.search(r"^USER node\s*$", text, re.M)
        cmd_match = re.search(r"^CMD\s+", text, re.M)
        assert user_match, "USER node directive missing"
        assert cmd_match, "CMD directive missing"
        assert user_match.start() < cmd_match.start(), (
            "USER node must appear before CMD (USER affects subsequent layers/runtime)"
        )

    def test_copy_uses_chown_node(self):
        """COPY directives use --chown=node:node so non-root user can read source files."""
        text = FRONTEND_DOCKERFILE_DEV.read_text()
        # At least the source-copy line should use --chown=node:node
        assert "--chown=node:node" in text, (
            "frontend/Dockerfile.dev COPY must use --chown=node:node "
            "for USER node to read mounted source"
        )
