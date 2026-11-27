#!/usr/bin/env bash
# Face Login Demo v2 · 启动脚本（macOS / Linux / Git Bash）
set -e
cd "$(dirname "$0")"

if [ -f .env ]; then
  echo "[1/3] 载入 .env"
  set -a; . ./.env; set +a
fi
FACE_PROVIDER="${FACE_PROVIDER:-mock}"
PORT="${PORT:-8010}"

echo "[2/3] 检查依赖"
python -c "import fastapi, uvicorn, multipart" 2>/dev/null || \
  python -m pip install fastapi "uvicorn[standard]" python-multipart

if [ "$FACE_PROVIDER" = "tencent" ]; then
  python -c "import tencentcloud.faceid, tencentcloud.iai" 2>/dev/null || \
    python -m pip install -i https://pypi.org/simple \
      tencentcloud-sdk-python-common tencentcloud-sdk-python-faceid tencentcloud-sdk-python-iai
fi

# baidu / wechat 走 requests，缺了会在第一次调用时才报错，这里提前装
if [ "$FACE_PROVIDER" = "baidu" ] || [ "$FACE_PROVIDER" = "wechat" ]; then
  python -c "import requests" 2>/dev/null || python -m pip install "requests>=2.31.0"
fi

echo "[3/3] FACE_PROVIDER=$FACE_PROVIDER  →  http://127.0.0.1:$PORT/"
export FACE_PROVIDER PORT
exec python -m uvicorn api.main:app --host 127.0.0.1 --port "$PORT" --reload