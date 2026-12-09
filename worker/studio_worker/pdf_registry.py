"""Bounded per-session registry for extracted PDF documents and preview assets."""

from __future__ import annotations

import shutil
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from datagrunt.pdf import PDFDocument

MAX_ACTIVE_PDFS = 20


@dataclass
class PDFRecord:
    doc_id: str
    filename: str
    pdf_path: Path
    asset_dir: Path
    doc: PDFDocument
    summary: dict[str, Any]
    page_files: dict[int, Path]
    figure_files: dict[str, Path]
    elements_dataset_id: str = ""
    elements_table: str = ""
    last_rationalization: dict[str, Any] | None = field(default=None)

    def to_list_dto(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "filename": self.filename,
            "page_count": self.summary.get("page_count", 0),
            "element_count": self.summary.get("element_count", 0),
            "table_count": self.summary.get("table_count", 0),
            "figure_count": self.summary.get("figure_count", 0),
            "hidden_element_count": self.summary.get("hidden_element_count", 0),
            "ocr": self.summary.get("ocr", "auto"),
            "dpi": self.summary.get("dpi", 200),
            "elements_table": self.elements_table,
            "elements_dataset_id": self.elements_dataset_id,
            "has_rationalization": self.last_rationalization is not None,
        }

    def to_detail_dto(self) -> dict[str, Any]:
        return {
            **self.summary,
            "doc_id": self.doc_id,
            "elements_table": self.elements_table,
            "elements_dataset_id": self.elements_dataset_id,
            "last_rationalization": self.last_rationalization,
        }


class PDFRegistry:
    """Thread-safe LRU-bounded registry of extracted session PDFs."""

    def __init__(self, max_docs: int = MAX_ACTIVE_PDFS) -> None:
        self._max_docs = max_docs
        self._lock = threading.Lock()
        self._docs: OrderedDict[str, PDFRecord] = OrderedDict()

    def add(self, record: PDFRecord) -> PDFRecord:
        evicted: list[PDFRecord] = []
        with self._lock:
            self._docs[record.doc_id] = record
            self._docs.move_to_end(record.doc_id)
            while len(self._docs) > self._max_docs:
                _, old = self._docs.popitem(last=False)
                evicted.append(old)
        for old in evicted:
            self._cleanup_record_files(old)
        return record

    def new_doc_id(self) -> str:
        return uuid.uuid4().hex

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            return [rec.to_list_dto() for rec in reversed(self._docs.values())]

    def get(self, doc_id: str) -> PDFRecord | None:
        with self._lock:
            return self._docs.get(doc_id)

    def remove(self, doc_id: str) -> PDFRecord | None:
        with self._lock:
            rec = self._docs.pop(doc_id, None)
        if rec is not None:
            self._cleanup_record_files(rec)
        return rec

    def clear(self) -> None:
        with self._lock:
            records = list(self._docs.values())
            self._docs.clear()
        for rec in records:
            self._cleanup_record_files(rec)

    @staticmethod
    def _cleanup_record_files(rec: PDFRecord) -> None:
        try:
            rec.pdf_path.unlink(missing_ok=True)
        except OSError:
            pass
        shutil.rmtree(rec.asset_dir, ignore_errors=True)
