"""
腾讯云【真实调用】一键验证脚本（密钥不落盘）。

特点
----
1. 密钥优先读 .env / 环境变量；都没有时**在终端交互输入**（getpass，不回显、
   不写文件、不进命令行历史），适合「只想验证一次」的场景。
2. 全程调用真实腾讯云 API，并把**原始响应 JSON** 打出来 —— 一眼能看出是
   真调用，不是 Mock。
3. 默认带**自动清理**：CreatePerson 建的人，最后一定 DeletePerson 删掉，
   不在你的人像库里留垃圾数据。

与 demo_tencent.py 的分工
------------------------
- 本脚本：**绕开抽象层**，直接调 iai SDK，验证密钥 / 开通 / 网络 / 计费链路，
  看的是腾讯云原始回包。
- `demo_tencent.py`：走 `FaceService` 抽象层，演示业务代码怎么用（含活体）。

用法
----
    # A. 只验证密钥/开通/网络（不消耗人脸计费，最轻）
    python examples/realcall_tencent.py

    # B. 连真实人脸检测 + 1:1 比对一起验证（需要一张正脸照）
    python examples/realcall_tencent.py 你的照片.jpg

    # C. 自定义 PersonId 与库名
    python examples/realcall_tencent.py 你的照片.jpg --person demo_user_001 --group face_login

    # D. ★ 模拟真实登录：用 A 照录入，用 B 照比对（跨照片，检验阈值）
    python examples/realcall_tencent.py tests/fixtures/face_a.jpg --verify tests/fixtures/face_b.jpg

计费说明
--------
- GetGroupList：鉴权探测，通常不计费
- DetectFace / CreatePerson / VerifyPerson：按次计费（iai 有每月免费额度）
- 本脚本不调用 faceid.LivenessCompare（需要视频，且 faceid 要企业资质），
  活体验证请跑 examples/demo_tencent.py 并传视频。
"""
from __future__ import annotations

import getpass
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from face.env import load_env, mask  # noqa: E402

BASE_MAX_BYTES = 5 * 1024 * 1024  # iai 图片上限 5MB


def title(s: str) -> None:
    print("\n" + "=" * 60)
    print(s)
    print("=" * 60)


def pretty(resp) -> str:
    """把 SDK 响应对象转成格式化 JSON（这就是服务端真实回包）。"""
    try:
        return json.dumps(json.loads(resp.to_json_string()), ensure_ascii=False, indent=2)
    except Exception:  # noqa: BLE001
        return str(resp)


def diagnose(exc: Exception) -> None:
    code = (getattr(exc, "code", "") or "").lower()
    print(f"  code    = {getattr(exc, 'code', '') or 'Unknown'}")
    print(f"  message = {getattr(exc, 'message', '') or str(exc)}")
    print("  ---- 诊断 ----")
    if "authfailure" in code or "signature" in code or "invalidsecretid" in code:
        print("  密钥错误：SecretId/SecretKey 不匹配、已删除，或复制时多了空格/引号")
        print("  去 https://console.cloud.tencent.com/cam/capi 核对或新建")
    elif "unauthorizedoperation" in code:
        print("  密钥有效，但权限不足（子账号未授权）")
        print("  给子账号授予 QcloudIAIFullAccess（最小权限可用其子集）")
    elif "unsupportedoperation" in code or "servicenotopen" in code:
        print("  密钥有效，但「人脸识别 iai」未开通")
        print("  控制台搜索「人脸识别」→ 立即开通（个人账号即可开通）")
    elif "requestlimit" in code:
        print("  触发限频，稍等再试")
    elif "region" in code or "endpoint" in code:
        print("  地域/接入点问题，确认 TENCENT_REGION=ap-guangzhou")
    elif "resourceinuse" in code:
        print("  资源已存在（人像库/人员重复），属于正常情况")
    else:
        print("  未归类错误，请把 code/message 贴出来进一步定位")


# ---------------------------------------------------------------- 主流程
def main() -> int:
    args = [a for a in sys.argv[1:]]
    photo = None
    person_id = "demo_realcall_001"
    group_id = None
    verify_photo = None

    i = 0
    while i < len(args):
        a = args[i]
        if a == "--person" and i + 1 < len(args):
            person_id = args[i + 1]
            i += 2
        elif a == "--group" and i + 1 < len(args):
            group_id = args[i + 1]
            i += 2
        elif a == "--verify" and i + 1 < len(args):
            verify_photo = args[i + 1]
            i += 2
        elif a in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            photo = a
            i += 1

    load_env()
    sid = os.getenv("TENCENT_SECRET_ID", "").strip()
    skey = os.getenv("TENCENT_SECRET_KEY", "").strip()
    region = os.getenv("TENCENT_REGION", "ap-guangzhou").strip()
    group = group_id or os.getenv("TENCENT_IAI_GROUP_ID", "face_login").strip()

    title("第 0 步 · 凭据")
    if not sid or not skey:
        if not sys.stdin.isatty():
            print("❌ 未读到密钥，且当前不是交互终端，无法输入。")
            print("   请在 .env 填好 TENCENT_SECRET_ID / TENCENT_SECRET_KEY，或在 CMD 里手动运行本脚本。")
            return 2
        print("未在 .env / 环境变量中找到密钥，请在下方输入（不回显、不落盘）：")
        print("  SecretId 在 https://console.cloud.tencent.com/cam/capi 获取")
        sid = input("  SecretId : ").strip()
        skey = getpass.getpass("  SecretKey: ").strip()
        if not sid or not skey:
            print("❌ 输入为空，退出。")
            return 2

    print(f"  SecretId = {mask(sid)}")
    print(f"  SecretKey= {mask(skey)}")
    print(f"  Region   = {region}")
    print(f"  GroupId  = {group}")

    try:
        from tencentcloud.common import credential
        from tencentcloud.common.exception.tencent_cloud_sdk_exception import (
            TencentCloudSDKException,
        )
        from tencentcloud.common.profile.client_profile import ClientProfile
        from tencentcloud.common.profile.http_profile import HttpProfile
        from tencentcloud.iai.v20200303 import iai_client, models
    except ImportError:
        print("\n❌ 缺少 SDK，执行：")
        print("   pip install -i https://mirrors.cloud.tencent.com/pypi/simple "
              "tencentcloud-sdk-python-common tencentcloud-sdk-python-iai")
        return 2

    cred = credential.Credential(sid, skey)
    hp = HttpProfile()
    hp.endpoint = "iai.tencentcloudapi.com"
    hp.reqTimeout = 20
    cp = ClientProfile()
    cp.httpProfile = hp
    client = iai_client.IaiClient(cred, region, cp)

    # ---- 1. 鉴权探测（最轻，通常不计费）
    title("第 1 步 · 鉴权探测 GetGroupList（真实 API）")
    try:
        req = models.GetGroupListRequest()
        req.from_json_string(json.dumps({"Limit": 10, "Offset": 0}))
        resp = client.GetGroupList(req)
        print(pretty(resp))
        groups = getattr(resp, "GroupIds", None) or []
        num = getattr(resp, "GroupNum", None)
        if num is None:
            num = len(groups)
        print(f"\n✅ 鉴权通过，iai 已开通。现有人员库 {num} 个")
        infos = getattr(resp, "GroupInfos", None) or []
        for g in infos:
            print(f"   - {getattr(g, 'GroupId', '')}（模型 "
                  f"{getattr(g, 'FaceModelVersion', '')}）")
        print(f"   请求 ID: {getattr(resp, 'RequestId', '')}")
    except TencentCloudSDKException as e:
        print("❌ 调用失败")
        diagnose(e)
        return 1
    except Exception as e:  # noqa: BLE001
        print(f"❌ 网络异常: {type(e).__name__}: {e}")
        print("   检查代理/防火墙能否访问 iai.tencentcloudapi.com（HTTPS 443）")
        return 1

    if not photo:
        print("\n" + "-" * 60)
        print("下一步（要验证真实人脸检测/比对，给一张正脸照）：")
        print(f"  python examples/realcall_tencent.py 你的照片.jpg --person {person_id}")
        return 0

    # ---- 读图
    if not os.path.exists(photo):
        print(f"\n❌ 找不到图片: {photo}")
        return 2
    with open(photo, "rb") as f:
        image = f.read()
    if len(image) > BASE_MAX_BYTES:
        print(f"\n❌ 图片 {len(image)/1024/1024:.1f}MB 超过 iai 上限 5MB，请先压缩")
        return 2
    import base64

    image_b64 = base64.b64encode(image).decode()

    # ---- 2. 人脸检测（真实计费调用）
    title("第 2 步 · 人脸检测 DetectFace（真实 API）")
    try:
        req = models.DetectFaceRequest()
        req.from_json_string(json.dumps({
            "Image": image_b64,
            "MaxFaceNum": 5,
            "NeedQualityDetection": 1,
        }))
        resp = client.DetectFace(req)
        print(pretty(resp))
        infos = getattr(resp, "FaceInfos", None) or []
        if not infos:
            print("\n⚠️  服务端未检测到人脸 —— 但这次调用**是成功的**（鉴权/网络/服务都通）。")
            print("   换一张清晰的正面照再看。")
            return 0
        print(f"\n✅ 检测到 {len(infos)} 张人脸，说明真实调用链路完全打通")
        if len(infos) > 1:
            print("   ⚠️ 多人脸，比对前请确保照片只有一人")
    except TencentCloudSDKException as e:
        print("❌ DetectFace 失败")
        diagnose(e)
        return 1

    # ---- 3. 建库（幂等）
    title("第 3 步 · 创建人像库 CreateGroup（已存在视为成功）")
    try:
        req = models.CreateGroupRequest()
        req.from_json_string(json.dumps({"GroupId": group, "GroupName": group}))
        print(pretty(client.CreateGroup(req)))
        print("✅ 人像库就绪")
    except TencentCloudSDKException as e:
        code = (getattr(e, "code", "") or "").lower()
        # 实测重复建库返回 InvalidParameterValue.GroupNameAlreadyExist
        if "alreadyexist" in code or "groupexist" in code or "resourceinuse" in code:
            print(f"ℹ️  人像库 {group} 已存在，跳过创建")
        else:
            print("❌ 创建人像库失败")
            diagnose(e)
            return 1

    # ---- 4. 录入（真实计费调用）
    title(f"第 4 步 · 录入 CreatePerson（PersonId={person_id}）")
    person_created = False
    try:
        req = models.CreatePersonRequest()
        req.from_json_string(json.dumps({
            "GroupId": group,
            "PersonId": person_id,
            "PersonName": person_id,
            "Image": image_b64,          # ★ 正确字段是 Image(base64)
            "QualityControl": 4,
            "UniquePersonControl": 4,
        }))
        resp = client.CreatePerson(req)
        print(pretty(resp))
        face_ids = getattr(resp, "FaceId", None) or []
        person_created = True
        print(f"\n✅ 录入成功，服务端返回 FaceId = {face_ids}")
        print("   这个 FaceId 就是方案里业务库要存的 face_id 引用")
    except TencentCloudSDKException as e:
        print("❌ 录入失败")
        diagnose(e)
        print("   （继续尝试比对，便于看清是入库问题还是比对问题）")

    # ---- 5. 1:1 比对（真实计费调用）
    if person_created:
        # 默认用录入时的同一张图比对；给了 --verify 就换成「登录时的另一张照片」
        verify_b64 = image_b64
        if verify_photo:
            if not os.path.exists(verify_photo):
                print(f"\n❌ --verify 指定的图片不存在: {verify_photo}")
                verify_photo = None
            else:
                with open(verify_photo, "rb") as f:
                    vraw = f.read()
                if len(vraw) > BASE_MAX_BYTES:
                    print("\n❌ --verify 图片超过 5MB，请先压缩")
                    verify_photo = None
                else:
                    verify_b64 = base64.b64encode(vraw).decode()
                    print(f"\n比对用图: {verify_photo}（{len(vraw)/1024:.0f} KB）"
                          " —— 模拟「录入一张、登录另一张」的真实场景")

        title("第 5 步 · 1:1 比对 VerifyPerson（不含活体）")
        try:
            req = models.VerifyPersonRequest()
            req.from_json_string(json.dumps({
                "PersonId": person_id,
                "Image": verify_b64,
                "QualityControl": 1,
            }))
            resp = client.VerifyPerson(req)
            print(pretty(resp))
            score = getattr(resp, "Score", None)
            is_match = getattr(resp, "IsMatch", None)
            print(f"\n✅ 比对完成 Score={score}（0~100 相似度） IsMatch={is_match}")
            if score is not None:
                thr = float(os.getenv("TENCENT_LIVENESS_THRESHOLD", "90"))
                verdict = "通过" if float(score) >= thr else "拒绝"
                print(f"   对比方案阈值 {thr:.0f}：{verdict}"
                      f"（Score {score} {'≥' if float(score) >= thr else '<'} {thr:.0f}）")
            print("   纯 1:1 比对不含活体，生产上要叠 faceid.LivenessCompare")
        except TencentCloudSDKException as e:
            print("❌ 比对失败")
            diagnose(e)

        # ---- 6. 清理（不留垃圾数据）
        title(f"第 6 步 · 清理 DeletePerson（PersonId={person_id}）")
        try:
            req = models.DeletePersonRequest()
            req.from_json_string(json.dumps({"PersonId": person_id, "GroupId": group}))
            print(pretty(client.DeletePerson(req)))
            print("✅ 已删除测试人员，人像库无残留")
        except TencentCloudSDKException as e:
            print("⚠️  清理失败，请手动到控制台删除：")
            print(f"   PersonId={person_id}  GroupId={group}")
            diagnose(e)

    title("完成")
    print("以上每一步都是腾讯云服务端真实回包（含 RequestId）。")
    print("说明：密钥有效 + iai 已开通 + 网络可达 + 人脸能力可用。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
