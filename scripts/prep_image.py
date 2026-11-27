"""把任意图片压缩成可上传腾讯云 iai 的工作副本（长边 ≤1280、JPEG、≤1MB）。

用法：
    python scripts/prep_image.py "源图路径" [输出路径]
默认输出到 tests/fixtures/face_a.jpg（该目录里的图片不入库，见其 README）
"""
from __future__ import annotations

import os
import sys

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    src = sys.argv[1]
    dst = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        ROOT, "tests", "fixtures", "face_a.jpg"
    )

    if not os.path.exists(src):
        print(f"找不到源文件: {src}")
        return 2

    im = Image.open(src)
    print(f"原图: {im.size[0]}x{im.size[1]}  模式={im.mode}  "
          f"大小={os.path.getsize(src)/1024/1024:.2f} MB")

    im = im.convert("RGB")
    w, h = im.size
    scale = min(1.0, 1280 / max(w, h))
    if scale < 1.0:
        im = im.resize((round(w * scale), round(h * scale)), Image.LANCZOS)

    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)

    # 逐步降质量，直到 < 1MB（给 base64 扩张留足余量）
    for q in (88, 82, 76, 70, 62):
        im.save(dst, "JPEG", quality=q, optimize=True)
        size = os.path.getsize(dst)
        if size <= 1024 * 1024:
            break
    print(f"输出: {im.size[0]}x{im.size[1]}  quality={q}  "
          f"大小={size/1024:.0f} KB")
    print(f"路径: {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
