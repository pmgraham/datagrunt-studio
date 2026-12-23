#!/usr/bin/env python3
"""Parallel Dependabot PR and issue auto-resolver with zero-functional-loss verification."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import os
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import tomllib
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Final

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

_DEFAULT_MODELS: Final[tuple[str, ...]] = ("gemini-helium", "gemini-4-neon")
_RETRYABLE_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "429",
    "resource_exhausted",
    "quota exceeded",
    "503",
    "unavailable",
    "high demand",
)
_GIT_REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/@~^][A-Za-z0-9._/@~^-]*$")
_REPO_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
_SHORT_OR_FULL_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^(?:sha256:)?[0-9a-f]{7,64}$", re.IGNORECASE)
_FULL_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")
_SEMVER_RE: Final[re.Pattern[str]] = re.compile(r"^[vV=<>~^!]*\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_TRUSTED_BOT_LOGINS: Final[frozenset[str]] = frozenset({"dependabot[bot]", "app/dependabot"})
_TRUSTED_ISSUE_ASSOCIATIONS: Final[frozenset[str]] = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_GOMOD_FILES: Final[frozenset[str]] = frozenset({"go.mod", "go.sum"})
_UV_FILES: Final[frozenset[str]] = frozenset({"worker/pyproject.toml", "worker/uv.lock"})
_CI_WORKFLOW_NAMES: Final[frozenset[str]] = frozenset({"ci"})
_CI_CHECK_NAMES: Final[frozenset[str]] = frozenset(
    {"Python worker (pytest + ruff)", "Go web app (vet + test -race + smoke)"}
)

_CMD_TIMEOUT_SECONDS: Final[float] = 30.0
_TEST_TIMEOUT_SECONDS: Final[float] = 300.0
_SMOKE_TIMEOUT_SECONDS: Final[float] = 120.0
_CI_POLL_INTERVAL_SECONDS: Final[float] = 10.0
_CI_MAX_POLL_SECONDS: Final[float] = 600.0
_REBASE_GRACE_SECONDS: Final[float] = 180.0
_MAX_DIFF_CHARS: Final[int] = 25_000
_MAX_BODY_CHARS: Final[int] = 12_000
_NEEDS_HUMAN_REVIEW_LABEL: Final[str] = "needs-human-review"
_NEEDS_HUMAN_REVIEW_COLOR: Final[str] = "d93f0b"
_NEEDS_HUMAN_REVIEW_DESC: Final[str] = "Automated Dependabot resolver blocked this item and requires human review"

_PORT_LOCK = threading.Lock()
_RECENT_PORTS: set[int] = set()
_LABEL_LOCK = threading.Lock()
_ENSURED_LABELS: set[tuple[str, str]] = set()
_GIT_REPO_LOCK = threading.Lock()
_ENV_LOCK = threading.Lock()

_SCRUBBED_ENV_VARS: Final[tuple[str, ...]] = (
    "SITE_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "SITE_APP_PRIVATE_KEY",
    "GIT_CONFIG_COUNT",
)
_SNAPSHOT_SCRUBBED_ENV_VARS: Final[tuple[str, ...]] = _SCRUBBED_ENV_VARS + (
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OLLAMA_HOST",
    "USE_VERTEX",
    "GCP_PROJECT",
    "GCP_LOCATION",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
)
_TOOL_PATH_ARG_KEYS: Final[tuple[str, ...]] = (
    "path",
    "file_path",
    "directory_path",
    "TargetFile",
    "output_path",
    "script_path",
    "ScriptPath",
    "Path",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
)
_SENSITIVE_FILENAMES: Final[frozenset[str]] = frozenset(
    {
        ".env",
        "providers.env",
        "providers.json",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        ".netrc",
        ".npmrc",
        ".pypirc",
        "credentials.json",
    }
)
_SENSITIVE_SUFFIXES: Final[tuple[str, ...]] = (".pem", ".key", ".p12", ".pfx")
_SENSITIVE_DIR_PARTS: Final[frozenset[str]] = frozenset(
    {
        ".git",
        ".antigravity_sessions",
        ".antigravity_brain",
    }
)
_SCHEME_RE: Final[re.Pattern[str]] = re.compile(r"^([a-zA-Z][a-zA-Z0-9+.-]*):")

_BREAKING_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("breaking_change_header", re.compile(r"\bBREAKING[ -]CHANGE\b")),
    (
        "breaking_changes_phrase",
        re.compile(
            r"(?<!no\s)(?<!without\s)(?<!non-)\bbreaking\s+changes?\b",
            re.IGNORECASE,
        ),
    ),
    ("backward_incompatible", re.compile(r"\bbackwards?[- ]incompatible\b", re.IGNORECASE)),
    ("drops_support", re.compile(r"\bdrops?\s+(?:support\s+for\s+)?[a-z0-9._-]+", re.IGNORECASE)),
    ("no_longer_supported", re.compile(r"\bno\s+longer\s+supported\b", re.IGNORECASE)),
)
_PYTEST_LINE_RE: Final[re.Pattern[str]] = re.compile(
    r"^([^\s]+?\.py::\S+)\s+(PASSED|FAILED|ERROR|SKIPPED)(?:\s+\[.*\])?$"
)
_PYTEST_SUMMARY_RE: Final[re.Pattern[str]] = re.compile(r"^(FAILED|ERROR|SKIPPED)\s+([^\s]+?\.py::\S+)")
_TITLE_BUMP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:bumps?|updates?|upgrades?)\s+([^\s]+?)(?:\s+requirement)?\s+from\s+([^\s,;]+)\s+(?:to|->|→)\s+([^\s,;]+)",
    re.IGNORECASE,
)
_TITLE_BUMP_IN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:bumps?|updates?|upgrades?)\s+([^\s]+?)(?:\s+requirement)?\s+(?:to|->|→)\s+([^\s,;]+)",
    re.IGNORECASE,
)
_BODY_BUMPS_RE: Final[re.Pattern[str]] = re.compile(
    r"Bumps\s+\[([^\]]+)\](?:\([^)]*\))?\s+from\s+`?([^\s`]+)`?\s+to\s+`?([^\s`]+)`?",
    re.IGNORECASE,
)
_GO_REQ_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:requires?\s+go|minimum\s+go(?:\s+version)?|go\s+version)\s*(?:>=?\s*)?(\d+\.\d+(?:\.\d+)?)"
    r"|\bgo\s+(\d+\.\d+(?:\.\d+)?)(?:\+|\s+or\s+(?:later|higher|newer))",
    re.IGNORECASE,
)
_PY_REQ_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:requires[- ]python\s*=\s*[\"']>=?|requires?\s+python\s*(?:>=?\s*)?|python\s*>=)\s*(\d+\.\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_PY_DROP_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:drops?\s+(?:support\s+for\s+)?python|python\s+(\d+\.\d+)\s+(?:is\s+)?no\s+longer\s+supported)"
    r"(?:\s+(\d+\.\d+))?",
    re.IGNORECASE,
)
_USES_RE: Final[re.Pattern[str]] = re.compile(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)(.*)$")


def validate_repo(repo: str) -> str:
    """Validate a GitHub `owner/repo` identifier, rejecting traversal, whitespace, and leading dashes."""
    if not isinstance(repo, str) or not repo or len(repo) > 200:
        raise ValueError(f"Invalid repository identifier: {repo!r}")
    if any(ch.isspace() for ch in repo) or repo.startswith("-") or ".." in repo:
        raise ValueError(f"Invalid repository identifier: {repo!r}")
    parts = repo.split("/")
    if len(parts) != 2:
        raise ValueError(f"Repository must be in 'owner/repo' format: {repo!r}")
    owner, name = parts
    if _REPO_SEGMENT_RE.fullmatch(owner) is None or _REPO_SEGMENT_RE.fullmatch(name) is None:
        raise ValueError(f"Invalid repository owner or name in {repo!r}")
    return repo


def validate_git_ref(ref: str) -> str:
    """Validate a git commit/ref argument, rejecting leading dashes, traversal, and whitespace."""
    if not isinstance(ref, str) or not ref or len(ref) > 256:
        raise ValueError(f"Invalid git ref: {ref!r}")
    if ref.startswith("-") or ".." in ref or _GIT_REF_RE.fullmatch(ref) is None:
        raise ValueError(f"Invalid git ref: {ref!r}")
    return ref


def validate_positive_int(val: int | str) -> int:
    """Validate a positive integer PR or issue number, rejecting booleans and non-positive values."""
    if isinstance(val, bool):
        raise ValueError(f"Boolean is not a valid positive integer: {val!r}")
    if isinstance(val, int):
        if val <= 0:
            raise ValueError(f"Value must be a positive integer: {val!r}")
        return val
    if isinstance(val, str):
        cleaned = val.strip()
        if not cleaned.isdigit():
            raise ValueError(f"Invalid positive integer string: {val!r}")
        parsed = int(cleaned)
        if parsed <= 0:
            raise ValueError(f"Value must be a positive integer: {val!r}")
        return parsed
    raise ValueError(f"Expected int or str for positive integer, got {type(val).__name__}")


def _validate_relative_path(raw: str) -> str:
    """Validate and normalize a relative POSIX repository path, rejecting traversal and NUL bytes."""
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw or "\\" in raw:
        raise ValueError(f"Invalid repository file path: {raw!r}")
    if raw.startswith("/"):
        raise ValueError(f"Absolute paths are not allowed: {raw!r}")
    posix = PurePosixPath(raw)
    if ".." in posix.parts or "." in posix.parts:
        raise ValueError(f"Path traversal is not allowed: {raw!r}")
    normalized = posix.as_posix()
    if normalized in ("", ".") or normalized.startswith(".git/"):
        raise ValueError(f"Invalid repository file path: {raw!r}")
    return normalized


@dataclass(frozen=True)
class VerificationSnapshot:
    """Immutable verification snapshot of Go and Python test/lint/smoke state at a commit."""

    label: str
    commit_sha: str
    go_vet_ok: bool
    go_tests_passed: tuple[str, ...]
    go_tests_failed: tuple[str, ...]
    go_tests_skipped: tuple[str, ...]
    py_tests_passed: tuple[str, ...]
    py_tests_failed: tuple[str, ...]
    py_tests_skipped: tuple[str, ...]
    ruff_ok: bool
    smoke_ok: bool
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Serialize snapshot to a JSON-compatible dictionary."""
        return {
            "label": self.label,
            "commit_sha": self.commit_sha,
            "go_vet_ok": self.go_vet_ok,
            "go_tests_passed": list(self.go_tests_passed),
            "go_tests_failed": list(self.go_tests_failed),
            "go_tests_skipped": list(self.go_tests_skipped),
            "py_tests_passed": list(self.py_tests_passed),
            "py_tests_failed": list(self.py_tests_failed),
            "py_tests_skipped": list(self.py_tests_skipped),
            "ruff_ok": self.ruff_ok,
            "smoke_ok": self.smoke_ok,
            "errors": list(self.errors),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> VerificationSnapshot:
        """Deserialize a snapshot from a JSON-loaded mapping."""
        if not isinstance(data, Mapping):
            raise ValueError("Snapshot payload must be a mapping")

        def _tuple_strs(key: str) -> tuple[str, ...]:
            raw = data.get(key, ())
            if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
                raise ValueError(f"Snapshot field '{key}' must be a sequence of strings")
            return tuple(str(item) for item in raw)

        return cls(
            label=str(data.get("label", "")),
            commit_sha=str(data.get("commit_sha", "")),
            go_vet_ok=bool(data.get("go_vet_ok", False)),
            go_tests_passed=_tuple_strs("go_tests_passed"),
            go_tests_failed=_tuple_strs("go_tests_failed"),
            go_tests_skipped=_tuple_strs("go_tests_skipped"),
            py_tests_passed=_tuple_strs("py_tests_passed"),
            py_tests_failed=_tuple_strs("py_tests_failed"),
            py_tests_skipped=_tuple_strs("py_tests_skipped"),
            ruff_ok=bool(data.get("ruff_ok", False)),
            smoke_ok=bool(data.get("smoke_ok", False)),
            errors=_tuple_strs("errors"),
        )


@dataclass(frozen=True)
class FunctionalLossReport:
    """Result of comparing before and after VerificationSnapshots for functional regressions."""

    has_functional_loss: bool
    missing_go_tests: tuple[str, ...]
    missing_py_tests: tuple[str, ...]
    new_go_failures: tuple[str, ...]
    new_py_failures: tuple[str, ...]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class DependencyUpdate:
    """Parsed dependency bump metadata from a Dependabot PR or issue."""

    package: str
    from_version: str
    to_version: str
    ecosystem: str
    bump_type: str


@dataclass(frozen=True)
class BreakingChangeReport:
    """Assessment of potential breaking changes across deterministic and optional AI checks."""

    has_breaking_changes: bool
    confidence: str
    reasons: tuple[str, ...]
    signals: tuple[str, ...]
    ai_reviewed: bool
    ai_model: str | None


@dataclass(frozen=True)
class ResolutionResult:
    """Outcome record for evaluating or resolving a single Dependabot PR or issue."""

    kind: str
    number: int
    action: str
    approved: bool
    merged: bool
    closed: bool
    summary: str
    details: dict[str, object] = field(default_factory=dict)


def run_command(
    cmd: Sequence[str],
    cwd: Path | str | None = None,
    *,
    timeout: float = _CMD_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess argv sequence with shell=False and a bounded timeout."""
    if isinstance(cmd, (str, bytes)) or not isinstance(cmd, Sequence) or not cmd:
        raise TypeError("cmd must be a non-empty sequence of string arguments")
    argv = list(cmd)
    if any(not isinstance(part, str) or not part for part in argv):
        raise ValueError("every command argument must be a non-empty string")
    if timeout <= 0 or timeout > 1800:
        raise ValueError(f"timeout out of bounds (0, 1800]: {timeout}")
    try:
        res = subprocess.run(
            argv,
            shell=False,
            text=True,
            capture_output=True,
            cwd=cwd,
            timeout=timeout,
            env=dict(env) if env is not None else None,
        )
        return res.returncode, res.stdout.strip(), res.stderr.strip()
    except subprocess.TimeoutExpired as exc:
        return 124, (exc.stdout or "").strip(), f"Command timed out after {timeout}s: {' '.join(argv)}"
    except OSError as exc:
        return 127, "", f"Failed to execute {argv[0]}: {exc}"


def is_trusted_dependabot_pr(pr_meta: Mapping[str, object], expected_repo: str) -> tuple[bool, str]:
    """Verify PR originates from trusted Dependabot in the expected repository and is not a draft or fork."""
    checked_repo = validate_repo(expected_repo)
    expected_owner, _ = checked_repo.split("/")
    if not isinstance(pr_meta, Mapping):
        return False, "PR metadata must be a mapping"

    author = pr_meta.get("author")
    login = author.get("login") if isinstance(author, Mapping) else None
    if not isinstance(login, str) or login not in _TRUSTED_BOT_LOGINS:
        return False, f"Untrusted PR author login: {login!r}"

    is_draft = pr_meta.get("isDraft")
    if is_draft is not None and is_draft is not False:
        return False, "Draft PRs are excluded from auto-resolution"

    if "isCrossRepository" in pr_meta and pr_meta["isCrossRepository"] is not None:
        if pr_meta["isCrossRepository"] is not False:
            return False, "Cross-repository / fork PRs are untrusted"

    if "headRepositoryOwner" in pr_meta and pr_meta["headRepositoryOwner"] is not None:
        head_owner = pr_meta["headRepositoryOwner"]
        head_login = head_owner.get("login") if isinstance(head_owner, Mapping) else None
        if not isinstance(head_login, str) or head_login.lower() != expected_owner.lower():
            return False, f"Untrusted headRepositoryOwner: {head_login!r} != {expected_owner!r}"

    return True, f"Trusted Dependabot PR from {login}"


def is_trusted_dependabot_issue(issue_meta: Mapping[str, object]) -> tuple[bool, str]:
    """Verify issue was opened by Dependabot or labeled 'dependabot' by a repository maintainer."""
    if not isinstance(issue_meta, Mapping):
        return False, "Issue metadata must be a mapping"

    author = issue_meta.get("author")
    if not isinstance(author, Mapping):
        author = issue_meta.get("user")
    login = author.get("login") if isinstance(author, Mapping) else None
    if isinstance(login, str) and login in _TRUSTED_BOT_LOGINS:
        return True, f"Trusted Dependabot issue from {login}"

    raw_labels = issue_meta.get("labels", ())
    label_names: set[str] = set()
    if isinstance(raw_labels, Sequence) and not isinstance(raw_labels, (str, bytes)):
        for item in raw_labels:
            if isinstance(item, Mapping):
                name = item.get("name")
                if isinstance(name, str) and name.strip():
                    label_names.add(name.strip().lower())
            elif isinstance(item, str) and item.strip():
                label_names.add(item.strip().lower())

    raw_assoc = issue_meta.get("authorAssociation")
    if not raw_assoc:
        raw_assoc = issue_meta.get("author_association")
    assoc = str(raw_assoc or "").upper()
    if "dependabot" in label_names and assoc in _TRUSTED_ISSUE_ASSOCIATIONS:
        return True, f"Trusted dependabot-labeled issue from {assoc}"

    return False, f"Untrusted issue author={login!r}, association={assoc!r}, labels={sorted(label_names)}"


def _is_allowed_workflow_path(normalized_path: str) -> bool:
    posix = PurePosixPath(normalized_path)
    return posix.parent == PurePosixPath(".github/workflows") and posix.suffix in {".yml", ".yaml"} and bool(posix.stem)


def verify_changed_files_containment(changed_files: Sequence[str], ecosystem: str) -> tuple[bool, tuple[str, ...]]:
    """Enforce path traversal safety and strict per-ecosystem file allowlists."""
    if not changed_files:
        return False, ("<no-changed-files>",)

    violations: list[str] = []
    for raw in changed_files:
        try:
            norm = _validate_relative_path(raw)
        except ValueError:
            violations.append(str(raw))
            continue

        if ecosystem == "gomod":
            allowed = norm in _GOMOD_FILES
        elif ecosystem == "uv":
            allowed = norm in _UV_FILES
        elif ecosystem == "github-actions":
            allowed = _is_allowed_workflow_path(norm)
        elif ecosystem == "unknown":
            allowed = norm in _GOMOD_FILES or norm in _UV_FILES or _is_allowed_workflow_path(norm)
        else:
            allowed = False

        if not allowed:
            violations.append(norm)

    return len(violations) == 0, tuple(violations)


def _infer_ecosystem_from_files(changed_files: Sequence[str], title: str, body: str) -> str:
    ecosystems: set[str] = set()
    for raw in changed_files:
        try:
            norm = _validate_relative_path(raw)
        except ValueError:
            return "unknown"
        if norm in _GOMOD_FILES:
            ecosystems.add("gomod")
        elif norm in _UV_FILES:
            ecosystems.add("uv")
        elif _is_allowed_workflow_path(norm):
            ecosystems.add("github-actions")
        else:
            ecosystems.add("other")

    if len(ecosystems) == 1 and "other" not in ecosystems:
        return next(iter(ecosystems))
    if not ecosystems:
        combined = f"{title}\n{body}".lower()
        if "in /worker" in combined or "pyproject.toml" in combined or "uv.lock" in combined:
            return "uv"
        if (
            "go.mod" in combined
            or "go.sum" in combined
            or "gomod" in combined
            or re.search(r"(?:^|[\s(`\"'])golang\.org/x/", combined) is not None
        ):
            return "gomod"
        if ".github/workflows" in combined or "github-actions" in combined or "actions/" in combined:
            return "github-actions"
    return "unknown"


def _strip_py_extras(name: str) -> str:
    """Strip PEP 508 extras suffix (e.g. 'datagrunt[pdf,rationalize]' -> 'datagrunt')."""
    return re.sub(r"\s*\[[^\]]*\]", "", name).strip()


def _normalize_py_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _infer_ecosystem_from_repo(repo_dir: Path, package: str) -> str:
    """Infer ecosystem ('gomod', 'uv', 'github-actions', or 'unknown') from repo manifests."""
    pkg = package.strip()
    if not pkg:
        return "unknown"
    pkg_lower = pkg.lower()
    resolved_repo = Path(repo_dir).resolve()

    go_mod = resolved_repo / "go.mod"
    if go_mod.is_file():
        for raw_line in go_mod.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.split("//", 1)[0].strip()
            if not line or line in {"(", ")"}:
                continue
            if line.startswith("module ") or line.startswith("go ") or line.startswith("toolchain "):
                continue
            if line.startswith("require "):
                line = line[len("require ") :].strip()
                if not line or line == "(":
                    continue
            tokens = line.split()
            if tokens:
                mod_path = tokens[0].lower()
                if pkg_lower == mod_path or pkg_lower.startswith(f"{mod_path}/"):
                    return "gomod"

    pyproject = resolved_repo / "worker" / "pyproject.toml"
    if pyproject.is_file():
        norm_pkg = _normalize_py_pkg_name(_strip_py_extras(pkg))
        py_text = pyproject.read_text(encoding="utf-8", errors="replace")
        dep_specs: list[str] = []
        try:
            parsed = tomllib.loads(py_text)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            project = parsed.get("project")
            if isinstance(project, dict):
                deps = project.get("dependencies")
                if isinstance(deps, list):
                    dep_specs.extend(str(d) for d in deps)
                opt_deps = project.get("optional-dependencies")
                if isinstance(opt_deps, dict):
                    for group in opt_deps.values():
                        if isinstance(group, list):
                            dep_specs.extend(str(d) for d in group)
            dep_groups = parsed.get("dependency-groups")
            if isinstance(dep_groups, dict):
                for group in dep_groups.values():
                    if isinstance(group, list):
                        dep_specs.extend(str(d) for d in group if isinstance(d, str))
        else:
            dep_specs.extend(re.findall(r'["\']([^"\']+)["\']', py_text))

        for spec in dep_specs:
            match = re.match(r"^\s*([A-Za-z0-9._-]+)", spec)
            if match is not None and _normalize_py_pkg_name(match.group(1)) == norm_pkg:
                return "uv"

    wf_dir = resolved_repo / ".github" / "workflows"
    if wf_dir.is_dir():
        for wf_file in sorted(wf_dir.iterdir()):
            if not wf_file.is_file() or wf_file.suffix not in {".yml", ".yaml"}:
                continue
            for line in wf_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("#"):
                    continue
                uses_match = _USES_RE.match(line)
                if uses_match is None:
                    continue
                ref_spec = uses_match.group(1).strip("\"'")
                action_name, sep, _ = ref_spec.partition("@")
                if sep == "@" and (action_name.lower() == pkg_lower or action_name.lower().startswith(f"{pkg_lower}/")):
                    return "github-actions"

    return "unknown"


def _parse_semver_tuple(version: str) -> tuple[int, int, int] | None:
    cleaned = version.strip()
    if not cleaned:
        return None
    match = _SEMVER_RE.match(cleaned)
    if match is None:
        return None
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def _classify_bump(from_version: str, to_version: str) -> str:
    if _SHORT_OR_FULL_SHA_RE.fullmatch(from_version.strip()) or _SHORT_OR_FULL_SHA_RE.fullmatch(to_version.strip()):
        return "digest"
    from_ver = _parse_semver_tuple(from_version)
    to_ver = _parse_semver_tuple(to_version)
    if from_ver is None or to_ver is None:
        return "unknown"
    if to_ver[0] != from_ver[0]:
        return "major"
    if to_ver[1] != from_ver[1]:
        return "minor"
    if to_ver[2] != from_ver[2]:
        return "patch"
    return "patch" if from_version.strip() != to_version.strip() else "unknown"


def parse_dependency_update(title: str, body: str, changed_files: Sequence[str]) -> DependencyUpdate:
    """Extract package name, version transition, ecosystem, and semver bump type."""
    title_str = title or ""
    body_str = body or ""
    ecosystem = _infer_ecosystem_from_files(changed_files, title_str, body_str)

    package = ""
    from_version = ""
    to_version = ""

    match = _TITLE_BUMP_RE.search(title_str)
    if match is not None:
        package = match.group(1).strip("`\"' ")
        from_version = match.group(2).strip("`\"' ").rstrip(".")
        to_version = match.group(3).strip("`\"' ").rstrip(".")
    else:
        body_match = _BODY_BUMPS_RE.search(body_str)
        if body_match is not None:
            package = body_match.group(1).strip("`\"' ")
            from_version = body_match.group(2).strip("`\"' ").rstrip(".")
            to_version = body_match.group(3).strip("`\"' ").rstrip(".")
        else:
            to_match = _TITLE_BUMP_IN_RE.search(title_str)
            if to_match is not None:
                package = to_match.group(1).strip("`\"' ")
                to_version = to_match.group(2).strip("`\"' ").rstrip(".")
    if not package:
        body_title_match = _TITLE_BUMP_RE.search(body_str)
        if body_title_match is not None:
            package = body_title_match.group(1).strip("`\"' ")
            from_version = body_title_match.group(2).strip("`\"' ").rstrip(".")
            to_version = body_title_match.group(3).strip("`\"' ").rstrip(".")
        else:
            body_to_match = _TITLE_BUMP_IN_RE.search(body_str)
            if body_to_match is not None:
                package = body_to_match.group(1).strip("`\"' ")
                to_version = body_to_match.group(2).strip("`\"' ").rstrip(".")

    bump_type = _classify_bump(from_version, to_version)
    body_bumps = list(_BODY_BUMPS_RE.finditer(body_str))
    if len(body_bumps) > 1 and bump_type != "major":
        for bm in body_bumps:
            b_from = bm.group(2).strip("`\"' ").rstrip(".")
            b_to = bm.group(3).strip("`\"' ").rstrip(".")
            if _classify_bump(b_from, b_to) == "major":
                bump_type = "major"
                break

    return DependencyUpdate(
        package=package,
        from_version=from_version,
        to_version=to_version,
        ecosystem=ecosystem,
        bump_type=bump_type,
    )


def _read_repo_go_version(repo_dir: Path) -> tuple[int, int, int] | None:
    go_mod = repo_dir / "go.mod"
    if not go_mod.is_file():
        return None
    for line in go_mod.read_text(encoding="utf-8", errors="replace").splitlines():
        match = re.match(r"^\s*go\s+(\d+)\.(\d+)(?:\.(\d+))?\s*$", line)
        if match is not None:
            return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
    return None


def _read_repo_python_min_version(repo_dir: Path) -> tuple[int, int, int] | None:
    pyproject = repo_dir / "worker" / "pyproject.toml"
    if not pyproject.is_file():
        return None
    text = pyproject.read_text(encoding="utf-8", errors="replace")
    match = re.search(r'requires-python\s*=\s*"[^"]*?(\d+)\.(\d+)(?:\.(\d+))?[^"]*"', text)
    if match is not None:
        return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0))
    return None


def _added_diff_lines(diff_text: str) -> str:
    added: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return "\n".join(added)


def _extract_changed_workflow_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            rel = line[6:].strip()
            try:
                norm = _validate_relative_path(rel)
            except ValueError:
                continue
            if _is_allowed_workflow_path(norm) and norm not in seen:
                seen.add(norm)
                paths.append(norm)
    return paths


def _check_yaml_structure(content: str, path_label: str) -> list[str]:
    errors: list[str] = []
    if not content.strip():
        return [f"Workflow file {path_label} is empty"]

    try:
        import yaml  # type: ignore[import-not-found]
    except ImportError:
        yaml = None

    if yaml is not None:
        try:
            loaded = yaml.safe_load(content)
            if not isinstance(loaded, dict):
                errors.append(f"Workflow file {path_label} top-level YAML must be a mapping")
        except Exception as exc:
            errors.append(f"Workflow file {path_label} invalid YAML: {exc}")

    for lineno, line in enumerate(content.splitlines(), start=1):
        if "\t" in line[: len(line) - len(line.lstrip(" \t"))]:
            errors.append(f"{path_label}:{lineno}: tab indentation is invalid in YAML")
            break
    return errors


def _check_workflow_files(repo_dir: Path, diff_text: str) -> tuple[list[str], list[str]]:
    """Verify SHA pinning and YAML validity for GitHub Actions workflow files."""
    failures: list[str] = []
    signals: list[str] = []
    changed_paths = _extract_changed_workflow_paths(diff_text)

    if not changed_paths and (repo_dir / ".github" / "workflows").is_dir():
        for wf in sorted((repo_dir / ".github" / "workflows").iterdir()):
            if wf.is_file() and wf.suffix in {".yml", ".yaml"}:
                changed_paths.append(wf.relative_to(repo_dir).as_posix())

    for rel_path in changed_paths:
        target = repo_dir / rel_path
        if not target.is_file():
            continue
        content = target.read_text(encoding="utf-8", errors="replace")
        yaml_errs = _check_yaml_structure(content, rel_path)
        if yaml_errs:
            failures.extend(yaml_errs)
            signals.append("invalid_workflow_yaml")

        for lineno, line in enumerate(content.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            uses_match = _USES_RE.match(line)
            if uses_match is None:
                continue
            ref_spec = uses_match.group(1).strip("\"'")
            if ref_spec.startswith("./") or ref_spec.startswith("docker://"):
                continue
            if "@" not in ref_spec:
                failures.append(f"{rel_path}:{lineno}: action reference missing '@<sha>' pin: {ref_spec}")
                signals.append("unpinned_github_action")
                continue
            _, _, ref = ref_spec.partition("@")
            if _FULL_SHA_RE.fullmatch(ref) is None:
                failures.append(f"{rel_path}:{lineno}: action '{ref_spec}' is not pinned to a 40-char commit SHA")
                signals.append("unpinned_github_action")

    # Also inspect added `uses:` lines in diff_text directly in case repo_dir isn't checked out to PR head
    for line in _added_diff_lines(diff_text).splitlines():
        if line.strip().startswith("#"):
            continue
        uses_match = _USES_RE.match(line)
        if uses_match is None:
            continue
        ref_spec = uses_match.group(1).strip("\"'")
        if ref_spec.startswith("./") or ref_spec.startswith("docker://"):
            continue
        _, _, ref = ref_spec.partition("@")
        if not ref or _FULL_SHA_RE.fullmatch(ref) is None:
            msg = f"Diff adds non-40-char-SHA action reference: {ref_spec}"
            if msg not in failures:
                failures.append(msg)
            if "unpinned_github_action" not in signals:
                signals.append("unpinned_github_action")

    return failures, signals


def resolve_model_chain(raw_env: str | None = None) -> tuple[str, ...]:
    """Return ordered Antigravity models (primary gemini-helium, fallback gemini-4-neon)."""
    if raw_env is not None:
        source = raw_env
    else:
        with _ENV_LOCK:
            source = os.getenv("ANTIGRAVITY_MODELS", "")
    parsed = tuple(part.strip() for part in source.split(",") if part.strip())
    return parsed or _DEFAULT_MODELS


def is_retryable_model_error(exc: BaseException) -> bool:
    """Return True when an agent error reflects model quota (429) or capacity (503)."""
    text = str(exc).lower()
    return any(marker in text for marker in _RETRYABLE_ERROR_MARKERS)


def scrub_sensitive_env() -> list[str]:
    """Remove repository tokens and git auth headers from os.environ before Antigravity SDK launch."""
    removed: list[str] = []
    with _ENV_LOCK:
        for key in _SCRUBBED_ENV_VARS:
            if os.environ.pop(key, None) is not None:
                removed.append(key)
        for key in list(os.environ.keys()):
            if key.startswith("GIT_CONFIG_"):
                os.environ.pop(key, None)
                removed.append(key)
    return removed


def _extract_tool_paths(args: object) -> list[str] | None:
    if not isinstance(args, dict):
        return None
    paths: list[str] = []
    for key in _TOOL_PATH_ARG_KEYS:
        if key not in args or args[key] is None:
            continue
        val = args[key]
        if not isinstance(val, str) or not val.strip():
            return None
        paths.append(val.strip())
    return paths or None


def _resolve_tool_path(raw: str, *, base_dir: Path) -> Path | None:
    if "\x00" in raw:
        return None
    normalized = raw
    if normalized.lower().startswith("file://"):
        if not normalized.lower().startswith("file:///"):
            return None
        normalized = normalized[len("file://") :]
    elif _SCHEME_RE.match(normalized):
        return None

    candidate = Path(normalized).expanduser() if normalized.startswith("~") else Path(normalized)
    if not candidate.is_absolute():
        candidate = base_dir / candidate
    try:
        return candidate.resolve()
    except OSError:
        return None


def _is_sensitive_path(resolved: Path) -> bool:
    if any(part in _SENSITIVE_DIR_PARTS for part in resolved.parts):
        return True
    name = resolved.name.lower()
    if name == ".env.example":
        return False
    if name in _SENSITIVE_FILENAMES or name.startswith(".env."):
        return True
    return name.endswith(_SENSITIVE_SUFFIXES)


def _is_allowed_read_path(args: object, *, repo_dir: Path) -> bool:
    paths = _extract_tool_paths(args)
    if not paths:
        return False
    resolved_repo = repo_dir.resolve()
    for raw in paths:
        resolved = _resolve_tool_path(raw, base_dir=resolved_repo)
        if resolved is None or not resolved.is_relative_to(resolved_repo):
            return False
        if _is_sensitive_path(resolved):
            return False
    return True


def build_readonly_agent_policies(*, repo_dir: Path, policy_module: object | None = None) -> list[object]:
    """Build deny-all + strictly read-only Antigravity policies scoped to repo_dir."""
    if policy_module is None:
        from google.antigravity.hooks import policy as policy_module

    resolved_repo = repo_dir.resolve()

    def _allow_read(args: dict[str, object]) -> bool:
        return _is_allowed_read_path(args, repo_dir=resolved_repo)

    policies: list[object] = [
        policy_module.deny_all(),
        policy_module.deny(
            "run_command",
            name="deny_shell_execution",
            reason="Shell command execution is disabled during Dependabot breaking-change review.",
        ),
    ]
    workspace_only = getattr(policy_module, "workspace_only", None)
    if callable(workspace_only):
        policies.extend(workspace_only([resolved_repo]))

    for tool_name in ("view_file", "list_directory", "search_directory", "find_file"):
        policies.append(policy_module.allow(tool_name, when=_allow_read, name=f"allow_{tool_name}_readonly"))

    policies.append(policy_module.allow("finish", name="allow_finish"))
    return policies


async def _chat_with_model(
    model_name: str,
    *,
    system_instructions: str,
    prompt: str,
    app_data_dir: str,
    save_dir: str,
    repo_dir: Path,
    use_vertex: bool,
    gcp_project: str | None,
    gcp_location: str,
) -> str:
    from google.antigravity import Agent, BuiltinTools, CapabilitiesConfig, LocalAgentConfig
    from google.antigravity.hooks import policy

    capabilities = CapabilitiesConfig(
        enable_subagents=False,
        enabled_tools=[
            BuiltinTools.VIEW_FILE,
            BuiltinTools.LIST_DIR,
            BuiltinTools.SEARCH_DIR,
            BuiltinTools.FIND_FILE,
            BuiltinTools.FINISH,
        ],
    )
    policies = build_readonly_agent_policies(repo_dir=repo_dir, policy_module=policy)
    config_kwargs: dict[str, object] = {
        "model": model_name,
        "system_instructions": system_instructions,
        "app_data_dir": app_data_dir,
        "save_dir": save_dir,
        "workspaces": [str(repo_dir.resolve())],
        "capabilities": capabilities,
        "policies": policies,
    }
    if use_vertex:
        config_kwargs["vertex"] = True
        if gcp_project:
            config_kwargs["project"] = gcp_project
        if gcp_location:
            config_kwargs["location"] = gcp_location

    config = LocalAgentConfig(**config_kwargs)
    chunks: list[str] = []
    async with Agent(config) as agent:
        response = await agent.chat(prompt)
        async for token in response:
            chunks.append(str(token))
    return "".join(chunks)


def _extract_json_verdict(raw_text: str) -> dict[str, object] | None:
    text = raw_text.strip()
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidates = [fenced.group(1)] if fenced else []
    brace_start = text.find("{")
    brace_end = text.rfind("}")
    if brace_start != -1 and brace_end > brace_start:
        candidates.append(text[brace_start : brace_end + 1])

    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict) and "has_breaking_changes" in parsed:
                return parsed
        except json.JSONDecodeError:
            continue
    return None


async def _run_ai_breaking_change_review(
    update: DependencyUpdate,
    pr_body: str,
    diff_text: str,
    repo_dir: Path,
    *,
    models: Sequence[str] | None = None,
) -> tuple[dict[str, object] | None, str | None]:
    scrub_sensitive_env()

    resolved_repo = repo_dir.resolve()
    with tempfile.TemporaryDirectory(prefix="dg-ag-review-") as tmp_dir:
        save_dir = str(Path(tmp_dir) / "sessions")
        app_data_dir = str(Path(tmp_dir) / "brain")
        os.makedirs(save_dir, exist_ok=True)
        os.makedirs(app_data_dir, exist_ok=True)

        system_instructions = (
            "You are a read-only dependency security & compatibility reviewer for Datagrunt Studio.\n"
            f"Inspect code strictly under `{resolved_repo}` using read-only tools.\n"
            "Determine whether this dependency update introduces breaking changes affecting Datagrunt Studio.\n"
            "Respond ONLY with a single JSON object matching:\n"
            '{"has_breaking_changes": boolean, "confidence": "high"|"medium"|"low", '
            '"reasons": ["..."], "signals": ["..."]}'
        )
        prompt = (
            f"Package: {update.package}\n"
            f"Transition: {update.from_version} -> {update.to_version} "
            f"(ecosystem={update.ecosystem}, bump={update.bump_type})\n\n"
            f"--- PR BODY / RELEASE NOTES ---\n{pr_body[:_MAX_BODY_CHARS]}\n\n"
            f"--- GIT DIFF ---\n{diff_text[:_MAX_DIFF_CHARS]}"
        )

        with _ENV_LOCK:
            use_vertex = os.getenv("USE_VERTEX", "").lower() in ("true", "1", "yes")
            gcp_project = os.getenv("GCP_PROJECT")
            gcp_location = os.getenv("GCP_LOCATION", "us-central1")
        model_chain = tuple(models) if models is not None else resolve_model_chain()

        last_exc: Exception | None = None
        for idx, model_name in enumerate(model_chain):
            try:
                raw_output = await _chat_with_model(
                    model_name,
                    system_instructions=system_instructions,
                    prompt=prompt,
                    app_data_dir=app_data_dir,
                    save_dir=save_dir,
                    repo_dir=resolved_repo,
                    use_vertex=use_vertex,
                    gcp_project=gcp_project,
                    gcp_location=gcp_location,
                )
                return _extract_json_verdict(raw_output), model_name
            except Exception as exc:
                last_exc = exc
                if idx + 1 < len(model_chain) and is_retryable_model_error(exc):
                    continue
                return None, model_name

        if last_exc is not None:
            return None, model_chain[-1] if model_chain else None
    return None, None


def _has_ai_credentials() -> bool:
    with _ENV_LOCK:
        return bool(os.getenv("GEMINI_API_KEY")) or os.getenv("USE_VERTEX", "").lower() in ("true", "1", "yes")


def detect_breaking_changes(
    update: DependencyUpdate,
    pr_body: str,
    diff_text: str,
    repo_dir: Path,
    *,
    use_ai: bool = False,
) -> BreakingChangeReport:
    """Assess breaking changes deterministically, with optional read-only AI impact verification."""
    resolved_repo = Path(repo_dir).resolve()
    body_text = pr_body or ""
    diff_str = diff_text or ""
    added_diff = _added_diff_lines(diff_str)

    hard_failures: list[str] = []
    marker_reasons: list[str] = []
    signals: list[str] = []

    if update.bump_type == "major":
        signals.append("major_version_bump")

    for signal_name, pattern in _BREAKING_PATTERNS:
        if pattern.search(body_text):
            signals.append(signal_name)
            marker_reasons.append(f"Release notes match breaking-change marker '{signal_name}'")

    # Check Go minimum version compatibility against go.mod
    repo_go = _read_repo_go_version(resolved_repo)
    if repo_go is not None:
        for source_text in (body_text, added_diff):
            for match in _GO_REQ_RE.finditer(source_text):
                raw_ver = match.group(1) or match.group(2)
                req_ver = _parse_semver_tuple(raw_ver)
                if req_ver is not None and req_ver > repo_go:
                    signals.append("incompatible_go_version")
                    hard_failures.append(
                        f"Requires Go {raw_ver}, incompatible with repo go.mod Go "
                        f"{repo_go[0]}.{repo_go[1]}.{repo_go[2]}"
                    )

    # Check Python minimum version compatibility against worker/pyproject.toml
    repo_py = _read_repo_python_min_version(resolved_repo)
    if repo_py is not None:
        for source_text in (body_text, added_diff):
            for match in _PY_REQ_RE.finditer(source_text):
                raw_ver = match.group(1)
                req_ver = _parse_semver_tuple(raw_ver)
                if req_ver is not None and req_ver > repo_py:
                    signals.append("incompatible_python_version")
                    hard_failures.append(
                        f"Requires Python {raw_ver}, incompatible with worker/pyproject.toml "
                        f">={repo_py[0]}.{repo_py[1]}"
                    )
            for match in _PY_DROP_RE.finditer(source_text):
                raw_ver = match.group(1) or match.group(2)
                if raw_ver:
                    dropped_ver = _parse_semver_tuple(raw_ver)
                    if dropped_ver is not None and dropped_ver >= repo_py:
                        signals.append("drops_supported_python_version")
                        hard_failures.append(
                            f"Drops support for Python {raw_ver} required by worker/pyproject.toml "
                            f"(>={repo_py[0]}.{repo_py[1]})"
                        )

    if update.ecosystem == "github-actions":
        wf_failures, wf_signals = _check_workflow_files(resolved_repo, diff_str)
        hard_failures.extend(wf_failures)
        signals.extend(wf_signals)

    ai_reviewed = False
    ai_model: str | None = None
    ai_confirmed_zero_impact = False

    should_run_ai = use_ai and _has_ai_credentials() and (update.bump_type == "major" or bool(marker_reasons))
    if should_run_ai:
        verdict, ai_model = asyncio.run(_run_ai_breaking_change_review(update, body_text, diff_str, resolved_repo))
        if verdict is not None:
            ai_reviewed = True
            ai_has_breaking = verdict.get("has_breaking_changes")
            ai_reasons = [str(r) for r in verdict.get("reasons", []) if str(r).strip()]
            ai_signals = [str(s) for s in verdict.get("signals", []) if str(s).strip()]
            signals.extend(ai_signals)

            if ai_has_breaking is True:
                dedup_reasons = tuple(dict.fromkeys(hard_failures + marker_reasons + ai_reasons))
                dedup_signals = tuple(dict.fromkeys(signals))
                return BreakingChangeReport(
                    has_breaking_changes=True,
                    confidence=str(verdict.get("confidence", "high")),
                    reasons=dedup_reasons or ("AI review reported breaking changes",),
                    signals=dedup_signals,
                    ai_reviewed=True,
                    ai_model=ai_model,
                )
            if ai_has_breaking is False:
                ai_confirmed_zero_impact = True
        else:
            signals.append("ai_review_inconclusive")

    reasons: list[str] = list(hard_failures)
    if marker_reasons and not ai_confirmed_zero_impact:
        reasons.extend(marker_reasons)
    if update.bump_type == "major" and marker_reasons and not ai_confirmed_zero_impact:
        reasons.append("Major version bump with breaking-change markers requires confirmed zero impact")

    dedup_reasons = tuple(dict.fromkeys(reasons))
    dedup_signals = tuple(dict.fromkeys(signals))
    has_breaking = bool(dedup_reasons)

    if has_breaking:
        confidence = "high" if hard_failures or ai_reviewed else "medium"
    elif update.bump_type == "major" and not ai_reviewed:
        confidence = "medium"
    else:
        confidence = "high"

    return BreakingChangeReport(
        has_breaking_changes=has_breaking,
        confidence=confidence,
        reasons=dedup_reasons,
        signals=dedup_signals,
        ai_reviewed=ai_reviewed,
        ai_model=ai_model,
    )


def parse_go_test_json(stdout: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Parse `go test -race -json ./...` output into sorted `(passed, failed, skipped)` keys."""
    statuses: dict[str, str] = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped or not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        action = event.get("Action")
        pkg = event.get("Package")
        test = event.get("Test")
        if action in {"pass", "fail", "skip"} and isinstance(pkg, str) and pkg and isinstance(test, str) and test:
            key = f"{pkg}::{test}"
            prev = statuses.get(key)
            if prev == "fail":
                continue
            statuses[key] = str(action)

    passed = sorted(k for k, v in statuses.items() if v == "pass")
    failed = sorted(k for k, v in statuses.items() if v == "fail")
    skipped = sorted(k for k, v in statuses.items() if v == "skip")
    return tuple(passed), tuple(failed), tuple(skipped)


def parse_pytest_verbose(stdout: str) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Parse `pytest -v` output into sorted `(passed, failed, skipped)` node IDs."""
    statuses: dict[str, str] = {}
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _PYTEST_LINE_RE.match(stripped)
        if match is not None:
            nodeid, state = match.group(1), match.group(2)
        else:
            sum_match = _PYTEST_SUMMARY_RE.match(stripped)
            if sum_match is None:
                continue
            state, nodeid = sum_match.group(1), sum_match.group(2)

        if state in {"FAILED", "ERROR"}:
            statuses[nodeid] = "fail"
        elif state == "SKIPPED":
            if statuses.get(nodeid) != "fail":
                statuses[nodeid] = "skip"
        elif state == "PASSED":
            if statuses.get(nodeid) not in {"fail", "skip"}:
                statuses[nodeid] = "pass"

    passed = sorted(k for k, v in statuses.items() if v == "pass")
    failed = sorted(k for k, v in statuses.items() if v == "fail")
    skipped = sorted(k for k, v in statuses.items() if v == "skip")
    return tuple(passed), tuple(failed), tuple(skipped)


def _allocate_loopback_port() -> int:
    with _PORT_LOCK:
        if len(_RECENT_PORTS) > 128:
            _RECENT_PORTS.clear()
        for _ in range(32):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", 0))
                port = int(sock.getsockname()[1])
            if port not in _RECENT_PORTS:
                _RECENT_PORTS.add(port)
                return port
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = int(sock.getsockname()[1])
        _RECENT_PORTS.add(port)
        return port


def _clean_uv_env() -> dict[str, str]:
    with _ENV_LOCK:
        env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    return env


def _clean_snapshot_env() -> dict[str, str]:
    """Return a copy of os.environ stripped of virtualenv, repo tokens, git auth, and AI provider credentials."""
    with _ENV_LOCK:
        env = dict(os.environ)
    env.pop("VIRTUAL_ENV", None)
    for key in _SNAPSHOT_SCRUBBED_ENV_VARS:
        env.pop(key, None)
    for key in [k for k in env if k.startswith("GIT_CONFIG_")]:
        env.pop(key, None)
    return env


def _ensure_worker_venv(worker_dir: Path, errors: list[str]) -> tuple[Path | None, Path | None]:
    venv_pytest = worker_dir / ".venv" / "bin" / "pytest"
    venv_ruff = worker_dir / ".venv" / "bin" / "ruff"
    if venv_pytest.is_file() and venv_ruff.is_file():
        return venv_pytest, venv_ruff

    uv_bin = shutil.which("uv")
    if uv_bin is not None and (worker_dir / "pyproject.toml").is_file():
        uv_env = _clean_snapshot_env()
        rc, _, err = run_command(
            [uv_bin, "sync", "--extra", "dev", "--offline"],
            cwd=worker_dir,
            timeout=180.0,
            env=uv_env,
        )
        if rc != 0:
            rc, _, err = run_command([uv_bin, "sync", "--extra", "dev"], cwd=worker_dir, timeout=180.0, env=uv_env)
        if rc != 0:
            errors.append(f"uv sync failed in {worker_dir}: {err}")

    if venv_pytest.is_file() and venv_ruff.is_file():
        return venv_pytest, venv_ruff

    sys_pytest = Path(shutil.which("pytest")) if shutil.which("pytest") else None
    sys_ruff = Path(shutil.which("ruff")) if shutil.which("ruff") else None
    return sys_pytest, sys_ruff


def capture_snapshot(repo_dir: Path, label: str, *, run_smoke: bool = True) -> VerificationSnapshot:
    """Run Go vet/test, Python pytest/ruff, and optional isolated loopback smoke test."""
    resolved_repo = Path(repo_dir).resolve()
    errors: list[str] = []
    clean_env = _clean_snapshot_env()

    rc_sha, commit_sha, _ = run_command(["git", "rev-parse", "HEAD"], cwd=resolved_repo, env=clean_env)
    if rc_sha != 0 or not commit_sha:
        commit_sha = "unknown"

    # Ensure worker/.venv exists BEFORE running Go tests so
    # TestSupervisorStartsRealPythonWorkerAndShutsDownCleanly executes instead of skipping.
    worker_dir = resolved_repo / "worker"
    pytest_bin: Path | None = None
    ruff_bin: Path | None = None
    if worker_dir.is_dir():
        pytest_bin, ruff_bin = _ensure_worker_venv(worker_dir, errors)

    go_bin = shutil.which("go")
    if go_bin is None:
        go_vet_ok = False
        go_passed: tuple[str, ...] = ()
        go_failed: tuple[str, ...] = ()
        go_skipped: tuple[str, ...] = ()
        errors.append("go binary not found in PATH")
    else:
        rc_vet, _, err_vet = run_command(
            [go_bin, "vet", "./..."],
            cwd=resolved_repo,
            timeout=_TEST_TIMEOUT_SECONDS,
            env=clean_env,
        )
        go_vet_ok = rc_vet == 0
        if not go_vet_ok:
            errors.append(f"go vet failed: {err_vet}")

        rc_go_test, out_go_test, err_go_test = run_command(
            [go_bin, "test", "-race", "-json", "./..."],
            cwd=resolved_repo,
            timeout=_TEST_TIMEOUT_SECONDS,
            env=clean_env,
        )
        go_passed, go_failed, go_skipped = parse_go_test_json(out_go_test)
        if rc_go_test != 0 and not go_failed:
            errors.append(f"go test failed (exit {rc_go_test}): {err_go_test or out_go_test[-500:]}")

    py_passed: tuple[str, ...] = ()
    py_failed: tuple[str, ...] = ()
    py_skipped: tuple[str, ...] = ()
    ruff_ok = False

    if not worker_dir.is_dir():
        errors.append(f"Missing worker directory: {worker_dir}")
    else:
        if pytest_bin is None:
            errors.append("pytest binary not found")
        else:
            rc_py, out_py, err_py = run_command(
                [str(pytest_bin), "-v"],
                cwd=worker_dir,
                timeout=_TEST_TIMEOUT_SECONDS,
                env=clean_env,
            )
            py_passed, py_failed, py_skipped = parse_pytest_verbose(out_py)
            if rc_py != 0 and not py_failed:
                errors.append(f"pytest failed (exit {rc_py}): {err_py or out_py[-500:]}")

        if ruff_bin is None:
            errors.append("ruff binary not found")
        else:
            rc_rc, out_rc, err_rc = run_command(
                [str(ruff_bin), "check", "studio_worker", "tests"],
                cwd=worker_dir,
                timeout=_CMD_TIMEOUT_SECONDS,
                env=clean_env,
            )
            rc_rf, out_rf, err_rf = run_command(
                [str(ruff_bin), "format", "--check", "."],
                cwd=worker_dir,
                timeout=_CMD_TIMEOUT_SECONDS,
                env=clean_env,
            )
            ruff_ok = rc_rc == 0 and rc_rf == 0
            if rc_rc != 0:
                errors.append(f"ruff check failed: {out_rc or err_rc}")
            if rc_rf != 0:
                errors.append(f"ruff format --check failed: {out_rf or err_rf}")

    smoke_ok = False
    if run_smoke:
        smoke_script = resolved_repo / "scripts" / "smoke.sh"
        if go_bin is None:
            errors.append("Cannot run smoke test without go binary")
        elif not smoke_script.is_file():
            errors.append(f"Missing smoke script: {smoke_script}")
        else:
            bin_dir = resolved_repo / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            rc_build, _, err_build = run_command(
                [go_bin, "build", "-trimpath", "-o", str(bin_dir / "studio"), "./cmd/studio"],
                cwd=resolved_repo,
                timeout=_TEST_TIMEOUT_SECONDS,
                env=clean_env,
            )
            if rc_build != 0:
                errors.append(f"go build failed before smoke test: {err_build}")
            else:
                smoke_port = _allocate_loopback_port()
                smoke_env = _clean_snapshot_env()
                smoke_env["SMOKE_PORT"] = str(smoke_port)
                rc_smoke, out_smoke, err_smoke = run_command(
                    [str(smoke_script)],
                    cwd=resolved_repo,
                    timeout=_SMOKE_TIMEOUT_SECONDS,
                    env=smoke_env,
                )
                smoke_ok = rc_smoke == 0
                if not smoke_ok:
                    errors.append(f"smoke.sh failed on port {smoke_port}: {err_smoke or out_smoke[-500:]}")

    return VerificationSnapshot(
        label=label,
        commit_sha=commit_sha,
        go_vet_ok=go_vet_ok,
        go_tests_passed=go_passed,
        go_tests_failed=go_failed,
        go_tests_skipped=go_skipped,
        py_tests_passed=py_passed,
        py_tests_failed=py_failed,
        py_tests_skipped=py_skipped,
        ruff_ok=ruff_ok,
        smoke_ok=smoke_ok,
        errors=tuple(errors),
    )


def _capture_before_after_snapshots(
    before_dir: Path,
    after_dir: Path,
    *,
    run_smoke: bool = True,
) -> tuple[VerificationSnapshot, VerificationSnapshot]:
    """Capture before and after VerificationSnapshots concurrently in isolated worktrees."""
    with ThreadPoolExecutor(max_workers=2) as executor:
        before_fut = executor.submit(capture_snapshot, before_dir, "before", run_smoke=run_smoke)
        after_fut = executor.submit(capture_snapshot, after_dir, "after", run_smoke=run_smoke)
        return before_fut.result(), after_fut.result()


def compare_before_after_snapshots(
    before: VerificationSnapshot,
    after: VerificationSnapshot,
    *,
    require_smoke: bool = True,
) -> FunctionalLossReport:
    """Enforce the zero-functional-loss invariant between before and after VerificationSnapshots."""
    reasons: list[str] = []

    if not after.go_vet_ok:
        reasons.append("After-snapshot failed `go vet ./...`")
    if not after.ruff_ok:
        reasons.append("After-snapshot failed `ruff check` / `ruff format --check`")
    if require_smoke and not after.smoke_ok:
        reasons.append("After-snapshot failed `./scripts/smoke.sh`")

    new_go_failures = tuple(sorted(after.go_tests_failed))
    if new_go_failures:
        reasons.append(f"Go test failures in after-snapshot: {', '.join(new_go_failures[:10])}")

    new_py_failures = tuple(sorted(after.py_tests_failed))
    if new_py_failures:
        reasons.append(f"Python test failures in after-snapshot: {', '.join(new_py_failures[:10])}")

    before_go_set = set(before.go_tests_passed)
    after_go_set = set(after.go_tests_passed)
    missing_go_tests = tuple(sorted(before_go_set - after_go_set))
    if missing_go_tests:
        reasons.append(f"Missing previously passing Go tests: {', '.join(missing_go_tests[:10])}")
    if before_go_set and not after_go_set:
        reasons.append("After-snapshot has zero passing Go tests whereas before-snapshot had passing tests")

    before_py_set = set(before.py_tests_passed)
    after_py_set = set(after.py_tests_passed)
    missing_py_tests = tuple(sorted(before_py_set - after_py_set))
    if missing_py_tests:
        reasons.append(f"Missing previously passing Python tests: {', '.join(missing_py_tests[:10])}")
    if before_py_set and not after_py_set:
        reasons.append("After-snapshot has zero passing Python tests whereas before-snapshot had passing tests")

    if before.errors:
        reasons.append(f"Before-snapshot recorded execution errors: {'; '.join(before.errors[:5])}")
    if after.errors:
        reasons.append(f"After-snapshot recorded execution errors: {'; '.join(after.errors[:5])}")

    has_loss = bool(reasons or missing_go_tests or missing_py_tests or new_go_failures or new_py_failures)
    return FunctionalLossReport(
        has_functional_loss=has_loss,
        missing_go_tests=missing_go_tests,
        missing_py_tests=missing_py_tests,
        new_go_failures=new_go_failures,
        new_py_failures=new_py_failures,
        reasons=tuple(reasons),
    )


def _capture_gh_env() -> dict[str, str]:
    with _ENV_LOCK:
        return dict(os.environ)


def _gh_json(args: Sequence[str], *, gh_env: Mapping[str, str] | None = None) -> object:
    rc, out, err = run_command(["gh", *args], env=gh_env)
    if rc != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed (exit {rc}): {err or out}")
    return json.loads(out or "null")


def _fetch_pr_state(repo: str, pr_number: int, *, gh_env: Mapping[str, str]) -> str:
    """Return the uppercased GitHub PR state ('OPEN', 'MERGED', 'CLOSED'), or '' on failure."""
    try:
        meta = _gh_json(
            ["pr", "view", str(pr_number), "--repo", repo, "--json", "state"],
            gh_env=gh_env,
        )
    except Exception:
        return ""
    if isinstance(meta, Mapping):
        return str(meta.get("state", "")).strip().upper()
    return ""


def _extract_pr_changed_files(pr_meta: Mapping[str, object]) -> list[str]:
    raw_files = pr_meta.get("files", ())
    files: list[str] = []
    if isinstance(raw_files, Sequence) and not isinstance(raw_files, (str, bytes)):
        for entry in raw_files:
            if isinstance(entry, Mapping):
                path = entry.get("path")
                if isinstance(path, str) and path.strip():
                    files.append(path.strip())
            elif isinstance(entry, str) and entry.strip():
                files.append(entry.strip())
    return files


def _format_audit_comment(
    *,
    kind: str,
    number: int,
    update: DependencyUpdate,
    loss_report: FunctionalLossReport,
    breaking_report: BreakingChangeReport,
    approved_fallback_note: str | None = None,
) -> str:
    is_blocked = loss_report.has_functional_loss or breaking_report.has_breaking_changes
    status = "BLOCKED (needs human review)" if is_blocked else "VERIFIED (zero functional loss)"
    lines = [
        f"### Dependabot Auto-Resolver Audit ({kind.upper()} #{number}): {status}",
        "",
        (
            f"- **Package**: `{update.package or 'unknown'}` "
            f"(`{update.from_version or '?'} -> {update.to_version or '?'}`)"
        ),
        f"- **Ecosystem / Bump**: `{update.ecosystem}` / `{update.bump_type}`",
        f"- **Functional Loss**: `{loss_report.has_functional_loss}`",
        (
            f"- **Breaking Changes**: `{breaking_report.has_breaking_changes}` "
            f"(confidence=`{breaking_report.confidence}`, ai_reviewed=`{breaking_report.ai_reviewed}`)"
        ),
    ]
    if breaking_report.ai_model:
        lines.append(f"- **AI Model**: `{breaking_report.ai_model}`")
    if approved_fallback_note:
        lines.append(f"- **Approval Note**: {approved_fallback_note}")
    if loss_report.reasons:
        lines.append("")
        lines.append("**Functional Loss / Verification Failures:**")
        for reason in loss_report.reasons:
            lines.append(f"- {reason}")
    if breaking_report.reasons:
        lines.append("")
        lines.append("**Breaking Change Signals / Reasons:**")
        for reason in breaking_report.reasons:
            lines.append(f"- {reason}")
    return "\n".join(lines)


def _has_label(item: Mapping[str, object], target_label: str) -> bool:
    """Return True when a PR or issue metadata mapping carries target_label (case-insensitive)."""
    if not isinstance(item, Mapping):
        return False
    target = target_label.strip().lower()
    if not target:
        return False
    raw_labels = item.get("labels", ())
    if isinstance(raw_labels, Sequence) and not isinstance(raw_labels, (str, bytes)):
        for entry in raw_labels:
            if isinstance(entry, Mapping):
                name = entry.get("name")
                if isinstance(name, str) and name.strip().lower() == target:
                    return True
            elif isinstance(entry, str) and entry.strip().lower() == target:
                return True
    return False


def _ensure_label(
    repo: str,
    name: str,
    color: str,
    description: str,
    *,
    gh_env: Mapping[str, str],
) -> None:
    """Best-effort creation/update of a repository label, cached per (repo, label)."""
    key = (repo, name.strip().lower())
    with _LABEL_LOCK:
        if key in _ENSURED_LABELS:
            return
        run_command(
            [
                "gh",
                "label",
                "create",
                name,
                "--repo",
                repo,
                "--color",
                color,
                "--description",
                description,
                "--force",
            ],
            env=gh_env,
        )
        _ENSURED_LABELS.add(key)


def _remove_label_best_effort(
    repo: str,
    kind: str,
    number: int,
    label: str,
    *,
    gh_env: Mapping[str, str],
) -> None:
    """Best-effort removal of a label from a PR or issue."""
    subcmd = "pr" if kind == "pr" else "issue"
    run_command(
        ["gh", subcmd, "edit", str(number), "--repo", repo, "--remove-label", label],
        env=gh_env,
    )


def _post_pr_block(repo: str, pr_number: int, comment_body: str, *, gh_env: Mapping[str, str]) -> None:
    run_command(["gh", "pr", "comment", str(pr_number), "--repo", repo, "--body", comment_body], env=gh_env)
    _ensure_label(
        repo,
        _NEEDS_HUMAN_REVIEW_LABEL,
        _NEEDS_HUMAN_REVIEW_COLOR,
        _NEEDS_HUMAN_REVIEW_DESC,
        gh_env=gh_env,
    )
    run_command(
        ["gh", "pr", "edit", str(pr_number), "--repo", repo, "--add-label", _NEEDS_HUMAN_REVIEW_LABEL],
        env=gh_env,
    )


def _post_issue_block(repo: str, issue_number: int, comment_body: str, *, gh_env: Mapping[str, str]) -> None:
    run_command(["gh", "issue", "comment", str(issue_number), "--repo", repo, "--body", comment_body], env=gh_env)
    _ensure_label(
        repo,
        _NEEDS_HUMAN_REVIEW_LABEL,
        _NEEDS_HUMAN_REVIEW_COLOR,
        _NEEDS_HUMAN_REVIEW_DESC,
        gh_env=gh_env,
    )
    run_command(
        ["gh", "issue", "edit", str(issue_number), "--repo", repo, "--add-label", _NEEDS_HUMAN_REVIEW_LABEL],
        env=gh_env,
    )


def _check_pr_ci_status(
    repo: str,
    pr_number: int,
    *,
    gh_env: Mapping[str, str],
    require_ci_workflow: bool = False,
) -> tuple[str, str]:
    """Return ('pass'|'pending'|'fail'|'no_checks'|'empty'|'no_ci_checks', detail) for PR checks."""
    rc, out, err = run_command(
        ["gh", "pr", "checks", str(pr_number), "--repo", repo, "--json", "name,state,bucket,workflow"],
        env=gh_env,
    )
    if rc != 0:
        msg = err or out or "Failed to query gh pr checks"
        if "no checks reported" in f"{err}\n{out}".lower():
            return "no_checks", msg
        return "fail", msg
    try:
        checks = json.loads(out or "[]")
    except json.JSONDecodeError as exc:
        return "fail", f"Invalid JSON from gh pr checks: {exc}"

    if not isinstance(checks, list):
        return "fail", "Unexpected gh pr checks output"

    if checks == []:
        return "empty", "No CI checks reported yet"

    failing_checks = [c for c in checks if isinstance(c, dict) and c.get("bucket") in {"fail", "cancel"}]
    if failing_checks:
        failing = [c.get("name", "?") for c in failing_checks]
        if any(isinstance(c, dict) and "workflow" in c for c in checks):
            has_failing_ci_check = any(
                str(c.get("workflow") or "").strip().lower() in _CI_WORKFLOW_NAMES
                or str(c.get("name") or "").strip() in _CI_CHECK_NAMES
                for c in failing_checks
            )
            if not has_failing_ci_check:
                return "fail", f"Failing non-CI checks: {', '.join(str(x) for x in failing)}"
        return "fail", f"Failing CI checks: {', '.join(str(x) for x in failing)}"

    if require_ci_workflow and any(isinstance(c, dict) and "workflow" in c for c in checks):
        has_ci_check = any(
            isinstance(c, dict)
            and (
                str(c.get("workflow") or "").strip().lower() in _CI_WORKFLOW_NAMES
                or str(c.get("name") or "").strip() in _CI_CHECK_NAMES
            )
            for c in checks
        )
        if not has_ci_check:
            return "no_ci_checks", "Only non-CI checks reported (missing CI workflow checks)"

    pending = [c.get("name", "?") for c in checks if isinstance(c, dict) and c.get("bucket") == "pending"]
    if pending:
        return "pending", f"Pending CI checks: {', '.join(str(x) for x in pending)}"

    return "pass", f"All {len(checks)} CI checks passing"


def _wait_for_pr_checks(
    repo: str,
    pr_number: int,
    *,
    gh_env: Mapping[str, str],
    max_wait_seconds: float = _CI_MAX_POLL_SECONDS,
    expect_checks: bool = False,
    empty_grace_seconds: float = 60.0,
    require_ci_workflow: bool = False,
) -> tuple[bool, str]:
    start = time.monotonic()
    deadline = start + max_wait_seconds
    while True:
        status, detail = _check_pr_ci_status(
            repo,
            pr_number,
            gh_env=gh_env,
            require_ci_workflow=require_ci_workflow,
        )
        if status == "pass":
            return True, detail
        if status == "fail":
            return False, detail
        now = time.monotonic()
        elapsed = now - start
        if status in {"no_checks", "empty", "no_ci_checks"}:
            if expect_checks and elapsed < empty_grace_seconds and now < deadline:
                time.sleep(_CI_POLL_INTERVAL_SECONDS)
                continue
            if not expect_checks and status == "empty":
                return True, "All 0 CI checks passing"
            if status == "no_checks":
                return False, detail
            if status == "no_ci_checks" and not expect_checks:
                return False, detail
            return True, "No CI checks reported after grace period"
        if now >= deadline:
            return False, f"Timed out waiting for CI checks: {detail}"
        time.sleep(_CI_POLL_INTERVAL_SECONDS)


def _dispatch_ci_workflow(repo: str, head_branch: str, *, gh_env: Mapping[str, str]) -> tuple[bool, str]:
    """Dispatch ci.yml via workflow_dispatch on head_branch as a fallback trigger."""
    checked_repo = validate_repo(repo)
    checked_branch = validate_git_ref(head_branch)
    rc, out, err = run_command(
        ["gh", "workflow", "run", "ci.yml", "--repo", checked_repo, "--ref", checked_branch],
        env=gh_env,
        timeout=30.0,
    )
    if rc == 0:
        return True, f"Dispatched ci.yml on {checked_branch}"
    return False, err or out or f"Failed to dispatch ci.yml on {checked_branch}"


def _wait_for_dispatched_ci_run(
    repo: str,
    head_branch: str,
    *,
    head_oid: str = "",
    gh_env: Mapping[str, str],
    max_wait_seconds: float = _CI_MAX_POLL_SECONDS,
    exclude_run_ids: frozenset[int] = frozenset(),
) -> tuple[bool, str]:
    """Poll a workflow_dispatch run of ci.yml on head_branch until completion, ignoring stale PR check runs."""
    checked_repo = validate_repo(repo)
    checked_branch = validate_git_ref(head_branch)
    start = time.monotonic()
    deadline = start + max_wait_seconds
    appear_deadline = start + min(90.0, max_wait_seconds)

    def _run_sort_key(item: tuple[int, Mapping[str, object]]) -> tuple[str, int, int]:
        idx, run = item
        created = str(run.get("createdAt") or "")
        raw_id = run.get("databaseId")
        run_id = raw_id if isinstance(raw_id, int) else 0
        return (created, run_id, -idx)

    while True:
        rc, out, err = run_command(
            [
                "gh",
                "run",
                "list",
                "--repo",
                checked_repo,
                "--branch",
                checked_branch,
                "--workflow",
                "ci.yml",
                "--event",
                "workflow_dispatch",
                "--limit",
                "5",
                "--json",
                "databaseId,headSha,status,conclusion,createdAt",
            ],
            env=gh_env,
            timeout=30.0,
        )
        matched_run: Mapping[str, object] | None = None
        if rc == 0:
            try:
                runs = json.loads(out or "[]")
            except json.JSONDecodeError:
                runs = []
            if isinstance(runs, list):
                candidates = [r for r in runs if isinstance(r, Mapping)]
                if exclude_run_ids:
                    filtered_candidates: list[Mapping[str, object]] = []
                    for r in candidates:
                        raw_id = r.get("databaseId")
                        if isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id in exclude_run_ids:
                            continue
                        filtered_candidates.append(r)
                    candidates = filtered_candidates
                if head_oid:
                    candidates = [r for r in candidates if str(r.get("headSha") or "").strip() == head_oid]
                if candidates:
                    matched_run = max(enumerate(candidates), key=_run_sort_key)[1]

        if matched_run is not None:
            run_id = matched_run.get("databaseId", "?")
            status = str(matched_run.get("status") or "").strip().lower()
            conclusion = str(matched_run.get("conclusion") or "").strip().lower()
            if status == "completed":
                if conclusion == "success":
                    return True, f"Dispatched ci.yml run {run_id} passing"
                return False, f"Dispatched ci.yml run {run_id} failed with conclusion '{conclusion or 'unknown'}'"
            now = time.monotonic()
            if now >= deadline:
                return False, f"Timed out waiting for dispatched ci.yml run {run_id} (status={status or 'unknown'})"
            time.sleep(min(_CI_POLL_INTERVAL_SECONDS, max(0.0, deadline - now)))
            continue

        now = time.monotonic()
        if now >= appear_deadline or now >= deadline:
            if rc != 0:
                return False, f"Dispatched ci.yml run did not appear ({err or out})"
            return False, "Dispatched ci.yml run did not appear"
        time.sleep(min(_CI_POLL_INTERVAL_SECONDS, max(0.0, deadline - now)))


def _list_existing_dispatched_run_ids(
    repo: str,
    head_branch: str,
    *,
    gh_env: Mapping[str, str],
) -> frozenset[int]:
    """Best-effort query of existing workflow_dispatch ci.yml databaseIds on head_branch."""
    checked_repo = validate_repo(repo)
    checked_branch = validate_git_ref(head_branch)
    rc, out, _ = run_command(
        [
            "gh",
            "run",
            "list",
            "--repo",
            checked_repo,
            "--branch",
            checked_branch,
            "--workflow",
            "ci.yml",
            "--event",
            "workflow_dispatch",
            "--limit",
            "10",
            "--json",
            "databaseId",
        ],
        env=gh_env,
        timeout=30.0,
    )
    if rc != 0 or not out:
        return frozenset()
    try:
        runs = json.loads(out)
    except json.JSONDecodeError:
        return frozenset()
    if not isinstance(runs, list):
        return frozenset()
    run_ids: set[int] = set()
    for entry in runs:
        if isinstance(entry, Mapping):
            raw_id = entry.get("databaseId")
            if isinstance(raw_id, int) and not isinstance(raw_id, bool):
                run_ids.add(raw_id)
    return frozenset(run_ids)


def _wait_for_pr_checks_with_dispatch(
    repo: str,
    pr_number: int,
    *,
    gh_env: Mapping[str, str],
    expect_checks: bool = False,
    head_branch: str | None = None,
    head_oid: str = "",
    max_wait_seconds: float = _CI_MAX_POLL_SECONDS,
    allow_fail_dispatch: bool = True,
    force_ci_dispatch: bool = False,
) -> tuple[bool, str]:
    """Wait for PR checks, falling back to a single workflow_dispatch when missing or transiently failing."""
    if expect_checks and head_branch:
        if force_ci_dispatch:
            exclude_run_ids = _list_existing_dispatched_run_ids(repo, head_branch, gh_env=gh_env)
            dispatched, dispatch_detail = _dispatch_ci_workflow(repo, head_branch, gh_env=gh_env)
            if not dispatched:
                return False, f"CI checks missing and dispatch failed: {dispatch_detail}"
            time.sleep(_CI_POLL_INTERVAL_SECONDS)
            return _wait_for_dispatched_ci_run(
                repo,
                head_branch,
                head_oid=head_oid,
                gh_env=gh_env,
                max_wait_seconds=max_wait_seconds,
                exclude_run_ids=exclude_run_ids,
            )

        status, detail = _check_pr_ci_status(repo, pr_number, gh_env=gh_env, require_ci_workflow=True)
        if status == "pass":
            return True, detail
        if status == "fail":
            return False, detail
        if status in {"no_checks", "empty", "no_ci_checks"}:
            time.sleep(_CI_POLL_INTERVAL_SECONDS)
            status, detail = _check_pr_ci_status(repo, pr_number, gh_env=gh_env, require_ci_workflow=True)
            if status == "pass":
                return True, detail
            if status == "fail":
                return False, detail
            if status in {"no_checks", "empty", "no_ci_checks"}:
                dispatched, dispatch_detail = _dispatch_ci_workflow(repo, head_branch, gh_env=gh_env)
                if not dispatched:
                    return False, f"CI checks missing and dispatch failed: {dispatch_detail}"
                ok, wait_detail = _wait_for_pr_checks(
                    repo,
                    pr_number,
                    gh_env=gh_env,
                    max_wait_seconds=max_wait_seconds,
                    expect_checks=True,
                    empty_grace_seconds=180.0,
                    require_ci_workflow=True,
                )
                if ok and wait_detail == "No CI checks reported after grace period":
                    return False, "Dispatched ci.yml but no CI checks appeared within grace period"
                return ok, wait_detail
        return _wait_for_pr_checks(
            repo,
            pr_number,
            gh_env=gh_env,
            max_wait_seconds=max_wait_seconds,
            expect_checks=True,
            empty_grace_seconds=180.0,
            require_ci_workflow=True,
        )

    ok, detail = _wait_for_pr_checks(
        repo,
        pr_number,
        gh_env=gh_env,
        max_wait_seconds=max_wait_seconds,
        expect_checks=expect_checks,
    )
    if not ok and not expect_checks and allow_fail_dispatch and head_branch and detail.startswith("Failing CI checks:"):
        exclude_run_ids = _list_existing_dispatched_run_ids(repo, head_branch, gh_env=gh_env)
        dispatched, dispatch_detail = _dispatch_ci_workflow(repo, head_branch, gh_env=gh_env)
        if not dispatched:
            return False, f"{detail} ({dispatch_detail})"
        time.sleep(_CI_POLL_INTERVAL_SECONDS)
        return _wait_for_dispatched_ci_run(
            repo,
            head_branch,
            head_oid=head_oid,
            gh_env=gh_env,
            max_wait_seconds=max_wait_seconds,
            exclude_run_ids=exclude_run_ids,
        )
    return ok, detail


def _handle_dirty_dependabot_pr(
    repo: str,
    pr_number: int,
    head_oid: str,
    *,
    approved: bool,
    approval_note: str | None,
    start: float,
    attempt: int,
    max_attempts: int,
    max_total_seconds: float,
    gh_env: Mapping[str, str],
) -> tuple[str, tuple[bool, bool, str | None, str | None] | None]:
    """Handle a DIRTY/conflicting Dependabot PR by requesting or awaiting `@dependabot rebase`."""
    marker = f"<!-- dependabot-auto-resolve-rebase:{head_oid} -->"
    try:
        comments_raw = _gh_json(
            ["api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr_number}/comments?per_page=100"],
            gh_env=gh_env,
        )
    except Exception as exc:
        if attempt < max_attempts and (time.monotonic() - start) < max_total_seconds:
            time.sleep(2.0)
            return "retry", None
        return "done", (approved, False, approval_note, f"Failed to inspect PR comments before rebase: {exc}")

    comment_items: list[Mapping[str, object]] = []
    if isinstance(comments_raw, list):
        for entry in comments_raw:
            if isinstance(entry, list):
                comment_items.extend(item for item in entry if isinstance(item, Mapping))
            elif isinstance(entry, Mapping):
                comment_items.append(entry)

    matching_comments = [item for item in comment_items if marker in str(item.get("body", ""))]
    if not matching_comments:
        rc_c, out_c, err_c = run_command(
            [
                "gh",
                "pr",
                "comment",
                str(pr_number),
                "--repo",
                repo,
                "--body",
                f"@dependabot rebase\n\n{marker}",
            ],
            env=gh_env,
        )
        if rc_c != 0:
            return "done", (approved, False, approval_note, f"Failed to request @dependabot rebase: {err_c or out_c}")
        return "done", (approved, False, "Requested @dependabot rebase for merge conflict", "REBASED")

    latest_comment = matching_comments[-1]
    raw_created_at = latest_comment.get("created_at")
    if isinstance(raw_created_at, str) and raw_created_at.strip():
        try:
            created_dt = datetime.fromisoformat(raw_created_at.strip().replace("Z", "+00:00"))
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - created_dt).total_seconds() < _REBASE_GRACE_SECONDS:
                return "done", (approved, False, "Waiting for @dependabot rebase to complete", "REBASED")
        except ValueError:
            pass

    return "done", (approved, False, approval_note, "Merge conflict (DIRTY) persists after @dependabot rebase")


def _approve_and_merge_pr(
    repo: str,
    pr_number: int,
    pr_meta: Mapping[str, object],
    audit_body: str,
    *,
    gh_env: Mapping[str, str],
    expect_checks: bool = False,
    head_branch: str | None = None,
    max_attempts: int = 20,
    max_total_seconds: float = 1500.0,
) -> tuple[bool, bool, str | None, str | None]:
    """Ensure branch up to date + CI passing, approve (with 403 fallback), and squash-merge.

    Returns (approved, merged, approval_note, error_reason).
    """
    if str(pr_meta.get("state", "")).upper() == "MERGED":
        return False, True, "Already merged", None

    start = time.monotonic()
    approved = False
    approval_note: str | None = None
    require_checks = expect_checks
    allow_fail_dispatch = True
    force_ci_dispatch_next = False
    dispatched_missing_ci_oids: set[str] = set()

    for attempt in range(1, max_attempts + 1):
        if attempt == 1:
            current_meta: Mapping[str, object] = pr_meta
        else:
            try:
                refreshed_meta = _gh_json(
                    [
                        "pr",
                        "view",
                        str(pr_number),
                        "--repo",
                        repo,
                        "--json",
                        "mergeStateStatus,state,mergeable,headRefName,headRefOid",
                    ],
                    gh_env=gh_env,
                )
            except Exception as exc:
                return approved, False, approval_note, f"Failed to refresh PR #{pr_number} state: {exc}"
            if not isinstance(refreshed_meta, Mapping):
                return approved, False, approval_note, f"Invalid PR metadata response while refreshing PR #{pr_number}"
            current_meta = refreshed_meta
            if str(current_meta.get("state", "")).upper() == "MERGED":
                return approved, True, approval_note, None

        merge_state = str(current_meta.get("mergeStateStatus", "")).upper()
        effective_head_branch = head_branch or (
            str(current_meta.get("headRefName") or pr_meta.get("headRefName") or "").strip() or None
        )
        head_oid = str(current_meta.get("headRefOid") or pr_meta.get("headRefOid") or "").strip()

        unknown_refreshes = 0
        while merge_state == "UNKNOWN" and unknown_refreshes < 5 and (time.monotonic() - start) < max_total_seconds:
            time.sleep(2.0)
            unknown_refreshes += 1
            try:
                refreshed_meta = _gh_json(
                    [
                        "pr",
                        "view",
                        str(pr_number),
                        "--repo",
                        repo,
                        "--json",
                        "mergeStateStatus,state,mergeable,headRefName,headRefOid",
                    ],
                    gh_env=gh_env,
                )
            except Exception as exc:
                return approved, False, approval_note, f"Failed to refresh PR #{pr_number} state: {exc}"
            if not isinstance(refreshed_meta, Mapping):
                return approved, False, approval_note, f"Invalid PR metadata response while refreshing PR #{pr_number}"
            current_meta = refreshed_meta
            if str(current_meta.get("state", "")).upper() == "MERGED":
                return approved, True, approval_note, None
            merge_state = str(current_meta.get("mergeStateStatus", "")).upper()
            effective_head_branch = head_branch or (
                str(current_meta.get("headRefName") or pr_meta.get("headRefName") or "").strip() or None
            )
            head_oid = str(current_meta.get("headRefOid") or pr_meta.get("headRefOid") or "").strip()

        is_issue_fix_branch = bool(effective_head_branch and effective_head_branch.startswith("fix/dependabot-issue-"))

        if merge_state == "DIRTY":
            if is_issue_fix_branch:
                return approved, False, approval_note, "ISSUE_PR_CONFLICT"
            if is_trusted_dependabot_pr(pr_meta, repo)[0] and head_oid:
                dirty_status, dirty_result = _handle_dirty_dependabot_pr(
                    repo,
                    pr_number,
                    head_oid,
                    approved=approved,
                    approval_note=approval_note,
                    start=start,
                    attempt=attempt,
                    max_attempts=max_attempts,
                    max_total_seconds=max_total_seconds,
                    gh_env=gh_env,
                )
                if dirty_status == "retry":
                    continue
                assert dirty_result is not None
                return dirty_result

        did_update_branch = False

        if merge_state == "BEHIND":
            rc_upd, out_upd, err_upd = run_command(
                ["gh", "pr", "update-branch", str(pr_number), "--repo", repo],
                env=gh_env,
                timeout=60.0,
            )
            upd_msg = f"{err_upd}\n{out_upd}".lower()
            if rc_upd != 0:
                if "already merged" in upd_msg or "pull request is closed" in upd_msg:
                    if _fetch_pr_state(repo, pr_number, gh_env=gh_env) == "MERGED":
                        return approved, True, approval_note, None
                if "already" in upd_msg or "up to date" in upd_msg:
                    pass
                elif "conflict" in upd_msg or "cannot be cleanly" in upd_msg:
                    if is_issue_fix_branch:
                        return approved, False, approval_note, "ISSUE_PR_CONFLICT"
                    if is_trusted_dependabot_pr(pr_meta, repo)[0] and head_oid:
                        dirty_status, dirty_result = _handle_dirty_dependabot_pr(
                            repo,
                            pr_number,
                            head_oid,
                            approved=approved,
                            approval_note=approval_note,
                            start=start,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            max_total_seconds=max_total_seconds,
                            gh_env=gh_env,
                        )
                        if dirty_status == "retry":
                            continue
                        assert dirty_result is not None
                        return dirty_result
                    return approved, False, approval_note, f"Failed to update BEHIND branch: {err_upd or out_upd}"
                elif (
                    "workflows" in upd_msg
                    or ("workflow" in upd_msg and "permission" in upd_msg)
                    or "refusing to allow" in upd_msg
                ):
                    if is_trusted_dependabot_pr(pr_meta, repo)[0] and head_oid:
                        dirty_status, dirty_result = _handle_dirty_dependabot_pr(
                            repo,
                            pr_number,
                            head_oid,
                            approved=approved,
                            approval_note=approval_note,
                            start=start,
                            attempt=attempt,
                            max_attempts=max_attempts,
                            max_total_seconds=max_total_seconds,
                            gh_env=gh_env,
                        )
                        if dirty_status == "retry":
                            continue
                        assert dirty_result is not None
                        return dirty_result
                    return approved, False, approval_note, f"Failed to update BEHIND branch: {err_upd or out_upd}"
                elif (
                    attempt < max_attempts
                    and (time.monotonic() - start) < max_total_seconds
                    and any(
                        marker in upd_msg
                        for marker in (
                            "try again",
                            "head branch was modified",
                            "base branch was modified",
                            "502",
                            "503",
                            "504",
                            "timeout",
                            "timed out",
                        )
                    )
                ):
                    time.sleep(min(12.0, 2.0 * attempt) + random.uniform(0.5, 2.5))
                    continue
                else:
                    if _fetch_pr_state(repo, pr_number, gh_env=gh_env) == "MERGED":
                        return approved, True, approval_note, None
                    return approved, False, approval_note, f"Failed to update BEHIND branch: {err_upd or out_upd}"
            else:
                did_update_branch = True

        expected_head_oid = head_oid
        if did_update_branch and head_oid:
            oid_deadline = time.monotonic() + 15.0
            while True:
                try:
                    oid_meta = _gh_json(
                        ["pr", "view", str(pr_number), "--repo", repo, "--json", "headRefOid"],
                        gh_env=gh_env,
                    )
                except Exception:
                    oid_meta = None
                if isinstance(oid_meta, Mapping):
                    new_head_oid = str(oid_meta.get("headRefOid") or "").strip()
                    if new_head_oid and new_head_oid != head_oid:
                        expected_head_oid = new_head_oid
                        break
                now = time.monotonic()
                if now >= oid_deadline:
                    break
                time.sleep(min(3.0, oid_deadline - now))

        if did_update_branch:
            require_checks = True

        wait_kwargs: dict[str, object] = {
            "gh_env": gh_env,
            "expect_checks": require_checks,
            "head_branch": effective_head_branch,
            "head_oid": expected_head_oid,
        }
        sig_params = inspect.signature(_wait_for_pr_checks_with_dispatch).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
        if "allow_fail_dispatch" in sig_params or has_var_kw:
            wait_kwargs["allow_fail_dispatch"] = allow_fail_dispatch
        if force_ci_dispatch_next:
            force_ci_dispatch_next = False
            if "force_ci_dispatch" in sig_params or has_var_kw:
                wait_kwargs["force_ci_dispatch"] = True
        ci_ok, ci_detail = _wait_for_pr_checks_with_dispatch(
            repo,
            pr_number,
            **wait_kwargs,  # type: ignore[arg-type]
        )
        if not require_checks:
            allow_fail_dispatch = False
        if not ci_ok:
            if (
                did_update_branch
                and ci_detail.startswith("Failing CI checks:")
                and effective_head_branch
                and attempt < max_attempts
                and (time.monotonic() - start) < max_total_seconds
            ):
                oid_key = expected_head_oid or head_oid or effective_head_branch
                if oid_key not in dispatched_missing_ci_oids:
                    dispatched_missing_ci_oids.add(oid_key)
                    force_ci_dispatch_next = True
                    time.sleep(1.0)
                    continue
            return approved, False, approval_note, ci_detail

        rc_rev, out_rev, err_rev = run_command(
            ["gh", "pr", "review", str(pr_number), "--repo", repo, "--approve", "--body", audit_body],
            env=gh_env,
        )
        if rc_rev == 0:
            approved = True
        else:
            combined_err = f"{err_rev}\n{out_rev}".lower()
            if (
                "can_approve_pull_request_reviews" in combined_err
                or "not permitted to approve pull requests" in combined_err
                or "403" in combined_err
            ):
                if approval_note is None:
                    approval_note = (
                        "GitHub Actions token lacks `can_approve_pull_request_reviews`; posted full audit comment."
                    )
                    comment_with_note = f"{audit_body}\n\n> {approval_note}"
                    run_command(
                        ["gh", "pr", "comment", str(pr_number), "--repo", repo, "--body", comment_with_note],
                        env=gh_env,
                    )
            else:
                if _fetch_pr_state(repo, pr_number, gh_env=gh_env) == "MERGED":
                    return approved, True, approval_note, None
                return approved, False, approval_note, f"PR approval failed: {err_rev or out_rev}"

        rc_merge, out_merge, err_merge = run_command(
            ["gh", "pr", "merge", str(pr_number), "--repo", repo, "--squash", "--delete-branch"],
            env=gh_env,
            timeout=60.0,
        )
        if rc_merge == 0:
            return approved, True, approval_note, None

        combined_merge = f"{err_merge}\n{out_merge}".lower()
        if "already merged" in combined_merge or "pull request is closed" in combined_merge:
            if _fetch_pr_state(repo, pr_number, gh_env=gh_env) == "MERGED":
                return approved, True, approval_note, None

        retryable_markers = (
            "out of date",
            "out-of-date",
            "behind",
            "base branch was modified",
            "head branch was modified",
            "not mergeable",
            "try again",
            "required status check",
            "is expected",
            "waiting for status",
            "mergeability",
        )
        if (
            attempt < max_attempts
            and (time.monotonic() - start) < max_total_seconds
            and any(marker in combined_merge for marker in retryable_markers)
        ):
            fast_ci_dispatch = False
            if "required status check" in combined_merge or "is expected" in combined_merge:
                require_checks = True
                if effective_head_branch:
                    oid_key = expected_head_oid or head_oid or effective_head_branch
                    if oid_key not in dispatched_missing_ci_oids:
                        dispatched_missing_ci_oids.add(oid_key)
                        force_ci_dispatch_next = True
                        fast_ci_dispatch = True
            if fast_ci_dispatch:
                time.sleep(1.0)
            else:
                time.sleep(min(12.0, 2.0 * attempt) + random.uniform(0.5, 2.5))
            continue

        if _fetch_pr_state(repo, pr_number, gh_env=gh_env) == "MERGED":
            return approved, True, approval_note, None

        return approved, False, approval_note, f"PR squash merge failed: {err_merge or out_merge}"

    return approved, False, approval_note, "PR squash merge failed after maximum retries"


def _create_isolated_worktree(repo_dir: Path, wt_path: Path, ref: str, branch_name: str | None = None) -> None:
    checked_ref = validate_git_ref(ref)
    if branch_name is not None:
        checked_branch = validate_git_ref(branch_name)
        cmd = ["git", "worktree", "add", "-B", checked_branch, str(wt_path), checked_ref]
    else:
        cmd = ["git", "worktree", "add", "--detach", str(wt_path), checked_ref]
    rc, _, err = run_command(cmd, cwd=repo_dir, timeout=60.0)
    if rc != 0:
        raise RuntimeError(f"git worktree add failed for {checked_ref}: {err}")


def _remove_worktree(repo_dir: Path, wt_path: Path) -> None:
    if wt_path.exists():
        run_command(["git", "worktree", "remove", "--force", str(wt_path)], cwd=repo_dir, timeout=60.0)
    run_command(["git", "worktree", "prune"], cwd=repo_dir, timeout=30.0)


def _close_linked_dependabot_issues(
    repo: str,
    pr_number: int,
    pr_meta: Mapping[str, object],
    *,
    gh_env: Mapping[str, str],
) -> list[int]:
    """Best-effort close any open trusted Dependabot issues resolved by a merged PR."""
    try:
        issues_raw = _gh_json(
            ["api", "--paginate", "--slurp", f"repos/{repo}/issues?state=open&per_page=100"],
            gh_env=gh_env,
        )
    except Exception:
        return []

    issue_items: list[Mapping[str, object]] = []
    if isinstance(issues_raw, list):
        for entry in issues_raw:
            if isinstance(entry, list):
                issue_items.extend(item for item in entry if isinstance(item, Mapping))
            elif isinstance(entry, Mapping):
                issue_items.append(entry)

    pr_title = str(pr_meta.get("title", ""))
    pr_body = str(pr_meta.get("body", ""))
    pr_changed_files = _extract_pr_changed_files(pr_meta)
    pr_update = parse_dependency_update(pr_title, pr_body, pr_changed_files)
    pr_url = str(pr_meta.get("url") or f"https://github.com/{repo}/pull/{pr_number}")

    merged_pr_candidate: dict[str, object] = {
        "number": pr_meta.get("number", pr_number),
        "title": pr_title,
        "body": pr_body,
        "author": pr_meta.get("author"),
        "state": "MERGED",
        "url": pr_url,
        "headRefName": pr_meta.get("headRefName"),
        "isCrossRepository": pr_meta.get("isCrossRepository"),
        "headRepositoryOwner": pr_meta.get("headRepositoryOwner"),
    }

    closed_issues: list[int] = []
    for issue in issue_items:
        if "pull_request" in issue:
            continue
        if not is_trusted_dependabot_issue(issue)[0]:
            continue
        raw_num = issue.get("number")
        if raw_num is None:
            continue
        try:
            issue_num = validate_positive_int(raw_num)
        except ValueError:
            continue

        issue_title = str(issue.get("title", ""))
        issue_body = str(issue.get("body", ""))
        issue_update = parse_dependency_update(issue_title, issue_body, ())
        if issue_update.ecosystem == "unknown" and issue_update.package and pr_update.ecosystem != "unknown":
            issue_update = DependencyUpdate(
                package=issue_update.package,
                from_version=issue_update.from_version,
                to_version=issue_update.to_version,
                ecosystem=pr_update.ecosystem,
                bump_type=issue_update.bump_type,
            )

        matched = _find_matching_dependabot_pr(
            issue_num,
            issue_update,
            [merged_pr_candidate],
            expected_repo=repo,
        )
        if matched is None:
            continue

        try:
            rc_close, _, _ = run_command(
                [
                    "gh",
                    "issue",
                    "close",
                    str(issue_num),
                    "--repo",
                    repo,
                    "--comment",
                    f"Resolved by merged Dependabot PR #{pr_number} ({pr_url}).",
                ],
                env=gh_env,
            )
            if rc_close == 0:
                if _has_label(issue, _NEEDS_HUMAN_REVIEW_LABEL):
                    _remove_label_best_effort(repo, "issue", issue_num, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)
                closed_issues.append(issue_num)
        except Exception:
            continue

    return closed_issues


def _verify_and_merge_pr_core(
    repo: str,
    pr_number: int,
    pr_meta_raw: Mapping[str, object],
    repo_dir: Path,
    *,
    dry_run: bool,
    use_ai: bool,
    merge_lock: threading.Lock,
    gh_env: Mapping[str, str],
    expect_checks: bool = False,
    close_linked_issues: bool = False,
) -> ResolutionResult:
    title = str(pr_meta_raw.get("title", ""))
    body = str(pr_meta_raw.get("body", ""))
    changed_files = _extract_pr_changed_files(pr_meta_raw)
    update = parse_dependency_update(title, body, changed_files)

    initial_state = str(pr_meta_raw.get("state", "")).strip().upper()
    if initial_state == "MERGED":
        merged_details: dict[str, object] = {"update": asdict(update)}
        if close_linked_issues and not dry_run:
            closed_issues = _close_linked_dependabot_issues(repo, pr_number, pr_meta_raw, gh_env=gh_env)
            if closed_issues:
                merged_details["closed_issues"] = closed_issues
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="merged",
            approved=False,
            merged=True,
            closed=True,
            summary=f"PR #{pr_number} is already merged",
            details=merged_details,
        )
    if initial_state == "CLOSED":
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="closed",
            approved=False,
            merged=False,
            closed=True,
            summary=f"PR #{pr_number} is already closed",
            details={"update": asdict(update)},
        )

    contained, violations = verify_changed_files_containment(changed_files, update.ecosystem)
    if not contained:
        reason = f"Changed files violate ecosystem '{update.ecosystem}' containment: {', '.join(violations)}"
        if not dry_run:
            _post_pr_block(
                repo,
                pr_number,
                f"### Dependabot Auto-Resolver Blocked PR #{pr_number}\n\n- {reason}",
                gh_env=gh_env,
            )
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="blocked",
            approved=False,
            merged=False,
            closed=False,
            summary=reason,
            details={"violations": list(violations), "update": asdict(update)},
        )

    base_ref = validate_git_ref(str(pr_meta_raw.get("baseRefName") or "main"))
    base_merge_conflict = False
    base_merge_error = ""
    loss_report: FunctionalLossReport | None = None
    breaking_report: BreakingChangeReport | None = None
    with tempfile.TemporaryDirectory(prefix=f"dg-pr-{pr_number}-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        before_wt = tmp_path / "before"
        after_wt = tmp_path / "after"

        try:
            with _GIT_REPO_LOCK:
                rc_shallow, out_shallow, _ = run_command(
                    ["git", "rev-parse", "--is-shallow-repository"],
                    cwd=repo_dir,
                    timeout=30.0,
                )
                if rc_shallow == 0 and out_shallow.strip().lower() == "true":
                    run_command(
                        ["git", "fetch", "--unshallow", "origin"],
                        cwd=repo_dir,
                        timeout=120.0,
                        env=gh_env,
                    )
                rc_fetch_base, _, err_fb = run_command(
                    ["git", "fetch", "origin", base_ref],
                    cwd=repo_dir,
                    timeout=60.0,
                    env=gh_env,
                )
                if rc_fetch_base == 0:
                    rc_base_sha, base_sha, err_bs = run_command(["git", "rev-parse", "FETCH_HEAD"], cwd=repo_dir)
                    if rc_base_sha != 0 or not base_sha:
                        rc_base_sha, base_sha, err_bs = run_command(["git", "rev-parse", base_ref], cwd=repo_dir)
                else:
                    rc_base_sha, base_sha, err_bs = run_command(["git", "rev-parse", base_ref], cwd=repo_dir)
                if rc_base_sha != 0 or not base_sha:
                    raise RuntimeError(f"Failed to resolve base ref {base_ref}: {err_bs or err_fb}")

                rc_fetch_pr, _, err_fp = run_command(
                    ["git", "fetch", "origin", f"refs/pull/{pr_number}/head"],
                    cwd=repo_dir,
                    timeout=60.0,
                    env=gh_env,
                )
                if rc_fetch_pr != 0:
                    raise RuntimeError(f"Failed to fetch PR #{pr_number} head: {err_fp or err_fb}")

                rc_pr_sha, pr_head_sha, err_ps = run_command(["git", "rev-parse", "FETCH_HEAD"], cwd=repo_dir)
                if rc_pr_sha != 0 or not pr_head_sha:
                    raise RuntimeError(f"Failed to resolve PR head SHA: {err_ps}")

                _create_isolated_worktree(repo_dir, before_wt, base_sha)
                _create_isolated_worktree(repo_dir, after_wt, pr_head_sha)
                rc_anc, _, _ = run_command(
                    ["git", "merge-base", "--is-ancestor", base_sha, pr_head_sha],
                    cwd=repo_dir,
                    timeout=30.0,
                )

            if rc_anc != 0:
                rc_mb, out_mb, err_mb = run_command(
                    [
                        "git",
                        "-c",
                        "user.name=dependabot-auto-resolver",
                        "-c",
                        "user.email=dependabot-auto-resolver@users.noreply.github.com",
                        "merge",
                        "--no-edit",
                        base_sha,
                    ],
                    cwd=after_wt,
                    timeout=60.0,
                )
                if rc_mb != 0:
                    run_command(["git", "merge", "--abort"], cwd=after_wt, timeout=30.0)
                    base_merge_conflict = True
                    base_merge_error = err_mb or out_mb

            if not base_merge_conflict:
                before_snap, after_snap = _capture_before_after_snapshots(before_wt, after_wt, run_smoke=True)
                loss_report = compare_before_after_snapshots(before_snap, after_snap, require_smoke=True)

                _, diff_text, _ = run_command(
                    ["git", "diff", before_snap.commit_sha, after_snap.commit_sha],
                    cwd=repo_dir,
                    timeout=60.0,
                )
                breaking_report = detect_breaking_changes(update, body, diff_text, after_wt, use_ai=use_ai)
        finally:
            with _GIT_REPO_LOCK:
                _remove_worktree(repo_dir, before_wt)
                _remove_worktree(repo_dir, after_wt)

    if base_merge_conflict:
        head_oid = str(pr_meta_raw.get("headRefOid") or "").strip()
        pr_head_branch = str(pr_meta_raw.get("headRefName") or "").strip()
        is_issue_fix_pr = pr_head_branch.startswith("fix/dependabot-issue-")
        if not dry_run and head_oid and not is_issue_fix_pr:
            _, dirty_result = _handle_dirty_dependabot_pr(
                repo,
                pr_number,
                head_oid,
                approved=False,
                approval_note=None,
                start=time.monotonic(),
                attempt=1,
                max_attempts=1,
                max_total_seconds=30.0,
                gh_env=gh_env,
            )
            assert dirty_result is not None
            if dirty_result[3] == "REBASED":
                return ResolutionResult(
                    kind="pr",
                    number=pr_number,
                    action="rebased",
                    approved=False,
                    merged=False,
                    closed=False,
                    summary="Requested @dependabot rebase due to merge conflict with base branch",
                    details={"approval_note": dirty_result[2], "update": asdict(update)},
                )
            block_reason = dirty_result[3] or base_merge_error
            _post_pr_block(
                repo,
                pr_number,
                f"### Dependabot Auto-Resolver Blocked PR #{pr_number}\n\n- {block_reason}",
                gh_env=gh_env,
            )
            return ResolutionResult(
                kind="pr",
                number=pr_number,
                action="blocked",
                approved=False,
                merged=False,
                closed=False,
                summary=block_reason,
                details={"approval_note": dirty_result[2], "update": asdict(update)},
            )
        conflict_summary = f"Merge conflict with {base_ref}: {base_merge_error}".strip()
        if not dry_run and not is_issue_fix_pr:
            _post_pr_block(
                repo,
                pr_number,
                f"### Dependabot Auto-Resolver Blocked PR #{pr_number}\n\n- {conflict_summary}",
                gh_env=gh_env,
            )
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="blocked",
            approved=False,
            merged=False,
            closed=False,
            summary=conflict_summary,
            details={"update": asdict(update)},
        )

    assert loss_report is not None and breaking_report is not None

    if loss_report.has_functional_loss or breaking_report.has_breaking_changes:
        comment = _format_audit_comment(
            kind="pr",
            number=pr_number,
            update=update,
            loss_report=loss_report,
            breaking_report=breaking_report,
        )
        if not dry_run:
            _post_pr_block(repo, pr_number, comment, gh_env=gh_env)
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="blocked",
            approved=False,
            merged=False,
            closed=False,
            summary="; ".join(loss_report.reasons + breaking_report.reasons) or "Blocked by verification gate",
            details={
                "update": asdict(update),
                "loss_report": asdict(loss_report),
                "breaking_report": asdict(breaking_report),
            },
        )

    if dry_run:
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="dry-run-ready",
            approved=False,
            merged=False,
            closed=False,
            summary=f"Dry-run passed all gates for {update.package} {update.from_version} -> {update.to_version}",
            details={
                "update": asdict(update),
                "loss_report": asdict(loss_report),
                "breaking_report": asdict(breaking_report),
            },
        )

    audit_body = _format_audit_comment(
        kind="pr",
        number=pr_number,
        update=update,
        loss_report=loss_report,
        breaking_report=breaking_report,
    )
    with merge_lock:
        # Refresh mergeStateStatus under lock right before merge
        refreshed = _gh_json(
            ["pr", "view", str(pr_number), "--repo", repo, "--json", "state,mergeStateStatus,headRefName,headRefOid"],
            gh_env=gh_env,
        )
        latest_meta: Mapping[str, object] = (
            {**pr_meta_raw, **refreshed} if isinstance(refreshed, Mapping) else pr_meta_raw
        )
        head_branch = str(latest_meta.get("headRefName") or "").strip() or None
        approved, merged, approval_note, merge_err = _approve_and_merge_pr(
            repo,
            pr_number,
            latest_meta,
            audit_body,
            gh_env=gh_env,
            expect_checks=expect_checks,
            head_branch=head_branch,
        )
        if not merged:
            if merge_err == "REBASED":
                return ResolutionResult(
                    kind="pr",
                    number=pr_number,
                    action="rebased",
                    approved=approved,
                    merged=False,
                    closed=False,
                    summary="Requested @dependabot rebase due to merge conflict",
                    details={"approval_note": approval_note, "update": asdict(update)},
                )
            if merge_err != "ISSUE_PR_CONFLICT":
                err_comment = f"{audit_body}\n\n**Merge Blocked:** {merge_err}"
                _post_pr_block(repo, pr_number, err_comment, gh_env=gh_env)
            return ResolutionResult(
                kind="pr",
                number=pr_number,
                action="blocked",
                approved=approved,
                merged=False,
                closed=False,
                summary=merge_err or "Merge failed",
                details={"approval_note": approval_note, "update": asdict(update)},
            )

        if _has_label(pr_meta_raw, _NEEDS_HUMAN_REVIEW_LABEL) or _has_label(latest_meta, _NEEDS_HUMAN_REVIEW_LABEL):
            _remove_label_best_effort(repo, "pr", pr_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)

    details: dict[str, object] = {
        "approval_note": approval_note,
        "update": asdict(update),
        "loss_report": asdict(loss_report),
        "breaking_report": asdict(breaking_report),
    }
    if close_linked_issues:
        closed_issues = _close_linked_dependabot_issues(repo, pr_number, latest_meta, gh_env=gh_env)
        if closed_issues:
            details["closed_issues"] = closed_issues

    return ResolutionResult(
        kind="pr",
        number=pr_number,
        action="merged",
        approved=approved,
        merged=True,
        closed=True,
        summary=f"Verified and squash-merged {update.package} {update.from_version} -> {update.to_version}",
        details=details,
    )


def _evaluate_and_resolve_single_pr(
    repo: str,
    pr_number: int,
    repo_dir: Path,
    *,
    dry_run: bool,
    use_ai: bool,
    merge_lock: threading.Lock,
    gh_env: Mapping[str, str],
    close_linked_issues: bool = False,
) -> ResolutionResult:
    pr_meta_raw = _gh_json(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "number,title,body,author,isDraft,isCrossRepository,headRepositoryOwner,"
            "baseRefName,headRefName,headRefOid,mergeStateStatus,mergeable,files,labels,state,url",
        ],
        gh_env=gh_env,
    )
    if not isinstance(pr_meta_raw, Mapping):
        return ResolutionResult("pr", pr_number, "error", False, False, False, "Invalid PR metadata response", {})

    trusted, trust_reason = is_trusted_dependabot_pr(pr_meta_raw, repo)
    if not trusted:
        return ResolutionResult(
            kind="pr",
            number=pr_number,
            action="blocked",
            approved=False,
            merged=False,
            closed=False,
            summary=f"Untrusted PR blocked: {trust_reason}",
            details={"trust_reason": trust_reason},
        )

    return _verify_and_merge_pr_core(
        repo,
        pr_number,
        pr_meta_raw,
        repo_dir,
        dry_run=dry_run,
        use_ai=use_ai,
        merge_lock=merge_lock,
        gh_env=gh_env,
        expect_checks=False,
        close_linked_issues=close_linked_issues,
    )


def resolve_dependabot_prs_parallel(
    repo: str,
    pr_numbers: Sequence[int],
    repo_dir: Path,
    *,
    max_workers: int = 8,
    dry_run: bool = False,
    use_ai: bool = False,
    merge_lock: threading.Lock | None = None,
    gh_env: Mapping[str, str] | None = None,
    close_linked_issues: bool = False,
) -> list[ResolutionResult]:
    """Evaluate and resolve trusted Dependabot PRs in parallel using isolated git worktrees."""
    checked_repo = validate_repo(repo)
    checked_prs = [validate_positive_int(n) for n in pr_numbers]
    if not checked_prs:
        return []

    resolved_repo_dir = Path(repo_dir).resolve()
    lock = merge_lock if merge_lock is not None else threading.Lock()
    effective_gh_env = dict(gh_env) if gh_env is not None else _capture_gh_env()
    workers = max(1, min(max_workers, len(checked_prs)))

    results_by_pr: dict[int, ResolutionResult] = {}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(
                _evaluate_and_resolve_single_pr,
                checked_repo,
                pr_num,
                resolved_repo_dir,
                dry_run=dry_run,
                use_ai=use_ai,
                merge_lock=lock,
                gh_env=effective_gh_env,
                close_linked_issues=close_linked_issues,
            ): pr_num
            for pr_num in checked_prs
        }
        for future in as_completed(future_map):
            pr_num = future_map[future]
            try:
                results_by_pr[pr_num] = future.result()
            except Exception as exc:
                results_by_pr[pr_num] = ResolutionResult(
                    kind="pr",
                    number=pr_num,
                    action="error",
                    approved=False,
                    merged=False,
                    closed=False,
                    summary=f"Unhandled error resolving PR #{pr_num}: {exc}",
                    details={"error": str(exc)},
                )

    return [results_by_pr[num] for num in checked_prs]


def _find_matching_dependabot_pr(
    issue_number: int,
    update: DependencyUpdate,
    candidate_prs: Sequence[Mapping[str, object]],
    *,
    expected_repo: str | None = None,
) -> Mapping[str, object] | None:
    expected_owner = validate_repo(expected_repo).split("/")[0].lower() if expected_repo else None
    issue_ref_re = re.compile(rf"(?<!\d)#{issue_number}(?!\d)")
    expected_branch = f"fix/dependabot-issue-{issue_number}"
    pkg_lower = update.package.lower()
    trusted_branch_authors = _TRUSTED_BOT_LOGINS | {"github-actions[bot]", "app/github-actions"}
    if expected_owner:
        trusted_branch_authors = trusted_branch_authors | {expected_owner}

    for pr in candidate_prs:
        if not isinstance(pr, Mapping):
            continue
        if str(pr.get("state", "")).upper() == "CLOSED":
            continue
        if "isCrossRepository" in pr and pr["isCrossRepository"] is not None:
            if pr["isCrossRepository"] is not False:
                continue
        head_owner = pr.get("headRepositoryOwner")
        head_login: str | None = None
        if head_owner is not None:
            head_login = head_owner.get("login") if isinstance(head_owner, Mapping) else None
            if expected_owner is not None and (not isinstance(head_login, str) or head_login.lower() != expected_owner):
                continue

        author = pr.get("author")
        login = author.get("login") if isinstance(author, Mapping) else None
        login_lower = login.lower() if isinstance(login, str) else None

        if pr.get("headRefName") == expected_branch:
            same_owner_verified = (
                expected_owner is not None
                and pr.get("isCrossRepository") is False
                and isinstance(head_login, str)
                and head_login.lower() == expected_owner
            )
            if same_owner_verified or (login_lower is not None and login_lower in trusted_branch_authors):
                return pr
            continue

        if login not in _TRUSTED_BOT_LOGINS:
            continue
        title = str(pr.get("title", ""))
        body = str(pr.get("body", ""))
        if issue_ref_re.search(body) or issue_ref_re.search(title):
            return pr
        if pkg_lower and pkg_lower in title.lower():
            if not update.to_version or update.to_version.lower() in title.lower():
                return pr
    return None


def _apply_deterministic_issue_update(
    wt_path: Path,
    update: DependencyUpdate,
    *,
    repo: str,
    gh_env: Mapping[str, str],
) -> tuple[bool, str]:
    pkg = update.package.strip()
    target = update.to_version.strip()
    if not pkg:
        return False, "Could not deterministically parse target package from issue"
    if pkg.startswith("-") or target.startswith("-"):
        return False, f"Invalid dependency specification (leading dash rejected): {pkg!r} {target!r}"

    if update.ecosystem == "gomod":
        go_bin = shutil.which("go")
        if go_bin is None:
            return False, "go binary not found"
        spec = f"{pkg}@{target}" if target else f"{pkg}@latest"
        rc_get, _, err_get = run_command([go_bin, "get", spec], cwd=wt_path, timeout=120.0)
        if (
            rc_get != 0
            and target
            and not target.lower().startswith("v")
            and re.match(r"^\d+\.\d+\.\d+(?:[-+].*)?$", target)
        ):
            spec = f"{pkg}@v{target}"
            rc_get, _, err_get = run_command([go_bin, "get", spec], cwd=wt_path, timeout=120.0)
        if rc_get != 0:
            return False, f"go get {spec} failed: {err_get}"
        rc_tidy, _, err_tidy = run_command([go_bin, "mod", "tidy"], cwd=wt_path, timeout=120.0)
        if rc_tidy != 0:
            return False, f"go mod tidy failed: {err_tidy}"
        return True, f"Updated gomod dependency {spec}"

    if update.ecosystem == "uv":
        base_pkg = _strip_py_extras(pkg)
        if not base_pkg or base_pkg.startswith("-"):
            return False, f"Invalid dependency specification: {pkg!r}"
        worker_dir = wt_path / "worker"
        pyproject = worker_dir / "pyproject.toml"
        if not pyproject.is_file():
            return False, "Missing worker/pyproject.toml"
        if target:
            text = pyproject.read_text(encoding="utf-8")
            pkg_pattern = "[-_.]".join(re.escape(part) for part in re.split(r"[-_.]+", base_pkg))
            pattern = re.compile(
                rf'(?P<prefix>(?P<quote>["\']){pkg_pattern}(?:\[[^\]]+\])?\s*)'
                r"(?:>=|==|~=|>|<)\s*(?:(?!(?P=quote))[^,;])+"
                r"(?P<suffix>\s*[,;](?:(?!(?P=quote)).)+)?(?P=quote)",
                re.IGNORECASE,
            )
            clean_ver = target.lstrip("vV=<>~^!")
            updated_text, count = pattern.subn(
                lambda m: f"{m.group('prefix')}>={clean_ver}{m.group('suffix') or ''}{m.group('quote')}",
                text,
            )
            if count > 0:
                pyproject.write_text(updated_text, encoding="utf-8")
        uv_bin = shutil.which("uv")
        if uv_bin is None:
            return False, "uv binary not found"
        uv_env = _clean_uv_env()
        rc_sync, _, err_sync = run_command(
            [uv_bin, "sync", "--upgrade-package", base_pkg, "--extra", "dev"],
            cwd=worker_dir,
            timeout=180.0,
            env=uv_env,
        )
        if rc_sync != 0:
            return False, f"uv sync --upgrade-package {base_pkg} failed: {err_sync}"
        return True, f"Updated uv dependency {base_pkg} -> {target or 'latest'}"

    if update.ecosystem == "github-actions":
        if not target:
            return False, "Cannot update GitHub Action without target version/SHA"
        if _FULL_SHA_RE.fullmatch(target):
            target_sha = target
            resolved_tag = target
        else:
            # Resolve tag to commit SHA via GitHub API when possible
            parts = pkg.split("/")
            if len(parts) < 2:
                return False, f"Invalid GitHub Action name: {pkg!r}"
            action_repo = f"{parts[0]}/{parts[1]}"
            try:
                validate_repo(action_repo)
                checked_target = validate_git_ref(target)
            except Exception as exc:
                return False, f"Failed to resolve 40-char SHA for {pkg}@{target}: {exc}"

            tag_candidates = [checked_target]
            if not checked_target.lower().startswith("v"):
                tag_candidates.append(f"v{checked_target}")
            elif len(checked_target) > 1:
                tag_candidates.append(checked_target[1:])

            ref_data: object = None
            resolved_tag = checked_target
            last_exc: Exception | None = None
            for tag_candidate in tag_candidates:
                try:
                    checked_candidate = validate_git_ref(tag_candidate)
                    ref_data = _gh_json(
                        ["api", f"repos/{action_repo}/git/ref/tags/{checked_candidate}"],
                        gh_env=gh_env,
                    )
                    resolved_tag = checked_candidate
                    last_exc = None
                    break
                except Exception as exc:
                    last_exc = exc
            if last_exc is not None:
                return False, f"Failed to resolve 40-char SHA for {pkg}@{target}: {last_exc}"

            obj = ref_data.get("object") if isinstance(ref_data, Mapping) else None
            obj_type = obj.get("type") if isinstance(obj, Mapping) else None
            sha = obj.get("sha") if isinstance(obj, Mapping) else None
            if obj_type == "tag" and isinstance(sha, str) and _FULL_SHA_RE.fullmatch(sha):
                commit_sha: str | None = None
                try:
                    tag_data = _gh_json(
                        ["api", f"repos/{action_repo}/git/tags/{sha}"],
                        gh_env=gh_env,
                    )
                    tag_obj = tag_data.get("object") if isinstance(tag_data, Mapping) else None
                    if (
                        isinstance(tag_obj, Mapping)
                        and tag_obj.get("type") in (None, "commit")
                        and isinstance(tag_obj.get("sha"), str)
                    ):
                        commit_sha = tag_obj.get("sha")
                except Exception:
                    commit_sha = None
                if not isinstance(commit_sha, str) or _FULL_SHA_RE.fullmatch(commit_sha) is None:
                    try:
                        commit_data = _gh_json(
                            ["api", f"repos/{action_repo}/commits/{resolved_tag}"],
                            gh_env=gh_env,
                        )
                        if isinstance(commit_data, Mapping) and isinstance(commit_data.get("sha"), str):
                            commit_sha = commit_data.get("sha")
                    except Exception:
                        commit_sha = None
                sha = commit_sha
            if not isinstance(sha, str) or _FULL_SHA_RE.fullmatch(sha) is None:
                return False, f"Resolved tag {pkg}@{target} did not yield a 40-char SHA"
            target_sha = sha

        wf_dir = wt_path / ".github" / "workflows"
        if not wf_dir.is_dir():
            return False, "Missing .github/workflows directory"
        changed_any = False
        action_re = re.compile(rf"^(\s*(?:-\s*)?uses:\s*{re.escape(pkg)}(?:/[^\s@]+)?@)\S+(.*)$")
        for wf_file in sorted(wf_dir.iterdir()):
            if not wf_file.is_file() or wf_file.suffix not in {".yml", ".yaml"}:
                continue
            lines = wf_file.read_text(encoding="utf-8").splitlines()
            new_lines: list[str] = []
            modified = False
            for line in lines:
                m = action_re.match(line)
                if m is not None:
                    new_lines.append(f"{m.group(1)}{target_sha} # {resolved_tag}")
                    modified = True
                else:
                    new_lines.append(line)
            if modified:
                wf_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
                changed_any = True
        if not changed_any:
            return False, f"No workflow files referenced GitHub Action {pkg}"
        return True, f"Pinned {pkg} to {target_sha} ({resolved_tag})"

    return False, f"Unsupported or unknown ecosystem '{update.ecosystem}' for deterministic update"


def _get_worktree_changed_files(wt_path: Path) -> list[str]:
    """Return deduplicated repository-relative POSIX paths of modified, staged, or untracked files."""
    commands: tuple[list[str], ...] = (
        ["git", "diff", "--name-only"],
        ["git", "diff", "--cached", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    )
    changed: list[str] = []
    seen: set[str] = set()
    for cmd in commands:
        rc, out, err = run_command(cmd, cwd=wt_path)
        if rc != 0:
            raise RuntimeError(f"{' '.join(cmd)} failed in {wt_path}: {err or out}")
        for raw_line in out.splitlines():
            path = raw_line.strip().replace("\\", "/")
            if path and path not in seen:
                seen.add(path)
                changed.append(path)
    return changed


def _is_issue_pr_conflict_result(res: ResolutionResult) -> bool:
    if res.action != "blocked":
        return False
    summary = res.summary or ""
    return "Merge conflict" in summary or "ISSUE_PR_CONFLICT" in summary or "DIRTY" in summary


def _build_verify_and_push_issue_branch(
    repo: str,
    issue_number: int,
    repo_dir: Path,
    branch_name: str,
    update: DependencyUpdate,
    body: str,
    *,
    dry_run: bool,
    use_ai: bool,
    gh_env: Mapping[str, str],
    force_push: bool = False,
) -> tuple[ResolutionResult | None, str, str]:
    """Apply deterministic update on fresh origin/main, verify zero-loss, commit, and push branch."""
    pushed_sha = ""
    with tempfile.TemporaryDirectory(prefix=f"dg-issue-{issue_number}-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        before_wt = tmp_path / "before"
        after_wt = tmp_path / "after"

        try:
            with _GIT_REPO_LOCK:
                if force_push:
                    run_command(
                        ["git", "fetch", "origin", f"+refs/heads/{branch_name}:refs/remotes/origin/{branch_name}"],
                        cwd=repo_dir,
                        timeout=60.0,
                        env=gh_env,
                    )
                rc_fetch, _, _ = run_command(["git", "fetch", "origin", "main"], cwd=repo_dir, timeout=60.0, env=gh_env)
                base_sha = ""
                if rc_fetch == 0:
                    rc_sha, resolved_sha, _ = run_command(["git", "rev-parse", "FETCH_HEAD"], cwd=repo_dir)
                    if rc_sha == 0 and resolved_sha:
                        base_sha = resolved_sha
                if not base_sha:
                    rc_head, resolved_head, _ = run_command(["git", "rev-parse", "HEAD"], cwd=repo_dir)
                    if rc_head == 0 and resolved_head:
                        base_sha = resolved_head
                if not base_sha:
                    base_sha = "FETCH_HEAD" if rc_fetch == 0 else "HEAD"

                _create_isolated_worktree(repo_dir, before_wt, base_sha)
                _create_isolated_worktree(repo_dir, after_wt, base_sha, branch_name=branch_name)

            applied, apply_msg = _apply_deterministic_issue_update(after_wt, update, repo=repo, gh_env=gh_env)
            if not applied:
                if not dry_run:
                    _post_issue_block(
                        repo,
                        issue_number,
                        f"### Dependabot Auto-Resolver Diagnostic (Issue #{issue_number})\n\n- {apply_msg}",
                        gh_env=gh_env,
                    )
                return (
                    ResolutionResult(
                        kind="issue",
                        number=issue_number,
                        action="blocked",
                        approved=False,
                        merged=False,
                        closed=False,
                        summary=apply_msg,
                        details={"update": asdict(update)},
                    ),
                    "",
                    "",
                )

            changed_files = _get_worktree_changed_files(after_wt)
            if not changed_files and update.ecosystem == "uv":
                uv_diag = (
                    f"### Dependabot Auto-Resolver Diagnostic (Issue #{issue_number})\n\n"
                    f"No tracked files in `worker/pyproject.toml` changed after updating `{update.package}` "
                    "(transitive dependency or existing constraint already satisfied while `worker/uv.lock` "
                    "is gitignored)."
                )
                if not dry_run:
                    _post_issue_block(repo, issue_number, uv_diag, gh_env=gh_env)
                return (
                    ResolutionResult(
                        kind="issue",
                        number=issue_number,
                        action="blocked",
                        approved=False,
                        merged=False,
                        closed=False,
                        summary=(
                            f"No tracked files in worker/pyproject.toml changed for {update.package} "
                            "(transitive dependency or constraint already satisfied while worker/uv.lock is gitignored)"
                        ),
                        details={"update": asdict(update), "changed_files": []},
                    ),
                    "",
                    "",
                )

            contained, violations = verify_changed_files_containment(changed_files, update.ecosystem)
            if not contained:
                reason = f"Update touched disallowed paths for {update.ecosystem}: {', '.join(violations)}"
                if not dry_run:
                    _post_issue_block(repo, issue_number, reason, gh_env=gh_env)
                return ResolutionResult("issue", issue_number, "blocked", False, False, False, reason, {}), "", ""

            before_snap, after_snap = _capture_before_after_snapshots(before_wt, after_wt, run_smoke=True)
            loss_report = compare_before_after_snapshots(before_snap, after_snap, require_smoke=True)

            _, diff_text, _ = run_command(["git", "diff"], cwd=after_wt, timeout=60.0)
            breaking_report = detect_breaking_changes(update, body, diff_text, after_wt, use_ai=use_ai)

            if loss_report.has_functional_loss or breaking_report.has_breaking_changes:
                comment = _format_audit_comment(
                    kind="issue",
                    number=issue_number,
                    update=update,
                    loss_report=loss_report,
                    breaking_report=breaking_report,
                )
                if not dry_run:
                    _post_issue_block(repo, issue_number, comment, gh_env=gh_env)
                return (
                    ResolutionResult(
                        kind="issue",
                        number=issue_number,
                        action="blocked",
                        approved=False,
                        merged=False,
                        closed=False,
                        summary="; ".join(loss_report.reasons + breaking_report.reasons)
                        or "Blocked by verification gate",
                        details={"loss_report": asdict(loss_report), "breaking_report": asdict(breaking_report)},
                    ),
                    "",
                    "",
                )

            if dry_run:
                return (
                    ResolutionResult(
                        kind="issue",
                        number=issue_number,
                        action="dry-run-ready",
                        approved=False,
                        merged=False,
                        closed=False,
                        summary=f"Dry-run verified fix for issue #{issue_number}: {apply_msg}",
                        details={"update": asdict(update), "changed_files": changed_files},
                    ),
                    "",
                    "",
                )

            rc_add, _, err_add = run_command(["git", "add", "--", *changed_files], cwd=after_wt)
            if rc_add != 0:
                raise RuntimeError(f"git add failed: {err_add}")
            commit_msg = f"fix(deps): resolve dependabot issue #{issue_number} ({update.package})"
            rc_cm, _, err_cm = run_command(
                [
                    "git",
                    "-c",
                    "user.name=github-actions[bot]",
                    "-c",
                    "user.email=github-actions[bot]@users.noreply.github.com",
                    "commit",
                    "-m",
                    commit_msg,
                ],
                cwd=after_wt,
            )
            if rc_cm != 0:
                raise RuntimeError(f"git commit failed: {err_cm}")
            if force_push:
                rc_push, _, err_push = run_command(
                    [
                        "git",
                        "-c",
                        "remote.origin.fetch=+refs/heads/*:refs/remotes/origin/*",
                        "push",
                        "--force-with-lease",
                        "-u",
                        "origin",
                        branch_name,
                    ],
                    cwd=after_wt,
                    timeout=60.0,
                    env=gh_env,
                )
            else:
                # Delete any stale remote branch first (safe: _find_matching_dependabot_pr verified no open/merged PR).
                run_command(
                    ["git", "push", "origin", "--delete", branch_name],
                    cwd=after_wt,
                    timeout=30.0,
                    env=gh_env,
                )
                rc_push, _, err_push = run_command(
                    ["git", "push", "-u", "origin", branch_name],
                    cwd=after_wt,
                    timeout=60.0,
                    env=gh_env,
                )
            if rc_push != 0:
                err_lower = (err_push or "").lower()
                if "refusing to allow" in err_lower or ("workflow" in err_lower and "permission" in err_lower):
                    err_detail = (err_push or "").strip() or "git push refused"
                    diag_summary = (
                        f"GITHUB_TOKEN lacks `workflows` permission to push changes to `.github/workflows/` "
                        f"for issue #{issue_number}; human review/action is required ({err_detail})."
                    )
                    diag_comment = (
                        f"### Dependabot Auto-Resolver Diagnostic (Issue #{issue_number})\n\n"
                        f"- **Blocked**: `GITHUB_TOKEN` lacks `workflows` permission to push changes to "
                        f"`.github/workflows/` for `{update.package}`.\n"
                        "- **Action required**: Human review/action is required to apply or merge this "
                        "workflow update.\n"
                        f"- **Details**: `{err_detail}`"
                    )
                    if not dry_run:
                        _post_issue_block(repo, issue_number, diag_comment, gh_env=gh_env)
                    return (
                        ResolutionResult(
                            kind="issue",
                            number=issue_number,
                            action="blocked",
                            approved=False,
                            merged=False,
                            closed=False,
                            summary=diag_summary,
                            details={"update": asdict(update), "changed_files": changed_files},
                        ),
                        "",
                        "",
                    )
                raise RuntimeError(f"git push failed: {err_push}")
            rc_head_sha, head_sha_out, _ = run_command(["git", "rev-parse", "HEAD"], cwd=after_wt)
            pushed_sha = head_sha_out.strip() if rc_head_sha == 0 else ""
        finally:
            with _GIT_REPO_LOCK:
                _remove_worktree(repo_dir, before_wt)
                _remove_worktree(repo_dir, after_wt)

    pr_body = (
        f"Automated dependency update resolving #{issue_number}.\n\n"
        f"Closes #{issue_number}\n\n"
        + _format_audit_comment(
            kind="issue",
            number=issue_number,
            update=update,
            loss_report=loss_report,
            breaking_report=breaking_report,
        )
    )
    return None, pr_body, pushed_sha


def _rebuild_and_retry_issue_pr_merge(
    repo: str,
    issue_number: int,
    pr_number: int,
    repo_dir: Path,
    branch_name: str,
    update: DependencyUpdate,
    issue_meta: Mapping[str, object],
    body: str,
    *,
    use_ai: bool,
    merge_lock: threading.Lock,
    gh_env: Mapping[str, str],
    is_existing_pr: bool,
    pr_state: str = "OPEN",
    max_rebuilds: int = 2,
) -> ResolutionResult:
    """Rebuild a conflicting fix/dependabot-issue-* PR from fresh origin/main and retry merge."""
    approved = False
    approval_note: str | None = None
    merge_err: str | None = None
    rebuilds_done = 0

    for rebuild_num in range(1, max_rebuilds + 1):
        rebuilds_done = rebuild_num
        early_result, rebuilt_pr_body, pushed_sha = _build_verify_and_push_issue_branch(
            repo,
            issue_number,
            repo_dir,
            branch_name,
            update,
            body,
            dry_run=False,
            use_ai=use_ai,
            gh_env=gh_env,
            force_push=True,
        )
        if early_result is not None:
            return early_result

        with merge_lock:
            refreshed_meta = _gh_json(
                [
                    "pr",
                    "view",
                    str(pr_number),
                    "--repo",
                    repo,
                    "--json",
                    "state,mergeStateStatus,headRefName,headRefOid,labels",
                ],
                gh_env=gh_env,
            )
            if _FULL_SHA_RE.fullmatch(pushed_sha):
                sync_deadline = time.monotonic() + 15.0
                while isinstance(refreshed_meta, Mapping):
                    cur_state = str(refreshed_meta.get("state", "")).strip().upper()
                    cur_oid = str(refreshed_meta.get("headRefOid", "")).strip()
                    cur_merge_state = str(refreshed_meta.get("mergeStateStatus", "")).strip().upper()
                    if cur_state in ("MERGED", "CLOSED"):
                        break
                    if cur_oid == pushed_sha and cur_merge_state != "UNKNOWN":
                        break
                    now = time.monotonic()
                    if now >= sync_deadline:
                        break
                    time.sleep(min(2.0, sync_deadline - now))
                    try:
                        polled_meta = _gh_json(
                            [
                                "pr",
                                "view",
                                str(pr_number),
                                "--repo",
                                repo,
                                "--json",
                                "state,mergeStateStatus,headRefName,headRefOid,labels",
                            ],
                            gh_env=gh_env,
                        )
                    except Exception:
                        break
                    if not isinstance(polled_meta, Mapping):
                        break
                    refreshed_meta = polled_meta
            approved, merged, approval_note, merge_err = _approve_and_merge_pr(
                repo,
                pr_number,
                refreshed_meta if isinstance(refreshed_meta, Mapping) else {},
                rebuilt_pr_body,
                gh_env=gh_env,
                expect_checks=True,
                head_branch=branch_name,
            )
            if merged:
                run_command(
                    [
                        "gh",
                        "issue",
                        "close",
                        str(issue_number),
                        "--repo",
                        repo,
                        "--comment",
                        f"Resolved and merged via PR #{pr_number}.",
                    ],
                    env=gh_env,
                )
                if _has_label(issue_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                    _remove_label_best_effort(repo, "issue", issue_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)
                if isinstance(refreshed_meta, Mapping) and _has_label(refreshed_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                    _remove_label_best_effort(repo, "pr", pr_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)
                if is_existing_pr:
                    return ResolutionResult(
                        kind="issue",
                        number=issue_number,
                        action="merged",
                        approved=approved,
                        merged=True,
                        closed=True,
                        summary=f"Rebuilt, verified, and merged existing PR #{pr_number} closing issue #{issue_number}",
                        details={
                            "linked_pr": pr_number,
                            "pr_state": pr_state,
                            "approval_note": approval_note,
                            "update": asdict(update),
                            "conflict_rebuilds": rebuild_num,
                        },
                    )
                return ResolutionResult(
                    kind="issue",
                    number=issue_number,
                    action="merged",
                    approved=approved,
                    merged=True,
                    closed=True,
                    summary=f"Created, rebuilt, verified, and merged PR #{pr_number} closing issue #{issue_number}",
                    details={
                        "created_pr": pr_number,
                        "approval_note": approval_note,
                        "update": asdict(update),
                        "conflict_rebuilds": rebuild_num,
                    },
                )

            if merge_err != "ISSUE_PR_CONFLICT" or rebuild_num >= max_rebuilds:
                break

    if merge_err == "ISSUE_PR_CONFLICT":
        block_prefix = f"PR #{pr_number} still has merge conflicts after {rebuilds_done} rebuild(s)"
    elif is_existing_pr:
        block_prefix = f"Existing PR #{pr_number} could not be merged"
    else:
        block_prefix = f"Opened PR #{pr_number}, but merge was blocked"

    _post_issue_block(
        repo,
        issue_number,
        f"{block_prefix}: {merge_err}",
        gh_env=gh_env,
    )
    details: dict[str, object] = {"approval_note": approval_note, "conflict_rebuilds": rebuilds_done}
    if is_existing_pr:
        details["linked_pr"] = pr_number
        details["pr_state"] = pr_state
    else:
        details["created_pr"] = pr_number
    return ResolutionResult(
        kind="issue",
        number=issue_number,
        action="blocked",
        approved=approved,
        merged=False,
        closed=False,
        summary=merge_err or f"PR #{pr_number} could not be merged",
        details=details,
    )


def _evaluate_and_resolve_single_issue(
    repo: str,
    issue_number: int,
    repo_dir: Path,
    candidate_prs: Sequence[Mapping[str, object]],
    *,
    dry_run: bool,
    use_ai: bool,
    merge_lock: threading.Lock,
    gh_env: Mapping[str, str],
) -> ResolutionResult:
    issue_meta = _gh_json(
        ["api", f"repos/{repo}/issues/{issue_number}"],
        gh_env=gh_env,
    )
    if not isinstance(issue_meta, Mapping):
        return ResolutionResult("issue", issue_number, "error", False, False, False, "Invalid issue metadata", {})

    if str(issue_meta.get("state", "")).lower() == "closed":
        return ResolutionResult(
            "issue",
            issue_number,
            "closed",
            False,
            False,
            True,
            f"Issue #{issue_number} is already closed",
            {},
        )

    trusted, trust_reason = is_trusted_dependabot_issue(issue_meta)
    if not trusted:
        return ResolutionResult(
            kind="issue",
            number=issue_number,
            action="blocked",
            approved=False,
            merged=False,
            closed=False,
            summary=f"Untrusted issue blocked: {trust_reason}",
            details={"trust_reason": trust_reason},
        )

    title = str(issue_meta.get("title", ""))
    body = str(issue_meta.get("body", ""))
    update = parse_dependency_update(title, body, ())
    if update.ecosystem == "unknown" and update.package:
        inferred = _infer_ecosystem_from_repo(repo_dir, update.package)
        if inferred != "unknown":
            update = DependencyUpdate(
                package=update.package,
                from_version=update.from_version,
                to_version=update.to_version,
                ecosystem=inferred,
                bump_type=update.bump_type,
            )

    matched_pr = _find_matching_dependabot_pr(issue_number, update, candidate_prs, expected_repo=repo)
    if matched_pr is not None:
        pr_num = int(matched_pr["number"])
        pr_state = str(matched_pr.get("state", "")).upper()
        pr_url = str(matched_pr.get("url", f"#{pr_num}"))
        if pr_state == "MERGED":
            if not dry_run:
                run_command(
                    [
                        "gh",
                        "issue",
                        "close",
                        str(issue_number),
                        "--repo",
                        repo,
                        "--comment",
                        f"Resolved by merged Dependabot PR #{pr_num} ({pr_url}).",
                    ],
                    env=gh_env,
                )
                if _has_label(issue_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                    _remove_label_best_effort(repo, "issue", issue_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)
            return ResolutionResult(
                kind="issue",
                number=issue_number,
                action="linked",
                approved=False,
                merged=False,
                closed=not dry_run,
                summary=f"Linked and closed via already-merged PR #{pr_num}",
                details={"linked_pr": pr_num, "pr_state": pr_state},
            )
        if matched_pr.get("headRefName") == f"fix/dependabot-issue-{issue_number}" and not dry_run:
            pr_meta_raw = _gh_json(
                [
                    "pr",
                    "view",
                    str(pr_num),
                    "--repo",
                    repo,
                    "--json",
                    "number,title,body,author,isDraft,isCrossRepository,headRepositoryOwner,"
                    "baseRefName,headRefName,headRefOid,mergeStateStatus,mergeable,files,labels,state,url",
                ],
                gh_env=gh_env,
            )
            if not isinstance(pr_meta_raw, Mapping):
                err_msg = f"Existing PR #{pr_num} could not be inspected: invalid metadata response"
                _post_issue_block(repo, issue_number, err_msg, gh_env=gh_env)
                return ResolutionResult(
                    kind="issue",
                    number=issue_number,
                    action="blocked",
                    approved=False,
                    merged=False,
                    closed=False,
                    summary=err_msg,
                    details={"linked_pr": pr_num, "pr_state": pr_state},
                )
            pr_res = _verify_and_merge_pr_core(
                repo,
                pr_num,
                pr_meta_raw,
                repo_dir,
                dry_run=dry_run,
                use_ai=use_ai,
                merge_lock=merge_lock,
                gh_env=gh_env,
                expect_checks=True,
            )
            if pr_res.merged:
                run_command(
                    [
                        "gh",
                        "issue",
                        "close",
                        str(issue_number),
                        "--repo",
                        repo,
                        "--comment",
                        f"Resolved and merged via PR #{pr_num}.",
                    ],
                    env=gh_env,
                )
                if _has_label(issue_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                    _remove_label_best_effort(repo, "issue", issue_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)
                return ResolutionResult(
                    kind="issue",
                    number=issue_number,
                    action="merged",
                    approved=pr_res.approved,
                    merged=True,
                    closed=True,
                    summary=f"Verified and merged existing PR #{pr_num} closing issue #{issue_number}",
                    details={"linked_pr": pr_num, "pr_state": pr_state, **pr_res.details},
                )
            if _is_issue_pr_conflict_result(pr_res):
                rebuild_update = update
                if rebuild_update.ecosystem == "unknown":
                    pr_files = _extract_pr_changed_files(pr_meta_raw)
                    if pr_files:
                        inferred_from_pr = _infer_ecosystem_from_files(pr_files, title, body)
                        if inferred_from_pr != "unknown":
                            rebuild_update = DependencyUpdate(
                                package=rebuild_update.package,
                                from_version=rebuild_update.from_version,
                                to_version=rebuild_update.to_version,
                                ecosystem=inferred_from_pr,
                                bump_type=rebuild_update.bump_type,
                            )
                return _rebuild_and_retry_issue_pr_merge(
                    repo,
                    issue_number,
                    pr_num,
                    repo_dir,
                    f"fix/dependabot-issue-{issue_number}",
                    rebuild_update,
                    issue_meta,
                    body,
                    use_ai=use_ai,
                    merge_lock=merge_lock,
                    gh_env=gh_env,
                    is_existing_pr=True,
                    pr_state=pr_state,
                )
            _post_issue_block(
                repo,
                issue_number,
                f"Existing PR #{pr_num} could not be merged: {pr_res.summary}",
                gh_env=gh_env,
            )
            return ResolutionResult(
                kind="issue",
                number=issue_number,
                action="blocked",
                approved=pr_res.approved,
                merged=False,
                closed=False,
                summary=pr_res.summary,
                details={"linked_pr": pr_num, "pr_state": pr_state, **pr_res.details},
            )
        if not dry_run:
            link_prefix = f"Tracked by open Dependabot PR #{pr_num}"
            link_re = re.compile(rf"Tracked by open Dependabot PR #{pr_num}(?!\d)")
            already_commented = False
            try:
                comments_raw = _gh_json(
                    ["api", "--paginate", "--slurp", f"repos/{repo}/issues/{issue_number}/comments?per_page=100"],
                    gh_env=gh_env,
                )
                comment_items: list[Mapping[str, object]] = []
                if isinstance(comments_raw, list):
                    for entry in comments_raw:
                        if isinstance(entry, list):
                            comment_items.extend(item for item in entry if isinstance(item, Mapping))
                        elif isinstance(entry, Mapping):
                            comment_items.append(entry)
                already_commented = any(link_re.search(str(item.get("body", ""))) is not None for item in comment_items)
            except Exception:
                already_commented = False
            if not already_commented:
                run_command(
                    [
                        "gh",
                        "issue",
                        "comment",
                        str(issue_number),
                        "--repo",
                        repo,
                        "--body",
                        f"{link_prefix} ({pr_url}).",
                    ],
                    env=gh_env,
                )
        return ResolutionResult(
            kind="issue",
            number=issue_number,
            action="linked",
            approved=False,
            merged=False,
            closed=False,
            summary=f"Linked to open Dependabot PR #{pr_num}",
            details={"linked_pr": pr_num, "pr_state": pr_state},
        )

    branch_name = f"fix/dependabot-issue-{issue_number}"
    early_result, pr_body, _pushed_sha = _build_verify_and_push_issue_branch(
        repo,
        issue_number,
        repo_dir,
        branch_name,
        update,
        body,
        dry_run=dry_run,
        use_ai=use_ai,
        gh_env=gh_env,
        force_push=False,
    )
    if early_result is not None:
        return early_result

    rc_pr, out_pr, err_pr = run_command(
        [
            "gh",
            "pr",
            "create",
            "--repo",
            repo,
            "--head",
            branch_name,
            "--base",
            "main",
            "--title",
            f"fix(deps): resolve #{issue_number} ({update.package} {update.to_version})".strip(),
            "--body",
            pr_body,
        ],
        env=gh_env,
        timeout=60.0,
    )
    created_pr_num: int | None = None
    if rc_pr != 0:
        if "already exists" in (err_pr or out_pr).lower():
            try:
                existing_raw = _gh_json(
                    [
                        "pr",
                        "list",
                        "--repo",
                        repo,
                        "--head",
                        branch_name,
                        "--state",
                        "all",
                        "--limit",
                        "1",
                        "--json",
                        "number,state,url",
                    ],
                    gh_env=gh_env,
                )
            except Exception:
                existing_raw = None
            if isinstance(existing_raw, list) and existing_raw and isinstance(existing_raw[0], Mapping):
                existing_pr = existing_raw[0]
                raw_num = existing_pr.get("number")
                existing_state = str(existing_pr.get("state", "")).strip().upper()
                existing_url = str(existing_pr.get("url") or f"#{raw_num}")
                if raw_num is not None:
                    recovered_num = validate_positive_int(raw_num)
                    if existing_state == "MERGED":
                        run_command(
                            [
                                "gh",
                                "issue",
                                "close",
                                str(issue_number),
                                "--repo",
                                repo,
                                "--comment",
                                f"Resolved and merged via PR #{recovered_num} ({existing_url}).",
                            ],
                            env=gh_env,
                        )
                        if _has_label(issue_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                            _remove_label_best_effort(
                                repo, "issue", issue_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env
                            )
                        return ResolutionResult(
                            kind="issue",
                            number=issue_number,
                            action="merged",
                            approved=False,
                            merged=True,
                            closed=True,
                            summary=f"Resolved via already-merged PR #{recovered_num} closing issue #{issue_number}",
                            details={"created_pr": recovered_num, "pr_state": existing_state, "update": asdict(update)},
                        )
                    if existing_state == "OPEN":
                        created_pr_num = recovered_num
        if created_pr_num is None:
            raise RuntimeError(f"gh pr create failed: {err_pr or out_pr}")
    else:
        pr_match = re.search(r"/pull/(\d+)", out_pr)
        if pr_match is None:
            raise RuntimeError(f"Could not parse PR number from gh pr create output: {out_pr}")
        created_pr_num = int(pr_match.group(1))

    hit_issue_conflict = False
    with merge_lock:
        created_meta = _gh_json(
            [
                "pr",
                "view",
                str(created_pr_num),
                "--repo",
                repo,
                "--json",
                "state,mergeStateStatus,headRefName,headRefOid",
            ],
            gh_env=gh_env,
        )
        approved, merged, approval_note, merge_err = _approve_and_merge_pr(
            repo,
            created_pr_num,
            created_meta if isinstance(created_meta, Mapping) else {},
            pr_body,
            gh_env=gh_env,
            expect_checks=True,
            head_branch=branch_name,
        )
        if not merged:
            if merge_err == "ISSUE_PR_CONFLICT":
                hit_issue_conflict = True
            else:
                _post_issue_block(
                    repo,
                    issue_number,
                    f"Opened PR #{created_pr_num}, but merge was blocked: {merge_err}",
                    gh_env=gh_env,
                )
                return ResolutionResult(
                    kind="issue",
                    number=issue_number,
                    action="blocked",
                    approved=approved,
                    merged=False,
                    closed=False,
                    summary=merge_err or f"Created PR #{created_pr_num} could not be merged",
                    details={"created_pr": created_pr_num, "approval_note": approval_note},
                )

        if not hit_issue_conflict:
            run_command(
                [
                    "gh",
                    "issue",
                    "close",
                    str(issue_number),
                    "--repo",
                    repo,
                    "--comment",
                    f"Resolved and merged via PR #{created_pr_num}.",
                ],
                env=gh_env,
            )
            if _has_label(issue_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                _remove_label_best_effort(repo, "issue", issue_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)

    if hit_issue_conflict:
        return _rebuild_and_retry_issue_pr_merge(
            repo,
            issue_number,
            created_pr_num,
            repo_dir,
            branch_name,
            update,
            issue_meta,
            body,
            use_ai=use_ai,
            merge_lock=merge_lock,
            gh_env=gh_env,
            is_existing_pr=False,
        )

    return ResolutionResult(
        kind="issue",
        number=issue_number,
        action="merged",
        approved=approved,
        merged=True,
        closed=True,
        summary=f"Created, verified, and merged PR #{created_pr_num} closing issue #{issue_number}",
        details={"created_pr": created_pr_num, "approval_note": approval_note, "update": asdict(update)},
    )


def resolve_dependabot_issues_parallel(
    repo: str,
    issue_numbers: Sequence[int],
    repo_dir: Path,
    *,
    max_workers: int = 8,
    dry_run: bool = False,
    use_ai: bool = False,
    merge_lock: threading.Lock | None = None,
    gh_env: Mapping[str, str] | None = None,
) -> list[ResolutionResult]:
    """Inspect and resolve trusted Dependabot issues in parallel using isolated worktrees."""
    checked_repo = validate_repo(repo)
    checked_issues = [validate_positive_int(n) for n in issue_numbers]
    if not checked_issues:
        return []

    resolved_repo_dir = Path(repo_dir).resolve()
    lock = merge_lock if merge_lock is not None else threading.Lock()
    effective_gh_env = dict(gh_env) if gh_env is not None else _capture_gh_env()

    candidate_prs_raw = _gh_json(
        [
            "pr",
            "list",
            "--repo",
            checked_repo,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,title,body,author,state,url,headRefName,isCrossRepository,headRepositoryOwner",
        ],
        gh_env=effective_gh_env,
    )
    candidate_prs = candidate_prs_raw if isinstance(candidate_prs_raw, list) else []

    workers = max(1, min(max_workers, len(checked_issues)))
    results_by_issue: dict[int, ResolutionResult] = {}
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(
                _evaluate_and_resolve_single_issue,
                checked_repo,
                issue_num,
                resolved_repo_dir,
                candidate_prs,
                dry_run=dry_run,
                use_ai=use_ai,
                merge_lock=lock,
                gh_env=effective_gh_env,
            ): issue_num
            for issue_num in checked_issues
        }
        for future in as_completed(future_map):
            issue_num = future_map[future]
            try:
                results_by_issue[issue_num] = future.result()
            except Exception as exc:
                results_by_issue[issue_num] = ResolutionResult(
                    kind="issue",
                    number=issue_num,
                    action="error",
                    approved=False,
                    merged=False,
                    closed=False,
                    summary=f"Unhandled error resolving issue #{issue_num}: {exc}",
                    details={"error": str(exc)},
                )

    return [results_by_issue[num] for num in checked_issues]


def discover_open_dependabot(repo: str, *, gh_env: Mapping[str, str] | None = None) -> dict[str, list[int]]:
    """Discover open trusted Dependabot PRs and issues in the target repository."""
    checked_repo = validate_repo(repo)
    env = gh_env if gh_env is not None else _capture_gh_env()

    prs_raw = _gh_json(
        [
            "pr",
            "list",
            "--repo",
            checked_repo,
            "--state",
            "open",
            "--limit",
            "100",
            "--json",
            "number,title,author,isDraft,isCrossRepository,headRepositoryOwner,labels",
        ],
        gh_env=env,
    )
    pr_numbers: list[int] = []
    if isinstance(prs_raw, list):
        for pr in prs_raw:
            if isinstance(pr, Mapping):
                if _has_label(pr, _NEEDS_HUMAN_REVIEW_LABEL):
                    continue
                ok, _ = is_trusted_dependabot_pr(pr, checked_repo)
                if ok and "number" in pr:
                    pr_numbers.append(validate_positive_int(pr["number"]))

    issues_raw = _gh_json(
        ["api", "--paginate", "--slurp", f"repos/{checked_repo}/issues?state=open&per_page=100"],
        gh_env=env,
    )
    issue_items: list[Mapping[str, object]] = []
    if isinstance(issues_raw, list):
        for entry in issues_raw:
            if isinstance(entry, list):
                issue_items.extend(item for item in entry if isinstance(item, Mapping))
            elif isinstance(entry, Mapping):
                issue_items.append(entry)

    issue_numbers: list[int] = []
    for issue in issue_items:
        if "pull_request" in issue:
            continue
        if _has_label(issue, _NEEDS_HUMAN_REVIEW_LABEL):
            continue
        ok, _ = is_trusted_dependabot_issue(issue)
        if ok and "number" in issue:
            issue_numbers.append(validate_positive_int(issue["number"]))

    return {"prs": sorted(pr_numbers), "issues": sorted(issue_numbers)}


def _cmd_snapshot(args: argparse.Namespace) -> int:
    snap = capture_snapshot(Path(args.repo_dir), args.label, run_smoke=not args.skip_smoke)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(snap.to_dict(), indent=2) + "\n", encoding="utf-8")
    return 0 if not snap.errors else 1


def _cmd_evaluate_pr(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    pr_number = validate_positive_int(args.pr)
    gh_env = _capture_gh_env()

    before = VerificationSnapshot.from_dict(json.loads(Path(args.before_snapshot).read_text(encoding="utf-8")))
    after = VerificationSnapshot.from_dict(json.loads(Path(args.after_snapshot).read_text(encoding="utf-8")))

    pr_meta = _gh_json(
        [
            "pr",
            "view",
            str(pr_number),
            "--repo",
            repo,
            "--json",
            "number,title,body,author,isDraft,isCrossRepository,headRepositoryOwner,"
            "baseRefName,headRefName,headRefOid,mergeStateStatus,mergeable,files,labels,state,url",
        ],
        gh_env=gh_env,
    )
    if not isinstance(pr_meta, Mapping):
        raise RuntimeError("Invalid PR metadata response")

    trusted, trust_reason = is_trusted_dependabot_pr(pr_meta, repo)
    if not trusted:
        result = ResolutionResult("pr", pr_number, "blocked", False, False, False, trust_reason, {})
    else:
        title = str(pr_meta.get("title", ""))
        body = str(pr_meta.get("body", ""))
        changed_files = _extract_pr_changed_files(pr_meta)
        update = parse_dependency_update(title, body, changed_files)
        contained, violations = verify_changed_files_containment(changed_files, update.ecosystem)

        if not contained:
            reason = f"Changed files violate ecosystem '{update.ecosystem}' containment: {', '.join(violations)}"
            if args.approve_and_merge and not args.dry_run:
                _post_pr_block(repo, pr_number, f"### Dependabot Auto-Resolver Blocked\n\n- {reason}", gh_env=gh_env)
            result = ResolutionResult(
                "pr", pr_number, "blocked", False, False, False, reason, {"violations": list(violations)}
            )
        else:
            smoke_was_skipped = (not before.smoke_ok) and not any("smoke" in e.lower() for e in before.errors)
            loss_report = compare_before_after_snapshots(before, after, require_smoke=not smoke_was_skipped)
            _, diff_text, _ = run_command(
                ["gh", "pr", "diff", str(pr_number), "--repo", repo],
                env=gh_env,
                timeout=60.0,
            )
            breaking_report = detect_breaking_changes(update, body, diff_text, Path.cwd(), use_ai=args.use_ai)

            if loss_report.has_functional_loss or breaking_report.has_breaking_changes:
                comment = _format_audit_comment(
                    kind="pr",
                    number=pr_number,
                    update=update,
                    loss_report=loss_report,
                    breaking_report=breaking_report,
                )
                if args.approve_and_merge and not args.dry_run:
                    _post_pr_block(repo, pr_number, comment, gh_env=gh_env)
                result = ResolutionResult(
                    kind="pr",
                    number=pr_number,
                    action="blocked",
                    approved=False,
                    merged=False,
                    closed=False,
                    summary="; ".join(loss_report.reasons + breaking_report.reasons) or "Blocked by verification gate",
                    details={"loss_report": asdict(loss_report), "breaking_report": asdict(breaking_report)},
                )
            elif args.approve_and_merge and not args.dry_run:
                audit_body = _format_audit_comment(
                    kind="pr",
                    number=pr_number,
                    update=update,
                    loss_report=loss_report,
                    breaking_report=breaking_report,
                )
                head_branch = str(pr_meta.get("headRefName") or "").strip() or None
                approved, merged, approval_note, merge_err = _approve_and_merge_pr(
                    repo, pr_number, pr_meta, audit_body, gh_env=gh_env, head_branch=head_branch
                )
                if not merged:
                    if merge_err == "REBASED":
                        result = ResolutionResult(
                            kind="pr",
                            number=pr_number,
                            action="rebased",
                            approved=approved,
                            merged=False,
                            closed=False,
                            summary="Requested @dependabot rebase due to merge conflict",
                            details={"approval_note": approval_note, "update": asdict(update)},
                        )
                    else:
                        _post_pr_block(
                            repo, pr_number, f"{audit_body}\n\n**Merge Blocked:** {merge_err}", gh_env=gh_env
                        )
                        result = ResolutionResult(
                            "pr", pr_number, "blocked", approved, False, False, merge_err or "Merge failed", {}
                        )
                else:
                    if _has_label(pr_meta, _NEEDS_HUMAN_REVIEW_LABEL):
                        _remove_label_best_effort(repo, "pr", pr_number, _NEEDS_HUMAN_REVIEW_LABEL, gh_env=gh_env)
                    result = ResolutionResult(
                        kind="pr",
                        number=pr_number,
                        action="merged",
                        approved=approved,
                        merged=True,
                        closed=True,
                        summary=f"Verified and squash-merged PR #{pr_number}",
                        details={"approval_note": approval_note, "update": asdict(update)},
                    )
            else:
                result = ResolutionResult(
                    kind="pr",
                    number=pr_number,
                    action="dry-run-ready" if args.dry_run else "verified",
                    approved=False,
                    merged=False,
                    closed=False,
                    summary=f"Verified zero functional loss for PR #{pr_number}",
                    details={"update": asdict(update), "loss_report": asdict(loss_report)},
                )

    payload = json.dumps(asdict(result), indent=2) + "\n"
    if args.out_json:
        out_path = Path(args.out_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    print(payload, end="")
    return 1 if result.action in {"blocked", "error"} else 0


def _cmd_resolve_pr(args: argparse.Namespace) -> int:
    results = resolve_dependabot_prs_parallel(
        args.repo,
        [args.pr],
        Path(args.repo_dir),
        max_workers=1,
        dry_run=args.dry_run,
        use_ai=args.use_ai,
        close_linked_issues=bool(getattr(args, "close_linked_issues", False)),
    )
    print(json.dumps([asdict(r) for r in results], indent=2))
    return 0 if all(r.action not in {"blocked", "error"} for r in results) else 1


def _cmd_resolve_issue(args: argparse.Namespace) -> int:
    results = resolve_dependabot_issues_parallel(
        args.repo,
        [args.issue],
        Path(args.repo_dir),
        max_workers=1,
        dry_run=args.dry_run,
        use_ai=args.use_ai,
    )
    print(json.dumps([asdict(r) for r in results], indent=2))
    return 0 if all(r.action not in {"blocked", "error"} for r in results) else 1


def _cmd_discover(args: argparse.Namespace) -> int:
    discovered = discover_open_dependabot(args.repo)
    print(json.dumps(discovered, indent=2))
    return 0


def _cmd_sweep(args: argparse.Namespace) -> int:
    repo = validate_repo(args.repo)
    repo_dir = Path(args.repo_dir).resolve()
    gh_env = _capture_gh_env()
    discovered = discover_open_dependabot(repo, gh_env=gh_env)
    merge_lock = threading.Lock()
    max_workers = validate_positive_int(args.max_workers)

    pr_results = resolve_dependabot_prs_parallel(
        repo,
        discovered["prs"],
        repo_dir,
        max_workers=max_workers,
        dry_run=args.dry_run,
        use_ai=args.use_ai,
        merge_lock=merge_lock,
        gh_env=gh_env,
        close_linked_issues=bool(getattr(args, "close_linked_issues", False)),
    )
    issue_results = resolve_dependabot_issues_parallel(
        repo,
        discovered["issues"],
        repo_dir,
        max_workers=max_workers,
        dry_run=args.dry_run,
        use_ai=args.use_ai,
        merge_lock=merge_lock,
        gh_env=gh_env,
    )
    all_results = pr_results + issue_results
    print(json.dumps([asdict(r) for r in all_results], indent=2))
    return 0 if all(r.action != "error" for r in all_results) else 1


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for dependabot_resolver."""
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_snap = subparsers.add_parser("snapshot", help="Capture Go + Python + smoke verification snapshot.")
    p_snap.add_argument("--repo-dir", default=".", help="Path to repository root.")
    p_snap.add_argument("--label", required=True, choices=["before", "after"], help="Snapshot label.")
    p_snap.add_argument("--out", required=True, help="Output JSON file path.")
    p_snap.add_argument("--skip-smoke", action="store_true", help="Skip bin/studio build and scripts/smoke.sh.")
    p_snap.set_defaults(func=_cmd_snapshot)

    p_eval = subparsers.add_parser("evaluate-pr", help="Evaluate PR snapshots, breaking changes, and optionally merge.")
    p_eval.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    p_eval.add_argument("--pr", required=True, type=int, help="Pull request number.")
    p_eval.add_argument("--before-snapshot", required=True, help="Path to before snapshot JSON.")
    p_eval.add_argument("--after-snapshot", required=True, help="Path to after snapshot JSON.")
    p_eval.add_argument("--use-ai", action="store_true", help="Enable optional Antigravity breaking-change review.")
    p_eval.add_argument("--approve-and-merge", action="store_true", help="Approve and squash-merge if all gates pass.")
    p_eval.add_argument("--dry-run", action="store_true", help="Evaluate without mutating GitHub PR state.")
    p_eval.add_argument("--out-json", default="", help="Optional path to write ResolutionResult JSON.")
    p_eval.set_defaults(func=_cmd_evaluate_pr)

    p_pr = subparsers.add_parser("resolve-pr", help="Resolve a single Dependabot PR in an isolated worktree.")
    p_pr.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    p_pr.add_argument("--pr", required=True, type=int, help="Pull request number.")
    p_pr.add_argument("--repo-dir", default=".", help="Path to repository root.")
    p_pr.add_argument("--use-ai", action="store_true", help="Enable optional Antigravity breaking-change review.")
    p_pr.add_argument("--dry-run", action="store_true", help="Run verification without mutating GitHub PR state.")
    p_pr.add_argument(
        "--close-linked-issues",
        action="store_true",
        help="Close matching open Dependabot issues after merging the PR.",
    )
    p_pr.set_defaults(func=_cmd_resolve_pr)

    p_issue = subparsers.add_parser("resolve-issue", help="Resolve a single Dependabot issue in an isolated worktree.")
    p_issue.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    p_issue.add_argument("--issue", required=True, type=int, help="Issue number.")
    p_issue.add_argument("--repo-dir", default=".", help="Path to repository root.")
    p_issue.add_argument("--use-ai", action="store_true", help="Enable optional Antigravity breaking-change review.")
    p_issue.add_argument("--dry-run", action="store_true", help="Run verification without mutating GitHub state.")
    p_issue.set_defaults(func=_cmd_resolve_issue)

    p_disc = subparsers.add_parser("discover", help="List open trusted Dependabot PRs and issues as JSON.")
    p_disc.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    p_disc.set_defaults(func=_cmd_discover)

    p_sweep = subparsers.add_parser("sweep", help="Discover and resolve all open Dependabot PRs and issues.")
    p_sweep.add_argument("--repo", required=True, help="GitHub repository in owner/repo format.")
    p_sweep.add_argument("--repo-dir", default=".", help="Path to repository root.")
    p_sweep.add_argument("--max-workers", type=int, default=8, help="Max parallel worktree workers (default: 8).")
    p_sweep.add_argument("--use-ai", action="store_true", help="Enable optional Antigravity breaking-change review.")
    p_sweep.add_argument("--dry-run", action="store_true", help="Run verification without mutating GitHub state.")
    p_sweep.add_argument(
        "--close-linked-issues",
        action="store_true",
        help="Close matching open Dependabot issues after merging PRs.",
    )
    p_sweep.set_defaults(func=_cmd_sweep)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
