# 审阅数据格式规范（`review.json`）

完成 `bili-clipper read` 全文顺序阅读、`contact-sheet` 16 帧视觉抽样及 `acoustic` 声学初筛后，将结构化时间轴与高光标注写入：

```text
<job_dir>/reports/reviews/<recording>.json
```

> 参考样板见 [examples/review.example.json](../examples/review.example.json)。

---

## 顶层字段说明

| 字段 | 类型 | 必填 | 说明 |
|---|---|---:|---|
| `recording` | `string` | 是 | 场次名称，需与 `public_plan.json` 中的 `entries[].name` 一致（例如 `2026-12-16` 或 `2026-12-16_2`） |
| `streamer_name` | `string` | 推荐 | 主播显示名称（覆盖注册表默认名称） |
| `duration_sec` | `number` | 是 | 原片总时长（秒），用于越界校验 |
| `transcript_chunks` | `integer` | 是 | `transcript.json` 中转写窗口总数 `N` |
| `reviewed_chunks` | `[int, int]` | **强制** | 已阅读窗口起止闭区间，**必须为 `[0, N - 1]`**，`make_report.py` 会强校验 |
| `basis` | `string[]` | 推荐 | 分析依据清单（如全文阅读窗范围、16 帧图路径、声学线索文件） |
| `summary` | `string` | 是 | 整场直播高度凝练的全局摘要 |
| `visual_notes` | `string` | 推荐 | 结合 16 帧联系表观测到的画面构图/切换说明 |
| `chapters` | `Chapter[]` | 可选 | 自定义宏观章节；省略时由脚本按话题均分生成时段章节 |
| `topics` | `TopicTuple[]` | 是 | 按时间顺序排列的话题时间轴段落列表 |
| `highlights` | `Highlight[]` | 是 | 高光 / 强看点候选列表（可为空数组 `[]`） |
| `singing_candidates` | `Singing[]` | 是 | 唱歌 / 音乐候选线索列表（可为空数组 `[]`） |
| `verification_limits` | `string` | 推荐 | 核验范围与局限声明（例如未逐帧看片、歌词仅作线索等） |

---

## 嵌套结构详细约束

### 1. `chapters[]`（可选章节对象）

| 字段 | 类型 | 说明 |
|---|---|---|
| `id` | `string` | 章节唯一 ID，如 `ch1` |
| `title` | `string` | 章节标题 |
| `color` | `string` | 十六进制色值，如 `#6366f1` |
| `start_sec` | `number` | 章节起始秒数 |
| `end_sec` | `number` | 章节结束秒数（不得超过 `duration_sec`） |
| `intro` | `string` | 本章内容概述 |

### 2. `topics[]`（话题四元组）

每项为固定 4 元数组：

```json
[start_sec, end_sec, "话题短标题", "本段详细内容摘要（基于真实转写与画面核对）"]
```

- `start_sec`、`end_sec`：原片绝对秒数（`0 <= start_sec < end_sec <= duration_sec`）。
- 建议单段控制在 2～20 分钟，使整场时间轴自然衔接无大段空白。
- `split-timeline` 会依据每一条 `topics` 的 `[start_sec, end_sec]` 和 `话题短标题` 无损切分为 `<序号>_<HHMMSS>-<HHMMSS>_<标题>.mp4`。

### 3. `highlights[]`（高光候选对象）

| 字段 | 类型 | 说明 |
|---|---|---|
| `start` | `number` | 起始秒数 |
| `end` | `number` | 结束秒数（`make_report.py` 强制校验 `0 <= start < end <= duration_sec + 0.05`） |
| `label` | `string` | 高光短标签 |
| `priority` | `string` | 推荐取值：`high` / `medium` / `low` |
| `reason` | `string` | 入选依据（语境、情绪爆发点、反差或弹幕高能理由） |

### 4. `singing_candidates[]`（歌声/音乐线索）

| 字段 | 类型 | 说明 |
|---|---|---|
| `start` | `number` | 起始秒数 |
| `end` | `number` | 结束秒数 |
| `kind` | `string` | 如 `singing`、`bgm`、`hum` |
| `evidence` | `string` | 结合 YamNet 分数与对应窗口转写词句的交叉证据 |

---

## 交付前强校验规则

运行 `bili-clipper report <job_dir>` 时会自动执行以下阻断级校验：
1. `reviewed_chunks` 必须严格等于 `[0, len(transcript.chunks) - 1]`，防止跳读或漏读后强行出报告。
2. 所有 `highlights` 与 `singing_candidates` 时间戳必须落在 `[0, duration_sec + 0.05]` 内且 `start < end`。
3. 所有生成的 `.csv` / `.md` / `.html` / `.json` 交付物都会扫描 `SESSDATA`、`bili_jct`、`live_key`、原始分片内网流前缀，确认 0 泄露。
