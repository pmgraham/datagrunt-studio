"""Security & sandbox tests for the Python worker."""

from __future__ import annotations

import os
import stat
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from studio_worker.__main__ import _write_port_file
from studio_worker.__main__ import main as worker_cli_main
from studio_worker.config import Settings, ensure_private_dir, load_settings
from studio_worker.datagrunt_service import validate_xlsx_archive
from studio_worker.main import create_app
from studio_worker.query_engine import QueryEngine


def test_duckdb_sandbox_blocks_external_reads_and_reconfig(tmp_path: Path) -> None:
    secret = tmp_path / "outside_secret.csv"
    secret.write_text("secret\ntopsecret\n", encoding="utf-8")

    data_dir = tmp_path / "private_data"
    data_dir.mkdir(mode=0o700)
    app = create_app(Settings(data_dir=data_dir, seed_dir=tmp_path / "empty_seed", worker_token="tok"))
    try:
        with TestClient(app) as tc:
            res = tc.post(
                "/query",
                headers={"X-Worker-Token": "tok"},
                json={"sql": f"SELECT * FROM read_csv('{secret.as_posix()}')"},
            )
            assert res.status_code == 200
            stmt = res.json()["statements"][0]
            assert stmt["error"] is not None

            # Attempting to unlock configuration must also fail
            unlock = tc.post(
                "/query",
                headers={"X-Worker-Token": "tok"},
                json={"sql": "SET enable_external_access=true"},
            )
            assert unlock.status_code == 200
            assert unlock.json()["statements"][0]["error"] is not None
    finally:
        app.state.session.close()


def test_error_responses_never_leak_server_paths(tmp_path: Path) -> None:
    data_dir = tmp_path / "unique_secret_dir_marker_99123"
    data_dir.mkdir(mode=0o700)
    app = create_app(Settings(data_dir=data_dir, seed_dir=tmp_path / "empty_seed", worker_token="tok"))
    try:
        with TestClient(app) as tc:
            bad = tc.post(
                "/datasets/stage",
                headers={"X-Worker-Token": "tok"},
                files={"files": ("broken.xlsx", b"not-a-zip", "application/octet-stream")},
            )
            assert bad.status_code == 400
            assert "unique_secret_dir_marker_99123" not in bad.text
    finally:
        app.state.session.close()


def test_xlsx_zip_traversal_rejected(tmp_path: Path) -> None:
    evil = tmp_path / "evil.xlsx"
    with zipfile.ZipFile(evil, "w") as zf:
        zf.writestr("../../etc/evil.xml", "<x/>")
    with pytest.raises(ValueError, match="unsafe member path"):
        validate_xlsx_archive(evil)


def test_symlink_data_dir_rejected(tmp_path: Path) -> None:
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(RuntimeError, match="symlink"):
        ensure_private_dir(link)


def test_duckdb_sandbox_blocks_secrets_in_data_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "private_data"
    data_dir.mkdir(mode=0o700)
    secrets_dir = data_dir / "secrets"
    secrets_dir.mkdir(mode=0o700)

    providers_env = data_dir / "providers.env"
    providers_env.write_text("GEMINI_API_KEY=sk-secret-env-value\n", encoding="utf-8")
    providers_json = data_dir / "providers.json"
    providers_json.write_text('{"gemini":"sk-secret-json-value"}\n', encoding="utf-8")
    nested_json = secrets_dir / "providers.json"
    nested_json.write_text('{"openai":"sk-secret-nested-value"}\n', encoding="utf-8")

    app = create_app(Settings(data_dir=data_dir, seed_dir=tmp_path / "empty_seed", worker_token="tok"))
    try:
        # DB lives under data_dir/db/session.duckdb and private subdirs are 0o700.
        db_dir = data_dir / "db"
        assert db_dir.is_dir()
        assert stat.S_IMODE(db_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE((data_dir / "parquet").stat().st_mode) == 0o700
        assert stat.S_IMODE((data_dir / "exports").stat().st_mode) == 0o700

        with TestClient(app) as tc:
            # Trigger DB creation and check allowed_directories strictly excludes data_dir root.
            allowed_res = tc.post(
                "/query",
                headers={"X-Worker-Token": "tok"},
                json={"sql": "SELECT current_setting('allowed_directories')"},
            )
            assert allowed_res.status_code == 200
            allowed_stmt = allowed_res.json()["statements"][0]
            assert allowed_stmt["error"] is None
            allowed_dirs = {Path(d).resolve() for d in allowed_stmt["rows"][0][0]}
            assert data_dir.resolve() not in allowed_dirs
            assert (data_dir / "parquet").resolve() in allowed_dirs
            assert (data_dir / "exports").resolve() in allowed_dirs
            assert (db_dir / "session.duckdb").exists()
            assert not (data_dir / "session.duckdb").exists()

            for target in (providers_env, providers_json, nested_json):
                p = target.as_posix()
                for sql in (
                    f"SELECT * FROM read_text('{p}')",
                    f"SELECT * FROM read_blob('{p}')",
                    f"SELECT * FROM read_csv('{p}')",
                    f"COPY (SELECT 'pwned') TO '{p}'",
                ):
                    res = tc.post("/query", headers={"X-Worker-Token": "tok"}, json={"sql": sql})
                    assert res.status_code == 200
                    stmt = res.json()["statements"][0]
                    assert stmt["error"] is not None, f"Expected DuckDB sandbox error for: {sql}"

            # glob() over data_dir and secrets/ must be blocked with an error.
            for glob_pattern in (f"{data_dir.as_posix()}/*", f"{secrets_dir.as_posix()}/*"):
                res = tc.post(
                    "/query",
                    headers={"X-Worker-Token": "tok"},
                    json={"sql": f"SELECT * FROM glob('{glob_pattern}')"},
                )
                assert res.status_code == 200
                stmt = res.json()["statements"][0]
                assert stmt["error"] is not None, f"Expected DuckDB sandbox error for glob({glob_pattern})"

        # Original files must remain completely intact.
        assert "sk-secret-env-value" in providers_env.read_text(encoding="utf-8")
        assert "sk-secret-json-value" in providers_json.read_text(encoding="utf-8")
        assert "sk-secret-nested-value" in nested_json.read_text(encoding="utf-8")
    finally:
        app.state.session.close()


def test_load_settings_pops_worker_token_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data_dir = tmp_path / "data"
    monkeypatch.setenv("STUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("STUDIO_WORKER_TOKEN", "ephemeral-secret-token-123")

    settings = load_settings()

    assert settings.worker_token == "ephemeral-secret-token-123"
    assert "STUDIO_WORKER_TOKEN" not in os.environ


def test_worker_auth_fails_closed_when_token_empty(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    app = create_app(Settings(data_dir=data_dir, seed_dir=tmp_path / "empty_seed", worker_token=""))
    try:
        with TestClient(app) as tc:
            assert tc.get("/health").status_code == 200
            assert tc.get("/datasets").status_code == 401
            assert tc.get("/datasets", headers={"X-Worker-Token": ""}).status_code == 401
            assert tc.get("/datasets", headers={"X-Worker-Token": "anything"}).status_code == 401
    finally:
        app.state.session.close()


def test_cli_rejects_non_loopback_and_missing_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "studio_worker.__main__.uvicorn.Server.run",
        lambda *_a, **_kw: pytest.fail("uvicorn server must not start for rejected CLI invocations"),
    )
    monkeypatch.setenv("STUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STUDIO_WORKER_TOKEN", "valid-tok")
    rc = worker_cli_main(["--host", "0.0.0.0", "--port", "0"])
    assert rc != 0
    assert "loopback" in capsys.readouterr().err.lower()

    monkeypatch.delenv("STUDIO_WORKER_TOKEN", raising=False)
    rc_no_tok = worker_cli_main(["--host", "127.0.0.1", "--port", "0"])
    assert rc_no_tok != 0
    assert "STUDIO_WORKER_TOKEN" in capsys.readouterr().err

    # Valid loopback invocation with token succeeds (mocked uvicorn) and strips token from os.environ.
    started: list[bool] = []
    monkeypatch.setattr(
        "studio_worker.__main__.uvicorn.Server.run",
        lambda self, sockets=None: (started.append(True), [s.close() for s in (sockets or [])]),
    )
    monkeypatch.setenv("STUDIO_WORKER_TOKEN", "valid-tok-2")
    port_file = tmp_path / "cli.port"
    rc_ok = worker_cli_main(["--host", "127.0.0.1", "--port", "0", "--port-file", str(port_file)])
    assert rc_ok == 0
    assert started == [True]
    assert "STUDIO_WORKER_TOKEN" not in os.environ
    assert int(port_file.read_text(encoding="utf-8").strip()) > 0


def test_write_port_file_hardened(tmp_path: Path) -> None:
    # Pre-existing predictable .tmp symlink must NOT be followed or clobbered.
    predictable_victim = tmp_path / "predictable_victim.txt"
    predictable_victim.write_text("untouched", encoding="utf-8")
    (tmp_path / "worker.tmp").symlink_to(predictable_victim)
    port_file = tmp_path / "worker.port"
    _write_port_file(port_file, 18443)
    assert port_file.read_text(encoding="utf-8") == "18443\n"
    assert stat.S_IMODE(port_file.stat().st_mode) == 0o600
    assert predictable_victim.read_text(encoding="utf-8") == "untouched"
    # Ensure no random temp files remain (only our pre-placed symlink).
    assert [p.name for p in tmp_path.glob("*.tmp")] == ["worker.tmp"]

    # Writing over an existing symlink must replace the link atomically rather than clobbering target.
    victim = tmp_path / "victim.txt"
    victim.write_text("original", encoding="utf-8")
    link_port = tmp_path / "linked.port"
    link_port.symlink_to(victim)
    _write_port_file(link_port, 19001)
    assert victim.read_text(encoding="utf-8") == "original"
    assert not link_port.is_symlink()
    assert link_port.read_text(encoding="utf-8") == "19001\n"


def test_validation_error_422_omits_raw_input(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    app = create_app(Settings(data_dir=data_dir, seed_dir=tmp_path / "empty_seed", worker_token="tok"))
    try:
        with TestClient(app) as tc:
            sentinel = "sk-ant-do-not-echo-in-422-response"
            res = tc.post(
                "/query",
                headers={"X-Worker-Token": "tok"},
                json={"sql": "SELECT 1", "limit": sentinel},
            )
            assert res.status_code == 422
            body = res.json()
            assert isinstance(body["detail"], str)
            assert sentinel not in res.text
            assert '"input"' not in res.text

            rat_res = tc.post(
                f"/pdf/{'a' * 32}/rationalize",
                headers={"X-Worker-Token": "tok"},
                json={
                    "fields": [],
                    "prompt": "test",
                    "api_key": sentinel,
                    "timeout_s": "not-a-float",
                },
            )
            assert rat_res.status_code == 422
            assert isinstance(rat_res.json()["detail"], str)
            assert sentinel not in rat_res.text
            assert '"input"' not in rat_res.text
    finally:
        app.state.session.close()


def test_export_parquet_escapes_single_quotes_in_path(tmp_path: Path) -> None:
    db_dir = tmp_path / "db"
    export_dir = tmp_path / "user's_exports"
    export_dir.mkdir(mode=0o700)
    engine = QueryEngine(db_dir / "session.duckdb", allowed_dirs=(export_dir,))
    try:
        out = export_dir / "result's.parquet"
        engine.export_parquet("SELECT 42 AS answer", out)
        assert out.exists()
        assert out.stat().st_size > 0
    finally:
        engine.close()


def test_search_path_handles_single_quote_schema_names(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    app = create_app(Settings(data_dir=data_dir, seed_dir=tmp_path / "empty_seed", worker_token="tok"))
    try:
        with TestClient(app) as tc:
            # Create a sentinel table in imported, plus schemas with single quotes / injection syntax.
            setup_sql = (
                "CREATE TABLE imported.keep_me AS SELECT 1 AS ok; "
                'CREATE SCHEMA "a\'b"; '
                'CREATE TABLE "a\'b".t1 AS SELECT 2 AS v; '
                'CREATE SCHEMA "x\'; DROP TABLE keep_me; --"; '
                'CREATE TABLE "x\'; DROP TABLE keep_me; --".t2 AS SELECT 3 AS v;'
            )
            res = tc.post("/query", headers={"X-Worker-Token": "tok"}, json={"sql": setup_sql})
            assert res.status_code == 200
            for stmt in res.json()["statements"]:
                assert stmt["error"] is None, stmt

            # Now materialize a query so SessionRegistry.update_search_path() runs with those schemas registered.
            mat = tc.post(
                "/query",
                headers={"X-Worker-Token": "tok"},
                json={"sql": "SELECT ok FROM imported.keep_me", "materialize_as": "check_safe"},
            )
            assert mat.status_code == 200, mat.text

            # Verify imported.keep_me was NOT dropped and search_path still resolves cleanly.
            verify = tc.post(
                "/query",
                headers={"X-Worker-Token": "tok"},
                json={"sql": "SELECT ok FROM keep_me"},
            )
            assert verify.status_code == 200
            stmt = verify.json()["statements"][0]
            assert stmt["error"] is None
            assert stmt["rows"] == [[1]]
    finally:
        app.state.session.close()
