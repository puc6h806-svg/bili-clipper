#!/usr/bin/env python3
"""公网可视化时间轴与 Google Drive 分享链接门户生成器。

功能：
1. 枚举已上传至 Google Drive 的任务文件（rclone lsjson），并发调用 `rclone link`
   确保所有交付文件（时间轴文档 + 切分片段 + 清单）均已启用公开分享权限并拿到 FILE_ID；
2. 生成标准化的 `share_links.json`（含公开预览链接 view_url、直接下载链接 download_url 与文件夹直链）；
3. 结合 `analysis.json`、`public_plan.json`、`timeline_clips_manifest.json` 等生成单文件零依赖
   可视化交互网页（`reports/portal/index.html` 与 `reports/delivery/公网时间轴与切片下载页.html`）；
4. 支持一键将该网页同步上传至 Google Drive，或以 `--serve` 启动只读 HTTP 静态服务。
"""
from __future__ import annotations

import argparse
import base64
import datetime
import functools
import html
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from _paths import find_rclone as _find_rclone, get_root

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
ROOT = get_root()
JOBS_ROOT = ROOT / "jobs"
DEFAULT_CONFIG = ROOT / ".secrets" / "rclone.conf"


def find_rclone() -> str:
    return _find_rclone(ROOT)


def resolve_job_dir(spec: str) -> Path:
    if spec == "latest":
        candidates = [
            p for p in JOBS_ROOT.iterdir()
            if p.is_dir() and ((p / "status.json").is_file() or (p / "public_plan.json").is_file())
        ]
        if not candidates:
            raise FileNotFoundError(f"{JOBS_ROOT} 下无任务目录")
        return max(candidates, key=lambda p: p.stat().st_mtime).resolve()
    direct = Path(spec).expanduser()
    if direct.is_dir():
        return direct.resolve()
    under_jobs = JOBS_ROOT / spec
    if under_jobs.is_dir():
        return under_jobs.resolve()
    raise FileNotFoundError(f"未找到任务目录：{spec}")


def human_size(num: int) -> str:
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024 or unit == "TB":
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num} B"


def ts_hms(sec: float) -> str:
    s = max(0, int(round(sec)))
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def run_rclone_link(
    rclone_bin: str,
    cfg: Path,
    root_id_flags: list[str],
    target: str,
    retries: int = 8,
) -> str:
    last_err = ""
    for attempt in range(retries):
        proc = subprocess.run(
            [rclone_bin, "--config", str(cfg), *root_id_flags, "link", target],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("http")]
            if lines:
                return lines[-1]
        last_err = (proc.stderr or proc.stdout).strip()
        if attempt + 1 < retries:
            time.sleep(min(15.0, 1.2 * (2 ** attempt)))
    raise RuntimeError(f"rclone link {target} 失败：{last_err}")


def extract_drive_id(url: str) -> str:
    m = re.search(r"[?&]id=([A-Za-z0-9_-]+)", url) or re.search(r"/d/([A-Za-z0-9_-]+)", url) or re.search(r"/folders/([A-Za-z0-9_-]+)", url)
    if not m:
        raise ValueError(f"无法从链接解析 Google Drive ID：{url}")
    return m.group(1)


def build_link_record(rel_path: str, file_id: str, open_url: str, size_bytes: int, mime_type: str = "") -> dict:
    name = Path(rel_path).name
    if rel_path.startswith("reports/timeline_clips/") and rel_path.endswith(".mp4"):
        category = "clip"
    elif name == "timeline_clips_manifest.json":
        category = "manifest"
    else:
        category = "timeline_doc"
    return {
        "rel_path": rel_path,
        "name": name,
        "category": category,
        "size_bytes": size_bytes,
        "size_human": human_size(size_bytes),
        "mime_type": mime_type,
        "file_id": file_id,
        "open_url": open_url,
        "view_url": f"https://drive.google.com/file/d/{file_id}/view?usp=sharing",
        "download_url": f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t",
    }


def fetch_all_cloud_links(
    rclone_bin: str,
    cfg: Path,
    remote_path: str,
    root_id_flags: list[str],
    workers: int = 3,
) -> tuple[str, str | None, list[dict]]:
    """列出云端全部目标文件并批量开启公开只读分享链接。"""
    proc = subprocess.run(
        [rclone_bin, "--config", str(cfg), *root_id_flags, "lsjson", remote_path, "--recursive", "--files-only"],
        capture_output=True,
        text=True,
        check=True,
    )
    raw_items = json.loads(proc.stdout)
    # 排除门户自身旧产物与任何非交付文件，仅处理业务交付时间轴与片段
    target_items = [
        item
        for item in raw_items
        if item.get("Path", "").startswith("reports/delivery/")
        or item.get("Path", "").startswith("reports/timeline_clips/")
    ]
    target_items = [
        item
        for item in target_items
        if Path(item["Path"]).name not in {"index.html", "share_portal.html", "share_links.json", "公网时间轴与切片下载页.html"}
    ]

    print(f"正在为 {len(target_items)} 个云端文件校验/创建公开分享链接...", flush=True)
    folder_url = run_rclone_link(rclone_bin, cfg, root_id_flags, remote_path)
    clips_folder_url = None
    if any(x["Path"].startswith("reports/timeline_clips/") for x in target_items):
        clips_folder_url = run_rclone_link(rclone_bin, cfg, root_id_flags, f"{remote_path}/reports/timeline_clips")

    records: list[dict] = []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
        fut_map = {
            pool.submit(run_rclone_link, rclone_bin, cfg, root_id_flags, f"{remote_path}/{item['Path']}"): item
            for item in target_items
        }
        for fut in as_completed(fut_map):
            item = fut_map[fut]
            open_url = fut.result()
            fid = item.get("ID") or extract_drive_id(open_url)
            records.append(
                build_link_record(
                    rel_path=item["Path"],
                    file_id=fid,
                    open_url=open_url,
                    size_bytes=int(item.get("Size", 0)),
                    mime_type=str(item.get("MimeType", "")),
                )
            )

    records.sort(key=lambda x: (0 if x["category"] == "timeline_doc" else (1 if x["category"] == "clip" else 2), x["rel_path"]))
    return folder_url, clips_folder_url, records


def resolve_streamer_name(plan: dict, rv: dict) -> str:
    """根据审阅数据、门户主播列表与 UID 解析主播显示名称。"""
    for src in (rv.get("streamer_name"), plan.get("streamer_name")):
        if src:
            return str(src)
    uid = str(plan.get("live_uid") or "")
    streamers_file = ROOT / "portal" / "streamers.json"
    if streamers_file.is_file():
        try:
            reg = json.loads(streamers_file.read_text(encoding="utf-8"))
            st = (reg.get("streamers") or reg).get(uid)
            if isinstance(st, dict) and st.get("name"):
                return str(st["name"])
        except Exception:
            pass
    return f"UID {uid}" if uid else "未知主播"


def resolve_chapters(rv: dict, raw_topics: list, dur: float, job_id: str) -> list[dict]:
    """优先使用审阅 JSON 章节；否则按话题等分章节。"""
    palette = ["#6366f1", "#0ea5e9", "#10b981", "#f59e0b", "#ec4899", "#8b5cf6", "#14b8a6"]
    if isinstance(rv.get("chapters"), list) and rv["chapters"]:
        return [
            {
                "id": str(c.get("id") or f"ch{idx+1}"),
                "title": str(c["title"]),
                "color": str(c.get("color") or palette[idx % len(palette)]),
                "start_sec": float(c["start_sec"]),
                "end_sec": min(float(c["end_sec"]), dur),
                "intro": str(c.get("intro", "")),
            }
            for idx, c in enumerate(rv["chapters"])
        ]
    n = len(raw_topics)
    if n == 0:
        return [{"id": "ch1", "title": "第一阶段 全场实录", "color": palette[0], "start_sec": 0.0, "end_sec": dur, "intro": rv.get("summary", "")}]
    buckets = min(5, max(1, (n + 4) // 5)) if n > 4 else 1
    step = max(1, (n + buckets - 1) // buckets)
    out = []
    for bi in range(buckets):
        grp = raw_topics[bi * step : (bi + 1) * step]
        if not grp:
            continue
        cs, ce = float(grp[0][0]), min(float(grp[-1][1]), dur)
        titles = "、".join(str(x[2]) for x in grp[:3])
        out.append({
            "id": f"ch{bi+1}",
            "title": f"第{bi+1}阶段 {grp[0][2]}" if len(grp) == 1 else f"第{bi+1}阶段 {grp[0][2]} 等",
            "color": palette[bi % len(palette)],
            "start_sec": cs,
            "end_sec": ce,
            "intro": f"包含 {titles} 等共 {len(grp)} 段（{ts_hms(cs)} — {ts_hms(ce)}）。",
        })
    return out


def assign_chapter(start_sec: float, chapters: list[dict]) -> str:
    for c in chapters:
        if c["start_sec"] <= start_sec < c["end_sec"]:
            return c["id"]
    return chapters[-1]["id"] if chapters else "ch1"


def render_portal_html(portal_data: dict, contact_sheet_b64: str | None) -> str:
    data_json = json.dumps(portal_data, ensure_ascii=False).replace("</", "<\\/")
    page_title = html.escape(str((portal_data.get("meta") or {}).get("title") or "可视化时间轴与云端切片下载中心"))
    sheet_block = ""
    if contact_sheet_b64:
        sheet_block = (
            '<details class="card" id="sec-visual">'
            '<summary class="sec-summary">🖼️ 16 帧全片抽样画面实证与视觉笔记（点击展开/收起）</summary>'
            f'<p class="muted" id="visual-notes-text"></p>'
            f'<img class="sheet-img" alt="16帧画面抽样" src="data:image/jpeg;base64,{contact_sheet_b64}" />'
            '</details>'
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>{page_title}</title>
<style>
:root {{
  --bg: #f3f6fb;
  --surface: #ffffff;
  --surface-2: #f8fafc;
  --text: #0f172a;
  --muted: #64748b;
  --border: #e2e8f0;
  --primary: #2563eb;
  --primary-hover: #1d4ed8;
  --accent: #f59e0b;
  --danger: #ef4444;
  --success: #10b981;
  --shadow: 0 4px 20px rgba(15, 23, 42, .06);
}}
html.dark {{
  --bg: #0b1120;
  --surface: #111827;
  --surface-2: #1e293b;
  --text: #f1f5f9;
  --muted: #94a3b8;
  --border: #273449;
  --primary: #3b82f6;
  --primary-hover: #60a5fa;
  --shadow: 0 4px 24px rgba(0, 0, 0, .35);
}}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font: 15px/1.65 system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); transition: background .2s, color .2s; }}
a {{ color: var(--primary); text-decoration: none; }}
.topbar {{ position: sticky; top: 0; z-index: 40; backdrop-filter: blur(12px); background: color-mix(in srgb, var(--surface) 88%, transparent); border-bottom: 1px solid var(--border); padding: 10px 20px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }}
.topbar .brand {{ display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; }}
.topbar .actions {{ display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }}
.wrap {{ max-width: 1280px; margin: 0 auto; padding: 20px 18px 80px; }}
.hero {{ background: linear-gradient(135deg, #1e293b 0%, #312e81 55%, #0f172a 100%); color: #f8fafc; border-radius: 18px; padding: 24px 26px; box-shadow: var(--shadow); margin-bottom: 18px; }}
.hero h1 {{ margin: 0 0 8px; font-size: 24px; line-height: 1.3; }}
.hero-meta {{ display: flex; flex-wrap: wrap; gap: 10px 18px; font-size: 13.5px; color: #cbd5e1; margin-bottom: 14px; }}
.hero-summary {{ margin: 0 0 16px; font-size: 14.5px; color: #e2e8f0; line-height: 1.75; }}
.hero-btns {{ display: flex; flex-wrap: wrap; gap: 10px; }}
.btn {{ display: inline-flex; align-items: center; gap: 6px; padding: 7px 14px; border-radius: 9px; border: 1px solid var(--border); background: var(--surface); color: var(--text); cursor: pointer; font: inherit; font-size: 13.5px; font-weight: 600; transition: all .15s; }}
.btn:hover {{ transform: translateY(-1px); border-color: var(--primary); }}
.btn-primary {{ background: var(--primary); color: #fff; border-color: var(--primary); }}
.btn-primary:hover {{ background: var(--primary-hover); color: #fff; }}
.btn-ghost {{ background: rgba(255,255,255,.12); color: #fff; border-color: rgba(255,255,255,.26); }}
.btn-ghost:hover {{ background: rgba(255,255,255,.22); border-color: #fff; }}
.btn-sm {{ padding: 5px 10px; font-size: 12.5px; border-radius: 7px; }}
.card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 18px 20px; margin-bottom: 18px; box-shadow: var(--shadow); }}
.sec-title {{ margin: 0 0 12px; font-size: 18px; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }}
.sec-summary {{ cursor: pointer; font-weight: 700; font-size: 16px; }}
.muted {{ color: var(--muted); font-size: 13.5px; }}
.doc-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(260px, 1fr)); gap: 12px; }}
.doc-card {{ background: var(--surface-2); border: 1px solid var(--border); border-radius: 11px; padding: 12px 14px; display: flex; flex-direction: column; justify-content: space-between; gap: 10px; }}
.doc-name {{ font-weight: 700; font-size: 14px; word-break: break-all; }}
.doc-actions {{ display: flex; gap: 6px; flex-wrap: wrap; }}

/* Interactive Timeline Bar */
.tl-visual-wrap {{ position: relative; padding: 34px 0 10px; user-select: none; }}
.tl-markers-track {{ position: relative; height: 28px; margin-bottom: 6px; }}
.tl-marker {{ position: absolute; transform: translateX(-50%); top: 0; cursor: pointer; font-size: 15px; line-height: 1; padding: 3px 5px; border-radius: 6px; transition: transform .15s; }}
.tl-marker:hover {{ transform: translateX(-50%) scale(1.28); z-index: 5; }}
.tl-marker.music {{ top: 2px; color: #06b6d4; }}
.tl-bar {{ display: flex; width: 100%; height: 34px; border-radius: 10px; overflow: hidden; background: var(--surface-2); border: 1px solid var(--border); }}
.tl-seg {{ height: 100%; min-width: 5px; border-right: 1px solid rgba(255,255,255,.35); cursor: pointer; position: relative; transition: filter .15s, transform .15s; }}
.tl-seg:last-child {{ border-right: none; }}
.tl-seg:hover {{ filter: brightness(1.16); transform: scaleY(1.08); z-index: 3; }}
.tl-scale {{ display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-top: 6px; font-variant-numeric: tabular-nums; }}
.legend {{ display: flex; flex-wrap: wrap; gap: 12px; font-size: 12.5px; margin-top: 10px; }}
.legend-item {{ display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }}
.dot {{ width: 11px; height: 11px; border-radius: 3px; display: inline-block; }}
#tl-tooltip {{ position: fixed; pointer-events: none; z-index: 100; background: #0f172a; color: #f8fafc; padding: 8px 12px; border-radius: 8px; font-size: 12.5px; max-width: 320px; box-shadow: 0 8px 24px rgba(0,0,0,.35); display: none; line-height: 1.5; }}

/* Tabs & Filters */
.tabs {{ display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }}
.tab {{ padding: 8px 16px; border-radius: 10px; border: 1px solid var(--border); background: var(--surface); cursor: pointer; font-weight: 600; font-size: 14px; color: var(--muted); }}
.tab.active {{ background: var(--primary); color: #fff; border-color: var(--primary); }}
.filter-bar {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 14px; }}
.search-input {{ flex: 1 1 260px; padding: 9px 13px; border-radius: 9px; border: 1px solid var(--border); background: var(--surface-2); color: var(--text); font: inherit; }}
.chips {{ display: flex; flex-wrap: wrap; gap: 7px; }}
.chip {{ padding: 5px 11px; border-radius: 999px; font-size: 12.5px; border: 1px solid var(--border); background: var(--surface-2); color: var(--text); cursor: pointer; }}
.chip.active {{ background: var(--primary); color: #fff; border-color: var(--primary); }}

/* Segment Cards */
.seg-list {{ display: flex; flex-direction: column; gap: 12px; }}
.seg-card {{ background: var(--surface); border: 1px solid var(--border); border-left: 5px solid var(--primary); border-radius: 12px; padding: 14px 16px; box-shadow: var(--shadow); transition: box-shadow .2s, border-color .2s; }}
.seg-card.pulse {{ box-shadow: 0 0 0 3px rgba(37,99,235,.35), var(--shadow); }}
.seg-top {{ display: flex; justify-content: space-between; gap: 12px; flex-wrap: wrap; align-items: flex-start; }}
.seg-meta {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 6px; }}
.seg-idx {{ font-weight: 800; font-size: 13px; padding: 2px 8px; border-radius: 6px; color: #fff; }}
.seg-time {{ font-variant-numeric: tabular-nums; font-weight: 700; font-size: 13.5px; }}
.seg-dur {{ font-size: 12.5px; color: var(--muted); }}
.seg-title {{ font-size: 16.5px; font-weight: 700; margin: 2px 0 6px; }}
.seg-detail {{ margin: 0 0 10px; font-size: 14px; color: var(--text); }}
.badges {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }}
.hl-badge {{ display: inline-flex; align-items: center; gap: 5px; font-size: 12px; padding: 3px 9px; border-radius: 6px; background: rgba(245,158,11,.14); color: #b45309; border: 1px solid rgba(245,158,11,.35); }}
html.dark .hl-badge {{ color: #fbbf24; }}
.hl-badge.high {{ background: rgba(239,68,68,.12); color: #b91c1c; border-color: rgba(239,68,68,.35); }}
html.dark .hl-badge.high {{ color: #f87171; }}
.sg-badge {{ display: inline-flex; align-items: center; gap: 5px; font-size: 12px; padding: 3px 9px; border-radius: 6px; background: rgba(6,182,212,.14); color: #0e7490; border: 1px solid rgba(6,182,212,.35); }}
html.dark .sg-badge {{ color: #22d3ee; }}
.seg-footer {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; border-top: 1px dashed var(--border); padding-top: 10px; }}
.clip-info {{ display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--muted); }}
.clip-info code {{ background: var(--surface-2); padding: 2px 6px; border-radius: 5px; color: var(--text); }}

/* Tables */
.scroll {{ overflow-x: auto; }}
table {{ width: 100%; border-collapse: collapse; font-size: 13.5px; }}
th, td {{ text-align: left; padding: 10px 9px; border-bottom: 1px solid var(--border); vertical-align: top; }}
th {{ background: var(--surface-2); font-weight: 700; white-space: nowrap; }}
td.mono {{ font-variant-numeric: tabular-nums; white-space: nowrap; }}
.sheet-img {{ width: 100%; height: auto; border-radius: 10px; margin-top: 10px; border: 1px solid var(--border); }}

/* Batch Bar */
.batch-bar {{ position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%); z-index: 50; background: #0f172a; color: #f8fafc; padding: 10px 16px; border-radius: 14px; box-shadow: 0 10px 30px rgba(0,0,0,.35); display: none; gap: 10px; align-items: center; flex-wrap: wrap; max-width: 94vw; }}
.toast {{ position: fixed; right: 20px; bottom: 20px; z-index: 90; background: #10b981; color: #fff; padding: 9px 15px; border-radius: 9px; font-weight: 600; font-size: 13.5px; display: none; box-shadow: 0 6px 20px rgba(0,0,0,.22); }}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">📺 {page_title}</div>
  <div class="actions">
    <a class="btn btn-sm" id="top-folder-btn" target="_blank" rel="noopener">📂 打开云端总目录</a>
    <a class="btn btn-sm" id="top-clips-folder-btn" target="_blank" rel="noopener">🎬 打开切片文件夹</a>
    <button class="btn btn-sm" id="theme-toggle">🌓 切换明暗主题</button>
  </div>
</header>

<div class="wrap">
  <section class="hero">
    <h1 id="hero-title"></h1>
    <div class="hero-meta" id="hero-meta"></div>
    <p class="hero-summary" id="hero-summary"></p>
    <div class="hero-btns" id="hero-btns"></div>
  </section>

  <section class="card">
    <div class="sec-title">
      <span>🧭 全片交互式时间轴与高光/音乐标记图谱（点击任意段落或标记立即定位下载）</span>
      <span class="muted" id="tl-total-hint"></span>
    </div>
    <div class="tl-visual-wrap">
      <div class="tl-markers-track" id="tl-markers"></div>
      <div class="tl-bar" id="tl-bar"></div>
      <div class="tl-scale" id="tl-scale"></div>
    </div>
    <div class="legend" id="tl-legend"></div>
  </section>

  <section class="card">
    <div class="sec-title">
      <span>📄 时间轴文件与报告直链下载（点击即可下载或在线预览）</span>
      <span class="muted">全部链接均已配置 Google Drive 公开可读分享权限</span>
    </div>
    <div class="doc-grid" id="doc-grid"></div>
  </section>

  <div class="tabs">
    <button class="tab active" data-tab="segments">🎬 按时间轴分段查看与下载 (<span id="cnt-seg">0</span>)</button>
    <button class="tab" data-tab="markers">⭐ 高光与音乐标记索引 (<span id="cnt-mk">0</span>)</button>
    <button class="tab" data-tab="allfiles">☁️ 全部云端文件分享直链清单 (<span id="cnt-all">0</span>)</button>
  </div>

  <section id="panel-segments">
    <div class="card">
      <div class="filter-bar">
        <input type="search" class="search-input" id="search-input" placeholder="搜索时间点、标题、高光看点、连麦人物或文件名..." />
        <button class="btn btn-sm" id="btn-select-visible">☑️ 全选当前筛选片段</button>
        <button class="btn btn-sm" id="btn-clear-select">清空勾选</button>
      </div>
      <div class="chips" id="filter-chips"></div>
    </div>
    <div class="seg-list" id="seg-list"></div>
  </section>

  <section id="panel-markers" class="card" hidden>
    <div class="sec-title"><span>⭐ 重点高光标记（点击右侧按钮直达所属时间轴切片下载）</span></div>
    <div class="scroll"><table id="hl-table"><thead><tr><th>时间区间</th><th>优先级</th><th>高光标记</th><th>说明</th><th>对应云端切片下载</th></tr></thead><tbody></tbody></table></div>
    <div class="sec-title" style="margin-top:22px"><span>🎵 音乐与歌声核查线索（含验证边界）</span></div>
    <div class="scroll"><table id="sg-table"><thead><tr><th>时间区间</th><th>类型判断</th><th>声学与文本依据</th><th>对应云端切片下载</th></tr></thead><tbody></tbody></table></div>
  </section>

  <section id="panel-allfiles" class="card" hidden>
    <div class="sec-title">
      <span>☁️ 云端全部文件分享链接汇总表</span>
      <button class="btn btn-sm btn-primary" id="btn-copy-all-urls">📋 复制全部直链</button>
    </div>
    <div class="scroll"><table id="allfiles-table"><thead><tr><th>#</th><th>分类</th><th>云端文件路径</th><th>大小</th><th>分享与下载操作</th></tr></thead><tbody></tbody></table></div>
  </section>

  {sheet_block}

  <footer class="card muted" id="footer-limits"></footer>
</div>

<div id="tl-tooltip"></div>
<div class="batch-bar" id="batch-bar">
  <span id="batch-count">已选择 0 个片段</span>
  <button class="btn btn-sm btn-primary" id="batch-copy-dl">📋 复制直接下载链接</button>
  <button class="btn btn-sm" id="batch-copy-view">🔗 复制分享页链接</button>
  <button class="btn btn-sm" id="batch-copy-aria2">⬇️ 复制 aria2 / curl 下载命令</button>
</div>
<div class="toast" id="toast"></div>

<script>
const PORTAL_DATA = {data_json};

const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[m]));
const showToast = msg => {{
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.style.display = 'none', 2200);
}};
async function copyText(text, label = '链接') {{
  try {{
    await navigator.clipboard.writeText(text);
    showToast(`已复制${{label}}到剪贴板`);
  }} catch {{
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    showToast(`已复制${{label}}到剪贴板`);
  }}
}}

// Theme
document.getElementById('theme-toggle').addEventListener('click', () => {{
  document.documentElement.classList.toggle('dark');
  localStorage.setItem('bili_clipper_portal_theme', document.documentElement.classList.contains('dark') ? 'dark' : 'light');
}});
if (localStorage.getItem('bili_clipper_portal_theme') === 'dark') document.documentElement.classList.add('dark');

const D = PORTAL_DATA;
const chapMap = Object.fromEntries(D.chapters.map(c => [c.id, c]));
const selectedClipPaths = new Set();

// Header & Hero
document.getElementById('top-folder-btn').href = D.meta.folder_url || '#';
const clipsFolderBtn = document.getElementById('top-clips-folder-btn');
if (D.meta.clips_folder_url) clipsFolderBtn.href = D.meta.clips_folder_url;
else clipsFolderBtn.style.display = 'none';

document.getElementById('hero-title').textContent = D.meta.title;
document.getElementById('hero-meta').innerHTML = [
  `👤 主播：${{esc(D.meta.streamer)}} (UID ${{esc(D.meta.uid)}})`,
  `📅 场次：${{esc(D.meta.recording)}} (${{esc(D.meta.session_window)}})`,
  `⏱️ 总时长：${{esc(D.meta.duration_hms)}}`,
  `🎞️ 时间轴分段：${{D.topics.length}} 段`,
  `⭐ 高光标记：${{D.highlights.length}} 处`,
  `💾 云端文件：${{D.all_cloud_files.length}} 个 (${{esc(D.meta.total_cloud_human)}})`,
].map(x => `<span>${{x}}</span>`).join('');
document.getElementById('hero-summary').textContent = D.meta.summary;

const csvDoc = D.all_cloud_files.find(f => f.name === '话题时间轴.csv');
const htmlDoc = D.all_cloud_files.find(f => f.name === '直播内容详尽总结.html');
const heroBtns = [];
if (D.meta.folder_url) heroBtns.push(`<a class="btn btn-primary" href="${{esc(D.meta.folder_url)}}" target="_blank" rel="noopener">📂 打开 Google Drive 云端目录</a>`);
if (csvDoc) heroBtns.push(`<a class="btn btn-ghost" href="${{esc(csvDoc.download_url)}}" target="_blank" rel="noopener">📊 下载 话题时间轴.csv</a>`);
if (htmlDoc) heroBtns.push(`<a class="btn btn-ghost" href="${{esc(htmlDoc.download_url)}}" target="_blank" rel="noopener">📑 下载 直播内容详尽总结.html</a>`);
document.getElementById('hero-btns').innerHTML = heroBtns.join('');

// Visual Timeline Map
const totalDur = D.meta.duration_sec;
document.getElementById('tl-total-hint').textContent = `总长 ${{D.meta.duration_hms}} · 共 ${{D.topics.length}} 段 · ${{D.highlights.length}} 处高光 · ${{D.singing.length}} 处音乐线索`;
const bar = document.getElementById('tl-bar');
const markersTrack = document.getElementById('tl-markers');
const tooltip = document.getElementById('tl-tooltip');

function bindTooltip(el, htmlStr) {{
  el.addEventListener('mouseenter', e => {{
    tooltip.innerHTML = htmlStr;
    tooltip.style.display = 'block';
  }});
  el.addEventListener('mousemove', e => {{
    tooltip.style.left = Math.min(window.innerWidth - 335, e.clientX + 12) + 'px';
    tooltip.style.top = (e.clientY + 14) + 'px';
  }});
  el.addEventListener('mouseleave', () => tooltip.style.display = 'none');
}}

function jumpToSegment(idx) {{
  switchTab('segments');
  activeFilter = 'all';
  document.getElementById('search-input').value = '';
  renderChips();
  renderSegments();
  const card = document.getElementById(`seg-${{idx}}`);
  if (card) {{
    card.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
    card.classList.add('pulse');
    setTimeout(() => card.classList.remove('pulse'), 1800);
  }}
}}

D.topics.forEach(t => {{
  const pct = ((t.end_sec - t.start_sec) / totalDur) * 100;
  const ch = chapMap[t.chapter_id] || D.chapters[0];
  const seg = document.createElement('div');
  seg.className = 'tl-seg';
  seg.style.width = pct + '%';
  seg.style.background = ch.color;
  bindTooltip(seg, `<b>#${{String(t.index).padStart(2,'0')}} ${{esc(t.title)}}</b><br>${{t.start_hms}} — ${{t.end_hms}} (${{t.duration_sec}}s)<br>${{t.clip ? '📦 ' + esc(t.clip.size_human) : ''}}`);
  seg.addEventListener('click', () => jumpToSegment(t.index));
  bar.appendChild(seg);
}});

D.highlights.forEach(h => {{
  const midPct = (((h.start + h.end) / 2) / totalDur) * 100;
  const mk = document.createElement('div');
  mk.className = 'tl-marker';
  mk.style.left = Math.max(1, Math.min(99, midPct)) + '%';
  mk.textContent = h.priority === '高' ? '🔥' : (h.priority === '中' ? '⭐' : '✨');
  bindTooltip(mk, `<b>[${{esc(h.priority)}}高光] ${{esc(h.label)}}</b><br>${{esc(h.span_hms)}}<br>${{esc(h.reason)}}`);
  mk.addEventListener('click', () => jumpToSegment(h.topic_index));
  markersTrack.appendChild(mk);
}});

D.singing.forEach(s => {{
  const midPct = (((s.start + s.end) / 2) / totalDur) * 100;
  const mk = document.createElement('div');
  mk.className = 'tl-marker music';
  mk.style.left = Math.max(1, Math.min(99, midPct)) + '%';
  mk.textContent = '🎵';
  bindTooltip(mk, `<b>[音乐线索] ${{esc(s.kind)}}</b><br>${{esc(s.span_hms)}}<br>${{esc(s.evidence)}}`);
  mk.addEventListener('click', () => jumpToSegment(s.topic_index));
  markersTrack.appendChild(mk);
}});

document.getElementById('tl-scale').innerHTML = [0, 0.25, 0.5, 0.75, 1].map(r => {{
  const s = Math.round(totalDur * r);
  const hh = String(Math.floor(s / 3600)).padStart(2, '0');
  const mm = String(Math.floor(s % 3600 / 60)).padStart(2, '0');
  const ss = String(s % 60).padStart(2, '0');
  return `<span>${{hh}}:${{mm}}:${{ss}}</span>`;
}}).join('');

document.getElementById('tl-legend').innerHTML = D.chapters.map(c =>
  `<span class="legend-item" data-ch="${{c.id}}"><span class="dot" style="background:${{c.color}}"></span>${{esc(c.title)}}</span>`
).join('') + `<span class="legend-item" data-ch="highlights">🔥/⭐ 高光标记</span><span class="legend-item" data-ch="music">🎵 音乐线索</span>`;

document.getElementById('tl-legend').addEventListener('click', e => {{
  const item = e.target.closest('.legend-item');
  if (!item) return;
  switchTab('segments');
  activeFilter = item.dataset.ch;
  renderChips();
  renderSegments();
}});

// Unified delegated actions for copy & jump
document.addEventListener('click', e => {{
  const cp = e.target.closest('[data-copy]');
  if (cp) {{
    copyText(cp.dataset.copy, cp.dataset.label || '链接');
    return;
  }}
  const jp = e.target.closest('[data-jump]');
  if (jp) {{
    jumpToSegment(Number(jp.dataset.jump));
  }}
}});

// Docs grid
const docFiles = D.all_cloud_files.filter(f => f.category !== 'clip');
document.getElementById('doc-grid').innerHTML = docFiles.map(f => `
  <div class="doc-card">
    <div>
      <div class="doc-name">${{esc(f.name)}}</div>
      <div class="muted">${{esc(f.rel_path)}} · ${{esc(f.size_human)}}</div>
    </div>
    <div class="doc-actions">
      <a class="btn btn-sm btn-primary" href="${{esc(f.download_url)}}" target="_blank" rel="noopener">⬇️ 点击下载</a>
      <a class="btn btn-sm" href="${{esc(f.view_url)}}" target="_blank" rel="noopener">👁️ 在线查看</a>
      <button class="btn btn-sm" data-copy="${{esc(f.download_url)}}" data-label="下载链接">📋 复制</button>
    </div>
  </div>
`).join('');

// Tabs
function switchTab(tab) {{
  document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  document.getElementById('panel-segments').hidden = tab !== 'segments';
  document.getElementById('panel-markers').hidden = tab !== 'markers';
  document.getElementById('panel-allfiles').hidden = tab !== 'allfiles';
}}
document.querySelectorAll('.tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

document.getElementById('cnt-seg').textContent = D.topics.length;
document.getElementById('cnt-mk').textContent = D.highlights.length + D.singing.length;
document.getElementById('cnt-all').textContent = D.all_cloud_files.length;

// Filter chips & segments
let activeFilter = 'all';
const chipDefs = [
  ['all', `全部 (${{D.topics.length}})`],
  ['highlights', `🔥 仅看含高光 (${{D.topics.filter(t => t.highlights.length).length}})`],
  ['music', `🎵 仅看含音乐线索 (${{D.topics.filter(t => t.singing.length).length}})`],
  ...D.chapters.map(c => [c.id, c.title.split(' ')[0]]),
];
function renderChips() {{
  document.getElementById('filter-chips').innerHTML = chipDefs.map(([k, label]) =>
    `<button class="chip ${{activeFilter === k ? 'active' : ''}}" data-f="${{k}}">${{esc(label)}}</button>`
  ).join('');
}}
document.getElementById('filter-chips').addEventListener('click', e => {{
  const btn = e.target.closest('.chip');
  if (!btn) return;
  activeFilter = btn.dataset.f;
  renderChips();
  renderSegments();
}});
document.getElementById('search-input').addEventListener('input', () => renderSegments());

function getFilteredTopics() {{
  const q = document.getElementById('search-input').value.trim().toLowerCase();
  return D.topics.filter(t => {{
    if (activeFilter === 'highlights' && !t.highlights.length) return false;
    if (activeFilter === 'music' && !t.singing.length) return false;
    if (activeFilter.startsWith('ch') && t.chapter_id !== activeFilter) return false;
    if (q) {{
      const blob = [
        t.index, t.start_hms, t.end_hms, t.title, t.detail,
        t.clip ? t.clip.name : '',
        ...t.highlights.map(h => h.label + ' ' + h.reason),
        ...t.singing.map(s => s.kind + ' ' + s.evidence),
      ].join(' ').toLowerCase();
      if (!blob.includes(q)) return false;
    }}
    return true;
  }});
}}

function refreshBatchBar() {{
  const barEl = document.getElementById('batch-bar');
  document.getElementById('batch-count').textContent = `已选择 ${{selectedClipPaths.size}} 个视频片段`;
  barEl.style.display = selectedClipPaths.size > 0 ? 'flex' : 'none';
}}

function renderSegments() {{
  const items = getFilteredTopics();
  const list = document.getElementById('seg-list');
  if (!items.length) {{
    list.innerHTML = '<div class="card muted">未找到匹配的时间轴分段。</div>';
    return;
  }}
  list.innerHTML = items.map(t => {{
    const ch = chapMap[t.chapter_id] || D.chapters[0];
    const badges = [
      ...t.highlights.map(h => `<span class="hl-badge ${{h.priority === '高' ? 'high' : ''}}">🔥 [${{esc(h.priority)}}高光] ${{esc(h.label)}}（${{esc(h.span_hms)}}）</span>`),
      ...t.singing.map(s => `<span class="sg-badge">🎵 ${{esc(s.kind)}}（${{esc(s.span_hms)}}）</span>`),
    ].join('');
    const clipHtml = t.clip ? `
      <div class="clip-info">
        <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer">
          <input type="checkbox" class="clip-check" data-rel="${{esc(t.clip.rel_path)}}" ${{selectedClipPaths.has(t.clip.rel_path) ? 'checked' : ''}} />
          <span>选中</span>
        </label>
        <code>${{esc(t.clip.name)}}</code>
        <span>${{esc(t.clip.size_human)}}</span>
      </div>
      <div class="doc-actions">
        <a class="btn btn-sm btn-primary" href="${{esc(t.clip.download_url)}}" target="_blank" rel="noopener">⬇️ 点击下载切片</a>
        <a class="btn btn-sm" href="${{esc(t.clip.view_url)}}" target="_blank" rel="noopener">▶️ 云盘在线看</a>
        <button class="btn btn-sm" data-copy="${{esc(t.clip.download_url)}}" data-label="下载直链">📋 复制下载直链</button>
        <button class="btn btn-sm" data-copy="${{esc(t.clip.view_url)}}" data-label="分享链接">🔗 分享链</button>
      </div>` : '<span class="muted">（未匹配到云端视频文件）</span>';

    return `
      <article class="seg-card" id="seg-${{t.index}}" style="border-left-color:${{ch.color}}">
        <div class="seg-top">
          <div class="seg-meta">
            <span class="seg-idx" style="background:${{ch.color}}">#${{String(t.index).padStart(2,'0')}}</span>
            <span class="seg-time">${{esc(t.start_hms)}} — ${{esc(t.end_hms)}}</span>
            <span class="seg-dur">时长 ${{t.duration_sec}}s · ${{esc(ch.title)}}</span>
          </div>
        </div>
        <div class="seg-title">${{esc(t.title)}}</div>
        ${{badges ? `<div class="badges">${{badges}}</div>` : ''}}
        <p class="seg-detail">${{esc(t.detail)}}</p>
        <div class="seg-footer">${{clipHtml}}</div>
      </article>`;
  }}).join('');
}}

document.getElementById('seg-list').addEventListener('change', e => {{
  const cb = e.target.closest('.clip-check');
  if (!cb) return;
  if (cb.checked) selectedClipPaths.add(cb.dataset.rel);
  else selectedClipPaths.delete(cb.dataset.rel);
  refreshBatchBar();
}});

document.getElementById('btn-select-visible').addEventListener('click', () => {{
  getFilteredTopics().forEach(t => {{ if (t.clip) selectedClipPaths.add(t.clip.rel_path); }});
  renderSegments();
  refreshBatchBar();
}});
document.getElementById('btn-clear-select').addEventListener('click', () => {{
  selectedClipPaths.clear();
  renderSegments();
  refreshBatchBar();
}});

const fileByRel = Object.fromEntries(D.all_cloud_files.map(f => [f.rel_path, f]));
document.getElementById('batch-copy-dl').addEventListener('click', () => {{
  const urls = [...selectedClipPaths].sort().map(r => fileByRel[r]?.download_url).filter(Boolean);
  copyText(urls.join('\\n'), `${{urls.length}}条直接下载链接`);
}});
document.getElementById('batch-copy-view').addEventListener('click', () => {{
  const urls = [...selectedClipPaths].sort().map(r => fileByRel[r]?.view_url).filter(Boolean);
  copyText(urls.join('\\n'), `${{urls.length}}条分享页链接`);
}});
document.getElementById('batch-copy-aria2').addEventListener('click', () => {{
  const cmds = [...selectedClipPaths].sort().map(r => {{
    const f = fileByRel[r];
    return f ? `curl -L -o "${{f.name}}" "${{f.download_url}}"` : '';
  }}).filter(Boolean);
  copyText(cmds.join('\\n'), `${{cmds.length}}条下载命令`);
}});

// Markers table
document.querySelector('#hl-table tbody').innerHTML = D.highlights.map(h => {{
  const t = D.topics.find(x => x.index === h.topic_index);
  const btn = t?.clip ? `<a class="btn btn-sm btn-primary" href="${{esc(t.clip.download_url)}}" target="_blank" rel="noopener">⬇️ 下载 #${{String(t.index).padStart(2,'0')}} (${{esc(t.clip.size_human)}})</a> <button class="btn btn-sm" data-jump="${{t.index}}">定位</button>` : '';
  return `<tr><td class="mono">${{esc(h.span_hms)}}</td><td><b>${{esc(h.priority)}}</b></td><td><b>${{esc(h.label)}}</b></td><td>${{esc(h.reason)}}</td><td class="mono">${{btn}}</td></tr>`;
}}).join('');

document.querySelector('#sg-table tbody').innerHTML = D.singing.map(s => {{
  const t = D.topics.find(x => x.index === s.topic_index);
  const btn = t?.clip ? `<a class="btn btn-sm btn-primary" href="${{esc(t.clip.download_url)}}" target="_blank" rel="noopener">⬇️ 下载 #${{String(t.index).padStart(2,'0')}}</a> <button class="btn btn-sm" data-jump="${{t.index}}">定位</button>` : '';
  return `<tr><td class="mono">${{esc(s.span_hms)}}</td><td>${{esc(s.kind)}}</td><td>${{esc(s.evidence)}}</td><td class="mono">${{btn}}</td></tr>`;
}}).join('');

// All cloud files table
document.querySelector('#allfiles-table tbody').innerHTML = D.all_cloud_files.map((f, i) => `
  <tr>
    <td class="mono">${{i + 1}}</td>
    <td>${{f.category === 'clip' ? '🎬 视频片段' : (f.category === 'manifest' ? '📋 索引清单' : '📄 时间轴文档')}}</td>
    <td><code>${{esc(f.rel_path)}}</code></td>
    <td class="mono">${{esc(f.size_human)}}</td>
    <td class="mono">
      <a class="btn btn-sm btn-primary" href="${{esc(f.download_url)}}" target="_blank" rel="noopener">⬇️ 点击下载</a>
      <a class="btn btn-sm" href="${{esc(f.view_url)}}" target="_blank" rel="noopener">🔗 分享页</a>
      <button class="btn btn-sm" data-copy="${{esc(f.download_url)}}" data-label="下载直链">📋 复制</button>
    </td>
  </tr>
`).join('');
document.getElementById('btn-copy-all-urls').addEventListener('click', () => {{
  copyText(D.all_cloud_files.map(f => `${{f.name}}\\t${{f.download_url}}`).join('\\n'), '全部文件链接');
}});

if (document.getElementById('visual-notes-text')) {{
  document.getElementById('visual-notes-text').textContent = D.meta.visual_notes;
}}
document.getElementById('footer-limits').innerHTML = `<b>核查边界与使用说明：</b>${{esc(D.meta.verification_limits)}}<br>页面生成时间：${{esc(D.meta.generated_at)}} · 若浏览器在点击大文件(&gt;100MB)直接下载时显示 Google Drive 官方病毒扫描确认页，点击“仍要下载”即可开始全速下载。`;

renderChips();
renderSegments();
</script>
</body>
</html>
"""


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="bili-clipper share-portal",
        description="为 Google Drive 云端时间轴与片段生成公开分享链接，并构建可视化公网网页",
    )
    ap.add_argument("target", nargs="?", default="latest", help="任务目录/任务名/latest（默认 latest）")
    ap.add_argument("--remote", default=os.environ.get("RCLONE_REMOTE", "gdrive"))
    ap.add_argument("--dest-root", default=os.environ.get("GDRIVE_DEST_ROOT", "bili-clipper"))
    ap.add_argument("--root-folder-id", default=(os.environ.get("GDRIVE_ROOT_FOLDER_ID", "").strip() or None))
    ap.add_argument("--config", default=os.environ.get("RCLONE_CONFIG", str(DEFAULT_CONFIG)))
    ap.add_argument("--workers", type=int, default=3, help="并发调用 rclone link 线程数（默认 3）")
    ap.add_argument("--no-embed-contact-sheet", action="store_true", help="不在 HTML 中嵌入 16 帧拼图以缩小页面体积")
    ap.add_argument("--no-upload", action="store_true", help="仅本地生成，不将网页与链接清单上传至 Google Drive")
    ap.add_argument("--skip-linking", action="store_true", help="复用已有 reports/portal/share_links.json")
    ap.add_argument("--serve", action="store_true", help="生成后在前台启动只读静态 HTTP 服务（仅限静态门户目录）")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)

    job_dir = resolve_job_dir(args.target)
    rclone_bin = find_rclone()
    cfg = Path(args.config).expanduser().resolve()
    root_id_flags = ["--drive-root-folder-id", args.root_folder_id.strip()] if args.root_folder_id else []
    remote_path = f"{args.remote}:{args.dest_root.strip('/')}/{job_dir.name}" if args.dest_root.strip("/") else f"{args.remote}:{job_dir.name}"

    portal_dir = job_dir / "reports" / "portal"
    portal_dir.mkdir(parents=True, exist_ok=True)
    links_json_path = portal_dir / "share_links.json"

    if args.skip_linking and links_json_path.is_file():
        link_bundle = json.loads(links_json_path.read_text(encoding="utf-8"))
        folder_url = link_bundle["folder_url"]
        clips_folder_url = link_bundle.get("clips_folder_url")
        cloud_files = link_bundle["files"]
        for cf in cloud_files:
            cf["download_url"] = f"https://drive.usercontent.google.com/download?id={cf['file_id']}&export=download&confirm=t"
        links_json_path.write_text(json.dumps(link_bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        folder_url, clips_folder_url, cloud_files = fetch_all_cloud_links(
            rclone_bin, cfg, remote_path, root_id_flags, workers=args.workers
        )
        link_bundle = {
            "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
            "job_id": job_dir.name,
            "remote_target": remote_path,
            "folder_url": folder_url,
            "clips_folder_url": clips_folder_url,
            "file_count": len(cloud_files),
            "files": cloud_files,
        }
        links_json_path.write_text(json.dumps(link_bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    plan = json.loads((job_dir / "public_plan.json").read_text(encoding="utf-8"))
    analysis = json.loads((job_dir / "reports" / "delivery" / "analysis.json").read_text(encoding="utf-8"))
    rec = plan["entries"][0]["name"]
    entry = plan["entries"][0]
    rv = analysis["recordings"][rec]
    dur = float(rv["duration_sec"])

    manifest_file = job_dir / "reports" / "timeline_clips" / "timeline_clips_manifest.json"
    clip_manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else {"segments": []}
    seg_meta_by_idx = {int(s["index"]): s for s in clip_manifest.get("segments", [])}

    streamer_name = resolve_streamer_name(plan, rv)
    uid_str = str(plan.get("live_uid") or "unknown")
    chapters_out = resolve_chapters(rv, rv["topics"], dur, job_dir.name)
    cloud_by_name = {f["name"]: f for f in cloud_files if f["category"] == "clip"}
    topics_out: list[dict] = []
    for idx, item in enumerate(rv["topics"], start=1):
        s, e, t_title, detail = float(item[0]), float(item[1]), str(item[2]), str(item[3])
        expected_name = seg_meta_by_idx.get(idx, {}).get("clip_name")
        clip_obj = cloud_by_name.get(expected_name) if expected_name else None
        if clip_obj is None:
            prefix = f"{idx:02d}_"
            clip_obj = next((v for k, v in cloud_by_name.items() if k.startswith(prefix)), None)
        topics_out.append({
            "index": idx,
            "start_sec": s,
            "end_sec": e,
            "duration_sec": round(e - s, 1),
            "start_hms": ts_hms(s),
            "end_hms": ts_hms(e),
            "title": t_title,
            "detail": detail,
            "chapter_id": assign_chapter(s, chapters_out),
            "clip": clip_obj,
            "highlights": [],
            "singing": [],
        })

    def match_topic_idx(a: float, b: float) -> int:
        mid = (a + b) / 2.0
        for t in topics_out:
            if t["start_sec"] <= mid <= t["end_sec"]:
                return t["index"]
        best = max(topics_out, key=lambda t: max(0.0, min(b, t["end_sec"]) - max(a, t["start_sec"])))
        return best["index"]

    highlights_out: list[dict] = []
    for h in rv.get("highlights", []):
        hs, he = float(h["start"]), float(h["end"])
        tidx = match_topic_idx(hs, he)
        h_rec = {
            "start": hs,
            "end": he,
            "span_hms": f"{ts_hms(hs)} — {ts_hms(he)}",
            "label": h["label"],
            "priority": h["priority"],
            "reason": h["reason"],
            "topic_index": tidx,
        }
        highlights_out.append(h_rec)
        for t in topics_out:
            if hs < t["end_sec"] and he > t["start_sec"]:
                t["highlights"].append(h_rec)

    singing_out: list[dict] = []
    for sc in rv.get("singing_candidates", []):
        ss, se = float(sc["start"]), float(sc["end"])
        tidx = match_topic_idx(ss, se)
        s_rec = {
            "start": ss,
            "end": se,
            "span_hms": f"{ts_hms(ss)} — {ts_hms(se)}",
            "kind": sc["kind"],
            "evidence": sc["evidence"],
            "topic_index": tidx,
        }
        singing_out.append(s_rec)
        for t in topics_out:
            if ss < t["end_sec"] and se > t["start_sec"]:
                t["singing"].append(s_rec)

    sheet_b64 = None
    if not args.no_embed_contact_sheet:
        sheet_path = job_dir / "report_assets" / f"{rec}.jpg"
        if sheet_path.is_file():
            sheet_b64 = base64.b64encode(sheet_path.read_bytes()).decode("ascii")

    total_cloud_bytes = sum(f["size_bytes"] for f in cloud_files)
    cross_suffix = " 跨夜场" if entry.get("cross_night") else ""
    portal_title = f"{streamer_name} {rec}{cross_suffix} · 可视化时间轴与云端下载中心"
    portal_data = {
        "meta": {
            "title": portal_title,
            "streamer": streamer_name,
            "uid": uid_str,
            "recording": rec,
            "session_window": f"{entry.get('session_start_local', '')[:16].replace('T', ' ')} ~ {entry.get('session_end_local', '')[11:16]}",
            "duration_sec": dur,
            "duration_hms": ts_hms(dur),
            "summary": rv.get("summary", ""),
            "visual_notes": rv.get("visual_notes", ""),
            "verification_limits": rv.get("verification_limits", ""),
            "folder_url": folder_url,
            "clips_folder_url": clips_folder_url,
            "total_cloud_bytes": total_cloud_bytes,
            "total_cloud_human": human_size(total_cloud_bytes),
            "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
        },
        "chapters": chapters_out,
        "topics": topics_out,
        "highlights": highlights_out,
        "singing": singing_out,
        "all_cloud_files": cloud_files,
    }

    html_content = render_portal_html(portal_data, sheet_b64)
    for tok in ("SESSDATA", "bili_jct", "live_key", "http://upos"):
        if tok in html_content:
            raise AssertionError(f"网页包含敏感字段 {tok}")

    index_path = portal_dir / "index.html"
    index_path.write_text(html_content, encoding="utf-8")
    delivery_portal_path = job_dir / "reports" / "delivery" / "公网时间轴与切片下载页.html"
    delivery_portal_path.write_text(html_content, encoding="utf-8")
    delivery_links_path = job_dir / "reports" / "delivery" / "share_links.json"
    delivery_links_path.write_text(links_json_path.read_text(encoding="utf-8"), encoding="utf-8")

    portal_cloud_url = None
    links_cloud_url = None
    if not args.no_upload:
        subprocess.run([rclone_bin, "--config", str(cfg), *root_id_flags, "copyto", str(index_path), f"{remote_path}/share_portal.html"], check=True)
        subprocess.run([rclone_bin, "--config", str(cfg), *root_id_flags, "copyto", str(links_json_path), f"{remote_path}/share_links.json"], check=True)
        portal_cloud_url = run_rclone_link(rclone_bin, cfg, root_id_flags, f"{remote_path}/share_portal.html")
        links_cloud_url = run_rclone_link(rclone_bin, cfg, root_id_flags, f"{remote_path}/share_links.json")

    summary = {
        "ok": True,
        "portal_dir": str(portal_dir),
        "index_html": str(index_path),
        "delivery_html": str(delivery_portal_path),
        "share_links_json": str(links_json_path),
        "cloud_file_count": len(cloud_files),
        "folder_url": folder_url,
        "clips_folder_url": clips_folder_url,
        "portal_cloud_open_url": portal_cloud_url,
        "portal_cloud_download_url": f"https://drive.usercontent.google.com/download?id={extract_drive_id(portal_cloud_url)}&export=download&confirm=t" if portal_cloud_url else None,
        "links_cloud_download_url": f"https://drive.usercontent.google.com/download?id={extract_drive_id(links_cloud_url)}&export=download&confirm=t" if links_cloud_url else None,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    if args.serve:
        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(portal_dir))
        with http.server.ThreadingHTTPServer((args.host, args.port), handler) as srv:
            print(f"静态门户服务已监听 http://{args.host}:{args.port}/ （目录：{portal_dir}）", flush=True)
            srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
