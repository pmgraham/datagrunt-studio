"""Security & sandbox tests for the Python worker."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from studio_worker.config import Settings, ensure_private_dir
from studio_worker.datagrunt_service import validate_xlsx_archive
from studio_worker.main import create_app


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
