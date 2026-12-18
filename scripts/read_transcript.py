#!/usr/bin/env python3
"""阶段 5-6：转写覆盖完整性核对、按原片顺序分批完整读取与关键词线索检索。

对齐流程规范：
- 核对预期窗口数与实际完成数、编号连续性、起点 0.0 与末窗覆盖结尾；
- 保留 1.5s 重叠信息，按原片顺序每批默认读取 60–80 窗口；
- 使用 reports/read_progress.json 中的 read_blocks 与 reviewed_chunks 记录读取覆盖范围；
- 关键词搜索仅作线索定位，必须连带输出上下文窗口，不能只看关键词就声称已读全文。
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
from pathlib import Path

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
WINDOW_SEC = 25.0
STEP_SEC = 23.5


def fmt_clock(sec: float) -> str:
    s = int(sec)
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def load_chunks(analysis_dir: Path) -> tuple[list[dict], dict | None]:
    t_path = analysis_dir / "transcript.json"
    transcript = json.loads(t_path.read_text(encoding="utf-8")) if t_path.is_file() else None
    chunks_dir = analysis_dir / "chunks"
    items: list[dict] = []
    if chunks_dir.is_dir():
        for p in sorted(chunks_dir.glob("*.json")):
            if p.stem.isdigit():
                items.append(json.loads(p.read_text(encoding="utf-8")))
    if not items and transcript:
        items = transcript.get("chunks", [])
    items.sort(key=lambda x: x["chunk_index"])
    return items, transcript


def progress_path(job_dir: Path, recording: str) -> Path:
    return job_dir / "reports" / f"read_progress_{recording}.json"


def merge_intervals(blocks: list[list[int]]) -> list[list[int]]:
    if not blocks:
        return []
    ordered = sorted([min(a, b), max(a, b)] for a, b in blocks)
    merged = [ordered[0]]
    for a, b in ordered[1:]:
        if a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def cmd_check(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir).resolve()
    analysis_root = job_dir / "analysis"
    targets = [args.recording] if args.recording else sorted(p.name for p in analysis_root.iterdir() if p.is_dir())
    report: dict[str, dict] = {}
    all_ok = True

    for name in targets:
        adir = analysis_root / name
        items, transcript = load_chunks(adir)
        cov_file = adir / "coverage_check.json"
        cov = json.loads(cov_file.read_text(encoding="utf-8")) if cov_file.is_file() else None
        indices = [x["chunk_index"] for x in items]
        expected_count = cov["expected_chunks"] if cov else (len(transcript["chunks"]) if transcript else len(items))
        missing = [i for i in range(expected_count) if i not in set(indices)]
        contiguous = len(missing) == 0 and indices == list(range(expected_count))
        starts_zero = bool(items) and items[0]["source_start_sec"] == 0.0

        prog_file = progress_path(job_dir, name)
        prog = json.loads(prog_file.read_text(encoding="utf-8")) if prog_file.is_file() else {}
        reviewed_chunks = prog.get("reviewed_chunks")

        ok = contiguous and starts_zero and bool(cov["passed"] if cov else (adir / "transcript.json").is_file())
        if not ok:
            all_ok = False
        report[name] = {
            "completed_chunks": len(items),
            "expected_chunks": expected_count,
            "missing_chunks": missing[:50],
            "missing_count": len(missing),
            "contiguous": contiguous,
            "starts_at_zero": starts_zero,
            "transcript_ready": (adir / "transcript.json").is_file(),
            "coverage_passed": bool(cov["passed"]) if cov else None,
            "reviewed_chunks": reviewed_chunks,
            "full_text_read": reviewed_chunks == [0, expected_count - 1] if expected_count > 0 else False,
        }

    print(json.dumps({"job_dir": str(job_dir), "all_coverage_ok": all_ok, "recordings": report}, ensure_ascii=False, indent=2))
    return 0 if all_ok else 2


def cmd_read(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir).resolve()
    adir = job_dir / "analysis" / args.recording
    items, _ = load_chunks(adir)
    if not items:
        print(f"未找到任何转写窗口：{adir}", file=sys.stderr)
        return 2

    by_idx = {x["chunk_index"]: x for x in items}
    start = args.start
    end = args.end if args.end is not None else min(start + args.batch_size - 1, max(by_idx))
    if end < start:
        raise ValueError(f"无效读取区间：{start} > {end}")

    missing = [i for i in range(start, end + 1) if i not in by_idx]
    if missing:
        print(json.dumps({
            "status": "CHUNKS_NOT_READY",
            "recording": args.recording,
            "requested": [start, end],
            "missing": missing,
        }, ensure_ascii=False), file=sys.stderr)
        return 2

    for i in range(start, end + 1):
        r = by_idx[i]
        print(f"{i:04d} [{fmt_clock(r['source_start_sec'])}-{fmt_clock(r['source_end_sec'])}] {r['text']}")

    if args.mark_read:
        pf = progress_path(job_dir, args.recording)
        prog = json.loads(pf.read_text(encoding="utf-8")) if pf.is_file() else {
            "recording": args.recording,
            "read_blocks": [],
            "reviewed_chunks": None,
            "gpt_continuously_watched_video": False,
            "human_verified": False,
        }
        blocks = prog.get("read_blocks", [])
        blocks.append([start, end])
        merged = merge_intervals(blocks)
        prog["read_blocks"] = merged
        prog["reviewed_chunks"] = merged[0] if len(merged) == 1 else None
        prog["updated_at"] = datetime.datetime.now(TZ_CN).isoformat()
        pf.parent.mkdir(parents=True, exist_ok=True)
        pf.write_text(json.dumps(prog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"\nCOMPLETE_BLOCK {args.recording} {start} {end} count={end - start + 1} (注意：相邻窗口存在 1.5s 重叠)")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    job_dir = Path(args.job_dir).resolve()
    adir = job_dir / "analysis" / args.recording
    items, _ = load_chunks(adir)
    if not items:
        print(f"未找到任何转写窗口：{adir}", file=sys.stderr)
        return 2

    by_idx = {x["chunk_index"]: x for x in items}
    q = args.query.lower()
    hits = [x["chunk_index"] for x in items if q in (x.get("text") or "").lower()]
    print(f"关键词 '{args.query}' 命中 {len(hits)} 个窗口（注：仅作定位线索，须结合上下文与原片复核）：")
    printed: set[int] = set()
    for idx in hits:
        lo = max(0, idx - args.context)
        hi = min(max(by_idx), idx + args.context)
        print(f"\n--- 命中窗口 {idx:04d}（展示 {lo:04d}..{hi:04d}） ---")
        for j in range(lo, hi + 1):
            if j in by_idx:
                r = by_idx[j]
                mark = ">>>" if j == idx else "   "
                dup = " (已在前组输出)" if j in printed else ""
                print(f"{mark} {j:04d} [{fmt_clock(r['source_start_sec'])}-{fmt_clock(r['source_end_sec'])}] {r['text']}{dup}")
                printed.add(j)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="核对覆盖率、按原片顺序分批读取转写与线索定位")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="核对转写覆盖完整性与读取进度")
    p_chk.add_argument("job_dir")
    p_chk.add_argument("recording", nargs="?")

    p_rd = sub.add_parser("read", help="按顺序分批读取窗口（默认每批 80 窗）")
    p_rd.add_argument("job_dir")
    p_rd.add_argument("recording")
    p_rd.add_argument("--start", type=int, default=0)
    p_rd.add_argument("--end", type=int, default=None)
    p_rd.add_argument("--batch-size", type=int, default=80)
    p_rd.add_argument("--mark-read", action="store_true", help="将本批范围记入 read_blocks / reviewed_chunks")

    p_sr = sub.add_parser("search", help="按关键词定位并附带前后文窗口")
    p_sr.add_argument("job_dir")
    p_sr.add_argument("recording")
    p_sr.add_argument("--query", required=True)
    p_sr.add_argument("--context", type=int, default=2)

    args = ap.parse_args(argv)
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "read":
        return cmd_read(args)
    if args.cmd == "search":
        return cmd_search(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
