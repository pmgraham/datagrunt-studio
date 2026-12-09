# CLAUDE.md — the datagrunt-studio playbook

This file is the source of truth for **how we work on datagrunt-studio**.

Datagrunt Studio is a local-first web workbench for exploring, cleaning, joining, and exporting tabular data files (CSV, TSV, Excel, Parquet): a **Go web server** (`cmd/studio/`, `internal/`) rendering **`templ` + HTMX + Tailwind CSS** fragments, supervising a **managed Python worker** (`worker/studio_worker/`) that wraps `datagrunt` and DuckDB.

---

## First principles (non-negotiable)

- **Datagrunt loads losslessly; Studio transforms.** The `datagrunt` library's job is lossless load/parse and export conversion. All transforms, type casting, paging, and joins live in Studio's DuckDB layer (`worker/studio_worker/query_engine.py`) and pure Go SQL generator (`internal/sqlgen/`).
- **Never change the `datagrunt` library from this repo.** File an issue on `pmgraham/datagrunt` if an upstream library change is needed; bumping the pinned version in `worker/pyproject.toml` is fine.
- **Single-user local loopback app.** Bind `127.0.0.1` by default (`STUDIO_ALLOW_NON_LOOPBACK=1` only inside containers whose host port is published to `127.0.0.1`). Keep the Python worker internal on loopback with a random per-launch `X-Worker-Token`. Never leak server filesystem paths in user-facing errors.
- **Zero React/Node runtime.** Keep UI server-rendered with `templ` + HTMX and minimal progressive JS (`internal/ui/static/app.js`, zero `innerHTML`/`outerHTML`/`document.write`).

---

## Workflow

1. Track substantive changes as a labeled GitHub issue upfront (`gh issue create --label ...`).
2. Branch as `<type>/<kebab-case>` (`feature/...`, `refactor/...`, `fix/...`, `docs/...`, `chore/...`). Never commit source code straight to `main`.
3. Commit `go.sum`, generated `*_templ.go`, and compiled `internal/ui/static/app.css` so Go builds stay hermetic; keep `worker/uv.lock` untracked so users, containers, and CI resolve the latest `datagrunt` from PyPI.
4. Keep PRs clean (no scratch cruft; plans go in gitignored `docs/superpowers/`).

### Test gates — all must pass before merge
- `go vet ./...`
- `go test -race ./...`
- `cd worker && uv run pytest -q`
- `cd worker && uv run ruff check studio_worker tests && uv run ruff format --check .`
- `make smoke` (live loopback end-to-end check)

---

## Architecture map

- `cmd/studio/main.go` — CLI/server entrypoint and graceful shutdown.
- `internal/config/` — Loopback enforcement, `0700` XDG data dir, timeouts, upload limits.
- `internal/security/` — Strict nonce CSP headers, method allowlist + Origin/CSRF guard, token-bucket rate limiter, extension + magic-byte upload validator.
- `internal/sqlgen/` — Pure Go Clean/Join SQL compiler and Datagrunt + DuckDB Python snippet generator.
- `internal/worker/` — Managed Python worker supervisor (ephemeral loopback port + random bearer token) and typed streaming HTTP client.
- `internal/ui/` — `templ` components, embedded Tailwind CSS (`app.css`), vendored HTMX (`htmx.min.js`), progressive `app.js`.
- `internal/web/` — `net/http` handlers rendering full pages, HTMX fragments, OOB updates, and streaming exports.
- `worker/studio_worker/` — Slim FastAPI internal worker wrapping `datagrunt` (`datagrunt_service.py`), sandboxed DuckDB (`query_engine.py`), and `session_registry.py`.
