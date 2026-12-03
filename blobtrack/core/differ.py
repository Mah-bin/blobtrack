"""Compare two Merkle trees to find added, removed and unchanged chunks."""

from .merkle_tree import MerkleNode, collect_leaf_hashes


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
