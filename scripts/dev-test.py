"""Check a local source stack before passing dev credentials to tests."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path.cwd()
STACK = Path(os.getenv("DEV_STACK_ROOT") or ROOT).resolve()


def capture(*args, cwd=ROOT):
    # Compose errors can include values interpolated from .env.
    return subprocess.run(
        args, cwd=cwd, capture_output=True, check=True
    ).stdout.decode()


def settings(root: Path, *keys: str) -> dict[str, str]:
    values = capture(
        "bash",
        "-c",
        r"""
        . scripts/lib/common.sh || exit 2
        file=$1
        shift
        for key; do
            value=
            effective_env_value_into value "$key" "$file" || [ "$?" = 1 ] || exit 2
            printf '%s\0' "$value"
        done
        """,
        "bash",
        root / ".env",
        *keys,
    )
    return dict(zip(keys, values.split("\0")))


def port(key, value):
    if not re.fullmatch("[0-9]{1,5}", value) or not 0 < int(value) <= 65535:
        sys.exit(f"Invalid {key}. Use a port between 1 and 65535.")
    return str(int(value))


def create_test_env():
    target = Path(".env.test")
    if target.exists():
        print(".env.test already exists, leaving it alone")
        return
    root = STACK
    if (
        not os.getenv("DEV_STACK_ROOT")
        and not (root / ".env").exists()
        and Path(".git").is_file()
    ):
        common = capture(
            "git", "rev-parse", "--path-format=absolute", "--git-common-dir"
        ).strip()
        root = Path(common).parent
    env = settings(root, "POSTGRES_USER", "POSTGRES_PASSWORD", "DB_PORT")
    text = Path(".env.test.example").read_text()
    if env["DB_PORT"] or (root / ".env").exists():
        db_port = port("DB_PORT", env["DB_PORT"] or "5432")
        text = re.sub(r"(?m)^POSTGRES_PORT=.*$", f"POSTGRES_PORT={db_port}", text)

    def credential(match):
        key = match[1]
        return f"{key}={shlex.quote(env[key])}" if env[key] else match[0]

    text = re.sub(r"(?m)^(POSTGRES_USER|POSTGRES_PASSWORD)=.*$", credential, text)
    if not env["POSTGRES_PASSWORD"]:
        print(
            "Set POSTGRES_PASSWORD in .env.test before running database tests.",
            file=sys.stderr,
        )
    with target.open("x") as file:
        file.write(text)
    print(f"Created .env.test for {root}")


def revision(root):
    return capture("git", "rev-parse", "HEAD", cwd=root).strip()


def check_service(service, mounts, binding=None):
    ids = capture("docker", "compose", "ps", "-q", service, cwd=STACK).split()
    if len(ids) != 1:
        sys.exit(
            f"Expected one running {service} container in {STACK}. Check docker compose ps."
        )
    actual, ports = json.loads(
        capture(
            "docker",
            "inspect",
            "--format",
            "[{{json .Mounts}},{{json .NetworkSettings.Ports}}]",
            ids[0],
            cwd=STACK,
        )
    )
    sources = {m["Destination"]: m["Source"] for m in actual if m["Type"] == "bind"}
    for dest, relative in mounts.items():
        expected = (STACK / relative).resolve()
        source = sources.get(dest)
        if not source or Path(source).resolve() != expected:
            sys.exit(
                f"{service} mount mismatch at {dest}: expected {expected}, found {source or 'no bind mount'}."
            )
    if binding:
        internal, key, host = binding
        published = (ports or {}).get(f"{internal}/tcp")
        if published != [{"HostIp": "127.0.0.1", "HostPort": host}]:
            sys.exit(
                f"{service} port mismatch: expected {key}={host} on 127.0.0.1, found {published}."
            )
        print(f"{service} {key}={host}")


def check_db(env):
    db_port = port("DB_PORT", env["DB_PORT"] or "5432")
    check_service(
        "db",
        {"/etc/postgresql/custom.conf": "db/postgresql.conf"},
        (5432, "DB_PORT", db_port),
    )
    return db_port


def check_host_db(env, db_port):
    # The generated .env.test uses shell quoting, unlike Compose's .env.
    assignments = shlex.split(Path(".env.test").read_text(), comments=True)
    test_env = dict(item.split("=", 1) for item in assignments if "=" in item)
    host = test_env.get("POSTGRES_HOST")
    port_value = test_env.get("POSTGRES_PORT")
    password = test_env.get("POSTGRES_PASSWORD")
    if host not in ("localhost", "127.0.0.1") or port_value != db_port:
        sys.exit(
            f"Check .env.test: expected a local POSTGRES_HOST and POSTGRES_PORT={db_port}."
        )
    if (
        not env["POSTGRES_USER"]
        or test_env.get("POSTGRES_USER") != env["POSTGRES_USER"]
    ):
        sys.exit("Check POSTGRES_USER in .env.test against the selected dev stack.")
    if not password or password != env["POSTGRES_PASSWORD"]:
        sys.exit("Check POSTGRES_PASSWORD in .env.test against the selected dev stack.")


def run_browser(mode, origin):
    if os.getenv("E2E_BASE_URL", origin) != origin:
        sys.exit(f"E2E_BASE_URL mismatch. Expected {origin}.")
    print(f"Browser target {origin}", flush=True)
    if mode == "check-stack":
        return
    env = settings(STACK, "GEOLENS_ADMIN_USERNAME", "GEOLENS_ADMIN_PASSWORD")
    if not all(env.values()):
        sys.exit(
            "Set GEOLENS_ADMIN_USERNAME and GEOLENS_ADMIN_PASSWORD in the stack's .env."
        )
    env["E2E_BASE_URL"] = origin
    if mode == "smoke-auth":
        env.update(E2E_SKIP_SEED="1", E2E_AUTH_FILE="playwright/.auth/smoke.json")
        cmd = [
            "npx",
            "playwright",
            "test",
            "e2e/auth.setup.ts",
            "--project=setup",
            "--no-deps",
            "--grep",
            "authenticate as admin",
            "--output=playwright/.auth/smoke-auth-results",
        ]
    else:
        script = "e2e"
        if mode == "smoke":
            group = os.getenv("SMOKE", "core")
            if group not in (
                "core",
                "builder",
                "builder-hardening",
                "fixtures",
                "audit",
                "perf",
                "reupload",
            ):
                sys.exit("Unknown local smoke group. See package.json.")
            script += f":smoke:{group}"
        cmd = ["npm", "run", script, "--"]
    # A failed Playwright fill can include its value in the diagnostic.
    result = subprocess.run(
        [*cmd, "--reporter=line"],
        env={**os.environ, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output = result.stdout
    for key in ("GEOLENS_ADMIN_PASSWORD", "GEOLENS_ADMIN_USERNAME"):
        output = output.replace(env[key].encode(), b"[redacted]")
    sys.stdout.buffer.write(output)
    sys.exit(result.returncode)


def main(mode):
    if mode not in (
        "env-test",
        "check-test-db",
        "check-stack",
        "check-api",
        "smoke",
        "smoke-auth",
        "e2e",
    ):
        sys.exit("Unknown local test target.")
    if mode == "env-test":
        os.umask(0o077)
        create_test_env()
        return
    print(f"Tests {ROOT} at {revision(ROOT)}")
    if STACK != ROOT:
        print(f"Selected stack {STACK} at {revision(STACK)}")
    endpoint = capture(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith("unix://"):
        sys.exit("Local tests require a local Docker context.")
    env = settings(
        STACK,
        "DB_PORT",
        "API_PORT",
        "FRONTEND_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    )
    db_port = check_db(env)
    if mode == "check-test-db":
        check_host_db(env, db_port)
        print(
            "Database settings and mount match. Run a DB-backed test to verify login."
        )
        return
    api_port = port("API_PORT", env["API_PORT"] or "8000")
    check_service(
        "api",
        {"/app/app": "backend/app", "/app/tests": "backend/tests"},
        (8000, "API_PORT", api_port),
    )
    if mode == "check-api":
        if STACK != ROOT:
            sys.exit("Run container tests in the stack checkout.")
        return
    check_service("worker", {"/app/app": "backend/app"})
    if os.getenv("E2E_VITE_PORT"):
        frontend = port("E2E_VITE_PORT", os.environ["E2E_VITE_PORT"])
        print(
            f"Host Vite override. Verify its checkout and API proxy to localhost:{api_port} manually."
        )
    else:
        frontend = port("FRONTEND_PORT", env["FRONTEND_PORT"] or "8080")
        check_service(
            "frontend", {"/app": "frontend"}, (5173, "FRONTEND_PORT", frontend)
        )
    run_browser(mode, f"http://localhost:{frontend}")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (OSError, subprocess.CalledProcessError, ValueError):
        sys.exit(
            "Cannot verify local test settings. Check Git, Docker Compose and the selected stack's .env."
        )
