"""统一清理骨架：discover → plan → validate → apply → audit。

默认 dry-run；artifact/draft/state 必须显式选择。validate 的阻断项不能进入删除，
apply 还会复核 realpath、类型、size 与 mtime，避免计划生成后的 TOCTOU 误删。
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from typing import Iterable

from . import scopes as S


@dataclass
class Artifact:
    path: str
    scope: str
    reason: str = ""
    source: str = ""  # manifest / ui_workdir / stream_manifest / heuristic
    safe: bool = True
    run_id: str = ""
    attempt: int = 1
    draft: str = ""
    owner: dict = field(default_factory=dict)
    size: int = 0
    mtime: float | None = None
    hash: str | None = None
    _observed: dict | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {
            "path": self.path, "scope": self.scope, "reason": self.reason,
            "source": self.source, "safe": self.safe,
            "run_id": self.run_id, "attempt": self.attempt, "draft": self.draft,
            "owner": self.owner, "hash": self.hash,
            "size": _size(self.path) if os.path.exists(self.path) else 0,
            "mtime": self.mtime,
        }


def _key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


def _within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([_key(path), _key(root)]) == _key(root)
    except ValueError:
        return False


def _size(path: str) -> int:
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for dp, dirs, fns in os.walk(path):
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(dp, d))]
        for fn in fns:
            try:
                total += os.path.getsize(os.path.join(dp, fn))
            except OSError:
                pass
    return total


def _observe(path: str) -> dict:
    st = os.stat(path)
    return {"realpath": _key(path), "mtime": st.st_mtime_ns,
            "size": _size(path), "is_dir": os.path.isdir(path),
            "is_link": os.path.islink(path)}


def _blocked(a: Artifact, reason: str) -> dict:
    return {"path": a.path, "scope": a.scope, "reason": reason}


def plan(artifacts: Iterable[Artifact], scopes=None, *,
         roots=None) -> tuple[list, list]:
    """按 scope 与 realpath 白名单过滤、去重，并记录删除前复核指纹。"""
    scopes = tuple(S.DEFAULT_SCOPES if scopes is None else scopes)
    roots = [os.path.abspath(r) for r in (roots or []) if r]
    warnings: list[str] = []
    seen: set[str] = set()
    items: list[Artifact] = []
    for a in artifacts:
        if a.scope not in scopes or not os.path.exists(a.path):
            continue
        if roots and not any(_within(a.path, r) for r in roots):
            warnings.append(f"跳过（不在白名单）: {a.path}")
            continue
        key = _key(a.path)
        if key in seen:
            continue
        seen.add(key)
        try:
            a._observed = _observe(a.path)
            a.size = a._observed["size"]
            a.mtime = os.stat(a.path).st_mtime
        except OSError as e:
            warnings.append(f"跳过（无法读取）: {a.path}: {e}")
            continue
        items.append(a)
    return items, warnings


def validate(items: Iterable[Artifact], *, roots=None, protected_roots=None,
             active_check=None, reference_owners=None, require_references=False,
             ignore_references=None, require_owner=False, run_id="",
             attempt=None) -> tuple[list, list]:
    """返回 (可执行项, 阻断项)。任何不确定的引用扫描都保守阻断。"""
    roots = [r for r in (roots or []) if r]
    protected = [r for r in (protected_roots or []) if r]
    ignored = set(ignore_references or ())
    valid, blocked = [], []
    for a in items:
        reason = ""
        if not a.safe:
            reason = "账本或发现层标记为不安全"
        elif roots and not any(_within(a.path, r) for r in roots):
            reason = "不在 realpath 白名单内"
        elif any(_within(a.path, p) or _within(p, a.path) for p in protected):
            reason = "等于、位于或包含受保护源目录"
        elif require_owner and (not a.owner or (run_id and a.run_id != run_id)
                                or (attempt is not None and a.attempt != attempt)):
            reason = "产物不属于当前 run/attempt，失败重置不得删除"
        if not reason and active_check:
            try:
                active = active_check(a)
            except Exception as e:
                active = f"活动状态检查失败: {e}"
            if active:
                reason = str(active) if isinstance(active, str) else "任务或导出锁仍活动"
        if (not reason and require_references and reference_owners is None
                and a.scope in (S.INTERMEDIATE, S.DRAFT)):
            reason = "无法确认草稿引用关系，保守保留"
        if (not reason and reference_owners is not None
                and a.scope in (S.INTERMEDIATE, S.DRAFT)):
            refs = []
            for name, paths in reference_owners.items():
                if name in ignored:
                    continue
                try:
                    if any(_within(ref, a.path) for ref in paths):
                        refs.append(name)
                except (TypeError, ValueError):
                    refs.append(name)
            if refs:
                reason = "仍被其他草稿引用: " + "、".join(sorted(refs)[:3])
        (blocked if reason else valid).append(_blocked(a, reason) if reason else a)
    return valid, blocked


def apply(items, *, dry_run: bool = True, audit_path: str = "",
          audit_policy: str = "", blocked=None) -> dict:
    """执行已校验计划；safe=False 与指纹变化在执行层仍硬阻断。"""
    result = {"deleted": [], "failed": [], "blocked": list(blocked or []), "freed": 0,
              "dry_run": dry_run, "audit_path": ""}
    for a in items:
        if not a.safe:
            result["blocked"].append(_blocked(a, "safe=False"))
            continue
        if not os.path.exists(a.path):
            continue
        try:
            current = _observe(a.path)
        except OSError as e:
            result["failed"].append({"path": a.path, "scope": a.scope,
                                     "error": str(e)})
            continue
        if a._observed and current != a._observed:
            result["blocked"].append(_blocked(a, "计划生成后 size/mtime/类型已变化"))
            continue
        sz = current["size"]
        entry = {"path": a.path, "scope": a.scope, "size": sz}
        if dry_run:
            entry["dry_run"] = True
            result["deleted"].append(entry)
            result["freed"] += sz
            continue
        try:
            if os.path.islink(a.path) or not os.path.isdir(a.path):
                os.remove(a.path)
            else:
                shutil.rmtree(a.path)
            result["deleted"].append(entry)
            result["freed"] += sz
        except OSError as e:
            result["failed"].append({"path": a.path, "scope": a.scope,
                                     "error": str(e)})
    if audit_path or not dry_run:
        from . import audit
        try:
            result["audit_path"] = audit.write(
                audit_path or audit.default_path(), action="dry_run" if dry_run else "apply",
                policy=audit_policy, items=items, blocked=result["blocked"], result={
                    "deleted": result["deleted"], "failed": result["failed"],
                    "blocked": result["blocked"], "freed": result["freed"],
                    "dry_run": dry_run,
                })
        except OSError as e:
            result["audit_error"] = str(e)
    return result


def report(items) -> dict:
    """汇总计划：各 scope 数量与可释放字节。"""
    by_scope: dict[str, dict] = {}
    total = 0
    count = 0
    for a in items:
        if not os.path.exists(a.path):
            continue
        sz = _size(a.path)
        ent = by_scope.setdefault(a.scope, {"count": 0, "bytes": 0})
        ent["count"] += 1
        ent["bytes"] += sz
        total += sz
        count += 1
    return {"by_scope": by_scope, "total_bytes": total, "count": count}
