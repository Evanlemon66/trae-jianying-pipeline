# 多组封面执行手册（按发布账号组 · 即梦精修链）v1.3 · 2026-12-03

> 用途：每部剧开图前按本手册逐步对照执行，不再靠记忆拼流程。
> 与 `track-spec.md`（72 钩子角色与四类因果组合）、`visual-style-spec.md`（风格卡与去同质化）、`cover-spec.md`（画面门禁）、`prompt-spec.md`（逐标题提示词）、`title-spec.md`（标题矩阵与分层爆点）、`scorecard.md`（评分）冲突时，以那六份为准；本手册只管**执行顺序、参数与检查点**。

---

## 0. 适用范围

- 一部剧从「剧集目录 + 简介 + 参考封面」到「各组成品 + 画布写入 + 交付」的全过程。
- 每部剧**每组固定 4 张**（3 横 + 1 竖），组数由门禁分组选择表达式决定（`title-spec.md` §9.6）：单组 4 张、双组 8 张，更多组按每组 4 张递增。
- **出图与精修口径（2026-12-11 起）**：底图/生图统一走豆包自有 Seedream 图像工具（`image_edit` 为主、`image_gen` 无参考时），模型在 Seedream 5.0 Pro 与 5.5 之间择优；生成的图统一过一次即梦 **pro 基础智能超清 2K**（不带命名超清模型 `image_upscale_paz`，该模型非会员被 VIP 拦截 5006，不重试）。封面标题金字 i2i 走豆包自有 Seedream（`image_edit`）双参考直出，**不在即梦 CLI 跑标题烧字**，本地不叠字形（`cover-text-spec.md` §4）。

---

## 1. 能力清单（各管一段，不互相替代）

| 环节 | 用什么 | 边界 |
| --- | --- | --- |
| 流程与规范 | 本 skill（Stage 0 / 1 / 1.5 / 2） | 只管内容与契约，不管画质 |
| 出图 | 豆包自有 Seedream：`image_edit`（主）、`image_gen`（无参考图时）；模型 5.0 Pro / 5.5 择优 | 管构图、光影、爆点元素；固定出方图 |
| 画质精修 | 即梦 CLI pro 基础智能超清 2K（不带命名 paz 模型） | 提清晰度；超清后核对构图未被重绘；即梦不承担标题烧字 i2i |
| 标题金字 | 豆包 Seedream `image_edit` 双参考直出（裸图 + 归档榜书样张） | 只出字，不改人物；逐字比对后本地归一化 |
| 收口 | `scripts/badge_overlay.py`（LANCZOS 归一化 + 左上角标） | 横 2848×1600 / 竖 1080×1920；角标文案与字体可 CLI 覆盖 |
| 尺寸与裁切 | 本地 PIL（`Image.LANCZOS`） | 唯一能把图变成精确像素的手段 |
| 画布写入 | `design-workspace +create` / `+get` | 产物必须用生成工具返回的原始短链 |
| 交付 | `FileBatchUpload` → `RichMediaCard` | 图片一律走 RichMediaCard，不走 present_files |

---

## 2. 主流程（12 步）

| # | 步骤 | 关键动作 | 落盘 |
| --- | --- | --- | --- |
| 1 | Stage 0 建任务区 | 建 `cover_job/` 七子目录 + `b_group`、`_dl`；复制参考图；写 job.json rev1 | `job.json`（`stage=prepared`）、`01_input/synopsis.txt`、`01_input/reference.jpg` |
| 2 | 赛道卡 + 素材卡片 | 先按简介证据判主／辅赛道与置信度，再抽主角身份／关系、关键机制、核心冲突、已有结果和禁区；未判赛道不得写标题 | 对话内呈现；`titles.json.track_decision` |
| 3 | Stage 1 标题 | 主钩子只从本赛道 8 个 `opening` 选；T 层副钩子只走四种因果组合；按版本控制有效爆点，剔除伪爆点并做前 15 字语义去重；24 条至少覆盖 8 种主钩子、同 ID ≤3 次；素材不足减条不编造 | `02_titles/titles.json`、`titles.md`、`prompt.txt` |
| 4 | 七维评分 | 每条算 7 项 0—5，合计 0—35，出均值；标推荐（每版本最高、全表 4 个；投放层同规则） | 写进 `titles.json` 的 `scores`（7 元素数组）/ `total` |
| 5 | 门禁 | **分组选择表达式**（`title-spec.md` §9.6）：`t1 t2 n1，t5 t9 n12` = 2 组；写 `selected_groups`（首组同步 `selected`）、`gate=done`、回填 `cover_map`、竖版绑最高分 | `job.json` rev+1 |
| 6 | Stage 1.5 风格与提示词 | 每组 4 条先各写视觉拆解与 12 轴 `style_card`，并排过差异矩阵，再写六段；`cover_short` 在选定钩子上化用剧名关键词（`job.json.series`）并结合本槽画面润色，不照搬剧名整句；落 `style_signature/differentiation_note`，任意两张 ≥4 轴不同，至少 2 个高影响轴；同标题竖版／A/B 换真实镜头路线 | `03_prompts/prompts.json`、`prompts.md` |
| 7 | A 组出图 | `image_edit` 每批 **2 个请求**；出方图 | 源图落 `_dl/src/a1..a4.png` |
| 8 | 其余组出图 | 从第二组起使用本组标题；同标题 A/B 改变视觉路线或叙事视角，并至少改 4 轴，禁止同构图只加光效／数量 | `_dl/src/<组>1..4.png` |
| 9 | 即梦 pro 基础 2K 超清 | `canvas create` → 逐组 `resource upload` 与 `node create image` → 批量 pro 基础智能超清 2K（不带命名 paz 模型）→ 逐张 `resource download` | `_dl/up/<组>1..4.png`、`_dl/im_res.json`、`_dl/im_up.json` |
| 10 | 裁切与精确尺寸 | pro 2K 比例图直接 LANCZOS 归一化到 2848×1600 / 1080×1920；仅需去边时按比例重算裁切框（旧方图坐标见 §4 兜底）；归一化后由 `badge_overlay.py` 叠左上角标（`--orientation horizontal/vertical`） | `04_covers/` 每组 4 张（B 组在 `b_group/`） |
| 11 | 质检与登记 | 分组接触表打乱做风格盲检 + 右下角 700×260 放大 2 倍水印图；只换姿势／滤镜／物件数量要重出；生成 `covers_manifest.json`；job 推 `covers_ready`。各组竖版图即该版本草稿封面（A=`cover_04_vertical`，B=`b_group/cover_04_vertical_B`） | `_dl/final_report.json`、`covers_manifest.json`、`job.json` |
| 12 | 画布 + 交付 | `FileBatchUpload` 取全部成品短链 → `+create` 每组 4 item → `+get` 回读 → RichMediaCard 分组交付 | 画布 item、按组卡片 |

---

## 3. 逐步检查清单

### 3.1 Stage 0
- [ ] 剧集目录下的 `cover_job/` 已建，含 `01_input` `02_titles` `03_prompts` `04_covers` `04_covers/b_group` `04_covers/derived` `05_video` `06_publish/receipts` `_dl`
- [ ] 参考封面已复制为 `01_input/reference.*`，`reference_sha256` 已记
- [ ] `job.json` 里 `sizes.horizontal=[2848,1600]`、`sizes.vertical=[1080,1920]`
- [ ] 未指定裁剪秒数时 `video.cut_s=null`、`workflow.cut_s=null`；指定则只改该字段

### 3.2 Stage 1 / 评分
- [ ] 已先呈现赛道判定卡，`track_decision` 含主赛道／辅赛道／置信度／简介原句证据
- [ ] T1—T12 齐，3 方案 × 4 版本；N1—N12 齐，四标准 × 3 条；没有六赛道平均分配或跨赛道硬套
- [ ] 每条主钩子属于本赛道 `opening`，`hook_role=opening`；全池主钩子去重 ≥8 种、同 ID ≤3 次，素材不足有缺口说明
- [ ] 策划层 60—80 字（版3 反问 55—70），投放层 32—40 字；全繁体、第三人称、无主角本名
- [ ] T 版1／2＝4—5 爆点，版3＝2—3 事实支撑＋反问，版4＝3—4 爆点；N＝强开场＋可见结果＋信息缺口
- [ ] `beat_count` 不含「震驚／後悔／很強／發財」等伪爆点，也不把反问、留白或 M 族标签计数
- [ ] 有副钩子只使用四种 `combo_type`，`secondary_hook_role/combo_note` 完整；无副钩子 `combo_type=null`
- [ ] 每条 `opening_15/opening_pattern` 完整；同版本／同标准 3 条模式不同，全池语义签名无重复
- [ ] 每条**当场给出七维分项 + 合计 + 均值**（只给推荐不给分＝不合格）
- [ ] 硬门槛：内容兑现 < 4 或具体画面 < 3 的已重写；角色、密度、组合或开场重复先重写再评分
- [ ] 无编造：角色新增行为、死因、下场、简介外数额时间地点一律没写
- [ ] 推荐标注：T 每版本 3 条中最高分、N 每标准 3 条中最高分，各 4 个

### 3.3 Stage 1.5 提示词
- [ ] 每组 4 条都是六段结构；`title_id/title/track/hook/visual_thesis/title_elements/style_card/style_signature/differentiation_note/prompt` 齐全
- [ ] 每条 ≥2 个属于当前标题的可视线索，没有与其他槽共用元素段或混入其他标题结果
- [ ] 封面位只锁叙事功能；每条真实视角／景别／机位／几何／焦距／配色／光线／材质由风格卡决定
- [ ] 任意两张 ≥4 轴不同且 ≥2 个高影响轴不同，三横版不全为正面居中、同景别焦距、蓝金／黑金或逆光
- [ ] `style_signature` 全批唯一，`differentiation_note` 点名与其他槽的具体差异
- [ ] 竖版绑定本组最高分标题并重新构图，不是复制横版提示词改尺寸
- [ ] 同标题竖版／跨组 A/B 改换视觉路线，至少 4 轴不同，不是同构图只加光效或数量
- [ ] 硬约束写全（无文字 / 无武器 / 无血腥 / 无儿童），动物与系统约束按实际内容追加

### 3.4 出图
- [ ] 每张方图里人物头顶 ≥ 10%、脚 ≤ 80%（横版要裁 16:9，可用带高只有 56%）
- [ ] 无文字、无武器、无儿童、无血腥、无生硬竖线分屏
- [ ] 每张兑现本槽 `title_id/visual_thesis`，没有跨赛道误套或标题错配
- [ ] 同组缩略图已打乱盲检：不是同一张换角度／滤镜／背景／姿势／物件数量，且每张仍兑现本槽标题
- [ ] 眼瞳颜色正常（发光金瞳、异色瞳需重出）

### 3.5 即梦 pro 基础 2K 超清
- [ ] `generationState=succeeded`、pro 基础 2K 产物；报价与扣费以 `quote` 为准
- [ ] 每组 4/4 全部成功；任一失败先补跑该张，不静默少一张
- [ ] 超清后构图与源图一致（人物/站位/道具未被重绘）；未使用被 VIP 拦截的命名 paz 模型

### 3.6 裁切 / 交付
- [ ] 成品尺寸精确 2848×1600 / 1080×1920，无近似
- [ ] 左上角标已叠：位置横 (60,50) / 竖 (48,44)，中文「琥珀短劇社」+ 英文「AmberTale Drama」，四张一致且不压主标题
- [ ] 全部成品右下角放大复核无「即梦AI」水印
- [ ] `covers_manifest.json` 每条有 `group`；B 组有 `variant_of`
- [ ] 画布每组 4 个 item `+get` 回读全部命中
- [ ] `job.json` 推进到 `covers_ready`，`revision` 递增，`history` 追加

---

## 4. 固定参数速查

| 项 | 值 |
| --- | --- |
| 横版成品 | 2848 × 1600 |
| 竖版成品 | 1080 × 1920 |
| 即梦 pro 基础 2K 超清产物 | 横版实测 3824×2160（16:9）；竖版按源图比例（旧 normal 方图 3072×3072 链路已停用） |
| 横版裁切框（旧方图兜底） | `(0, 744, 3072, 2472)` → 高 1728 → 缩 2848×1600 |
| 竖版裁切框（旧方图兜底） | `(672, 0, 2400, 3072)` → 宽 1728 → 缩 1080×1920 |
| 即梦水印实测区 | y≈2820—2960、x≈2400—2900（右下），裁切框必须完全避开 |
| A 组命名 | `cover_01_hit.png` / `cover_02_contrast.png` / `cover_03_guard.png` / `cover_04_vertical.png` |
| B 组命名 | `04_covers/b_group/` 下同名 + `_B` |
| manifest | `covers_manifest.json`：`group`、`variant_of`、`title_id`、`file`、`size`、`bytes`、`sha256`、`crop` |

---

## 5. 已踩过的坑（每部剧复检）

| 症状 | 原因 | 处理 |
| --- | --- | --- |
| `image_edit` 返回 `Length mismatch: request_list (4) and content (3)` | 一次 4 个请求不稳定 | 每批 **2 个**请求 |
| 显式 width/height 不生效，只出方图 | 宿主固定方图 | 接受方图，靠裁切拿横竖比例 |
| 人物被切脚 | 方图人物占 50%+，16:9 带高只有 56% | 提示词写死「头顶约 36%、双脚约 66%、高度只占 28%」重出 |
| 人物眼睛发光/异色 | 逆光提示被模型演绎成异能 | 明确写「瞳孔自然深褐，不要发光金瞳」，重出后重走精修 |
| `canvas create --name` 报 unrecognized option | 名称是位置参数 | `canvas create "<名>" --use` |
| upscale 结果找不到资源 id | 资源在 `items[].resources[0].resourceId` | 按该路径取，别读顶层 `resourceId` |
| `resources download` 落盘路径报错 | 目标目录不存在 | 先建目录再下载 |
| `python -c` 多语句报 SyntaxError | 宿主限制 | 落 `.py` 文件用 `python -X utf8` 跑 |
| PowerShell 写中文脚本乱码 | 编码 | `[IO.File]::WriteAllText` + `UTF8Encoding($false)` |
| 画布 `+get` 拿不到条目 | 回读结构在 `xml_data` 的 `<get_result><items>` | 解析 `item_id` 字段，不是顶层数组 |
| 画布单次查太多 | 上限 10 个 id | 分组 `--item-ids` |

---

## 6. 每部剧只改这几处

1. 剧集目录名与 `job_id`；
2. `01_input/synopsis.txt` 与参考图；
3. `02_titles` 的 `track_decision`、候选池（T+N=24 条）、逐条 `track/hook/hook_role/beat_count/combo_type/opening_pattern/opening_15`（有副钩子加 `secondary_hook_role/combo_note`）+ 七维分 + 分组选择结果；
4. `03_prompts` 的每组 4 条视觉拆解、12 轴风格卡与六段提示词（全组差异矩阵、唯一签名、竖版与同标题 A/B 换真实镜头路线）；
5. `video.cut_s`（只在用户指定裁剪时填，其余照常）；
6. 画布名与 `projectId`。

其余（尺寸、裁切框、命名、manifest 字段、质检项）全部照第 4 节照抄，不要重新发明。
