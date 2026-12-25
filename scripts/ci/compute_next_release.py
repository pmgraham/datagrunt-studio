#!/usr/bin/env python3
"""Compute the next bare-semver release tag from git tags and commit metadata."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

_GIT_TIMEOUT_SECONDS = 15
_VALID_BUMPS = ("patch", "minor", "major")
_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
_BREAKING_SUBJECT_RE = re.compile(r"^[a-z]+(?:\([^)]+\))?!:")
_BREAKING_FOOTER_RE = re.compile(r"^BREAKING[ -]CHANGE:")
_CONVENTIONAL_SUBJECT_RE = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]+\))?:")
_SKIP_MARKERS = ("[skip release]", "[no-release]")
_EXPLICIT_MARKERS = (("[major]", "major"), ("[minor]", "minor"), ("[patch]", "patch"))


def parse_semver(tag: str) -> tuple[int, int, int] | None:
    """Parse a strict bare semver tag (X.Y.Z) into integer components."""
    if not isinstance(tag, str):
        return None
    match = _SEMVER_RE.fullmatch(tag)
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def latest_semver_tag(tags: Iterable[str]) -> str | None:
    """Return the numerically largest valid bare-semver tag, or None if none match."""
    best_version: tuple[int, int, int] | None = None
    best_tag: str | None = None
    for tag in tags:
        parsed = parse_semver(tag)
        if parsed is None:
            continue
        if best_version is None or parsed > best_version:
            best_version = parsed
            best_tag = tag
    return best_tag


def detect_bump(commit_message: str, part: str = "auto") -> str:
    """Determine release bump ('major', 'minor', 'patch', or 'skip') from inputs."""
    if not isinstance(part, str):
        raise ValueError(f"invalid release part: {part!r}")
    normalized = part.strip().lower()
    if normalized in _VALID_BUMPS:
        return normalized
    if normalized not in ("auto", ""):
        raise ValueError(f"invalid release part: {part!r}")
    if not isinstance(commit_message, str):
        raise ValueError("commit_message must be a string")

    lowered = commit_message.lower()
    if any(marker in lowered for marker in _SKIP_MARKERS):
        return "skip"
    for marker, bump in _EXPLICIT_MARKERS:
        if marker in lowered:
            return bump

    lines = commit_message.lstrip().splitlines()
    if not lines:
        return "skip"
    subject = lines[0]
    if _BREAKING_SUBJECT_RE.match(subject):
        return "major"
    if any(_BREAKING_FOOTER_RE.match(line) for line in lines[1:]):
        return "major"

    match = _CONVENTIONAL_SUBJECT_RE.match(subject)
    if match is None:
        return "skip"
    commit_type = match.group("type")
    if commit_type == "feat":
        return "minor"
    if commit_type in ("fix", "perf"):
        return "patch"
    return "skip"


def bump_semver(current: str | None, part: str) -> str:
    """Increment a bare semver string (or 0.0.0 when None) by the requested part."""
    if not isinstance(part, str) or part not in _VALID_BUMPS:
        raise ValueError(f"invalid bump part: {part!r}")
    if current is None:
        major, minor, patch = 0, 0, 0
    else:
        parsed = parse_semver(current)
        if parsed is None:
            raise ValueError(f"invalid semver tag: {current!r}")
        major, minor, patch = parsed

    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _run_git(args: list[str]) -> str:
    """Run a bounded git command without a shell and return stdout."""
    try:
        result = subprocess.run(
            ["git", *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_SECONDS,
            shell=False,
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed (exit {exc.returncode}): {stderr}") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"git {' '.join(args)} timed out after {_GIT_TIMEOUT_SECONDS}s") from exc
    return result.stdout


def _read_tags(from_stdin: bool) -> list[str]:
    raw = sys.stdin.read() if from_stdin else _run_git(["tag", "-l"])
    return [line.strip() for line in raw.splitlines() if line.strip()]


def _read_commit_message(explicit: str | None) -> str:
    if explicit is not None:
        return explicit
    if "COMMIT_MSG" in os.environ:
        return os.environ["COMMIT_MSG"]
    return _run_git(["log", "-1", "--pretty=%B"])


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compute next bare-semver release tag.")
    parser.add_argument("--tags-stdin", action="store_true", help="Read candidate tags from stdin.")
    parser.add_argument("--part", default="auto", help="Bump override: auto, patch, minor, or major.")
    parser.add_argument("--commit-message", default=None, help="Explicit commit message.")
    parser.add_argument("--github-output", default="", help="Path to append GitHub Actions outputs.")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = _build_parser().parse_args(argv)
    try:
        tags = _read_tags(args.tags_stdin)
        commit_message = _read_commit_message(args.commit_message)
        current_tag = latest_semver_tag(tags) or ""
        bump = detect_bump(commit_message, args.part)
        next_tag = bump_semver(current_tag or None, bump) if bump != "skip" else ""
        output = f"bump={bump}\ncurrent_tag={current_tag}\nnext_tag={next_tag}\n"
        sys.stdout.write(output)
        if args.github_output:
            with Path(args.github_output).open("a", encoding="utf-8") as fh:
                fh.write(output)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
