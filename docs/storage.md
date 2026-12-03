# Storage (`blobtrack/storage/`)

This package handles everything on disk: where chunks go, the SQLite database,
path safety, and push/pull between repositories. It uses `core/` but knows
nothing about the command line.

| Module | Job |
|---|---|
| [`paths.py`](#pathspy) | Turn paths into repo-relative form and keep writes inside the repo |
| [`local_store.py`](#local_storepy) | The chunk store under `.blobtrack/objects/` |
| [`index_db.py`](#index_dbpy) | The SQLite database: files, commits, chunks, branches |
| [`remote_sync.py`](#remote_syncpy) | `push` and `pull` |

A repository on disk:

```
.blobtrack/
  objects/
    .tmp/           temporary files during writes
    ab/abcdef...    chunks, in folders named by the first two hash characters
  commits/          reserved, currently unused
  index.db          SQLite database (WAL mode)
```

---

## paths.py

Every path stored in the database goes through here, and so does every path
`checkout` writes to. Two rules:

1. **Paths are stored relative to the repository root, using forward
   slashes.** `a.bin`, `./a.bin` and `sub/../a.bin` all become `a.bin`, so one
   file can't end up tracked twice under different names.
2. **Nothing gets written outside the repository.** Commit data can arrive from
   another repository through `pull`, so a stored path is treated as untrusted
   when it's turned back into a real path.

**`resolve_repo_root(start=None)`** walks up from `start` (default: current
folder) and returns the first folder containing `.blobtrack`, or `None`.

**`to_repo_relative(target, repo_root)`** converts a file path to its stored
form, e.g. `repo/sub/a.bin` to `"sub/a.bin"`. Raises `UnsafePathError` if the
file is outside the repository.

**`safe_join(repo_root, stored_path)`** goes the other way, for `checkout`. It
rejects absolute paths, Windows drive letters, UNC paths and any `..`
component, then confirms the resolved result really is inside the repository.

**`resolve_input_path(raw)`** resolves a path typed on the command line,
relative to the current folder.

**`is_within(path, root)`** returns whether `path` is inside `root`.

---

## local_store.py

`LocalStore(objects_dir)` manages the chunk files. It creates `objects/` and
`objects/.tmp/` if they're missing.

Each chunk is stored zstd-compressed, named by the SHA-256 of its
**uncompressed** bytes, at `objects/<first two hash chars>/<hash>`. Naming by
the uncompressed content is what lets identical data deduplicate everywhere.
The two-character subfolders keep any one folder from holding tens of
thousands of files.

### Older repositories

Early versions stored chunks directly in `objects/<hash>`. Every read checks
the new location first and then the old one, so those repositories keep
working. New chunks are always written to the new location. `migrate_layout()`
(used by `blob migrate`) moves old chunks across. It uses `os.replace`, so it
can be interrupted and re-run safely.

### Methods

| Method | Does |
|---|---|
| `has_chunk(h)` | Is the chunk stored (either layout)? |
| `store_chunk(h, data)` | Write a chunk. Returns False if it was already there |
| `retrieve_chunk(h, verify=False)` | Read the stored (compressed) bytes |
| `verify_chunk(h)` | True if the chunk exists and its content matches its name |
| `delete_chunk(h)` | Remove a chunk |
| `list_chunks()` | Every stored hash, both layouts |
| `get_chunk_size(h)` | Size on disk |
| `garbage_collect(active)` | Delete chunks not in `active`; returns `(count, bytes)` |
| `migrate_layout()` | Move old flat chunks into subfolders; returns `(count, bytes)` |

`store_chunk` writes to a temp file in `.tmp/`, flushes it to disk with
`fsync`, then moves it into place. A crash mid-write can leave a stray temp
file but never a half-written chunk under a real name.

`retrieve_chunk(verify=True)` decompresses and checks the hash before
returning. It's off by default because it costs a full decompression. It's
turned on where it matters: `checkout`, `push` and `pull`.

---

## index_db.py

`IndexDB(db_path)` opens (or creates) the database, with WAL journaling,
`synchronous=NORMAL` and foreign keys on. Tables are created with
`IF NOT EXISTS`, so opening a repository from an older version adds any new
tables automatically.

### Tables

| Table | Holds |
|---|---|
| `files` | Currently tracked paths: path, file hash, size, mtime, status |
| `commits` | One row per commit: hash, first parent, message, author, timestamp, Merkle root, serialized tree |
| `commit_parents` | Every parent of every commit, in order. Merge commits have two |
| `chunks` | Chunk hash with compressed and uncompressed size |
| `chunk_refs` | Which chunks make up which file in which commit, with offset, length and order |
| `refs` | Branches: `refs/heads/<name>` to commit hash |
| `config` | Small settings, e.g. the current branch (`HEAD`) |
| `repo_meta` | Chunker id and chunk sizes the repository was created with |
| `chunk_cache` | Whole-file hash to its chunk boundaries, so unchanged files skip chunking |

`commits.parent_hash` holds only the first parent and is kept for older
repositories. `commit_parents` is the complete list and is used when present.

### Main methods

Files:
`register_file`, `get_file`, `list_files`, `remove_file`. `remove_file` only
untracks the path; commits that contain it are unaffected.

Chunks:
`record_chunk`, `record_chunks`, `get_chunk`, `list_chunks`, `count_chunks`.
Inserts are `INSERT OR IGNORE`, so recording the same chunk twice is harmless.

Commits:

| Method | Does |
|---|---|
| `save_commit(...)` | Save a commit, its chunk refs and its parents in one transaction |
| `get_commit(h)` / `get_latest_commit()` | One commit, with `tree_data` decoded from JSON |
| `list_commits(limit=None, include_tree=True)` | All commits, newest first |
| `get_commit_chunk_refs(h)` | Chunk refs, ordered by file and position |
| `get_file_chunks_for_commit(h, path)` | One file's chunks |
| `get_commit_file_paths(h)` | Paths in a commit |
| `get_commit_chunk_hashes(h)` | Distinct chunk hashes in a commit |
| `get_commit_parents(h)` | Ordered parent list |
| `is_ancestor(a, b)` | Is `a` in `b`'s history? Used by `merge` |
| `get_history(h)` | Commits reachable from `h`, newest first |

Pass `include_tree=False` to `list_commits` whenever you don't need the Merkle
tree. The serialized tree can be megabytes for a big repository.

Branches and settings:
`get_current_branch`, `set_current_branch`, `get_branch_head`,
`set_branch_head`, `list_branches`, plus the lower-level `get_ref`, `set_ref`,
`delete_ref`, `list_refs`, `get_config`, `set_config`. Helpers
`branch_ref_name("main")` and `short_branch_name("refs/heads/main")` convert
between the two name forms.

Format check:
`record_format_signature()` writes the chunker settings into `repo_meta` when
a repository is created. `verify_format_signature()` runs every time a command
opens the repository and raises `FormatMismatchError` if they differ from the
running version. Repositories from before this check existed are stamped with
the current settings on first open.

Boundary cache:
`get_cached_chunks(file_hash)`, `set_cached_chunks(file_hash, chunks, size)`,
`count_cached_chunks()`, `clear_chunk_cache()`.

Garbage collection:
`get_active_chunk_hashes()` returns every chunk used by any commit.
`get_orphan_chunks()` returns chunk rows nothing uses. `delete_chunk_records()`
removes them.

---

## remote_sync.py

`RemoteSync` implements `push` and `pull`. A remote is just another
repository folder (or its `.blobtrack` folder). There's no network layer.

```python
RemoteSync.push(remote_path, local_store, local_db=None, delta_chunks=None, commit_hash=None)
RemoteSync.pull(remote_path, local_store, local_db=None, commit_hash=None)
RemoteSync.init_remote(remote_path)   # create a remote's folders and database
```

Both return a stats dict: `transferred_chunks`, `transferred_bytes`,
`skipped_chunks`, `commits_synced` and `used_merkle_delta`.

### How a sync works

1. List the commits the source has and the target doesn't, oldest first, so
   parents always arrive before their children.
2. Find the newest commit both sides already have.
3. If there is one, compare its Merkle tree with the tree of the newest commit
   being sent (`compute_delta_by_set`), and take the added chunks as the list
   to copy. If there isn't one (first sync), copy every chunk the new commits
   use.
4. Copy each chunk the target is missing. Chunks are verified on read, so a
   corrupt chunk isn't spread to another repository.
5. Save the commit rows, including their full parent lists, on the target.

If a commit needs a chunk the source doesn't have, the sync stops with a
`FileNotFoundError` instead of producing an incomplete copy.

Branch refs aren't synced. `pull` never touches the working folder; use
`checkout` afterwards.

Step 3 only looks at the newest commit being sent. If several commits go
across at once, chunks used only by the ones in between aren't in that list.
Worth keeping in mind if you change this code. There's no test with more than
one unsynced commit yet.
