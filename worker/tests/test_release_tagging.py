"""Tests for scripts/ci/compute_next_release.py and .github/workflows/release.yml."""

from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "ci" / "compute_next_release.py"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release.yml"


@pytest.fixture(scope="module")
def release_mod():
    assert SCRIPT_PATH.is_file(), f"Missing release script: {SCRIPT_PATH}"
    spec = importlib.util.spec_from_file_location("compute_next_release", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("0.7.0", (0, 7, 0)),
        ("1.2.3", (1, 2, 3)),
        ("0.10.2", (0, 10, 2)),
    ],
)
def test_parse_semver_accepts_bare_semver(release_mod, tag: str, expected: tuple[int, int, int]) -> None:
    assert release_mod.parse_semver(tag) == expected


@pytest.mark.parametrize(
    "tag",
    ["v0.7.0", "0.7", "0.7.0-rc1", "", "-1.0.0", "01.2.3"],
)
def test_parse_semver_rejects_invalid_tags(release_mod, tag: str) -> None:
    assert release_mod.parse_semver(tag) is None


def test_latest_semver_tag_picks_highest_valid_semver(release_mod) -> None:
    tags = ["0.9.0", "0.10.0", "0.2.0", "v9.0.0", "misc"]
    assert release_mod.latest_semver_tag(tags) == "0.10.0"


@pytest.mark.parametrize("tags", [[], ["v1.0.0", "latest"]])
def test_latest_semver_tag_returns_none_when_no_valid_tags(release_mod, tags: list[str]) -> None:
    assert release_mod.latest_semver_tag(tags) is None


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("feat: add foo", "minor"),
        ("feat(ui): add bar", "minor"),
        ("fix: bug", "patch"),
        ("fix(security): harden", "patch"),
        ("perf: prewarm", "patch"),
        ("perf(marimo): pool", "patch"),
        ("feat!: breaking", "major"),
        ("fix(api)!: change", "major"),
        ("feat: ok\n\nBREAKING CHANGE: dropped old endpoint", "major"),
        ("ci: update workflow", "skip"),
        ("chore(deps): bump foo", "skip"),
        ("docs: clarify readme", "skip"),
        ("refactor: simplify", "skip"),
        ("test: add cases", "skip"),
        ("style: fmt", "skip"),
        ("build: makefile", "skip"),
        ("plain commit message", "skip"),
        ("feat: cool [skip release]", "skip"),
        ("fix: bug [no-release]", "skip"),
        ("chore: bump [major]", "major"),
        ("fix: big [minor]", "minor"),
        ("ci: ship [patch]", "patch"),
    ],
)
def test_detect_bump_from_commit_message(release_mod, message: str, expected: str) -> None:
    assert release_mod.detect_bump(message) == expected


@pytest.mark.parametrize(
    ("message", "part", "expected"),
    [
        ("ci: foo", "patch", "patch"),
        ("fix: foo", "minor", "minor"),
        ("fix: foo", "major", "major"),
        ("feat: foo", "auto", "minor"),
        ("feat: foo", "", "minor"),
    ],
)
def test_detect_bump_explicit_part(release_mod, message: str, part: str, expected: str) -> None:
    assert release_mod.detect_bump(message, part=part) == expected


def test_detect_bump_rejects_invalid_part(release_mod) -> None:
    with pytest.raises(ValueError):
        release_mod.detect_bump("feat: foo", part="invalid")


@pytest.mark.parametrize(
    ("current", "part", "expected"),
    [
        ("0.7.0", "patch", "0.7.1"),
        ("0.7.0", "minor", "0.8.0"),
        ("0.7.0", "major", "1.0.0"),
        (None, "patch", "0.0.1"),
        (None, "minor", "0.1.0"),
        (None, "major", "1.0.0"),
    ],
)
def test_bump_semver(release_mod, current: str | None, part: str, expected: str) -> None:
    assert release_mod.bump_semver(current, part) == expected


def test_bump_semver_rejects_skip(release_mod) -> None:
    with pytest.raises(ValueError):
        release_mod.bump_semver("0.7.0", "skip")


def _run_cli(tags_input: str, commit_msg: str, extra_args: list[str] | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["COMMIT_MSG"] = commit_msg
    cmd = [sys.executable, str(SCRIPT_PATH), "--tags-stdin", "--part", "auto", *(extra_args or [])]
    return subprocess.run(
        cmd,
        input=tags_input,
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )


def test_cli_release_case() -> None:
    result = _run_cli("0.6.0\n0.7.0\n", "feat: new export")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines == ["bump=minor", "current_tag=0.7.0", "next_tag=0.8.0"]


def test_cli_skip_case() -> None:
    result = _run_cli("0.7.0\n", "ci: tweak workflow")
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines == ["bump=skip", "current_tag=0.7.0", "next_tag="]


def test_cli_writes_github_output(tmp_path: Path) -> None:
    out_file = tmp_path / "github_output.txt"
    result = _run_cli(
        "0.6.0\n0.7.0\n",
        "feat: new export",
        extra_args=["--github-output", str(out_file)],
    )
    assert result.returncode == 0, result.stderr
    expected = ["bump=minor", "current_tag=0.7.0", "next_tag=0.8.0"]
    assert result.stdout.strip().splitlines() == expected
    assert out_file.read_text(encoding="utf-8").strip().splitlines() == expected


def test_release_workflow_structure() -> None:
    assert WORKFLOW_PATH.is_file(), f"Missing workflow file: {WORKFLOW_PATH}"
    text = WORKFLOW_PATH.read_text(encoding="utf-8")

    # Push trigger on main with required app paths
    assert re.search(r"^\s+push:\n\s+branches:\s*\[?\s*main\s*\]?", text, re.MULTILINE)
    for app_path in (
        "cmd/**",
        "internal/**",
        "worker/studio_worker/**",
        "worker/pyproject.toml",
        "Dockerfile",
    ):
        assert app_path in text, f"Missing push path filter: {app_path}"

    # Manual workflow_dispatch choices
    assert "workflow_dispatch:" in text
    dispatch_section = text.split("workflow_dispatch:", 1)[1].split("\npermissions:", 1)[0]
    for choice in ("auto", "patch", "minor", "major"):
        assert re.search(rf"^\s*-\s*{choice}\s*$", dispatch_section, re.MULTILINE), (
            f"Missing workflow_dispatch option: {choice}"
        )

    # Least-privilege permissions at top level and job level
    assert re.search(r"^permissions:\n  contents: read\s*$", text, re.MULTILINE)
    assert re.search(r"^    permissions:\n      contents: write\s*$", text, re.MULTILINE)

    # Non-cancelling concurrency
    assert re.search(r"^concurrency:\n(?:  .+\n)*  cancel-in-progress: false\s*$", text, re.MULTILINE)

    # Pinned checkout SHA
    assert "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in text

    # Tag guard, bare-semver regex validation, annotated tag, and gh release flags
    assert "git tag --points-at HEAD" in text
    assert r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$" in text
    assert "tag -a" in text
    assert "gh " in text
    assert "--generate-notes" in text
    assert "--target" in text

    # No unsafe commit message expression interpolation
    assert "${{ github.event.head_commit.message }}" not in text
