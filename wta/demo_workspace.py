"""Serve the bundled shop for one local offline practice session."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Thread

from scripts.serve_demo import DEMO_ROOT, HOST, make_server
from wta import config
from wta.llm.settings import OFFLINE_ENV


@contextmanager
def practice_shop(port: int) -> Iterator[str]:
    try:
        server = make_server(DEMO_ROOT, port)
    except OSError as exc:
        raise SystemExit(f"Could not start the practice shop on port {port}. Try --demo-port 0. {exc}") from exc
    directory = config.data_dir() / "offline-demo"
    settings = {
        OFFLINE_ENV: "1",
        config.DATA_DIR_ENV: str(directory),
        "WTA_MODEL_LOG": str(directory / "model-calls.jsonl"),
    }
    previous = {key: os.environ.get(key) for key in settings}
    with server:
        worker = Thread(target=server.serve_forever, name="practice-shop", daemon=True)
        worker.start()
        try:
            os.environ.update(settings)
            yield f"http://{HOST}:{server.server_port}/practice/confirmation.html"
        finally:
            server.shutdown()
            worker.join()
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
