"""Trusted execution source inherited by asynchronous child operations."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache

_resolution = ContextVar('ati_execution_resolution', default=None)


def current_execution_resolution():
    return _resolution.get()


@contextmanager
def execution_resolution_context(resolution):
    token = _resolution.set(resolution)
    try:
        yield
    finally:
        _resolution.reset(token)


def sdk_code_digest():
    """Portable source identity; paths and Python source bytes only."""
    from functools import lru_cache
    return _sdk_code_digest()


@lru_cache(maxsize=1)
def _sdk_code_digest():
    import hashlib
    import json
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    manifest = [(str(p.relative_to(root)), hashlib.sha256(p.read_bytes()).hexdigest())
                for p in sorted(root.rglob('*.py'))]
    return hashlib.sha256(json.dumps(manifest, separators=(',', ':')).encode()).hexdigest()
