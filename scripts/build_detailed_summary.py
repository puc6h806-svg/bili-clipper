#!/usr/bin/env python3
"""根据标准交付报告与审阅 JSON 生成可读性强的叙事型《直播内容详尽总结》MD / HTML 及校验回执。"""
from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import html
import json
import re
from pathlib import Path

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))


def ts_fmt(sec: float) -> str:
    ms = round(float(sec) * 1000)
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d}.{ms % 1000:03d}"


def ts_hms(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def compact_hms(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 3600:02d}{s // 60 % 60:02d}{s % 60:02d}"


def sanitize_filename(text: str, max_len: int = 42) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", text).strip(" ._")
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("._")
    return cleaned or "segment"


def resolve_streamer_name(job: Path, plan: dict, rv: dict) -> str:
    """根据审阅数据、门户注册表与 UID 解析主播名称。"""
    for src in (rv.get("streamer_name"), plan.get("streamer_name")):
        if src:
            return str(src)
    uid = str(plan.get("live_uid") or "")
    streamers_file = job.parent.parent / "portal" / "streamers.json"
    if streamers_file.is_file():
        try:
            reg = json.loads(streamers_file.read_text(encoding="utf-8"))
            st = (reg.get("streamers") or reg).get(uid)
            if isinstance(st, dict) and st.get("name"):
                return str(st["name"])
        except Exception:
            pass
    return f"UID {uid}" if uid else "未知主播"


def resolve_chapters(job: Path, rv: dict, enriched_topics: list[dict], dur: float) -> list[tuple[str, str, float, float, str]]:
    """从 analysis/reviews 读取自定义章节，否则按话题自动分段生成章节。"""
    raw = rv.get("chapters")
    if isinstance(raw, list) and raw:
        out: list[tuple[str, str, float, float, str]] = []
        for idx, c in enumerate(raw, start=1):
            if isinstance(c, dict):
                out.append((
                    str(c.get("id") or f"ch{idx}"),
                    str(c["title"]),
                    float(c.get("start_sec", c.get("start", 0.0))),
                    min(float(c.get("end_sec", c.get("end", dur))), dur),
                    str(c.get("intro", "")),
                ))
            elif isinstance(c, (list, tuple)) and len(c) >= 5:
                out.append((str(c[0]), str(c[1]), float(c[2]), min(float(c[3]), dur), str(c[4])))
        if out:
            return out

    n = len(enriched_topics)
    if n == 0:
        return [("ch1", "第一阶段：全场实录", 0.0, dur, rv.get("summary", ""))]
    buckets = min(5, max(1, (n + 4) // 5)) if n > 4 else 1
    step = max(1, (n + buckets - 1) // buckets)
    chapters: list[tuple[str, str, float, float, str]] = []
    for bi in range(buckets):
        grp = enriched_topics[bi * step : (bi + 1) * step]
        if not grp:
            continue
        cs, ce = grp[0]["start"], grp[-1]["end"]
        titles = "、".join(x["title"] for x in grp[:4])
        suffix = " 等" if len(grp) > 4 else ""
        chapters.append((
            f"ch{bi+1}",
            f"第{bi+1}阶段：{grp[0]['title']} — {grp[-1]['title']}" if len(grp) > 1 else f"第{bi+1}阶段：{grp[0]['title']}",
            cs,
            ce,
            f"涵盖 {titles}{suffix} 共 {len(grp)} 段内容（{ts_hms(cs)} — {ts_hms(ce)}）。",
        ))
    return chapters


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成叙事型《直播内容详尽总结》MD / HTML")
    ap.add_argument("job_dir", help="任务目录")
    ap.add_argument("--title", default=None, help="文档标题（默认按主播与日期自动生成）")
    ap.add_argument("--streamer", default=None, help="覆盖主播显示名称")
    args = ap.parse_args(argv)

    job = Path(args.job_dir).resolve()
    delivery = job / "reports" / "delivery"
    analysis_path = delivery / "analysis.json"
    verif_path = delivery / "verification.json"
    plan = json.loads((job / "public_plan.json").read_text(encoding="utf-8"))
    analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
    verif = json.loads(verif_path.read_text(encoding="utf-8")) if verif_path.is_file() else {}
    rec_names = [e["name"] for e in plan["entries"]]
    rec = rec_names[0]
    entry = plan["entries"][0]
    rv = analysis["recordings"][rec]
    streamer_name = args.streamer or resolve_streamer_name(job, plan, rv)
    doc_title = args.title or f"{streamer_name} {rec} 直播内容详尽总结"
    topics = rv["topics"]
    highlights = rv["highlights"]
    singing = rv["singing_candidates"]
    dur = float(rv["duration_sec"])
    pad = max(2, len(str(len(topics))))

    enriched_topics = []
    for idx, item in enumerate(topics, start=1):
        s, e, t_title, detail = float(item[0]), float(item[1]), item[2], item[3]
        clip_name = f"{idx:0{pad}d}_{compact_hms(s)}-{compact_hms(e)}_{sanitize_filename(t_title)}.mp4"
        enriched_topics.append({
            "index": idx,
            "start": s,
            "end": e,
            "title": t_title,
            "detail": detail,
            "clip_name": clip_name,
        })

    chapters = resolve_chapters(job, rv, enriched_topics, dur)

    # Markdown generation
    md = [
        f"# {doc_title}",
        "",
        f"- **主播**：{streamer_name}（UID `{plan.get('live_uid', 'unknown')}` / 回放ID `{entry.get('replay_id', '')}`）",
        f"- **场次与原片时长**：`{rec}`（北京时间 {entry.get('session_start_local', '')} 至 {entry.get('session_end_local', '')}，原片 `{ts_hms(dur)}` / `{dur:.2f}s`）",
        f"- **分析依据**：{ '；'.join(rv.get('basis', [])) }",
        "",
        "## 全场综述",
        "",
        rv["summary"],
        "",
        "## 视觉画面与形象观察",
        "",
        rv.get("visual_notes", ""),
        "",
        "## 分章节详尽梳理",
        "",
    ]

    chapters_html: list[str] = []
    nav_links: list[str] = []
    for cid, ctitle, cs, ce, cintro in chapters:
        nav_links.append(f'<a href="#{cid}">{html.escape(ctitle.split("：")[0])}</a>')
        seg_items = [x for x in enriched_topics if x["start"] >= cs - 1e-6 and x["end"] <= ce + 1e-6]
        md += [f"### {ctitle}（{ts_hms(cs)} — {ts_hms(ce)}）", "", cintro, ""]
        card_rows = []
        for x in seg_items:
            span = f"{ts_hms(x['start'])} — {ts_hms(x['end'])}"
            md.append(f"- **[{x['index']:02d}] {span}｜{x['title']}**（对应切片 `{x['clip_name']}`）：{x['detail']}")
            card_rows.append(
                f'<div class="seg-item">'
                f'<div class="seg-head"><span class="badge">#{x["index"]:02d}</span> '
                f'<span class="time">{html.escape(span)}</span> '
                f'<strong>{html.escape(x["title"])}</strong> '
                f'<code class="clip">{html.escape(x["clip_name"])}</code></div>'
                f'<p>{html.escape(x["detail"])}</p></div>'
            )
        md.append("")
        chapters_html.append(
            f'<section id="{cid}" class="card">'
            f'<h2>{html.escape(ctitle)} <span class="sub">({ts_hms(cs)} — {ts_hms(ce)})</span></h2>'
            f'<p class="lead">{html.escape(cintro)}</p>'
            f'{"".join(card_rows)}</section>'
        )

    md += ["## 重点高光候选汇总", ""]
    hl_rows_html = []
    for h in highlights:
        span = f"{ts_hms(h['start'])} — {ts_hms(h['end'])}"
        md.append(f"- **{span}**｜[{h['priority']}] **{h['label']}**：{h['reason']}")
        hl_rows_html.append(
            f"<tr><td>{html.escape(span)}</td><td>{html.escape(h['priority'])}</td>"
            f"<td><b>{html.escape(h['label'])}</b></td><td>{html.escape(h['reason'])}</td></tr>"
        )

    md += ["", "## 音乐与歌声核查线索", ""]
    sg_rows_html = []
    for sc in singing:
        span = f"{ts_hms(sc['start'])} — {ts_hms(sc['end'])}"
        md.append(f"- **{span}**｜{sc['kind']}：{sc['evidence']}")
        sg_rows_html.append(
            f"<tr><td>{html.escape(span)}</td><td>{html.escape(sc['kind'])}</td><td>{html.escape(sc['evidence'])}</td></tr>"
        )

    md += ["", "## 完整话题时间轴与切片对照表（共 " + str(len(enriched_topics)) + " 段）", "", "| 序号 | 原片时间 | 时长 | 话题标题 | 对应切片文件名 | 内容详述 |", "|---:|---|---:|---|---|---|"]
    tl_rows_html = []
    for x in enriched_topics:
        span = f"{ts_hms(x['start'])}—{ts_hms(x['end'])}"
        dsec = round(x["end"] - x["start"], 1)
        md.append(f"| {x['index']:02d} | {span} | {dsec}s | {x['title']} | `{x['clip_name']}` | {x['detail']} |")
        tl_rows_html.append(
            f"<tr><td>{x['index']:02d}</td><td>{html.escape(span)}</td><td>{dsec}s</td>"
            f"<td><b>{html.escape(x['title'])}</b></td><td><code>{html.escape(x['clip_name'])}</code></td>"
            f"<td>{html.escape(x['detail'])}</td></tr>"
        )

    md += ["", "## 核查边界与免责说明", "", rv.get("verification_limits", "")]
    md_path = delivery / "直播内容详尽总结.md"
    md_path.write_text("\n".join(md) + "\n", encoding="utf-8")

    img_html = ""
    img_path = job / "report_assets" / f"{rec}.jpg"
    if img_path.is_file():
        b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
        img_html = f'<details open><summary>查看全片16帧均匀画面抽样（点击收起/展开）</summary><img alt="16帧画面抽样" src="data:image/jpeg;base64,{b64}"></details>'

    css = (
        'body{font:15px/1.72 system-ui,"Microsoft YaHei",sans-serif;color:#1f2937;background:#f4f6fb;margin:0}'
        'header.nav{position:sticky;top:0;z-index:20;background:rgba(255,255,255,.94);backdrop-filter:blur(8px);border-bottom:1px solid #dfe5f0;padding:10px 20px;display:flex;flex-wrap:wrap;gap:12px;align-items:center}'
        'header.nav a{color:#2c4a82;text-decoration:none;font-size:14px;padding:4px 10px;border-radius:6px;background:#eef2fa}'
        'header.nav a:hover{background:#dce5f5}'
        'main{max-width:1200px;margin:0 auto;padding:24px 20px 56px}'
        'h1{font-size:26px;margin:0 0 8px;color:#111827}h2{font-size:20px;color:#1e3a8a;margin-top:0}'
        '.sub{font-size:14px;color:#64748b;font-weight:400}'
        '.card{background:#fff;border:1px solid #dce3f0;border-radius:14px;padding:22px 24px;margin:18px 0;box-shadow:0 1px 3px rgba(15,23,42,.04)}'
        '.lead{background:#f8fafc;border-left:4px solid #3b82f6;padding:10px 14px;border-radius:6px;color:#334155}'
        '.seg-item{padding:10px 0;border-bottom:1px dashed #e2e8f0}.seg-item:last-child{border-bottom:none}'
        '.seg-head{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:4px}'
        '.badge{background:#1e40af;color:#fff;font-size:12px;padding:1px 7px;border-radius:999px;font-weight:600}'
        '.time{font-variant-numeric:tabular-nums;color:#475569;font-size:13px}'
        'code.clip,td code{background:#f1f5f9;color:#0f172a;padding:2px 6px;border-radius:5px;font-size:12px}'
        'table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:9px 10px;border-bottom:1px solid #e5e9f2;vertical-align:top}'
        'th{background:#f1f5f9}td:nth-child(1),td:nth-child(2),td:nth-child(3){white-space:nowrap;font-variant-numeric:tabular-nums}'
        '.scroll{overflow:auto}.note{color:#64748b;font-size:13.5px}img{max-width:100%;height:auto;border-radius:8px;margin-top:10px}'
        'input#q{padding:9px 12px;width:380px;max-width:100%;border:1px solid #cbd5e1;border-radius:8px;font:inherit}'
    )
    html_text = (
        f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{html.escape(doc_title)}</title><style>{css}</style></head><body>'
        f'<header class="nav"><b>目录导航</b>{"".join(nav_links)}'
        f'<a href="#highlights">高光汇总</a><a href="#singing">音乐线索</a><a href="#full-timeline">完整时间轴({len(enriched_topics)}段)</a></header>'
        f'<main><h1>{html.escape(doc_title)}</h1>'
        f'<div class="card"><p><b>主播</b>：{html.escape(streamer_name)}（UID {html.escape(str(plan.get("live_uid", "unknown")))} / 回放 {html.escape(str(entry.get("replay_id", "")))}）'
        f' ｜ <b>场次</b>：{html.escape(rec)}（{html.escape(str(entry.get("session_start_local", "")))} ~ {html.escape(str(entry.get("session_end_local", "")))}）'
        f' ｜ <b>原片总长</b>：{ts_hms(dur)}（{dur:.2f}s） ｜ <b>切片段落</b>：{len(enriched_topics)} 段</p>'
        f'<p>{html.escape(rv["summary"])}</p>'
        f'<p><b>视觉画面与形象实证：</b>{html.escape(rv.get("visual_notes", ""))}</p>{img_html}</div>'
        f'{"".join(chapters_html)}'
        f'<section id="highlights" class="card"><h2>重点高光候选汇总（{len(highlights)} 条）</h2>'
        f'<div class="scroll"><table><thead><tr><th>原片时间</th><th>优先级</th><th>看点</th><th>理由</th></tr></thead>'
        f'<tbody>{"".join(hl_rows_html)}</tbody></table></div></section>'
        f'<section id="singing" class="card"><h2>音乐与歌声核查线索（{len(singing)} 条）</h2>'
        f'<div class="scroll"><table><thead><tr><th>原片时间</th><th>判断</th><th>声学与文本证据</th></tr></thead>'
        f'<tbody>{"".join(sg_rows_html)}</tbody></table></div></section>'
        f'<section id="full-timeline" class="card"><h2>完整话题时间轴与切片文件对照表（{len(enriched_topics)} 段）</h2>'
        f'<p><input id="q" placeholder="筛选时间点、话题标题、切片文件名或关键词..."></p>'
        f'<details open><summary>展开/折叠完整 {len(enriched_topics)} 段对照表</summary><div class="scroll"><table>'
        f'<thead><tr><th>序号</th><th>原片时间</th><th>时长</th><th>话题标题</th><th>切片文件名</th><th>内容详述</th></tr></thead>'
        f'<tbody>{"".join(tl_rows_html)}</tbody></table></div></details>'
        f'<p class="note">{html.escape(rv.get("verification_limits", ""))}</p></section>'
        f'</main>'
        f'<script>document.getElementById("q").addEventListener("input",e=>{{const q=e.target.value.trim().toLowerCase();'
        f'document.querySelectorAll("#full-timeline tbody tr").forEach(tr=>{{tr.hidden=q&&!tr.textContent.toLowerCase().includes(q);}});}});</script>'
        f'</body></html>'
    )
    html_path = delivery / "直播内容详尽总结.html"
    html_path.write_text(html_text, encoding="utf-8")

    # 敏感信息扫描
    for out_f in (md_path, html_path):
        raw = out_f.read_bytes()
        for tok in (b"SESSDATA", b"bili_jct", b"live_key", b"http://upos", b"\xef\xbf\xbd"):
            if tok in raw:
                raise AssertionError(f"总结文件校验异常 {tok!r}: {out_f}")

    checks_list = verif.get("checks") or []
    rec_check = next((c for c in checks_list if c.get("recording") == rec), checks_list[0] if checks_list else {})
    chunks_reviewed = int(rec_check.get("transcript_chunks") or rv.get("transcript_chunks") or 0)
    basis_str = "；".join(rv.get("basis", [])) or str(verif.get("verification_boundary", ""))
    proof = {
        "state": "complete",
        "job_id": plan.get("job_id", job.name),
        "recording": rec,
        "streamer_name": streamer_name,
        "source_analysis_sha256": hashlib.sha256(analysis_path.read_bytes()).hexdigest(),
        "recordings": len(rec_names),
        "original_topic_rows": len(enriched_topics),
        "main_narrative_sections": len(chapters),
        "original_transcript_chunks_reviewed": chunks_reviewed,
        "basis": basis_str,
        "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
        "files": [
            {
                "name": f.name,
                "bytes": f.stat().st_size,
                "sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
            }
            for f in (md_path, html_path)
        ],
    }
    proof_path = delivery / "summary_verification.json"
    proof_path.write_text(json.dumps(proof, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(proof, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
