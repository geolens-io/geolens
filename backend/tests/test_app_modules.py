import ast
from pathlib import Path

import pytest

from tests import app_modules


def test_yields_first_module_before_parsing_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_modules, "APP_ROOT", tmp_path)
    (tmp_path / "broken.py").write_text("value =", encoding="utf-8")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "first.py").write_text("value = 1", encoding="utf-8")

    modules = app_modules.iter_app_modules()
    path, tree = next(modules)
    assert path == "a/first.py"
    assert ast.unparse(tree) == "value = 1"
    with pytest.raises(SyntaxError):
        next(modules)
