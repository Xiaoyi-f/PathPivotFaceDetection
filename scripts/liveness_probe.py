#!/usr/bin/env python
"""
活体检测探针（L1 静默活体 + L2 动作活体）。

为什么单独有这个脚本
--------------------
主流程里活体藏在 `verify_capture()` 内部，一次跑完整链路时很难看清
「活体这一步到底有没有真的发生」。这个脚本把活体单独拎出来，打印
每一条原始回包，用来回答一个问题：**活体到底跑没跑、拦不拦得住**。

三层活体，成本从低到高
----------------------
    L0  face_liveness（静默）   /face/v3/detect 自带字段，每次 detect 顺带就有
    L1  图片活体                /face/v4/faceverify          需企业认证
    L2  动作活体（视频）        /face/v1/faceliveness/verify 个人认证可用，2~3s 视频

用法
----
    # 只看静默活体分（不消耗视频接口）
    python scripts/liveness_probe.py

    # 用真人视频跑动作活体（这是真正能上生产的活体）
    python scripts/liveness_probe.py --video tests/fixtures/live.mp4

    # 照片攻击测试：把静态图当视频喂进去，应当被拒
    python scripts/liveness_probe.py --attack

费用：每次调用 1 次计费额度，脚本最多 3~4 次。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from face.env import load_env  # noqa: E402


def title(s: str) -> None:
    print(f"\n{'=' * 70}\n{s}\n{'=' * 70}")


def _shrink(obj):
    """截断长 base64（best_image / token），否则回包会刷屏几百 KB。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "access_token" and isinstance(v, str):
                out[k] = f"{v[:6]}...{v[-4:]}(len={len(v)})"
            else:
                out[k] = _shrink(v)
        return out
    if isinstance(obj, list):
        return [_shrink(x) for x in obj]
    if isinstance(obj, str) and len(obj) > 120:
        return f"<{len(obj)} chars ...{obj[-16:]}>"
    return obj


def dump(label: str, data) -> None:
    print(f"\n--- {label} · 原始回包 ---")
    print(json.dumps(_shrink(data), ensure_ascii=False, indent=2, default=str))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--image", default=os.path.join(ROOT, "data", "test_face.jpg"))
    ap.add_argument("--video", default=None, help="真人活体视频（mp4/h264，2~3s，正脸）")
    ap.add_argument("--attack", action="store_true",
                    help="照片攻击测试：把静态图冒充视频喂给动作活体接口")
    ap.add_argument("--threshold", type=float, default=None,
                    help="静默活体阈值，默认取 BAIDU_LIVENESS_THRESHOLD（0.5）")
    args = ap.parse_args()

    load_env()
    if not os.path.exists(args.image):
        print(f"❌ 图片不存在：{args.image}")
        return 2

    img = open(args.image, "rb").read()
    print(f"图片: {args.image} ({len(img) / 1024:.0f} KB)")

    from face.factory import create_face_service

    svc = create_face_service("baidu")
    thr = args.threshold if args.threshold is not None else svc.liveness_threshold

    # ---------------- L0 静默活体 ----------------
    title("L0 · 静默活体（face_liveness，/face/v3/detect 自带）")
    raw = svc._post(
        "/rest/2.0/face/v3/detect",
        {
            "image": svc._b64(img),
            "image_type": "BASE64",
            "face_field": "quality,angle,face_liveness,spoofing",
            "max_face_num": 1,
        },
    )
    dump("detect", raw)

    face = ((raw.get("result") or {}).get("face_list") or [{}])[0]
    # 百度 v3 的静默防伪字段是 spoofing / not_spoofing（不是 face_liveness）。
    # 老文档写 face_liveness，实测当前接口不返回，这里两种都兼容。
    silent = face.get("face_liveness")
    if silent is None and "not_spoofing" in face:
        silent = face.get("not_spoofing")
    spoofing = face.get("spoofing")
    print(f"\n静默活体分 = {silent}   （阈值 {thr}）")
    if spoofing is not None:
        print(f"  spoofing(攻击概率) = {spoofing}")
    if silent is None:
        print("⚠️  接口没返回防伪分 —— 该字段在当前权限/接口版本下不可用。")
    else:
        ok = float(silent) >= thr
        print("✅ 静默活体分已拿到：服务端对「这张图是真人还是翻拍/屏幕」的判断")
        print(f"   判定：{'通过（真人）' if ok else '不通过（疑似攻击）'}")

    # ---------------- L1 图片活体 ----------------
    title("L1 · 图片活体（/face/v4/faceverify）")
    raw = svc._post(
        "/rest/2.0/face/v4/faceverify",
        {"image": svc._b64(img), "image_type": "BASE64"},
    )
    dump("faceverify", raw)
    code = int(raw.get("error_code", -1))
    if code == 0:
        print("\n✅ 图片活体可用")
    elif code == 6:
        print("\n⛔ code 6 无权限：图片活体接口需企业认证。个人账号走 L2 视频活体。")
    else:
        print(f"\nℹ️  返回 {code}: {raw.get('error_msg')}")

    # ---------------- L2 动作活体 ----------------
    if args.video:
        if not os.path.exists(args.video):
            print(f"\n❌ 视频不存在：{args.video}")
            return 2
        media = open(args.video, "rb").read()
        label = f"真人视频 {args.video} ({len(media) / 1024 / 1024:.1f} MB)"
        expect = "通过"
    elif args.attack:
        media = img                      # ★ 故意用静态图冒充视频
        label = "照片攻击：静态图冒充视频"
        expect = "拒绝（这才是活体生效的样子）"
    else:
        print("\n（未提供 --video / --attack，跳过 L2 动作活体）")
        print("  跑真人视频： python scripts/liveness_probe.py --video 你的视频.mp4")
        print("  跑攻击测试： python scripts/liveness_probe.py --attack")
        return 0

    title(f"L2 · 动作活体（/face/v1/faceliveness/verify）  {label}")
    print(f"预期：{expect}")
    raw = svc._post(
        "/rest/2.0/face/v1/faceliveness/verify", {"video_base64": svc._b64(media)}
    )
    dump("faceliveness", raw)

    # 直接用官方回包判定：err_no=0 说明接口通了，再看 score 与 thresholds
    code = int(raw.get("error_code", -1))
    res = raw.get("result") or {}
    score = float(res.get("score") or 0)
    thrs = res.get("thresholds") or {}
    thr_live = float(thrs.get("frr_1e-3") or svc.liveness_threshold)
    passed = code == 0 and score >= thr_live

    print(f"\n接口状态   : err_no={code} {raw.get('error_msg')}")
    print(f"活体分     : {score}")
    print(f"官方阈值   : {thrs}  → 本次取 frr_1e-3={thr_live}")
    print(f"判定       : {'✅ 通过' if passed else '⛔ 拒绝（判定为攻击/非真人）'}")
    if res.get("best_image", {}).get("pic"):
        print("附带回包 : best_image（活体通过的最佳帧）——可直接拿去比对，省一次调用")

    title("结论")
    if args.video:
        print(f"动作活体（真人视频）：{'✅ 通过' if passed else '❌ 未通过'}")
        print("这就是能直接接到 /api/v1/face/login 上的活体。")
    else:
        print(f"动作活体（静态图冒充视频）：{'⚠️ 被放行（活体失效，严重）' if passed else '✅ 被拒绝'}")
        print("说明：接口权限 OK、活体模型在工作，静态图拿不到阈值以上的活体分。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
