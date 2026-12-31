"""Execution-local workflow paths for provider checkpoint sessions."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

SessionPath = tuple[tuple[str | int, ...], ...]
_session_path: ContextVar[SessionPath] = ContextVar("provider_session_path", default=())


def current_session_path() -> SessionPath:
    """Return the enclosing child and iteration identities for this task."""
    return _session_path.get()


@contextmanager
def session_path_segment(*segment: str | int) -> Iterator[None]:
    """Extend the session path for one nested execution."""
    token = _session_path.set((*_session_path.get(), segment))
    try:
        yield
    finally:
        _session_path.reset(token)
