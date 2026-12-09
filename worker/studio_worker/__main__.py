"""CLI entrypoint for launching the managed Datagrunt Studio Python worker."""

from __future__ import annotations

import argparse
import os
import signal
import socket
import sys
import threading
from pathlib import Path

import uvicorn

from studio_worker.main import create_app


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
    tmp = path.with_suffix(".tmp")
    tmp.write_text(f"{port}\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the Datagrunt Studio Python worker.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8001, help="Bind port (0 for ephemeral)")
    parser.add_argument("--port-file", default="", help="Write bound port to this file atomically")
    parser.add_argument("--watch-stdin", action="store_true", help="Exit when stdin reaches EOF")
    args = parser.parse_args(argv)

    if args.watch_stdin:
        _start_parent_watchdog()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((args.host, args.port))
    sock.listen(128)
    bound_port = sock.getsockname()[1]

    if args.port_file:
        _write_port_file(Path(args.port_file), bound_port)

    config = uvicorn.Config(
        app=create_app(),
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config=config)
    server.run(sockets=[sock])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
