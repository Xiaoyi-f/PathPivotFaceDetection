"""
端到端自测（不需要浏览器、不需要摄像头）。

用法：
    cd face-python-sdk-demo
    python tests/selftest.py                 # 用当前 FACE_PROVIDER
    FACE_PROVIDER=tencent python tests/selftest.py   # 真实调用（会计费）

它直接调函数、走真实代码路径（不是打桩），因此：
- Mock 下验证的是「流程与阈值逻辑」；
- tencent 下发起的是「真实的云端调用」。

⚠️ 真实模式会用一段合成的小视频调用 LivenessCompare，很可能
   被判「活体未通过」——那是正常的（合成内容不是真人）。
   这个自检的意义是：证明 密钥/签名/开通状态/网络 全链路是通的，
   以及错误码能被正确翻译，而不是证明你的人脸能过。
"""
from __future__ import annotations

import os
import sys
import struct
import time
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from face.base import FaceErrorCode, cosine  # noqa: E402
from face.factory import create_face_service  # noqa: E402
from face.store import Store  # noqa: E402

PASS, FAIL, WARN = "✅", "❌", "⚠️ "
_results: list[tuple[bool, str]] = []


def check(cond: bool, label: str, extra: str = "") -> bool:
    mark = PASS if cond else FAIL
    print(f"  {mark} {label}" + (f"  — {extra}" if extra else ""))
    _results.append((cond, label))
    return cond


def make_png(seed: bytes, w: int = 240, h: int = 240) -> bytes:
    """生成一张确定性 PNG（同 seed 同字节）。"""
    raw = bytearray()
    for y in range(h):
        raw.append(0)  # filter type 0
        for x in range(w):
            i = (x * 7 + y * 13) % len(seed)
            raw += bytes((seed[i], (seed[i] * 3) % 256, (seed[i] * 7 + 60) % 256))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + chunk(b"IEND", b"")
    )


def main() -> int:
    provider = os.getenv("FACE_PROVIDER", "mock")
    print("=" * 62)
    print(f" Face Login Demo v2 · Selftest   provider = {provider}")
    print("=" * 62)

    # ---------- 1. 余弦相似度（纯数学，不依赖任何 provider） ----------
    print("\n[1] 余弦相似度正确性")
    check(abs(cosine([1, 0, 0], [1, 0, 0]) - 1.0) < 1e-9, "相同向量 = 1.0")
    check(abs(cosine([1, 0, 0], [0, 1, 0])) < 1e-9, "正交向量 = 0.0")
    check(abs(cosine([1, 0, 0], [-1, 0, 0]) + 1.0) < 1e-9, "反向向量 = -1.0")
    check(cosine([], [1.0]) == 0.0, "空向量不崩溃，返回 0")
    check(cosine([1.0, 2.0], [1.0]) == 0.0, "维度不一致返回 0")

    # ---------- 2. 构造 provider ----------
    print("\n[2] 构造 provider")
    try:
        svc = create_face_service(provider)
        check(True, f"create_face_service('{provider}') 成功",
              f"local_vector={svc.supports_local_vector}, "
              f"hosting={svc.supports_template_hosting}, "
              f"merged={svc.supports_liveness_compare}")
    except Exception as e:  # noqa: BLE001
        check(False, "构造 provider", str(e))
        print(f"\n  {WARN}真实模式需要 TENCENT_SECRET_ID / TENCENT_SECRET_KEY 环境变量")
        return _summary()

    # ---------- 3. 合并调用（活体 + 比对一次） ----------
    print("\n[3] 核心：活体 + 比对 合并为一次调用")
    # Mock 约定：媒体载荷里的第一段标志性 ASCII 词表示「谁」（personA / personB）。
    # 真实场景由人脸模型自动区分同一张脸，Mock 只能靠这个约定。
    img_a = make_png(b"personA")
    img_a2 = make_png(b"personA")      # 同一个人、另一帧
    img_b = make_png(b"personB")       # 另一个人

    t0 = time.time()
    r = svc.liveness_and_compare(img_a2, img_a)
    dt = (time.time() - t0) * 1000
    check(isinstance(r.matched, bool), "liveness_and_compare 返回 CompareResult",
          f"matched={r.matched} code={r.error_code.value} sim={r.similarity} {dt:.0f}ms")

    if provider == "mock":
        check(r.matched is True, "Mock：同一人 -> 通过", f"sim={r.similarity}")
        check(0.9 < r.similarity <= 1.0, "同人相似度接近但不等于 1.0（更贴近真实分布）")
        r2 = svc.liveness_and_compare(img_b, img_a)
        check(r2.matched is False, "Mock：不同人 -> 拒绝", f"sim={r2.similarity} code={r2.error_code.value}")
        check(r2.error_code is FaceErrorCode.NOT_MATCH, "异人错误码 = NOT_MATCH")

    spoof = b"spoof_attack_video" + b"\x00" * 64
    r3 = svc.liveness_and_compare(spoof, img_a)
    if provider == "mock":
        check(r3.error_code is FaceErrorCode.LIVENESS_FAIL, "Mock：spoof -> LIVENESS_FAIL")
    else:
        check(
            r3.error_code in {FaceErrorCode.LIVENESS_FAIL, FaceErrorCode.SERVICE_ERROR,
                              FaceErrorCode.UNAUTHORIZED, FaceErrorCode.INVALID_PARAM},
            "真实模式：非法视频被明确拒绝（不是静默通过）",
            f"code={r3.error_code.value}",
        )

    # ---------- 4. verify_capture 的 dispatch 逻辑 ----------
    print("\n[4] verify_capture 选路与参数校验")
    d = svc.verify_capture(img_a2, user_id="u1")
    check(d["error_code"] == "INVALID_PARAM" and d["stage"] == "dispatch",
          "托管路径缺基准照 -> INVALID_PARAM（v1 的坑已被拦住）",
          f"stage={d['stage']}")
    d2 = svc.verify_capture(img_a2)
    check(d2["error_code"] == "INVALID_PARAM", "既无 template 也无 user_id -> INVALID_PARAM")
    d3 = svc.verify_capture(img_a2, user_id="u1", reference_image=img_a)
    check("path" in d3 and d3["path"] == "merged_compare",
          "带基准照 -> 走 merged_compare（活体+比对合并一次调用）", f"ok={d3['ok']}")
    check("similarity" in d3, "verify_capture 回传 similarity（供审计，不进响应）")

    # ---------- 5. 存储层 ----------
    print("\n[5] SQLite 持久化")
    db = ROOT / "data" / f"selftest_{os.getpid()}.db"
    if db.exists():
        db.unlink()
    st = Store(db)
    st.create_user("u_test", "tester", "salt$deadbeef")
    check(st.get_user_by_username("tester") is not None, "用户可写入并读回")
    st.upsert_template("u_test", "tpl_x", "v1", provider, img_a)
    check(st.get_template("u_test").template_id == "tpl_x", "模板可写入并读回")
    check(st.get_ref_image("u_test") == img_a, "基准照可写入并读回")
    st.upsert_template("u_test", "tpl_y", "v2", provider, img_b)
    check(st.get_template("u_test").template_id == "tpl_y", "重复录入是 upsert 不是报错")
    st.audit("login", "u_test", provider, path="merged_compare",
             matched=True, error_code="OK", similarity=0.97, latency_ms=512)
    check(len(st.recent_audit(5)) == 1, "审计写入成功")
    check(st.delete_template("u_test") is True, "解绑删除成功")
    check(st.get_template("u_test") is None, "解绑后查询为空")
    st.close()
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass

    # ---------- 6. 真实模式自检 ----------
    if hasattr(svc, "selfcheck"):
        print("\n[6] Provider 自检（云端连通性）")
        info = svc.selfcheck()  # type: ignore[attr-defined]
        for k, v in info.get("checked", {}).items():
            ok = str(v).startswith("ok")
            check(ok, f"{k}: {v}" if not ok else f"{k}: 连通", "")

    return _summary()


def _summary() -> int:
    failed = [lbl for ok, lbl in _results if not ok]
    print("\n" + "=" * 62)
    print(f" 合计 {len(_results)} 项，通过 {len(_results) - len(failed)}，失败 {len(failed)}")
    if failed:
        print(" 失败项：")
        for f in failed:
            print("   -", f)
    print("=" * 62)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())