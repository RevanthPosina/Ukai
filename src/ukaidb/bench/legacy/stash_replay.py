"""Stash replay (Phase 8D): would per-shape stashed estimates beat the planner estimate?

Adapted from PG19 pg_stash_advice (advice stored per query ID). Offline and free: reads logged
query rows only. For every executed row in ts order, the stash estimate is the median
actual_scan_rows of earlier executed rows with the same fp_shape and the same snapshot_ids,
available once a shape has at least MIN_PRIOR such rows. Compared with the planner's logged
est_scan_rows (LIMIT-aware) on the same rows.

Admission: the shipped variant would use max(planner, stash), so it can only add rejections.
For each hypothetical scan cap we count new rejections that are correct (actual > cap: the
planner under-estimated) and wrong (actual <= cap: a query that fit would be refused).
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

MIN_PRIOR = 3
MIN_VERDICT_ROWS = 30
CAPS = (1_000_000, 5_000_000, 10_000_000)


def _rows(seed_dir: Path) -> list[dict[str, Any]]:
    out = []
    for line in (seed_dir / "query_log.jsonl").read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            r.get("outcome") == "executed"
            and r.get("fp_shape")
            and r.get("actual_scan_rows") is not None
            and r.get("est_scan_rows") is not None
        ):
            out.append(r)
    out.sort(key=lambda r: r["ts"])
    return out


def rel_err(est: float, actual: int) -> float:
    return abs(est - actual) / max(actual, 1)


def _pct(xs: list[float], p: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]


def analyze_stream(rows: list[dict[str, Any]], min_prior: int = MIN_PRIOR) -> dict[str, Any]:
    hist: dict[tuple[str, str], list[int]] = defaultdict(list)
    seen_exact: set[tuple[str, str]] = set()
    planner_err, stash_err = [], []
    new_planner, new_stash = [], []  # covered rows whose exact SQL had not executed before
    all_planner = []
    caps = {c: {"planner_admits_stash_rejects_correct": 0, "wrong": 0} for c in CAPS}
    for r in rows:
        key = (r["fp_shape"], r.get("snapshot_ids") or "")
        actual, est = int(r["actual_scan_rows"]), int(r["est_scan_rows"])
        prior = hist[key]
        exact = (r.get("fp_exact") or r.get("sql") or "", r.get("snapshot_ids") or "")
        all_planner.append(rel_err(est, actual))
        if len(prior) >= min_prior:
            stash = statistics.median(prior)
            planner_err.append(rel_err(est, actual))
            stash_err.append(rel_err(stash, actual))
            if exact not in seen_exact:
                new_planner.append(rel_err(est, actual))
                new_stash.append(rel_err(stash, actual))
            used = max(est, stash)
            for c, k in caps.items():
                if est <= c < used:  # planner admits, max(planner, stash) rejects
                    if actual > c:
                        k["planner_admits_stash_rejects_correct"] += 1
                    else:
                        k["wrong"] += 1
        prior.append(actual)
        seen_exact.add(exact)
    return {
        "executed": len(rows),
        "covered": len(stash_err),
        "planner_err": planner_err,
        "stash_err": stash_err,
        "new_planner_err": new_planner,
        "new_stash_err": new_stash,
        "all_planner_err": all_planner,
        "caps": caps,
    }


def run(run_dirs: list[Path], conditions: tuple[str, ...] = ("A", "B", "D")) -> dict[str, Any]:
    lists = ("planner_err", "stash_err", "new_planner_err", "new_stash_err", "all_planner_err")
    total: dict[str, Any] = {"executed": 0, "covered": 0, **{k: [] for k in lists}}
    caps = {c: {"planner_admits_stash_rejects_correct": 0, "wrong": 0} for c in CAPS}
    streams = 0
    for rd in run_dirs:
        for cond in conditions:
            for seed_dir in sorted((rd / cond).glob("seed*")):
                if not (seed_dir / "query_log.jsonl").exists():
                    continue
                a = analyze_stream(_rows(seed_dir))
                streams += 1
                for k in ("executed", "covered"):
                    total[k] += a[k]
                for k in lists:
                    total[k] += a[k]
                for c in CAPS:
                    for k in caps[c]:
                        caps[c][k] += a["caps"][c][k]
    pe, se = total["planner_err"], total["stash_err"]
    p90p, p90s = _pct(pe, 0.9), _pct(se, 0.9)
    # Verdict on rows a cache would not serve (exact SQL not executed before): exact repeats are
    # cache hits when the cache is on, so they never reach admission. Refinement made on
    # 2026-11-20 after the first run showed 262/266 covered rows were exact repeats in A.
    npe, nse = total["new_planner_err"], total["new_stash_err"]
    np90p, np90s = _pct(npe, 0.9), _pct(nse, 0.9)
    wrong = sum(caps[c]["wrong"] for c in CAPS)
    if len(nse) < MIN_VERDICT_ROWS:
        verdict = "INSUFFICIENT DATA: DO NOT SHIP"
    elif np90s is not None and np90p is not None and np90s * 2 <= np90p and wrong == 0:
        verdict = "SHIP"
    else:
        verdict = "DO NOT SHIP"
    return {
        "streams": streams,
        "executed": total["executed"],
        "covered": total["covered"],
        "planner_p50": _pct(pe, 0.5),
        "planner_p90": p90p,
        "stash_p50": _pct(se, 0.5),
        "stash_p90": p90s,
        "all_planner_p50": _pct(total["all_planner_err"], 0.5),
        "all_planner_p90": _pct(total["all_planner_err"], 0.9),
        "covered_new_sql": len(total["new_stash_err"]),
        "new_planner_p50": _pct(total["new_planner_err"], 0.5),
        "new_planner_p90": _pct(total["new_planner_err"], 0.9),
        "new_stash_p50": _pct(total["new_stash_err"], 0.5),
        "new_stash_p90": _pct(total["new_stash_err"], 0.9),
        "caps": caps,
        "verdict": verdict,
        "ship": verdict == "SHIP",
        "rule": (
            f"on covered rows whose exact SQL had not run before (n >= {MIN_VERDICT_ROWS}): "
            "ship iff stash p90 <= planner p90 / 2 and 0 wrong new rejections at every cap"
        ),
    }


def format_report(rep: dict[str, Any]) -> str:
    def f(x):
        return "n/a" if x is None else f"{x:.3f}"

    lines = [
        f"streams {rep['streams']}, executed rows {rep['executed']}, "
        f"covered (>= {MIN_PRIOR} priors) {rep['covered']}",
        f"planner rel. error p50 {f(rep['planner_p50'])} p90 {f(rep['planner_p90'])}",
        f"stash   rel. error p50 {f(rep['stash_p50'])} p90 {f(rep['stash_p90'])}",
        f"planner on all executed rows: p50 {f(rep['all_planner_p50'])} "
        f"p90 {f(rep['all_planner_p90'])}",
        f"covered rows whose exact SQL had not run before: {rep['covered_new_sql']}; "
        f"planner p50 {f(rep['new_planner_p50'])} p90 {f(rep['new_planner_p90'])}, "
        f"stash p50 {f(rep['new_stash_p50'])} p90 {f(rep['new_stash_p90'])}",
    ]
    for c, k in rep["caps"].items():
        lines.append(
            f"cap {c:>10,}: new rejections correct {k['planner_admits_stash_rejects_correct']}, "
            f"wrong {k['wrong']}"
        )
    lines.append(f"decision: {rep['verdict']} ({rep['rule']})")
    return "\n".join(lines)
