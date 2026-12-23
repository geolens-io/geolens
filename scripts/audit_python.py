"""Audit one hashed production export with the tools locked in backend/uv.lock."""

import re
import subprocess
import sys
import tempfile
import tomllib
from datetime import date
from pathlib import Path

LOCAL = {
    "backend": {"geolens-backend": {"virtual": "."}},
    "sdks/python": {"geolens": {"editable": "."}},
    "cli": {
        "geolens-cli": {"editable": "."},
        "geolens": {"editable": "../sdks/python"},
    },
    "mcp": {
        "geolens-mcp": {"editable": "."},
        "geolens": {"editable": "../sdks/python"},
    },
}
# Advisories pip-audit may skip, each with the last day it may do so. The scan
# fails on the advisory again the day after. Every entry needs a reason.
EXCEPTIONS = {
    # Pillow's ImageMath divide and modulo can crash on a crafted image. There is
    # no fixed release, and test_dependency_audit.py keeps ImageMath out of the app.
    "GHSA-rr9w-vmjp-9cg9": "2027-01-16",
}
LICENSE_POLICY = "--fail-on=GPL-3.0-only;GPL-3.0;GPL-2.0;AGPL-3.0;SSPL-1.0;BSL-1.1"


def exceptions(today):
    active = [name for name, last_day in EXCEPTIONS.items() if today <= last_day]
    return [arg for name in active for arg in ("--ignore-vuln", name)]


def export(project):
    directory = Path(project)
    lock = ["--check"] if project in {"backend", "mcp"} else ["--upgrade"]
    subprocess.run(["uv", "lock", *lock], cwd=directory, check=True)
    packages = tomllib.loads((directory / "uv.lock").read_text())["package"]
    expected = LOCAL[project].copy()
    for package in packages:
        source = package["source"]
        if "registry" in source:
            continue
        if expected.pop(package["name"], None) != source:
            sys.exit(f"{project}: unexpected local source for {package['name']}")
    if expected:
        sys.exit(f"{project}: missing local source for {sorted(expected)}")

    # The SDK has its own lane. Keep its transitive dependencies in this export.
    args = [
        "uv",
        "export",
        "--locked",
        "--no-dev",
        "--no-header",
        "--no-annotate",
        "--no-emit-project",
    ]
    if project in {"cli", "mcp"}:
        args.extend(["--no-emit-package", "geolens"])
    requirements = subprocess.check_output(args, cwd=directory, text=True)
    if not requirements.strip():
        sys.exit(f"{project}: empty production export")
    for line in requirements.splitlines():
        if not re.match(r"^(?:[\w.-]+==|\s+--hash=sha256:)", line):
            sys.exit(f"{project}: unexpected requirement in production export")
    (directory / "production.txt").write_text(requirements)


def audit(project):
    export(project)

    def run(*args):
        subprocess.run(args, cwd=project, check=True)

    run(
        "pip-audit",
        "--strict",
        "--disable-pip",
        "--require-hashes",
        "-r",
        "production.txt",
        *exceptions(date.today().isoformat()),
    )
    # Keep the audit tools and development dependencies out of the production report.
    with tempfile.TemporaryDirectory() as tmp:
        python = Path(tmp) / "bin/python"
        run("uv", "venv", "--python", sys.executable, tmp)
        run(
            "uv",
            "pip",
            "sync",
            "--python",
            python,
            "--require-hashes",
            "production.txt",
        )
        run("pip-licenses", "--python", python, "--include-system", LICENSE_POLICY)

    if project == "backend":
        run("uv", "run", "--locked", "--only-dev", "pip-licenses", LICENSE_POLICY)


if __name__ == "__main__":
    if sys.argv[1] == "exceptions":
        print(*exceptions(date.today().isoformat()))
    else:
        audit(sys.argv[1])
