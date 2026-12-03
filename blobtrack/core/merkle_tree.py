"""Merkle trees over chunk hashes.

A commit's tree covers every chunk of every tracked file, so its root hash
identifies the exact state of the repository.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


class MerkleNode:
    """A tree node. Leaves hold a chunk hash; internal nodes hash their children."""

    __slots__ = ("hash", "left", "right", "is_leaf")

    def __init__(
        self,
        hash_val: str,
        left: MerkleNode | None = None,
        right: MerkleNode | None = None,
        is_leaf: bool = False,
    ):
        self.hash = hash_val
        self.left = left
        self.right = right
        self.is_leaf = is_leaf

    def __repr__(self) -> str:
        kind = "leaf" if self.is_leaf else "node"
        return f"<MerkleNode {kind} hash={self.hash[:10]}...>"

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, MerkleNode):
            return NotImplemented
        return self.hash == other.hash and self.is_leaf == other.is_leaf


def _combine_hashes(left_hash: str, right_hash: str) -> str:
    """Parent hash: SHA-256 of the two child hashes concatenated."""
    combined = (left_hash + right_hash).encode("utf-8")
    return hashlib.sha256(combined).hexdigest()


def build_tree(chunk_hashes: list[str]) -> MerkleNode | None:
    """Build a tree from chunk hashes in order and return its root.

    Returns None for an empty list. On levels with an odd number of nodes the
    last node is carried up unchanged; pairing it with a copy of itself would
    make its chunk appear twice in collect_leaf_hashes().
    """
    if not chunk_hashes:
        return None

    level: list[MerkleNode] = [MerkleNode(hash_val=h, is_leaf=True) for h in chunk_hashes]

    if len(level) == 1:
        return level[0]

    while len(level) > 1:
        next_level: list[MerkleNode] = []
        i = 0
        while i < len(level):
            if i + 1 < len(level):
                left, right = level[i], level[i + 1]
                parent_hash = _combine_hashes(left.hash, right.hash)
                next_level.append(MerkleNode(hash_val=parent_hash, left=left, right=right))
                i += 2
            else:
                # Odd one out: carry it up as is.
                next_level.append(level[i])
                i += 1
        level = next_level

    return level[0]


def serialize_tree(root: MerkleNode | None) -> str:
    """Serialize a tree to JSON."""

    def _to_dict(node: MerkleNode | None) -> dict[str, Any] | None:
        if node is None:
            return None
        return {
            "hash": node.hash,
            "is_leaf": node.is_leaf,
            "left": _to_dict(node.left),
            "right": _to_dict(node.right),
        }

    return json.dumps(_to_dict(root))


def deserialize_tree(data: str) -> MerkleNode | None:
    """Rebuild a tree from serialize_tree() output."""

    def _from_dict(d: dict[str, Any] | None) -> MerkleNode | None:
        if d is None:
            return None
        return MerkleNode(
            hash_val=d["hash"],
            left=_from_dict(d.get("left")),
            right=_from_dict(d.get("right")),
            is_leaf=d["is_leaf"],
        )

    return _from_dict(json.loads(data))


def collect_leaf_hashes(root: MerkleNode | None) -> list[str]:
    """Return the chunk hashes under ``root``, left to right."""
    if root is None:
        return []
    if root.is_leaf:
        return [root.hash]
    return collect_leaf_hashes(root.left) + collect_leaf_hashes(root.right)
