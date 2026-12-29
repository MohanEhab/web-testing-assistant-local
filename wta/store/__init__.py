"""Storage of inspections and everything the tester does with them.

Use `get_store()` to reach the database of the current data folder (see `wta/config.py`). The store
object also implements `protocols.CallHistory`, which is what the model layer receives.
"""

from __future__ import annotations

import threading
from pathlib import Path

from wta import config
from wta.store.db import Store, now_iso, utc_key

__all__ = ["Store", "get_store", "now_iso", "utc_key"]

_stores: dict[Path, Store] = {}
_stores_lock = threading.Lock()


def get_store() -> Store:
    """The store for the current data folder, with its tables created on first use.

    One Store object is kept per database file. Each operation opens its own connection
    unless it joins the current thread's repair transaction.
    """
    path = config.db_path()
    with _stores_lock:
        store = _stores.get(path)
        if store is None:
            store = Store(path)
            store.init_schema()
            _stores[path] = store
    return store
