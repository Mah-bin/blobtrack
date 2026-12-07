# Command reference

All commands are run as `blob <command>`. `blobtrack` works as another name
for `blob`.

General behaviour:

- Run commands from inside a repository (or any folder below one). blobtrack
  walks up from the current folder to find `.blobtrack`.
- Success messages go to stdout and exit with code 0. Errors go to stderr,
  start with `Error:`, and exit with code 1. Bad arguments exit with code 2.
- A success message is only printed after the change has been written to disk.
- `blob --help` lists everything. `blob <command> --help` shows one command's
  options. `blob --version` also shows which chunking backend is active.

Contents: [init](#init) · [add](#add) · [commit](#commit) · [log](#log) ·
[diff](#diff) · [checkout](#checkout) · [rm](#rm) · [fsck](#fsck) · [gc](#gc) ·
[migrate](#migrate) · [branch](#branch) · [switch](#switch) · [merge](#merge) ·
[push](#push) · [pull](#pull)

---

## init

```
blob init
```

Creates a repository in the current folder:

```
.blobtrack/
  objects/     the stored chunks
  index.db     SQLite database with files, commits, branches
```

It also records the chunk size settings in the database, so a future version
with different settings will refuse to open the repository rather than
damage it.

Fails if `.blobtrack` already exists. If anything goes wrong partway through,
the half-created `.blobtrack` folder is removed.

## add

```
blob add <file>
```

```
Added 'video.mp4' -> 2 chunks (2 new, 0 reused, 0.0% dedup)
  [10485760 -> 357 bytes compressed] in 0.1s
```

Splits the file into chunks, hashes and compresses them, stores any chunk the
repository doesn't already have, and marks the file as tracked. The chunk
boundaries are remembered, so the following `commit` doesn't have to chunk the
file again.

- The file must be inside the repository. Relative and absolute paths both
  work.
- Paths are stored relative to the repository root, so `a.bin`, `./a.bin` and
  `sub/../a.bin` all refer to the same file.
- The file is streamed, so memory use stays flat no matter how big it is.
- Empty files, folders and missing files are rejected.
- Files over 10 MB get a progress bar.

## commit

```
blob commit -m "message"
```

```
Committed 01de1f33cb00 - 2 file(s), 14 chunks (1 new), root 54e9f75c1140... | delta: +1 -0 =13 - "re-encode v2"
branch main | parent ca6543a654c6 -> 01de1f33cb00 in 0.3s
```

Saves a snapshot of every tracked file as it is on disk right now. You don't
need to `add` a file again after editing it; `commit` reads all tracked files
itself.

What happens:

1. Every tracked file is checked. If one is missing from disk, the commit
   stops with an error and nothing is saved. Restore the file or `blob rm` it.
2. Each file is hashed. If that exact content has been chunked before, the
   saved chunk boundaries are reused and chunking is skipped. Otherwise the
   file is chunked and the boundaries are cached for next time.
3. Chunks the store doesn't have yet are read, compressed and written.
4. A Merkle tree is built over all chunk hashes of all files (sorted by path),
   and the commit is saved with the current branch head as its parent.

The `delta: +A -B =C` part compares this commit's chunks with the parent's:
A chunks are new, B are no longer used, C are shared. It compares by content,
so an insertion that shifts later chunks around doesn't inflate the numbers.

The commit hash is the SHA-256 of the Merkle root, message, timestamp and
parent hash, so two commits of identical content still get different hashes.
Your operating system user name is recorded as the author.

## log

```
blob log
```

Shows every commit in the repository, newest first, as a table of hash,
message, author, date and parent, followed by the current branch and its head.
Read-only.

## diff

```
blob diff                 # latest commit on this branch vs its parent
blob diff <commit>        # that commit vs its parent
blob diff <old> <new>     # any two commits or branches
blob diff <old> <new> --json
```

```
Comparing d21738e70478 -> a011bec7428d

  renamed   a.bin -> b.bin   700 bytes          contents unchanged
  added     notes.txt        5 bytes
  removed   old.bin          4.9 KB
  modified  take3.bin        3.0 MB -> 3.0 MB   1 of 2 chunks new (2.2 MB)

4 file(s) changed | 2.2 MB of new data | 25.5% of the newer commit reused
```

Lists every file that differs between two commits. References work the same
as in `checkout`: a branch name, a full hash, or a unique prefix. Read-only,
and it never reads your working files.

- **added / removed:** the file is only in the newer / older commit.
- **modified:** the file is in both with different contents. "1 of 2 chunks
  new" means one of its chunks didn't exist anywhere in the older commit; the
  rest were reused.
- **renamed:** a file disappeared and another appeared with exactly the same
  contents. A file that was renamed *and* edited shows as removed + added.

A chunk only counts as new if the older commit doesn't have it in any file,
so data that moved from one file to another isn't counted twice. The summary
line counts each unique chunk once, even if several files share it.

For the first commit there's no parent, so everything shows as added. For a
merge commit, the comparison is with its first parent (the branch you merged
into).

`--json` prints the same information as JSON, for scripts.

`diff` compares commits only. To see what you've changed since the last
commit, commit first and then run `blob diff`.

## checkout

```
blob checkout <hash>
blob checkout <branch>
```

```
Checked out ca6543a654c6 - restored 1 file(s), 2 chunks, 10485760 bytes (verified)
```

Writes every file from a commit back to the working folder.

The reference is looked up in this order: branch name, full commit hash, then
a unique hash prefix (at least 6 characters). An ambiguous prefix is an error.

- Files from the commit are overwritten without asking. Commit first if you
  have changes you want to keep.
- Untracked files are left alone. Files that exist now but aren't in the
  commit are not deleted.
- Each chunk is decompressed and checked against its SHA-256 before use. Chunk
  lengths and the final file size are checked too.
- Each file is written to a temporary file first and then moved into place, so
  a failure never leaves a half-written file behind.
- Paths that are absolute or contain `..` are refused. This matters because
  commit data can come from another repository via `pull`.

`checkout` doesn't change which branch you're on. Use `switch` for that.

## rm

```
blob rm <file>
blob rm -r <folder>
```

```
Removed 'gone.bin' from tracking (file was already absent from disk)
```

Stops tracking a path from the next commit on. Existing commits still contain
the file, so older versions can always be checked out.

Works whether or not the file still exists on disk. To untrack everything
under a folder, use `-r`. Without it, `rm` on a folder is refused so you can't
untrack a whole tree by accident.

`rm` doesn't delete the file from disk and doesn't free any space. Chunks only
become removable by `gc` once no commit uses them.

## fsck

```
blob fsck
```

```
Commits:            8
Referenced chunks:  15
Stored chunks:      15
Stored size:        1.2 MB
Unreferenced:       0 (reclaimable with 'blob gc')

fsck OK - 15 referenced chunk(s) verified, no corruption found.
```

Checks every chunk used by any commit: that it exists, decompresses, and
hashes to its name. Missing and corrupt chunks are listed separately. It also
mentions unused chunks and files on disk the database doesn't know about.

Exits with code 1 if anything is missing or corrupt, so it can be used in
scripts and CI.

## gc

```
blob gc
blob gc --dry-run
```

```
Dry run: 3 object(s) would be deleted, 1.4 MB freed.
Active chunks preserved: 15 | DB rows that would be removed: 3
```

Deletes stored chunks that no commit uses, along with their database rows.
`--dry-run` only reports.

A chunk counts as used if any commit at all refers to it, not just the latest
one. Since history is never rewritten, `gc` can't shrink the space taken by old
versions. It cleans up chunks from files that were added but never committed.
If `gc` removes chunks of a file you added but haven't committed yet, the next
`commit` simply stores them again.

## migrate

```
blob migrate
blob migrate --dry-run
```

Old versions of blobtrack stored every chunk directly in `objects/`. Current
versions use subfolders named after the first two characters of the hash
(`objects/ab/abcd...`), which keeps folders small. Old repositories still work
without migrating. This command just moves the chunks into the new layout.
It's safe to interrupt and safe to run again.

## branch

```
blob branch               # list branches
blob branch <name>        # create a branch at the current commit
blob branch -d <name>     # delete a branch
```

```
 * main        ca6543a654c6  first version
   feature     01de1f33cb00  re-encode v2
```

Branches are just names pointing at commits. Creating one doesn't touch your
files. You can't create a branch before the first commit, create one that
already exists, or delete the branch you're on.

## switch

```
blob switch <branch>
```

```
Switched from main to feature (now at 01de1f33cb00)
Working tree unchanged. Run 'blob checkout feature' to restore files.
```

Changes which branch new commits are added to. Your files on disk stay as
they are. Run `blob checkout <branch>` afterwards if you want them to match
the branch.

The list of tracked files isn't per-branch. A file you `add` while on one
branch is still tracked after you switch.

## merge

```
blob merge <branch>
```

Brings another branch into the one you're on.

If your branch hasn't moved since the other one split off, it's simply moved
forward to the other branch's commit:

```
Fast-forwarded main to 01de1f33cb00
```

Otherwise the two sides are combined file by file:

- a file on only one side is kept;
- a file that's identical on both sides is kept;
- a file that differs between the two sides is a conflict.

If there are conflicts, nothing is changed and the files are listed:

```
Error: 1 file(s) changed on both branches to different content:
    conflict  config.bin
```

To resolve, check out the version you want, `add` it, commit, and merge again.
There's no attempt to merge the contents of a file, since that doesn't make
sense for binary data.

A successful merge creates a commit with two parents. Run
`blob checkout <branch>` afterwards to update your files.

## push

```
blob push <folder>
```

```
                     Push complete
  Commits synced          3
  Chunks transferred      12
  Chunks skipped (dedup)  5
  Bytes transferred       4.2 MB
  Throughput              180.3 MB/s
  Elapsed                 0.02s
  Delta mode              Merkle delta
```

Copies commits the other repository doesn't have, plus the chunks they need.
The target can be a repository root or its `.blobtrack` folder. If it doesn't
exist yet it's created, as long as its parent folder exists.

Chunks are verified before they're copied, and chunks already present on the
other side are skipped. Pushing twice in a row transfers nothing the second
time. If a commit needs a chunk that's missing locally, the push stops and
points you to `fsck`.

Branch names aren't copied, only commits. In the other repository, use commit
hashes from `blob log` to check out.

If you leave out the folder, it defaults to `origin`, which means a folder
literally called `origin` in the current directory. There are no named
remotes, so always pass a path.

## pull

```
blob pull <folder>
```

The reverse of `push`: fetches commits and chunks from another repository.
The other repository must already exist.

`pull` never changes your files. Afterwards, run `blob log` to find the commit
you want and `blob checkout <hash>`. Like `push`, it doesn't update branch
names.
