"""Push and pull between two repositories on the filesystem.

Both directions work from commit history: find the commits the other side is
missing, work out which chunks they need, and copy only chunks the other side
doesn't already have. There's no network transport or authentication; a
remote is just a folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from blobtrack.core.differ import compute_delta_by_set
from blobtrack.core.merkle_tree import deserialize_tree

from .index_db import IndexDB
from .local_store import LocalStore


def _tree_from_commit(commit: dict[str, Any] | None):
    """Rebuild a commit's Merkle tree, or return None.

    ``tree_data`` may be a decoded dict (from IndexDB) or a JSON string.
    """
    if not commit:
        return None

    tree_data = commit.get("tree_data")
    if not tree_data:
        return None

    if not isinstance(tree_data, str):
        try:
            tree_data = json.dumps(tree_data)
        except (TypeError, ValueError):
            return None

    try:
        return deserialize_tree(tree_data)
    except Exception:
        return None


class RemoteSync:
    """Push and pull. A remote is any folder containing ``.blobtrack``."""

    @staticmethod
    def _resolve_remote_paths(remote_path: str | Path) -> tuple[Path, Path, Path]:
        """Return ``(blobtrack_dir, objects_dir, db_path)`` for a repo root or its ``.blobtrack``."""
        root = Path(remote_path)
        if root.name == ".blobtrack":
            bt_dir = root
        else:
            bt_dir = root / ".blobtrack"

        objects_dir = bt_dir / "objects"
        db_path = bt_dir / "index.db"
        return bt_dir, objects_dir, db_path

    @classmethod
    def init_remote(cls, remote_path: str | Path) -> tuple[LocalStore, IndexDB]:
        """Create the remote's folders and database if needed."""
        bt_dir, objects_dir, db_path = cls._resolve_remote_paths(remote_path)
        bt_dir.mkdir(parents=True, exist_ok=True)
        remote_store = LocalStore(objects_dir)
        remote_db = IndexDB(db_path)
        return remote_store, remote_db

    @staticmethod
    def _missing_commits(source_db: IndexDB, target_db: IndexDB) -> list[dict[str, Any]]:
        """Commits in source but not target, oldest first (without tree_data)."""
        target_hashes = {c["commit_hash"] for c in target_db.list_commits(include_tree=False)}
        missing = [
            c
            for c in source_db.list_commits(include_tree=False)
            if c["commit_hash"] not in target_hashes
        ]
        missing.sort(key=lambda c: c["timestamp"])
        return missing

    @staticmethod
    def _newest_common_commit(source_db: IndexDB, target_db: IndexDB) -> dict[str, Any] | None:
        """Newest commit present on both sides, or None."""
        target_hashes = {c["commit_hash"] for c in target_db.list_commits(include_tree=False)}
        if not target_hashes:
            return None

        for commit in source_db.list_commits(include_tree=False):
            if commit["commit_hash"] in target_hashes:
                return source_db.get_commit(commit["commit_hash"])
        return None

    @classmethod
    def _delta_chunk_hashes(
        cls,
        source_db: IndexDB,
        target_db: IndexDB,
        commits: list[dict[str, Any]],
    ) -> tuple[list[str], bool]:
        """Return ``(chunk_hashes, used_merkle_delta)`` for these commits.

        Every commit being sent contributes its chunks, not just the newest,
        since an in-between commit can use chunks the newest no longer does.
        With a shared commit, chunks already in its tree are left out (set
        diff against each commit's tree). Without one (first sync), it's
        every chunk the commits reference.
        """
        baseline = cls._newest_common_commit(source_db, target_db)
        old_tree = _tree_from_commit(baseline) if baseline is not None else None

        hashes: list[str] = []
        seen: set[str] = set()

        def _add(chunk_hashes) -> None:
            for chunk_hash in chunk_hashes:
                if chunk_hash not in seen:
                    seen.add(chunk_hash)
                    hashes.append(chunk_hash)

        used_merkle = old_tree is not None
        for commit in commits:
            new_tree = (
                _tree_from_commit(source_db.get_commit(commit["commit_hash"]))
                if used_merkle
                else None
            )
            if new_tree is not None:
                _add(compute_delta_by_set(old_tree, new_tree)["added"])
            else:
                used_merkle = False
                _add(source_db.get_commit_chunk_hashes(commit["commit_hash"]))
        return hashes, used_merkle

    @staticmethod
    def _file_chunk_mappings(source_db: IndexDB, commit_hash: str) -> list[dict[str, Any]]:
        """A commit's chunk refs, shaped for save_commit()."""
        return [
            {
                "file_path": r["file_path"],
                "chunk_hash": r["chunk_hash"],
                "chunk_offset": r.get("chunk_offset", 0),
                "chunk_length": r.get("chunk_length", 0),
                "chunk_order": r.get("chunk_order", 0),
            }
            for r in source_db.get_commit_chunk_refs(commit_hash)
        ]

    @classmethod
    def push(
        cls,
        remote_path: str | Path,
        local_store: LocalStore,
        local_db: IndexDB,
    ) -> dict[str, Any]:
        """Copy commits and chunks the remote is missing. Creates the remote if needed.

        Returns a stats dict.
        """
        remote_store, remote_db = cls.init_remote(remote_path)
        try:
            return cls._transfer(local_store, local_db, remote_store, remote_db, "push")
        finally:
            remote_db.close()

    @classmethod
    def pull(
        cls,
        remote_path: str | Path,
        local_store: LocalStore,
        local_db: IndexDB,
    ) -> dict[str, Any]:
        """Copy commits and chunks we're missing from an existing remote.

        Doesn't touch the working tree. Returns a stats dict.
        """
        bt_dir, objects_dir, db_path = cls._resolve_remote_paths(remote_path)
        if not objects_dir.is_dir() or not db_path.is_file():
            raise FileNotFoundError(f"no blobtrack repository at {bt_dir}")

        remote_store = LocalStore(objects_dir)
        remote_db = IndexDB(db_path)
        try:
            return cls._transfer(remote_store, remote_db, local_store, local_db, "pull")
        finally:
            remote_db.close()

    @classmethod
    def _transfer(
        cls,
        source_store: LocalStore,
        source_db: IndexDB,
        target_store: LocalStore,
        target_db: IndexDB,
        direction: str,
    ) -> dict[str, Any]:
        """Copy the commits ``target`` is missing, and the chunks they need."""
        commits = cls._missing_commits(source_db, target_db)
        chunk_hashes, used_merkle = (
            cls._delta_chunk_hashes(source_db, target_db, commits) if commits else ([], False)
        )

        transferred_chunks = 0
        transferred_bytes = 0
        skipped_chunks = 0

        for chunk_hash in chunk_hashes:
            if target_store.has_chunk(chunk_hash):
                skipped_chunks += 1
                continue
            if not source_store.has_chunk(chunk_hash):
                where = "local" if direction == "push" else "remote"
                raise FileNotFoundError(
                    f"cannot {direction}: chunk {chunk_hash[:12]} is referenced by a "
                    f"commit but missing from the {where} object store (run 'blob fsck')"
                )

            chunk_data = source_store.retrieve_chunk(chunk_hash, verify=True)
            target_store.store_chunk(chunk_hash, chunk_data)
            transferred_chunks += 1
            transferred_bytes += len(chunk_data)

            meta = source_db.get_chunk(chunk_hash) or {}
            target_db.record_chunk(
                chunk_hash=chunk_hash,
                size_uncompressed=meta.get("size_uncompressed", 0),
                size_compressed=meta.get("size_compressed", len(chunk_data)),
            )

        # Oldest first, so parents land before children.
        commits_synced = 0
        for commit in commits:
            c_hash = commit["commit_hash"]
            if target_db.get_commit(c_hash) is not None:
                continue
            target_db.save_commit(
                commit_hash=c_hash,
                message=commit["message"],
                parent_hash=commit.get("parent_hash"),
                author=commit.get("author"),
                timestamp=commit.get("timestamp"),
                merkle_root_hash=commit.get("merkle_root_hash"),
                tree_data=source_db.get_commit(c_hash).get("tree_data"),
                file_chunk_mappings=cls._file_chunk_mappings(source_db, c_hash),
                parents=source_db.get_commit_parents(c_hash),
            )
            commits_synced += 1

        return {
            "transferred_chunks": transferred_chunks,
            "transferred_bytes": transferred_bytes,
            "skipped_chunks": skipped_chunks,
            "commits_synced": commits_synced,
            "used_merkle_delta": used_merkle,
        }
