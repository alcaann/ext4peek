"""A read-only ext2/ext3/ext4 filesystem reader.

Supports extent trees (any depth), legacy indirect block maps, linear and
htree (dir_index) directories, inline data, fast and slow symlinks, sparse
files, 64bit, flex_bg and meta_bg layouts, and any block size.

It does not replay the jbd2 journal: if the filesystem was not cleanly
unmounted, changes still sitting in the journal are not visible.
"""

from __future__ import annotations

import stat
import struct
from dataclasses import dataclass
from functools import lru_cache
from typing import BinaryIO, Iterator

ROOT_INO = 2
EXT4_MAGIC = 0xEF53
EXTENT_MAGIC = 0xF30A

# Superblock feature flags
INCOMPAT_FILETYPE = 0x2
INCOMPAT_RECOVER = 0x4
INCOMPAT_JOURNAL_DEV = 0x8
INCOMPAT_META_BG = 0x10
INCOMPAT_EXTENTS = 0x40
INCOMPAT_64BIT = 0x80
INCOMPAT_INLINE_DATA = 0x8000
INCOMPAT_ENCRYPT = 0x10000
INCOMPAT_CASEFOLD = 0x20000
INCOMPAT_KNOWN = (0x2 | 0x4 | 0x10 | 0x40 | 0x80 | 0x100 | 0x200 | 0x400 | 0x1000 |
                  0x2000 | 0x4000 | 0x8000 | 0x10000 | 0x20000)
RO_COMPAT_SPARSE_SUPER = 0x1
COMPAT_HAS_JOURNAL = 0x4

INCOMPAT_NAMES = {0x1: "compression", 0x2: "filetype", 0x4: "needs_recovery",
                  0x8: "journal_dev", 0x10: "meta_bg", 0x40: "extent", 0x80: "64bit",
                  0x100: "mmp", 0x200: "flex_bg", 0x400: "ea_inode", 0x1000: "dirdata",
                  0x2000: "metadata_csum_seed", 0x4000: "large_dir",
                  0x8000: "inline_data", 0x10000: "encrypt", 0x20000: "casefold"}

# Inode flags
FL_ENCRYPT = 0x800
FL_EXTENTS = 0x80000
FL_INLINE_DATA = 0x10000000

CHUNK = 4 * 1024 * 1024


class Ext4Error(Exception):
    pass


def _u16(b, o): return struct.unpack_from("<H", b, o)[0]
def _u32(b, o): return struct.unpack_from("<I", b, o)[0]


@dataclass
class Inode:
    ino: int
    mode: int
    size: int
    flags: int
    links: int
    uid: int
    gid: int
    mtime: float
    i_block: bytes
    raw: bytes

    @property
    def is_dir(self): return stat.S_ISDIR(self.mode)
    @property
    def is_file(self): return stat.S_ISREG(self.mode)
    @property
    def is_symlink(self): return stat.S_ISLNK(self.mode)


@dataclass
class DirEntry:
    name: bytes
    ino: int

    @property
    def name_str(self) -> str:
        return self.name.decode("utf-8", "surrogateescape")


class Ext4:
    def __init__(self, src):
        """``src`` is anything with ``read(offset, length) -> bytes`` (a Device or Slice)."""
        self.src = src
        sb = src.read(1024, 1024)
        if _u16(sb, 0x38) != EXT4_MAGIC:
            raise Ext4Error("no ext2/3/4 superblock found (bad magic)")
        self.sb = sb
        self.inodes_count = _u32(sb, 0x0)
        self.first_data_block = _u32(sb, 0x14)
        self.block_size = 1024 << _u32(sb, 0x18)
        self.blocks_per_group = _u32(sb, 0x20)
        self.inodes_per_group = _u32(sb, 0x28)
        self.mtime = _u32(sb, 0x2C)
        self.wtime = _u32(sb, 0x30)
        self.state = _u16(sb, 0x3A)
        rev = _u32(sb, 0x4C)
        self.inode_size = _u16(sb, 0x58) if rev >= 1 else 128
        self.compat = _u32(sb, 0x5C)
        self.incompat = _u32(sb, 0x60)
        self.ro_compat = _u32(sb, 0x64)
        self.uuid = sb[0x68:0x78]
        self.label = sb[0x78:0x88].split(b"\0", 1)[0].decode("utf-8", "replace")
        self.last_mounted = sb[0x88:0xC8].split(b"\0", 1)[0].decode("utf-8", "replace")
        self.is_64bit = bool(self.incompat & INCOMPAT_64BIT)
        self.desc_size = max(_u16(sb, 0xFE), 64) if self.is_64bit else 32
        self.first_meta_bg = _u32(sb, 0x104)
        blocks = _u32(sb, 0x4)
        if self.is_64bit:
            blocks |= _u32(sb, 0x150) << 32
        self.blocks_count = blocks
        self.group_count = -(-(blocks - self.first_data_block) // self.blocks_per_group)
        self.has_filetype = bool(self.incompat & INCOMPAT_FILETYPE)

        if self.incompat & INCOMPAT_JOURNAL_DEV:
            raise Ext4Error("this is an external journal device, not a filesystem")
        unknown = self.incompat & ~INCOMPAT_KNOWN
        if unknown or self.incompat & 0x1:
            raise Ext4Error(f"unsupported incompatible features: 0x{unknown | (self.incompat & 1):x}")

        self.read_block = lru_cache(maxsize=4096)(self._read_block)
        self._desc_cache: dict[int, bytes] = {}

    # ---- status -----------------------------------------------------------

    @property
    def needs_recovery(self) -> bool:
        return bool(self.incompat & INCOMPAT_RECOVER)

    def feature_names(self) -> list[str]:
        return [n for bit, n in INCOMPAT_NAMES.items() if self.incompat & bit]

    # ---- low-level --------------------------------------------------------

    def _read_block(self, blk: int) -> bytes:
        return self.src.read(blk * self.block_size, self.block_size)

    def _group_has_super(self, g: int) -> bool:
        if g in (0, 1) or not self.ro_compat & RO_COMPAT_SPARSE_SUPER:
            return True
        for base in (3, 5, 7):
            n = base
            while n < g:
                n *= base
            if n == g:
                return True
        return False

    def _group_desc(self, g: int) -> bytes:
        if g >= self.group_count:
            raise Ext4Error(f"block group {g} out of range")
        per_block = self.block_size // self.desc_size
        desc_blk_index, idx = divmod(g, per_block)
        if self.incompat & INCOMPAT_META_BG and desc_blk_index >= self.first_meta_bg:
            first_group = desc_blk_index * per_block
            blk = (self.first_data_block + first_group * self.blocks_per_group
                   + (1 if self._group_has_super(first_group) else 0))
        else:
            blk = self.first_data_block + 1 + desc_blk_index
        data = self.read_block(blk)
        return data[idx * self.desc_size:(idx + 1) * self.desc_size]

    def _inode_table(self, g: int) -> int:
        d = self._group_desc(g)
        tbl = _u32(d, 0x8)
        if self.is_64bit:
            tbl |= _u32(d, 0x28) << 32
        return tbl

    def inode(self, ino: int) -> Inode:
        if not 1 <= ino <= self.inodes_count:
            raise Ext4Error(f"inode {ino} out of range")
        g, idx = divmod(ino - 1, self.inodes_per_group)
        off = self._inode_table(g) * self.block_size + idx * self.inode_size
        raw = self.src.read(off, self.inode_size)
        mode = _u16(raw, 0x0)
        size = _u32(raw, 0x4) | (_u32(raw, 0x6C) << 32)
        mtime = float(struct.unpack_from("<i", raw, 0x10)[0])
        # i_mtime_extra (at 0x88) holds 2 epoch bits and nanoseconds, if present.
        if self.inode_size > 128 and 128 + _u16(raw, 0x80) >= 0x8C:
            mx = _u32(raw, 0x88)
            mtime += ((mx & 3) << 32) + (mx >> 2) / 1e9
        uid = _u16(raw, 0x2) | (_u16(raw, 0x78) << 16)
        gid = _u16(raw, 0x18) | (_u16(raw, 0x7A) << 16)
        return Inode(ino, mode, size, _u32(raw, 0x20), _u16(raw, 0x1A), uid, gid,
                     mtime, raw[0x28:0x64], raw)

    # ---- block mapping ----------------------------------------------------

    def extents(self, inode: Inode) -> Iterator[tuple[int, int | None, int]]:
        """Yield (logical_block, physical_block_or_None, length) runs. None = zeros."""
        if inode.flags & FL_EXTENTS:
            yield from self._walk_extents(inode.i_block, 0)
        else:
            yield from self._walk_blockmap(inode)

    def _walk_extents(self, node: bytes, level: int):
        magic, entries, _max, depth = struct.unpack_from("<HHHH", node, 0)
        if magic != EXTENT_MAGIC:
            raise Ext4Error("corrupt extent tree (bad magic)")
        if level > 8:
            raise Ext4Error("corrupt extent tree (too deep)")
        for i in range(entries):
            off = 12 + 12 * i
            if depth == 0:
                lblk, length, hi, lo = struct.unpack_from("<IHHI", node, off)
                uninit = length > 32768
                if uninit:
                    length -= 32768
                yield lblk, (None if uninit else (hi << 32) | lo), length
            else:
                lblk, lo, hi = struct.unpack_from("<IIH", node, off)
                yield from self._walk_extents(self.read_block((hi << 32) | lo), level + 1)

    def _walk_blockmap(self, inode: Inode):
        ptrs = struct.unpack_from("<15I", inode.i_block, 0)
        per = self.block_size // 4
        nblocks = -(-inode.size // self.block_size)
        run: list = []  # [lblk, pblk, len]

        def emit(lblk, pblk):
            nonlocal run
            if run and pblk and run[1] and run[1] + run[2] == pblk and run[0] + run[2] == lblk:
                run[2] += 1
                return None
            out, run = run, [lblk, pblk or None, 1]
            return out

        def walk(ptr, level, lblk):
            """Yield (lblk, pblk) for a pointer at an indirection level."""
            span = per ** level
            if lblk >= nblocks:
                return
            if ptr == 0:
                return  # hole: zeros
            if level == 0:
                yield lblk, ptr
                return
            table = struct.unpack_from(f"<{per}I", self.read_block(ptr), 0)
            for i, p in enumerate(table):
                yield from walk(p, level - 1, lblk + i * (span // per))

        def all_blocks():
            for i in range(12):
                yield from walk(ptrs[i], 0, i)
            yield from walk(ptrs[12], 1, 12)
            yield from walk(ptrs[13], 2, 12 + per)
            yield from walk(ptrs[14], 3, 12 + per + per * per)

        for lblk, pblk in all_blocks():
            done = emit(lblk, pblk)
            if done:
                yield tuple(done)
        if run:
            yield tuple(run)

    # ---- file content -----------------------------------------------------

    def _inline_xattr_data(self, inode: Inode) -> bytes:
        """Return the value of the in-inode ``system.data`` xattr (inline_data overflow)."""
        raw = inode.raw
        if len(raw) <= 128:
            return b""
        start = 128 + _u16(raw, 0x80)
        if start + 4 > len(raw) or _u32(raw, start) != 0xEA020000:
            return b""
        base = start + 4
        off = base
        while off + 16 <= len(raw) and _u32(raw, off) != 0:
            name_len, name_index, value_offs = raw[off], raw[off + 1], _u16(raw, off + 2)
            value_size = _u32(raw, off + 8)
            name = raw[off + 16: off + 16 + name_len]
            if name_index == 7 and name == b"data":
                return raw[base + value_offs: base + value_offs + value_size]
            off += (16 + name_len + 3) & ~3
        return b""

    def iter_content(self, inode: Inode) -> Iterator[bytes]:
        """Yield the bytes of a file (or directory/symlink) in order."""
        size = inode.size
        if inode.flags & FL_ENCRYPT:
            raise Ext4Error(f"inode {inode.ino} is encrypted (fscrypt); cannot read")
        if inode.flags & FL_INLINE_DATA:
            yield (inode.i_block + self._inline_xattr_data(inode))[:size]
            return
        bs = self.block_size
        pos = 0  # bytes emitted so far
        for lblk, pblk, length in sorted(self.extents(inode), key=lambda e: e[0]):
            start = lblk * bs
            if start >= size:
                break
            if start > pos:  # hole before this extent
                yield from _zeros(start - pos)
                pos = start
            elif start < pos:
                raise Ext4Error(f"overlapping extents in inode {inode.ino}")
            remaining = min(length * bs, size - start)
            off = 0
            while off < remaining:
                n = min(CHUNK, remaining - off)
                if pblk is None:
                    yield bytes(n)
                else:
                    yield self.src.read(pblk * bs + off, n)
                off += n
            pos += remaining
        if pos < size:
            yield from _zeros(size - pos)

    def read_all(self, inode: Inode) -> bytes:
        return b"".join(self.iter_content(inode))

    def copy_to(self, inode: Inode, out: BinaryIO) -> None:
        for chunk in self.iter_content(inode):
            out.write(chunk)

    def readlink(self, inode: Inode) -> bytes:
        if not inode.is_symlink:
            raise Ext4Error(f"inode {inode.ino} is not a symlink")
        # Fast symlinks keep the target in i_block and use no data blocks.
        if not inode.flags & (FL_EXTENTS | FL_INLINE_DATA) and inode.size < 60:
            return inode.i_block[:inode.size]
        return self.read_all(inode)

    # ---- directories ------------------------------------------------------

    def listdir(self, inode: Inode) -> list[DirEntry]:
        """Entries of a directory, without '.' and '..'."""
        if not inode.is_dir:
            raise Ext4Error(f"inode {inode.ino} is not a directory")
        if inode.flags & FL_INLINE_DATA:
            # i_block: 4-byte parent inode, then dirents; overflow lives in system.data.
            entries = self._parse_dirents(inode.i_block[4:60])
            entries += self._parse_dirents(self._inline_xattr_data(inode))
        else:
            # htree directories are still valid linear directories: index nodes are
            # disguised as empty entries, so a linear scan finds every name.
            entries = self._parse_dirents(self.read_all(inode), self.block_size)
        return [e for e in entries if e.name not in (b".", b"..")]

    def _parse_dirents(self, buf: bytes, block_size: int | None = None) -> list[DirEntry]:
        out = []
        blocks = [buf] if block_size is None else [
            buf[i:i + block_size] for i in range(0, len(buf), block_size)]
        for blk in blocks:
            off = 0
            while off + 8 <= len(blk):
                ino, rec_len = struct.unpack_from("<IH", blk, off)
                name_len = blk[off + 6] if self.has_filetype else _u16(blk, off + 6)
                if rec_len < 8 or off + rec_len > len(blk):
                    break  # corrupt or padding; skip the rest of this block
                if ino and name_len:
                    out.append(DirEntry(blk[off + 8: off + 8 + name_len], ino))
                off += rec_len
        return out

    def lookup(self, path: str, follow_last: bool = True) -> Inode:
        """Resolve an absolute path inside this filesystem to an inode."""
        return self._lookup(path, follow_last, 0)

    def _lookup(self, path: str, follow_last: bool, depth: int) -> Inode:
        if depth > 40:
            raise Ext4Error("too many levels of symbolic links")
        parts = [p for p in path.replace("\\", "/").split("/") if p and p != "."]
        stack = [self.inode(ROOT_INO)]
        for i, name in enumerate(parts):
            cur = stack[-1]
            if name == "..":
                if len(stack) > 1:
                    stack.pop()
                continue
            if not cur.is_dir:
                raise Ext4Error(f"not a directory: /{'/'.join(parts[:i])}")
            want = name.encode("utf-8", "surrogateescape")
            match = next((e for e in self.listdir(cur) if e.name == want), None)
            if match is None:
                raise Ext4Error(f"no such file or directory: /{'/'.join(parts[:i + 1])}")
            node = self.inode(match.ino)
            last = i == len(parts) - 1
            if node.is_symlink and (follow_last or not last):
                target = self.readlink(node).decode("utf-8", "surrogateescape")
                base = "" if target.startswith("/") else "/" + "/".join(
                    p for p in parts[:i])
                rest = "/".join(parts[i + 1:])
                return self._lookup(f"{base}/{target}/{rest}", follow_last, depth + 1)
            stack.append(node)
        return stack[-1]


def _zeros(n: int):
    while n > 0:
        k = min(n, CHUNK)
        yield bytes(k)
        n -= k
