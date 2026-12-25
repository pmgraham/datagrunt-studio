"""Unit and security tests for the marimo sidecar launcher CLI."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from studio_worker.marimo_launcher import main as marimo_launcher_main


class _FakeProc:
    def __init__(self, on_start: Any = None, returncode: int = 0) -> None:
        self._returncode = returncode
        self.terminated = False
        self.killed = False
        self.stdin = io.BytesIO()
        if on_start is not None:
            on_start()

    def poll(self) -> int | None:
        return self._returncode if self.terminated or self.killed else None

    def wait(self, timeout: float | None = None) -> int:
        return self._returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


def test_rejects_non_loopback_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fail_popen(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("subprocess.Popen must not be called for non-loopback host")

    monkeypatch.setattr(subprocess, "Popen", _fail_popen)
    monkeypatch.setenv("STUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STUDIO_MARIMO_TOKEN", "secret-marimo-tok-value")

    rc = marimo_launcher_main(["--host", "0.0.0.0"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "loopback" in err.lower()
    assert "secret-marimo-tok-value" not in err
    assert "STUDIO_MARIMO_TOKEN" not in os.environ


def test_rejects_missing_or_empty_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fail_popen(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("subprocess.Popen must not be called when token is missing")

    monkeypatch.setattr(subprocess, "Popen", _fail_popen)
    monkeypatch.setenv("STUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("STUDIO_MARIMO_TOKEN", raising=False)

    rc_missing = marimo_launcher_main(["--host", "127.0.0.1"])
    assert rc_missing == 2
    assert "STUDIO_MARIMO_TOKEN" in capsys.readouterr().err

    monkeypatch.setenv("STUDIO_MARIMO_TOKEN", "   ")
    rc_empty = marimo_launcher_main(["--host", "127.0.0.1"])
    assert rc_empty == 2
    assert "STUDIO_MARIMO_TOKEN" in capsys.readouterr().err


def test_rejects_invalid_base_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fail_popen(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("subprocess.Popen must not be called for invalid --base-url")

    monkeypatch.setattr(subprocess, "Popen", _fail_popen)
    monkeypatch.setenv("STUDIO_DATA_DIR", str(tmp_path / "data"))
    for bad in ("notebooks", "/notebooks?a=1", "/notebooks#frag"):
        monkeypatch.setenv("STUDIO_MARIMO_TOKEN", "tok")
        rc = marimo_launcher_main(["--base-url", bad])
        assert rc == 2
        assert "base-url" in capsys.readouterr().err.lower()


def test_rejects_symlinked_notebooks_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _fail_popen(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("subprocess.Popen must not be called for symlinked notebooks_dir")

    real_dir = tmp_path / "real_notebooks"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "linked_notebooks"
    link_dir.symlink_to(real_dir)

    monkeypatch.setattr(subprocess, "Popen", _fail_popen)
    monkeypatch.setenv("STUDIO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("STUDIO_MARIMO_TOKEN", "tok-symlink-test")

    rc = marimo_launcher_main(["--notebooks-dir", str(link_dir)])
    err = capsys.readouterr().err
    assert rc == 2
    assert "symlink" in err.lower()
    assert "tok-symlink-test" not in err


def test_valid_invocation_stdin_token_port_file_and_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_dir = tmp_path / "data"
    notebooks_dir = tmp_path / "notebooks"
    port_file = data_dir / "marimo.port"
    secret_token = "marimo-secret-token-xyz-987654"

    monkeypatch.setenv("STUDIO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("STUDIO_MARIMO_TOKEN", secret_token)

    captured: dict[str, Any] = {}

    class _CapturingStdin(io.BytesIO):
        def close(self) -> None:
            captured["stdin_bytes"] = self.getvalue()
            super().close()

    def _fake_popen(cmd: list[str], cwd: str, env: dict[str, str], stdin: Any) -> _FakeProc:
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["env"] = env
        captured["stdin"] = stdin
        proc = _FakeProc()
        proc.stdin = _CapturingStdin()
        return proc

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)

    rc = marimo_launcher_main(
        [
            "--host",
            "127.0.0.1",
            "--port",
            "0",
            "--port-file",
            str(port_file),
            "--notebooks-dir",
            str(notebooks_dir),
            "--base-url",
            "/notebooks",
            "--allow-origin",
            "http://127.0.0.1:8080",
            "--allow-origin",
            "http://localhost:8080",
        ]
    )

    assert rc == 0
    assert "STUDIO_MARIMO_TOKEN" not in os.environ
    assert "STUDIO_MARIMO_TOKEN" not in captured["env"]
    assert captured["env"]["MARIMO_SERVER_SKIP_UPDATE_CHECK"] == "1"
    assert captured["stdin"] is subprocess.PIPE
    assert captured["stdin_bytes"] == f"{secret_token}\n".encode("utf-8")
    assert list(data_dir.glob(".marimo-token-*")) == []
    assert list(notebooks_dir.glob(".marimo-token-*")) == []
    assert Path(captured["cwd"]).resolve() == notebooks_dir.resolve()
    assert stat.S_IMODE(notebooks_dir.stat().st_mode) == 0o700

    # Port file must be 0o600 and match the --port passed to marimo.
    assert stat.S_IMODE(port_file.stat().st_mode) == 0o600
    written_port = int(port_file.read_text(encoding="utf-8").strip())
    assert written_port > 0

    cmd: list[str] = captured["cmd"]
    assert cmd[1:5] == ["-m", "marimo", "-q", "edit"]
    assert cmd[5] == str(notebooks_dir.resolve())
    assert cmd[cmd.index("--port") + 1] == str(written_port)
    assert cmd[cmd.index("--base-url") + 1] == "/notebooks"
    assert cmd[cmd.index("--token-password-file") + 1] == "-"
    assert "--headless" in cmd
    assert "--token" in cmd
    assert "--skip-update-check" in cmd
    assert "--watch" in cmd
    assert "--no-sandbox" in cmd
    origins = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--allow-origins"]
    assert origins == ["http://127.0.0.1:8080", "http://localhost:8080"]


def test_write_port_file_writes_atomically_with_0600(tmp_path: Path) -> None:
    from studio_worker.config import write_port_file

    port_file = tmp_path / "worker.port"
    write_port_file(port_file, 8123)
    assert port_file.read_text(encoding="utf-8") == "8123\n"
    assert stat.S_IMODE(port_file.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []

    write_port_file(port_file, 8124)
    assert port_file.read_text(encoding="utf-8") == "8124\n"
    assert stat.S_IMODE(port_file.stat().st_mode) == 0o600
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.parametrize("bad_port", [0, 70000])
def test_write_port_file_rejects_out_of_range_port(tmp_path: Path, bad_port: int) -> None:
    from studio_worker.config import write_port_file

    port_file = tmp_path / "worker.port"
    with pytest.raises(ValueError):
        write_port_file(port_file, bad_port)
    assert not port_file.exists()
    assert list(tmp_path.glob("*.tmp")) == []


def test_write_port_file_replaces_symlink_without_clobbering_target(tmp_path: Path) -> None:
    from studio_worker.config import write_port_file

    victim = tmp_path / "victim.txt"
    victim.write_text("original", encoding="utf-8")
    link_port = tmp_path / "linked.port"
    link_port.symlink_to(victim)

    write_port_file(link_port, 19001)
    assert not link_port.is_symlink()
    assert link_port.read_text(encoding="utf-8") == "19001\n"
    assert stat.S_IMODE(link_port.stat().st_mode) == 0o600
    assert victim.read_text(encoding="utf-8") == "original"


def test_marimo_launcher_import_avoids_heavy_modules() -> None:
    worker_dir = Path(__file__).resolve().parent.parent
    forbidden = {
        "studio_worker.__main__",
        "studio_worker.main",
        "fastapi",
        "uvicorn",
        "duckdb",
        "datagrunt",
    }
    script = (
        "import json, sys; "
        "import studio_worker.marimo_launcher; "
        f"forbidden = {sorted(forbidden)!r}; "
        "print(json.dumps(sorted(m for m in forbidden if m in sys.modules)))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=worker_dir,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    loaded = json.loads(proc.stdout.strip())
    assert loaded == [], f"Unexpected heavy modules loaded: {loaded}"
