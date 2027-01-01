"""Which ci.yml jobs run for a given event and diff.

The job conditions are evaluated here rather than pattern-matched, so each
case states the selection a real run would make. Jobs that run are assumed to
pass, and a job without a status function in its ``if:`` skips when any job it
needs did not succeed, as GitHub does.

The queue-lookup step from the ``changes`` job is also run under bash against a
stub ``gh``, because its output decides whether a push repeats the matrix.
"""

from __future__ import annotations

import json
import os
import re
import runpy
import stat
import subprocess
from typing import Any

import pytest
import yaml

from tests.repo_paths import repo_root

CI = repo_root(__file__) / ".github" / "workflows" / "ci.yml"

_TOKEN = re.compile(
    r"\s*(?:(?P<str>'[^']*')|(?P<op>&&|\|\||==|!=|!|\(|\)|,)"
    r"|(?P<name>[A-Za-z_][A-Za-z0-9_.*-]*))"
)
_STATUS_FUNCS = ("always()", "success()", "failure()", "cancelled()")


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(CI.read_text())


def _tokens(expr: str) -> list[tuple[str, str]]:
    out, pos, expr = [], 0, expr.strip()
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        assert m and m.end() > pos, f"cannot tokenize {expr[pos:]!r}"
        kind = m.lastgroup
        assert kind is not None
        out.append((kind, m.group(kind)))
        pos = m.end()
    return out


class _Expr:
    """Recursive-descent evaluator for the expression subset ci.yml uses."""

    def __init__(self, expr: str, ctx: dict[str, Any]):
        self.toks = _tokens(expr)
        self.i = 0
        self.ctx = ctx

    def _peek(self) -> str | None:
        return self.toks[self.i][1] if self.i < len(self.toks) else None

    def _take(self) -> tuple[str, str]:
        tok = self.toks[self.i]
        self.i += 1
        return tok

    def evaluate(self) -> Any:
        value = self._or()
        assert self.i == len(self.toks), f"trailing tokens {self.toks[self.i :]}"
        return value

    def _or(self) -> Any:
        value = self._and()
        while self._peek() == "||":
            self._take()
            rhs = self._and()
            value = value or rhs
        return value

    def _and(self) -> Any:
        value = self._unary()
        while self._peek() == "&&":
            self._take()
            rhs = self._unary()
            value = value and rhs
        return value

    def _unary(self) -> Any:
        if self._peek() == "!":
            self._take()
            return not self._unary()
        lhs = self._primary()
        if self._peek() in ("==", "!="):
            op = self._take()[1]
            rhs = self._primary()
            return (lhs == rhs) if op == "==" else (lhs != rhs)
        return lhs

    def _primary(self) -> Any:
        kind, text = self._take()
        if text == "(":
            value = self._or()
            assert self._take()[1] == ")"
            return value
        if kind == "str":
            return text[1:-1]
        assert kind == "name", f"unexpected token {text!r}"
        if self._peek() == "(":
            self._take()
            args = []
            while self._peek() != ")":
                args.append(self._or())
                if self._peek() == ",":
                    self._take()
            self._take()
            return self._call(text, args)
        return self._lookup(text)

    def _call(self, name: str, args: list[Any]) -> Any:
        if name == "always":
            return True
        if name == "cancelled":
            return self.ctx["cancelled"]
        if name == "contains":
            return args[1] in args[0]
        raise AssertionError(f"unsupported function {name}()")

    def _lookup(self, path: str) -> Any:
        m = re.fullmatch(r"steps\.([a-z0-9_-]+)\.outcome", path)
        if m:
            return self.ctx["steps"][m.group(1)]
        if path == "github.event_name":
            return self.ctx["event"]
        if path == "needs.*.result":
            return list(self.ctx["needs"].values())
        m = re.fullmatch(r"needs\.changes\.outputs\.([a-z0-9_]+)", path)
        if m:
            return self.ctx["outputs"].get(m.group(1), "")
        m = re.fullmatch(r"needs\.([a-z0-9-]+)\.result", path)
        if m:
            return self.ctx["needs"][m.group(1)]
        raise AssertionError(f"unsupported context {path}")


def _glob_regex(pattern: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def _step_runs(step: dict[str, Any], event: str) -> bool:
    cond = str(step.get("if", "")).strip()
    return not cond or bool(_Expr(cond, {"event": event}).evaluate())


def _changes_outputs(
    wf: dict[str, Any], event: str, files: list[str], queue_verified: str
) -> dict[str, str]:
    """The ``changes`` job's outputs, from whichever of its steps would run."""
    steps = wf["jobs"]["changes"]["steps"]
    outputs: dict[str, str] = {}
    queue = next((s for s in steps if s.get("id") == "queue"), None)
    if queue is not None and _step_runs(queue, event):
        outputs["queue_verified"] = queue_verified
    step = next(s for s in steps if "paths-filter" in str(s.get("uses")))
    if _step_runs(step, event):
        filters = yaml.safe_load(step["with"]["filters"])
        for name, globs in filters.items():
            hit = any(_glob_regex(g).fullmatch(f) for g in globs for f in files)
            outputs[name] = "true" if hit else "false"
    return outputs


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


def _select(
    event: str, files: list[str] | None = None, queue_verified: str = ""
) -> set[str]:
    """Return the jobs that run for one event, diff and queue-lookup result."""
    wf = _workflow()
    jobs = wf["jobs"]
    outputs = _changes_outputs(wf, event, files or [], queue_verified)

    results: dict[str, str] = {}
    pending = list(jobs)
    while pending:
        for name in pending:
            needs = _needs(jobs[name])
            if all(n in results for n in needs):
                break
        else:
            raise AssertionError(f"dependency cycle among {pending}")
        pending.remove(name)
        cond = str(jobs[name].get("if", "")).strip()
        cond = cond.removeprefix("${{").removesuffix("}}").strip()
        need_results = {n: results[n] for n in needs}
        if not any(f in cond for f in _STATUS_FUNCS) and any(
            r != "success" for r in need_results.values()
        ):
            results[name] = "skipped"
            continue
        ctx = {"event": event, "outputs": outputs, "needs": need_results}
        runs = not cond or bool(_Expr(cond, ctx).evaluate())
        results[name] = "success" if runs else "skipped"
    return {name for name, result in results.items() if result == "success"}


# Jobs with no path filter or event gate. They take a minute or less each and
# run on every event.
_ALWAYS = {
    "changes",
    "pre-commit",
    "version-coherence",
    "docs-contract",
    "readme-assets",
    "license-check",
    "ci-ok",
}
_PR = _ALWAYS | {"dependency-audit"}
_BACKEND = {
    "backend-lint",
    "backend-test",
    "backend-coverage",
    "openapi-snapshot",
    "sdks-check",
    "cli-test",
    "security-scan",
}
_PROBE = {"runtime-extension-image-probe"}
_COMPAT = {"previous-release-compat"}


def test_frontend_only_pr_skips_the_backend_jobs():
    """A dependency bump in frontend/package.json touches no backend test input."""
    selected = _select(
        "pull_request", ["frontend/package.json", "frontend/package-lock.json"]
    )
    assert selected == _PR | {"frontend-lint", "frontend-test", "e2e-smoke"}


def test_backend_only_pr_skips_the_frontend_jobs():
    selected = _select("pull_request", ["backend/app/api/main.py"])
    assert selected == _PR | _BACKEND | {"mcp-test", "e2e-smoke"}


def test_merge_group_runs_every_gate():
    wf = _workflow()
    selected = _select("merge_group")
    assert set(wf["jobs"]["ci-ok"]["needs"]) <= selected
    assert not selected & (_PROBE | _COMPAT)


@pytest.mark.parametrize(
    "files",
    [[], ["backend/app/api/main.py", "frontend/src/main.tsx"]],
    ids=["any-diff", "backend-and-frontend-diff"],
)
def test_push_after_a_passing_queue_run_skips_the_matrix(files):
    """The queue already ran the matrix on this SHA; only push-only work runs,
    whatever the pushed diff touched."""
    assert _select("push", files, queue_verified="true") == _ALWAYS | _PROBE | _COMPAT


@pytest.mark.parametrize("lookup", ["", "false"])
def test_push_without_a_passing_queue_run_runs_the_full_matrix(lookup):
    wf = _workflow()
    selected = _select("push", queue_verified=lookup)
    expected = set(wf["jobs"]["ci-ok"]["needs"]) - {"e2e-smoke"}
    assert expected | _PROBE | _COMPAT <= selected


@pytest.mark.parametrize(
    "path",
    [
        "backend/alembic/versions/0088_dataset_kept_versions.py",
        "backend/app/modules/catalog/datasets/domain/models.py",
        "scripts/previous-release-compat.sh",
    ],
)
def test_schema_pr_runs_the_previous_release_check(path):
    """A migration or model change must run the previous release against it."""
    assert _COMPAT <= _select("pull_request", [path])


def test_previous_release_check_skips_unrelated_prs():
    assert not _select("pull_request", ["backend/app/api/main.py"]) & _COMPAT


def _queue_step() -> dict[str, Any]:
    steps = _workflow()["jobs"]["changes"]["steps"]
    return next(s for s in steps if s.get("id") == "queue")


def test_queue_lookup_failure_cannot_fail_detect_changes():
    step = _queue_step()
    assert step.get("continue-on-error") is True
    assert step.get("timeout-minutes")
    assert step.get("if") == "github.event_name == 'push'"
    perms = _workflow()["jobs"]["changes"]["permissions"]
    assert perms.get("actions") == "read"


def _run_lookup(tmp_path, gh_body: str) -> tuple[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\necho "$@" > "{tmp_path}/gh-args"\n{gh_body}\n')
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    output = tmp_path / "github-output"
    output.write_text("")
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "example/repo",
        "GITHUB_SHA": "a" * 40,
    }
    subprocess.run(
        # The flags GitHub's default bash shell runs a step with.
        [
            "bash",
            "--noprofile",
            "--norc",
            "-eo",
            "pipefail",
            "-c",
            _queue_step()["run"],
        ],
        env=env,
        check=True,
        capture_output=True,
    )
    args_file = tmp_path / "gh-args"
    return output.read_text(), args_file.read_text() if args_file.exists() else ""


def test_queue_lookup_asks_for_a_successful_merge_group_run_of_this_sha(tmp_path):
    output, args = _run_lookup(tmp_path, "echo 1")
    assert output.strip() == "verified=true"
    assert "actions/workflows/ci.yml/runs" in args
    for param in ("event=merge_group", "status=success", f"head_sha={'a' * 40}"):
        assert param in args


@pytest.mark.parametrize(
    "gh_body",
    ["echo 0", "exit 1", "echo 'HTTP 502'; exit 1", "echo null", "echo"],
    ids=["no-run", "api-error", "api-error-with-output", "null", "empty"],
)
def test_queue_lookup_leaves_the_full_matrix_on_when_it_finds_nothing(
    tmp_path, gh_body
):
    output, _ = _run_lookup(tmp_path, gh_body)
    assert output == ""


def test_docs_pr_still_checks_dependencies():
    assert _select("pull_request", ["docs/adr/example.md"]) == _PR


@pytest.mark.parametrize(
    ("outcome", "cancelled", "expected"),
    [
        ("success", False, True),
        ("failure", False, True),
        ("skipped", False, False),
        ("success", True, False),
        ("failure", True, False),
    ],
)
def test_nightly_builder_runs_after_an_attempt_unless_cancelled(
    outcome, cancelled, expected
):
    steps = _workflow()["jobs"]["e2e-test"]["steps"]
    default = next(s for s in steps if s.get("name") == "Run E2E tests")
    builder = next(
        s for s in steps if "playwright.builder-hardening.config.ts" in s.get("run", "")
    )
    assert steps.index(default) < steps.index(builder)
    condition = builder["if"].strip().removeprefix("${{").removesuffix("}}")
    ctx = {"steps": {default["id"]: outcome}, "cancelled": cancelled}
    assert _Expr(condition, ctx).evaluate() is expected


def test_audit_schedule_is_independent_of_ci():
    audit = yaml.safe_load(CI.with_name("dep-audit.yml").read_text())
    triggers = audit.get("on", audit.get(True))
    assert set(triggers) == {"workflow_call", "schedule"}
    assert triggers["schedule"]
    jobs = _workflow()["jobs"]
    assert jobs["dependency-audit"]["uses"] == "./.github/workflows/dep-audit.yml"
    assert "dependency-audit" in jobs["ci-ok"]["needs"]
    assert "dependency-audit" not in _select("schedule")
    for job in audit["jobs"].values():
        assert "if" not in job and not job.get("continue-on-error")


@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
@pytest.mark.parametrize(
    ("job", "result"),
    [
        ("backend-test", "skipped"),
        ("backend-test", "failure"),
        ("security-scan", "cancelled"),
        ("dependency-audit", "failure"),
        ("dependency-audit", "skipped"),
        ("license-check", "failure"),
        ("license-check", "skipped"),
        ("license-check", "success"),
    ],
)
def test_ci_ok_verdict(event, job, result):
    """Run the aggregate with a docs-only PR or a full merge group."""
    gate = _workflow()["jobs"]["ci-ok"]
    selected = _select(event, ["docs/adr/example.md"])
    needs = {
        name: {"result": "success" if name in selected else "skipped"}
        for name in gate["needs"]
    }
    assert job in needs
    needs[job]["result"] = result
    (step,) = gate["steps"]
    assert step["env"]["NEEDS_JSON"] == "${{ toJSON(needs) }}"
    verdict = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        env={**os.environ, "GITHUB_EVENT_NAME": event, "NEEDS_JSON": json.dumps(needs)},
        text=True,
        capture_output=True,
    )
    if result == "success" or (
        event == "pull_request" and job == "backend-test" and result == "skipped"
    ):
        assert verdict.returncode == 0, verdict
    else:
        assert verdict.returncode != 0, verdict
        assert job in verdict.stdout


@pytest.mark.parametrize("errors", [0, 1])
def test_shard_outcomes_include_setup_errors_and_intentional_skips(tmp_path, errors):
    jobs = _workflow()["jobs"]
    job = jobs["backend-test"]
    for integration in (job, jobs["cli-test"]):
        assert integration["env"]["GEOLENS_REQUIRE_TEST_DB"] == "1"
    step = next(s for s in job["steps"] if s.get("name") == "Report shard outcomes")
    assert step["if"] == "always()"
    assert step["env"]["SHARD"] == "${{ matrix.shard }}"
    (tmp_path / "junit-shard-3.xml").write_text(
        f'<testsuites><testsuite errors="{errors}" tests="5" skipped="1" failures="0"/></testsuites>'
    )
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        env={**os.environ, "SHARD": "3", "GITHUB_STEP_SUMMARY": str(summary)},
        text=True,
        capture_output=True,
    )
    assert (
        f"Shard 3: {4 - errors} passed, 1 skipped, 0 failed, {errors} errors"
        in summary.read_text()
    )
    assert bool(result.returncode) == bool(errors)


def test_test_infrastructure_changes_run_their_gates():
    assert _BACKEND <= _select("pull_request", ["scripts/ci_backend_timings.json"])
    for path in ["action.yml", "configure-stack.sh", "install-browsers.sh"]:
        selected = _select("pull_request", [f".github/actions/setup-browser/{path}"])
        assert _BACKEND | {"e2e-smoke"} <= selected


@pytest.mark.parametrize("target", ["browser", "stac-validate"])
def test_compose_test_stack_uses_fresh_masked_credentials(tmp_path, target):
    root = CI.parents[2]
    action_path = root / ".github" / "actions" / "setup-browser"
    if target == "browser":
        steps = yaml.safe_load((action_path / "action.yml").read_text())["runs"][
            "steps"
        ]
    else:
        steps = _workflow()["jobs"][target]["steps"]
    configure = next(s for s in steps if s.get("name") == "Configure the test stack")
    start = next(s for s in steps if s.get("name") == "Start services")
    assert steps.index(configure) < steps.index(start)
    assert configure["shell"] == "bash"

    keys_and_lengths = {
        "POSTGRES_PASSWORD": 32,
        "JWT_SECRET_KEY": 64,
        "GEOLENS_ADMIN_PASSWORD": 32,
    }
    (tmp_path / ".env.example").write_text(
        "GEOLENS_ADMIN_USERNAME=\n" + "".join(f"{key}=\n" for key in keys_and_lengths)
    )
    exported_path = tmp_path / "github env"
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_ENV": str(exported_path),
        "GITHUB_ACTION_PATH": str(action_path),
        "GITHUB_WORKSPACE": str(root),
    }
    previous = {}
    for _ in range(2):
        exported_path.write_text("")
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", configure["run"]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0
        stack = dict(
            line.split("=", 1) for line in (tmp_path / ".env").read_text().splitlines()
        )
        exported = dict(
            line.split("=", 1) for line in exported_path.read_text().splitlines()
        )
        assert stack["DATABASE_SSL_MODE"] == "disable"
        assert exported["GEOLENS_ADMIN_USERNAME"] == "admin"
        if exported["GEOLENS_ADMIN_PASSWORD"] != stack["GEOLENS_ADMIN_PASSWORD"]:
            pytest.fail("Compose and the client received different admin passwords")
        masks = set(result.stdout.splitlines())
        for key, length in keys_and_lengths.items():
            secret = stack[key]
            if not re.fullmatch(rf"[0-9a-f]{{{length}}}", secret):
                pytest.fail(f"Invalid generated value for {key}")
            if f"::add-mask::{secret}" not in masks:
                pytest.fail(f"Missing mask for {key}")
            if previous.get(key) == secret:
                pytest.fail(f"Reused generated value for {key}")
        previous = stack

    if target == "stac-validate":
        assert not any("setup-node" in s.get("uses", "") for s in steps)
        login = next(
            s for s in steps if s.get("name", "").startswith("Raise the global")
        )
        curl = tmp_path / "curl"
        curl.write_text(
            "#!/bin/bash\n"
            'if [[ "$*" == *"/api/auth/login"* ]]; then\n'
            '  [[ "$*" == *"username=$GEOLENS_ADMIN_USERNAME"* ]] || exit 42\n'
            '  [[ "$*" == *"password=$GEOLENS_ADMIN_PASSWORD"* ]] || exit 42\n'
            '  printf \'{"access_token":"%s"}\' "$GEOLENS_ADMIN_PASSWORD"\n'
            'elif [[ "$*" == *"/api/settings/"* ]]; then\n'
            '  [[ "$*" == *"Bearer $GEOLENS_ADMIN_PASSWORD"* ]] || exit 42\n'
            "else\n"
            "  exit 42\n"
            "fi\n"
        )
        curl.chmod(0o755)
        sleep = tmp_path / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)
        login_env = env | exported | {"PATH": f"{tmp_path}:{env['PATH']}"}
        result = subprocess.run(
            ["bash", "-eo", "pipefail", "-c", login["run"]],
            cwd=tmp_path,
            env=login_env,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0


def test_browser_start_failure_keeps_logs_and_teardown(tmp_path):
    action = "./.github/actions/setup-browser"
    jobs = _workflow()["jobs"]
    for name in ("e2e-smoke", "e2e-test", "accessibility"):
        checkout, setup, *suite, logs, cleanup = jobs[name]["steps"]
        assert checkout["uses"].startswith("actions/checkout@")
        assert setup == {"uses": action}
        assert logs["if"] == "failure()" and "docker compose logs" in logs["run"]
        assert cleanup["if"] == "always()" and "docker compose down" in cleanup["run"]
        assert any("upload-artifact" in s.get("uses", "") for s in suite)

    root = CI.parents[2]
    (tmp_path / ".env.example").write_bytes((root / ".env.example").read_bytes())
    docker = tmp_path / "docker"
    docker.write_text(
        '#!/bin/sh\necho "$*" >> calls\nif [ "$2" = up ]; then exit 42; fi\n'
    )
    docker.chmod(0o755)
    exported = tmp_path / "env"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_ENV": str(exported),
        "GITHUB_ACTION_PATH": str(root / action),
    }

    def run(step):
        return subprocess.run(
            ["bash", "-eo", "pipefail", "-c", step["run"]],
            cwd=tmp_path,
            env=env,
            capture_output=True,
        ).returncode

    steps = yaml.safe_load((root / action / "action.yml").read_text())["runs"]["steps"]
    for step in steps:
        code = run(step)
        if code:
            break
    assert code == 42
    assert run(logs) == run(cleanup) == 0
    assert (tmp_path / "calls").read_text().splitlines() == [
        "compose up -d --wait --wait-timeout 120",
        "compose logs --tail=200",
        "compose down",
    ]


def test_shard_weights_use_median_file_totals_across_runs(tmp_path):
    shard = runpy.run_path(str(CI.parents[2] / "scripts/ci_backend_shards.py"))
    reports = []
    for i, times in enumerate([(1, 3), (3, 4), (1000, 1)]):
        path = tmp_path / f"run-{i}.xml"
        cases = "".join(
            f'<testcase classname="tests.test_ci_job_selection" time="{t}"/>'
            for t in times
        )
        path.write_text(f"<testsuite>{cases}</testsuite>")
        reports.append(str(path))
    assert shard["collect_timings"](reports) == {"tests/test_ci_job_selection.py": 7.0}
