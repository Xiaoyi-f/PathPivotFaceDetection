"""把「加密上线前」的历史备份加密归档，然后安全清除明文。

为什么需要它
------------
加密只作用于**写入路径**：`face_crypto.seal_image()` 之后进库的才是密文。
加密上线那一刻做出来的整库备份（*.bak-YYYYMMDD-HHMMSS）里仍是明文原图，
程序并不知道这个文件存在，也就永远不会去加密它。

直接删掉会丢掉唯一的回滚点；留着又等于「加密白做」。折中做法：
先用同一把主密钥把它整体加密成 `.enc`（可逆、可回滚），校验通过后再
覆写并删除明文。归档密钥与归档文件必须分开存放，否则等于没加密。

用法
----
    python scripts/seal_backup.py data/face.db.bak-20261207-193656
        -> 生成 data/face.db.bak-20261207-193656.enc
        -> 逐字节校验能解回原样
        -> 零字节覆写 + fsync + 删除明文

    python scripts/seal_backup.py --open data/xxx.enc out.bak
        -> 还原（需要同一把 FACE_REF_IMAGE_KEY）
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from face import crypto  # noqa: E402

CHUNK = 1 << 20          # 1MB 覆写块
PASSES = 3               # 覆写遍数；SSD 上不保证物理擦除，但足以让普通恢复工具失效


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def _aad_id(path: Path) -> str:
    """AAD 里带上文件名：把 A 文件的密文改名冒充 B 会解不开。"""
    return f"backup:{path.name}"


def seal_file(src: Path, *, keep_plain: bool = False) -> int:
    if not src.is_file():
        print(f"✗ 文件不存在：{src}")
        return 2

    dst = src.with_suffix(src.suffix + ".enc")
    if dst.exists():
        print(f"✗ 目标已存在，拒绝覆盖：{dst}")
        return 2

    plain = src.read_bytes()
    if not plain:
        print("✗ 空文件")
        return 2

    # 已经是密文（或已经是 .enc）就别重复加密
    if crypto.is_sealed(plain):
        print(f"· {src.name} 已是密文，跳过加密，仅清除明文副本")
    else:
        blob = crypto.seal(plain, _aad_id(src))
        dst.write_bytes(blob)

    # 立刻校验：解不回来就绝不删源文件
    try:
        back = crypto.unseal(dst.read_bytes(), _aad_id(src))
    except Exception as exc:  # noqa: BLE001
        print(f"✗ 归档校验失败（{exc}），已保留明文 {src}")
        dst.unlink(missing_ok=True)
        return 3
    if back != plain:
        print("✗ 归档校验不一致，已保留明文")
        dst.unlink(missing_ok=True)
        return 3

    print(f"✓ 归档完成：{dst.name}  {dst.stat().st_size:,} B")
    print(f"  明文 sha256 {hashlib.sha256(plain).hexdigest()}")
    print(f"  解密复核通过（round-trip 字节一致）")

    if keep_plain:
        print("· --keep-plain 已指定，明文保留不动")
        return 0

    # 覆写：先写随机/零字节覆盖原有数据块，再删目录项
    size = src.stat().st_size
    with open(src, "r+b") as f:
        for _ in range(PASSES):
            f.seek(0)
            left = size
            while left > 0:
                n = min(CHUNK, left)
                f.write(b"\x00" * n)
                left -= n
            f.flush()
            os.fsync(f.fileno())
    src.unlink()

    print(f"✓ 明文已覆写 {PASSES} 遍（{size:,} B）并删除")
    return 0


def open_file(src: Path, out: Path) -> int:
    if not src.is_file():
        print(f"✗ 文件不存在：{src}")
        return 2
    if out.exists():
        print(f"✗ 输出已存在，拒绝覆盖：{out}")
        return 2
    data = crypto.unseal(src.read_bytes(), _aad_id(Path(str(src)[: -len(".enc")])))
    out.write_bytes(data)
    print(f"✓ 已还原：{out}  {len(data):,} B")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="历史明文备份加密归档")
    ap.add_argument("path", help="要归档的文件（或 .enc 文件，配合 --open）")
    ap.add_argument("--open", dest="restore_to", metavar="OUT", help="解密还原到 OUT")
    ap.add_argument("--keep-plain", action="store_true", help="只加密，不删明文")
    args = ap.parse_args()

    src = Path(args.path)
    if args.restore_to:
        return open_file(src, Path(args.restore_to))
    return seal_file(src, keep_plain=args.keep_plain)


if __name__ == "__main__":
    raise SystemExit(main())
