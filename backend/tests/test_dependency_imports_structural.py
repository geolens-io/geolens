"""Every runtime dependency of the backend, CLI and MCP server is imported by
its package, or its line in pyproject.toml says why it stays."""

import ast
import re
import tomllib

import pytest

from tests.repo_paths import repo_root

ROOT = repo_root(__file__)
SOURCES = {
    "backend": ("app", "alembic", "scripts"),
    "cli": ("geolens_cli",),
    "mcp": ("geolens_mcp",),
}
# Distributions whose import name isn't their name with "_" for "-".
IMPORT_NAMES = {
    "azure-storage-blob": "azure",
    "pillow": "PIL",
    "pyjwt": "jwt",
    "python-slugify": "slugify",
    "pyyaml": "yaml",
}


def _distribution(requirement: str) -> str:
    name = re.split(r"[\s\[<>=!~;@]", requirement, maxsplit=1)[0]
    return re.sub(r"[-_.]+", "-", name).lower()


def _imported(project: str) -> set[str]:
    names = set()
    for source in SOURCES[project]:
        for path in (ROOT / project / source).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(), str(path))):
                if isinstance(node, ast.Import):
                    names.update(alias.name.split(".")[0] for alias in node.names)
                elif (
                    isinstance(node, ast.ImportFrom) and node.module and not node.level
                ):
                    names.add(node.module.split(".")[0])
    return names


def _explained(lines: list[str], requirement: str) -> bool:
    quoted = f'"{requirement}"'
    for i, line in enumerate(lines):
        if line.strip().startswith(quoted):
            trailing = line.split(quoted, 1)[1]
            return "#" in trailing or (i > 0 and lines[i - 1].strip().startswith("#"))
    raise AssertionError(f"{requirement} not found as written")


@pytest.mark.parametrize("project", sorted(SOURCES))
def test_each_runtime_dependency_is_imported_or_explained(project):
    needed = [ROOT / project / "pyproject.toml"]
    needed += [ROOT / project / source for source in SOURCES[project]]
    if not all(path.exists() for path in needed):
        # The api container mounts only part of mcp/; CI runs this on the host.
        pytest.skip(f"{project} is not fully present in this checkout")
    text = needed[0].read_text()
    lines = text.splitlines()
    imported = _imported(project)
    unexplained = [
        requirement
        for requirement in tomllib.loads(text)["project"]["dependencies"]
        if IMPORT_NAMES.get(name := _distribution(requirement), name.replace("-", "_"))
        not in imported
        and not _explained(lines, requirement)
    ]
    assert not unexplained, (
        f"{project}/pyproject.toml: nothing in {', '.join(SOURCES[project])} "
        f"imports {unexplained}. Remove them, or say why they stay in a comment "
        "on or above the line."
    )
