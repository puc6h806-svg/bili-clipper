#!/usr/bin/env python3
"""可选辅助：使用 YamNet ONNX（CPU）对 audio.wav 进行音乐/歌声声学初筛。

结果仅供辅助定位音乐/唱歌线索，不能替代上下文阅读与人耳复核。
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import time
from pathlib import Path

os.environ.setdefault("OMP_NUM_THREADS", "4")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")

import numpy as np
import onnxruntime as ort
import soundfile as sf
from numpy.lib.stride_tricks import sliding_window_view

from _paths import get_root

ROOT = get_root()
ASSETS = ROOT / "assets"
CONFIG_DIR = ROOT / "config"
KEEP_CLASSES = np.array([0, 1, 2, 3, 4, 5, 10, 13, 16, 18, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 35, 65, 132, 133, 211, 212, 213, 234, 249, 255, 259, 262, 267, 281, 494])
HOP = 7680
WIN = 15600
SR = 16000


def build_mel_filters() -> tuple[np.ndarray, np.ndarray]:
    hann = np.hanning(401)[:-1]
    mel = lambda f: 1127 * np.log1p(f / 700)
    edges = np.linspace(mel(125), mel(7500), 66)
    freq = mel(np.arange(257) * SR / 512)[:, None]
    filters = np.maximum(
        0,
        np.minimum((freq - edges[:-2]) / (edges[1:-1] - edges[:-2]), (edges[2:] - freq) / (edges[2:] - edges[1:-1])),
    )
    filters[0] = 0
    return hann, filters


def extract_features(x: np.ndarray, n: int, hann: np.ndarray, filters: np.ndarray) -> np.ndarray:
    x = np.pad(x, (0, max(0, (n - 1) * HOP + WIN - len(x))))
    frames = sliding_window_view(x, 400)[::160]
    spec = np.log(np.abs(np.fft.rfft(frames * hann, n=512, axis=-1)) @ filters + 0.001)
    v = sliding_window_view(spec, 96, axis=0)[::48][:n].transpose(0, 2, 1)
    return np.ascontiguousarray(v[:, None], dtype="float32")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="YamNet ONNX 声学辅助初筛（音乐/歌声/说话）")
    ap.add_argument("job_dir")
    ap.add_argument("recording", nargs="?")
    args = ap.parse_args(argv)

    job = Path(args.job_dir).resolve()
    model_path = ASSETS / "YamNet_batch.onnx"
    if not model_path.is_file():
        raise FileNotFoundError(f"未找到 YamNet 模型文件：{model_path}。请参见 README 下载 YamNet_batch.onnx 至 assets/ 目录。")
    map_path = ASSETS / "yamnet_class_map.csv"
    if not map_path.is_file():
        map_path = CONFIG_DIR / "yamnet_class_map.csv"
    receipt_path = ASSETS / "yamnet_model_receipt.json"
    if not receipt_path.is_file():
        receipt_path = CONFIG_DIR / "yamnet_model_receipt.json"

    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256(model_path.read_bytes()).hexdigest()
    if actual_sha != receipt["batch_model_sha256"]:
        raise AssertionError(f"YamNet SHA256 校验失败：{actual_sha}")

    labels = [r["display_name"] for r in csv.DictReader(map_path.open(encoding="utf-8"))]
    so = ort.SessionOptions()
    so.intra_op_num_threads = min(4, os.cpu_count() or 4)
    so.inter_op_num_threads = 1
    so.log_severity_level = 3
    sess = ort.InferenceSession(str(model_path), so, providers=["CPUExecutionProvider"])
    hann, filters = build_mel_filters()

    plan = json.loads((job / "public_plan.json").read_text(encoding="utf-8"))
    targets = [args.recording] if args.recording else [e["name"] for e in plan["entries"]]
    for name in targets:
        adir = job / "analysis" / name
        wav = adir / "audio.wav"
        dest = adir / "yamnet_scores.npz"
        if not wav.is_file():
            print("SKIP_NO_WAV", name)
            continue
        t0 = time.monotonic()
        with sf.SoundFile(str(wav)) as f:
            if f.samplerate != SR or f.channels != 1:
                raise AssertionError(f"音频格式不符：{f.samplerate}, ch={f.channels}")
            n_samples = len(f)
            dur = n_samples / SR
            n_win = max(1, int(np.ceil((n_samples - WIN) / HOP)) + 1)
            times = np.arange(n_win) * HOP / SR
            scores = np.empty((n_win, len(KEEP_CLASSES)), np.float32)
            top = np.empty((n_win, 3), np.int16)
            for i in range(0, n_win, 64):
                cnt = min(64, n_win - i)
                f.seek(i * HOP)
                x = f.read((cnt - 1) * HOP + WIN, dtype="float32")
                res = sess.run(None, {"audio": extract_features(x, cnt, hann, filters)})[0]
                scores[i : i + cnt] = res[:, KEEP_CLASSES]
                top[i : i + cnt] = np.argsort(res, axis=1)[:, -3:][:, ::-1]
        np.savez_compressed(dest, scores=scores, top=top, starts=times, classes=KEEP_CLASSES, labels=np.array(labels), duration=dur)
        print(f"ACOUSTIC_DONE {name} windows={n_win} elapsed={time.monotonic() - t0:.2f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
