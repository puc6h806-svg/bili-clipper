#!/usr/bin/env python3
"""多主播多场次统一公网门户生成器（L1 主播目录 -> L2 按时间排序场次 -> L3 切片分析与云端下载）。

功能：
1. 维护全局主播配置 `<BILI_CLIPPER_ROOT>/portal/streamers.json`（支持 `add-streamer` 新增主播）。
2. 自动扫描 `jobs/*` 下已完成交付（`reports/delivery/analysis.json`）与云盘分享（`reports/portal/share_links.json`）的场次。
3. 生成按需加载、无限扩容的轻量静态站点 `<BILI_CLIPPER_ROOT>/portal/site_dist/`：
   - `index.html`：三层 SPA 前端壳（主播墙 -> 场次时间线 -> 交互式时间轴与云端切片下载分析）
   - `data/registry.json`：全局主播与按时间顺序排列的场次索引
   - `data/sessions/<session_key>.json`：单场完整时间轴、高光/音乐标记与全部云端分享下载直链
   - `data/sessions/<session_key>_sheet.jpg`：单场 16 帧抽样画面（Web 压缩版）
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import argparse
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from _paths import find_rclone as _find_rclone, get_root

TZ_CN = datetime.timezone(datetime.timedelta(hours=8))
ROOT = get_root()
JOBS_ROOT = ROOT / "jobs"
PORTAL_ROOT = ROOT / "portal"
STREAMERS_FILE = PORTAL_ROOT / "streamers.json"
DEFAULT_DIST = PORTAL_ROOT / "site_dist"
DEFAULT_CONFIG = ROOT / ".secrets" / "rclone.conf"

MIME_MAP = {
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}

PALETTE = ["#6366f1", "#0ea5e9", "#10b981", "#f59e0b", "#ec4899", "#8b5cf6", "#14b8a6"]

DEFAULT_STREAMERS: dict[str, dict] = {}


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


def load_streamers() -> dict[str, dict]:
    if STREAMERS_FILE.is_file():
        raw = json.loads(STREAMERS_FILE.read_text(encoding="utf-8"))
        data = raw.get("streamers", raw)
        return dict(data) if isinstance(data, dict) else {}
    return {}


def build_auto_chapters(topics: list[dict], dur: float, rv: dict, job_id: str) -> list[dict]:
    if isinstance(rv.get("chapters"), list) and rv["chapters"]:
        out = []
        for idx, c in enumerate(rv["chapters"]):
            out.append({
                "id": str(c.get("id") or f"ch{idx+1}"),
                "title": str(c["title"]),
                "color": str(c.get("color") or PALETTE[idx % len(PALETTE)]),
                "start_sec": float(c["start_sec"]),
                "end_sec": min(float(c["end_sec"]), dur),
                "intro": str(c.get("intro", "")),
            })
        return out
    # 按话题等分约 4-5 个时段作为自动章节
    n = len(topics)
    buckets = min(5, max(1, (n + 4) // 5)) if n > 4 else 1
    step = max(1, (n + buckets - 1) // buckets)
    chapters = []
    for bi in range(buckets):
        grp = topics[bi * step : (bi + 1) * step]
        if not grp:
            continue
        cs, ce = grp[0]["start_sec"], grp[-1]["end_sec"]
        chapters.append({
            "id": f"ch{bi+1}",
            "title": f"时段 {bi+1}（{ts_hms(cs)}—{ts_hms(ce)}）",
            "color": PALETTE[bi % len(PALETTE)],
            "start_sec": cs,
            "end_sec": ce,
            "intro": f"包含 #{grp[0]['index']:02d} 至 #{grp[-1]['index']:02d} 共 {len(grp)} 段话题",
        })
    return chapters


def assign_chapter(start_sec: float, chapters: list[dict]) -> str:
    for c in chapters:
        if c["start_sec"] <= start_sec < c["end_sec"]:
            return c["id"]
    return chapters[-1]["id"] if chapters else "ch1"


def render_site_html() -> str:
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>直播录播时间轴与云端切片档案馆</title>
<style>
:root {
  --bg: #f3f6fb;
  --surface: #ffffff;
  --surface-2: #f8fafc;
  --text: #0f172a;
  --muted: #64748b;
  --border: #e2e8f0;
  --primary: #2563eb;
  --primary-hover: #1d4ed8;
  --shadow: 0 4px 20px rgba(15, 23, 42, .06);
}
html.dark {
  --bg: #0b1120;
  --surface: #111827;
  --surface-2: #1e293b;
  --text: #f1f5f9;
  --muted: #94a3b8;
  --border: #273449;
  --primary: #3b82f6;
  --primary-hover: #60a5fa;
  --shadow: 0 4px 24px rgba(0, 0, 0, .35);
}
* { box-sizing: border-box; }
body { margin: 0; font: 15px/1.65 system-ui, -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--text); }
a { color: var(--primary); text-decoration: none; }
.topbar { position: sticky; top: 0; z-index: 40; backdrop-filter: blur(12px); background: color-mix(in srgb, var(--surface) 88%, transparent); border-bottom: 1px solid var(--border); padding: 10px 20px; display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }
.crumbs { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; font-weight: 700; font-size: 15px; }
.crumbs a, .crumbs button { font-weight: 700; cursor: pointer; background: none; border: none; color: var(--primary); padding: 0; font-size: inherit; }
.crumbs .sep { color: var(--muted); font-weight: 400; }
.wrap { max-width: 1280px; margin: 0 auto; padding: 20px 18px 90px; }
.hero { background: linear-gradient(135deg, #1e293b 0%, #312e81 55%, #0f172a 100%); color: #f8fafc; border-radius: 18px; padding: 24px 26px; box-shadow: var(--shadow); margin-bottom: 18px; }
.hero h1 { margin: 0 0 8px; font-size: 24px; line-height: 1.3; }
.hero-meta { display: flex; flex-wrap: wrap; gap: 10px 18px; font-size: 13.5px; color: #cbd5e1; margin-bottom: 12px; }
.hero-summary { margin: 0 0 14px; font-size: 14.5px; color: #e2e8f0; line-height: 1.75; }
.hero-btns { display: flex; flex-wrap: wrap; gap: 10px; }
.btn { display: inline-flex; align-items: center; gap: 6px; padding: 7px 14px; border-radius: 9px; border: 1px solid var(--border); background: var(--surface); color: var(--text); cursor: pointer; font: inherit; font-size: 13.5px; font-weight: 600; transition: all .15s; }
.btn:hover { transform: translateY(-1px); border-color: var(--primary); }
.btn-primary { background: var(--primary); color: #fff; border-color: var(--primary); }
.btn-primary:hover { background: var(--primary-hover); color: #fff; }
.btn-ghost { background: rgba(255,255,255,.12); color: #fff; border-color: rgba(255,255,255,.26); }
.btn-ghost:hover { background: rgba(255,255,255,.22); border-color: #fff; }
.btn-sm { padding: 5px 10px; font-size: 12.5px; border-radius: 7px; }
.card { background: var(--surface); border: 1px solid var(--border); border-radius: 14px; padding: 18px 20px; margin-bottom: 18px; box-shadow: var(--shadow); }
.sec-title { margin: 0 0 12px; font-size: 18px; display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
.muted { color: var(--muted); font-size: 13.5px; }

/* Streamers Grid */
.grid-cards { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr)); gap: 16px; }
.streamer-card { background: var(--surface); border: 1px solid var(--border); border-top: 5px solid var(--primary); border-radius: 14px; padding: 18px 20px; box-shadow: var(--shadow); cursor: pointer; transition: transform .15s, box-shadow .15s; display: flex; flex-direction: column; justify-content: space-between; gap: 12px; }
.streamer-card:hover { transform: translateY(-3px); box-shadow: 0 10px 26px rgba(15, 23, 42, .12); }
.st-head { display: flex; align-items: center; gap: 12px; }
.avatar { width: 50px; height: 50px; border-radius: 14px; display: flex; align-items: center; justify-content: center; font-size: 24px; color: #fff; font-weight: 800; flex-shrink: 0; }
.badge { font-size: 12px; padding: 2px 8px; border-radius: 999px; background: var(--surface-2); border: 1px solid var(--border); color: var(--muted); }
.stat-row { display: flex; flex-wrap: wrap; gap: 12px; font-size: 13px; color: var(--muted); padding-top: 10px; border-top: 1px dashed var(--border); }

/* Session Timeline Cards */
.session-card { background: var(--surface); border: 1px solid var(--border); border-left: 5px solid var(--primary); border-radius: 14px; padding: 16px 20px; margin-bottom: 14px; box-shadow: var(--shadow); display: flex; flex-direction: column; gap: 10px; transition: border-color .15s, transform .12s; }
.session-card:hover { transform: translateX(3px); }
.sess-head { display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 10px; }
.sess-date { font-size: 18px; font-weight: 800; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.tag-pill { font-size: 12px; padding: 2px 8px; border-radius: 6px; background: rgba(37,99,235,.1); color: var(--primary); font-weight: 600; }

/* Docs & Interactive Timeline */
.doc-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(250px, 1fr)); gap: 12px; }
.doc-card { background: var(--surface-2); border: 1px solid var(--border); border-radius: 11px; padding: 12px 14px; display: flex; flex-direction: column; justify-content: space-between; gap: 10px; }
.doc-name { font-weight: 700; font-size: 14px; word-break: break-all; }
.doc-actions { display: flex; gap: 6px; flex-wrap: wrap; }

.tl-visual-wrap { position: relative; padding: 34px 0 10px; user-select: none; }
.tl-markers-track { position: relative; height: 28px; margin-bottom: 6px; }
.tl-marker { position: absolute; transform: translateX(-50%); top: 0; cursor: pointer; font-size: 15px; line-height: 1; padding: 3px 5px; border-radius: 6px; transition: transform .15s; }
.tl-marker:hover { transform: translateX(-50%) scale(1.28); z-index: 5; }
.tl-marker.music { top: 2px; color: #06b6d4; }
.tl-bar { display: flex; width: 100%; height: 34px; border-radius: 10px; overflow: hidden; background: var(--surface-2); border: 1px solid var(--border); }
.tl-seg { height: 100%; min-width: 5px; border-right: 1px solid rgba(255,255,255,.35); cursor: pointer; transition: filter .15s, transform .15s; }
.tl-seg:last-child { border-right: none; }
.tl-seg:hover { filter: brightness(1.16); transform: scaleY(1.08); z-index: 3; }
.tl-scale { display: flex; justify-content: space-between; font-size: 12px; color: var(--muted); margin-top: 6px; font-variant-numeric: tabular-nums; }
.legend { display: flex; flex-wrap: wrap; gap: 12px; font-size: 12.5px; margin-top: 10px; }
.legend-item { display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }
.dot { width: 11px; height: 11px; border-radius: 3px; display: inline-block; }
#tl-tooltip { position: fixed; pointer-events: none; z-index: 100; background: #0f172a; color: #f8fafc; padding: 8px 12px; border-radius: 8px; font-size: 12.5px; max-width: 320px; box-shadow: 0 8px 24px rgba(0,0,0,.35); display: none; line-height: 1.5; }

.tabs { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 14px; }
.tab { padding: 8px 16px; border-radius: 10px; border: 1px solid var(--border); background: var(--surface); cursor: pointer; font-weight: 600; font-size: 14px; color: var(--muted); }
.tab.active { background: var(--primary); color: #fff; border-color: var(--primary); }
.filter-bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 14px; }
.search-input { flex: 1 1 260px; padding: 9px 13px; border-radius: 9px; border: 1px solid var(--border); background: var(--surface-2); color: var(--text); font: inherit; }
.chips { display: flex; flex-wrap: wrap; gap: 7px; }
.chip { padding: 5px 11px; border-radius: 999px; font-size: 12.5px; border: 1px solid var(--border); background: var(--surface-2); color: var(--text); cursor: pointer; }
.chip.active { background: var(--primary); color: #fff; border-color: var(--primary); }

.seg-list { display: flex; flex-direction: column; gap: 12px; }
.seg-card { background: var(--surface); border: 1px solid var(--border); border-left: 5px solid var(--primary); border-radius: 12px; padding: 14px 16px; box-shadow: var(--shadow); }
.seg-card.pulse { box-shadow: 0 0 0 3px rgba(37,99,235,.35), var(--shadow); }
.seg-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 6px; }
.seg-idx { font-weight: 800; font-size: 13px; padding: 2px 8px; border-radius: 6px; color: #fff; }
.seg-time { font-variant-numeric: tabular-nums; font-weight: 700; font-size: 13.5px; }
.seg-title { font-size: 16.5px; font-weight: 700; margin: 2px 0 6px; }
.seg-detail { margin: 0 0 10px; font-size: 14px; }
.badges { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px; }
.hl-badge { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; padding: 3px 9px; border-radius: 6px; background: rgba(245,158,11,.14); color: #b45309; border: 1px solid rgba(245,158,11,.35); }
html.dark .hl-badge { color: #fbbf24; }
.hl-badge.high { background: rgba(239,68,68,.12); color: #b91c1c; border-color: rgba(239,68,68,.35); }
html.dark .hl-badge.high { color: #f87171; }
.sg-badge { display: inline-flex; align-items: center; gap: 5px; font-size: 12px; padding: 3px 9px; border-radius: 6px; background: rgba(6,182,212,.14); color: #0e7490; border: 1px solid rgba(6,182,212,.35); }
html.dark .sg-badge { color: #22d3ee; }
.seg-footer { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; justify-content: space-between; border-top: 1px dashed var(--border); padding-top: 10px; }
.clip-info { display: flex; align-items: center; gap: 8px; font-size: 12.5px; color: var(--muted); }
.clip-info code { background: var(--surface-2); padding: 2px 6px; border-radius: 5px; color: var(--text); }

.scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
th, td { text-align: left; padding: 10px 9px; border-bottom: 1px solid var(--border); vertical-align: top; }
th { background: var(--surface-2); font-weight: 700; white-space: nowrap; }
td.mono { font-variant-numeric: tabular-nums; white-space: nowrap; }
.sheet-img { width: 100%; height: auto; border-radius: 10px; margin-top: 10px; border: 1px solid var(--border); }
.batch-bar { position: fixed; bottom: 16px; left: 50%; transform: translateX(-50%); z-index: 50; background: #0f172a; color: #f8fafc; padding: 10px 16px; border-radius: 14px; box-shadow: 0 10px 30px rgba(0,0,0,.35); display: none; gap: 10px; align-items: center; flex-wrap: wrap; max-width: 94vw; }
.toast { position: fixed; right: 20px; bottom: 20px; z-index: 90; background: #10b981; color: #fff; padding: 9px 15px; border-radius: 9px; font-weight: 600; font-size: 13.5px; display: none; box-shadow: 0 6px 20px rgba(0,0,0,.22); }
</style>
</head>
<body>
<header class="topbar">
  <div class="crumbs" id="breadcrumbs"><a href="#/">📺 全体主播档案馆</a></div>
  <div style="display:flex;gap:8px;align-items:center">
    <button class="btn btn-sm" id="theme-toggle">🌓 切换主题</button>
  </div>
</header>

<main class="wrap" id="app">
  <div class="card muted">正在加载主播与场次归档索引...</div>
</main>

<div id="tl-tooltip"></div>
<div class="batch-bar" id="batch-bar">
  <span id="batch-count">已选择 0 个片段</span>
  <button class="btn btn-sm btn-primary" id="batch-copy-dl">📋 复制直接下载链接</button>
  <button class="btn btn-sm" id="batch-copy-view">🔗 复制分享页链接</button>
  <button class="btn btn-sm" id="batch-copy-aria2">⬇️ 复制 curl 下载命令</button>
</div>
<div class="toast" id="toast"></div>

<script>
const esc = s => String(s ?? '').replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
const showToast = msg => {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._toastTimer);
  window._toastTimer = setTimeout(() => el.style.display = 'none', 2200);
};
async function copyText(text, label = '链接') {
  try { await navigator.clipboard.writeText(text); } catch {
    const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
  }
  showToast(`已复制${label}到剪贴板`);
}

document.getElementById('theme-toggle').addEventListener('click', () => {
  document.documentElement.classList.toggle('dark');
  localStorage.setItem('bili_archive_theme', document.documentElement.classList.contains('dark') ? 'dark' : 'light');
});
if (localStorage.getItem('bili_archive_theme') === 'dark') document.documentElement.classList.add('dark');

let REGISTRY = null;
const SESSION_CACHE = new Map();
const selectedClipPaths = new Set();
let currentFileMap = {};
let sortDesc = true;

async function ensureRegistry() {
  if (REGISTRY) return REGISTRY;
  const r = await fetch('./data/registry.json');
  if (!r.ok) throw new Error('无法加载 registry.json: HTTP ' + r.status);
  REGISTRY = await r.json();
  return REGISTRY;
}

async function fetchSession(sessionKey) {
  if (SESSION_CACHE.has(sessionKey)) return SESSION_CACHE.get(sessionKey);
  const r = await fetch(`./data/sessions/${encodeURIComponent(sessionKey)}.json`);
  if (!r.ok) throw new Error('无法加载场次数据: HTTP ' + r.status);
  const d = await r.json();
  SESSION_CACHE.set(sessionKey, d);
  return d;
}

function setCrumbs(items) {
  const html = items.map((it, idx) => {
    const node = it.hash ? `<a href="${esc(it.hash)}">${esc(it.label)}</a>` : `<span>${esc(it.label)}</span>`;
    return idx === 0 ? node : `<span class="sep">/</span>${node}`;
  }).join('');
  document.getElementById('breadcrumbs').innerHTML = html;
}

function hideBatchBar() {
  selectedClipPaths.clear();
  document.getElementById('batch-bar').style.display = 'none';
}

function renderHome(reg) {
  hideBatchBar();
  setCrumbs([{ label: '📺 全体主播档案馆' }]);
  const totalSessions = reg.streamers.reduce((a, s) => a + s.sessions.length, 0);
  const totalDur = reg.streamers.reduce((a, s) => a + s.total_duration_sec, 0);
  const totalClips = reg.streamers.reduce((a, s) => a + s.total_clips, 0);

  const cards = reg.streamers.map(st => `
    <article class="streamer-card" style="border-top-color:${esc(st.accent_color || '#2563eb')}" onclick="location.hash='#/streamer/${esc(st.uid)}'">
      <div>
        <div class="st-head">
          <div class="avatar" style="background:${esc(st.accent_color || '#2563eb')}">${esc(st.name.slice(0, 1))}</div>
          <div>
            <div style="font-size:18px;font-weight:800">${esc(st.name)} <span class="badge">${esc(st.badge || '主播')}</span></div>
            <div class="muted">UID ${esc(st.uid)}${st.room_id ? ' · 直播间 ' + esc(st.room_id) : ''}</div>
          </div>
        </div>
        <p class="muted" style="margin:12px 0 0">${esc(st.bio || '')}</p>
      </div>
      <div class="stat-row">
        <span>🎞️ 场次：<b>${st.sessions.length}</b></span>
        <span>⏱️ 累计：<b>${esc(st.total_duration_hms)}</b></span>
        <span>🎬 切片：<b>${st.total_clips}</b> 段</span>
        <span>📅 最新：<b>${esc(st.latest_date || '-')}</b></span>
      </div>
    </article>
  `).join('');

  document.getElementById('app').innerHTML = `
    <section class="hero">
      <h1>📺 直播录播时间轴与云端切片档案馆</h1>
      <div class="hero-meta">
        <span>👥 收录主播：${reg.streamers.length} 位</span>
        <span>🗂️ 已归档场次：${totalSessions} 场</span>
        <span>⏱️ 累计内容：${(totalDur / 3600).toFixed(1)} 小时</span>
        <span>🎬 云端切片总数：${totalClips} 段</span>
        <span>🕒 最近更新：${esc(reg.generated_at.slice(0, 16).replace('T', ' '))}</span>
      </div>
      <p class="hero-summary">点击下方任意主播卡片查看按开播时间顺序排列的历次录播；点进具体场次即可浏览交互式时间轴图谱、高光与音乐标记，并一键下载云端独立视频切片与完整时间轴文档。</p>
    </section>
    <section class="card">
      <div class="filter-bar" style="margin-bottom:0">
        <input type="search" class="search-input" id="home-search" placeholder="搜索主播名称、UID 或简介关键词..." />
      </div>
    </section>
    <div class="grid-cards" id="streamer-grid">${cards || '<div class="card muted">暂无主播记录。</div>'}</div>
  `;

  document.getElementById('home-search').addEventListener('input', e => {
    const q = e.target.value.trim().toLowerCase();
    document.querySelectorAll('#streamer-grid .streamer-card').forEach(el => {
      el.hidden = q && !el.textContent.toLowerCase().includes(q);
    });
  });
}

function renderStreamer(reg, uid) {
  hideBatchBar();
  const st = reg.streamers.find(s => s.uid === uid);
  if (!st) {
    document.getElementById('app').innerHTML = `<div class="card">未找到 UID=${esc(uid)} 的主播信息。<a href="#/">返回大厅</a></div>`;
    return;
  }
  setCrumbs([{ label: '📺 全体主播档案馆', hash: '#/' }, { label: st.name }]);

  const paintList = () => {
    const q = (document.getElementById('sess-search')?.value || '').trim().toLowerCase();
    const sorted = [...st.sessions].sort((a, b) => sortDesc ? b.start_ts - a.start_ts : a.start_ts - b.start_ts);
    const filtered = sorted.filter(s => !q || `${s.recording} ${s.session_window} ${s.summary}`.toLowerCase().includes(q));
    document.getElementById('sess-list').innerHTML = filtered.map((s, idx) => `
      <article class="session-card" style="border-left-color:${esc(st.accent_color || '#2563eb')}">
        <div class="sess-head">
          <div class="sess-date">
            <span>📅 ${esc(s.recording)}</span>
            ${s.cross_night ? '<span class="tag-pill">跨夜场</span>' : ''}
            <span class="muted" style="font-size:14px;font-weight:500">${esc(s.session_window)}</span>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <a class="btn btn-sm btn-primary" href="#/session/${esc(s.session_key)}">📊 进入切片分析与下载 →</a>
            ${s.folder_url ? `<a class="btn btn-sm" href="${esc(s.folder_url)}" target="_blank" rel="noopener">📂 云盘目录</a>` : ''}
          </div>
        </div>
        <div class="muted">⏱️ 时长 <b>${esc(s.duration_hms)}</b> · 🎞️ <b>${s.topic_count}</b> 段话题切片（${esc(s.total_cloud_human)}） · 🔥 <b>${s.highlight_count}</b> 处高光 · 🎵 <b>${s.singing_count}</b> 处音乐线索</div>
        <p style="margin:0;font-size:14px">${esc(s.summary)}</p>
      </article>
    `).join('') || '<div class="card muted">未匹配到场次。</div>';
  };

  document.getElementById('app').innerHTML = `
    <section class="hero" style="background:linear-gradient(135deg,#0f172a 0%,${esc(st.accent_color || '#312e81')} 85%)">
      <h1>${esc(st.name)} <span style="font-size:15px;opacity:.85;font-weight:500">UID ${esc(st.uid)}</span></h1>
      <div class="hero-meta">
        <span>🗂️ 已归档场次：${st.sessions.length} 场</span>
        <span>⏱️ 累计时长：${esc(st.total_duration_hms)}</span>
        <span>🎬 总切片数：${st.total_clips} 段</span>
        <span>⭐ 总高光标记：${st.total_highlights} 处</span>
      </div>
      <p class="hero-summary">${esc(st.bio || '')}</p>
    </section>
    <section class="card">
      <div class="filter-bar" style="margin-bottom:0">
        <input type="search" class="search-input" id="sess-search" placeholder="按日期或总结内容筛选该主播场次..." />
        <button class="btn btn-sm" id="btn-sort">${sortDesc ? '⬇️ 当前：按时间由近到远' : '⬆️ 当前：按时间由远到近'}</button>
      </div>
    </section>
    <div id="sess-list"></div>
  `;
  document.getElementById('sess-search').addEventListener('input', paintList);
  document.getElementById('btn-sort').addEventListener('click', e => {
    sortDesc = !sortDesc;
    e.target.textContent = sortDesc ? '⬇️ 当前：按时间由近到远' : '⬆️ 当前：按时间由远到近';
    paintList();
  });
  paintList();
}

async function renderSession(reg, sessionKey) {
  hideBatchBar();
  document.getElementById('app').innerHTML = '<div class="card muted">正在加载该场次时间轴、标记与云端直链...</div>';
  const D = await fetchSession(sessionKey);
  const st = reg.streamers.find(s => s.uid === D.meta.uid);
  const sessions = st ? [...st.sessions].sort((a, b) => a.start_ts - b.start_ts) : [];
  const curIdx = sessions.findIndex(s => s.session_key === sessionKey);
  const prevSess = curIdx > 0 ? sessions[curIdx - 1] : null;
  const nextSess = curIdx >= 0 && curIdx + 1 < sessions.length ? sessions[curIdx + 1] : null;

  setCrumbs([
    { label: '📺 全体主播档案馆', hash: '#/' },
    { label: D.meta.streamer, hash: `#/streamer/${D.meta.uid}` },
    { label: `${D.meta.recording}` },
  ]);

  currentFileMap = Object.fromEntries(D.all_cloud_files.map(f => [f.rel_path, f]));
  const chapMap = Object.fromEntries(D.chapters.map(c => [c.id, c]));
  const totalDur = D.meta.duration_sec;

  const csvDoc = D.all_cloud_files.find(f => f.name === '话题时间轴.csv');
  const htmlDoc = D.all_cloud_files.find(f => f.name === '直播内容详尽总结.html');
  const docFiles = D.all_cloud_files.filter(f => f.category !== 'clip');

  document.getElementById('app').innerHTML = `
    <section class="hero">
      <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:10px;align-items:center;margin-bottom:8px">
        <h1 style="margin:0">${esc(D.meta.title)}</h1>
        <div style="display:flex;gap:8px">
          ${prevSess ? `<a class="btn btn-sm btn-ghost" href="#/session/${esc(prevSess.session_key)}">← 上一场 (${esc(prevSess.recording)})</a>` : ''}
          ${nextSess ? `<a class="btn btn-sm btn-ghost" href="#/session/${esc(nextSess.session_key)}">下一场 (${esc(nextSess.recording)}) →</a>` : ''}
        </div>
      </div>
      <div class="hero-meta">
        <span>👤 主播：${esc(D.meta.streamer)} (UID ${esc(D.meta.uid)})</span>
        <span>📅 场次：${esc(D.meta.recording)} (${esc(D.meta.session_window)})</span>
        <span>⏱️ 总时长：${esc(D.meta.duration_hms)}</span>
        <span>🎞️ 时间轴分段：${D.topics.length} 段</span>
        <span>⭐ 高光标记：${D.highlights.length} 处</span>
        <span>💾 云端文件：${D.all_cloud_files.length} 个 (${esc(D.meta.total_cloud_human)})</span>
      </div>
      <p class="hero-summary">${esc(D.meta.summary)}</p>
      <div class="hero-btns">
        ${D.meta.folder_url ? `<a class="btn btn-primary" href="${esc(D.meta.folder_url)}" target="_blank" rel="noopener">📂 打开 Google Drive 云端目录</a>` : ''}
        ${D.meta.clips_folder_url ? `<a class="btn btn-ghost" href="${esc(D.meta.clips_folder_url)}" target="_blank" rel="noopener">🎬 打开切片文件夹</a>` : ''}
        ${csvDoc ? `<a class="btn btn-ghost" href="${esc(csvDoc.download_url)}" target="_blank" rel="noopener">📊 下载 话题时间轴.csv</a>` : ''}
        ${htmlDoc ? `<a class="btn btn-ghost" href="${esc(htmlDoc.download_url)}" target="_blank" rel="noopener">📑 下载 详尽总结.html</a>` : ''}
      </div>
    </section>

    <section class="card">
      <div class="sec-title">
        <span>🧭 全片交互式时间轴与高光/音乐标记图谱（点击任意段落或标记立即定位下载）</span>
        <span class="muted">总长 ${esc(D.meta.duration_hms)} · 共 ${D.topics.length} 段 · ${D.highlights.length} 处高光 · ${D.singing.length} 处音乐线索</span>
      </div>
      <div class="tl-visual-wrap">
        <div class="tl-markers-track" id="tl-markers"></div>
        <div class="tl-bar" id="tl-bar"></div>
        <div class="tl-scale">${[0, 0.25, 0.5, 0.75, 1].map(r => {
          const s = Math.round(totalDur * r);
          return `<span>${String(Math.floor(s/3600)).padStart(2,'0')}:${String(Math.floor(s%3600/60)).padStart(2,'0')}:${String(s%60).padStart(2,'0')}</span>`;
        }).join('')}</div>
      </div>
      <div class="legend" id="tl-legend">${D.chapters.map(c => `<span class="legend-item" data-ch="${esc(c.id)}"><span class="dot" style="background:${esc(c.color)}"></span>${esc(c.title)}</span>`).join('')}
        <span class="legend-item" data-ch="highlights">🔥/⭐ 高光标记</span>
        <span class="legend-item" data-ch="music">🎵 音乐线索</span>
      </div>
    </section>

    <section class="card">
      <div class="sec-title"><span>📄 时间轴文件与报告直链下载</span><span class="muted">全部链接已配置 Google Drive 公开只读权限</span></div>
      <div class="doc-grid">${docFiles.map(f => `
        <div class="doc-card">
          <div><div class="doc-name">${esc(f.name)}</div><div class="muted">${esc(f.rel_path)} · ${esc(f.size_human)}</div></div>
          <div class="doc-actions">
            <a class="btn btn-sm btn-primary" href="${esc(f.download_url)}" target="_blank" rel="noopener">⬇️ 点击下载</a>
            <a class="btn btn-sm" href="${esc(f.view_url)}" target="_blank" rel="noopener">👁️ 在线查看</a>
            <button class="btn btn-sm" data-copy="${esc(f.download_url)}" data-label="下载链接">📋 复制</button>
          </div>
        </div>`).join('')}
      </div>
    </section>

    <div class="tabs">
      <button class="tab active" data-tab="segments">🎬 按时间轴分段查看与下载 (${D.topics.length})</button>
      <button class="tab" data-tab="markers">⭐ 高光与音乐标记索引 (${D.highlights.length + D.singing.length})</button>
      <button class="tab" data-tab="allfiles">☁️ 全部云端文件分享直链清单 (${D.all_cloud_files.length})</button>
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
      <div class="sec-title"><span>⭐ 重点高光标记</span></div>
      <div class="scroll"><table><thead><tr><th>时间区间</th><th>优先级</th><th>高光标记</th><th>说明</th><th>对应云端切片下载</th></tr></thead><tbody>
        ${D.highlights.map(h => {
          const t = D.topics.find(x => x.index === h.topic_index);
          const btn = t?.clip ? `<a class="btn btn-sm btn-primary" href="${esc(t.clip.download_url)}" target="_blank" rel="noopener">⬇️ 下载 #${String(t.index).padStart(2,'0')} (${esc(t.clip.size_human)})</a> <button class="btn btn-sm" data-jump="${t.index}">定位</button>` : '';
          return `<tr><td class="mono">${esc(h.span_hms)}</td><td><b>${esc(h.priority)}</b></td><td><b>${esc(h.label)}</b></td><td>${esc(h.reason)}</td><td class="mono">${btn}</td></tr>`;
        }).join('')}
      </tbody></table></div>
      <div class="sec-title" style="margin-top:22px"><span>🎵 音乐与歌声核查线索</span></div>
      <div class="scroll"><table><thead><tr><th>时间区间</th><th>类型判断</th><th>声学与文本依据</th><th>对应云端切片下载</th></tr></thead><tbody>
        ${D.singing.map(s => {
          const t = D.topics.find(x => x.index === s.topic_index);
          const btn = t?.clip ? `<a class="btn btn-sm btn-primary" href="${esc(t.clip.download_url)}" target="_blank" rel="noopener">⬇️ 下载 #${String(t.index).padStart(2,'0')}</a> <button class="btn btn-sm" data-jump="${t.index}">定位</button>` : '';
          return `<tr><td class="mono">${esc(s.span_hms)}</td><td>${esc(s.kind)}</td><td>${esc(s.evidence)}</td><td class="mono">${btn}</td></tr>`;
        }).join('')}
      </tbody></table></div>
    </section>

    <section id="panel-allfiles" class="card" hidden>
      <div class="sec-title"><span>☁️ 云端全部文件分享链接汇总表</span><button class="btn btn-sm btn-primary" id="btn-copy-all-urls">📋 复制全部直链</button></div>
      <div class="scroll"><table><thead><tr><th>#</th><th>分类</th><th>云端文件路径</th><th>大小</th><th>分享与下载操作</th></tr></thead><tbody>
        ${D.all_cloud_files.map((f, i) => `<tr><td class="mono">${i + 1}</td><td>${f.category === 'clip' ? '🎬 视频片段' : (f.category === 'manifest' ? '📋 索引清单' : '📄 时间轴文档')}</td><td><code>${esc(f.rel_path)}</code></td><td class="mono">${esc(f.size_human)}</td><td class="mono"><a class="btn btn-sm btn-primary" href="${esc(f.download_url)}" target="_blank" rel="noopener">⬇️ 点击下载</a> <a class="btn btn-sm" href="${esc(f.view_url)}" target="_blank" rel="noopener">🔗 分享页</a> <button class="btn btn-sm" data-copy="${esc(f.download_url)}" data-label="下载直链">📋 复制</button></td></tr>`).join('')}
      </tbody></table></div>
    </section>

    ${D.meta.sheet_url ? `<details class="card"><summary style="cursor:pointer;font-weight:700;font-size:16px">🖼️ 16 帧全片抽样画面实证与视觉笔记（点击展开/收起）</summary><p class="muted">${esc(D.meta.visual_notes)}</p><img class="sheet-img" alt="16帧画面抽样" src="${esc(D.meta.sheet_url)}" loading="lazy" /></details>` : ''}
    <footer class="card muted"><b>核查边界与使用说明：</b>${esc(D.meta.verification_limits)}<br>归档时间：${esc(D.meta.generated_at)}</footer>
  `;

  // Bind timeline tooltip & markers
  const tooltip = document.getElementById('tl-tooltip');
  const bindTip = (el, htmlStr) => {
    el.addEventListener('mouseenter', () => { tooltip.innerHTML = htmlStr; tooltip.style.display = 'block'; });
    el.addEventListener('mousemove', e => { tooltip.style.left = Math.min(window.innerWidth - 335, e.clientX + 12) + 'px'; tooltip.style.top = (e.clientY + 14) + 'px'; });
    el.addEventListener('mouseleave', () => tooltip.style.display = 'none');
  };

  let activeFilter = 'all';
  const bar = document.getElementById('tl-bar');
  const mTrack = document.getElementById('tl-markers');

  const switchTab = tab => {
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
    document.getElementById('panel-segments').hidden = tab !== 'segments';
    document.getElementById('panel-markers').hidden = tab !== 'markers';
    document.getElementById('panel-allfiles').hidden = tab !== 'allfiles';
  };
  document.querySelectorAll('.tab').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

  const chipDefs = [
    ['all', `全部 (${D.topics.length})`],
    ['highlights', `🔥 仅看含高光 (${D.topics.filter(t => t.highlights.length).length})`],
    ['music', `🎵 仅看含音乐线索 (${D.topics.filter(t => t.singing.length).length})`],
    ...D.chapters.map(c => [c.id, c.title.split('（')[0].split(' ')[0]]),
  ];
  const renderChips = () => {
    document.getElementById('filter-chips').innerHTML = chipDefs.map(([k, l]) => `<button class="chip ${activeFilter === k ? 'active' : ''}" data-f="${esc(k)}">${esc(l)}</button>`).join('');
  };
  const getFiltered = () => {
    const q = document.getElementById('search-input').value.trim().toLowerCase();
    return D.topics.filter(t => {
      if (activeFilter === 'highlights' && !t.highlights.length) return false;
      if (activeFilter === 'music' && !t.singing.length) return false;
      if (activeFilter.startsWith('ch') && t.chapter_id !== activeFilter) return false;
      if (q) {
        const blob = [t.index, t.start_hms, t.end_hms, t.title, t.detail, t.clip?.name || '', ...t.highlights.map(h => h.label + ' ' + h.reason), ...t.singing.map(s => s.kind + ' ' + s.evidence)].join(' ').toLowerCase();
        if (!blob.includes(q)) return false;
      }
      return true;
    });
  };
  const refreshBatch = () => {
    const barEl = document.getElementById('batch-bar');
    document.getElementById('batch-count').textContent = `已选择 ${selectedClipPaths.size} 个视频片段`;
    barEl.style.display = selectedClipPaths.size > 0 ? 'flex' : 'none';
  };
  const renderSegments = () => {
    const items = getFiltered();
    document.getElementById('seg-list').innerHTML = items.map(t => {
      const ch = chapMap[t.chapter_id] || D.chapters[0];
      const badges = [
        ...t.highlights.map(h => `<span class="hl-badge ${h.priority === '高' ? 'high' : ''}">🔥 [${esc(h.priority)}高光] ${esc(h.label)}（${esc(h.span_hms)}）</span>`),
        ...t.singing.map(s => `<span class="sg-badge">🎵 ${esc(s.kind)}（${esc(s.span_hms)}）</span>`),
      ].join('');
      const clipHtml = t.clip ? `
        <div class="clip-info">
          <label style="display:inline-flex;align-items:center;gap:5px;cursor:pointer"><input type="checkbox" class="clip-check" data-rel="${esc(t.clip.rel_path)}" ${selectedClipPaths.has(t.clip.rel_path) ? 'checked' : ''} /><span>选中</span></label>
          <code>${esc(t.clip.name)}</code><span>${esc(t.clip.size_human)}</span>
        </div>
        <div class="doc-actions">
          <a class="btn btn-sm btn-primary" href="${esc(t.clip.download_url)}" target="_blank" rel="noopener">⬇️ 点击下载切片</a>
          <a class="btn btn-sm" href="${esc(t.clip.view_url)}" target="_blank" rel="noopener">▶️ 云盘在线看</a>
          <button class="btn btn-sm" data-copy="${esc(t.clip.download_url)}" data-label="下载直链">📋 复制直链</button>
          <button class="btn btn-sm" data-copy="${esc(t.clip.view_url)}" data-label="分享链接">🔗 分享链</button>
        </div>` : '<span class="muted">（未匹配云端文件）</span>';
      return `<article class="seg-card" id="seg-${t.index}" style="border-left-color:${esc(ch.color)}"><div class="seg-meta"><span class="seg-idx" style="background:${esc(ch.color)}">#${String(t.index).padStart(2,'0')}</span><span class="seg-time">${esc(t.start_hms)} — ${esc(t.end_hms)}</span><span class="muted">时长 ${t.duration_sec}s · ${esc(ch.title)}</span></div><div class="seg-title">${esc(t.title)}</div>${badges ? `<div class="badges">${badges}</div>` : ''}<p class="seg-detail">${esc(t.detail)}</p><div class="seg-footer">${clipHtml}</div></article>`;
    }).join('') || '<div class="card muted">未找到匹配的时间轴分段。</div>';
  };
  const jumpTo = idx => {
    switchTab('segments');
    activeFilter = 'all';
    document.getElementById('search-input').value = '';
    renderChips();
    renderSegments();
    const card = document.getElementById(`seg-${idx}`);
    if (card) { card.scrollIntoView({ behavior: 'smooth', block: 'center' }); card.classList.add('pulse'); setTimeout(() => card.classList.remove('pulse'), 1800); }
  };
  window._jumpToSeg = jumpTo;

  D.topics.forEach(t => {
    const ch = chapMap[t.chapter_id] || D.chapters[0];
    const seg = document.createElement('div');
    seg.className = 'tl-seg';
    seg.style.width = (((t.end_sec - t.start_sec) / totalDur) * 100) + '%';
    seg.style.background = ch.color;
    bindTip(seg, `<b>#${String(t.index).padStart(2,'0')} ${esc(t.title)}</b><br>${t.start_hms} — ${t.end_hms} (${t.duration_sec}s)${t.clip ? '<br>📦 ' + esc(t.clip.size_human) : ''}`);
    seg.addEventListener('click', () => jumpTo(t.index));
    bar.appendChild(seg);
  });
  D.highlights.forEach(h => {
    const mk = document.createElement('div');
    mk.className = 'tl-marker';
    mk.style.left = Math.max(1, Math.min(99, (((h.start + h.end) / 2) / totalDur) * 100)) + '%';
    mk.textContent = h.priority === '高' ? '🔥' : (h.priority === '中' ? '⭐' : '✨');
    bindTip(mk, `<b>[${esc(h.priority)}高光] ${esc(h.label)}</b><br>${esc(h.span_hms)}<br>${esc(h.reason)}`);
    mk.addEventListener('click', () => jumpTo(h.topic_index));
    mTrack.appendChild(mk);
  });
  D.singing.forEach(s => {
    const mk = document.createElement('div');
    mk.className = 'tl-marker music';
    mk.style.left = Math.max(1, Math.min(99, (((s.start + s.end) / 2) / totalDur) * 100)) + '%';
    mk.textContent = '🎵';
    bindTip(mk, `<b>[音乐线索] ${esc(s.kind)}</b><br>${esc(s.span_hms)}<br>${esc(s.evidence)}`);
    mk.addEventListener('click', () => jumpTo(s.topic_index));
    mTrack.appendChild(mk);
  });

  document.getElementById('tl-legend').addEventListener('click', e => {
    const it = e.target.closest('.legend-item');
    if (!it) return;
    switchTab('segments'); activeFilter = it.dataset.ch; renderChips(); renderSegments();
  });
  document.getElementById('filter-chips').addEventListener('click', e => {
    const b = e.target.closest('.chip');
    if (!b) return;
    activeFilter = b.dataset.f; renderChips(); renderSegments();
  });
  document.getElementById('search-input').addEventListener('input', renderSegments);
  document.getElementById('seg-list').addEventListener('change', e => {
    const cb = e.target.closest('.clip-check');
    if (!cb) return;
    if (cb.checked) selectedClipPaths.add(cb.dataset.rel); else selectedClipPaths.delete(cb.dataset.rel);
    refreshBatch();
  });
  document.getElementById('btn-select-visible').addEventListener('click', () => {
    getFiltered().forEach(t => { if (t.clip) selectedClipPaths.add(t.clip.rel_path); });
    renderSegments(); refreshBatch();
  });
  document.getElementById('btn-clear-select').addEventListener('click', () => { selectedClipPaths.clear(); renderSegments(); refreshBatch(); });
  document.getElementById('btn-copy-all-urls').addEventListener('click', () => {
    copyText(D.all_cloud_files.map(f => `${f.name}\\t${f.download_url}`).join('\\n'), '全部文件链接');
  });

  renderChips();
  renderSegments();
}

document.addEventListener('click', e => {
  const cp = e.target.closest('[data-copy]');
  if (cp) { copyText(cp.dataset.copy, cp.dataset.label || '链接'); return; }
  const jp = e.target.closest('[data-jump]');
  if (jp && window._jumpToSeg) window._jumpToSeg(Number(jp.dataset.jump));
});

document.getElementById('batch-copy-dl').addEventListener('click', () => {
  const urls = [...selectedClipPaths].sort().map(r => currentFileMap[r]?.download_url).filter(Boolean);
  copyText(urls.join('\\n'), `${urls.length}条直接下载链接`);
});
document.getElementById('batch-copy-view').addEventListener('click', () => {
  const urls = [...selectedClipPaths].sort().map(r => currentFileMap[r]?.view_url).filter(Boolean);
  copyText(urls.join('\\n'), `${urls.length}条分享页链接`);
});
document.getElementById('batch-copy-aria2').addEventListener('click', () => {
  const cmds = [...selectedClipPaths].sort().map(r => { const f = currentFileMap[r]; return f ? `curl -L -o "${f.name}" "${f.download_url}"` : ''; }).filter(Boolean);
  copyText(cmds.join('\\n'), `${cmds.length}条下载命令`);
});

async function route() {
  try {
    const reg = await ensureRegistry();
    const h = location.hash || '#/';
    let m;
    if ((m = h.match(/^#\\/streamer\\/([^/]+)$/))) {
      renderStreamer(reg, decodeURIComponent(m[1]));
    } else if ((m = h.match(/^#\\/session\\/([^/]+)$/))) {
      await renderSession(reg, decodeURIComponent(m[1]));
    } else {
      renderHome(reg);
    }
    window.scrollTo({ top: 0, behavior: 'instant' });
  } catch (err) {
    document.getElementById('app').innerHTML = `<div class="card">加载失败：${esc(err?.message || err)} <a href="#/">返回首页</a></div>`;
  }
}

window.addEventListener('hashchange', route);
route();
</script>
</body>
</html>
"""


def cmd_add_streamer(args: argparse.Namespace) -> int:
    streamers = load_streamers()
    streamers[args.uid] = {
        "uid": args.uid,
        "name": args.name,
        "room_id": args.room_id or "",
        "badge": args.badge or "B站主播",
        "bio": args.bio or "",
        "accent_color": args.color or "#2563eb",
    }
    PORTAL_ROOT.mkdir(parents=True, exist_ok=True)
    STREAMERS_FILE.write_text(json.dumps({"streamers": streamers}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"ok": True, "uid": args.uid, "streamers_file": str(STREAMERS_FILE)}, ensure_ascii=False, indent=2))
    return 0


def cmd_build(args: argparse.Namespace) -> int:
    streamers = load_streamers()
    dist = Path(args.out_dir).expanduser().resolve()
    sessions_dir = dist / "data" / "sessions"
    if dist.exists() and args.clean:
        shutil.rmtree(dist)
    sessions_dir.mkdir(parents=True, exist_ok=True)

    buckets: dict[str, dict] = {}
    for uid, meta in streamers.items():
        buckets[uid] = {**meta, "sessions": []}

    for job_dir in (sorted(JOBS_ROOT.iterdir()) if JOBS_ROOT.is_dir() else []):
        if not job_dir.is_dir():
            continue
        analysis_file = job_dir / "reports" / "delivery" / "analysis.json"
        plan_file = job_dir / "public_plan.json"
        links_file = job_dir / "reports" / "portal" / "share_links.json"
        if not (analysis_file.is_file() and plan_file.is_file() and links_file.is_file()):
            continue

        plan = json.loads(plan_file.read_text(encoding="utf-8"))
        analysis = json.loads(analysis_file.read_text(encoding="utf-8"))
        link_bundle = json.loads(links_file.read_text(encoding="utf-8"))
        uid = str(plan.get("live_uid") or "unknown")
        if uid not in buckets:
            buckets[uid] = {
                "uid": uid,
                "name": f"主播 {uid}",
                "room_id": "",
                "badge": "B站主播",
                "bio": "",
                "accent_color": PALETTE[len(buckets) % len(PALETTE)],
                "sessions": [],
            }
        st_meta = buckets[uid]
        cloud_files = link_bundle.get("files", [])
        manifest_file = job_dir / "reports" / "timeline_clips" / "timeline_clips_manifest.json"
        clip_manifest = json.loads(manifest_file.read_text(encoding="utf-8")) if manifest_file.is_file() else {"segments": []}
        seg_meta_by_idx = {int(s["index"]): s for s in clip_manifest.get("segments", [])}
        cloud_by_name = {f["name"]: f for f in cloud_files if f["category"] == "clip"}

        for entry in plan.get("entries", []):
            rec = entry["name"]
            rv = analysis.get("recordings", {}).get(rec)
            if not rv:
                continue
            dur = float(rv["duration_sec"])
            session_key = job_dir.name if len(plan.get("entries", [])) == 1 else f"{job_dir.name}__{rec}"
            start_iso = entry.get("session_start_local", "")
            end_iso = entry.get("session_end_local", "")
            start_ts = int(datetime.datetime.fromisoformat(start_iso).timestamp()) if start_iso else 0

            # Build chapters & topics
            raw_topics = rv.get("topics", [])
            temp_topics = [
                {
                    "index": idx,
                    "start_sec": float(it[0]),
                    "end_sec": float(it[1]),
                    "duration_sec": round(float(it[1]) - float(it[0]), 1),
                    "start_hms": ts_hms(float(it[0])),
                    "end_hms": ts_hms(float(it[1])),
                    "title": str(it[2]),
                    "detail": str(it[3]),
                }
                for idx, it in enumerate(raw_topics, start=1)
            ]
            chapters = build_auto_chapters(temp_topics, dur, rv, job_dir.name)
            topics_out = []
            for t in temp_topics:
                idx = t["index"]
                expected_name = seg_meta_by_idx.get(idx, {}).get("clip_name")
                clip_obj = cloud_by_name.get(expected_name) if expected_name else None
                if clip_obj is None:
                    prefix = f"{idx:02d}_"
                    clip_obj = next((v for k, v in cloud_by_name.items() if k.startswith(prefix)), None)
                topics_out.append({
                    **t,
                    "chapter_id": assign_chapter(t["start_sec"], chapters),
                    "clip": clip_obj,
                    "highlights": [],
                    "singing": [],
                })

            def match_topic_idx(a: float, b: float) -> int:
                mid = (a + b) / 2.0
                for t in topics_out:
                    if t["start_sec"] <= mid <= t["end_sec"]:
                        return t["index"]
                return max(topics_out, key=lambda t: max(0.0, min(b, t["end_sec"]) - max(a, t["start_sec"])))["index"]

            highlights_out = []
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

            singing_out = []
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

            # Contact sheet compressed for web
            sheet_url = None
            sheet_src = job_dir / "report_assets" / f"{rec}.jpg"
            if sheet_src.is_file():
                sheet_dst = sessions_dir / f"{session_key}_sheet.jpg"
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(sheet_src), "-q:v", "6", str(sheet_dst)], check=True)
                sheet_url = f"./data/sessions/{session_key}_sheet.jpg"

            total_cloud_bytes = sum(int(f.get("size_bytes", 0)) for f in cloud_files)
            sess_window = f"{start_iso[:16].replace('T', ' ')} ~ {end_iso[11:16]}" if start_iso and end_iso else rec
            session_payload = {
                "meta": {
                    "session_key": session_key,
                    "job_id": job_dir.name,
                    "title": f"{st_meta['name']} {rec} {'跨夜场' if entry.get('cross_night') else ''} · 切片分析",
                    "streamer": st_meta["name"],
                    "uid": uid,
                    "recording": rec,
                    "session_window": sess_window,
                    "duration_sec": dur,
                    "duration_hms": ts_hms(dur),
                    "summary": rv.get("summary", ""),
                    "visual_notes": rv.get("visual_notes", ""),
                    "verification_limits": rv.get("verification_limits", ""),
                    "folder_url": link_bundle.get("folder_url"),
                    "clips_folder_url": link_bundle.get("clips_folder_url"),
                    "total_cloud_bytes": total_cloud_bytes,
                    "total_cloud_human": human_size(total_cloud_bytes),
                    "sheet_url": sheet_url,
                    "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
                },
                "chapters": chapters,
                "topics": topics_out,
                "highlights": highlights_out,
                "singing": singing_out,
                "all_cloud_files": cloud_files,
            }
            (sessions_dir / f"{session_key}.json").write_text(json.dumps(session_payload, ensure_ascii=False) + "\n", encoding="utf-8")

            st_meta["sessions"].append({
                "session_key": session_key,
                "job_id": job_dir.name,
                "recording": rec,
                "date": entry.get("date", rec),
                "cross_night": bool(entry.get("cross_night")),
                "start_ts": start_ts,
                "session_window": sess_window,
                "duration_sec": dur,
                "duration_hms": ts_hms(dur),
                "summary": rv.get("summary", ""),
                "topic_count": len(topics_out),
                "highlight_count": len(highlights_out),
                "singing_count": len(singing_out),
                "total_cloud_human": human_size(total_cloud_bytes),
                "folder_url": link_bundle.get("folder_url"),
            })

    streamers_list = []
    for uid, st in buckets.items():
        st["sessions"].sort(key=lambda x: x["start_ts"], reverse=True)
        st["total_duration_sec"] = sum(x["duration_sec"] for x in st["sessions"])
        st["total_duration_hms"] = ts_hms(st["total_duration_sec"])
        st["total_clips"] = sum(x["topic_count"] for x in st["sessions"])
        st["total_highlights"] = sum(x["highlight_count"] for x in st["sessions"])
        st["latest_date"] = st["sessions"][0]["recording"] if st["sessions"] else ""
        if st["sessions"] or uid in streamers:
            streamers_list.append(st)

    registry = {
        "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
        "streamer_count": len(streamers_list),
        "streamers": streamers_list,
    }
    (dist / "data" / "registry.json").write_text(json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (dist / "index.html").write_text(render_site_html(), encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "dist": str(dist),
        "streamers": len(streamers_list),
        "sessions": sum(len(s["sessions"]) for s in streamers_list),
    }, ensure_ascii=False, indent=2))
    return 0


def find_rclone() -> str:
    return _find_rclone(ROOT)


def rclone_link(rclone_bin: str, cfg: Path, root_id_flags: list[str], target: str) -> str:
    for attempt in range(4):
        proc = subprocess.run([rclone_bin, "--config", str(cfg), *root_id_flags, "link", target], capture_output=True, text=True, check=False)
        if proc.returncode == 0:
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip().startswith("http")]
            if lines:
                return lines[-1]
        if attempt < 3:
            time.sleep(1.2 * (2 ** attempt))
    raise RuntimeError(f"rclone link {target} 失败：{proc.stderr}")


def cmd_publish(args: argparse.Namespace) -> int:
    """将 site_dist 全量资产上传至 Google Drive _site_portal 并生成固定 ID 的 site_manifest.json。"""
    dist = Path(args.out_dir).expanduser().resolve()
    if not (dist / "index.html").is_file():
        raise FileNotFoundError(f"请先执行 build 生成 {dist}")

    rclone_bin = find_rclone()
    cfg = Path(args.config).expanduser().resolve()
    root_id_flags = ["--drive-root-folder-id", args.root_folder_id.strip()] if args.root_folder_id else []
    dest_root = args.dest_root.strip("/")
    remote_dir = f"{args.remote}:{dest_root}/_site_portal" if dest_root else f"{args.remote}:_site_portal"
    subprocess.run([rclone_bin, "--config", str(cfg), *root_id_flags, "mkdir", remote_dir], check=True)

    # 先收集所有本地待发布文件及其内容 sha256[:16]
    local_files: list[dict] = []
    for p in sorted(dist.rglob("*")):
        if not p.is_file() or p.name == "site_manifest.json":
            continue
        rel = p.relative_to(dist).as_posix()
        data = p.read_bytes()
        fhash = hashlib.sha256(data).hexdigest()[:16]
        local_files.append({
            "route": "/" + rel,
            "rel": rel,
            "abs": str(p),
            "size": len(data),
            "hash": fhash,
            "content_type": MIME_MAP.get(p.suffix.lower(), "application/octet-stream"),
        })

    # 若已有上次已发布清单且 hash 未变化则跳过重复上传，加速热更新
    old_manifest_file = PORTAL_ROOT / "site_manifest.json"
    old_routes = {}
    if old_manifest_file.is_file() and not args.force:
        try:
            old_routes = json.loads(old_manifest_file.read_text(encoding="utf-8")).get("files", {})
        except Exception:
            old_routes = {}

    to_upload = [
        f for f in local_files
        if f["route"] not in old_routes or old_routes[f["route"]].get("hash") != f["hash"]
    ]
    print(f"站点共 {len(local_files)} 个静态文件，需更新上传 {len(to_upload)} 个...", flush=True)
    for f in to_upload:
        subprocess.run([rclone_bin, "--config", str(cfg), *root_id_flags, "copyto", f["abs"], f"{remote_dir}/{f['rel']}"], check=True)

    # 获取远端 FILE_ID 并确保每个新增文件已开启公开分享
    ls_out = subprocess.check_output([rclone_bin, "--config", str(cfg), *root_id_flags, "lsjson", remote_dir, "--recursive", "--files-only"], text=True)
    id_by_rel = {x["Path"]: x["ID"] for x in json.loads(ls_out)}
    need_link = [f for f in local_files if f["route"] not in old_routes or old_routes[f["route"]].get("file_id") != id_by_rel.get(f["rel"])]
    if need_link:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = {pool.submit(rclone_link, rclone_bin, cfg, root_id_flags, f"{remote_dir}/{f['rel']}"): f for f in need_link}
            for fut in as_completed(futs):
                fut.result()

    routes_map: dict[str, dict] = {}
    for f in local_files:
        fid = id_by_rel[f["rel"]]
        routes_map[f["route"]] = {
            "hash": f["hash"],
            "size": f["size"],
            "content_type": f["content_type"],
            "file_id": fid,
            "url": f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t",
        }
        if f["route"] == "/index.html":
            routes_map["/"] = routes_map["/index.html"]

    manifest = {
        "version": datetime.datetime.now(TZ_CN).strftime("%Y%m%d_%H%M%S"),
        "generated_at": datetime.datetime.now(TZ_CN).isoformat(),
        "files": routes_map,
    }
    PORTAL_ROOT.mkdir(parents=True, exist_ok=True)
    old_manifest_file.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    subprocess.run([rclone_bin, "--config", str(cfg), *root_id_flags, "copyto", str(old_manifest_file), f"{remote_dir}/site_manifest.json"], check=True)
    m_url = rclone_link(rclone_bin, cfg, root_id_flags, f"{remote_dir}/site_manifest.json")
    m_id = re.search(r"id=([A-Za-z0-9_-]+)", m_url).group(1)
    manifest_dl = f"https://drive.usercontent.google.com/download?id={m_id}&export=download&confirm=t"

    # 若已配置公网门户刷新地址，顺便触发热刷新
    refresh_url = (args.refresh_url or os.environ.get("PORTAL_SYNC_URL", "")).strip()
    if refresh_url:
        headers = {"User-Agent": "bili-clipper-publisher/1.0"}
        sync_token = os.environ.get("PORTAL_SYNC_TOKEN", "").strip()
        if sync_token:
            headers["Authorization"] = f"Bearer {sync_token}"
        try:
            req = urllib.request.Request(refresh_url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=60) as resp:
                print(resp.read().decode("utf-8", errors="replace"), flush=True)
        except Exception as exc:
            print(f"WARN refresh_url 调用失败（已忽略）：{exc}", file=sys.stderr, flush=True)

    print(json.dumps({
        "ok": True,
        "version": manifest["version"],
        "file_count": len(local_files),
        "manifest_file_id": m_id,
        "manifest_download_url": manifest_dl,
    }, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="bili-clipper site-portal", description="生成全体主播多场次统一公网门户")
    sub = ap.add_subparsers(dest="action")

    p_add = sub.add_parser("add-streamer", help="注册或更新主播档案信息")
    p_add.add_argument("--uid", required=True)
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--room-id", default="")
    p_add.add_argument("--badge", default="B站主播")
    p_add.add_argument("--bio", default="")
    p_add.add_argument("--color", default="#2563eb")

    p_bld = sub.add_parser("build", help="扫描全部已交付场次并重建统一静态站点")
    p_bld.add_argument("--out-dir", default=str(DEFAULT_DIST))
    p_bld.add_argument("--clean", action="store_true")

    p_pub = sub.add_parser("publish", help="上传 site_dist 至云端并生成固定 manifest 供公网门户读取")
    p_pub.add_argument("--out-dir", default=str(DEFAULT_DIST))
    p_pub.add_argument("--remote", default=os.environ.get("RCLONE_REMOTE", "gdrive"))
    p_pub.add_argument("--dest-root", default=os.environ.get("GDRIVE_DEST_ROOT", "bili-clipper"))
    p_pub.add_argument("--root-folder-id", default=(os.environ.get("GDRIVE_ROOT_FOLDER_ID", "").strip() or None))
    p_pub.add_argument("--config", default=os.environ.get("RCLONE_CONFIG", str(DEFAULT_CONFIG)))
    p_pub.add_argument("--force", action="store_true")
    p_pub.add_argument("--refresh-url", default=None)

    # 允许直接无子命令即执行 build
    if not argv or argv[0].startswith("-"):
        args = p_bld.parse_args(argv or [])
        return cmd_build(args)
    args = ap.parse_args(argv)
    if args.action == "add-streamer":
        return cmd_add_streamer(args)
    if args.action == "publish":
        return cmd_publish(args)
    return cmd_build(args)


if __name__ == "__main__":
    raise SystemExit(main())
