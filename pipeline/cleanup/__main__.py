"""统一清理 CLI：discover → plan → validate → dry-run/apply → audit。"""
from __future__ import annotations

import argparse
import os
import sys

from . import audit, engine, policies, scopes as S
from . import ui_source, stream_source


def _fmt(n: int) -> str:
    if n >= 1024 * 1024 * 1024:
        return f"{n / 1024 / 1024 / 1024:.2f} GB"
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.2f} MB"
    if n >= 1024:
        return f"{n / 1024:.2f} KB"
    return f"{n} B"


def _collect(args):
    arts, roots, protected = [], [], []
    if args.ui:
        workdir = os.path.abspath(args.ui)
        arts.extend(ui_source.discover(workdir))
        roots.append(workdir)
    if args.ui_export_logs:
        logs = ui_source.discover_export_logs()
        arts.extend(logs)
        roots.append(os.path.dirname(logs[0].path) if logs else ui_source._EXPORT_LOG_DIR)
    if args.stream:
        arts.extend(stream_source.discover(args.stream))
        roots.extend(stream_source.roots(args.stream))
        protected.extend(stream_source.protected_roots(args.stream))
    if not (args.ui or args.ui_export_logs or args.stream):
        raise ValueError("需指定 --ui <workdir> / --ui-export-logs / --stream <draft>")
    return arts, [r for r in roots if r], protected


def _parse_scopes(s: str) -> tuple:
    return tuple(x.strip() for x in s.split(",") if x.strip()) if s else S.DEFAULT_SCOPES


def _active_check(_artifact):
    """任何现存导出锁都先阻断；陈旧锁由专门流程诊断，不在清理中抢锁。"""
    try:
        import manual_guard as mg
        diag = mg.diagnose_lock()
        if diag.get("exists"):
            return f"导出锁仍存在: {diag.get('path')}"
    except Exception as e:
        return f"导出锁状态无法确认: {e}"
    return ""


def _reference_owners():
    try:
        import manual_clean as mc
        import manual_guard as mg
        return mg.referenced_owners(mc._drafts_root())
    except Exception:
        return None


def _check_success_gate(args):
    policies.check_request(
        args.policy, mode="stream" if args.stream else "ui",
        confirmed_upload=args.confirmed_upload, confirmed_archive=args.confirmed_archive)
    if args.policy == "a" and args.stream:
        paths = stream_source._paths(args.stream)
        export_file = paths.get("export_file")
        if not export_file:
            raise ValueError("a 策略缺少 export_file，无法确认成品三件套")
        result = stream_source.sm.audit_bundle(
            args.stream, export_file, paths.get("export_dir") or "")
        if not result.get("ok"):
            raise ValueError("成品三件套门禁未通过: " + "；".join(result.get("missing") or []))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="统一清理引擎（默认 dry-run）")
    ap.add_argument("action", choices=["report", "plan", "apply"])
    ap.add_argument("--ui", help="UI/Console 任务 workdir 路径")
    ap.add_argument("--ui-export-logs", action="store_true", help="全局 UI 导出日志")
    ap.add_argument("--stream", help="串流草稿名（stream_manifest 清单）")
    ap.add_argument("--policy", choices=policies.POLICIES, default="",
                    help="a=成功归档后清理；b=失败重置；c=保留串流续跑现场")
    ap.add_argument("--scopes", default="", help="无 policy 时手拼 scope；与 --policy 互斥")
    ap.add_argument("--include-drafts", action="store_true", help="显式连同剪映草稿清理")
    ap.add_argument("--include-logs", action="store_true", help="c 策略下显式清日志（默认保留）")
    ap.add_argument("--confirmed-upload", action="store_true", help="人工确认已上传")
    ap.add_argument("--confirmed-archive", action="store_true", help="人工确认已归档并复核")
    ap.add_argument("--run-id", default="", help="b 策略限定的 run id")
    ap.add_argument("--attempt", type=int, default=None, help="b 策略限定的 attempt")
    ap.add_argument("--audit", nargs="?", const="__DEFAULT__", default="",
                    help="dry-run/apply 写审计；可指定 JSONL 路径")
    ap.add_argument("--yes", action="store_true", help="apply 时真正删除；否则 dry-run")
    args = ap.parse_args(argv)
    dry = not (args.action == "apply" and args.yes)

    try:
        if args.policy and args.scopes:
            raise ValueError("--policy 与 --scopes 互斥，避免绕过策略边界")
        if not dry:
            _check_success_gate(args)
        arts, roots, protected = _collect(args)
        scopes = (policies.select(args.policy, args.include_drafts, args.include_logs)
                  if args.policy else policies.select("", args.include_drafts)
                  if not args.scopes else _parse_scopes(args.scopes))
        if args.include_drafts and args.scopes and S.DRAFT not in scopes:
            scopes = tuple(scopes) + (S.DRAFT,)
        items, warnings = engine.plan(arts, scopes, roots=roots)
        needs_refs = any(a.scope in (S.INTERMEDIATE, S.DRAFT) for a in items)
        owners = _reference_owners() if needs_refs else None
        run_ids = {a.run_id for a in items if a.run_id}
        attempts = {a.attempt for a in items if a.run_id}
        run_id = args.run_id or (next(iter(run_ids)) if len(run_ids) == 1 else "")
        attempt = args.attempt
        if attempt is None and len(attempts) == 1:
            attempt = next(iter(attempts))
        valid, blocked = engine.validate(
            items, roots=roots, protected_roots=protected, active_check=_active_check,
            reference_owners=owners, require_references=needs_refs,
            ignore_references=[a.draft for a in items if a.scope == S.DRAFT and a.draft]
                              if args.include_drafts else (),
            require_owner=args.policy == "b", run_id=run_id, attempt=attempt)
    except ValueError as e:
        print(f"[错误] {e}", file=sys.stderr)
        return 2

    for w in warnings:
        print(f"  [warn] {w}")
    for b in blocked:
        print(f"  [阻断] {b['path']}: {b['reason']}")
    if args.action == "report":
        rep = engine.report(valid)
        print(f"共 {rep['count']} 项，可释放 {_fmt(rep['total_bytes'])}；阻断 {len(blocked)} 项")
        for sc, ent in sorted(rep["by_scope"].items()):
            print(f"  {sc:12s}  {ent['count']:3d} 项  {_fmt(ent['bytes'])}")
        return 0

    print(f"[{'计划' if dry else '执行'}] policy={args.policy or 'custom'} "
          f"scope={','.join(scopes) or '(none)'} 可执行 {len(valid)} 项，阻断 {len(blocked)} 项")
    for a in valid:
        print(f"  [{a.scope:12s}] {a.path}  ({_fmt(a.size)})  [{a.source}]")
    audit_path = (audit.default_path() if args.audit == "__DEFAULT__" else args.audit)
    result = engine.apply(valid, dry_run=dry, audit_path=audit_path,
                          audit_policy=args.policy, blocked=blocked)
    if dry:
        print("（dry-run：未执行任何删除）")
    else:
        print(f"已删 {len(result['deleted'])} 项，释放 {_fmt(result['freed'])}")
    for f in result["failed"]:
        print(f"  - {f['path']}: {f['error']}")
    for b in result["blocked"][len(blocked):]:
        print(f"  [执行时阻断] {b['path']}: {b['reason']}")
    if result.get("audit_path"):
        print(f"审计: {result['audit_path']}")
    return 1 if (not dry and (result["failed"] or result["blocked"])) else 0


if __name__ == "__main__":
    raise SystemExit(main())
