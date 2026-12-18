#!/usr/bin/env python3
"""可选辅助：从服务器原片抽取均匀分布的 16 帧画面拼图（含原片时间戳标注）。"""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

import av
import numpy as np


def stamp(t: float) -> str:
    s = int(t)
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 4x4 16 帧画面抽样预览图")
    ap.add_argument("job_dir")
    ap.add_argument("recording", nargs="?")
    args = ap.parse_args(argv)

    job = Path(args.job_dir).resolve()
    plan = json.loads((job / "public_plan.json").read_text(encoding="utf-8"))
    out_dir = job / "report_assets"
    out_dir.mkdir(exist_ok=True)
    targets = [args.recording] if args.recording else [e["name"] for e in plan["entries"]]

    for name in targets:
        rp = job / "records" / name / "download_receipt.json"
        if not rp.is_file():
            continue
        receipt = json.loads(rp.read_text(encoding="utf-8"))
        src = receipt["source"]["path"]
        dur = receipt["source"]["duration_sec"]
        dest = out_dir / f"{name}.jpg"
        canvas = np.zeros((816, 1296, 3), np.uint8)
        frames = []

        with av.open(src) as c:
            c.streams.video[0].codec_context.thread_count = 2
            lo = min(5.0, dur * 0.1)
            hi = max(lo, dur - 5.0)
            for i, t in enumerate(np.linspace(lo, hi, 16)):
                c.seek(int(t * av.time_base), backward=True)
                fr = None
                for fr in c.decode(video=0):
                    if fr.time is None or fr.time >= t - 0.02:
                        break
                if fr is None:
                    continue
                img = fr.reformat(width=320, height=180, format="rgb24").to_ndarray()
                row, col = divmod(i, 4)
                canvas[row * 204 : row * 204 + 180, col * 324 : col * 324 + 320] = img
                frames.append({"target_sec": round(float(t), 3), "frame_sec": fr.time, "row": row, "col": col})

        draw = []
        for f in frames:
            label = stamp(f["frame_sec"] or f["target_sec"]).replace(":", "\\:")
            draw.append(
                "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf:"
                f"text='{label}':x={f['col']*324+4}:y={f['row']*204+184}:fontsize=14:fontcolor=white"
            )
        cmd = [
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-v", "error",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1296x816", "-i", "pipe:0",
            "-vf", ",".join(draw), "-frames:v", "1", "-q:v", "3", str(dest),
        ]
        r = subprocess.run(cmd, input=canvas.tobytes(), capture_output=True)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace")[-300:])
        (out_dir / f"{name}.json").write_text(
            json.dumps({"recording": name, "source": src, "frames": frames}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print("CONTACT_SHEET", name, dest, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
