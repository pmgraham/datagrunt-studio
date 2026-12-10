"""Tracks session datasets and their backing DuckDB tables."""

from __future__ import annotations

import dataclasses
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from studio_worker.query_engine import ColumnInfo, QueryEngine


@dataclass(frozen=True)
class Dataset:
    id: str
    name: str
    source_type: str
    table: str
    columns: list[ColumnInfo]
    row_count: int = 0
    sheet: str | None = None
    schema_name: str = "imported"


def sanitize_ident(text: str) -> str:
    return re.sub(r"_+", "_", re.sub(r"[^a-zA-Z0-9]", "_", text)).strip("_")


def base_table_name(name: str, sheet: str | None) -> str:
    stem = sanitize_ident(Path(name).stem).lower() or "dataset"
    sheet_part = f"_{sanitize_ident(sheet).lower()}" if sheet else ""
    table = f"{stem}{sheet_part}"
    if table[0].isdigit():
        table = f"t_{table}"
    return table


class SessionRegistry:
    def __init__(self, engine: QueryEngine):
        self._engine = engine
        self._datasets: dict[str, Dataset] = {}

    def _unique_table(self, name: str, sheet: str | None, schema: str = "imported") -> str:
        base = base_table_name(name, sheet)
        existing = set(self._engine.list_tables())
        if f"{schema}.{base}" not in existing:
            return base
        counter = 2
        while f"{schema}.{base}_{counter}" in existing:
            counter += 1
        return f"{base}_{counter}"

    def _register(
        self,
        name: str,
        source_type: str,
        table: str,
        sheet: str | None,
        schema_name: str,
    ) -> Dataset:
        ds = Dataset(
            id=uuid.uuid4().hex[:12],
            name=name,
            source_type=source_type,
            table=table,
            columns=self._engine.table_schema(table),
            row_count=self._engine.table_row_count(table),
            sheet=sheet,
            schema_name=schema_name,
        )
        self._datasets[ds.id] = ds
        return ds

    def add_from_parquet(
        self,
        name: str,
        source_type: str,
        parquet_path: Path,
        sheet: str | None = None,
        schema_name: str = "imported",
        force_text: bool = True,
    ) -> Dataset:
        clean_schema = sanitize_ident(schema_name) or "imported"
        table = self._unique_table(name, sheet, schema=clean_schema)
        qualified = f"{self._engine.catalog}.{clean_schema}.{table}"
        self._engine.ingest_parquet(qualified, parquet_path, force_text=force_text)
        self.update_search_path()

        base = base_table_name(name, sheet)
        display_name = name
        if table != base:
            suffix = table[len(base) :]
            p = Path(name)
            display_name = f"{p.stem}{suffix}{p.suffix}" if p.suffix else f"{name}{suffix}"
        return self._register(display_name, source_type, qualified, sheet, clean_schema)

    def add_materialized(self, table_name: str, sql: str, schema_name: str = "transformed") -> Dataset:
        if "." in table_name:
            raw_schema, raw_table = table_name.split(".", 1)
            clean_schema = sanitize_ident(raw_schema) or "transformed"
            clean_table = sanitize_ident(raw_table) or "query_result"
        else:
            clean_schema = sanitize_ident(schema_name) or "transformed"
            clean_table = sanitize_ident(table_name) or "query_result"

        qualified = f"{self._engine.catalog}.{clean_schema}.{clean_table}"
        self._engine.materialize(qualified, sql)
        self.update_search_path()

        # Replace existing registry entry if overwriting same table
        for existing_id, existing in list(self._datasets.items()):
            if existing.table == qualified:
                del self._datasets[existing_id]
        return self._register(clean_table, "query", qualified, None, clean_schema)

    def list(self) -> list[Dataset]:
        return list(self._datasets.values())

    def get(self, dataset_id: str) -> Dataset | None:
        return self._datasets.get(dataset_id)

    def refresh(self, dataset_id: str) -> Dataset | None:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            return None
        updated = dataclasses.replace(
            ds,
            columns=self._engine.table_schema(ds.table),
            row_count=self._engine.table_row_count(ds.table),
        )
        self._datasets[dataset_id] = updated
        return updated

    def move_schema(self, dataset_id: str, new_schema: str) -> Dataset | None:
        ds = self._datasets.get(dataset_id)
        if ds is None:
            return None
        clean_schema = sanitize_ident(new_schema)
        if not clean_schema:
            raise ValueError("Schema name must contain alphanumeric characters")
        if clean_schema == ds.schema_name:
            return ds

        short_table = ds.table.split(".")[-1]
        existing = set(self._engine.list_tables())
        candidate = short_table
        counter = 2
        while f"{clean_schema}.{candidate}" in existing:
            candidate = f"{short_table}_{counter}"
            counter += 1

        new_qualified = f"{self._engine.catalog}.{clean_schema}.{candidate}"
        self._engine.create_schema(clean_schema)
        self._engine.move_table(ds.table, new_qualified)
        self.update_search_path()

        updated = dataclasses.replace(ds, table=new_qualified, schema_name=clean_schema)
        self._datasets[dataset_id] = updated
        return updated

    def remove(self, dataset_id: str) -> bool:
        ds = self._datasets.pop(dataset_id, None)
        if ds is None:
            return False
        self._engine.drop_table(ds.table)
        self.update_search_path()
        return True

    def sync_unregistered(self) -> None:
        """Discover tables created via raw SQL DDL (CREATE TABLE) and drop removed ones."""
        live = set(self._engine.list_tables())
        known_short: set[str] = set()
        for ds_id, ds in list(self._datasets.items()):
            short = ".".join(ds.table.split(".")[1:]) if ds.table.count(".") == 2 else ds.table
            if short not in live and short.removeprefix("main.") not in live:
                del self._datasets[ds_id]
            else:
                known_short.add(short)
                known_short.add(short.removeprefix("main."))
        for tbl in sorted(live):
            if tbl in known_short or f"main.{tbl}" in known_short:
                continue
            if "." in tbl:
                schema_name, short_name = tbl.split(".", 1)
            else:
                schema_name, short_name = "main", tbl
            qualified = f"{self._engine.catalog}.{schema_name}.{short_name}"
            self._register(short_name, "sql", qualified, None, schema_name)

    def update_search_path(self) -> None:
        schemas = ["main", "imported", "transformed"]
        for ds in self._datasets.values():
            if ds.schema_name and ds.schema_name not in schemas:
                schemas.append(ds.schema_name)
        quoted = ['"' + s.replace('"', '""') + '"' for s in schemas if s]
        self._engine.set_search_path(",".join(quoted))

    def reset(self) -> None:
        self._datasets.clear()
        self._engine.drop_all()
        self._engine.create_schema("imported")
        self._engine.create_schema("transformed")
        self.update_search_path()
