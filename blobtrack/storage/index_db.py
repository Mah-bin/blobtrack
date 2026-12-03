"""The SQLite database in ``.blobtrack/index.db``.

Tables:
    files           currently tracked paths
    commits         commit metadata and serialized Merkle tree
    commit_parents  every parent of every commit (merges have two)
    chunks          chunk sizes
    chunk_refs      which chunks make up each file in each commit, in order
    refs            branch heads
    config          small settings, e.g. the current branch
    repo_meta       chunker settings the repository was created with
    chunk_cache     chunk boundaries keyed by whole-file hash

Tables are created with IF NOT EXISTS, so older repositories pick up new
tables when opened.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

DEFAULT_BRANCH = "main"
BRANCH_PREFIX = "refs/heads/"
HEAD_CONFIG_KEY = "HEAD"


def chunker_signature() -> dict[str, Any]:
    """Chunker id and size limits. A repository only works with matching values."""
    from blobtrack.core.chunker import (
        AVG_CHUNK_SIZE,
        CHUNKER_ID,
        MAX_CHUNK_SIZE,
        MIN_CHUNK_SIZE,
    )

    return {
        "chunker_id": CHUNKER_ID,
        "min_chunk_size": MIN_CHUNK_SIZE,
        "avg_chunk_size": AVG_CHUNK_SIZE,
        "max_chunk_size": MAX_CHUNK_SIZE,
    }


class FormatMismatchError(RuntimeError):
    """The repository was created with different chunker settings."""


def init_db(db_path: str | Path) -> IndexDB:
    """Open (creating if needed) the database at ``db_path``."""
    return IndexDB(db_path)


def branch_ref_name(branch: str) -> str:
    """``"main"`` -> ``"refs/heads/main"``."""
    return branch if branch.startswith(BRANCH_PREFIX) else f"{BRANCH_PREFIX}{branch}"


def short_branch_name(ref_name: str) -> str:
    """``"refs/heads/main"`` -> ``"main"``."""
    return ref_name[len(BRANCH_PREFIX) :] if ref_name.startswith(BRANCH_PREFIX) else ref_name


class IndexDB:
    """Access to the repository database."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self.init_db()

    def _get_connection(self) -> sqlite3.Connection:
        """Open the connection on first use (WAL, foreign keys on)."""
        if self._conn is None:
            self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
        return self._conn

    def init_db(self) -> None:
        """Create any missing tables and indexes."""
        conn = self._get_connection()
        with conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT UNIQUE NOT NULL,
                    file_hash TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    last_modified REAL,
                    status TEXT DEFAULT 'tracked',
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS commits (
                    commit_hash TEXT PRIMARY KEY,
                    parent_hash TEXT,
                    message TEXT NOT NULL,
                    author TEXT,
                    timestamp REAL NOT NULL,
                    merkle_root_hash TEXT,
                    tree_data TEXT
                );

                CREATE TABLE IF NOT EXISTS chunks (
                    chunk_hash TEXT PRIMARY KEY,
                    size_uncompressed INTEGER DEFAULT 0,
                    size_compressed INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS chunk_refs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    commit_hash TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    chunk_hash TEXT NOT NULL,
                    chunk_offset INTEGER DEFAULT 0,
                    chunk_length INTEGER DEFAULT 0,
                    chunk_order INTEGER DEFAULT 0,
                    FOREIGN KEY (commit_hash) REFERENCES commits (commit_hash) ON DELETE CASCADE,
                    FOREIGN KEY (chunk_hash) REFERENCES chunks (chunk_hash) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS refs (
                    ref_name TEXT PRIMARY KEY,
                    commit_hash TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS config (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS commit_parents (
                    commit_hash TEXT NOT NULL,
                    parent_hash TEXT NOT NULL,
                    ordinal INTEGER NOT NULL,
                    PRIMARY KEY (commit_hash, ordinal),
                    FOREIGN KEY (commit_hash) REFERENCES commits (commit_hash) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS repo_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );

                CREATE TABLE IF NOT EXISTS chunk_cache (
                    file_hash TEXT PRIMARY KEY,
                    chunk_hashes TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                CREATE INDEX IF NOT EXISTS idx_chunk_refs_commit ON chunk_refs(commit_hash);
                CREATE INDEX IF NOT EXISTS idx_chunk_refs_chunk ON chunk_refs(chunk_hash);
                CREATE INDEX IF NOT EXISTS idx_chunk_refs_file ON chunk_refs(file_path);
                CREATE INDEX IF NOT EXISTS idx_commits_timestamp ON commits(timestamp DESC);
                CREATE INDEX IF NOT EXISTS idx_commit_parents_parent ON commit_parents(parent_hash);
                """
            )

    # --- Files ---

    def register_file(
        self,
        path: str,
        file_hash: str,
        size: int,
        last_modified: float | None = None,
        status: str = "tracked",
    ) -> None:
        """Register or update a tracked file entry."""
        norm_path = str(Path(path).as_posix())
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO files (path, file_hash, size, last_modified, status, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(path) DO UPDATE SET
                    file_hash = excluded.file_hash,
                    size = excluded.size,
                    last_modified = excluded.last_modified,
                    status = excluded.status,
                    updated_at = CURRENT_TIMESTAMP;
                """,
                (norm_path, file_hash, size, last_modified, status),
            )

    def get_file(self, path: str) -> dict[str, Any] | None:
        """Return the tracking record for ``path``, or None."""
        norm_path = str(Path(path).as_posix())
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT id, path, file_hash, size, last_modified, status, updated_at "
            "FROM files WHERE path = ?;",
            (norm_path,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def list_files(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return tracked files sorted by path, optionally filtered by status."""
        conn = self._get_connection()
        if status:
            cursor = conn.execute(
                "SELECT id, path, file_hash, size, last_modified, status, updated_at "
                "FROM files WHERE status = ? ORDER BY path ASC;",
                (status,),
            )
        else:
            cursor = conn.execute(
                "SELECT id, path, file_hash, size, last_modified, status, updated_at "
                "FROM files ORDER BY path ASC;"
            )
        return [dict(row) for row in cursor.fetchall()]

    def remove_file(self, path: str) -> bool:
        """Stop tracking ``path``. Commits that contain it are unaffected."""
        norm_path = str(Path(path).as_posix())
        conn = self._get_connection()
        with conn:
            cursor = conn.execute("DELETE FROM files WHERE path = ?;", (norm_path,))
            return cursor.rowcount > 0

    # --- Chunks ---

    def record_chunk(
        self,
        chunk_hash: str,
        size_uncompressed: int = 0,
        size_compressed: int = 0,
    ) -> None:
        """Record a chunk's sizes. Does nothing if it's already recorded."""
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO chunks (chunk_hash, size_uncompressed, size_compressed)
                VALUES (?, ?, ?);
                """,
                (chunk_hash, size_uncompressed, size_compressed),
            )

    def record_chunks(self, chunk_records: Iterable[dict[str, Any]]) -> None:
        """Record several chunks at once."""
        records = [
            (
                r["chunk_hash"],
                r.get("size_uncompressed", 0),
                r.get("size_compressed", 0),
            )
            for r in chunk_records
        ]
        if not records:
            return
        conn = self._get_connection()
        with conn:
            conn.executemany(
                """
                INSERT OR IGNORE INTO chunks (chunk_hash, size_uncompressed, size_compressed)
                VALUES (?, ?, ?);
                """,
                records,
            )

    def get_chunk(self, chunk_hash: str) -> dict[str, Any] | None:
        """Return one chunk's row, or None."""
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT chunk_hash, size_uncompressed, size_compressed, created_at "
            "FROM chunks WHERE chunk_hash = ?;",
            (chunk_hash,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def list_chunks(self) -> list[dict[str, Any]]:
        """Return every chunk row."""
        conn = self._get_connection()
        cursor = conn.execute(
            "SELECT chunk_hash, size_uncompressed, size_compressed, created_at FROM chunks;"
        )
        return [dict(row) for row in cursor.fetchall()]

    def count_chunks(self) -> int:
        """Number of chunk rows."""
        conn = self._get_connection()
        return int(conn.execute("SELECT COUNT(*) FROM chunks;").fetchone()[0])

    def count_commits(self) -> int:
        """Number of commits."""
        conn = self._get_connection()
        return int(conn.execute("SELECT COUNT(*) FROM commits;").fetchone()[0])

    def get_latest_commit_commit_hash(self) -> str | None:
        """Hash of the newest commit on any branch, or None.

        Only a fallback for repositories created before branches existed.
        """
        conn = self._get_connection()
        row = conn.execute(
            "SELECT commit_hash FROM commits ORDER BY timestamp DESC LIMIT 1;"
        ).fetchone()
        return row[0] if row and row[0] else None

    # --- Commits ---

    def save_commit(
        self,
        commit_hash: str,
        message: str,
        parent_hash: str | None = None,
        author: str | None = None,
        timestamp: float | None = None,
        merkle_root_hash: str | None = None,
        tree_data: dict | str | None = None,
        file_chunk_mappings: list[dict[str, Any]] | None = None,
        parents: list[str] | None = None,
    ) -> str:
        """Save a commit, its chunk refs and its parents in one transaction.

        ``file_chunk_mappings`` has one dict per chunk reference (file_path,
        chunk_hash, chunk_offset, chunk_length, chunk_order, sizes).
        ``parents`` takes precedence over ``parent_hash``; two parents make a
        merge commit. Returns the commit hash.
        """
        if timestamp is None:
            timestamp = time.time()

        if parents:
            parent_list = [p for p in parents if p]
        elif parent_hash:
            parent_list = [parent_hash]
        else:
            parent_list = []
        primary_parent = parent_list[0] if parent_list else None

        serialized_tree = (
            json.dumps(tree_data) if isinstance(tree_data, (dict, list)) else tree_data
        )

        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO commits (
                    commit_hash, parent_hash, message, author, timestamp,
                    merkle_root_hash, tree_data
                )
                VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    commit_hash,
                    primary_parent,
                    message,
                    author,
                    timestamp,
                    merkle_root_hash,
                    serialized_tree,
                ),
            )

            # chunk_refs has a foreign key on chunks, so insert chunks first.
            chunk_entries: list[tuple] = []
            ref_entries: list[tuple] = []
            for idx, mapping in enumerate(file_chunk_mappings or []):
                chunk_hash = mapping["chunk_hash"]
                file_path = str(Path(mapping["file_path"]).as_posix())
                chunk_offset = mapping.get("chunk_offset", 0)
                chunk_length = mapping.get("chunk_length", 0)
                chunk_order = mapping.get("chunk_order", idx)
                size_uncompressed = mapping.get("size_uncompressed", chunk_length)
                size_compressed = mapping.get("size_compressed", 0)

                chunk_entries.append((chunk_hash, size_uncompressed, size_compressed))
                ref_entries.append(
                    (
                        commit_hash,
                        file_path,
                        chunk_hash,
                        chunk_offset,
                        chunk_length,
                        chunk_order,
                    )
                )

            if chunk_entries:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO chunks (chunk_hash, size_uncompressed, size_compressed)
                    VALUES (?, ?, ?);
                    """,
                    chunk_entries,
                )
                conn.executemany(
                    """
                    INSERT INTO chunk_refs (
                        commit_hash, file_path, chunk_hash,
                        chunk_offset, chunk_length, chunk_order
                    )
                    VALUES (?, ?, ?, ?, ?, ?);
                    """,
                    ref_entries,
                )

            conn.executemany(
                """
                INSERT OR IGNORE INTO commit_parents (commit_hash, parent_hash, ordinal)
                VALUES (?, ?, ?);
                """,
                [(commit_hash, parent, ordinal) for ordinal, parent in enumerate(parent_list)],
            )

        return commit_hash

    @staticmethod
    def _row_to_commit(row: sqlite3.Row) -> dict[str, Any]:
        res = dict(row)
        if res.get("tree_data"):
            try:
                res["tree_data"] = json.loads(res["tree_data"])
            except Exception:
                pass
        return res

    def get_commit(self, commit_hash: str) -> dict[str, Any] | None:
        """Return a commit by hash, or None."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT commit_hash, parent_hash, message, author, timestamp,
                   merkle_root_hash, tree_data
            FROM commits
            WHERE commit_hash = ?;
            """,
            (commit_hash,),
        )
        row = cursor.fetchone()
        return self._row_to_commit(row) if row else None

    def get_latest_commit(self) -> dict[str, Any] | None:
        """Return the newest commit on any branch, or None."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT commit_hash, parent_hash, message, author, timestamp,
                   merkle_root_hash, tree_data
            FROM commits
            ORDER BY timestamp DESC
            LIMIT 1;
            """
        )
        row = cursor.fetchone()
        return self._row_to_commit(row) if row else None

    def list_commits(
        self, limit: int | None = None, include_tree: bool = True
    ) -> list[dict[str, Any]]:
        """Return commits newest first.

        Pass ``include_tree=False`` unless you need the Merkle trees; they can
        be megabytes each.
        """
        conn = self._get_connection()
        columns = (
            "commit_hash, parent_hash, message, author, timestamp, merkle_root_hash, tree_data"
            if include_tree
            else "commit_hash, parent_hash, message, author, timestamp, merkle_root_hash"
        )
        query = f"SELECT {columns} FROM commits ORDER BY timestamp DESC"
        if limit is not None and limit > 0:
            query += f" LIMIT {int(limit)}"

        cursor = conn.execute(query)
        commits = []
        for row in cursor.fetchall():
            item = dict(row)
            if include_tree and item.get("tree_data"):
                try:
                    item["tree_data"] = json.loads(item["tree_data"])
                except Exception:
                    pass
            commits.append(item)
        return commits

    def get_commit_chunk_refs(self, commit_hash: str) -> list[dict[str, Any]]:
        """Return a commit's chunk refs, ordered by file and position."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT id, commit_hash, file_path, chunk_hash, chunk_offset,
                   chunk_length, chunk_order
            FROM chunk_refs
            WHERE commit_hash = ?
            ORDER BY file_path ASC, chunk_order ASC;
            """,
            (commit_hash,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def get_file_chunks_for_commit(self, commit_hash: str, file_path: str) -> list[dict[str, Any]]:
        """Return one file's chunks in a commit, in order."""
        norm_path = str(Path(file_path).as_posix())
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT chunk_refs.id, chunk_refs.commit_hash, chunk_refs.file_path,
                   chunk_refs.chunk_hash, chunk_refs.chunk_offset,
                   chunk_refs.chunk_length, chunk_refs.chunk_order,
                   chunks.size_uncompressed, chunks.size_compressed
            FROM chunk_refs
            LEFT JOIN chunks ON chunk_refs.chunk_hash = chunks.chunk_hash
            WHERE chunk_refs.commit_hash = ? AND chunk_refs.file_path = ?
            ORDER BY chunk_refs.chunk_order ASC;
            """,
            (commit_hash, norm_path),
        )
        return [dict(row) for row in cursor.fetchall()]

    def get_commit_file_paths(self, commit_hash: str) -> list[str]:
        """Return the paths in a commit, sorted."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT DISTINCT file_path FROM chunk_refs
            WHERE commit_hash = ?
            ORDER BY file_path ASC;
            """,
            (commit_hash,),
        )
        return [row[0] for row in cursor.fetchall()]

    def get_commit_chunk_hashes(self, commit_hash: str) -> list[str]:
        """Return the distinct chunk hashes a commit uses, in order."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT chunk_hash, MIN(id) AS first_id
            FROM chunk_refs
            WHERE commit_hash = ?
            GROUP BY chunk_hash
            ORDER BY first_id ASC;
            """,
            (commit_hash,),
        )
        return [row[0] for row in cursor.fetchall()]

    # --- Ancestry ---

    def get_commit_parents(self, commit_hash: str) -> list[str]:
        """Return a commit's parents, falling back to ``commits.parent_hash``."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT parent_hash FROM commit_parents
            WHERE commit_hash = ?
            ORDER BY ordinal ASC;
            """,
            (commit_hash,),
        )
        parents = [row[0] for row in cursor.fetchall()]
        if parents:
            return parents

        row = conn.execute(
            "SELECT parent_hash FROM commits WHERE commit_hash = ?;", (commit_hash,)
        ).fetchone()
        if row and row[0]:
            return [row[0]]
        return []

    def is_ancestor(self, ancestor_hash: str, descendant_hash: str) -> bool:
        """Return True if ``ancestor_hash`` is in ``descendant_hash``'s history."""
        if not ancestor_hash or not descendant_hash:
            return False
        if ancestor_hash == descendant_hash:
            return True

        seen = set()
        stack = [descendant_hash]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            for parent in self.get_commit_parents(current):
                if parent == ancestor_hash:
                    return True
                stack.append(parent)
        return False

    def get_history(self, commit_hash: str) -> list[str]:
        """Return the hashes reachable from ``commit_hash``, newest first."""
        if not commit_hash:
            return []
        history: list[str] = []
        seen = set()
        stack = [commit_hash]
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            history.append(current)
            stack.extend(self.get_commit_parents(current))
        history.sort(key=lambda h: (self.get_commit(h) or {}).get("timestamp") or 0, reverse=True)
        return history

    def delete_commit(self, commit_hash: str) -> bool:
        """Delete a commit along with its chunk refs and parent rows."""
        conn = self._get_connection()
        with conn:
            cursor = conn.execute("DELETE FROM commits WHERE commit_hash = ?;", (commit_hash,))
            return cursor.rowcount > 0

    # --- Branches and config ---

    def set_ref(self, ref_name: str, commit_hash: str | None) -> None:
        """Point a ref at a commit, or clear it with None."""
        conn = self._get_connection()
        with conn:
            if commit_hash is None:
                conn.execute("DELETE FROM refs WHERE ref_name = ?;", (ref_name,))
            else:
                conn.execute(
                    """
                    INSERT INTO refs (ref_name, commit_hash, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(ref_name) DO UPDATE SET
                        commit_hash = excluded.commit_hash,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (ref_name, commit_hash),
                )

    def get_ref(self, ref_name: str) -> str | None:
        """Return the commit a ref points at, or None."""
        conn = self._get_connection()
        row = conn.execute(
            "SELECT commit_hash FROM refs WHERE ref_name = ?;", (ref_name,)
        ).fetchone()
        return row[0] if row and row[0] else None

    def list_refs(self, prefix: str | None = BRANCH_PREFIX) -> list[dict[str, Any]]:
        """Return refs sorted by name, optionally filtered by prefix."""
        conn = self._get_connection()
        if prefix:
            cursor = conn.execute(
                "SELECT ref_name, commit_hash, updated_at FROM refs "
                "WHERE ref_name LIKE ? ORDER BY ref_name ASC;",
                (f"{prefix}%",),
            )
        else:
            cursor = conn.execute(
                "SELECT ref_name, commit_hash, updated_at FROM refs ORDER BY ref_name ASC;"
            )
        return [dict(row) for row in cursor.fetchall()]

    def delete_ref(self, ref_name: str) -> bool:
        """Delete a ref. Returns True if it existed."""
        conn = self._get_connection()
        with conn:
            cursor = conn.execute("DELETE FROM refs WHERE ref_name = ?;", (ref_name,))
            return cursor.rowcount > 0

    def set_config(self, key: str, value: str) -> None:
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO config (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """,
                (key, value),
            )

    def get_config(self, key: str, default: str | None = None) -> str | None:
        conn = self._get_connection()
        row = conn.execute("SELECT value FROM config WHERE key = ?;", (key,)).fetchone()
        return row[0] if row and row[0] is not None else default

    def get_current_branch(self) -> str:
        """Return the current branch name (default ``main``)."""
        return self.get_config(HEAD_CONFIG_KEY, branch_ref_name(DEFAULT_BRANCH)) or (
            branch_ref_name(DEFAULT_BRANCH)
        )

    def set_current_branch(self, branch: str) -> None:
        self.set_config(HEAD_CONFIG_KEY, branch_ref_name(branch))

    def get_branch_head(self, branch: str) -> str | None:
        return self.get_ref(branch_ref_name(branch))

    def set_branch_head(self, branch: str, commit_hash: str | None) -> None:
        self.set_ref(branch_ref_name(branch), commit_hash)

    def list_branches(self) -> list[dict[str, Any]]:
        """Return branches as ``{"name", "commit_hash"}`` dicts."""
        return [
            {"name": short_branch_name(r["ref_name"]), "commit_hash": r["commit_hash"]}
            for r in self.list_refs(BRANCH_PREFIX)
        ]

    # --- Repository format ---

    def set_meta(self, key: str, value: str) -> None:
        """Set a ``repo_meta`` value."""
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO repo_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """,
                (key, value),
            )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        conn = self._get_connection()
        row = conn.execute(
            "SELECT value FROM repo_meta WHERE key = ?;", (key,)
        ).fetchone()
        return row[0] if row and row[0] is not None else default

    def record_format_signature(self, signature: dict[str, Any] | None = None) -> None:
        """Store the chunker settings in ``repo_meta``."""
        if signature is None:
            signature = chunker_signature()

        existing = self.get_meta("chunker_id")
        if existing is not None:
            return

        self.set_meta("chunker_id", str(signature["chunker_id"]))
        self.set_meta("min_chunk_size", str(signature["min_chunk_size"]))
        self.set_meta("avg_chunk_size", str(signature["avg_chunk_size"]))
        self.set_meta("max_chunk_size", str(signature["max_chunk_size"]))
        self.set_meta("format_version", "1")

    def verify_format_signature(self) -> None:
        """Raise FormatMismatchError if the repository's chunker settings differ from ours.

        Repositories without recorded settings predate this check and always
        used the current values, so they're stamped with them.
        """
        current = chunker_signature()

        recorded_id = self.get_meta("chunker_id")
        if recorded_id is None:
            self.record_format_signature(current)
            return

        differences = []
        if recorded_id != current["chunker_id"]:
            differences.append(f"chunker '{recorded_id}' vs '{current['chunker_id']}'")

        for key in ("min_chunk_size", "avg_chunk_size", "max_chunk_size"):
            recorded = self.get_meta(key)
            if recorded is None:
                continue
            if int(recorded) != current[key]:
                differences.append(
                    f"{key} {int(recorded)} vs {current[key]}"
                )

        if differences:
            raise FormatMismatchError(
                "repository chunking format does not match this build:\n  "
                + "\n  ".join(differences)
                + "\n\nRefusing to operate. Chunk boundaries determine chunk "
                "hashes, so writing to a repository created with different "
                "chunk sizes would make its history unverifiable. Use the "
                "matching blobtrack version, or re-initialise the repository."
            )

    # --- Chunk boundary cache ---
    # Chunking is deterministic, so boundaries keyed by the whole-file hash let
    # commit skip chunking for content it has seen before.

    def get_cached_chunks(self, file_hash: str) -> list[dict] | None:
        """Return cached ``{"hash", "offset", "length"}`` dicts for a file hash, or None."""
        conn = self._get_connection()
        row = conn.execute(
            "SELECT chunk_hashes FROM chunk_cache WHERE file_hash = ?;",
            (file_hash,),
        ).fetchone()
        if not row or not row[0]:
            return None
        try:
            payload = json.loads(row[0])
        except Exception:
            return None
        if not isinstance(payload, list) or not payload:
            return None
        return payload

    def set_cached_chunks(
        self,
        file_hash: str,
        chunks: list[dict],
        file_size: int,
    ) -> None:
        """Cache the chunk boundaries for a file hash."""
        if not chunks:
            return
        payload = [
            {
                "hash": c["hash"],
                "offset": c["offset"],
                "length": c["length"],
            }
            for c in chunks
        ]
        conn = self._get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO chunk_cache
                    (file_hash, chunk_hashes, file_size, chunk_count, created_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(file_hash) DO UPDATE SET
                    chunk_hashes = excluded.chunk_hashes,
                    file_size = excluded.file_size,
                    chunk_count = excluded.chunk_count;
                """,
                (file_hash, json.dumps(payload), file_size, len(payload)),
            )

    def count_cached_chunks(self) -> int:
        conn = self._get_connection()
        return int(conn.execute("SELECT COUNT(*) FROM chunk_cache;").fetchone()[0])

    def clear_chunk_cache(self) -> int:
        """Empty the boundary cache. Returns the number of rows removed."""
        conn = self._get_connection()
        with conn:
            return conn.execute("DELETE FROM chunk_cache;").rowcount

    # --- Garbage collection ---

    def get_active_chunk_hashes(self) -> set[str]:
        """Return every chunk hash used by any commit."""
        conn = self._get_connection()
        cursor = conn.execute("SELECT DISTINCT chunk_hash FROM chunk_refs;")
        return {row[0] for row in cursor.fetchall()}

    def get_orphan_chunks(self) -> list[str]:
        """Return recorded chunks no commit uses."""
        conn = self._get_connection()
        cursor = conn.execute(
            """
            SELECT c.chunk_hash
            FROM chunks c
            LEFT JOIN chunk_refs r ON c.chunk_hash = r.chunk_hash
            WHERE r.chunk_hash IS NULL;
            """
        )
        return [row[0] for row in cursor.fetchall()]

    def delete_chunk_records(self, chunk_hashes: Iterable[str]) -> int:
        """Delete chunk rows. Returns the number removed."""
        hash_list = list(chunk_hashes)
        if not hash_list:
            return 0
        conn = self._get_connection()
        with conn:
            placeholders = ",".join("?" for _ in hash_list)
            cursor = conn.execute(
                f"DELETE FROM chunks WHERE chunk_hash IN ({placeholders});",
                hash_list,
            )
            return cursor.rowcount

    # --- Connection ---

    def close(self) -> None:
        """Close the SQLite connection."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> IndexDB:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()
