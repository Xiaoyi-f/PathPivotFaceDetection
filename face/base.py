"""
人脸服务抽象层：统一接口 + 双路径设计（v2）。

v2 相比 v1 的关键变化
--------------------
1. 新增 `liveness_and_compare()`：**一次调用同时完成「活体 + 1:1 比对」**。
   这是厂商计价与延迟上的核心优化——腾讯云 LivenessCompare 本身就把两件事一起做了，
   v1 里「活体一次 + 比对一次」是重复付费。
2. `verify_capture()` 重构为基于上面的单次调用，返回结构统一。
   录入前的质量检查直接用 `detect()` 的 `FaceDetectResult`，不再单独定义结果类型。

双路径（不变）
------------
    supports_local_vector      = True  -> extract_feature / compare
    supports_template_hosting  = True  -> bind_template / verify_with_template

三条红线（不变）
--------------
1. 特征向量不离开服务端：FeatureResult.vector 绝不出现在任何 HTTP 响应里。
2. 相似度分数只落审计：前端只拿 matched 布尔值。
3. 统一错误码：厂商错误码全部翻译成 FaceErrorCode。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Optional


class FaceErrorCode(str, Enum):
    """统一错误码，与方案文档 §4.4 对齐。"""

    OK = "OK"
    NO_FACE = "NO_FACE"                    # 未检测到人脸
    MULTI_FACE = "MULTI_FACE"              # 检测到多张人脸
    LOW_QUALITY = "LOW_QUALITY"            # 质量过低（模糊/侧脸/遮挡/太小）
    LIVENESS_FAIL = "LIVENESS_FAIL"        # 活体检测未通过（照片/视频攻击）
    NOT_MATCH = "NOT_MATCH"                # 活体通过但比对不通过（不是本人）
    DUPLICATE_BIND = "DUPLICATE_BIND"      # 疑似重复绑定他人
    NOT_BOUND = "NOT_BOUND"                # 该用户未录入人脸模板
    SERVICE_ERROR = "SERVICE_ERROR"        # 底层服务异常 / 超时 / 网络
    UNAUTHORIZED = "UNAUTHORIZED"          # 密钥无效 / 未开通服务 / 欠费
    INVALID_PARAM = "INVALID_PARAM"        # 参数非法

    # ---- 以下由 api 层直接产生，不对应任何厂商错误码 ----
    CONSENT_REQUIRED = "CONSENT_REQUIRED"              # 缺少当前版本的有效同意
    POLICY_VERSION_MISMATCH = "POLICY_VERSION_MISMATCH"  # 前端持有的文案版本已过期
    PROVIDER_MISMATCH = "PROVIDER_MISMATCH"            # 模板来自其他 provider，需重新录入
    REF_IMAGE_UNREADABLE = "REF_IMAGE_UNREADABLE"      # 基准照解密失败（密钥轮换/密文损坏）
    BAD_PASSWORD = "BAD_PASSWORD"                      # 敏感操作二次验密失败（仅写审计）

    @property
    def is_ok(self) -> bool:
        return self is FaceErrorCode.OK


# ---------------------------------------------------------------- 数据模型


@dataclass
class FaceDetectResult:
    has_face: bool
    face_count: int = 0
    quality: float = 0.0                   # 0.0 ~ 1.0
    # 静默活体分（防伪）：0.0~1.0；-1.0 表示该厂商/该接口不提供
    liveness: float = -1.0
    error_code: FaceErrorCode = FaceErrorCode.OK
    error_msg: str = ""


@dataclass
class LivenessResult:
    passed: bool
    score: float = 0.0                     # 活体分 0.0 ~ 1.0
    error_code: FaceErrorCode = FaceErrorCode.OK
    error_msg: str = ""
    # 厂商回传的「活体通过的最佳帧」（图片字节）。
    # 视频活体接口通常顺带返回它——后续做 1:1 比对必须用这帧，
    # 因为比对接口只吃图片，不能直接喂视频。为空表示厂商没给。
    best_frame: bytes = b""


@dataclass
class FeatureResult:
    """特征向量。只在服务端流转，禁止序列化返回前端。"""

    vector: List[float] = field(default_factory=list)
    dimension: int = 0
    model_version: str = ""
    error_code: FaceErrorCode = FaceErrorCode.OK
    error_msg: str = ""


@dataclass
class TemplateResult:
    """云厂商托管模板的引用（即方案里的 face_id）。"""

    template_id: str = ""
    model_version: str = ""
    error_code: FaceErrorCode = FaceErrorCode.OK
    error_msg: str = ""


@dataclass
class CompareResult:
    """比对结果。similarity 只落审计日志，前端只拿 matched。"""

    matched: bool
    similarity: float = 0.0
    threshold: float = 0.85
    error_code: FaceErrorCode = FaceErrorCode.OK
    error_msg: str = ""


# ---------------------------------------------------------------- 抽象服务


class FaceService(ABC):
    """人脸能力统一抽象。"""

    name: str = "base"
    # 能力标记：业务编排层据此选择调用路径
    supports_local_vector: bool = True
    supports_template_hosting: bool = False
    # 是否支持「活体 + 比对」一次调用完成
    supports_liveness_compare: bool = False
    # 厂商默认的比对相似度阈值（0~1 归一化后）
    default_threshold: float = 0.85

    # ---------- 所有 Provider 必须实现 ----------

    @abstractmethod
    def detect(self, image: bytes) -> FaceDetectResult:
        """检测画面中的人脸数量与质量。"""

    @abstractmethod
    def check_liveness(
        self,
        media: bytes,
        liveness_type: str = "ACTION",
        image_base64: Optional[str] = None,
    ) -> LivenessResult:
        """仅活体检测（不计较是不是本人）。"""

    def liveness_and_compare(
        self,
        media: bytes,
        reference_image: bytes,
        threshold: Optional[float] = None,
    ) -> CompareResult:
        """
        **一次调用完成「活体 + 1:1 比对」。**

        :param media:           用户录制的视频（或连续帧）
        :param reference_image: 基准照（首次录入时的那张正脸照）
        :param threshold:       相似度阈值；None 时用 self.default_threshold

        这是 v2 的核心：把 v1 的「check_liveness + verify_with_template」
        两次云调用合并成一次，延迟与费用都减半。

        默认实现：不支持合并的厂商，退化为先活体再比对（两次调用）。
        """
        thr = self.default_threshold if threshold is None else threshold
        live = self.check_liveness(
            media, image_base64=_to_b64(reference_image) if reference_image else None
        )
        if not live.passed:
            return CompareResult(
                matched=False,
                threshold=thr,
                error_code=live.error_code
                if live.error_code is not FaceErrorCode.OK
                else FaceErrorCode.LIVENESS_FAIL,
                error_msg=live.error_msg or "活体检测未通过",
            )
        raise NotImplementedError(
            f"{self.name} 未实现 liveness_and_compare，且没有可退化的比对能力"
        )

    # ---------- 本地向量路径（supports_local_vector=True 时实现） ----------

    def extract_feature(self, image: bytes) -> FeatureResult:
        raise NotImplementedError(f"{self.name} 不支持本地特征提取（云 SDK 由厂商托管）")

    def compare(
        self,
        feature_a: List[float],
        feature_b: List[float],
        threshold: float = 0.85,
    ) -> CompareResult:
        raise NotImplementedError(f"{self.name} 不支持本地向量比对")

    # ---------- 厂商托管模板路径（supports_template_hosting=True 时实现） ----------

    def bind_template(self, user_id: str, image: bytes) -> TemplateResult:
        """录入：把该用户人脸注册到厂商侧，返回模板引用 template_id。"""
        raise NotImplementedError(f"{self.name} 不支持模板托管")

    def verify_with_template(
        self,
        user_id: str,
        media: bytes,
        threshold: float = 0.85,
    ) -> CompareResult:
        """登录：用厂商侧模板做 1:1 比对（需要单独拿 media 当比对图）。"""
        raise NotImplementedError(f"{self.name} 不支持模板比对")

    def unbind_template(self, user_id: str) -> bool:
        """解绑：删除厂商侧模板。"""
        raise NotImplementedError(f"{self.name} 不支持模板解绑")

    def warmup(self) -> None:
        """可选：进程启动后的预热（拿 token / 建库 / 建立连接），默认空操作。

        子类可覆盖，做一次性的、**允许失败**的后台准备；失败不应影响服务启动，
        首次真实调用时自然会重试。api 层会在启动时把本方法丢进线程池执行，
        避免「第一个登录的人被迫多等一次 token 往返 / 建库」。
        """
        return None

    # ---------- 编排便捷方法 ----------

    def verify_capture(
        self,
        media: bytes,
        template: Optional[List[float]] = None,
        user_id: Optional[str] = None,
        threshold: Optional[float] = None,
        reference_image: Optional[bytes] = None,
    ) -> dict:
        """
        一步完成登录编排：**活体 + 比对只调用一次底层能力**。

        :param media:          用户录制的视频
        :param template:       本地向量路径的基准向量
        :param user_id:        托管模板路径的用户 ID（需要 reference_image）
        :param threshold:      相似度阈值，None 用 provider 默认值
        :param reference_image: 基准照（合并调用路径下从库里取上次录入的照片）

        返回 dict: {ok, stage, path, matched, similarity, error_code, message}
        （similarity 仅供服务端审计，api 层不得写进响应）
        """
        thr = self.default_threshold if threshold is None else threshold

        # 路径 A：本地向量
        if self.supports_local_vector and template is not None:
            cmp = self._verify_local(media, template, thr)
            return _cmp_to_dict(cmp, "local_vector")

        # 路径 B：厂商单次合并调用（视频 + 基准照 → 活体与比对一次算完）
        # 注意：这条路径**不查云端人像库**，比的是传进来的 reference_image。
        if self.supports_template_hosting and user_id is not None:
            if reference_image is None:
                return {
                    "ok": False,
                    "stage": "dispatch",
                    "path": "merged_compare",
                    "matched": False,
                    "error_code": FaceErrorCode.INVALID_PARAM.value,
                    "message": "合并调用需要基准照 reference_image（活体比对必需）",
                }
            cmp = self.liveness_and_compare(media, reference_image, thr)
            return _cmp_to_dict(cmp, "merged_compare")

        return {
            "ok": False,
            "stage": "dispatch",
            "path": None,
            "matched": False,
            "error_code": FaceErrorCode.INVALID_PARAM.value,
            "message": "未提供比对基准（template 或 user_id）",
        }

    def _verify_local(self, media: bytes, template: List[float], thr: float) -> CompareResult:
        """本地向量路径：先活体，再抽取 + 余弦比对（单进程内完成）。"""
        live = self.check_liveness(media)
        if not live.passed:
            return CompareResult(
                matched=False,
                threshold=thr,
                error_code=live.error_code
                if live.error_code is not FaceErrorCode.OK
                else FaceErrorCode.LIVENESS_FAIL,
                error_msg=live.error_msg or "活体检测未通过",
            )
        feat = self.extract_feature(media)
        if not feat.error_code.is_ok:
            return CompareResult(
                matched=False, threshold=thr,
                error_code=feat.error_code, error_msg=feat.error_msg,
            )
        return self.compare(template, feat.vector, thr)


# ---------------------------------------------------------------- 工具


def _cmp_to_dict(cmp: CompareResult, path: str) -> dict:
    code = cmp.error_code
    return {
        "ok": cmp.matched,
        "stage": "compare",
        "path": path,
        "matched": cmp.matched,
        # 只供服务端写审计；调用方（api 层）不得把它塞进响应体
        "similarity": cmp.similarity,
        "error_code": code.value,
        "message": cmp.error_msg or "",
    }


def _to_b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("utf-8")


def cosine(a: List[float], b: List[float]) -> float:
    """余弦相似度：两个归一化向量的点积。"""
    import math

    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)