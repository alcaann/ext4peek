"""Command-line interface for ext4peek."""

from __future__ import annotations

import argparse
import os
import posixpath
import re
import stat
import sys
import time

from . import __version__
from .device import (Device, DeviceError, Slice, human_size, read_partitions, sniff)
from .ext4 import Ext4, Ext4Error, Inode

WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}


def warn(msg: str) -> None:
    print(f"warning: {msg}", file=sys.stderr)


def info(msg: str) -> None:
    print(msg, file=sys.stderr)


# ---- opening ---------------------------------------------------------------

def open_fs(device: str, partition: int | None) -> tuple[Device, Ext4, str]:
    dev = Device(device)
    try:
        fs, where = _open_fs_on(dev, device, partition)
    except BaseException:
        dev.close()
        raise
    return dev, fs, where


def _open_fs_on(dev: Device, device: str, partition: int | None) -> tuple[Ext4, str]:
    if partition is not None:
        parts = read_partitions(dev) or []
        p = next((p for p in parts if p.index == partition), None)
        if p is None:
            raise DeviceError(f"no partition {partition} on {dev.path}")
        src, where = Slice(dev, p.offset, p.size), f"partition {p.index}"
    elif sniff(dev) == "ext":
        src, where = dev, "whole device"
    else:
        parts = read_partitions(dev) or []
        candidates = [p for p in parts if sniff(Slice(dev, p.offset, p.size)) == "ext"]
        if len(candidates) != 1:
            desc = ", ".join(str(p.index) for p in candidates) or "none"
            raise DeviceError(
                f"found {len(candidates)} ext partitions ({desc}); pick one with -p. "
                f"Run 'ext4peek parts {device}' to see them.")
        p = candidates[0]
        src, where = Slice(dev, p.offset, p.size), f"partition {p.index}"
        info(f"using {where} ({human_size(p.size)})")
    kind = sniff(src)
    if kind != "ext":
        hint = {"luks": "it is LUKS-encrypted; unlock it from Linux instead",
                "lvm": "it is an LVM physical volume, not a filesystem",
                "ntfs": "it is NTFS"}.get(kind, "no ext superblock found")
        raise DeviceError(f"{where} is not an ext filesystem: {hint}")
    fs = Ext4(src)
    if fs.needs_recovery:
        warn("the filesystem was not cleanly unmounted (needs journal recovery). "
             "ext4peek does not replay the journal, so the most recent changes may be "
             "missing. Booting Linux once and shutting down cleanly fixes this.")
    return fs, where


# ---- commands --------------------------------------------------------------

def cmd_parts(args) -> int:
    with Device(args.device) as dev:
        parts = read_partitions(dev)
        if parts is None:
            kind = sniff(dev)
            print(f"no partition table; whole device content: {kind}")
            return 0
        print(f"{'#':>3}  {'size':>10}  {'content':<8} {'type':<22} name")
        for p in parts:
            try:
                kind = sniff(Slice(dev, p.offset, p.size))
            except DeviceError:
                kind = "?"
            print(f"{p.index:>3}  {human_size(p.size):>10}  {kind:<8} {p.type_name:<22} {p.name}")
    return 0


def cmd_info(args) -> int:
    dev, fs, where = open_fs(args.device, args.partition)
    with dev:
        fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "never"
        print(f"source:          {dev.path} ({where})")
        print(f"label:           {fs.label or '(none)'}")
        print(f"last mounted on: {fs.last_mounted or '(unknown)'}")
        print(f"size:            {human_size(fs.blocks_count * fs.block_size)}"
              f" ({fs.blocks_count} blocks of {fs.block_size})")
        print(f"inodes:          {fs.inodes_count} ({fs.inode_size} bytes each)")
        print(f"last mount:      {fmt(fs.mtime)}")
        print(f"last write:      {fmt(fs.wtime)}")
        print(f"clean:           {'no, needs journal recovery' if fs.needs_recovery else 'yes'}")
        print(f"features:        {' '.join(fs.feature_names())}")
    return 0


def cmd_ls(args) -> int:
    dev, fs, _ = open_fs(args.device, args.partition)
    with dev:
        node = fs.lookup(args.path)
        if not node.is_dir:
            print(_ls_line(fs, posixpath.basename(args.path), node) if args.long
                  else posixpath.basename(args.path))
            return 0
        entries = sorted(fs.listdir(node), key=lambda e: e.name)
        for e in entries:
            if not args.all and e.name.startswith(b"."):
                continue
            if args.long:
                print(_ls_line(fs, e.name_str, fs.inode(e.ino)))
            else:
                print(e.name_str + ("/" if fs.inode(e.ino).is_dir else ""))
    return 0


def _ls_line(fs: Ext4, name: str, node: Inode) -> str:
    t = time.strftime("%Y-%m-%d %H:%M", time.localtime(node.mtime))
    suffix = ""
    if node.is_symlink:
        suffix = " -> " + fs.readlink(node).decode("utf-8", "surrogateescape")
    return f"{stat.filemode(node.mode)} {node.uid:>5} {node.size:>12} {t}  {name}{suffix}"


def cmd_find(args) -> int:
    import fnmatch
    dev, fs, _ = open_fs(args.device, args.partition)
    with dev:
        start = fs.lookup(args.path)
        want_type = {"f": "is_file", "d": "is_dir", "l": "is_symlink"}.get(args.type)
        skip = {s.encode() for s in args.prune}
        # Iterative walk; symlinks are reported but never followed, so no loops.
        stack = [(start, "/" + args.path.strip("/") if args.path.strip("/") else "", 0)]
        while stack:
            node, path, depth = stack.pop()
            try:
                entries = sorted(fs.listdir(node), key=lambda e: e.name, reverse=True)
            except Ext4Error as e:
                warn(f"{path or '/'}: {e}")
                continue
            for e in entries:
                child = fs.inode(e.ino)
                child_path = f"{path}/{e.name_str}"
                name_ok = args.name is None or fnmatch.fnmatchcase(e.name_str, args.name)
                if name_ok and (want_type is None or getattr(child, want_type)):
                    print(child_path)
                if (child.is_dir and e.name not in skip
                        and (args.maxdepth is None or depth + 1 < args.maxdepth)):
                    stack.append((child, child_path, depth + 1))
    return 0


def cmd_cat(args) -> int:
    dev, fs, _ = open_fs(args.device, args.partition)
    with dev:
        node = fs.lookup(args.path)
        if not node.is_file:
            raise Ext4Error(f"{args.path} is not a regular file")
        out = sys.stdout.buffer
        fs.copy_to(node, out)
        out.flush()
    return 0


class Copier:
    def __init__(self, fs: Ext4, symlinks: str, force: bool, verbose: bool):
        self.fs, self.symlinks, self.force, self.verbose = fs, symlinks, force, verbose
        self.files = self.dirs = self.links = self.skipped = self.bytes = 0
        self.renamed: list[tuple[str, str]] = []

    def safe_name(self, name: str, src_path: str) -> str:
        if os.name != "nt":
            return name
        new = re.sub(r'[<>:"|?*\\\x00-\x1f]', "_", name).rstrip(" .") or "_"
        if new.split(".", 1)[0].upper() in WIN_RESERVED:
            new = "_" + new
        if new != name:
            self.renamed.append((src_path, new))
        return new

    def copy(self, node: Inode, src_path: str, dest: str) -> None:
        if node.is_dir:
            os.makedirs(dest, exist_ok=True)
            self.dirs += 1
            for e in sorted(self.fs.listdir(node), key=lambda e: e.name):
                child_src = posixpath.join(src_path, e.name_str)
                child = self.fs.inode(e.ino)
                self.copy(child, child_src, os.path.join(dest, self.safe_name(e.name_str, child_src)))
            _set_mtime(dest, node.mtime)
        elif node.is_file:
            if os.path.lexists(dest) and not self.force:
                raise Ext4Error(f"{dest} already exists (use --force to overwrite)")
            if self.verbose:
                info(src_path)
            with open(dest, "wb") as out:
                self.fs.copy_to(node, out)
            _set_mtime(dest, node.mtime)
            self.files += 1
            self.bytes += node.size
        elif node.is_symlink:
            target = self.fs.readlink(node)
            if self.symlinks == "skip":
                self.skipped += 1
                return
            if os.path.lexists(dest) and not self.force:
                raise Ext4Error(f"{dest} already exists (use --force to overwrite)")
            if self.symlinks == "native":
                if os.path.lexists(dest):
                    os.remove(dest)
                os.symlink(target.decode("utf-8", "surrogateescape"), dest)
            else:  # "text": like git with core.symlinks=false
                with open(dest, "wb") as out:
                    out.write(target)
            self.links += 1
        else:
            self.skipped += 1  # devices, fifos, sockets


def _set_mtime(path: str, mtime: float) -> None:
    try:
        os.utime(path, (mtime, mtime))
    except OSError:
        pass


def cmd_cp(args) -> int:
    dev, fs, _ = open_fs(args.device, args.partition)
    with dev:
        node = fs.lookup(args.src)
        dest = args.dest
        if os.path.isdir(dest):
            base = posixpath.basename(args.src.rstrip("/")) or "root"
            dest = os.path.join(dest, base)
        if node.is_dir and os.path.exists(dest) and not args.force:
            raise Ext4Error(f"{dest} already exists (use --force to merge into it)")
        c = Copier(fs, args.symlinks, args.force, args.verbose)
        started = time.time()
        c.copy(node, "/" + args.src.strip("/"), dest)
        took = time.time() - started
        info(f"copied {c.files} files ({human_size(c.bytes)}), {c.dirs} directories, "
             f"{c.links} symlinks to {dest} in {took:.1f}s"
             + (f"; skipped {c.skipped}" if c.skipped else ""))
        for src, new in c.renamed:
            warn(f"renamed for Windows: {src} -> {new}")
    return 0


# ---- entry point -----------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="ext4peek",
        description="Read files from ext2/3/4 partitions and images, strictly read-only. "
                    "DEVICE is a disk image, a partition image or a physical disk such as "
                    r"\\.\PhysicalDrive0 (shorthand: disk0).")
    p.add_argument("--version", action="version", version=f"ext4peek {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, func, help_):
        sp = sub.add_parser(name, help=help_, description=help_)
        sp.add_argument("device")
        sp.set_defaults(func=func)
        if name != "parts":
            sp.add_argument("-p", "--partition", type=int,
                            help="partition number (default: the only ext partition)")
        return sp

    add("parts", cmd_parts, "list partitions and what they contain")
    add("info", cmd_info, "show filesystem details")
    sp = add("ls", cmd_ls, "list a directory")
    sp.add_argument("path", nargs="?", default="/")
    sp.add_argument("-l", "--long", action="store_true", help="long listing")
    sp.add_argument("-a", "--all", action="store_true", help="include dot files")
    sp = add("find", cmd_find, "search a directory tree by name and type")
    sp.add_argument("path", nargs="?", default="/")
    sp.add_argument("--name", help="glob pattern for the entry name, e.g. 'cv*' or '.git'")
    sp.add_argument("--type", choices=("f", "d", "l"), help="f=file, d=directory, l=symlink")
    sp.add_argument("--maxdepth", type=int, help="descend at most this many levels")
    sp.add_argument("--prune", action="append", default=[],
                    metavar="NAME", help="don't descend into directories with this name "
                    "(repeatable), e.g. --prune node_modules --prune .git")
    sp = add("cat", cmd_cat, "write a file to standard output")
    sp.add_argument("path")
    sp = add("cp", cmd_cp, "copy a file or directory tree out of the filesystem")
    sp.add_argument("src", help="path inside the ext filesystem")
    sp.add_argument("dest", help="local destination")
    sp.add_argument("--symlinks", choices=("text", "native", "skip"), default="text",
                    help="text: write the link target into a plain file, like git does "
                         "without symlink support (default); native: create real "
                         "symlinks; skip: leave them out")
    sp.add_argument("-f", "--force", action="store_true", help="overwrite existing files")
    sp.add_argument("-v", "--verbose", action="store_true", help="print each file copied")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (DeviceError, Ext4Error, OSError) as e:
        print(f"ext4peek: {e}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        return 0
