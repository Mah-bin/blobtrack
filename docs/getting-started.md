# Getting started

This walks through installing blobtrack and using it on a real file. If you've
used git before, most of it will feel familiar.

## 1. Install

You need Python 3.10 or newer. Check with:

```
python --version
```

On Windows, if that says Python isn't found, install it from python.org and tick
**Add python.exe to PATH** in the installer. On macOS and Linux the command is
usually `python3`.

### Windows (PowerShell)

```powershell
git clone https://github.com/Mah-bin/blobtrack.git
cd blobtrack
python -m pip install ".[speed]"
blob --version
```

If the last line says `blob` is not recognized, scroll up in the pip output.
Near the end there's a warning along the lines of *"The script blob.exe is
installed in 'C:\Users\you\AppData\Roaming\Python\Python312\Scripts' which is
not on PATH"*. Add that folder to your user PATH:

```powershell
$dir = "C:\Users\you\AppData\Roaming\Python\Python312\Scripts"   # the folder from the warning
[Environment]::SetEnvironmentVariable("Path", [Environment]::GetEnvironmentVariable("Path", "User") + ";$dir", "User")
```

Close PowerShell, open a new window, and `blob --version` should work.

### macOS / Linux

```bash
git clone https://github.com/Mah-bin/blobtrack.git
cd blobtrack
python3 -m pip install --user ".[speed]"
blob --version
```

If `blob` isn't found, add `~/.local/bin` to your PATH. Put this line in
`~/.bashrc` or `~/.zshrc`, then open a new terminal:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

Some newer systems refuse `pip install` with an "externally-managed-environment"
error. In that case install [pipx](https://pipx.pypa.io) and run
`pipx install ".[speed]"` from the blobtrack folder.

### If PATH just won't cooperate

Every command can also be run through Python directly:

```
python -m blobtrack.cli.main init
python -m blobtrack.cli.main add photo.png
```

In PowerShell you can make `blob` an alias for that, for the current window:

```powershell
function blob { python -m blobtrack.cli.main @args }
```

### About `[speed]`

The `[speed]` part installs numba, which compiles the chunking code. It's
optional, but chunking in plain Python is very slow. For reference, adding a
200 MB file took about 4 seconds with it and about 4 minutes without. You can
check which one you're using:

```
blob --version
# blob 0.2.0 (chunking: numba (JIT compiled))
```

If it says "pure Python (slow ...)", run `python -m pip install ".[speed]"`
again from the blobtrack folder.

## 2. Create a repository

A repository is just a folder with a hidden `.blobtrack` directory in it. Pick
the folder you want to version and run `init` there:

```
mkdir my-assets
cd my-assets
blob init
```

Don't run `init` inside the blobtrack source folder, or inside another
repository. blobtrack looks for `.blobtrack` in the current folder and then in
each parent folder, so it would use the outer one instead.

## 3. Save your first version

Copy a file in, tell blobtrack to track it, and commit:

```
blob add photo.png
blob commit -m "original"
```

`add` prints how many chunks the file was split into and how many were already
stored. `commit` saves a snapshot of every tracked file and prints a short hash
that identifies it.

## 4. Change the file and save again

Edit the file however you like, then:

```
blob add photo.png
blob commit -m "cropped and brightened"
```

Strictly speaking `commit` re-reads every tracked file anyway, so the `add` is
optional for files you're already tracking. It's still handy because it tells
you how much of the file actually changed.

How much gets reused depends on the file type. Uncompressed formats (BMP, TIFF,
WAV, raw video, most datasets) usually reuse most of their chunks after a small
edit. Compressed formats (PNG, JPEG, MP4, ZIP) often change throughout even for
a small visual edit, so expect less reuse there. Files under 512 KB are always a
single chunk.

### A note on video

Most editors re-encode the whole video when you export, even if you only added
an overlay to a few seconds. With H.264 or H.265 that changes almost every byte
of the file, so blobtrack stores close to a full copy of each export. That's not
something blobtrack can work around: the data really is different.

What works well for video:

- **Raw footage.** Camera files never change after you shoot them. Commit the
  folder once; later commits only store new clips.
- **Edits that don't re-encode.** Trimming, joining or changing audio with
  `ffmpeg -c copy`, or "smart rendering" in editors that support it, keep most
  bytes the same.
- **Intra-frame codecs** like ProRes or DNxHD compress each frame on its own,
  so an edit mostly changes only the frames you touched.

A good habit is to version the footage and the project file, and keep final
exports out of the repository or commit only the ones you need to keep.

## 5. Look at history and go back

```
blob log
```

Each row is a commit with its hash, message, date and parent. To restore an
older version, check it out using the first few characters of its hash:

```
blob checkout 3fa9c2
```

To return to your latest version:

```
blob checkout main
```

`checkout` replaces your tracked files with the versions from that commit. It
doesn't ask first, so commit anything you want to keep before you run it.
Files that aren't tracked are left alone.

## 6. Recovering a deleted file

If a file was committed at least once, it can be brought back:

```
blob checkout main
```

If you also ran `blob rm` on it and committed since, the latest commit no longer
includes it. Find an older commit in `blob log` and check that one out instead.

## 7. Removing a file on purpose

Delete it, then tell blobtrack to stop tracking it, then commit:

```
del photo.png          # rm photo.png on macOS/Linux
blob rm photo.png
blob commit -m "remove photo"
```

If you delete a tracked file without `blob rm`, the next commit stops with an
error. That's on purpose: blobtrack won't silently drop a file from history.

## 8. Backing up

Push the repository to another folder, drive or network share:

```
blob push D:\backup\my-assets
```

The first push copies everything. Later pushes only copy what's new. To get the
files back from a backup, go into the backup folder and check out the commit
you want:

```
cd D:\backup\my-assets
blob log
blob checkout <hash>
```

Push doesn't copy branch names, so use a hash here rather than `main`.

## 9. Keeping things healthy

```
blob fsck          # check every chunk is present and undamaged
blob gc --dry-run  # see how much space unused chunks take up
blob gc            # delete them
```

`fsck` exits with code 1 if anything is wrong, so you can use it in scripts.

## Updating and uninstalling

To update, pull the latest code and reinstall:

```
cd blobtrack
git pull
python -m pip install ".[speed]"
```

To uninstall:

```
python -m pip uninstall blobtrack
```

Your repositories aren't affected either way. They're just folders.
