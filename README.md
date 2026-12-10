# ext4peek

Read files from ext2, ext3 and ext4 partitions on Windows (or anywhere else),
**strictly read-only**, in pure Python with no dependencies.

The typical use: you dual-boot, forgot to push something from Linux, and don't
want to reboot. Point ext4peek at the disk and copy the folder out.

```text
> ext4peek parts disk0
  #        size  content  type                   name
  1    260.0 MiB  unknown  EFI system             EFI system partition
  2     16.0 MiB  unknown  Microsoft reserved     Microsoft reserved partition
  3    524.0 GiB  ntfs     Microsoft basic data   Basic data partition
  4   1011.0 MiB  ntfs     Windows recovery
  5    411.0 GiB  ext      Linux filesystem
  6     17.0 GiB  unknown  Linux swap

> ext4peek find disk0 /home/me --name .git --type d --maxdepth 3 --prune .git
/home/me/projects/myrepo/.git

> ext4peek cp disk0 /home/me/projects/myrepo C:\Users\me\Desktop\myrepo-linux
using partition 5 (411.0 GiB)
copied 214 files (3.1 MiB), 40 directories, 0 symlinks to C:\Users\me\Desktop\myrepo-linux in 0.4s
```

## Why it is safe

- The disk is opened with mode `'rb'`, which on Windows is a `GENERIC_READ` handle.
  The operating system rejects any write through it, so ext4peek cannot change
  your Linux partition even if it had a bug.
- It never mounts anything and has no write code at all.

## Install

```sh
pip install .            # from a clone; gives you the `ext4peek` command
# or run without installing:
python -m ext4peek --help    # with src/ on PYTHONPATH
```

Python 3.9 or newer. Reading a physical disk on Windows needs an elevated
terminal (Run as administrator). Disk and partition images need nothing special.

## Commands

| command | what it does |
| --- | --- |
| `ext4peek parts DEVICE` | list partitions and detect what each holds (ext, NTFS, LUKS, LVM) |
| `ext4peek info DEVICE` | label, size, features, last mount, whether it was cleanly unmounted |
| `ext4peek ls DEVICE [PATH] [-l] [-a]` | list a directory |
| `ext4peek find DEVICE [PATH] [--name GLOB] [--type f/d/l] [--maxdepth N] [--prune NAME]` | search by name, e.g. every git repo: `--name .git --type d --prune .git` |
| `ext4peek cat DEVICE PATH` | write a file to standard output |
| `ext4peek cp DEVICE SRC DEST` | copy a file or a whole tree out |

`DEVICE` is a disk image, a partition image, or a physical disk such as
`\\.\PhysicalDrive0` (shorthand `disk0`). If the disk has exactly one ext
partition it is used automatically; otherwise pick one with `-p N`.

`cp` keeps modification times and refuses to overwrite existing files unless
you pass `--force`. Symlinks are written as small text files holding their
target by default, which is what git does on Windows without symlink support;
use `--symlinks native` or `--symlinks skip` to change that. Names Windows
cannot store (`:`, `?`, `CON`, ...) are renamed and reported.

## What is supported

- ext2, ext3, ext4; block sizes 1k to 64k; 32- and 64-bit layouts; flex_bg and meta_bg
- extent trees of any depth, and legacy indirect/double/triple block maps
- sparse files and preallocated (unwritten) extents
- linear and htree (dir_index) directories
- inline data (small files and directories stored inside the inode)
- fast and slow symlinks
- GPT and MBR partition tables

## Limitations

- **The journal is not replayed.** If Linux crashed or was hibernated, the
  newest changes may still be in the journal and won't be visible. `info`
  and every command warn when the filesystem needs recovery.
- No LUKS-encrypted volumes, no LVM, no fscrypt-encrypted directories.
  ext4peek detects these and says so instead of guessing.
- Checksums (metadata_csum) are not verified.

## Tests

Test images are built in Linux or WSL with `mkfs -d` (no root, nothing is
mounted), in eight layouts, together with a manifest of the expected files:

```sh
bash tests/fixtures/build.sh             # needs e2fsprogs, git, python3
python -m unittest discover -s tests -v
```

The tests extract every image and compare every file by SHA-256, check that a
GPT-wrapped disk is detected, and run `git fsck` on an extracted repository.

## License

MIT
