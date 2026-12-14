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


def stack_root(mode: str) -> Path:
    if selected := os.getenv("DEV_STACK_ROOT"):
        return Path(selected).resolve()
    # Only host DB tests share the primary checkout's .env implicitly.
    if (
        mode in ("env-test", "check-test-db")
        and not (ROOT / ".env").exists()
        and (ROOT / ".git").is_file()
    ):
        common = capture(
            "git", "rev-parse", "--path-format=absolute", "--git-common-dir"
        ).strip()
        primary = Path(common).parent
        if (primary / ".env").is_file():
            return primary
    return ROOT


def create_test_env(root):
    target = Path(".env.test")
    if target.exists():
        print(".env.test already exists, leaving it alone")
        return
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


def check_service(stack, service, mounts, binding=None):
    ids = capture("docker", "compose", "ps", "-q", service, cwd=stack).split()
    if len(ids) != 1:
        sys.exit(
            f"Expected one running {service} container in {stack}. Check docker compose ps."
        )
    actual, ports = json.loads(
        capture(
            "docker",
            "inspect",
            "--format",
            "[{{json .Mounts}},{{json .NetworkSettings.Ports}}]",
            ids[0],
            cwd=stack,
        )
    )
    sources = {m["Destination"]: m["Source"] for m in actual if m["Type"] == "bind"}
    for dest, relative in mounts.items():
        expected = (stack / relative).resolve()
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


def check_db(stack, env):
    db_port = port("DB_PORT", env["DB_PORT"] or "5432")
    check_service(
        stack,
        "db",
        {"/etc/postgresql/custom.conf": "db/postgresql.conf"},
        (5432, "DB_PORT", db_port),
    )
    return db_port


_ASSIGNMENT = re.compile(r"[ \t]*(?:export[ \t]+)?([a-zA-Z_][a-zA-Z0-9_]*)=")
_REFERENCE = re.compile(r"\$(?:\{([a-zA-Z_][a-zA-Z0-9_]*)\}|([a-zA-Z_][a-zA-Z0-9_]*))")
_END_LINE = re.compile(r"[ \t]*(?:#[^\n]*)?(?:\n|\Z)")


def host_escape(text, pos, double):
    # Bash joins continued lines before identifying variable names.
    if pos == len(text) or text[pos] in "\r\n":
        raise ValueError
    char = text[pos]
    if double and char not in '`"$\\':
        return "\\" + char
    return char


def host_value(text, pos, values):
    """Read one shell assignment word with only simple variable expansion."""
    parts = []
    double = False
    while pos < len(text):
        char = text[pos]
        if not double and char in " \t\n":
            break
        if not double and char == "'":
            end = text.index("'", pos + 1)
            parts.append(text[pos + 1 : end])
            pos = end + 1
            continue
        if char == '"':
            double = not double
        elif char == "\\":
            pos += 1
            parts.append(host_escape(text, pos, double))
        elif char == "$":
            ref = _REFERENCE.match(text, pos)
            if not ref:
                raise ValueError
            name = ref[1] or ref[2]
            parts.append(values.get(name, os.getenv(name, "")))
            pos = ref.end()
            continue
        elif char == "`" or (not double and char in ";&|()<>{}~\r"):
            raise ValueError
        else:
            parts.append(char)
        pos += 1
    if double:
        raise ValueError
    return "".join(parts), pos


def host_settings():
    """Resolve .env.test assignments in order without executing the file."""
    # Bash preserves carriage returns, including those in CRLF line endings.
    text = Path(".env.test").read_bytes().decode()
    values = {}
    pos = 0
    try:
        if "\0" in text:
            raise ValueError
        while pos < len(text):
            if assignment := _ASSIGNMENT.match(text, pos):
                values[assignment[1]], pos = host_value(text, assignment.end(), values)
            # An assignment before a command may only apply to that command.
            end = _END_LINE.match(text, pos)
            if not end:
                raise ValueError
            pos = end.end()
    except ValueError:
        sys.exit("Use only assignments and simple variable references in .env.test.")
    return values


def check_host_db(env, db_port):
    test_env = host_settings()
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


def stream_redacted(stream, secrets):
    """Forward browser output while retaining possible credential prefixes."""
    pending = b""
    longest = max(map(len, secrets))
    pattern = re.compile(
        b"|".join(map(re.escape, sorted(secrets, key=len, reverse=True)))
    )
    while chunk := stream.read1(16384):
        data = pending + chunk
        output = bytearray()
        pos = 0
        while pos < len(data):
            if len(data) - pos < longest and any(
                s.startswith(data[pos:]) for s in secrets
            ):
                break
            if match := pattern.match(data, pos):
                output.extend(b"[redacted]")
                pos = match.end()
            else:
                output.append(data[pos])
                pos += 1
        pending = data[pos:]
        sys.stdout.buffer.write(output)
        sys.stdout.buffer.flush()
    if pending:
        sys.stdout.buffer.write(b"[redacted]")


def run_browser(stack, mode, origin):
    if os.getenv("E2E_BASE_URL", origin) != origin:
        sys.exit(f"E2E_BASE_URL mismatch. Expected {origin}.")
    print(f"Browser target {origin}", flush=True)
    if mode == "check-stack":
        return
    env = settings(stack, "GEOLENS_ADMIN_USERNAME", "GEOLENS_ADMIN_PASSWORD")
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
    secrets = [env["GEOLENS_ADMIN_PASSWORD"].encode()]
    # The default username also appears in spec paths and test titles.
    if env["GEOLENS_ADMIN_USERNAME"] != "admin":
        secrets.append(env["GEOLENS_ADMIN_USERNAME"].encode())
    with subprocess.Popen(
        [*cmd, "--reporter=line"],
        env={**os.environ, **env},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as runner:
        try:
            stream_redacted(runner.stdout, secrets)
            sys.exit(runner.wait())
        except KeyboardInterrupt:
            runner.terminate()
            sys.exit(130)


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
    stack = stack_root(mode)
    if mode == "env-test":
        os.umask(0o077)
        create_test_env(stack)
        return
    print(f"Tests {ROOT} at {revision(ROOT)}")
    if stack != ROOT:
        print(f"Selected stack {stack} at {revision(stack)}")
    endpoint = capture(
        "docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"
    )
    if not endpoint.startswith("unix://"):
        sys.exit("Local tests require a local Docker context.")
    env = settings(
        stack,
        "DB_PORT",
        "API_PORT",
        "FRONTEND_PORT",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
    )
    db_port = check_db(stack, env)
    if mode == "check-test-db":
        check_host_db(env, db_port)
        print(
            "Database settings and mount match. Run a DB-backed test to verify login."
        )
        return
    api_port = port("API_PORT", env["API_PORT"] or "8000")
    check_service(
        stack,
        "api",
        {
            "/app/app": "backend/app",
            "/app/backend": "backend",
            "/app/tests": "backend/tests",
        },
        (8000, "API_PORT", api_port),
    )
    if mode == "check-api":
        if stack != ROOT:
            sys.exit("Run container tests in the stack checkout.")
        return
    check_service(stack, "worker", {"/app/app": "backend/app"})
    if os.getenv("E2E_VITE_PORT"):
        frontend = port("E2E_VITE_PORT", os.environ["E2E_VITE_PORT"])
        print(
            f"Host Vite override. Verify its checkout and API proxy to localhost:{api_port} manually."
        )
    else:
        frontend = port("FRONTEND_PORT", env["FRONTEND_PORT"] or "8080")
        check_service(
            stack, "frontend", {"/app": "frontend"}, (5173, "FRONTEND_PORT", frontend)
        )
    run_browser(stack, mode, f"http://localhost:{frontend}")


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (OSError, subprocess.CalledProcessError, ValueError):
        sys.exit(
            "Cannot verify local test settings. Check Git, Docker Compose and the selected stack's .env."
        )
