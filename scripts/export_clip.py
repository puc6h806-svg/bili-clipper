#!/usr/bin/env python3
"""阶段 7：按确认的原片起止时间在服务器精确剪辑指定片段，并做音画与哈希校验。

避免在用户仅需要局部片段时传输整场几十 GB 原片。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import subprocess
from pathlib import Path

import numpy as np

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))


def parse_time(val: str) -> float:
    val = val.strip()
    if ":" not in val:
        return float(val)
    parts = [float(p) for p in val.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError(f"无法解析时间：{val}")


def sample_audio(path: Path, point: float) -> np.ndarray:
    raw = subprocess.check_output(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{point:.3f}",
            "-i", str(path), "-t", "2", "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "-",
        ]
    )
    return np.frombuffer(raw, dtype="<i2").astype(np.float64)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for blk in iter(lambda: f.read(1024 ** 2), b""):
            h.update(blk)
    return h.hexdigest()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="从服务器原片按原片时间精确剪切指定片段并做音画相关性校验")
    ap.add_argument("job_dir", help="任务目录")
    ap.add_argument("recording", help="场次名称（如 2026-11-16_2）")
    ap.add_argument("--start", required=True, help="开始时间（秒或 HH:MM:SS）")
    ap.add_argument("--end", required=True, help="结束时间（秒或 HH:MM:SS）")
    ap.add_argument("--name", default=None, help="输出片段文件名（不含扩展名）")
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preset", default="veryfast")
    args = ap.parse_args(argv)

    job = Path(args.job_dir).resolve()
    receipt = json.loads((job / "records" / args.recording / "download_receipt.json").read_text(encoding="utf-8"))
    src = Path(receipt["source"]["path"])
    st = src.stat()
    if (st.st_size, st.st_mtime_ns) != (receipt["source"]["size_bytes"], receipt["source"]["mtime_ns"]):
        raise AssertionError(f"原片在下载后发生变化：{src}")

    start = parse_time(args.start)
    end = parse_time(args.end)
    dur = end - start
    if not (0 <= start < end <= receipt["source"]["duration_sec"] + 0.05):
        raise ValueError(f"片段范围越界：{start}..{end}（原片时长 {receipt['source']['duration_sec']}s）")

    clips_dir = job / "reports" / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    stem = args.name or f"{args.recording}_{int(start)}_{int(end)}"
    clip = clips_dir / f"{stem}.mp4"
    partial = clip.with_suffix(".partial.mp4")
    if clip.exists() or partial.exists():
        raise FileExistsError(f"目标切片已存在：{clip}")

    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-n",
            "-ss", f"{start:.3f}", "-threads", "4", "-i", str(src), "-t", f"{dur:.3f}",
            "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "libx264", "-threads:v", "4", "-preset", args.preset, "-crf", str(args.crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(partial),
        ],
        check=True,
    )

    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(partial)],
            text=True,
        )
    )
    streams = {s["codec_type"]: s for s in probe["streams"]}
    if set(streams) != {"video", "audio"}:
        raise AssertionError(f"切片音视频流异常：{list(streams)}")
    for item in [*streams.values(), probe["format"]]:
        if abs(float(item["duration"]) - dur) >= 0.15:
            raise AssertionError(f"切片时长偏差过大：{item['duration']} vs {dur}")

    # 抽样校验切片与原片对应时刻的音频相关性（长于 4 秒时校三点，短片段校中点）
    offsets = [min(1.0, dur * 0.2), dur * 0.5, max(0.0, dur - 2.5)] if dur > 5.0 else [max(0.0, dur * 0.5 - 1.0)]
    correlations = []
    for off in offsets:
        orig = sample_audio(src, start + off)
        cut = sample_audio(partial, off)
        cnt = min(len(orig), len(cut))
        if cnt >= 4000 and np.std(orig[:cnt]) > 1e-6 and np.std(cut[:cnt]) > 1e-6:
            corr = float(np.corrcoef(orig[:cnt], cut[:cnt])[0, 1])
            correlations.append(round(corr, 4))
            if corr < 0.85:
                raise AssertionError(f"切片音轨与原片偏移点 {off}s 相关性过低：{corr}")

    partial.rename(clip)
    meta = {
        "recording": args.recording,
        "source_path": str(src),
        "source_sha256": receipt["sha256"],
        "clip_path": str(clip),
        "bytes": clip.stat().st_size,
        "sha256": sha256_file(clip),
        "start_sec": start,
        "end_sec": end,
        "duration_sec": float(probe["format"]["duration"]),
        "audio_correlations": correlations,
        "exported_at": datetime.datetime.now(TZ_CN).isoformat(),
    }
    clip.with_suffix(".receipt.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
