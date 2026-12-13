"""reproduce in dry mode: prints and records commands, runs nothing, never touches results.md."""

from __future__ import annotations

import pytest

from ukaidb.bench.__main__ import main
from ukaidb.bench.reproduce import headline_commands, reproduce


def test_dry_run_writes_commands_only(tmp_path):
    out = tmp_path / "reproduced.md"
    lines: list[str] = []
    rc = reproduce(
        out=out,
        dry=True,
        db=str(tmp_path / "x.duckdb"),
        raw_dir=str(tmp_path / "raw"),
        runs_dir=str(tmp_path / "runs"),
        log=lines.append,
    )
    assert rc == 0
    text = out.read_text()
    for needle in (
        "Dataset checksums",
        "Download the files",
        "ukaidb.bench.datasets",
        "engine-replay",
        "ukaidb.bench.legacy.layout",
        "ukaidb.bench.legacy.branchbench",
        "--quick",
        "ukaidb.bench.legacy.overhead",
        "--condition A,B,D",
        "Dry run: not executed",
    ):
        assert needle in text, needle
    assert not (tmp_path / "x.duckdb").exists()  # nothing was built


def test_cli_dry(tmp_path):
    out = tmp_path / "r.md"
    rc = main(
        [
            "reproduce",
            "--dry",
            "--out",
            str(out),
            "--db",
            str(tmp_path / "d.duckdb"),
            "--raw-dir",
            str(tmp_path / "raw"),
            "--runs-dir",
            str(tmp_path / "runs"),
        ]
    )
    assert rc == 0 and out.exists()


def test_refuses_to_overwrite_results_md(tmp_path):
    with pytest.raises(SystemExit):
        reproduce(out=tmp_path / "results.md", dry=True, raw_dir=str(tmp_path))


def test_headline_commands_split_the_cap():
    cmds = headline_commands("db", "runs", 2.5)
    assert [c[c.index("--split") + 1] for c in cmds] == ["open", "heldout"]
    assert all(c[c.index("--max-usd") + 1] == "1.25" for c in cmds)
