"""PDF extraction (PDFReader/PDFWriter) and AI schema rationalization (datagrunt.rationalize)."""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import keyword
import logging
import os
import re
import shutil
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

import polars as pl
from datagrunt.pdf import PDFDocument, PDFReader, PDFWriter
from datagrunt.pdf.codec import document_to_json
from datagrunt.pdf.elements import BulletList, Figure, Heading, KeyValue, Paragraph, Table
from datagrunt.rationalization import (
    AnthropicProvider,
    GeminiProvider,
    Key,
    ModelProvider,
    OpenAICompatibleProvider,
    RationalizedResult,
    rationalize,
)
from pydantic import BaseModel, Field, create_model

logger = logging.getLogger(__name__)

ALLOWED_PDF_EXTENSIONS = frozenset({".pdf"})
PDF_MAGIC = b"%PDF-"
MAX_SCHEMA_FIELDS = 50
_IDENT_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")

FieldTypeName = Literal["str", "int", "float", "bool", "date", "list_str"]
ProviderName = Literal["gemini", "anthropic", "openai", "ollama"]
OCRMode = Literal["auto", "always", "never"]
PDFExportFormat = Literal["markdown", "json", "jsonl", "csv", "parquet", "bundle", "page_images", "images"]

_FIELD_TYPE_MAP: dict[str, Any] = {
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "date": dt.date,
    "list_str": list[str],
}

_DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-4-hydrogen",
    "anthropic": "claude-sonnet-5-5",
    "openai": "gpt-6.2-sol",
    "ollama": "gemma4",
}


@dataclass(frozen=True)
class SchemaFieldSpec:
    name: str
    field_type: FieldTypeName = "str"
    required: bool = True
    is_key: bool = False
    description: str = ""


@dataclass(frozen=True)
class ProviderSpec:
    provider: ProviderName
    model: str = ""
    api_key: str | None = None
    base_url: str | None = None
    thinking_level: str | None = "LOW"


@dataclass
class ExtractedPDF:
    doc: PDFDocument
    filename: str
    ocr: OCRMode
    dpi: int
    elements_parquet: Path
    page_files: dict[int, Path]
    figure_files: dict[str, Path]
    summary: dict[str, Any]


def provider_status() -> dict[str, bool]:
    """Report which provider API keys / local endpoints are configured in server env."""
    return {
        "gemini": bool(os.environ.get("GEMINI_API_KEY", "").strip()),
        "anthropic": bool(os.environ.get("ANTHROPIC_API_KEY", "").strip()),
        "openai": bool(os.environ.get("OPENAI_API_KEY", "").strip()),
        "ollama": True,  # Local Ollama defaults to loopback http://127.0.0.1:11434/v1
    }


def _element_type_name(el: Any) -> str:
    if isinstance(el, Heading):
        return f"heading_h{el.level}"
    if isinstance(el, Paragraph):
        return "paragraph"
    if isinstance(el, KeyValue):
        return "key_value"
    if isinstance(el, Table):
        return "table"
    if isinstance(el, BulletList):
        return "list"
    if isinstance(el, Figure):
        return "figure"
    return type(el).__name__.lower()


def _element_preview_text(el: Any) -> str:
    if isinstance(el, (Heading, Paragraph)):
        return el.text[:240]
    if isinstance(el, KeyValue):
        return f"{el.key}: {el.value}"[:240]
    if isinstance(el, Table):
        cols = ", ".join(el.headers[:6])
        return f"Table ({len(el.rows)} rows x {len(el.headers)} cols): {cols}"[:240]
    if isinstance(el, BulletList):
        return "; ".join(el.items[:4])[:240]
    if isinstance(el, Figure):
        cap = f" — {el.caption}" if el.caption else ""
        return f"Figure {el.width_px}x{el.height_px}{cap}"[:240]
    return ""


def _parse_page_number_from_filename(path: Path) -> int | None:
    match = re.search(r"(\d+)", path.stem)
    if not match:
        return None
    return int(match.group(1))


def extract_pdf(
    pdf_path: Path,
    asset_dir: Path,
    parquet_dir: Path,
    *,
    original_filename: str,
    ocr: OCRMode = "auto",
    dpi: int = 200,
    password: str | None = None,
) -> ExtractedPDF:
    """Extract a PDF losslessly using Datagrunt PDFReader and render preview assets."""
    if not pdf_path.exists():
        raise FileNotFoundError("PDF upload not found.")
    with pdf_path.open("rb") as fh:
        head = fh.read(5)
    if not head.startswith(PDF_MAGIC):
        raise ValueError("Uploaded file is not a valid PDF document.")

    clamped_dpi = max(72, min(int(dpi), 300))
    clean_password = password if password else None

    reader = PDFReader(
        pdf_path,
        password=clean_password,
        ocr=ocr,
        dpi=clamped_dpi,
        workers=1,
    )
    try:
        doc = reader.document
        markdown = reader.to_markdown()
        df = reader.to_dataframe()
    finally:
        reader.close()

    parquet_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    elements_parquet = parquet_dir / f"pdf_elements_{uuid.uuid4().hex}.parquet"
    df.write_parquet(elements_parquet)
    elements_parquet.chmod(0o600)

    asset_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    pages_dir = asset_dir / "pages"
    figures_dir = asset_dir / "figures"
    pages_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    figures_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    writer = PDFWriter(
        pdf_path,
        password=clean_password,
        ocr=ocr,
        dpi=clamped_dpi,
        workers=1,
    )
    page_files: dict[int, Path] = {}
    try:
        rendered = writer.render_pages_as_images(pages_dir, dpi=min(clamped_dpi, 150))
        for idx, img_path in enumerate(sorted(rendered), start=1):
            pnum = _parse_page_number_from_filename(img_path) or idx
            page_files[pnum] = img_path
    except Exception as exc:
        logger.warning("Could not render page images for %s: %s", original_filename, exc)
        page_files = {}

    figure_files: dict[str, Path] = {}
    try:
        extracted_imgs = writer.extract_images(figures_dir, dedupe=True)
        for img_path in sorted(extracted_imgs):
            figure_files[img_path.name] = img_path
    except Exception as exc:
        logger.warning("Could not extract embedded images for %s: %s", original_filename, exc)
        figure_files = {}

    pages_summary: list[dict[str, Any]] = []
    elements_sample: list[dict[str, Any]] = []
    tables_summary: list[dict[str, Any]] = []
    figures_summary: list[dict[str, Any]] = []
    hidden_count = 0
    total_elements = 0

    for page in doc.pages:
        page_hidden = sum(1 for el in page.elements if getattr(el, "hidden_reasons", ()))
        hidden_count += page_hidden
        total_elements += len(page.elements)
        pages_summary.append(
            {
                "page_number": page.page_number,
                "width_pt": round(float(page.width_pt), 1),
                "height_pt": round(float(page.height_pt), 1),
                "status": str(page.status),
                "route": str(page.route),
                "element_count": len(page.elements),
                "hidden_count": page_hidden,
                "has_preview": page.page_number in page_files,
                "warnings": list(page.warnings),
                "image_only_reasons": list(page.image_only_reasons),
                "error": page.error,
            }
        )
        for el in page.elements:
            if len(elements_sample) < 250:
                elements_sample.append(
                    {
                        "element_id": el.element_id,
                        "type": _element_type_name(el),
                        "page_number": el.page_number,
                        "reading_order": el.reading_order,
                        "scope_path": list(el.scope_path),
                        "text": _element_preview_text(el),
                        "hidden_reasons": list(getattr(el, "hidden_reasons", ())),
                    }
                )

    for idx, tbl in enumerate(doc.tables):
        tables_summary.append(
            {
                "index": idx,
                "element_id": tbl.element_id,
                "page_number": tbl.page_number,
                "extraction_method": str(tbl.extraction_method),
                "headers": list(tbl.headers),
                "rows": [list(r) for r in tbl.rows[:100]],
                "row_count": len(tbl.rows),
                "col_count": len(tbl.headers) if tbl.headers else (len(tbl.rows[0]) if tbl.rows else 0),
                "truncated": len(tbl.rows) > 100,
            }
        )

    fig_names = list(figure_files.keys())
    for idx, fig in enumerate(doc.figures):
        matched_name = ""
        if fig.sha256:
            sha_candidate = f"{fig.sha256}.png"
            if sha_candidate in figure_files:
                matched_name = sha_candidate
        if not matched_name and fig.image_path:
            candidate = Path(fig.image_path).name
            if candidate in figure_files:
                matched_name = candidate
        if not matched_name and fig.sha256:
            for fname in fig_names:
                if fname.startswith(fig.sha256[:16]):
                    matched_name = fname
                    break
        if not matched_name and idx < len(fig_names):
            matched_name = fig_names[idx]
        figures_summary.append(
            {
                "index": idx,
                "element_id": fig.element_id,
                "page_number": fig.page_number,
                "width_px": fig.width_px,
                "height_px": fig.height_px,
                "caption": fig.caption or "",
                "filename": matched_name,
            }
        )
    # Include any extracted image files that didn't align 1:1 with fig entries.
    seen_fig_files = {f["filename"] for f in figures_summary if f["filename"]}
    for fname in fig_names:
        if fname not in seen_fig_files:
            figures_summary.append(
                {
                    "index": len(figures_summary),
                    "element_id": fname,
                    "page_number": _parse_page_number_from_filename(Path(fname)) or 1,
                    "width_px": 0,
                    "height_px": 0,
                    "caption": "",
                    "filename": fname,
                }
            )

    meta = doc.metadata
    full_json = json.dumps(document_to_json(doc), indent=2, ensure_ascii=False)
    max_json_chars = 512 * 1024
    json_truncated = len(full_json) > max_json_chars
    json_preview = full_json[:max_json_chars] if json_truncated else full_json

    summary: dict[str, Any] = {
        "filename": original_filename,
        "title": meta.title or "",
        "author": meta.author or "",
        "sha256": meta.sha256[:16],
        "ocr": ocr,
        "dpi": clamped_dpi,
        "page_count": meta.page_count,
        "element_count": total_elements,
        "table_count": len(tables_summary),
        "figure_count": len(figures_summary),
        "hidden_element_count": hidden_count,
        "degraded_page_count": len(doc.degraded_pages),
        "pages": pages_summary,
        "tables": tables_summary,
        "figures": figures_summary,
        "elements": elements_sample,
        "elements_truncated": total_elements > len(elements_sample),
        "markdown": markdown,
        "json_text": json_preview,
        "json_truncated": json_truncated,
    }

    return ExtractedPDF(
        doc=doc,
        filename=original_filename,
        ocr=ocr,
        dpi=clamped_dpi,
        elements_parquet=elements_parquet,
        page_files=page_files,
        figure_files=figure_files,
        summary=summary,
    )


def table_to_parquet(table: Table, parquet_dir: Path) -> Path:
    """Serialize one extracted PDF Table into a Parquet file for DuckDB ingestion."""
    parquet_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    width = len(table.headers) if table.headers else (max((len(r) for r in table.rows), default=0))
    if width == 0:
        raise ValueError("Selected table has no columns.")

    raw_headers = list(table.headers) if table.headers else [f"col_{i + 1}" for i in range(width)]
    while len(raw_headers) < width:
        raw_headers.append(f"col_{len(raw_headers) + 1}")

    seen: dict[str, int] = {}
    unique_headers: list[str] = []
    for i, h in enumerate(raw_headers[:width]):
        base = h.strip() or f"col_{i + 1}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        unique_headers.append(base if count == 1 else f"{base}_{count}")

    columns: dict[str, list[str]] = {name: [] for name in unique_headers}
    for row in table.rows:
        padded = list(row[:width]) + [""] * max(0, width - len(row))
        for name, cell in zip(unique_headers, padded, strict=True):
            columns[name].append("" if cell is None else str(cell))

    df = pl.DataFrame(columns, schema={name: pl.String for name in unique_headers})
    out_path = parquet_dir / f"pdf_table_{uuid.uuid4().hex}.parquet"
    df.write_parquet(out_path)
    out_path.chmod(0o600)
    return out_path


def export_pdf_artifact(
    doc: PDFDocument,
    fmt: PDFExportFormat,
    export_dir: Path,
    stem: str,
    *,
    pdf_path: Path | None = None,
    ocr: OCRMode = "auto",
    dpi: int = 200,
    page_files: dict[int, Path] | None = None,
    figure_files: dict[str, Path] | None = None,
) -> tuple[Path, str, str, list[Path]]:
    """Write a lossless PDF export via PDFWriter. Returns (path, media_type, download_name, cleanup_paths)."""
    export_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    writer = PDFWriter(doc)
    eid = uuid.uuid4().hex
    cleanup: list[Path] = []

    if fmt == "markdown":
        out = export_dir / f"{eid}.md"
        writer.write_markdown(out)
        cleanup.append(out)
        return out, "text/markdown; charset=utf-8", f"{stem}.md", cleanup
    if fmt == "json":
        out = export_dir / f"{eid}.json"
        writer.write_json(out)
        cleanup.append(out)
        return out, "application/json", f"{stem}.json", cleanup
    if fmt == "jsonl":
        out = export_dir / f"{eid}.jsonl"
        writer.write_jsonl(out)
        cleanup.append(out)
        return out, "application/x-ndjson", f"{stem}.jsonl", cleanup
    if fmt == "csv":
        out = export_dir / f"{eid}.csv"
        writer.write_csv(out)
        cleanup.append(out)
        return out, "text/csv; charset=utf-8", f"{stem}.csv", cleanup
    if fmt == "parquet":
        out = export_dir / f"{eid}.parquet"
        writer.write_parquet(out)
        cleanup.append(out)
        return out, "application/vnd.apache.parquet", f"{stem}.parquet", cleanup
    if fmt == "page_images":
        files = sorted((page_files or {}).items())
        if not files:
            raise ValueError("No rendered page images available for this PDF.")
        zip_path = export_dir / f"{eid}_pages.zip"
        cleanup.append(zip_path)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for pnum, img_path in files:
                if img_path.exists():
                    zf.write(img_path, arcname=f"page_{pnum:04d}.png")
        return zip_path, "application/zip", f"{stem}_page_images.zip", cleanup
    if fmt == "images":
        files = sorted((figure_files or {}).items())
        if not files:
            raise ValueError("No embedded images were extracted from this PDF.")
        zip_path = export_dir / f"{eid}_images.zip"
        cleanup.append(zip_path)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fname, img_path in files:
                if img_path.exists():
                    zf.write(img_path, arcname=fname)
        return zip_path, "application/zip", f"{stem}_images.zip", cleanup
    if fmt == "bundle":
        if pdf_path is None or not pdf_path.exists():
            raise ValueError("Source PDF is unavailable for bundle export.")
        bundle_writer = PDFWriter(pdf_path, ocr=ocr, dpi=dpi, workers=1)
        bundle_dir = export_dir / f"bundle_{eid}"
        zip_path = export_dir / f"{eid}.zip"
        cleanup.extend([bundle_dir, zip_path])
        bundle_writer.write_bundle(bundle_dir, overwrite=True, include_images=True, render_pages=True)
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for item in sorted(bundle_dir.rglob("*")):
                if item.is_file():
                    zf.write(item, arcname=item.relative_to(bundle_dir))
        return zip_path, "application/zip", f"{stem}_bundle.zip", cleanup

    raise ValueError(f"Unsupported PDF export format: {fmt!r}")


def cleanup_artifact_paths(paths: list[Path]) -> None:
    for p in paths:
        try:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
        except OSError:
            pass


def build_dynamic_schema(schema_name: str, fields: list[SchemaFieldSpec]) -> type[BaseModel]:
    """Compile validated UI field specs into a typed Pydantic BaseModel without eval/exec."""
    if not fields:
        raise ValueError("Define at least one schema field before running rationalization.")
    if len(fields) > MAX_SCHEMA_FIELDS:
        raise ValueError(f"Schema cannot exceed {MAX_SCHEMA_FIELDS} fields.")

    clean_class_name = re.sub(r"[^a-zA-Z0-9_]", "", schema_name or "ExtractedRecord") or "ExtractedRecord"
    if clean_class_name[0].isdigit():
        clean_class_name = f"Record_{clean_class_name}"

    model_fields: dict[str, tuple[Any, Any]] = {}
    seen: set[str] = set()
    for spec in fields:
        name = spec.name.strip()
        if not _IDENT_RE.match(name):
            raise ValueError(f"Invalid field name {name!r}: use letters, digits, and underscores only.")
        if keyword.iskeyword(name) or name.startswith("__") or name in {"model_config", "model_fields"}:
            raise ValueError(f"Field name {name!r} is reserved.")
        if name in seen:
            raise ValueError(f"Duplicate field name {name!r}.")
        seen.add(name)

        base_type = _FIELD_TYPE_MAP.get(spec.field_type)
        if base_type is None:
            raise ValueError(f"Unsupported field type {spec.field_type!r} for {name!r}.")

        if spec.is_key and spec.field_type == "list_str":
            raise ValueError(f"Key field {name!r} must be a scalar type, not list_str.")

        ann_type: Any = base_type
        if not spec.required and not spec.is_key:
            ann_type = base_type | None
        if spec.is_key:
            ann_type = Annotated[ann_type, Key]

        desc = spec.description.strip()[:240] or None
        if spec.required or spec.is_key:
            field_info = Field(description=desc)
        else:
            field_info = Field(default=None, description=desc)

        model_fields[name] = (ann_type, field_info)

    return create_model(clean_class_name, **model_fields)  # type: ignore[call-overload]


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _normalize_ollama_url(raw: str | None) -> str:
    url = (raw or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434/v1").strip()
    if not url:
        url = "http://127.0.0.1:11434/v1"
    if any(ch.isspace() or ord(ch) < 0x20 for ch in url):
        raise ValueError("Invalid Ollama base URL.")
    if "://" not in url:
        url = f"http://{url}"
    parsed = urlparse(url)
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid Ollama base URL port.") from exc
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"} or not host:
        raise ValueError("Invalid Ollama base URL.")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("Ollama base URL must not include userinfo credentials.")
    if parsed.query or "?" in url or parsed.fragment or "#" in url or parsed.params:
        raise ValueError("Ollama base URL must not include query parameters or fragments.")
    if parsed.scheme == "http":
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(
                "Ollama base URL over plain HTTP must target localhost/127.0.0.1; use HTTPS for remote hosts."
            )
    else:
        if "%" in host:
            raise ValueError("Ollama HTTPS URL cannot target a scoped IPv6 address.")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None:
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped
            if (
                not ip.is_global
                or ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_multicast
                or ip.is_reserved
                or ip.is_unspecified
            ):
                raise ValueError("Ollama HTTPS URL cannot target private, loopback, or link-local IP addresses.")
    clean = url.rstrip("/")
    if not clean.endswith("/v1"):
        clean = f"{clean}/v1"
    return clean


def build_provider(spec: ProviderSpec) -> ModelProvider:
    """Construct a Datagrunt rationalization ModelProvider without leaking credentials."""
    model = spec.model.strip() or _DEFAULT_MODELS[spec.provider]
    key = (spec.api_key or "").strip() or None

    if spec.provider == "gemini":
        resolved_key = key or os.environ.get("GEMINI_API_KEY", "").strip() or None
        if not resolved_key:
            raise ValueError("Gemini requires an API key (enter one in the form or set GEMINI_API_KEY).")
        tl = (spec.thinking_level or "").strip().upper()
        thinking = tl if tl in {"LOW", "MEDIUM", "HIGH"} else None
        return GeminiProvider(model, api_key=resolved_key, thinking_level=thinking)

    if spec.provider == "anthropic":
        resolved_key = key or os.environ.get("ANTHROPIC_API_KEY", "").strip() or None
        if not resolved_key:
            raise ValueError("Anthropic requires an API key (enter one in the form or set ANTHROPIC_API_KEY).")
        return AnthropicProvider(model, api_key=resolved_key)

    if spec.provider == "openai":
        resolved_key = key or os.environ.get("OPENAI_API_KEY", "").strip() or None
        if not resolved_key:
            raise ValueError("OpenAI requires an API key (enter one in the form or set OPENAI_API_KEY).")
        return OpenAICompatibleProvider.openai(model, api_key=resolved_key)

    if spec.provider == "ollama":
        base_url = _normalize_ollama_url(spec.base_url)
        return OpenAICompatibleProvider.ollama(model, base_url=base_url)

    raise ValueError(f"Unsupported provider {spec.provider!r}.")


def _stringify_reason(reason: Any) -> str:
    if isinstance(reason, str):
        return reason
    code = getattr(reason, "code", None) or getattr(reason, "reason", None)
    detail = getattr(reason, "detail", None) or getattr(reason, "message", None)
    if code and detail:
        return f"{code}: {detail}"
    if code:
        return str(code)
    return str(reason)


def _serialize_rationalized_result(result: RationalizedResult[Any]) -> dict[str, Any]:
    items_out: list[dict[str, Any]] = []
    for item in result.items:
        rec_dict = item.record.model_dump(mode="json") if item.record is not None else None
        sources_out = [
            {
                "page_number": int(src.page_number),
                "element_id": str(src.element_id),
                "scope_path": [str(p) for p in src.scope_path],
            }
            for src in item.sources
        ]
        items_out.append(
            {
                "status": str(item.status),
                "key": list(item.key) if item.key is not None else None,
                "record": rec_dict,
                "disputed_fields": [str(x) for x in item.disputed_fields],
                "grounding_quotes": [str(q) for q in item.grounding_quotes[:6]],
                "grounding_reasons": [_stringify_reason(r) for r in item.grounding_reasons],
                "sources": sources_out,
                "families": [str(f) for f in item.families],
            }
        )

    quarantined_out = [
        {
            "model_id": str(q.model_id),
            "unit_id": str(q.unit_id),
            "reason": _stringify_reason(q.reason),
            "error_message": str(q.error_message)[:240],
        }
        for q in result.quarantined
    ]
    failed_out = [
        {
            "unit_id": str(f.unit_id),
            "model_id": str(f.model_id),
            "error": str(f.error)[:240],
        }
        for f in result.failed_units
    ]
    skipped_out = [
        {
            "unit_id": str(s.unit_id),
            "reason": _stringify_reason(s.reason),
            "page_numbers": [int(p) for p in s.page_numbers],
        }
        for s in result.skipped_units
    ]

    return {
        "record_count": len(result.records),
        "needs_review_count": len(result.needs_review),
        "quarantined_count": len(result.quarantined),
        "failed_unit_count": len(result.failed_units),
        "skipped_unit_count": len(result.skipped_units),
        "items": items_out,
        "quarantined": quarantined_out,
        "failed_units": failed_out,
        "skipped_units": skipped_out,
        "telemetry": result.telemetry.to_dict(),
    }


def run_rationalization(
    doc: PDFDocument,
    parquet_dir: Path,
    *,
    schema_name: str,
    fields: list[SchemaFieldSpec],
    prompt: str,
    providers: list[ModelProvider],
    multimodal: bool = True,
    include_disputed: bool = False,
    timeout_s: float = 90.0,
) -> tuple[dict[str, Any], Path | None]:
    """Execute datagrunt.rationalize() and materialize output records to Parquet for DuckDB."""
    clean_prompt = prompt.strip()
    if not clean_prompt:
        raise ValueError("Extraction prompt cannot be empty.")
    if not providers:
        raise ValueError("Configure at least one model provider.")

    schema_cls = build_dynamic_schema(schema_name, fields)
    distinct_families = {getattr(p, "model_family", "unknown") for p in providers}
    min_families = 2 if len(providers) >= 2 and len(distinct_families) >= 2 else 1

    result = rationalize(
        doc,
        schema=schema_cls,
        prompt=clean_prompt,
        models=providers,
        min_families=min_families,
        multimodal=multimodal,
        timeout_s=max(10.0, min(timeout_s, 300.0)),
    )

    payload = _serialize_rationalized_result(result)
    payload["schema_name"] = schema_cls.__name__
    payload["field_names"] = [f.name for f in fields]
    payload["min_families"] = min_families

    out_parquet: Path | None = None
    df = result.to_dataframe(include_disputed=include_disputed)
    if df.width > 0:
        parquet_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        out_parquet = parquet_dir / f"rationalized_{uuid.uuid4().hex}.parquet"
        df.write_parquet(out_parquet)
        out_parquet.chmod(0o600)

    return payload, out_parquet
