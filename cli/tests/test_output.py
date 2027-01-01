"""Output formatter — JSON vs human; NO_COLOR honored; quiet/verbose toggles."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from geolens_cli import _sdk_helpers, arcgis_inventory, arcgis_oauth, arcgis_report
from geolens_cli.manifest_apply import render_apply_summary
from geolens_cli.output import Formatter, escape_controls
from geolens_cli.refresh import render_dataset_status, render_job_status
from rich.table import Table


class TestFormatter:
    def test_json_success_emits_json(self, capsys) -> None:
        fmt = Formatter(json_mode=True)
        fmt.success("done")
        out = capsys.readouterr().out.strip()
        payload = json.loads(out)
        assert payload == {"ok": True, "message": "done"}

    def test_json_error_emits_json_to_stderr(self, capsys) -> None:
        fmt = Formatter(json_mode=True)
        fmt.error("boom")
        err = capsys.readouterr().err.strip()
        payload = json.loads(err)
        assert payload == {"ok": False, "error": "boom"}

    def test_quiet_suppresses_success(self, capsys) -> None:
        fmt = Formatter(json_mode=False, quiet=True)
        fmt.success("done")
        assert capsys.readouterr().out == ""

    def test_quiet_does_not_suppress_error(self, capsys) -> None:
        fmt = Formatter(json_mode=False, quiet=True)
        fmt.error("boom")
        assert "boom" in capsys.readouterr().err

    def test_verbose_emits_debug(self, capsys) -> None:
        fmt = Formatter(json_mode=False, verbose=True)
        fmt.debug("hint")
        assert "hint" in capsys.readouterr().err

    def test_no_verbose_silences_debug(self, capsys) -> None:
        fmt = Formatter(json_mode=False, verbose=False)
        fmt.debug("hint")
        assert "hint" not in capsys.readouterr().err

    def test_no_color_env_var_disables_ansi(self, monkeypatch, capsys) -> None:
        monkeypatch.setenv("NO_COLOR", "1")
        fmt = Formatter(json_mode=False)
        fmt.error("boom")
        err = capsys.readouterr().err
        assert "\x1b[" not in err  # no ANSI escape sequences

    def test_mask_applies_to_every_string_of_a_json_payload(self, capsys) -> None:
        fmt = Formatter(json_mode=True, mask=lambda text: text.replace("s3cr3t", "*"))
        fmt.json(
            {"a s3cr3t": ["x s3cr3t"], "a *": 1, "path": Path("/tmp/s3cr3t"), "n": 2}
        )
        assert json.loads(capsys.readouterr().out) == {
            "a *": ["x *"],
            "a *#": 1,
            "path": "/tmp/*",
            "n": 2,
        }


HOSTILE = "Lots\x1b[2J\x9b2J\x07\x7f"
ESCAPED = r"Lots\x1b[2J\x9b2J\x07\x7f"
NON_ASCII = "Café 地块 🗺️ 👩\u200d💻 ñ"


def _table(fmt: Formatter, title: str) -> None:
    table = Table(title=title)
    table.add_column("TITLE")
    table.add_row(title)
    fmt.console_stdout.print(table)


def _dataset_status(fmt: Formatter, title: str) -> None:
    render_dataset_status(fmt.console_stdout, {"dataset_id": "d", "title": title})


def _job_status(fmt: Formatter, title: str) -> None:
    render_job_status(fmt.console_stdout, {"job_id": "j", "error_message": title})


def _apply_summary(fmt: Formatter, title: str) -> None:
    response = {
        "results": [{"dataset_key": "k", "action": "error", "message": title}],
        "maps": [{"map_key": title, "action": "create"}],
    }
    render_apply_summary(fmt.console_stdout, Path("m.yaml"), response)


def _inventory(monkeypatch, title: str) -> None:
    monkeypatch.setattr(arcgis_report, "render_markdown", lambda report: title)
    opts = SimpleNamespace(output_dir=None, json_mode=False)
    arcgis_inventory._emit(Formatter(), opts, {})


class TestControlCharacters:
    @pytest.fixture(autouse=True)
    def _wide_terminal(self, monkeypatch) -> None:
        monkeypatch.setenv("COLUMNS", "200")

    @pytest.mark.parametrize("text, shown", [(HOSTILE, ESCAPED), (NON_ASCII,) * 2])
    @pytest.mark.parametrize("write", ["success", "error", "warn", "info", "debug"])
    def test_messages_show_them_as_escapes(self, capsys, write, text, shown) -> None:
        getattr(Formatter(verbose=True), write)(text)
        captured = capsys.readouterr()
        out = captured.out + captured.err
        assert shown in out
        assert out == escape_controls(out)

    @pytest.mark.parametrize("text, shown", [(HOSTILE, ESCAPED), (NON_ASCII,) * 2])
    @pytest.mark.parametrize(
        "write", [_table, _dataset_status, _job_status, _apply_summary]
    )
    def test_tables_show_them_as_escapes(self, capsys, write, text, shown) -> None:
        write(Formatter(), text)
        out = capsys.readouterr().out
        assert shown in out
        assert out == escape_controls(out)

    @pytest.mark.parametrize("text, shown", [(HOSTILE, ESCAPED), (NON_ASCII,) * 2])
    def test_direct_writes_show_them_as_escapes(
        self, capsys, monkeypatch, text, shown
    ) -> None:
        _inventory(monkeypatch, text)
        arcgis_oauth._notify(text)
        _sdk_helpers._report_error(text)
        captured = capsys.readouterr()
        assert captured.out == shown
        assert captured.err == f"{shown}\n{shown}\n"

    @pytest.mark.parametrize(
        "title", ["[link=https://h.example]Parcels[/link]", "Parcels [/b]"]
    )
    def test_dataset_status_shows_markup_in_a_title_as_text(
        self, capsys, title
    ) -> None:
        _dataset_status(Formatter(), title)
        assert title in capsys.readouterr().out

    def test_characters_that_reorder_text_show_as_escapes(self, capsys) -> None:
        codes = [*range(0x2028, 0x202F), *range(0x2066, 0x206A)]
        Formatter().success("a" + "".join(map(chr, codes)) + "gnp.exe")
        shown = "".join(f"\\u{code:04x}" for code in codes)
        assert capsys.readouterr().out == f"a{shown}gnp.exe\n"

    def test_newlines_and_tabs_stay(self) -> None:
        assert escape_controls("a\n\tb\r") == "a\n\tb\\x0d"

    def test_json_is_unchanged(self, capsys) -> None:
        fmt = Formatter(json_mode=True)
        text = HOSTILE + NON_ASCII
        fmt.json({text: [text]})
        fmt.success(text)
        fmt.error(text)
        captured = capsys.readouterr()
        assert captured.out == (
            json.dumps({text: [text]})
            + "\n"
            + json.dumps({"ok": True, "message": text})
            + "\n"
        )
        assert captured.err == json.dumps({"ok": False, "error": text}) + "\n"
