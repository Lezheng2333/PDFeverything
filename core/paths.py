"""Application data / cache directories for the v2.1.0 deep-read features.

Stdlib only — ``core`` must stay GUI-free, and this module is imported on the
GUI startup path indirectly, so nothing heavy is allowed here.

Layout::

    macOS : ~/Library/Application Support/PDFeverything/cache/
    Windows: %LOCALAPPDATA%\\PDFeverything\\cache\\
    Linux : $XDG_DATA_HOME/PDFeverything/cache/  (default ~/.local/share)

``PDFE_DATA_DIR`` overrides the base directory (tests and portable mode).
``PDFE_CACHE_MAX_MB`` overrides the 512 MB cache budget.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "PDFeverything"
DEFAULT_CACHE_MAX_MB = 512
MIN_CACHE_MAX_MB = 16


def _chmod_private(path: Path, mode: int) -> None:
    """Best-effort chmod — Windows ignores POSIX modes, and that is fine."""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def data_dir() -> Path:
    """Base data directory (created on first use, private to the user)."""
    override = os.environ.get("PDFE_DATA_DIR")
    if override:
        base = Path(override).expanduser()
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif os.name == "nt":
        root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        base = (Path(root) if root else Path.home() / "AppData" / "Local") / APP_NAME
    else:
        root = os.environ.get("XDG_DATA_HOME")
        base = (Path(root).expanduser() if root else Path.home() / ".local" / "share") / APP_NAME
    base.mkdir(parents=True, exist_ok=True)
    _chmod_private(base, 0o700)
    return base


def cache_dir() -> Path:
    """Cache root for the search index / extracted images / rendered pages."""
    path = data_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    _chmod_private(path, 0o700)
    return path


def cache_db_path() -> Path:
    return cache_dir() / "index.sqlite3"


def images_dir(doc_key: str) -> Path:
    """Per-document directory for images extracted by structured reads."""
    path = cache_dir() / "images" / str(doc_key)
    path.mkdir(parents=True, exist_ok=True)
    _chmod_private(path, 0o700)
    return path


def renders_dir() -> Path:
    """Default output directory for ``pdf_render_pages``."""
    path = cache_dir() / "renders"
    path.mkdir(parents=True, exist_ok=True)
    _chmod_private(path, 0o700)
    return path


def cache_max_bytes() -> int:
    """Cache budget in bytes (``PDFE_CACHE_MAX_MB``, default 512 MB)."""
    raw = os.environ.get("PDFE_CACHE_MAX_MB")
    try:
        mb = int(raw) if raw is not None else DEFAULT_CACHE_MAX_MB
    except (TypeError, ValueError):
        mb = DEFAULT_CACHE_MAX_MB
    return max(MIN_CACHE_MAX_MB, mb) * 1024 * 1024
