#!/usr/bin/env bash
# Face Login Demo v2 · 启动脚本（macOS / Linux / Git Bash）
#
# 检查逻辑全部交给 scripts/preflight.py，避免和 start.bat 漂移
# （之前两个脚本各写一份，bat 漏了 requests、两边都漏了 pycryptodome）。
set -e
cd "$(dirname "$0")"

python scripts/preflight.py --install --fix-newlines

# preflight 会写 data/.launch.env（纯 ASCII 的 KEY=VALUE）。
# 不用 source：那个文件是 CRLF，source 后 PORT 会变成 "8010\r"，
# uvicorn --port "8010\r" 直接失败。tr 掉 \r 最省事。
# 也不直接读 .env：注释、引号、LF/CRLF 混用都踩过坑。
FACE_PROVIDER="mock"
PORT="8010"
if [ -f data/.launch.env ]; then
  _p=$(sed -n 's/^FACE_PROVIDER=//p' data/.launch.env | tr -d '\r')
  _o=$(sed -n 's/^PORT=//p' data/.launch.env | tr -d '\r')
  [ -n "$_p" ] && FACE_PROVIDER="$_p"
  [ -n "$_o" ] && PORT="$_o"
fi

echo
echo "[2/2] FACE_PROVIDER=$FACE_PROVIDER  →  http://127.0.0.1:$PORT/"
export FACE_PROVIDER PORT
exec python -m uvicorn api.main:app --host 127.0.0.1 --port "$PORT" --reload
