---
name: drama-cover-builder
description: 中文短剧多赛道封面全链路——按简介判定家庭伦理、赶海、狩猎赶山、末世囤货、高武系统御兽或隐藏身份赛道，用差异化钩子生成24条标题、七维评分和逐标题独立风格图片提示词，再生成去同质化横竖封面。用于短剧封面、做封面、生成短剧标题；不用于通用海报或剧本。默认停在标题门禁。
---

# Drama Cover Builder（短剧封面流水线）

阶段模块：Stage 0 建任务目录与 `job.json` → Stage 1 标题生成（核心）→ 用户门禁 → Stage 2 AI 封面生成（核心）→ Stage 2b AI 直出金字 + 本地收口。每阶段可独立调用：既能直接走 CLI，也能 import Python API；阶段之间只通过目录与 `job.json` 交接。剪映草稿封面写入已内置到本 skill（`scripts/drama_cover.py write-draft`：`draft_cover.jpg` + 原生 `composition`），不再依赖 `lib/jy_cover.py`。

## 文件结构与读取路由

| 文件 | 内容 | 何时必读 |
| --- | --- | --- |
| `references/handoff-contract.md` | 任务目录、`job.json` 字段、状态机、标题与封面映射、参考图选择规则 | 建目录、读写 `job.json`、跨宿主交接时**必读** |
| `references/track-spec.md` | 六赛道判定、72 钩子的 `opening/escalation/closing` 角色、四类因果组合、覆盖规则与各赛道递进链 | 生成或修改任何标题前**先读**；Stage 2 赛道视觉纠错时复读 |
| `references/title-spec.md` | 标题生成唯一执行标准（分层有效爆点、伪爆点识别、前 15 字语义去重、T/N 结构、七维呈现与门禁） | 赛道判定后、生成或修改任何标题时**必读** |
| `references/cover-spec.md` | 出图硬约束（无文字/无武器/无儿童/无血腥）、三版构图、尺寸、质检门禁 | 进入 Stage 2 时**必读** |
| `references/runbook-cover-8p.md` | 多账号组封面的 12 步执行手册、即梦精修、裁切与交付检查 | Stage 2 执行与成品复核时**必读** |
| `references/prompt-spec.md` | 逐标题视觉拆解卡与六段提示词，落实视角、景别、机位、几何、焦距、配色、光线和材质 | 生成 Stage 2 提示词时**必读** |
| `references/visual-style-spec.md` | 12 轴视觉风格卡、六赛道风格路线、跨封面差异阈值、同标题 A/B 与缩略图盲检 | 每组写提示词前**必读**；成图去同质化验收时复读 |
| `references/channels.md` | 出图渠道矩阵（doubao-jimeng / volcano-ark / trae-host）、统一后处理、adapter 接口 | Stage 2 选渠道或接新渠道时必读 |
| `references/scorecard.md` | 七维评分、硬门槛、矩阵推荐标注、落选稿去向 | 候选池出稿后、交付门禁前读取 |
| `references/failure-cases.md` | 失败分类、选择／淘汰、封面错配、真实投放反馈、弱钩子降级与规范升级 | 每部剧收尾时写入；季度复盘时通读 |
| `references/platform-rules.md` | 审核红线、平台标题规格、烧字字数档位、压缩规则 | 进入 Stage 2 前、涉及平台标题或烧字时必读 |
| `references/cover-text-spec.md` | 封面短标题六赛道公式、AI 榜书金字双参考直出路线、排版安全区、CTR 情绪道具动作、压字质检门禁 | 烧字 / 复核封面文案时必读 |
| `assets/style_ref/title_gold_sample.png` | 繁体榜书金字样张，AI 直出标题的双参考② | 烧字环节必挂，缺档不出成品 |
| `scripts/badge_overlay.py` | Stage 2b 收口：LANCZOS 归一化 + 左上频道角标叠加（`BADGE_ZH/BADGE_EN`） | 成品收口时调用 |
| `references/ab-testing.md` | 真实表现回收口径与发布侧单变量 A/B 设计 | 有真实曝光／点击／转化或用户要求对照实验时**必读**；普通比稿不读 |
| `references/archive/v3-spec.md` | v3 历史规范，仅追溯用 | 不主动读取 |

赛道判定与赛道钩子只在 `track-spec.md` 维护，标题格式与候选结构只在 `title-spec.md` 维护。本文件与两份 spec 冲突时，**以对应 spec 为准**；这里只保留不可破纪律摘要。

## 一、能力边界与任务路由

### 1.1 适用范围

- 短剧封面标题生成、改写、评分与 3×4 方案矩阵；
- 按选定标题生成横版 2848×1600 / 竖版 1080×1920 封面图；
- 从短剧视频抽帧作为底图或身份锚点。

### 1.2 不适用范围

不直接交付：完整剧本、分镜、剧情扩写、非短剧的通用海报、电商/品牌视觉、日历与选题规划、图片精修与调色、视频剪辑成片。

越界时用一句话说明：`本 Skill 只做短剧封面标题与封面图，<用户所求成品> 更适合由对应能力完成。` 随后给不超过两个转化选项：把主题转为 T+N 封面标题候选池；或先完成封面、把其余模块交给对应能力。不强行附带标题或图片。

### 1.3 判定与路由表

每次调用先判定，再行动。不得看到"封面"就直接跑全链路。

| 输入状态 | 必须采取的动作 | 禁止行为 |
| --- | --- | --- |
| 剧名 + 简介 + 剧集目录，且要求落盘 | 先走 Stage 0 建任务目录（Trae 侧 `job_manifest.create_job()`），再进 Stage 1 | 跳过目录与 `job.json` 直接开写 |
| 只有简介 | 先出赛道判定卡与素材卡片 → 按主赛道钩子生成 T+N 24 条候选 → 停在门禁 | 未判赛道就写标题；自动进入 Stage 2/3 |
| 简介 + 底图 | 同上；底图仅登记为身份锚点 | 直接把文字压在底图上交付 |
| 只有视频 | 只抽帧，给 3 个候选帧 | 顺手生成标题或写草稿 |
| 只有标题、无简介 | 追问「主角身份 / 关键道具或异能 / 最大冲突」三项 | 凭空补剧情、猜设定 |
| 已完成分组选择（每组 3 条） | 按组进入 Stage 2，各组使用本组标题并按版位锁构图 | 重新发散、替换用户已选标题 |
| 用户自带每组 3 条自定义标题 | 按组直接进 Stage 2，不改写、不评分（除非用户要求） | 擅自改写用户的标题 |
| 只要 1 张竖版投流图 | 只做竖版 1080×1920 | 顺带产出 3 张横版 |
| 只要写入草稿 | 用 `scripts/drama_cover.py write-draft`（本 skill 内置，写 `draft_cover.jpg` + 原生 composition） | 只写 jpg 不写 composition（剪映会拿首帧覆盖） |
| 非短剧 / 海报 / 剧本 / 日历 | 说明边界并给转化选项 | 硬套 3×4 结构 |

### 1.4 追问规则

- 优先执行而非追问：能从简介、附件、上下文推断的，直接补足并用一句话注明假设。
- 只有以下情况追问：三项核心信息（身份 / 道具或异能 / 冲突）同时缺失；平台或尺寸要求不明且会显著改变产物；用户要求"改标题"但没给原稿。
- 单轮只问一个阻断性问题，最多三个；不为账号定位、语气、受众等次要信息中断任务。

## 二、Stage 0：任务目录与 job.json

读取 `references/handoff-contract.md`。这一步只做三件事：建目录、落简介、定参考图。

Stage 0 的建目录入口已从脚本迁到 **Trae 侧库函数** `lib/job_manifest.py::create_job()`（没有 CLI 子命令；`scripts/drama_cover.py` 已移除 `prepare`）：

```powershell
python -c "import sys; sys.path.insert(0,'lib'); import job_manifest as jm; jm.create_job(series_dir=r'<剧集根>\<剧名>')"
```

- 返回 `{job_dir, job_path, job, reference, synopsis, video}`；`job.json` 已存在时抛 `FileExistsError`，需要 `force=True` 重建（对应历史 `history` 事件仍记 `prepare`）。
- `out_dir` 可覆盖 `cover_job` 的位置；`host` 默认 `trae`。

| 规则 | 说明 |
| --- | --- |
| 默认目录 | `<剧集目录>/cover_job`；`out_dir` 可覆盖 |
| 目录一次建全 | `01_input` / `02_titles` / `03_prompts` / `04_covers` / `05_video` / `06_publish` / `06_publish/receipts`（receipts 为占位目录，Stage 3 才写内容，缺失不阻断前序阶段） |
| 自动找输入 | 简介按 `简介.txt → synopsis.txt → 详细简介.txt`；参考图按契约 §5；mp4 唯一时才记 `video.path`，多个则只记数量与命名规律 |
| 简介只认原文 | 写入 `01_input/synopsis.txt`，Stage 1 只从这里读，不沿用聊天里的改写版 |
| 参考图只复制 | 复制为 `01_input/reference.*`，并记 `reference_original` 与 `reference_sha256`，原图不动；找不到也继续建目录 |
| 默认映射 | `cover_1<-T1`、`cover_2<-T2`、`cover_3<-T3`，`titles.gate=pending`；门禁后按用户点选改写 |
| 不覆盖 | `job.json` 已存在时抛 `FileExistsError`，只有 `force=True` 才重建 |

宿主无本地执行能力（如豆包客户端纯对话）时，**不依赖任何脚本**，按下面的顺序直接执行——本 skill 的 Stage 0/1/2 全部知识都在 `SKILL.md` + `references/` 内，豆包导入后即可完成；本地执行段（草稿封面写入 `write-draft`、视频登记、发布、清理）回 Trae：

**Stage 0（建任务）**

1. 向用户收集：剧集目录绝对路径、简介全文（或其中一份简介文件的内容）、参考图（可后补）。
2. 读 `references/handoff-contract.md` §1—§3，输出三样东西让用户落盘：
   - 目录清单（`cover_job/` 六个子目录）；
   - `job.json` **全文**（字段一个不能少；无执行环境下 `reference_sha256` / `prompt_sha256` / `image_sha256` 等 hash 字段写 `null`，回到 Trae 时用 `validate` 补算）；
   - `01_input/synopsis.txt` 全文（即简介原文）。

**Stage 1（标题候选池 + 分组门禁）**

3. 用户回复“已建目录”后，先读 `references/track-spec.md` 并输出**赛道判定卡**（主赛道／辅助赛道／置信度／简介原句证据／核心反转动力／禁用错位），再读 `references/title-spec.md`，主钩子只从主赛道 8 个 `opening` 中选，生成 T 策划层 `T1—T12` + N 投放层 `N1—N12` 共 24 条（`titles.count=24`）；正常全池至少覆盖 8 种主钩子、同一 ID 最多 3 次。T 层副钩子只用四种因果组合，按版本控制有效爆点并剔除伪爆点，全池做前 15 字语义去重；`escalation/closing` 不硬做强开场，素材不足则减条不编造。`titles.json` 顶层写 `track_decision`，每条写 `track` 与赛道 `hook`；同批不得按六赛道平分。N 层已合并原 B 账号差异层，**不再另出 B1—B12，也不会出现 36 条**。把 `02_titles/prompt.txt`、`titles.json`、`titles.md` 三个文件**全文**输出给用户保存。**不需要输出 job.json**——`stage=titles_done` 由 Trae 侧 `record-titles` 登记。
   硬约束（候选容器唯一）：`titles.json` 的候选只能放进**同一个数组**——`{"items":[...]}`（现行）或 `{"titles":[...]}`（旧版）/裸数组。按 `T1—T12` → `N1—N12` 顺序排，**全部在 `items` 这一个数组里**；顶层只保留 `spec_version` 等元信息，**禁止另起第二个候选数组**（如 `placement`、`extra_titles`）各装一组——契约不承认，Trae 侧只会告警后按兼容兜底处理。
   条目字段硬约束：`id`（编号）与 `text`（标题全文）是必填的**规范字段名**；`title_id` / `title` 仅是旧数据兼容名，禁止新写。`track`/`hook`/`hook_role`/`beat_count`/`combo_type`/`opening_pattern`/`opening_15`/`source`/`scores` 在 title-spec-v4.7 新写必填；有副钩子时再写 `secondary_hook_role`/`combo_note`，无副钩子 `combo_type=null`。其余字段（`chars`/`plan`/`version`/`face_slap`/`total`/`rec`/`std`/`slot`）可选、仅审计；旧数据缺 v4.7 审计字段不阻断读取。**完整字段表以 `references/handoff-contract.md` §4「候选条目字段表」为准**；上面的人读表格（编号/方案×版本/标题全文/字数…）只是展示形式，不要据此改 JSON 键名。
4. 停在门禁：用户用**分组选择表达式**回复（`title-spec.md` §9.6，如 `t1 t2 n1，t5 t9 n12` = 2 组）后，只输出 `02_titles/selection.json`（单组 `{"picks":["T9","T10","T7"],"selected_by":"user"}`；多组 `{"groups":[{"group":"A","picks":["T1","T2","N1"]},{"group":"B","picks":["T5","T9","N12"]}],"selected_by":"user"}`）让用户保存。**不再手写 job.json**——`titles.selected`（第一组）、`cover_map` 回填、`stage=titles_selected` 由 Trae 侧 `ingest`/`select` 生成；多组的 `titles.selected_groups` 待代码接入（契约 §4.1）。每组竖版标题默认取该组 3 条中**总分最高**的一条，同分取靠前的一条；若 `vertical_cover.title_id` 已被人工显式写入则优先保留。硬约束：`titles.gate` 只允许 `pending` / `done` 两值，`titles.selected` 必须是 3 个对象 `{slot,title_id,title}`——禁止自造枚举（如 `gate="selected"`）或字符串数组；已有违规形态由 Trae 侧 `validate --fix` 修复。

**Stage 2（即梦出图）**

5. 读 `references/visual-style-spec.md`、`cover-spec.md` 与 `prompt-spec.md`，按门禁结果为**每组各 4 张图**逐标题反推提示词。每条先写独立 `visual_thesis`、`title_elements` 和 12 轴 `style_card`；整组 4 张先过差异矩阵，再写六段全文。封面位只锁叙事功能，真实视角／景别／机位／几何／焦距／配色／光线／材质由风格卡决定。任意两张至少 4 轴不同且至少 2 个高影响轴不同；禁止共用段落或只换滤镜。同标题竖版／跨组 A/B 必须换视觉路线，不是只加光效或物件。提示词写入 `03_prompts/prompts.json` 与 `prompts.md` 全文输出给用户保存（`channel` 按 `references/channels.md` 填写，`group` 按 A/B/C… 标记）。**不需要输出 job.json**——`prompts` 登记由 Trae 侧 `ingest` 从 prompts.json 重建。
5.5. **Stage 1.6 送审**：`prompts.json` 落盘后先交独立 skill `cover-prompt-review` 复核，按 `review-contract` 落 `03_prompts/review.json` + `review.md`；`gate=pass` 才进入第 6 步出图，`blocked` 按 `must_fix` 回改后重审（单剧上限 3 轮），不得自审自放。
6. 调用即梦：每张上传 `01_input` 里的参考图作身份锚点 + 该标题自己的提示词，逐张生成；按 cover-spec §一 硬约束逐条自检（标题赛道匹配／无文字武器儿童血腥／动物完整／竖版元素完整），再把同组缩略图打乱盲检风格；标题错配或同质化都重做对应槽位。
7. **每组 4 张图**按组存入 `04_covers/`：A 组在根目录，B 组在 `b_group/`，更多组按契约账号目录扩展。**文件名可任意**（`cover_01_hit` / `封面图1` / `T2 封面` / `竖版` 都行，png/jpg/jpeg/webp）——Trae 侧 `ingest` 会按组、竖版宽高比与编号自动识别并改名到契约名。**不需要输出 job.json**——`cover_map` 登记与 hash 由 `ingest` 重建。**版本判定 job 优先、prompts 兜底**：先读 `job.json` 的 `titles.selected_groups` / `prompts.items` / `workflow.preset_profile`，job 没有或不完整才回落 `03_prompts/prompts.json` 的标题组；job 声明了 B 就一定会出第二版本，`b_group/` 有图但 job/prompts 都没有第二组时才是单版本。**某组缺 `presets_<组>` 只把该组标 blocked（写进 `video.outputs.<组>`），A 照常生成导出**，不静默降级、也不伪装成功。
7.5. 若用户在发起任务时指定了**裁剪秒数 / 派生平台 / 只剪辑不导出**，再输出 `dispatch.json` 全文让用户存入 `cover_job/`（无需指定则不输出，缺省=不裁剪、不派生、先剪辑再导出）：

```json
{"version": 1, "mode": "full", "cut_s": 15, "derive": ["youtube", "tiktok"], "priority": 0}
```

`mode` 只有 `full`（剪辑+导出）/ `edit_only`（只剪辑停在草稿）；`cut_s` 正数秒、`0`=不裁；`derive` 支持 `ig`/`facebook`/`all`、`[]`=不派生。该文件由 Trae 侧 `ingest` 归并进 `job.json.workflow`，豆包**不写 job.json**；用户事后手改 `job.json.workflow` 并把 `intent_revision` +1 即为最终意图（见契约 §7）。

**回 Trae（本地执行段）**

8. 用户回到 Trae 说“封面已就位”，Trae 依次：`validate --fix`（补算全部 hash 并校验）→ `ingest`（登记+规范化+改名+推进 stage）→ `record-video`（登记 pipeline 导出目录）→ 草稿封面（`scripts/drama_cover.py write-draft`）/ 发布 / 清理；或一条 `python lib/cover_watch.py --root "<剧集根>"` 全自动跑完（含串流导出 mp4 与 Toast 通知）。豆包侧至此交付完毕。

唯一规则：**不在对话里手写 job.json**（它是 Trae 侧 CLI 的收口产物），也绝不编造 hash；只交内容产物，文件内容必须完整可复制，不给“略”。

## 三、输入建模：赛道判定与素材卡片

Stage 1 开始后，先按 `track-spec.md` 输出**赛道判定卡**，再把简介要素抽成素材卡片，两者都呈现给用户核对。赛道判定决定后续钩子库；素材卡片是防编造闸门。只有简介原句证据，不能凭剧名或单个热词定赛道。

| 栏位 | 内容 | 简介出处 |
| --- | --- | --- |
| 主赛道／辅助赛道 | | 赛道判定卡 + 引用简介原句 |
| 主角身份／家庭关系 | | 引用简介原句 |
| 关键道具/异能/机制 | | 引用简介原句；没有则不补 |
| 核心冲突 | | 引用简介原句 |
| 地位／关系／资源／实力变化 | | 引用简介原句；按主赛道选择，没有则不补 |
| 禁区（简介未写） | 背叛方式、反派下场、亲人死因等 | — |

缺失分级：

- 可从简介推断 → 直接补并注明「推断」；
- 关键道具/异能 与 核心冲突 同时缺失 → 追问（见 §1.4）；
- 用户补充新素材后，更新卡片再继续，不沿用手写前的旧要素。

## 四、Stage 1：标题生成

先读 `references/track-spec.md`，再读 `references/title-spec.md`。四条不可破纪律：

1. **赛道与角色门禁**：先输出主赛道、辅助赛道、置信度和简介证据，未完成 `track_decision` 不得写标题；主钩子只从本赛道 8 个 `opening` 中选，`escalation/closing` 不得硬做强开场。全池至少覆盖 8 种（素材不足则报缺口），不把六赛道混成一锅。
2. **素材边界**：简介没写的事件一律不存在；只允许在 title-spec §2.1 的五个通用维度上按主赛道放大，不用赛道技法创造事实。
3. **形式与有效密度**：T 层每条 60—80 字（版3 反问允许 55—70），N 层 32—40 字；按 title-spec §4.1 分版本控制爆点，不再统一堆 5—6 个，伪爆点不计。全部全繁体、第三人称、无主角本名。
4. **产出结构与审计**：固定两层候选池——T 策划层 3 方案 × 4 版本 = 12 条，N 投放层四标准 × 3 = 12 条（`N1—N12`），`titles.count` 固定 24（只出 T 层时 12）。每条落盘 `track/hook/hook_role/beat_count/combo_type/opening_pattern/opening_15`，有副钩子再写 `secondary_hook_role/combo_note`；不另出 B 层。

生成流程按 spec §8 执行：素材圈定 → 赛道判定 → 白名单对照 → 选 `opening` 主钩子 → 四类因果组合（可选）→ 分配开场模式 → T/N 分层密度写作 → 事实与伪爆点质检 → 前 15 字语义去重 → 评分 → 分组交付门禁。

## 五、Stage 1 输出契约与用户门禁

### 5.1 交付格式（固定）

候选层**平铺编号**（T 策划层 `T1—T12`；N 投放层 `N1—N12` 紧接其后。编号不限前缀、同批唯一即可），呈现格式以 `title-spec.md` §10 为准（全候选层统一格式），每条必须包含：

| 编号 | 组 | 赛道钩子 | 标题全文 | 字数 | 七维（7 项斜杠分隔） | 合计 | 均值 | 推荐 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |

- **每条必须当场上屏七维分项 + 合计 + 均值 + 推荐**；只给推荐不给分数、只给总分不给分项＝不合格（`title-spec.md` §10 硬约束）；
- 每套 12 条必须完整可复制，不得只给摘要、骨架或占位；
- 「赛道钩子」列写 FAM／SEA／HUNT／END／CULT／ID 主钩子；版4可追加机制族（如 `FAM-H4+M7`）；
- 「简介出处」写清该条最亮素材来自简介哪一句；
- 「推荐」按 `scorecard.md` §3 标注，只推荐不排序、不删条；
- 用户要「再来几条」时，替换最弱条目，不追加第 13 条。

### 5.2 失败处理

简介撑不满当前候选层 12 条差异化时，明确说明「只能先交付 N 条，缺的是 <素材类型>」，并给出可补齐的方向。不硬凑、不静默降级、不用编造填空。

### 5.3 用户门禁（强制）

标题交付后**停下**，让用户用 `title-spec.md` §9.6 的**分组选择表达式**选题：

```text
t1 t2 n1，t5 t9 n12
```

- 一段 = 一个发布账号组；每段 3 个编号，顺序依次对应封面1（爆点）/ 封面2（冷暖）/ 封面3（守护／对峙／真相关系）；上例 = A/B 两组；
- 组内用空格或英文逗号分隔，组间用中文逗号 `，` 或分号 `；`；`T*` / `N*` 可混选，编号大小写不敏感；
- **不按版本或候选层锁位**：任意编号可选入任意封面位；封面位只定叙事功能，真实构图由逐标题风格卡决定；
- 跨组允许重复；两组选中相同 3 条时，退化为同标题视觉 A/B 测试；组内不可重复；
- 候选条数超过选择题上限，因此**不用 AskUserQuestion**，改为编号点选；
- 每组未选满 3 条、编号不存在或组内重复时不得进入 Stage 2；Agent 不代选、不预设默认项；
- **候选层不决定发布账号组**：T/N 只增加候选，不代表自动生成第二个账号组；发布组数只由门禁段数决定；
- 多组结果写 `titles.selected_groups`（首组同步 `titles.selected`）；`cover_map` / 竖版仍只承载第一组（见 `handoff-contract.md` §4.1）；
- 用户也可绕过候选池自带标题，此时按组确认三条标题与封面位顺序再合成。

落盘方式：

```powershell
python lib/job_manifest.py select --job "<cover_job>" --picks "T6,T11,T1"   # 单组，依次为封面1/2/3
python lib/job_manifest.py select --job "<cover_job>" --groups "t1 t2 n1，t5 t9 n12"  # 多组，逗号分段
```

单组选定结果写入 `job.json`（`titles.selected` + `selected_by="user"` + `cover_map` 回填），并在 `titles.json` 原位标注（选中条加 `selected/slot`，顶层记 `gate`）。多组选择写入 `titles.selected_groups`（首组同步 `titles.selected`），`titles.json` 同步写 `group_names`；`ingest` 也会从 `selection.json` 的 `groups` 读入。冻结含义：此后改选必须显式操作且 `revision` 递增，Stage 2 发现 revision 不一致要把旧封面标 `stale` 重出。

**Stage 2 直调兜底**：若用户未完成门禁而 Stage 2 被直接调用，`resolve` 自动选 3 条：默认**推荐模式**（`titles.json` 的 `summary.recommended` 推荐池按总分取前 3，不足 3 条从全量补足，推荐池缺失退化为全量评分），`--mode score` 切**评分模式**（当前候选池按总分取前 3）；总分相同时推荐条目优先，再平按 内容兑现→信息缺口→情绪峰值。写回 `selected_by="auto"` + `auto_mode` 并追加 history——这是可审计的兜底而非静默代选，用户事后改选则旧封面标 `stale`。`resolve --no-auto` 可关掉该行为。自动兜底只生成单组，不从候选池条数、提示词或封面数量推导账号组。

**默认不得主动走 auto 兜底**：标题门禁必须由用户手选，`recommended` 只是评分参考池；只有用户明确要求跳过门禁时才调用 `resolve`，并在交付说明里注明「已按 auto 兜底选稿，可随时改选」。

## 六、Stage 2：AI 封面生成

> **Stage 1.6 独立审核门禁**：`prompts.json` 落盘后、进入 Stage 2 之前，先由独立 skill `cover-prompt-review` 做第二方复核（爆点/夸张度、跨槽位差异化矩阵、事实与红线、可生成性），审核结论落 `03_prompts/review.json` + `review.md`；`gate=pass` 才允许出图，`blocked` 退回创作侧回改。创作侧不兼任审核方，单部剧回改上限 3 轮，仍不达标升级人工裁决。

读取 `references/visual-style-spec.md`（风格卡与去同质化）、`cover-spec.md`（硬约束与叙事功能）、`prompt-spec.md`（逐标题六段结构）与 `references/channels.md`（渠道矩阵），按选定标题生成提示词并交渠道出图。封面是**重新生成的图**，不是底图压字；底图只作身份锚点（人物、合适的发型服装、年代／世界质感），每条标题的动作、关系、构图、光影、物件与环境全部独立重做。

### 6.1 输出契约

以下四槽对**每个发布账号组分别生成**。每组使用本组选中的 3 条标题，第二组不得复用第一组标题；跨组同标题按 `cover-spec.md` §二.5 改换视觉路线做 A/B，不沿用构图或只做光效加码。

**逐标题独立风格与提示词（P0）**：`prompts.json` 每条必须带 `title_id/title/track/hook/source/visual_thesis/title_elements/cover_short/style_card/style_signature/differentiation_note/composition/size/prompt`。`cover_short` 是本槽 Stage 2b 烧字用的短标题（按行拆分的字符串数组，规则见 `cover-text-spec.md`），在 Stage 1.5 随提示词一并定稿，竖版默认不烧字记 `[]`。至少 2 个可视线索只属于当前标题；`style_card` 写全视觉路线、视角、景别、机位、几何、焦距、三色、光源、材质、调度与理由。整组任意两张至少 4 轴不同，其中至少 2 个是视角／景别／机位／几何；`style_signature` 全批唯一。只换滤镜、姿势、背景或物件数量判同质化。竖版即使同标题也必须更换真实镜头路线并保留元素完整。

| 产物 | 尺寸 | 构图来源 |
| --- | --- | --- |
| 封面1 横版 | 2848×1600 | 爆点定格；真实镜头由本标题风格卡决定 |
| 封面2 横版 | 2848×1600 | 双重信息对照；不强制冷暖和左右分屏 |
| 封面3 横版 | 2848×1600 | 守护／对峙／真相关系；不强制挡身 |
| 竖版 | 1080×1920 | 情绪主视觉；不强制胸像、正面或逆光 |

- 模型原始输出必须用 `PIL Image.LANCZOS` 缩放到精确像素，不接受近似尺寸；
- 每张交付时附质检结论：标题／赛道匹配、无文字、无武器、无儿童、无血腥；动物如出现须完整，竖版须兑现自己的标题元素，任一项 Fail 即重做该张；
- 三张横版与竖版须通过风格矩阵和缩略图盲检：不能都是正面居中、同景别焦距、蓝金／黑金或逆光；只换姿势／滤镜／背景／物件数量即 Fail；
- 交付时给文件绝对路径，不只给图片说明；
- 出图前先过 §七 的三步审核扫描；需烧字时按 `platform-rules.md` C 层档位检查行数与安全区。

### 6.2 Stage 2b：AI 直出金字 + 本地收口

简标题一律由 AI 图生图双参考直出榜书金字（规则见 `cover-text-spec.md` §4.1）：第一张为本剧定稿裸图，第二张为归档繁体榜书样张；本地 PIL 只做 `Image.LANCZOS` 归一化到契约尺寸与频道角标叠加，**不渲染标题字形，也不再保留本地 Pillow 叠标题路线**（`compose-pillow` 仅作历史命令保留，不作为交付路线）。

**通道成本口径**：底图/生图统一走豆包自有 Seedream 图像工具（`image_edit` 为主、`image_gen` 无参考时），模型在 Seedream 5.0 Pro / 5.5 之间择优；生成的图统一过一次即梦 pro 基础智能超清 2K（不使用被 VIP 拦截的命名 paz 超清模型）。标题金字 i2i 仍走豆包自有 Seedream `image_edit` 双参考直出，**不在即梦 CLI 跑标题烧字**。

**收口脚本（随 skill 交付）**：`scripts/badge_overlay.py` 一次完成契约尺寸 LANCZOS 归一化与左上角标叠加，幂等、可覆盖文案与字体：

```powershell
python scripts/badge_overlay.py --input <原图> --output <输出.png> --orientation horizontal   # 2848×1600
python scripts/badge_overlay.py --input <原图> --output <输出.png> --orientation vertical     # 1080×1920
```

- 双参考样张 `assets/style_ref/title_gold_sample.png` 已随 skill 交付，烧字必须挂它作参考②；缺档时不出成品，不单参考硬出。
- `--no-normalize` 只叠标不缩放；`--width/--height` 覆盖目标尺寸；`--zh/--en` 改角标文案；`--font-black/--font-bold` 指定 Noto Sans CJK TC Black/Bold（缺字体脚本直接报错，不静默降级）。
- 只归一化不叠标时直接调 PIL `Image.LANCZOS`；只叠标不缩放时给 `--no-normalize`。默认交付一律「归一化 + 角标」一次完成。

### 6.3 多版本（A/B/C…）交付约定

组名 `A/B/C…`（`03_prompts/prompts.json` 的 `items[].group`）与预设版本 `a/b/c…` 按序一一对应。**版本判定 job 优先、prompts 兜底**：先读 `job.json` 的 `titles.selected_groups[].group` / `prompts.items[].group` / `workflow.preset_profile`，job 没有或不完整才回落 `prompts.json`；判定来源写进计划与日志。默认版 A 用 `04_covers` 根目录 4 张 + `presets_a`；扩展版 B/C 用 `04_covers/<组>_group/` 4 张 + `presets_<组>`。**某组缺 `presets_<组>` 只把该组标 blocked（写进 `video.outputs.<组>`），不阻断 A 的生成/导出**，计划与日志必须显示该组缺失；各版本导出流程与产物文件集合完全一致，只多一个草稿后缀。

| 项 | 规则 |
| --- | --- |
| 基础版 | 草稿与成品**不加后缀**（不写 `_a`），台账版本名记 `a` |
| 扩展版 | **一版一后缀**：`<基础草稿>_<版本>`，版本名 `[a-z][a-z0-9]{0,7}`（`b`/`c`/`b2`），成品同名 |
| 同版本重跑 | 旧成品改名保留 `.v<n>` 三件套（mp4 / `-封面.jpg` / `.progress.json`），任一失败整组回滚硬失败 |
| 台账 | 每个版本落 `job.json.video.outputs.<版本>`，独立判断「导过就不再导」 |
| **版本封面** | **一版一封面**：A 版用 `04_covers/cover_04_vertical.*`，B/C 版用 `04_covers/<组>/cover_04_vertical_<组>.*`；克隆/重建必须把该组竖版图写入草稿 `cover` + `draft_cover.jpg`，**禁止沿用源草稿封面**（`draft_cover.jpg` 是目录级文件，直接复制会与 A 版同图）。竖版本身还须满足 `cover-spec.md` §一第 8 条：人物/动物/关键道具/场景元素齐全完整，不得因竖幅裁切缺失元素或只露局部，缺元素整张作废、不能用裁切版充数 |

换预设补出某个版本（复制已剪草稿，不动时间线）：

```powershell
python pipeline/rebase_presets.py "<基础草稿名>" --profile b --job-dir "<cover_job>"
```

`--job-dir` 不传时从草稿视频路径反推 `cover_job`；解析规则与 `ingest` 共用（`job_manifest.resolve_profile_cover`），B/C 组缺竖版图绝不沿用 A 版封面：先用本片视频抽帧兜底（台账记 `cover.source=frame`），无法抽帧则硬失败并报出缺的组与张数。

完整命名、反查与清理规则见 `references/handoff-contract.md` §2.1 与 §6。

## 七、平台审核与投放适配

读取 `references/platform-rules.md`。规则分三层，不可混用：

- **A 层通用红线**（绝对化用语、收益承诺、低俗擦边、血腥、未成年人、封建迷信、群体对立、真实人物）：所有标题与文案必须过，与 `title-spec.md` 的事实边界并列，冲突时事实边界优先。
- **B 层平台规格**（平台填写标题上限、封面烧字建议、安全区）：只能作为建议值，标注「待核实」；涉及硬限制时先核对平台官方文档，核实后写日期。
- **C 层项目字数档位**（竖版每行 4—7 字 ≤2 行、横版每行 5—9 字 ≤2 行、投放标题 10—18 字）：可直接执行，超限先删修饰再断行，不缩字号硬塞。

三条执行约束：

1. T 策划层 60—80 字完整标题只用于策划与矩阵比稿，**不直接作为平台标题或封面烧字**；N 投放层 32—40 字也仍须核对平台实际上限；
2. 平台需要 10—18 字等更短标题时，从已选标题压缩，不新增简介外信息；这种发布侧压缩稿不写入候选池、不替代 N 层 12 条，也不算新增候选；
3. 审核不过时只改表达不改事实，被改掉的表达记入 `failure-cases.md`，标注「审核规避」。

Stage 2 出图前执行三步扫描：字面（A 层）→ 语义（承诺/迷信/对立/借势）→ 画面（cover-spec 四项）。Stage 2b 烧字时按 C 层档位检查行数与安全区。

## 八、复盘与规范升级

每部剧收尾（Stage 2 完成或用户中途放弃）后，按 `references/failure-cases.md` §5—§6 记录：选中／明确淘汰／仅未选、用户否定原话与 F 类原因、封面标题错配、实际 CTR／留存／转化，以及钩子角色复核。没有真实数据写「未记录」，不拿七维分冒充投放效果。

有真实曝光／点击／转化或用户要求对照实验时，再读 `references/ab-testing.md` 核对单变量、统计窗口、分母和样本门槛；样本不足写「不显著」，封面错配不归因给钩子。季度或满 5 部剧时通读台账，按 `failure-cases.md` §4 与 §6.4 判断是否修订规范或把弱 `opening` 降为副钩子；单次否稿不直接改角色。

## 九、命令与 Python API

| 命令 | 作用 |
| --- | --- |
| `record-titles` | 登记 Stage 1 的标题候选（12 或其整数倍，如 24）与提示词快照 |
| `select` | 人工门禁：写 `titles.selected` 并回填 `cover_map` |
| `resolve` | Stage 2 取上下文：标题+参考图+提示词，门禁未过自动选分（`--dry-run`/`--no-auto`） |
| `record-video` | 登记 pipeline 导出目录（自动探测 stream manifest，只记录不复制 mp4；手工指定优先；挂 `cleanup.external`） |
| `set-cut` | 设置/清除导出裁剪秒数 `video.cut_s`（`--cut 7200` 裁剪；`--cut 0` 清除；默认 null 不裁剪，watcher 非 null 时传 `--cut`） |
| `derive` | 从 04_covers 派生平台尺寸到 derived/（youtube/tiktok/instagram-reels/facebook-reels，不写 job.json） |
| `ingest` | Stage 2 收口：从落盘产物（prompts.json+4 图+selection.json）重建 job.json，宽容规范化（selected/stage/文件名）、补 hash、推进 stage，幂等 |
| `title` | 打印标题规范路径（Agent 读规范后在线生成，Ollama 兜底） |
| `art-from-video` | ffmpeg select+thumbnail 抽最佳帧 |
| `compose-pillow` | Pillow 合成，4 样式 × 2 尺寸族，标题可选（已废弃，不作交付路线） |
| `write-draft` | 写剪映草稿封面：`draft_cover.jpg` + 剪映原生 `composition`（只写 jpg 会被首帧覆盖） |
| `full` | 一键链路：底图/抽帧 → 竖版合成 →（可选）`write-draft` |

Stage 0 的建目录**不在脚本里**：入口是 Trae 侧 `lib/job_manifest.py::create_job()`（Python API，无 CLI 子命令；历史事件仍记 `prepare`）。

串流残留清理（发布流程未自动化，默认信任"已发布"）：`python pipeline/stream_manifest.py clean --job "<草稿名>" --dry-run` 先核对，去掉 `--dry-run` 才真删；默认删 `__jycache__`/`_work_*`/成品目录、**不删 C 盘草稿**（连草稿加 `--include-drafts`），严格模式加 `--require-receipts`，**只想清中间产物、保留成品与草稿**用 `--intermediates-only`。多版本时：`--job` **默认清整部剧所有版本**（基础版 + 各 `_<版本>` 克隆版）；只清一个版本必须显式 `--profile <版本>`，此时 `__jycache__` / `_work_*` / C 盘草稿等共享产物保留并提示「仍有 N 个版本引用」；`--intermediates-only` 只允许整剧、不能与 `--profile` 同用；体积与清单按 realpath 去重（`_stream_manifests` 每版本一份，记 `shared_with`）。

手工发布回执（不手写 job.json）：`python lib/job_manifest.py publish-record --job "<cover_job>" --platform youtube --video-id "<id>" --url "<url>"`，自动写 `06_publish/<platform>.json` + `receipts/<platform>-<时间戳>.json` 并补齐 `job.json.publish`；同平台同 `video_id` 重复登记自动跳过。

`job.json.video.export_state` 记录**整剧聚合**的成品生命周期（`null`/`exported`/`cleaned`）：版本级状态看 `video.outputs.<版本>.state`（`exported`/`cleaned`）；`record_video` 置 `exported`，clean 真正删成品后按版本回写，**全部版本都清完**才置顶层 `cleaned`（`--dry-run`/`--intermediates-only` 不回写），不改 `stage`。

导出完成**不等于**归档：`job.json.stage=archived` 是合法 stage，含义为「已归档、不再参与调度」，由 `pipeline/archive_job.py` 写入（watcher 的触发判定对它硬拦，`--phase` / `--once` / `--job` 都绕不过去）。归档是显式操作：默认准入需**同时满足**——① `publish.status=published` 或 `video.export_state=cleaned`；② **所有声明版本都已完成**（`video.outputs` 里每个版本 `state` ∈ `exported`/`cleaned`，任一未导出则跳过）；`--force` 可跳过全部准入。首次归档时有活锁（`.watcher.lock`）或 `.export_state.json` `status=exporting` 则拒绝；`archive_root` 等于或位于任一有效扫描根之下、或有效扫描根为空（`series_root` 未配置）时直接拒绝（fail-closed）。整剧目录搬到 `<archive_root>/<剧名>`，并同步改写 `pipeline/_stream_manifests/*.json` 的 `paths.source_dir`（否则后续清理按旧路径找不到源）；`stage` 已 archived 但目录未搬净时，重跑同一命令即续做。注意：自动发布链不写 `publish.status`（只有手工 `publish-record` 会置 `published`），不要依据它判断是否已发布。契约见 `references/handoff-contract.md` §7.4。

剪映草稿封面写入（`draft_cover.jpg` + 原生 composition）已内置到本 skill，不再依赖 `lib/jy_cover.py`：

```powershell
python scripts/drama_cover.py write-draft --cover "<封面图>" --draft-dir "<草稿目录>"
python scripts/drama_cover.py full --video "<mp4>" --title "<标题>" --out "<输出目录>" [--draft-dir "<草稿目录>"]
```

- **必须写 composition**：剪映 5.9 打开草稿时若顶层 `cover` 字段为 `None`，会用第一帧覆盖 `draft_cover.jpg`；只写 jpg 的封面会被吃掉。
- `write-draft` 读取草稿目录里的 `draft_content.json`，依次写 `draft_cover.jpg`、原生 composition，再原子写回草稿。
- `full` 只做「底图/抽帧 → 竖版 `bottom_tape` 合成 →（可选）写草稿」，不做标题生成；`--synopsis` 仅为兼容保留。

## 十、cover_watch：落盘两阶段调度

豆包/手工把 Stage 2 产物（4 张契约图 + prompts.json [+ dispatch.json]）落盘后，`lib/cover_watch.py` 自动调度，**串行、每轮只推进一部**：

```powershell
python lib/cover_watch.py                        # 有效扫描根（series_root + watch.roots）自动发现
python lib/cover_watch.py plan --root "<剧集根>"  # 只查看：各剧阶段/意图来源/下一步/被挡原因
python lib/cover_watch.py --hold --once          # 只列计划不执行（先核对 job.json 再放行）
python lib/cover_watch.py --phase export --once  # 单轮强制只推进导出（配合 export_policy=manual）
python lib/cover_watch.py status --job "<cover_job>"
python lib/cover_watch.py inspect --job "<cover_job>"   # 只读聚合：intent / edit / export（不落盘、不触发）
```

归档（把整剧搬到独立归档池，watcher 永久不再调度；先 `--dry-run` 核对）：

```powershell
python pipeline/archive_job.py --job "<cover_job>" --archive-root "<归档根>" --dry-run
python pipeline/archive_job.py --job "<cover_job>" --archive-root "<归档根>"
```

配置 `<repo>/pipeline/presets.json`：`series_root`（**唯一素材根，必填**）与 `watch` 段（从 `presets.example.json` 复制起步），每轮热加载、改完不用重启：`{"series_root":"<剧集根>","watch":{"roots":[],"jobs":[],"exclude":[],"settle":30,"interval":5,"derive":[],"export_policy":"immediate","hold":false}}`。`series_root` 与 `watch.roots` 下的 `<剧集>/cover_job` 自动发现，无需登记；`watch.roots` 只是额外扫描根（留空即只扫 `series_root`，非空时每项须存在且含 `*/cover_job`），有效扫描根统一由 `export_config.get_watch_roots()` 解析。归档池根目录另行配置 `archive_root`（或兼容 `watch.archive_root`；仅 `pipeline/archive_job.py` 使用，必须在所有有效扫描根之外；有效扫描根为空时归档脚本拒绝执行）。

**两阶段**：无串流草稿 → **edit**（validate --fix → ingest 归并 dispatch → batch_runner --no-export 生成草稿+帧对齐）；有草稿 + `workflow.mode=full` + 策略放行 → **export**（导出 mp4 → verify 质检 → record-video → derive），但**最近一次 edit 失败/退避/暂停未修复时一律不许进导出**（`build_plan` 每轮无条件读 `.edit_state.json`）。`mode=edit_only` 永远停在草稿，等人工把 `workflow.mode` 改为 `full` 并 `intent_revision` +1。**export_policy**：`immediate`（默认，剪完即导）/ `after_edit_queue_drained`（全部剧剪完才开始导出）/ `manual`（等 `--phase export`）。**意图**：运行期只读 `job.json.workflow`；`dispatch.json` 仅在 `intent_revision==0` 时归并，人工 +1 后 job.json 永远优先（冲突记日志+桌面通知）。旧版 `export_config.json` 仍兼容。多 job 单 watcher 串行；跨进程由 `.export.lock` 互斥。进度看 Toast / `watcher.log` / `06_publish/pipeline.log` / `plan` / `status`。**多版本**：版本判定 job 优先、prompts 兜底（`job.json` 的 `titles.selected_groups` → `prompts.items` → `workflow.preset_profile`，job 没有或不完整才回落 `03_prompts/prompts.json`），派生的 `_<版本>` 草稿由 watcher 按组补克隆，克隆时同步写入该组竖版封面（见 §6.3）；缺 `presets_<组>` 的组标 blocked（写进 `video.outputs.<组>`）不阻断其余版本；清理/归档只删成品与中间产物，`04_covers/` 各组封面始终保留。

触发条件（全满足）：4 张图齐（文件名可任意，`ingest` 自动识别改名）、prompts.json 存在、job.json 可解析、`titles.gate="done"`、`stage ∈ {titles_selected, prompts_ready, covers_ready}`（`covers_done` 等别名自动映射）、video 未导出、无活锁、静默 30s（防抖）。`stage=archived` 一律不触发（硬拦发生在阶段/单剧过滤之前，`--phase` / `--once` / `--job` 都绕不过）。封面自动吃基础版 `cover_04_vertical`，多版本克隆吃各组 `cover_04_vertical_<组>`；导出后自动质检 `verify_export.py`（`--no-verify` 可关），**质检不过（如帧级漂移）该版本即判失败：不写 `video.outputs`、不算已导出**；产物三件套（mp4 / `-封面.jpg` / `.mp4.progress.json`）缺任一件同样判失败，均由状态机退避重试。

**导出状态与自愈（Trae 侧自动，豆包侧无需写任何新东西）**：导出状态收敛在 `cover_job/.export_state.json` 单一真源（`cover_watch` 自动写，契约 §7.1）。导出失败按 1/2/4/8/16/30 分钟**退避重试**；连续失败达到 `watch.retry_pause_after`（默认 5）**暂停该剧并桌面通知**，需人工排查后 `--phase export` 放行（放行不清零计数）。**素材缺失 / 磁盘不足**属硬失败，**不重试、不计数**，直接置终态并通知，避免空转。导出前默认冷启动剪映（`watch.cold_start`，默认 true）。豆包侧照旧只交 Stage 0/1/2 内容产物，不需要感知或写这些运行态字段。
