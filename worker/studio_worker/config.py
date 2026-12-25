"""Runtime configuration and private session directory invariants."""

from __future__ import annotations

import logging
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MiB
DEFAULT_MAX_UNCOMPRESSED_BYTES = 512 * 1024 * 1024  # 512 MiB


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    seed_dir: Path
    notebooks_dir: Path | None = None
    worker_token: str = ""
    result_row_cap: int = 200
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES


def default_data_dir() -> Path:
    """Per-user private directory for session data (never world-writable /tmp)."""
    xdg = os.environ.get("XDG_DATA_HOME")
    xdg_is_usable = bool(xdg) and Path(xdg).is_absolute()
    base = Path(xdg) if xdg_is_usable else Path.home() / ".local" / "share"
    return base / "datagrunt-studio"


def default_seed_dir() -> Path:
    """Locate bundled sample datasets next to the repo root or container root."""
    configured = os.environ.get("STUDIO_SEED_DIR")
    if configured:
        return Path(configured).resolve()
    repo_root = Path(__file__).resolve().parent.parent.parent
    return repo_root / "seed"


def ensure_private_dir(path: Path, *, strict_ownership: bool = True) -> None:
    """Create `path` with mode 0700 and verify it is not a symlink or foreign dir."""
    if path.is_symlink():
        raise RuntimeError(f"Refusing to use symlinked data directory {path}.")

    path.mkdir(parents=True, exist_ok=True, mode=0o700)

    if path.is_symlink():
        raise RuntimeError(f"Refusing to use symlinked data directory {path}.")

    if hasattr(os, "getuid") and path.stat().st_uid != os.getuid():
        if strict_ownership:
            raise RuntimeError(f"Refusing to use data directory {path}: owned by another user.")
        logger.warning(
            "Data directory %s is owned by uid %s, not running uid %s (STUDIO_DATA_DIR override).",
            path,
            path.stat().st_uid,
            os.getuid(),
        )

    try:
        path.chmod(0o700)
    except PermissionError as exc:
        if strict_ownership:
            raise
        logger.warning("Could not tighten permissions on %s: %s", path, exc)


def _parse_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"Invalid integer for {name}: {raw!r}") from exc
    if val < minimum:
        raise RuntimeError(f"{name} must be >= {minimum}, got {val}")
    return val


def write_port_file(path: Path, port: int) -> None:
    """Atomically write a validated TCP port number to `path` with mode 0600."""
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"Port must be in range 1..65535, got {port}")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    closed = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            closed = True
            fh.write(f"{port}\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if not closed:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def load_settings() -> Settings:
    configured = os.environ.get("STUDIO_DATA_DIR")
    data_dir = Path(configured).resolve() if configured else default_data_dir().resolve()
    ensure_private_dir(data_dir, strict_ownership=configured is None)
    configured_nb = os.environ.get("STUDIO_NOTEBOOKS_DIR")
    if configured_nb:
        raw_nb = Path(configured_nb)
        if raw_nb.is_symlink():
            raise RuntimeError(f"Refusing to use symlinked data directory {raw_nb}.")
        notebooks_dir = raw_nb.resolve()
    else:
        notebooks_dir = data_dir / "notebooks"
    ensure_private_dir(notebooks_dir, strict_ownership=configured_nb is None)
    max_mb = _parse_int_env("STUDIO_MAX_UPLOAD_MB", 100, minimum=1)
    return Settings(
        data_dir=data_dir,
        seed_dir=default_seed_dir(),
        notebooks_dir=notebooks_dir,
        worker_token=os.environ.pop("STUDIO_WORKER_TOKEN", "").strip(),
        result_row_cap=_parse_int_env("STUDIO_RESULT_ROW_CAP", 200, minimum=1),
        max_upload_bytes=max_mb * 1024 * 1024,
        max_uncompressed_bytes=max(DEFAULT_MAX_UNCOMPRESSED_BYTES, max_mb * 4 * 1024 * 1024),
    )
