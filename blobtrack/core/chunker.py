"""Content-defined chunking (FastCDC).

Chunk boundaries come from a rolling hash over the data, so inserting bytes
only changes the chunks around the insertion. The size limits below decide
every chunk hash in a repository; they're recorded in ``repo_meta`` and
checked when a repository is opened.

The rolling hash runs on the fastest available backend: numba (the ``speed``
extra), fastcdc's compiled module, or fastcdc's pure-Python code.
``CDC_BACKEND`` names the active one.
"""

import contextlib
import io
import math
import os
from collections.abc import Iterator
from dataclasses import dataclass

# fastcdc prints a "pure python mode" notice on import. Hide it; the CLI
# reports the backend itself.
with contextlib.redirect_stdout(io.StringIO()):
    from fastcdc import fastcdc

MIN_CHUNK_SIZE = 512 * 1024
AVG_CHUNK_SIZE = 2 * 1024 * 1024
MAX_CHUNK_SIZE = 8 * 1024 * 1024

# Changing this (or the sizes above) is a format change: old repositories
# will refuse to open.
CHUNKER_ID = "gear-cdc-v1"


@dataclass
class ChunkData:
    """One chunk: where it lives in the file plus its raw bytes."""

    index: int
    offset: int
    length: int
    data: bytes

    def __repr__(self) -> str:
        return (
            f"ChunkData(index={self.index}, offset={self.offset}, "
            f"length={self.length})"
        )


_NUMBA_OFFSET_FUNC = None
_NUMBA_CACHE: dict = {}


def _detect_cython_backend() -> bool:
    """True if fastcdc's compiled accelerator is the one bound as ``fastcdc``."""
    try:
        from fastcdc import fastcdc_cy  # noqa: F401

        return fastcdc.fastcdc is fastcdc_cy.fastcdc_cy
    except Exception:
        return False


def _try_numba():
    """Compile fastcdc's ``cdc_offset`` loop with numba, or return None.

    Any import or compile failure returns None so we fall back quietly.
    """
    global _NUMBA_OFFSET_FUNC
    if _NUMBA_OFFSET_FUNC is not None:
        return _NUMBA_OFFSET_FUNC

    try:
        import numpy as np
        from numba import njit

        gear = np.empty(256, dtype=np.uint64)
        gear[:] = np.fromiter(
            __import__("fastcdc.fastcdc_py", fromlist=["GEAR"]).GEAR,
            dtype=np.uint64,
            count=256,
        )

        @njit(cache=True)
        def _offset(data, mi, ma, cs, mask_s, mask_l):
            pattern = np.uint64(0)
            size = data.shape[0]
            i = min(mi, size)
            barrier = min(cs, size)
            while i < barrier:
                pattern = (pattern >> np.uint64(1)) + gear[data[i]]
                if not (pattern & mask_s):
                    return i + 1
                i += 1
            barrier = min(ma, size)
            while i < barrier:
                pattern = (pattern >> np.uint64(1)) + gear[data[i]]
                if not (pattern & mask_l):
                    return i + 1
                i += 1
            return i

        # Warm up the JIT; numba caches the result on disk.
        _offset(np.zeros(4096, dtype=np.uint8), 512, 2048, 1024, 0, 0)

        _NUMBA_OFFSET_FUNC = _offset
        return _offset
    except Exception:
        return None


def _select_backend() -> tuple:
    """Return ``(name, offset_func)`` for the fastest available backend."""
    if os.environ.get("BLOBTRACK_DISABLE_NUMBA"):
        pass
    else:
        numba_offset = _try_numba()
        if numba_offset is not None:
            return "numba", numba_offset

    if _detect_cython_backend():
        return "cython", None  # use fastcdc's own generator directly

    return "python", None


CDC_BACKEND, _NUMBA_OFFSET_FUNC = _select_backend()
CDC_IS_NATIVE = CDC_BACKEND == "cython"


def backend_description() -> str:
    """Backend name for ``blob --version`` and the slow-backend warning."""
    if CDC_BACKEND == "numba":
        return "numba (JIT compiled)"
    if CDC_BACKEND == "cython":
        return "fastcdc (compiled accelerator)"
    return "pure Python (slow - install the 'speed' extra for a large speedup)"


def _ceil_div(x: int, y: int) -> int:
    return (x + y - 1) // y


def _center_size(average: int, minimum: int, source_size: int) -> int:
    """FastCDC's normalized-chunking center point."""
    offset = minimum + _ceil_div(minimum, 2)
    if offset > average:
        offset = average
    size = average - offset
    if size > source_size:
        return source_size
    return size


def _iter_cdc_chunks(
    filepath: str,
    min_size: int,
    avg_size: int,
    max_size: int,
) -> Iterator:
    """Yield (offset, length) pairs for a file using the active backend."""
    if _NUMBA_OFFSET_FUNC is None:
        for chunk in fastcdc(
            filepath, min_size=min_size, avg_size=avg_size, max_size=max_size
        ):
            yield chunk.offset, chunk.length
        return

    import numpy as np

    with open(filepath, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        total = handle.tell()

    cs = _center_size(avg_size, min_size, max_size)
    bits = round(math.log2(avg_size))
    mask_s = 2 ** (bits + 1) - 1
    mask_l = 2 ** (bits - 1) - 1

    # Read in windows to keep memory bounded.
    WINDOW = 64 * 1024 * 1024
    position = 0

    with open(filepath, "rb") as handle:
        while position < total:
            read_size = min(WINDOW, total - position)
            buffer = np.frombuffer(handle.read(read_size), dtype=np.uint8)
            if buffer.size == 0:
                break

            local = 0
            size = buffer.shape[0]
            while local < size:
                stop = min(local + max_size, size)
                cut = _NUMBA_OFFSET_FUNC(
                    buffer[local:stop], min_size, max_size, cs, mask_s, mask_l
                )
                if cut <= 0:
                    cut = stop - local
                yield position + local, cut
                local += cut

            position += size


def chunk_offsets(
    filepath: str,
    min_size: int = MIN_CHUNK_SIZE,
    avg_size: int = AVG_CHUNK_SIZE,
    max_size: int = MAX_CHUNK_SIZE,
) -> list:
    """Return chunk boundaries as a list of ``(offset, length)``."""
    return list(_iter_cdc_chunks(filepath, min_size, avg_size, max_size))


def chunk_file_streaming(filepath: str) -> Iterator[ChunkData]:
    """Yield a ChunkData for each chunk of ``filepath``, in order.

    Only one chunk is held in memory at a time. Files no larger than
    MIN_CHUNK_SIZE are a single chunk, which is what CDC would produce anyway,
    so the rolling hash is skipped for them.

    Raises FileNotFoundError for a missing file and ValueError for an empty one.
    """
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"File not found: {filepath}")

    file_size = os.path.getsize(filepath)
    if file_size == 0:
        raise ValueError(f"File is empty: {filepath}")

    if file_size <= MIN_CHUNK_SIZE:
        with open(filepath, "rb") as handle:
            yield ChunkData(index=0, offset=0, length=file_size, data=handle.read())
        return

    with open(filepath, "rb") as handle:
        for index, (offset, length) in enumerate(
            _iter_cdc_chunks(filepath, MIN_CHUNK_SIZE, AVG_CHUNK_SIZE, MAX_CHUNK_SIZE)
        ):
            handle.seek(offset)
            yield ChunkData(
                index=index,
                offset=offset,
                length=length,
                data=handle.read(length),
            )


def read_chunk_at(filepath: str, offset: int, length: int) -> bytes:
    """Read ``length`` bytes starting at ``offset``."""
    with open(filepath, "rb") as handle:
        handle.seek(offset)
        return handle.read(length)


def get_file_info(filepath: str) -> dict:
    """Return name, absolute path and size of a file."""
    file_size = os.path.getsize(filepath)
    return {
        "filename": os.path.basename(filepath),
        "filepath": os.path.abspath(filepath),
        "size_bytes": file_size,
        "size_human": _human_readable_size(file_size),
    }


def _human_readable_size(size_bytes: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size_bytes < 1024.0:
            return f"{size_bytes:.2f} {unit}"
        size_bytes /= 1024.0
    return f"{size_bytes:.2f} PB"



