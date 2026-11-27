"""UI 自动剪辑链路的产物发现适配器。

优先读 workdir/cleanup_manifest.json（流水线登记）；无清单时按文件名启发式分类。
覆盖：workdir 内所有文件 + pipeline_ui/logs/export_child_*.log。
"""
from __future__ import annotations

import os
import sys

from . import manifest
from .engine import Artifact

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(os.path.dirname(_HERE))  # 仓库根
_EXPORT_LOG_DIR = os.path.join(_REPO, "pipeline_ui", "logs")


def discover(workdir: str) -> list:
    arts: list[Artifact] = []
    declared: set[str] = set()
    # 1) manifest 登记的（最权威）
    for it in manifest.items(workdir):
        raw = it.get("path") or ""
        if not raw:
            continue
        p = os.path.abspath(raw)
        declared.add(os.path.normcase(p))
        arts.append(Artifact(
            p, it.get("scope", ""), reason=it.get("reason", ""),
            source=it.get("source") or "manifest", safe=bool(it.get("safe", True)),
            run_id=it.get("run_id") or "", attempt=int(it.get("attempt") or 1),
            draft=it.get("draft") or "", owner=it.get("owner") or {},
            size=int(it.get("size") or 0), mtime=it.get("mtime"), hash=it.get("hash")))
    # 2) workdir 启发式（未登记的）
    if os.path.isdir(workdir):
        for name in os.listdir(workdir):
            p = os.path.join(workdir, name)
            if os.path.normcase(p) in declared:
                continue
            lower = name.lower()
            if lower == manifest.MANIFEST_NAME:
                continue
            # 状态文件：UI 用 _state.json，串流用 _batch_state.json / _run.json，v2 父批次用 batch_state.json
            if lower in ("_state.json", "_batch_state.json", "_run.json", "batch_state.json"):
                sc = "state"
            elif lower in ("_timings.jsonl",):
                sc = "intermediate"
            elif lower.endswith(".mp4"):
                sc = "artifact"
            elif lower.endswith((".png", ".jpg", ".jpeg")):
                sc = "intermediate"
            elif lower.endswith(".log"):
                sc = "log"
            else:
                sc = "intermediate"
            arts.append(Artifact(p, sc, reason="heuristic", source="ui_workdir"))
    # 3) export 子进程日志（在 workdir 外）—— 单独提供，不随单 run 清理
    return arts


def discover_export_logs() -> list:
    """pipeline_ui/logs/export_child_*.log：全局 UI 导出日志，不归属单个 run。"""
    arts: list[Artifact] = []
    if os.path.isdir(_EXPORT_LOG_DIR):
        for name in os.listdir(_EXPORT_LOG_DIR):
            if not name.startswith("export_child_") or not name.endswith(".log"):
                continue
            p = os.path.join(_EXPORT_LOG_DIR, name)
            arts.append(Artifact(p, "log", reason="export child log",
                                 source="ui_export_log"))
    return arts
