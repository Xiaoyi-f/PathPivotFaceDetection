"""
百度智能云 Provider —— 纯 REST 实现，零额外 SDK 依赖（只用 requests）。

为什么不用 baidu-aip
-------------------
官方 `baidu-aip` SDK 只是对下面这些 REST 接口的薄封装，反而把错误码藏起来了。
直接走 REST 的好处：错误码原样可见、超时可控、token 生命周期自己管、不引入额外依赖。

与腾讯 Provider 的语义差异（**这点必须理解，否则会把活体漏掉**）
----------------------------------------------------------
腾讯 `faceid.LivenessCompare` 是「活体 + 比对」**一次调用**完成（传视频 + 基准照）。
百度是**两次独立调用**：
    ① 活体：视频 `/face/v1/faceliveness/verify` 或图片 `/face/v4/faceverify`
    ② 比对：库内检索 `/face/v3/search`（带 user_id 限定）或两图比对 `/face/v3/match`

因此这里：
    supports_liveness_compare = False   ← 老实标记为 False，不假装一次搞定
并覆盖 `verify_capture()`：先活体、再比对。业务层调用方式不变。

两条比对路径怎么选
----------------
    search + user_id   →  业务侧只存 face_token，**不留人脸原图**（推荐，符合方案红线）
    match  两图        →  需要基准照 reference_image（等同腾讯那套，得留原图）

`verify_capture()` 已内置优先级：给了 user_id 就走库内检索，否则才用两图比对。

环境变量
-------
    BAIDU_API_KEY / BAIDU_SECRET_KEY        必填（百度智能云「人脸识别」应用的 AK/SK）
    BAIDU_GROUP_ID                          人脸库名，默认 face_login
    BAIDU_MATCH_THRESHOLD                   score 阈值 0~100，默认 90
    BAIDU_LIVENESS_THRESHOLD                活体分阈值 0~1，默认 0.5（有 thresholds 时以官方阈值优先）
    BAIDU_USE_PROXY                         设 1 时才走系统代理（默认直连）

⚠️ 字段与错误码以百度官方文档为准：
    https://ai.baidu.com/ai-doc/FACE/5k37c1ujz   (人脸库管理)
    https://ai.baidu.com/ai-doc/FACE/Fk1qy6a5h   (在线图片活体 V4)
    https://ai.baidu.com/ai-doc/FACE/4k3h1rmzu   (视频活体检测)
"""
from __future__ import annotations

import base64
import logging
import os
import threading
import time
from typing import Any, Dict, List, Optional

import requests

from face.base import (
    CompareResult,
    FaceDetectResult,
    FaceErrorCode,
    FaceService,
    LivenessResult,
    TemplateResult,
)

log = logging.getLogger("face.baidu")

_API_BASE = "https://aip.baidubce.com"
# 默认 10s：视频活体约 2~5s、检索约 1~2s，10s 足够；失败时用户最多等 10s，
# 而不是原来的 30s 才知道结果（登录场景「快速失败」比「慢慢等」体验好得多）。
_TIMEOUT = float(os.getenv("BAIDU_TIMEOUT", "10") or 10)

# ---- 错误码（保守集合：只列有把握的，其余靠 message 关键字兜底）----
_ERR_OK = 0
_ERR_TOKEN_INVALID = {110, 111}          # token 无效 / 过期 -> 刷新重试一次
_ERR_NO_FACE = {222202, 222303, 223106}
_ERR_MULTI_FACE = {222302}
_ERR_LOW_QUALITY = {222206, 222301}
_ERR_NOT_FOUND = {222207, 222209, 223110}
# 实测（2026-11）：重复建库返回 223101 "group is already exist"，
# 与文档里常见的 223114 不一致，所以码值只作参考，真正的判据是 message。
_ERR_EXISTS = {223101, 223111, 223113, 223114}
_ERR_NOT_ACTIVATED = {216015}            # module closed：服务未开通/欠费
_ERR_NO_PERMISSION = {6, 14, 15}         # 无权限 / IAM 认证失败
_ERR_QUOTA = {4, 17, 18, 19}             # QPS / 日配额 / 总量超限
_ERR_PARAM = {100, 216100, 216200, 216201, 216202, 216203, 222208, 282003, 282004}


def _classify(error_code: int, error_msg: str = "") -> FaceErrorCode:
    """百度 error_code -> 统一错误码。数字优先，关键字兜底。"""
    if error_code == _ERR_OK:
        return FaceErrorCode.OK
    if error_code in _ERR_TOKEN_INVALID:
        return FaceErrorCode.UNAUTHORIZED
    if error_code in _ERR_NOT_ACTIVATED or error_code in _ERR_NO_PERMISSION:
        return FaceErrorCode.UNAUTHORIZED
    if error_code in _ERR_QUOTA:
        return FaceErrorCode.SERVICE_ERROR
    if error_code in _ERR_NO_FACE:
        return FaceErrorCode.NO_FACE
    if error_code in _ERR_MULTI_FACE:
        return FaceErrorCode.MULTI_FACE
    if error_code in _ERR_LOW_QUALITY:
        return FaceErrorCode.LOW_QUALITY
    if error_code in _ERR_NOT_FOUND:
        return FaceErrorCode.NOT_BOUND
    if error_code in _ERR_PARAM:
        return FaceErrorCode.INVALID_PARAM

    m = (error_msg or "").lower()
    if "not has face" in m or "no face" in m:
        return FaceErrorCode.NO_FACE
    if "quality" in m:
        return FaceErrorCode.LOW_QUALITY
    if "not exist" in m or "not found" in m:
        return FaceErrorCode.NOT_BOUND
    if "permission" in m or "unauthorized" in m or "module closed" in m:
        return FaceErrorCode.UNAUTHORIZED
    return FaceErrorCode.SERVICE_ERROR


def _is_exists(error_code: int, error_msg: str = "") -> bool:
    """判断错误是否表示「已经存在」（幂等场景要当成功处理）。

    百度不同接口的码值不统一（建库 223101、用户 223105/223111 等），
    所以码值只是第一道判断，最终以 message 里的 "already exist" 为准。
    """
    if error_code in _ERR_EXISTS:
        return True
    m = (error_msg or "").lower()
    return "already exist" in m


def _is_not_found(error_code: int, error_msg: str = "") -> bool:
    if error_code in _ERR_NOT_FOUND:
        return True
    m = (error_msg or "").lower()
    return "not exist" in m or "not found" in m


def _is_video(data: bytes) -> bool:
    """按魔数判断是视频还是图片（ftyp / EBML / RIFF-AVI）。"""
    head = data[:32]
    if len(head) >= 12 and head[4:8] == b"ftyp":        # mp4 / mov
        return True
    if head[:4] == b"\x1a\x45\xdf\xa3":                 # webm / mkv
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":   # avi
        return True
    return False


class BaiduFaceService(FaceService):
    name = "baidu"
    supports_local_vector = False        # 百度不返回特征向量
    supports_template_hosting = True     # faceset/user/add -> face_token
    supports_liveness_compare = False    # ★ 活体与比对是两次独立接口

    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        group_id: Optional[str] = None,
        match_threshold: Optional[float] = None,
        liveness_threshold: Optional[float] = None,
    ):
        self.api_key = api_key or os.getenv("BAIDU_API_KEY", "").strip()
        self.secret_key = secret_key or os.getenv("BAIDU_SECRET_KEY", "").strip()
        if not self.api_key or not self.secret_key:
            raise RuntimeError(
                "缺少 BAIDU_API_KEY / BAIDU_SECRET_KEY。\n"
                "在 https://console.bce.baidu.com/ai/ 创建「人脸识别」应用后，"
                "把 API Key / Secret Key 写入 .env"
            )

        self.group_id = group_id or os.getenv("BAIDU_GROUP_ID", "face_login").strip()
        self.match_threshold = float(
            match_threshold or os.getenv("BAIDU_MATCH_THRESHOLD", "90")
        )
        # 百度 score 是 0~100，基类阈值是 0~1，这里做归一化
        self.default_threshold = self.match_threshold / 100.0
        self.liveness_threshold = float(
            liveness_threshold or os.getenv("BAIDU_LIVENESS_THRESHOLD", "0.5")
        )

        self._session = requests.Session()
        # 国内服务直连即可；走系统代理反而容易 502（本机曾踩过这个坑）
        if os.getenv("BAIDU_USE_PROXY", "").strip() != "1":
            self._session.trust_env = False

        self._token: str = ""
        self._token_expire_at: float = 0.0
        self._token_lock = threading.Lock()
        self._group_ready = False
        # requests.Session 不是线程安全的；api 层会把云调用丢进线程池并发执行，
        # 这里用一把锁把「所有发往百度的 HTTP 请求」串行化，避免并发踩同一个 Session。
        # 反正免费版 QPS=1，串行本就是上限，不会拖慢。
        self._call_lock = threading.Lock()

        # ---- QPS 节流 ----
        # 实测：免费额度 QPS = 1，间隔 0.5s 仍会被拦（error_code=18）。
        # 而百度「活体 + 比对」本来就是两次调用，不加节流在生产上必然限流。
        # 付费版可按实际 QPS 调整 BAIDU_QPS。
        self.qps = float(os.getenv("BAIDU_QPS", "1") or 1)
        self._min_interval = 1.1 / max(self.qps, 0.5)
        self._last_call_at = 0.0
        self._throttle_lock = threading.Lock()

    def _throttle(self) -> None:
        """保证调用间隔不小于 1/qps 秒，避免撞百度 QPS 上限。"""
        with self._throttle_lock:
            delta = time.time() - self._last_call_at
            if delta < self._min_interval:
                time.sleep(self._min_interval - delta)
            self._last_call_at = time.time()

    # ------------------------------------------------------------ 基础设施

    @staticmethod
    def _b64(data: bytes) -> str:
        return base64.b64encode(data).decode("utf-8")

    def _get_token(self, force: bool = False) -> str:
        """获取 access_token（默认 30 天有效），带线程安全缓存。"""
        with self._token_lock:
            now = time.time()
            if not force and self._token and now < self._token_expire_at:
                return self._token
            resp = self._session.post(
                f"{_API_BASE}/oauth/2.0/token",
                params={
                    "grant_type": "client_credentials",
                    "client_id": self.api_key,
                    "client_secret": self.secret_key,
                },
                timeout=_TIMEOUT,
            )
            data = resp.json()
            if "access_token" not in data:
                raise RuntimeError(
                    f"百度 access_token 获取失败: "
                    f"{data.get('error')} / {data.get('error_description')}"
                )
            self._token = data["access_token"]
            # 提前 5 分钟过期，避免边界上撞到 111
            ttl = int(data.get("expires_in", 2592000)) - 300
            self._token_expire_at = now + max(ttl, 60)
            log.info("百度 access_token 已刷新，有效期 %ss", ttl)
            return self._token

    def _post(
        self, path: str, payload: Dict[str, Any], retry_on_token: bool = True
    ) -> Dict[str, Any]:
        """统一 POST。token 失效（110/111）时自动刷新并重试一次。

        整段用 _call_lock 串行：requests.Session 非线程安全，而 api 层会把
        云调用丢进线程池并发执行，必须保证同一时刻只有一个线程碰这个 Session。
        """
        with self._call_lock:
            return self._post_locked(path, payload, retry_on_token)

    def _post_locked(
        self, path: str, payload: Dict[str, Any], retry_on_token: bool = True
    ) -> Dict[str, Any]:
        url = f"{_API_BASE}{path}"
        for attempt in range(2):
            token = self._get_token()
            self._throttle()
            resp = self._session.post(
                url, params={"access_token": token}, json=payload, timeout=_TIMEOUT
            )
            try:
                data = resp.json()
            except ValueError:
                raise RuntimeError(
                    f"百度接口返回非 JSON（HTTP {resp.status_code}）: {resp.text[:200]}"
                )
            # 部分老接口（如视频活体）用的是 err_no / err_msg，统一成一套字段
            if "error_code" not in data and "err_no" in data:
                data["error_code"] = data["err_no"]
            if "error_msg" not in data and "err_msg" in data:
                data["error_msg"] = data["err_msg"]
            code = int(data.get("error_code", -1))
            if (
                code in _ERR_TOKEN_INVALID
                and retry_on_token
                and attempt == 0
            ):
                log.warning("百度 token 失效(%s)，刷新后重试", code)
                self._get_token(force=True)
                continue
            data["_http_status"] = resp.status_code
            return data
        return data  # pragma: no cover

    @staticmethod
    def _result(data: Dict[str, Any]) -> Dict[str, Any]:
        return data.get("result") or {}

    # ------------------------------------------------------------ 必选能力

    def detect(self, image: bytes) -> FaceDetectResult:
        try:
            data = self._post(
                "/rest/2.0/face/v3/detect",
                {
                    "image": self._b64(image),
                    "image_type": "BASE64",
                    "face_field": "quality,angle,face_liveness,spoofing,blur,illumination,occlusion",
                    "max_face_num": 5,
                },
            )
            code = int(data.get("error_code", -1))
            if code != _ERR_OK:
                return FaceDetectResult(
                    has_face=False,
                    error_code=_classify(code, data.get("error_msg", "")),
                    error_msg=data.get("error_msg", ""),
                )
            res = self._result(data)
            faces = res.get("face_list") or []
            if not faces:
                return FaceDetectResult(
                    has_face=False,
                    error_code=FaceErrorCode.NO_FACE,
                    error_msg="未检测到人脸",
                )
            count = int(res.get("face_num", len(faces)))
            quality = self._quality_of(faces[0])
            silent = self._silent_liveness_of(faces[0])
            if count > 1:
                return FaceDetectResult(
                    has_face=True, face_count=count, quality=quality, liveness=silent,
                    error_code=FaceErrorCode.MULTI_FACE,
                    error_msg=f"检测到 {count} 张人脸，请仅保留一人",
                )
            return FaceDetectResult(
                has_face=True, face_count=1, quality=quality, liveness=silent
            )
        except Exception as e:  # noqa: BLE001
            return FaceDetectResult(
                has_face=False, error_code=FaceErrorCode.SERVICE_ERROR, error_msg=str(e)
            )

    @staticmethod
    def _silent_liveness_of(face: Dict[str, Any]) -> float:
        """静默活体（防伪）分，0~1；-1 表示接口没给。

        实测百度 v3 `/face/v3/detect` 返回的是 `not_spoofing`（真人概率）与
        `spoofing`（攻击概率），**不是** 文档里老写的 `face_liveness`。
        三者都兼容：优先 face_liveness，其次 not_spoofing，最后 1-spoofing。
        这是「零额外调用」的活体：顺带在质量检查那一次请求里就拿到了。
        """
        v = face.get("face_liveness")
        if v is not None:
            try:
                return round(float(v), 4)
            except (TypeError, ValueError):
                pass
        v = face.get("not_spoofing")
        if v is not None:
            try:
                return round(float(v), 4)
            except (TypeError, ValueError):
                pass
        v = face.get("spoofing")
        if v is not None:
            try:
                return round(1.0 - float(v), 4)
            except (TypeError, ValueError):
                pass
        return -1.0

    @staticmethod
    def _quality_of(face: Dict[str, Any]) -> float:
        """把百度的多维质量字段压成一个 0~1 的分数。

        百度不直接给「质量分」，而是给 blur / illumination / occlusion / completeness，
        这里按「完整度 × (1-最大遮挡) × 清晰度 × 亮度适宜度」聚合。
        """
        q = face.get("quality") or {}
        completeness = float(q.get("completeness", 1.0) or 1.0)

        occl = q.get("occlusion") or {}
        # 实测：戴细框眼镜的人 right_eye 遮挡会到 0.47，若按 1:1 惩罚，
        # 一张完全合格的证件照质量分只有 0.52。眼镜很常见，眼部/脸颊权重减半。
        occl_weight = {
            "left_eye": 0.4, "right_eye": 0.4,
            "left_cheek": 0.8, "right_cheek": 0.8,
        }
        max_occl = max(
            [float(v or 0) * occl_weight.get(k, 1.0) for k, v in occl.items()],
            default=0.0,
        )

        blur = float(q.get("blur", 0.0) or 0.0)          # 0~1，越大越模糊
        blur_factor = max(0.0, 1.0 - blur * 1.2)

        illum = float(q.get("illumination", 128) or 128)  # 平均亮度 0~255
        if illum < 30:
            illum_factor = 0.3
        elif illum < 60:
            illum_factor = 0.3 + (illum - 30) / 30 * 0.7
        elif illum <= 220:
            illum_factor = 1.0
        else:
            illum_factor = max(0.4, 1.0 - (illum - 220) / 35 * 0.6)

        score = completeness * (1.0 - max_occl) * blur_factor * illum_factor
        return round(max(0.0, min(1.0, score)), 4)

    def check_liveness(
        self,
        media: bytes,
        liveness_type: str = "ACTION",
        image_base64: Optional[str] = None,
    ) -> LivenessResult:
        """仅活体。

        - 视频（mp4/mov/webm）→ `/face/v1/faceliveness/verify`
          实测：**个人认证就能用**（500 次免费额度），返回业务错误而不是权限错误。
        - 图片               → `/face/v4/faceverify`
          实测：未做企业认证的应用返回 `code 6 No permission`，即图片活体需企业认证。

        结论：个人账号请走视频活体。`image_base64` 参数百度用不上（活体不与基准照比），
        保留仅为接口兼容。
        """
        try:
            # liveness_type="VIDEO" 时强制走视频接口：即使魔数嗅探失败
            # （比如前端上传的容器格式不认识），也不会误掉进「需企业认证」的图片活体。
            force_video = str(liveness_type or "").upper() == "VIDEO"
            is_video = force_video or _is_video(media)
            if is_video:
                data = self._post(
                    "/rest/2.0/face/v1/faceliveness/verify",
                    {"video_base64": self._b64(media)},
                )
            else:
                data = self._post(
                    "/rest/2.0/face/v4/faceverify",
                    {"image": self._b64(media), "image_type": "BASE64"},
                )

            code = int(data.get("error_code", -1))
            if code != _ERR_OK:
                msg = data.get("error_msg", "")
                # 原始码必须留痕：LOW_QUALITY 这类"看起来像活体失败"的，
                # 实际多半是 222202（视频里没人脸）/ 222203（质量差），要靠码值区分。
                log.warning("百度活体失败 code=%s msg=%s is_video=%s", code, msg, is_video)
                # 实测：图片活体 V4 对未做企业认证的应用返回 code 6（无权限），
                # 而视频活体个人认证即可用。这里把原因翻成能指导操作的提示。
                if not is_video and code == 6:
                    msg = ("图片活体接口无权限（需企业认证）。"
                           "请改用视频活体：录 2~3 秒真人 mp4（正脸 + 眨眼）再调用。")
                return LivenessResult(
                    passed=False,
                    error_code=_classify(code, data.get("error_msg", "")),
                    error_msg=msg,
                )

            res = self._result(data)
            score = float(res.get("score", res.get("face_liveness", 0)) or 0)
            # 官方给了 thresholds 就用官方阈值（frr_1e-3 是常用的宽松档）
            thresholds = res.get("thresholds") or {}
            thr = float(thresholds.get("frr_1e-3", self.liveness_threshold) or self.liveness_threshold)
            passed = score >= thr

            # ★ 视频活体会回传 best_image.pic（活体通过的最佳帧，base64 JPEG）。
            #   比对接口只吃图片，所以这一帧必须带出去——否则拿视频去 match/search 必失败。
            frame = b""
            if is_video:
                pic = (res.get("best_image") or {}).get("pic") or ""
                if pic:
                    try:
                        frame = base64.b64decode(pic)
                    except Exception:  # noqa: BLE001
                        log.warning("best_image.pic 解码失败，退化为使用原始 media")
            else:
                frame = media          # 图片活体：输入本身就是可用帧

            log.info("百度活体 score=%.4f thr=%.4f passed=%s frame=%dB",
                     score, thr, passed, len(frame))
            return LivenessResult(
                passed=passed,
                score=round(score, 4),
                error_code=FaceErrorCode.OK if passed else FaceErrorCode.LIVENESS_FAIL,
                error_msg="" if passed else "活体检测未通过（疑似照片/视频攻击）",
                best_frame=frame,
            )
        except Exception as e:  # noqa: BLE001
            return LivenessResult(
                passed=False, error_code=FaceErrorCode.SERVICE_ERROR, error_msg=str(e)
            )

    # ------------------------------------------------------------ 比对

    def _match_two_images(
        self, image_a: bytes, image_b: bytes, threshold: float
    ) -> CompareResult:
        """两图 1:1 比对（/face/v3/match），无需人脸库。"""
        try:
            data = self._post(
                "/rest/2.0/face/v3/match",
                [
                    {"image": self._b64(image_a), "image_type": "BASE64", "face_type": "LIVE"},
                    {"image": self._b64(image_b), "image_type": "BASE64", "face_type": "LIVE"},
                ],
            )
            code = int(data.get("error_code", -1))
            if code != _ERR_OK:
                return CompareResult(
                    matched=False, threshold=threshold,
                    error_code=_classify(code, data.get("error_msg", "")),
                    error_msg=data.get("error_msg", ""),
                )
            res = self._result(data)
            score = float(res.get("score", 0) or 0)
            sim = score / 100.0
            matched = sim >= threshold
            log.info("百度 match score=%.2f thr=%.2f matched=%s", score, threshold * 100, matched)
            return CompareResult(
                matched=matched,
                similarity=round(sim, 4),
                threshold=threshold,
                error_code=FaceErrorCode.OK if matched else FaceErrorCode.NOT_MATCH,
                error_msg="" if matched else "未识别到本人",
            )
        except Exception as e:  # noqa: BLE001
            return CompareResult(
                matched=False, threshold=threshold,
                error_code=FaceErrorCode.SERVICE_ERROR, error_msg=str(e),
            )

    def liveness_and_compare(
        self,
        media: bytes,
        reference_image: bytes,
        threshold: Optional[float] = None,
    ) -> CompareResult:
        """百度不支持单次调用，这里老实做两次：先活体，再两图比对。

        注意：走这条路就**必须持有基准照**。想做到「零原图」请用
        `verify_with_template()`（库内 search），或用 `verify_capture(user_id=...)`。
        """
        thr = self.default_threshold if threshold is None else threshold
        live = self.check_liveness(media)
        if not live.passed:
            return CompareResult(
                matched=False, threshold=thr,
                error_code=live.error_code
                if live.error_code is not FaceErrorCode.OK
                else FaceErrorCode.LIVENESS_FAIL,
                error_msg=live.error_msg or "活体检测未通过",
            )
        # 比对只吃图片：必须用活体回传的最佳帧，不能把视频直接丢给 /face/v3/match
        frame = live.best_frame or media
        if _is_video(frame):
            return CompareResult(
                matched=False, threshold=thr,
                error_code=FaceErrorCode.SERVICE_ERROR,
                error_msg="活体已通过，但接口未回传可用帧，无法比对，请重试",
            )
        return self._match_two_images(frame, reference_image, thr)

    # ------------------------------------------------------------ 托管模板路径

    def _ensure_group(self) -> bool:
        """建库幂等：已存在视为成功；其它错误暴露出来。"""
        if self._group_ready:
            return True
        try:
            data = self._post(
                "/rest/2.0/face/v3/faceset/group/add", {"group_id": self.group_id}
            )
            code = int(data.get("error_code", -1))
            if code != _ERR_OK and not _is_exists(code, data.get("error_msg", "")):
                log.error(
                    "创建百度人脸库失败 group=%s: %s %s",
                    self.group_id, code, data.get("error_msg", ""),
                )
                return False
        except Exception as e:  # noqa: BLE001
            log.error("创建百度人脸库异常 group=%s: %s", self.group_id, e)
            return False
        self._group_ready = True
        return True

    def bind_template(self, user_id: str, image: bytes) -> TemplateResult:
        """录入：注册到百度人脸库，返回 face_token（即方案里的 face_id）。

        注意：`faceset/user/add` 只做入库，**不做活体判断**，
        录入的活体必须由调用方先完成（见 api/main.py 的 /bind 流程）。
        """
        if not self._ensure_group():
            return TemplateResult(
                error_code=FaceErrorCode.SERVICE_ERROR,
                error_msg=f"人脸库 {self.group_id} 不可用（检查密钥/权限/是否已开通）",
            )
        base_payload = {
            "image": self._b64(image),
            "image_type": "BASE64",
            "group_id": self.group_id,
            "user_id": user_id,
            "user_info": "",
            "quality_control": "NORMAL",
            "liveness_control": "NONE",   # 活体已在业务侧单独完成
        }
        try:
            data = self._post("/rest/2.0/face/v3/faceset/user/add", base_payload)
            code = int(data.get("error_code", -1))

            # 同 user_id 重复录入：改成 update，保证幂等
            if _is_exists(code, data.get("error_msg", "")):
                log.info("user_id=%s 已存在，改用 update 覆盖", user_id)
                data = self._post(
                    "/rest/2.0/face/v3/faceset/user/update", base_payload
                )
                code = int(data.get("error_code", -1))

            if code != _ERR_OK:
                return TemplateResult(
                    error_code=_classify(code, data.get("error_msg", "")),
                    error_msg=data.get("error_msg", ""),
                )
            res = self._result(data)
            face_token = str(res.get("face_token", "") or "")
            if not face_token:
                return TemplateResult(
                    error_code=FaceErrorCode.LOW_QUALITY,
                    error_msg="未返回 face_token，人脸质量可能不足",
                )
            return TemplateResult(template_id=face_token, model_version="baidu-face-v3")
        except Exception as e:  # noqa: BLE001
            return TemplateResult(
                error_code=FaceErrorCode.SERVICE_ERROR, error_msg=str(e)
            )

    def verify_with_template(
        self,
        user_id: str,
        media: bytes,
        threshold: float = 0.85,
    ) -> CompareResult:
        """库内 1:1（`/face/v3/search` + user_id 限定）——**不含活体，且不需要原图**。

        这是百度相比腾讯的关键优势：不传基准照也能比对，
        业务侧只存 face_token，天然满足「不存原始人脸照片」的红线。
        """
        thr = self.match_threshold / 100.0 if threshold == 0.85 else threshold
        payload = {
            "image": self._b64(media),
            "image_type": "BASE64",
            "group_id_list": self.group_id,
            "user_id": user_id,        # ★ 限定只跟这个用户比，天然 1:1
            "max_user_num": 1,
            "quality_control": "NORMAL",
            "liveness_control": "NONE",
        }
        try:
            data: Dict[str, Any] = {}
            for attempt in range(2):
                data = self._post("/rest/2.0/face/v3/search", payload)
                code = int(data.get("error_code", -1))
                if code == _ERR_OK:
                    break
                # 实测：新建人脸库后立刻 search 会误报 222207（写入索引有秒级延迟）。
                # 只有首次检索才重试一次，真未录入的用户不会被反复消耗调用次数。
                if attempt == 0 and _is_not_found(code, data.get("error_msg", "")):
                    log.info("search 未命中（可能是写入延迟），1s 后重试一次")
                    time.sleep(1.0)
                    continue
                return CompareResult(
                    matched=False, threshold=thr,
                    error_code=_classify(code, data.get("error_msg", "")),
                    error_msg=data.get("error_msg", ""),
                )
            res = self._result(data)
            users = res.get("user_list") or []
            if not users:
                return CompareResult(
                    matched=False, threshold=thr,
                    error_code=FaceErrorCode.NOT_BOUND,
                    error_msg="该用户未录入人脸模板",
                )
            score = float(users[0].get("score", 0) or 0)
            sim = score / 100.0
            matched = sim >= thr
            log.info(
                "百度 search score=%.2f thr=%.2f matched=%s", score, thr * 100, matched
            )
            return CompareResult(
                matched=matched,
                similarity=round(sim, 4),
                threshold=thr,
                error_code=FaceErrorCode.OK if matched else FaceErrorCode.NOT_MATCH,
                error_msg="" if matched else "未识别到本人",
            )
        except Exception as e:  # noqa: BLE001
            return CompareResult(
                matched=False, threshold=thr,
                error_code=FaceErrorCode.SERVICE_ERROR, error_msg=str(e),
            )

    def unbind_template(self, user_id: str) -> bool:
        """解绑：删除该用户在人脸库里的记录（幂等，不存在也算成功）。"""
        try:
            data = self._post(
                "/rest/2.0/face/v3/faceset/user/delete",
                {"user_id": user_id, "group_id": self.group_id},
            )
            code = int(data.get("error_code", -1))
            if code == _ERR_OK or _is_not_found(code, data.get("error_msg", "")):
                return True
            log.warning(
                "百度删除用户失败 user=%s: %s %s",
                user_id, code, data.get("error_msg", ""),
            )
            return False
        except Exception as e:  # noqa: BLE001
            log.warning("百度删除用户异常 user=%s: %s", user_id, e)
            return False

    # ------------------------------------------------------------ 编排（覆盖基类）

    def verify_capture(
        self,
        media: bytes,
        template: Optional[List[float]] = None,
        user_id: Optional[str] = None,
        threshold: Optional[float] = None,
        reference_image: Optional[bytes] = None,
    ) -> dict:
        """登录编排：先活体，再比对。返回结构与基类完全一致。

        与基类的区别：基类要求「活体+比对一次调用」并提供 reference_image；
        百度不需要基准照即可走库内比对，所以这里优先用 user_id。
        """
        thr = self.default_threshold if threshold is None else threshold

        if user_id is None and reference_image is None:
            return {
                "ok": False, "stage": "dispatch", "path": None, "matched": False,
                "error_code": FaceErrorCode.INVALID_PARAM.value,
                "message": "需要 user_id（库内比对）或 reference_image（两图比对）",
            }

        # ① 活体
        live = self.check_liveness(media)
        if not live.passed:
            return {
                "ok": False, "stage": "liveness", "path": "two_step",
                "matched": False,
                "error_code": (live.error_code if live.error_code is not FaceErrorCode.OK
                               else FaceErrorCode.LIVENESS_FAIL).value,
                "message": live.error_msg or "活体检测未通过",
            }

        # ② 比对：优先库内检索（零原图）
        #    注意：media 可能是视频，比对接口只吃图片 → 统一换成活体回传的最佳帧
        frame = live.best_frame or media
        if _is_video(frame):
            return {
                "ok": False, "stage": "compare", "path": "two_step",
                "matched": False,
                "error_code": FaceErrorCode.SERVICE_ERROR.value,
                "message": "活体已通过，但接口未回传可用帧，无法比对，请重试",
            }
        if user_id is not None:
            cmp = self.verify_with_template(user_id, frame, thr)
            path = "template_hosting_search"
        else:
            cmp = self._match_two_images(frame, reference_image or b"", thr)
            path = "match_two_images"

        return {
            "ok": cmp.matched,
            "stage": "compare",
            "path": path,
            "matched": cmp.matched,
            "similarity": cmp.similarity,
            "error_code": cmp.error_code.value,
            "message": cmp.error_msg or ("" if cmp.matched else "未识别到本人"),
        }

    # ------------------------------------------------------------ 自检

    def warmup(self) -> None:
        """启动预热：提前拿 access_token 并建库。

        这样第一个来登录的人不会额外多等一次 token 往返 + 建库调用。
        允许失败：真实调用时 _get_token / _ensure_group 会各自兜底重试。
        """
        try:
            self._get_token()
            self._ensure_group()
        except Exception as e:  # noqa: BLE001
            log.warning("百度预热未完成（不影响后续，首次调用会兜底）: %s", e)

    def selfcheck(self) -> dict:
        """连通性自检：token 能否获取、库列表能否读到（不消耗人脸调用次数）。"""
        out: Dict[str, Any] = {
            "provider": self.name,
            "group_id": self.group_id,
            "match_threshold": self.match_threshold,
            "liveness_threshold": self.liveness_threshold,
            "checked": {},
        }
        try:
            self._get_token(force=True)
            out["checked"]["token"] = "ok"
        except Exception as e:  # noqa: BLE001
            out["checked"]["token"] = f"FAILED: {e}"
            return out

        try:
            data = self._post(
                "/rest/2.0/face/v3/faceset/group/getlist",
                {"start": 0, "length": 100},
            )
            code = int(data.get("error_code", -1))
            if code == _ERR_OK:
                groups = (self._result(data).get("group_id_list")) or []
                out["checked"]["faceset"] = f"ok, {len(groups)} 个库"
                out["groups"] = groups
            else:
                out["checked"]["faceset"] = (
                    f"{_classify(code, data.get('error_msg','')).value}: "
                    f"{data.get('error_msg','')}"
                )
        except Exception as e:  # noqa: BLE001
            out["checked"]["faceset"] = f"EXCEPTION: {e}"
        return out
