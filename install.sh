#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="${BILI_CLIPPER_VENV:-$ROOT_DIR/.venv}"
PY_BIN="${PYTHON_BIN:-python3}"

echo "=== bili-clipper 环境初始化 ==="
echo "项目根目录: $ROOT_DIR"

for cmd in "$PY_BIN" ffmpeg ffprobe; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: 缺少必要依赖 '$cmd'，请先安装并加入 PATH。" >&2
    exit 1
  fi
done

"$PY_BIN" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' || {
  echo "ERROR: 需要 Python 3.10+（推荐 3.11）。" >&2
  exit 1
}

if ! command -v rclone >/dev/null 2>&1 && [ ! -x "$ROOT_DIR/bin/rclone" ]; then
  echo "WARN: 未检测到 rclone（阶段 7 上传 Google Drive 与门户发布需要 rclone >= 1.65）。"
fi

if [ ! -d "$VENV_DIR" ]; then
  echo "创建虚拟环境: $VENV_DIR"
  "$PY_BIN" -m venv "$VENV_DIR"
fi

"$VENV_DIR/bin/python" -m pip install -U pip setuptools wheel
echo "安装基础 Python 依赖（PyTorch 请按本机 CPU/CUDA 需求参照 requirements.txt 注释提前或随后安装）..."
"$VENV_DIR/bin/python" -m pip install -r "$ROOT_DIR/requirements.txt"

mkdir -p "$ROOT_DIR/jobs" "$ROOT_DIR/logs" "$ROOT_DIR/portal" "$ROOT_DIR/assets" "$ROOT_DIR/models" "$ROOT_DIR/.secrets"
chmod 700 "$ROOT_DIR/.secrets"
chmod +x "$ROOT_DIR/bin/bili-clipper" "$ROOT_DIR/ops/"*.sh

if [ ! -f "$ROOT_DIR/.env" ] && [ -f "$ROOT_DIR/.env.example" ]; then
  cp "$ROOT_DIR/.env.example" "$ROOT_DIR/.env"
  echo "已生成默认配置文件: $ROOT_DIR/.env（请按需编辑）"
fi

if [ ! -f "$ROOT_DIR/portal/streamers.json" ] && [ -f "$ROOT_DIR/config/streamers.example.json" ]; then
  echo "提示: 可使用 'bili-clipper site-portal add-streamer --uid <UID> --name <名称>' 添加监控主播。"
fi

echo ""
echo "=== 初始化完成 ==="
echo "建议将 CLI 链接至全局路径（可选）："
echo "  sudo ln -sf \"$ROOT_DIR/bin/bili-clipper\" /usr/local/bin/bili-clipper"
echo ""
echo "后续准备："
echo "  1. 安装 PyTorch（CPU 或 CUDA 版本）与离线模型 Qwen3-ASR-0.6B 至 $ROOT_DIR/models/Qwen3-ASR-0.6B"
echo "  2. 如需声学初筛，将 YamNet_batch.onnx 放入 $ROOT_DIR/assets/YamNet_batch.onnx"
echo "  3. 执行 bili-clipper login-qr 完成 B 站扫码登录，执行 bili-clipper upload setup 完成 Google Drive 授权"
