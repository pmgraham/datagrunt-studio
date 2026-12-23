"""CLI entrypoint for launching the managed marimo notebook sidecar."""

from __future__ import annotations

import argparse
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from studio_worker.__main__ import _write_port_file
from studio_worker.config import default_data_dir, ensure_private_dir

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SHUTDOWN_GRACE_SECONDS = 5.0


def _pick_free_port(host: str) -> int:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def _resolve_dir_arg(raw: str | None, fallback: Path) -> tuple[Path, bool]:
    if raw:
        path = Path(raw)
        if path.is_symlink():
            raise RuntimeError(f"Refusing to use symlinked data directory {path}.")
        return path.resolve(), False
    return fallback.resolve(), True


def _start_parent_watchdog(on_eof: Any) -> None:
    """Terminate the sidecar if the supervising Go parent closes stdin (including SIGKILL)."""

    def _watch() -> None:
        try:
            while sys.stdin.buffer.read(1):
                pass
        except Exception:
            pass
        on_eof()

    t = threading.Thread(target=_watch, name="marimo-parent-watchdog", daemon=True)
    t.start()


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Datagrunt Studio marimo notebook sidecar.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Explicitly allow binding to a non-loopback network interface",
    )
    parser.add_argument("--port", type=int, default=0, help="Bind port (0 for ephemeral)")
    parser.add_argument("--port-file", default="", help="Write bound port to this file atomically")
    parser.add_argument("--notebooks-dir", default="", help="Directory holding marimo notebooks")
    parser.add_argument("--base-url", default="/notebooks", help="Base URL path for marimo (default: /notebooks)")
    parser.add_argument(
        "--allow-origin",
        action="append",
        default=[],
        help="Allowed origin for HTTP and WebSocket connections (repeatable)",
    )
    parser.add_argument("--watch-stdin", action="store_true", help="Exit when stdin reaches EOF")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    # Pop token immediately so it can never leak into child env or stay in os.environ on error.
    token = os.environ.pop("STUDIO_MARIMO_TOKEN", "").strip()
    args = _parse_args(argv)

    host = args.host.strip()
    if host.lower() not in _LOOPBACK_HOSTS and not args.allow_non_loopback:
        print(
            f"Refusing to bind marimo to non-loopback host {host!r}; pass --allow-non-loopback to override.",
            file=sys.stderr,
        )
        return 2

    if not token:
        print("Refusing to start marimo: STUDIO_MARIMO_TOKEN must be set.", file=sys.stderr)
        return 2

    if args.port < 0 or args.port > 65535:
        print(f"Refusing to start marimo: invalid port {args.port}.", file=sys.stderr)
        return 2

    base_url = args.base_url.strip()
    if not base_url.startswith("/") or "?" in base_url or "#" in base_url:
        print(
            f"Refusing to start marimo: --base-url must start with '/' and omit query/fragment, got {base_url!r}.",
            file=sys.stderr,
        )
        return 2

    try:
        configured_data = os.environ.get("STUDIO_DATA_DIR")
        data_dir, strict_data_owner = _resolve_dir_arg(configured_data, default_data_dir())
        ensure_private_dir(data_dir, strict_ownership=strict_data_owner)

        raw_notebooks = args.notebooks_dir.strip() or os.environ.get("STUDIO_NOTEBOOKS_DIR", "").strip()
        if raw_notebooks:
            nb_candidate = Path(raw_notebooks)
            if nb_candidate.is_symlink():
                raise RuntimeError(f"Refusing to use symlinked data directory {nb_candidate}.")
            notebooks_dir = nb_candidate.resolve()
        else:
            notebooks_dir = data_dir / "notebooks"
        ensure_private_dir(notebooks_dir, strict_ownership=False)
    except RuntimeError as exc:
        print(f"Refusing to start marimo: {exc}", file=sys.stderr)
        return 2

    bound_port = _pick_free_port(host) if args.port == 0 else args.port

    child_env = dict(os.environ)
    child_env.pop("STUDIO_MARIMO_TOKEN", None)
    child_env["MARIMO_SERVER_SKIP_UPDATE_CHECK"] = "1"

    cmd = [
        sys.executable,
        "-m",
        "marimo",
        "-q",
        "edit",
        str(notebooks_dir),
        "--headless",
        "--host",
        host,
        "--port",
        str(bound_port),
        "--base-url",
        base_url,
        "--token",
        "--token-password-file",
        "-",
        "--skip-update-check",
        "--watch",
        "--no-sandbox",
    ]
    for origin in args.allow_origin:
        cmd.extend(["--allow-origins", origin])

    proc: subprocess.Popen[bytes] | None = None
    shutting_down = False
    kill_timer: threading.Timer | None = None
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)
    shutdown_lock = threading.Lock()

    def _force_kill_child() -> None:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass

    def _terminate_child() -> None:
        nonlocal shutting_down, kill_timer
        with shutdown_lock:
            shutting_down = True
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
                if kill_timer is None:
                    kill_timer = threading.Timer(_SHUTDOWN_GRACE_SECONDS, _force_kill_child)
                    kill_timer.daemon = True
                    kill_timer.start()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        _terminate_child()

    def _on_stdin_eof() -> None:
        _terminate_child()
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

        proc = subprocess.Popen(cmd, cwd=str(notebooks_dir), env=child_env, stdin=subprocess.PIPE)
        if proc.stdin is not None:
            try:
                proc.stdin.write(f"{token}\n".encode("utf-8"))
                proc.stdin.flush()
            finally:
                proc.stdin.close()

        if args.port_file:
            _write_port_file(Path(args.port_file), bound_port)

        if args.watch_stdin:
            _start_parent_watchdog(_on_stdin_eof)

        returncode = proc.wait()
        return 0 if shutting_down else returncode
    finally:
        if proc is not None and proc.poll() is None:
            _terminate_child()
            try:
                proc.wait(timeout=_SHUTDOWN_GRACE_SECONDS)
            except (subprocess.TimeoutExpired, TypeError):
                _force_kill_child()
                try:
                    proc.wait()
                except Exception:
                    pass
        if kill_timer is not None:
            kill_timer.cancel()
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)


if __name__ == "__main__":
    raise SystemExit(main())
