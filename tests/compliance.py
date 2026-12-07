"""合规整改验收测试 —— 对着《人脸登录-合规整改方案》第 6 节逐条跑。

覆盖的验收项
------------
1. 同意记录可导出（scope / policy_version / granted_at / 证据摘要）
2. 库文件里看不到 JPEG 文件头（证明加密生效）
3. 撤回同意后：本地模板已删、consents.revoked_at 有值
4. 注销后：users/sessions/face_templates/consents 均无该用户，audit 已哈希
5. 不需要基准照的路径：ref_image IS NULL（数据最小化）
6. 未同意直接调 /face/bind：返回 403 CONSENT_REQUIRED

两部分
------
A. 数据层（无需起服务）：直接对临时 SQLite 库跑，验证表结构与加密语义。
B. 接口层（需要服务在跑）：验证 403 拦截、同意留痕、撤回即删、注销级联。

B 部分安全约束
--------------
不会触发真实云调用：
- 未同意时的 bind 在调云之前就被拦下，不花钱；
- 涉及「录入」的用例仅在 provider=mock 时执行；
- 其余（同意、撤回、注销）都是本地操作，云端删除对 mock 是空操作。

用法
----
    python tests/compliance.py                     # A + B（默认连 127.0.0.1:8010）
    SKIP_HTTP=1 python tests/compliance.py         # 只跑 A
    BASE_URL=http://127.0.0.1:8020 python tests/compliance.py
"""
import io
import json
import os
import pathlib
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

B = os.getenv("BASE_URL", "http://127.0.0.1:8010").rstrip("/")
SKIP_HTTP = os.getenv("SKIP_HTTP", "") in ("1", "true", "yes")

ok_all = True
skipped = 0


def _report(cond, label, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(("  [OK] " if cond else "  [!!] ") + label + (f"  — {extra}" if extra else ""))


def _skip(label, why=""):
    global skipped
    skipped += 1
    print(f"  [--] {label}（跳过{': ' + why if why else ''}）")


# ------------------------------------------------------------------ HTTP 工具


def post(path, fields=None, files=None):
    if files is None:
        data = urllib.parse.urlencode(fields or {}).encode()
        req = urllib.request.Request(B + path, data=data, method="POST")
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    else:
        boundary = "----c" + uuid.uuid4().hex
        body = io.BytesIO()
        for k, v in (fields or {}).items():
            body.write(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            )
        for k, (fname, payload, ctype) in files.items():
            body.write(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; '
                f'filename="{fname}"\r\nContent-Type: {ctype}\r\n\r\n'.encode()
            )
            body.write(payload)
            body.write(b"\r\n")
        body.write(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(B + path, data=body.getvalue(), method="POST")
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def get(path):
    try:
        with urllib.request.urlopen(B + path, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def reachable():
    try:
        with urllib.request.urlopen(B + "/health", timeout=3) as r:
            return json.loads(r.read())
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ A. 数据层


def part_a():
    from face.crypto import MAGIC, is_sealed, seal_image, unseal
    from face.env import load_env
    from face.store import Store

    load_env()   # seal_image 需要 FACE_REF_IMAGE_KEY
    print("\n[A] 数据层")

    tmp = pathlib.Path(tempfile.mkdtemp())
    db = tmp / "compliance.db"
    store = Store(db)
    uid = "u_cmp_" + uuid.uuid4().hex[:6]
    store.create_user(uid, "cmp_" + uid, "salt$hash")

    # ---- 验收 1：同意可导出
    store.grant_consent(uid, "face_login", "2026-12-01", "ua=abc;ip=def")
    store.grant_consent(uid, "third_party_compare", "2026-12-01", "ua=abc;ip=def")
    exported = store.list_consents(uid)
    scopes = {c["scope"] for c in exported}
    row = next(c for c in exported if c["scope"] == "face_login")
    _report(
        scopes == {"face_login", "third_party_compare"}
        and row["policy_version"] == "2026-12-01"
        and row["granted_at"] > 0
        and "ua=" in row["evidence"],
        "验收1 同意记录可导出（scope/版本/时间/证据齐全）",
        f"{len(exported)} 条",
    )
    _report(
        not store.has_valid_consent(uid, "face_login", "2099-01-01"),
        "验收1 文案改版后旧同意自动失效",
    )

    # ---- 验收 2：加密生效（库文件里不能出现 JPEG 头）
    jpeg_like = b"\xff\xd8\xff\xe0" + b"JFIF\x00" + b"\x11" * 4000
    sealed = seal_image(jpeg_like, uid)
    _report(
        is_sealed(sealed) and sealed.startswith(MAGIC) and unseal(sealed, uid) == jpeg_like,
        "验收2 基准照已加密（FRIMG1 前缀 + 可解密还原）",
        f"{len(jpeg_like)}B -> {len(sealed)}B",
    )
    store.upsert_template(uid, "tpl_x", "mock", "mock", ref_image=sealed,
                          ref_image_expire_at=1e18, ref_image_enc=MAGIC.decode())
    # WAL 模式下数据可能还在 -wal 文件里，先落回主库再检查，否则会误判
    store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    store.close()

    raw = db.read_bytes()
    _report(raw.count(b"\xff\xd8\xff") == 0, "验收2 库文件里没有 JPEG 文件头")
    _report(jpeg_like not in raw, "验收2 库文件里也没有可直接读出的明文图像字节")

    # ---- 验收 5：不需要基准照的路径不落图
    store2_path = tmp / "minimal.db"
    store2 = Store(store2_path)
    uid2 = "u_min_" + uuid.uuid4().hex[:6]
    store2.create_user(uid2, "min_" + uid2, "s$h")
    store2.upsert_template(uid2, "tpl_baidu", "baidu", "baidu", ref_image=None)
    desc = store2.describe_ref_image(uid2)
    got = store2.get_ref_image(uid2)
    _report(
        desc["present"] is False and got is None,
        "验收5 不落图的路径 ref_image 为 NULL（数据最小化）",
    )
    store2.close()

    # ---- 验收 3 + 4：撤回与注销（数据层）
    store3 = Store(tmp / "lifecycle.db")
    uid3 = "u_lc_" + uuid.uuid4().hex[:6]
    store3.create_user(uid3, "lc_" + uid3, "s$h")
    store3.grant_consent(uid3, "face_login", "2026-12-01")
    store3.upsert_template(uid3, "tpl_y", "mock", "mock")
    store3.audit("bind", uid3, detail="ref_image=sealed:1234B")

    n = store3.revoke_consent(uid3)
    left = store3.get_consent(uid3, "face_login")
    hist = store3.list_consents(uid3)
    _report(
        n == 1 and left is None and any(c["revoked_at"] for c in hist),
        "验收3 撤回后无有效同意，且 revoked_at 有值（历史保留）",
    )

    stats = store3.delete_account(uid3)
    audit_rows = store3._conn.execute(
        "SELECT user_id, detail FROM audit WHERE action = 'bind'"
    ).fetchall()
    _report(
        store3.get_user(uid3) is None
        and store3.get_template(uid3) is None
        and store3.list_consents(uid3) == []
        and stats["user"] == 1,
        "验收4 注销后用户/模板/同意均无残留",
        str(stats),
    )
    _report(
        all(r["user_id"].startswith("anon_") for r in audit_rows) and len(audit_rows) >= 1,
        "验收4 审计已去标识化（anon_ 前缀）",
        audit_rows[0]["user_id"] if audit_rows else "-",
    )
    _report(
        all(r["detail"] == "" for r in audit_rows),
        "验收4 审计 detail 已清空（不残留人脸相关描述）",
    )
    store3.close()


# ------------------------------------------------------------------ B. 接口层


def part_b():
    print("\n[B] 接口层")
    health = reachable()
    if health is None:
        _skip("接口层全部用例", f"{B} 连不上，起服务后重跑或用 BASE_URL 指定")
        return

    provider = health.get("provider")
    print(f"  服务：{B}  provider={provider}")

    name = "cmp_" + uuid.uuid4().hex[:8]
    password = "cmp123456"
    s, reg = post("/api/v1/auth/register", {"username": name, "password": password})
    if s != 200 or not reg.get("token"):
        _report(False, "注册测试账号", f"{s} {reg}")
        return
    tok = reg["token"]

    photo = b"\x89PNG\r\n\x1a\n_cmp_personA_" + b"A" * 800
    video = b"\x1aE\xdf\xa3webm_cmp_personA_" + b"A" * 800

    # ---- 验收 6：未同意直接录脸
    s, r = post(
        "/api/v1/face/bind",
        {"token": tok},
        {"image": ("a.jpg", photo, "image/jpeg"), "video": ("a.webm", video, "video/webm")},
    )
    _report(
        s == 403 and r.get("error_code") == "CONSENT_REQUIRED",
        "验收6 未同意 -> 403 CONSENT_REQUIRED",
        f"HTTP {s} {r.get('error_code')}",
    )

    # ---- 验收 1：同意留痕
    s, g = post("/api/v1/consent/grant", {"token": tok})
    _report(
        s == 200 and g.get("ok") and g.get("policy_version"),
        "验收1 同意已写服务端",
        f"version={g.get('policy_version')} new={g.get('newly_recorded')}",
    )

    s, cs = get("/api/v1/consent?token=" + urllib.parse.quote(tok))
    cons = cs.get("consent", {})
    _report(
        s == 200 and "face_login" in cons and cons["face_login"].get("granted_at"),
        "验收1 可查询当前同意状态与时间",
        ",".join(cons.keys()),
    )
    _report(cs.get("needs_consent") is False, "验收1 同意后 needs_consent=False")

    # ---- 版本不符必须拒绝（防止按旧文本同意、按新文本执行）
    s, bad = post("/api/v1/consent/grant", {"token": tok, "policy_version": "1999-01-01"})
    _report(
        s == 409 and bad.get("error_code") == "POLICY_VERSION_MISMATCH",
        "版本不符的同意被拒（409）",
    )

    # ---- 录入（仅 mock：真实云调用要花钱）
    if provider != "mock":
        _skip("验收2/3 的录入链路", f"当前 provider={provider}，需 FACE_PROVIDER=mock 才免费用跑")
    else:
        s, b = post(
            "/api/v1/face/bind",
            {"token": tok},
            {"image": ("a.jpg", photo, "image/jpeg"), "video": ("a.webm", video, "video/webm")},
        )
        bound = b.get("ok") and b.get("profile", {}).get("face_bound")
        _report(bound, "同意后录入成功", f"{s} {b.get('error_code') or b.get('latency_ms')}")
        if bound:
            fd = b["profile"].get("face_data", {})
            _report(
                fd.get("stored") is True and fd.get("expire_at"),
                "验收2 人脸数据已加密落库且有到期时间",
                f"保留至 {fd.get('expire_at')}",
            )

    # ---- 验收 3：撤回即删
    s, rv = post("/api/v1/consent/revoke", {"token": tok})
    _report(
        s == 200 and rv.get("ok") and rv.get("revoked", 0) >= 1,
        "验收3 撤回同意成功",
        f"revoked={rv.get('revoked')}",
    )
    _report(
        rv.get("profile", {}).get("face_bound") is False,
        "验收3 撤回后本地模板已删除",
    )
    s, cs2 = get("/api/v1/consent?token=" + urllib.parse.quote(tok))
    _report(cs2.get("needs_consent") is True, "验收3 撤回后 needs_consent=True")

    # ---- 验收 4：注销
    s, d = post("/api/v1/account/delete", {"token": tok, "password": password})
    _report(
        s == 200 and d.get("ok") and d.get("deleted", {}).get("user") == 1,
        "验收4 注销成功并返回删除计数",
        str(d.get("deleted")),
    )
    s, again = post("/api/v1/auth/login", {"username": name, "password": password})
    _report(s == 401, "验收4 注销后账号无法再登录")

    # ---- 注销必须校验密码（防止会话被盗即删号）
    s, reg2 = post("/api/v1/auth/register",
                   {"username": name + "_b", "password": password})
    tok2 = reg2.get("token", "")
    if tok2:
        s, bad2 = post("/api/v1/account/delete", {"token": tok2, "password": "wrong-pass"})
        _report(s == 403, "注销时密码错误被拒（403）", f"HTTP {s}")
        post("/api/v1/account/delete", {"token": tok2, "password": password})


def main():
    print("=" * 58)
    print(" 合规整改验收测试")
    print("=" * 58)
    part_a()
    if SKIP_HTTP:
        _skip("接口层", "SKIP_HTTP=1")
    else:
        part_b()

    print("\n" + "=" * 58)
    if ok_all:
        print(" 结果：全部通过" + (f"（{skipped} 项跳过）" if skipped else ""))
    else:
        print(" 结果：存在失败项，见上方 [!!]")
    print("=" * 58)
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())
