from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from ukaidb.bench.checker import CheckResult, check


def task(kind="scalar", ordered=False, rel=0.001, abs_=0.01):
    return {
        "id": "X",
        "answer": {"kind": kind, "ordered": ordered, "rel_tol": rel, "abs_tol": abs_},
    }


def ok(t, sub, truth):
    r = check(t, sub, truth=truth)
    assert isinstance(r, CheckResult)
    return r.correct


# ---- scalar ----


def test_scalar_exact_and_types():
    t = task()
    assert ok(t, 5, 5)
    assert ok(t, 5.0, 5)
    assert ok(t, "5", 5)
    assert ok(t, Decimal("5"), 5)
    assert not ok(t, 6, 5)


def test_scalar_tolerance_edges():
    t = task(rel=0.001, abs_=0.01)
    assert ok(t, 1000.9, 1000.0)  # within rel 0.1%
    assert not ok(t, 1001.5, 1000.0)
    assert ok(t, 0.005, 0.0)  # within abs_tol
    assert not ok(t, 0.02, 0.0)
    assert ok(t, 18.32, 18.33)  # abs_tol 0.01 (rounded value off by one in last place)
    assert not ok(t, 18.30, 18.33)


def test_scalar_tolerance_from_task():
    t = task(rel=0.1, abs_=0.0)
    assert ok(t, 109, 100)
    assert not ok(t, 120, 100)


def test_scalar_numeric_strings():
    t = task()
    assert ok(t, "1,234.5", 1234.5)
    assert ok(t, " 1,234,567 ", 1234567)
    assert ok(t, "15.49%", 15.49)
    assert ok(t, "15.49 %", 15.49)
    assert ok(t, "$18.32", 18.32)
    assert ok(t, "-3.5", -3.5)
    assert ok(t, "1e3", 1000)
    assert not ok(t, "about 15", 15)
    assert not ok(t, "abc", 15)


def test_scalar_strings_case_insensitive():
    t = task()
    assert ok(t, "  iPad ", "ipad")
    assert not ok(t, "iphone", "ipad")
    assert not ok(t, 5, "five")


def test_scalar_wrappers_accepted():
    t = task()
    assert ok(t, [5], 5)
    assert ok(t, [[5]], 5)
    assert ok(t, [{"n": 5}], 5)
    assert ok(t, {"n": 5}, 5)
    assert not ok(t, [5, 6], 5)


def test_scalar_dates():
    t = task()
    assert ok(t, "2024-01-05", "2024-01-05")
    assert ok(t, "2024-01-05T00:00:00", "2024-01-05")
    assert ok(t, "2024-01-05", "2024-01-05T00:00:00")
    assert ok(t, dt.date(2024, 1, 5), "2024-01-05")
    assert ok(t, dt.datetime(2024, 1, 5), "2024-01-05")
    assert ok(t, "2024-01-05 00:00:00", "2024-01-05T00:00:00")
    assert not ok(t, "2024-01-06", "2024-01-05")
    assert not ok(t, "2024-01-05T10:30:00", "2024-01-05")
    assert not ok(t, "2024-01", "2024-01-05")


def test_scalar_null():
    t = task()
    assert ok(t, None, None) is False  # None means "no answer"
    assert not ok(t, 0, None)


def test_bool_not_a_number():
    assert not ok(task(), True, 1)


# ---- rows ----

TRUTH = [[1, "a", 10.0], [2, "b", 20.0], [3, "c", 30.0]]


def test_rows_ordered_exact():
    t = task("rows", ordered=True)
    assert ok(t, TRUTH, TRUTH)
    assert ok(t, [tuple(r) for r in TRUTH], TRUTH)
    assert not ok(t, [TRUTH[1], TRUTH[0], TRUTH[2]], TRUTH)


def test_rows_unordered_multiset():
    t = task("rows", ordered=False)
    assert ok(t, [TRUTH[2], TRUTH[0], TRUTH[1]], TRUTH)
    assert not ok(t, [TRUTH[0], TRUTH[0], TRUTH[1]], TRUTH)


def test_rows_unordered_duplicates_multiset():
    t = task("rows", ordered=False)
    truth = [[1], [1], [2]]
    assert ok(t, [[1], [2], [1]], truth)
    assert not ok(t, [[1], [2], [2]], truth)


def test_rows_count_mismatch():
    t = task("rows", ordered=True)
    assert not ok(t, TRUTH[:2], TRUTH)
    assert not ok(t, TRUTH + [[4, "d", 40.0]], TRUTH)
    assert not ok(t, [], TRUTH)


def test_rows_cell_tolerance_and_strings():
    t = task("rows", ordered=True)
    sub = [["1", "A", "10.005"], [2, " b", 20], [3.0, "c", "30"]]
    assert ok(t, sub, TRUTH)
    assert not ok(t, [[1, "a", 10.5], TRUTH[1], TRUTH[2]], TRUTH)


def test_rows_width_mismatch():
    t = task("rows", ordered=True)
    assert not ok(t, [[1, "a"], [2, "b"], [3, "c"]], TRUTH)
    assert not ok(t, [[1, "a", 10.0, 9], TRUTH[1], TRUTH[2]], TRUTH)


def test_rows_list_of_dicts():
    t = task("rows", ordered=True)
    sub = [{"x": 1, "y": "a", "z": 10.0}, {"q": 2, "w": "b", "e": 20}, {"k": 3, "l": "c", "m": 30}]
    assert ok(t, sub, TRUTH)


def test_rows_flat_single_row():
    t = task("rows", ordered=True)
    assert ok(t, [18, 690932], [[18, 690932]])
    assert ok(t, [[18, 690932]], [[18, 690932]])
    assert not ok(t, [18, 1], [[18, 690932]])
    # a flat list is not accepted when the truth has several rows
    assert not ok(t, [1, "a", 10.0], TRUTH)


def test_rows_dates_in_cells():
    t = task("rows", ordered=True)
    truth = [[1, "2024-01-27", 110515]]
    assert ok(t, [[1, "2024-01-27T00:00:00", 110515]], truth)
    assert ok(t, [[1, dt.date(2024, 1, 27), 110515]], truth)
    assert not ok(t, [[1, "2024-01-28", 110515]], truth)


def test_rows_null_cells():
    t = task("rows", ordered=True)
    truth = [[1, None], [2, 5]]
    assert ok(t, [[1, None], [2, 5]], truth)
    assert not ok(t, [[1, 0], [2, 5]], truth)
    assert not ok(t, [[1, 3], [2, None]], truth)


def test_rows_percent_strings():
    t = task("rows", ordered=True)
    assert ok(t, [["x", "12.5%"]], [["x", 12.5]])


# ---- junk ----


@pytest.mark.parametrize(
    "junk",
    [
        None,
        "",
        "   ",
        "no idea",
        [],
        {},
        [[]],
        [None],
        object(),
        float("nan"),
        float("inf"),
        b"\xff",
    ],
)
@pytest.mark.parametrize("kind", ["scalar", "rows"])
def test_junk_never_raises(junk, kind):
    truth = 5 if kind == "scalar" else [[1, 2]]
    r = check(task(kind), junk, truth=truth)
    assert r.correct is False
    assert r.reason


def test_bad_task_never_raises():
    assert check({}, 5, truth=5).correct is False
    assert check({"id": "nope", "answer": {"kind": "scalar"}}, 5).correct is False
    assert check({"id": "T01", "answer": {"kind": "weird"}}, 5, truth=5).correct is False
    assert check(None, 5).correct is False  # type: ignore[arg-type]


def test_bad_tolerances_fall_back():
    t = {"id": "X", "answer": {"kind": "scalar", "rel_tol": "oops", "abs_tol": None}}
    assert check(t, 100.05, truth=100.0).correct


def test_cyclic_junk_does_not_raise():
    a: list = []
    a.append(a)
    assert check(task("rows"), a, truth=[[1]]).correct is False


def test_result_is_truthy_and_has_reason():
    r = check(task(), 5, truth=5)
    assert r and r.reason == "ok"
    r = check(task(), 6, truth=5)
    assert not r and "expected 5" in r.reason
