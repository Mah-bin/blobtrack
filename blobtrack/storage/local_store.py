"""Chunk store under ``.blobtrack/objects/``.

Chunks are stored zstd-compressed at ``objects/<first 2 hex>/<hash>``, named
by the SHA-256 of their uncompressed bytes. Older repositories kept chunks
directly in ``objects/``; reads fall back to that location and
migrate_layout() moves them over.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from blobtrack.core.integrity import ChunkIntegrityError


class LocalStore:
    """Reads and writes compressed chunks on disk."""

    def __init__(self, objects_dir: str | Path):
        self.objects_dir = Path(objects_dir)
        self.tmp_dir = self.objects_dir / ".tmp"
        self.init_store()

    def init_store(self) -> None:
        """Create ``objects/`` and ``objects/.tmp/`` if missing."""
        self.objects_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def get_chunk_path(self, chunk_hash: str) -> Path:
        """Path a chunk is written to."""
        return self.objects_dir / chunk_hash[:2] / chunk_hash

    def get_legacy_chunk_path(self, chunk_hash: str) -> Path:
        """Path used by older repositories."""
        return self.objects_dir / chunk_hash

    def resolve_chunk_path(self, chunk_hash: str) -> Path | None:
        """Return where a chunk is stored (new layout first, then old), or None."""
        canonical = self.get_chunk_path(chunk_hash)
        if canonical.is_file():
            return canonical
        legacy = self.get_legacy_chunk_path(chunk_hash)
        if legacy.is_file():
            return legacy
        return None

    def has_chunk(self, chunk_hash: str) -> bool:
        """Return True if the chunk is stored."""
        return self.resolve_chunk_path(chunk_hash) is not None

    def store_chunk(self, chunk_hash: str, data: bytes) -> bool:
        """Write a chunk unless it's already stored. Returns True if written.

        The data goes to a temp file, is fsynced, then renamed into place, so a
        crash never leaves a partial chunk under a real name.
        """
        if self.has_chunk(chunk_hash):
            return False

        chunk_path = self.get_chunk_path(chunk_hash)
        chunk_path.parent.mkdir(parents=True, exist_ok=True)

        temp_file = tempfile.NamedTemporaryFile(
            dir=self.tmp_dir, delete=False, prefix="chunk_", suffix=".tmp"
        )
        try:
            temp_file.write(data)
            temp_file.flush()
            os.fsync(temp_file.fileno())
            temp_file.close()

            shutil.move(temp_file.name, chunk_path)
            return True
        except Exception:
            if os.path.exists(temp_file.name):
                try:
                    os.remove(temp_file.name)
                except OSError:
                    pass
            raise

    def retrieve_chunk(self, chunk_hash: str, verify: bool = False) -> bytes:
        """Return a chunk's stored (compressed) bytes.

        With ``verify=True`` the chunk is decompressed and checked against its
        hash first, raising ChunkIntegrityError on a mismatch. That costs a
        full decompression, so it's off by default. Raises FileNotFoundError if
        the chunk isn't stored.
        """
        chunk_path = self.resolve_chunk_path(chunk_hash)
        if chunk_path is None:
            raise FileNotFoundError(
                f"Chunk '{chunk_hash}' not found in local store at "
                f"{self.get_chunk_path(chunk_hash)}"
            )

        data = chunk_path.read_bytes()

        if verify:
            from blobtrack.core.integrity import verify_chunk_payload

            verify_chunk_payload(data, chunk_hash)

        return data

    def verify_chunk(self, chunk_hash: str) -> bool:
        """Return True if the chunk exists and matches its hash."""
        try:
            self.retrieve_chunk(chunk_hash, verify=True)
            return True
        except (FileNotFoundError, ChunkIntegrityError):
            return False

    def delete_chunk(self, chunk_hash: str) -> bool:
        """Delete a chunk. Returns True if something was removed."""
        chunk_path = self.resolve_chunk_path(chunk_hash)
        if chunk_path is None:
            return False
        try:
            chunk_path.unlink()
            return True
        except OSError:
            return False

    def list_chunks(self) -> list[str]:
        """Return every stored chunk hash, in both layouts."""
        if not self.objects_dir.is_dir():
            return []

        hashes: list[str] = []

        for entry in self.objects_dir.iterdir():
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                if len(entry.name) == 2:
                    hashes.extend(child.name for child in entry.iterdir() if child.is_file())
            elif entry.is_file():
                # Old flat layout.
                hashes.append(entry.name)

        return hashes

    def get_chunk_size(self, chunk_hash: str) -> int:
        """Return a chunk's size on disk."""
        chunk_path = self.resolve_chunk_path(chunk_hash)
        if chunk_path is None:
            raise FileNotFoundError(f"Chunk '{chunk_hash}' not found.")
        return chunk_path.stat().st_size

    def garbage_collect(self, active_hashes: set[str]) -> tuple[int, int]:
        """Delete chunks not in ``active_hashes``. Returns ``(deleted, bytes_freed)``."""
        deleted_count = 0
        freed_bytes = 0

        for chunk_hash in self.list_chunks():
            if chunk_hash in active_hashes:
                continue
            chunk_path = self.resolve_chunk_path(chunk_hash)
            if chunk_path is None:
                continue
            try:
                size = chunk_path.stat().st_size
                chunk_path.unlink()
                deleted_count += 1
                freed_bytes += size
            except OSError:
                continue

        return deleted_count, freed_bytes

    def migrate_layout(self) -> tuple[int, int]:
        """Move old flat-layout chunks into subfolders. Returns ``(moved, bytes)``.

        Uses os.replace, so it's safe to interrupt and re-run.
        """
        if not self.objects_dir.is_dir():
            return (0, 0)

        migrated = 0
        moved_bytes = 0

        for entry in list(self.objects_dir.iterdir()):
            if not entry.is_file() or entry.name.startswith("."):
                continue

            chunk_hash = entry.name
            canonical = self.get_chunk_path(chunk_hash)
            if canonical.is_file():
                # Already in the new layout; drop the old copy.
                try:
                    size = entry.stat().st_size
                    entry.unlink()
                    migrated += 1
                    moved_bytes += size
                except OSError:
                    pass
                continue

            try:
                size = entry.stat().st_size
                canonical.parent.mkdir(parents=True, exist_ok=True)
                os.replace(entry, canonical)
                migrated += 1
                moved_bytes += size
            except OSError:
                continue

        return (migrated, moved_bytes)
