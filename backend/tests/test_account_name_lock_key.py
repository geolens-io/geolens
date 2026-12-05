"""An account-name lock key is the field's namespace followed by the value as
SQL lower() folds it on its own."""

from __future__ import annotations

import re

from app.modules.auth.account_names import lock_account_names


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params or {}))


async def test_the_value_is_lowered_before_its_namespace_is_added():
    recorder = _Recorder()

    await lock_account_names(recorder, username="ΑΣ12", email="ΑΣ@example.com")

    ((sql, params),) = recorder.calls
    assert sorted(params["claimed"]) == ["ΑΣ12", "ΑΣ@example.com"]
    assert not any(":" in space and "ΑΣ" in space for space in params["spaces"])
    assert re.search(r"\|\|\s*lower\(c\.value\)", sql)
