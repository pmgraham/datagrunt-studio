"""Internal FastAPI worker serving Datagrunt + DuckDB operations to the Go frontend."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import datagrunt
import duckdb
from datagrunt.rationalization import RationalizationError
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from studio_worker import datagrunt_service as svc
from studio_worker import pdf_service as pdf_svc
from studio_worker.config import Settings, ensure_private_dir
from studio_worker.error_reporting import http_error
from studio_worker.pdf_registry import PDFRecord
from studio_worker.query_engine import ExportWriteError
from studio_worker.session import StudioSession
from studio_worker.session_registry import Dataset, sanitize_ident

_STAGED_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_UPLOAD_CHUNK_BYTES = 64 * 1024


class ColumnDTO(BaseModel):
    name: str
    type: str


class DatasetDTO(BaseModel):
    id: str
    name: str
    source_type: str
    table: str
    short_table: str
    columns: list[ColumnDTO]
    row_count: int
    sheet: str | None = None
    schema_name: str = "imported"


class StagedPreviewEntry(BaseModel):
    staged_id: str
    filename: str
    source_type: str
    sheets: list[str] | None = None
    columns: list[str]
    columns_normalized: list[str]
    rows: list[list[str]]


class StagedPreviewRequest(BaseModel):
    sheet: str | None = None
    skip_rows: int = Field(default=0, ge=0, le=500)
    has_header: bool = True


class SheetReadOption(BaseModel):
    skip_rows: int = Field(default=0, ge=0, le=500)
    has_header: bool = True


class ConfirmFileItem(BaseModel):
    staged_id: str
    filename: str
    sheets: list[str] | None = None
    normalize_columns: bool = False
    force_text: bool = True
    schema_name: str = "imported"
    skip_rows: int = Field(default=0, ge=0, le=500)
    has_header: bool = True
    sheet_options: dict[str, SheetReadOption] = Field(default_factory=dict)


class ConfirmImportRequest(BaseModel):
    items: list[ConfirmFileItem]


class CastRequest(BaseModel):
    column: str
    type: str
    lenient: bool = False


class SchemaMoveRequest(BaseModel):
    schema_name: str


class QueryRequest(BaseModel):
    sql: str
    limit: int = Field(default=200, ge=1, le=2000)
    materialize_as: str | None = None


class PageRequest(BaseModel):
    sql: str
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=50, ge=1, le=200)
    search: str | None = None
    sort_column: str | None = None
    sort_direction: Literal["asc", "desc"] = "asc"


class ExportRequest(BaseModel):
    sql: str | None = None
    dataset_id: str | None = None
    format: Literal["csv", "parquet", "json"] = "csv"
    filename: str = "export"


class SchemaFieldDTO(BaseModel):
    name: str
    field_type: pdf_svc.FieldTypeName = "str"
    required: bool = True
    is_key: bool = False
    description: str = ""


class RationalizeRequest(BaseModel):
    schema_name: str = "ExtractedRecord"
    fields: list[SchemaFieldDTO]
    prompt: str
    provider: pdf_svc.ProviderName = "gemini"
    model: str = ""
    api_key: str | None = None
    base_url: str | None = None
    secondary_provider: pdf_svc.ProviderName | None = None
    secondary_model: str = ""
    secondary_api_key: str | None = None
    secondary_base_url: str | None = None
    multimodal: bool = True
    include_disputed: bool = False
    thinking_level: Literal["LOW", "MEDIUM", "HIGH", ""] = "LOW"
    table_name: str = ""
    timeout_s: float = Field(default=90.0, ge=10.0, le=300.0)


def _to_dto(ds: Dataset) -> DatasetDTO:
    parts = ds.table.split(".")
    short = ".".join(parts[1:]) if len(parts) == 3 else ds.table
    return DatasetDTO(
        id=ds.id,
        name=ds.name,
        source_type=ds.source_type,
        table=ds.table,
        short_table=short,
        columns=[ColumnDTO(name=c.name, type=c.type) for c in ds.columns],
        row_count=ds.row_count,
        sheet=ds.sheet,
        schema_name=ds.schema_name,
    )


def _safe_basename(raw: str | None) -> str:
    name = Path(raw or "upload.csv").name
    cleaned = _SAFE_FILENAME_RE.sub("_", name).strip("._")
    return cleaned or "upload.csv"


def _cleanup_paths(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass


def _write_private_file(path: Path, content: str) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            closed = True
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if not closed:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def _load_valid_manifest(notebook_data_dir: Path) -> list[dict[str, Any]] | None:
    manifest_path = notebook_data_dir / "manifest.json"
    if not manifest_path.exists() or manifest_path.is_symlink() or not manifest_path.is_file():
        return None
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    datasets = raw.get("datasets")
    if not isinstance(datasets, list):
        return None
    data_root = notebook_data_dir.resolve()
    base_dir = notebook_data_dir.parent
    for entry in datasets:
        if not isinstance(entry, dict):
            return None
        rel = entry.get("relative_path")
        if not isinstance(rel, str) or not rel or Path(rel).is_absolute():
            return None
        raw_pq = base_dir / rel
        if raw_pq.is_symlink():
            return None
        pq = raw_pq.resolve()
        if not pq.is_relative_to(data_root) or not pq.is_file():
            return None
    return datasets


def create_app(settings: Settings | None = None) -> FastAPI:
    session = StudioSession(settings=settings)
    app = FastAPI(title="Datagrunt Studio Worker", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.session = session

    # Enforce per-launch shared bearer token on all non-health endpoints (fail closed).
    token = session.settings.worker_token

    @app.middleware("http")
    async def require_worker_token(request: Request, call_next):
        if request.url.path != "/health":
            provided = request.headers.get("x-worker-token", "")
            if not token or not hmac.compare_digest(provided, token):
                return JSONResponse({"detail": "Unauthorized worker request."}, status_code=401)
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(_request: Request, _exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"detail": "Invalid request parameters."}, status_code=422)

    def _staged_path(staged_id: str) -> Path | None:
        if not _STAGED_ID_RE.match(staged_id):
            return None
        staged_dir = session.upload_dir / "staged"
        if not staged_dir.exists():
            return None
        matches = list(staged_dir.glob(f"{staged_id}.*"))
        if not matches:
            return None
        resolved = matches[0].resolve()
        root = staged_dir.resolve()
        if not str(resolved).startswith(str(root) + "/"):
            return None
        return resolved

    def _all_dtos() -> list[dict[str, Any]]:
        return [_to_dto(ds).model_dump() for ds in session.registry.list()]

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "datagrunt_version": getattr(datagrunt, "__version__", "unknown")}

    @app.get("/datasets")
    def list_datasets() -> dict[str, Any]:
        return {"datasets": _all_dtos()}

    @app.post("/datasets/stage")
    async def stage_uploads(files: list[UploadFile] = File(...)) -> dict[str, Any]:
        if not files:
            raise HTTPException(status_code=400, detail="No files provided.")
        staged_dir = session.upload_dir / "staged"
        staged_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

        entries: list[dict[str, Any]] = []
        max_bytes = session.settings.max_upload_bytes
        for upload in files:
            safe_name = _safe_basename(upload.filename)
            ext = Path(safe_name).suffix.lower()
            if ext not in svc.ALLOWED_EXTENSIONS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported file type {ext!r}. Allowed: {', '.join(sorted(svc.ALLOWED_EXTENSIONS))}",
                )
            staged_id = uuid.uuid4().hex
            dest = staged_dir / f"{staged_id}{ext}"
            written = 0
            try:
                with dest.open("wb") as fh:
                    while True:
                        chunk = await upload.read(_UPLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > max_bytes:
                            raise HTTPException(status_code=413, detail="Uploaded file exceeds size limit.")
                        fh.write(chunk)
                dest.chmod(0o600)
                preview = svc.preview_file(dest, max_uncompressed_bytes=session.settings.max_uncompressed_bytes)
            except HTTPException:
                dest.unlink(missing_ok=True)
                raise
            except Exception as exc:
                dest.unlink(missing_ok=True)
                raise http_error(400, f"Could not preview {safe_name}", exc) from exc

            entries.append(
                StagedPreviewEntry(
                    staged_id=staged_id,
                    filename=safe_name,
                    source_type=preview["source_type"],
                    sheets=preview["sheets"],
                    columns=preview["columns"],
                    columns_normalized=preview["columns_normalized"],
                    rows=preview["rows"],
                ).model_dump()
            )
        return {"files": entries}

    @app.post("/datasets/staged/{staged_id}/preview")
    def preview_staged(staged_id: str, req: StagedPreviewRequest) -> dict[str, Any]:
        dest = _staged_path(staged_id)
        if dest is None:
            raise HTTPException(status_code=404, detail="Staged file not found.")
        opts = svc.ReadOptions(skip_rows=req.skip_rows, has_header=req.has_header)
        try:
            return svc.preview_with_options(
                dest,
                options=opts,
                sheet=req.sheet,
                max_uncompressed_bytes=session.settings.max_uncompressed_bytes,
            )
        except Exception as exc:
            raise http_error(400, "Could not preview file with those options", exc) from exc

    @app.post("/datasets/confirm")
    def confirm_import(req: ConfirmImportRequest) -> dict[str, Any]:
        if not req.items:
            raise HTTPException(status_code=400, detail="No files selected to import.")
        imported_ids: list[str] = []
        for item in req.items:
            dest = _staged_path(item.staged_id)
            if dest is None:
                raise HTTPException(status_code=404, detail=f"Staged file {item.staged_id} not found.")
            safe_name = _safe_basename(item.filename)
            ext = dest.suffix.lower()
            try:
                if ext in (".xlsx", ".xls"):
                    sheet_opts = {
                        k: svc.ReadOptions(skip_rows=v.skip_rows, has_header=v.has_header)
                        for k, v in item.sheet_options.items()
                    }
                    if not sheet_opts and (item.skip_rows > 0 or not item.has_header):
                        default_opt = svc.ReadOptions(skip_rows=item.skip_rows, has_header=item.has_header)
                        target_sheets = item.sheets or svc.list_excel_sheets(dest)
                        sheet_opts = {s: default_opt for s in target_sheets}
                    results = svc.parse_excel(
                        dest,
                        session.parquet_dir,
                        sheets=item.sheets,
                        normalize_columns=item.normalize_columns,
                        sheet_options=sheet_opts,
                        max_uncompressed_bytes=session.settings.max_uncompressed_bytes,
                    )
                    for res in results:
                        ds = session.registry.add_from_parquet(
                            safe_name,
                            "excel",
                            res.parquet_path,
                            sheet=res.sheet,
                            schema_name=item.schema_name,
                            force_text=item.force_text,
                        )
                        imported_ids.append(ds.id)
                elif ext == ".parquet":
                    res = svc.parse_parquet(dest, session.parquet_dir, normalize_columns=item.normalize_columns)
                    ds = session.registry.add_from_parquet(
                        safe_name,
                        "parquet",
                        res.parquet_path,
                        schema_name=item.schema_name,
                        force_text=item.force_text,
                    )
                    imported_ids.append(ds.id)
                else:
                    opts = svc.ReadOptions(skip_rows=item.skip_rows, has_header=item.has_header)
                    res = svc.parse_csv(
                        dest,
                        session.parquet_dir,
                        normalize_columns=item.normalize_columns,
                        options=opts,
                    )
                    ds = session.registry.add_from_parquet(
                        safe_name,
                        svc.detect_source_type(dest),
                        res.parquet_path,
                        schema_name=item.schema_name,
                        force_text=item.force_text,
                    )
                    imported_ids.append(ds.id)
            except Exception as exc:
                raise http_error(400, f"Could not import {safe_name}", exc) from exc
            finally:
                dest.unlink(missing_ok=True)
        return {"datasets": _all_dtos(), "imported_ids": imported_ids}

    @app.delete("/datasets/{dataset_id}")
    def delete_dataset(dataset_id: str) -> dict[str, Any]:
        if not session.registry.remove(dataset_id):
            raise HTTPException(status_code=404, detail="Dataset not found.")
        return {"datasets": _all_dtos()}

    @app.post("/datasets/{dataset_id}/cast")
    def cast_column(dataset_id: str, req: CastRequest) -> dict[str, Any]:
        ds = session.registry.get(dataset_id)
        if ds is None:
            raise HTTPException(status_code=404, detail="Dataset not found.")
        try:
            res = session.engine.cast_column(ds.table, req.column, req.type, req.lenient)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except duckdb.Error as exc:
            raise http_error(400, "Could not cast column", exc) from exc
        updated = session.registry.refresh(dataset_id)
        return {
            "ok": res.ok,
            "failing_count": res.failing_count,
            "example": res.example,
            "nulled_count": res.nulled_count,
            "dataset": _to_dto(updated).model_dump() if updated else None,
            "datasets": _all_dtos(),
        }

    @app.post("/datasets/{dataset_id}/schema")
    def move_schema(dataset_id: str, req: SchemaMoveRequest) -> dict[str, Any]:
        try:
            updated = session.registry.move_schema(dataset_id, req.schema_name)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except duckdb.Error as exc:
            raise http_error(400, "Could not move dataset schema", exc) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Dataset not found.")
        return {"dataset": _to_dto(updated).model_dump(), "datasets": _all_dtos()}

    @app.post("/query")
    def run_query(req: QueryRequest) -> dict[str, Any]:
        sql = req.sql.strip()
        if not sql:
            raise HTTPException(status_code=400, detail="SQL query cannot be empty.")
        t0 = time.perf_counter()
        try:
            stmts = session.engine.run_statements(sql, limit=min(req.limit, session.settings.result_row_cap))
        except Exception as exc:
            raise http_error(400, "Could not execute SQL", exc) from exc
        materialized: dict[str, Any] | None = None
        if req.materialize_as and req.materialize_as.strip():
            last_select = next((s for s in reversed(stmts) if s.has_result_set and not s.error), None)
            if last_select is None:
                raise HTTPException(status_code=400, detail="Materialize requires a valid SELECT statement.")
            try:
                ds = session.registry.add_materialized(req.materialize_as.strip(), last_select.statement)
                materialized = _to_dto(ds).model_dump()
            except Exception as exc:
                raise http_error(400, "Could not materialize table", exc) from exc
        if any(not s.has_result_set and not s.error for s in stmts):
            session.registry.mark_dirty()
        session.registry.sync_unregistered()
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "duration_ms": elapsed_ms,
            "statements": [
                {
                    "statement": s.statement,
                    "columns": s.columns,
                    "column_types": s.column_types,
                    "rows": s.rows,
                    "truncated": s.truncated,
                    "has_result_set": s.has_result_set,
                    "error": s.error,
                    "detail": s.detail,
                }
                for s in stmts
            ],
            "materialized": materialized,
            "datasets": _all_dtos(),
        }

    @app.post("/page")
    def page_rows(req: PageRequest) -> dict[str, Any]:
        sql = req.sql.strip()
        if not sql:
            raise HTTPException(status_code=400, detail="SQL query cannot be empty.")
        t0 = time.perf_counter()
        try:
            res = session.engine.page(
                sql,
                offset=req.offset,
                limit=min(req.limit, session.settings.result_row_cap),
                search=req.search,
                sort_column=req.sort_column,
                sort_direction=req.sort_direction,
            )
        except duckdb.Error as exc:
            raise http_error(400, "Could not page query results", exc) from exc
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {
            "columns": res.columns,
            "column_types": res.column_types,
            "rows": res.rows,
            "total": res.total,
            "offset": req.offset,
            "limit": req.limit,
            "duration_ms": elapsed_ms,
        }

    @app.post("/export")
    def export_data(req: ExportRequest):
        if req.dataset_id:
            ds = session.registry.get(req.dataset_id)
            if ds is None:
                raise HTTPException(status_code=404, detail="Dataset not found.")
            source_sql = session.engine.table_select_sql(ds.table)
            default_stem = Path(ds.name).stem
        elif req.sql and req.sql.strip():
            source_sql = req.sql.strip()
            default_stem = "query_export"
        else:
            raise HTTPException(status_code=400, detail="Provide either sql or dataset_id.")

        safe_stem = _SAFE_FILENAME_RE.sub("_", Path(req.filename or default_stem).stem).strip("._") or default_stem
        export_id = uuid.uuid4().hex
        session.export_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        pq_path = session.export_dir / f"{export_id}.parquet"
        out_path = pq_path
        cleanup: list[Path] = [pq_path]
        try:
            session.engine.export_parquet(source_sql, pq_path)
            if req.format == "csv":
                out_path = session.export_dir / f"{export_id}.csv"
                cleanup.append(out_path)
                svc.parquet_to_csv(pq_path, out_path)
                media_type = "text/csv; charset=utf-8"
                ext = "csv"
            elif req.format == "json":
                out_path = session.export_dir / f"{export_id}.json"
                cleanup.append(out_path)
                svc.parquet_to_json(pq_path, out_path)
                media_type = "application/json"
                ext = "json"
            else:
                media_type = "application/vnd.apache.parquet"
                ext = "parquet"
        except ExportWriteError as exc:
            _cleanup_paths(*cleanup)
            raise http_error(500, "Export failed while writing output", exc) from exc
        except duckdb.Error as exc:
            _cleanup_paths(*cleanup)
            raise http_error(400, "Export query failed", exc) from exc
        except Exception as exc:
            _cleanup_paths(*cleanup)
            raise http_error(500, "Export conversion failed", exc) from exc

        return FileResponse(
            path=str(out_path),
            media_type=media_type,
            filename=f"{safe_stem}.{ext}",
            background=BackgroundTask(_cleanup_paths, *cleanup),
        )

    @app.post("/datasets/sync-parquet")
    def sync_datasets_parquet(force: bool = Query(default=False)) -> dict[str, Any]:
        try:
            registry = session.registry
            current_version = registry.version
            notebook_data_dir = session.notebook_data_dir
            if not force and session.last_synced_version == current_version:
                cached = _load_valid_manifest(notebook_data_dir)
                if cached is not None:
                    return {"datasets": cached, "count": len(cached)}

            ensure_private_dir(notebook_data_dir, strict_ownership=False)
            keep_paths: set[Path] = set()
            synced_entries: list[dict[str, Any]] = []

            for ds in registry.list():
                schema_part = sanitize_ident(ds.schema_name).lower() or "imported"
                table_part = sanitize_ident(ds.table.split(".")[-1]).lower() or "dataset"
                schema_dir = notebook_data_dir / schema_part
                ensure_private_dir(schema_dir, strict_ownership=False)
                tmp_path = schema_dir / f".{table_part}.{uuid.uuid4().hex}.tmp.parquet"
                dest_path = schema_dir / f"{table_part}.parquet"
                try:
                    session.engine.export_parquet(session.engine.table_select_sql(ds.table), tmp_path)
                    os.chmod(tmp_path, 0o600)
                    os.replace(tmp_path, dest_path)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                keep_paths.add(dest_path.resolve())
                parts = ds.table.split(".")
                short = ".".join(parts[1:]) if len(parts) == 3 else ds.table
                synced_entries.append(
                    {
                        "short_table": short,
                        "schema_name": ds.schema_name,
                        "table_name": table_part,
                        "relative_path": f"_studio_data/{schema_part}/{table_part}.parquet",
                        "row_count": ds.row_count,
                        "columns": [{"name": c.name, "type": c.type} for c in ds.columns],
                    }
                )

            # Remove stale parquet files no longer backed by registered datasets.
            for existing in list(notebook_data_dir.rglob("*.parquet")):
                if existing.is_symlink() or existing.resolve() not in keep_paths:
                    existing.unlink(missing_ok=True)

            # Remove empty schema subdirectories bottom-up.
            subdirs = sorted(
                (d for d in notebook_data_dir.rglob("*") if d.is_dir() and not d.is_symlink()),
                reverse=True,
            )
            for subdir in subdirs:
                try:
                    subdir.rmdir()
                except OSError:
                    pass

            manifest_path = notebook_data_dir / "manifest.json"
            _write_private_file(manifest_path, json.dumps({"datasets": synced_entries}, indent=2) + "\n")
            session.last_synced_version = current_version
            return {"datasets": synced_entries, "count": len(synced_entries)}
        except Exception as exc:
            raise http_error(500, "Could not sync datasets for notebooks", exc) from exc

    @app.post("/session/reset")
    def reset_session() -> dict[str, Any]:
        session.seed()
        return {"datasets": _all_dtos()}

    # ------------------------------------------------------------------
    # PDF extraction & AI schema rationalization routes
    # ------------------------------------------------------------------

    @app.get("/pdf")
    def list_pdfs() -> dict[str, Any]:
        return {"documents": session.pdfs.list(), "providers": pdf_svc.provider_status()}

    @app.get("/pdf/providers")
    def pdf_providers() -> dict[str, Any]:
        return {"providers": pdf_svc.provider_status()}

    @app.post("/pdf/extract")
    async def extract_pdf_upload(
        file: UploadFile = File(...),
        ocr: pdf_svc.OCRMode = Form(default="auto"),
        dpi: int = Form(default=200, ge=72, le=300),
        password: str | None = Form(default=None),
    ) -> dict[str, Any]:
        safe_name = _safe_basename(file.filename or "document.pdf")
        if Path(safe_name).suffix.lower() not in pdf_svc.ALLOWED_PDF_EXTENSIONS:
            raise HTTPException(status_code=400, detail="Only .pdf files are supported for PDF extraction.")

        doc_id = session.pdfs.new_doc_id()
        uploads_dir = session.pdf_dir / "uploads"
        assets_dir = session.pdf_dir / "assets" / doc_id
        uploads_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        dest = uploads_dir / f"{doc_id}.pdf"

        written = 0
        max_bytes = session.settings.max_upload_bytes
        head = b""
        try:
            with dest.open("wb") as fh:
                while True:
                    chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                    if not chunk:
                        break
                    if not head:
                        head = chunk[:8]
                    written += len(chunk)
                    if written > max_bytes:
                        raise HTTPException(status_code=413, detail="Uploaded PDF exceeds size limit.")
                    fh.write(chunk)
            if written == 0 or not head.startswith(pdf_svc.PDF_MAGIC):
                raise HTTPException(status_code=400, detail="Uploaded file is not a valid PDF document.")
            dest.chmod(0o600)

            extracted = pdf_svc.extract_pdf(
                dest,
                assets_dir,
                session.parquet_dir,
                original_filename=safe_name,
                ocr=ocr,
                dpi=dpi,
                password=password,
            )
            ds = session.registry.add_from_parquet(
                safe_name,
                "pdf",
                extracted.elements_parquet,
                schema_name="documents",
                force_text=False,
            )
            parts = ds.table.split(".")
            short_table = ".".join(parts[1:]) if len(parts) == 3 else ds.table
            rec = PDFRecord(
                doc_id=doc_id,
                filename=safe_name,
                pdf_path=dest,
                asset_dir=assets_dir,
                doc=extracted.doc,
                summary=extracted.summary,
                page_files=extracted.page_files,
                figure_files=extracted.figure_files,
                elements_dataset_id=ds.id,
                elements_table=short_table,
            )
            session.pdfs.add(rec)
        except HTTPException:
            dest.unlink(missing_ok=True)
            pdf_svc.cleanup_artifact_paths([assets_dir])
            raise
        except Exception as exc:
            dest.unlink(missing_ok=True)
            pdf_svc.cleanup_artifact_paths([assets_dir])
            raise http_error(400, f"Could not extract {safe_name}", exc) from exc

        return {
            "document": rec.to_detail_dto(),
            "documents": session.pdfs.list(),
            "datasets": _all_dtos(),
            "providers": pdf_svc.provider_status(),
        }

    @app.get("/pdf/{doc_id}")
    def get_pdf_detail(doc_id: str) -> dict[str, Any]:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")
        return {
            "document": rec.to_detail_dto(),
            "documents": session.pdfs.list(),
            "providers": pdf_svc.provider_status(),
        }

    @app.delete("/pdf/{doc_id}")
    def delete_pdf(doc_id: str) -> dict[str, Any]:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.remove(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")
        if rec.elements_dataset_id:
            session.registry.remove(rec.elements_dataset_id)
        return {
            "documents": session.pdfs.list(),
            "datasets": _all_dtos(),
            "providers": pdf_svc.provider_status(),
        }

    @app.get("/pdf/{doc_id}/page/{page_num}")
    def get_pdf_page_image(doc_id: str, page_num: int) -> FileResponse:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")
        img_path = rec.page_files.get(page_num)
        if img_path is None or not img_path.exists():
            raise HTTPException(status_code=404, detail="Rendered page preview not available.")
        return FileResponse(path=str(img_path), media_type="image/png")

    @app.get("/pdf/{doc_id}/figure/{filename}")
    def get_pdf_figure_image(doc_id: str, filename: str) -> FileResponse:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")
        img_path = rec.figure_files.get(filename)
        if img_path is None or not img_path.exists():
            raise HTTPException(status_code=404, detail="Extracted figure image not found.")
        return FileResponse(path=str(img_path), media_type="image/png")

    @app.post("/pdf/{doc_id}/tables/{table_idx}/ingest")
    def ingest_pdf_table(doc_id: str, table_idx: int) -> dict[str, Any]:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")
        tables = rec.doc.tables
        if table_idx < 0 or table_idx >= len(tables):
            raise HTTPException(status_code=404, detail="Table index out of range.")
        try:
            pq_path = pdf_svc.table_to_parquet(tables[table_idx], session.parquet_dir)
            stem = Path(rec.filename).stem
            ds = session.registry.add_from_parquet(
                f"{stem}_table_{table_idx + 1}.pdf",
                "pdf",
                pq_path,
                schema_name="documents",
                force_text=True,
            )
        except Exception as exc:
            raise http_error(400, "Could not load extracted table into DuckDB", exc) from exc
        return {"dataset": _to_dto(ds).model_dump(), "datasets": _all_dtos()}

    @app.get("/pdf/{doc_id}/export")
    def export_pdf(
        doc_id: str,
        fmt: pdf_svc.PDFExportFormat = Query(default="markdown", alias="format"),
    ) -> FileResponse:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")
        stem = _SAFE_FILENAME_RE.sub("_", Path(rec.filename).stem).strip("._") or "document"
        try:
            out_path, media_type, download_name, cleanup = pdf_svc.export_pdf_artifact(
                rec.doc,
                fmt,
                session.export_dir,
                stem,
                pdf_path=rec.pdf_path,
                ocr=rec.summary.get("ocr", "auto"),
                dpi=int(rec.summary.get("dpi", 200)),
                page_files=rec.page_files,
                figure_files=rec.figure_files,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise http_error(500, "Could not export PDF artifact", exc) from exc
        return FileResponse(
            path=str(out_path),
            media_type=media_type,
            filename=download_name,
            background=BackgroundTask(pdf_svc.cleanup_artifact_paths, cleanup),
        )

    @app.post("/pdf/{doc_id}/rationalize")
    def rationalize_pdf(doc_id: str, req: RationalizeRequest) -> dict[str, Any]:
        if not _STAGED_ID_RE.match(doc_id):
            raise HTTPException(status_code=400, detail="Invalid PDF document id.")
        rec = session.pdfs.get(doc_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="PDF document not found.")

        fields = [
            pdf_svc.SchemaFieldSpec(
                name=f.name,
                field_type=f.field_type,
                required=f.required,
                is_key=f.is_key,
                description=f.description,
            )
            for f in req.fields
        ]
        try:
            providers = [
                pdf_svc.build_provider(
                    pdf_svc.ProviderSpec(
                        provider=req.provider,
                        model=req.model,
                        api_key=req.api_key,
                        base_url=req.base_url,
                        thinking_level=req.thinking_level or None,
                    )
                )
            ]
            if req.secondary_provider:
                providers.append(
                    pdf_svc.build_provider(
                        pdf_svc.ProviderSpec(
                            provider=req.secondary_provider,
                            model=req.secondary_model,
                            api_key=req.secondary_api_key,
                            base_url=req.secondary_base_url,
                            thinking_level=req.thinking_level or None,
                        )
                    )
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            payload, out_parquet = pdf_svc.run_rationalization(
                rec.doc,
                session.parquet_dir,
                schema_name=req.schema_name,
                fields=fields,
                prompt=req.prompt,
                providers=providers,
                multimodal=req.multimodal,
                include_disputed=req.include_disputed,
                timeout_s=req.timeout_s,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RationalizationError as exc:
            # datagrunt guarantees credentials never enter RationalizationError messages.
            safe_msg = re.sub(r"(?<!:/)/(?:home|usr|tmp|var|etc|Users|private|opt|root)/[^\s'\"]+", "<path>", str(exc))
            raise HTTPException(status_code=400, detail=safe_msg[:360]) from exc
        except Exception as exc:
            raise http_error(400, "Rationalization failed", exc) from exc

        dataset_dto: dict[str, Any] | None = None
        if out_parquet is not None:
            target_stem = (req.table_name or "").strip() or f"{Path(rec.filename).stem}_rationalized"
            ds = session.registry.add_from_parquet(
                target_stem,
                "rationalized",
                out_parquet,
                schema_name="rationalized",
                force_text=False,
            )
            dataset_dto = _to_dto(ds).model_dump()
            payload["dataset"] = dataset_dto

        rec.last_rationalization = payload
        return {
            "result": payload,
            "dataset": dataset_dto,
            "datasets": _all_dtos(),
            "documents": session.pdfs.list(),
        }

    return app
