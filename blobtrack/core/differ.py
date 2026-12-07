"""Compare commits: chunk-level deltas between Merkle trees, and file-level
changes between two snapshots."""

from dataclasses import dataclass

from .merkle_tree import MerkleNode, collect_leaf_hashes

# A snapshot maps each file path to its ordered chunks as (chunk_hash, length).
Snapshot = dict[str, list[tuple[str, int]]]


def compute_delta(old_tree: MerkleNode | None, new_tree: MerkleNode | None) -> dict[str, list[str]]:
    """Positional diff: walk both trees together, skipping matching subtrees.

    Returns ``{"added": [...], "removed": [...], "unchanged": [...]}``.

    Only accurate when both trees have the same shape. An inserted chunk shifts
    everything after it and makes those chunks look changed, so the commands
    use compute_delta_by_set() instead.
    """
    added: list[str] = []
    removed: list[str] = []
    unchanged: list[str] = []

    def _walk(old_node: MerkleNode | None, new_node: MerkleNode | None) -> None:
        if old_node is None and new_node is None:
            return

        if old_node is None:
            added.extend(collect_leaf_hashes(new_node))
            return

        if new_node is None:
            removed.extend(collect_leaf_hashes(old_node))
            return

        # Same hash means the whole subtree is identical.
        if old_node.hash == new_node.hash:
            unchanged.extend(collect_leaf_hashes(new_node))
            return

        # Reached a leaf: this chunk was replaced.
        if old_node.is_leaf or new_node.is_leaf:
            removed.append(old_node.hash)
            added.append(new_node.hash)
            return

        _walk(old_node.left, new_node.left)
        _walk(old_node.right, new_node.right)

    _walk(old_tree, new_tree)
    return {"added": added, "removed": removed, "unchanged": unchanged}


def compute_delta_by_set(
    old_tree: MerkleNode | None, new_tree: MerkleNode | None
) -> dict[str, list[str]]:
    """Diff two trees by comparing their sets of leaf hashes.

    Ignores position, so chunks that moved because of an insertion count as
    unchanged. Used by commit, push and pull. Returns sorted lists under
    ``"added"``, ``"removed"`` and ``"unchanged"``.
    """
    old_hashes: set[str] = set(collect_leaf_hashes(old_tree))
    new_hashes: set[str] = set(collect_leaf_hashes(new_tree))

    return {
        "added": sorted(new_hashes - old_hashes),
        "removed": sorted(old_hashes - new_hashes),
        "unchanged": sorted(old_hashes & new_hashes),
    }


@dataclass
class FileChange:
    """One file's change between two snapshots.

    ``kind`` is "added", "removed", "modified" or "renamed". For "renamed",
    ``old_path`` is the previous name and the contents are identical.
    ``chunks_new`` and ``bytes_new`` count this file's chunks that appear
    nowhere in the old snapshot.
    """

    kind: str
    path: str
    old_size: int = 0
    new_size: int = 0
    chunks_total: int = 0
    chunks_new: int = 0
    bytes_new: int = 0
    old_path: str | None = None


@dataclass
class SnapshotDiff:
    """All file changes, plus totals counted once per unique chunk."""

    changes: list[FileChange]
    new_bytes: int  # unique chunks in ``new`` that ``old`` doesn't have
    total_bytes: int  # all unique chunks in ``new``

    @property
    def reused_fraction(self) -> float:
        if self.total_bytes == 0:
            return 1.0
        return 1 - self.new_bytes / self.total_bytes


def _size(chunks: list[tuple[str, int]]) -> int:
    return sum(length for _, length in chunks)


def diff_snapshots(old: Snapshot, new: Snapshot) -> SnapshotDiff:
    """Compare two snapshots file by file.

    A file present in both with a different chunk list is "modified". A file
    that disappeared and reappeared under another name with exactly the same
    chunks is "renamed". A chunk counts as new only if the old snapshot has it
    in no file at all, so data that moved between files counts as reused.
    """
    old_hashes = {h for chunks in old.values() for h, _ in chunks}

    removed = set(old) - set(new)
    added = set(new) - set(old)
    changes: list[FileChange] = []

    # Exact renames: pair each added file with a removed file of identical content.
    by_content: dict[tuple, list[str]] = {}
    for path in sorted(removed):
        by_content.setdefault(tuple(old[path]), []).append(path)
    for path in sorted(added):
        candidates = by_content.get(tuple(new[path]))
        if candidates:
            source = candidates.pop(0)
            removed.discard(source)
            added.discard(path)
            size = _size(new[path])
            changes.append(
                FileChange(
                    "renamed",
                    path,
                    old_size=size,
                    new_size=size,
                    chunks_total=len(new[path]),
                    old_path=source,
                )
            )

    for path in sorted(set(old) & set(new)):
        if old[path] == new[path]:
            continue
        fresh = [(h, n) for h, n in new[path] if h not in old_hashes]
        changes.append(
            FileChange(
                "modified",
                path,
                old_size=_size(old[path]),
                new_size=_size(new[path]),
                chunks_total=len(new[path]),
                chunks_new=len(fresh),
                bytes_new=_size(fresh),
            )
        )

    for path in sorted(added):
        fresh = [(h, n) for h, n in new[path] if h not in old_hashes]
        changes.append(
            FileChange(
                "added",
                path,
                new_size=_size(new[path]),
                chunks_total=len(new[path]),
                chunks_new=len(fresh),
                bytes_new=_size(fresh),
            )
        )

    for path in sorted(removed):
        changes.append(FileChange("removed", path, old_size=_size(old[path])))

    changes.sort(key=lambda c: c.path)

    unique_new: dict[str, int] = {}
    for chunks in new.values():
        for h, n in chunks:
            unique_new[h] = n
    new_bytes = sum(n for h, n in unique_new.items() if h not in old_hashes)
    return SnapshotDiff(changes, new_bytes=new_bytes, total_bytes=sum(unique_new.values()))
