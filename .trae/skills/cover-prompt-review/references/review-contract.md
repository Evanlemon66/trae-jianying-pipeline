# 审核产物契约

> 本文件规定审核输入字段、`review.json` 机器门禁结构、`review.md` 人读卡结构。字段名与层级固定，便于流水线读取。

## 目录

- [一、输入](#一输入)
- [二、review.json 结构](#二reviewjson-结构)
- [三、review.md 结构](#三reviewmd-结构)
- [四、问题条目格式](#四问题条目格式)
- [五、示例](#五示例)

## 一、输入

审核从任务目录读取，不要求创作侧重复粘贴：

| 输入 | 路径 / 字段 | 说明 |
| --- | --- | --- |
| 简介白名单 | `01_input/synopsis.txt` | 允许使用的人物关系、物件、数额、结果 |
| 已选标题 | `job.json` / `titles.json` | 每槽位 `title_id`、完整标题、封面短标题 `cover_short`（竖版默认 `[]`） |
| 待审提示词稿 | `03_prompts/prompts.json` | 每槽位 `visual_thesis`、`title_elements`、`cover_short`、`style_card`、`style_signature`、`prompt` |
| 历史失败案例 | `failure-cases.md`（可选） | 被否原话与失败类型，列入必查项 |

## 二、review.json 结构

落盘到 `03_prompts/review.json`：

```json
{
  "schema_version": "review-v1",
  "reviewed_at": "2026-12-07T00:30:00+08:00",
  "gate": "pass",
  "summary": "全槽位爆点达标，差异化矩阵通过，无红线与事实硬伤。",
  "items": [
    {
      "slot": 1,
      "title_id": "T12",
      "scores": {
        "hook": 4,
        "emotion_peak": 4,
        "title_support": 5,
        "exaggeration": 4,
        "eye_catch": 4
      },
      "verdict": "pass",
      "issues": [],
      "alternative_hooks": ["备选爆点方向一", "备选爆点方向二"],
      "fallback_note": "备选字效/配色/排版方向（不代写字形）"
    }
  ],
  "matrix": {
    "axes": ["视角", "景别", "机位", "几何", "焦距", "配色", "光线", "核心道具"],
    "pairwise": [
      {
        "pair": ["cover_01", "cover_02"],
        "different_axes": ["视角", "景别", "机位", "几何"],
        "high_impact_different": ["视角", "景别"],
        "status": "pass"
      }
    ],
    "status": "pass"
  },
  "redline_check": {
    "facts": "pass",
    "platform_redlines": "pass",
    "forbidden_visuals": "pass",
    "risk_words": "pass"
  },
  "round": 1,
  "needs_human": [],
  "feedback": { "impressions": null, "ctr": null, "retention": null }
}
```

### 字段说明

- `gate`：`pass` / `blocked`。全槽位达标且矩阵达标、无硬伤才 `pass`。
- `items[].scores`：A 组五维度，1—5 分；`hook`=钩子明确、`emotion_peak`=情绪峰值、`title_support`=标题支撑、`exaggeration`=夸张度、`eye_catch`=抓马吸睛 / 点击潜力。阈值：`exaggeration`、`eye_catch` 必须 ≥4，低于 4 分 blocked；`hook`、`emotion_peak`、`title_support` 低于 3 分 blocked。
- `items[].verdict`：`pass` / `blocked` / `needs_human`。
- `items[].fallback_note`：备选字效 / 配色 / 排版方向，只给方向不代写字形；标题字效一律组合 C 金墨榜书 AI 直出，本地不叠字。
- `matrix.pairwise[].different_axes`：两张之间有差异的轴；`high_impact_different`：其中视角/景别/机位/几何的差异数。
- `redline_check`：逐项 `pass` / `fail` / `needs_human`。
- `round`：本次送审轮次（从 1 起；回改后重审递增）。
- `needs_human`：不确定、需人工确认的槽位与条目列表。
- `feedback`：预留投放数据回填位，v1 保持 `null`。

## 三、review.md 结构

人读审核卡，落盘 `03_prompts/review.md`：

1. **总体结论**：`gate`、一句话摘要、送审轮次。
2. **逐槽位审核表**：槽位 / 标题编号 / 四维评分 / 结论 / 问题与建议。
3. **差异化矩阵**：逐对列出差异轴、高影响轴差异、是否通过。
4. **红线与事实复核**：四类逐项结论。
5. **退回清单（如有）**：按 `must_fix` 排序，每条写明违反规范、槽位、问题定位、参考表达方向。

## 四、问题条目格式

每条问题按统一结构写：

```json
{
  "level": "must_fix",
  "spec": "对照的业务规范条目",
  "slot": 1,
  "issue": "问题定位",
  "suggestion": "参考表达方向（只给方向，不代写句子）"
}
```

- `level`：`must_fix` / `optional`。
- `spec`：违反的规范名或条目；无对应规范时写「通用爆点/差异化要求」。
- `suggestion`：允许给可参考的表达方向，不生成完整标题或提示词成稿。

## 五、示例

单槽位达标条目：

```json
{
  "slot": 3,
  "title_id": "N10",
  "scores": { "hook": 4, "emotion_peak": 3, "title_support": 4, "exaggeration": 4, "eye_catch": 4 },
  "verdict": "pass",
  "issues": [],
  "alternative_hooks": ["超跑撞翻重机的器械冲突", "车主与车主当面对峙"],
  "fallback_note": "副句改小字放上半区，色板换炽橙错开同批冷青"
}
```

退回条目示例：

```json
{
  "level": "must_fix",
  "spec": "差异化矩阵高影响轴阈值",
  "slot": 2,
  "issue": "封面2 与封面1 同为中景、人物左右对峙，景别与机位未拉开。",
  "suggestion": "可改为过肩前后双空间视角，用物件线索做第一信息区。"
}
```
