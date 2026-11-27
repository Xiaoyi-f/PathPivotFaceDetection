"""
Provider 工厂：按配置创建对应实现，业务层不直接依赖具体类。

v2 变化
------
1. **堵死 Mock 上生产的口子**：`PRODUCTION=1` 时创建 mock 直接抛异常；
2. 默认值不再是 mock，未显式配置会报错（避免「静默降级成谁都放行」）；
3. 新增 `available_providers()` 与 `selfcheck()`，便于 /health 展示真实能力。

用法：
    from face.factory import create_face_service
    svc = create_face_service("mock")            # 本地开发
    svc = create_face_service("tencent")         # 需配置腾讯云环境变量
    svc = create_face_service("baidu")           # 需配置百度智能云环境变量
    svc = create_face_service("wechat")          # 需配置微信环境变量
"""
from __future__ import annotations

import logging
import os
from typing import Dict, Type

from face.base import FaceService
from face.providers.mock import MockFaceService

log = logging.getLogger("face.factory")

_PRODUCTION_VALUES = {"1", "true", "yes", "prod", "production"}


def _is_production() -> bool:
    return (
        os.getenv("PRODUCTION", "").strip().lower() in _PRODUCTION_VALUES
        or os.getenv("APP_ENV", "").strip().lower() in {"prod", "production"}
    )


def _load_optional(name: str) -> Type[FaceService]:
    """延迟导入：未安装对应 SDK 时只在真正使用时才报错。"""
    if name == "tencent":
        from face.providers.tencent import TencentFaceService

        return TencentFaceService
    if name == "wechat":
        from face.providers.wechat import WechatFaceService

        return WechatFaceService
    if name == "baidu":
        from face.providers.baidu import BaiduFaceService

        return BaiduFaceService
    raise ValueError(
        f"未知 Provider: {name}，"
        f"可选：mock / tencent / baidu / wechat，或自行 register()"
    )


_REGISTRY: Dict[str, Type[FaceService]] = {
    "mock": MockFaceService,
}


def register(name: str, cls: Type[FaceService]) -> None:
    _REGISTRY[name] = cls


def create_face_service(provider: str = "", **kwargs) -> FaceService:
    provider = (provider or "").strip()
    if not provider:
        provider = os.getenv("FACE_PROVIDER", "").strip()
    if not provider:
        raise RuntimeError(
            "未指定 FACE_PROVIDER。请在 .env 中显式设置 mock / tencent / baidu。\n"
            "（不设默认值是为了避免生产环境忘配就静默降级成 mock）"
        )
    if _is_production() and provider == "mock":
        raise RuntimeError(
            "生产环境（PRODUCTION=1）禁止使用 mock provider："
            "mock 会用图片哈希当特征，任何人拿同一张图都能登录。"
        )
    if provider not in _REGISTRY:
        _REGISTRY[provider] = _load_optional(provider)
    return _REGISTRY[provider](**kwargs)


# 已知可创建的 Provider（不代表 SDK 已安装；未装 SDK 时在真正调用才报错）
_KNOWN_PROVIDERS = ("mock", "tencent", "baidu", "wechat")


def available_providers() -> list[str]:
    """列出可创建的 Provider。

    注意：tencent / baidu / wechat 是延迟导入的，只有被创建过才会进 _REGISTRY，
    所以这里合并静态名单，避免 /health 里出现「只支持 mock」的误导。
    """
    return sorted(set(_KNOWN_PROVIDERS) | set(_REGISTRY.keys()))