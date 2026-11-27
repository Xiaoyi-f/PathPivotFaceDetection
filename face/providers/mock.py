"""
Mock Provider：本地开发/联调用的假实现，不需要任何 API Key。

用途（不是「假货」贬义，是工程上标准的 Test Double）：
1. 让整条链路在云服务未开通前就能跑通：登录 -> 引导 -> 同意 -> 录入 -> 刷脸登录。
2. 同时支持两条路径（本地向量 / 托管模板），前后端两条分支都能自测。
3. 余弦相似度与阈值判断是**真的在算**，不是无脑 return True。

实现技巧：用图像内容的 SHA-256 作为确定性种子生成向量，同图同向量。

⚠️ 局限（务必知道）：
- 它「看不懂脸」：同一人换角度/光线 = 完全不同的向量，会判失败；
  真人脸识别不会这样。所以 Mock 只能验证「流程通不通」，验证不了「准不准」。
- 约定暗号：前 64 字节含 noface -> 无人脸；含 spoof -> 活体失败；含 multi -> 多人脸。
"""
from __future__ import annotations

import hashlib
import math
from typing import Dict, List, Tuple

from face.base import (
    CompareResult,
    FaceDetectResult,
    FaceErrorCode,
    FaceService,
    FeatureResult,
    LivenessResult,
    TemplateResult,
    cosine,
)

DIM = 512


def _cosine(a: List[float], b: List[float]) -> float:
    return cosine(a, b)


class MockFaceService(FaceService):
    name = "mock"
    supports_local_vector = True
    supports_template_hosting = True
    supports_liveness_compare = True
    default_threshold = 0.85

    def __init__(self, dim: int = DIM):
        self.dim = dim
        # 模拟"厂商侧模板库"：user_id -> (template_id, vector, reference_image)
        self._templates: Dict[str, Tuple[str, List[float], bytes]] = {}

    # ---------- 内部 ----------

    def _vector_from_bytes(self, image: bytes) -> List[float]:
        """确定性伪特征：同内容 -> 同向量。

        ⚠️ 注意：这里对「图片」和「视频」生成的向量**不可能相似**（哈希完全无关）。
        真实场景里人脸 embedding 是对「人脸内容」计算的，同一人的照片和视频
        会得到接近的向量；Mock 做不到这一点。因此 mock 的
        liveness_and_compare 用 ref_image 向量当基准（见下方的实现说明）。
        """
        seed = hashlib.sha256(image).digest()
        vals = []
        for i in range(self.dim):
            b = seed[i % len(seed)]
            vals.append(((b / 255.0) * 2.0 - 1.0) + (i % 7) * 0.001)
        norm = math.sqrt(sum(v * v for v in vals)) or 1.0
        return [v / norm for v in vals]

    @staticmethod
    def _subject_key(data: bytes) -> bytes:
        """
        Mock 专用「人物标识」推导。

        真实人脸模型对人脸内容抽特征，所以「同一人的照片」和「同一人的视频」
        embedding 是接近的；而 SHA-256 对两者完全无关。为了在 Mock 里也能
        表达「视频里的人和照片里的人是同一个人」，约定：

            人物标识 = 载荷前 512 字节中第一段**不是结构标记开头**的 ASCII 词

        PNG 的 IHDR/IDAT/IEND、WebM 的 EBML、演示脚本里的 demo_ 前缀，
        对任何人物都一样，不能当作身份；应当跳过它们，找到后面真正携带
        人物信息的那一段（例如 personA / personB）。

        找不到可用标识时退回内容哈希，即退化为「同字节才算同人」。
        """
        # 结构标记用「前缀」匹配：IHDR 后面紧跟的 IDAT 会被连成 idatx 之类
        structural = (
            b"png", b"ihdr", b"idat", b"iend", b"exif", b"jfif", b"dqt", b"dht",
            b"jpeg", b"jpg", b"bmp", b"webp", b"riff",
            b"ebml", b"webm", b"mkv", b"mp4", b"isom", b"ftyp", b"moov", b"trak",
            b"stbl", b"mdat", b"avc", b"vp8", b"vp9", b"vpc", b"gif8", b"gif9",
            b"sof", b"demo", b"spoof", b"noface", b"multi",
        )
        cur = bytearray()

        def usable(tok: bytes) -> bool:
            return len(tok) >= 3 and not tok.startswith(structural)

        for b in data[:512]:
            if (48 <= b <= 57) or (65 <= b <= 90) or (97 <= b <= 122):
                cur.append(b)
            else:
                tok = bytes(cur).lower()
                if usable(tok):
                    return tok
                cur.clear()
        tok = bytes(cur).lower()
        if usable(tok):
            return tok
        return hashlib.sha256(data).digest()[:16]

    def _subject_vector(self, data: bytes) -> List[float]:
        key = self._subject_key(data)
        # 把人物标识扩展成和真实 embedding 同等的维度，保证余弦可比
        seed = hashlib.sha256(key).digest()
        vals = []
        for i in range(self.dim):
            b = seed[(i * 7) % len(seed)] ^ seed[i % len(seed)]
            vals.append(((b / 255.0) * 2.0 - 1.0) + (i % 11) * 0.0007)
        norm = math.sqrt(sum(v * v for v in vals)) or 1.0
        return [v / norm for v in vals]

    # ---------- 必选能力 ----------

    def detect(self, image: bytes) -> FaceDetectResult:
        if not image:
            return FaceDetectResult(
                has_face=False,
                error_code=FaceErrorCode.INVALID_PARAM,
                error_msg="图像为空",
            )
        head = image[:64]
        if b"noface" in head:
            return FaceDetectResult(
                has_face=False, face_count=0, quality=0.2,
                error_code=FaceErrorCode.NO_FACE, error_msg="未检测到人脸",
            )
        if b"multi" in head:
            return FaceDetectResult(
                has_face=True, face_count=2, quality=0.9,
                error_code=FaceErrorCode.MULTI_FACE, error_msg="检测到 2 张人脸",
            )
        return FaceDetectResult(has_face=True, face_count=1, quality=0.93)

    def check_liveness(
        self,
        media: bytes,
        liveness_type: str = "ACTION",
        image_base64: str | None = None,
    ) -> LivenessResult:
        if not media:
            return LivenessResult(
                passed=False,
                error_code=FaceErrorCode.INVALID_PARAM,
                error_msg="活体媒体为空",
            )
        if b"spoof" in media[:64]:
            return LivenessResult(
                passed=False, score=0.31,
                error_code=FaceErrorCode.LIVENESS_FAIL,
                error_msg="活体检测未通过，疑似照片/视频攻击",
            )
        return LivenessResult(passed=True, score=0.97)

    # ---------- ★ 核心：一次完成活体 + 比对 ----------

    def liveness_and_compare(
        self,
        media: bytes,
        reference_image: bytes,
        threshold: float | None = None,
    ) -> CompareResult:
        thr = self.default_threshold if threshold is None else threshold
        live = self.check_liveness(media)
        if not live.passed:
            return CompareResult(
                matched=False, threshold=thr,
                error_code=live.error_code, error_msg=live.error_msg,
            )
        sim = _cosine(
            self._subject_vector(reference_image),
            self._subject_vector(media),
        )
        # 真实人脸模型同人相似度不是 1.0（角度/光线/表情会掉分），这里模拟一点噪声，
        # 避免在 Mock 上产生「同人一定满分」的错觉。同人约 0.97~0.99，异人接近 0。
        if sim > 0.9:
            sim = 1.0 - 0.03 * (hashlib.sha256(media).digest()[0] / 255.0)
        matched = sim >= thr
        return CompareResult(
            matched=matched,
            similarity=round(sim, 4),
            threshold=thr,
            error_code=FaceErrorCode.OK if matched else FaceErrorCode.NOT_MATCH,
            error_msg="" if matched else "未识别到本人",
        )

    # ---------- 本地向量路径 ----------

    def extract_feature(self, image: bytes) -> FeatureResult:
        if not image:
            return FeatureResult(
                error_code=FaceErrorCode.INVALID_PARAM, error_msg="图像为空"
            )
        return FeatureResult(
            vector=self._vector_from_bytes(image),
            dimension=self.dim,
            model_version="mock-arcface-v1",
        )

    def compare(
        self,
        feature_a: List[float],
        feature_b: List[float],
        threshold: float = 0.85,
    ) -> CompareResult:
        sim = _cosine(feature_a, feature_b)
        matched = sim >= threshold
        return CompareResult(
            matched=matched,
            similarity=round(sim, 4),
            threshold=threshold,
            error_code=FaceErrorCode.OK if matched else FaceErrorCode.NOT_MATCH,
            error_msg="" if matched else "未识别到本人",
        )

    # ---------- 托管模板路径 ----------

    def bind_template(self, user_id: str, image: bytes) -> TemplateResult:
        if not user_id or not image:
            return TemplateResult(
                error_code=FaceErrorCode.INVALID_PARAM, error_msg="用户或图像为空"
            )
        vec = self._vector_from_bytes(image)
        # template_id 只由 user_id 决定：同一用户重复录入会拿到同一个 ID（幂等）
        tid = "tpl_" + hashlib.sha256(user_id.encode()).hexdigest()[:16]
        self._templates[user_id] = (tid, vec, image)
        return TemplateResult(template_id=tid, model_version="mock-arcface-v1")

    def verify_with_template(
        self,
        user_id: str,
        media: bytes,
        threshold: float = 0.85,
    ) -> CompareResult:
        stored = self._templates.get(user_id)
        if not stored:
            return CompareResult(
                matched=False, threshold=threshold,
                error_code=FaceErrorCode.NOT_BOUND,
                error_msg="该用户未录入人脸模板",
            )
        _, base_vec, _ref = stored
        sim = _cosine(base_vec, self._vector_from_bytes(media))
        matched = sim >= threshold
        return CompareResult(
            matched=matched,
            similarity=round(sim, 4),
            threshold=threshold,
            error_code=FaceErrorCode.OK if matched else FaceErrorCode.NOT_MATCH,
            error_msg="" if matched else "未识别到本人",
        )

    def unbind_template(self, user_id: str) -> bool:
        return self._templates.pop(user_id, None) is not None