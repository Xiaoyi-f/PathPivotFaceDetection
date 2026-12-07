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

import asyncio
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

from face import crypto as face_crypto  # noqa: E402
from face.base import FaceErrorCode, FaceService  # noqa: E402
from face.env import load_env  # noqa: E402
from face.factory import available_providers, create_face_service  # noqa: E402
from face.store import SCOPE_FACE_LOGIN, SCOPE_THIRD_PARTY, Store  # noqa: E402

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

# 基准照保留期：到期自动清空密文（合规要求「最短必要期限」）。
# 清空后腾讯路径下次刷脸会要求重新录入，这是保留期约束的必然代价。
REF_IMAGE_TTL_DAYS = int(os.getenv("REF_IMAGE_TTL_DAYS", "30"))

# 人脸信息处理规则的文案版本号。
# 改文案就必须改这个值：旧同意自动失效，用户下次录入要重新勾选。
# 禁止「一次勾选、终身有效」——告知内容变了，同意的基础也就变了。
POLICY_VERSION = os.getenv("FACE_POLICY_VERSION", "2026-12-01")

# 需要留痕的同意范围来自 face.store（单一来源，避免两处写法漂移）：
#   SCOPE_FACE_LOGIN      采集人脸用于快捷登录
#   SCOPE_THIRD_PARTY     为完成比对而向受托方传输图像

POLICY_DOC = ROOT / "docs" / "人脸信息处理规则.md"
POLICY_PAGE = ROOT / "web" / "legal-face.html"

# 定时清理的最小间隔：1 小时。防止误配成 0 把循环变成忙等。
PURGE_INTERVAL = max(3600, int(os.getenv("PURGE_INTERVAL_SECONDS", "86400")))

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


# 降级原因留痕。静默回落 mock 是最难排查的一类故障：
# 历史上「刷脸一直登不进去」，查到根因就是它在跑 mock，
# 而页面上一切正常，只有审计里的 provider 露了馅。
_DEGRADED: list[str] = []


def _build_service() -> FaceService:
    provider = (os.getenv("FACE_PROVIDER") or "").strip()
    if not provider:
        # 回落 mock 保留（首次运行、没建 .env 也能起来），但绝不静默：
        # 日志和 /health 都必须能一眼看出「这是假实现」。
        provider = "mock"
        _DEGRADED.append("FACE_PROVIDER 未配置，已回落 mock")
        log.warning(
            "FACE_PROVIDER 未配置，回落 mock —— 只验证流程，不校验真实人脸。"
            "请在 .env 里显式设置 mock / tencent / baidu"
        )
    try:
        svc = create_face_service(provider)
        log.info("Provider=%s 能力: local_vector=%s template_hosting=%s merged=%s",
                 svc.name, svc.supports_local_vector,
                 svc.supports_template_hosting, svc.supports_liveness_compare)
        return svc
    except Exception as e:  # noqa: BLE001
        log.error("初始化 provider 失败: %s", e)
        if os.getenv("PRODUCTION", "").lower() in ("1", "true", "prod"):
            raise
        _DEGRADED.append(f"{provider} 初始化失败，已降级 mock：{e}")
        log.error("已降级为 mock —— 仅用于本机调试，PRODUCTION=1 时不会这样。")
        return create_face_service("mock")


_svc = _build_service()
_STATS = {"bind": 0, "login": 0, "cloud_calls": 0}
_PURGE_TASK: Optional[asyncio.Task] = None


async def _purge_and_audit() -> int:
    """清掉到期基准照，并给每一条写审计。

    审计是验收材料：监管问「你怎么保证不超过保留期」，
    需要拿出「何时清了谁」的记录，而不是一句「代码里有定时任务」。
    """
    ids = await run_in_threadpool(store.purge_expired_ref_images)
    for uid in ids:
        store.audit(
            "ref_image_purged", uid, _svc.name, matched=True, error_code="OK",
            detail=f"保留期届满（{REF_IMAGE_TTL_DAYS} 天），基准照已清除",
        )
    return len(ids)


async def _daily_purge_loop() -> None:
    """每日清理一次。

    只靠启动时清理是不够的：服务连续跑三个月，就三个月不清第二次。
    这个循环覆盖「长期在线」的场景，间隔可用 PURGE_INTERVAL_SECONDS 覆盖。
    """
    while True:
        await asyncio.sleep(PURGE_INTERVAL)
        try:
            n = await _purge_and_audit()
            if n:
                log.info("定时清理：已清除 %d 条到期基准照", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("定时清理失败（下一轮会重试）: %s", e)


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

    # 合规：到期基准照清理。启动先跑一次，之后交给每日循环。
    try:
        purged = await _purge_and_audit()
        if purged:
            log.info("已清理 %d 条到期基准照（仅清图，保留模板与账号关系）", purged)
    except Exception as e:  # noqa: BLE001
        log.warning("基准照到期清理失败: %s", e)

    global _PURGE_TASK
    _PURGE_TASK = asyncio.create_task(_daily_purge_loop())

    # 合规：需要保存基准照的 provider，必须配好加密密钥。
    # 生产环境缺密钥直接拒绝启动——不允许「悄悄退化成明文存储」。
    if getattr(_svc, "supports_liveness_compare", False):
        try:
            face_crypto.load_key()
            log.info("基准照加密已就绪（AES-256-GCM，保留期 %d 天）", REF_IMAGE_TTL_DAYS)
        except face_crypto.CryptoConfigError as e:
            if os.getenv("PRODUCTION") == "1":
                log.error("生产环境未配置基准照加密密钥，拒绝启动: %s", e)
                raise
            log.warning("未配置基准照加密密钥（本机演示可继续，但录入会失败）: %s", e)


@app.on_event("shutdown")
async def _shutdown() -> None:
    if _PURGE_TASK and not _PURGE_TASK.done():
        _PURGE_TASK.cancel()
    store.close()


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


def _consent_state(user_id: str) -> dict:
    """当前有效的同意状态（只取未撤回的那条，按 scope 归并）。"""
    state: dict = {}
    for c in store.list_consents(user_id):
        if c["revoked_at"]:
            continue
        state[c["scope"]] = {
            "policy_version": c["policy_version"],
            "granted_at": c["granted_at"],
        }
    return state


def _consent_evidence(request: Optional[Request]) -> str:
    """同意证据摘要：UA 与 IP 各做一次加盐哈希，绝不存原值。

    存原始 IP 等于为了举证又收集一份个人信息，没必要。
    哈希足以证明「同一次操作来自同一来源」，且无法反查。
    """
    if request is None:
        return ""
    ua = (request.headers.get("user-agent") or "")[:200]
    ip = request.client.host if request.client else ""
    salt = os.getenv("CONSENT_EVIDENCE_SALT", "face-login-consent-v1")

    def h(value: str) -> str:
        if not value:
            return ""
        return hashlib.sha256(f"{salt}|{value}".encode("utf-8")).hexdigest()[:16]

    return f"ua={h(ua)};ip={h(ip)}"


def _required_scopes() -> tuple[str, ...]:
    """录入前必须具备的同意范围。

    联通云端比对时（非 mock），图像要离开本机送给受托方，
    属于「人脸信息经互联网对外传输」——必须额外取得单独同意。
    这也是《人脸识别技术应用安全管理办法》里唯一的合法出口。
    """
    if _svc.name == "mock":
        return (SCOPE_FACE_LOGIN,)
    return (SCOPE_FACE_LOGIN, SCOPE_THIRD_PARTY)


def _missing_scopes(user_id: str) -> list[str]:
    return [
        s for s in _required_scopes()
        if not store.has_valid_consent(user_id, s, POLICY_VERSION)
    ]


def _profile(user_id: str) -> dict:
    tpl = store.get_template(user_id)
    u = store.get_user(user_id)
    last = store.last_auth(user_id)
    ref = store.describe_ref_image(user_id)
    return {
        "user_id": user_id,
        "username": u.username if u else "",
        "display_name": u.display_name if u else "",
        "face_bound": tpl is not None,
        "template_id": (tpl.template_id[:8] + "…") if tpl else "",
        "model_version": tpl.model_version if tpl else "",
        "bound_at": tpl.bound_at if tpl else None,
        # 合规：让用户能看到「我的哪些人脸数据、存到什么时候」
        "face_data": {
            "stored": bool(ref.get("present")),
            "expire_at": ref.get("expire_at"),
            "retention_days": REF_IMAGE_TTL_DAYS,
        },
        "consent": _consent_state(user_id),
        "policy_version": POLICY_VERSION,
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
        # 降级可见性：degraded=true 表示当前不是你要的那个 provider。
        # 只看 provider 字段会漏掉「本来要 tencent，初始化失败回落 mock」这种情况。
        "degraded": bool(_DEGRADED),
        "degraded_reason": _DEGRADED,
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


# ---------------------------------------------------------------- 同意（合规）
#
# 为什么必须放在服务端：前端勾选框只是「用户表达了意图」，
# 但《个保法》第 29 条要求处理者能证明取得过单独同意。
# 只有本地勾选、服务端零记录，监管一问就答不上来。
# 而且没有这层校验，「前端勾了但后端不知道」的状态会一直存在——
# 那等于同意与否对实际处理毫无约束力。


@app.post("/api/v1/consent/grant")
async def consent_grant(
    request: Request,
    token: str = Form(""),
    scopes: str = Form(f"{SCOPE_FACE_LOGIN},{SCOPE_THIRD_PARTY}"),
    policy_version: str = Form(""),
):
    """记录单独同意（可按 scope 批量）。"""
    user = store.session_user((token or "").strip())
    if not user:
        raise HTTPException(401, "登录已失效，请重新用密码登录")

    version = (policy_version or POLICY_VERSION).strip()
    if version != POLICY_VERSION:
        # 前端拿的是旧文案：拒绝，否则会出现「按旧文本同意、按新文本执行」
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "stage": "consent",
                "error_code": "POLICY_VERSION_MISMATCH",
                "message": "处理规则已更新，请刷新页面后重新阅读并同意",
                "current_version": POLICY_VERSION,
            },
        )

    wanted = [s.strip() for s in (scopes or "").split(",") if s.strip()]
    allowed = {SCOPE_FACE_LOGIN, SCOPE_THIRD_PARTY}
    unknown = [s for s in wanted if s not in allowed]
    if not wanted or unknown:
        raise HTTPException(400, f"未知的同意范围：{unknown or scopes}")

    evidence = _consent_evidence(request)
    newly = [s for s in wanted if store.grant_consent(user.user_id, s, version, evidence)]
    store.audit(
        "consent_grant", user.user_id, _svc.name, matched=True, error_code="OK",
        detail=f"scopes={','.join(wanted)};new={','.join(newly) or '-'}",
    )
    return {
        "ok": True,
        "policy_version": version,
        "granted": wanted,
        "newly_recorded": newly,
        "consent": _consent_state(user.user_id),
        "profile": _profile(user.user_id),
    }


@app.post("/api/v1/consent/revoke")
async def consent_revoke(token: str = Form(""), scopes: str = Form("")):
    """撤回同意，并「撤回即删除」：本地模板 + 云端人像都要清。

    只删一边等于没删——监管看的是「这个人的人脸数据还在不在」，
    而不是「你本地删了没」。
    """
    user = store.session_user((token or "").strip())
    if not user:
        raise HTTPException(401, "登录已失效，请重新用密码登录")

    wanted = [s.strip() for s in (scopes or "").split(",") if s.strip()]
    revoked = (
        store.revoke_consent(user.user_id, wanted[0])
        if len(wanted) == 1
        else store.revoke_consent(user.user_id)
    )

    remote_ok = True
    template_deleted = False
    if store.get_template(user.user_id):
        try:
            remote_ok = await run_in_threadpool(_svc.unbind_template, user.user_id)
            _touch_cloud()
        except NotImplementedError:
            remote_ok = True
        except Exception as e:  # noqa: BLE001
            log.warning("撤回时云端删除失败（本地仍会删）: %s", e)
            remote_ok = False
        template_deleted = store.delete_template(user.user_id)

    store.audit(
        "consent_revoke", user.user_id, _svc.name, matched=True, error_code="OK",
        detail=f"revoked={revoked};remote_deleted={remote_ok};template_deleted={template_deleted}",
    )
    return {
        "ok": True,
        "revoked": revoked,
        "template_deleted": template_deleted,
        "remote_deleted": remote_ok,
        "profile": _profile(user.user_id),
    }


@app.get("/api/v1/consent")
async def consent_status(token: str):
    """当前同意状态与文案版本（前端据此决定要不要弹同意框）。"""
    user = store.session_user(token)
    if not user:
        raise HTTPException(401, "登录已失效")
    return {
        "ok": True,
        "policy_version": POLICY_VERSION,
        "required_scopes": list(_required_scopes()),
        "consent": _consent_state(user.user_id),
        "needs_consent": bool(_missing_scopes(user.user_id)),
    }


@app.get("/legal/face-policy")
async def face_policy():
    """《人脸信息处理规则》正式文本。

    空链接（javascript:;）等于没有告知——告知必须「可获取」，
    所以这里提供真实可打开的页面。
    """
    if POLICY_PAGE.exists():
        return FileResponse(POLICY_PAGE, headers={"Cache-Control": "no-store"})
    if POLICY_DOC.exists():
        return FileResponse(POLICY_DOC, media_type="text/plain; charset=utf-8")
    return JSONResponse({"detail": "规则文本缺失"}, status_code=404)


# ---------------------------------------------------------------- 账号注销


@app.post("/api/v1/account/delete")
async def account_delete(token: str = Form(""), password: str = Form(...)):
    """注销账号：删账号数据 + 云端人像，审计去标识化后留存。

    为什么要求重新输密码：注销不可逆，而 token 可能被窃取。
    只凭一个会话就删号，等于给「会话劫持」开了个删库入口。
    """
    user = store.session_user((token or "").strip())
    if not user:
        raise HTTPException(401, "登录已失效，请重新用密码登录")

    verified = await _verify_pwd(user.username, password)
    if verified != user.user_id:
        store.audit(
            "account_delete", user.user_id, _svc.name, matched=False,
            error_code="BAD_PASSWORD", detail="注销时密码校验失败",
        )
        raise HTTPException(403, "密码不正确，无法注销")

    remote_ok = True
    if store.get_template(user.user_id):
        try:
            remote_ok = await run_in_threadpool(_svc.unbind_template, user.user_id)
            _touch_cloud()
        except NotImplementedError:
            remote_ok = True
        except Exception as e:  # noqa: BLE001
            log.warning("注销时云端删除失败（本地仍会删）: %s", e)
            remote_ok = False

    stats = store.delete_account(user.user_id)
    # 注意：不打印 user_id，注销后连日志都不该留原标识
    log.info("账号已注销 stats=%s", stats)
    return {"ok": True, "remote_deleted": remote_ok, "deleted": stats}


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

    # 合规前置校验：没有当前版本的有效同意，一律不允许采集入库。
    # 放在读上传之前——早失败，省掉一次几 MB 的无谓传输。
    missing = _missing_scopes(user.user_id)
    if missing:
        store.audit("bind_denied", user.user_id, _svc.name, matched=False,
                    error_code="CONSENT_REQUIRED", detail="缺少同意:" + ",".join(missing))
        return JSONResponse(
            status_code=403,
            content={
                "ok": False,
                "stage": "consent",
                "error_code": "CONSENT_REQUIRED",
                "message": "请先阅读并同意《人脸信息处理规则》",
                "missing_scopes": missing,
                "policy_version": POLICY_VERSION,
            },
        )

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

    # ③-b 基准照落库（仅「活体+比对」型 provider 需要）
    #      百度/微信路径只要 face_token，不落原图 —— 数据最小化。
    #      需要落图时：先压缩（121KB→约 35KB，顺带丢 EXIF）再 AES-256-GCM 加密，
    #      AAD 绑定 user_id，密文搬到别人名下会解密失败。
    ref_blob = None
    ref_expire_at = None
    ref_enc = ""
    if getattr(_svc, "supports_liveness_compare", False):
        try:
            ref_blob = await run_in_threadpool(
                face_crypto.seal_image, img, user.user_id
            )
        except face_crypto.CryptoConfigError as e:
            # 绝不允许「加密失败就存明文」的降级——那等于红线失守。
            log.error("基准照加密不可用，拒绝落库: %s", e)
            raise HTTPException(
                500, "服务端加密未就绪，暂时无法开启人脸登录"
            ) from e
        ref_expire_at = time.time() + REF_IMAGE_TTL_DAYS * 86400
        ref_enc = face_crypto.MAGIC.decode()

    store.upsert_template(
        user.user_id, tpl.template_id, tpl.model_version, _svc.name,
        ref_image=ref_blob, ref_image_expire_at=ref_expire_at,
        ref_image_enc=ref_enc,
    )
    _STATS["bind"] += 1
    latency = int((time.time() - t0) * 1000)
    store.audit("bind", user.user_id, _svc.name, path="template_hosting", matched=True,
                error_code="OK", similarity=live.similarity, latency_ms=latency,
                detail=f"ref_image={'sealed:%dB' % len(ref_blob) if ref_blob else 'none'}")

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
    # 关闭人脸登录 = 撤回同意：必须留痕。
    # 否则用户说「我早就关了」，而记录里只有一条 unbind，答不上来撤回时间。
    revoked = store.revoke_consent(user.user_id)
    store.delete_template(user.user_id)
    store.audit("unbind", user.user_id, _svc.name, matched=True, error_code="OK",
                detail=f"consent_revoked={revoked};remote_deleted={ok_remote}")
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
    if not tpl:
        return {
            "ok": False, "stage": "precheck",
            "error_code": FaceErrorCode.NOT_BOUND.value,
            "message": "该账号还没有录入人脸，请先用密码登录并开启人脸登录",
        }

    # 模板记着录入时的 provider。切换厂商后 template_id 是另一家的标识
    # （腾讯是 PersonId 数字串、百度是 face_token、mock 是本地 tpl_xxx），
    # 拿它去比对只会得到「和录入的人脸不一致」——和真的没认出来是同一句话，
    # 排查时会一路往摄像头、光线、活体上找，完全找不到点上。
    if (tpl.provider or "") and tpl.provider != _svc.name:
        store.audit(
            "login", user_id, _svc.name, matched=False,
            error_code="PROVIDER_MISMATCH",
            detail=f"模板录入于 {tpl.provider}，当前 {_svc.name}",
        )
        return {
            "ok": False, "stage": "precheck",
            "error_code": "PROVIDER_MISMATCH",
            "message": "人脸识别服务已更新，请用密码登录后重新开启人脸登录",
        }

    # 同意校验：只撤回了「第三方比对」而模板还在时，刷脸仍会把图像发给云端。
    # 那个状态下继续比对，等于用一份已撤回的授权去做处理。
    #
    # 注意：改造前录入的老用户在这张表里没有任何记录——同样会被拦。
    # 这是正确的（没有同意记录就不该继续处理），但不能替他「补记录」：
    # 补一条历史同意等于伪造举证材料。只能让他重新同意一次。
    if (
        SCOPE_THIRD_PARTY in _required_scopes()
        and not store.has_valid_consent(user_id, SCOPE_THIRD_PARTY, POLICY_VERSION)
    ):
        had_before = bool(store.list_consents(user_id))
        return {
            "ok": False, "stage": "consent",
            "error_code": "CONSENT_REQUIRED",
            "message": (
                "你已撤回人脸比对授权，请先用密码登录并重新开启人脸登录"
                if had_before else
                "人脸登录需要你确认授权，请先用密码登录并重新开启"
            ),
        }

    ref = store.get_ref_image(user_id)
    if ref:
        try:
            ref = await run_in_threadpool(face_crypto.unseal, ref, user_id)
        except (face_crypto.DecryptError, face_crypto.CryptoConfigError) as e:
            log.error("基准照解密失败 user=%s: %s", user_id, e)
            return {
                "ok": False, "stage": "precheck",
                "error_code": "REF_IMAGE_UNREADABLE",
                "message": "人脸数据校验未通过，请用密码登录后重新录入",
            }
    elif getattr(_svc, "supports_liveness_compare", False):
        # 保留期届满或从未留存（百度路径不需要图，不走这里）
        return {
            "ok": False, "stage": "precheck",
            "error_code": FaceErrorCode.NOT_BOUND.value,
            "message": "为保护你的信息安全，人脸数据需定期重新采集。请用密码登录后重新开启人脸登录",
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
    user_id = await _new_user("demo", "demo123456")
    return {"ok": True, "created": True, "username": "demo", "password": "demo123456",
            "profile": _profile(user_id)}