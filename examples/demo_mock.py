"""
本地演示：不装任何云 SDK、不需要 Key，直接跑通完整链路。

运行：
    cd face-python-sdk-demo
    set FACE_PROVIDER=mock
    python examples/demo_mock.py

演示内容（每条都对应真实代码路径，不是打比方）：
    1. 人脸检测
    2. 本地向量路径（提取 + 余弦比对）
    3. 托管模板路径（录入绑模板 -> 登录比对）
    4. ★ 活体 + 比对「一次调用」完成（v2 核心）
    5. 活体失败（模拟照片攻击）
    6. verify_capture 一步编排
    7. 解绑

⚠️ Mock 的局限：它看不懂脸。图片和视频的"是不是同一个人"靠载荷里的
   人物标识（如 personA / personB）约定，真实模型靠人脸内容判断。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from face.factory import create_face_service  # noqa: E402


def line(title: str) -> None:
    print(f"\n{'=' * 12} {title} {'=' * 12}")


def main() -> None:
    os.environ.setdefault("FACE_PROVIDER", "mock")
    svc = create_face_service("mock")
    print(f"Provider = {svc.name}")
    print(f"能力: 本地向量={svc.supports_local_vector} "
          f"托管模板={svc.supports_template_hosting} "
          f"合并调用={svc.supports_liveness_compare}")

    # 模拟：同一个人的两次采集（照片 / 视频），以及另一个人的视频
    photo_a = b"\x89PNG\r\n\x1a\n_demo_personA_" + b"A" * 400
    video_a = b"\x1aE\xdf\xa3webm_demo_personA_" + b"A" * 400
    video_b = b"\x1aE\xdf\xa3webm_demo_personB_" + b"B" * 400

    line("1. 人脸检测")
    print("正常:", svc.detect(photo_a))
    print("无人脸:", svc.detect(b"noface_blurred_frame"))

    line("2. 本地向量路径（自建模型时用）")
    f1 = svc.extract_feature(photo_a)
    f2 = svc.extract_feature(photo_a)
    print(f"向量维度 = {f1.dimension}, 模型 = {f1.model_version}")
    print("同人比对:", svc.compare(f1.vector, f2.vector))

    line("3. 托管模板路径")
    tpl = svc.bind_template("user_1001", photo_a)
    print("录入返回 template_id:", tpl.template_id)
    print("本人登录:", svc.verify_with_template("user_1001", photo_a))

    line("4. ★ 活体 + 比对 一次调用（v2 核心优化）")
    r = svc.liveness_and_compare(video_a, photo_a)
    print(f"同一个人 -> matched={r.matched} similarity={r.similarity} "
          f"threshold={r.threshold} code={r.error_code.value}")
    r = svc.liveness_and_compare(video_b, photo_a)
    print(f"换个人   -> matched={r.matched} similarity={r.similarity} "
          f"code={r.error_code.value}")
    print("↑ 上面两次各只调用了 1 次底层能力；v1 需要调 2 次")

    line("5. 活体失败（模拟照片/视频攻击）")
    print(svc.liveness_and_compare(b"spoof_photo_attack", photo_a))

    line("6. verify_capture 一步编排")
    print("本人:", svc.verify_capture(video_a, user_id="user_1001",
                                     reference_image=photo_a))
    print("攻击:", svc.verify_capture(b"spoof_photo_attack", user_id="user_1001",
                                     reference_image=photo_a))
    print("缺基准照:", svc.verify_capture(video_a, user_id="user_1001"))

    line("7. 解绑")
    print("解绑结果:", svc.unbind_template("user_1001"))
    print("解绑后再登录:", svc.verify_with_template("user_1001", photo_a))


if __name__ == "__main__":
    main()