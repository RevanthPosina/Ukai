"""Answer checker for benchmark tasks. Never raises on junk input.

Truth comes from ground_truth.json (via `truth_for`) or is passed explicitly.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import Any

GROUND_TRUTH_PATH = Path(__file__).parent / "ground_truth.json"
COMMERCE_TRUTH_PATH = Path(__file__).parent / "commerce_truth.json"
_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}([T ].*)?$")


@dataclass(frozen=True)
class CheckResult:
    correct: bool
    reason: str

    def __bool__(self) -> bool:
        return self.correct


@cache
def _ground_truth() -> dict:
    answers = json.loads(GROUND_TRUTH_PATH.read_text())["answers"]
    if COMMERCE_TRUTH_PATH.exists():  # Phase 10: commerce answers, written by bench.commerce
        answers = {**answers, **json.loads(COMMERCE_TRUTH_PATH.read_text())["answers"]}
    return answers


def truth_for(task_id: str) -> Any:
    return _ground_truth()[task_id]


def _parse_num(v: Any) -> float | None:
    """Number from int/float/Decimal or a numeric string ('1,234.5', '12.3%', '$5'); else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float | Decimal):
        f = float(v)
        return None if math.isnan(f) else f
    if isinstance(v, str):
        s = v.strip().replace(",", "").replace("_", "")
        if s.endswith("%"):
            s = s[:-1].strip()
        if s.startswith("$"):
            s = s[1:].strip()
        if _NUM_RE.match(s):
            try:
                return float(s)
            except ValueError:
                return None
    return None


def _iso(v: Any) -> str | None:
    if isinstance(v, dt.datetime | dt.date):
        return v.isoformat()
    if isinstance(v, str):
        s = v.strip()
        if _ISO_RE.match(s):
            return s.replace(" ", "T", 1)
    return None


def _date_eq(a: str, b: str) -> bool:
    """ISO prefix match: the shorter must be a prefix of the longer; date-only matches midnight."""
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if not long_.startswith(short):
        return False
    rest = long_[len(short) :]
    if not rest:
        return True
    if len(short) == 10:  # a bare date matches only midnight (or no time at all)
        return re.fullmatch(r"T00:00(:00(\.0+)?)?(Z|[+-]00:?00)?", rest) is not None
    return False


def _cell_eq(truth: Any, sub: Any, rel_tol: float, abs_tol: float) -> bool:
    if truth is None or sub is None:
        if truth is None:
            blank = isinstance(sub, str) and sub.strip().lower() in ("", "null", "none")
            return sub is None or blank
        return False
    ti, si = _iso(truth), _iso(sub)
    if ti is not None and si is not None:
        return _date_eq(ti, si)
    tn = _parse_num(truth)
    if tn is not None:
        sn = _parse_num(sub)
        if sn is None:
            return False
        return math.isclose(tn, sn, rel_tol=rel_tol, abs_tol=abs_tol)
    if isinstance(truth, str):
        return isinstance(sub, str) and truth.strip().lower() == sub.strip().lower()
    return truth == sub


def _unwrap(sub: Any) -> Any:
    """Normalise containers: tuples -> lists, dicts -> value lists, pyarrow/others untouched."""
    if isinstance(sub, tuple):
        return [_unwrap(x) for x in sub]
    if isinstance(sub, list):
        return [_unwrap(x) for x in sub]
    if isinstance(sub, dict):
        return [_unwrap(x) for x in sub.values()]
    return sub


def _tolerances(task: dict) -> tuple[float, float]:
    ans = task.get("answer") or {}
    try:
        return float(ans.get("rel_tol", 0.001)), float(ans.get("abs_tol", 0.01))
    except (TypeError, ValueError):
        return 0.001, 0.01


def _check_scalar(truth: Any, sub: Any, rel: float, abs_: float) -> CheckResult:
    sub = _unwrap(sub)
    # accept [[x]] / [x] wrappers around a single value
    while isinstance(sub, list) and len(sub) == 1:
        sub = sub[0]
    if isinstance(sub, list):
        return CheckResult(False, "expected a single scalar value, got multiple values")
    if _cell_eq(truth, sub, rel, abs_):
        return CheckResult(True, "ok")
    return CheckResult(False, f"scalar mismatch: expected {truth!r}, got {sub!r}")


def _as_rows(sub: Any, n_truth_rows: int) -> list[list] | None:
    sub = _unwrap(sub)
    if not isinstance(sub, list):
        return None
    if not sub:
        return []
    if all(not isinstance(r, list) for r in sub):
        return [sub] if n_truth_rows == 1 else None  # flat list = one row
    if any(not isinstance(r, list) for r in sub):
        return None
    return sub


def _row_eq(t: list, s: list, rel: float, abs_: float) -> bool:
    return len(t) == len(s) and all(_cell_eq(a, b, rel, abs_) for a, b in zip(t, s, strict=True))


def _check_rows(truth: list, sub: Any, ordered: bool, rel: float, abs_: float) -> CheckResult:
    rows = _as_rows(sub, len(truth))
    if rows is None:
        return CheckResult(False, "expected a list of rows (lists)")
    if len(rows) != len(truth):
        return CheckResult(False, f"row count mismatch: expected {len(truth)}, got {len(rows)}")
    if ordered:
        for i, (t, s) in enumerate(zip(truth, rows, strict=True)):
            if not _row_eq(t, s, rel, abs_):
                return CheckResult(False, f"row {i} mismatch: expected {t!r}, got {s!r}")
        return CheckResult(True, "ok")
    remaining = list(rows)
    for t in truth:
        for j, s in enumerate(remaining):
            if _row_eq(t, s, rel, abs_):
                del remaining[j]
                break
        else:
            return CheckResult(False, f"missing row {t!r} in submission")
    return CheckResult(True, "ok")


def check(task: dict, submitted: Any, truth: Any = None) -> CheckResult:
    """Compare a submitted answer with the task's ground truth. Never raises."""
    try:
        ans = task["answer"]
        kind = ans["kind"]
        if truth is None:
            truth = truth_for(task["id"])
        rel, abs_ = _tolerances(task)
        if submitted is None:
            return CheckResult(False, "no answer submitted")
        if kind == "scalar":
            return _check_scalar(truth, submitted, rel, abs_)
        if kind == "rows":
            if not isinstance(truth, list):
                return CheckResult(False, "ground truth is not a list of rows")
            return _check_rows(truth, submitted, bool(ans.get("ordered", False)), rel, abs_)
        return CheckResult(False, f"unknown answer kind {kind!r}")
    except Exception as e:  # junk in, False out
        return CheckResult(False, f"could not check answer: {type(e).__name__}: {e}")
