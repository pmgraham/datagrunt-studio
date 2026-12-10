"""Sandboxed DuckDB session engine powering all Studio transforms and queries."""

from __future__ import annotations

import datetime
import decimal
import functools
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb

VALID_CAST_TYPES = frozenset({"VARCHAR", "INTEGER", "BIGINT", "DOUBLE", "BOOLEAN", "DATE", "TIMESTAMP"})
_EXPORT_VIEW = "_studio_export_source_temp_v1"


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str


@dataclass(frozen=True)
class PageResult:
    columns: list[str]
    column_types: list[str]
    rows: list[list[Any]]
    total: int


@dataclass(frozen=True)
class StatementResult:
    columns: list[str]
    column_types: list[str]
    rows: list[list[Any]]
    truncated: bool
    statement: str
    has_result_set: bool
    error: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class CastResult:
    ok: bool
    failing_count: int
    example: str | None
    nulled_count: int
    columns: list[ColumnInfo]


class ExportWriteError(Exception):
    """Raised only when COPY fails so internal export paths are never leaked."""


def json_safe(val: Any) -> Any:
    """Convert DuckDB Python values to clean JSON-serializable scalars."""
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        return val.isoformat()
    if isinstance(val, decimal.Decimal):
        return str(val)
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).hex()
    if isinstance(val, (list, tuple)):
        return [json_safe(v) for v in val]
    if isinstance(val, dict):
        return {str(k): json_safe(v) for k, v in val.items()}
    return str(val)


def _quote_ident(name: str) -> str:
    if "." in name:
        return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))
    return '"' + name.replace('"', '""') + '"'


def _quote_col(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _search_predicate(columns: list[str], search: str) -> str | None:
    words = search.split()
    if not words:
        return None
    clauses = []
    for word in words:
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("'", "''")
        pattern = f"'%{escaped}%' ESCAPE '\\'"
        per_word = " OR ".join(f"CAST({_quote_col(col)} AS VARCHAR) ILIKE {pattern}" for col in columns)
        clauses.append(f"({per_word})")
    return " AND ".join(clauses)


def _synchronized(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper


class QueryEngine:
    def __init__(self, db_path: Path, *, allowed_dirs: tuple[Path, ...] | list[Path] | None = None):
        self._db_path = db_path
        self._allowed_dirs: tuple[Path, ...] = tuple(allowed_dirs) if allowed_dirs is not None else ()
        self._con_obj: duckdb.DuckDBPyConnection | None = None
        self._catalog: str | None = None
        self._lock = threading.RLock()

    @property
    def _con(self) -> duckdb.DuckDBPyConnection:
        if self._con_obj is None:
            with self._lock:
                if self._con_obj is None:
                    self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    for allowed_dir in self._allowed_dirs:
                        allowed_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    con = duckdb.connect(str(self._db_path))
                    self._apply_sandbox(con)
                    self._con_obj = con
        return self._con_obj

    def _apply_sandbox(self, con: duckdb.DuckDBPyConnection) -> None:
        """Confine DuckDB file access strictly to the explicit allowed directories."""
        con.execute("SET allowed_directories=?", [[str(d) for d in self._allowed_dirs]])
        con.execute("SET enable_external_access=false")
        con.execute("SET lock_configuration=true")

    @property
    def catalog(self) -> str:
        with self._lock:
            if self._catalog is None:
                rows = self._con.execute("SELECT current_database()").fetchall()
                self._catalog = str(rows[0][0]) if rows else "session"
            return self._catalog

    @_synchronized
    def ingest_parquet(self, table: str, parquet_path: Path, force_text: bool = True) -> None:
        if "." in table:
            parts = table.split(".")
            if len(parts) >= 2:
                self.create_schema(parts[-2])
        ident = _quote_ident(table)
        projection = "CAST(COLUMNS(*) AS VARCHAR)" if force_text else "*"
        self._con.execute(f"DROP TABLE IF EXISTS {ident}")
        self._con.execute(
            f"CREATE TABLE {ident} AS SELECT {projection} FROM read_parquet(?)",
            [parquet_path.as_posix()],
        )

    @_synchronized
    def page(
        self,
        sql: str,
        offset: int,
        limit: int,
        search: str | None = None,
        sort_column: str | None = None,
        sort_direction: str = "asc",
    ) -> PageResult:
        relation = self._con.sql(sql)
        if relation is None:
            raise duckdb.InvalidInputException("Statement has no result set to page")
        columns = list(relation.columns)
        col_types = [str(t) for t in relation.types]
        if search:
            predicate = _search_predicate(columns, search)
            if predicate:
                relation = relation.filter(predicate)
        if sort_column is not None:
            if sort_column not in columns:
                raise duckdb.InvalidInputException(f"Unknown sort column: {sort_column}")
            direction = "DESC" if sort_direction.lower() == "desc" else "ASC"
            relation = relation.order(f"{_quote_col(sort_column)} {direction}")
        rows = [[json_safe(v) for v in r] for r in relation.limit(limit, offset).fetchall()]
        total_rows = relation.aggregate("COUNT(*)").fetchall()
        total = int(total_rows[0][0]) if total_rows else 0
        return PageResult(columns=columns, column_types=col_types, rows=rows, total=total)

    @staticmethod
    def split_statements(sql: str) -> list[str]:
        return [s.query.strip() for s in duckdb.extract_statements(sql) if s.query.strip()]

    @_synchronized
    def run_statements(self, sql: str, limit: int = 200) -> list[StatementResult]:
        results: list[StatementResult] = []
        for statement in self.split_statements(sql):
            try:
                relation = self._con.sql(statement)
                if relation is None:
                    results.append(
                        StatementResult(
                            columns=[],
                            column_types=[],
                            rows=[],
                            truncated=False,
                            statement=statement,
                            has_result_set=False,
                        )
                    )
                    continue
                columns = list(relation.columns)
                col_types = [str(t) for t in relation.types]
                fetched = relation.limit(limit + 1).fetchall()
            except Exception as exc:
                results.append(
                    StatementResult(
                        columns=[],
                        column_types=[],
                        rows=[],
                        truncated=False,
                        statement=statement,
                        has_result_set=False,
                        error=type(exc).__name__,
                        detail=str(exc),
                    )
                )
                break
            results.append(
                StatementResult(
                    columns=columns,
                    column_types=col_types,
                    rows=[[json_safe(v) for v in r] for r in fetched[:limit]],
                    truncated=len(fetched) > limit,
                    statement=statement,
                    has_result_set=True,
                )
            )
        return results

    @_synchronized
    def materialize(self, table: str, sql: str) -> None:
        if "." in table:
            parts = table.split(".")
            if len(parts) >= 2:
                self.create_schema(parts[-2])
        ident = _quote_ident(table)
        self._con.execute(f"DROP TABLE IF EXISTS {ident}")
        self._con.execute(f"CREATE TABLE {ident} AS ({sql})")

    @_synchronized
    def cast_column(self, table: str, column: str, duck_type: str, lenient: bool) -> CastResult:
        target = duck_type.upper()
        if target not in VALID_CAST_TYPES:
            raise ValueError(f"Unsupported type: {duck_type}")
        t = _quote_ident(table)
        c = _quote_col(column)
        probe_rows = self._con.execute(
            f"SELECT "
            f"count(*) FILTER (WHERE {c} IS NOT NULL AND TRY_CAST({c} AS {target}) IS NULL), "
            f"any_value({c}) FILTER (WHERE {c} IS NOT NULL AND TRY_CAST({c} AS {target}) IS NULL) "
            f"FROM {t}"
        ).fetchall()
        probe = probe_rows[0] if probe_rows else None
        failing = int(probe[0]) if probe else 0
        example = None if (not probe or probe[1] is None) else str(probe[1])
        if failing > 0 and not lenient:
            return CastResult(
                ok=False,
                failing_count=failing,
                example=example,
                nulled_count=0,
                columns=self.table_schema(table),
            )
        cast_fn = "TRY_CAST" if lenient else "CAST"
        self._con.execute(f"ALTER TABLE {t} ALTER COLUMN {c} TYPE {target} USING {cast_fn}({c} AS {target})")
        return CastResult(
            ok=True,
            failing_count=failing,
            example=example,
            nulled_count=failing if lenient else 0,
            columns=self.table_schema(table),
        )

    @_synchronized
    def table_schema(self, table: str) -> list[ColumnInfo]:
        ident = _quote_ident(table)
        described = self._con.execute(f"DESCRIBE {ident}").fetchall()
        return [ColumnInfo(name=str(row[0]), type=str(row[1])) for row in described]

    @_synchronized
    def table_row_count(self, table: str) -> int:
        rows = self._con.execute(f"SELECT COUNT(*) FROM {_quote_ident(table)}").fetchall()
        return int(rows[0][0]) if rows else 0

    @_synchronized
    def export_parquet(self, sql: str, out_path: Path) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        escaped_path = out_path.as_posix().replace("'", "''")
        self._con.execute(f"CREATE OR REPLACE TEMP VIEW {_EXPORT_VIEW} AS ({sql})")
        try:
            self._con.execute(f"COPY (SELECT * FROM {_EXPORT_VIEW}) TO '{escaped_path}' (FORMAT PARQUET)")
        except duckdb.Error as exc:
            raise ExportWriteError(str(exc)) from exc
        finally:
            self._con.execute(f"DROP VIEW IF EXISTS {_EXPORT_VIEW}")
        return out_path

    def table_select_sql(self, table: str) -> str:
        return f"SELECT * FROM {_quote_ident(table)}"

    @_synchronized
    def list_tables(self) -> list[str]:
        rows = self._con.execute(
            "SELECT table_schema, table_name "
            "FROM information_schema.tables "
            "WHERE table_schema NOT IN ('information_schema', 'pg_catalog') "
            "AND table_type = 'BASE TABLE'"
        ).fetchall()
        tables = []
        for schema, name in rows:
            tables.append(name if schema == "main" else f"{schema}.{name}")
        return tables

    @_synchronized
    def set_search_path(self, path: str) -> None:
        self._con.execute("SET search_path = ?", [path])

    @_synchronized
    def create_schema(self, schema: str) -> None:
        self._con.execute(f"CREATE SCHEMA IF NOT EXISTS {_quote_ident(schema)}")

    @_synchronized
    def move_table(self, old_table: str, new_table: str) -> None:
        old_ident = _quote_ident(old_table)
        new_ident = _quote_ident(new_table)
        self._con.execute(f"CREATE TABLE {new_ident} AS SELECT * FROM {old_ident}")
        self._con.execute(f"DROP TABLE {old_ident}")

    @_synchronized
    def drop_all(self) -> None:
        for table in self.list_tables():
            self._con.execute(f"DROP TABLE IF EXISTS {_quote_ident(table)}")

    @_synchronized
    def drop_table(self, table: str) -> None:
        self._con.execute(f"DROP TABLE IF EXISTS {_quote_ident(table)}")

    @_synchronized
    def close(self) -> None:
        if self._con_obj is not None:
            self._con_obj.close()
            self._con_obj = None
