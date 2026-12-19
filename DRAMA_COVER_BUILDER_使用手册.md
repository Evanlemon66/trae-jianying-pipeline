# Drama Cover Builder 短剧封面生成 Skill 使用手册

> 版本：v1.2 · 2026-12-19（阶段 2b 改为 AI 直出金字 + `badge_overlay` 收口；Pillow 叠字转遗留）  
> 路径：`<项目根>/.trae/skills/drama-cover-builder/`  
> 适用：Trae CN / Trae International（项目内 Skill，可被 pipeline / batch_runner / 任意脚本独立消费）  
> 口径：以 skill 包内实现为准（`SKILL.md`、`references/cover-spec.md`、`references/cover-text-spec.md`、`references/handoff-contract.md`、`scripts/drama_cover.py`、`scripts/badge_overlay.py`）

---

## 目录

- [1. 架构概览](#1-架构概览)
- [2. 系统要求](#2-系统要求)
- [3. 文件结构](#3-文件结构)
- [4. 快速上手](#4-快速上手)
- [5. 子命令详解](#5-子命令详解)
- [6. 阶段 1：标题生成](#6-阶段-1标题生成)
- [7. 阶段 2：AI 出图 + AI 直出金字 + 本地收口](#7-阶段-2ai-出图--ai-直出金字--本地收口)
- [8. 阶段 3：剪映草稿写入](#8-阶段-3剪映草稿写入)
- [9. 与 pipeline 集成](#9-与-pipeline-集成)
- [10. 常见问题](#10-常见问题)

---

## 1. 架构概览

Skill 是**三阶段独立模块**：

```
                drama-cover-builder skill
           ┌────────────────────────────────┐
           │                                │
  ┌────────▼────────┐  ┌────────────────────▼──────────────┐  ┌──────────────────▼────────┐
  │ 阶段 1 标题生成   │  │ 阶段 2 Pillow 合成                   │  │ 阶段 3 剪映草稿写入          │
  │ (Agent 调 LLM)   │  │ (compose_cover / compose_full_set) │  │ (set_draft_cover + ...)     │
  │                  │  │                                    │  │                            │
  │ 核心能力：       │  │ 核心能力：                           │  │ 辅助能力（主要 pipeline 消费）│
  │ • 读 title-spec.md│ │ • 底图裁切 + 蒙版 + 标题排版          │  │ • 写 draft_cover.jpg        │
  │ • Agent 在线生成 │  │ • 2 尺寸族：竖 1080×1920 / 横 2848×1600│  │ • 写原生 composition 结构    │
  │ • Ollama 兜底    │  │ • 4 样式 × 可选标题                  │  │ • ffmpeg select+thumbnail   │
  │                  │  │ • 一键出 3 横 + 1 竖                 │  │ • 自动探测 / 冲突点抽帧      │
  └──────────────────┘  └────────────────────────────────────┘  └───────────────────────────┘
```

**消费方**：谁都能独立调——Trae 对话直接用、任意脚本 `import drama_cover`、CLI 单独跑。pipeline.py 和 batch_runner.py 是阶段 3 的主要消费者，但阶段 1 和阶段 2 完全不依赖 pipeline。

---

## 2. 系统要求

### 必需

| 组件 | 版本 | 位置 |
|------|------|------|
| Python | 3.12+ | 任意 |
| Pillow | 10+ | `pip install pillow` |
| ffmpeg | 任意 | 三重查找：PATH → `<依赖根>\tools\ffmpeg\bin` → WinGet 路径 |
| 中文字体 | msyhbd | `C:\Windows\Fonts\msyhbd.ttc`（Windows 自带） |

### 可选

| 组件 | 用途 |
|------|------|
| Ollama qwen2.5:7b | 离线标题生成兜底（Agent 在线生成优先） |

> **纯封面场景不需要 torch、demucs、faster-whisper、funasr-onnx、videocaptioner 等大型 AI 包。**

---

## 3. 文件结构

```
.trae/skills/drama-cover-builder/
├── SKILL.md                              ← Skill 入口（能力边界 / 路由 / 契约 / 门禁）
├── scripts/
│   ├── drama_cover.py                    ← 主脚本（argparse CLI + Python API）
│   └── badge_overlay.py                  ← 阶段 2b 收口：LANCZOS 归一化 + 左上频道角标
├── assets/
│   ├── style_ref/
│   │   └── title_gold_sample.png         ← 繁体榜书金字样张（AI 直出标题的双参考②）
│   └── compose_styles/
│       └── pillow_styles.json            ← 遗留：旧 Pillow 叠字样式表（已停用）
└── references/
    ├── title-spec.md                     ← 阶段 1：标题生成唯一执行标准（v4）
    ├── track-spec.md                     ← 六赛道判定与 72 钩子角色
    ├── cover-text-spec.md                ← 阶段 2b：烧字短标题公式 / AI 直出金字 / 安全区 / 质检
    ├── cover-spec.md                     ← 阶段 2：出图硬约束与构图规范（含 P0 否决）
    ├── prompt-spec.md                    ← 阶段 2：逐标题六段提示词与 cover_short 字段
    ├── visual-style-spec.md              ← 阶段 2：12 轴风格卡与去同质化门禁
    ├── channels.md                       ← 出图渠道矩阵与当前默认口径
    ├── handoff-contract.md               ← job.json / covers_manifest / 版本封面绑定的唯一契约
    ├── runbook-cover-8p.md               ← 封面生产 runbook（含质检清单）
    ├── scorecard.md                      ← 七维评分与矩阵推荐规则
    ├── failure-cases.md                  ← 翻车案例库 + 已验证标题台账
    ├── platform-rules.md                 ← 审核红线 / 平台规格 / 烧字字数档位
    ├── ab-testing.md                     ← 发布侧 A/B 设计（预留，未启用）
    └── archive/v3-spec.md                ← v3 历史规范（仅追溯）
```

### CLI 调用

```powershell
$skillScripts = "<项目根>\.trae\skills\drama-cover-builder\scripts\drama_cover.py"
python $skillScripts --help
```

### Python API 调用

```python
import sys, os
sys.path.insert(0, os.path.join(
    "<项目根>", ".trae", "skills", "drama-cover-builder", "scripts"))
import drama_cover as dc

dc.compose_cover("base.jpg", "out.jpg", title="谁料野猪王竟被他一箭放倒",
                 style="classic_red_stroke", size_family="horizontal")
# ↑ 遗留 API：本地字体叠字合成，已废弃、不作交付路线（当前交付走 AI 直出金字 + badge_overlay 收口）
```

---

## 4. 快速上手

### 场景 A：Trae 对话中直接用（阶段 1+2，最核心）

```
你：帮我给这段短剧简介生成标题
简介：知青为了活下去，带着粮肉和一群敢打敢拼的兄弟...
底图：<素材图>
```

流程（**阶段 1 → 用户选择 → 阶段 2，中间有强制选择门禁**）：

```
1. Trae 读 `references/title-spec.md` → 按规范生成 12 条标题（3 方案 × 4 版本）
2. 以 T1—T12 平铺编号呈现，停下等用户选择 ← Agent 不代选、不自动往下走
3. 用户每次回一个编号，依次为封面1/2/3 各选 1 条（也可一次给三个），或自主提供 3 条自定义标题
4. 3 条标题按**封面位**映射到 3 张横版封面（与标题所属版本无关）：
   封面1 → 爆点定格 / 封面2 → 双重对照 / 封面3 → 守护·对峙·真相
5. 按 `references/prompt-spec.md` 写每组 4 条提示词（含 `cover_short`），先过 `cover-prompt-review` 门禁
6. AI 出图后，横版简标题由 AI 图生图双参考直出榜书金字（`references/cover-text-spec.md`）
7. `scripts/badge_overlay.py` 归一化到契约尺寸并叠左上角标
```

### 场景 B：用户自主给标题（跳过阶段 1）

```
你：直接用这三条标题做封面：
1. 他拿義兄當親哥，義兄卻反手背叛——...
2. 當年遭義兄背叛，他連口氣都沒處發——...
3. 一個趕山的也配號令萬獸？...
底图：<素材图>
```

Trae 跳过阶段 1，直接进阶段 2 合成。

### 场景 C：CLI 单步组合

```powershell
$skill = ".trae\skills\drama-cover-builder\scripts\drama_cover.py"
$badge = ".trae\skills\drama-cover-builder\scripts\badge_overlay.py"

# Step 1: 从视频抽最佳帧（作身份锚点/裸图底子）
python $skill art-from-video --video "<剧集根>\第1集.mp4" --out "best_frame.jpg"

# Step 2: 按 prompts.json 交 AI 出图（豆包 Seedream image_edit，每组 4 张：3 横 + 1 竖）
#         横版再走一轮图生图直出榜书金字，双参考 = 本剧裸图 + assets\style_ref\title_gold_sample.png

# Step 3: 收口——归一化到契约尺寸并叠左上频道角标
python $badge --input ".\cover_out\cover_01.png" --output ".\cover_out\cover_01.png" --orientation horizontal
python $badge --input ".\cover_out\cover_04_vertical.png" --output ".\cover_out\cover_04_vertical.png" --orientation vertical

# Step 4: 只把竖版写进剪映草稿（草稿根默认是 projects_root，见 presets.json）
python $skill write-draft --cover ".\cover_out\cover_04_vertical.png" --draft-dir "<剪映草稿根>\80ganshan_ep01"
```

### 场景 C：pipeline 自动消费（阶段 3）

pipeline.py 启动时自动注入 skill 路径，封面来源有三档优先级：

```
1) pipeline 内部调用 skill 的 ffmpeg 抽帧 → set_draft_cover(extract_from_video=...)
2) 用户传了 --cover-image → set_draft_cover(cover_image=...)
3) batch_runner.py 自动探测 → detect_cover_from_dir(series_dir)
```

---

## 5. 子命令详解

### 5.1 title

```powershell
python drama_cover.py title --synopsis "<简介文字或.txt路径>" --out ./titles/
```

**推荐方式**：Agent 读 `references/title-spec.md` 后直接在对话中调在线模型生成。CLI 里的 title 子命令主要输出规范路径指引，离线 Ollama 兜底可后续加。

输出（Agent 在线生成）：3 个 JSON 对象，每个含 `version`（hit/revenge/legend）、`title`、`style_notes`。

### 5.2 art-from-video

```powershell
python drama_cover.py art-from-video --video <mp4> --out best_frame.jpg
  [--scene-threshold 0.35]      # select 场景变化阈值
  [--thumbnail-batch 500]       # thumbnail 候选帧数上限
  [--fallback-time 3.0]         # 失败后回退固定秒数
```

逻辑：
1. `select=gt(scene,0.35)` 过滤静止帧、片头黑场、logo
2. `thumbnail=n=500` 从剩余帧选颜色直方图最接近全片平均的
3. 失败回退固定 3s 抽帧

### 5.3 badge_overlay（阶段 2b 收口，**当前交付路线**）

```powershell
python badge_overlay.py --input <原图> --output <输出.png> --orientation horizontal|vertical
  [--width 2848 --height 1600]   # 覆盖归一化目标尺寸
  [--zh "琥珀短劇社"] [--en "AmberTale Drama"]
  [--font-black <Black.otf>] [--font-bold <Bold.otf>]
  [--no-normalize]               # 只叠角标不缩放
```

| --orientation | 归一化尺寸 | 角标位置 / 字号（中·英） |
|--------|------|------|
| `vertical` | 1080×1920 | (48,44) / 38·22 |
| `horizontal` | 2848×1600 | (60,50) / 46·28 |

- 只做两件事：`Image.LANCZOS` 归一化 + 左上角深色半透明胶囊角标（黄细描边）；**不渲染标题字形**。
- 标题字形由 AI 双参考直出（裸图 + `assets/style_ref/title_gold_sample.png`），规则见 `references/cover-text-spec.md`。
- 字体默认探测 `NotoSansCJKtc-Black/Bold`（本机用户字体目录与系统目录），缺字体直接报错，不静默降级。
- 旧的 `compose-pillow`（本地字体叠字，4 样式）**已废弃**，仅保留命令与样式表作历史参考，不再作为交付路线。

### 5.4 write-draft

```powershell
python drama_cover.py write-draft --cover <封面jpg> --draft-dir <草稿目录>
```

**剪映 5.9 正确做法——两阶段写入**：

```
Step 1: 写 draft_cover.jpg（<草稿目录>\draft_cover.jpg）
Step 2: 写原生 composition 结构（pipeline.py 已验证的正确做法）
  ├── 复制封面图 → Resources/cover/<uuid>.<ext>
  ├── materials.drafts 里建 type=composition 材质，内嵌 photo 视频段
  └── 顶层 draft["cover"] 设为 {cover_draft_id, type:"image", sub_type:"local"}
```

> **只写 draft_cover.jpg 不够**——剪映 5.9 打开草稿时若顶层 cover 字段为 None，会用第一帧覆盖它。

### 5.5 full（一键全链路，**遗留**）

> 该命令仍走本地 Pillow `bottom_tape` 合成竖版，属已废弃路线，仅作无渠道时的临时兜底；正常交付请按 §7 走 AI 出图 + AI 直出金字 + `badge_overlay` 收口。

```powershell
python drama_cover.py full
  [--video <mp4>]           # 视频抽帧（--base-image 优先级更高）
  [--base-image <jpg>]      # 本地图片
  [--title "<标题>"]         # 可选，不传则无标题
  [--out ./cover_out]
  [--draft-dir "<草稿目录>"] # 可选，传入后自动执行 write-draft
```

---

## 6. 阶段 1：标题生成

**核心规范文件**：`references/title-spec.md`（v4.7，Agent 读了之后自己在会话中调 LLM）
**配套文件**：`references/track-spec.md`（六赛道与 72 钩子）、`references/scorecard.md`（七维评分）、`references/failure-cases.md`（翻车案例与台账）

**产出结构**：一次出**候选池两层 24 条** —— T 策划层 `T1—T12`（3 方案 × 4 版本）+ N 投放层 `N1—N12`（四标准 × 3 条）；只出 T 层时 `titles.count=12`。

### 6.1 赛道判定（必须早于写标题）

1. 先输出**赛道判定卡**：主赛道 / 辅助赛道 / 置信度 / 简介原句证据 / 核心反转动力 / 禁用错位；未完成 `track_decision` 不得写标题。
2. 六赛道：`family_ethics` 家庭伦理 / `beachcombing` 赶海 / `hunting_mountain` 狩猎赶山 / `apocalypse_storage` 末世囤货 / `fantasy_system` 高武玄幻·系统御兽 / `hidden_identity` 隐藏身份。
3. 主钩子只从**本赛道 8 个 `opening`** 中选；全池至少覆盖 8 种主钩子、同一 ID 最多 3 次；`escalation/closing` 不硬做开场；素材不足减条不编造。

### 6.2 两层结构（T 策划层 + N 投放层）

| 层 | 编号 | 字数 | 用途 |
| --- | --- | --- | --- |
| T 策划层 | `T1—T12`（3 方案 × 4 版本） | 60—80（版3 55—70） | 长线故事流主标题、矩阵比稿 |
| N 投放层 | `N1—N12`（四标准 × 3 条） | 32—40 | 信息流投放短标题、A/B、第二账号差异化 |

- N 层四标准依次锁**封面 1 / 2 / 3**；竖版取本组 3 条中总分最高者，不另出第 4 条。
- 标准 2/3/4 即心理学三维度（认知失调 / 视角不对称 / 快速反差），不重复编号。
- N 层就是原 B 账号差异层，已合并；**不因账号数再加 12 条**。

### 6.3 T 层：三方案差异化（3 方案 × 4 版本 = 12 条）

| 方案 | 策略 | 系列特征 |
|------|------|---------|
| **S1 taiyo** | 身份反差 · 数字冲击 | 重「数字与资产」 |
| **S2 coppie** | 情感驱动 · 冲突对比 | 重「恩怨情感对撞」 |
| **S3 viral** | 好奇缺口 · 社会认同 | 重「群体反应与身份反转」 |

#### 四版本定义

#### 版1｜爽文①·先抑後揚·抓馬現場打臉線
開頭踩慘劇/絕境鉤 → 重生/覺醒當場反擊 → 暴富/異能誇張展現 → 現場打臉反派 → 誇張幸福/成就結尾。走即時狗血、當場羞辱路線。

#### 版2｜爽文②·先抑後揚·前世回溯雪恥線
前世/前史慘狀深度回溯 → 開掛翻盤 → 複仇/奪業打臉 → 「連本帶利討回一切/不讓悲劇重演」收尾。與①拉開差異：①重現場即時打臉，②重積累回溯雪恥。

#### 版3｜傳奇版·專屬狠反問·兩套默認範式
**誅心戳背叛款**：緊扣背叛/構陷細節，戳破對方「兄弟/情義」偽裝，直擊道德痛點。
**霸氣守山款**：以主角地位/地盤/實力為核心，踩對方「不配入門/分一杯羹」，凸顯地位碾壓。

#### 版4｜機制版·不绑构图
从八族技法池（数字资产反差 / 关键物件聚焦 / 结局倒叙 / 身份体面反差 / 价值情绪反转 / 群体社会反应 / 悬念信息缺口 / 处境痛点点名）中取 1 族 + 至多 1 个次机制，结尾仍走打脸四式。三格族不重复，字数同 60-80。

#### 硬规则（详见 references/title-spec.md）

- **素材边界（最高纪律）**：只用简介原文元素；夸张只允许 5 个白名单维度（异能画面/财富堆砌/贵人态度/社会反应/地位碾压）；禁止编造剧情事件（背叛方式/牢狱/死因/反派下场）
- 繁體字、第三人稱「他」；禁用主角本名，不擅自增改劇情
- 字数：T 层 60—80（版3 反问 55—70），N 层 32—40；字数未达标＝不完整，须重写
- **有效爆点密度**：按版本控制 `beat_count`，伪爆点（震驚／後悔／很強／發財）不计；前 15 字做语义去重，同批不得撞开场
- 开头必须撞上本赛道矛盾/悬念/反差，前 25 字至少一个 `！`/`？`/`——`；结尾走本赛道收束或打脸四式
- 每条出稿前过 title-spec §6（T 层质检清单）/ §9.8（N 层八条硬指标）

### 6.4 七维评分与呈现

- 七维各 0—5 分（第一眼 / 与我有关 / 信息缺口 / 情绪峰值 / 具体画面 / 新鲜程度 / 内容兑现），合计 0—35，均值保留两位。
- **硬门槛**：内容兑现 < 4 → 直接重写；具体画面 < 3 → 重写；伪爆点不得抬高任何评分。结构错误（主钩子非 opening、密度不合版本区间、组合不属四类因果、前 15 字重复）属评分前重写项。
- 推荐标注：T 层每个版本 3 条中最高分标 `推荐`（共 4 个），N 层每个标准 3 条中最高分标 `推荐`（共 4 个）；只推荐、不排序、不删条。
- **上屏格式（硬约束）**：编号 / 组 / 赛道钩子 / 标题全文 / 字数 / 七维分项 / 合计 / 均值 / 推荐，缺分项即不合格（title-spec §10）。

### 6.5 门禁：分组选择表达式（强制人工）

交付后**停下**，用户按组手选，一段 = 一组 = 一个发布账号：

```
t1 t2 n1，t5 t9 n12
```

- 组内 3 个编号，顺序即封面 1 / 2 / 3；组内不可重复，跨组允许重复（同 3 条 = 视觉 A/B）。
- 组间用中文逗号 `，` 或分号 `；`；T/N 可混选，大小写不敏感；组数即版本数（A/B → `presets_a`/`presets_b`）。
- 候选编号超过选择题上限，**不用 AskUserQuestion**，直接让用户回编号；Agent 不代选、不预设默认项。
- 门禁未过不得进阶段 2；**默认不得主动走 `resolve` 的 auto/recommended 兜底**，只有用户明确要求跳过门禁时才用，并注明「已按 auto 兜底选稿」。
- 落盘：`python lib/job_manifest.py select --job "<cover_job>" --groups "t1 t2 n1，t5 t9 n12"`（或交 `02_titles/selection.json`，由 `ingest` 读入）。

### 6.6 阶段 1 → 阶段 2 衔接

- 每组 3 条标题 → 该组 4 张封面（3 横 + 1 竖）；第二组必须用第二组标题出图，不得复用第一组。
- 跨组同标题只能做「同事实 + 不同视觉路线」A/B，至少 4 轴不同。
- 阶段 2 提示词与 `cover_short` 由 Stage 1.5 一并定稿，先过 `cover-prompt-review`（Stage 1.6）再出图。

> 完整规则：`references/title-spec.md` §9.6（门禁语法）、§10（呈现格式）、§9.1—9.9（N 层四标准）。

---

## 7. 阶段 2：AI 出图 + AI 直出金字 + 本地收口

> 旧「Pillow 叠字 4 样式」路线已废弃（`compose-pillow` 仅留命令与样式表作历史参考）。当前交付路线三段：**AI 重绘出图 → AI 图生图直出榜书金字 → 本地归一化 + 左上角标**。

### 出图（Stage 2）

- 渠道：豆包自有 Seedream，`image_edit` 为主、`image_gen` 用于无参考图；模型 5.0 Pro / 5.5 择优，生成图过一次即梦 pro 基础智能超清 2K（不用被 VIP 拦截的 paz 模型）。
- 每组 4 张（3 横 + 1 竖），逐标题独立风格卡与六段提示词，任意两张 ≥4 轴不同；规则见 `prompt-spec.md` / `visual-style-spec.md` / `cover-spec.md`。
- 出图前先过独立审核门禁 `cover-prompt-review`（`03_prompts/review.json`，`gate=pass` 才出图）。

### 烧字（Stage 2b）

- 横版简标题由 AI 双参考直出毛笔榜书金字：① 本剧定稿裸图；② `assets/style_ref/title_gold_sample.png`（只借字形与金字字效，不带样张场景）。
- 文案取 Stage 1.5 定稿的 `cover_short`，逐字一致、繁体不回落；竖版默认不烧字（`cover_short=[]`）。
- 规则与质检门禁见 `references/cover-text-spec.md`。

### 收口（本地）

`scripts/badge_overlay.py` 一次完成 LANCZOS 归一化与左上角标（见 §5.3），成品即交付图。

### 画布参数

```json
{
  "vertical":   { "width": 1080,  "height": 1920 },
  "horizontal": { "width": 2848, "height": 1600 }
}
```

### 旧路线参数（已停用）

`assets/compose_styles/pillow_styles.json` 保留 4 样式（`classic_red_stroke` / `shadow_outline` / `neon_glow` / `bottom_tape`）与自动换行、无标题模式等旧口径，仅作追溯；新剧集不再使用。

### 竖版元素完整性（P0，整张作废）

竖版与横版是同一套元素要求：人物、动物、关键道具、场景元素必须齐全完整。判定基准是**竖版扣掉顶部标题占位后的安全画面区**。出现以下任一情况即判不合格，**整张作废重出，不进入评分**：

- 横版有、竖版没有的元素（竖幅裁切丢掉关键道具/人物/场景）；
- 元素被切边、只露局部、外形不可辨认；
- 顶部标题区压住动物头部或主体。

横版、竖版同标准；动物完整性（不得截断头/四肢/尾）是另一条独立 P0，两条可同时命中。出图后人工/VLM 复核，不引入检测模型。原文见 `references/cover-spec.md` 的两条 P0 否决项。

---

## 8. 阶段 3：剪映草稿写入

### 正确做法（两阶段）

```
写 draft_cover.jpg          ← 让剪映缩略图立刻显示
写原生 composition 结构      ← 防止剪映 5.9 用第一帧覆盖 draft_cover.jpg
```

两个步骤合并在 `set_draft_cover()` + `set_cover_composition()` 里，`write-draft` 子命令自动调用。

### 落盘原语：`draft_io.write_draft_content`

`write-draft` 不再自己 `json.dump`，草稿文件写入统一走 `pipeline/draft_io.py`（全仓唯一写盘点），顺序固定：

1. **不变量校验**：逐段比较 `source` 素材时长与片段目标时长（按帧比较，允许 1 帧取整误差），并递归校验内层草稿；超限抛 `DraftInvariantError`；
2. **备份**：默认写 `<draft_content.json>.coverbak_<ts>`；
3. **原子替换**：先写临时文件再 `os.replace`，不会出现写一半的 JSON；
4. **新鲜度留痕**：可选写 sidecar。

校验不过就**拒绝落盘**并打印原因，旧草稿保持可用，不会留半成品。skill 包外运行时若找不到 `pipeline/draft_io.py`，`save_draft()` 直接报错，不会退回裸 `json.dump`。

### 版本封面绑定（B/C 组）

多版本时每份草稿的 `draft_cover.jpg` 必须取**本组**竖版图（基础版 `04_covers/cover_04_vertical.*`，扩展版 `04_covers/<组>/cover_04_vertical_<组>.*`），统一由 `job_manifest.resolve_profile_cover()` 解析：

- 本组有竖版图 → 用它；
- 本组缺图 → **不回退 A 组封面**，改用本剧视频抽帧兜底，台账记 `cover.source=frame`；
- 连可抽帧的视频都没有 → **硬失败**，报出缺图的组与张数，不进入导出。

### ffmpeg 抽帧（art-from-video / set_draft_cover）

`select=gt(scene,0.35),thumbnail=n=500` 双层筛选——select 先筛掉静止帧，thumbnail 从候选里挑颜色直方图最接近全片平均的，避开片头黑场/模糊帧/logo 帧。

### 辅助能力（其他脚本可消费）

| 函数 | 作用 | 消费者 |
|------|------|--------|
| `detect_cover_from_dir(dir)` | 从剧集目录自动探测封面（封面.png → 目录下第一张图） | batch_runner.py |
| `extract_at_conflict_point(video, conflict_time_s, peak_json_path)` | 从音频冲突点精确抽帧 | save_covers.py / 任意分析脚本 |
| `_cover_start_for_cut(video_path, cut_us)` | 裁点对应的封面分析起点（避免抽到被裁掉的开头） | pipeline.py 裁片流程 |

---

## 9. 与 pipeline 集成

### pipeline.py

```python
# 自动注入 skill 路径并导入（pipeline.py 顶部）
_dcb_scripts = os.path.join(_REPO_ROOT, ".trae", "skills",
                            "drama-cover-builder", "scripts")
sys.path.insert(0, _dcb_scripts)
from drama_cover import (
    set_draft_cover,
    set_cover_composition,
    _cover_start_for_cut,
)
```

pipeline 保留 `gen_uuid()`（被 28+ 非封面调用），skill 内部自己 `import uuid` 定义独立版本，两者互不依赖。

### batch_runner.py

```python
import drama_cover as _dc

# 封面自动探测（原 17 行内联代码 → 1 行 skill 调用）
found = _dc.detect_cover_from_dir(series_dir)
```

### 三种封面来源（pipeline 内部解耦）

```
1) skill 生成  →  AI 出图 + 直出金字 + badge_overlay 收口 → 产物路径传给 pipeline
2) 本地图片   →  --cover-image 参数
3) ffmpeg 抽帧 →  skill 的 set_draft_cover(extract_from_video=...)
```

pipeline 只管消费，不关心来源。多版本时以 `covers_manifest` 与本组竖版图为准，见下面三节。

### cover_job 封面台账（`04_covers/covers_manifest.json`）

走完整链路（`cover_job` + `ingest`）时，封面不是散图，而是登记进台账。每条只认这些字段：

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `group` | 是 | 组名 `a` / `b` / `c`…，与版本名一致 |
| `slot` | 是 | `1` / `2` / `3` / `vertical` |
| `file` | 是 | 相对 job 目录的路径 |
| `sha256` | 是 | 以磁盘实算为准；台账里已写的值与磁盘不一致即报错 |
| `bytes` | 是 | 文件字节数 |
| `variant_of` | 扩展组必填 | 指向真实存在的 A 组同槽源图；基础版必须为空 |
| `variant_of_sha256` | 扩展组必填 | 源图 sha256，必须与磁盘一致 |

`size` / `title_id` / `crop` 可选。台账由 `ingest`（`job_manifest.sync_covers_manifest`）按磁盘实图重建，不要手写。扩展组源图缺失、sha 不匹配、基础版写了 `variant_of` 都算错误：2026-11-14 之后创建的 job 直接阻断 ingest；存量 job 只告警，可用 `--strict-manifest` / `--lenient-manifest` 覆盖。

### 版本判定：组数即版本数

先读 `job.json` 已声明的组（`titles.selected_groups[].group` → `prompts.items[].group` → `workflow.preset_profile`）；job 缺失或不完整才回落到 `03_prompts/prompts.json` 的 `items[].group`。判定来源（`job` / `job+prompts` / `prompts` / `default`）会写进计划与 watcher 日志。

组按 A/B/C… 排序，组序即版本序（A→`presets_a`、B→`presets_b`），**组数即版本数**。某组缺 `presets_<组>` 只把该组标 blocked，基础版照常导出。

### 导出闸门

导出前两道硬闸，任一不过都不导出：

1. **剪辑闸门**：最近一次 edit 失败且未修复（`failed` / `paused` / 退避中 / 退避窗口已到但尚未重跑成功）一律不进导出；窗口已过且已有草稿时，本轮改为**重跑剪辑**，不拿旧草稿导出。
2. **产物闸门**：导出进程返回成功，但三件套（`.mp4` / `-封面.jpg` / `.mp4.progress.json`）缺任一件，或质检不过，整单判失败（`failure_class=verify_failed`），不写 `video.outputs`、不算已导出。

---

## 10. 常见问题

### Q: 为什么有两个 gen_uuid？
pipeline.py 里的 `gen_uuid()` 被创建草稿、轨道 ID、片段 ID、demucs 路径生成等 28+ 处非封面代码调用，不能删。skill 里自己定义一份独立版本，两者互不依赖。

### Q: `covers_manifest.json` 报 sha256 / bytes 不一致怎么办？
别手改台账。台账按磁盘实图重建：确认 `04_covers/` 下的图没被替换或删掉，然后重跑 `ingest`（必要时加 `--strict-manifest` 定位到具体 group/slot）。扩展组还要确认 `variant_of` 指向的 A 组源图仍在、sha 未变。

### Q: B/C 版为什么没有沿用 A 版封面？
契约要求版本封面各用各的。本组缺竖版图时改为视频抽帧兜底（台账 `cover.source=frame`），不再回退 A 组；连可抽帧的视频都没有就直接失败，避免张冠李戴。

### Q: write-draft 为什么要写原生 composition？
**只覆盖 draft_cover.jpg 不够**——剪映 5.9 打开草稿时若顶层 `cover` 字段为 None，会用视频第一帧覆盖掉 draft_cover.jpg。必须同时建 composition 材质并挂到 `materials.drafts` + 设置顶层 `cover` 字段。

### Q: SKILL.md 放哪？
项目内 `.trae/skills/drama-cover-builder/SKILL.md`（跟 `.trae/skills/jianying-editor/` 平级）。Phase 1 决定理由：两个 skill 都服务这个短剧 pipeline，项目内 scope 路径清晰。

### Q: 离线 Ollama 有用吗？
7B 模型常见短板：简体混入、本名泄漏、约束遗忘。阶段 1 标题生成建议用 Agent 在线调 Trae 模型（Qwen3.8-Max / GLM-5.3），质量远超本地 7B。Ollama 离线兜底可后续加。

### Q: 中文字体缺字形？
默认 `msyhbd.ttc`（微软雅黑粗体），候选列表：msyhbd → msyh → simhei → simsun，都找不到回退 DejaVuSans（全英文）。

### Q: ffmpeg 路径？
三重查找：PATH `which ffmpeg` → `<依赖根>\tools\ffmpeg\bin` → WinGet 路径。

---

## 修改记录

| 日期 | 版本 | 改动 |
|------|------|------|
| 2026-11-14 | v1.1 | 对齐 skill 当前实现：新增竖版元素完整性 P0、`covers_manifest` 字段收紧（group/slot/file/sha256/bytes + `variant_of`）、B/C 缺竖版改抽帧兜底（`cover.source=frame`）、版本判定 job 优先/prompts 兜底、`draft_io.write_draft_content` 落盘顺序、导出双闸门；本机路径改占位符 |
| 2026-10-27 | v1.0 | 按最新架构重写：skill 作为三阶段独立模块、标题规范换成 v3（版1 爽文①/版2 爽文②/版3 传奇版狠反问）、Pillow 新增横版 2848×1600 尺寸族、write-draft 改为原生 composition 正确做法、pipeline.py / batch_runner.py 已接入 skill |
| 2026-10-22 | Phase 2 最终版 | 旧版（仅为设计蓝图，脚本本体从未落地） |
