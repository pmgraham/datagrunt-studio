"""CLI entrypoint for launching the managed Datagrunt Studio Python worker."""

from __future__ import annotations

import argparse
import os
import secrets
import signal
import socket
import sys
import threading
from pathlib import Path

import uvicorn

from studio_worker.config import load_settings
from studio_worker.main import create_app

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _start_parent_watchdog() -> None:
    """Exit cleanly if the supervising Go parent closes stdin (including SIGKILL)."""

    def _watch() -> None:
        try:
            while sys.stdin.buffer.read(1):
                pass
        except Exception:
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    t = threading.Thread(target=_watch, name="parent-watchdog", daemon=True)
    t.start()


def _write_port_file(path: Path, port: int) -> None:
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Datagrunt Studio Python worker.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument(
        "--allow-non-loopback",
        action="store_true",
        help="Explicitly allow binding to a non-loopback network interface",
    )
    parser.add_argument("--port", type=int, default=8001, help="Bind port (0 for ephemeral)")
    parser.add_argument("--port-file", default="", help="Write bound port to this file atomically")
    parser.add_argument("--watch-stdin", action="store_true", help="Exit when stdin reaches EOF")
    args = parser.parse_args(argv)

    host = args.host.strip()
    if host.lower() not in _LOOPBACK_HOSTS and not args.allow_non_loopback:
        print(
            f"Refusing to bind worker to non-loopback host {host!r}; pass --allow-non-loopback to override.",
            file=sys.stderr,
        )
        return 2

    settings = load_settings()
    if not settings.worker_token:
        print("Refusing to start worker: STUDIO_WORKER_TOKEN must be set.", file=sys.stderr)
        return 2

    if args.watch_stdin:
        _start_parent_watchdog()

    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, args.port))
    sock.listen(128)
    bound_port = sock.getsockname()[1]

    if args.port_file:
        _write_port_file(Path(args.port_file), bound_port)

    config = uvicorn.Config(
        app=create_app(settings=settings),
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config=config)
    server.run(sockets=[sock])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
