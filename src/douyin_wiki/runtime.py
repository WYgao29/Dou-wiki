from __future__ import annotations

import hashlib
from pathlib import Path

from . import __version__
from .build_info import package_manifest
from .webapp.version import WEB_VERSION


def source_signature(package_root: Path | None = None) -> str:
    """Return a stable fingerprint of the currently installed Python sources."""
    root = (package_root or Path(__file__).resolve().parent).resolve()
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(root)
        digest.update(relative.as_posix().encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


LOADED_SOURCE_SIGNATURE = source_signature()


def _loaded_build() -> dict:
    info = package_manifest(Path(__file__).resolve().parent)
    info.pop("files")
    return {**info, "package_version": __version__, "web_version": WEB_VERSION}


# Long-lived processes must report the build they loaded, even after an upgrade.
LOADED_BUILD = _loaded_build()
