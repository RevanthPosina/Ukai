"""One-command reproduction: `python -m ukaidb.bench reproduce [--paid --max-usd N]`.

Verifies the raw datasets against their checksums, builds the database and ground truth if
missing, runs the free studies (replay, engine-replay, layout, branchbench --quick, overhead)
on the newest finished 10-attempt Claude run, and writes a fresh markdown report with every
command and its output. With --paid (and Anthropic credentials) it also runs the headline
A/B/D 3-seed benchmark; otherwise it prints that command. It never writes docs/results.md.
`--dry` prints the commands and writes the report skeleton without running anything.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ukaidb.bench import datasets

DOWNLOADS = [
    "NYC TLC yellow taxi 2024-01..03: https://d37ci6vzurychx.cloudfront.net/trip-data/"
    "yellow_tripdata_2024-0{1,2,3}.parquet  ->  <raw>/taxi/",
    "ClickBench hits (first partition): https://datasets.clickhouse.com/hits_compatible/"
    "athena_partitioned/hits_0.parquet  ->  <raw>/hits/hits_0.parquet",
]
PROTECTED = "results.md"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def expected_checksums(raw_dir: Path) -> dict[str, str]:
    """{path under raw dir: sha256}: from raw/SHA256SUMS if present, else the committed
    ground_truth.json fingerprint (data/ is gitignored, so a fresh clone has only the latter)."""
    if (raw_dir / "SHA256SUMS").exists():
        return datasets.data_fingerprint(raw_dir)
    return json.loads(datasets.GROUND_TRUTH_PATH.read_text())["data_sha256"]


def verify_raw(raw_dir: Path) -> tuple[bool, list[str]]:
    """(ok, problem lines). Missing or mismatching files are problems."""
    problems = []
    for rel, want in expected_checksums(raw_dir).items():
        p = raw_dir / rel
        if not p.exists():
            problems.append(f"missing: {p}")
        elif _sha256(p) != want:
            problems.append(f"checksum mismatch: {p}")
    return not problems, problems


def newest_finished_run(runs_dir: Path) -> Path | None:
    """Newest real (non-simulated) 10-attempt run that has condition A logs and a report."""
    best: tuple[float, Path] | None = None
    for meta_path in runs_dir.glob("*/meta.json"):
        try:
            m = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        d = meta_path.parent
        if m.get("attempts") != 10 or m.get("simulated") or not (d / "report.json").exists():
            continue
        if not any(d.glob("A/seed*/query_log.jsonl")):
            continue
        if best is None or m.get("created", 0.0) > best[0]:
            best = (m.get("created", 0.0), d)
    return best[1] if best else None


def _display(argv: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in ["uv", "run", "python", *argv])


def _run(argv: list[str]) -> tuple[int, str]:
    p = subprocess.run(
        [sys.executable, *argv], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    return p.returncode, (
        p.stdout + (("\n[stderr]\n" + p.stderr) if p.stderr.strip() else "")
    ).strip()


def headline_commands(db: str, runs_dir: str, max_usd: float) -> list[list[str]]:
    """The headline A,B,D 3-seed run; splits cannot be combined, so one command per split.
    The cap is shared evenly."""
    return [
        [
            "-m",
            "ukaidb.bench",
            "run",
            "--agent",
            "claude",
            "--model",
            "claude-haiku-5-5",
            "--condition",
            "A,B,D",
            "--seeds",
            "3",
            "--attempts",
            "10",
            "--split",
            split,
            "--workers",
            "4",
            "--db",
            db,
            "--out",
            runs_dir,
            "--max-usd",
            f"{max_usd / 2:g}",
        ]
        for split in ("open", "heldout")
    ]


def reproduce(
    *,
    out: Path,
    paid: bool = False,
    max_usd: float = 2.5,
    dry: bool = False,
    db: str = "data/real.duckdb",
    raw_dir: str = "data/raw",
    runs_dir: str = "data/runs",
    log=print,
) -> int:
    """Run the reproduction and write the report to `out`. Returns a process exit code."""
    if Path(out).name == PROTECTED:
        raise SystemExit(f"refusing to write {out}: {PROTECTED} is hand-curated")
    started = time.strftime("%Y-%m-%d %H:%M:%S")
    sections: list[str] = []
    rc = 0
    raw = Path(raw_dir)

    def section(title: str, argv: list[str] | None, body: str, note: str = "") -> None:
        s = f"## {title}\n\n"
        if note:
            s += note + "\n\n"
        if argv is not None:
            s += f"Command: `{_display(argv)}`\n\n"
        if body:
            s += "```\n" + body + "\n```\n"
        sections.append(s)
        log(f"== {title}" + (f"\n   {_display(argv)}" if argv else ""))

    # 1. raw data
    ok, problems = verify_raw(raw)
    if ok:
        section("Dataset checksums", None, f"all raw files in {raw} match their sha256")
    else:
        body = "\n".join(problems) + "\n\nDownload the files, then re-run:\n" + "\n".join(DOWNLOADS)
        section("Dataset checksums", None, body, "Raw data is not ready.")
        log(body)
        if not dry:
            _write(out, started, dry, paid, sections)
            return 2

    # 2. database and ground truth
    build = ["-m", "ukaidb.bench.datasets"]
    if Path(db).exists():
        section("Database", None, f"{db} exists; not rebuilt")
    elif dry:
        section("Database", build, "", f"{db} is missing; would build it (dry run: not executed)")
    else:
        t0 = time.perf_counter()
        counts = datasets.prepare(db, raw)
        body = f"prepared {counts} in {time.perf_counter() - t0:.1f}s"
        if not datasets.GROUND_TRUTH_PATH.exists():
            datasets.generate_ground_truth(db)
            body += f"\nwrote {datasets.GROUND_TRUTH_PATH}"
        section("Database", build, body)

    # 3. free studies
    run = newest_finished_run(Path(runs_dir))
    if run is None:
        run_arg = f"{runs_dir}/<newest finished 10-attempt run>"
        note = f"No finished real 10-attempt run with condition A logs under {runs_dir}."
        if not dry:
            section("Free studies", None, "", note + " Run the paid benchmark first (see below).")
        else:
            log(note)
    else:
        run_arg = str(run)
    tmp = Path(tempfile.mkdtemp(prefix="ukai-reproduce-"))
    studies = [
        ("Replay (derivation rules, offline)", ["-m", "ukaidb.bench", "replay", "--run", run_arg]),
        (
            "Engine replay (derive off vs on, offline)",
            ["-m", "ukaidb.bench", "engine-replay", "--run", run_arg, "--db", db],
        ),
        (
            "Layout (sorted vs unsorted)",
            ["-m", "ukaidb.bench.legacy.layout", "--runs", run_arg, "--db", db],
        ),
        (
            "BranchBench (quick) into a temp root",
            [
                "-m",
                "ukaidb.bench.legacy.branchbench",
                "--quick",
                "--root",
                str(tmp / "lake"),
                "--source",
                db,
            ],
        ),
        (
            "Overhead versus plain DuckDB",
            ["-m", "ukaidb.bench.legacy.overhead", "--runs", run_arg, "--db", db],
        ),
    ]
    try:
        for title, argv in studies:
            if dry:
                section(title, argv, "", "Dry run: not executed.")
            elif run is None:
                continue
            else:
                code, text = _run(argv)
                rc = rc or code
                section(title, argv, text, "" if code == 0 else f"FAILED with exit code {code}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 4. paid headline
    cmds = headline_commands(db, runs_dir, max_usd)
    from ukaidb.bench.__main__ import _anthropic_credentials

    if paid and not dry and _anthropic_credentials():
        for argv in cmds:
            code, text = _run(argv)
            rc = rc or code
            section("Headline (paid): A,B,D x 3 seeds", argv, text)
    else:
        why = "dry run" if dry else "--paid not given" if not paid else "no Anthropic credentials"
        printed = "\n".join(_display(a) for a in cmds)
        section(
            "Headline (paid): A,B,D x 3 seeds",
            None,
            printed,
            f"Not run ({why}). About $2 of Claude Haiku calls; splits open and heldout run "
            "as two commands that share --max-usd. Run these yourself:",
        )
    _write(out, started, dry, paid, sections)
    log(f"wrote {out}")
    return rc


def _write(out: Path, started: str, dry: bool, paid: bool, sections: list[str]) -> None:
    head = (
        "# Reproduction report\n\n"
        f"Generated {started}. Mode: {'dry (commands only)' if dry else 'live'}"
        f"{', paid enabled' if paid else ''}. All numbers below are measured by the commands "
        "shown; this file never replaces docs/results.md.\n\n"
    )
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(head + "\n".join(sections), encoding="utf-8")
