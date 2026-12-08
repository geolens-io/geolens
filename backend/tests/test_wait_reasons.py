"""The wait-reason gate over the real test tree, and the detector's behaviour."""

from pathlib import Path

import pytest
import yaml

from tests import wait_reasons as wr

REPO_ROOT = Path(__file__).resolve().parents[2]
HOOK_ENTRY = "backend/tests/wait_reasons.py"


def _py(tmp_path: Path, source: str) -> list[str]:
    path = tmp_path / "probe_test.py"
    path.write_text("import asyncio, anyio, time\n" + source)
    return wr.check_python(path, tmp_path)


def _ts(tmp_path: Path, source: str) -> list[str]:
    path = tmp_path / "probe.spec.ts"
    path.write_text(source)
    return wr.check_typescript(path, tmp_path)


# The API container mounts only backend/tests, so REPO_ROOT is not a checkout
# there; the pre-commit hook covers the tree in CI.
needs_checkout = pytest.mark.skipif(
    not (REPO_ROOT / ".pre-commit-config.yaml").exists(),
    reason="needs a full repository checkout, not the API container's /app/tests",
)


class TestTree:
    @needs_checkout
    def test_every_timer_wait_states_its_reason(self):
        problems = wr.check()
        assert not problems, "\n".join(problems)

    def test_an_emptied_scan_fails_instead_of_passing(self, tmp_path):
        assert wr.check(tmp_path), "no test files must trip the floor"

    @needs_checkout
    def test_the_precommit_hook_runs_the_detector(self):
        config = yaml.safe_load((REPO_ROOT / ".pre-commit-config.yaml").read_text())
        entries = [
            hook["entry"]
            for repo in config["repos"]
            if repo["repo"] == "local"
            for hook in repo["hooks"]
        ]
        assert any(HOOK_ENTRY in entry for entry in entries)


class TestPython:
    def test_a_bare_sleep_is_named_by_file_and_line(self, tmp_path):
        problems = _py(tmp_path, "import time\n\n\ndef test_x():\n    time.sleep(1)\n")
        assert len(problems) == 1
        assert problems[0].startswith("probe_test.py:6:")

    @pytest.mark.parametrize(
        "call",
        ["asyncio.sleep(0.1)", "anyio.sleep(delay)", "time.sleep(2)"],
    )
    def test_each_timer_form_is_caught(self, tmp_path, call):
        assert _py(tmp_path, f"def test_x():\n    {call}\n")

    @pytest.mark.parametrize(
        ("imports", "call"),
        [
            ("import asyncio as aio", "aio.sleep(1)"),
            ("import time as _time", "_time.sleep(1)"),
            ("from time import sleep as nap", "nap(1)"),
            ("from asyncio import sleep", "sleep(1)"),
            ("from time import *", "sleep(1)"),
        ],
    )
    def test_an_aliased_import_is_still_a_timer(self, tmp_path, imports, call):
        assert _py(tmp_path, f"{imports}\n\n\ndef test_x():\n    {call}\n")

    def test_an_alias_inside_a_function_is_resolved(self, tmp_path):
        source = "def test_x():\n    import asyncio as aio\n\n    aio.sleep(1)\n"
        assert _py(tmp_path, source)

    def test_a_same_named_local_function_is_not_a_timer(self, tmp_path):
        assert not _py(tmp_path, "def sleep(n):\n    pass\n\n\nsleep(1)\n")

    def test_a_file_that_cannot_be_parsed_fails_by_name(self, tmp_path):
        problems = _py(tmp_path, "def test_x(:\n")
        assert len(problems) == 1 and problems[0].startswith("probe_test.py:")

    @pytest.mark.parametrize("call", ["asyncio.sleep(0)", "time.sleep(0)"])
    def test_a_zero_sleep_is_a_yield(self, tmp_path, call):
        assert not _py(tmp_path, f"def test_x():\n    {call}\n")

    def test_a_reason_on_the_line_above_passes(self, tmp_path):
        source = (
            "def test_x():\n    # test-wait: lets the worker poll\n    time.sleep(1)\n"
        )
        assert not _py(tmp_path, source)

    def test_a_reason_on_the_same_line_passes(self, tmp_path):
        source = "def test_x():\n    time.sleep(1)  # test-wait: lets the worker poll\n"
        assert not _py(tmp_path, source)

    def test_an_empty_reason_fails(self, tmp_path):
        source = "def test_x():\n    # test-wait:   \n    time.sleep(1)\n"
        assert _py(tmp_path, source)

    def test_a_reason_two_lines_up_does_not_count(self, tmp_path):
        source = "def test_x():\n    # test-wait: why\n    x = 1\n    time.sleep(1)\n"
        assert _py(tmp_path, source)

    def test_a_reason_inside_a_string_does_not_count(self, tmp_path):
        source = 'def test_x():\n    s = "# test-wait: why"\n    time.sleep(1)\n'
        assert _py(tmp_path, source)

    def test_other_objects_sleep_methods_are_not_timers(self, tmp_path):
        assert not _py(tmp_path, "def test_x():\n    fake.sleep(5)\n")


class TestTypeScript:
    @pytest.mark.parametrize(
        "line",
        [
            "await page.waitForTimeout(500);",
            "await new Promise((r) => setTimeout(r, 1000));",
        ],
    )
    def test_each_timer_form_is_caught(self, tmp_path, line):
        problems = _ts(tmp_path, f"test('x', async () => {{\n  {line}\n}});\n")
        assert len(problems) == 1 and problems[0].startswith("probe.spec.ts:2:")

    def test_test_budget_calls_are_not_waits(self, tmp_path):
        assert not _ts(
            tmp_path, "test.setTimeout(120_000);\ntestInfo?.setTimeout(5);\n"
        )

    def test_a_reason_above_or_beside_passes(self, tmp_path):
        above = "// test-wait: eases\nawait page.waitForTimeout(500);\n"
        beside = "await page.waitForTimeout(500); // test-wait: eases\n"
        assert not _ts(tmp_path, above) and not _ts(tmp_path, beside)

    def test_an_empty_reason_fails(self, tmp_path):
        assert _ts(tmp_path, "// test-wait:\nawait page.waitForTimeout(500);\n")

    def test_a_url_before_the_wait_does_not_hide_it(self, tmp_path):
        line = "await fetch('http://x'); await page.waitForTimeout(500);"
        assert _ts(tmp_path, line + "\n")

    def test_a_wait_named_inside_a_string_is_not_a_wait(self, tmp_path):
        assert not _ts(tmp_path, "const s = 'waitForTimeout(5)';\n")

    def test_a_reason_inside_a_string_does_not_count(self, tmp_path):
        source = "const s = '// test-wait: why';\nawait page.waitForTimeout(500);\n"
        assert _ts(tmp_path, source)

    def test_a_reason_after_a_url_on_the_same_line_counts(self, tmp_path):
        line = "await page.goto('http://x'); await page.waitForTimeout(5); // test-wait: why\n"
        assert not _ts(tmp_path, line)

    def test_whitespace_before_the_parenthesis_is_still_a_wait(self, tmp_path):
        assert _ts(tmp_path, "await page.waitForTimeout (500);\n")
        assert _ts(tmp_path, "await new Promise((r) => setTimeout  (r, 5));\n")

    def test_a_spaced_test_budget_call_is_still_not_a_wait(self, tmp_path):
        assert not _ts(tmp_path, "test.setTimeout (120_000);\n")
