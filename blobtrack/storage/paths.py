"""Repository paths.

Tracked paths are stored relative to the repository root with forward
slashes, so one file can't be tracked under two names. Stored paths may come
from another repository via ``pull``, so they're validated before checkout
writes to them.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath


class UnsafePathError(ValueError):
    """Raised when a path resolves outside the repository root."""


def resolve_repo_root(start: Path | None = None) -> Path | None:
    """Return the nearest folder at or above ``start`` that has ``.blobtrack``, or None."""
    cur = Path(start or Path.cwd()).resolve()
    for candidate in [cur, *cur.parents]:
        if (candidate / ".blobtrack").is_dir():
            return candidate
    return None


def to_repo_relative(target: Path, repo_root: Path) -> str:
    """Return ``target`` relative to ``repo_root``, e.g. ``"assets/video.mp4"``.

    Raises UnsafePathError if ``target`` is outside the repository.
    """
    resolved = Path(target).resolve()
    root = Path(repo_root).resolve()

    try:
        relative = resolved.relative_to(root)
    except ValueError:
        raise UnsafePathError(
            f"{resolved} is outside the repository at {root}. "
            f"blobtrack only tracks files inside the repository root."
        ) from None

    return relative.as_posix()


def safe_join(repo_root: Path, stored_path: str) -> Path:
    """Turn a stored path back into an absolute path inside the repository.

    Raises UnsafePathError for absolute paths, drive letters, UNC paths and
    anything containing ``..``.
    """
    raw = str(stored_path)

    if os.path.isabs(raw) or raw.startswith(("/", "\\")) or ":" in raw.split("/")[0]:
        raise UnsafePathError(f"refusing to use absolute path from repository metadata: {raw!r}")

    pure = PurePosixPath(raw.replace("\\", "/"))
    if pure.is_absolute():
        raise UnsafePathError(f"refusing to use absolute path from repository metadata: {raw!r}")
    if any(part == ".." for part in pure.parts):
        raise UnsafePathError(f"refusing to use path that escapes the repository: {raw!r}")

    candidate = (Path(repo_root) / Path(*pure.parts)).resolve()
    root = Path(repo_root).resolve()

    # Double-check after resolving symlinks.
    try:
        candidate.relative_to(root)
    except ValueError:
        raise UnsafePathError(
            f"refusing to use path that escapes the repository: {raw!r}"
        ) from None

    return candidate


def resolve_input_path(raw: str) -> Path:
    """Resolve a command-line path against the current folder."""
    path = Path(raw)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve()


def is_within(path: Path, root: Path) -> bool:
    """Return True if ``path`` is inside ``root``."""
    try:
        Path(path).resolve().relative_to(Path(root).resolve())
        return True
    except ValueError:
        return False
