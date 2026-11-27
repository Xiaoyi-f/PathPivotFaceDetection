#!/usr/bin/env python
"""
百度智能云 · 真实调用全链路验证。

跑什么
------
    1. 鉴权自检        token 获取 + 人脸库列表（不消耗人脸调用次数）
    2. 人脸检测        /face/v3/detect        质量/角度/活体分
    3. 建库（幂等）    /face/v3/faceset/group/add
    4. 录入建档        faceset/user/add      -> 真实 face_token（业务库该存的 face_id）
    5. 库内 1:1        /face/v3/search       带 user_id 限定，**不需要原图**
    6. 活体 + 两图比对  /face/v4/faceverify + /face/v3/match
    7. 解绑清理        faceset/user/delete   -> 库里不留测试数据

用法
----
    python examples/realcall_baidu.py
    python examples/realcall_baidu.py tests/fixtures/face_a.jpg --photo2 tests/fixtures/face_b.jpg
    python examples/realcall_baidu.py 你的照片.jpg --user demo_baidu_001

⚠️ 除第 1、3、7 步外均按次计费（百度有免费额度，量很小）。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from face.env import load_env  # noqa: E402


def call(fn, *a, **kw):
    """调用包装：命中百度 QPS 限流时等一下重试（免费额度 QPS 很低）。"""
    r = None
    for _ in range(3):
        r = fn(*a, **kw)
        msg = str(getattr(r, "error_msg", "") or "")
        if "qps" in msg.lower() and "limit" in msg.lower():
            print("  ⏳ 命中百度 QPS 限流，等待 2s 重试…")
            time.sleep(2.0)
            continue
        return r
    return r


def title(s: str) -> None:
    print(f"\n{'=' * 68}\n{s}\n{'=' * 68}")


def dump(label: str, data) -> None:
    """打印原始回包，但把 access_token 遮掉（它是长期凭证）。"""
    if isinstance(data, dict) and "access_token" in data:
        data = dict(data)
        t = str(data.pop("access_token"))
        data["access_token"] = f"{t[:6]}...{t[-4:]}(len={len(t)})"
    print(f"\n--- {label} ---")
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("photo", nargs="?", default=os.path.join(ROOT, "data", "test_face.jpg"))
    ap.add_argument("--photo2", default=os.path.join(ROOT, "data", "test_face_b.jpg"),
                    help="第二张照片（跨照片比对用）")
    ap.add_argument("--user", default="demo_baidu_001", help="测试用 user_id")
    ap.add_argument("--video", default=None,
                    help="真人活体视频（mp4/h264）。给了就用它测活体，否则用图片（需企业认证）")
    args = ap.parse_args()

    load_env()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    if not os.path.exists(args.photo):
        print(f"❌ 照片不存在：{args.photo}")
        return 2
    img = open(args.photo, "rb").read()
    img2 = open(args.photo2, "rb").read() if os.path.exists(args.photo2) else None
    vid = open(args.video, "rb").read() if args.video and os.path.exists(args.video) else None
    print(f"照片 1: {args.photo} ({len(img) / 1024:.0f} KB)")
    if vid:
        print(f"活体视频: {args.video} ({len(vid) / 1024 / 1024:.1f} MB)")
    if img2:
        print(f"照片 2: {args.photo2} ({len(img2) / 1024:.0f} KB)")

    from face.factory import create_face_service

    try:
        svc = create_face_service("baidu")
    except Exception as e:  # noqa: BLE001
        print(f"❌ 创建百度 Provider 失败：{e}")
        return 2

    # ---------- 1. 鉴权自检 ----------
    title("第 1 步 · 鉴权自检（token + 人脸库列表）")
    info = svc.selfcheck()
    dump("selfcheck", info)
    if info["checked"].get("token") != "ok":
        print("\n❌ token 获取失败，后面的步骤都会失败。请检查 API Key / Secret Key。")
        return 1
    print("\n✅ 鉴权通过")

    # ---------- 2. 人脸检测（打印原始回包） ----------
    title("第 2 步 · 人脸检测 /face/v3/detect（原始回包）")
    raw = svc._post(
        "/rest/2.0/face/v3/detect",
        {
            "image": svc._b64(img),
            "image_type": "BASE64",
            "face_field": "quality,angle,face_liveness,blur,illumination,occlusion",
            "max_face_num": 5,
        },
    )
    dump("detect", raw)
    det = call(svc.detect, img)
    print(f"\n解析后：has_face={det.has_face} count={det.face_count} "
          f"quality={det.quality} code={det.error_code.value} {det.error_msg}")
    if not det.has_face:
        print("\n❌ 未检测到人脸，后面的录入/比对无法继续。")
        return 1

    # ---------- 3. 建库（幂等） ----------
    title("第 3 步 · 建库 faceset/group/add（幂等）")
    raw = svc._post(
        "/rest/2.0/face/v3/faceset/group/add", {"group_id": svc.group_id}
    )
    dump("group/add", raw)
    code = int(raw.get("error_code", -1))
    print("\n✅ 库可用" if code == 0 else f"\nℹ️  返回 {code}（已存在也视为可用）：{raw.get('error_msg')}")

    # ---------- 4. 录入建档 ----------
    title(f"第 4 步 · 录入建档 faceset/user/add  user_id={args.user}")
    tpl = call(svc.bind_template, args.user, img)
    print(f"\ntemplate_id(face_token) = {tpl.template_id}")
    print(f"model_version           = {tpl.model_version}")
    print(f"error_code              = {tpl.error_code.value}  {tpl.error_msg}")
    if not tpl.template_id:
        print("\n❌ 录入失败，终止后续比对。")
        return 1
    print(f"\n✅ 真实 face_token = {tpl.template_id}  ← 业务库该存的 face_id")

    # ---------- 5. 库内 1:1（零原图路径） ----------
    title("第 5 步 · 库内 1:1 /face/v3/search（user_id 限定，不传基准照）")
    cmp = call(svc.verify_with_template, args.user, img, svc.default_threshold)
    print(f"\nmatched={cmp.matched} score={cmp.similarity * 100:.2f} "
          f"threshold={cmp.threshold * 100:.0f} code={cmp.error_code.value} {cmp.error_msg}")

    # ---------- 6. 活体 + 两图比对 ----------
    if vid:
        title("第 6 步 · 活体 /face/v1/faceliveness/verify（视频活体，个人认证可用）")
        raw = svc._post(
            "/rest/2.0/face/v1/faceliveness/verify", {"video_base64": svc._b64(vid)}
        )
        dump("faceliveness", raw)
        live = call(svc.check_liveness, vid)
    else:
        title("第 6 步 · 活体 /face/v4/faceverify（图片活体，需企业认证）")
        raw = svc._post(
            "/rest/2.0/face/v4/faceverify",
            {"image": svc._b64(img), "image_type": "BASE64"},
        )
        dump("faceverify", raw)
        live = call(svc.check_liveness, img)
    print(f"\n解析后：passed={live.passed} score={live.score} "
          f"code={live.error_code.value} {live.error_msg}")

    if img2:
        title("第 6b 步 · 跨照片比对 /face/v3/match（录入照 vs 第二张）")
        cmp2 = call(svc._match_two_images, img, img2, svc.default_threshold)
        print(f"\nmatched={cmp2.matched} score={cmp2.similarity * 100:.2f} "
              f"threshold={cmp2.threshold * 100:.0f} code={cmp2.error_code.value}")

        title("第 6c 步 · 抽象层编排 verify_capture(user_id=...)")
        out = call(svc.verify_capture, vid or img2, user_id=args.user)
        dump("verify_capture", out)

    # ---------- 7. 解绑清理 ----------
    title("第 7 步 · 解绑清理 faceset/user/delete")
    ok = svc.unbind_template(args.user)
    print(f"\n解绑结果: {ok}")
    raw = svc._post(
        "/rest/2.0/face/v3/faceset/group/getusers",
        {"group_id": svc.group_id, "start": 0, "length": 100},
    )
    users = (raw.get("result") or {}).get("user_id_list") or []
    print(f"库内剩余用户: {users}")
    if args.user in users:
        print("⚠️  测试用户仍在库中，需手动清理")
    else:
        print("✅ 无测试数据残留")

    title("结论汇总")
    print(f"provider      = {svc.name}")
    print(f"库名          = {svc.group_id}")
    print(f"阈值(0~100)   = {svc.match_threshold}")
    print(f"face_token    = {tpl.template_id}（已删除）")
    print("\n以上每一步都是百度服务端真实回包，不是 mock。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
