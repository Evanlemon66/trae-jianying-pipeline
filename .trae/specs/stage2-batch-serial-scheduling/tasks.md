# 阶段2：Console v2 多剧父子串行调度 — 实现计划

> 关联 spec：[`spec.md`](file:///d:/剪映5.9/剪映5.9版+jianying-skill/国内用户下载这个（trae+skill）/trae-jianying-skill/.trae/specs/stage2-batch-serial-scheduling/spec.md)
> 执行约束：严格按依赖顺序；每完成一项自测其 TR；全部完成后跑全量回归，再提交，再按授权重启 Console，最后停等用户确认进阶段3。

## Task 1：ui_pipeline 支持 --export-dir / --export-timeout / --retries（D10）
- **Status**: `pending`
- **Priority**: high
- **Depends On**: None
- **Description**:
  - `run_pipeline_ui` 签名加 `export_dir=None, export_timeout=None, export_retries=None`。
  - `step_kwargs('export', ...)` 透传这三项；`step_export` 接受并用 `export_dir` 改写 `output_path`（沿用 `export_mp4_path` 约定：`<export_dir>/<draft>/<draft>.mp4`），用 `export_timeout` 覆盖 `_step_timeout`，用 `export_retries` 控制导出重试。
  - `_export_extra_profiles` 加同名参数，rebase 命令按条件加 `--export-dir`/`--export-timeout`/`--retries`（需先确认 `rebase_presets.py` 是否支持；若不支持则在本任务一并补 argparse 透传）。
  - argparse 加三个 flag；main 解析并打印。
- **Acceptance Criteria Addressed**: AC-10, AC-2
- **Test Requirements**:
  - `rule` TR-1.1: `step_export` 在 `export_dir` 给定时，`output_path` 位于该目录下；命令行/调用参数含 timeout 与 retries。证据：新增 `tests/test_ui_export_params.py`。
  - `rule` TR-1.2: `_export_extra_profiles` 构造的 rebase 命令含 `--export-dir/--export-timeout/--retries`（值来自作业）；`do_export=False` 时仍可传但不产物。证据：同测试文件 monkeypatch subprocess.run。
  - `rule` TR-1.3: 不给定时行为与现状完全一致（不传 flag，用 presets.json 默认）——不回归。证据：既有 ui_pipeline 相关测试仍绿。
- **Notes**: 先读 `rebase_presets.py` argparse 确认是否需同步扩展；不得改 `presets.json`。

## Task 2：runner.py v2 normalize 运行时物化 + D9 校验
- **Status**: `pending`
- **Priority**: high
- **Depends On**: None（可与 Task1 并行，但同改文件不冲突——Task1 改 ui_pipeline，Task2 改 runner）
- **Description**:
  - 新增 `_normalize_v2(payload)`：先 `validate_v2_request`，再逐 job 物化：路径白名单（`paths.check`）、`select_episodes` 解析选集、解析默认预设（`versions[0].profile` 空 → `presets.json` 的 `default_preset_profile` 经 `_norm_profile_name` 归一）、封面文件存在性校验、UI 模式 `derive_draft_name` 派生草稿名、克隆版 fallback 一致性校验（D9：同 job 的 `versions[1:].cover_fallback` 必须全等，否则抛 `BatchContractError(code="inconsistent_cover_fallback", job_index=i, field="jobs[i].versions")`——注意：此 code 是 Console 运行时错误，不进阶段0 冻结的契约错误码表，作为 ValueError 子类或独立异常由 app 层转 400）。
  - 把 `normalize()` 中的 v2 分支从「抛 UnsupportedBatchContract」改为「返回物化后的 v2 契约对象」（结构：`{schema_version:2, mode, defaults, jobs:[物化job...]}`）。
  - 物化 job 须含命令预览所需全部字段（mode/series_dir/selection 解析结果/cut/draft_prefix/profiles/cover_image/cover_fallback/version_covers/export/ui）。
- **Acceptance Criteria Addressed**: AC-9, AC-13（dry-run 校验部分）, AC-1
- **Test Requirements**:
  - `rule` TR-2.1: 合法 v2 batch/ui payload 物化成功，profiles 首项空时被解析为默认预设名。证据：新增 `tests/test_batch_v2_normalize.py`。
  - `rule` TR-2.2: 克隆版 fallback 不一致 → 抛可定位异常（含 job_index），且不创建任何目录/进程。证据：同测试文件。
  - `rule` TR-2.3: v1 payload 仍走原 `_normalize_v1` 路径，返回结构不变。证据：既有 runner 测试绿。
- **Notes**: D9 异常类型需与 app.py 400 转换对齐；不得修改 `batch_contract.py` 错误码表。

## Task 3：runner.py 父批次数据模型 + start 创建父子快照
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 2
- **Description**:
  - 父 run 数据模型：`{id, schema_version:2, kind:"batch", mode, status, outcome, stop_requested, current_job_id, params, jobs:[...], workdir, log_path, progress, queued_at, started_at, ended_at, rerun_of?}`。
  - 子 job 模型（嵌套在父 `jobs[]`）：`{sequence, job_id, parent_run_id, title, series_dir, status, not_started, percent, stage, versions, workdir, log_path, cleanup_manifest_path, draft_name, artifact, accounts, account_total, account_index, error_class, error_line, exit_code, started_at, ended_at, cmd, ...live fields}`。
  - `start()` 识别 v2 → 生成 `batch_run_id`（`<ts>-b<hex4>`）、父 workdir/log；为每个 job 生成 `child_run_id`（`<batch>-j<NN>` 两位序号）、子 workdir `WORK_ROOT/<batch>/jobs/<child>/`、子 log；构造子命令预览（复用 `build_command`，传入物化 job 转成的 v1 params + child_run_id）；全部 job 初始 `queued`/`not_started`；`_enqueue` 父 run。
  - `_record` 需支持父 run（含嵌套 jobs）持久化；`_load_latest`/`history` 对 v2 父只取一条顶层（按父 id 去重）。
- **Acceptance Criteria Addressed**: AC-5, AC-7
- **Test Requirements**:
  - `rule` TR-3.1: start 后父/子 run_id、workdir、log 路径均符合命名契约且互不相同；runs.jsonl 只追加一条父记录（含嵌套 jobs）。证据：新增测试。
  - `rule` TR-3.2: 子命令预览含 `--workdir <子workdir>` 与 `--no-watch`；batch 子命令含 `--version-cover`（若有克隆封面）。证据：命令构造断言。

## Task 4：runner.py 父串行调度循环（顺序/不并发/失败续跑/进度）
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 3
- **Description**:
  - 新增 `_execute_batch_parent(run)`（在 `_execute` 中按 `run.get("schema_version")==2` 分派）。
  - 循环：遍历 `run["jobs"]`，启动前检查 `self._stop_requested`/`run["stop_requested"]`→跳过标 stopped；否则 spawn 子进程（写子 log 文件，`self._proc=child_proc` 加锁），tail 子日志行喂给 `_handle_line(child_job, line)`（复用现有解析，目标改为子 job dict）；子退出后 finalize 子状态（成功/失败），更新父进度（公式，单调），持久化父快照；继续下一剧。
  - 确保任一时刻 `self._proc` 只指向当前子进程，子进程退出后才进入下一剧（不并发）。
  - 父终态计算（FR-7）在循环结束后。
- **Acceptance Criteria Addressed**: AC-1, AC-3, AC-6, AC-8
- **Test Requirements**:
  - `rule` TR-4.1: 假子进程记录启动顺序 = jobs 顺序，无时间重叠（活跃子进程数 ≤1）。证据：`tests/test_batch_v2_scheduling.py`。
  - `rule` TR-4.2: 首剧失败（退出码≠0）→ 第二剧仍启动；父 outcome=partial。证据：同测试文件。
  - `rule` TR-4.3: 父 percent 采样序列单调非降，终态 100。证据：同测试文件。
  - `rule` TR-4.4: 每个子命令含 `--no-watch`。证据：命令断言。

## Task 5：runner.py 停止三竞态 + 父终态收敛
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 4
- **Description**:
  - 扩展 `stop()`：v2 父 run 时，设 `run["stop_requested"]=True`；若父 `queued`（worker 未取）→ 标记全部子 stopped+not_started 并终态 stopped；若 `running` → 终止当前 `self._proc` 进程树（按 PID 定向 `taskkill /PID /T`，不得杀 python.exe 全量）；循环内每次启动前检查停止标记。
  - 三竞态覆盖：queued 时停、running 某剧中停、某剧刚退出（rc 已知但下一剧未 spawn）时停——都不得启动下一剧。
  - 父终态：stopped → status/outcome 均 stopped。
- **Acceptance Criteria Addressed**: AC-4, AC-7（终态）
- **Test Requirements**:
  - `rule` TR-5.1: 三竞态各自注入停止，断言后续子任务未 spawn、状态为 stopped+not_started。证据：调度测试。
  - `rule` TR-5.2: 停止后父终态 status=stopped/outcome=stopped。证据：同。

## Task 6：runner.py snapshot/SSE 聚合 + 重启对账
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 4, Task 5
- **Description**:
  - `snapshot()`：v2 父返回 `{run: 父快照(含 jobs[]), queue, pending}`；子 job 的 `_` 前缀 live 字段在下发前剥离（或保留，前端忽略），但 `pid` 要透出。
  - `_broadcast` 保持每 1s 推送；v2 父进度在 SSE 中可见。
  - `reconcile()`（启动时）：扫描活动父 run → 找当前子 PID → `pid_state` 判断活/死 → 活则续 tail（需能在新进程 attach 到子进程输出；若无法 attach 则保守标失败并记录），死则按子日志末行/退出证据对账，无法确认标 failed。不得误杀。
- **Acceptance Criteria Addressed**: AC-12, AC-7（current/SSE）
- **Test Requirements**:
  - `rule` TR-6.1: snapshot 对 v2 返回嵌套子快照且父只一条；pid 透出正确。证据：单测。
  - `rule` TR-6.2: 对账：模拟活 PID → 状态保持 running；模拟死 PID + 成功日志 → 标 succeeded；死 PID 无证据 → 标 failed。证据：对账单测（用 monkeypatch pid_state）。

## Task 7：清理嵌套账本扫描 + 子账本补 parent 标识
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 4
- **Description**:
  - 子 finalize 后：加载子 workdir 下 `cleanup_manifest.json`，注入 `parent_run_id`/`job_id`/`sequence` 后原子回写（满足 D7 的可追溯性）。
  - `_console_draft_references`：当前只扫 `WORK_ROOT` 一层 `*/cleanup_manifest.json`；扩展为也扫 `WORK_ROOT/*/jobs/*/cleanup_manifest.json`（嵌套子账本），兼容新旧目录。
  - 父批次清理（`clean_run` 对 v2）：逐个调用子任务清理（走子账本），父账本不重复拥有子草稿/成品；protected roots 含所有子 `series_dir`。
- **Acceptance Criteria Addressed**: AC-5（账本 run_id）, AC-11（清理安全）
- **Test Requirements**:
  - `rule` TR-7.1: 子 finalize 后子账本含 `parent_run_id`/`job_id`/`sequence`，`run_id`=child_run_id。证据：单测。
  - `rule` TR-7.2: `_console_draft_references` 能发现嵌套 `jobs/<child>/cleanup_manifest.json`。证据：构造临时目录单测。
  - `rule` TR-7.3: 父清理不双重删除子草稿（子 series_dir 在 protected roots）。证据：清理回归。

## Task 8：app.py 全路由 v2 兼容
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 2–Task 7
- **Description**:
  - `/api/preview`：v2 → 调 `runner.preview`（dry-run 汇总），不创建目录/进程；v1 不变。
  - `/api/run/start`：v2 → `runner.start` 创建父批次；409 门禁沿用；400 错误转换含 v2 错误码。
  - `/api/run/current`、`/api/events`：v2 父+嵌套子快照。
  - `/api/runs`：v2 父一条顶层；`/api/runs/<id>`：完整父+子+父日志尾+可选子日志尾（`?child=<job_id>` 或 `?child_log=true`）。
  - `/api/run/stop`：v2 停整批。
  - `/api/runs/<id>/clean`、`/api/runs/<id>/logs/<kind>`：v2 兼容。
  - 所有路由：无 `schema_version` 或 `=1` → 原逻辑。
- **Acceptance Criteria Addressed**: AC-2, AC-7, AC-11, AC-13, AC-14
- **Test Requirements**:
  - `rule` TR-8.1: `/api/preview` v2 返回汇总且无文件系统副作用。证据：基于 TestClient 的测试（若现有测试基础设施支持）或 runner.preview 单测。
  - `rule` TR-8.2: `/api/runs` v2 父一条顶层；`/api/runs/<id>` 含嵌套 jobs。证据：同上。
  - `rule` TR-8.3: v1 各路由响应字段不变。证据：既有 app 测试绿。

## Task 9：v2 重跑 scope（all/failed）
- **Status**: `pending`
- **Priority**: medium
- **Depends On**: Task 8
- **Description**:
  - `/api/runs/<id>/rerun`：v2 父 → 读原父快照，`scope=all` 取全部 job，`scope=failed` 取 `failed`/`stopped` 的 job；用原 job 的物化参数重建新 v2 payload；创建新父子 id，记 `rerun_of=<原父id>`；入队。
  - 失败/停止剧的参数原样复用（不重新解析选集，避免选集范围变化）。
- **Acceptance Criteria Addressed**: AC-7（rerun）
- **Test Requirements**:
  - `rule` TR-9.1: `scope=failed` 只重跑 failed/stopped 剧，新父 id 不同，`rerun_of` 正确。证据：单测。
  - `rule` TR-9.2: `scope=all` 重跑全部。证据：同。

## Task 10：测试套件补齐 + 全量回归
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 1–Task 9
- **Description**:
  - 汇总新增测试：`test_ui_export_params.py`、`test_batch_v2_normalize.py`、`test_batch_v2_scheduling.py`（顺序/不并发/失败续跑/停止三竞态/进度/路径独立/历史一条/异常不死）、对账单测、清理嵌套单测。
  - 跑 `python -m pytest -q` 全量；预期仅闸3.4 既有 1 红（`test_manual_clean_gates.py`，基线引入，推迟阶段3）。若出现其他红，定性是否本次引入并修复。
  - 单跑脚本式测试用 `python tests/xxx.py`，绝不 `pytest 文件名` 点名。
- **Acceptance Criteria Addressed**: AC-1–AC-15, NFR-3
- **Test Requirements**:
  - `rule` TR-10.1: 全量 pytest 除闸3.4 外全绿；闸3.4 红需人工确认与本次无关（diff 白名单差集仍为基线 11 文件）。
  - `rubric` TR-10.2: 异常健壮性（AC-15）——给父调度注入 spawn 失败/日志解析异常，断言 worker 不死、当前子标失败、批次收敛。scale 1-5；threshold ≥4；证据：异常注入测试 + 走查。

## Task 11：提交 + 定向重启 Console
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 10
- **Description**:
  - `git status --short` 确认仅本阶段文件变更；`git add` 仅这些文件；提交用多个 `-m`（不用 heredoc，PowerShell5 限制）。
  - 定向重启 Console：先定位 `app.py` 进程（PID 55040 或重新按端口/命令行定位），`taskkill /PID <pid> /T`（定向，不杀 python.exe 全量）；确认端口释放；启动新 `python app.py`（后台），记录 command_id/PID/端口；健康探测（`/api/health` 或端口监听）确认；透明报告。
  - 停等用户确认，不进阶段3。
- **Acceptance Criteria Addressed**: NFR-2, NFR-4
- **Test Requirements**:
  - `rule` TR-11.1: 提交 diff 仅含本阶段文件（`git show --stat HEAD` 核对）。
  - `rule` TR-11.2: 重启后 Console 端口监听 + 健康探测通过；新 PID 与旧 PID 不同；无 python.exe 被误杀（剪映/watcher 进程仍在）。
