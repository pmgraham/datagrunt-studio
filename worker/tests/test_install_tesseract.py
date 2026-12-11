"""Tests for scripts/ci/install_tesseract.sh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "install_tesseract.sh"


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_apt_fixture(tmp_path: Path, *, include_ubuntu: bool = True) -> Path:
    apt_dir = tmp_path / "etc_apt"
    sources_d = apt_dir / "sources.list.d"
    sources_d.mkdir(parents=True)

    (apt_dir / "apt-mirrors.txt").write_text(
        "http://us-west-2.ec2.archive.ubuntu.com/ubuntu/\n",
        encoding="utf-8",
    )

    if include_ubuntu:
        (apt_dir / "sources.list").write_text(
            "# Ubuntu sources\n"
            "deb http://archive.ubuntu.com/ubuntu noble main universe\n"
            "deb https://packages.microsoft.com/ubuntu/24.04/prod noble main\n",
            encoding="utf-8",
        )
        (sources_d / "ubuntu.sources").write_text(
            "Types: deb\n"
            "URIs: mirror+file:/etc/apt/apt-mirrors.txt\n"
            "Suites: noble noble-updates noble-backports\n"
            "Components: main universe restricted multiverse\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n",
            encoding="utf-8",
        )
    else:
        (apt_dir / "sources.list").write_text("# empty\n", encoding="utf-8")

    (sources_d / "microsoft-prod.list").write_text(
        "deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft-prod.gpg] "
        "https://packages.microsoft.com/ubuntu/24.04/prod noble main\n",
        encoding="utf-8",
    )
    (sources_d / "microsoft-prod.sources").write_text(
        "Types: deb\nURIs: https://packages.microsoft.com/ubuntu/24.04/prod\nSuites: noble\nComponents: main\n",
        encoding="utf-8",
    )
    return apt_dir


def _make_fake_apt_get(
    bin_dir: Path,
    log_path: Path,
    *,
    fail_updates: int = 0,
    install_tesseract: bool = True,
) -> Path:
    state_path = bin_dir / "apt_state.json"
    state_path.write_text(json.dumps({"update_calls": 0}), encoding="utf-8")
    fake_apt = bin_dir / "apt-get"
    _write_executable(
        fake_apt,
        f"""#!/usr/bin/env python3
import json
import os
import stat
import sys
from pathlib import Path

args = sys.argv[1:]
log_path = Path({str(log_path)!r})
state_path = Path({str(state_path)!r})
bin_dir = Path({str(bin_dir)!r})
fail_updates = {fail_updates}
install_tesseract = {install_tesseract!r}

sourcelist = None
sourceparts = None
for i, arg in enumerate(args):
    if arg == "-o" and i + 1 < len(args):
        opt = args[i + 1]
        if opt.startswith("Dir::Etc::sourcelist="):
            sourcelist = opt.split("=", 1)[1]
        elif opt.startswith("Dir::Etc::sourceparts="):
            sourceparts = opt.split("=", 1)[1]

sl_path = Path(sourcelist) if sourcelist else None
sp_path = Path(sourceparts) if sourceparts else None
snapshot = {{
    "args": args,
    "debian_frontend": os.environ.get("DEBIAN_FRONTEND", ""),
    "sourcelist_path": sourcelist,
    "sourceparts_path": sourceparts,
    "sourcelist_content": sl_path.read_text(encoding="utf-8") if sl_path and sl_path.is_file() else None,
    "sourceparts_files": {{}},
    "sourcelist_mode": oct(stat.S_IMODE(sl_path.stat().st_mode)) if sl_path and sl_path.exists() else None,
    "sourceparts_mode": oct(stat.S_IMODE(sp_path.stat().st_mode)) if sp_path and sp_path.exists() else None,
    "work_dir": str(sl_path.parent) if sl_path else None,
}}

if sourceparts and Path(sourceparts).is_dir():
    for child in sorted(Path(sourceparts).iterdir()):
        if child.is_file():
            snapshot["sourceparts_files"][child.name] = child.read_text(encoding="utf-8")
    work_dir = Path(sourceparts).parent
    mirror_file = work_dir / "apt-mirrors.txt"
    if mirror_file.is_file():
        snapshot["work_apt_mirrors"] = mirror_file.read_text(encoding="utf-8")

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(snapshot) + "\\n")

if "update" in args:
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["update_calls"] += 1
    state_path.write_text(json.dumps(state), encoding="utf-8")
    if state["update_calls"] <= fail_updates:
        sys.stderr.write("E: simulated mirror failure\\n")
        sys.exit(100)

if "install" in args and install_tesseract:
    tess = bin_dir / "tesseract"
    tess.write_text("#!/usr/bin/env bash\\necho 'tesseract 5.3.4'\\n", encoding="utf-8")
    tess.chmod(0o755)

sys.exit(0)
""",
    )
    return fake_apt


def _run_script(tmp_path: Path, env_overrides: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.update(env_overrides)
    return subprocess.run(
        ["bash", str(SCRIPT_PATH)],
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )


def _read_calls(log_path: Path) -> list[dict]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_skips_install_when_tesseract_already_present(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "apt.jsonl"
    _make_fake_apt_get(bin_dir, log_path)
    _write_executable(bin_dir / "tesseract", "#!/usr/bin/env bash\necho 'tesseract 5.3.4'\n")

    proc = _run_script(
        tmp_path,
        {
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
            "APT_ETC_DIR": str(tmp_path / "missing_apt"),
            "TESSERACT_BIN": str(bin_dir / "tesseract"),
            "USE_SUDO": "0",
        },
    )

    assert proc.returncode == 0, proc.stderr
    assert _read_calls(log_path) == []


def test_excludes_third_party_sources_and_preserves_etc_apt(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "apt.jsonl"
    apt_dir = _make_apt_fixture(tmp_path)
    _make_fake_apt_get(bin_dir, log_path)

    original_ms_list = (apt_dir / "sources.list.d" / "microsoft-prod.list").read_text(encoding="utf-8")
    original_ubuntu_sources = (apt_dir / "sources.list.d" / "ubuntu.sources").read_text(encoding="utf-8")

    proc = _run_script(
        tmp_path,
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "APT_ETC_DIR": str(apt_dir),
            "APT_GET_BIN": str(bin_dir / "apt-get"),
            "TESSERACT_BIN": str(bin_dir / "tesseract"),
            "USE_SUDO": "0",
        },
    )

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    calls = _read_calls(log_path)
    assert len(calls) == 2
    assert "update" in calls[0]["args"]
    assert "install" in calls[1]["args"]
    assert "tesseract-ocr" in calls[1]["args"]
    assert "--no-install-recommends" in calls[1]["args"]
    assert calls[1]["debian_frontend"] == "noninteractive"

    for call in calls:
        assert "APT::Get::List-Cleanup=0" in call["args"]
        assert any(a.startswith("Acquire::Retries=") for a in call["args"])
        assert any(a.startswith("Acquire::http::Timeout=") for a in call["args"])
        assert any(a.startswith("Acquire::https::Timeout=") for a in call["args"])
        assert "packages.microsoft.com" not in (call["sourcelist_content"] or "")
        assert list(call["sourceparts_files"].keys()) == ["ubuntu.sources"]
        assert "packages.microsoft.com" not in call["sourceparts_files"]["ubuntu.sources"]
        assert call["sourcelist_mode"] == "0o644"
        assert call["sourceparts_mode"] == "0o755"

    # Original /etc/apt fixture untouched and temporary dir cleaned up.
    assert (apt_dir / "sources.list.d" / "microsoft-prod.list").read_text(encoding="utf-8") == original_ms_list
    assert (apt_dir / "sources.list.d" / "ubuntu.sources").read_text(encoding="utf-8") == original_ubuntu_sources
    assert not Path(calls[0]["work_dir"]).exists()


def test_falls_back_to_kernel_mirror_without_mutating_etc_apt(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "apt.jsonl"
    apt_dir = _make_apt_fixture(tmp_path)
    _make_fake_apt_get(bin_dir, log_path, fail_updates=1)

    original_mirrors = (apt_dir / "apt-mirrors.txt").read_text(encoding="utf-8")
    original_ubuntu = (apt_dir / "sources.list.d" / "ubuntu.sources").read_text(encoding="utf-8")

    proc = _run_script(
        tmp_path,
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "APT_ETC_DIR": str(apt_dir),
            "APT_GET_BIN": str(bin_dir / "apt-get"),
            "TESSERACT_BIN": str(bin_dir / "tesseract"),
            "USE_SUDO": "0",
        },
    )

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    calls = _read_calls(log_path)
    assert len(calls) == 3  # primary update (fail), fallback update (ok), fallback install (ok)
    fallback_update = calls[1]
    assert "mirrors.edge.kernel.org/ubuntu/" in (fallback_update["sourcelist_content"] or "")
    assert "mirrors.edge.kernel.org/ubuntu/" in (fallback_update.get("work_apt_mirrors") or "")
    assert "file:/etc/apt/apt-mirrors.txt" not in fallback_update["sourceparts_files"]["ubuntu.sources"]
    assert "packages.microsoft.com" not in fallback_update["sourceparts_files"]["ubuntu.sources"]

    # Source /etc/apt fixture stays untouched.
    assert (apt_dir / "apt-mirrors.txt").read_text(encoding="utf-8") == original_mirrors
    assert (apt_dir / "sources.list.d" / "ubuntu.sources").read_text(encoding="utf-8") == original_ubuntu


def test_fails_closed_when_no_official_sources_found(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "apt.jsonl"
    apt_dir = _make_apt_fixture(tmp_path, include_ubuntu=False)
    _make_fake_apt_get(bin_dir, log_path)

    proc = _run_script(
        tmp_path,
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "APT_ETC_DIR": str(apt_dir),
            "APT_GET_BIN": str(bin_dir / "apt-get"),
            "TESSERACT_BIN": str(bin_dir / "tesseract"),
            "USE_SUDO": "0",
        },
    )

    assert proc.returncode != 0
    assert "no official Ubuntu or Debian APT sources found" in proc.stderr
    assert _read_calls(log_path) == []


def test_fails_closed_when_primary_and_fallback_both_fail(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "apt.jsonl"
    apt_dir = _make_apt_fixture(tmp_path)
    _make_fake_apt_get(bin_dir, log_path, fail_updates=5)

    proc = _run_script(
        tmp_path,
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "APT_ETC_DIR": str(apt_dir),
            "APT_GET_BIN": str(bin_dir / "apt-get"),
            "TESSERACT_BIN": str(bin_dir / "tesseract"),
            "USE_SUDO": "0",
        },
    )

    assert proc.returncode != 0
    assert len(_read_calls(log_path)) == 2


def test_fails_closed_when_tesseract_missing_after_install(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "apt.jsonl"
    apt_dir = _make_apt_fixture(tmp_path)
    _make_fake_apt_get(bin_dir, log_path, install_tesseract=False)

    proc = _run_script(
        tmp_path,
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "APT_ETC_DIR": str(apt_dir),
            "APT_GET_BIN": str(bin_dir / "apt-get"),
            "TESSERACT_BIN": str(bin_dir / "tesseract"),
            "USE_SUDO": "0",
        },
    )

    assert proc.returncode != 0
    assert "tesseract binary unavailable" in proc.stderr
