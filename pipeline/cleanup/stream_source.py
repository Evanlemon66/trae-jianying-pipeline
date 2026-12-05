"""串流链路（batch_runner / pipeline）的产物发现适配器。

读 stream_manifest 清单里登记的路径，映射到 scope：
  jycache_dir / workdir → intermediate
  export_file / export_dir → artifact
  draft_dir → draft
无清单时返回空（串流清理的权威入口仍是 stream_manifest clean / manual_clean，
本适配器只负责把已知路径纳入统一引擎的 plan/apply）。
"""
from __future__ import annotations

import os
import sys

from .engine import Artifact
from . import manifest

_HERE = os.path.dirname(os.path.abspath(__file__))
_PIPELINE_DIR = os.path.dirname(_HERE)
if _PIPELINE_DIR not in sys.path:
    sys.path.insert(0, _PIPELINE_DIR)

try:
    import stream_manifest as sm  # noqa: E402
except Exception:  # pragma: no cover - 清单模块不可用时退化为空
    sm = None


def _paths(draft_name: str) -> dict:
    if sm is None:
        return {}
    data = sm._all_manifests().get(draft_name)
    if not data:
        return {}
    return ((data[1].get("paths") or {}) if isinstance(data, tuple)
            else (data.get("paths") or {}))


def roots(draft_name: str) -> list:
    """清单声明的可清理边界；源剧集目录绝不纳入。"""
    paths = _paths(draft_name)
    out = [os.path.abspath(paths[k]) for k in
           ("jycache_dir", "workdir", "export_file", "export_dir", "draft_dir")
           if paths.get(k)]
    workdir = paths.get("workdir")
    if workdir:
        out.extend(os.path.abspath(it["path"]) for it in manifest.items(workdir)
                   if it.get("path"))
    return list(dict.fromkeys(out))


def protected_roots(draft_name: str) -> list:
    source = _paths(draft_name).get("source_dir")
    return [os.path.abspath(source)] if source else []


def discover(draft_name: str) -> list:
    arts: list[Artifact] = []
    paths = _paths(draft_name)
    declared: set[str] = set()
    workdir = paths.get("workdir") or ""
    # 新 Console 串流任务的轻量账本优先；watcher 没有账本时仍只读 stream_manifest。
    if workdir:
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
                draft=it.get("draft") or draft_name, owner=it.get("owner") or {},
                size=int(it.get("size") or 0), mtime=it.get("mtime"), hash=it.get("hash")))
    mapping = {
        "jycache_dir": "intermediate", "workdir": "intermediate",
        "export_file": "artifact", "export_dir": "artifact", "draft_dir": "draft",
    }
    for key, scope in mapping.items():
        p = paths.get(key)
        if p and os.path.exists(p) and os.path.normcase(os.path.abspath(p)) not in declared:
            arts.append(Artifact(os.path.abspath(p), scope,
                                 reason=f"stream_manifest.{key}", source="stream_manifest",
                                 draft=draft_name))
    return arts
