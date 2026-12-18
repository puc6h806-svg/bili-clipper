#!/usr/bin/env python3
"""已发布场次安全清理工具：验证交付与公网发布完成标记后，仅删除可再生/已归档大媒体。"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
sys.path.insert(0, str(_ROOT / "ops"))
from _paths import get_root  # noqa: E402
from verify_portal import verify_portal  # noqa: E402

MEDIA_SUFFIXES = {".mp4", ".m4s", ".ts"}


def collect_media_targets(job_dir: Path, include_wav: bool = False) -> list[Path]:
    targets: list[Path] = []
    for sub in ("videos", "segments", "reports/timeline_clips"):
        base = job_dir / sub
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            if p.suffix.lower() in MEDIA_SUFFIXES or p.name.endswith(".partial.mp4"):
                targets.append(p)
    if include_wav:
        analysis_dir = job_dir / "analysis"
        if analysis_dir.is_dir():
            for wav in sorted(analysis_dir.glob("*/audio.wav")):
                if wav.is_file():
                    targets.append(wav)
    return targets


def assert_pre_cleanup(job_dir: Path, skip_publish_log_check: bool) -> None:
    required = [
        job_dir / "public_plan.json",
        job_dir / "reports" / "delivery" / "analysis.json",
        job_dir / "reports" / "delivery" / "upload_manifest.json",
        job_dir / "reports" / "portal" / "share_links.json",
    ]
    missing = [str(p) for p in required if not p.is_file()]
    if missing:
        raise RuntimeError(f"清理前断言失败，缺少交付凭证文件：{missing}")

    if not skip_publish_log_check:
        pub_log = job_dir / "publish.log"
        marker = f"SITE_PUBLISH_DONE {job_dir.name}"
        if not pub_log.is_file() or marker not in pub_log.read_text(encoding="utf-8", errors="replace"):
            raise RuntimeError(f"清理前断言失败：{pub_log} 未包含完成标记 {marker!r}")


def assert_post_cleanup(job_dir: Path) -> None:
    preserved = [
        job_dir / "public_plan.json",
        job_dir / "reports" / "delivery" / "analysis.json",
        job_dir / "reports" / "portal" / "share_links.json",
    ]
    missing = [str(p) for p in preserved if not p.is_file()]
    if missing:
        raise RuntimeError(f"清理后元数据异常丢失：{missing}")

    clips_manifest = job_dir / "reports" / "delivery" / "timeline_clips_manifest.json"
    clips_manifest_alt = job_dir / "reports" / "timeline_clips" / "timeline_clips_manifest.json"
    if not clips_manifest.is_file() and not clips_manifest_alt.is_file():
        raise RuntimeError("清理后缺少 timeline_clips_manifest.json")

    sheets = list((job_dir / "report_assets").glob("*.jpg")) if (job_dir / "report_assets").is_dir() else []
    if not sheets:
        raise RuntimeError("清理后缺少 report_assets/*.jpg 抽样图")


def cleanup_job(
    job_dir: Path,
    execute: bool,
    include_wav: bool,
    skip_publish_log_check: bool,
    verify_url: str | None,
) -> dict[str, Any]:
    assert_pre_cleanup(job_dir, skip_publish_log_check=skip_publish_log_check)
    if verify_url:
        verif = verify_portal(verify_url, [job_dir.name])
        if not verif["ok"]:
            raise RuntimeError(f"公网验收未通过，拒绝清理 {job_dir.name}: {verif['failures']}")

    targets = collect_media_targets(job_dir, include_wav=include_wav)
    freed_bytes = sum(p.stat().st_size for p in targets)
    if execute:
        for p in targets:
            p.unlink()
        assert_post_cleanup(job_dir)

    disk_free_gib = round(shutil.disk_usage(job_dir).free / (1024**3), 2)
    return {
        "job_id": job_dir.name,
        "executed": execute,
        "removed_files": len(targets),
        "freed_bytes": freed_bytes,
        "freed_gib": round(freed_bytes / (1024**3), 3),
        "disk_free_gib": disk_free_gib,
        "sample_files": [str(p.relative_to(job_dir)) for p in targets[:8]],
    }


def main(argv: list[str] | None = None) -> int:
    root = get_root()
    ap = argparse.ArgumentParser(description="公网发布验收通过后，安全清理指定任务的大体积音视频文件（默认 dry-run）")
    ap.add_argument("--job-id", action="append", required=True, help="待清理的 job_id 或任务目录路径（可多次指定）")
    ap.add_argument("--yes", action="store_true", help="确认执行删除（未传时仅预览不删除）")
    ap.add_argument("--include-wav", action="store_true", help="同时删除 analysis/*/audio.wav")
    ap.add_argument("--verify-url", default=os.environ.get("PORTAL_BASE_URL", "").strip() or None, help="清理前强制在线验收公网门户 URL")
    ap.add_argument("--skip-publish-log-check", action="store_true", help="跳过 publish.log 的 SITE_PUBLISH_DONE 标记校验")
    args = ap.parse_args(argv)

    results = []
    for spec in args.job_id:
        p = Path(spec).expanduser()
        job_dir = p.resolve() if p.is_dir() else (root / "jobs" / spec).resolve()
        if not job_dir.is_dir():
            print(f"ERROR: 未找到任务目录：{job_dir}", file=sys.stderr)
            return 2
        results.append(
            cleanup_job(
                job_dir=job_dir,
                execute=args.yes,
                include_wav=args.include_wav,
                skip_publish_log_check=args.skip_publish_log_check,
                verify_url=args.verify_url,
            )
        )

    print(json.dumps({"ok": True, "results": results}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
