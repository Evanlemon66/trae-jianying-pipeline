"""cleanup_manifest.json v2：按任务登记产物，兼容只读 v1 清单。"""
from __future__ import annotations

import hashlib
import json
import os

MANIFEST_NAME = "cleanup_manifest.json"
VERSION = 2
_HASH_MAX = 1024 * 1024


def manifest_path(workdir: str) -> str:
    return os.path.join(workdir, MANIFEST_NAME)


def _normalize_item(it: dict) -> dict:
    """v1 只在内存补默认字段；load() 不回写历史文件。"""
    out = dict(it)
    out.setdefault("reason", "")
    out.setdefault("owner", {})
    out.setdefault("size", 0)
    out.setdefault("mtime", None)
    out.setdefault("hash", None)
    out.setdefault("safe", True)
    out.setdefault("source", "ledger")
    out.setdefault("run_id", "")
    out.setdefault("attempt", 1)
    out.setdefault("draft", "")
    return out


def load(workdir: str) -> dict:
    p = manifest_path(workdir)
    if not os.path.isfile(p):
        return {"version": VERSION, "items": []}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data["version"] = int(data.get("version") or 1)
            data["items"] = [_normalize_item(it) for it in data["items"]
                             if isinstance(it, dict) and it.get("path")]
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"version": VERSION, "items": []}


def _metadata(path: str, scope: str) -> dict:
    out = {"size": 0, "mtime": None, "hash": None}
    try:
        st = os.stat(path)
        out["mtime"] = st.st_mtime
        if os.path.isfile(path):
            out["size"] = st.st_size
            if scope == "state" and st.st_size <= _HASH_MAX:
                h = hashlib.sha256()
                with open(path, "rb") as f:
                    for chunk in iter(lambda: f.read(65536), b""):
                        h.update(chunk)
                out["hash"] = "sha256:" + h.hexdigest()
    except OSError:
        pass
    return out


def record(workdir: str, path: str, scope: str, reason: str = "", *,
           run_id: str = "", attempt: int = 1, draft: str = "",
           series_dir: str = "", owner: dict | None = None,
           safe: bool = True) -> None:
    """幂等登记产物；新调用可补任务归属，旧四参数调用保持兼容。"""
    if not os.path.isabs(path):
        path = os.path.abspath(os.path.join(workdir, path))
    path = os.path.abspath(path)
    run_id = run_id or os.path.basename(os.path.abspath(workdir))
    data = load(workdir)
    data["version"] = VERSION
    data["run_id"] = run_id
    data["attempt"] = int(attempt or 1)
    if series_dir:
        data["series_dir"] = os.path.abspath(series_dir)
    if draft:
        names = data.setdefault("draft_names", [])
        if draft not in names:
            names.append(draft)
    entry = {
        "path": path, "scope": scope, "reason": reason,
        "run_id": run_id, "attempt": int(attempt or 1), "draft": draft,
        "owner": owner or {"kind": "workdir", "ref": run_id},
        "safe": bool(safe), "source": "ledger",
        **_metadata(path, scope),
    }
    norm = os.path.normcase(path)
    for it in data["items"]:
        if os.path.normcase(os.path.abspath(it.get("path", ""))) == norm:
            it.update(entry)
            break
    else:
        data["items"].append(entry)
    os.makedirs(workdir, exist_ok=True)
    p = manifest_path(workdir)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def items(workdir: str) -> list:
    return load(workdir).get("items", [])
