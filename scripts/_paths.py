#!/usr/bin/env python3
"""bili-clipper 公共路径、环境变量与外部可执行文件解析。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_DEFAULT_ROOT = _SCRIPT_DIR.parent


def _load_dotenv_into_env(env_path: Path) -> None:
    if not env_path.is_file():
        return
    try:
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            os.environ.setdefault(key, val)
    except OSError:
        pass


_load_dotenv_into_env(_DEFAULT_ROOT / ".env")


def get_root() -> Path:
    """获取项目根目录，优先使用 BILI_CLIPPER_ROOT 环境变量。"""
    env_root = os.environ.get("BILI_CLIPPER_ROOT", "").strip()
    if env_root:
        root = Path(env_root).expanduser().resolve()
        _load_dotenv_into_env(root / ".env")
        return root
    return _DEFAULT_ROOT


def get_asr_model_dir(root: Path | None = None) -> Path:
    """解析本地离线 Qwen3-ASR 模型目录。"""
    env_model = os.environ.get("BILI_CLIPPER_ASR_MODEL", "").strip()
    if env_model:
        return Path(env_model).expanduser()
    base = root or get_root()
    direct = base / "models" / "Qwen3-ASR-0.6B"
    if direct.exists():
        return direct
    return base / "models" / "models" / "Qwen--Qwen3-ASR-0.6B" / "snapshots" / "master"


def find_rclone(root: Path | None = None) -> str:
    """定位可用的 rclone 可执行文件。"""
    base = root or get_root()
    candidates = [
        os.environ.get("RCLONE_BIN", "").strip(),
        shutil.which("rclone") or "",
        str(base / "bin" / "rclone"),
        str(base.parent / "bin" / "rclone"),
        "/usr/local/bin/rclone",
        str(Path.home() / "bin" / "rclone"),
    ]
    for item in candidates:
        if item and Path(item).is_file() and os.access(item, os.X_OK):
            return item
    raise FileNotFoundError(
        "未找到可执行 rclone。请安装至 PATH 或在 .env 中设置 RCLONE_BIN。"
    )


def find_bili_cli(root: Path | None = None) -> str:
    """定位可用的 bili-clipper CLI 入口。"""
    base = root or get_root()
    candidates = [
        os.environ.get("BILI_CLI_BIN", "").strip(),
        shutil.which("bili-clipper") or "",
        str(base / "bin" / "bili-clipper"),
        "/usr/local/bin/bili-clipper",
    ]
    for item in candidates:
        if item and Path(item).is_file() and os.access(item, os.X_OK):
            return item
    return str(base / "bin" / "bili-clipper")
