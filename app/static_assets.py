from __future__ import annotations

import hashlib
from pathlib import Path

_APP_BASE = Path(__file__).resolve().parent

_STATIC_VERSION_REL_PATHS = (
    "static/inbox-v2/inbox-v2.js",
    "static/inbox-v2/inbox-v2.css",
    "static/app.js",
    "static/app.css",
)


def compute_static_asset_version(base_dir: Path | None = None) -> str:
    root = base_dir if base_dir is not None else _APP_BASE
    digest = hashlib.sha256()
    found_any = False
    for rel in _STATIC_VERSION_REL_PATHS:
        asset_path = root / rel
        try:
            st = asset_path.stat()
        except OSError:
            continue
        found_any = True
        digest.update(f"{rel}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
    if not found_any:
        return "v7"
    return digest.hexdigest()[:10]
