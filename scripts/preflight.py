"""启动前体检：依赖 / 密钥 / 端口 / .env 格式。

为什么单独做一个脚本
--------------------
`start.bat` 和 `start.sh` 各自维护一份检查逻辑，已经漂移了：
bat 漏了 requests 检查，两个脚本都没有 pycryptodome 检查。
本轮引入「基准照加密」后，缺 pycryptodome 会在 `import` 阶段直接抛
ImportError，用户看到一屏 traceback，却不知道只是少装了一个包。

把检查集中到这里，两个启动器只负责调用，就不会再漂移。

检查项
------
1. `.env` 是否存在、是否混入了裸 LF（cmd 的 for/f 会解析失败）
2. 核心依赖：fastapi / uvicorn / python-multipart / pycryptodome / pillow
3. provider 依赖：tencentcloud（腾讯）、requests（百度 / 微信）
4. `FACE_REF_IMAGE_KEY`：腾讯路径必需，缺失时自动生成并写回 .env
5. 端口占用、data 目录可写

用法
----
    python scripts/preflight.py              # 只检查
    python scripts/preflight.py --install    # 缺什么装什么
    python scripts/preflight.py --no-genkey  # 不自动生成密钥（生产环境用 KMS 注入时）

退出码：0 = 可以启动；1 = 有硬性阻塞
"""
from __future__ import annotations

import argparse
import base64
import importlib.util
import os
import socket
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
LAUNCH_ENV = ROOT / "data" / ".launch.env"
DATA_DIR = ROOT / "data"

# 需要一张基准照入库的 provider —— 只有这些路径强制要求加密密钥
NEEDS_REF_IMAGE_KEY = {"tencent"}

# (导入名, pip 包名, 展示名, 指定索引源)
#
# pycryptodome 为什么要指定源：这台机器上清华镜像对 pip 的请求返回
# `HTTP 403`（curl 同一 URL 却是 200，是 UA/风控层面的拦截），
# pip 把 403 当成「没有可用版本」，于是报 "from versions: none" —— 极具误导性。
# 阿里云镜像实测 2MB/5 秒，官方源在这台机器上只有 11KB/s，所以优先阿里云。
ALIYUN_INDEX = "https://mirrors.aliyun.com/pypi/simple/"
OFFICIAL_INDEX = "https://pypi.org/simple"

CORE_DEPS = [
    ("fastapi", "fastapi", "FastAPI", None),
    ("uvicorn", "uvicorn[standard]", "Uvicorn", None),
    ("multipart", "python-multipart", "python-multipart", None),
    ("Crypto", "pycryptodome", "pycryptodome（基准照加密）", ALIYUN_INDEX),
    ("PIL", "pillow", "Pillow（基准照压缩）", None),
]

TENCENT_DEPS = [
    ("tencentcloud.faceid", "tencentcloud-sdk-python-faceid", "腾讯云 faceid", ALIYUN_INDEX),
    ("tencentcloud.iai", "tencentcloud-sdk-python-iai", "腾讯云 iai", ALIYUN_INDEX),
    ("tencentcloud.common", "tencentcloud-sdk-python-common", "腾讯云 common", ALIYUN_INDEX),
]

OK = "[ OK ]"
WARN = "[WARN]"
FAIL = "[FAIL]"


def _load_env_module():
    """按文件路径直接加载 face/env.py。

    不能写 `from face.env import load_env`：那会先执行 face/__init__.py，
    进而 import providers，在依赖缺失时反而先崩在这里——体检就失去意义了。
    """
    spec = importlib.util.spec_from_file_location("_face_env_probe", ROOT / "face" / "env.py")
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _pip_install(packages: list[str], index: str | None = None) -> bool:
    cmd = [sys.executable, "-m", "pip", "install"]
    if index:
        cmd += ["-i", index]
    cmd += packages
    print(f"       -> {' '.join(cmd[2:])}")
    return subprocess.call(cmd) == 0


# ------------------------------------------------------------------ .env


def check_env_file(fix_newlines: bool) -> tuple[bool, str]:
    """检查 .env 是否存在、换行符是否会让 cmd 的 for/f 解析失败。"""
    if not ENV_PATH.exists():
        return True, f"{WARN} 未找到 .env，将使用默认值（FACE_PROVIDER=mock）"

    raw = ENV_PATH.read_bytes()
    crlf = raw.count(b"\r\n")
    bare_lf = raw.count(b"\n") - crlf

    if bare_lf == 0:
        return True, f"{OK} .env 格式正常（{crlf} 行，CRLF）"

    if fix_newlines:
        fixed = raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        ENV_PATH.write_bytes(fixed)
        return True, f"{OK} .env 有 {bare_lf} 处裸 LF，已转为 CRLF"

    # 不阻断：api/main.py 用 Python 自己 load_env()，能正确读 LF 文件。
    # 但 start.bat 里的 for/f 会读错，所以强烈建议修。
    return True, (
        f"{WARN} .env 有 {bare_lf} 处裸 LF 换行，.bat 的 for/f 会解析失败"
        f"（服务本身不受影响）。加 --fix-newlines 可自动修正"
    )


def ensure_ref_image_key(provider: str, auto_genkey: bool) -> tuple[bool, str]:
    """腾讯路径必须要密钥，否则录入时 seal_image 抛 CryptoConfigError -> 500。"""
    raw = (os.getenv("FACE_REF_IMAGE_KEY") or "").strip()

    if raw:
        try:
            key = base64.b64decode(raw, validate=True)
        except Exception:  # noqa: BLE001
            return False, f"{FAIL} FACE_REF_IMAGE_KEY 不是合法 base64，请重新生成"
        if len(key) != 32:
            return False, f"{FAIL} FACE_REF_IMAGE_KEY 必须是 32 字节，当前 {len(key)} 字节"
        return True, f"{OK} 基准照加密密钥已配置（AES-256-GCM）"

    if provider not in NEEDS_REF_IMAGE_KEY:
        return True, f"{OK} 当前 provider 无需基准照密钥（{provider}）"

    if not auto_genkey:
        return False, (
            f"{FAIL} 缺少 FACE_REF_IMAGE_KEY，{provider} 路径的录入会失败。\n"
            f"       手动生成：python -m face.crypto --genkey"
        )

    new_key = base64.b64encode(os.urandom(32)).decode()
    try:
        _append_env(
            "FACE_REF_IMAGE_KEY",
            new_key,
            "# AES-256-GCM key for face reference images. Losing it makes stored"
            " images undecryptable - back it up.",
        )
    except OSError as exc:
        return False, f"{FAIL} 生成密钥后写入 .env 失败：{exc}"

    os.environ["FACE_REF_IMAGE_KEY"] = new_key
    return True, f"{OK} 未找到密钥，已自动生成并写入 .env（请备份：备份 .env 或单独保管该行）"


def _append_env(key: str, value: str, comment: str = "") -> None:
    """追加写入 .env，统一用 CRLF，保证 cmd 与 Python 都能读。"""
    lines = []
    if ENV_PATH.exists() and ENV_PATH.stat().st_size > 0:
        tail = ENV_PATH.read_bytes()
        if not tail.endswith(b"\n"):
            lines.append("")
    if comment:
        lines.append(comment)
    lines.append(f"{key}={value}")

    with ENV_PATH.open("ab") as f:
        for line in lines:
            f.write(line.encode("utf-8") + b"\r\n")


# ------------------------------------------------------------------ 依赖


def _install_one(pkg: str, index: str | None = None) -> bool:
    """装一个包，带源回退。

    指定了源（pycryptodome / 腾讯 SDK）就先试它，失败直接退到官方源——
    不再回头试默认镜像：默认镜像正是会 403 的那个，多试一次只是让用户多等。
    没指定源就尊重用户的 pip 配置，失败再退官方源。
    """
    if index:
        if _pip_install([pkg], index=index):
            return True
        print(f"       -> {index} 失败，改用官方源重试")
        return _pip_install([pkg], index=OFFICIAL_INDEX)

    # 先尊重用户配的镜像；它挂了再依次退阿里云、官方源。
    # 阿里云排在官方源前面是因为实测快 30 倍以上（5s vs 176s 拉 2MB）。
    if _pip_install([pkg]):
        return True
    print("       -> 默认镜像不可用，改用阿里云镜像重试")
    if _pip_install([pkg], index=ALIYUN_INDEX):
        return True
    print("       -> 阿里云也没有，改用官方源")
    return _pip_install([pkg], index=OFFICIAL_INDEX)


def _out(line: str, cont: bool = False) -> None:
    """体检报告的一行；cont=True 表示续行，缩进对齐到文字起始处。"""
    print(("            " + line) if cont else f" 依赖       {line}")


def check_deps(provider: str, do_install: bool) -> bool:
    """边检查边输出，返回是否就绪。

    以前是「先收集成列表、最后统一打印」，结果 pip 的实时安装日志
    全跑到了「缺少哪些包」之前——用户第一眼看到一堆下载噪音，反而看不到结论。
    """
    core_missing = [d for d in CORE_DEPS if not _has_module(d[0])]

    if not core_missing:
        _out(f"{OK} 核心依赖齐全（含 pycryptodome / Pillow）")
    else:
        _out(f"{WARN} 缺少核心依赖：{'、'.join(d[2] for d in core_missing)}")
        if not do_install:
            _out(f"修复：{sys.executable} -m pip install -r requirements.txt", cont=True)
            _out(f"pycryptodome 在清华镜像被 403，需加 -i {ALIYUN_INDEX}", cont=True)
            return False

        failed = []
        for _module, pkg, _label, index in core_missing:
            if not _install_one(pkg, index):
                failed.append(pkg)
        if failed:
            _out(f"{FAIL} 安装失败：{'、'.join(failed)}")
            _out(f"当前解释器：{sys.executable}", cont=True)
            _out("手动执行：", cont=True)
            _out(f"{sys.executable} -m pip install -i {ALIYUN_INDEX} {' '.join(failed)}", cont=True)
            return False

        # 刚装进 user site 的包，当前进程的 sys.path 可能还没包含它。
        # 这不算失败，但不能放行启动——import 会崩，让用户重跑一次。
        still = [d[2] for d in core_missing if not _has_module(d[0])]
        if still:
            _out(f"{WARN} 已安装，但当前进程还看不到：{'、'.join(still)}")
            _out("装到了 user site，重新运行一次 start.bat 即可生效", cont=True)
            return False
        _out(f"{OK} 安装完成")

    if provider == "tencent":
        missing = [d for d in TENCENT_DEPS if not _has_module(d[0])]
        if not missing:
            _out(f"{OK} 腾讯云 SDK 齐全")
            return True

        _out(f"{WARN} 缺少腾讯云 SDK：{'、'.join(d[2] for d in missing)}")
        if not do_install:
            _out("修复：加上 --install，或按 requirements.txt 手动安装", cont=True)
            return False

        failed = []
        for _module, pkg, _label, idx in missing:
            if not _install_one(pkg, idx):
                failed.append(pkg)
        if failed or [d for d in missing if not _has_module(d[0])]:
            _out(f"{FAIL} 腾讯云 SDK 安装失败（清华镜像没有，需走阿里云/官方源）")
            _out(
                f"{sys.executable} -m pip install -i {ALIYUN_INDEX}"
                f" {' '.join(p for _m, p, _d, _i in missing)}",
                cont=True,
            )
            return False
        _out(f"{OK} 腾讯云 SDK 安装完成")
        return True

    if provider in ("baidu", "wechat"):
        if _has_module("requests"):
            _out(f"{OK} requests 齐全（{provider} 路径）")
        elif do_install and _install_one("requests>=2.31.0"):
            _out(f"{OK} requests 安装完成")
        else:
            _out(f"{FAIL} 缺少 requests（{provider} 路径需要）")
            return False

    return True


# ------------------------------------------------------------------ 端口


def port_in_use(port: int) -> bool:
    """用 bind 试探，而不是 connect。

    connect 探测有个坑：对方 listen backlog 满了会返回失败，被误判成「端口空闲」，
    然后 uvicorn 启动时才报 EADDRINUSE——用户看到的是一段莫名其妙的 traceback。
    bind 到已被监听的端口必然失败（Windows 10048 / Linux EADDRINUSE），语义明确。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def find_free_port(preferred: int) -> int:
    if not port_in_use(preferred):
        return preferred
    for p in range(preferred + 1, preferred + 20):
        if not port_in_use(p):
            return p
    return preferred


def write_launch_env(provider: str, port: int) -> None:
    """给 start.bat 读的小文件：纯 ASCII、无注释、CRLF，for/f 解析不会出错。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    content = f"FACE_PROVIDER={provider}\r\nPORT={port}\r\n"
    LAUNCH_ENV.write_bytes(content.encode("ascii"))


# ------------------------------------------------------------------ main


def main() -> int:
    parser = argparse.ArgumentParser(description="人脸登录 Demo 启动前体检")
    parser.add_argument("--install", action="store_true", help="缺失依赖自动安装")
    parser.add_argument("--no-genkey", action="store_true", help="不要自动生成加密密钥")
    parser.add_argument("--fix-newlines", action="store_true", help="把 .env 的裸 LF 转成 CRLF")
    parser.add_argument("--strict-port", action="store_true",
                        help="端口被占用时直接失败，而不是自动换端口")
    args = parser.parse_args()

    env_mod = _load_env_module()
    if env_mod is None:
        print(f"{FAIL} 无法读取 face/env.py，项目结构可能不完整")
        return 1
    env_mod.load_env()

    provider = (os.getenv("FACE_PROVIDER") or "mock").strip().lower()
    port = int(os.getenv("PORT") or "8010")

    print("------------------------------------------------------------")
    print("  启动前体检")
    print("------------------------------------------------------------")

    blocked = False

    # 先亮解释器：机器上常有多个 Python，装到哪个、用哪个，是排查
    # 「明明装了却说找不到」的第一现场信息。
    print(f" 解释器     Python {sys.version.split()[0]}  {sys.executable}")

    ok, msg = check_env_file(args.fix_newlines)
    print(f" .env       {msg}")

    if not check_deps(provider, args.install):
        blocked = True

    ok, msg = ensure_ref_image_key(provider, auto_genkey=not args.no_genkey)
    print(f" 加密       {msg}")
    if not ok:
        blocked = True

    if port_in_use(port):
        if args.strict_port:
            print(f" 端口       {FAIL} {port} 已被占用（--strict-port）")
            blocked = True
        else:
            new_port = find_free_port(port)
            print(f" 端口       {WARN} {port} 被占用，改用 {new_port}")
            port = new_port
    else:
        print(f" 端口       {OK} {port} 可用")

    db = DATA_DIR / "face.db"
    if db.exists():
        size = db.stat().st_size
        print(f" 数据库     {OK} data/face.db（{size / 1024:.0f} KB）")
    else:
        print(f" 数据库     {WARN} 首次启动，将新建 data/face.db")

    print(f" 服务商     {OK} {provider}")
    print("------------------------------------------------------------")

    if blocked:
        print(f"{FAIL} 存在阻塞项，已停止启动。按上面提示处理后重试。")
        return 1

    try:
        write_launch_env(provider, port)
    except OSError as exc:
        print(f"{WARN} 无法写 data/.launch.env（不影响 Python 启动）：{exc}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
