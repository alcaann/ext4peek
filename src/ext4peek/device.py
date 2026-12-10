"""Read-only access to disks, disk images and partitions.

Everything here opens its source with mode ``'rb'``. On Windows that maps to a
``GENERIC_READ`` handle, so the operating system itself rejects any write: there
is no code path in ext4peek that can modify the disk it reads.
"""

from __future__ import annotations

import os
import re
import struct
import uuid
from dataclasses import dataclass

# Raw Windows devices only accept reads at sector-aligned offsets and sizes.
# 4096 is a multiple of every common sector size (512 and 4096).
ALIGN = 4096

LINUX_FS_GUID = "0fc63daf-8483-4772-8e79-3d69d8477de4"

GPT_TYPE_NAMES = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "EFI system",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae": "Microsoft reserved",
    "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7": "Microsoft basic data",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "Windows recovery",
    LINUX_FS_GUID: "Linux filesystem",
    "0657fd6d-a4ab-43c4-84e5-0933c84b4f4f": "Linux swap",
    "e6d6d379-f507-44c2-a23c-238f2a3df928": "Linux LVM",
    "933ac7e1-2eb4-4f13-b844-0e14e2aef915": "Linux /home",
    "4f68bce3-e8cd-4db1-96e7-fbcaf984b709": "Linux root (x86-64)",
    "ca7d7ccb-63ed-4c53-861c-1742536059cc": "Linux LUKS",
    "21686148-6449-6e6f-744e-656564454649": "BIOS boot",
}

MBR_TYPE_NAMES = {0x83: "Linux", 0x82: "Linux swap", 0x8E: "Linux LVM",
                  0x07: "NTFS/exFAT", 0x0B: "FAT32", 0x0C: "FAT32 (LBA)",
                  0x05: "Extended", 0x0F: "Extended (LBA)", 0xEF: "EFI system"}


class DeviceError(Exception):
    pass


def normalize_device_path(path: str) -> str:
    """Accept ``disk0`` / ``PhysicalDrive0`` as shorthand for ``\\\\.\\PhysicalDrive0``."""
    m = re.fullmatch(r"(?i)(?:disk|physicaldrive)(\d+)", path)
    if m:
        return r"\\.\PhysicalDrive" + m.group(1)
    return path


class Device:
    """A read-only byte source that performs only aligned reads underneath."""

    def __init__(self, path: str):
        self.path = normalize_device_path(path)
        try:
            self._f = open(self.path, "rb", buffering=0)  # read-only, always
        except PermissionError as e:
            raise DeviceError(
                f"permission denied opening {self.path}. Reading a physical disk "
                "needs an elevated (Run as administrator) terminal."
            ) from e
        except FileNotFoundError as e:
            raise DeviceError(f"no such device or file: {self.path}") from e

    def read(self, offset: int, length: int) -> bytes:
        if length <= 0:
            return b""
        start = offset - offset % ALIGN
        end = -(-(offset + length) // ALIGN) * ALIGN
        self._f.seek(start)
        buf = bytearray()
        want = end - start
        while len(buf) < want:
            chunk = self._f.read(want - len(buf))
            if not chunk:
                break
            buf += chunk
        data = bytes(buf[offset - start: offset - start + length])
        if len(data) < length:
            raise DeviceError(f"read past end of {self.path} at offset {offset}")
        return data

    def close(self) -> None:
        self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Slice:
    """A window onto part of a device (a partition)."""

    def __init__(self, dev, offset: int, size: int | None):
        self.dev, self.offset, self.size = dev, offset, size

    def read(self, offset: int, length: int) -> bytes:
        if self.size is not None and offset + length > self.size:
            raise DeviceError("read past end of partition")
        return self.dev.read(self.offset + offset, length)


@dataclass
class Partition:
    index: int          # 1-based, as Windows/Linux number them
    type_id: str        # GPT type GUID, or MBR type as "0x83"
    type_name: str
    offset: int         # bytes from start of disk
    size: int           # bytes
    name: str = ""

    @property
    def is_linux_fs(self) -> bool:
        return self.type_id in (LINUX_FS_GUID, "0x83")


def read_partitions(dev) -> list[Partition] | None:
    """Return the partitions on ``dev`` (GPT or MBR), or None if no table is found."""
    for sector in (512, 4096):
        try:
            hdr = dev.read(sector, 92)
        except DeviceError:
            continue
        if hdr[:8] == b"EFI PART":
            return _read_gpt(dev, hdr, sector)
    mbr = dev.read(0, 512)
    if mbr[510:512] != b"\x55\xaa":
        return None
    parts = []
    for i in range(4):
        e = mbr[446 + 16 * i: 446 + 16 * (i + 1)]
        ptype = e[4]
        start, count = struct.unpack_from("<II", e, 8)
        if ptype == 0 or count == 0:
            continue
        parts.append(Partition(i + 1, f"0x{ptype:02x}", MBR_TYPE_NAMES.get(ptype, "unknown"),
                               start * 512, count * 512))
    # A boot sector of a bare filesystem also ends in 55AA; only trust real tables.
    return parts or None


def _read_gpt(dev, hdr: bytes, sector: int) -> list[Partition]:
    entries_lba, count, entry_size = struct.unpack_from("<QII", hdr, 72)
    raw = dev.read(entries_lba * sector, count * entry_size)
    parts = []
    for i in range(count):
        e = raw[i * entry_size:(i + 1) * entry_size]
        type_guid = uuid.UUID(bytes_le=e[:16])
        if type_guid.int == 0:
            continue
        first, last = struct.unpack_from("<QQ", e, 32)
        name = e[56:128].decode("utf-16-le", "replace").split("\x00", 1)[0]
        tid = str(type_guid)
        parts.append(Partition(i + 1, tid, GPT_TYPE_NAMES.get(tid, "unknown"),
                               first * sector, (last - first + 1) * sector, name))
    return parts


def sniff(src) -> str:
    """Identify what is at the start of a partition: 'ext', 'luks', 'ntfs' or 'unknown'."""
    head = src.read(0, 2048)
    if head[:6] == b"LUKS\xba\xbe":
        return "luks"
    if head[3:11] == b"NTFS    ":
        return "ntfs"
    if struct.unpack_from("<H", head, 1024 + 0x38)[0] == 0xEF53:
        return "ext"
    if head[0x218:0x220] == b"LVM2 001" or head[0x418:0x420] == b"LVM2 001":
        return "lvm"
    return "unknown"


def human_size(n: int) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def is_windows_raw(path: str) -> bool:
    return os.name == "nt" and path.startswith("\\\\.\\")
