"""Tests for `blob diff` and the snapshot comparison behind it."""

import json

import pytest

from blobtrack.cli.commands import (
    cmd_add,
    cmd_branch,
    cmd_commit,
    cmd_diff,
    cmd_init,
    cmd_merge,
    cmd_rm,
    cmd_switch,
)
from blobtrack.core.differ import diff_snapshots
from blobtrack.storage.index_db import IndexDB

# --- diff_snapshots: pure comparisons, no repository ---


def _kinds(result):
    return {(c.kind, c.path) for c in result.changes}


class TestDiffSnapshots:
    def test_identical_snapshots_have_no_changes(self):
        snap = {"a.bin": [("h1", 10), ("h2", 20)]}
        result = diff_snapshots(snap, dict(snap))
        assert result.changes == []
        assert result.new_bytes == 0
        assert result.reused_fraction == 1.0

    def test_added_removed_and_modified(self):
        old = {"keep.bin": [("k", 5)], "gone.bin": [("g", 7)], "edit.bin": [("e1", 10), ("e2", 10)]}
        new = {"keep.bin": [("k", 5)], "new.bin": [("n", 3)], "edit.bin": [("e1", 10), ("e3", 12)]}
        result = diff_snapshots(old, new)

        assert _kinds(result) == {
            ("removed", "gone.bin"),
            ("added", "new.bin"),
            ("modified", "edit.bin"),
        }
        edit = next(c for c in result.changes if c.path == "edit.bin")
        assert (edit.old_size, edit.new_size) == (20, 22)
        assert (edit.chunks_new, edit.chunks_total, edit.bytes_new) == (1, 2, 12)
        assert result.new_bytes == 12 + 3

    def test_exact_rename_is_detected(self):
        old = {"a.bin": [("x", 100), ("y", 50)]}
        new = {"b.bin": [("x", 100), ("y", 50)]}
        result = diff_snapshots(old, new)

        assert len(result.changes) == 1
        change = result.changes[0]
        assert (change.kind, change.old_path, change.path) == ("renamed", "a.bin", "b.bin")
        assert result.new_bytes == 0

    def test_rename_plus_edit_is_reported_as_remove_and_add(self):
        old = {"a.bin": [("x", 100)]}
        new = {"b.bin": [("x", 100), ("z", 5)]}
        assert _kinds(diff_snapshots(old, new)) == {("removed", "a.bin"), ("added", "b.bin")}

    def test_chunk_moved_between_files_is_not_new(self):
        old = {"a.bin": [("shared", 40), ("a_only", 10)]}
        new = {"a.bin": [("a_only", 10)], "b.bin": [("shared", 40)]}
        result = diff_snapshots(old, new)

        added = next(c for c in result.changes if c.path == "b.bin")
        assert added.kind == "added"
        assert (added.chunks_new, added.bytes_new) == (0, 0)
        assert result.new_bytes == 0

    def test_repeated_chunks_count_toward_size_but_once_toward_new_data(self):
        old = {}
        new = {"zeros.bin": [("z", 8), ("z", 8), ("z", 8)]}
        result = diff_snapshots(old, new)

        change = result.changes[0]
        assert (change.kind, change.new_size, change.chunks_total) == ("added", 24, 3)
        assert result.new_bytes == 8
        assert result.total_bytes == 8

    def test_reordered_chunks_are_modified_but_add_no_data(self):
        old = {"a.bin": [("p", 1), ("q", 2)]}
        new = {"a.bin": [("q", 2), ("p", 1)]}
        result = diff_snapshots(old, new)

        assert _kinds(result) == {("modified", "a.bin")}
        assert result.changes[0].chunks_new == 0
        assert result.new_bytes == 0

    def test_empty_old_snapshot_means_everything_is_added(self):
        new = {"a.bin": [("a", 3)], "b.bin": [("b", 4)]}
        result = diff_snapshots({}, new)
        assert _kinds(result) == {("added", "a.bin"), ("added", "b.bin")}
        assert result.reused_fraction == 0.0


# --- cmd_diff on real repositories ---


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    cmd_init(cwd=root)
    monkeypatch.chdir(root)
    return root


def _commit(repo, message, files):
    for name, data in files.items():
        (repo / name).write_bytes(data)
        cmd_add(name)
    cmd_commit(message)
    with IndexDB(repo / ".blobtrack" / "index.db") as db:
        return db.get_branch_head("main")


def _json_diff(capsys, *refs):
    capsys.readouterr()
    cmd_diff(*refs, as_json=True)
    return json.loads(capsys.readouterr().out)


class TestDiffCommand:
    def test_two_commits(self, repo, capsys):
        first = _commit(repo, "v1", {"a.bin": b"a" * 5000, "b.bin": b"b" * 3000})
        second = _commit(repo, "v2", {"a.bin": b"A" * 5000, "c.bin": b"c" * 100})

        out = _json_diff(capsys, first, second)
        kinds = {(c["kind"], c["path"]) for c in out["changes"]}
        # b.bin is still tracked and unchanged, so it doesn't appear.
        assert kinds == {("modified", "a.bin"), ("added", "c.bin")}
        assert out["old"] == first and out["new"] == second

    def test_one_reference_compares_with_parent(self, repo, capsys):
        _commit(repo, "v1", {"a.bin": b"1" * 2000})
        second = _commit(repo, "v2", {"a.bin": b"2" * 2000})

        out = _json_diff(capsys, second[:8])
        assert out["new"] == second
        assert [(c["kind"], c["path"]) for c in out["changes"]] == [("modified", "a.bin")]

    def test_no_references_uses_current_branch(self, repo, capsys):
        _commit(repo, "v1", {"a.bin": b"1" * 2000})
        second = _commit(repo, "v2", {"b.bin": b"2" * 2000})

        out = _json_diff(capsys)
        assert out["new"] == second
        assert [(c["kind"], c["path"]) for c in out["changes"]] == [("added", "b.bin")]

    def test_first_commit_shows_everything_added(self, repo, capsys):
        first = _commit(repo, "v1", {"a.bin": b"1" * 2000, "b.bin": b"2" * 10})

        out = _json_diff(capsys, first)
        assert out["old"] is None
        assert {c["kind"] for c in out["changes"]} == {"added"}

    def test_branch_names_work(self, repo, capsys):
        _commit(repo, "base", {"a.bin": b"base" * 500})
        cmd_branch("feature")
        cmd_switch("feature")
        _commit(repo, "feature work", {"f.bin": b"f" * 300})

        out = _json_diff(capsys, "main", "feature")
        assert [(c["kind"], c["path"]) for c in out["changes"]] == [("added", "f.bin")]

    def test_removed_file(self, repo, capsys):
        _commit(repo, "v1", {"a.bin": b"a" * 100, "b.bin": b"b" * 100})
        (repo / "b.bin").unlink()
        cmd_rm("b.bin")
        cmd_commit("drop b")

        out = _json_diff(capsys)
        assert [(c["kind"], c["path"]) for c in out["changes"]] == [("removed", "b.bin")]

    def test_merge_commit_compares_with_first_parent(self, repo, capsys):
        _commit(repo, "base", {"a.bin": b"a" * 100})
        cmd_branch("feature")
        _commit(repo, "main work", {"m.bin": b"m" * 100})
        cmd_switch("feature")
        _commit(repo, "feature work", {"f.bin": b"f" * 100})
        cmd_switch("main")
        cmd_merge("feature")

        out = _json_diff(capsys)
        # m.bin was already on main; f.bin arrives with the merge.
        assert [(c["kind"], c["path"]) for c in out["changes"]] == [("added", "f.bin")]

    def test_identical_commits_say_no_differences(self, repo, capsys):
        first = _commit(repo, "v1", {"a.bin": b"x" * 100})
        cmd_commit("same again")

        capsys.readouterr()
        cmd_diff(first, "main")
        assert "No differences" in capsys.readouterr().out

    def test_text_output_lists_changes(self, repo, capsys):
        _commit(repo, "v1", {"a.bin": b"1" * 2000})
        _commit(repo, "v2", {"a.bin": b"2" * 2000, "notes.txt": b"hi"})

        capsys.readouterr()
        cmd_diff()
        out = capsys.readouterr().out
        assert "modified" in out and "a.bin" in out
        assert "added" in out and "notes.txt" in out
        assert "2 file(s) changed" in out

    def test_paths_with_brackets_print_literally(self, repo, capsys):
        _commit(repo, "v1", {"[draft].bin": b"1" * 100})
        _commit(repo, "v2", {"[draft].bin": b"2" * 100})

        capsys.readouterr()
        cmd_diff()
        assert "[draft].bin" in capsys.readouterr().out

    def test_unknown_reference_fails(self, repo, capsys):
        _commit(repo, "v1", {"a.bin": b"1" * 100})
        with pytest.raises(SystemExit) as exc:
            cmd_diff("doesnotexist")
        assert exc.value.code == 1
        assert "commit not found" in capsys.readouterr().err

    def test_empty_repository_fails_cleanly(self, repo, capsys):
        with pytest.raises(SystemExit) as exc:
            cmd_diff()
        assert exc.value.code == 1
        assert "has no commits" in capsys.readouterr().err
