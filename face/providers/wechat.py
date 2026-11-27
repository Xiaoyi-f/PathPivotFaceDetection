"""
微信 Provider（实名核身路线）。

重要认知：微信人脸核身本质是「实名核身」——与公安库比对姓名+身份证，
不是「自录模板 1:1 比对」。所以：
- 它适合「首次绑定需实名」的场景；
- 纯「人脸快捷登录」更推荐腾讯云 iai 的自录模板（见 tencent.py）。

流程（服务端只做两件事）：
1. 拿 access_token
2. 换 verify_token（getverifyticket），下发给小程序前端
3. 前端调 wx.startFacialRecognitionVerify({ name, idCardNumber, verifyToken })
4. 交易结果由微信回调 / 前端上报，服务端校验签名

前提：微信人脸核身需企业资质并单独申请开通，个人号不可用。

安装依赖：pip install requests
环境变量：WECHAT_APPID / WECHAT_SECRET

⚠️ 接口路径与字段名以微信官方最新文档为准，上线前务必对照核对。
"""
from __future__ import annotations

import os
import time
from typing import Optional

import requests

from face.base import (
    FaceDetectResult,
    FaceErrorCode,
    FaceService,
    LivenessResult,
)

TOKEN_URL = "https://api.weixin.qq.com/cgi-bin/token"
TICKET_URL = "https://api.weixin.qq.com/cityservice/face/identify/getverifyticket"


class WechatFaceService(FaceService):
    name = "wechat"
    supports_local_vector = False
    supports_template_hosting = False   # 实名核身，不是自录模板托管
    supports_liveness_compare = False   # 采集与活体全在端侧，服务端拿不到帧

    def __init__(self, appid: Optional[str] = None, secret: Optional[str] = None):
        self.appid = appid or os.getenv("WECHAT_APPID")
        self.secret = secret or os.getenv("WECHAT_SECRET")
        if not self.appid or not self.secret:
            raise RuntimeError("缺少 WECHAT_APPID / WECHAT_SECRET")
        self._token = ""
        self._token_expire_at = 0.0

    # ---------- 服务端核心：拿 access_token ----------

    def _get_access_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expire_at - 60:
            return self._token
        resp = requests.get(
            TOKEN_URL,
            params={
                "grant_type": "client_credential",
                "appid": self.appid,
                "secret": self.secret,
            },
            timeout=10,
        )
        data = resp.json()
        if "access_token" not in data:
            raise RuntimeError(f"获取 access_token 失败: {data}")
        self._token = data["access_token"]
        # 微信默认 7200s，提前 60s 过期
        self._token_expire_at = now + int(data.get("expires_in", 7200))
        return self._token

    # ---------- 服务端核心：换 verify_token 给前端调起 ----------

    def get_verify_ticket(self, name: str, id_card_number: str) -> dict:
        """
        返回 {"verify_token": "...", "expires_in": ...}
        前端拿到后调 wx.startFacialRecognitionVerify。
        """
        token = self._get_access_token()
        resp = requests.post(
            TICKET_URL,
            params={"access_token": token},
            json={"name": name, "id_card_number": id_card_number},
            timeout=10,
        )
        data = resp.json()
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"获取 verify_token 失败: {data}")
        return {
            "verify_token": data.get("verify_token", ""),
            "expires_in": data.get("expires_in", 0),
        }

    # ---------- 端侧完成的能力：服务端只声明不可用 ----------

    def detect(self, image: bytes) -> FaceDetectResult:
        return FaceDetectResult(
            has_face=False,
            error_code=FaceErrorCode.INVALID_PARAM,
            error_msg="微信路线下检测由端侧 wx.startFacialRecognitionVerify 完成",
        )

    def check_liveness(
        self,
        media: bytes,
        liveness_type: str = "ACTION",
        image_base64: Optional[str] = None,
    ) -> LivenessResult:
        return LivenessResult(
            passed=False,
            error_code=FaceErrorCode.INVALID_PARAM,
            error_msg="微信路线下活体由端侧完成，服务端不接收原始帧",
        )
