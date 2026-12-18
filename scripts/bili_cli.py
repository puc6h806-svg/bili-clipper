#!/usr/bin/env python3
"""bili-clipper 全流程统一 CLI 入口。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))


def print_help() -> int:
    print(
        """bili-clipper 录播处理流水线 CLI
用法：bili-clipper <子命令> [参数...]

阶段 1（确认场次与拉流清单）：
  login-qr       B站扫码登录并安全保存 Cookie
  discover       查询回放场次、跨夜/多场切分并生成任务目录

阶段 2–5（下载校验 + 16kHz WAV + Qwen3-ASR-0.6B 分窗转写 + 覆盖核对）：
  run            执行或断点续跑指定任务目录（也支持 --local-video 导入测试）

阶段 5–6（覆盖核对与按顺序分批读取）：
  check          核对预期窗口数、连续性、首尾覆盖与阅读进度
  read           按原片顺序分批读取（默认每批 80 窗，支持 --mark-read）
  search         关键词线索定位（附带前后文窗口）

阶段 7（辅助与交付）：
  acoustic       YamNet ONNX 声学辅助初筛（音乐/歌声线索）
  contact-sheet  生成 16 帧画面抽样图
  clip           按原片时间精确剪切并校验指定片段
  split-timeline 按最终生成的话题时间轴批量切分全部片段并校验
  report         汇总生成 CSV / Markdown / HTML / verification.json
  upload         安全上传最终时间轴与切分片段至 Google Drive（支持 setup / check / --dry-run）
  share-portal   批量生成单场云端公开分享下载直链并构建静态页面
  site-portal    聚合全部主播与全部场次生成多主播统一公网门户站
  auto-sync      检查全部注册主播最新切片并自动下载、多进程转写（支持 --dry-run）
  status         查看任务 status.json 摘要
"""
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        return print_help()

    cmd, rest = args[0], args[1:]
    if cmd in ("login-qr", "discover"):
        import bili_discover
        return bili_discover.main([cmd, *rest])
    if cmd == "run":
        import job_worker
        return job_worker.main(rest)
    if cmd in ("check", "read", "search"):
        import read_transcript
        return read_transcript.main([cmd, *rest])
    if cmd == "clip":
        import export_clip
        return export_clip.main(rest)
    if cmd == "split-timeline":
        import split_timeline
        return split_timeline.main(rest)
    if cmd == "report":
        import make_report
        return make_report.main(rest)
    if cmd == "acoustic":
        import acoustic_scan
        return acoustic_scan.main(rest)
    if cmd == "contact-sheet":
        import contact_sheets
        return contact_sheets.main(rest)
    if cmd == "upload":
        import upload_gdrive
        return upload_gdrive.main(rest)
    if cmd == "share-portal":
        import build_share_portal
        return build_share_portal.main(rest)
    if cmd == "site-portal":
        import build_site_portal
        return build_site_portal.main(rest)
    if cmd == "auto-sync":
        import auto_daily_sync
        return auto_daily_sync.main(rest)
    if cmd == "status":
        if not rest:
            print("用法：bili-clipper status <job_dir>", file=sys.stderr)
            return 2
        st_file = Path(rest[0]) / "status.json"
        if not st_file.is_file():
            print(f"未找到 {st_file}", file=sys.stderr)
            return 2
        print(json.dumps(json.loads(st_file.read_text(encoding="utf-8")), ensure_ascii=False, indent=2))
        return 0

    print(f"未知子命令：{cmd}", file=sys.stderr)
    return print_help() or 2


if __name__ == "__main__":
    raise SystemExit(main())
