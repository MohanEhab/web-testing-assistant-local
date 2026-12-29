"""`python -m wta` starts the app on http://127.0.0.1:8000.

It listens on 127.0.0.1 only, never on 0.0.0.0, so nobody else on the network can reach it, and it
runs without auto-reload. `--port` picks another port when 8000 is taken.
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from typing import Optional

from wta import config


def _port(text: str) -> int:
    """A port number between 1 and 65535."""
    try:
        port = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port number: {text}") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"a port must be between 1 and 65535, not {port}")
    return port


def main(argv: Optional[list[str]] = None) -> None:
    """Read the command line and run the server until Ctrl+C."""
    parser = argparse.ArgumentParser(prog="python -m wta", description="Start the Web Testing Assistant.")
    parser.add_argument("--port", type=_port, default=config.PORT, help=f"port to listen on (default {config.PORT})")
    parser.add_argument("--demo", action="store_true", help="start the practice shop and use the offline model")
    parser.add_argument("--demo-port", type=int, default=8765, help="practice shop port (0 picks a free port)")
    options = parser.parse_args(argv)
    if not 0 <= options.demo_port <= 65535:
        parser.error("--demo-port must be between 0 and 65535")

    import uvicorn

    from wta.app import create_app
    from wta.demo_workspace import practice_shop

    with practice_shop(options.demo_port) if options.demo else nullcontext(None) as target:
        app = create_app()
        app.state.demo_target = target
        print(f"Web Testing Assistant: open http://{config.HOST}:{options.port}/ (Ctrl+C stops it)", flush=True)
        uvicorn.run(app, host=config.HOST, port=options.port, reload=False)


if __name__ == "__main__":
    main()
