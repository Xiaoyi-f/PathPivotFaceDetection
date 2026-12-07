"""HTTP 端到端测试：真起服务、真发请求（不是直接调函数）。

前置：
    另开一个终端，用 mock provider 起服务（e2e 断言 mock 的确定性行为）：
        set FACE_PROVIDER=mock && start.bat
        # 或  FACE_PROVIDER=mock python -m uvicorn api.main:app --port 8010

    然后：
        python tests/http_e2e.py
        BASE_URL=http://127.0.0.1:8010 python tests/http_e2e.py   # 换端口
"""
import io
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid

B = os.getenv("BASE_URL", "http://127.0.0.1:8010").rstrip("/")
ok_all = True


def _report(cond, label, extra=""):
    global ok_all
    ok_all = ok_all and cond
    print(("  ✅ " if cond else "  ❌ ") + label + (f"  — {extra}" if extra else ""))


def post(path, fields=None, files=None):
    if files is None:
        data = urllib.parse.urlencode(fields or {}).encode()
        req = urllib.request.Request(B + path, data=data, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    else:
        boundary = "----w" + uuid.uuid4().hex
        body = io.BytesIO()
        for k, v in (fields or {}).items():
            body.write(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            )
        for k, (fn, content, ct) in files.items():
            body.write(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{fn}"\r\n'
                f"Content-Type: {ct}\r\n\r\n".encode()
            )
            body.write(content)
            body.write(b"\r\n")
        body.write(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(B + path, data=body.getvalue(), method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def get(path):
    with urllib.request.urlopen(B + path) as r:
        return json.loads(r.read())


print("[1] /health")
h = get("/health")
print("   ", {k: h[k] for k in ("provider", "merged_call", "supports_template_hosting", "stats")})
_report(h["provider"] == "mock", "provider = mock")
_report(h["merged_call"] is True, "merged_call = True（活体+比对合并）")

print("[2] 演示账号")
s, seed = post("/api/v1/demo/seed")
_report(s == 200 and seed["username"] == "demo", "demo 账号就绪", f"created={seed['created']}")

print("[3] 密码登录")
s, login = post("/api/v1/auth/login", {"username": "demo", "password": "demo123456"})
_report(s == 200 and len(login.get("token", "")) > 20, "密码登录拿到 token")
_report(login["profile"]["face_bound"] is False, "此时 face_bound = False")
tok = login["token"]

print("[4] 错误密码")
s, bad = post("/api/v1/auth/login", {"username": "demo", "password": "wrong"})
_report(s == 401, "错误密码被拒", bad.get("detail"))

# 人物标识约定：媒体载荷里用 personA / personB 区分「谁」。
# 真实摄像头下由人脸模型自动区分；Mock 下靠这个约定。
photo = b"\x89PNG\r\n\x1a\n_demo_personA_" + b"A" * 800
video = b"\x1aE\xdf\xa3webm_demo_personA_" + b"A" * 800
other = b"\x89PNG\r\n\x1a\n_demo_personB_" + b"B" * 800

# 合规：录入前必须有服务端同意记录，否则 /face/bind 直接 403 CONSENT_REQUIRED。
# 这一步以前不存在——那时「前端勾了、后端不知道」，同意无法举证。
print("[4.5] 记录单独同意（合规前置）")
s, cg = post("/api/v1/consent/grant", {"token": tok})
_report(s == 200 and cg.get("ok"), "同意已记录", f"version={cg.get('policy_version')}")

print("[5] 录脸（照片与视频同一人）")
s, b1 = post(
    "/api/v1/face/bind",
    {"token": tok},
    {"image": ("a.jpg", photo, "image/jpeg"), "video": ("a.webm", video, "video/webm")},
)
_report(s == 200 and b1.get("ok"), "录入成功", f"face_id={b1.get('template_id')} {b1.get('latency_ms')}ms")
_report(b1.get("profile", {}).get("face_bound") is True, "profile.face_bound 已回写 True")
_report("vector" not in json.dumps(b1) and "similarity" not in json.dumps(b1),
        "响应里不含 vector / similarity（红线）")

print("[6] 刷脸登录（同一个人）")
s, l1 = post(
    "/api/v1/face/login",
    {"username": "demo"},
    {"video": ("a.webm", video, "video/webm")},
)
s, l1 = post(
    "/api/v1/face/login",
    {"username": "demo"},
    {"video": ("a.webm", video, "video/webm")},
)
_report(s == 200 and l1.get("ok"), "刷脸登录成功",
        f"path={l1.get('path')} {l1.get('latency_ms')}ms"
        if l1.get("ok") else f"{s} {l1.get('error_code')} {l1.get('message')}")
_report(l1.get("path") == "merged_compare", "走的是 merged_compare 合并路径")
_report("similarity" not in json.dumps(l1), "登录响应不含 similarity（红线）")
new_tok = l1.get("token", "")

print("[7] 刷脸登录（另一个人 -> 应拒绝）")
s, l2 = post("/api/v1/face/login", {"username": "demo"}, {"video": ("z.webm", other, "video/webm")})
_report(l2.get("ok") is False, "他人视频被拒", f"code={l2.get('error_code')} msg={l2.get('message')}")
_report(l2.get("error_code") == "NOT_MATCH", "错误码 = NOT_MATCH（区分于活体失败）")

print("[8] 活体攻击")
spoof = b"spoof_attack" + b"\x00" * 800
s, l3 = post("/api/v1/face/login", {"username": "demo"}, {"video": ("s.webm", spoof, "video/webm")})
_report(l3.get("error_code") == "LIVENESS_FAIL", "spoof 判活体失败", l3.get("message"))

print("[9] 未录入人脸的用户")
s, r9 = post("/api/v1/auth/register", {"username": "noface_user", "password": "123456"})
s, l4 = post("/api/v1/face/login", {"username": "noface_user"}, {"video": ("a.webm", video, "video/webm")})
_report(l4.get("error_code") == "NOT_BOUND", "未录入 -> NOT_BOUND", l4.get("message"))

print("[10] 质量检查拦截")
bad_img = b"noface_blurry" + b"\x00" * 800
s, b2 = post(
    "/api/v1/face/bind",
    {"token": new_tok},
    {"image": ("n.jpg", bad_img, "image/jpeg"), "video": ("a.webm", video, "video/webm")},
)
_report(b2.get("stage") == "detect" and b2.get("error_code") == "NO_FACE",
        "无人脸照片在 detect 阶段被拦", b2.get("message"))

print("[11] 解绑")
s, ub = post("/api/v1/face/unbind", {"token": new_tok})
_report(s == 200 and ub.get("ok"), "解绑成功")
_report(ub.get("profile", {}).get("face_bound") is False, "解绑后 face_bound = False")
s, l5 = post("/api/v1/face/login", {"username": "demo"}, {"video": ("a.webm", video, "video/webm")})
_report(l5.get("error_code") == "NOT_BOUND", "解绑后登录 -> NOT_BOUND")

print("[12] 会话失效")
s, p = post("/api/v1/face/unbind", {"token": "bogus-token"})
_report(s == 401, "伪造 token 被拒", p.get("detail"))

print("[13] 前端页面")
with urllib.request.urlopen(B + "/") as r:
    html = r.read().decode("utf-8")
_report("MediaRecorder" in html and "liveness_and_compare" not in html, "页面由后端返回且含真实录制逻辑")
_report("/api/v1/face/login" in html, "页面已对接真实登录接口")

print("\n" + ("=" * 56))
print(" HTTP 端到端：", "全部通过 ✅" if ok_all else "存在失败 ❌")
print("=" * 56)
raise SystemExit(0 if ok_all else 1)