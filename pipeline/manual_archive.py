"""手工归档入口（archive --manual）：两个动作，语义不同，别混。

- 纯归档（archive --manual）：只把源剧集目录 <root>/<剧名> 整体移动到
  <archive_root>/<剧名>（源视频、cover_job 封面工程随目录一起走，原位置不留
  副本），并回写清单与 job 状态。本地成品、剪映草稿、中间产物一律不动。
  版本状态记 series_archived（= 剧集目录已入池，产物尚未清理）。
- 归档并清理（archive --manual --clean-after）：先删除该剧全部版本的本地成品
  （mp4 / 封面 / progress）、中间产物（__jycache__ / _work_* / 历史批次残留）
  与剪映草稿（含克隆版），再把剧集目录整体迁入归档池；版本状态记 cleaned。
  成品不进归档池——剧已发布，本地不再保留几 GB 的导出视频。

与默认路径（pipeline/archive_job.py）的差异：
- 默认实现由 watcher 驱动、要求 publish 回执 / export_state=cleaned；手工这条
  只读清单字段 + 磁盘事实，不读 job.json / .watcher.lock / .export_state.json。
- 清理复用 manual_clean 的固定范围（成品 / 草稿 / __jycache__ / _work_* /
  导出中断残留 / 历史批次 workdir）；归档池内的历史成品一律不动。
- 目标已存在 → 冲突并中止，不覆盖也不删除（先人工处理，避免删完搬不走）；
  归档并清理时有任何产物没删掉 → 不迁移，返回非 0，可处理后重跑。
- 幂等：剧集目录已在池内 → 纯归档直接 skip；归档并清理只做残留清理。

CLI 由 stream_manifest.py 的 `archive --manual` 分流进入；`--include-drafts`、
`--clean-artifacts` 只是兼容写法，不改变上述语义。
"""
import json
import os
import re
import shutil
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
for _p in (os.path.join(_REPO, "lib"), _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import export_config  # noqa: E402  # 归档根 / 扫描根（中立配置）
import manual_guard as mg  # noqa: E402  # 手工侧公共守卫 + 锁兜底
import stream_manifest as sm  # noqa: E402  # 清单读写 / 目录大小（中立工具）
import manual_clean as mc  # noqa: E402  # 固定范围清理（成品/草稿/中间产物）
from manual_clean import _group, _index  # noqa: E402  # 手工侧内部复用，与默认路径无关


def _state(step, status, reason="", detail=""):
    """打印机器可读的步骤状态行：Console 只认这一行，不再从中文日志里猜结论。

    格式：  [state] archive=skipped reason=no_source_dir detail=<自由文本>
    人读的 [错误]/[skip] 行照旧打印，两边不互相替代。
    """
    line = f"  [state] {step}={status}"
    if reason:
        line += f" reason={reason}"
    if detail:
        line += f" detail={detail}"
    print(line)


_SERIES_TAIL_RE = re.compile(
    r"[_\-（(]?(?:第\s*\d+(?:\s*[-~～—]\s*\d+)?\s*集.*|v\d+|克隆\d*|副本\d*|\d+)$")


def _series_stem(name):
    """草稿名 → 剧名候选：去掉「_第01-121集串流」「-2」「_v2」这类尾巴。"""
    s = str(name or "").strip()
    for _ in range(3):
        t = _SERIES_TAIL_RE.sub("", s).strip(" _-·")
        if not t or t == s:
            break
        s = t
    return s


def _find_source_dir(group, root):
    """按剧名在扫描根下找同名直接子目录；唯一命中才采用。

    UI 批次台账只记 export_file 时，历史 workdir 也可能早已被清理，剩下能用的
    证据只有「盘上还在的剧集目录」。宁可不猜，也不猜错：多个同名目录直接放弃。
    """
    names = set()
    for n in group:
        for cand in (n, _series_stem(n)):
            cand = str(cand or "").strip()
            if cand:
                names.add(os.path.normcase(cand))
    if not names:
        return ""
    try:
        roots = [r for r in (export_config.get_watch_roots() or []) if r]
    except Exception:
        roots = []
    pool = os.path.normcase(mg.real(root)) if root else ""
    hits = {}
    for r in roots:
        try:
            with os.scandir(r) as it:
                for e in it:
                    try:
                        if not e.is_dir() or os.path.normcase(e.name) not in names:
                            continue
                    except OSError:
                        continue
                    real = mg.real(e.path)
                    key = os.path.normcase(real)
                    # 归档池本身也可能挂在扫描根下，不能把它当成「源剧集目录」。
                    if pool and (key == pool or key.startswith(pool + os.sep)):
                        continue
                    hits[key] = real
        except OSError:
            continue
    if len(hits) == 1:
        return next(iter(hits.values()))
    if len(hits) > 1:
        print("  [warn] 扫描根下找到多个同名剧集目录，拒绝自动选择: "
              + " / ".join(hits.values()))
    return ""


def _remember_source_dir(group, source_dir):
    """把找回的剧集目录回写清单，下次重跑不用再扫盘猜。"""
    val = source_dir.replace(os.sep, "/")
    for name in group:
        mp = sm._manifest_path(name)
        try:
            with open(mp, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        data.setdefault("paths", {})["source_dir"] = val
        try:
            with open(mp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"  [warn] 回写清单失败（{name}）: {e}")


def _note(group, state, reason="", dry_run=False, detail=""):
    """把本次结论写进清单：archive_state / archive_reason / archive_detail。

    失败也落盘——这是「归档失败单独记录」的落点：重跑时先看这里就知道上次停在哪，
    不用再靠日志猜。dry_run 不改任何记录。
    """
    if dry_run:
        return
    for name in group:
        mp = sm._manifest_path(name)
        try:
            with open(mp, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        data["archive_state"] = state
        data["archive_reason"] = reason
        data["archive_detail"] = detail
        data["archive_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        try:
            with open(mp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError:
            pass


def _series_target(root, src):
    """返回 (归档目标路径, 拒绝原因)。只认扫描根的直接子级。

    与默认路径同一安全口径：shutil.move 不可逆，缺这层断言时一旦 source_dir
    指到共享父目录，会把整层目录（甚至 D:\\）搬进归档池。
    """
    real = mg.real(src)
    if os.path.normcase(os.path.dirname(real)) == os.path.normcase(real):
        return "", f"剧集目录不能是盘符根/文件系统根: {src}"
    try:
        roots = [r for r in (export_config.get_watch_roots() or []) if r]
    except Exception:
        roots = []
    if not roots:
        return "", "有效扫描根为空，无法校验剧集目录位置（fail-closed，拒绝迁移）"
    parent = os.path.dirname(real).rstrip("\\/")
    for r in roots:
        rr = mg.real(r).rstrip("\\/")
        if os.path.normcase(parent) == os.path.normcase(rr):
            return os.path.join(root, os.path.basename(os.path.normpath(src))), ""
    return "", (f"剧集目录必须是某个有效扫描根的直接子级"
                f"（实际: {src}；roots: {', '.join(roots)}）")


def _recover_source_dir(group, index, manifests):
    """从历史批次 workdir 的 cleanup_manifest.json 找回剧集目录。

    早期 UI 批次的流清单只记 export_file，没记 source_dir；但每个工作目录的
    cleanup_manifest.json 同时记录 series_dir 与 draft_names。先用 _state.json
    认领本剧 workdir，再要求 draft_names 也命中，证据一致才采用。若不同批次
    指向不同目录则不猜，留给人工作判断。
    """
    wanted = {str(n) for n in group if n}
    wanted.update(str(ent.get("draft")) for ent in index.values() if ent.get("draft"))
    found = {}
    for item in mc._workdir_residue(index, group, manifests):
        cand = item[3]
        cm = os.path.join(cand, "cleanup_manifest.json")
        if not mg.exists(cm):
            continue
        try:
            with open(cm, encoding="utf-8") as f:
                rec = json.load(f)
        except (OSError, ValueError):
            continue
        series_dir = rec.get("series_dir") or ""
        names = {str(n) for n in (rec.get("draft_names") or []) if n}
        if not series_dir or not wanted.intersection(names):
            continue
        found[mg.real(series_dir)] = series_dir
    if len(found) == 1:
        return next(iter(found.values()))
    if len(found) > 1:
        print("  [warn] 历史批次记录了多个不同剧集目录，拒绝自动选择: "
              + " / ".join(found.values()))
    return ""


def _mark(group, index, base, target, state, dry_run, src=""):
    """迁移后回写同组清单：source_dir 指向归档池新路径，版本状态按动作记录。

    series_archived = 纯归档（只入池，产物未清理）；cleaned = 本地成品已清掉。
    归档并清理若保留归档池内的历史成品，该版本仍记 archived；本地删除失败的
    版本保留原状态，不能被整部剧的成功收尾覆盖成 cleaned。

    jycache_dir 若原本位于剧集目录内，会随目录一起搬到池内，这里同步改写到新
    位置（纯归档时它仍然存在）；实际已不存在（如归档并清理把它删了）则移除该
    字段，避免 verify 永远报「清单记录了但磁盘不存在」。

    磁盘发现的克隆版往往没有自己的清单，版本状态统一记到基础版清单里，
    保证「一部剧一份台账」，verify 才能按 versions 对账。
    """
    if dry_run:
        return
    new_src = target.replace(os.sep, "/")
    src_abs = os.path.abspath(src) if src else ""
    src_key = os.path.normcase(src_abs.rstrip("\\/")) if src_abs else ""
    for name in group:
        mp = sm._manifest_path(name)
        try:
            with open(mp, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        paths = data.setdefault("paths", {})
        paths["source_dir"] = new_src
        paths["archived_series_dir"] = new_src
        jy = paths.get("jycache_dir") or ""
        if jy and src_key:
            jy_key = os.path.normcase(os.path.abspath(jy))
            if jy_key == src_key or jy_key.startswith(src_key + os.sep):
                moved = os.path.join(target, os.path.relpath(os.path.abspath(jy), src_abs))
                if mg.exists(moved):
                    paths["jycache_dir"] = moved.replace(os.sep, "/")
                else:
                    paths.pop("jycache_dir", None)
        vers = data.setdefault("versions", {})
        for prof, ent in index.items():
            if ent["draft"] != name and name != base:
                continue
            ver = vers.setdefault(prof, {})
            ver.setdefault("draft", ent["draft"])
            if ent.get("export_file"):
                ver.setdefault("export_file", ent["export_file"])
            if ent.get("export_dir"):
                ver.setdefault("export_dir", ent["export_dir"])
            ver_state = state
            if state == "cleaned":
                ef = ent.get("export_file") or ""
                ed = ent.get("export_dir") or ""
                if ent.get("state") == "archived" or mc._in_archive(ef) or mc._in_archive(ed):
                    ver_state = "archived"
                elif (ef and mg.exists(ef)) or (ed and mg.exists(ed)):
                    previous = ent.get("state") or ""
                    ver_state = (previous if previous not in ("", "cleaned")
                                 else "series_archived")
            ver["state"] = ver_state
        data["stage"] = "archived"
        try:
            with open(mp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"  [warn] 回写清单失败（{name}）: {e}")


def _mirror(mirror, draft, profile, target, source_dir):
    """可选 job 镜像：只在显式注入时执行，失败只告警。"""
    if not mirror or not source_dir:
        return
    try:
        mirror(os.path.join(source_dir, "cover_job"),
               {"video": {"outputs": {profile: {"draft": draft,
                                                "archived_to": target}}}},
               event="archived", detail=f"剧集目录已归档到 {target}")
        print(f"  [镜像] job.json outputs.{profile}.archived_to 已记录（可选镜像）")
    except Exception as e:
        print(f"  [warn] job 镜像回写失败（不影响返回码）: {e}")


def _clean_step(draft_name, *, dry_run, force, extra_drafts):
    """删除全部产物（成品 + 中间产物 + 剪映草稿），返回清理退出码。"""
    return mc.run(draft_name, dry_run=dry_run, include_drafts=True,
                  intermediates_only=False, archive_clean=True,
                  preserve_artifacts=False, force=force,
                  extra_drafts=extra_drafts or [])


def _run_clean(draft_name, *, dry_run, force, extra_drafts):
    """执行清理并打印状态行：成品判定与迁移判定分开，各自单独记录。"""
    rc = _clean_step(draft_name, dry_run=dry_run, force=force,
                     extra_drafts=extra_drafts)
    if rc == 0:
        _state("clean", "done")
    else:
        _state("clean", "failed", "clean_incomplete")
    return rc


def archive(draft_name, archive_root=None, dry_run=False, profile=None, force=False,
            mirror=None, manifest_dir=None, extra_drafts=None, with_clean=False):
    """归档一部剧。with_clean=False 纯归档（只迁剧集目录）；True 归档并清理（先删产物）。

    0=完成/幂等；1=冲突或清理未净；2=路径错误。
    """
    if manifest_dir:
        sm.MANIFEST_DIR = os.path.abspath(manifest_dir)
    profile = str(profile or "").strip().lower()
    manifests = sm._all_manifests()
    if draft_name not in manifests:
        print(f"无记录: {draft_name}")
        _state("archive", "failed", "not_recorded")
        return 1
    group = _group(manifests, draft_name)
    base = min(group, key=len) or draft_name
    index = _index(manifests, group, base)
    if profile:
        # 迁移会把整部剧（含其它版本的源素材）搬走，与「只归档一个版本」冲突。
        print("  [错误] 手工归档按整部剧执行（剧集目录整体入池），不支持 --profile；"
              "单版本残留请用 clean --manual --profile")
        _state("archive", "failed", "profile_unsupported")
        _note(group, "failed", "profile_unsupported", dry_run)
        return 1

    root = archive_root or (export_config.get_archive_root() or "")
    if not root:
        print("  [错误] 未配置归档根（archive_root），无法归档")
        _state("archive", "failed", "no_archive_root")
        _note(group, "failed", "no_archive_root", dry_run)
        return 2
    root = os.path.abspath(root)
    source_dir = ""
    for n in group:
        source_dir = source_dir or ((manifests[n][1].get("paths") or {})
                                    .get("source_dir") or "")
    recovered = ""
    if not source_dir:
        source_dir = _recover_source_dir(group, index, manifests)
        if source_dir:
            recovered = source_dir
            print(f"  [info] 从历史批次 cleanup_manifest.json 找回剧集目录: {source_dir}")
    if not source_dir:
        source_dir = _find_source_dir(group, root)
        if source_dir:
            recovered = source_dir
            print(f"  [info] 按剧名在扫描根下找回剧集目录: {source_dir}")
    if recovered and not dry_run:
        _remember_source_dir(group, source_dir)
    action = "归档并清理" if with_clean else "纯归档"
    print(f"{action} [{manifests[draft_name][1].get('draft_name', draft_name)}]（手工判定层）:")
    print("  [模式] 剧集目录整体迁入归档池；不读 job/锁/export_state；"
          + ("先删除本地成品 + 中间产物 + 剪映草稿" if with_clean
             else "本地成品 / 剪映草稿 / 中间产物一律不动"))
    if not source_dir:
        # 找不到剧集目录：清理照做，但归档必须显式记成「跳过」，不能报成功。
        _state("archive", "skipped", "no_source_dir")
        _note(group, "skipped", "no_source_dir", dry_run)
        if not with_clean:
            print("  [错误] 清单没有 source_dir，也无法按剧名找回剧集目录；"
                  "如只需清理产物请用 clean --manual")
            return 2
        # UI 批次台账常只有 export_file/draft_dir，没有 source_dir。这类剧迁不了
        # 目录，但「归档并清理」的清理部分仍应执行，否则产物永远清不掉。
        print("  [warn] 找不到剧集目录，无法迁移；本次只执行清理")
        print("  ── 清理成品 / 中间产物 / 剪映草稿 ──")
        rc = _run_clean(draft_name, dry_run=dry_run, force=force,
                        extra_drafts=extra_drafts)
        print("  [skip] 剧集目录迁移：无 source_dir，已跳过（产物按上方清理结果处理）")
        return rc
    src = os.path.abspath(source_dir)
    if mg.real(root) == mg.real(src) or mg.real(root).startswith(mg.real(src) + os.sep):
        print(f"  [错误] 归档根不能等于或位于源剧集目录内: {root}")
        _state("archive", "failed", "archive_root_in_source", root)
        _note(group, "failed", "archive_root_in_source", dry_run, root)
        return 2
    # 已归档过的剧：source_dir 已被回写成池内路径，重跑不再搬迁。
    in_pool = (os.path.normcase(os.path.dirname(mg.real(src)))
               == os.path.normcase(mg.real(root).rstrip("\\/")))
    if in_pool:
        target = src
        if not mg.exists(src):
            print(f"  [错误] 清单记为已归档，但归档池里的剧集目录不存在: {src}")
            _state("archive", "failed", "pool_dir_missing", src)
            _note(group, "failed", "pool_dir_missing", dry_run, src)
            return 2
    else:
        target, why = _series_target(root, src)
        if why:
            _state("archive", "skipped", "source_not_under_root", src)
            _note(group, "skipped", "source_not_under_root", dry_run, src)
            if not with_clean:
                print(f"  [错误] {why}")
                return 2
            # 迁不了也不能拦着清理：先删产物，再报告跳过迁移。
            print(f"  [warn] {why}；本次只执行清理")
            print("  ── 清理成品 / 中间产物 / 剪映草稿 ──")
            rc = _run_clean(draft_name, dry_run=dry_run, force=force,
                            extra_drafts=extra_drafts)
            print("  [skip] 剧集目录迁移：无法确定归档目标，已跳过")
            return rc
        src_here, dst_here = mg.exists(src), mg.exists(target)
        if not src_here and not dst_here:
            _state("archive", "skipped", "source_missing", src)
            _note(group, "skipped", "source_missing", dry_run, src)
            if not with_clean:
                print(f"  [错误] 剧集目录与归档目标都不存在: {src} / {target}")
                return 2
            print(f"  [warn] 剧集目录与归档目标都不存在: {src} / {target}；本次只执行清理")
            print("  ── 清理成品 / 中间产物 / 剪映草稿 ──")
            rc = _run_clean(draft_name, dry_run=dry_run, force=force,
                            extra_drafts=extra_drafts)
            print("  [skip] 剧集目录迁移：源目录已不存在，已跳过")
            return rc
        if src_here and dst_here:
            # 不覆盖、也不先删：删完搬不走会留下「成品没了、剧目录还在」的中间态。
            print(f"  [冲突] 归档目标已存在: {target}")
            print("  [中止] 未删除任何产物、未迁移；请先处理同名目录后重试：")
            print("         1) 合并：把池内目录多出的文件移回本地剧集目录，再删掉池内那个目录")
            print("         2) 改名：把池内同名目录改成别的名字，腾出目标名")
            print("         3) 换池：用 --archive-root 指定另一个归档根")
            _state("archive", "conflict", "target_exists", target)
            _note(group, "conflict", "target_exists", dry_run, target)
            return 1

    if with_clean:
        print("  ── 步骤 1/2：清理成品 / 中间产物 / 剪映草稿 ──")
        rc = _run_clean(draft_name, dry_run=dry_run, force=force,
                        extra_drafts=extra_drafts)
    else:
        rc = 0
    src_here = mg.exists(src)
    size = sm._entry_size("source_dir", src) if src_here else 0
    print("  ── 步骤 2/2：剧集目录迁移到归档池 ──" if with_clean
          else "  ── 剧集目录迁移到归档池 ──")
    if in_pool or not src_here:
        print(f"  [skip] 剧集目录已在归档池: {target}")
        reason = "" if in_pool else "source_missing"
        _state("archive", "already", reason, target)
        _note(group, "already", reason, dry_run, target)
        if not in_pool:
            # 源目录已不在、池内目标已存在（旧数据或人工搬过）：顺手把台账
            # 纠正到池内路径，否则 verify 会一直报 source_dir 缺失。
            _mark(group, index, base, target,
                  "cleaned" if with_clean else "series_archived", dry_run=dry_run)
        return rc
    print(f"  [{'计划' if dry_run else '待搬'}] series_dir: {src} -> {target} "
          f"({sm._fmt(size)})")
    if dry_run:
        print("  （dry-run：未删除、未移动任何文件，记录未改动）")
        _state("archive", "planned", "dry_run", target)
        return rc
    if rc != 0:
        print("  [中止] 仍有产物未删除成功，剧集目录暂不迁移；处理后可重跑（幂等）")
        _state("archive", "skipped", "clean_incomplete", target)
        _note(group, "skipped", "clean_incomplete", dry_run, target)
        return rc

    ok, lock_note = mg.acquire_export_lock(f"manual_archive {draft_name}")
    if not ok:
        print(f"  ⛔ {lock_note}")
        _state("archive", "failed", "export_lock", lock_note)
        _note(group, "failed", "export_lock", dry_run, lock_note)
        return 1
    if lock_note:
        print(f"  [锁] {lock_note}")
    try:
        os.makedirs(root, exist_ok=True)
        if mg.exists(target):
            print(f"  [冲突] 归档目标在清理期间被创建: {target}，未迁移")
            _state("archive", "conflict", "target_exists", target)
            _note(group, "conflict", "target_exists", dry_run, target)
            return 1
        try:
            shutil.move(src, target)
        except OSError as e:
            print(f"  [失败] 剧集目录迁移失败: {e}")
            _state("archive", "failed", "move_error", str(e))
            _note(group, "failed", "move_error", dry_run, str(e))
            return 2
        print(f"  [已搬] series_dir: {target}")
        _mark(group, index, base, target, "cleaned" if with_clean else "series_archived",
              dry_run=False, src=src)
        _state("archive", "done", "", target)
        _note(group, "done", "", dry_run, target)
        for prof in sorted(index):
            _mirror(mirror, index[prof]["draft"], prof, target, target)
    finally:
        mg.release_export_lock()
    return 0


def main(opt, mirror=None):
    """CLI 分流入口：opt 来自 stream_manifest._parse_manual_args。

    --clean-after 决定动作：不带=纯归档（只迁剧集目录+改状态），带=归档并清理
    （删成品/中间产物/草稿 + 剧集目录入池）。--include-drafts、--clean-artifacts
    为兼容写法，不改变语义。
    """
    if opt.get("manifest_dir"):
        sm.MANIFEST_DIR = os.path.abspath(opt["manifest_dir"])
    if not opt.get("all") and not opt.get("job"):
        print("[用法] archive --manual [--clean-after] --job \"<草稿名>\" [--dry-run]")
        return 1
    if opt.get("all") and opt.get("profile"):
        print("[错误] --all 与 --profile 不能同时使用")
        return 1
    names = sm._manifest_names() if opt.get("all") else [opt["job"]]
    if not names:
        print("（无任何记录）")
        return 0
    rc_all = 0
    for n in names:
        rc = archive(n, archive_root=opt.get("archive_root"),
                     dry_run=opt.get("dry_run", False), profile=opt.get("profile"),
                     force=opt.get("force", False), mirror=mirror,
                     extra_drafts=opt.get("extra_drafts") or [],
                     with_clean=opt.get("clean_after", False))
        rc_all = max(rc_all, rc)
        print()
    return rc_all
