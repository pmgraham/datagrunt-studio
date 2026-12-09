# Datagrunt Studio

[![CI](https://github.com/pmgraham/datagrunt-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/pmgraham/datagrunt-studio/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A fast, local-first tabular and PDF workbench for exploring, extracting, rationalizing, cleaning, joining, and exporting **CSV, TSV, Excel, Parquet, and PDF** files in your browser. Built with a **Go + `templ` + HTMX + Tailwind CSS** web server backed by a managed **Python worker** wrapping [Datagrunt](https://github.com/pmgraham/datagrunt) and DuckDB.

## Architecture

- **Go web server (`cmd/studio`, `internal/`)**: Serves the full UI (Tabular SQL + PDF Studio workspaces), HTMX HTML fragments, strict CSP/CSRF/upload security middleware, pure Go Clean/Join SQL & Python code generation, and manages the Python worker lifecycle.
- **Managed Python worker (`worker/`)**: Runs strictly on loopback (`127.0.0.1:<ephemeral>`) behind a random per-launch `X-Worker-Token`. Wraps `datagrunt[pdf,rationalize]` for lossless tabular/PDF loading, AI schema rationalization (Gemini, Anthropic, OpenAI, Local Ollama, and optional 2-model consensus), and a sandboxed DuckDB session engine (`enable_external_access=false`).
- **Zero Node.js runtime**: Embedded Tailwind CSS (`app.css`) and vendored HTMX (`htmx.min.js`) ship inside the compiled Go binary via `go:embed`.

## PDF Extraction & AI Schema Rationalization

Switch to **PDF Studio** in the top bar to:

- **Extract PDFs deterministically** (`PDFReader`/`PDFWriter`): Configure OCR mode (`auto`, `always`, `never`), DPI, and optional password. Inspect rendered page previews, Markdown, extracted tables (with one-click load into DuckDB), structured elements (including `hidden_reasons` alerts), and extracted figures. Export Markdown, JSON, JSONL, CSV, Parquet, or a verified Bundle (`.zip`).
- **Rationalize PDFs with typed schemas** (`datagrunt.rationalize`): Build Pydantic schemas visually (or start from built-in Invoice, Contract, and Financial KPI presets), run single-model or 2-model cross-family consensus across Gemini, Anthropic, OpenAI, or local Ollama, inspect element-level provenance citations, and query results directly in DuckDB (`documents.*` and `rationalized.*`).

## Run Locally

**Prerequisites:** Go 1.24+, [uv](https://docs.astral.sh/uv/) (manages Python 3.11+)

```bash
make worker-sync
make setup    # optional: configure AI provider API keys in private 0600 providers.env
make dev
```

Open http://127.0.0.1:3000. The Go server automatically starts and stops the Python worker for you.

## Run with Containers

`make up` builds a single container image (Go binary + `uv`/Python worker together) and publishes **only** `127.0.0.1:3000`:

```bash
make up       # build and start container (Apple Container on macOS or Docker Compose)
make logs     # follow container logs
make status   # check container status
make down     # stop and remove container
```

## Development & Test Gates

```bash
make test     # Go (-race) + Python worker pytest
make lint     # go vet + ruff check & format check
make smoke    # build binary and run live loopback smoke test
make templ    # regenerate *_templ.go after editing .templ files
make css      # rebuild internal/ui/static/app.css with Tailwind standalone CLI
```

## Security

Datagrunt Studio binds to `127.0.0.1` by default, stores session files in a `0700` XDG data directory, sandboxes DuckDB (`enable_external_access=false`, `lock_configuration=true`), enforces strict CSP (`script-src 'self' 'nonce-...'`), CSRF tokens + `Sec-Fetch-Site`/`Origin` checks, and magic-byte upload validation. See [SECURITY.md](SECURITY.md) for reporting vulnerabilities.
