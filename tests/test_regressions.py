"""Regression tests for bugs found in review.

- push/pull sending several commits at once skipped chunks used only by the
  commits in between
- merge dropped repeated chunks inside a file
- add didn't fill the chunk boundary cache, so commit chunked new files twice
- push/pull saved commits without their Merkle tree
- rm of an untracked file exited without saying why
"""

import pytest

from blobtrack.cli.commands import (
    cmd_add,
    cmd_branch,
    cmd_checkout,
    cmd_commit,
    cmd_init,
    cmd_merge,
    cmd_pull,
    cmd_push,
    cmd_rm,
    cmd_switch,
)
from blobtrack.core.chunker import MIN_CHUNK_SIZE
from blobtrack.storage.index_db import IndexDB
from blobtrack.storage.local_store import LocalStore


def _init(path):
    path.mkdir(parents=True, exist_ok=True)
    cmd_init(cwd=path)
    return path


def _db(repo):
    return IndexDB(repo / ".blobtrack" / "index.db")


def _missing_chunks(repo):
    """Chunks referenced by any commit in ``repo`` that aren't stored there."""
    store = LocalStore(repo / ".blobtrack" / "objects")
    with _db(repo) as db:
        return [h for h in db.get_active_chunk_hashes() if not store.has_chunk(h)]


def _three_commits(repo):
    """Commit A, B, C to f.bin, where B's content appears in no other commit."""
    hashes = []
    for letter in b"ABC":
        (repo / "f.bin").write_bytes(bytes([letter]) * 6000)
        cmd_add("f.bin")
        cmd_commit(f"v{chr(letter)}")
        with _db(repo) as db:
            hashes.append(db.get_branch_head("main"))
    return hashes


class TestSyncSendsEveryCommitsChunks:
    def test_push_of_several_commits_sends_intermediate_chunks(self, tmp_path, monkeypatch):
        local = _init(tmp_path / "local")
        remote = tmp_path / "remote"
        monkeypatch.chdir(local)

        (local / "f.bin").write_bytes(b"0" * 6000)
        cmd_add("f.bin")
        cmd_commit("base")
        cmd_push(str(remote))

        _, middle, _ = _three_commits(local)
        cmd_push(str(remote))

        assert _missing_chunks(remote) == []

        # The middle commit must be restorable from the remote alone.
        monkeypatch.chdir(remote)
        cmd_checkout(middle)
        assert (remote / "f.bin").read_bytes() == b"B" * 6000

    def test_pull_of_several_commits_fetches_intermediate_chunks(self, tmp_path, monkeypatch):
        origin = _init(tmp_path / "origin")
        clone = _init(tmp_path / "clone")
        monkeypatch.chdir(origin)

        (origin / "f.bin").write_bytes(b"0" * 6000)
        cmd_add("f.bin")
        cmd_commit("base")
        monkeypatch.chdir(clone)
        cmd_pull(str(origin))

        monkeypatch.chdir(origin)
        _, middle, _ = _three_commits(origin)
        monkeypatch.chdir(clone)
        cmd_pull(str(origin))

        assert _missing_chunks(clone) == []
        cmd_checkout(middle)
        assert (clone / "f.bin").read_bytes() == b"B" * 6000


class TestSyncCopiesTrees:
    def test_pushed_commits_keep_their_merkle_tree(self, tmp_path, monkeypatch):
        local = _init(tmp_path / "local")
        remote = tmp_path / "remote"
        monkeypatch.chdir(local)
        _three_commits(local)
        cmd_push(str(remote))

        with _db(local) as db:
            expected = {c["commit_hash"]: c["tree_data"] for c in db.list_commits()}
        with _db(remote) as db:
            for commit in db.list_commits():
                assert commit["tree_data"] == expected[commit["commit_hash"]]


class TestCommitAuthor:
    def test_commit_records_an_author(self, tmp_path, monkeypatch):
        repo = _init(tmp_path / "repo")
        monkeypatch.chdir(repo)
        monkeypatch.setattr("getpass.getuser", lambda: "alice")
        (repo / "f.bin").write_bytes(b"x" * 100)
        cmd_add("f.bin")
        cmd_commit("v1")
        with _db(repo) as db:
            assert db.get_latest_commit()["author"] == "alice"


class TestMergeKeepsRepeatedChunks:
    def test_file_with_repeated_chunks_survives_a_merge(self, tmp_path, monkeypatch):
        repo = _init(tmp_path / "repo")
        monkeypatch.chdir(repo)

        # Long runs of zeros chunk into identical, repeated chunks.
        payload = bytes(17 * 1024 * 1024)
        (repo / "zeros.bin").write_bytes(payload)
        cmd_add("zeros.bin")
        cmd_commit("base")

        with _db(repo) as db:
            refs = db.get_commit_chunk_refs(db.get_branch_head("main"))
        hashes = [r["chunk_hash"] for r in refs]
        assert len(hashes) > len(set(hashes)), "test needs a file with repeated chunks"

        cmd_branch("feature")
        (repo / "a.txt").write_bytes(b"a" * 100)
        cmd_add("a.txt")
        cmd_commit("main work")

        cmd_switch("feature")
        (repo / "b.txt").write_bytes(b"b" * 100)
        cmd_add("b.txt")
        cmd_commit("feature work")

        cmd_switch("main")
        cmd_merge("feature")

        (repo / "zeros.bin").unlink()
        cmd_checkout("main")
        assert (repo / "zeros.bin").read_bytes() == payload


class TestAddFillsBoundaryCache:
    def test_add_caches_boundaries_so_commit_does_not_rechunk(self, tmp_path, monkeypatch):
        repo = _init(tmp_path / "repo")
        monkeypatch.chdir(repo)
        (repo / "big.bin").write_bytes(b"payload data " * 400_000)
        assert (repo / "big.bin").stat().st_size > MIN_CHUNK_SIZE

        cmd_add("big.bin")
        with _db(repo) as db:
            assert db.count_cached_chunks() == 1

        def _no_chunking(*args, **kwargs):
            raise AssertionError("commit re-chunked a file that add already chunked")

        monkeypatch.setattr("blobtrack.core.chunker.chunk_file_streaming", _no_chunking)
        cmd_commit("v1")

        with _db(repo) as db:
            assert db.count_commits() == 1


class TestRmMessages:
    def test_rm_of_untracked_file_explains_itself(self, tmp_path, monkeypatch, capsys):
        repo = _init(tmp_path / "repo")
        monkeypatch.chdir(repo)
        (repo / "loose.bin").write_bytes(b"x")

        with pytest.raises(SystemExit) as exc:
            cmd_rm("loose.bin")

        assert exc.value.code == 1
        assert "not tracked" in capsys.readouterr().err
