"""Serve the Paper Lantern Books demo site on the local machine only.

Usage:
    python scripts/serve_demo.py [--version v1|v2] [--port 8765]

The server binds to 127.0.0.1 (never 0.0.0.0), serves only the chosen version folder under
demo_site/, prints the URL, and stops cleanly on Ctrl+C. It uses the standard library only.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import signal
import socket
import sys
from pathlib import Path

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
VERSIONS = ("v1", "v2", "v3")
DEMO_ROOT = Path(__file__).resolve().parent.parent / "demo_site"


class DemoRequestHandler(http.server.SimpleHTTPRequestHandler):
    """SimpleHTTPRequestHandler with fixed content types and no browser caching.

    Fixed types avoid surprises from the Windows registry's MIME table. "no-store" makes sure a
    browser that inspected v1 sees v2 straight away when the server is restarted on the same port.
    """

    extensions_map = {
        ".html": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".svg": "image/svg+xml",
        ".md": "text/plain; charset=utf-8",
        "": "application/octet-stream",
    }

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


class LocalShopServer(http.server.ThreadingHTTPServer):
    # Windows address reuse can let two independent shops answer on the same URL.
    allow_reuse_address = sys.platform != "win32"

    def server_bind(self):
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def make_server(directory: Path, port: int) -> http.server.ThreadingHTTPServer:
    """A server for one version folder on 127.0.0.1. Port 0 picks a free port (used by the tests)."""
    handler = functools.partial(DemoRequestHandler, directory=str(directory.resolve()))
    return LocalShopServer((HOST, port), handler)


def _raise_keyboard_interrupt(signum, frame):  # noqa: ARG001 - signal handler signature
    raise KeyboardInterrupt


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Serve the Paper Lantern Books demo site on http://127.0.0.1 only."
    )
    parser.add_argument(
        "--version",
        choices=VERSIONS,
        default="v1",
        help="which version of the site to serve (default: v1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"port to listen on (default: {DEFAULT_PORT}; 0 picks a free port)",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    directory = DEMO_ROOT / args.version
    if not (directory / "index.html").is_file():
        print(f"error: {directory} does not contain index.html", file=sys.stderr)
        return 1

    # Ctrl+C raises KeyboardInterrupt by default. Treat SIGTERM and, on Windows, Ctrl+Break the
    # same way so every stop request takes the clean shutdown path below.
    signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _raise_keyboard_interrupt)

    try:
        server = make_server(directory, args.port)
    except OSError as error:
        print(f"error: cannot listen on {HOST}:{args.port}: {error}", file=sys.stderr)
        return 1

    with server:
        port = server.server_address[1]
        print(
            f"Serving Paper Lantern Books {args.version} at http://{HOST}:{port}/ "
            "(press Ctrl+C to stop)",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
    print("Server stopped.", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
