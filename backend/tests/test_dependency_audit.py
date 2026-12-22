"""Audit failures must reach CI for every production Python distribution."""

import json
import os
import re
import runpy
import subprocess
import sys
from datetime import date, timedelta

import pytest
import yaml

from tests.repo_paths import repo_root

ROOT = repo_root(__file__)
WORKFLOWS = ROOT / ".github/workflows"
PROJECTS = ("backend", "mcp", "cli", "sdks/python")


def test_python_audit_matrix_and_evidence():
    job = yaml.safe_load((WORKFLOWS / "dep-audit.yml").read_text())["jobs"][
        "python-audit"
    ]
    assert set(job["strategy"]["matrix"]["project"]) == set(PROJECTS)
    assert any(
        "scripts/audit_python.py" in step.get("run", "") for step in job["steps"]
    )
    assert any("upload-artifact" in step.get("uses", "") for step in job["steps"])


@pytest.mark.parametrize("project", PROJECTS)
@pytest.mark.parametrize("failure", ["pip-audit", "pip-licenses", "editable", "clean"])
def test_incomplete_or_blocked_scan_fails(tmp_path, project, failure):
    # A fixture replaces the network and install commands. Both gates must
    # consume the same exported pin, even when the SDK is installed editable.
    directory = tmp_path / project
    directory.mkdir(parents=True)
    for name in ("uv", "pip-audit", "pip-licenses"):
        tool = tmp_path / name
        tool.write_text("""#!/bin/sh
set -eu
case "${0##*/}" in
  uv)
    case "$1 $2" in
      "export "*)
        if [ "$FAIL" = editable ]; then echo '-e ../sdks/python'; fi
        echo 'fixture==1.2.3'
        ;;
      "pip sync")
        grep -Fx 'fixture==1.2.3' production.txt > installed
        ;;
    esac ;;
  pip-audit)
    case "$*" in *"--strict"*"--require-hashes"*"-r production.txt"*) ;; *) exit 17 ;; esac
    grep -Fx 'fixture==1.2.3' production.txt
    echo "audited with $*"
    if [ "$FAIL" = pip-audit ]; then exit 21; fi ;;
  pip-licenses)
    case "$*" in *"--fail-on="*"AGPL-3.0"*) ;; *) exit 18 ;; esac
    grep -Fx 'fixture==1.2.3' installed
    if [ "$FAIL" = pip-licenses ]; then exit 22; fi ;;
esac
""")
        tool.chmod(0o755)
    (directory / "uv.lock").write_bytes(
        (ROOT / project / "uv.lock").read_bytes()
        if project in ("backend", "mcp")
        else (
            '[[package]]\nname="geolens-cli"\nsource={ editable = "." }\n[[package]]\nname="geolens"\nsource={ editable = "../sdks/python" }\n'
            if project == "cli"
            else '[[package]]\nname="geolens"\nsource={ editable = "." }\n'
        ).encode()
    )
    # One exception that is still open and one that has expired.
    script, replaced = re.subn(
        r"(?s)^EXCEPTIONS = \{.*?^\}",
        'EXCEPTIONS = {"GHSA-open": "9999-12-31", "GHSA-expired": "2000-01-01"}',
        (ROOT / "scripts/audit_python.py").read_text(),
        flags=re.MULTILINE,
    )
    assert replaced == 1
    (tmp_path / "audit_python.py").write_text(script)
    result = subprocess.run(
        [sys.executable, tmp_path / "audit_python.py", project],
        cwd=tmp_path,
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "FAIL": failure},
        capture_output=True,
        text=True,
    )
    if failure == "clean":
        assert result.returncode == 0, result
        assert result.stdout.count("fixture==1.2.3") == 2
        assert re.findall(r"--ignore-vuln \S+", result.stdout) == [
            "--ignore-vuln GHSA-open"
        ]
        return
    assert result.returncode != 0, result
    if failure == "editable":
        assert "unexpected requirement" in result.stderr
    else:
        assert failure in result.stderr
        assert f"exit status {21 if failure == 'pip-audit' else 22}" in result.stderr
        assert "fixture==1.2.3" in result.stdout


def test_audit_exceptions_expire_and_reach_both_scans():
    script = runpy.run_path(str(ROOT / "scripts/audit_python.py"))
    for name, last_day in script["EXCEPTIONS"].items():
        assert re.fullmatch(r"GHSA(-[0-9a-z]{4}){3}", name)
        assert name in script["exceptions"](last_day)
        day_after = (date.fromisoformat(last_day) + timedelta(days=1)).isoformat()
        assert name not in script["exceptions"](day_after)
    steps = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"]["security-scan"][
        "steps"
    ]
    assert [step["run"] for step in steps if "pip-audit" in step.get("run", "")] == [
        "uv run pip-audit --strict --desc "
        "$(python ../scripts/audit_python.py exceptions)"
    ]


def test_app_never_uses_pillow_imagemath():
    # The Pillow entry in EXCEPTIONS rests on this. Remove both together.
    users = [
        str(path.relative_to(ROOT))
        for path in (ROOT / "backend/app").rglob("*.py")
        if re.search(r"imagemath", path.read_text(), re.IGNORECASE)
    ]
    assert users == []


def test_license_tool_is_locked_and_never_resolved_by_npx():
    version = json.loads((ROOT / "package.json").read_text())["devDependencies"][
        "license-checker"
    ]
    installed = json.loads((ROOT / "package-lock.json").read_text())["packages"][
        "node_modules/license-checker"
    ]
    assert version == installed["version"] and installed["integrity"]
    for workflow in ("ci.yml", "dep-audit.yml"):
        text = (WORKFLOWS / workflow).read_text()
        assert "node_modules/.bin/license-checker" in text
        assert not re.search(r"npx .*license-checker", text)


def test_external_actions_and_reusable_workflows_use_full_commit_ids():
    for path in [
        *WORKFLOWS.glob("*.y*ml"),
        *(ROOT / ".github/actions").glob("*/action.y*ml"),
    ]:
        doc = yaml.safe_load(path.read_text())
        jobs = doc["jobs"].values() if "jobs" in doc else [doc["runs"]]
        for job in jobs:
            for step in (job, *job.get("steps", [])):
                action = step.get("uses")
                if action and not action.startswith("./"):
                    assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", action), (path, action)
