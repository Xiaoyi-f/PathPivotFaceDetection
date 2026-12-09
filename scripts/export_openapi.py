"""导出 OpenAPI（俗称 Swagger）描述文件。

不启动服务、不联网，直接读取 FastAPI 应用的路由表生成规范文件。

用法：
    python scripts/export_openapi.py                  # 生成 docs/openapi.json + docs/openapi.yaml
    python scripts/export_openapi.py --public         # 额外去掉内部端点（demo/seed、debug/selfcheck）
    python scripts/export_openapi.py --out api.json --no-yaml
"""

from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 生产环境不该出现在对外文档里的端点
INTERNAL_PATHS = (
    "/api/v1/demo/seed",
    "/api/v1/debug/selfcheck",
)


def _rename_body_schemas(spec: dict) -> dict:
    """把 FastAPI 自动生成的 `Body_bind_api_v1_face_bind_post` 改成 `FaceBindForm`。

    这些名字只出现在文档里，不影响运行时。FastAPI 因为端点用 Form/File 传参，
    只能按「函数名 + 路径」造名字，对读文档的人毫无信息量。
    """
    mapping: dict[str, str] = {}
    for path, ops in spec.get("paths", {}).items():
        for op in ops.values():
            if not isinstance(op, dict):
                continue
            for media in op.get("requestBody", {}).get("content", {}).values():
                ref = media.get("schema", {}).get("$ref", "")
                if not ref.startswith("#/components/schemas/Body_"):
                    continue
                old = ref.split("/")[-1]
                segs = [p for p in path.split("/") if p and p not in ("api", "v1")]
                new = "".join(s.capitalize() for s in segs) + "Form"
                if old != new:
                    mapping[old] = new

    if not mapping:
        return spec

    schemas = spec.get("components", {}).get("schemas", {})
    for old, new in mapping.items():
        if old in schemas:
            schema = schemas.pop(old)
            schema["title"] = new  # 否则 Swagger UI 里仍显示旧名字
            schemas[new] = schema

    # $ref 是纯字符串，整体替换最稳妥（递归改结构容易漏）
    raw = json.dumps(spec, ensure_ascii=False)
    for old, new in mapping.items():
        raw = raw.replace(f"#/components/schemas/{old}", f"#/components/schemas/{new}")
    return json.loads(raw)


def build_spec(drop_internal: bool, rename: bool) -> dict:
    # 延迟导入：让 --help 不依赖 .env 与依赖安装情况
    from api.main import app

    spec = app.openapi()

    if drop_internal:
        for p in INTERNAL_PATHS:
            spec["paths"].pop(p, None)

    if rename:
        spec = _rename_body_schemas(spec)

    spec.setdefault("info", {})["description"] = (
        "人脸登录子系统（景枢知途 · 求职者端）。\n\n"
        "错误约定：\n"
        "- 业务失败返回 HTTP 200，body 为 {ok:false, stage, error_code, message}；\n"
        "- 参数/鉴权失败返回 HTTP 4xx，body 为 {detail}；\n"
        "- 参数校验失败返回 HTTP 422，body 带 error_code=INVALID_PARAM。\n\n"
        "字段级说明（保留期、错误码全表、各 provider 差异）见 docs/API.md。"
    )
    spec["servers"] = [
        {"url": "http://127.0.0.1:8010", "description": "本机开发"},
    ]
    spec["tags"] = [
        {"name": "认证", "description": "注册、密码登录、会话与注销"},
        {"name": "同意", "description": "单独同意的授予、撤回与状态查询（合规留痕）"},
        {"name": "人脸", "description": "录入、解绑与刷脸登录；业务失败返回 200 + ok:false"},
        {"name": "运维", "description": "健康检查、连通性自检、演示账号"},
        {"name": "页面", "description": "直接返回 HTML 的页面路由"},
    ]
    return spec


def main() -> int:
    ap = argparse.ArgumentParser(description="导出 OpenAPI 规范文件")
    ap.add_argument("--out", default=os.path.join(ROOT, "docs", "openapi.json"),
                    help="JSON 输出路径（默认 docs/openapi.json）")
    ap.add_argument("--public", action="store_true",
                    help="去掉 /api/v1/demo/seed 与 /api/v1/debug/selfcheck")
    ap.add_argument("--no-rename", action="store_true",
                    help="保留 FastAPI 原始 schema 名（Body_xxx_...），便于与 /openapi.json 对照")
    ap.add_argument("--no-yaml", action="store_true", help="不生成同名 .yaml")
    args = ap.parse_args()

    spec = build_spec(args.public, rename=not args.no_rename)

    out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        json.dump(spec, f, ensure_ascii=False, indent=2)
        f.write("\n")

    paths = len(spec.get("paths", {}))
    schemas = len(spec.get("components", {}).get("schemas", {}))
    print(f"[ok] {out}  ({os.path.getsize(out):,} B, {paths} 个路径, {schemas} 个 schema)")

    if not args.no_yaml:
        try:
            import yaml
        except ImportError:
            print("[skip] 未安装 pyyaml，只输出 JSON")
        else:
            yaml_path = os.path.splitext(out)[0] + ".yaml"
            with open(yaml_path, "w", encoding="utf-8", newline="\n") as f:
                yaml.safe_dump(spec, f, allow_unicode=True, sort_keys=False,
                               default_flow_style=False, width=200)
            print(f"[ok] {yaml_path}  ({os.path.getsize(yaml_path):,} B)")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
