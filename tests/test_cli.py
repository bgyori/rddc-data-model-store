"""Tests of the commands that load into Cirro Sheets."""

import json

from click.testing import CliRunner

from rddc_dms.cli import main

HP = "hp/2026-09-01/1"


def test_load_release_and_unload(releases, sheets, monkeypatch):
    monkeypatch.setenv("DMS_STORE", str(releases.root))
    monkeypatch.setattr("rddc_dms.cli.open_sheets", lambda: sheets)

    def run(*args):
        result = CliRunner().invoke(main, args)
        return result.exit_code, result.output

    assert run("build", "hp", "2026-09-01") == (0, f"Built {HP}\n")
    assert run("load", HP)[0] == 1
    assert run("init-db") == (0, "Created the sheets of dms\n")
    assert run("load", HP) == (0, f"Loaded {HP}\n")
    assert run("load", HP)[0] == 1
    assert run("release", "create", "test-1", HP) == (0, "Created test-1\n")
    code, output = run("release", "list")
    assert [(r["name"], r["members"]) for r in json.loads(output)] == [
        ("test-1", [{"prefix": "hp", "snapshot": HP}])]
    assert run("unload", HP) == (
        1, f"Error: {HP} is in release set test-1\n")
    assert run("release", "delete", "test-1") == (0, "Deleted test-1\n")
    assert run("unload", HP) == (0, f"Unloaded {HP}\n")
    assert run("unload", HP) == (1, f"Error: {HP} is not loaded\n")


def test_commands_need_a_cirro_project(monkeypatch):
    monkeypatch.delenv("DMS_CIRRO_PROJECT", raising=False)
    result = CliRunner().invoke(main, ["release", "list"])
    assert (result.exit_code, result.output) == (
        1, "Error: DMS_CIRRO_PROJECT is not set\n")
