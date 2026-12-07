"""把已有的明文基准照迁移为「压缩 + AES-256-GCM 密文 + 保留期」。

为什么需要这个脚本
------------------
老版本的 face_templates.ref_image 是 NOT NULL 的明文 BLOB，库里能直接
读出一张 JPEG。改代码只影响新数据，历史数据必须迁移——否则「已加密」
只是对新用户成立。

一个必须做对的细节
------------------
SQLite 的 UPDATE 不会覆写旧页，旧明文会残留在**空闲页**里；开了 WAL 时
还可能留在 -wal 文件里。所以迁移完成后必须：
    PRAGMA wal_checkpoint(TRUNCATE)  →  VACUUM  →  删掉 -wal/-shm
然后**在文件层面**确认真实字节里已经没有 JPEG 文件头。

用法
----
    python scripts/migrate_ref_image_crypto.py            # 执行迁移
    python scripts/migrate_ref_image_crypto.py --dry-run  # 只看会改什么
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from face import crypto as face_crypto  # noqa: E402
from face.env import load_env  # noqa: E402
from face.store import Store  # noqa: E402

ENV_PATH = ROOT / ".env"
JPEG_MAGIC = b"\xff\xd8\xff"
PNG_MAGIC = b"\x89PNG"


def ensure_key() -> tuple[str, bool]:
    """确保 .env 里有密钥。返回 (密钥, 是否新生成)。"""
    load_env()
    key = (os.getenv(face_crypto.KEY_ENV) or "").strip()
    if key:
        return key, False

    key = face_crypto.generate_key()
    os.environ[face_crypto.KEY_ENV] = key

    try:
        existing = ENV_PATH.read_bytes() if ENV_PATH.exists() else b""
        nl = "\r\n" if b"\r\n" in existing else "\n"
        block = (
            f"{nl}# ---- 人脸基准照加密密钥（自动生成于 "
            f"{datetime.now():%Y-%m-%d %H:%M:%S}）----{nl}"
            f"{face_crypto.KEY_ENV}={key}{nl}"
        )
        with open(ENV_PATH, "ab") as f:
            f.write(block.encode("utf-8"))
        return key, True
    except OSError as exc:
        print(f"[!] 无法写入 .env（{exc}），请手动设置 {face_crypto.KEY_ENV}")
        return key, True


def count_plaintext(db: Path) -> int:
    conn = sqlite3.connect(str(db))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(face_templates)")}
        # 老库可能还没有 ref_image_enc 列（由 Store 初始化时迁移加上）
        enc_expr = "ref_image_enc" if "ref_image_enc" in cols else "''"
        rows = conn.execute(
            f"SELECT ref_image, {enc_expr} AS enc FROM face_templates "
            "WHERE ref_image IS NOT NULL"
        ).fetchall()
    finally:
        conn.close()
    return sum(
        1 for blob, enc in rows
        if not enc and blob and not face_crypto.is_sealed(blob)
    )


def scan_raw(db: Path) -> tuple[int, int]:
    """在文件层面找 JPEG/PNG 文件头，验证旧明文是否真的被清掉。"""
    data = db.read_bytes()
    return data.count(JPEG_MAGIC), data.count(PNG_MAGIC)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--ttl-days", type=int, default=30, help="保留天数，默认 30")
    args = ap.parse_args()

    data_dir = Path(os.getenv("DATA_DIR", ROOT / "data"))
    db = data_dir / "face.db"
    if not db.exists():
        print(f"[x] 数据库不存在：{db}")
        return 1

    key, generated = ensure_key()
    if generated:
        print(f"[+] 已生成新密钥并写入 {ENV_PATH}")
        print("    ⚠ 请立刻备份该密钥（或改存 KMS）：密钥丢失 = 所有基准照无法解密")

    plain_before = count_plaintext(db)
    jpg_before, png_before = scan_raw(db)
    print(f"[i] 迁移前：待加密记录 {plain_before} 条；文件内 JPEG 头 {jpg_before} 处、PNG 头 {png_before} 处")

    if args.dry_run:
        print("[i] --dry-run，未做任何修改")
        return 0

    backup = db.with_name(f"face.db.bak-{datetime.now():%Y%m%d-%H%M%S}")
    shutil.copy2(db, backup)
    print(f"[+] 已备份：{backup}")

    store = Store(db)
    expire_at = time.time() + args.ttl_days * 86400
    migrated, failed = 0, 0
    try:
        for user_id, blob in store.iter_ref_images():
            if face_crypto.is_sealed(blob):
                continue
            try:
                sealed = face_crypto.seal_image(blob, user_id, key=face_crypto.load_key())
                store.set_ref_image(user_id, sealed, expire_at, face_crypto.MAGIC.decode())
                print(f"    {user_id}: {len(blob)}B -> {len(sealed)}B（密文）")
                migrated += 1
            except Exception as exc:  # noqa: BLE001
                failed += 1
                print(f"[!] {user_id} 迁移失败：{exc}")
    finally:
        store.close()

    # 旧明文残留在空闲页 / WAL 里，必须压实
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()

    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass

    plain_after = count_plaintext(db)
    jpg_after, png_after = scan_raw(db)

    print()
    print(f"[✓] 迁移完成：成功 {migrated} 条，失败 {failed} 条")
    print(f"[i] 迁移后：明文记录 {plain_after} 条；文件内 JPEG 头 {jpg_after} 处、PNG 头 {png_after} 处")
    if plain_after == 0 and jpg_after == 0 and png_after == 0:
        print("[✓] 校验通过：数据库文件层面已无可直接读取的人脸图像")
        return 0 if failed == 0 else 2
    print("[!] 校验未通过：仍有明文残留，请检查是否有其它进程持有连接（WAL 未释放）")
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
