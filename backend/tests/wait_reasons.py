"""Gate: every timer wait in test code states why it waits.

A wall-clock wait in a test is a flake risk and a place a hang hides, so each
one carries ``# test-wait: <reason>`` (Python) or ``// test-wait: <reason>``
(TypeScript) on its own line or the line directly above. The reason has to
be non-blank.

Covered: ``sleep(...)`` called through ``time``, ``asyncio``, ``anyio`` or
``trio`` under any import name, including ``from ... import sleep [as x]`` and
``from ... import *``, with an argument other than a literal 0 (a zero is a
yield, not a timer) in backend/cli/mcp tests, and ``waitForTimeout(...)`` / ``setTimeout(...)`` in
``e2e/``. ``test.setTimeout`` and other method-style ``.setTimeout`` calls set
a test's budget and are not waits. Sleeps inside a string handed to a
subprocess are not calls in this file and are not seen.

Stdlib only; the pre-commit hook runs ``main()`` directly.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

PY_TEST_DIRS = ("backend/tests", "cli/tests", "mcp/tests")
TS_TEST_DIRS = ("e2e",)
SKIP_PARTS = {
    "node_modules",
    ".venv",
    "__pycache__",
    "test-results",
    "playwright-report",
}

SLEEP_MODULES = {"time", "asyncio", "anyio", "trio"}
REASON_RE = re.compile(r"\btest-wait:(.*)$")
TS_WAIT_RE = re.compile(
    r"(?<![\w.])(?:setTimeout|waitForTimeout)\s*\(|\.waitForTimeout\s*\("
)

# A floor so a path change that empties the scan fails instead of passing.
MIN_PY_FILES = 100
MIN_TS_FILES = 20


def _iter_files(dirs: tuple[str, ...], suffixes: tuple[str, ...], root: Path):
    for rel in dirs:
        base = root / rel
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if path.suffix in suffixes and not SKIP_PARTS & set(path.parts):
                yield path


def _reason_ok(comment_text: str) -> bool:
    match = REASON_RE.search(comment_text)
    return bool(match and match.group(1).strip())


def _sleep_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Names this file binds to a sleep module and to a bare sleep function."""
    modules: set[str] = set()
    functions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in SLEEP_MODULES:
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module in SLEEP_MODULES:
            for alias in node.names:
                if alias.name in ("sleep", "*"):
                    functions.add(alias.asname or "sleep")
    return modules, functions


def _is_nonzero_sleep(call: ast.Call, modules: set[str], functions: set[str]) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr == "sleep":
        if not (isinstance(func.value, ast.Name) and func.value.id in modules):
            return False
    elif not (isinstance(func, ast.Name) and func.id in functions):
        return False
    if len(call.args) != 1 or call.keywords:
        return True
    arg = call.args[0]
    return not (isinstance(arg, ast.Constant) and arg.value == 0)


def _py_comments(source: str) -> dict[int, str]:
    comments: dict[int, str] = {}
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            comments[tok.start[0]] = tok.string
    return comments


def check_python(path: Path, root: Path = REPO_ROOT) -> list[str]:
    rel = path.relative_to(root)
    source = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source)
        comments = _py_comments(source)
    except (SyntaxError, tokenize.TokenError) as exc:
        return [f"{rel}: cannot be parsed ({exc}); its waits were not checked"]
    modules, functions = _sleep_names(tree)
    problems = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call) and _is_nonzero_sleep(node, modules, functions)
        ):
            continue
        end = node.end_lineno or node.lineno
        lines = range(node.lineno - 1, end + 1)
        if not any(_reason_ok(comments.get(n, "")) for n in lines):
            problems.append(
                f"{rel}:{node.lineno}: timer wait without "
                f"a '# test-wait: <reason>' comment"
            )
    return problems


def _split_ts_line(line: str) -> tuple[str, str]:
    """Split a line into its code, string contents blanked, and its ``//`` comment.

    A line scanner, not a parser: it tracks quotes and a leading ``/* ... */``
    on one line, and does not follow template literals or regexes across lines.
    """
    code: list[str] = []
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == "\\":
                code.append("  ")
                i += 2
                continue
            if ch == quote:
                quote = ""
                code.append(ch)
            else:
                code.append(" ")
        elif ch in "\"'`":
            quote = ch
            code.append(ch)
        elif line.startswith("//", i):
            return "".join(code), line[i + 2 :]
        elif line.startswith("/*", i):
            end = line.find("*/", i + 2)
            if end < 0:
                return "".join(code), line[i + 2 :]
            code.append(" " * (end + 2 - i))
            i = end + 2
            continue
        else:
            code.append(ch)
        i += 1
    return "".join(code), ""


def check_typescript(path: Path, root: Path = REPO_ROOT) -> list[str]:
    split = [
        _split_ts_line(line) for line in path.read_text(encoding="utf-8").splitlines()
    ]
    problems = []
    for index, (code, comment) in enumerate(split):
        if not TS_WAIT_RE.search(code):
            continue
        above = split[index - 1][1] if index else ""
        if not (_reason_ok(comment) or _reason_ok(above)):
            problems.append(
                f"{path.relative_to(root)}:{index + 1}: timer wait without "
                f"a '// test-wait: <reason>' comment"
            )
    return problems


def check(root: Path = REPO_ROOT, *, floors: bool = True) -> list[str]:
    problems: list[str] = []
    py_files = list(_iter_files(PY_TEST_DIRS, (".py",), root))
    ts_files = list(_iter_files(TS_TEST_DIRS, (".ts", ".mjs", ".js"), root))
    for path in py_files:
        problems.extend(check_python(path, root))
    for path in ts_files:
        problems.extend(check_typescript(path, root))
    if floors and (len(py_files) < MIN_PY_FILES or len(ts_files) < MIN_TS_FILES):
        problems.append(
            f"wait-reason scan reached only {len(py_files)} Python and "
            f"{len(ts_files)} TypeScript files; the test directories moved"
        )
    return problems


def main() -> int:
    problems = check()
    if problems:
        print("\n".join(problems))
        print(
            "\nAdd '# test-wait: <why this wait exists>' (Python) or "
            "'// test-wait: <why>' (e2e) on the wait's line or the line above."
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
