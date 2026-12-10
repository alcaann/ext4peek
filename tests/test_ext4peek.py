"""Tests against images built by tests/fixtures/build.sh.

Run:  python -m unittest discover -s tests -v
"""

import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
import zlib
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ext4peek.cli import main  # noqa: E402
from ext4peek.device import Device, Slice, read_partitions, sniff  # noqa: E402
from ext4peek.ext4 import Ext4  # noqa: E402

OUT = Path(__file__).parent / "fixtures" / "out"
MANIFEST = OUT / "manifest.json"
IMAGES = sorted(OUT.glob("*.img")) if OUT.exists() else []

# mke2fs 1.47.0 `-d` with inline_data drops the trailing hole of sparse.bin while
# building the image (debugfs shows the short size too), so the image, not the
# reader, differs from the source tree there.
KNOWN_FIXTURE_DIFFS = {("ext4_inline", "sparse.bin")}

WINDOWS_RENAMES ={"weird:name?.txt": "weird_name_.txt"} if os.name == "nt" else {}


def local_path(rel: str) -> str:
    parts = [WINDOWS_RENAMES.get(p, p) for p in rel.split("/")]
    return os.path.join(*parts)


def make_gpt_disk(fs_image: Path, dest: Path) -> None:
    """Wrap a filesystem image in a GPT disk: p1 = empty EFI, p2 = the filesystem."""
    sector = 512
    fs = fs_image.read_bytes()
    p1_first, p1_last = 2048, 2048 + 2047
    p2_first = 4096
    p2_last = p2_first + len(fs) // sector - 1
    total = p2_last + 1 + 33

    def entry(type_guid, first, last, name):
        e = uuid.UUID(type_guid).bytes_le + uuid.uuid4().bytes_le
        e += struct.pack("<QQQ", first, last, 0) + name.encode("utf-16-le").ljust(72, b"\0")
        return e

    entries = entry("c12a7328-f81f-11d2-ba4b-00a0c93ec93b", p1_first, p1_last, "EFI")
    entries += entry("0fc63daf-8483-4772-8e79-3d69d8477de4", p2_first, p2_last, "linux")
    entries = entries.ljust(128 * 128, b"\0")
    hdr = bytearray(struct.pack("<8sIIIIQQQQ16sQIII", b"EFI PART", 0x10000, 92, 0, 0,
                                1, total - 1, 34, total - 34, uuid.uuid4().bytes_le,
                                2, 128, 128, zlib.crc32(entries)))
    struct.pack_into("<I", hdr, 16, zlib.crc32(bytes(hdr)))
    mbr = bytearray(512)
    mbr[446:462] = struct.pack("<B3sB3sII", 0, b"\0\x02\0", 0xEE, b"\xff\xff\xff", 1, total - 1)
    mbr[510:512] = b"\x55\xaa"
    with open(dest, "wb") as f:
        f.write(mbr)
        f.write(bytes(hdr).ljust(sector, b"\0"))
        f.write(entries)
        f.seek(p2_first * sector)
        f.write(fs)
        f.truncate(total * sector)


@unittest.skipUnless(IMAGES and MANIFEST.exists(),
                     "fixtures missing: run `bash tests/fixtures/build.sh` (Linux/WSL)")
class ImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        cls.tmp = Path(tempfile.mkdtemp(prefix="ext4peek-test-"))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_cli(self, *argv) -> int:
        with redirect_stdout(io.StringIO()):
            return main([str(a) for a in argv])

    def check_tree(self, dest: Path, label: str):
        for rel, want in self.manifest.items():
            p = dest / local_path(rel)
            with self.subTest(image=label, path=rel):
                if want["type"] == "dir":
                    self.assertTrue(p.is_dir(), f"missing dir {rel}")
                elif want["type"] == "symlink":
                    self.assertEqual(p.read_bytes().decode("utf-8"), want["target"])
                elif (label, rel) in KNOWN_FIXTURE_DIFFS:
                    self.assertTrue(p.is_file())
                else:
                    data = p.read_bytes()
                    self.assertEqual(len(data), want["size"])
                    self.assertEqual(hashlib.sha256(data).hexdigest(), want["sha256"])
                    self.assertAlmostEqual(p.stat().st_mtime, want["mtime"], delta=1)
        # Nothing extra was produced.
        produced = {str(p.relative_to(dest)).replace(os.sep, "/") for p in dest.rglob("*")}
        expected = {"/".join(WINDOWS_RENAMES.get(x, x) for x in r.split("/"))
                    for r in self.manifest}
        self.assertEqual(produced, expected)

    def test_copy_whole_filesystem(self):
        for img in IMAGES:
            dest = self.tmp / f"full_{img.stem}"
            self.assertEqual(self.run_cli("cp", img, "/", dest), 0, img.name)
            shutil.rmtree(dest / "lost+found", ignore_errors=True)
            self.check_tree(dest, img.stem)

    def test_gpt_disk_autodetects_partition(self):
        img = IMAGES[0]
        disk = self.tmp / "disk.img"
        make_gpt_disk(img, disk)
        with Device(str(disk)) as dev:
            parts = read_partitions(dev)
            self.assertEqual([p.index for p in parts], [1, 2])
            self.assertTrue(parts[1].is_linux_fs)
            self.assertEqual(sniff(Slice(dev, parts[1].offset, parts[1].size)), "ext")
        dest = self.tmp / "from_gpt"
        self.assertEqual(self.run_cli("cp", disk, "/repo", dest), 0)
        self.assertTrue((dest / ".git" / "HEAD").is_file())
        self.assertEqual(self.run_cli("cp", disk, "-p", "2", "/hello.txt", self.tmp / "h.txt"), 0)
        self.assertEqual((self.tmp / "h.txt").read_bytes(), b"hello ext4\n")
        # Partition 1 is not ext: asking for it must fail cleanly.
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["ls", str(disk), "-p", "1"]), 1)

    def test_extracted_git_repo_is_intact(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git not installed")
        dest = self.tmp / "repo_check"
        self.assertEqual(self.run_cli("cp", IMAGES[0], "/repo", dest), 0)
        fsck = subprocess.run([git, "-C", str(dest), "fsck", "--full", "--strict"],
                              capture_output=True, text=True)
        self.assertEqual(fsck.returncode, 0, fsck.stderr)
        log = subprocess.run([git, "-C", str(dest), "log", "--oneline"],
                             capture_output=True, text=True).stdout.splitlines()
        self.assertEqual(len(log), 4)
        status = subprocess.run([git, "-C", str(dest), "status", "--porcelain"],
                                capture_output=True, text=True).stdout
        self.assertIn("cv.tex", status)  # the uncommitted change came along too

    def test_lookup_and_symlinks(self):
        with Device(str(IMAGES[0])) as dev:
            fs = Ext4(dev)
            self.assertEqual(fs.read_all(fs.lookup("/link_short")), b"hello ext4\n")
            self.assertEqual(fs.read_all(fs.lookup("/link_dir/deep/a/b/c/d/file.txt")), b"deep\n")
            self.assertEqual(fs.read_all(fs.lookup("/nested/deep/../deep/a/b/c/d/file.txt")),
                             b"deep\n")
            self.assertTrue(fs.lookup("/link_dir", follow_last=False).is_symlink)
            self.assertEqual(len(fs.listdir(fs.lookup("/bigdir"))), 2500)
            self.assertFalse(fs.needs_recovery)

    def test_cat_and_ls(self):
        buf = io.BytesIO()

        class Out:
            buffer = buf

        old = sys.stdout
        sys.stdout = Out()
        try:
            self.assertEqual(main(["cat", str(IMAGES[0]), "/nested/deep/a/b/c/d/file.txt"]), 0)
        finally:
            sys.stdout = old
        self.assertEqual(buf.getvalue(), b"deep\n")
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(main(["ls", "-l", str(IMAGES[0]), "/"]), 0)
        self.assertIn("link_short -> hello.txt", out.getvalue())

    def test_refuses_to_overwrite(self):
        dest = self.tmp / "once.txt"
        self.assertEqual(self.run_cli("cp", IMAGES[0], "/hello.txt", dest), 0)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["cp", str(IMAGES[0]), "/hello.txt", str(dest)]), 1)


class ReadOnlyTests(unittest.TestCase):
    def test_device_handle_is_read_only(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            f.write(b"\0" * 8192)
        try:
            with Device(f.name) as dev:
                self.assertFalse(dev._f.writable())
                self.assertEqual(dev.read(100, 10), b"\0" * 10)
        finally:
            os.unlink(f.name)

    def test_source_never_opened_for_writing(self):
        src = Path(__file__).resolve().parents[1] / "src" / "ext4peek"
        for py in src.glob("*.py"):
            text = py.read_text(encoding="utf-8")
            if py.name == "device.py":
                self.assertNotIn('"r+', text)
                self.assertNotIn('"wb', text)
                self.assertNotIn(".write(", text)


if __name__ == "__main__":
    unittest.main()
