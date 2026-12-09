# Datagrunt Studio

[![CI](https://github.com/pmgraham/datagrunt-studio/actions/workflows/ci.yml/badge.svg)](https://github.com/pmgraham/datagrunt-studio/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A fast, local-first tabular workbench for exploring, cleaning, joining, and exporting **CSV, TSV, Excel, and Parquet** files in your browser. Built with a **Go + `templ` + HTMX + Tailwind CSS** web server backed by a managed **Python worker** wrapping [Datagrunt](https://github.com/pmgraham/datagrunt) and DuckDB.

## Architecture

- **Go web server (`cmd/studio`, `internal/`)**: Serves the full UI, HTMX HTML fragments, strict CSP/CSRF/upload security middleware, pure Go Clean/Join SQL & Python code generation, and manages the Python worker lifecycle.
- **Managed Python worker (`worker/`)**: Runs strictly on loopback (`127.0.0.1:<ephemeral>`) behind a random per-launch `X-Worker-Token`. Wraps `datagrunt` for lossless file loading/conversion and a sandboxed DuckDB session engine (`enable_external_access=false`).
- **Zero Node.js runtime**: Embedded Tailwind CSS (`app.css`) and vendored HTMX (`htmx.min.js`) ship inside the compiled Go binary via `go:embed`.

## Run Locally

**Prerequisites:** Go 1.24+, [uv](https://docs.astral.sh/uv/) (manages Python 3.11+)

```bash
make worker-sync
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
