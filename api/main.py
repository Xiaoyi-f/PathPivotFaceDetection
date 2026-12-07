"""
FastAPI 后端：人脸登录完整闭环（v2）。

相比 v1 的关键变化
----------------
1. **活体 + 比对只调一次**：登录走 `FaceService.verify_capture()`，
   内部调用 provider 的 `liveness_and_compare()`，腾讯云侧只发一次
   `faceid.LivenessCompare`（v1 是 faceid 一次 + iai 一次）。
2. **录入流程是真的**：拍照 -> iai.DetectFace 质量检查 -> LivenessCompare
   活体+比对（同一个人连续两次）-> iai.CreatePerson 入库。
3. **状态持久化**：用户 / 模板 / 会话 / 审计都在 SQLite，重启不丢。
4. **可观测**：/health 显示 provider 能力与合成次数；/api/v1/debug/selfcheck
   一键判断「密钥 / 服务开通 / 网络」卡在哪一步。

运行：
    python -m uvicorn api.main:app --reload --port 8000
    或直接双击/运行 start.bat
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from face.base import FaceErrorCode, FaceService  # noqa: E402
from face.env import load_env  # noqa: E402
from face.factory import available_providers, create_face_service  # noqa: E402
from face.store import Store  # noqa: E402

# 启动时自动加载项目根目录的 .env。之前依赖 start.bat 用 cmd 的 for/f 读 .env，
# 但 .env 是 LF 换行（Unix 格式），cmd 的 for/f 按 CRLF 分行会把整个文件当成一行、
# 首字符 '#' 被当注释整行跳过，导致所有环境变量都没加载、FACE_PROVIDER 落空降级成 mock。
# 这里用 Python 自己读（splitlines 正确处理 LF + UTF-8），彻底消除这个坑。
# 显式传参（如命令行 FACE_PROVIDER=mock）仍然优先：load_env 默认不覆盖已存在的变量。
load_env()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("api")

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))
DB_PATH = DATA_DIR / "face.db"


def _frontend_path() -> Path:
    """定位前端页面。

    优先仓库内的 web/index.html（克隆下来就能跑）；
    其次兼容历史布局：HTML 放在仓库同级目录（早期 demo 的开发方式）。
    """
    env = os.getenv("FRONTEND_HTML", "").strip()
    if env:
        return Path(env)
    for candidate in (
        ROOT / "web" / "index.html",
        ROOT.parent / "人脸登录-完整流程.html",
    ):
        if candidate.exists():
            return candidate
    return ROOT / "web" / "index.html"


FRONTEND = _frontend_path()

# 上限：腾讯云 LivenessCompare 要求视频 base64 后 <= 5MB，照片 <= 3MB
MAX_MEDIA_BYTES = int(os.getenv("MAX_MEDIA_BYTES", 3_500_000))
MAX_IMAGE_BYTES = int(os.getenv("MAX_IMAGE_BYTES", 2_000_000))

app = FastAPI(title="Face Login Demo v2", version="2.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def _validation_handler(_request: Request, exc: RequestValidationError):
    """把 FastAPI 的 422 翻译成人能看懂的提示，并统一带 error_code。"""
    missing = []
    for err in exc.errors():
        loc = [str(x) for x in err.get("loc", []) if x != "body"]
        missing.append(".".join(loc) or "参数")
    msg = "缺少或错填字段：" + "、".join(missing)
    return JSONResponse(
        status_code=422,
        content={
            "ok": False,
            "stage": "validate",
            "error_code": FaceErrorCode.INVALID_PARAM.value,
            "message": msg,
            "detail": msg,
        },
    )

store = Store(DB_PATH)


def _build_service() -> FaceService:
    provider = os.getenv("FACE_PROVIDER", "mock")
    try:
        svc = create_face_service(provider)
        log.info("Provider=%s 能力: local_vector=%s template_hosting=%s merged=%s",
                 svc.name, svc.supports_local_vector,
                 svc.supports_template_hosting, svc.supports_liveness_compare)
        return svc
    except Exception as e:  # noqa: BLE001
        log.error("初始化 provider 失败: %s", e)
        log.error("已降级为 mock —— 仅用于本机调试，PRODUCTION=1 时不会这样。")
        if os.getenv("PRODUCTION", "").lower() in ("1", "true", "prod"):
            raise
        return create_face_service("mock")


_svc = _build_service()
_STATS = {"bind": 0, "login": 0, "cloud_calls": 0}


@app.on_event("startup")
async def _warmup_provider() -> None:
    """启动预热：提前拿 token / 建库，让第一个登录的人少等一次往返。

    失败不影响启动（每个 provider 首次真实调用时都会兜底重试），
    这里只是把「可预热的准备」提前到后台线程里做掉。
    """
    if hasattr(_svc, "warmup"):
        try:
            await run_in_threadpool(_svc.warmup)
        except Exception as e:  # noqa: BLE001
            log.warning("provider 预热失败（不影响启动，首次调用会兜底）: %s", e)


# ---------------------------------------------------------------- 工具


def _hash_pwd(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 120_000).hex()


async def _new_user(username: str, password: str) -> str:
    user_id = "u_" + secrets.token_hex(6)
    salt = secrets.token_hex(16)
    # PBKDF2 12 万次迭代是 CPU 密集，丢线程池，避免在事件循环里干算拖慢其它请求
    digest = await run_in_threadpool(_hash_pwd, password, salt)
    store.create_user(user_id, username, f"{salt}${digest}")
    return user_id


async def _verify_pwd(username: str, password: str) -> Optional[str]:
    row = store.get_user_by_username(username)
    if not row:
        return None
    salt, _, digest = row["password_hash"].partition("$")
    if await run_in_threadpool(_hash_pwd, password, salt) != digest:
        return None
    return row["user_id"]


def _issue_token(user_id: str) -> str:
    token = secrets.token_urlsafe(32)
    store.create_session(token, user_id, ttl=int(os.getenv("SESSION_TTL", 7200)))
    return token


async def _read_upload(f: UploadFile, limit: int) -> bytes:
    data = await f.read()
    if not data:
        raise HTTPException(400, "文件为空")
    if len(data) > limit:
        raise HTTPException(413, f"文件过大：{len(data)} > {limit} 字节")
    return data


def _touch_cloud() -> None:
    """记账：真正发往厂商侧的调用次数。"""
    if _svc.name != "mock":
        _STATS["cloud_calls"] += 1


def _profile(user_id: str) -> dict:
    tpl = store.get_template(user_id)
    u = store.get_user(user_id)
    last = store.last_auth(user_id)
    return {
        "user_id": user_id,
        "username": u.username if u else "",
        "display_name": u.display_name if u else "",
        "face_bound": tpl is not None,
        "template_id": (tpl.template_id[:8] + "…") if tpl else "",
        "model_version": tpl.model_version if tpl else "",
        "bound_at": tpl.bound_at if tpl else None,
        # 应用主页用：上次用什么方式登录的（face / password）
        "last_login": (
            {
                "method": "face" if last["action"] == "login" else "password",
                "provider": last["provider"] or "",
                "at": last["ts"],
            }
            if last
            else None
        ),
    }


ERR_TEXT = {
    FaceErrorCode.NO_FACE: "没有拍到人脸，请正对屏幕、让脸占画面三分之一以上",
    FaceErrorCode.MULTI_FACE: "画面里不止一个人，请确保只有你一人",
    FaceErrorCode.LOW_QUALITY: "画面不够清晰（光线偏暗 / 离得太远 / 有抖动），请换到亮处、靠近一点、保持 3 秒不动",
    FaceErrorCode.LIVENESS_FAIL: "没有确认到是真人操作，请正对屏幕重新试一次",
    FaceErrorCode.NOT_MATCH: "和录入的人脸不一致，请确认是本人",
    FaceErrorCode.NOT_BOUND: "这个账号还没有开启人脸登录",
    FaceErrorCode.UNAUTHORIZED: "人脸服务暂时不可用，请稍后再试",
    FaceErrorCode.SERVICE_ERROR: "服务暂时繁忙，请稍后重试",
    FaceErrorCode.INVALID_PARAM: "提交的信息有误，请重试",
}


def _friendly(code: str, fallback: str = "") -> str:
    """统一文案 + 厂商原文。

    厂商原文往往更具体（例如「图片活体需企业认证」），之前被统一文案直接盖掉，
    排查时只剩一句「云服务异常」。这里把两者拼起来，前端展示不用再猜。
    """
    try:
        base = ERR_TEXT.get(FaceErrorCode(code), "") or fallback or "处理失败"
    except ValueError:
        base = fallback or "处理失败"
    extra = (fallback or "").strip()
    if extra and extra != base and len(extra) >= 6 and not base.startswith(extra):
        return f"{base}；原因：{extra}"
    return base


# ---------------------------------------------------------------- 基础接口


@app.get("/health")
async def health():
    return {
        "ok": True,
        "provider": _svc.name,
        "provider_display": {
            "mock": "本地 Mock（假数据）",
            "tencent": "腾讯云",
            "baidu": "百度智能云",
            "wechat": "微信实名核身",
        }.get(_svc.name, _svc.name),
        "supports_local_vector": _svc.supports_local_vector,
        "supports_template_hosting": _svc.supports_template_hosting,
        "supports_liveness_compare": _svc.supports_liveness_compare,
        "merged_call": _svc.supports_liveness_compare,
        "available_providers": available_providers(),
        "stats": _STATS,
        "time": time.time(),
    }


@app.get("/api/v1/debug/selfcheck")
async def selfcheck():
    """判断卡在「密钥 / 服务未开通 / 网络」哪一环。"""
    if hasattr(_svc, "selfcheck"):
        return {"ok": True, "result": _svc.selfcheck()}  # type: ignore[attr-defined]
    return {
        "ok": True,
        "result": {
            "provider": _svc.name,
            "note": f"{_svc.name} 是本地实现，不涉及云端连通性",
        },
    }


@app.get("/")
@app.get("/index.html")
async def index():
    if FRONTEND.exists():
        return FileResponse(FRONTEND, headers={"Cache-Control": "no-store"})
    return JSONResponse({"detail": f"未找到前端文件 {FRONTEND}"}, status_code=404)


# ---------------------------------------------------------------- 账号


@app.post("/api/v1/auth/register")
async def register(username: str = Form(...), password: str = Form(...)):
    if len(password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    if store.get_user_by_username(username):
        raise HTTPException(409, "用户名已被占用")
    user_id = await _new_user(username, password)
    return {"ok": True, "token": _issue_token(user_id), "profile": _profile(user_id)}


@app.post("/api/v1/auth/login")
async def password_login(username: str = Form(...), password: str = Form(...)):
    user_id = await _verify_pwd(username, password)
    if not user_id:
        raise HTTPException(401, "账号或密码错误")
    # 密码登录也进审计：应用主页要显示「上次登录方式」，没有这条就只剩刷脸记录
    store.audit("password_login", user_id, provider="", matched=True, error_code="OK")
    return {"ok": True, "token": _issue_token(user_id), "profile": _profile(user_id)}


@app.get("/api/v1/auth/profile")
async def profile(token: str):
    user = store.session_user(token)
    if not user:
        raise HTTPException(401, "登录已失效")
    return {"ok": True, "profile": _profile(user.user_id)}


@app.post("/api/v1/auth/logout")
async def logout(token: str = Form("")):
    store.drop_session((token or "").strip())
    return {"ok": True}


# ---------------------------------------------------------------- 人脸录入（绑定）


@app.post("/api/v1/face/bind")
async def bind(
    token: str = Form(""),
    image: UploadFile = File(..., description="正脸照"),
    video: UploadFile = File(..., description="活体视频（用于证明是真人）"),
):
    """
    录入三步（只有第 3 步是真正付费的大头）：
        ① detect        质量检查（人脸数、质量分）
        ② verify_capture 活体 + 一致性比对（新视频 vs 这张照片，必须同一人）
        ③ bind_template 写入厂商人像库，拿到 face_id
    """
    t0 = time.time()
    # token 用默认值而不是必填：缺 token 是"会话没了"，不是"参数填错"。
    # 之前必填会让前端拿到 422 + 「缺少字段 token」，误导成接口用错。
    user = store.session_user((token or "").strip())
    if not user:
        raise HTTPException(401, "登录已失效，请重新用密码登录")

    img = await _read_upload(image, MAX_IMAGE_BYTES)
    vid = await _read_upload(video, MAX_MEDIA_BYTES)

    # ① 质量检查（阻塞云调用 → 线程池，避免卡死事件循环）
    det = await run_in_threadpool(_svc.detect, img)
    if not det.error_code.is_ok or not det.has_face:
        store.audit("bind", user.user_id, _svc.name, error_code=det.error_code.value,
                    latency_ms=int((time.time() - t0) * 1000), detail="detect 未通过")
        return {
            "ok": False, "stage": "detect", "error_code": det.error_code.value,
            "message": det.error_msg or _friendly(det.error_code.value),
        }

    # ①-b 静默活体（防伪）：detect 那一次请求顺带返回，零额外费用。
    #      作用是拦住「拿一张别人照片当录入照」——此时 L2 视频活体还没走，
    #      先把明显是翻拍/屏幕的图挡在门外。
    silent_thr = float(getattr(_svc, "liveness_threshold", 0.5) or 0.5)
    if det.liveness >= 0 and det.liveness < silent_thr:
        store.audit("bind", user.user_id, _svc.name, matched=False,
                    error_code=FaceErrorCode.LIVENESS_FAIL.value,
                    latency_ms=int((time.time() - t0) * 1000),
                    detail=f"静默活体未通过 liveness={det.liveness}")
        return {
            "ok": False, "stage": "liveness_silent",
            "error_code": FaceErrorCode.LIVENESS_FAIL.value,
            "message": "图片疑似翻拍或屏幕照片，请用摄像头现场拍摄",
        }

    # ② 活体 + 一致性：这一张照片和这段视频必须是同一个人
    live = await run_in_threadpool(_svc.liveness_and_compare, vid, img)
    _touch_cloud()
    if not live.matched:
        store.audit("bind", user.user_id, _svc.name, matched=False,
                    error_code=live.error_code.value, similarity=live.similarity,
                    latency_ms=int((time.time() - t0) * 1000), detail="活体/一致性 未通过")
        # 录入阶段的「一致性」是「视频里的人 vs 照片里的人」同人校验，
        # 不是「和已录入的人脸比对」。复用登录的 NOT_MATCH 文案会产生
        # 「还没录入哪来的不一致」的歧义，这里单独给文案。
        if live.error_code is FaceErrorCode.NOT_MATCH:
            msg = "视频中的人和照片不是同一个人，请确认为本人照片并重新录制"
        else:
            msg = _friendly(live.error_code.value, live.error_msg)
        return {
            "ok": False, "stage": "liveness", "error_code": live.error_code.value,
            "message": msg,
        }

    # ③ 入库
    tpl = await run_in_threadpool(_svc.bind_template, user.user_id, img)
    if not tpl.error_code.is_ok:
        store.audit("bind", user.user_id, _svc.name, matched=False,
                    error_code=tpl.error_code.value,
                    latency_ms=int((time.time() - t0) * 1000), detail="bind_template 失败")
        return {
            "ok": False, "stage": "bind", "error_code": tpl.error_code.value,
            "message": _friendly(tpl.error_code.value, tpl.error_msg),
        }

    store.upsert_template(
        user.user_id, tpl.template_id, tpl.model_version, _svc.name, img
    )
    _STATS["bind"] += 1
    latency = int((time.time() - t0) * 1000)
    store.audit("bind", user.user_id, _svc.name, path="template_hosting", matched=True,
                error_code="OK", similarity=live.similarity, latency_ms=latency)

    return {
        "ok": True,
        "template_id": tpl.template_id[:8] + "…",
        "model_version": tpl.model_version,
        "latency_ms": latency,
        "profile": _profile(user.user_id),
    }


@app.post("/api/v1/face/unbind")
async def unbind(token: str = Form("")):
    user = store.session_user((token or "").strip())
    if not user:
        raise HTTPException(401, "登录已失效，请重新用密码登录")
    ok_remote = True
    if store.get_template(user.user_id):
        try:
            ok_remote = await run_in_threadpool(_svc.unbind_template, user.user_id)
            _touch_cloud()
        except NotImplementedError:
            ok_remote = True
    store.delete_template(user.user_id)
    store.audit("unbind", user.user_id, _svc.name, matched=True, error_code="OK")
    return {"ok": True, "remote_deleted": ok_remote, "profile": _profile(user.user_id)}


# ---------------------------------------------------------------- 刷脸登录


@app.post("/api/v1/face/login")
async def face_login(
    username: str = Form(...),
    video: UploadFile = File(..., description="活体视频"),
):
    """
    刷脸登录：**一次云调用**完成「活体 + 和录入照比对」。

    不需要先登录——这正是刷脸登录的意义。目标用户由 username 指定，
    基准照从库里取（录入时保存的那张）。
    """
    t0 = time.time()
    row = store.get_user_by_username(username)
    if not row:
        # 不暴露「用户是否存在」，避免账号枚举
        raise HTTPException(401, "账号或人脸不匹配")
    user_id = row["user_id"]

    tpl = store.get_template(user_id)
    ref = store.get_ref_image(user_id)
    if not tpl or not ref:
        return {
            "ok": False, "stage": "precheck",
            "error_code": FaceErrorCode.NOT_BOUND.value,
            "message": "该账号还没有录入人脸，请先用密码登录并开启人脸登录",
        }

    vid = await _read_upload(video, MAX_MEDIA_BYTES)

    # ★ 关键：活体 + 比对一次完成（阻塞云调用 → 线程池，避免卡死事件循环）
    res = await run_in_threadpool(
        _svc.verify_capture, vid, user_id=user_id, reference_image=ref
    )
    _touch_cloud()
    latency = int((time.time() - t0) * 1000)
    store.audit(
        "login", user_id, _svc.name, path=res.get("path") or "",
        matched=bool(res.get("matched")), error_code=res.get("error_code", ""),
        similarity=res.get("similarity"),
        latency_ms=latency, detail=f"stage={res.get('stage')}",
    )

    if not res.get("ok"):
        return {
            "ok": False,
            "stage": res.get("stage"),
            "path": res.get("path"),
            "error_code": res.get("error_code", FaceErrorCode.SERVICE_ERROR.value),
            "message": _friendly(res.get("error_code", ""), res.get("message", "")),
            "latency_ms": latency,
        }

    _STATS["login"] += 1
    return {
        "ok": True,
        "token": _issue_token(user_id),
        "path": res.get("path"),
        "latency_ms": latency,
        "profile": _profile(user_id),
    }


# ---------------------------------------------------------------- 演示账号


@app.post("/api/v1/demo/seed")
async def seed_demo():
    """建一个演示账号 demo / demo123456，方便第一次打开页面就能玩。"""
    if store.get_user_by_username("demo"):
        row = store.get_user_by_username("demo")
        return {"ok": True, "created": False, "username": "demo", "password": "demo123456",
                "profile": _profile(row["user_id"])}
    user_id = _new_user("demo", "demo123456")
    return {"ok": True, "created": True, "username": "demo", "password": "demo123456",
            "profile": _profile(user_id)}