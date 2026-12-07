"""Handlers for every ``blob`` command.

Conventions: errors go to stderr with exit code 1; success messages are only
printed after the change is on disk; user text (paths, messages) is printed
with Rich markup disabled so names like ``a[/]b`` print as-is.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import pathlib
import shutil
import sys
from collections import defaultdict

from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    SpinnerColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.table import Table
from rich.text import Text

from blobtrack.core.merkle_tree import deserialize_tree, serialize_tree
from blobtrack.storage.index_db import (
    DEFAULT_BRANCH,
    FormatMismatchError,
    IndexDB,
    branch_ref_name,
    short_branch_name,
)
from blobtrack.storage.paths import (
    UnsafePathError,
    resolve_input_path,
    resolve_repo_root,
    safe_join,
    to_repo_relative,
)

console = Console()
error_console = Console(stderr=True)

# --- Output helpers ---


def _print_success(msg: str) -> None:
    """Print a success line to stdout."""
    console.print(msg, markup=False, highlight=False)


def _print_error(msg: str) -> None:
    """Print an error to stderr."""
    error_console.print(f"Error: {msg}", markup=False, highlight=False)


def _print_plain(msg: str, style: str = "") -> None:
    """Print a plain or dimmed line to stdout."""
    console.print(msg, style=style, markup=False, highlight=False)


def _fail(msg: str) -> None:
    """Print an error and exit with code 1."""
    _print_error(msg)
    sys.exit(1)


def _format_bytes(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} bytes"


def _format_duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m{secs:02d}s ({seconds:.1f}s)"


def _warn_backend_once() -> None:
    """Warn once if chunking is on the slow pure-Python backend."""
    from blobtrack.core.chunker import CDC_BACKEND, backend_description

    if CDC_BACKEND != "python" or getattr(_warn_backend_once, "_warned", False):
        return
    _warn_backend_once._warned = True  # type: ignore[attr-defined]
    _print_plain(
        "note: content-defined chunking is running in pure Python, which is "
        "roughly 100x slower and dominates the time to add a file.",
        style="yellow",
    )
    _print_plain(
        f"      backend: {backend_description()}",
        style="yellow",
    )


# --- Repository plumbing ---


def _current_user() -> str | None:
    """OS login name for the commit author, or None if it can't be found."""
    try:
        return getpass.getuser()
    except Exception:
        return None


def _open_repo_storage(
    cwd: pathlib.Path | None = None,
):
    """Return ``(repo_root, IndexDB, LocalStore)`` for the current repository."""
    repo_root = resolve_repo_root(cwd)
    if repo_root is None:
        _fail("not a blobtrack repository (or any parent up to root). Run 'blob init' first.")

    db_path = repo_root / ".blobtrack" / "index.db"
    objects_dir = repo_root / ".blobtrack" / "objects"

    try:
        from blobtrack.storage.index_db import IndexDB as _IndexDB
        from blobtrack.storage.local_store import LocalStore

        db = _IndexDB(db_path)

        # Refuse repositories created with different chunker settings.
        try:
            db.verify_format_signature()
        except FormatMismatchError as exc:
            db.close()
            _fail(str(exc))

        return repo_root, db, LocalStore(objects_dir)
    except SystemExit:
        raise
    except Exception as exc:
        _fail(f"failed to open repository storage: {exc}")


def _update_progress_bar(progress, task_id, **kwargs) -> None:
    """Update a progress bar, ignoring any display errors."""
    if progress is None or task_id is None:
        return
    try:
        progress.update(task_id, **kwargs)
    except Exception:
        pass


# --- init ---


def cmd_init(cwd: pathlib.Path | None = None) -> None:
    """Create ``.blobtrack/`` in the current folder.

    Fails if one already exists, and removes a half-created one on error.
    """
    base = pathlib.Path.cwd() if cwd is None else pathlib.Path(cwd)
    base = base.resolve()
    blobtrack_dir = base / ".blobtrack"

    if blobtrack_dir.exists():
        _fail(f"repository already initialized in {blobtrack_dir}")

    if not base.is_dir():
        _fail(f"not a directory: {base}")

    objects_dir = blobtrack_dir / "objects"

    try:
        for directory in (blobtrack_dir, objects_dir):
            directory.mkdir(mode=0o700, exist_ok=False)
            try:
                directory.chmod(0o700)
            except Exception:
                pass

        from blobtrack.storage.index_db import IndexDB

        db = IndexDB(blobtrack_dir / "index.db")
        # Record the chunker settings; every later command checks them.
        db.record_format_signature()
        db.close()

    except FileExistsError:
        _fail(f"repository already initialized in {blobtrack_dir}")
    except Exception as exc:
        if blobtrack_dir.exists():
            try:
                shutil.rmtree(blobtrack_dir)
            except Exception:
                pass
        _fail(f"failed to initialize repository: {exc}")

    _print_success(f"Initialized empty blobtrack repository in {blobtrack_dir}")


# --- add ---


def cmd_add(filepath: str) -> None:
    """Chunk a file, store any new chunks, and mark it as tracked."""
    repo_root = resolve_repo_root()
    if repo_root is None:
        _fail("not a blobtrack repository (or any parent up to root). Run 'blob init' first.")

    try:
        target = resolve_input_path(filepath)
    except Exception as exc:
        _fail(f"invalid path: {exc}")

    if not target.exists():
        _fail(f"file not found: {filepath}")
    if not target.is_file():
        _fail(f"not a file: {filepath}")

    try:
        rel_posix = to_repo_relative(target, repo_root)
    except UnsafePathError as exc:
        _fail(str(exc))

    try:
        from blobtrack.core.chunker import MIN_CHUNK_SIZE, chunk_file_streaming
        from blobtrack.core.hasher import process_chunks

        repo_root, index_db, local_store = _open_repo_storage()
    except SystemExit:
        raise
    except Exception as exc:
        _fail(f"failed to open repository storage: {exc}")

    try:
        file_size = target.stat().st_size
        last_modified = target.stat().st_mtime
    except OSError as exc:
        index_db.close()
        _fail(f"cannot stat file: {exc}")

    import time as _time

    started = _time.time()
    _warn_backend_once()

    # Hash the whole file from the chunks as they stream past, so the file is
    # read once and the boundary cache key matches exactly what was chunked.
    file_sha = hashlib.sha256()

    def _hash_as_we_go(chunks):
        for chunk in chunks:
            file_sha.update(chunk.data)
            yield chunk

    try:
        processed_iter = process_chunks(
            _hash_as_we_go(chunk_file_streaming(str(target))), batch_size=16, max_workers=8
        )
    except Exception as exc:
        index_db.close()
        _fail(f"failed to chunk file: {exc}")

    new_chunks = 0
    reused_chunks = 0
    total_chunks = 0
    total_uncompressed = 0
    total_compressed = 0
    boundaries: list[dict] = []

    progress = task_id = None
    if file_size > 10 * 1024 * 1024:
        try:
            progress = Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
                TextColumn(" | "),
                TextColumn("{task.fields[chunk_info]}"),
                TimeElapsedColumn(),
                TimeRemainingColumn(),
                console=console,
            )
            progress.start()
            task_id = progress.add_task(
                f"Adding {rel_posix}...", total=file_size, chunk_info="0 chunks"
            )
        except Exception:
            progress = None
            task_id = None

    try:
        for pchunk in processed_iter:
            total_chunks += 1
            total_uncompressed += pchunk.length
            total_compressed += len(pchunk.compressed_data)
            boundaries.append(
                {"hash": pchunk.hash, "offset": pchunk.offset, "length": pchunk.length}
            )

            if local_store.has_chunk(pchunk.hash):
                reused_chunks += 1
            else:
                local_store.store_chunk(pchunk.hash, pchunk.compressed_data)
                new_chunks += 1

            index_db.record_chunk(
                chunk_hash=pchunk.hash,
                size_uncompressed=pchunk.length,
                size_compressed=len(pchunk.compressed_data),
            )

            _update_progress_bar(
                progress,
                task_id,
                advance=pchunk.length,
                chunk_info=(f"{total_chunks} chunks ({new_chunks} new, {reused_chunks} reused)"),
            )
    except ValueError as exc:
        _fail(str(exc))
    except Exception as exc:
        _fail(f"failed to process chunks: {exc}")
    finally:
        if progress:
            try:
                progress.stop()
            except Exception:
                pass
        try:
            index_db.close()
        except Exception:
            pass

    if total_chunks == 0:
        _fail(f"file is empty or produced no chunks: {filepath}")

    file_hash = file_sha.hexdigest()
    try:
        index_db = _open_repo_storage()[1]
        index_db.register_file(
            path=rel_posix,
            file_hash=file_hash,
            size=file_size,
            last_modified=last_modified,
            status="tracked",
        )
        # Let the next commit reuse these boundaries instead of chunking again.
        # Small files are never looked up in the cache, so skip them.
        if total_uncompressed > MIN_CHUNK_SIZE:
            index_db.set_cached_chunks(file_hash, boundaries, total_uncompressed)
    except Exception as exc:
        _fail(f"failed to register file in database: {exc}")
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    dedup_pct = (reused_chunks / total_chunks * 100) if total_chunks else 0.0
    _print_success(
        f"Added '{rel_posix}' -> {total_chunks} chunks "
        f"({new_chunks} new, {reused_chunks} reused, {dedup_pct:.1f}% dedup) "
        f"[{total_uncompressed} -> {total_compressed} bytes compressed] "
        f"in {_format_duration(_time.time() - started)}"
    )


# --- commit ---


def _resolve_file_chunks(index_db: IndexDB, disk_path: pathlib.Path) -> list[dict]:
    """Return a file's chunks as ``{hash, offset, length}`` dicts.

    Looks up the whole-file hash in the boundary cache first and only runs
    the chunker on a miss.
    """
    from blobtrack.core.chunker import chunk_file_streaming
    from blobtrack.core.hasher import hash_bytes, hash_file_streaming

    file_size = disk_path.stat().st_size

    # Small files are always one chunk.
    from blobtrack.core.chunker import MIN_CHUNK_SIZE

    if file_size <= MIN_CHUNK_SIZE:
        with open(disk_path, "rb") as handle:
            return [
                {
                    "hash": hash_bytes(handle.read()),
                    "offset": 0,
                    "length": file_size,
                }
            ]

    file_hash = hash_file_streaming(str(disk_path))
    cached = index_db.get_cached_chunks(file_hash)
    if cached is not None:
        return cached

    chunks = [
        {"hash": hash_bytes(c.data), "offset": c.offset, "length": c.length}
        for c in chunk_file_streaming(str(disk_path))
    ]
    index_db.set_cached_chunks(file_hash, chunks, file_size)
    return chunks


def _build_commit_tree(
    index_db: IndexDB,
    local_store,
    repo_root: pathlib.Path,
) -> tuple[list[str] | None, list[dict], int, int, int]:
    """Chunk every tracked file, storing new chunks along the way.

    Returns ``(combined_hashes, file_chunk_mappings, files_count,
    chunks_count, new_chunks_stored)``. Raises FileNotFoundError
    if a tracked file is missing, rather than quietly dropping it.
    """
    from blobtrack.core.packer import compress

    tracked = index_db.list_files()
    if not tracked:
        return None, [], 0, 0, 0

    tracked_sorted = sorted(tracked, key=lambda f: f["path"])

    missing = []
    for record in tracked_sorted:
        candidate = repo_root / pathlib.Path(record["path"])
        if not candidate.is_file():
            missing.append(record["path"])

    if missing:
        raise FileNotFoundError(
            "tracked file(s) missing from the working tree: "
            + ", ".join(missing)
            + "\n  Restore them, or run 'blob rm <path>' to stop tracking them."
        )

    combined_hashes: list[str] = []
    file_chunk_mappings: list[dict] = []
    files_count = 0
    chunks_count = 0
    new_stored = 0

    total_bytes = 0
    for record in tracked_sorted:
        disk_path = repo_root / pathlib.Path(record["path"])
        try:
            total_bytes += disk_path.stat().st_size
        except OSError:
            pass

    progress = task_id = None
    if total_bytes > 10 * 1024 * 1024:
        try:
            progress = Progress(
                SpinnerColumn(),
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                TaskProgressColumn(),
                TextColumn(" | "),
                TextColumn("{task.fields[info]}"),
                TimeElapsedColumn(),
                TimeRemainingColumn(),
                console=console,
            )
            progress.start()
            task_id = progress.add_task(
                "Committing...", total=total_bytes, info=f"0/{len(tracked_sorted)} files"
            )
        except Exception:
            progress = None
            task_id = None

    processed_bytes = 0
    try:
        for record in tracked_sorted:
            disk_path = repo_root / pathlib.Path(record["path"])

            order = 0
            for chunk in _resolve_file_chunks(index_db, disk_path):
                chunk_hash = chunk["hash"]
                combined_hashes.append(chunk_hash)

                compressed_size = 0
                if not local_store.has_chunk(chunk_hash):
                    # New chunk: read, compress and store it.
                    with open(disk_path, "rb") as handle:
                        handle.seek(chunk["offset"])
                        raw = handle.read(chunk["length"])

                    compressed = compress(raw)
                    local_store.store_chunk(chunk_hash, compressed)
                    new_stored += 1
                    compressed_size = len(compressed)
                    index_db.record_chunk(
                        chunk_hash=chunk_hash,
                        size_uncompressed=chunk["length"],
                        size_compressed=compressed_size,
                    )
                else:
                    known = index_db.get_chunk(chunk_hash)
                    compressed_size = (known or {}).get("size_compressed", 0)

                file_chunk_mappings.append(
                    {
                        "file_path": record["path"],
                        "chunk_hash": chunk_hash,
                        "chunk_offset": chunk["offset"],
                        "chunk_length": chunk["length"],
                        "chunk_order": order,
                        "size_uncompressed": chunk["length"],
                        "size_compressed": compressed_size,
                    }
                )

                chunks_count += 1
                processed_bytes += chunk["length"]
                order += 1
                _update_progress_bar(
                    progress,
                    task_id,
                    completed=processed_bytes,
                    info=f"{files_count + 1}/{len(tracked_sorted)} files",
                )

            files_count += 1
            _update_progress_bar(
                progress,
                task_id,
                info=f"{files_count}/{len(tracked_sorted)} files "
                f"| {chunks_count} chunks ({new_stored} new)",
            )
    finally:
        if progress:
            try:
                progress.stop()
            except Exception:
                pass

    return (
        combined_hashes,
        file_chunk_mappings,
        files_count,
        chunks_count,
        new_stored,
    )


def cmd_commit(message: str) -> None:
    """Save every tracked file as a new commit on the current branch."""
    from blobtrack.core.differ import compute_delta_by_set
    from blobtrack.core.merkle_tree import build_tree

    if not message or not message.strip():
        _fail('commit message cannot be empty. Use -m "message"')

    repo_root, index_db, local_store = _open_repo_storage()
    import time

    try:
        started = time.time()
        _warn_backend_once()

        try:
            (
                combined_hashes,
                file_chunk_mappings,
                files_count,
                chunks_count,
                new_stored,
            ) = _build_commit_tree(index_db, local_store, repo_root)
        except FileNotFoundError as exc:
            _fail(str(exc))

        if not combined_hashes:
            _fail(
                "no chunks to commit. Run 'blob add <file>' first, or "
                "'blob rm <path>' if the tracked file is gone."
            )

        new_tree = build_tree(combined_hashes)
        if new_tree is None:
            _fail("failed to build Merkle tree")

        merkle_root = new_tree.hash
        tree_data = serialize_tree(new_tree)

        branch = index_db.get_current_branch()
        parent_hash = index_db.get_branch_head(branch) or index_db.get_latest_commit_commit_hash()

        parent_tree = None
        if parent_hash:
            parent_commit = index_db.get_commit(parent_hash)
            if parent_commit and parent_commit.get("tree_data"):
                tree_payload = parent_commit["tree_data"]
                if not isinstance(tree_payload, str):
                    import json as _json

                    tree_payload = _json.dumps(tree_payload)
                try:
                    parent_tree = deserialize_tree(tree_payload)
                except Exception:
                    parent_tree = None

        timestamp = time.time()
        commit_hash = _compute_commit_hash(merkle_root, message, timestamp, parent_hash)

        # Set-based, so chunks moved by an insertion don't count as changed.
        delta_info = ""
        if parent_tree is not None:
            delta = compute_delta_by_set(parent_tree, new_tree)
            delta_info = (
                f" | delta: +{len(delta['added'])} "
                f"-{len(delta['removed'])} ={len(delta['unchanged'])}"
            )

        index_db.save_commit(
            commit_hash=commit_hash,
            message=message,
            parent_hash=parent_hash,
            author=_current_user(),
            timestamp=timestamp,
            merkle_root_hash=merkle_root,
            tree_data=tree_data,
            file_chunk_mappings=file_chunk_mappings,
            parents=[parent_hash] if parent_hash else [],
        )
        index_db.set_branch_head(branch, commit_hash)
        if not index_db.get_ref(branch_ref_name(DEFAULT_BRANCH)):
            index_db.set_branch_head(DEFAULT_BRANCH, commit_hash)

        elapsed = time.time() - started
        _print_success(
            f"Committed {commit_hash[:12]} - {files_count} file(s), "
            f"{chunks_count} chunks ({new_stored} new), "
            f'root {merkle_root[:12]}...{delta_info} - "{message}"'
        )
        parent_note = f"{parent_hash[:12]}" if parent_hash else "-"
        _print_plain(
            f"branch {short_branch_name(branch)} | "
            f"parent {parent_note} -> {commit_hash[:12]} in {elapsed:.1f}s",
            style="dim",
        )
    finally:
        try:
            index_db.close()
        except Exception:
            pass


def _compute_commit_hash(
    merkle_root: str, message: str, timestamp: float, parent_hash: str | None
) -> str:
    """SHA-256 of the Merkle root, message, timestamp and parent."""
    from blobtrack.core.hasher import hash_bytes

    payload = f"{merkle_root}:{message}:{timestamp}:{parent_hash or ''}"
    return hash_bytes(payload.encode("utf-8"))


# --- log ---


def cmd_log() -> None:
    """Show commit history, newest first."""
    repo_root, index_db, _ = _open_repo_storage()

    try:
        branch = index_db.get_current_branch()
        head = index_db.get_branch_head(branch)
        # The trees aren't needed for display and can be large.
        commits = index_db.list_commits(include_tree=False)
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    if not commits:
        _print_success("No commits yet. Use 'blob commit -m \"message\"' to create one.")
        return

    import datetime

    def _fmt(ts) -> str:
        try:
            return (
                datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
                if ts
                else ""
            )
        except Exception:
            return str(ts or "")

    table = Table(title=f"Commit history ({len(commits)} commits)", show_lines=True)
    table.add_column("Hash", style="cyan", no_wrap=True)
    table.add_column("Message", style="white")
    table.add_column("Author", style="green")
    table.add_column("Date", style="dim")
    table.add_column("Parent", style="yellow")
    for commit in commits:
        # Text() so messages containing [brackets] aren't read as markup.
        table.add_row(
            commit["commit_hash"][:12],
            Text((commit.get("message") or "")[:50]),
            Text(commit.get("author") or "-"),
            Text(_fmt(commit.get("timestamp"))),
            Text((commit.get("parent_hash") or "")[:12] or "-"),
        )
    console.print(table)

    _print_plain(
        f"Displayed {len(commits)} commit(s) | branch "
        f"{short_branch_name(branch)} @ {head[:12] if head else '-'}",
        style="dim",
    )


# --- diff ---


def _commit_snapshot(index_db: IndexDB, commit_hash: str) -> dict[str, list[tuple[str, int]]]:
    """Each file in a commit, mapped to its ordered ``(chunk_hash, length)`` list.

    Repeats are kept: a file can use the same chunk more than once.
    """
    snapshot: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for ref in index_db.get_commit_chunk_refs(commit_hash):
        snapshot[ref["file_path"]].append((ref["chunk_hash"], ref["chunk_length"]))
    return dict(snapshot)


def cmd_diff(old_ref: str | None = None, new_ref: str | None = None, as_json: bool = False) -> None:
    """Show which files changed between two commits, and how much new data.

    With no references, compares the current branch's latest commit with its
    parent. With one, compares that commit with its parent.
    """
    from blobtrack.core.differ import diff_snapshots

    repo_root, index_db, _ = _open_repo_storage()

    try:
        try:
            if new_ref is not None:
                old_hash = _resolve_commit_reference(index_db, old_ref)
                new_hash = _resolve_commit_reference(index_db, new_ref)
            else:
                if old_ref is None:
                    branch = short_branch_name(index_db.get_current_branch())
                    new_hash = index_db.get_branch_head(branch)
                    if not new_hash:
                        _fail(f"branch '{branch}' has no commits")
                else:
                    new_hash = _resolve_commit_reference(index_db, old_ref)
                parents = index_db.get_commit_parents(new_hash)
                old_hash = parents[0] if parents else None
        except KeyError as exc:
            _fail(str(exc.args[0]) if exc.args else str(exc))

        old = _commit_snapshot(index_db, old_hash) if old_hash else {}
        new = _commit_snapshot(index_db, new_hash)
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    result = diff_snapshots(old, new)

    if as_json:
        payload = {
            "old": old_hash,
            "new": new_hash,
            "new_bytes": result.new_bytes,
            "total_bytes": result.total_bytes,
            "changes": [vars(change) for change in result.changes],
        }
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        return

    old_label = old_hash[:12] if old_hash else "(empty)"
    _print_plain(f"Comparing {old_label} -> {new_hash[:12]}", style="dim")

    if not result.changes:
        _print_success("No differences.")
        return

    table = Table(show_header=True, show_lines=False)
    table.add_column("Change", no_wrap=True)
    table.add_column("Path")
    table.add_column("Size", justify="right", no_wrap=True)
    table.add_column("Detail")
    colours = {"added": "green", "removed": "red", "modified": "yellow", "renamed": "cyan"}

    for change in result.changes:
        if change.kind == "modified":
            size = f"{_format_bytes(change.old_size)} -> {_format_bytes(change.new_size)}"
            detail = (
                f"{change.chunks_new} of {change.chunks_total} chunks new "
                f"({_format_bytes(change.bytes_new)})"
            )
            path = Text(change.path)
        elif change.kind == "renamed":
            size = _format_bytes(change.new_size)
            detail = "contents unchanged"
            path = Text(f"{change.old_path} -> {change.path}")
        elif change.kind == "added":
            size = _format_bytes(change.new_size)
            detail = (
                f"{change.chunks_new} of {change.chunks_total} chunks new"
                if change.chunks_new < change.chunks_total
                else ""
            )
            path = Text(change.path)
        else:
            size = _format_bytes(change.old_size)
            detail = ""
            path = Text(change.path)
        table.add_row(Text(change.kind, style=colours[change.kind]), path, size, detail)

    console.print(table)
    _print_plain(
        f"{len(result.changes)} file(s) changed | "
        f"{_format_bytes(result.new_bytes)} of new data | "
        f"{result.reused_fraction:.1%} of the newer commit reused",
        style="dim",
    )


# --- checkout ---


def _resolve_commit_reference(index_db: IndexDB, reference: str) -> str:
    """Resolve a branch name, full hash or unique hash prefix to a commit hash.

    Branch names win. Raises KeyError if nothing (or more than one commit) matches.
    """
    ref_value = index_db.get_ref(branch_ref_name(reference))
    if ref_value:
        return ref_value

    ref_value = index_db.get_ref(reference)
    if ref_value:
        return ref_value

    exact = index_db.get_commit(reference)
    if exact is not None:
        return exact["commit_hash"]

    matches = [
        c["commit_hash"]
        for c in index_db.list_commits(include_tree=False)
        if c["commit_hash"].startswith(reference)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise KeyError(f"ambiguous commit prefix '{reference}' matches {len(matches)} commits")
    raise KeyError(f"commit not found: {reference}")


def _restore_commit(
    index_db: IndexDB,
    local_store,
    repo_root: pathlib.Path,
    commit_hash: str,
) -> tuple[int, int, int]:
    """Write every file in a commit to disk, verifying each chunk.

    Returns ``(files_restored, chunks_written, bytes_written)``.
    """
    import tempfile

    refs = index_db.get_commit_chunk_refs(commit_hash)
    if not refs:
        _fail(f"commit {commit_hash[:12]} has no file chunk references")

    grouped: dict[str, list[dict]] = defaultdict(list)
    for ref in refs:
        grouped[ref["file_path"]].append(ref)
    for file_path in grouped:
        grouped[file_path] = sorted(grouped[file_path], key=lambda r: r["chunk_order"])

    files_restored = 0
    total_bytes = 0
    chunks_written = 0

    for file_path, chunk_refs in sorted(grouped.items()):
        try:
            out_path = safe_join(repo_root, file_path)
        except UnsafePathError as exc:
            _fail(f"unsafe path in commit metadata: {exc}")

        out_path.parent.mkdir(parents=True, exist_ok=True)

        progress = task_id = None
        if len(chunk_refs) > 32:
            try:
                progress = Progress(
                    SpinnerColumn(),
                    TextColumn("[progress.description]{task.description}"),
                    BarColumn(),
                    TaskProgressColumn(),
                    TimeElapsedColumn(),
                    console=console,
                    transient=True,
                )
                progress.start()
                task_id = progress.add_task(f"Restoring {file_path}...", total=len(chunk_refs))
            except Exception:
                progress = None
                task_id = None

        fd, tmp_name = tempfile.mkstemp(
            dir=str(out_path.parent), prefix=".blob_checkout_", suffix=".tmp"
        )
        try:
            with open(fd, "wb") as out_f:
                for ref in chunk_refs:
                    chunk_hash = ref["chunk_hash"]
                    try:
                        compressed = local_store.retrieve_chunk(chunk_hash, verify=True)
                    except FileNotFoundError:
                        _fail(
                            f"required chunk {chunk_hash[:12]} missing for "
                            f"{file_path} (commit {commit_hash[:12]}). "
                            f"Run 'blob fsck' for details."
                        )
                    except Exception as exc:
                        _fail(f"failed to read chunk {chunk_hash[:12]}: {exc}")

                    from blobtrack.core.packer import decompress

                    try:
                        raw = decompress(compressed)
                    except Exception as exc:
                        _fail(f"failed to decompress chunk {chunk_hash[:12]}: {exc}")

                    expected_len = ref.get("chunk_length")
                    if expected_len and len(raw) != expected_len:
                        _fail(
                            f"chunk length mismatch for {chunk_hash[:12]}: "
                            f"expected {expected_len}, got {len(raw)}"
                        )

                    out_f.write(raw)
                    total_bytes += len(raw)
                    chunks_written += 1
                    _update_progress_bar(progress, task_id, advance=1)

            actual_size = pathlib.Path(tmp_name).stat().st_size
            expected_size = sum(r.get("chunk_length", 0) or 0 for r in chunk_refs)
            if expected_size and actual_size != expected_size:
                _fail(
                    f"reconstructed size mismatch for {file_path}: {actual_size} vs {expected_size}"
                )

            pathlib.Path(tmp_name).replace(out_path)
            files_restored += 1
        except SystemExit:
            raise
        except Exception as exc:
            try:
                pathlib.Path(tmp_name).unlink(missing_ok=True)
            except Exception:
                pass
            _fail(f"failed to checkout {file_path}: {exc}")
        finally:
            if progress:
                try:
                    progress.stop()
                except Exception:
                    pass

    return files_restored, chunks_written, total_bytes


def cmd_checkout(commit_hash: str) -> None:
    """Restore the files of a commit or branch."""
    import re

    if not commit_hash or not commit_hash.strip():
        _fail("commit hash cannot be empty")

    reference = commit_hash.strip()
    looks_like_hash = bool(re.fullmatch(r"[0-9a-fA-F]{6,64}", reference))
    if not looks_like_hash and not re.fullmatch(r"[A-Za-z0-9._/-]{1,255}", reference):
        _fail(f"invalid commit reference: {commit_hash}")

    repo_root, index_db, local_store = _open_repo_storage()

    try:
        try:
            target_hash = _resolve_commit_reference(index_db, reference)
        except KeyError as exc:
            _fail(str(exc).strip("'"))

        commit = index_db.get_commit(target_hash)
        if commit is None:
            _fail(f"commit not found: {reference}")

        files_restored, chunks_written, total_bytes = _restore_commit(
            index_db, local_store, repo_root, target_hash
        )
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    _print_success(
        f"Checked out {target_hash[:12]} - restored {files_restored} file(s), "
        f"{chunks_written} chunks, {total_bytes} bytes (verified)"
    )
    _print_plain(
        f'Commit: "{commit.get("message", "")}" parent {commit.get("parent_hash") or "-"}',
        style="dim",
    )


# --- rm ---


def cmd_rm(filepath: str, recursive: bool = False) -> None:
    """Stop tracking a file, or every file under a folder with ``recursive``.

    Works for files already deleted from disk. Existing commits keep them.
    """
    repo_root, index_db, _ = _open_repo_storage()

    try:
        targets = _resolve_rm_targets(index_db, repo_root, filepath, recursive)

        removed = []
        for rel_posix in targets:
            if index_db.remove_file(rel_posix):
                removed.append(rel_posix)

        if not removed:
            _fail(f"not tracked: {filepath}")

        still_on_disk = [p for p in removed if (repo_root / pathlib.Path(p)).exists()]
        remaining = len(index_db.list_files())
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    for rel_posix in removed:
        suffix = "" if rel_posix in still_on_disk else " (file was already absent from disk)"
        _print_success(f"Removed '{rel_posix}' from tracking{suffix}")

    if remaining:
        _print_plain(
            "Existing commits still contain these files; run 'blob gc' to "
            "reclaim chunks no commit references.",
            style="dim",
        )
    else:
        _print_plain(
            "No files are tracked now. 'blob commit' needs at least one tracked "
            "file, so add something before committing again.",
            style="dim",
        )


def _resolve_rm_targets(
    index_db: IndexDB, repo_root: pathlib.Path, filepath: str, recursive: bool
) -> list[str]:
    """Return the tracked paths a ``blob rm`` argument refers to.

    Folders need ``recursive``, so a whole tree can't be untracked by accident.
    """
    try:
        target = resolve_input_path(filepath)
    except Exception as exc:
        _fail(f"invalid path: {exc}")

    try:
        rel_posix = to_repo_relative(target, repo_root)
    except UnsafePathError:
        # Possibly already deleted; treat the argument as a stored path.
        rel_posix = pathlib.Path(filepath).as_posix()

    # Normalize separators and collapse "." without resolving symlinks.
    parts = [p for p in rel_posix.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        _fail(f"refusing to use path that escapes the repository: {filepath}")
    rel_posix = "/".join(parts)

    if not rel_posix:
        _fail(f"not tracked: {filepath}")

    if index_db.get_file(rel_posix) is not None:
        return [rel_posix]

    # Not a tracked file; maybe a folder.
    tracked = [record["path"] for record in index_db.list_files()]
    prefix = rel_posix + "/"
    descendants = [p for p in tracked if p.startswith(prefix)]

    if descendants:
        if not recursive:
            _fail(
                f"'{rel_posix}' is a directory with {len(descendants)} tracked "
                f"file(s). Use 'blob rm -r {rel_posix}' to untrack them."
            )
        return sorted(descendants)

    _fail(f"not tracked: {filepath}")


# --- fsck ---


def cmd_fsck() -> None:
    """Check that every chunk used by a commit exists and matches its hash.

    Exits 1 if anything is missing or corrupt.
    """
    from blobtrack.core.integrity import scan_chunks

    repo_root, index_db, local_store = _open_repo_storage()

    try:
        _print_plain(f"Checking repository at {repo_root}", style="dim")

        active = index_db.get_active_chunk_hashes()
        recorded = {c["chunk_hash"] for c in index_db.list_chunks()}
        stored = set(local_store.list_chunks())

        missing, corrupt = scan_chunks(local_store, sorted(active))

        unknown = stored - recorded
        unrecorded_active = active - recorded

        orphans = index_db.get_orphan_chunks()

        total_stored_bytes = 0
        for chunk_hash in stored:
            try:
                total_stored_bytes += local_store.get_chunk_size(chunk_hash)
            except OSError:
                pass

        print()
        _print_plain(f"Commits:            {index_db.count_commits()}")
        _print_plain(f"Referenced chunks:  {len(active)}")
        _print_plain(f"Stored chunks:      {len(stored)}")
        _print_plain(f"Stored size:        {_format_bytes(total_stored_bytes)}")
        _print_plain(f"Unreferenced:       {len(orphans)} (reclaimable with 'blob gc')")
        print()

        ok = True
        if missing:
            ok = False
            _print_error(f"{len(missing)} referenced chunk(s) missing from the object store:")
            for chunk_hash in missing[:10]:
                print(f"    missing  {chunk_hash}")
            if len(missing) > 10:
                print(f"    ... and {len(missing) - 10} more")
            _print_plain(
                "  Recover with 'blob push' from a clone that still has them.",
                style="dim",
            )

        if corrupt:
            ok = False
            _print_error(f"{len(corrupt)} stored chunk(s) failed integrity verification:")
            for chunk_hash in corrupt[:10]:
                print(f"    corrupt  {chunk_hash}")
            if len(corrupt) > 10:
                print(f"    ... and {len(corrupt) - 10} more")
            _print_plain(
                "  These objects are damaged. Re-add the affected files from a known-good copy.",
                style="dim",
            )

        if unrecorded_active:
            _print_plain(
                f"note: {len(unrecorded_active)} referenced chunk(s) have no size "
                f"record in the database. Restoring files is not affected.",
                style="yellow",
            )

        if unknown:
            _print_plain(
                f"note: {len(unknown)} object(s) on disk are unknown to the "
                f"database; 'blob gc' will remove them if unreferenced.",
                style="yellow",
            )

        print()
        if ok:
            _print_success(
                f"fsck OK - {len(active)} referenced chunk(s) verified, no corruption found."
            )
        else:
            _fail(
                f"fsck found {len(missing)} missing and {len(corrupt)} corrupt "
                f"chunk(s). The repository is not intact."
            )
    finally:
        try:
            index_db.close()
        except Exception:
            pass


# --- gc ---


def cmd_gc(dry_run: bool = False) -> None:
    """Delete chunks that no commit uses."""
    repo_root, index_db, local_store = _open_repo_storage()

    try:
        active = index_db.get_active_chunk_hashes()
        stored_before = local_store.list_chunks()
        db_orphans = index_db.get_orphan_chunks()

        if dry_run:
            reclaimable_fs = [c for c in stored_before if c not in active]
            reclaimable_bytes = 0
            for chunk_hash in reclaimable_fs:
                try:
                    reclaimable_bytes += local_store.get_chunk_size(chunk_hash)
                except OSError:
                    pass
            print()
            _print_plain(
                f"Dry run: {len(reclaimable_fs)} object(s) would be deleted, "
                f"{_format_bytes(reclaimable_bytes)} freed."
            )
            _print_plain(
                f"Active chunks preserved: {len(active)} | "
                f"DB rows that would be removed: {len(db_orphans)}",
                style="dim",
            )
            return

        deleted_fs, freed_bytes = local_store.garbage_collect(active)
        deleted_db = index_db.delete_chunk_records(index_db.get_orphan_chunks())

        print()
        if deleted_fs == 0 and deleted_db == 0:
            _print_success(
                f"No orphan chunks found - {len(active)} active, "
                f"{len(stored_before)} stored, 0 bytes freed."
            )
        else:
            _print_success(
                f"Deleted {deleted_fs} orphan chunk(s) from objects and "
                f"{deleted_db} DB record(s); freed {_format_bytes(freed_bytes)}. "
                f"Active chunks preserved: {len(active)}."
            )
    except Exception as exc:
        _fail(f"garbage collection failed: {exc}")
    finally:
        try:
            index_db.close()
        except Exception:
            pass


# --- migrate ---


def cmd_migrate(dry_run: bool = False) -> None:
    """Move chunks from the old flat layout into subfolders."""
    repo_root, index_db, local_store = _open_repo_storage()

    try:
        if dry_run:
            legacy = [
                entry.name
                for entry in (repo_root / ".blobtrack" / "objects").iterdir()
                if entry.is_file() and not entry.name.startswith(".")
            ]
            print()
            _print_plain(
                f"Dry run: {len(legacy)} legacy chunk(s) would be moved into the fan-out layout."
            )
            return

        migrated, moved_bytes = local_store.migrate_layout()
        after = len(local_store.list_chunks())
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    print()
    if migrated == 0:
        _print_success(f"Nothing to migrate - all {after} chunk(s) already use the fan-out layout.")
    else:
        _print_success(
            f"Migrated {migrated} chunk(s) into the fan-out layout "
            f"({_format_bytes(moved_bytes)}); {after} chunk(s) total."
        )


# --- branch / switch / merge ---


def cmd_branch(name: str | None = None, delete: bool = False) -> None:
    """List branches, or create one at the current commit."""
    repo_root, index_db, _ = _open_repo_storage()

    try:
        current = short_branch_name(index_db.get_current_branch())

        if delete:
            if not name:
                _fail("branch name required: blob branch -d <name>")
            if name == current:
                _fail(f"cannot delete '{name}': it is the current branch")
            if not index_db.delete_ref(branch_ref_name(name)):
                _fail(f"branch not found: {name}")
            _print_success(f"Deleted branch {name}")
            return

        if name is None:
            branches = index_db.list_branches()
            if not branches:
                _print_success(f"No branches yet. Current branch: {current} (no commits).")
                return
            print()
            for branch in branches:
                marker = "*" if branch["name"] == current else " "
                head = branch["commit_hash"]
                commit = index_db.get_commit(head) if head else None
                subject = (commit or {}).get("message", "")
                short = head[:12] if head else "-"
                print(f" {marker} {branch['name']:<20} {short}  {subject[:50]}")
            print()
            _print_plain(f"* current branch ({current})", style="dim")
            return

        if index_db.get_ref(branch_ref_name(name)):
            _fail(f"branch already exists: {name}")

        head = index_db.get_branch_head(current) or index_db.get_latest_commit_commit_hash()
        if not head:
            _fail("cannot create a branch before the first commit")

        index_db.set_branch_head(name, head)
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    _print_success(f"Created branch '{name}' at {head[:12]}")


def cmd_switch(branch: str) -> None:
    """Make ``branch`` the current branch. Files on disk are left alone."""
    repo_root, index_db, _ = _open_repo_storage()

    try:
        target = index_db.get_ref(branch_ref_name(branch))
        if not target:
            _fail(f"branch not found: {branch}")

        previous = short_branch_name(index_db.get_current_branch())
        index_db.set_current_branch(branch)
        head = target
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    _print_success(f"Switched from {previous} to {branch} (now at {head[:12]})")
    _print_plain(
        "Working tree unchanged. Run 'blob checkout <branch>' to restore files.",
        style="dim",
    )


def cmd_merge(branch: str) -> None:
    """Merge ``branch`` into the current branch.

    Fast-forwards when possible. Otherwise files are combined whole: a file on
    one side is kept, and a file that differs between the two is a conflict.
    """
    from blobtrack.core.merkle_tree import build_tree

    repo_root, index_db, local_store = _open_repo_storage()

    try:
        current = short_branch_name(index_db.get_current_branch())
        other = branch

        if other == current:
            _fail(f"already on '{current}'")

        other_head = index_db.get_ref(branch_ref_name(other))
        if not other_head:
            _fail(f"branch not found: {other}")

        current_head = index_db.get_branch_head(current)
        if not current_head:
            _fail(f"branch '{current}' has no commits")

        if index_db.is_ancestor(current_head, other_head):
            index_db.set_branch_head(current, other_head)
            _print_success(f"Fast-forwarded {current} to {other_head[:12]}")
            _print_plain(
                f"Run 'blob checkout {current}' to update the working tree.",
                style="dim",
            )
            return

        def _snapshot(commit_hash: str) -> dict[str, list[str]]:
            return {
                path: [chunk_hash for chunk_hash, _ in chunks]
                for path, chunks in _commit_snapshot(index_db, commit_hash).items()
            }

        ours = _snapshot(current_head)
        theirs = _snapshot(other_head)

        merged: dict[str, list[str]] = {}
        conflicts: list[str] = []

        for path in sorted(set(ours) | set(theirs)):
            in_ours = path in ours
            in_theirs = path in theirs
            if in_ours and not in_theirs:
                merged[path] = ours[path]
            elif in_theirs and not in_ours:
                merged[path] = theirs[path]
            elif ours[path] == theirs[path]:
                merged[path] = ours[path]
            else:
                conflicts.append(path)

        if conflicts:
            _print_error(f"{len(conflicts)} file(s) changed on both branches to different content:")
            for path in conflicts[:20]:
                print(f"    conflict  {path}")
            if len(conflicts) > 20:
                print(f"    ... and {len(conflicts) - 20} more")
            _print_plain(
                "  Resolve by checking out one side, re-adding the file, and "
                "committing, then merge again.",
                style="dim",
            )
            sys.exit(1)

        # Offsets and lengths come from the stored chunk sizes.
        mappings: list[dict] = []
        combined: list[str] = []
        for path in sorted(merged):
            offset = 0
            for order, chunk_hash in enumerate(merged[path]):
                meta = index_db.get_chunk(chunk_hash) or {}
                length = meta.get("size_uncompressed", 0)
                mappings.append(
                    {
                        "file_path": path,
                        "chunk_hash": chunk_hash,
                        "chunk_offset": offset,
                        "chunk_length": length,
                        "chunk_order": order,
                        "size_uncompressed": length,
                        "size_compressed": meta.get("size_compressed", 0),
                    }
                )
                combined.append(chunk_hash)
                offset += length

        tree = build_tree(combined)
        if tree is None:
            _fail("nothing to merge")

        import time

        timestamp = time.time()
        message = f"Merge branch '{other}' into {current}"
        commit_hash = _compute_commit_hash(tree.hash, message, timestamp, current_head)

        index_db.save_commit(
            commit_hash=commit_hash,
            message=message,
            parent_hash=current_head,
            author=_current_user(),
            timestamp=timestamp,
            merkle_root_hash=tree.hash,
            tree_data=serialize_tree(tree),
            file_chunk_mappings=mappings,
            parents=[current_head, other_head],
        )
        index_db.set_branch_head(current, commit_hash)

        files = len({m["file_path"] for m in mappings})
        chunks = len(mappings)
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    _print_success(
        f"Merged '{other}' into '{current}' -> {commit_hash[:12]} "
        f"({files} file(s), {chunks} chunks, root {tree.hash[:12]}...)"
    )
    _print_plain(
        f"Run 'blob checkout {current}' to update the working tree.",
        style="dim",
    )


# --- push / pull ---


def _sync_stats_table(title: str, stats: dict, elapsed: float) -> None:
    """Print the push/pull summary table."""
    transferred = stats.get("transferred_chunks", 0)
    skipped = stats.get("skipped_chunks", 0)
    transferred_bytes = stats.get("transferred_bytes", 0)
    commits_synced = stats.get("commits_synced", 0)

    bytes_str = _format_bytes(transferred_bytes)
    if elapsed > 0 and transferred_bytes > 0:
        throughput = transferred_bytes / elapsed
        if throughput >= 1024 * 1024:
            tp_str = f"{throughput / (1024 * 1024):.1f} MB/s"
        elif throughput >= 1024:
            tp_str = f"{throughput / 1024:.1f} KB/s"
        else:
            tp_str = f"{throughput:.0f} B/s"
    else:
        tp_str = "-"

    mode = "Merkle delta" if stats.get("used_merkle_delta") else "full sync"

    table = Table(title=title, show_lines=False)
    table.add_column("Metric", style="cyan", no_wrap=True)
    table.add_column("Value", style="white")
    table.add_row("Commits synced", str(commits_synced))
    table.add_row("Chunks transferred", str(transferred))
    table.add_row("Chunks skipped (dedup)", str(skipped))
    table.add_row("Bytes transferred", bytes_str)
    table.add_row("Throughput", tp_str)
    table.add_row("Elapsed", f"{elapsed:.2f}s")
    table.add_row("Delta mode", Text(mode))
    console.print(table)


def cmd_push(remote: str) -> None:
    """Push new commits and their chunks to another repository."""
    import time

    repo_root = resolve_repo_root()
    if repo_root is None:
        _fail("not a blobtrack repository. Run 'blob init' first.")

    try:
        remote_path = resolve_input_path(remote)
    except Exception as exc:
        _fail(f"invalid remote path: {exc}")

    if not remote_path.exists() and not remote_path.parent.exists():
        _fail(
            f"remote path not accessible: {remote}\n"
            "  Hint: provide a filesystem path, e.g. 'blob push D:\\backup\\repo'"
        )

    repo_root, index_db, local_store = _open_repo_storage()

    try:
        from blobtrack.storage.remote_sync import RemoteSync

        if not index_db.list_commits(limit=1, include_tree=False):
            _print_success("Nothing to push - no commits in this repository.")
            return

        started = time.time()
        stats = RemoteSync.push(remote_path=remote_path, local_store=local_store, local_db=index_db)
        elapsed = time.time() - started
    except FileNotFoundError as exc:
        _fail(f"remote path error: {exc}")
    except Exception as exc:
        _fail(f"push failed: {exc}")
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    if stats.get("transferred_chunks", 0) == 0 and stats.get("commits_synced", 0) == 0:
        _print_success(f"Everything up-to-date ({remote_path}).")
        return

    print()
    _sync_stats_table("Push complete", stats, elapsed)
    _print_success(f"Pushed to {remote_path}")


def cmd_pull(remote: str) -> None:
    """Pull new commits and chunks. Files on disk are left alone."""
    import time

    repo_root = resolve_repo_root()
    if repo_root is None:
        _fail("not a blobtrack repository. Run 'blob init' first.")

    try:
        remote_path = resolve_input_path(remote)
    except Exception as exc:
        _fail(f"invalid remote path: {exc}")

    remote_bt = remote_path if remote_path.name == ".blobtrack" else remote_path / ".blobtrack"
    if not (remote_bt / "objects").is_dir():
        _fail(
            f"remote repository not found at: {remote}\n"
            f"  Expected .blobtrack/objects at {remote_bt / 'objects'}\n"
            "  Hint: provide the path to a blobtrack repository"
        )

    repo_root, index_db, local_store = _open_repo_storage()

    try:
        from blobtrack.storage.remote_sync import RemoteSync

        started = time.time()
        stats = RemoteSync.pull(remote_path=remote_path, local_store=local_store, local_db=index_db)
        elapsed = time.time() - started
    except FileNotFoundError as exc:
        _fail(f"remote repository error: {exc}")
    except Exception as exc:
        _fail(f"pull failed: {exc}")
    finally:
        try:
            index_db.close()
        except Exception:
            pass

    if stats.get("transferred_chunks", 0) == 0 and stats.get("commits_synced", 0) == 0:
        _print_success(f"Already up-to-date ({remote_path}).")
        return

    print()
    _sync_stats_table("Pull complete", stats, elapsed)
    _print_success(f"Pulled from {remote_path}")
    if stats.get("commits_synced", 0) > 0:
        _print_plain(
            "Use 'blob log' to view history, 'blob checkout <hash>' to restore a version.",
            style="dim",
        )
