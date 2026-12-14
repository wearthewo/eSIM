"""Static files with versioned URLs, so CSS and JS changes reach browsers at once.

Templates link assets with ``static_url("app.css")``, which gives
``/static/app.css?v=<hash>``: the first 12 hex digits of the file's SHA-256. When the
file changes, so does its URL, and the browser fetches the new one.

``VersionedStaticFiles`` serves ``/static`` and sets ``Cache-Control``:

- a URL whose ``?v=`` is the file's current hash: ``public, max-age=31536000, immutable``
  (its content can never change);
- any other URL (no ``?v=``, or an old hash from a page loaded before a deploy):
  ``no-cache``, so the browser asks again every time and gets a cheap 304 if nothing
  changed. Without it browsers cache by heuristic and could pair new HTML with an old
  app.css.

The hash is recomputed when the file's modification time or size changes, so a CSS
edit under ``uvicorn --reload`` shows without a restart. Nothing is written to disk.
"""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from urllib.parse import parse_qs

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

STATIC_DIR: Path = Path(__file__).parent / "static"
VERSION_PARAM = "v"
VERSION_CHARS = 12
CACHE_IMMUTABLE = "public, max-age=31536000, immutable"
CACHE_REVALIDATE = "no-cache"

_lock = threading.Lock()
_versions: dict[Path, tuple[int, int, str]] = {}  # path -> (mtime_ns, size, version)


def _version_of(path: Path) -> str:
    stat = path.stat()
    with _lock:
        cached = _versions.get(path)
        if cached is not None and cached[:2] == (stat.st_mtime_ns, stat.st_size):
            return cached[2]
    version = hashlib.sha256(path.read_bytes()).hexdigest()[:VERSION_CHARS]
    with _lock:
        _versions[path] = (stat.st_mtime_ns, stat.st_size, version)
    return version


def asset_version(name: str) -> str:
    """The version of ``STATIC_DIR / name``: the start of its SHA-256 (hex)."""
    return _version_of(STATIC_DIR / name)


def static_url(name: str) -> str:
    """``/static/<name>?v=<version>``. Raises if the file does not exist."""
    return f"/static/{name}?{VERSION_PARAM}={asset_version(name)}"


class VersionedStaticFiles(StaticFiles):
    """``StaticFiles`` that sets ``Cache-Control`` from the ``?v=`` parameter."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            response.headers["Cache-Control"] = (
                CACHE_IMMUTABLE if self._is_current(path, scope) else CACHE_REVALIDATE
            )
        return response

    def _is_current(self, path: str, scope: Scope) -> bool:
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        wanted = query.get(VERSION_PARAM)
        if not wanted or len(wanted) != 1:
            return False
        # Only reached after StaticFiles found the file inside its directory.
        full_path, stat = self.lookup_path(path)
        if stat is None:
            return False
        return wanted[0] == _version_of(Path(full_path))
