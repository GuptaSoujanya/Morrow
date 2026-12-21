"""Context available to a native worker for the duration of one board pass."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True, slots=True)
class NativePass:
    day: date
    top_up: bool
    remaining: Callable[[], int]


_current: ContextVar[NativePass | None] = ContextVar("native_pass", default=None)


def current() -> NativePass | None:
    return _current.get()


@contextmanager
def scope(value: NativePass) -> Iterator[None]:
    token = _current.set(value)
    try:
        yield
    finally:
        _current.reset(token)
