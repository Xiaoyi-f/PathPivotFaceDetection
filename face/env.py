"""极简 .env 加载与密钥脱敏（不依赖 python-dotenv）。

示例脚本、诊断脚本和测试都需要「把 .env 读进环境变量」这一步，
之前每个文件各复制了一份 load_env()，逻辑还不完全一致
（有的用 setdefault，有的判断 not os.getenv）。统一放这里。

用法：
    from face.env import load_env, mask
    load_env()                      # 读 <项目根>/.env，已存在的环境变量优先
    print(mask(os.getenv("TENCENT_SECRET_ID", "")))
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

# face/env.py -> face/ -> 项目根目录
ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Optional[Path] = None, override: bool = False) -> None:
    """把 .env 的内容读进 os.environ。

    Args:
        path: .env 路径，默认项目根目录下的 .env。
        override: False（默认）时已存在的环境变量优先——命令行 / CI 传进来的值
            要能盖住文件，这是常规预期；True 时文件强制覆盖。

    只做 `KEY=VALUE` 的逐行解析，支持 # 注释、行首尾空白、值两侧的引号。
    刻意不引入 python-dotenv：多一个依赖，只为省这 15 行不划算。
    """
    p = Path(path) if path is not None else ROOT / ".env"
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or not value:
            continue
        if override or not os.getenv(key):
            os.environ[key] = value


def mask(secret: str, head: int = 6, tail: int = 2) -> str:
    """脱敏展示：只留头尾，中间用 * 代替。空值返回 (空)。"""
    if not secret:
        return "(空)"
    if len(secret) <= head + tail:
        return secret[:1] + "*" * max(1, len(secret) - 1)
    return secret[:head] + "*" * 6 + secret[-tail:]
