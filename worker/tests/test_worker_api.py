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


def _import_preamble(
    tc: TestClient,
    *,
    normalize_columns: bool = True,
    force_text: bool = True,
) -> dict:
    preamble = (FIXTURES / "preamble.csv").read_bytes()
    stage = tc.post(
        "/datasets/stage",
        headers=_headers(),
        files={"files": ("preamble.csv", preamble, "text/csv")},
    )
    assert stage.status_code == 200
    staged_id = stage.json()["files"][0]["staged_id"]

    confirm = tc.post(
        "/datasets/confirm",
        headers=_headers(),
        json={
            "items": [
                {
                    "staged_id": staged_id,
                    "filename": "preamble.csv",
                    "normalize_columns": normalize_columns,
                    "force_text": force_text,
                    "skip_rows": 3,
                    "has_header": True,
                }
            ]
        },
    )
    assert confirm.status_code == 200
    imported_id = confirm.json()["imported_ids"][0]
    return next(d for d in confirm.json()["datasets"] if d["id"] == imported_id)


def test_restart_preserves_imported_materialized_and_cast_datasets(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    settings = Settings(data_dir=data_dir, seed_dir=SEED_DIR, worker_token=TOKEN)

    app1 = create_app(settings=settings)
    try:
        with TestClient(app1) as tc:
            seed_res = tc.get("/datasets", headers=_headers())
            assert seed_res.status_code == 200
            seed_datasets = seed_res.json()["datasets"]
            seed_names = {d["name"] for d in seed_datasets}
            assert seed_names == {"raw_sales_data.csv", "region_master.csv", "q4_forecast.xlsx"}
            sales = next(d for d in seed_datasets if d["name"] == "raw_sales_data.csv")
            expected_sales_rows = sales["row_count"]

            preamble_ds = _import_preamble(tc, normalize_columns=True, force_text=True)
            assert preamble_ds["name"] == "preamble.csv"
            assert preamble_ds["short_table"] == "imported.preamble"
            assert preamble_ds["row_count"] == 2
            expected_preamble_rows = preamble_ds["row_count"]

            mat = tc.post(
                "/query",
                headers=_headers(),
                json={
                    "sql": "SELECT * FROM imported.raw_sales_data",
                    "materialize_as": "transformed.sales_copy",
                },
            )
            assert mat.status_code == 200
            assert mat.json()["materialized"]["short_table"] == "transformed.sales_copy"

            cast = tc.post(
                f"/datasets/{preamble_ds['id']}/cast",
                headers=_headers(),
                json={"column": "amount", "type": "DOUBLE", "lenient": True},
            )
            assert cast.status_code == 200
            assert cast.json()["ok"] is True
            cast_cols = {c["name"]: c["type"] for c in cast.json()["dataset"]["columns"]}
            assert cast_cols["amount"] == "DOUBLE"
    finally:
        app1.state.session.close()

    app2 = create_app(settings=settings)
    try:
        with TestClient(app2) as tc:
            res = tc.get("/datasets", headers=_headers())
            assert res.status_code == 200
            datasets = res.json()["datasets"]
            by_short = {d["short_table"]: d for d in datasets}
            names = {d["name"] for d in datasets}

            assert {"raw_sales_data.csv", "region_master.csv", "q4_forecast.xlsx"} <= names
            assert "imported.preamble" in by_short
            restored_preamble = by_short["imported.preamble"]
            assert restored_preamble["name"] == "preamble.csv"
            assert restored_preamble["source_type"] == "csv"
            assert restored_preamble["row_count"] == expected_preamble_rows
            restored_cols = {c["name"]: c["type"] for c in restored_preamble["columns"]}
            assert restored_cols["amount"] == "DOUBLE"

            assert "transformed.sales_copy" in by_short
            restored_sales = by_short["transformed.sales_copy"]
            assert restored_sales["source_type"] == "query"
            assert restored_sales["row_count"] == expected_sales_rows

            q_preamble = tc.post(
                "/query",
                headers=_headers(),
                json={"sql": "SELECT name, amount FROM imported.preamble ORDER BY name"},
            )
            assert q_preamble.status_code == 200
            stmt = q_preamble.json()["statements"][0]
            assert stmt["error"] is None
            assert stmt["rows"] == [["alice", 10.0], ["bob", 20.0]]

            q_sales = tc.post(
                "/query",
                headers=_headers(),
                json={"sql": "SELECT COUNT(*) FROM transformed.sales_copy"},
            )
            assert q_sales.status_code == 200
            stmt_sales = q_sales.json()["statements"][0]
            assert stmt_sales["error"] is None
            assert stmt_sales["rows"] == [[expected_sales_rows]]
    finally:
        app2.state.session.close()


@pytest.mark.parametrize("mode", ["missing", "corrupt"])
def test_restart_recovers_tables_when_registry_metadata_missing_or_corrupt(tmp_path: Path, mode: str) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    settings = Settings(data_dir=data_dir, seed_dir=SEED_DIR, worker_token=TOKEN)

    app1 = create_app(settings=settings)
    try:
        with TestClient(app1) as tc:
            seed_res = tc.get("/datasets", headers=_headers())
            assert seed_res.status_code == 200
            seed_tables = {d["short_table"] for d in seed_res.json()["datasets"]}
            assert len(seed_tables) == 3

            preamble_ds = _import_preamble(tc, normalize_columns=True, force_text=True)
            assert preamble_ds["short_table"] == "imported.preamble"
            expected_preamble_rows = preamble_ds["row_count"]
            assert expected_preamble_rows == 2
    finally:
        app1.state.session.close()

    reg_path = data_dir / "db" / "registry.json"
    if mode == "missing":
        reg_path.unlink(missing_ok=True)
    else:
        reg_path.parent.mkdir(parents=True, exist_ok=True)
        reg_path.write_text("{not valid json", encoding="utf-8")

    app2 = create_app(settings=settings)
    try:
        with TestClient(app2) as tc:
            res = tc.get("/datasets", headers=_headers())
            assert res.status_code == 200
            short_tables = {d["short_table"] for d in res.json()["datasets"]}
            assert seed_tables <= short_tables
            assert "imported.preamble" in short_tables

            q = tc.post(
                "/query",
                headers=_headers(),
                json={"sql": "SELECT COUNT(*) FROM imported.preamble"},
            )
            assert q.status_code == 200
            stmt = q.json()["statements"][0]
            assert stmt["error"] is None
            assert stmt["rows"] == [[expected_preamble_rows]]
    finally:
        app2.state.session.close()


def test_explicit_reset_restores_seeds_and_persists_across_restart(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    settings = Settings(data_dir=data_dir, seed_dir=SEED_DIR, worker_token=TOKEN)
    expected_seed_names = {"raw_sales_data.csv", "region_master.csv", "q4_forecast.xlsx"}

    app1 = create_app(settings=settings)
    try:
        with TestClient(app1) as tc:
            _import_preamble(tc, normalize_columns=True, force_text=True)
            reset = tc.post("/session/reset", headers=_headers())
            assert reset.status_code == 200
            reset_datasets = reset.json()["datasets"]
            assert len(reset_datasets) == 3
            assert {d["name"] for d in reset_datasets} == expected_seed_names
    finally:
        app1.state.session.close()

    app2 = create_app(settings=settings)
    try:
        with TestClient(app2) as tc:
            res = tc.get("/datasets", headers=_headers())
            assert res.status_code == 200
            datasets = res.json()["datasets"]
            assert len(datasets) == 3
            assert {d["name"] for d in datasets} == expected_seed_names
            assert all(d["short_table"] != "imported.preamble" for d in datasets)
    finally:
        app2.state.session.close()


def test_fresh_data_dir_seeds_sample_datasets(tmp_path: Path) -> None:
    data_dir = tmp_path / "fresh_data"
    data_dir.mkdir(mode=0o700)
    settings = Settings(data_dir=data_dir, seed_dir=SEED_DIR, worker_token=TOKEN)

    app = create_app(settings=settings)
    try:
        with TestClient(app) as tc:
            res = tc.get("/datasets", headers=_headers())
            assert res.status_code == 200
            datasets = res.json()["datasets"]
            assert len(datasets) == 3
            assert {d["name"] for d in datasets} == {
                "raw_sales_data.csv",
                "region_master.csv",
                "q4_forecast.xlsx",
            }
    finally:
        app.state.session.close()


def test_sync_parquet_skips_rewrite_when_unchanged_and_resyncs_on_mutation(client: TestClient) -> None:
    import time

    notebook_data_dir: Path = client.app.state.session.notebook_data_dir
    manifest_path = notebook_data_dir / "manifest.json"

    # 1. Initial sync writes manifest.json for the 3 seeded datasets.
    r1 = client.post("/datasets/sync-parquet", headers=_headers())
    assert r1.status_code == 200
    res1 = r1.json()
    assert manifest_path.is_file()
    assert res1["count"] == 3
    mtime1 = manifest_path.stat().st_mtime_ns

    # 2. Re-sync without any DuckDB mutation must not rewrite manifest.json.
    time.sleep(0.02)
    r2 = client.post("/datasets/sync-parquet", headers=_headers())
    assert r2.status_code == 200
    res2 = r2.json()
    assert res2["datasets"] == res1["datasets"]
    assert manifest_path.stat().st_mtime_ns == mtime1

    # 3. force=true bypasses the skip and rewrites manifest.json.
    time.sleep(0.02)
    r3 = client.post("/datasets/sync-parquet?force=true", headers=_headers())
    assert r3.status_code == 200
    mtime2 = manifest_path.stat().st_mtime_ns
    assert mtime2 > mtime1

    # 4. Non-SELECT SQL DDL mutation triggers a re-sync on the next call.
    q = client.post(
        "/query",
        headers=_headers(),
        json={"sql": "CREATE TABLE transformed.extra AS SELECT 1 AS x"},
    )
    assert q.status_code == 200
    time.sleep(0.02)
    r4 = client.post("/datasets/sync-parquet", headers=_headers())
    assert r4.status_code == 200
    res4 = r4.json()
    assert any(d["short_table"] == "transformed.extra" for d in res4["datasets"])
    mtime3 = manifest_path.stat().st_mtime_ns
    assert mtime3 > mtime2

    # 5. Manually deleting a synced parquet file triggers re-export and manifest rewrite.
    extra_pq = notebook_data_dir / "transformed" / "extra.parquet"
    extra_pq.unlink()
    time.sleep(0.02)
    r5 = client.post("/datasets/sync-parquet", headers=_headers())
    assert r5.status_code == 200
    assert extra_pq.is_file()
    assert manifest_path.stat().st_mtime_ns > mtime3


def test_ensure_seeded_runs_seed_once_under_concurrency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading
    import time

    from studio_worker.session import StudioSession

    data_dir = tmp_path / "concurrent_data"
    data_dir.mkdir(mode=0o700)
    settings = Settings(data_dir=data_dir, seed_dir=SEED_DIR, worker_token=TOKEN)
    session = StudioSession(settings=settings)
    try:
        orig_seed = session.seed
        counter_lock = threading.Lock()
        seed_calls = 0
        seed_finished = threading.Event()
        errors: list[BaseException] = []
        observed_finished: list[bool] = []
        thread_count = 8
        barrier = threading.Barrier(thread_count)

        def _wrapped_seed() -> None:
            nonlocal seed_calls
            with counter_lock:
                seed_calls += 1
            time.sleep(0.05)
            orig_seed()
            seed_finished.set()

        monkeypatch.setattr(session, "seed", _wrapped_seed)

        def _worker() -> None:
            try:
                barrier.wait(timeout=5)
                session.ensure_seeded()
                finished = seed_finished.is_set()
                with counter_lock:
                    observed_finished.append(finished)
            except BaseException as exc:
                with counter_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(thread_count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            assert not t.is_alive(), "Worker thread timed out"

        assert errors == []
        assert seed_calls == 1
        assert len(observed_finished) == thread_count
        assert all(observed_finished), "ensure_seeded() returned before seed() finished"
    finally:
        session.close()
