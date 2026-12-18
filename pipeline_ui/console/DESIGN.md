# Console 前端设计规范（DESIGN.md）

> 本文件是 `pipeline_ui/console/static/` 下前端的**唯一真相源**。
> 改任何前端代码（含 AI 生成的改动）之前，先读这一份；
> 改完之后，必须回填「新增的 token」和「新的组件规则」，否则视为未完成。

适用范围：[index.html](static/index.html)、[style.css](static/style.css)、[app.js](static/app.js)、
[view.js](static/view.js)、[env.js](static/env.js)、[dialog.js](static/dialog.js)、[api.js](static/api.js)。

固定约束（不可协商）：

- **零外部依赖**：不引 CDN、不引字体文件、不引 UI 框架，图标一律内联 SVG。
- **仅 127.0.0.1**：Console 是本地运维面板，不做对外发布，不考虑 SEO。
- **浅色 / 深色两套 token 必须同时成立**：任何新颜色都要在 `:root` 与
  `html[data-theme="dark"]` 各定义一次。

---

## 1. 颜色 token

所有颜色只能通过 `var(--*)` 使用，禁止在声明里写裸色值（唯一例外见 §8）。

### 1.1 明暗共用的语义色

| token | 浅色 | 深色 | 用途 |
|---|---|---|---|
| `--bg` | `#f4f6fb` | `#0a1120` | 页面底色 |
| `--bg-glow` | `rgba(37,99,235,.10)` | `rgba(91,140,255,.16)` | 顶部径向光晕 |
| `--panel` | `#ffffff` | `#111a2b` | 卡片/侧栏/状态栏表面 |
| `--panel-2` | `#f8fafc` | `#0e1728` | 次表面（表格斑马纹、内嵌块） |
| `--panel-3` | `#eef2f8` | `#172135` | 凹槽（进度条底、徽标底） |
| `--border` | `#e4e9f2` | `#223047` | 常规分隔线 |
| `--border-strong` | `#d2dae8` | `#2c3d59` | 输入框、需要强调的边框 |
| `--text` | `#0f172a` | `#e9effa` | 正文 |
| `--text-2` | `#334155` | `#c4cfdf` | 次级正文 |
| `--muted` | `#5a6879` | `#9aa9c2` | 说明文字、表头、未选中态 |
| `--faint-text` | `#616f83` | `#8698b0` | 三级文字：占位符、单位、状态栏键名 |
| `--faint` | `#94a3b8` | `#7d8da6` | **只用于边框/装饰**，不可用于正文 |
| `--brand` | `#2563eb` | `#5b8cff` | 品牌色、链接、主按钮底 |
| `--brand-2` | `#1d4ed8` | `#7aa2ff` | 品牌渐变终点 |
| `--brand-soft` | `#eaf1ff` | `#16233c` | 品牌浅底（选中行、Tab 选中） |
| `--ok` / `--ok-soft` | `#0f7253` / `#e6f6ef` | `#34d399` / `#10291f` | 成功 |
| `--warn` / `--warn-soft` | `#b45309` / `#fdf3e3` | `#f5b544` / `#2a2110` | 警告、需人工确认 |
| `--danger` / `--danger-soft` | `#c8271b` / `#fdecea` | `#f87171` / `#2c1213` | 失败、破坏性操作 |
| `--info` / `--info-soft` | `#0b6bcb` / `#e9f2fd` | `#60a5fa` / `#12203a` | 中性提示 |
| `--title-accent` | `#c2410c` | `#fbbf24` | 片名强调（与状态色区分） |
| `--ring-track` / `--ring-inner` | `#e8edf7` / `#ffffff` | `#1b2740` / `#111a2b` | 进度环底/内圈 |
| `--on-accent` | `#ffffff` | `#08101f` | **品牌/成功/危险/信息色块上的前景色** |

`--on-accent` 是硬性规则：深色主题的品牌蓝 `#5b8cff` 配白字只有 **3.16:1**，
不达 AA；因此在深色下改为近黑 `#08101f`（**5.96:1**）。凡是"彩色底 + 文字/图标"
都必须用 `var(--on-accent)`，不要再写 `#fff`。

### 1.2 对比度基线（WCAG AA：正文 ≥ 4.5:1，大字/图形 ≥ 3:1）

| 组合 | 实测 | 结论 |
|---|---|---|
| `--text` on `--panel` | 17.9 : 1 | 通过 |
| `--muted` on `--panel` | 5.69 : 1 | 通过 |
| `--faint-text` on `--panel-3` | 4.55 : 1 | 通过（最紧的一档） |
| `--brand` on `--panel` | 5.17 : 1 | 通过 |
| `--ok` on `--ok-soft` | 5.29 : 1 | 通过 |
| `--danger` on `--danger-soft` | 4.88 : 1 | 通过 |
| 深色 `--on-accent` on `--brand` | 5.96 : 1 | 通过 |
| 深色 `--muted` / `--faint-text` on `--panel-3` | 6.76 / 5.46 : 1 | 通过 |

共 60 组「前景 × 背景」组合全部 ≥ 4.5:1，可用
`python pipeline_ui/console/contrast_audit.py` 随时复跑（加 `-v` 打印全部项，
有违规时退出码为 1，可直接接进 CI）。改任何颜色前先跑它，不要靠"看起来还行"。

---

## 2. 间距 / 圆角 / 尺寸

| 组合 | 值 |
|---|---|
| 间距 `--sp-1..7` | 4 / 8 / 12 / 16 / 20 / 24 / 32 (px) |
| 微调档 `--sp-05/15/25` | 2 / 6 / 10 (px)，只用于图标与文字间距、输入框内衬 |
| 圆角 `--radius-xs..lg` | 6 / 9 / 13 / 18 (px)，胶囊用 `999px` |
| 侧栏宽 `--sidebar-w` | 236px（≤1120px 视口收成 72px 图标栏） |
| 阴影 `--shadow-1` | 卡片静态投影 |
| 阴影 `--shadow-2` | 浮层/弹窗投影 |
| 焦点环 `--ring-focus` | `0 0 0 3px` 品牌色 22% 透明 |

间距/圆角/字号已做过一轮 token 化（共替换 190 个值）。仍保留字面值的地方只有两类，
新增代码请按同样口径处理：

- **不可 token 化的结构值**：`1px` 边框、`999px` 胶囊、`width/height` 尺寸、
  `grid-template-columns`、`box-shadow` 位移。
- **档位外的历史微调值**：`1/3/5/7/9/11/13/14/15/18/26/33px`，集中在 `gap` 与 `padding`。
  这些 1–2px 的差异直接改档会连带影响几十处布局，所以保留，但**新增代码不得再引入新值**——
  需要新间距时优先复用上面 10 个档位。

工具类（为收敛内联样式而生，数值后缀即 px）：
`.m-0 .mt-2 .mt-4 .mt-10 .mt-12 .mt-16 .mb-6 .mb-8 .my-6 .p-12 .py-6 .py-8`。
**新档位请先补 token，再加工具类**，不要出现 `mt-7` 这类随手值；定义了但没被引用的工具类要及时删掉。

---

## 3. 字体

| token | 值 | 用途 |
|---|---|---|
| `--font` | 系统字体栈（Segoe UI / 微软雅黑 / PingFang SC） | 全部正文 |
| `--mono` | Consolas / Cascadia Mono / SFMono | 路径、命令、日志、耗时 |
| `--fs-xs` | 11.5px | 徽标、表头、单位 |
| `--fs-sm` | 12.5px | 表格、说明 |
| `--fs-base` | 13.5px | 正文基准（body） |
| `--fs-md` | 15px | 卡片标题 |
| `--fs-lg` / `--fs-xl` | 18 / 22px | 页面标题、进度数字 |

字重只用 `--fw-normal 400 / --fw-medium 500 / --fw-semibold 600 / --fw-bold 700 / --fw-heavy 800`。
**禁止 650 这类非标准档位**（系统字体不保证支持，实际会跳到 700）。

行高只用 `--lh-flat 1 / --lh-tight 1.1 / --lh-snug 1.35 / --lh-compact 1.45 /
--lh-normal 1.5 / --lh-body 1.55 / --lh-relaxed 1.6 / --lh-loose 1.7`。

排版细节：卡片标题、页面标题、弹窗标题、空态说明用 `text-wrap: balance`；
日志/长段落用 `text-wrap: pretty`（换行稳定，滚动时行数不跳）。

数字（进度百分比、耗时、集数）必须带 `.mono`，靠 `font-variant-numeric: tabular-nums` 防跳动。

---

## 4. 动效

| token | 值 | 用途 |
|---|---|---|
| `--t` | 160ms cubic-bezier(.2,.6,.3,1) | 通用 hover / 颜色 / 焦点 |
| `--t-slow` | 320ms ease | 大面积底色渐变 |
| `--t-bar` | 400ms ease | 进度条宽度推进 |

- 只动 `background / border-color / color / box-shadow / transform / opacity / width`，
  禁止 `transition: all`（会连带触发重排属性）。
- 循环动画必须登记在 `@media (prefers-reduced-motion: reduce)` 的停止名单里，
  目前名单：`.dot.busy .badge.running i .tl.current .tl-dot::after .sk-line
  .progress>i .btn.busy::after .spinner .ring.indet::after .hero-bar.indet>i .draft-bar.indet>i`。
  **新增循环动画后必须补进名单**，否则"减少动态效果"会失效。

---

## 5. 层级（z-index）

| token | 值 | 谁在用 |
|---|---|---|
| `--z-content` | 1 | 卡片内的相对定位内容 |
| `--z-sticky` | 2 | 表格粘性表头 |
| `--z-badge` | 3 | 行内角标 |
| `--z-dock` | 6 | 底部操作条（`position: sticky`） |
| `--z-statusbar` | 20 | 顶部状态栏 |
| `--z-menu` | 40 | 下拉菜单 |
| `--z-toast` | 90 | 全局 Toast |
| `--z-overlay` | 950 | 行内浮层菜单 |
| `--z-modal` | 1200 | 模态框 |

顺序即语义：**toast 必须盖住菜单但不能盖住模态框**。新增层级先改这张表。

---

## 6. 组件规则

- **按钮**：`.btn` 基类 + `.btn-primary / .btn-secondary / .btn-danger / .btn-ghost`。
  主操作一屏最多一个；破坏性操作用 `--danger` 且必须二次确认。
  加载态用 `setBusy(btn, true)`，不要自己塞 spinner（`.btn.busy::after` 已处理，
  且颜色继承 `currentColor`，在次要按钮上也不会"白圈看不见"）。
- **卡片**：`.card` + `.card-head`；标题层级固定 `h2`（15px），不再往下嵌套标题。
- **状态徽标**：`.badge.ok/.warn/.err/.running/.queued`，语义与后端 `status` 一一对应，
  不要为"好看"新建颜色。
- **提示条**：`.notice`（含 `.ok/.warn/.danger/.fail`），必须自带"下一步该做什么"，
  只报错不给结论的提示条不接受。
- **表格**：`<table>` + `.history-table` 等，行高固定、数字列 `.mono`、路径列 `.wrap-any`。
- **表单**：`label` 必须有 `for`；必填标 `.req`；单位放 `.unit`；
  错误信息就地显示在字段下方，不要只弹 toast。
- **空态**：`.empty` / `.list-empty`，一句话说明 + 一个主按钮。
- **折叠块**：`<details>` + `.pd-block`；`summary` 加 `.sum-toggle` 提供手型指针。

---

## 7. 无障碍基线

- 焦点：所有可交互元素必须有 `:focus-visible` 样式，统一用 `box-shadow: var(--ring-focus)`，
  不要写 `outline: none` 而不给替代。
- 对比度：见 §1.2，新增颜色必须实测。
- 主题：三态（浅色 / 深色 / 跟随系统），偏好存 `localStorage["jy-console-theme"]`；
  `dataset.themePref` 存偏好，`dataset.theme` 只存解析后的 `light|dark`，
  这样 CSS 永远只处理两套 token（不要在 CSS 里为 `system` 复制深色变量）。
- 动效：见 §4 的 reduced-motion 名单。
- 语义：状态不只靠颜色表达（颜色 + 文字/图标双通道），色盲用户要能读懂。

---

## 8. 禁止事项（改前端前逐条自检；**code review 必查**）

> 评审任何涉及 `pipeline_ui/console/static/` 或 `DESIGN.md` 的改动时，
> 必须逐条对照本节 1–6 项，并在评审结论里显式说明"已对照 §8"。
> 命中任一条即要求修改，不接受"先合再补"。

1. **禁止内联 `style=""` 写静态样式**。动态值（`width:${pct}%`、`--pct`）是唯一例外。
2. **禁止写裸色值**。唯一例外：品牌渐变上的白色 Logo 图标、`mask` 的 `#000` 模板色、
   以及"日志控制台"这块刻意固定的深色表面（`#0d1524 / #dbe6f7`，它不随主题变化）。
3. **禁止随手写 z-index / font-weight / line-height 数字**，只能用 §5 §3 的 token。
4. **`!important` 只允许出现在这 5 类覆盖场景**，其他一律用提高选择器特异性解决：
   - 工具类/隐藏类需要压过任意组件样式（`.hidden`）
   - 覆盖内联或浏览器默认行为的强制态（`.btn.busy { color: transparent }`、`[hidden]` 面板）
   - 表单校验错误态需要盖过聚焦态（`.field-invalid`）
   - 拖拽时全局光标锁定（`body.col-resizing *`）
   - `prefers-reduced-motion` 降级块（必须靠 `!important` 才能压过前面所有动画）
5. **禁止引入外部 CSS/JS/字体/图标库**，也禁止 `<img>` 拉外链。
6. **禁止只改浅色不改深色**，或反之。

---

## 9. 改完自检清单

1. 浅色 + 深色 + 跟随系统，三种状态下都看过实际渲染。
2. 断点 1240 / 1120（侧栏收起）/ 760（单列）下没有溢出与错位；
   另有容器查询 `@container runpage (max-width: 1008px)`，在「运行页可用宽度」变窄时
   提前把运行页收成单列（比视口断点更准，能覆盖侧栏展开/收起带来的 164px 差异）。
   容器只能挂在 `#page-run` 上，不能挂 `.content`——layout containment 会让它成为
   `position: fixed` 子元素的包含块，把环境初始化页的模态框从整屏压成内容区大小。
3. 键盘 Tab 走一遍：焦点可见、顺序合理、折叠块可回车展开。
4. 控制台无报错（DevTools Console）。
5. 更新 `index.html` 里 `?v=` 缓存号（`style.css` 与 5 个 js 同步改成同一个新值），
   否则浏览器会继续用旧缓存。
6. 新增 token/组件规则要回填本文件。

---

## 10. 工具链与决策记录（ADR）

### 10.1 用零依赖脚本做对比度审计，不装 Node / Lighthouse

**决定**：[contrast_audit.py](contrast_audit.py) 是纯标准库脚本，直接解析 `style.css` 里的
token 组合算 WCAG 对比度；**不引入 Node.js、Lighthouse、chrome-devtools-mcp**。

**背景与本机现状（2026-12-16 实测）**：本机未安装 Node（`node --version` 直接报未识别）。
若要跑 Lighthouse 或 chrome-devtools-mcp，需要先装：

| 依赖 | 包体量 | 装完磁盘 | 时间 |
|---|---|---|---|
| Node.js LTS（Windows x64 .msi） | 约 30 MB | 约 80–100 MB | 1–2 分钟 |
| Lighthouse（`npm i -g`，含依赖树） | 约 60–80 MB | 同量级 | 1–2 分钟 |
| chrome-devtools-mcp（puppeteer-core，不下载 Chrome） | 约 20–30 MB | 约 30 MB | 1 分钟 |

合计约 150–200 MB 磁盘、5–10 分钟，且 npm 需走公网（国内要额外配 npmmirror，
否则大概率超时）；Node 还会写入系统 PATH 与环境变量。

**理由**：Node 会常驻系统环境，而收益只是一个本地运维面板的评分；
对比度这一项已由脚本 100% 覆盖（60 组组合，违规时退出码 1，可接 CI），
剩余价值（性能评分、a11y 树）用浏览器子代理实测即可。

**后续跟踪**（若哪天要补 Lighthouse）：

- 触发条件：需要用 Lighthouse 分数向外部证明，或排查性能问题（长列表滚动、首屏）。
- 届时动作：装 Node → 配 npmmirror → `npm i -g lighthouse` →
  `lighthouse http://127.0.0.1:8765/ --only-categories=performance,accessibility --view`
- 注意：Console 是零依赖离线面板，**Lighthouse 只作为一次性测量工具，产物不得进仓库**，
  更不允许它成为运行时依赖。

### 10.2 已做过的一轮清理（避免重复劳动）

- CSS 字面量 → token：190 个值（间距 176 / 圆角 10 / 字号 4）；档位外 1–11px 微调值保留。
- 内联 `style` 从 34 处降到 6 处（剩下的全是进度条动态宽度与 `--pct`）。
- `<button>` 全部补上 `type="button"`（73 处），当前 `<form>` 为 0，属预防性措施。
- 重复断点已合并（1120×2、760×2 → 各 1 处），基础规则上提到断点表之前。
- 教训：批量改 HTML 模板的脚本必须带「属性数量零丢失」断言，
  否则会整段吞掉 `class/data-*/id`（2026-12-16 实际踩过一次，靠回收站备份恢复）。
