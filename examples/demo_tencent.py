"""
腾讯云真实调用示例（需要凭据与已开通服务）。

前置：
    pip install -i https://pypi.org/simple ^
        tencentcloud-sdk-python-common ^
        tencentcloud-sdk-python-faceid ^
        tencentcloud-sdk-python-iai
    set TENCENT_SECRET_ID=xxx
    set TENCENT_SECRET_KEY=xxx
    set FACE_PROVIDER=tencent

运行：
    python examples/demo_tencent.py <正脸照> [活体视频]

注意：
- 腾讯云按次计费，请确认账号已开通「人脸识别 iai」与「人脸核身 faceid」。
- faceid 需要企业资质，个人账号通常开不了。
- 不给第二个参数时，会用照片本身当"视频"——腾讯云会判活体失败，
  这是**预期行为**，用来验证「密钥/签名/开通/网络」链路是否打通。

先跑连通性自检：
    python tests/selftest.py
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from face.factory import create_face_service  # noqa: E402


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: python examples/demo_tencent.py <正脸照> [活体视频]")
        sys.exit(1)

    image_path = sys.argv[1]
    video_path = sys.argv[2] if len(sys.argv) > 2 else image_path
    with open(image_path, "rb") as f:
        image = f.read()
    if video_path == image_path:
        print("⚠️  未提供活体视频，将用照片代替（预期结果：活体失败）")
        video = image
    else:
        with open(video_path, "rb") as f:
            video = f.read()

    os.environ.setdefault("FACE_PROVIDER", "tencent")
    try:
        svc = create_face_service("tencent")
    except RuntimeError as e:
        print(f"初始化失败: {e}")
        sys.exit(1)

    print("=" * 50)
    print("连通性自检")
    print("=" * 50)
    if hasattr(svc, "selfcheck"):
        import json

        print(json.dumps(svc.selfcheck(), ensure_ascii=False, indent=2))

    user_id = "user_1001"

    print("\n[1] 检测人脸（iai.DetectFace）")
    print(svc.detect(image))

    print("\n[2] ★ 活体 + 比对 一次调用（faceid.LivenessCompare）")
    cmp = svc.liveness_and_compare(video, image)
    print(f"matched={cmp.matched} similarity={cmp.similarity} "
          f"threshold={cmp.threshold} code={cmp.error_code.value} {cmp.error_msg}")
    print("（v1 这里要调 2 次：faceid 一次 + iai.VerifyPerson 一次）")

    if not cmp.matched:
        print("\n活体未通过，后续入库步骤跳过。")
        print("如果你只是想验证链路：看到上面出现了 Sim 数值，就说明调用成功了。")
        return

    print("\n[3] 录入（iai.CreatePerson，字段是 Image 不是 FaceContents）")
    tpl = svc.bind_template(user_id, image)
    print(tpl)
    if not tpl.error_code.is_ok:
        sys.exit(1)

    print(f"\n[4] 纯比对（iai.VerifyPerson，不含活体，PersonId={user_id}）")
    print(svc.verify_with_template(user_id, image))

    print("\n[5] 解绑（iai.DeletePerson）")
    print("ok =", svc.unbind_template(user_id))


if __name__ == "__main__":
    main()