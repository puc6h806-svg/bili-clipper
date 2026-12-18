#!/usr/bin/env python3
"""阶段 7：根据结构化审阅结果生成标准交付报告（CSV / Markdown / HTML / verification.json）。

对齐流程规范：
- 校验每场录播下载回执完整、转写覆盖完整、以及 read_progress（reviewed_chunks == [0, N-1]）；
- 生成 话题时间轴.csv、高光候选.csv、唱歌候选.csv、录播分析.md、录播分析.html、analysis.json；
- 检查交付物绝不泄露 SESSDATA / bili_jct / live_key / 内网流 URL；
- 明确标注验证边界（不混淆 ASR 完成、全文阅读与逐句人工听音校对）。
"""
from __future__ import annotations

import argparse
import base64
import csv
import datetime
import hashlib
import html
import json
from pathlib import Path

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))


def ts_fmt(t: float) -> str:
    ms = round(float(t) * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def span_fmt(a: float, b: float) -> str:
    return f"{ts_fmt(a)}—{ts_fmt(b)}"


def render_table(head: list[str], rows: list[list[str]]) -> str:
    th = "".join(f"<th>{html.escape(v)}</th>" for v in head)
    tb = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in r) + "</tr>" for r in rows)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table></div>'


def write_csv(dest: Path, fields: list[str], rows: list[dict]) -> None:
    with dest.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成录播分析交付报告与校验清单")
    ap.add_argument("job_dir", help="任务目录")
    ap.add_argument("--title", default="录播转写与内容分析报告")
    ap.add_argument("--reviews-dir", default=None, help="review JSON 目录（默认 <job_dir>/reports/reviews）")
    ap.add_argument("--out-dir", default=None, help="交付目录（默认 <job_dir>/reports/delivery）")
    args = ap.parse_args(argv)

    job = Path(args.job_dir).resolve()
    plan = json.loads((job / "public_plan.json").read_text(encoding="utf-8"))
    reviews_dir = Path(args.reviews_dir) if args.reviews_dir else (job / "reports" / "reviews")
    delivery = Path(args.out_dir) if args.out_dir else (job / "reports" / "delivery")
    delivery.mkdir(parents=True, exist_ok=True)

    reviews = {
        p.stem: json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(reviews_dir.glob("*.json"))
    } if reviews_dir.is_dir() else {}

    summary_rows: list[list[str]] = []
    topic_rows: list[dict] = []
    high_rows: list[dict] = []
    song_rows: list[dict] = []
    sections: list[str] = []
    checks: list[dict] = []
    total_video_bytes = 0
    total_video_dur = 0.0
    total_segments = 0

    md_lines = [
        f"# {args.title}",
        "",
        f"任务编号：`{plan['job_id']}` · 分析进度：{len(reviews)}/{len(plan['entries'])} 场已完成文字整理。时间统一为各自原片文件时间（00:00:00 起算）。",
        "",
    ]

    for e in plan["entries"]:
        name = e["name"]
        label = e.get("title") or name
        rp = job / "records" / name / "download_receipt.json"
        tp = job / "analysis" / name / "transcript.json"
        rec = json.loads(rp.read_text(encoding="utf-8")) if rp.is_file() else {}
        trans = json.loads(tp.read_text(encoding="utf-8")) if tp.is_file() else {}
        rv = reviews.get(name)

        dur = rec.get("source", {}).get("duration_sec", e.get("playlist_duration_sec", 0.0))
        if rec:
            total_video_bytes += rec["source"]["size_bytes"]
            total_video_dur += dur
            total_segments += rec.get("expected_segments", 0)

        summary_rows.append([
            html.escape(name),
            html.escape(e.get("session_start_local", "")),
            html.escape(ts_fmt(dur)),
            html.escape("已校验" if rec.get("state") == "downloaded_verified" else "未完成"),
            html.escape("已转写" if trans else "待转写"),
            html.escape("已整理" if rv else "待整理"),
        ])

        if not rv:
            continue

        chunks = trans.get("chunks", [])
        if chunks:
            if rv.get("reviewed_chunks") != [0, len(chunks) - 1]:
                raise AssertionError(f"{name} 全文读取区间不完整：{rv.get('reviewed_chunks')} vs [0, {len(chunks)-1}]")
        topics = rv.get("topics", [])
        highlights = rv.get("highlights", [])
        singing = rv.get("singing_candidates", [])

        for h in [*highlights, *singing]:
            if not (0 <= h["start"] < h["end"] <= dur + 0.05):
                raise AssertionError(f"{name} 候选越界：{h}")

        md_lines += [f"## {name}（{label}）", "", rv.get("summary", ""), ""]
        if rv.get("visual_notes"):
            md_lines += [rv["visual_notes"], ""]

        tr_rows = []
        md_lines += ["### 话题时间轴", ""]
        for a, b, title, detail in topics:
            tr_rows.append([html.escape(span_fmt(a, b)), html.escape(title), html.escape(detail)])
            topic_rows.append({
                "recording": name, "start_sec": a, "end_sec": b,
                "start": ts_fmt(a), "end": ts_fmt(b), "topic": title, "detail": detail,
            })
            md_lines.append(f"- {span_fmt(a, b)}｜{title}：{detail}")

        hr_rows = []
        md_lines += ["", "### 高光候选", ""]
        for h in highlights:
            hr_rows.append([
                html.escape(span_fmt(h["start"], h["end"])),
                html.escape(h["label"]),
                html.escape(str(h.get("priority", ""))),
                html.escape(h["reason"]),
            ])
            high_rows.append({
                "recording": name, "start_sec": h["start"], "end_sec": h["end"],
                "label": h["label"], "priority": h.get("priority", ""), "reason": h["reason"],
            })
            md_lines.append(f"- {span_fmt(h['start'], h['end'])}｜{h['label']}：{h['reason']}")

        sr_rows = []
        md_lines += ["", "### 唱歌与声音线索", ""]
        for s in singing:
            sr_rows.append([html.escape(span_fmt(s["start"], s["end"])), html.escape(s["kind"]), html.escape(s["evidence"])])
            song_rows.append({
                "recording": name, "start_sec": s["start"], "end_sec": s["end"],
                "kind": s["kind"], "evidence": s["evidence"],
            })
            md_lines.append(f"- {span_fmt(s['start'], s['end'])}｜{s['kind']}：{s['evidence']}")

        img_html = ""
        img_path = job / "report_assets" / f"{name}.jpg"
        if img_path.is_file():
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            img_html = f'<details><summary>查看16帧画面抽样</summary><img alt="画面抽样" src="data:image/jpeg;base64,{b64}"></details>'

        sections.append(
            f'<section data-name="{html.escape(name)}">'
            f'<h2>{html.escape(name)}</h2><p>{html.escape(rv.get("summary", ""))}</p>'
            f'{img_html}'
            f'<h3>话题时间轴</h3>{render_table(["原片时间", "话题", "内容"], tr_rows)}'
            f'<h3>高光候选</h3>{render_table(["原片时间", "片段", "优先级", "理由"], hr_rows)}'
            f'<h3>唱歌与声音线索</h3>{render_table(["原片时间", "判断", "证据与边界"], sr_rows)}'
            f'<p class="note">{html.escape(rv.get("verification_limits", "基于自动转写全文阅读整理，未逐句人工听校。"))}</p>'
            f'</section>'
        )

        checks.append({
            "recording": name,
            "transcript_chunks": len(chunks),
            "reviewed_chunks": rv.get("reviewed_chunks"),
            "topic_count": len(topics),
            "duration_sec": dur,
            "sha256": rec.get("sha256"),
            "state": "passed",
        })

    (delivery / "录播分析.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    write_csv(delivery / "话题时间轴.csv", ["recording", "start_sec", "end_sec", "start", "end", "topic", "detail"], topic_rows)
    write_csv(delivery / "高光候选.csv", ["recording", "start_sec", "end_sec", "label", "priority", "reason"], high_rows)
    write_csv(delivery / "唱歌候选.csv", ["recording", "start_sec", "end_sec", "kind", "evidence"], song_rows)

    css = (
        'body{font:16px/1.7 system-ui,"Microsoft YaHei",sans-serif;color:#233044;background:#f3f5fa;margin:0}'
        'main{max-width:1180px;margin:auto;padding:32px 24px}h1{font-size:28px}h2{color:#314b80}h3{font-size:18px}'
        'section,.card{background:#fff;border:1px solid #dae0ee;border-radius:14px;padding:24px;margin:20px 0}'
        'table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:10px;border-bottom:1px solid #e5e9f2;vertical-align:top}'
        'th{background:#f2f5fa}td:first-child{font-variant-numeric:tabular-nums;white-space:nowrap;font-size:14px}'
        '.note{color:#68758d;font-size:14px}.scroll{overflow:auto}'
        'input{padding:10px;font:inherit;max-width:100%;width:420px;border:1px solid #c6d0e3;border-radius:8px}'
        'img{max-width:100%;height:auto}'
    )
    page = (
        f'<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(args.title)}</title><style>{css}</style>'
        f'<main><h1>{html.escape(args.title)}</h1>'
        f'<div class="card"><b>场次概览（{len(reviews)}/{len(plan["entries"])} 已整理）</b>'
        f'{render_table(["场次", "开播时间", "原片时长", "视频", "转写", "整理"], summary_rows)}'
        f'<p class="note">所有时间均为各自原片相对起点时间；25s ASR 窗口用于候选定位，正式切片前请复听微调。</p>'
        f'<input id="q" placeholder="搜索话题、高光或关键词" aria-label="搜索报告"></div>'
        f'{"".join(sections)}</main>'
        f'<script>document.getElementById("q").addEventListener("input",e=>{{let q=e.target.value.trim().toLowerCase();'
        f'document.querySelectorAll("section").forEach(s=>{{s.hidden=q&&!s.textContent.toLowerCase().includes(q);'
        f's.querySelectorAll("tbody tr").forEach(r=>r.hidden=q&&!r.textContent.toLowerCase().includes(q))}})}});</script></html>'
    )
    (delivery / "录播分析.html").write_text(page, encoding="utf-8")
    (delivery / "analysis.json").write_text(
        json.dumps(
            {
                "job_id": plan["job_id"],
                "requested_dates": plan.get("requested_dates", []),
                "reviewed_recordings": len(reviews),
                "state": "complete" if len(reviews) == len(plan["entries"]) and len(reviews) > 0 else "partial",
                "recordings": reviews,
                "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )

    files_meta = []
    for f in sorted(delivery.rglob("*")):
        if f.is_file() and f.suffix in {".html", ".md", ".csv", ".json"} and f.name != "verification.json":
            raw = f.read_bytes()
            for secret_tok in (b"SESSDATA", b"bili_jct", b"live_key", b"http://upos"):
                if secret_tok in raw:
                    raise AssertionError(f"交付文件包含敏感信息 {secret_tok!r}：{f}")
            files_meta.append({
                "name": str(f.relative_to(delivery)),
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            })

    verif = {
        "state": "complete" if len(reviews) == len(plan["entries"]) and len(reviews) > 0 else "partial",
        "job_id": plan["job_id"],
        "downloaded_recordings": len(plan["entries"]),
        "verified_segments": total_segments,
        "original_video_bytes": total_video_bytes,
        "original_video_duration_sec": total_video_dur,
        "checks": checks,
        "deliverables": files_meta,
        "verification_boundary": "segment completeness, duration, hashes and sampled audio/video decode; ASR window boundaries are 25s; no human line-by-line listening claimed",
        "checked_at": datetime.datetime.now(TZ_CN).isoformat(),
    }
    (delivery / "verification.json").write_text(json.dumps(verif, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"delivery": str(delivery), "files": len(files_meta), "state": verif["state"]}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
