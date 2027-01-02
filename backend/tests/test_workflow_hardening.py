"""Workflow supply-chain hardening: token scopes and pinned installs.

Top-level ``permissions:`` apply to every job that does not set its own, so
write scopes belong on the job that uses them.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.repo_paths import repo_root

REPO_ROOT = repo_root(__file__)
WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def _write_scopes(permissions: Any) -> set[str]:
    if permissions == "write-all":
        return {"write-all"}
    if not isinstance(permissions, dict):
        return set()
    return {scope for scope, level in permissions.items() if level == "write"}


def test_top_level_permissions_grant_no_write_scope():
    files = sorted(WORKFLOWS.glob("*.yml"))
    assert files
    for path in files:
        workflow = _load(path)
        assert "permissions" in workflow, f"{path.name} has no top-level permissions"
        writes = _write_scopes(workflow["permissions"])
        assert not writes, (
            f"{path.name} grants {sorted(writes)} at the top level; "
            "grant write scopes on the jobs that need them"
        )


def test_publish_job_holds_the_image_push_and_attestation_scopes():
    jobs = _load(WORKFLOWS / "publish.yml")["jobs"]
    assert jobs["publish"]["permissions"] == {"contents": "read", "packages": "write"}
    assert jobs["scan"]["permissions"] == {
        "contents": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }


def test_release_job_runs_only_for_a_tag_push_smoke():
    release = _load(WORKFLOWS / "release.yml")["jobs"]["release"]

    assert release["permissions"] == {"contents": "write", "attestations": "read"}
    condition = " ".join(release["if"].split())
    assert "github.event.workflow_run.event == 'push'" in condition
    assert "github.event.workflow_run.conclusion == 'success'" in condition


def test_a_timed_out_notes_job_stops_neither_the_release_nor_the_aliases():
    """A timeout cancels the job, and the implicit success() skips dependents."""
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    assert jobs["release"]["if"].split(" && ") == [
        "!cancelled()",
        "github.event.workflow_run.conclusion == 'success'",
        "github.event.workflow_run.event == 'push'",
        "needs.promote.result == 'success'\n",
    ]
    assert jobs["aliases"]["if"].split(" && ") == [
        "!cancelled()",
        "needs.release.result == 'success'",
        "needs.promote.outputs.state != 'repair'",
        "!contains(github.event.workflow_run.head_branch, '-')\n",
    ]


def _step(steps: list[dict[str, Any]], name: str) -> int:
    return next(i for i, step in enumerate(steps) if step.get("name") == name)


def test_release_checks_out_the_tag_and_requires_the_smoked_commit():
    steps = _load(WORKFLOWS / "release.yml")["jobs"]["release"]["steps"]
    checkouts = [
        i
        for i, s in enumerate(steps)
        if s.get("uses", "").startswith("actions/checkout@")
    ]

    assert len(checkouts) == 1
    checkout = steps[checkouts[0]]
    assert checkout["with"]["ref"] == "refs/tags/${{ env.TAG }}"
    assert "workflow_run" not in str(checkout["with"])
    guard = _step(steps, "Require the tag to point at the smoked commit")
    assert checkouts[0] < guard < _step(steps, "Create release")
    assert steps[guard]["env"] == {
        "SMOKED_SHA": "${{ github.event.workflow_run.head_sha }}"
    }
    assert '"${HEAD_SHA}" != "${SMOKED_SHA}"' in steps[guard]["run"]


def test_release_image_builds_read_no_actions_cache():
    steps = _load(WORKFLOWS / "publish.yml")["jobs"]["publish"]["steps"]
    builds = [
        s
        for s in steps
        if str(s.get("uses", "")).startswith("docker/build-push-action")
    ]
    assert builds
    for step in builds:
        assert not {"cache-from", "cache-to"} & set(step["with"]), step["name"]


def test_installer_attestation_is_a_pinned_tag_push_job_that_cannot_fail_publish():
    job = _load(WORKFLOWS / "publish.yml")["jobs"]["attest-installer"]

    assert job["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }
    assert job["continue-on-error"] is True
    uses = [step["uses"] for step in job["steps"] if "uses" in step]
    assert uses
    for ref in uses:
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref
    attest = next(
        s for s in job["steps"] if s.get("uses", "").startswith("actions/attest@")
    )
    # The tagged checkout's script, never a downloaded release asset.
    assert attest["with"] == {"subject-path": "scripts/install.sh"}
    assert "github.ref_type == 'tag'" in attest["if"]


def test_install_script_provenance_cannot_stop_a_release():
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    release = jobs["release"]
    steps = release["steps"]

    # A runner fetches every action a job uses before its first step, so an
    # attest action here could stop the release before it was created.
    assert set(jobs) == {
        "classify",
        "promote",
        "notes",
        "release",
        "aliases",
        "verify",
    }
    assert jobs["classify"]["permissions"] == {"actions": "read", "contents": "write"}
    assert jobs["promote"]["permissions"] == {"contents": "read", "packages": "write"}
    assert jobs["aliases"]["permissions"] == {"contents": "read", "packages": "write"}
    assert "permissions" not in jobs["verify"]
    # The notes job inherits these, so it can only read.
    assert "permissions" not in jobs["notes"]
    assert _load(WORKFLOWS / "release.yml")["permissions"] == {"contents": "read"}
    assert all(
        "attestations" not in job.get("permissions", {})
        for key, job in jobs.items()
        if key != "release"
    )
    assert not [s["uses"] for s in steps if "attest" in s.get("uses", "")]
    attach = _step(steps, "Attach the install script's provenance")
    assert _step(steps, "Upload install script") < attach
    assert _step(steps, "Generate + upload SHA256SUMS") < attach
    step = steps[attach]
    assert step["continue-on-error"] is True
    wait = int(step["env"]["WAIT_SECONDS"]) + int(step["env"]["POLL_SECONDS"]) + 60
    assert wait < step["timeout-minutes"] * 60 < release["timeout-minutes"] * 60
    assert '--source-ref "refs/tags/${TAG}"' in step["run"]
    assert '.github/workflows/publish.yml"' in step["run"]


SHA = "a" * 40
REPO = "example/repo"
SIGNER = f"{REPO}/.github/workflows/publish.yml"


def _run_step(
    step: dict[str, Any], tmp_path: Path, stubs: dict[str, str], **env: str
) -> subprocess.CompletedProcess[str]:
    """Run a step's script under GitHub's default bash flags with stub commands."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    step_env = {
        k: str(v) for k, v in step.get("env", {}).items() if "${{" not in str(v)
    }
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            **step_env,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GITHUB_REPOSITORY": REPO,
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def _named_step(workflow: str, job: str, name: str) -> dict[str, Any]:
    steps = _load(WORKFLOWS / workflow)["jobs"][job]["steps"]
    return steps[_step(steps, name)]


@pytest.mark.parametrize(("smoked", "released"), [(SHA, True), ("b" * 40, False)])
def test_release_refuses_a_tag_that_moved_after_its_smoke(tmp_path, smoked, released):
    step = _named_step(
        "release.yml", "release", "Require the tag to point at the smoked commit"
    )
    proc = _run_step(
        step, tmp_path, {"git": f"echo {SHA}"}, TAG="v1.2.3", SMOKED_SHA=smoked
    )

    assert (proc.returncode == 0) is released, proc.stdout + proc.stderr
    if not released:
        assert "refusing to release" in proc.stdout


def _require_jq():
    if shutil.which("jq") is None:
        if os.environ.get("CI"):
            raise RuntimeError("jq missing on a CI runner")
        pytest.skip("jq is not installed")


@pytest.mark.parametrize(
    ("hook_id", "detector"),
    [
        ("no-unscoped-finding-markers", "finding_markers.py"),
        ("test-wait-reasons", "wait_reasons.py"),
    ],
)
def test_source_scan_hooks_select_the_backend_python(hook_id, detector):
    config = _load(REPO_ROOT / ".pre-commit-config.yaml")
    hook = next(
        hook
        for repo in config["repos"]
        if repo["repo"] == "local"
        for hook in repo["hooks"]
        if hook["id"] == hook_id
    )
    argv = shlex.split(hook["entry"])
    assert argv[:2] == ["uv", "run"]
    assert argv[argv.index("--project") + 1] == "backend"
    assert "--no-sync" in argv
    assert argv[-2:] == ["python", f"backend/tests/{detector}"]


def test_nightly_hardening_specs_run_only_in_the_dedicated_projects(tmp_path):
    default = _named_step("ci.yml", "e2e-test", "Run E2E tests")
    dedicated = _named_step(
        "ci.yml", "e2e-test", "Run builder-hardening E2E suite (chromium, light + dark)"
    )
    stub = {"npx": 'printf "%s\\n" "$@"'}
    main = _run_step(default, tmp_path, stub)
    assert main.returncode == 0, main.stderr
    pattern = re.compile(main.stdout.splitlines()[2])
    cases = (
        "builder-unified-stack",
        "accessibility",
        "accessibility-locale",
        "keyboard-nav",
        "builder-hardening",
    )
    selected = [name for name in cases if pattern.search(f"/e2e/{name}.spec.ts")]
    assert selected == ["builder-unified-stack", "accessibility-locale"]

    hardening = _run_step(dedicated, tmp_path, stub)
    assert hardening.returncode == 0, hardening.stderr
    assert re.search(r"^--output=test-results/.+", hardening.stdout, re.MULTILINE)
    assert "--reporter=line,json" in hardening.stdout.splitlines()
    timeout = re.search(r"^--global-timeout=(\d+)$", hardening.stdout, re.MULTILINE)
    assert timeout and 0 < int(timeout[1]) <= 4 * 60_000
    assert set(re.findall(r"--project=(.*)", hardening.stdout)) == {
        "chromium-hardening",
        "chromium-hardening-dark",
    }


def test_nightly_failure_report_names_the_failed_browser_project(tmp_path):
    _require_jq()

    def report(file, tests):
        spec = {
            "file": file,
            "line": 17,
            "title": "reload",
            "ok": False,
            "tests": [
                {"projectName": project, "status": status, "results": [{}] * attempts}
                for project, status, attempts in tests
            ],
        }
        return json.dumps({"suites": [{"suites": [{"specs": [spec]}]}]})

    (tmp_path / "playwright-summary.json").write_text(
        report("builder.spec.ts", [("chromium", "unexpected", 3)])
    )
    dedicated = _named_step(
        "ci.yml", "e2e-test", "Run builder-hardening E2E suite (chromium, light + dark)"
    )
    (tmp_path / dedicated["env"]["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(
        report(
            "builder-hardening.spec.ts",
            [
                ("chromium-hardening", "expected", 1),
                ("chromium-hardening-dark", "unexpected", 1),
            ],
        )
    )
    step = _named_step("ci.yml", "e2e-test", "Summarize failing specs")
    output = tmp_path / "output"
    result = _run_step(step, tmp_path, {}, GITHUB_OUTPUT=str(output))
    assert result.returncode == 0, result.stderr
    text = output.read_text()
    assert "builder.spec.ts:17" in text and "attempts: 3" in text
    assert "builder-hardening.spec.ts:17" in text and "attempts: 1" in text
    assert "chromium-hardening-dark" in text and text.count("reload") == 2

    (tmp_path / "playwright-summary.json").unlink()
    output.unlink()
    result = _run_step(step, tmp_path, {}, GITHUB_OUTPUT=str(output))
    assert result.returncode == 0, result.stderr
    assert "chromium-hardening-dark" in output.read_text()


def test_nightly_reports_suite_timeouts_without_publishing_error_details(tmp_path):
    _require_jq()
    report = tmp_path / "playwright-hardening-summary.json"
    report.write_text(
        json.dumps({"suites": [], "errors": [{"message": "Timed out in local setup"}]})
    )
    step = _named_step("ci.yml", "e2e-test", "Summarize failing specs")
    output = tmp_path / "output"
    result = _run_step(step, tmp_path, {}, GITHUB_OUTPUT=str(output))
    assert result.returncode == 0, result.stderr
    text = output.read_text()
    assert report.name in text and "suite error" in text.lower()
    assert "local setup" not in text


@pytest.mark.parametrize(
    ("outcome", "specs", "explained"),
    [
        ("failure", "", True),
        ("cancelled", "", True),
        ("failure", "- `builder.spec.ts:17`", False),
        ("success", "", False),
        ("skipped", "", False),
    ],
)
def test_nightly_issue_points_to_the_log_when_no_spec_is_listed(
    tmp_path, outcome, specs, explained
):
    step = _named_step(
        "ci.yml", "nightly-e2e-report", "Open or refresh the tracking issue"
    )
    step = {**step, "run": step["run"].replace("/tmp/", f"{tmp_path}/")}
    # No open issue, so the step creates one from its body file.
    gh = f'if [ "$1 $2" = "issue create" ]; then cp "$8" "{tmp_path}/issue"; fi'
    result = _run_step(
        step, tmp_path, {"gh": gh}, E2E_RESULT=outcome, FAILED_SPECS=specs
    )
    assert result.returncode == 0, result.stderr
    assert ("Read the run log." in (tmp_path / "issue").read_text()) is explained


def _attach(tmp_path: Path, verify_body: str, **env: str):
    _require_jq()
    step = _named_step(
        "release.yml", "release", "Attach the install script's provenance"
    )
    stubs = {
        # GNU timeout(1) isn't on every developer machine; the bound isn't under test.
        "timeout": 'shift; exec "$@"',
        "gh": f"""case "$1 $2" in
  "attestation verify") echo "$@" >> "{tmp_path}/verify-args"; {verify_body} ;;
  "release upload") cp "$4" "{tmp_path}/uploaded" ;;
esac""",
    }
    env = {"TAG": "v1.2.3", "SMOKED_SHA": SHA, "POLL_SECONDS": "0", **env}
    return _run_step(step, tmp_path, stubs, **env)


def test_release_attaches_the_attestation_for_this_tag_and_commit(tmp_path):
    proc = _attach(tmp_path, """printf '{\n "mediaType": "m"\n}\n'""")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "uploaded").read_text() == '{"mediaType":"m"}\n'
    args = (tmp_path / "verify-args").read_text().split()
    pairs = {args[i]: args[i + 1] for i in range(len(args) - 1)}
    assert pairs["--source-ref"] == "refs/tags/v1.2.3"
    assert pairs["--source-digest"] == SHA
    assert pairs["--signer-workflow"] == SIGNER
    assert pairs["--repo"] == REPO
    # gh filters by ref after fetching, and one install.sh digest collects an
    # attestation per release, so the lookup asks for the most gh allows.
    assert pairs["--limit"] == "1000"


def test_release_reports_a_missing_attestation_without_uploading(tmp_path):
    proc = _attach(tmp_path, "exit 1", WAIT_SECONDS="0")

    assert proc.returncode == 1
    assert "::warning title=Install script provenance missing::" in proc.stdout
    assert "MISSING for v1.2.3" in (tmp_path / "summary").read_text()
    assert not (tmp_path / "uploaded").exists()


def _verify(
    tmp_path: Path,
    assets: str | None,
    verify_body: str = "exit 0",
    *,
    evidence="legacy",
):
    _require_jq()
    step = _named_step(
        "verify-published.yml",
        "verify",
        "Verify the install script's provenance",
    )
    assert "steps.resolve.outcome == 'success'" in step["if"]
    assert "env.SCOPE == 'release'" in step["if"]
    assert step["env"]["EVIDENCE"] == "${{ steps.images.outputs.evidence }}"
    (tmp_path / "release.json").write_text(
        json.dumps({"assets": [{"name": name} for name in assets.split()]})
        if assets is not None
        else ""
    )
    stubs = {
        # A failed text search must not turn an attached bundle into a warning.
        "grep": "exit 2",
        "gh": f"""case "$1 $2" in
  "release download") echo "$@" >> "{tmp_path}/download-args" ;;
  "attestation verify")
    echo "$@" >> "{tmp_path}/verify-args"
    n=$(cat "{tmp_path}/count" 2>/dev/null || echo 0)
    echo $((n + 1)) > "{tmp_path}/count"
    {verify_body} ;;
esac""",
    }
    env = {
        "VERSION": "v1.2.3",
        "EVIDENCE": evidence,
        "REPOSITORY": REPO,
        "VERIFY_DELAY": "0",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
    }
    return _run_step(step, tmp_path, stubs, **env)


def test_verify_published_checks_the_attached_bundle_for_the_tag(tmp_path):
    (tmp_path / "image-digests.json").write_text(
        json.dumps({"tag": "v1.2.3", "sha": SHA})
    )
    proc = _verify(
        tmp_path,
        "install.sh SHA256SUMS install.sh.intoto.jsonl image-digests.json",
        evidence="recorded",
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    download = (tmp_path / "download-args").read_text().split()
    assert "install.sh" in download and "install.sh.intoto.jsonl" in download
    args = (tmp_path / "verify-args").read_text().split()
    pairs = {args[i]: args[i + 1] for i in range(len(args) - 1)}
    assert args[2] == "provenance/install.sh"
    assert pairs["--bundle"] == "provenance/install.sh.intoto.jsonl"
    assert pairs["--source-digest"] == SHA
    assert pairs["--source-ref"] == "refs/tags/v1.2.3"
    assert pairs["--signer-workflow"] == SIGNER
    assert pairs["--repo"] == REPO


@pytest.mark.parametrize(
    ("evidence", "record"),
    [
        ("", None),
        ("", {"tag": "v1.2.3", "sha": SHA}),
        ("recorded", {"tag": "v1.2.3"}),
        ("recorded", {"tag": "v1.2.3", "sha": "bad"}),
        ("recorded", {"tag": "v1.2.4", "sha": SHA}),
    ],
)
def test_provenance_requires_the_advertised_commit(tmp_path, evidence, record):
    if record is not None:
        (tmp_path / "image-digests.json").write_text(json.dumps(record))
    proc = _verify(
        tmp_path, "install.sh.intoto.jsonl image-digests.json", evidence=evidence
    )
    status = proc.returncode
    missing = (tmp_path / "output").exists()
    verified = (tmp_path / "verify-args").exists()
    assert status != 0, f"{missing=}, {verified=}"
    assert not missing
    assert not verified


def test_provenance_rejects_empty_release_metadata(tmp_path):
    proc = _verify(tmp_path, None)

    status = proc.returncode
    assert status != 0
    assert not (tmp_path / "output").exists()
    assert not (tmp_path / "verify-args").exists()


def test_verify_published_warns_when_a_release_has_no_bundle(tmp_path):
    proc = _verify(tmp_path, "install.sh SHA256SUMS")

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "::warning::v1.2.3 has no install.sh.intoto.jsonl" in proc.stdout
    assert not (tmp_path / "verify-args").exists()


def test_verify_published_retries_then_fails_a_bundle_that_does_not_verify(tmp_path):
    (tmp_path / "flaky").mkdir()
    flaky = _verify(
        tmp_path / "flaky", "install.sh.intoto.jsonl", '[ "$n" -ge 1 ] || exit 1'
    )
    assert flaky.returncode == 0, flaky.stdout + flaky.stderr
    assert (tmp_path / "flaky" / "count").read_text().strip() == "2"
    args = (tmp_path / "flaky" / "verify-args").read_text()
    assert "--source-ref refs/tags/v1.2.3" in args
    assert "--source-digest" not in args

    (tmp_path / "bad").mkdir()
    bad = _verify(tmp_path / "bad", "install.sh.intoto.jsonl", "exit 1")
    assert bad.returncode != 0
    assert (tmp_path / "bad" / "count").read_text().strip() == "3"
    assert "did not verify after 3 attempts" in bad.stdout


def test_pre_commit_job_installs_the_locked_group():
    steps = _load(WORKFLOWS / "ci.yml")["jobs"]["pre-commit"]["steps"]
    runs = "\n".join(step.get("run", "") for step in steps)

    assert "pip install" not in runs
    assert "uv sync --project backend --locked --only-group pre-commit" in runs
    pyproject = tomllib.loads((REPO_ROOT / "backend" / "pyproject.toml").read_text())
    assert "pre-commit" in pyproject["dependency-groups"]


@pytest.mark.parametrize(("promoted", "created"), [("1", False), ("2", True)])
def test_release_retry_must_recheck_for_newer_releases(tmp_path, promoted, created):
    step = _named_step("release.yml", "release", "Create release")
    proc = _run_step(
        step,
        tmp_path,
        {"gh": 'echo "$@" >> calls'},
        TAG="v1.9.0",
        GITHUB_OUTPUT=str(tmp_path / "output"),
        GITHUB_RUN_ATTEMPT="2",
        PROMOTED_ATTEMPT=promoted,
        RELEASE_STATE="new",
    )
    assert (proc.returncode == 0) == created
    assert (tmp_path / "calls").exists() == created
    if created:
        assert (
            "release create v1.9.0 image-digests.json"
            in (tmp_path / "calls").read_text()
        )


def test_smoke_is_bound_to_the_successful_publish_attempt():
    publisher = _load(WORKFLOWS / "publish.yml")["jobs"]
    build = next(s for s in publisher["publish"]["steps"] if s.get("id") == "push")
    assert "tags" not in build["with"]
    assert "push-by-digest=true" in build["with"]["outputs"]
    assert "publish" in publisher["scan"]["needs"]
    assert "scan" in publisher["smoke"]["needs"]
    assert publisher["smoke"]["with"]["candidate"] is True
    assert publisher["smoke"]["uses"] == "./.github/workflows/prod-smoke.yml"
    smoke = _load(WORKFLOWS / "prod-smoke.yml")["jobs"]["prod-smoke"]
    assert smoke["env"]["COMPOSE_FILE"] == "docker-compose.prod.yml:pinned.json"
    steps = smoke["steps"]
    assert _step(steps, "Run E2E audit suite through prod proxy") < _step(
        steps, "Record the successful smoke for this attempt"
    )
    assert steps[-1]["with"]["name"] == "smoked-${{ github.run_attempt }}"
    for label, suffix in (("test results", "test-results"), ("report", "report")):
        upload = steps[_step(steps, f"Upload Playwright {label}")]
        assert upload["with"]["name"] == (
            f"prod-smoke-playwright-{suffix}-" + "${{ github.run_attempt }}"
        )
    assert steps[-1]["if"] == "inputs.candidate"
    workflow = _load(WORKFLOWS / "release.yml")
    assert workflow[True]["workflow_run"]["workflows"] == ["Publish Images"]
    assert workflow["concurrency"]["group"] == "geolens-release"
    jobs = workflow["jobs"]
    assert set(jobs["release"]["needs"]) == {"promote", "notes"}
    assert set(jobs["aliases"]["needs"]) == {"release", "promote"}
    assert jobs["promote"]["needs"] == "classify"
    assert "github.event.workflow_run.event == 'push'" in jobs["classify"]["if"]
    for key in ("classify", "promote"):
        checkout = next(
            step for step in jobs[key]["steps"] if "checkout@" in step.get("uses", "")
        )
        assert checkout["with"] == {"persist-credentials": False}
    artifact = next(
        s["with"]
        for s in jobs["classify"]["steps"]
        if "download-artifact@" in s.get("uses", "")
    )
    assert artifact["run-id"] == "${{ env.SMOKE_RUN }}"
    assert artifact["name"] == "smoked-${{ env.SMOKE_ATTEMPT }}"


def test_only_the_read_only_notes_job_runs_the_tagged_script():
    jobs = _load(WORKFLOWS / "release.yml")["jobs"]
    notes = jobs["notes"]
    assert "secrets." not in str(notes) and "github.token" not in str(notes)
    assert notes["continue-on-error"] is True
    assert notes["steps"][0]["with"] == {
        "persist-credentials": False,
        "ref": "refs/tags/${{ env.TAG }}",
    }

    steps = jobs["release"]["steps"]
    runs = "\n".join(step.get("run", "") for step in steps)
    assert not re.search(r"\bpython3?\b|\b(ba)?sh scripts/", runs)
    # With no run-id or token, the artifact can only come from this run.
    [download] = [s for s in steps if "download-artifact@" in s.get("uses", "")]
    assert download["continue-on-error"] is True
    artifact = "release-text-${{ github.run_attempt }}"
    assert notes["steps"][2]["with"]["name"] == artifact
    assert download["with"] == {
        "name": artifact,
        "path": "${{ runner.temp }}/release-text",
    }
    used = set(re.findall(r"release-text/([\w.-]+)", runs))
    assert used == {"notes.md", "email.md", "decision"}


@pytest.mark.parametrize(("smoked", "rendered"), [(SHA, True), ("b" * 40, False)])
def test_notes_job_runs_only_the_smoked_commits_script(tmp_path, smoked, rendered):
    step = _named_step("release.yml", "notes", "Write the text from the smoked commit")
    proc = _run_step(
        step,
        tmp_path,
        {"git": f"echo {SHA}", "python3": 'echo "$@" > ran'},
        TAG="v1.2.3",
        SMOKED_SHA=smoked,
        RUNNER_TEMP=str(tmp_path),
    )
    assert proc.returncode == (0 if rendered else 1), proc.stdout + proc.stderr
    assert (tmp_path / "ran").exists() is rendered
    if rendered:
        assert (tmp_path / "ran").read_text().split() == [
            "scripts/render_release_text.py",
            "v1.2.3",
            REPO,
            f"{tmp_path}/release-text",
        ]


def _release_text(tmp_path: Path, **files: str) -> None:
    """The files the notes job hands to the release job."""
    folder = tmp_path / "release-text"
    folder.mkdir()
    for name, text in files.items():
        (folder / name.replace("_", ".")).write_text(text)


@pytest.mark.parametrize(
    ("section", "rendered", "expected", "warning"),
    [
        ("- [a](A.md)", "- [a](https://x/A.md)", "- [a](https://x/A.md)", None),
        ("- [a](A.md)", None, "- [a](A.md)", "Release notes have relative links"),
        (
            "- [a](A.md)",
            "x" * 120_001,
            "- [a](A.md)",
            "Release notes have relative links",
        ),
        ("", None, "> **Note**", "Release notes fell back to git log"),
    ],
    ids=["rendered", "notes-job-failed", "too-large", "no-section"],
)
def test_release_notes_use_the_rendered_section(
    tmp_path, section, rendered, expected, warning
):
    step = _named_step("release.yml", "release", "Generate release notes")
    run = step["run"].replace("${{ steps.prev.outputs.tag }}", "v1.2.2")
    (tmp_path / "CHANGELOG.md").write_text(f"## [1.2.3]\n{section}\n## [1.2.2]\n")
    _release_text(tmp_path, **({"notes_md": rendered} if rendered else {}))
    proc = _run_step(
        {**step, "run": run},
        tmp_path,
        {"git": 'echo "- feat: a"', "gh": "echo '**Full Changelog**: https://x'"},
        TAG="v1.2.3",
        RUNNER_TEMP=str(tmp_path),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    published = (tmp_path / "release-notes.md").read_text()
    assert published.startswith(expected), published
    assert published.endswith("\n**Full Changelog**: https://x\n")
    assert re.findall(r"::warning title=([^:]*)::", proc.stdout) == (
        [warning] if warning else []
    )


FALLBACK = "> **Note**\n> Commit subjects.\n"
CURATED = "### Fixed\n\n- A curated entry.\n"
DIGEST = "Short lead.\n\n{{ subscribe_form }}\n"


@pytest.mark.parametrize(
    ("rendered", "status", "body", "reported"),
    [
        (
            {"decision": "send\n", "email_md": DIGEST},
            "scheduled",
            DIGEST,
            "scheduled",
        ),
        (
            {"decision": "skip\n"},
            None,
            None,
            "skipped (patch release with no security fix)",
        ),
        ({"decision": "draft\n", "notes": FALLBACK}, "draft", FALLBACK, "drafted"),
        ({}, "draft", CURATED, "drafted"),
        ({"email_md": DIGEST}, "draft", CURATED, "drafted"),
        ({"decision": "send it\n", "email_md": DIGEST}, "draft", CURATED, "drafted"),
        (
            {"decision": "send\nskip\n", "email_md": DIGEST},
            "draft",
            CURATED,
            "drafted",
        ),
        (
            {"decision": "send" + "\n" * 20 + "x" * 1_000_000, "email_md": DIGEST},
            "draft",
            CURATED,
            "drafted",
        ),
        (
            {"decision": "send\n", "email_md": DIGEST, "notes": FALLBACK},
            "draft",
            DIGEST,
            "drafted",
        ),
        ({"decision": "send\n"}, None, None, "FAILED"),
        ({"decision": "send\n", "email_md": " \n"}, None, None, "FAILED"),
        ({"decision": "send\n", "email_md": "x" * 20_001}, None, None, "FAILED"),
    ],
    ids=[
        "send",
        "skip",
        "fallback-draft",
        "notes-job-failed",
        "no-decision",
        "unknown-word",
        "two-words",
        "oversized-decision",
        "send-with-fallback-notes",
        "no-email",
        "blank-email",
        "oversized-email",
    ],
)
def test_release_email_is_the_digest_or_a_draft_or_none(
    tmp_path, rendered, status, body, reported
):
    _require_jq()
    step = _named_step(
        "release.yml", "release", "Notify downstream targets of the release"
    )
    _release_text(tmp_path, **{k: v for k, v in rendered.items() if k != "notes"})
    (tmp_path / "release-notes.md").write_text(rendered.get("notes", CURATED))
    posted = tmp_path / "newsletter.json"
    curl = f"""
while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; [ "$1" = POST ] && post=1; shift; done
if [ -n "$post" ]; then echo '{{"id": "e1"}}' > "$out"
elif [ -f "{posted}" ]; then
  echo '{{"results": [{{"id": "e1", "subject": "GeoLens v1.2.3", "status": "scheduled"}}]}}' > "$out"
else echo '{{"results": []}}' > "$out"; fi
printf 200"""
    proc = _run_step(
        step,
        tmp_path,
        {"gh": "echo v1.2.3", "curl": curl, "date": "echo 2027-01-03T00:00:00Z"},
        TAG="v1.2.3",
        RUNNER_TEMP=str(tmp_path),
        BUTTONDOWN_API_KEY="stub",
        DEPLOY_DISPATCH_APP_CLIENT_ID="",
        SITE_DISPATCH_TOKEN="",
        EXAMPLES_DISPATCH_TOKEN="",
    )
    assert proc.returncode == (reported == "FAILED"), proc.stdout + proc.stderr
    assert f"newsletter: {reported}" in (tmp_path / "summary").read_text()
    if status is None:
        title = (
            "::warning title=Newsletter not created::"
            if reported == "FAILED"
            else "::notice title=No newsletter for this release::"
        )
        assert title in proc.stdout
        assert not posted.exists()
        return
    assert "head -c 16 " in step["run"]
    known = rendered.get("decision") in ("send\n", "draft\n")
    assert ("Newsletter decision unreadable" in proc.stdout) is not known
    email = json.loads(posted.read_text())
    assert email["subject"] == "GeoLens v1.2.3"
    assert email["status"] == status
    assert ("publish_date" in email) is (status == "scheduled")
    assert email["body"].startswith(body)
    assert email["body"].endswith("{{ subscribe_form }}\n")
