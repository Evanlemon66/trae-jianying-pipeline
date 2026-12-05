"""清理范围（scope）定义。

- log:          日志文件（console log、run-*.log、export_child_*.log）
- intermediate: 中间产物（demucs 音频、__jycache__、截图、timings）
- state:        状态文件（_state.json、_batch_state.json，影响断点续跑）
- artifact:     成品（mp4、封面、progress 心跳）
- draft:        草稿目录
- task:         Console 运行记录行 / 外部墓碑

默认只清 log + intermediate；state / artifact / draft 必须显式 opt-in。
"""

LOG = "log"
INTERMEDIATE = "intermediate"
STATE = "state"
ARTIFACT = "artifact"
DRAFT = "draft"
TASK = "task"

ALL = (LOG, INTERMEDIATE, STATE, ARTIFACT, DRAFT, TASK)
DEFAULT_SCOPES = (LOG, INTERMEDIATE)
DANGEROUS_SCOPES = (ARTIFACT, DRAFT, STATE)
