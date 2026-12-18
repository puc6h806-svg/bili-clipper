# bili-clipper

> B 站直播录播全自动下载校验、Qwen3-ASR 多进程语音转写、AI 协同审阅时间轴切分、Google Drive 归档与 Cloudflare Workers 多主播公网档案馆的完整工程化流水线。

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-green.svg)](https://www.python.org/)
[![ASR](https://img.shields.io/badge/ASR-Qwen3--ASR--0.6B-purple.svg)](#模型与离线资产准备)
[![Edge](https://img.shields.io/badge/Portal-Cloudflare%20Workers%20%2B%20KV-orange.svg)](cloudflare-worker/README.md)

---

## 核心特性

- **精确场次发现与跨夜处理（`bili_discover.py`）**：按北京时间（UTC+8）开播时间归类，原生处理跨夜场、同日多场（`YYYY-MM-DD_2`）以及断流多路流主段自动识别（`--pick-main-stream`），秘钥与公开计划严格分离（`inputs.private.json` `0600` vs `public_plan.json`）。
- **原子分片校验与断点续转（`job_worker.py`）**：并发拉取 HLS/m3u8 分片并校验 MP4 atoms（`moov`/`moof`/`mdat`）与样本数，异常自动重抓；抽取 16kHz 单声道 WAV 后以 `25s` 窗 / `1.5s` 重叠分窗调用本地离线 `Qwen3-ASR-0.6B`（支持 GPU BF16 自动降批与 CPU 多进程并发），逐窗原子落盘支持随时续跑。
- **多模态辅助与防跳读审阅门禁（`read_transcript.py`、`acoustic_scan.py`、`contact_sheets.py`、`make_report.py`）**：集成 `YamNet` ONNX 声学歌声/音乐初筛 + 16 帧画面联系表；强制按顺序分批阅读并记录 `read_progress`（`reviewed_chunks == [0, N-1]`），否则阻断生成交付报告。
- **无损按轴切分与相关性校验（`split_timeline.py`、`export_clip.py`）**：严格按审阅后的时间轴无损切片，逐段执行 `ffprobe` 时长误差检查（`< 0.15s`）与原片音频抽样相关性验证（`corr >= 0.85`）。
- **抗限流云端归档（`upload_gdrive.py`、`ops/`）**：白名单收集交付物并屏蔽 `.secrets/` 与缓存；提供带 `flock` 排他锁、`64M` chunk、`tpslimit=1` 与高重试的有序串行发布队列，支持队列文件实时插队。
- **零源站带宽 Cloudflare Workers 三层 SPA 档案馆（`build_site_portal.py`、`cloudflare-worker/`）**：生成「主播墙 → 场次时间线 → 交互式时间轴图谱 & 云端直链批量下载」静态站点，通过 `site_manifest.json` 上传至 Google Drive，由 Cloudflare Workers + KV + Edge Cache 提供全球 HTTPS 访问与 `/_sync` 热刷新。
- **公网 HTTP 200 终验与安全清理（`ops/verify_portal.py`、`ops/safe_cleanup_media.py`）**：每场上线后自动校验 `/_health`、`/`、`registry.json`、场次 JSON 与缩略图全部 200；断言元数据与发布标记完好后再安全清理大体积原片/分片释放磁盘。
- **每日凌晨 03:00 自动巡检（`auto_daily_sync.py`、`systemd/`）**：定时扫描已注册主播最新回放，自动礼让人工任务与磁盘保护，自动完成下载、转写与多模态预处理。

---

## 全流程架构

```mermaid
flowchart TD
    A["阶段 1: login-qr / discover\nB站鉴权 · 跨夜与多场识别 · 生成脱敏计划"] --> B["阶段 2-3: job_worker (--skip-transcribe)\nm3u8 分片原子校验 · 无损合并 MP4 · 提取 16kHz WAV"]
    B --> C["阶段 4-5: job_worker (Qwen3-ASR-0.6B)\n25s/1.5s滑窗 GPU/CPU多进程转写 · 覆盖完整性校验"]
    C --> D["阶段 5-6: read / contact-sheet / acoustic\n全序分批阅读 · 16帧抽样 · YamNet歌声初筛"]
    D --> E["审阅产出: reports/reviews/*.json\n话题时间轴 · 章节 · 高光 · 唱歌线索"]
    E --> F["阶段 7: report / detailed_summary / split-timeline\nCSV/MD/HTML报告 · 详尽总结 · 音频相关性校验切分"]
    F --> G["发布队列: ops/run_ordered_publish_queue.sh\n64M分块上传 Drive · share-portal · site-portal build & publish"]
    G --> H["Cloudflare Workers + KV + Edge Cache\n三层缓存公网档案馆 (/_health · /_sync)"]
    H --> I["阶段 8: ops/verify_portal.py -> ops/safe_cleanup_media.py\n公网 HTTP 200 终验通过后安全释放大媒体磁盘"]
```

---

## 目录结构

```text
bili-clipper/
├── bin/
│   └── bili-clipper                 # 统一 CLI Shell 入口包装（自动加载 .env 与虚拟环境）
├── scripts/
│   ├── _paths.py                    # 公共根目录、.env、模型与外部工具路径解析
│   ├── bili_cli.py                  # 统一子命令分发入口
│   ├── bili_discover.py             # 阶段 1：扫码登录、场次发现、跨夜切分与清单拉取
│   ├── job_worker.py                # 阶段 2–5：分片校验下载、提 WAV、Qwen3-ASR 转写与覆盖校验
│   ├── read_transcript.py           # 阶段 5–6：覆盖检查、顺序分批阅读进度追踪、关键词检索
│   ├── acoustic_scan.py             # 阶段 7：YamNet ONNX 声学初筛
│   ├── contact_sheets.py            # 阶段 7：16 帧画面联系表生成
│   ├── make_report.py               # 阶段 7：交付级 CSV / MD / HTML / analysis.json 生成
│   ├── build_detailed_summary.py    # 阶段 7：叙事型《直播内容详尽总结》MD / HTML 生成
│   ├── export_clip.py               # 阶段 7：单段精确剪切与音频相关性校验
│   ├── split_timeline.py            # 阶段 7：按最终时间轴批量无损切分与完整性校验
│   ├── upload_gdrive.py             # 阶段 7：白名单安全上传至 Google Drive（支持断点/限流）
│   ├── build_share_portal.py        # 阶段 7：单场云端分享直链解析与单页 HTML 生成
│   ├── build_site_portal.py         # 阶段 7：多主播多场次三层 SPA 静态站构建与清单发布
│   └── auto_daily_sync.py           # 每日自动巡检、自动下载与多进程转写调度器
├── ops/
│   ├── publish_queued_job.sh        # 单场带 flock 与 64M chunk 抗限流的云端发布脚本
│   ├── run_ordered_publish_queue.sh # 支持中途插队的动态串行发布队列执行器
│   ├── verify_portal.py             # 公网门户 HTTP 200 终验工具
│   └── safe_cleanup_media.py        # 验收通过后安全清理大媒体脚本（默认 dry-run）
├── cloudflare-worker/
│   ├── src/worker.js                # Cloudflare Worker（Edge + KV + Drive 三层缓存与 /_sync）
│   ├── wrangler.example.toml        # Wrangler 配置模板
│   └── README.md                    # 边缘公网部署指南
├── systemd/
│   ├── bili-daily-sync.service.example
│   └── bili-daily-sync.timer.example
├── config/
│   ├── streamers.example.json       # 主播配置模板
│   ├── publish_queue.example.txt    # 发布队列模板
│   ├── yamnet_class_map.csv         # YamNet 521 类音频标签映射
│   └── yamnet_model_receipt.json    # YamNet ONNX SHA-256 校验凭证
├── examples/
│   └── review.example.json          # review.json 完整结构示例
├── docs/
│   ├── WORKFLOW.md                  # 完整端到端 7+1 阶段 SOP 指南
│   └── REVIEW_SCHEMA.md             # 审阅数据格式与门禁约束规范
├── .env.example                     # 环境变量配置模板
├── install.sh                       # Linux 一键虚拟环境与目录初始化脚本
└── requirements.txt                 # Python 依赖清单
```

---

## 快速开始

### 1. 初始化环境

```bash
git clone https://github.com/puc6h806-svg/bili-clipper.git
cd bili-clipper
./install.sh
```

按目标机器硬件安装 PyTorch（见 [requirements.txt](requirements.txt) 顶部注释），并将 `bin/bili-clipper` 软链到 PATH（可选）：

```bash
sudo ln -sf "$(pwd)/bin/bili-clipper" /usr/local/bin/bili-clipper
```

### 2. 模型与离线资产准备

- **Qwen3-ASR-0.6B**（必需）：将离线模型权重放置到 `models/Qwen3-ASR-0.6B/`（或在 `.env` 设置 `BILI_CLIPPER_ASR_MODEL`），流水线默认以 `HF_HUB_OFFLINE=1` 本地运行。
- **YamNet ONNX**（可选，用于 `acoustic` 歌声初筛）：将 `YamNet_batch.onnx` 放置到 `assets/YamNet_batch.onnx`（与 [config/yamnet_model_receipt.json](config/yamnet_model_receipt.json) 的 SHA-256 核对）。
- **rclone**（上传与发布阶段必需）：安装 `rclone >= 1.65` 后执行 `bili-clipper upload setup` 完成 Google Drive OAuth 授权。

### 3. 跑通单场完整流程

```bash
# 1) B 站扫码登录 & 注册主播
bili-clipper login-qr
bili-clipper site-portal add-streamer --uid <UID> --name "<主播名>"

# 2) 发现场次并拉取清单
bili-clipper discover --uid <UID> --list-only
bili-clipper discover --uid <UID> --dates 2026-12-16 --job-id demo_20261216

# 3) 下载校验 + WAV 提取 + ASR 转写
bili-clipper run jobs/demo_20261216 --device cpu --cpu-workers 4 --threads 2

# 4) 辅助抽样与顺序全文阅读
bili-clipper check jobs/demo_20261216
bili-clipper contact-sheet jobs/demo_20261216
bili-clipper acoustic jobs/demo_20261216
bili-clipper read jobs/demo_20261216 2026-12-16 --start 0 --end 79 --mark-read

# 5) 写入 reports/reviews/2026-12-16.json 后，出报告并无损切分
bili-clipper report jobs/demo_20261216
python scripts/build_detailed_summary.py jobs/demo_20261216
bili-clipper split-timeline jobs/demo_20261216

# 6) 串行上传归档并构建发布公网门户
echo "demo_20261216" > jobs/publish_queue.txt
bash ops/run_ordered_publish_queue.sh

# 7) 公网 HTTP 200 终验并安全清理大体积原片/分片
python ops/verify_portal.py --base-url "$PORTAL_BASE_URL" --job-id demo_20261216
python ops/safe_cleanup_media.py --job-id demo_20261216 --verify-url "$PORTAL_BASE_URL" --yes
```

> 详细操作细节、参数调优与自动化部署请阅读 [完整流程 SOP 文档](docs/WORKFLOW.md)、[审阅格式规范](docs/REVIEW_SCHEMA.md) 与 [Cloudflare Worker 部署说明](cloudflare-worker/README.md)。

---

## CLI 子命令速览

| 子命令 | 对应模块 | 核心职责 |
|---|---|---|
| `login-qr` | `bili_discover.py` | B 站二维码登录，Cookie 以 `0600` 写入 `.secrets/bili.cookie` |
| `discover` | `bili_discover.py` | 查询回放列表、处理跨夜/多场、生成任务计划 |
| `run` | `job_worker.py` | 下载校验合并、提取 16kHz WAV、GPU/多进程 CPU 转写、覆盖核对 |
| `check` / `read` / `search` | `read_transcript.py` | 核对窗口覆盖、按顺序分批阅读（`--mark-read`）、关键词检索 |
| `acoustic` | `acoustic_scan.py` | YamNet ONNX 音乐/歌声声学初筛 |
| `contact-sheet` | `contact_sheets.py` | 生成 16 帧均匀画面抽样图 |
| `clip` | `export_clip.py` | 按原片时间点精确剪切并校验单段片段 |
| `split-timeline` | `split_timeline.py` | 依据时间轴批量无损切分全部片段并做时长/音频相关性校验 |
| `report` | `make_report.py` | 生成 CSV / Markdown / HTML / `analysis.json` / `verification.json` |
| `upload` | `upload_gdrive.py` | 白名单安全上传至 Google Drive（支持 `setup` / `check` / `--dry-run`） |
| `share-portal` | `build_share_portal.py` | 解析单场云端分享直链并生成单页 HTML |
| `site-portal` | `build_site_portal.py` | 管理 `streamers.json`，构建并发布多主播三层 SPA 门户 |
| `auto-sync` | `auto_daily_sync.py` | 自动检查所有注册主播最新回放并执行预处理 |
| `status` | `bili_cli.py` | 查看指定任务 `status.json` |

---

## 安全与隐私设计

- **凭证隔离**：Cookie（`.secrets/bili.cookie`）、分片源 URL（`inputs.private.json`）与 rclone Token（`.secrets/rclone.conf`）严格限制 `0600`/`0700` 权限，且已被 `.gitignore` 与 `upload_gdrive.py` 的强过滤白名单双重拦截，绝不进入公开清单、交付报告或云端门户。
- **交付脱敏检查**：`make_report.py` 在输出 CSV/MD/HTML 后执行字节级关键字扫描，若检测到 `SESSDATA`、`bili_jct`、`live_key` 等敏感字段直接阻断报错。
- **门户刷新增稳**：`cloudflare-worker/src/worker.js` 支持通过 `SYNC_TOKEN` Secret 保护 `/_sync` 接口，防止恶意触发缓存预热。

---

## License

[MIT License](LICENSE)
