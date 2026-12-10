#!/usr/bin/env bash
# Build ext2/3/4 test images plus a manifest of their expected contents.
# Needs Linux (or WSL) with e2fsprogs >= 1.43, git and python3. No root needed:
# images are populated with `mkfs -d`, never mounted.
#
#   bash tests/fixtures/build.sh            # writes tests/fixtures/out/
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
out="$here/out"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
src="$work/src"
mkdir -p "$src" "$out"

# ---- source tree ------------------------------------------------------------
cd "$src"
echo "hello ext4" > hello.txt
: > empty.txt
printf 'tiny' > tiny.txt                              # inline_data candidate
printf 'ñandú\n' > "ñandú.txt"
printf 'unicode\n' > "日本語.md"
printf 'colon\n' > "weird:name?.txt"                  # needs renaming on Windows
mkdir -p nested/deep/a/b/c/d && echo deep > nested/deep/a/b/c/d/file.txt
mkdir emptydir
mkdir smalldir && echo 1 > smalldir/one && echo 2 > smalldir/two  # inline dir candidate
head -c 3000000 /dev/urandom > random.bin
python3 - <<'EOF'
# A fragmented sparse file: 600 one-block islands separated by holes, so it
# needs hundreds of extents (an extent tree of depth >= 1) or indirect blocks.
import os
with open("sparse.bin", "wb") as f:
    for i in range(600):
        f.seek(i * 2 * 4096)
        f.write(os.urandom(4096))
    f.truncate(600 * 2 * 4096 + 50000)               # trailing hole
EOF
mkdir bigdir
for i in $(seq 1 2500); do echo "$i" > "bigdir/file_with_a_longish_name_$i.txt"; done
ln -s hello.txt link_short
ln -s nested/deep/a/b/c/d/file.txt link_relative_long_target_over_sixty_chars_total_xx
ln -s "$(printf 'x%.0s' $(seq 1 100))/target" link_dangling_long
ln -s nested link_dir

mkdir repo && cd repo
git init -q -b main
git -c user.name=t -c user.email=t@t commit -q --allow-empty -m init
for i in 1 2 3; do
  echo "version $i" > cv.tex
  head -c 20000 /dev/urandom | base64 > data.txt
  git add -A && git -c user.name=t -c user.email=t@t commit -q -m "commit $i"
done
git -c user.name=t -c user.email=t@t gc -q
echo "uncommitted change" >> cv.tex
cd "$src"

# ---- manifest ---------------------------------------------------------------
python3 - "$src" "$out/manifest.json" <<'EOF'
import hashlib, json, os, stat, sys
root, dest = sys.argv[1], sys.argv[2]
m = {}
for dirpath, dirnames, filenames in os.walk(root):
    for name in dirnames + filenames:
        p = os.path.join(dirpath, name)
        rel = os.path.relpath(p, root).replace(os.sep, "/")
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode):
            m[rel] = {"type": "symlink", "target": os.readlink(p)}
        elif stat.S_ISDIR(st.st_mode):
            m[rel] = {"type": "dir"}
        else:
            h = hashlib.sha256(open(p, "rb").read()).hexdigest()
            m[rel] = {"type": "file", "size": st.st_size, "sha256": h, "mtime": int(st.st_mtime)}
json.dump(m, open(dest, "w"), indent=1, sort_keys=True, ensure_ascii=False)
EOF

# ---- images -----------------------------------------------------------------
make() {  # name, mkfs args...
  local name="$1"; shift
  rm -f "$out/$name.img"
  mke2fs -q -F -L "$name" -d "$src" "$@" "$out/$name.img" 96M
  # -D rebuilds directories, turning large ones into htree (dir_index) form.
  e2fsck -fyD "$out/$name.img" >/dev/null 2>&1 || [ $? -le 1 ]
  echo "built $name: $(dumpe2fs -h "$out/$name.img" 2>/dev/null | grep -i 'features' | cut -d: -f2)"
}

make ext4_default -t ext4
make ext4_1k      -t ext4 -b 1024
make ext4_inline  -t ext4 -O inline_data
make ext4_32bit   -t ext4 -O ^64bit,^metadata_csum
make ext4_metabg  -t ext4 -O meta_bg,^resize_inode
make ext3_1k      -t ext3 -b 1024
make ext2_4k      -t ext2 -b 4096
# Deep extent tree: tiny blocks plus extra fragmentation via a 2k block size.
make ext4_2k      -t ext4 -b 2048

echo "done: $out"
