"""Tracks session datasets and their backing DuckDB tables."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


def _short_table_name(table: str) -> str:
    return ".".join(table.split(".")[1:]) if table.count(".") == 2 else table


class SessionRegistry:
    def __init__(self, engine: QueryEngine, metadata_path: Path | None = None):
        self._engine = engine
        self._metadata_path = metadata_path
        self._datasets: dict[str, Dataset] = {}
        self._version: int = 0

    @property
    def version(self) -> int:
        return self._version

    def mark_dirty(self) -> None:
        self._version += 1

    def _save_metadata(self) -> None:
        if self._metadata_path is None:
            return
        parent = self._metadata_path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self._metadata_path.is_symlink():
            raise RuntimeError("Refusing to write symlinked registry metadata path.")
        payload = {
            "datasets": [
                {
                    "id": ds.id,
                    "name": ds.name,
                    "source_type": ds.source_type,
                    "table": ds.table,
                    "sheet": ds.sheet,
                    "schema_name": ds.schema_name,
                }
                for ds in self._datasets.values()
            ]
        }
        data = json.dumps(payload, indent=2).encode("utf-8")
        tmp_path = parent / f".{self._metadata_path.name}.{uuid.uuid4().hex}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tmp_path, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as handle:
                fd = -1
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self._metadata_path)
        except Exception:
            if fd >= 0:
                os.close(fd)
            tmp_path.unlink(missing_ok=True)
            raise

    def _load_metadata(self) -> list[dict[str, Any]]:
        path = self._metadata_path
        if path is None or path.is_symlink() or not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return []
        if not isinstance(raw, dict):
            return []
        datasets = raw.get("datasets")
        if not isinstance(datasets, list):
            return []
        return [entry for entry in datasets if isinstance(entry, dict)]

    def _restore_entry(self, entry: dict[str, Any], live: set[str], seen_short: set[str]) -> None:
        table = entry.get("table")
        if not isinstance(table, str) or not table:
            return
        short = _short_table_name(table)
        short_no_main = short.removeprefix("main.")
        if short not in live and short_no_main not in live:
            return
        if short in seen_short:
            return
        raw_id = entry.get("id")
        ds_id = raw_id if isinstance(raw_id, str) and raw_id and raw_id not in self._datasets else uuid.uuid4().hex[:12]
        raw_name = entry.get("name")
        name = raw_name if isinstance(raw_name, str) and raw_name else short.split(".")[-1]
        raw_source = entry.get("source_type")
        source_type = raw_source if isinstance(raw_source, str) and raw_source else "sql"
        raw_sheet = entry.get("sheet")
        sheet = raw_sheet if isinstance(raw_sheet, str) else None
        default_schema = short.split(".")[0] if "." in short else "main"
        raw_schema = entry.get("schema_name")
        schema_name = raw_schema if isinstance(raw_schema, str) and raw_schema else default_schema
        self._datasets[ds_id] = Dataset(
            id=ds_id,
            name=name,
            source_type=source_type,
            table=table,
            columns=self._engine.table_schema(table),
            row_count=self._engine.table_row_count(table),
            sheet=sheet,
            schema_name=schema_name,
        )
        seen_short.add(short)
        seen_short.add(short_no_main)

    def restore(self) -> int:
        self._datasets.clear()
        self._engine.create_schema("imported")
        self._engine.create_schema("transformed")
        live = set(self._engine.list_tables())
        seen_short: set[str] = set()
        for entry in self._load_metadata():
            self._restore_entry(entry, live, seen_short)
        self.sync_unregistered()
        self.update_search_path()
        self._save_metadata()
        self.mark_dirty()
        return len(self._datasets)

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
        self._save_metadata()
        self.mark_dirty()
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
        self.mark_dirty()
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
        self._save_metadata()
        self.mark_dirty()
        return updated

    def remove(self, dataset_id: str) -> bool:
        ds = self._datasets.pop(dataset_id, None)
        if ds is None:
            return False
        self._engine.drop_table(ds.table)
        self.update_search_path()
        self._save_metadata()
        self.mark_dirty()
        return True

    def sync_unregistered(self) -> None:
        """Discover tables created via raw SQL DDL (CREATE TABLE) and drop removed ones."""
        live = set(self._engine.list_tables())
        known_short: set[str] = set()
        removed = False
        for ds_id, ds in list(self._datasets.items()):
            short = _short_table_name(ds.table)
            if short not in live and short.removeprefix("main.") not in live:
                del self._datasets[ds_id]
                removed = True
            else:
                known_short.add(short)
                known_short.add(short.removeprefix("main."))
        added = False
        for tbl in sorted(live):
            if tbl in known_short or f"main.{tbl}" in known_short:
                continue
            if "." in tbl:
                schema_name, short_name = tbl.split(".", 1)
            else:
                schema_name, short_name = "main", tbl
            qualified = f"{self._engine.catalog}.{schema_name}.{short_name}"
            self._register(short_name, "sql", qualified, None, schema_name)
            added = True
        if removed and not added:
            self._save_metadata()
            self.mark_dirty()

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
        self._save_metadata()
        self.mark_dirty()
