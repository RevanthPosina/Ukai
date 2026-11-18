import json
import subprocess
import sys


def ukai(*args, cwd):
    p = subprocess.run(
        [sys.executable, "-m", "ukaidb.server.cli", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return p


def test_cli_init_run_cache_log(tmp_path):
    db, state = str(tmp_path / "u.duckdb"), str(tmp_path / "st")
    common = ["--db", db, "--state", state]
    p = ukai("init", "--synthetic", "2000", *common, cwd=tmp_path)
    assert p.returncode == 0, p.stderr
    q = "SELECT city, count(*) AS n FROM trips GROUP BY city ORDER BY city"
    r1 = json.loads(ukai("run", q, "--json", "--agent", "cli", *common, cwd=tmp_path).stdout)
    assert r1["outcome"] == "executed"
    assert sum(row["n"] for row in r1["rows"]) == 2000
    assert {"query_id", "snapshot_ids", "fp_exact", "est_scan_rows"} <= r1[
        "provenance"
    ].keys() | r1.keys()
    # second process: cache rebuilt from the log
    r2 = json.loads(ukai("run", q, "--json", *common, cwd=tmp_path).stdout)
    assert r2["outcome"] == "cache_hit" and r2["rows"] == r1["rows"]


def test_cli_budget_error_is_structured(tmp_path):
    db, state = str(tmp_path / "u.duckdb"), str(tmp_path / "st")
    common = ["--db", db, "--state", state]
    ukai("init", "--synthetic", "2000", *common, cwd=tmp_path)
    p = ukai("run", "SELECT * FROM trips", "--json", "--max-scan-rows", "10", *common, cwd=tmp_path)
    assert p.returncode == 2
    err = json.loads(p.stdout)["error"]
    assert err["code"] == "budget_scan_rows" and err["retryable"] is True


def test_cli_explain_and_log(tmp_path):
    db, state = str(tmp_path / "u.duckdb"), str(tmp_path / "st")
    common = ["--db", db, "--state", state]
    ukai("init", "--synthetic", "500", *common, cwd=tmp_path)
    est = json.loads(ukai("explain", "SELECT sum(fare) FROM trips", *common, cwd=tmp_path).stdout)
    assert est["est_scan_rows"] == 500
    ukai("run", "SELECT 1 AS x", *common, cwd=tmp_path)
    log = ukai("log", "--json", "--tail", "5", *common, cwd=tmp_path)
    rows = [json.loads(line) for line in log.stdout.splitlines() if line.strip()]
    assert rows and rows[-1]["outcome"] == "executed"
