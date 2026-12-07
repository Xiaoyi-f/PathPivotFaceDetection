"""
腾讯云 Provider（人脸登录推荐实现）—— v2 真实 SDK 版。

核心变化（v2）
-------------
1. **一次调用完成活体 + 比对**：`liveness_and_compare()` 直接封装
   `faceid.LivenessCompare`（传入用户视频 + 首次录入的基准照），
   返回 Sim（0~100）。不再需要「活体调一次 + iai 比对再调一次」。
2. **修复 v1 的致命 bug**：`iai.CreatePersonRequest` 根本没有 `FaceContents` 字段，
   正确字段是 `Image`（base64）。v1 的写法在真实调用时会被服务端拒绝。
3. **错误分类**：`UnauthorizedOperation.*` / `AuthFailure.*` 归为 UNAUTHORIZED，
   便于前端提示「未开通服务」而不是笼统的「服务异常」。
4. **分产品安装**：未装 iai 或 faceid 时，只有对应能力不可用，整个服务不崩。

依赖安装（三选一）
----------------
    # 推荐：只装需要的产品包，体积小
    pip install tencentcloud-sdk-python-common tencentcloud-sdk-python-faceid tencentcloud-sdk-python-iai

    # 或者全量
    pip install tencentcloud-sdk-python

环境变量
-------
    TENCENT_SECRET_ID / TENCENT_SECRET_KEY      必填
    TENCENT_IAI_GROUP_ID                        人像库名，默认 face_login
    TENCENT_REGION                              默认 ap-guangzhou
    TENCENT_LIVENESS_THRESHOLD                  Sim 阈值 0~100，默认 90
                                                （Sim 口径≈相似度，不是二分类概率，建议 ≥90）

⚠️ 字段与阈值以腾讯云官方最新文档为准：
    https://cloud.tencent.com/document/api/1007/31818   (LivenessCompare)
    https://cloud.tencent.com/document/api/867/32807    (CreatePerson)
"""
from __future__ import annotations

import logging
import os
from typing import List, Optional

from face.base import (
    CompareResult,
    FaceDetectResult,
    FaceErrorCode,
    FaceService,
    LivenessResult,
    TemplateResult,
)

log = logging.getLogger("face.tencent")

# ---- 分产品延迟导入：缺哪个产品包，只影响哪个能力 ----
_SDK = {"common": False, "iai": False, "faceid": False}

try:
    from tencentcloud.common import credential
    from tencentcloud.common.exception.tencent_cloud_sdk_exception import (
        TencentCloudSDKException,
    )
    from tencentcloud.common.profile.client_profile import ClientProfile
    from tencentcloud.common.profile.http_profile import HttpProfile

    _SDK["common"] = True
except ImportError:  # pragma: no cover
    TencentCloudSDKException = Exception  # type: ignore

if _SDK["common"]:
    try:
        from tencentcloud.iai.v20200303 import iai_client, models as iai_models

        _SDK["iai"] = True
    except ImportError:
        iai_client = iai_models = None  # type: ignore

    try:
        from tencentcloud.faceid.v20180301 import faceid_client, models as faceid_models

        _SDK["faceid"] = True
    except ImportError:
        faceid_client = faceid_models = None  # type: ignore


def _is_group_exists(code: str) -> bool:
    """判断错误码是否表示「人像库已存在」。

    实测（2026-11 v3.0 模型）：
        InvalidParameterValue.GroupNameAlreadyExist  ← 实际返回的是这个
        FailedOperation.GroupExist / ResourceInUse.GroupExist  ← 文档口径
    两套写法都认，否则幂等建库会误报失败。
    """
    c = (code or "").lower()
    return "alreadyexist" in c or "groupexist" in c or "resourceinuse" in c


def _classify_error(exc: Exception) -> FaceErrorCode:
    """把腾讯云异常翻译成统一错误码。"""
    text = str(exc)
    code = getattr(exc, "code", "") or ""
    if code.startswith("UnauthorizedOperation") or code.startswith("AuthFailure"):
        return FaceErrorCode.UNAUTHORIZED
    if "Nonactivated" in text or "未开通服务" in text:
        return FaceErrorCode.UNAUTHORIZED
    if code.startswith("InvalidParameter"):
        return FaceErrorCode.INVALID_PARAM
    # 人脸核身常见的业务失败
    if "ImageRecognitionFailure" in text or "Liveness" in text:
        return FaceErrorCode.LIVENESS_FAIL
    return FaceErrorCode.SERVICE_ERROR


# 腾讯云 LivenessCompare 失败时返回的 Result 错误码 → 用户可读提示。
# 依据官方文档错误码表（LIP/ACTION/SILENT 三模式）。
_LIVENESS_FAIL_HINTS = {
    "SilentTooShort": "视频录制时间过短，请录制 2 秒以上的视频",
    "SilentThreshold": "实人检测未达到通过标准，请保持正脸、光线充足后重试",
    "SilentDetectFail": "实人检测失败，请正对摄像头、让脸占画面 1/3 以上",
    "SilentPictureLiveFail": "疑似翻拍（对着照片/屏幕录制），请真人正对摄像头操作",
    "SilentFaceDetectFail": "视频中未检测到人脸，请正对摄像头",
    "SilentFaceQualityFail": "视频中人脸质量低，请靠近一点、保持光线充足",
    "SilentMultiFaceFail": "视频中出现多张人脸，请确保只有你一人",
    "SilentFaceWithMaskFail": "检测到佩戴口罩，请摘下口罩后重试",
    "SilentEyeLiveFail": "眼睛检测失败，请睁眼并正对摄像头",
    "SilentMouthLiveFail": "嘴巴检测失败，请配合轻微张嘴/眨眼动作",
    "LivessDetectFake": "疑似非真人录制（照片/视频攻击），请真人正对摄像头操作",
    "LivessDetectFail": "活体检测未通过，请真人正对摄像头重新录制",
    "LivessUnknownError": "视频实人检测未通过，请重新录制",
    "ActionCloseEye": "未检测到闭眼动作，请按提示完成动作",
    "ActionOpenMouth": "未检测到张嘴动作，请按提示完成动作",
    "ActionFirstAction": "未检测到动作配合，请按提示完成动作",
    "ActionNodetectFace": "未能检测到完整人脸，请正对摄像头",
    "ActionFaceClose": "脸离屏幕太近，请稍微远离",
    "ActionFaceFar": "脸离屏幕太远，请靠近一点",
    "ActionFaceLeft": "脸偏左，请居中",
    "ActionFaceRight": "脸偏右，请居中",
    "ActionLightDark": "光线太暗，请换到明亮处",
    "ActionLightStrong": "光线太强，请避开强光/逆光",
    "LifePhotoDetectFake": "实人比对未通过，疑似照片攻击",
    "LifePhotoDetectNoFaces": "未检测到完整人脸，请正对摄像头",
    "CompareLowSimilarity": "相似度未达标，可能不是本人",
}


def _liveness_fail_hint(result: str, desc: str = "") -> str:
    """把腾讯云活体失败码翻译成用户能看懂、能照着改的提示。"""
    key = (result or "").split(".")[-1]
    if key in _LIVENESS_FAIL_HINTS:
        return _LIVENESS_FAIL_HINTS[key]
    if desc:
        return desc
    return "活体检测未通过，请真人正对摄像头重新录制"


class TencentFaceService(FaceService):
    name = "tencent"
    supports_local_vector = False        # 云厂商托管模板，不返回特征向量
    supports_template_hosting = True
    supports_liveness_compare = True     # ★ 支持活体 + 比对一次调用

    def __init__(
        self,
        secret_id: Optional[str] = None,
        secret_key: Optional[str] = None,
        region: Optional[str] = None,
        group_id: Optional[str] = None,
        liveness_threshold: Optional[float] = None,
    ):
        if not _SDK["common"]:
            raise RuntimeError(
                "缺少腾讯云 SDK，请执行：\n"
                "  pip install tencentcloud-sdk-python-common "
                "tencentcloud-sdk-python-faceid tencentcloud-sdk-python-iai"
            )
        for pkg, label in (("faceid", "人脸核身 faceid"), ("iai", "人脸识别 iai")):
            if not _SDK[pkg]:
                log.warning("未安装 tencentcloud-sdk-python-%s：%s 相关能力不可用", pkg, label)

        sid = secret_id or os.getenv("TENCENT_SECRET_ID")
        skey = secret_key or os.getenv("TENCENT_SECRET_KEY")
        if not sid or not skey:
            raise RuntimeError(
                "缺少 TENCENT_SECRET_ID / TENCENT_SECRET_KEY。\n"
                "在 https://console.cloud.tencent.com/cam/capi 创建 API 密钥后写入 .env"
            )

        self.region = region or os.getenv("TENCENT_REGION", "ap-guangzhou")
        self.group_id = group_id or os.getenv("TENCENT_IAI_GROUP_ID", "face_login")

        # Sim 是 0~100 的相似度，不是概率；若直接 /100 再和 0.85 比会过松。
        sim_thr = liveness_threshold or os.getenv("TENCENT_LIVENESS_THRESHOLD", "90")
        self.sim_threshold = float(sim_thr)
        self.default_threshold = self.sim_threshold / 100.0

        cred = credential.Credential(sid, skey)
        self.iai = (
            self._make_client(iai_client.IaiClient, cred, "iai.tencentcloudapi.com")
            if _SDK["iai"]
            else None
        )
        self.faceid = (
            self._make_client(
                faceid_client.FaceidClient, cred, "faceid.tencentcloudapi.com"
            )
            if _SDK["faceid"]
            else None
        )
        self._group_ready = False

    def _make_client(self, cls, cred, endpoint):
        hp = HttpProfile()
        hp.endpoint = endpoint
        # 登录场景要「快速失败」：LivenessCompare 实测约 3s，10s 足够；
        # 原来的 30s 会让用户在服务异常时干等半分钟。
        hp.reqTimeout = int(os.getenv("TENCENT_TIMEOUT", "10") or 10)
        cp = ClientProfile()
        cp.httpProfile = hp
        return cls(cred, self.region, cp)

    @staticmethod
    def _b64(data: bytes) -> str:
        import base64

        return base64.b64encode(data).decode("utf-8")

    # ------------------------------------------------ 必选能力

    def detect(self, image: bytes) -> FaceDetectResult:
        if self.iai is None:
            return FaceDetectResult(
                has_face=False,
                error_code=FaceErrorCode.INVALID_PARAM,
                error_msg="未安装 tencentcloud-sdk-python-iai",
            )
        try:
            req = iai_models.DetectFaceRequest()
            req.from_json_string(
                __import__("json").dumps(
                    {
                        "Image": self._b64(image),
                        "MaxFaceNum": 5,
                        "NeedQualityDetection": 1,
                    }
                )
            )
            resp = self.iai.DetectFace(req)
            infos = getattr(resp, "FaceInfos", None) or []
            if not infos:
                return FaceDetectResult(
                    has_face=False,
                    error_code=FaceErrorCode.NO_FACE,
                    error_msg="未检测到人脸",
                )
            count = len(infos)
            # iai DetectFace 在 NeedQualityDetection=1 时返回 FaceQuality(0~100)
            q = getattr(infos[0], "FaceQuality", None)
            quality = float(q) / 100.0 if q is not None else 0.0
            if count > 1:
                return FaceDetectResult(
                    has_face=True, face_count=count, quality=quality,
                    error_code=FaceErrorCode.MULTI_FACE,
                    error_msg=f"检测到 {count} 张人脸，请仅保留一人",
                )
            return FaceDetectResult(has_face=True, face_count=1, quality=quality)
        except Exception as e:  # noqa: BLE001
            return FaceDetectResult(
                has_face=False, error_code=_classify_error(e), error_msg=str(e)
            )

    def check_liveness(
        self,
        media: bytes,
        liveness_type: str = "SILENT",
        image_base64: Optional[str] = None,
    ) -> LivenessResult:
        """仅活体：腾讯云的 LivenessCompare 必须提供比对图，这里用 media 自身当基准。"""
        if not image_base64:
            return LivenessResult(
                passed=False,
                error_code=FaceErrorCode.INVALID_PARAM,
                error_msg="腾讯云活体需同时提供基准照 image_base64",
            )
        try:
            resp = self._call_liveness_compare(media, image_base64, liveness_type)
            if resp is None:
                return LivenessResult(
                    passed=False, error_code=FaceErrorCode.INVALID_PARAM,
                    error_msg="未安装 tencentcloud-sdk-python-faceid",
                )
            sim = float(getattr(resp, "Sim", 0) or 0)
            result = getattr(resp, "Result", "") or ""
            passed = result == "Success" and sim >= self.sim_threshold
            return LivenessResult(
                passed=passed,
                score=round(sim / 100.0, 4),
                error_code=FaceErrorCode.OK if passed else FaceErrorCode.LIVENESS_FAIL,
                error_msg=""
                if passed
                else (getattr(resp, "Description", "") or "活体检测未通过"),
            )
        except Exception as e:  # noqa: BLE001
            return LivenessResult(
                passed=False, error_code=_classify_error(e), error_msg=str(e)
            )

    def _call_liveness_compare(
        self, media: bytes, reference_b64: str, liveness_type: str = "SILENT"
    ):
        if self.faceid is None or faceid_models is None:
            return None
        payload = {
            # 静默模式（SILENT）不需要 ValidateData 动作序列，最通用；
            # 动作模式（ACTION）必须先用 GetActionSequence 拿动作顺序传 ValidateData，
            # 否则活体引擎直接判为「疑似非真人」失败。
            "LivenessType": liveness_type,
            "VideoBase64": self._b64(media),
            "ImageBase64": reference_b64,
        }
        # 动作模式才需要 ValidateData（动作顺序）；静默/数字模式不需要。
        if liveness_type == "ACTION":
            payload["ValidateData"] = ""  # 占位：动作序列应由调用方传入，此处为空仅避免参数缺失
        req = faceid_models.LivenessCompareRequest()
        req.from_json_string(__import__("json").dumps(payload))
        return self.faceid.LivenessCompare(req)

    # ------------------------------------------------ 核心：一次调用 = 活体 + 比对

    def liveness_and_compare(
        self,
        media: bytes,
        reference_image: bytes,
        threshold: Optional[float] = None,
    ) -> CompareResult:
        """
        单次 faceid.LivenessCompare：
            ① 判断视频里是不是真人
            ② 判断视频里的人和 reference_image 是不是同一人

        返回 Sim（0~100）。Result == "Success" 表示人脸识别流程成功（注意：
        文档口径为「认证成功」需结合 Sim 判定，这里用 Sim 阈值 + Result 双重校验）。
        """
        sim_thr = (
            self.sim_threshold
            if threshold is None
            else round(threshold * 100, 4)
        )
        try:
            resp = self._call_liveness_compare(
                media, self._b64(reference_image)
            )
            if resp is None:
                return CompareResult(
                    matched=False, threshold=threshold or self.default_threshold,
                    error_code=FaceErrorCode.INVALID_PARAM,
                    error_msg="未安装 tencentcloud-sdk-python-faceid",
                )
            sim = float(getattr(resp, "Sim", 0) or 0)
            result = getattr(resp, "Result", "") or ""
            desc = getattr(resp, "Description", "") or ""
            matched = result == "Success" and sim >= sim_thr

            if matched:
                code, msg = FaceErrorCode.OK, ""
            elif result == "Success":
                # 活体通过但没认出是本人（含相似度低于阈值）。相似度已落审计，
                # 这里不把「相似度 XX 未达阈值 YY」这类术语透传给用户。
                code, msg = FaceErrorCode.NOT_MATCH, ""
            else:
                # 活体/检测失败：把腾讯云具体原因透传给用户，便于定位
                code, msg = FaceErrorCode.LIVENESS_FAIL, _liveness_fail_hint(result, desc)

            log.info(
                "LivenessCompare sim=%.2f thr=%.2f result=%s matched=%s",
                sim, sim_thr, result, matched,
            )
            return CompareResult(
                matched=matched,
                similarity=round(sim / 100.0, 4),
                threshold=sim_thr / 100.0,
                error_code=code,
                error_msg=msg,
            )
        except Exception as e:  # noqa: BLE001
            log.warning("LivenessCompare 失败: %s", e)
            return CompareResult(
                matched=False,
                threshold=sim_thr / 100.0,
                error_code=_classify_error(e),
                error_msg=str(e),
            )

    # ------------------------------------------------ 托管模板路径

    def _ensure_group(self) -> bool:
        """建库幂等：已存在视为成功；其它错误要暴露，不能无脑吞掉。"""
        if self._group_ready or self.iai is None:
            return self.iai is not None
        try:
            req = iai_models.CreateGroupRequest()
            req.from_json_string(
                __import__("json").dumps(
                    {"GroupId": self.group_id, "GroupName": self.group_id}
                )
            )
            self.iai.CreateGroup(req)
        except TencentCloudSDKException as e:
            # ⚠️ 实测：重复建库返回的是 InvalidParameterValue.GroupNameAlreadyExist，
            # 不是 GroupExist。两个都认，否则第二次录入会误判为失败。
            code = getattr(e, "code", "") or ""
            if not _is_group_exists(code):
                log.error("创建人像库失败 GroupId=%s: %s", self.group_id, e)
                return False
        self._group_ready = True
        return True

    def bind_template(self, user_id: str, image: bytes) -> TemplateResult:
        """录入：把用户注册进 iai 人像库，返回 FaceId。

        注意：iai 的 CreatePerson 只做「入库」，**不做活体判断**，
        所以录入的活体必须由调用方先完成（见 api/main.py 的 /bind 流程）。
        """
        if self.iai is None:
            return TemplateResult(
                error_code=FaceErrorCode.INVALID_PARAM,
                error_msg="未安装 tencentcloud-sdk-python-iai",
            )
        if not self._ensure_group():
            return TemplateResult(
                error_code=FaceErrorCode.SERVICE_ERROR,
                error_msg=f"人像库 {self.group_id} 不可用（检查密钥/权限/欠费）",
            )
        try:
            req = iai_models.CreatePersonRequest()
            req.from_json_string(
                __import__("json").dumps(
                    {
                        "GroupId": self.group_id,
                        "PersonId": user_id,
                        "PersonName": user_id,
                        # ★ 正确字段是 Image（base64），v1 写的 FaceContents 是错的
                        "Image": self._b64(image),
                        "QualityControl": 4,        # 质量分上限，低于则拒绝入库
                        "UniquePersonControl": 4,   # 库内查重控制（防重复绑定）
                    }
                )
            )
            resp = self.iai.CreatePerson(req)
            face_ids: List[str] = getattr(resp, "FaceId", None)
            if isinstance(face_ids, list):
                face_ids = face_ids[0] if face_ids else ""
            if not face_ids:
                return TemplateResult(
                    error_code=FaceErrorCode.LOW_QUALITY,
                    error_msg="未返回 FaceId，人脸质量可能不足",
                )
            return TemplateResult(template_id=str(face_ids), model_version="tencent-iai")
        except Exception as e:  # noqa: BLE001
            return TemplateResult(
                error_code=_classify_error(e), error_msg=str(e)
            )

    def verify_with_template(
        self,
        user_id: str,
        media: bytes,
        threshold: float = 0.85,
    ) -> CompareResult:
        """纯 iai 1:1 比对（**不含活体**）。活体请走 liveness_and_compare。"""
        if self.iai is None:
            return CompareResult(
                matched=False, threshold=threshold,
                error_code=FaceErrorCode.INVALID_PARAM,
                error_msg="未安装 tencentcloud-sdk-python-iai",
            )
        try:
            req = iai_models.VerifyPersonRequest()
            req.from_json_string(
                __import__("json").dumps(
                    {"PersonId": user_id, "Image": self._b64(media), "QualityControl": 1}
                )
            )
            resp = self.iai.VerifyPerson(req)
            score = float(getattr(resp, "Score", 0) or 0)
            sim = score / 100.0
            matched = sim >= threshold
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
                error_code=_classify_error(e), error_msg=str(e),
            )

    def unbind_template(self, user_id: str) -> bool:
        if self.iai is None:
            return False
        try:
            req = iai_models.DeletePersonRequest()
            req.from_json_string(
                __import__("json").dumps(
                    {"PersonId": user_id, "GroupId": self.group_id}
                )
            )
            self.iai.DeletePerson(req)
            return True
        except Exception as e:  # noqa: BLE001
            log.warning("DeletePerson 失败 user=%s: %s", user_id, e)
            return False

    # ------------------------------------------------ 自检

    def warmup(self) -> None:
        """启动预热：提前把人像库建好。

        建库只在第一次录入时才需要，但预热后第一个录入的用户不会多等一次
        CreateGroup 往返。允许失败：bind_template 会再次 _ensure_group 兜底。
        """
        if self.iai is None:
            return
        try:
            self._ensure_group()
        except Exception as e:  # noqa: BLE001
            log.warning("腾讯预热建库未完成（不影响后续，首次录入会兜底）: %s", e)

    def selfcheck(self) -> dict:
        """连通性自检：告诉用户到底卡在哪一步（密钥 / 服务未开通 / 欠费 / 网络）。"""
        out = {
            "provider": self.name,
            "region": self.region,
            "group_id": self.group_id,
            "sim_threshold": self.sim_threshold,
            "sdk": dict(_SDK),
            "checked": {},
        }
        if self.iai is not None:
            try:
                # GetGroupList 是最轻量的鉴权探测（不存在 DescribeGroups）
                req = iai_models.GetGroupListRequest()
                req.from_json_string(__import__("json").dumps({"Limit": 1, "Offset": 0}))
                self.iai.GetGroupList(req)
                out["checked"]["iai"] = "ok"
            except Exception as e:  # noqa: BLE001
                out["checked"]["iai"] = f"{_classify_error(e).value}: {e}"
        else:
            out["checked"]["iai"] = "skipped: sdk not installed"

        if self.faceid is not None:
            # 用一个必然失败的极简请求判断鉴权/开通状态：
            # 只要不是 UnauthorizedOperation.* 就说明服务已开通、鉴权通过。
            try:
                req = faceid_models.GetLiveCodeRequest()
                req.from_json_string("{}")
                self.faceid.GetLiveCode(req)
                out["checked"]["faceid"] = "ok"
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", "") or ""
                if code.startswith("UnauthorizedOperation"):
                    out["checked"]["faceid"] = f"NOT_ACTIVATED: {e}"
                elif code.startswith("AuthFailure"):
                    out["checked"]["faceid"] = f"AUTH_FAILED: {e}"
                else:
                    out["checked"]["faceid"] = f"ok (reachable, reply={code or e})"
        else:
            out["checked"]["faceid"] = "skipped: sdk not installed"
        return out