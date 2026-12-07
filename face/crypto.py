"""人脸基准照的加密存储。

为什么这样做
------------
1. **先压缩再加密**：121KB 原图 → 约 35KB，密文体积同步下降，
   同时顺手丢掉 EXIF（里面可能带拍摄地点、设备型号、时间）。
2. **AES-256-GCM（AEAD）**：加密与完整性校验一体。密文被改一个字节，
   解密时直接抛错，而不是悄悄解出一堆垃圾。
3. **AAD 绑定 user_id**：把 A 的密文搬到 B 的名下，解密会失败。
   没有这一步，库被拿到就能「张冠李戴」。
4. **自描述格式**：`MAGIC || nonce || tag || ciphertext`。
   将来换算法只认 MAGIC 前缀即可平滑迁移，不用改表结构。
5. **密钥只从环境变量 / 密钥文件读**：绝不入库、绝不进代码库。
   库里出现密钥等于没加密。

存储格式（v1）
-------------
    b"FRIMG1" | nonce(12B) | tag(16B) | ciphertext(N B)

合规对照
--------
- 《个人信息保护法》第 51 条：采取加密、去标识化等安全技术措施
- 《人脸识别技术应用安全管理办法》：人脸信息应加密存储
"""
from __future__ import annotations

import base64
import os
from typing import Optional

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes

MAGIC = b"FRIMG1"
NONCE_LEN = 12
TAG_LEN = 16
KEY_LEN = 32

KEY_ENV = "FACE_REF_IMAGE_KEY"
KEY_FILE_ENV = "FACE_REF_IMAGE_KEY_FILE"

DEFAULT_MAX_SIDE = 480
DEFAULT_QUALITY = 75


class CryptoConfigError(RuntimeError):
    """密钥缺失或格式不对——属于部署错误，不该被当成业务失败吞掉。"""


class DecryptError(RuntimeError):
    """密文损坏、被篡改，或 AAD（user_id）不匹配。"""


# ------------------------------------------------------------------ 密钥


def load_key() -> bytes:
    """从环境变量或密钥文件读取 32 字节主密钥（base64）。

    生产建议用 KMS / 密钥管理服务注入，这里保留环境变量与文件两种方式，
    是为了本地开发与容器化部署都能用。
    """
    raw = (os.getenv(KEY_ENV) or "").strip()

    if not raw:
        path = (os.getenv(KEY_FILE_ENV) or "").strip()
        if path and os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                raw = f.read().strip()

    if not raw:
        raise CryptoConfigError(
            f"缺少加密密钥：请设置环境变量 {KEY_ENV}（32 字节 base64）。\n"
            f"生成方式：python -m face.crypto --genkey"
        )

    try:
        key = base64.b64decode(raw, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise CryptoConfigError(f"{KEY_ENV} 不是合法的 base64：{exc}") from exc

    if len(key) != KEY_LEN:
        raise CryptoConfigError(
            f"{KEY_ENV} 必须是 {KEY_LEN} 字节（AES-256），当前 {len(key)} 字节"
        )
    return key


def generate_key() -> str:
    """生成新密钥（base64 字符串），用于首次部署或轮换。"""
    return base64.b64encode(get_random_bytes(KEY_LEN)).decode()


# ------------------------------------------------------------------ 压缩


def compress(
    image: bytes,
    max_side: int = DEFAULT_MAX_SIDE,
    quality: int = DEFAULT_QUALITY,
) -> bytes:
    """缩放 + 重编码为 JPEG，顺带丢弃 EXIF。

    失败时原样返回——加密不能因为压缩失败而跳过，宁可存大一点的密文。
    """
    try:
        from io import BytesIO

        from PIL import Image, ImageOps
    except ImportError:
        return image

    try:
        with Image.open(BytesIO(image)) as im:
            im = ImageOps.exif_transpose(im)   # 按 EXIF 摆正，同时丢弃 EXIF
            if im.mode != "RGB":
                im = im.convert("RGB")         # 去 alpha / 调色板，统一编码
            im.thumbnail((max_side, max_side), Image.LANCZOS)
            out = BytesIO()
            im.save(out, format="JPEG", quality=quality, optimize=True)
            data = out.getvalue()
            # 极小概率压缩后反而变大（原图本来就是小尺寸高质量），取小者
            return data if len(data) < len(image) else image
    except Exception:  # noqa: BLE001
        return image


# ------------------------------------------------------------------ 加解密


def _aad(user_id: str) -> bytes:
    """附加认证数据：把密文和用户绑定，防止密文搬运。"""
    return f"v1|{user_id}".encode("utf-8")


def is_sealed(blob: Optional[bytes]) -> bool:
    return bool(blob) and blob[: len(MAGIC)] == MAGIC


def seal(plain: bytes, user_id: str, key: Optional[bytes] = None) -> bytes:
    """加密任意字节，返回自描述的密文块。"""
    if not plain:
        raise ValueError("seal() 收到空数据")
    key = key or load_key()
    nonce = get_random_bytes(NONCE_LEN)
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce, mac_len=TAG_LEN)
    cipher.update(_aad(user_id))
    ciphertext, tag = cipher.encrypt_and_digest(plain)
    return MAGIC + nonce + tag + ciphertext


def unseal(blob: bytes, user_id: str, key: Optional[bytes] = None) -> bytes:
    """解密。兼容历史明文：没有 MAGIC 前缀的数据原样返回。"""
    if not is_sealed(blob):
        return blob

    key = key or load_key()
    body = blob[len(MAGIC):]
    if len(body) < NONCE_LEN + TAG_LEN:
        raise DecryptError("密文长度不足，数据已损坏")

    nonce = body[:NONCE_LEN]
    tag = body[NONCE_LEN:NONCE_LEN + TAG_LEN]
    ciphertext = body[NONCE_LEN + TAG_LEN:]

    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce, mac_len=TAG_LEN)
    cipher.update(_aad(user_id))
    try:
        return cipher.decrypt_and_verify(ciphertext, tag)
    except ValueError as exc:
        raise DecryptError(
            "解密失败：密文被篡改、密钥不匹配，或该密文不属于此用户"
        ) from exc


def seal_image(image: bytes, user_id: str, key: Optional[bytes] = None) -> bytes:
    """业务入口：压缩 + 加密。"""
    return seal(compress(image), user_id, key=key)


def describe(blob: Optional[bytes]) -> dict:
    """给诊断接口用：不解密，只看形状。绝不返回明文。"""
    if not blob:
        return {"present": False}
    return {
        "present": True,
        "encrypted": is_sealed(blob),
        "bytes": len(blob),
    }


# ------------------------------------------------------------------ CLI


def _cli() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="人脸基准照加密工具")
    parser.add_argument("--genkey", action="store_true", help="生成一个新的 32 字节密钥")
    parser.add_argument("--selftest", action="store_true", help="跑一遍加解密自检")
    args = parser.parse_args()

    if args.genkey:
        print(generate_key())
        return 0

    if args.selftest:
        key = get_random_bytes(KEY_LEN)
        plain = b"\xff\xd8" + b"fake-jpeg-payload" * 50
        blob = seal(plain, "u_selftest", key=key)
        assert is_sealed(blob), "密文缺少 MAGIC"
        assert unseal(blob, "u_selftest", key=key) == plain, "往返不一致"
        try:
            unseal(blob, "u_other", key=key)
        except DecryptError:
            print("selftest OK：往返一致，跨用户解密被拒")
            return 0
        print("selftest FAILED：跨用户解密未被拦住")
        return 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
