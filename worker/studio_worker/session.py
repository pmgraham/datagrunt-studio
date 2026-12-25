"""Session lifecycle and sample-dataset seeding."""

from __future__ import annotations

import threading
from pathlib import Path

from studio_worker import datagrunt_service as svc
from studio_worker.config import Settings, ensure_private_dir, load_settings
from studio_worker.pdf_registry import PDFRegistry
from studio_worker.query_engine import QueryEngine
from studio_worker.session_registry import SessionRegistry


class StudioSession:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or load_settings()
        self.db_dir = self.settings.data_dir / "db"
        self.parquet_dir = self.settings.data_dir / "parquet"
        self.upload_dir = self.settings.data_dir / "uploads"
        self.export_dir = self.settings.data_dir / "exports"
        self.pdf_dir = self.settings.data_dir / "pdfs"
        self.notebooks_dir = self.settings.notebooks_dir or (self.settings.data_dir / "notebooks")
        self.notebook_data_dir = self.notebooks_dir / "_studio_data"
        for private_dir in (self.db_dir, self.parquet_dir, self.export_dir):
            private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            private_dir.chmod(0o700)
        ensure_private_dir(self.notebooks_dir, strict_ownership=False)
        ensure_private_dir(self.notebook_data_dir, strict_ownership=False)
        self._engine = QueryEngine(
            self.db_dir / "session.duckdb",
            allowed_dirs=(self.parquet_dir, self.export_dir, self.notebook_data_dir),
        )
        self._registry = SessionRegistry(self._engine, metadata_path=self.db_dir / "registry.json")
        self.pdfs = PDFRegistry()
        self._seeded = False
        self._seed_lock = threading.Lock()
        self.last_synced_version: int | None = None

    def ensure_seeded(self) -> None:
        if self._seeded:
            return
        with self._seed_lock:
            if not self._seeded:
                try:
                    if self._engine.list_tables():
                        self._registry.restore()
                    else:
                        self.seed()
                    self._seeded = True
                except Exception:
                    self._seeded = False
                    raise

    @property
    def engine(self) -> QueryEngine:
        self.ensure_seeded()
        return self._engine

    @property
    def registry(self) -> SessionRegistry:
        self.ensure_seeded()
        return self._registry

    def seed(self) -> None:
        self.last_synced_version = None
        self.pdfs.clear()
        self._registry.reset()
        seed_dir: Path = self.settings.seed_dir
        for csv_name in ("raw_sales_data.csv", "region_master.csv"):
            src = seed_dir / csv_name
            if src.exists():
                result = svc.parse_csv(src, self.parquet_dir)
                self._registry.add_from_parquet(csv_name, "csv", result.parquet_path)
        xlsx = seed_dir / "q4_forecast.xlsx"
        if xlsx.exists():
            for result in svc.parse_excel(xlsx, self.parquet_dir):
                self._registry.add_from_parquet("q4_forecast.xlsx", "excel", result.parquet_path, result.sheet)
        self._seeded = True

    def close(self) -> None:
        self.pdfs.clear()
        self._engine.close()
