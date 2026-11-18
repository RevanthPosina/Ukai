"""Read-only guard: only a single SELECT over plain tables may reach the backend."""

from __future__ import annotations

from typing import Any

from ukaidb.engine.errors import UkaiError
from ukaidb.engine.fingerprint import _walk, parse_result

ALLOWED_TABLE_FUNCTIONS = frozenset({"range", "generate_series", "unnest"})
_DENIED_FUNCTIONS = frozenset(
    {
        "getenv",
        "read_text",
        "read_blob",
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_json_auto",
        "glob",
        "query",
        "query_table",
        "current_setting",
    }
)
_DENIED_PREFIXES = ("pragma_", "duckdb_", "ducklake_")
_INTERNAL_SCHEMAS = frozenset({"ukai"})  # DuckLake backend: pool registry and metadata
_ONLY_SELECT_HINT = "Only single read-only SELECT statements are allowed."


def _forbid(msg: str, hint: str = _ONLY_SELECT_HINT) -> UkaiError:
    return UkaiError("forbidden_statement", msg, hint=hint)


def _looks_like_path(name: str) -> bool:
    return any(c in name for c in "/.:") or name.startswith("~")


def check_safe(sql: str, pool_id: str | None = None) -> None:
    res = parse_result(sql)
    if res.get("error"):
        msg = str(res.get("error_message", ""))
        if "Only SELECT statements" in msg:
            raise _forbid("only SELECT statements are allowed")
        raise UkaiError("sql_error", msg or "could not parse SQL", hint="Fix the SQL syntax.")
    stmts: list[Any] = res.get("statements") or []
    if len(stmts) != 1:
        raise _forbid("exactly one SELECT statement is allowed")
    own_schema = f"pool_{pool_id}" if pool_id else None
    for n in _walk(stmts[0]):
        fn = n.get("function_name")
        if isinstance(fn, str):
            f = fn.lower()
            if f in _DENIED_FUNCTIONS or f.startswith(_DENIED_PREFIXES):
                raise _forbid(f"function {f}() is not allowed", "Query tables only.")
        if "class" in n:
            continue
        typ = n.get("type")
        if typ == "TABLE_FUNCTION":
            f = str(((n.get("function") or {}).get("function_name")) or "").lower()
            if f not in ALLOWED_TABLE_FUNCTIONS:
                raise _forbid(
                    f"table function {f}() is not allowed",
                    "Only range, generate_series and unnest table functions are allowed.",
                )
        elif typ == "BASE_TABLE":
            table = str(n.get("table_name") or "")
            schema = str(n.get("schema_name") or "").lower()
            catalog = str(n.get("catalog_name") or "").lower()
            if _looks_like_path(table):
                raise _forbid("file or URL access is not allowed", "Query tables by bare name.")
            if table.startswith("__"):
                raise _forbid("internal tables are not accessible", "Query tables by bare name.")
            if schema in _INTERNAL_SCHEMAS:
                raise _forbid("internal schemas are not accessible", "Query tables by bare name.")
            if schema.startswith("pool_") and schema != own_schema:
                raise _forbid(
                    "pool schemas cannot be referenced directly",
                    "Use bare table names; your pool is applied automatically.",
                )
            if pool_id is not None and schema not in (
                "",
                own_schema,
                "information_schema",
                "pg_catalog",
            ):
                raise _forbid(
                    "a pool session cannot name other schemas directly",
                    "Use bare table names; your pool is applied automatically.",
                )
            if n.get("at_clause") and pool_id is not None:
                raise _forbid(
                    "time travel is not available inside a pool",
                    "Pools are already pinned to their base snapshot.",
                )
            if catalog not in ("", "memory"):
                raise _forbid("other catalogs are not accessible", "Query tables by bare name.")
