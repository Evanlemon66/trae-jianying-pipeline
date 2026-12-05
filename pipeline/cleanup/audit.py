"""清理计划与执行审计：JSONL 只追加，不修改 watcher 状态。"""
from __future__ import annotations

import json
import os
import time


def default_path() -> str:
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(repo, "pipeline_ui", "_console", "cleanup_audit.jsonl")


def write(path: str, *, action: str, policy: str = "", items=(),
          result=None, blocked=()) -> str:
    path = path or default_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    rec = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "action": action,
        "policy": policy or None,
        "items": [a.to_dict() if hasattr(a, "to_dict") else dict(a) for a in items],
        "blocked": list(blocked),
        "result": result or {},
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path
