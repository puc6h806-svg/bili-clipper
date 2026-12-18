# 完整端到端切片处理流程规范（7 阶段 SOP）

本文档记录 `bili-clipper` 从**发现回放 → 下载校验 → 语音转写 → 全文顺序审阅 → 无损切分 → 云端归档 → Cloudflare 边缘门户发布 → 公网验收与安全清理**的完整生产实践。

---

## 阶段 0：前置准备与环境

1. 安装系统依赖：`python >= 3.10`（推荐 3.11）、`ffmpeg` / `ffprobe`、`rclone`（仅上传与云端门户阶段需要）。
2. 初始化仓库环境：
   ```bash
   ./install.sh
   ```
3. 根据机器硬件安装 PyTorch（CPU 版或 CUDA 版），并准备离线语音识别模型 `Qwen3-ASR-0.6B` 至 `models/Qwen3-ASR-0.6B/`（或通过 `.env` 的 `BILI_CLIPPER_ASR_MODEL` 指定目录）。
4. （可选）下载 `YamNet_batch.onnx` 至 `assets/YamNet_batch.onnx`（与 `config/yamnet_model_receipt.json` 中的 SHA-256 核对一致）。
5. 注册待跟踪主播（写入 `portal/streamers.json`）：
   ```bash
   bili-clipper site-portal add-streamer \
     --uid <主播live_uid> \
     --name "<主播昵称>" \
     --room-id "<直播间号>" \
     --badge "B站虚拟主播" \
     --bio "<一句话简介>"
   ```

---

## 阶段 1：登录鉴权与回放发现（`login-qr` / `discover`）

1. B 站扫码登录（Cookie 仅以 `0600` 权限保存在 `.secrets/bili.cookie`）：
   ```bash
   bili-clipper login-qr
   ```
2. 只读核对最近场次（确认跨夜归属、同日多场后缀及预计时长）：
   ```bash
   bili-clipper discover --uid <live_uid> --list-only --limit 10
   ```
3. 生成正式任务目录与分片清单：
   ```bash
   bili-clipper discover --uid <live_uid> --dates 2026-12-16 --job-id streamer_a_20261216
   ```
   - 如某场直播因中途断流出现多路流，可附加 `--pick-main-stream` 自动选取最长主体流并记录副段。
   - 产物分离：`inputs.private.json`（`0600` 含分片 URL）与 `public_plan.json`（去敏公开计划）。

---

## 阶段 2–5：分片下载、原子校验、WAV 提取与 Qwen3-ASR 转写（`run`）

执行单场或断点续跑：

```bash
# GPU 环境（自动 BF16 batch=8，遇 OOM 自动减半降批）
bili-clipper run jobs/streamer_a_20261216

# 纯 CPU 多核环境推荐参数（4 进程 × 每进程 2 线程，稳定提速且内存可控）
bili-clipper run jobs/streamer_a_20261216 \
  --device cpu --cpu-workers 4 --threads 2 --cpu-batch 1 \
  --max-new-tokens 256 --min-free-gb 12 --download-workers 24
```

也可以用 `--local-video` 直接导入本地已有 `.mp4` 走完整分析链路：
```bash
bili-clipper run --local-video /path/to/replay.mp4 --job-id local_test --min-free-gb 10
```

阶段内部保障机制：
- **原子分片校验**：校验每个分片 `moov`/`moof`/`mdat` atoms 与样本数，异常分片自动独立重抓并核对 SHA-256。
- **合并与回执**：FFmpeg `concat` 无损合并为 `videos/<rec>.mp4`，记录 `download_receipt.json`（大小、mtime、SHA-256、5 点抽样解码）。
- **固定滑窗转写**：16kHz 单声道 PCM16 `audio.wav` 按 `25.0s` 窗长、`1.5s` 重叠（`23.5s` 步长）切片推理，逐窗原子落盘 `chunks/0000.json`，随时支持断电/中断续跑。
- **覆盖自检**：自动核对预期窗口数、索引连续性、起点 `0.0` 及末窗覆盖结尾，写出 `coverage_check.json`、`transcript.json`、`transcript.txt`。

---

## 阶段 5–6：辅助模态抽取与全文顺序审阅（`check` / `contact-sheet` / `acoustic` / `read`）

1. 运行覆盖核对、16 帧抽样图与 YamNet 歌声/音乐初筛：
   ```bash
   bili-clipper check jobs/streamer_a_20261216
   bili-clipper contact-sheet jobs/streamer_a_20261216
   bili-clipper acoustic jobs/streamer_a_20261216
   ```
2. **严格按顺序分批全文阅读**（默认每次 80 窗，确保从第 0 窗读至末窗，不跳过任何片段）：
   ```bash
   bili-clipper read jobs/streamer_a_20261216 2026-12-16 --start 0 --end 79 --mark-read
   bili-clipper read jobs/streamer_a_20261216 2026-12-16 --start 80 --end 159 --mark-read
   # ... 直至最后一个窗口
   ```
3. 结合 `report_assets/<rec>.jpg`（16 帧视觉构图）与 `yamnet_scores.npz`（歌声线索），使用 `search` 复核关键梗与时间边界：
   ```bash
   bili-clipper search jobs/streamer_a_20261216 2026-12-16 --query "关键词"
   ```
4. 将完整审阅结果按 [REVIEW_SCHEMA.md](REVIEW_SCHEMA.md) 写入 `reports/reviews/<rec>.json`（`reviewed_chunks` 必须覆盖 `[0, N-1]`）。

---

## 阶段 7：报告生成、无损时间轴切分、云端归档与门户发布

### 1. 生成交付报告与详尽总结
```bash
bili-clipper report jobs/streamer_a_20261216
python scripts/build_detailed_summary.py jobs/streamer_a_20261216
```
产出 `reports/delivery/` 下的 `analysis.json`、`verification.json`、`话题时间轴.csv`、`高光候选.csv`、`唱歌候选.csv`、`录播分析.md/.html` 与《直播内容详尽总结》。

### 2. 按时间轴无损切分全部片段（`split-timeline`）
```bash
bili-clipper split-timeline jobs/streamer_a_20261216
```
- 对每条 `topics` 执行无损剪切并重验证：`ffprobe` 时长偏差 `< 0.15s`、音频抽样与原片相关性 `corr >= 0.85`；
- 如需额外单独精确截取某一高光区间，也可使用 `bili-clipper clip <job_dir> <rec> --start HH:MM:SS --end HH:MM:SS`。

### 3. 单场与队列化发布（Google Drive + Cloudflare Workers）

单场直接执行：
```bash
bili-clipper upload jobs/streamer_a_20261216 --scope timeline
bili-clipper share-portal jobs/streamer_a_20261216
bili-clipper site-portal build
bili-clipper site-portal publish --refresh-url "$PORTAL_SYNC_URL"
```

**多场生产推荐：使用 `ops/` 有序串行发布队列**（带 `flock` 排他锁、`64M` chunk、`tpslimit=1`、`low-level-retries=120` 抗 Google Drive 限流与断连，支持队列文件实时插队）：
```bash
# 编辑 jobs/publish_queue.txt（每行一个 job_id）
nohup bash ops/run_ordered_publish_queue.sh > jobs/ordered_publish_queue.nohup.log 2>&1 &
```

---

## 阶段 8：公网 HTTP 200 验收与安全清理大媒体

遵循 **「每完成一场立即公网 HTTP 200 验收 → 0 失败后立即安全清理大媒体释放磁盘」** 闭环：

1. **公网终验**（校验 `/_health`、`/`、`/data/registry.json`、目标场次 `.json` 与 `_sheet.jpg` 均返回 `HTTP 200` 且云盘文件列表完整）：
   ```bash
   python ops/verify_portal.py --base-url "$PORTAL_BASE_URL" --job-id streamer_a_20261216
   ```
2. **安全清理大媒体**（先预览，再加 `--yes` 执行；强校验 `upload_manifest.json`、`share_links.json`、`SITE_PUBLISH_DONE` 均存在，仅清理 `videos/`、`segments/`、`reports/timeline_clips/` 下的 `.mp4`/`.m4s`/`.ts` 媒体，绝不删除任何 `.json`/`.md`/`.html`/`.csv`/`.jpg` 元数据）：
   ```bash
   python ops/safe_cleanup_media.py --job-id streamer_a_20261216 --verify-url "$PORTAL_BASE_URL"
   python ops/safe_cleanup_media.py --job-id streamer_a_20261216 --verify-url "$PORTAL_BASE_URL" --yes
   ```

---

## 每日凌晨 03:00 自动巡检（`auto-sync` + `systemd`）

`auto_daily_sync.py` 每天自动巡检 `portal/streamers.json` 中所有注册主播的最新回放：
- 支持 `--dry-run` 仅检测输出 JSON；
- 检测到外部人工流水线进程时自动礼让等待；
- 自动跳过已入库、时长过短或刚下播未稳定（默认 `< 20 min`）的流，防磁盘写爆（最低余量保护）；
- 新增场次自动顺序执行「下载 + WAV 提取 → CPU 多进程转写 → `check` + `contact-sheet` + `acoustic`」，完成后在任务目录标记 `.auto_daily_job` (`state: ready_for_review`) 等待审阅切分。

按 [systemd/bili-daily-sync.service.example](../systemd/bili-daily-sync.service.example) 与 [systemd/bili-daily-sync.timer.example](../systemd/bili-daily-sync.timer.example) 配置即可实现每日 03:00 CST 全自动预备。
