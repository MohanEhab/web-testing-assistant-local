"""Keep one tester action bound to the recipient and model reviewed for it."""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from wta.protocols import InvalidInput

CHANGED = "The model recipient or model changed. Reload the page, review the destination, and try again."
_current: ContextVar[tuple[str, str] | None] = ContextVar("reviewed_model", default=None)


def check_recipient(provider: str, model: str) -> None:
    expected = _current.get()
    if expected is not None and expected != (provider, model):
        raise InvalidInput(CHANGED)


@contextmanager
def reviewed_recipient(provider: str, model: str) -> Iterator[None]:
    check_recipient(provider, model)
    token = _current.set((provider, model))
    try:
        yield
    finally:
        _current.reset(token)
