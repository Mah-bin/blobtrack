# Core engine (`blobtrack/core/`)

This package does the data work: cutting files into chunks, hashing,
compression, Merkle trees, diffs and integrity checks. It doesn't know about
the database, the object store or the command line. Those live in `storage/`
and `cli/` and call into this package.

How the pieces fit when a file is added:

```
file ──> chunker ──> hasher ──> packer ──> (storage)
         split       SHA-256    zstd
                         │
                         └──> merkle_tree ──> differ
                              one root hash    what changed
```

| Module | Job |
|---|---|
| [`chunker.py`](#chunkerpy) | Split a file into content-defined chunks |
| [`hasher.py`](#hasherpy) | SHA-256, and hashing + compressing chunks in parallel |
| [`packer.py`](#packerpy) | zstd compress / decompress |
| [`merkle_tree.py`](#merkle_treepy) | Build and serialize Merkle trees |
| [`differ.py`](#differpy) | Compare two trees, or two commits file by file |
| [`integrity.py`](#integritypy) | Verify stored chunks |

---

## chunker.py

### Why content-defined chunking

The simple approach is to cut a file every N bytes. That falls apart as soon as
someone inserts data: add one byte at the start and every cut point moves by
one, every chunk's contents change, and nothing deduplicates.

Content-defined chunking (CDC) instead runs a rolling hash over the bytes and
cuts wherever the hash matches a pattern. The cut points depend on the content
around them, so after an insertion the cuts further along fall in the same
places relative to the data, and those chunks keep their hashes. blobtrack uses
the FastCDC algorithm via the `fastcdc` package.

### Settings

```python
MIN_CHUNK_SIZE = 512 * 1024         # 512 KB
AVG_CHUNK_SIZE = 2 * 1024 * 1024    # 2 MB target
MAX_CHUNK_SIZE = 8 * 1024 * 1024    # 8 MB
CHUNKER_ID     = "gear-cdc-v1"
```

These values decide every chunk boundary, and so every chunk hash. Changing
them would make existing repositories unreadable. `storage/index_db.py`
records them in each repository when it's created and refuses to open one
whose values don't match. Only change them together with `CHUNKER_ID`, and
treat it as a format change.

### Backends

The rolling hash is sequential (each step depends on the previous one), so it
can't be vectorized or spread across threads. The only way to make it fast is
to run it as compiled code. Three backends are tried, in this order:

| Backend | Used when | Notes |
|---|---|---|
| `numba` | the `[speed]` extra is installed | Our own JIT-compiled copy of FastCDC's loop. Fastest. |
| `cython` | fastcdc's compiled module is importable | fastcdc doesn't currently publish compiled wheels, so in practice this is rare |
| `python` | always | fastcdc's pure-Python code. Correct, but very slow on large files |

`CDC_BACKEND` holds the chosen name and `backend_description()` gives a
readable version for `blob --version`. Set `BLOBTRACK_DISABLE_NUMBA=1` to skip
numba, which CI does so the fallback path stays tested.

The numba backend reads the file in 64 MB windows to keep memory bounded. Its
boundaries are compared against fastcdc's reference implementation in
`tests/test_chunker.py`; the largest file in those tests is 12 MB.

On import, fastcdc prints a "running in pure python mode" notice. The module
swallows that, and the CLI prints its own warning once when chunking will be
slow.

### API

```python
@dataclass
class ChunkData:
    index: int      # position in the file, from 0
    offset: int     # byte offset where the chunk starts
    length: int
    data: bytes     # raw, uncompressed bytes
```

**`chunk_file_streaming(filepath)`** yields `ChunkData` in file order. It keeps
one file handle open and holds one chunk in memory at a time. Raises
`FileNotFoundError` for a missing file and `ValueError` for an empty one.

Files no bigger than `MIN_CHUNK_SIZE` are returned as a single chunk without
running the rolling hash at all. That's the same result the algorithm would
give anyway (it can't cut before the minimum), just without the cost.

**`chunk_offsets(filepath, ...)`** returns just the `(offset, length)` pairs.

### Boundary cache

Chunking the same bytes always gives the same boundaries, so `commit` doesn't
re-chunk files it has seen before. It hashes the whole file (fast, since
`hashlib` runs in C), looks the hash up in the `chunk_cache` table, and only
chunks on a miss. `blob add` fills the cache as it chunks a file, so the
commit right after it doesn't chunk the same file a second time. The lookup
lives in `cli/commands.py` (`_resolve_file_chunks`), with the table in
`storage/index_db.py`.

---

## hasher.py

**`hash_bytes(data)`** returns the SHA-256 hex digest (64 lowercase
characters). SHA-256 is used for chunk names, Merkle nodes and commit hashes.

**`hash_file_streaming(filepath)`** hashes a whole file, reading 64 MB at a
time.

**`process_chunks(chunk_stream, batch_size=16, max_workers=8)`**
takes the chunks from `chunk_file_streaming` and hashes and compresses them in
a thread pool. It works in batches of 16, so only that many chunks are in
memory at once, and yields results in the original order as `ProcessedChunk`:

```python
@dataclass
class ProcessedChunk:
    index: int
    offset: int
    length: int
    hash: str               # SHA-256 of the uncompressed bytes
    compressed_data: bytes  # zstd-compressed chunk
```

Threads help with zstd and SHA-256 because both release the GIL while they
work.

---

## packer.py

```python
compress(data, level=3) -> bytes
decompress(data) -> bytes
```

Thin wrappers around `zstandard`. Level 3 is a good balance: higher levels
are much slower for little gain, and compression is a small share of the total
time anyway.

---

## merkle_tree.py

A Merkle tree turns an ordered list of hashes into one root hash. Two lists
with the same root are identical. blobtrack builds one per commit, over the
chunk hashes of every tracked file (files sorted by path), so the root
identifies the whole repository state.

```python
class MerkleNode:
    hash: str              # leaf: the chunk hash; internal: SHA-256(left.hash + right.hash)
    left: MerkleNode | None
    right: MerkleNode | None
    is_leaf: bool
```

**`build_tree(chunk_hashes)`** builds the tree bottom-up and returns the root,
or `None` for an empty list. A single chunk is its own root. When a level has
an odd number of nodes, the last one is carried up to the next level as is.
(Pairing it with a copy of itself would make that chunk show up twice when the
leaves are read back.)

**`serialize_tree(root)`** / **`deserialize_tree(json_str)`** convert to and
from JSON for the `commits.tree_data` column. The JSON is a few hundred bytes
per chunk, which adds up for large repositories. That's why history listings
load commits without it (`include_tree=False`).

**`collect_leaf_hashes(root)`** returns the chunk hashes left to right.

---

## differ.py

### Chunk-level deltas

These two functions take two trees and return
`{"added": [...], "removed": [...], "unchanged": [...]}` lists of chunk
hashes.

**`compute_delta_by_set(old, new)`** compares the two sets of leaf hashes. It
doesn't care where a chunk sits, which is what you want with CDC: an insertion
moves later chunks to different positions without changing them. This is the
one `commit`, `push` and `pull` use. Output lists are sorted.

**`compute_delta(old, new)`** walks both trees position by position and skips
any subtree whose hash matches. That works when the trees have the same shape,
but one inserted chunk shifts everything after it. With one chunk inserted at
the front of a 2,001-chunk file, it reports `+2001 -2001` where the set
version reports `+1 -0`. It's kept for comparison and tests and isn't used by
any command.

### File-level changes

**`diff_snapshots(old, new)`** powers `blob diff`. A snapshot maps each file
path to its ordered list of `(chunk_hash, length)` pairs, which
`cli/commands.py` builds from a commit's chunk refs (`_commit_snapshot`). It
returns a `SnapshotDiff`:

```python
@dataclass
class FileChange:
    kind: str          # "added", "removed", "modified" or "renamed"
    path: str
    old_size: int
    new_size: int
    chunks_total: int  # chunks in the new version
    chunks_new: int    # of those, how many the old snapshot has nowhere
    bytes_new: int
    old_path: str | None   # set for renames

@dataclass
class SnapshotDiff:
    changes: list[FileChange]   # sorted by path
    new_bytes: int              # unique chunks in new that old lacks
    total_bytes: int            # all unique chunks in new
    reused_fraction: float      # property: 1 - new_bytes / total_bytes
```

A chunk is "new" only if the old snapshot doesn't have it in any file, so data
that moved between files counts as reused. Renames are exact: same chunks in
the same order. It's a pure function with no database access, so it's tested
directly in `tests/test_diff.py`.

---

## integrity.py

Chunks are named by the hash of their uncompressed bytes but stored
compressed, so checking one means decompressing it and hashing the result.

**`verify_chunk_payload(compressed_data, expected_hash)`** does exactly that
and raises `ChunkIntegrityError` if decompression fails or the hash doesn't
match.

**`verify_stored_chunk(store, chunk_hash)`** reads the chunk from a
`LocalStore` and verifies it.

**`scan_chunks(store, chunk_hashes)`** verifies many chunks and returns
`(missing, corrupt)` lists instead of stopping at the first problem. `blob
fsck` is built on it.
