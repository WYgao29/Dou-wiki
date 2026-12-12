"""Build metadata shared by Hatch and the installed package. Standard library only."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

MANIFEST = "_build.json"


def _revision(root: Path) -> tuple[str | None, bool | None]:
    if not (root / ".git").exists():
        return None, None

    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", "--no-optional-locks", *arguments],
            cwd=root, env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=5,
        ).stdout.decode("ascii", errors="replace").strip()

    try:
        return git("rev-parse", "HEAD"), bool(git("status", "--porcelain", "--untracked-files=all"))
    except (OSError, subprocess.SubprocessError):
        return None, None


def package_manifest(package: Path) -> dict[str, Any]:
    """Fingerprint package contents, independent of path, timestamps and bytecode."""
    files = {}
    for path in sorted(package.rglob("*")):
        relative = path.relative_to(package)
        if (
            "__pycache__" in relative.parts or path.suffix in {".pyc", ".pyo"}
            or path.name == ".DS_Store" or str(relative) == MANIFEST or not path.is_file()
        ):
            continue
        files[relative.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
    manifest = package / MANIFEST
    if manifest.is_file():
        # A wheel built from an sdist has no Git repository of its own.
        recorded = json.loads(manifest.read_bytes())
        commit, dirty = recorded["commit"], recorded["dirty"]
        if recorded["package_sha256"] != digest:
            dirty = True
    else:
        commit, dirty = _revision(package.parent.parent)
    revision = (commit or "source")[:12]
    build_id = f"{revision}{'-dirty' if dirty else ''}.{digest[:12]}"
    return {
        "build_id": build_id, "commit": commit, "dirty": dirty,
        "package_sha256": digest, "files": files,
    }
