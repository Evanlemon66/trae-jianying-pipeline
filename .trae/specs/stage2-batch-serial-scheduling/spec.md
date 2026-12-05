# 阶段2：Console v2 多剧父子串行调度 — 产品需求文档

## Overview
- **Summary**：在 Console（`pipeline_ui/console/`）实现多剧批量串行剪辑。一次提交多部剧，按用户选择顺序逐剧**串行**执行（禁止并发），两种剪辑链路（标准串流 `batch` / UI 自动剪辑 `ui`）都支持；每剧带完整独立参数（选集/裁剪/前缀/多预设及逐版本封面/自动导出/导出参数）。
- **Purpose**：把已冻结的 v2 契约（阶段0 `batch_contract.py`）和已补完的单剧逐版本能力（阶段1）真正接入 Console 调度层，形成可用的父子批次执行模型，并保持 v1 完全兼容。
- **Target Users**：通过 Console 前端一次提交多部剧、希望按顺序稳定跑完、失败可续、可整体停止的运营/剪辑用户。

## 关联主规格
- 主方案文档：[`batch-series-editing-plan.md`](file:///d:/剪映5.9/剪映5.9版+jianying-skill/国内用户下载这个（trae+skill）/trae-jianying-skill/.trae/documents/active/batch-series-editing-plan.md)（本 spec 是其 §6/§10 阶段2 的落地细化，冲突以主规格为准并需回写）。
- 已冻结契约：[`pipeline_ui/console/batch_contract.py`](file:///d:/剪映5.9/剪映5.9版+jianying-skill/国内用户下载这个（trae+skill）/trae-jianying-skill/pipeline_ui/console/batch_contract.py)（阶段0，43 用例绿，不得改其错误码表）。

## Goals
- v2 请求（`schema_version=2` + `jobs[]`）能在 Console 端到端跑通：dry-run 预览 → 启动父批次 → 逐剧串行子执行 → 进度/日志/账本独立 → 终态汇总。
- 子任务失败默认继续下一剧；用户停止则整批停止且不再启动后续剧。
- 每剧（子任务）拥有独立 `run_id` / workdir / 日志 / 清理账本；父批次在历史中只占一条顶层记录，子任务嵌套展示不重复占顶层。
- v1（无 `schema_version` 或 `=1`）请求与响应保持完全不变，可与 v2 历史混合读取不报错。
- Console 重启后能对账恢复当前活动批次状态（活进程续 tail，死进程按日志/退出证据保守对账）。

## Non-Goals
- 不做前端多选/折叠剧卡/批次状态 UI（阶段3）。
- 不改 watcher。
- 不跑真实导出、不改 D 盘短剧数据、不改 `presets.json`。
- 不实现子任务并发（方案明确禁止）。
- 不扩展底层支持「逐版本 cover_fallback」（见 D9）。
- 不把 v1 历史伪装成 v2（v1 仍按单 run 存储与展示）。

## Background & Context（已读取证）
- 当前 `Runner` 是单队列执行器：`_current`/`_queue`/`_pending` + worker 线程 `_loop` → `_execute(run)`；`_execute` spawn 一个子进程、tail 日志、`_finalize`。`_handle_line(run, line)` 直接 mutate `run` 的 stage/percent/accounts 等字段。
- `build_command(params, run_id)` 已能构造 v1 batch/ui 命令并加 `--no-watch`；batch 侧底层已支持 `--version-cover`/`--no-export`/`--export-dir`/`--export-timeout`/`--retries`/`--delay`（阶段1/既有）。
- `status.select_episodes`/`derive_draft_name`/`pid_state` 已具备选剧、UI 草稿名派生、进程存活判断能力。
- `pipeline/cleanup/manifest.py`：`record(workdir, path, scope, ..., run_id="", owner=None)`，`run_id` 默认取 `basename(workdir)`。子 workdir 命名为 `jobs/<child_run_id>/` 时，账本 `run_id` 自动正确。
- 契约允许每个 `versions[i].cover_fallback` 独立，但底层（`batch_runner.py:792`、`ui_pipeline.py:617`）只接受一个全局 `--cover-fallback` → 触发 D9。
- `ui_pipeline.py` 的 `step_export`/`_export_extra_profiles` 当前不接受 `--export-dir`/`--export-timeout`/`--retries`（只用 `presets.json` 默认），但契约对 `mode=ui` 作业允许填这些字段 → 触发 D10。
- 既有失败：`tests/test_manual_clean_gates.py` 闸3.4（BASE=`608a227` 未登记基线提交的 11 个文件），用户决定推迟到阶段3 处理；全量 pytest 预期仅此 1 红，需人工识别为非本次引入。

## 已锁决策（本阶段不再变更）
- **D1**：父批次只支持单一剪辑模式（不能 batch/ui 混批）。
- **D2**：选择顺序即执行顺序；全程禁止子任务并发（任一时刻活跃子进程 ≤1）。
- **D3**：每剧完整独立参数；`defaults` 仅在 dry-run/start 时显式复制进各 job，不做隐式继承或运行时回填。
- **D4**：首组和每个克隆版都有独立封面输入（底层 `cover_image` 显式透传已支持，阶段1 完成）。
- **D5**：子任务失败默认继续下一剧；停止停止整批（含 queued 未启动的子任务标 `stopped`+`not_started`）。
- **D6**：重跑创建全新父子执行（新 `run_id`），不覆盖旧历史；`scope=failed` 只选失败/停止的剧；记 `rerun_of`。
- **D7**：每剧独立清理账本；父清理只通过子账本汇总，父账本不重复拥有子草稿/成品（避免双重清理）。
- **D8**：不改 watcher。
- **D9**（本轮新锁）：同一剧内多个克隆版 `cover_fallback` 不一致时，dry-run/start **直接报错**（可定位到 `jobs[i].versions`），绝不静默改值，不扩展底层。
- **D10**（本轮新锁）：扩展 `ui_pipeline` 支持 `--export-dir`/`--export-timeout`/`--retries`，透传到基础版与各克隆版导出（含 rebase 克隆链路）。

## Functional Requirements
- **FR-1**：`normalize` 识别 v2（`schema_version==2` 或含 `jobs`），调用 `validate_v2_request` 做结构校验后，执行运行时物化：路径白名单校验、选集解析、默认预设解析（`versions[0].profile` 为空 → 取 `presets.json` 的 `default_preset_profile` 归一化）、封面文件存在性校验、UI 草稿名派生、命令预览构造；任一失败抛含 `job_index`/`field` 的可定位错误。D9 校验在物化阶段执行。
- **FR-2**：`/api/preview` 对 v2 返回 dry-run 汇总（每剧：选集数、版本计划、封面来源计划、导出份数、命令预览、defaults 复制结果），不创建任何目录/历史/日志/进程。
- **FR-3**：`/api/run/start` 对 v2 创建父批次（`batch_run_id=<ts>-b<hex>`）+ 全部 pending 子任务快照，只入队启动；父 workdir `WORK_ROOT/<batch_run_id>/`，父日志 `LOG_DIR/<batch_run_id>.log`，父状态 `batch_state.json` 原子写入。
- **FR-4**：每个子任务独立 `child_run_id=<batch_run_id>-j<NN>`（两位序号），子 workdir `WORK_ROOT/<batch_run_id>/jobs/<child_run_id>/`，子日志 `LOG_DIR/<child_run_id>.log`，子账本 `子workdir/cleanup_manifest.json`（`run_id`=child_run_id，并补 `parent_run_id`/`job_id`/`sequence`）。
- **FR-5**：父调度串行循环：取 sequence → 启动一个子进程 → tail 子日志 → 子进程退出后 finalize → 成功记录继续 / 失败默认继续下一剧 → 启动下一剧前检查 `stop_requested`；任一时刻活跃子进程 ≤1。所有标准子命令必须含 `--no-watch`。
- **FR-6**：停止语义：父 `queued`→不启动任何子、全部标 `stopped`+`not_started`；父 `running`→设停止标记 + 终止当前子进程树（按 PID/`command_id` 定向，不得一刀切杀 python.exe），未开始子任务标 `stopped`+`not_started`。三竞态（queued/running/刚退出）都不得启动下一剧。
- **FR-7**：父终态双层 `status/outcome`：`succeeded/all_ok`（全成功）、`succeeded/partial`（有成功有失败）、`failed/all_failed`（全失败或父调度器自身异常）、`stopped/stopped`（用户停止）。
- **FR-8**：父进度公式 `100×(已终态子任务数 + 当前子任务percent/100)/子任务总数`，单调不回退；失败/停止计入已处理但不计成功。
- **FR-9**：`/api/run/current` 与 `/api/events` SSE 返回/推送 v2 父快照 + 嵌套子快照；`/api/runs` 中 v2 父批次只一条顶层记录；`/api/runs/<id>` 返回完整父快照 + 子任务 + 父日志尾部 + 可选子日志尾部。
- **FR-10**：重跑 `/api/runs/<id>/rerun` 对 v2 支持 `scope:"all"`/`"failed"`，创建新父子 id，记 `rerun_of`；`failed` 只选原批次中 `failed`/`stopped` 的剧。
- **FR-11**：清理：父批次清理逐个调用子任务清理；`_console_draft_references` 兼容新旧账本嵌套目录扫描（能发现 `WORK_ROOT/<batch>/jobs/<child>/cleanup_manifest.json`）；protected roots 含所有子任务 `series_dir`。
- **FR-12**：单活动任务门禁：v1/v2/仅导出互相不能并发，沿用现有「有活动任务即拒绝」。
- **FR-13**：重启对账：Console 重启时按父记录找当前子 PID，活进程续 tail，死进程按日志末行/退出证据对账，无法确认的保守标 `failed`；不得误杀其他进程。
- **FR-14**：v1 兼容：无 `schema_version` 或 `=1` 的请求走原单剧链路，外部响应（字段名/结构）完全不变；v1/v2 历史混合读取不报错。
- **FR-15**：UI 链路透传导出参数（D10）：`ui_pipeline` 新增 `--export-dir`/`--export-timeout`/`--retries`，基础版 `step_export` 与各克隆版 rebase 导出均使用同一作业配置。

## Non-Functional Requirements
- **NFR-1**：可测试性——调度核心（顺序/不并发/失败续跑/停止/进度）可用假子进程驱动，不依赖真实剪映。
- **NFR-2**：透明性——重启/停止必须按端口/命令/PID 定向操作，不得一刀切 `taskkill python.exe`；操作结果透明报告。
- **NFR-3**：不回归——阶段0（43 契约用例）、阶段1（21 逐版本用例）、既有 v1 用例全绿；全量仅允许闸3.4 既有 1 红。
- **NFR-4**：提交纯净——仅提交本阶段涉及文件，提交前确认工作区无其他会话半成品。

## Constraints
- **Technical**：Windows PowerShell5；不支持 `&&`/heredoc；脚本式测试（`sys.exit`）必须由 conftest 路由到子进程，全量用 `python -m pytest -q`，单跑用 `python tests/xxx.py`，不得直接 `pytest 文件名` 点名脚本式测试。
- **Business**：不得启停剪映/watcher；不得运行真实导出；不得改 D 盘短剧数据；不得改 `presets.json`；修改代码后不得擅自重启 Console，重启时机由用户决定（本轮用户已授权「改完重启」）。
- **Dependencies**：阶段0 契约、阶段1 单剧逐版本能力已完成并提交（HEAD=`87c7206`）。

## Assumptions
- `presets.json` 始终配置了 `default_preset_profile`（用于解析 `versions[0].profile` 为空的首组）；若未配置且首组为空、又无克隆版，按 v1「无预设」行为（不传 `--profile`）。
- 子进程日志行格式与现有 v1 一致（`step 1/8`、`✅`、`串行导出 i/n`、错误行等），`_handle_line` 可复用。
- 父批次期间 worker 线程独占，v1 的 `export_only` 并发分支不受 v2 影响（v2 不走 `_execute_export_only`）。

## Open Questions
- 无（D1–D10 已锁定）。

## Acceptance Criteria

### AC-1：两剧标准串流按序执行
- **Type**: `rule`
- **Given**: v2 batch 请求含 2 个 job
- **When**: 启动批次到全部完成
- **Then**: 两个子进程按 job 顺序先后启动，任一时刻活跃子进程数 ≤1，二者 run_id/workdir/log/manifest 路径均不同
- **Pass Condition**: 假子进程记录的启动顺序 = jobs 顺序，且无时间重叠
- **Evidence**: `tests/test_batch_v2_scheduling.py` 对应用例通过

### AC-2：两剧 UI 按序执行
- **Type**: `rule`
- **Given**: v2 ui 请求含 2 个 job
- **When**: 启动批次到全部完成
- **Then**: 两个 UI 子进程按序执行，路径独立，命令含 `--no-watch`，D10 的导出参数按作业透传
- **Pass Condition**: 启动顺序正确 + UI 命令含 `--no-watch` 且 `--export-dir/--export-timeout/--retries` 来自该作业
- **Evidence**: 调度测试 + ui_pipeline 参数透传测试通过

### AC-3：首剧失败续跑第二剧
- **Type**: `rule`
- **Given**: v2 batch 2 剧，第 1 剧子进程退出码非 0
- **When**: 批次执行
- **Then**: 第 2 剧仍被启动并完成；父终态 `status=succeeded`/`outcome=partial`（若第 2 剧成功）
- **Pass Condition**: 第 2 剧被启动；父 outcome=partial
- **Evidence**: 调度测试通过

### AC-4：停止不启动后续剧（三竞态）
- **Type**: `rule`
- **Given**: v2 batch 多剧，分别在父 queued / 某剧 running / 某剧刚退出瞬间请求停止
- **When**: 停止生效
- **Then**: 未开始的子任务全部 `stopped`+`not_started`，无任何后续子进程被启动
- **Pass Condition**: 三种竞态下后续剧均未 spawn
- **Evidence**: 调度测试三竞态用例通过

### AC-5：每剧日志与账本独立
- **Type**: `rule`
- **Given**: v2 batch 完成 2 剧
- **Then**: 存在 `LOG_DIR/<batch>.log`、`LOG_DIR/<batch>-j01.log`、`LOG_DIR/<batch>-j02.log` 三个不同文件；子账本在各子 workdir 下且 `run_id`=child_run_id
- **Pass Condition**: 路径文件存在且 run_id 正确
- **Evidence**: 调度测试断言

### AC-6：父进度单调不回退
- **Type**: `rule`
- **Given**: v2 batch 执行中（含子任务失败）
- **When**: 采样父 percent 序列
- **Then**: 序列单调非降；终态 = 100
- **Pass Condition**: `all(p[i]<=p[i+1])` 且终值 100
- **Evidence**: 调度测试断言

### AC-7：历史一条顶层 + v1/v2 混合读取
- **Type**: `rule`
- **Given**: 先跑 v1 单剧、再跑 v2 批次
- **When**: 调 `/api/runs`
- **Then**: v2 父批次只占一条顶层记录（子任务嵌套不重复）；v1 记录不变；混合读取不抛错
- **Pass Condition**: runs 列表长度与结构正确
- **Evidence**: 调度测试 + 回归测试通过

### AC-8：所有标准子命令含 --no-watch
- **Type**: `rule`
- **Given**: 任意 v2 batch/ui 作业
- **When**: 构造子命令
- **Then**: 子命令列表含 `"--no-watch"`
- **Pass Condition**: 命令构造断言
- **Evidence**: 命令构造测试通过

### AC-9：fallback 不一致报错（D9）
- **Type**: `rule`
- **Given**: v2 job 含两个克隆版，`cover_fallback` 一为 source 一为 abort
- **When**: preview 或 start
- **Then**: 抛含 `job_index`/`field=jobs[i].versions` 的可定位错误，不创建目录/进程
- **Pass Condition**: 错误类型正确且无副作用
- **Evidence**: 新增测试通过

### AC-10：UI 导出参数透传（D10）
- **Type**: `rule`
- **Given**: ui_pipeline 调用带 `--export-dir X --export-timeout 90 --retries 3`
- **When**: 基础版导出与克隆版导出
- **Then**: 基础版 `step_export` 与各克隆 rebase 导出均使用这些参数（导出路径在 X 下、超时 90s、重试 3）
- **Pass Condition**: 命令构造/调用参数断言
- **Evidence**: 新增 `tests/test_ui_export_params.py` 通过

### AC-11：单活动任务门禁
- **Type**: `rule`
- **Given**: 已有活动任务（v1 或 v2）
- **When**: 再发起 v2/v1/仅导出
- **Then**: 拒绝并返回「已有活动任务」错误
- **Pass Condition**: start 返回 409/错误
- **Evidence**: 回归测试通过

### AC-12：重启对账不丢状态不误杀
- **Type**: `rule`
- **Given**: v2 批次 running 时 Console 进程重启
- **When**: 新进程启动后 `reconcile`
- **Then**: 活子进程被续 tail（同 PID），死子进程按证据标终态；不 kill 无关进程
- **Pass Condition**: 对账后状态与实际进程一致
- **Evidence**: 对账测试（或最小化单测）通过

### AC-13：dry-run 无副作用
- **Type**: `rule`
- **Given**: v2 preview 请求
- **When**: 完成后
- **Then**: `WORK_ROOT`/`LOG_DIR` 下无新建的批次目录/日志，`runs.jsonl` 无新记录，无子进程
- **Pass Condition**: 前后文件系统快照一致
- **Evidence**: 测试断言

### AC-14：v1 完全不回归
- **Type**: `rule`
- **Given**: 任意既有 v1 请求
- **When**: preview/start/current/runs/stop/rerun/clean
- **Then**: 响应字段与行为与阶段1 完全一致
- **Pass Condition**: 既有 v1 测试全绿
- **Evidence**: 全量 `python -m pytest -q`（除闸3.4 既有红）通过

### AC-15：调度器自身异常不致死
- **Type**: `rubric`
- **Dimension**: 健壮性——spawn 失败、子进程异常退出、日志解析异常时父调度线程存活并正确标终态
- **Scale**: 1-5
- **Anchors**: 1 = 异常导致 worker 线程死亡或状态卡死；3 = 异常被捕获但终态/进度错误；5 = 异常被捕获，当前子标失败，批次继续或正确收敛，无残留锁
- **Pass Threshold**: >= 4
- **Evidence**: 异常注入测试 + 代码走查
