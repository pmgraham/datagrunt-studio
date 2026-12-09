"""Thin wrapper over Datagrunt for lossless CSV, Excel, and Parquet load/export.

Datagrunt's sole responsibility here is lossless file load/parse and format
conversion. All transforms, type casts, and joins run in DuckDB (`query_engine`).
"""

from __future__ import annotations

import shutil
import zipfile
from dataclasses import dataclass
from pathlib import Path

from datagrunt import CSVReader, CSVWriter, ExcelReader, ExcelWriter, ParquetReader, ParquetWriter

from studio_worker.config import DEFAULT_MAX_UNCOMPRESSED_BYTES

ALLOWED_EXTENSIONS = frozenset({".csv", ".tsv", ".xlsx", ".xls", ".parquet"})
_EXCEL_SUFFIXES = frozenset({".xlsx", ".xls"})
_ZIP_EXCEL_SUFFIXES = frozenset({".xlsx"})
_PARQUET_SUFFIXES = frozenset({".parquet"})


@dataclass(frozen=True)
class ParseResult:
    sheet: str | None
    parquet_path: Path


@dataclass(frozen=True)
class ReadOptions:
    """User-facing import options translated uniformly per reader."""

    skip_rows: int = 0
    has_header: bool = True

    @property
    def is_default(self) -> bool:
        return self.skip_rows == 0 and self.has_header


DEFAULT_READ_OPTIONS = ReadOptions()


def detect_source_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _EXCEL_SUFFIXES:
        return "excel"
    if suffix in _PARQUET_SUFFIXES:
        return "parquet"
    if suffix == ".tsv":
        return "tsv"
    return "csv"


def validate_xlsx_archive(path: Path, max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES) -> None:
    """Reject zip-bomb or path-traversal XLSX archives before reading."""
    if path.suffix.lower() not in _ZIP_EXCEL_SUFFIXES:
        return
    try:
        with zipfile.ZipFile(path, "r") as zf:
            total = 0
            for info in zf.infolist():
                member = Path(info.filename)
                if member.is_absolute() or ".." in member.parts:
                    raise ValueError("Archive contains unsafe member path")
                total += info.file_size
                if total > max_uncompressed_bytes:
                    raise ValueError("Uncompressed archive exceeds safety budget")
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid XLSX archive") from exc


def _excel_read_kwargs(options: ReadOptions) -> dict:
    if options.is_default:
        return {}
    if not options.has_header:
        kwargs: dict = {"has_header": False}
        if options.skip_rows:
            kwargs["read_options"] = {"skip_rows": options.skip_rows}
        return kwargs
    return {"read_options": {"header_row": options.skip_rows}}


def _csv_read_kwargs(options: ReadOptions) -> dict:
    if options.is_default:
        return {}
    return {"skip_rows": options.skip_rows, "has_header": options.has_header}


def _preview_dict(df_orig, df_norm, max_rows: int) -> dict:
    rows = [[str(x) if x is not None else "" for x in r] for r in df_orig.head(max_rows).rows()]
    return {
        "columns": list(df_orig.columns),
        "columns_normalized": list(df_norm.columns),
        "rows": rows,
    }


def _parquet_name(stem: str, sheet: str | None) -> str:
    safe = "".join(c if c.isalnum() else "_" for c in stem) or "dataset"
    suffix = f"__{''.join(c if c.isalnum() else '_' for c in sheet)}" if sheet else ""
    return f"{safe}{suffix}.parquet"


def list_excel_sheets(upload_path: Path, max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES) -> list[str]:
    validate_xlsx_archive(upload_path, max_uncompressed_bytes)
    return list(ExcelReader(str(upload_path)).sheets)


def _raw_line_preview(upload_path: Path, skip_rows: int, max_rows: int) -> dict:
    """Fallback preview for CSVs with ragged preamble lines so users can dial in skip_rows."""
    lines: list[list[str]] = []
    with upload_path.open("r", encoding="utf-8", errors="replace") as fh:
        for idx, line in enumerate(fh):
            if idx < skip_rows:
                continue
            lines.append([str(idx + 1), line.rstrip("\r\n")])
            if len(lines) >= max_rows:
                break
    return {
        "columns": ["line", "raw_text (adjust skip_rows)"],
        "columns_normalized": ["line", "raw_text"],
        "rows": lines,
    }


def preview_with_options(
    upload_path: Path,
    options: ReadOptions = DEFAULT_READ_OPTIONS,
    sheet: str | None = None,
    max_rows: int = 8,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
) -> dict:
    """Preview a CSV/TSV, Excel sheet, or Parquet file under the given read options."""
    suffix = upload_path.suffix.lower()
    if suffix in _EXCEL_SUFFIXES:
        validate_xlsx_archive(upload_path, max_uncompressed_bytes)
        kwargs = _excel_read_kwargs(options)
        df_orig = ExcelReader(str(upload_path), normalize_columns=False).get_sample(sheet=sheet, **kwargs)
        df_norm = ExcelReader(str(upload_path), normalize_columns=True).get_sample(sheet=sheet, **kwargs)
    elif suffix in _PARQUET_SUFFIXES:
        df_orig = ParquetReader(str(upload_path), normalize_columns=False).get_sample(n_rows=max_rows)
        df_norm = ParquetReader(str(upload_path), normalize_columns=True).get_sample(n_rows=max_rows)
    else:
        kwargs = _csv_read_kwargs(options)
        try:
            df_orig = CSVReader(str(upload_path), engine="polars", normalize_columns=False).to_dataframe(
                n_rows=max_rows, **kwargs
            )
            df_norm = CSVReader(str(upload_path), engine="polars", normalize_columns=True).to_dataframe(
                n_rows=max_rows, **kwargs
            )
        except Exception:
            return _raw_line_preview(upload_path, options.skip_rows, max_rows)
    return _preview_dict(df_orig, df_norm, max_rows)


def preview_file(
    upload_path: Path,
    max_rows: int = 8,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
) -> dict:
    suffix = upload_path.suffix.lower()
    if suffix in _EXCEL_SUFFIXES:
        sheets = list_excel_sheets(upload_path, max_uncompressed_bytes)
        sheet = sheets[0] if sheets else None
        return {
            "source_type": "excel",
            "sheets": sheets,
            **preview_with_options(
                upload_path,
                sheet=sheet,
                max_rows=max_rows,
                max_uncompressed_bytes=max_uncompressed_bytes,
            ),
        }
    return {
        "source_type": detect_source_type(upload_path),
        "sheets": None,
        **preview_with_options(
            upload_path,
            max_rows=max_rows,
            max_uncompressed_bytes=max_uncompressed_bytes,
        ),
    }


def parse_csv(
    upload_path: Path,
    parquet_dir: Path,
    normalize_columns: bool = False,
    options: ReadOptions = DEFAULT_READ_OPTIONS,
) -> ParseResult:
    parquet_dir.mkdir(parents=True, exist_ok=True)
    out = parquet_dir / _parquet_name(upload_path.stem, None)
    if options.is_default:
        CSVWriter(str(upload_path), normalize_columns=normalize_columns).write_parquet(str(out))
    else:
        df = CSVReader(str(upload_path), engine="polars", normalize_columns=normalize_columns).to_dataframe(
            **_csv_read_kwargs(options)
        )
        df.write_parquet(out)
    return ParseResult(sheet=None, parquet_path=out)


def parse_excel(
    upload_path: Path,
    parquet_dir: Path,
    sheets: list[str] | None = None,
    normalize_columns: bool = False,
    sheet_options: dict[str, ReadOptions] | None = None,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
) -> list[ParseResult]:
    validate_xlsx_archive(upload_path, max_uncompressed_bytes)
    parquet_dir.mkdir(parents=True, exist_ok=True)
    target_sheets = sheets if sheets else list_excel_sheets(upload_path, max_uncompressed_bytes)
    results: list[ParseResult] = []
    writer = ExcelWriter(str(upload_path), normalize_columns=normalize_columns)
    for sheet_name in target_sheets:
        out = parquet_dir / _parquet_name(upload_path.stem, sheet_name)
        opts = (sheet_options or {}).get(sheet_name, DEFAULT_READ_OPTIONS)
        writer.write_parquet(str(out), sheet=sheet_name, **_excel_read_kwargs(opts))
        results.append(ParseResult(sheet=sheet_name, parquet_path=out))
    return results


def parse_parquet(
    upload_path: Path,
    parquet_dir: Path,
    normalize_columns: bool = False,
) -> ParseResult:
    parquet_dir.mkdir(parents=True, exist_ok=True)
    out = parquet_dir / _parquet_name(upload_path.stem, None)
    if normalize_columns:
        df = ParquetReader(str(upload_path), normalize_columns=True).to_dataframe()
        df.write_parquet(out)
    else:
        shutil.copyfile(upload_path, out)
    return ParseResult(sheet=None, parquet_path=out)


def parquet_to_csv(parquet_path: Path, out_path: Path) -> Path:
    ParquetWriter(str(parquet_path)).write_csv(str(out_path))
    return out_path


def parquet_to_json(parquet_path: Path, out_path: Path) -> Path:
    ParquetWriter(str(parquet_path)).write_json(str(out_path))
    return out_path
