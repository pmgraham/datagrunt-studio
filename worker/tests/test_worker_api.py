"""Worker API, Datagrunt ingest, DuckDB paging/cast/export, and auth tests."""

from __future__ import annotations

from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from studio_worker.config import Settings
from studio_worker.main import create_app

FIXTURES = Path(__file__).parent / "fixtures"
SEED_DIR = Path(__file__).resolve().parent.parent.parent / "seed"
TOKEN = "test-worker-secret-token-1234567890"


@pytest.fixture
def client(tmp_path: Path) -> TestClient:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    settings = Settings(data_dir=data_dir, seed_dir=SEED_DIR, worker_token=TOKEN)
    app = create_app(settings=settings)
    with TestClient(app) as tc:
        yield tc
    app.state.session.close()


def _headers() -> dict[str, str]:
    return {"X-Worker-Token": TOKEN}


def test_health_and_token_auth(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    assert client.get("/datasets").status_code == 401
    assert client.get("/datasets", headers={"X-Worker-Token": "wrong"}).status_code == 401

    res = client.get("/datasets", headers=_headers())
    assert res.status_code == 200
    names = {d["name"] for d in res.json()["datasets"]}
    assert "raw_sales_data.csv" in names
    assert "region_master.csv" in names
    assert "q4_forecast.xlsx" in names


def test_stage_preview_confirm_csv_with_preamble(client: TestClient) -> None:
    preamble = (FIXTURES / "preamble.csv").read_bytes()
    stage = client.post(
        "/datasets/stage",
        headers=_headers(),
        files={"files": ("preamble.csv", preamble, "text/csv")},
    )
    assert stage.status_code == 200
    entry = stage.json()["files"][0]
    staged_id = entry["staged_id"]

    # Re-preview skipping 3 preamble lines (Quarterly Report / Generated / blank)
    reprev = client.post(
        f"/datasets/staged/{staged_id}/preview",
        headers=_headers(),
        json={"skip_rows": 3, "has_header": True},
    )
    assert reprev.status_code == 200
    assert reprev.json()["columns"] == ["name", "amount"]

    confirm = client.post(
        "/datasets/confirm",
        headers=_headers(),
        json={
            "items": [
                {
                    "staged_id": staged_id,
                    "filename": "preamble.csv",
                    "normalize_columns": True,
                    "force_text": True,
                    "skip_rows": 3,
                    "has_header": True,
                }
            ]
        },
    )
    assert confirm.status_code == 200
    assert len(confirm.json()["imported_ids"]) == 1


def test_stage_and_confirm_parquet_and_excel(client: TestClient, tmp_path: Path) -> None:
    # Create a small parquet fixture
    pq_file = tmp_path / "metrics.parquet"
    con = duckdb.connect(":memory:")
    con.execute(
        f"COPY (SELECT 1 AS id, 'alpha' AS label UNION ALL SELECT 2, 'beta') TO '{pq_file.as_posix()}' (FORMAT PARQUET)"
    )
    con.close()

    stage = client.post(
        "/datasets/stage",
        headers=_headers(),
        files=[
            ("files", ("metrics.parquet", pq_file.read_bytes(), "application/octet-stream")),
            ("files", ("two_sheets.xlsx", (FIXTURES / "two_sheets.xlsx").read_bytes(), "application/octet-stream")),
        ],
    )
    assert stage.status_code == 200
    files = stage.json()["files"]
    assert len(files) == 2
    assert files[0]["source_type"] == "parquet"
    assert files[1]["source_type"] == "excel"
    assert len(files[1]["sheets"]) == 2

    confirm = client.post(
        "/datasets/confirm",
        headers=_headers(),
        json={
            "items": [
                {
                    "staged_id": files[0]["staged_id"],
                    "filename": "metrics.parquet",
                    "force_text": False,
                },
                {
                    "staged_id": files[1]["staged_id"],
                    "filename": "two_sheets.xlsx",
                    "sheets": files[1]["sheets"][:1],
                },
            ]
        },
    )
    assert confirm.status_code == 200
    assert len(confirm.json()["imported_ids"]) == 2


def test_query_materialize_page_cast_schema_and_export(client: TestClient) -> None:
    datasets = client.get("/datasets", headers=_headers()).json()["datasets"]
    sales = next(d for d in datasets if d["name"] == "raw_sales_data.csv")

    # Query + materialize
    q = client.post(
        "/query",
        headers=_headers(),
        json={"sql": f"SELECT * FROM {sales['short_table']}", "materialize_as": "sales_copy"},
    )
    assert q.status_code == 200
    body = q.json()
    assert body["materialized"]["short_table"] == "transformed.sales_copy"
    mat_id = body["materialized"]["id"]

    # Page with search + sort
    col0 = sales["columns"][0]["name"]
    paged = client.post(
        "/page",
        headers=_headers(),
        json={
            "sql": f"SELECT * FROM {sales['short_table']}",
            "offset": 0,
            "limit": 5,
            "sort_column": col0,
            "sort_direction": "desc",
        },
    )
    assert paged.status_code == 200
    assert paged.json()["total"] == sales["row_count"]
    assert len(paged.json()["column_types"]) == len(sales["columns"])

    # Move schema
    moved = client.post(
        f"/datasets/{mat_id}/schema",
        headers=_headers(),
        json={"schema_name": "curated"},
    )
    assert moved.status_code == 200
    assert moved.json()["dataset"]["schema_name"] == "curated"

    # Cast column (lenient fallback check)
    cast = client.post(
        f"/datasets/{mat_id}/cast",
        headers=_headers(),
        json={"column": col0, "type": "VARCHAR", "lenient": False},
    )
    assert cast.status_code == 200
    assert cast.json()["ok"] is True

    # Export CSV, Parquet, JSON
    for fmt in ("csv", "parquet", "json"):
        exp = client.post(
            "/export",
            headers=_headers(),
            json={"dataset_id": mat_id, "format": fmt, "filename": "sales_copy"},
        )
        assert exp.status_code == 200
        assert len(exp.content) > 0
        assert "attachment;" in exp.headers.get("content-disposition", "")

    # Delete and reset
    deleted = client.delete(f"/datasets/{mat_id}", headers=_headers())
    assert deleted.status_code == 200
    assert all(d["id"] != mat_id for d in deleted.json()["datasets"])

    reset = client.post("/session/reset", headers=_headers())
    assert reset.status_code == 200
    assert len(reset.json()["datasets"]) >= 3


def test_normalize_columns_checked_vs_unchecked_stage_preview_and_confirm(client: TestClient) -> None:
    raw_csv = b"First Name,Total Amount ($),Order-ID\nAlice,100,1\n"

    # Stage twice: once to import with normalize_columns=True, once with normalize_columns=False.
    stage = client.post(
        "/datasets/stage",
        headers=_headers(),
        files=[
            ("files", ("norm_sales.csv", raw_csv, "text/csv")),
            ("files", ("orig_sales.csv", raw_csv, "text/csv")),
        ],
    )
    assert stage.status_code == 200
    entries = stage.json()["files"]
    assert len(entries) == 2
    assert entries[0]["columns"] == ["First Name", "Total Amount ($)", "Order-ID"]
    assert entries[0]["columns_normalized"] == ["first_name", "total_amount", "order_id"]

    reprev = client.post(
        f"/datasets/staged/{entries[0]['staged_id']}/preview",
        headers=_headers(),
        json={"skip_rows": 0, "has_header": True},
    )
    assert reprev.status_code == 200
    assert reprev.json()["columns"] == ["First Name", "Total Amount ($)", "Order-ID"]
    assert reprev.json()["columns_normalized"] == ["first_name", "total_amount", "order_id"]

    confirm = client.post(
        "/datasets/confirm",
        headers=_headers(),
        json={
            "items": [
                {
                    "staged_id": entries[0]["staged_id"],
                    "filename": "norm_sales.csv",
                    "normalize_columns": True,
                    "force_text": True,
                },
                {
                    "staged_id": entries[1]["staged_id"],
                    "filename": "orig_sales.csv",
                    "normalize_columns": False,
                    "force_text": True,
                },
            ]
        },
    )
    assert confirm.status_code == 200
    by_id = {d["id"]: d for d in confirm.json()["datasets"]}
    norm_id, orig_id = confirm.json()["imported_ids"]
    assert [c["name"] for c in by_id[norm_id]["columns"]] == ["first_name", "total_amount", "order_id"]
    assert [c["name"] for c in by_id[orig_id]["columns"]] == ["First Name", "Total Amount ($)", "Order-ID"]


def test_sync_parquet_auth_manifest_stale_cleanup_and_sandbox(client: TestClient) -> None:
    import json
    import stat

    # Auth required
    assert client.post("/datasets/sync-parquet").status_code == 401
    assert client.post("/datasets/sync-parquet", headers={"X-Worker-Token": "wrong"}).status_code == 401

    session = client.app.state.session
    data_dir: Path = session.settings.data_dir
    notebooks_dir: Path = session.notebooks_dir
    studio_data_dir: Path = session.notebook_data_dir

    # Add a dataset in a custom schema so we can delete it and verify stale parquet + empty dir cleanup.
    q = client.post(
        "/query",
        headers=_headers(),
        json={"sql": "SELECT 1 AS id, 'alpha' AS label", "materialize_as": "custom_schema.temp_items"},
    )
    assert q.status_code == 200
    temp_id = q.json()["materialized"]["id"]

    # Sync datasets to _studio_data
    res = client.post("/datasets/sync-parquet", headers=_headers())
    assert res.status_code == 200
    body = res.json()
    assert body["count"] == len(body["datasets"])
    assert body["count"] >= 4

    manifest_path = studio_data_dir / "manifest.json"
    assert manifest_path.exists()
    assert stat.S_IMODE(manifest_path.stat().st_mode) == 0o600
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["datasets"] == body["datasets"]

    temp_entry = next(d for d in body["datasets"] if d["short_table"] == "custom_schema.temp_items")
    assert temp_entry["schema_name"] == "custom_schema"
    assert temp_entry["table_name"] == "temp_items"
    assert temp_entry["relative_path"] == "_studio_data/custom_schema/temp_items.parquet"
    assert temp_entry["row_count"] == 1
    assert temp_entry["columns"] == [{"name": "id", "type": "INTEGER"}, {"name": "label", "type": "VARCHAR"}]

    temp_pq = notebooks_dir / temp_entry["relative_path"]
    assert temp_pq.exists()
    assert stat.S_IMODE(temp_pq.stat().st_mode) == 0o600

    # Verify the exported parquet file is readable by DuckDB.
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute("SELECT * FROM read_parquet(?)", [temp_pq.as_posix()]).fetchall()
        assert rows == [(1, "alpha")]
    finally:
        con.close()

    # Delete the dataset and re-sync: stale parquet file and empty schema subdir must be removed.
    del_res = client.delete(f"/datasets/{temp_id}", headers=_headers())
    assert del_res.status_code == 200
    res2 = client.post("/datasets/sync-parquet", headers=_headers())
    assert res2.status_code == 200
    assert res2.json()["count"] == body["count"] - 1
    assert not temp_pq.exists()
    assert not (studio_data_dir / "custom_schema").exists()
    manifest2 = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert all(d["short_table"] != "custom_schema.temp_items" for d in manifest2["datasets"])

    # Verify DuckDB sandbox allows _studio_data ONLY, blocking notebooks/secret.py and data_dir/secrets/.
    secret_nb = notebooks_dir / "secret.py"
    secret_nb.write_text("API_KEY = 'top-secret-notebook'\n", encoding="utf-8")
    secrets_dir = data_dir / "secrets"
    secrets_dir.mkdir(mode=0o700, exist_ok=True)
    secret_cfg = secrets_dir / "providers.json"
    secret_cfg.write_text('{"gemini":"sk-secret"}\n', encoding="utf-8")

    allowed_res = client.post(
        "/query",
        headers=_headers(),
        json={"sql": "SELECT current_setting('allowed_directories')"},
    )
    assert allowed_res.status_code == 200
    allowed_dirs = {Path(d).resolve() for d in allowed_res.json()["statements"][0]["rows"][0][0]}
    assert studio_data_dir.resolve() in allowed_dirs
    assert notebooks_dir.resolve() not in allowed_dirs
    assert data_dir.resolve() not in allowed_dirs

    for blocked_target in (secret_nb, secret_cfg):
        p = blocked_target.as_posix()
        for sql in (
            f"SELECT * FROM read_text('{p}')",
            f"COPY (SELECT 'pwned') TO '{p}'",
        ):
            qres = client.post("/query", headers=_headers(), json={"sql": sql})
            assert qres.status_code == 200
            assert qres.json()["statements"][0]["error"] is not None, f"Expected sandbox block for: {sql}"

    assert "top-secret-notebook" in secret_nb.read_text(encoding="utf-8")
    assert "sk-secret" in secret_cfg.read_text(encoding="utf-8")
