"""Verify stored chunks.

Chunks are named by the SHA-256 of their uncompressed bytes but stored
compressed, so checking one means decompressing it and hashing the result.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from blobtrack.core.packer import decompress


class ChunkIntegrityError(Exception):
    """Raised when stored bytes do not decompress to the expected content."""


def verify_chunk_payload(compressed_data: bytes, expected_hash: str) -> None:
    """Raise ChunkIntegrityError unless the data decompresses to ``expected_hash``."""
    try:
        raw = decompress(compressed_data)
    except Exception as exc:
        raise ChunkIntegrityError(
            f"chunk {expected_hash[:12]} could not be decompressed: {exc}"
        ) from exc

    actual = hashlib.sha256(raw).hexdigest()
    if actual != expected_hash:
        raise ChunkIntegrityError(
            f"chunk {expected_hash[:12]} failed integrity check: content hashes to {actual}"
        )


def verify_stored_chunk(store, chunk_hash: str) -> None:
    """Read a chunk from ``store`` and verify it."""
    data = store.retrieve_chunk(chunk_hash, verify=False)
    verify_chunk_payload(data, chunk_hash)


def scan_chunks(store, chunk_hashes: Iterable[str]) -> tuple[list, list]:
    """Verify every chunk and return ``(missing, corrupt)`` hash lists."""
    missing: list = []
    corrupt: list = []

    for chunk_hash in chunk_hashes:
        try:
            verify_stored_chunk(store, chunk_hash)
        except FileNotFoundError:
            missing.append(chunk_hash)
        except ChunkIntegrityError:
            corrupt.append(chunk_hash)
        except Exception:
            corrupt.append(chunk_hash)

    return missing, corrupt
