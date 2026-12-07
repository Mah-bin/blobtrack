# blobtrack

Version control for big binary files: datasets, raw footage, disk images, 3D models.

It works a lot like git (`init`, `add`, `commit`, `checkout`, branches, push/pull),
but it's built for files that git handles badly. Instead of saving a full copy of
a file every time it changes, blobtrack splits it into chunks and only stores the
chunks it hasn't seen before. Append a day of new rows to a 20 GB dataset, or add
a few new clips to a folder of footage, and the next commit stores just the new
part, not another full copy.

```
blob init
blob add video.mp4
blob commit -m "first cut"
# ...edit video.mp4...
blob commit -m "fixed the intro"
blob log
blob checkout <hash>      # get any old version back
```

Python 3.10+ · MIT license · 279 tests

---

## Install

You need **Python 3.10 or newer** and **git**.

```
git clone https://github.com/Mah-bin/blobtrack.git
cd blobtrack
python -m pip install ".[speed]"
blob --version
```

On macOS and Linux, use `python3` instead of `python`. If pip refuses with an
"externally-managed-environment" error, use `pipx install ".[speed]"` instead.

`[speed]` adds a compiled chunker. It's optional, but without it large files
are slow to add (a 200 MB file takes minutes instead of seconds).

**If `blob` isn't recognized after installing:** pip installed it to a folder
that isn't on your PATH. The pip output names the folder near the end. Add it
to your PATH and open a new terminal. Until then, this always works:

```
python -m blobtrack.cli.main --version
```

[docs/getting-started.md](docs/getting-started.md) has the details for each OS.

## Using it

Make a folder for your files and set up a repository in it:

```
mkdir my-assets
cd my-assets
blob init
```

Track a file and save a first version:

```
blob add photo.png
blob commit -m "original"
```

After you edit the file, save a new version the same way:

```
blob add photo.png
blob commit -m "brighter colours"
```

See your history, and go back to any version:

```
blob log
blob diff                   # what the last commit changed
blob checkout 3fa9c2        # first few characters of a hash from the log
blob checkout main          # back to the latest version
```

`checkout` overwrites your files with the version you ask for, so commit
anything you want to keep first.

Deleted a file by mistake? If it was ever committed, `blob checkout main`
brings it back.

Back up the whole repository to another folder or drive:

```
blob push D:\backup\my-assets
```

## Commands

| Command | What it does |
|---|---|
| `blob init` | Create a repository in the current folder |
| `blob add <file>` | Start tracking a file, or stage its new contents |
| `blob commit -m "msg"` | Save a version of every tracked file |
| `blob log` | List commits, newest first |
| `blob diff [a] [b]` | Show which files changed between two commits, and how much new data |
| `blob checkout <hash or branch>` | Restore files from a commit |
| `blob rm <path>` | Stop tracking a file (`-r` for a folder) |
| `blob fsck` | Check that every stored chunk is present and undamaged |
| `blob gc` | Delete chunks no commit uses (`--dry-run` to preview) |
| `blob branch [name]` | List branches, or create one (`-d` to delete) |
| `blob switch <branch>` | Change which branch new commits go on |
| `blob merge <branch>` | Merge another branch into the current one |
| `blob push <folder>` | Copy new commits to another repository |
| `blob pull <folder>` | Fetch new commits from another repository |
| `blob migrate` | Upgrade repositories made by very old versions |

Full details and example output: [docs/commands.md](docs/commands.md).

## How it works

Each file is cut into chunks of roughly 2 MB (anywhere from 512 KB to 8 MB).
The cut points are chosen by looking at the content itself, using a rolling
hash, rather than at fixed offsets. That way, inserting data near the start of
a file only changes the chunks around the edit. Everything after it still lines
up with what's already stored.

Every chunk is named by its SHA-256 hash, compressed with zstd and stored once
under `.blobtrack/objects/`. Two identical chunks, whether in the same file,
different files, or different versions, take up space once. Commits, branches
and file lists live in a SQLite database at `.blobtrack/index.db`.

A commit records which chunks make up each file, plus a Merkle tree over all of
them, so a single hash identifies the exact state of the repository. When you
check out, every chunk is verified against its hash before it's written to
disk.

More in [docs/core.md](docs/core.md) and [docs/storage.md](docs/storage.md).

## What it saves space on

blobtrack can only reuse chunks whose bytes didn't change. So the savings depend
on how a file changes, not just how big it is.

**Saves a lot:** files that change in place or grow. Datasets, logs, databases,
disk and VM images, uncompressed media (WAV, TIFF, BMP), intra-frame video
(ProRes, DNxHD) and folders of raw footage or photos where you add, rename or
copy files.

**Saves little:** files that get re-compressed as a whole on every save, like
re-exported H.264/H.265 video (MP4, MOV), JPEG and PNG edits, and ZIP archives.
Exporting a video with a new overlay re-encodes the whole thing, so almost every
byte changes and each version is stored nearly in full.

Even then it's no worse than keeping full copies yourself, and you still get
history, exact restores, integrity checks and backups that only send what's new.
For video projects, version the source footage and project files, and treat
exports as outputs.

## Good to know

- A "remote" is just a folder path: another drive, a USB stick, a network share.
  There's no server, login or encryption.
- `merge` doesn't merge file contents. If the same file differs on both
  branches, it reports a conflict and you pick a version.
- There's no `status` yet, and `diff` compares commits, not your working folder.
  Commit first, then `blob diff` to see what changed.
- History only grows. `rm` stops tracking a file from now on, but old commits
  keep it (which is also why you can always get it back).
- Nothing stops two `blob` commands from running on the same repository at the
  same time, so don't.
- Don't create a repository inside another one. `blob` looks upward through
  parent folders for `.blobtrack`, so a nested folder will use the outer
  repository.

## Development

```
python -m pip install -e ".[dev,speed]"
pytest tests/
ruff check .
```

CI runs lint and the full test suite on Python 3.10 to 3.14, once with the
compiled chunker and once without. It also checks that the test count above and
the commands in this README match the code.

| Area | Code | Docs |
|---|---|---|
| Chunking, hashing, compression | `blobtrack/core/` | [core.md](docs/core.md) |
| Object store, database, push/pull | `blobtrack/storage/` | [storage.md](docs/storage.md) |
| Command line | `blobtrack/cli/` | [commands.md](docs/commands.md) |

## License

MIT. See [LICENSE](LICENSE).
