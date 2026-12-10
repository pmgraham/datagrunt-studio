#!/usr/bin/env python3
"""Antigravity SDK workflow to publish Datagrunt Studio release notes to datagrunt.io on merge to main."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Final

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

_MONTH_NAMES: Final[tuple[str, ...]] = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_REQUIRED_TAGS: Final[frozenset[str]] = frozenset({"datagrunt-studio", "release-notes"})
_DEFAULT_MODELS: Final[tuple[str, ...]] = ("gemini-4-hydrogen", "gemini-4-neon")
_DIFF_EXCLUDES: Final[tuple[str, ...]] = (":!*_templ.go", ":!internal/ui/static/app.css")
_RETRYABLE_ERROR_MARKERS: Final[tuple[str, ...]] = (
    "429",
    "resource_exhausted",
    "quota exceeded",
    "503",
    "unavailable",
    "high demand",
)
_SHORT_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{7,40}$")
_GIT_REF_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/@~^][A-Za-z0-9._/@~^-]*$")
_GIT_TIMEOUT_SECONDS: Final[float] = 30.0
_MAX_DIFF_CHARS: Final[int] = 25_000
_SCRUBBED_ENV_VARS: Final[tuple[str, ...]] = (
    "SITE_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "SITE_APP_PRIVATE_KEY",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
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
_FENCE_OPEN_RE: Final[re.Pattern[str]] = re.compile(r"^([ \t]*)(`{3,}|~{3,})([^\n]*)$")
_REF_LINK_RE: Final[re.Pattern[str]] = re.compile(r"^[ ]{0,3}\[(?!\^)([^\]]+)\]:[ \t]*(?:<([^>\n]+)>|(\S+))")
_AUTOLINK_RE: Final[re.Pattern[str]] = re.compile(r"<([a-zA-Z][a-zA-Z0-9+.-]*:[^<>\s]+)>")
_HTML_ATTR_RE: Final[re.Pattern[str]] = re.compile(r"""\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_RAW_FILE_URI_RE: Final[re.Pattern[str]] = re.compile(r"\bfile://[^\s<>)\"'`]*", re.IGNORECASE)
_RAW_FORBIDDEN_SCHEME_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![a-zA-Z0-9+.-])(?:(?:http|ftp)://[^\s<>)\"'`]*|javascript:[^\s<>)\"'`]*)",
    re.IGNORECASE,
)


def validate_git_ref(ref: str) -> str:
    """Validate a git commit/ref argument, rejecting leading dashes, traversal, and whitespace."""
    if not isinstance(ref, str) or not ref or len(ref) > 256:
        raise ValueError(f"Invalid git ref: {ref!r}")
    if ref.startswith("-") or ".." in ref or _GIT_REF_RE.fullmatch(ref) is None:
        raise ValueError(f"Invalid git ref: {ref!r}")
    return ref


def validate_short_sha(sha: str) -> str:
    """Validate and normalize a short commit SHA used in release-note filenames."""
    if not isinstance(sha, str) or not sha.strip():
        raise ValueError("short_sha must be a non-empty hex string")
    cleaned = sha.strip().lower()
    if _SHORT_SHA_RE.fullmatch(cleaned) is None:
        raise ValueError(f"Invalid commit SHA: {sha!r}")
    return cleaned[:7]


def run_command(cmd: Sequence[str], cwd: Path | str | None = None) -> tuple[int, str, str]:
    """Run a subprocess argv sequence with shell=False and bounded timeout."""
    if isinstance(cmd, (str, bytes)) or not isinstance(cmd, Sequence) or not cmd:
        raise TypeError("cmd must be a non-empty sequence of string arguments")
    argv = list(cmd)
    if any(not isinstance(part, str) or not part for part in argv):
        raise ValueError("every command argument must be a non-empty string")
    res = subprocess.run(argv, shell=False, text=True, capture_output=True, cwd=cwd, timeout=_GIT_TIMEOUT_SECONDS)
    return res.returncode, res.stdout.strip(), res.stderr.strip()


def expected_blog_dir(site_dir: Path, now: datetime | None = None) -> Path:
    """Compute the Hugo blog directory for the current (or given) year and month."""
    current = now if now is not None else datetime.now().astimezone()
    return site_dir / "content" / "blog" / f"{current.year}" / _MONTH_NAMES[current.month - 1]


def post_filename_prefix(short_sha: str) -> str:
    """Return the required filename prefix `datagrunt-studio-<shortsha>-`."""
    return f"datagrunt-studio-{validate_short_sha(short_sha)}-"


def validate_release_post_filename(post_path: Path, short_sha: str) -> Path:
    """Enforce `datagrunt-studio-<shortsha>-<slug>.md` naming for Studio release posts."""
    expected_prefix = post_filename_prefix(short_sha)
    if post_path.suffix != ".md":
        raise ValueError(
            f"Invalid release blog post filename '{post_path.name}': expected '{expected_prefix}<short-description>.md'"
        )
    if post_path.name.startswith(expected_prefix) and len(post_path.stem) > len(expected_prefix):
        return post_path
    raise ValueError(
        f"Invalid release blog post filename '{post_path.name}': expected '{expected_prefix}<short-description>.md'"
    )


def parse_frontmatter(content: str) -> tuple[dict[str, object], str]:
    """Parse minimal YAML frontmatter (scalars and inline/block string lists) cleanly."""
    lines = content.splitlines()
    if len(lines) < 3 or lines[0].strip() != "---":
        raise ValueError("Release blog post is missing YAML frontmatter delimited by '---'")

    end_idx = -1
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        raise ValueError("Release blog post frontmatter is missing closing '---'")

    meta: dict[str, object] = {}
    i = 1
    while i < end_idx:
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in raw_line:
            i += 1
            continue
        key, _, rest = raw_line.partition(":")
        key = key.strip()
        val = rest.strip()
        if not val:
            # Parse YAML block list (- "item")
            items: list[str] = []
            j = i + 1
            while j < end_idx:
                item_line = lines[j].strip()
                if item_line.startswith("- "):
                    items.append(item_line[2:].strip().strip('"').strip("'"))
                    j += 1
                elif not item_line:
                    j += 1
                else:
                    break
            meta[key] = items
            i = j
            continue
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            items = [part.strip().strip('"').strip("'") for part in inner.split(",") if part.strip()]
            meta[key] = items
        elif val.lower() in ("true", "false"):
            meta[key] = val.lower() == "true"
        else:
            meta[key] = val.strip('"').strip("'")
        i += 1

    body = "\n".join(lines[end_idx + 1 :])
    return meta, body


def validate_frontmatter(content: str) -> list[str]:
    """Enforce required title, date, draft: false, and mandatory Studio release tags."""
    errors: list[str] = []
    try:
        meta, _ = parse_frontmatter(content)
    except ValueError as exc:
        return [str(exc)]

    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("Frontmatter missing non-empty 'title'")
    if not meta.get("date"):
        errors.append("Frontmatter missing 'date'")
    if meta.get("draft") is not False:
        errors.append("Frontmatter must set 'draft: false' so Hugo publishes the post")

    raw_tags = meta.get("tags")
    if not isinstance(raw_tags, list):
        errors.append("Frontmatter 'tags' must be a YAML list")
    else:
        tag_set = {str(t).strip().lower() for t in raw_tags if str(t).strip()}
        missing = sorted(_REQUIRED_TAGS - tag_set)
        if missing:
            errors.append(f"Frontmatter 'tags' missing required tag(s): {', '.join(missing)}")

    return errors


def _strip_fenced_code_blocks(content: str) -> str:
    out_lines: list[str] = []
    in_fence = False
    fence_char = ""
    fence_len = 0

    for line in content.splitlines():
        if not in_fence:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                fence = match.group(2)
                info = match.group(3)
                if fence[0] != "`" or "`" not in info:
                    in_fence = True
                    fence_char = fence[0]
                    fence_len = len(fence)
                    out_lines.append("")
                    continue
            out_lines.append(line)
        else:
            stripped = line.lstrip(" \t")
            if stripped.startswith(fence_char * fence_len) and stripped.rstrip(" \t") == fence_char * len(
                stripped.rstrip(" \t")
            ):
                in_fence = False
            out_lines.append("")

    return "\n".join(out_lines)


def _mask_inline_code_spans(text: str) -> str:
    chars = list(text)
    n = len(chars)
    i = 0
    while i < n:
        if chars[i] != "`":
            i += 1
            continue
        start = i
        while i < n and chars[i] == "`":
            i += 1
        tick_len = i - start
        j = i
        found_end = -1
        while j < n:
            if chars[j] == "`":
                run_start = j
                while j < n and chars[j] == "`":
                    j += 1
                if j - run_start == tick_len:
                    found_end = j
                    break
            else:
                j += 1
        if found_end != -1:
            for k in range(start, found_end):
                if chars[k] != "\n":
                    chars[k] = " "
            i = found_end
    return "".join(chars)


def _iter_inline_markdown_links(text: str) -> list[tuple[int, str]]:
    results: list[tuple[int, str]] = []
    n = len(text)
    i = 0
    while i < n:
        idx = text.find("](", i)
        if idx == -1:
            break
        line_no = text.count("\n", 0, idx) + 1
        j = idx + 2
        while j < n and text[j] in " \t":
            j += 1
        if j >= n:
            break
        if text[j] == "<":
            k = j + 1
            while k < n and text[k] not in ">\n":
                k += 2 if text[k] == "\\" and k + 1 < n else 1
            if k < n and text[k] == ">":
                results.append((line_no, text[j + 1 : k].strip()))
                i = k + 1
                continue
        k = j
        paren_depth = 0
        while k < n:
            ch = text[k]
            if ch == "\\" and k + 1 < n:
                k += 2
                continue
            if ch in " \t\r\n":
                break
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                if paren_depth == 0:
                    break
                paren_depth -= 1
            k += 1
        target = text[j:k].strip()
        if target:
            results.append((line_no, target))
        i = max(k, idx + 2)
    return results


def _check_link_target(target: str) -> str | None:
    cleaned = target.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned or cleaned.startswith(("#", "/", "./", "../")):
        return None
    scheme_match = _SCHEME_RE.match(cleaned)
    if scheme_match is None:
        return None
    scheme = scheme_match.group(1).lower()
    if scheme == "https":
        if cleaned.lower().startswith("https://"):
            return None
        return f"Malformed https link (missing 'https://'): {cleaned!r}"
    if scheme == "file":
        return f"Forbidden file:// URI: {cleaned!r}"
    return f"Disallowed non-https link scheme '{scheme}:' in {cleaned!r}"


def validate_markdown_links(content: str) -> list[str]:
    """Lint generated Markdown for forbidden file:// URIs and non-https absolute schemes."""
    errors: list[str] = []
    seen_errors: set[str] = set()
    reported_uris: dict[int, list[str]] = {}

    def _record(line_no: int, message: str, uri: str | None = None) -> None:
        formatted = f"Line {line_no}: {message}"
        if formatted not in seen_errors:
            seen_errors.add(formatted)
            errors.append(formatted)
        if uri is not None:
            reported_uris.setdefault(line_no, []).append(uri)

    prose_with_inline_code = _strip_fenced_code_blocks(content)
    prose = _mask_inline_code_spans(prose_with_inline_code)

    for line_no, target in _iter_inline_markdown_links(prose):
        err = _check_link_target(target)
        if err is not None:
            _record(line_no, err, target)

    for line_no, line in enumerate(prose.splitlines(), start=1):
        ref_match = _REF_LINK_RE.match(line)
        if ref_match:
            target = (ref_match.group(2) or ref_match.group(3) or "").strip()
            err = _check_link_target(target)
            if err is not None:
                _record(line_no, err, target)

        for auto_match in _AUTOLINK_RE.finditer(line):
            target = auto_match.group(1).strip()
            err = _check_link_target(target)
            if err is not None:
                _record(line_no, err, target)

        for attr_match in _HTML_ATTR_RE.finditer(line):
            target = (attr_match.group(1) if attr_match.group(1) is not None else attr_match.group(2)).strip()
            err = _check_link_target(target)
            if err is not None:
                _record(line_no, err, target)

    for line_no, line in enumerate(prose_with_inline_code.splitlines(), start=1):
        already = reported_uris.get(line_no, [])
        for raw_match in _RAW_FILE_URI_RE.finditer(line):
            uri = raw_match.group(0)
            if not any(uri in existing or existing in uri for existing in already):
                _record(line_no, f"Forbidden file:// URI: {uri!r}", uri)

    for line_no, line in enumerate(prose.splitlines(), start=1):
        already = reported_uris.get(line_no, [])
        for raw_match in _RAW_FORBIDDEN_SCHEME_RE.finditer(line):
            uri = raw_match.group(0)
            if not any(uri in existing or existing in uri for existing in already):
                err = _check_link_target(uri)
                if err is not None:
                    _record(line_no, err, uri)

    return errors


def _snapshot_markdown_files(content_dir: Path) -> dict[Path, bytes]:
    if not content_dir.is_dir():
        return {}
    return {
        path.resolve(): hashlib.sha256(path.read_bytes()).digest()
        for path in sorted(content_dir.rglob("*.md"))
        if path.is_file()
    }


def find_release_posts(site_dir: Path, short_sha: str, *, changed_files: Iterable[Path] | None = None) -> list[Path]:
    """Verify at least one valid `datagrunt-studio-<shortsha>-*.md` post exists."""
    expected_prefix = post_filename_prefix(short_sha)
    blog_dir = (site_dir / "content" / "blog").resolve()
    if not blog_dir.is_dir():
        raise ValueError(f"Missing Hugo blog directory: {blog_dir}")

    if changed_files is not None:
        for path in changed_files:
            resolved = path.resolve()
            if resolved.is_relative_to(blog_dir) and resolved.name != "_index.md" and resolved.exists():
                validate_release_post_filename(resolved, short_sha)

    matches = [
        candidate.resolve()
        for candidate in sorted(blog_dir.rglob("*.md"))
        if candidate.name.startswith(expected_prefix) and len(candidate.stem) > len(expected_prefix)
    ]
    if not matches:
        raise ValueError(f"No release blog post matching '{expected_prefix}*.md' found under {blog_dir}")
    return matches


def validate_site_changes(
    *,
    site_dir: Path,
    short_sha: str,
    before_snapshot: dict[Path, bytes],
) -> list[Path]:
    """Validate all newly created/modified Markdown files under `site_dir/content`."""
    content_dir = (site_dir / "content").resolve()
    blog_dir = (content_dir / "blog").resolve()
    after_snapshot = _snapshot_markdown_files(content_dir)
    changed_paths = [path for path, digest in after_snapshot.items() if before_snapshot.get(path) != digest]

    find_release_posts(site_dir, short_sha, changed_files=changed_paths)

    all_errors: list[str] = []
    for md_path in changed_paths:
        text = md_path.read_text(encoding="utf-8")
        for err in validate_markdown_links(text):
            all_errors.append(f"{md_path}: {err}")
        if blog_dir.is_dir() and md_path.is_relative_to(blog_dir) and md_path.name != "_index.md":
            for err in validate_frontmatter(text):
                all_errors.append(f"{md_path}: {err}")

    if all_errors:
        details = "\n".join(f"  - {err}" for err in all_errors)
        raise ValueError(f"Generated Studio release notes failed validation:\n{details}")

    return changed_paths


def build_system_instructions(
    short_sha: str,
    repo_dir: Path,
    site_dir: Path,
    *,
    now: datetime | None = None,
) -> str:
    """Build hardened system instructions for the Datagrunt Studio release-notes agent."""
    current = now if now is not None else datetime.now().astimezone()
    release_timestamp = current.isoformat(timespec="seconds")
    checked_sha = validate_short_sha(short_sha)
    blog_dir = expected_blog_dir(site_dir, now=current)
    filename_prefix = post_filename_prefix(checked_sha)

    return (
        "You are a technical writer and release coordination agent for Datagrunt Studio.\n"
        f"The current local date-time is: {release_timestamp}.\n\n"
        "Your goal is to:\n"
        "1. Analyze the git diff, file statistics, and commit log of the datagrunt-studio codebase "
        f"(located at `{repo_dir}`).\n"
        "2. Identify user-facing features, UI/UX improvements, bug fixes, security hardening, or workflow changes.\n"
        "3. Update existing Studio documentation under "
        f"`{site_dir / 'content' / 'docs' / 'studio'}` only if the merged changes alter documented behavior, "
        "setup commands, or features. Read existing docs before editing.\n"
        f"4. Write a concise, accurate release notes blog post under `{blog_dir}/`. "
        f"You MUST use the exact filename prefix `{filename_prefix}<short-kebab-description>.md` "
        f"(for example `{filename_prefix}smooth-row-filter.md`). CI's idempotency guard and live deployment "
        f"verifier match `{filename_prefix}*.md`.\n"
        "   - The blog post MUST have YAML front matter at the top:\n"
        "     ---\n"
        '     title: "Datagrunt Studio: <clear, engaging headline>"\n'
        f"     date: {release_timestamp}\n"
        "     draft: false\n"
        '     author: "Martin Graham"\n'
        '     author_email: "datagrunt@datagrunt.io"\n'
        '     description: "<clear summary of the merged changes>"\n'
        '     tags: ["datagrunt-studio", "release-notes", "<other-relevant-tags>"]\n'
        "     ---\n"
        '   - REQUIRED TAGS: Always include BOTH `"datagrunt-studio"` and `"release-notes"` in `tags`, '
        'plus 1-3 accurate topic tags matching the change (such as `"golang"`, `"htmx"`, `"duckdb"`, '
        '"ui", "sql", "security", "performance", "bug-fix", or "data-engineering").\n'
        "   - Voice & style: Direct, practical, engineer-to-engineer prose. Avoid em dashes and marketing fluff. "
        "Include the short commit SHA `"
        + checked_sha
        + "` (or PR link on `https://github.com/pmgraham/datagrunt-studio`) in the post body.\n"
        "5. Output a brief summary of the files created and updated (including their paths).\n"
        "6. Publish immediately (`draft: false`). Never future-date the post.\n\n"
        "Hard quality rules (enforced automatically after generation — violations fail the build):\n"
        "- Links: NEVER emit `file://` URIs, local filesystem paths as links, or `http://`, `ftp://`, or "
        "`javascript:` URLs. Use only `https://` URLs or site-relative paths (such as `/docs/studio/...`).\n"
        "- Grounding: State ONLY changes directly supported by the provided git diff, commit log, and files in "
        f"`{repo_dir}`. Never invent unreleased features or speculate about upstream dependency internals."
    )


def resolve_model_chain(raw_env: str | None = None) -> tuple[str, ...]:
    """Return ordered Antigravity models (primary gemini-4-hydrogen, fallback gemini-4-neon)."""
    source = raw_env if raw_env is not None else os.getenv("ANTIGRAVITY_MODELS", "")
    parsed = tuple(part.strip() for part in source.split(",") if part.strip())
    return parsed or _DEFAULT_MODELS


def is_retryable_model_error(exc: BaseException) -> bool:
    """Return True when an agent error reflects model quota (429) or capacity (503)."""
    text = str(exc).lower()
    return any(marker in text for marker in _RETRYABLE_ERROR_MARKERS)


def scrub_sensitive_env() -> list[str]:
    """Remove repository push tokens and git auth headers from os.environ before agent launch."""
    removed: list[str] = []
    for key in _SCRUBBED_ENV_VARS:
        if os.environ.pop(key, None) is not None:
            removed.append(key)
    return removed


def _extract_tool_paths(args: object) -> list[str] | None:
    """Extract all non-empty string path arguments from a tool call payload, failing closed."""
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
    """Resolve a tool path argument, rejecting NUL bytes and non-file URI schemes."""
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
    """Return True if a path points to credentials, git internals, or agent session state."""
    if any(part in _SENSITIVE_DIR_PARTS for part in resolved.parts):
        return True
    name = resolved.name.lower()
    if name == ".env.example":
        return False
    if name in _SENSITIVE_FILENAMES or name.startswith(".env."):
        return True
    return name.endswith(_SENSITIVE_SUFFIXES)


def _is_allowed_read_path(args: object, *, repo_dir: Path, site_dir: Path) -> bool:
    """Allow file reads strictly under repo_dir or site_dir/content, excluding sensitive files."""
    paths = _extract_tool_paths(args)
    if not paths:
        return False
    resolved_repo = repo_dir.resolve()
    content_dir = (site_dir / "content").resolve()
    allowed_roots = (resolved_repo, content_dir)
    for raw in paths:
        resolved = _resolve_tool_path(raw, base_dir=resolved_repo)
        if resolved is None:
            return False
        if not any(resolved.is_relative_to(root) for root in allowed_roots):
            return False
        if _is_sensitive_path(resolved):
            return False
    return True


def _is_allowed_write_path(args: object, *, repo_dir: Path, site_dir: Path) -> bool:
    """Allow file writes strictly inside site_dir/content, excluding sensitive files."""
    paths = _extract_tool_paths(args)
    if not paths:
        return False
    resolved_repo = repo_dir.resolve()
    content_dir = (site_dir / "content").resolve()
    for raw in paths:
        resolved = _resolve_tool_path(raw, base_dir=resolved_repo)
        if resolved is None or resolved == content_dir:
            return False
        if not resolved.is_relative_to(content_dir):
            return False
        if _is_sensitive_path(resolved):
            return False
    return True


def build_agent_policies(
    *,
    repo_dir: Path,
    site_dir: Path,
    policy_module: object | None = None,
) -> list[object]:
    """Build deny-by-default Antigravity tool policies for release-notes generation.

    Narrowest policy set supported by ``google-antigravity==0.1.24``:
    - ``deny_all()`` catch-all denying any tool not explicitly allowed.
    - Explicit ``deny("run_command")`` blocking arbitrary shell execution.
    - ``workspace_only([repo_dir, site_dir])`` for platform-level workspace containment.
    - Scoped read tools (``view_file``, ``list_directory``, ``search_directory``, ``find_file``)
      restricted to ``repo_dir`` and ``site_dir/content`` (excluding credentials and ``.git``).
    - Scoped write tools (``create_file``, ``edit_file``) restricted strictly to ``site_dir/content``.
    - ``finish`` allowed for normal turn completion.
    """
    if policy_module is None:
        from google.antigravity.hooks import policy as policy_module

    resolved_repo = repo_dir.resolve()
    resolved_site = site_dir.resolve()

    def _allow_read(args: dict[str, object]) -> bool:
        return _is_allowed_read_path(args, repo_dir=resolved_repo, site_dir=resolved_site)

    def _allow_write(args: dict[str, object]) -> bool:
        return _is_allowed_write_path(args, repo_dir=resolved_repo, site_dir=resolved_site)

    policies: list[object] = [
        policy_module.deny_all(),
        policy_module.deny(
            "run_command",
            name="deny_shell_execution",
            reason="Shell command execution is disabled for release-notes generation.",
        ),
    ]
    workspace_only = getattr(policy_module, "workspace_only", None)
    if callable(workspace_only):
        policies.extend(workspace_only([resolved_repo, resolved_site]))

    for tool_name in ("view_file", "list_directory", "search_directory", "find_file"):
        policies.append(policy_module.allow(tool_name, when=_allow_read, name=f"allow_{tool_name}_scoped"))

    for tool_name in ("create_file", "edit_file"):
        policies.append(policy_module.allow(tool_name, when=_allow_write, name=f"allow_{tool_name}_content_only"))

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
    site_dir: Path,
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
            BuiltinTools.CREATE_FILE,
            BuiltinTools.EDIT_FILE,
            BuiltinTools.LIST_DIR,
            BuiltinTools.SEARCH_DIR,
            BuiltinTools.FIND_FILE,
            BuiltinTools.FINISH,
        ],
    )
    policies = build_agent_policies(repo_dir=repo_dir, site_dir=site_dir, policy_module=policy)

    config_kwargs: dict[str, object] = {
        "model": model_name,
        "system_instructions": system_instructions,
        "app_data_dir": app_data_dir,
        "save_dir": save_dir,
        "workspaces": [str(repo_dir.resolve()), str(site_dir.resolve())],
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
    async with Agent(config) as agent:
        response = await agent.chat(prompt)
        async for token in response:
            print(token, end="", flush=True)
        print()
        return str(agent.conversation_id)


async def run_agent(
    short_sha: str,
    commit_log: str,
    file_stat: str,
    git_diff: str,
    repo_dir: Path,
    *,
    models: Sequence[str] | None = None,
) -> str:
    """Run the Antigravity SDK Agent to publish Studio release notes, falling back across models on 429/503."""
    scrub_sensitive_env()

    save_dir = str(repo_dir / ".antigravity_sessions")
    app_data_dir = str(repo_dir / ".antigravity_brain")
    site_dir = Path(os.environ.get("DATAGRUNT_SITE_DIR", repo_dir.parent / "datagrunt-site")).resolve()

    os.makedirs(save_dir, exist_ok=True)
    os.makedirs(app_data_dir, exist_ok=True)

    now = datetime.now().astimezone()
    system_instructions = build_system_instructions(short_sha=short_sha, repo_dir=repo_dir, site_dir=site_dir, now=now)

    use_vertex = os.getenv("USE_VERTEX", "").lower() in ("true", "1", "yes")
    gcp_project = os.getenv("GCP_PROJECT")
    gcp_location = os.getenv("GCP_LOCATION", "us-central1")
    model_chain = tuple(models) if models is not None else resolve_model_chain()
    if not model_chain:
        raise ValueError("Model fallback chain cannot be empty")

    prompt = f"""
Please write Datagrunt Studio release notes for the merge to main at commit {short_sha}.

--- COMMIT LOG ---
{commit_log}

--- FILE STATISTICS ---
{file_stat}

--- FULL GIT DIFF ---
{git_diff[:_MAX_DIFF_CHARS]}
"""

    content_dir = site_dir / "content"
    before_snapshot = _snapshot_markdown_files(content_dir)

    used_model = model_chain[0]
    last_exc: Exception | None = None
    for idx, model_name in enumerate(model_chain):
        print(f"[*] Starting Antigravity Agent for Datagrunt Studio (model={model_name})...")
        try:
            conversation_id = await _chat_with_model(
                model_name,
                system_instructions=system_instructions,
                prompt=prompt,
                app_data_dir=app_data_dir,
                save_dir=save_dir,
                repo_dir=repo_dir,
                site_dir=site_dir,
                use_vertex=use_vertex,
                gcp_project=gcp_project,
                gcp_location=gcp_location,
            )
            session_file = repo_dir / ".antigravity_latest_session"
            session_file.write_text(conversation_id, encoding="utf-8")
            used_model = model_name
            last_exc = None
            break
        except Exception as exc:
            last_exc = exc
            has_next = idx + 1 < len(model_chain)
            if has_next and is_retryable_model_error(exc):
                next_model = model_chain[idx + 1]
                print(
                    f"[!] Model {model_name} hit quota/capacity limit; falling back to {next_model}.",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            raise

    if last_exc is not None:
        raise last_exc

    if content_dir.is_dir():
        validate_site_changes(site_dir=site_dir, short_sha=short_sha, before_snapshot=before_snapshot)
    return used_model


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--pre-merge-commit",
        default="HEAD~1",
        help="Commit/ref before the merge used to compute the diff (default: HEAD~1).",
    )
    parser.add_argument(
        "--short-sha",
        default="",
        help="Override 7-char HEAD commit SHA (defaults to `git rev-parse --short=7 HEAD`).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Analyze git diff without calling the Antigravity Agent.",
    )
    args = parser.parse_args(argv)

    repo_dir = Path(__file__).resolve().parent.parent
    if args.short_sha:
        short_sha = validate_short_sha(args.short_sha)
    else:
        rc, out, err = run_command(["git", "rev-parse", "--short=7", "HEAD"], cwd=repo_dir)
        if rc != 0 or not out:
            print(f"[!] Error resolving HEAD SHA: {err}", file=sys.stderr)
            return 1
        short_sha = validate_short_sha(out)

    pre_merge_commit = validate_git_ref(args.pre_merge_commit)
    print(f"[*] Datagrunt Studio commit: {short_sha} (diff base: {pre_merge_commit})")

    code_log, commit_log, _ = run_command(["git", "log", f"{pre_merge_commit}..HEAD", "--oneline"], cwd=repo_dir)
    code_stat, file_stat, _ = run_command(["git", "diff", "--stat", pre_merge_commit, "HEAD"], cwd=repo_dir)
    code_diff, git_diff, _ = run_command(
        ["git", "diff", pre_merge_commit, "HEAD", "--", ".", *_DIFF_EXCLUDES], cwd=repo_dir
    )

    if code_log != 0 or code_diff != 0 or not commit_log:
        print(f"[!] Falling back to latest commit diff (HEAD~1..HEAD) from {pre_merge_commit}")
        _, commit_log, _ = run_command(["git", "log", "-n", "1", "--oneline"], cwd=repo_dir)
        _, file_stat, _ = run_command(["git", "diff", "--stat", "HEAD~1", "HEAD"], cwd=repo_dir)
        _, git_diff, _ = run_command(["git", "diff", "HEAD~1", "HEAD", "--", ".", *_DIFF_EXCLUDES], cwd=repo_dir)

    print(f"[*] Commits:\n{commit_log}\n")
    print(f"[*] File stats:\n{file_stat}\n")

    if args.dry_run:
        print("[Dry-Run] Git changes analyzed. Exiting.")
        return 0

    use_vertex = os.getenv("USE_VERTEX", "").lower() in ("true", "1", "yes")
    if not use_vertex and not os.getenv("GEMINI_API_KEY"):
        print("[!] Error: GEMINI_API_KEY is not set (or set USE_VERTEX=true with GCP_PROJECT).", file=sys.stderr)
        return 1

    asyncio.run(
        run_agent(
            short_sha=short_sha,
            commit_log=commit_log,
            file_stat=file_stat,
            git_diff=git_diff,
            repo_dir=repo_dir,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
