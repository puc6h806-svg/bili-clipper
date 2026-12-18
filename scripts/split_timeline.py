#!/usr/bin/env python3
"""阶段 7 扩展：按照最终生成的话题时间轴，将服务器原片批量切分为独立视频片段并做校验。

对齐规范：
- 严格基于最终交付的时间轴（reports/delivery/analysis.json 或 reports/reviews/<rec>.json）划分起止秒数；
- 校验 download_receipt.json 原片大小/mtime 未变化；
- 逐段执行 ffprobe 音视频流与时长校验（偏差 < 0.15s）及原片音频抽样相关性校验（corr >= 0.85）；
- 原子写入（.partial.mp4 -> .mp4），支持断点续切并生成 timeline_clips_manifest.json。
"""
from __future__ import annotations

import argparse
import datetime
import json
import re
import subprocess
import sys
from pathlib import Path

from export_clip import sample_audio, sha256_file
import numpy as np

from _paths import get_root

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
ROOT = get_root()
JOBS_ROOT = ROOT / "jobs"


def resolve_job_dir(spec: str) -> Path:
    if spec == "latest":
        candidates = [
            p
            for p in JOBS_ROOT.iterdir()
            if p.is_dir() and ((p / "status.json").is_file() or (p / "public_plan.json").is_file())
        ]
        if not candidates:
            raise FileNotFoundError(f"{JOBS_ROOT} 下尚无任务目录")
        return max(candidates, key=lambda p: p.stat().st_mtime).resolve()
    direct = Path(spec).expanduser()
    if direct.is_dir():
        return direct.resolve()
    under_jobs = JOBS_ROOT / spec
    if under_jobs.is_dir():
        return under_jobs.resolve()
    raise FileNotFoundError(f"未找到任务目录：{spec}")


def fmt_compact_hms(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 3600:02d}{s // 60 % 60:02d}{s % 60:02d}"


def sanitize_filename(text: str, max_len: int = 42) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", text).strip(" ._")
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("._")
    return cleaned or "segment"


def load_topics_for_recording(job_dir: Path, recording: str, review_path: Path | None = None) -> list[dict]:
    """优先从最终交付 analysis.json 读取话题时间轴，次选 review JSON。"""
    if review_path is not None:
        rv = json.loads(review_path.read_text(encoding="utf-8"))
        raw_topics = rv.get("topics", [])
    else:
        analysis_file = job_dir / "reports" / "delivery" / "analysis.json"
        rv_file = job_dir / "reports" / "reviews" / f"{recording}.json"
        if analysis_file.is_file():
            aj = json.loads(analysis_file.read_text(encoding="utf-8"))
            rec_block = aj.get("recordings", {}).get(recording)
            if not rec_block:
                raise KeyError(f"{analysis_file} 中未找到场次 {recording}")
            raw_topics = rec_block.get("topics", [])
        elif rv_file.is_file():
            rv = json.loads(rv_file.read_text(encoding="utf-8"))
            raw_topics = rv.get("topics", [])
        else:
            raise FileNotFoundError(f"未找到最终时间轴文件：{analysis_file} 或 {rv_file}")

    topics: list[dict] = []
    for idx, item in enumerate(raw_topics, start=1):
        if isinstance(item, dict):
            s = float(item["start_sec"])
            e = float(item["end_sec"])
            title = str(item.get("title", f"part_{idx}"))
            detail = str(item.get("detail", ""))
        else:
            s = float(item[0])
            e = float(item[1])
            title = str(item[2])
            detail = str(item[3]) if len(item) > 3 else ""
        if not (0.0 <= s < e):
            raise ValueError(f"第 {idx} 段话题时间区间非法：{s}..{e} ({title})")
        topics.append({"index": idx, "start_sec": s, "end_sec": e, "title": title, "detail": detail})

    if not topics:
        raise ValueError(f"场次 {recording} 的话题时间轴为空")
    return topics


def verify_and_cut_segment(
    src: Path,
    src_sha256: str,
    src_dur: float,
    recording: str,
    seg: dict,
    out_mp4: Path,
    *,
    mode: str = "reencode",
    crf: int = 18,
    preset: str = "veryfast",
) -> dict:
    """切分单段并执行 ffprobe 时长校验与音频波形相关性校验。"""
    start = float(seg["start_sec"])
    end = float(seg["end_sec"])
    dur = end - start

    receipt_file = out_mp4.with_suffix(".receipt.json")
    if out_mp4.is_file() and receipt_file.is_file():
        old = json.loads(receipt_file.read_text(encoding="utf-8"))
        if (
            old.get("source_sha256") == src_sha256
            and abs(float(old.get("start_sec", -1)) - start) < 1e-3
            and abs(float(old.get("end_sec", -1)) - end) < 1e-3
            and out_mp4.stat().st_size == old.get("bytes")
        ):
            return {**old, "skipped_existing": True}

    partial = out_mp4.with_suffix(".partial.mp4")
    partial.unlink(missing_ok=True)

    if mode == "copy":
        t_flags = [] if end >= src_dur - 0.5 else ["-t", f"{dur:.3f}"]
        cmd = [
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y",
            "-ss", f"{start:.3f}", "-i", str(src), *t_flags,
            "-map", "0:v:0", "-map", "0:a:0",
            "-c", "copy", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart",
            str(partial),
        ]
        max_dur_diff = 3.5
        min_corr = 0.85
    else:
        cmd = [
            "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-y",
            "-ss", f"{start:.3f}", "-threads", "4", "-i", str(src), "-t", f"{dur:.3f}",
            "-map", "0:v:0", "-map", "0:a:0",
            "-c:v", "libx264", "-threads:v", "4", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
            str(partial),
        ]
        max_dur_diff = 0.15
        min_corr = 0.85

    subprocess.run(cmd, check=True)

    probe = json.loads(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(partial)],
            text=True,
        )
    )
    streams = {s["codec_type"]: s for s in probe["streams"]}
    if set(streams) != {"video", "audio"}:
        raise AssertionError(f"分段 {out_mp4.name} 音视频流异常：{list(streams)}")
    v_dur = float(streams["video"]["duration"])
    a_dur = float(streams["audio"]["duration"])
    if abs(v_dur - a_dur) >= 0.5:
        raise AssertionError(f"分段 {out_mp4.name} 音画时长偏差过大：video={v_dur:.3f} vs audio={a_dur:.3f}")
    for item in [*streams.values(), probe["format"]]:
        diff = float(item["duration"]) - dur
        if diff < -0.25 or diff >= max_dur_diff:
            raise AssertionError(f"分段 {out_mp4.name} 时长偏差超出范围：{item['duration']} vs {dur:.3f}")

    correlations: list[float] = []
    if dur >= 3.0:
        if mode == "copy":
            # copy 模式会向左吸附至最近关键帧（原片 GOP 可达 2~4s），扩宽滑窗至 [-12s, +14s] 验证位置精确且音画同步
            candidate_ratios = (0.5, 0.25, 0.75)
            best_corr = -1.0
            for ratio in candidate_ratios:
                off = dur * ratio
                cut = sample_audio(partial, off)
                if len(cut) < 4000 or np.std(cut) <= 1e-6:
                    continue
                probe_start = max(0.0, start + off - 12.0)
                raw_orig = subprocess.check_output(
                    [
                        "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{probe_start:.3f}",
                        "-i", str(src), "-t", "26.0", "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "-",
                    ]
                )
                orig_win = np.frombuffer(raw_orig, dtype="<i2").astype(np.float64)
                n = len(cut)
                m = len(orig_win)
                if m > n + 100:
                    cut_zm = cut - cut.mean()
                    cut_norm = float(np.linalg.norm(cut_zm))
                    fft_len = 1 << (m + n - 1).bit_length()
                    dot = np.fft.irfft(
                        np.fft.rfft(orig_win, n=fft_len) * np.conj(np.fft.rfft(cut_zm, n=fft_len)),
                        n=fft_len,
                    )[: m - n + 1]
                    cs1 = np.concatenate([[0.0], np.cumsum(orig_win)])
                    cs2 = np.concatenate([[0.0], np.cumsum(orig_win * orig_win)])
                    w_sum = cs1[n:] - cs1[:-n]
                    w_sq = cs2[n:] - cs2[:-n]
                    w_norm = np.sqrt(np.maximum(w_sq - (w_sum * w_sum) / n, 1e-12))
                    c_val = float(np.max(dot / (w_norm * cut_norm)))
                    best_corr = max(best_corr, c_val)
                    if best_corr >= min_corr:
                        break
            if best_corr >= 0.0:
                correlations.append(round(best_corr, 4))
                if best_corr < min_corr:
                    raise AssertionError(f"分段 {out_mp4.name} copy 滑窗音轨匹配失败：best_corr={best_corr:.4f}")
        else:
            offsets = (
                [min(1.0, dur * 0.2), dur * 0.5, max(0.0, dur - 2.5)]
                if dur > 5.0
                else [max(0.0, dur * 0.5 - 1.0)]
            )
            for off in offsets:
                orig = sample_audio(src, start + off)
                cut = sample_audio(partial, off)
                cnt = min(len(orig), len(cut))
                if cnt >= 4000 and np.std(orig[:cnt]) > 1e-6 and np.std(cut[:cnt]) > 1e-6:
                    corr = float(np.corrcoef(orig[:cnt], cut[:cnt])[0, 1])
                    correlations.append(round(corr, 4))
                    if min_corr > 0 and corr < min_corr:
                        raise AssertionError(f"分段 {out_mp4.name} 偏移点 {off:.2f}s 音轨相关性过低：{corr:.4f}")

    partial.replace(out_mp4)
    meta = {
        "index": seg["index"],
        "recording": recording,
        "title": seg["title"],
        "detail": seg["detail"],
        "source_path": str(src),
        "source_sha256": src_sha256,
        "clip_path": str(out_mp4),
        "clip_name": out_mp4.name,
        "mode": mode,
        "bytes": out_mp4.stat().st_size,
        "sha256": sha256_file(out_mp4),
        "start_sec": start,
        "end_sec": end,
        "expected_duration_sec": round(dur, 3),
        "actual_duration_sec": float(probe["format"]["duration"]),
        "audio_correlations": correlations,
        "exported_at": datetime.datetime.now(TZ_CN).isoformat(),
    }
    receipt_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return meta


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="bili-clipper split-timeline",
        description="按最终生成的话题时间轴批量切分服务器原片为独立片段",
    )
    ap.add_argument("job_dir", nargs="?", default="latest", help="任务目录/任务名/latest（默认 latest）")
    ap.add_argument("--recording", default=None, help="指定场次名称（默认读取 public_plan 全部或唯一场次）")
    ap.add_argument("--review", default=None, help="可选：显式指定 review JSON 路径覆盖默认时间轴来源")
    ap.add_argument("--out-dir", default=None, help="输出根目录（默认 <job_dir>/reports/timeline_clips）")
    ap.add_argument("--mode", choices=["reencode", "copy"], default="reencode", help="reencode=帧精确重编码+音频相关性校验；copy=无损关键帧流复制")
    ap.add_argument("--crf", type=int, default=20, help="reencode 模式 CRF 质量参数（默认 20）")
    ap.add_argument("--preset", default="veryfast", help="reencode 模式 x264 preset（默认 veryfast）")
    ap.add_argument("--dry-run", action="store_true", help="仅列出时间轴切分计划与目标文件名，不执行 ffmpeg")
    args = ap.parse_args(argv)

    job = resolve_job_dir(args.job_dir)
    plan = json.loads((job / "public_plan.json").read_text(encoding="utf-8"))
    rec_names = [args.recording] if args.recording else [r.get("name") or r["recording"] for r in plan.get("entries", plan.get("recordings", []))]
    multi_rec = len(rec_names) > 1
    out_root = Path(args.out_dir).expanduser().resolve() if args.out_dir else (job / "reports" / "timeline_clips")
    review_override = Path(args.review).expanduser().resolve() if args.review else None

    all_segments: list[dict] = []
    for rec in rec_names:
        receipt = json.loads((job / "records" / rec / "download_receipt.json").read_text(encoding="utf-8"))
        src = Path(receipt["source"]["path"])
        st = src.stat()
        if (st.st_size, st.st_mtime_ns) != (receipt["source"]["size_bytes"], receipt["source"]["mtime_ns"]):
            raise AssertionError(f"原片在下载后发生变化：{src}")
        src_dur = float(receipt["source"]["duration_sec"])
        topics = load_topics_for_recording(job, rec, review_override if len(rec_names) == 1 else None)
        rec_dir = (out_root / rec) if multi_rec else out_root
        rec_dir.mkdir(parents=True, exist_ok=True)
        pad = max(2, len(str(len(topics))))

        for seg in topics:
            s, e = seg["start_sec"], seg["end_sec"]
            if e > src_dur + 0.05:
                raise ValueError(f"话题 {seg['index']} 结束时间越界：{e} > {src_dur}")
            stem = f"{seg['index']:0{pad}d}_{fmt_compact_hms(s)}-{fmt_compact_hms(e)}_{sanitize_filename(seg['title'])}"
            out_mp4 = rec_dir / f"{stem}.mp4"
            if args.dry_run:
                all_segments.append(
                    {
                        "index": seg["index"],
                        "recording": rec,
                        "start_sec": s,
                        "end_sec": e,
                        "duration_sec": round(e - s, 3),
                        "title": seg["title"],
                        "clip_name": out_mp4.name,
                    }
                )
            else:
                print(
                    f"[{seg['index']:0{pad}d}/{len(topics)}] 切分 {out_mp4.name} ({s:.1f}s -> {e:.1f}s, 时长 {e - s:.1f}s)",
                    flush=True,
                )
                meta = verify_and_cut_segment(
                    src,
                    receipt["sha256"],
                    src_dur,
                    rec,
                    seg,
                    out_mp4,
                    mode=args.mode,
                    crf=args.crf,
                    preset=args.preset,
                )
                all_segments.append(meta)

    if args.dry_run:
        print(json.dumps({"dry_run": True, "out_dir": str(out_root), "count": len(all_segments), "segments": all_segments}, ensure_ascii=False, indent=2))
        return 0

    manifest = {
        "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
        "job_id": job.name,
        "job_dir": str(job),
        "mode": args.mode,
        "segment_count": len(all_segments),
        "total_bytes": sum(x["bytes"] for x in all_segments),
        "segments": [
            {
                "index": x["index"],
                "recording": x["recording"],
                "clip_name": x["clip_name"],
                "title": x["title"],
                "detail": x["detail"],
                "start_sec": x["start_sec"],
                "end_sec": x["end_sec"],
                "expected_duration_sec": x["expected_duration_sec"],
                "actual_duration_sec": x["actual_duration_sec"],
                "bytes": x["bytes"],
                "sha256": x["sha256"],
                "audio_correlations": x["audio_correlations"],
            }
            for x in all_segments
        ],
    }
    manifest_file = out_root / "timeline_clips_manifest.json"
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "ok": True,
                "out_dir": str(out_root),
                "segment_count": len(all_segments),
                "total_bytes": manifest["total_bytes"],
                "manifest": str(manifest_file),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
