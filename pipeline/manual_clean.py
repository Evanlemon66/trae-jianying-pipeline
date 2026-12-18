"""手工清理入口（--manual）：独立判定 + 独立执行，只读清单字段与磁盘事实。

设计约束（与默认路径严格隔离）：
- 判据零复用：不复用 stream_manifest.clean / _job_video / _audit_conflicts /
  outputs 台账 / 墓碑 / 回执；也不 import cover_watch / job_manifest /
  freshness / export_state。只复用中立工具：清单读写、目录大小、成品三件套
  校验（纯磁盘）；锁兜底在 manual_guard 里自己做（不改 export_lock.py）。
- 零 watcher 依赖：job.json、cover_job/**、.watcher.lock、.export_state.json
  一律不读。所有文件访问都过 `_guard()`，误读即 AssertionError（运行期防呆）。
- 版本来源：清单 paths.export_file（旧格式）+ 清单 clones[] + 磁盘发现
  「有成品包的同名克隆草稿」。没有证据的克隆不碰，绝不按命名瞎删。

CLI 由 stream_manifest.py 的 `--manual` 分流进入，默认路径不受影响。
"""
import json
import os
import re
import shutil
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
for _p in (os.path.join(_REPO, "lib"), _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from export_bundle import audit_bundle  # noqa: E402  # 纯磁盘三件套校验
import export_config  # noqa: E402  # 草稿根 / 导出根（中立配置）
import manual_guard as mg  # noqa: E402  # 手工侧公共守卫 + 锁兜底
import stream_manifest as sm  # noqa: E402  # 清单读写 / 目录大小（中立工具）

WatcherReadError = mg.WatcherReadError
_PROTECTED_FILES = mg.PROTECTED_FILES
_WATCHER_NAMES = mg.WATCHER_NAMES
_guard = mg.guard
_exists = mg.exists
_isdir = mg.isdir
_isfile = mg.isfile
_real = mg.real
_protected = mg.protected
_referenced_owners = mg.referenced_owners
_referencing_drafts = mg.referencing_drafts


def _drafts_root():
    try:
        return export_config.get_projects_root()
    except Exception:
        return ""


def _archive_root():
    try:
        return export_config.get_archive_root() or ""
    except Exception:
        return ""


def _in_archive(p):
    """成品路径是否位于归档池内。池里的成品不是本地残留，任何清理都不得删。

    这是不依赖清单 state 的硬守卫：磁盘发现的克隆版 state 读不到，但只要
    路径落在归档根内就一律跳过，杜绝「归档后又被当残留清掉」的二次丢失。
    """
    if not p:
        return False
    ar = _archive_root()
    if not ar:
        return False
    try:
        rp = os.path.normcase(os.path.realpath(p))
        ra = os.path.normcase(os.path.realpath(ar))
    except OSError:
        return False
    return rp == ra or rp.startswith(ra + os.sep)


def _profile_of(name, base):
    """`<base>_<suffix>` → suffix；base 本身 → a；不符合版本命名 → None。"""
    if name == base:
        return "a"
    if name.startswith(base + "_"):
        tail = name[len(base) + 1:]
        if re.fullmatch(r"[a-z][a-z0-9]{0,7}", tail):
            return tail
    return None


def _group(manifests, target):
    """与 target 同 source_dir 的清单名集合（含自身）。"""
    data = manifests.get(target)
    if not data:
        return [target]
    src = ((data[1].get("paths") or {}).get("source_dir") or "")
    key = os.path.normcase(os.path.normpath(src)) if src else ""
    if not key:
        return [target]
    out = [target]
    for name, (_fp, d) in manifests.items():
        s = ((d.get("paths") or {}).get("source_dir") or "")
        if s and os.path.normcase(os.path.normpath(s)) == key and name not in out:
            out.append(name)
    return out


def _state_of(data, profile):
    v = (data.get("versions") or {}).get(profile) or {}
    return str(v.get("state") or "").lower()


def _export_root(index):
    for ent in index.values():
        ef = ent.get("export_file")
        if not ef:
            continue
        parent = os.path.dirname(os.path.abspath(ef))
        return os.path.dirname(parent) if os.path.basename(parent) == ent["draft"] else parent
    try:
        return export_config.get_export_dir()
    except Exception:
        return ""


def _index(manifests, group, base):
    """{profile: {draft, draft_dir, export_file, export_dir, state, explicit}}。"""
    idx = {}
    for name in group:
        data = manifests[name][1]
        paths = data.get("paths") or {}
        prof = _profile_of(name, base)
        if prof is None:
            prof = "a"
        idx[prof] = {
            "draft": name,
            "draft_dir": paths.get("draft_dir") or "",
            "export_file": paths.get("export_file") or "",
            "state": _state_of(data, prof),
        }
    # 清单里显式登记的克隆（未来格式）
    for name in group:
        for c in manifests[name][1].get("clones") or []:
            cn = str(c.get("draft") or "")
            prof = _profile_of(cn, base) if cn else None
            if not prof or prof in idx:
                continue
            idx[prof] = {"draft": cn, "draft_dir": c.get("draft_dir") or "",
                         "export_file": "", "state": ""}
    # 磁盘发现：只认「已经存在成品包」的克隆草稿，避免误判无关同名草稿
    root = _export_root(idx)
    drafts_root = _drafts_root()
    if root and drafts_root and os.path.isdir(drafts_root):
        for dn in sorted(os.listdir(drafts_root)):
            prof = _profile_of(dn, base)
            if not prof or prof in idx:
                continue
            ddir = os.path.join(drafts_root, dn)
            if not os.path.isdir(ddir):
                continue
            for cand in (os.path.join(root, dn, dn + ".mp4"),
                         os.path.join(root, dn + ".mp4")):
                if os.path.isfile(cand):
                    idx[prof] = {"draft": dn, "draft_dir": ddir,
                                 "export_file": cand, "state": ""}
                    break
    for ent in idx.values():
        ef = ent.get("export_file")
        if ef and os.path.basename(os.path.dirname(os.path.abspath(ef))) == ent["draft"]:
            ent["export_dir"] = os.path.dirname(os.path.abspath(ef))
        else:
            ent["export_dir"] = ""
        # 旧台账兜底：UI 批次历史上只记 export_file，缺 draft_dir / workdir，
        # 会让草稿与中间产物永远进不了清理计划。只按可核验的磁盘事实回填。
        if not ent.get("draft_dir") and drafts_root:
            cand = os.path.join(drafts_root, ent["draft"])
            if _isdir(cand) and _isfile(os.path.join(cand, "draft_content.json")):
                ent["draft_dir"] = cand
        if not ent.get("workdir") and ef:
            parent = os.path.dirname(os.path.abspath(ef))
            product_dir = ent.get("export_dir") or ""
            is_product_dir = product_dir and _real(parent) == _real(product_dir)
            if (not is_product_dir
                    and (_isfile(os.path.join(parent, "_state.json"))
                         or _isfile(os.path.join(parent, "cleanup_manifest.json")))):
                ent["workdir"] = parent
    return idx


def _audit(ent):
    """跑三件套校验，返回完整结果（mp4/progress/cover/missing）。"""
    try:
        _guard(ent.get("export_file"))
        _guard(ent.get("export_dir"))
        return audit_bundle(ent["draft"], ent.get("export_file") or None,
                            ent.get("export_dir") or None)
    except WatcherReadError:
        raise
    except Exception as e:
        return {"ok": False, "mp4": None, "progress": None, "cover": None,
                "missing": [f"校验失败: {e}"]}


def _missing(ent):
    res = _audit(ent)
    return [] if res["ok"] else list(res["missing"])


def _has_mp4(d):
    """目录（含子目录）里还有 mp4 就不算空壳——可能是尚未完成的成品，不自动删。"""
    for _root, _dirs, files in os.walk(d):
        if any(f.lower().endswith(".mp4") for f in files):
            return True
    return False


def _known_drafts(index, manifests, base):
    """本次清理涉及的所有版本草稿名：清单/索引 + 磁盘上与 base 同名的克隆。"""
    known = {ent["draft"] for ent in index.values() if ent.get("draft")}
    root = _drafts_root()
    if root and os.path.isdir(root):
        for dn in os.listdir(root):
            if _profile_of(dn, base) and os.path.isdir(os.path.join(root, dn)):
                known.add(dn)
    return known


def _orphan_export_residue(index, manifests, group, profile=None):
    """导出中途被杀留下的残留：清单里没有成品记录，磁盘却留着空目录/同级心跳。

    `_index` 的磁盘发现只认「已有 mp4」的克隆，所以这类版本永远不会进计划：
    `<导出根>/<草稿>.progress.json`（status=running 的心跳）和空的
    `<导出根>/<草稿>/`、`<草稿>(n)/` 就成了清不掉的遗漏。
    这里按「草稿同名」这一条硬证据补齐，含 mp4 的目录一律不碰。
    """
    root = _export_root(index)
    if not root or not os.path.isdir(root) or not index:
        return []
    base = manifests.get(group[0], (None, {}))[1].get("draft_name") or group[0]
    out = []
    try:
        entries = os.listdir(root)
    except OSError:
        return []
    for dn in sorted(_known_drafts(index, manifests, base)):
        prof = _profile_of(dn, base) or "a"
        if profile and prof != profile:
            continue
        for label, p in ((f"{dn}.progress.json", os.path.join(root, dn + ".progress.json")),
                         (f"{dn}.mp4.progress.json",
                          os.path.join(root, dn + ".mp4.progress.json"))):
            if os.path.isfile(p):
                out.append(("delete", "progress_side", "export_file", p,
                            "导出中断残留的心跳", prof))
        bundle = os.path.join(root, dn)
        if os.path.isdir(bundle) and not _has_mp4(bundle):
            out.append(("delete", "export_bundle", "export_bundle", bundle,
                        "导出中断留下的空目录", prof))
        dedup = re.compile(re.escape(dn) + r"\(\d+\)$")
        for name in entries:
            p = os.path.join(root, name)
            if dedup.match(name) and os.path.isdir(p) and not _has_mp4(p):
                out.append(("delete", "export_bundle", "export_bundle", p,
                            "导出中断留下的空壳去重目录", prof))
    return out


def _console_workdir_root():
    """Console 批次工作目录根（pipeline_ui/_console/workdir）；不存在返回空。"""
    cand = os.path.join(_REPO, "pipeline_ui", "_console", "workdir")
    return cand if os.path.isdir(cand) else ""


def _workdir_candidates(bdir):
    """批次根 + 其下 jobs/*（batch 模式每部剧一个工作目录）。"""
    out = [bdir]
    jobs = os.path.join(bdir, "jobs")
    if _isdir(jobs):
        try:
            for jn in sorted(os.listdir(jobs)):
                p = os.path.join(jobs, jn)
                if _isdir(p):
                    out.append(p)
        except OSError:
            pass
    return out


def _workdir_residue(index, group, manifests, profile=None):
    """跨批次遗留工作目录：同一部剧在历史批次里可能留下多个 workdir。

    清单通常只记最近一批（失败的批次更不会有成品记录），但每个工作目录下的
    `_state.json` 都写着它属于哪部剧——这是可核验的硬证据。只清 draft_name
    命中本剧、且确实含 `_state.json` 的目录，其余一律不碰。
    """
    root = _console_workdir_root()
    if not root or not index:
        return []
    base = manifests.get(group[0], (None, {}))[1].get("draft_name") or group[0]
    wanted = set(_known_drafts(index, manifests, base))
    out = []
    try:
        batches = sorted(os.listdir(root))
    except OSError:
        return []
    for bn in batches:
        bdir = os.path.join(root, bn)
        if not _isdir(bdir):
            continue
        for cand in _workdir_candidates(bdir):
            st = os.path.join(cand, "_state.json")
            if not _isfile(st):
                continue
            try:
                with open(st, encoding="utf-8") as f:
                    rec = json.load(f)
            except (OSError, ValueError):
                continue
            dn = str(rec.get("draft_name") or "")
            if dn not in wanted:
                continue
            prof = _profile_of(dn, base) or "a"
            if profile and prof != profile:
                continue
            out.append(("delete", "workdir", "workdir", cand,
                        "历史批次遗留工作目录（_state.json 记为本剧）", prof))
    return out


def build_plan(index, group, manifests, *, include_drafts=False, profile=None,
               intermediates_only=False, archive_clean=False, extra_drafts=None,
               preserve_artifacts=False):
    """纯判定：只读清单字段 + 磁盘事实，返回 (items, conflicts, errors)。

    items: {action, label, kind, path, reason, version, size}
    action ∈ delete / keep / protected / warn / error。
    中间目录若依赖同计划删除的草稿，会带 depends_on；执行时任何一个依赖
    草稿未成功删除，该中间目录必须跳过。extra_drafts 只接受当前扫描确认
    仍引用本计划中间目录的草稿名，绝不按前端传入的路径直接删除。
    """
    items, conflicts, errors = [], [], []
    group = list(dict.fromkeys(group))
    source_dir = ""
    for name in group:
        source_dir = source_dir or ((manifests[name][1].get("paths") or {})
                                    .get("source_dir") or "")

    def add(action, label, kind, path, reason="", version=None, **fields):
        item = {"action": action, "label": label, "kind": kind, "path": path,
                "reason": reason, "version": version, "size": 0}
        item.update(fields)
        items.append(item)

    drafts_root = _drafts_root()
    owners = _referenced_owners(drafts_root)
    # intermediates_only 只压制「成品」删除（见下方 export_bundle 块的
    # `if not intermediates_only`），不应连带压制草稿：前端「连草稿清理」
    # = intermediates_only + include_drafts，意图是保留成品、删除草稿 + 中间产物。
    # archive_clean 走独立全量路径（include_drafts=True、intermediates_only=False），
    # 不受此影响。
    allow_drafts = bool(include_drafts and not profile)

    # 预跑成品校验：product_ok = 导出是否成功（mp4 非空 + progress.done），不看封面。
    # 归档未通过保护只保留「本地仍有完整成品」的版本（多是归档目标冲突等异常），
    # 防止误删好活；缺 mp4 / progress 未完成的失败任务不在保留范围，照常清残留。
    audits = {}
    for prof in (sorted(index) if not profile else [profile]):
        ent = index[prof]
        if ent.get("state") == "cleaned":
            continue
        if not (ent.get("export_file") or ent.get("export_dir")):
            continue
        audits[prof] = _audit(ent)
    preserved = {prof for prof, res in audits.items()
                 if preserve_artifacts and res.get("product_ok")}

    # 先收集共享中间目录和全部真实引用者，用它约束“添加引用者”白名单。
    shared, seen_shared = [], set()
    if not profile:
        # 旧台账缺 paths.workdir 时，用 _index 按磁盘事实回填的 workdir 兜底，
        # 否则含成品的工作目录不会进计划（UI 批次的历史坑）。
        fallback_wd = {}
        for ent in index.values():
            wd = ent.get("workdir")
            if wd and ent.get("draft"):
                fallback_wd[ent["draft"]] = wd
        for name in group:
            paths = manifests[name][1].get("paths") or {}
            for kind in ("jycache_dir", "workdir"):
                p = paths.get(kind)
                if not p and kind == "workdir":
                    p = fallback_wd.get(name, "")
                if not p or _real(p) in seen_shared:
                    continue
                seen_shared.add(_real(p))
                if _exists(p):
                    shared.append((kind, p, None, ""))
    # 历史批次 workdir 也进入同一个引用扫描/保留流程，不能绕过引用者检查另删。
    for t in _workdir_residue(index, group, manifests, profile):
        p = t[3]
        if _real(p) in seen_shared or not _exists(p):
            continue
        seen_shared.add(_real(p))
        shared.append(("workdir", p, t[5], t[4]))
    refs_by_path = {}
    eligible_refs = set()
    if owners is not None:
        for kind, p, _version, _residue_reason in shared:
            if _protected(p, source_dir):
                continue
            refs = _referencing_drafts(p, owners)
            refs_by_path[_real(p)] = refs
            eligible_refs.update(refs)

    def verified_ref_dir(name):
        """只接受草稿根下、内容 JSON 已成功扫描的直接子草稿。"""
        if not drafts_root or name not in (owners or {}):
            return ""
        p = os.path.join(drafts_root, name)
        if _real(os.path.dirname(p)) != _real(drafts_root):
            return ""
        if not _isdir(p) or not _isfile(os.path.join(p, "draft_content.json")):
            return ""
        return p

    # 草稿先进入计划，供中间目录计算依赖；实际执行仍按拓扑顺序排序。
    seen_drafts, planned_drafts, planned_names = set(), {}, set()
    if allow_drafts:
        for prof in sorted(index):
            ent = index[prof]
            if preserve_artifacts and prof in preserved:
                continue  # 卡在封面的好活：草稿保留，由下方 keep 块显式标注
            p = ent.get("draft_dir") or ""
            if not p or _real(p) in seen_drafts:
                continue
            seen_drafts.add(_real(p))
            if not _exists(p):
                continue
            why = _protected(p, source_dir)
            if why:
                add("protected", "draft_dir", "draft_dir", p, why,
                    draft=ent["draft"])
                continue
            add("delete", "draft_dir", "draft_dir", p, "", prof,
                draft=ent["draft"])
            planned_drafts[ent["draft"]] = p
            planned_names.add(ent["draft"])

        selected = list(dict.fromkeys(
            str(x or "").strip() for x in (extra_drafts or []) if str(x or "").strip()))
        for name in selected:
            p = verified_ref_dir(name)
            if name not in eligible_refs or not p:
                add("error", name, "draft_dir", "",
                    "所选草稿不是当前可核验的中间目录引用者，未加入删除计划")
                errors.append(name)
                continue
            if _real(p) in seen_drafts:
                continue
            seen_drafts.add(_real(p))
            why = _protected(p, source_dir)
            if why:
                add("protected", "draft_dir", "draft_dir", p, why, draft=name)
                continue
            add("delete", "draft_dir", "draft_dir", p,
                "用户选择加入：该草稿仍引用本计划中间产物", draft=name)
            planned_drafts[name] = p
            planned_names.add(name)
    elif extra_drafts:
        add("error", "extra_drafts", "draft_dir", "",
            "添加引用者必须与“连同剪映草稿删除”一起使用")
        errors.append("extra_drafts")

    for kind, p, version, residue_reason in shared:
        why = _protected(p, source_dir)
        if why:
            add("protected", kind, kind, p, why)
            continue
        if kind == "workdir" and intermediates_only and _has_mp4(p):
            add("keep", kind, kind, p, "含 MP4，只清中间产物时禁止整目录删除")
            continue
        if owners is None:
            add("keep", kind, kind, p, "无法确认草稿引用关系，保守保留")
            continue
        refs = refs_by_path.get(_real(p), [])
        remaining = [n for n in refs if n not in planned_names]
        planned_refs = [n for n in refs if n in planned_names]
        if remaining:
            ref_items = []
            for name in remaining:
                ddir = verified_ref_dir(name)
                block = _protected(ddir, source_dir) if ddir else "草稿路径不可核验"
                ref_items.append({
                    "draft": name, "draft_dir": ddir,
                    "selectable": bool(allow_drafts and ddir and not block),
                    "reason": block or ("需启用连草稿清理" if not allow_drafts else ""),
                })
            reason = "仍被草稿引用: " + "、".join(remaining)
            if planned_refs:
                reason += "；同计划删除: " + "、".join(planned_refs)
            add("keep", kind, kind, p, reason,
                referencers=ref_items, planned_referencers=planned_refs)
            continue
        if refs:
            depends = [planned_drafts[n] for n in refs if n in planned_drafts]
            if len(depends) != len(refs):
                add("keep", kind, kind, p, "无法核验全部同计划引用草稿，保守保留")
                continue
            add("delete", kind, kind, p,
                "待删除——需在草稿删除成功后执行: " + "、".join(refs),
                depends_on=depends, draft_dependencies=refs)
            continue
        add("delete", kind, kind, p, residue_reason, version)

    # 成品缺件清单：只把「导出没成功」（缺 mp4 / progress 未完成）的版本列为失败
    # 任务残留，封面缺件不再算冲突。audits 已预跑，这里复用，不重复扫盘。
    if (not intermediates_only) or preserve_artifacts:
        for prof, res in audits.items():
            if not res.get("product_ok"):
                conflicts.append((index[prof]["draft"], prof,
                                  res.get("product_missing") or []))

    if not intermediates_only:
        targets = [profile] if profile else sorted(index)
        for prof in targets:
            ent = index[prof]
            if ent.get("state") == "archived":
                continue  # 已归档：成品在归档池，绝不把池里的成品当本地残留删
            if _in_archive(ent.get("export_dir")) or _in_archive(ent.get("export_file")):
                continue  # 路径落在归档池：硬守卫，不看 state 也一律不删
            if preserve_artifacts and prof in preserved:
                continue  # 归档异常但本地仍有完整成品：保留防误删（keep 块显式标注）
            draft = ent["draft"]
            ef, ed = ent.get("export_file") or "", ent.get("export_dir") or ""
            if not ef and not ed:
                if ent.get("state") == "exported":
                    add("error", draft, "export_bundle", "",
                        "清单显示已导出但没有任何成品路径（export_file/export_dir 均缺）",
                        prof)
                    errors.append(draft)
                elif ent.get("state") != "cleaned":
                    add("warn", draft, "export_bundle", "",
                        "找不到成品路径，本次只清中间产物", prof)
                continue
            parent = os.path.dirname(os.path.abspath(ef)) if ef else ""
            bundle = ""
            if ed and os.path.basename(os.path.abspath(ed)) == draft:
                bundle = os.path.abspath(ed)
            elif ef and os.path.basename(parent) == draft:
                bundle = parent
            if bundle:
                if not _isdir(bundle):
                    continue
                why = _protected(bundle, source_dir)
                if why:
                    add("protected", "export_bundle", "export_bundle", bundle, why)
                    continue
                add("delete", "export_bundle", "export_bundle", bundle, "", prof)
                side = os.path.join(os.path.dirname(bundle), draft + ".progress.json")
                if _exists(side):
                    add("delete", "progress_side", "export_file", side, "", prof)
            else:
                stem = os.path.splitext(os.path.abspath(ef))[0]
                for label, kind, p in (
                        ("export_file", "export_file", os.path.abspath(ef)),
                        (f"{os.path.basename(stem)}.progress.json", "export_file",
                         stem + ".mp4.progress.json"),
                        (f"{os.path.basename(stem)}-封面.jpg", "export_file",
                         stem + "-封面.jpg")):
                    if not _exists(p):
                        continue
                    why = _protected(p, source_dir)
                    if why:
                        add("protected", label, kind, p, why)
                        continue
                    add("delete", label, kind, p, "", prof)

        # 清单里没有成品的版本（导出中途被杀）：补齐空目录 / 同级心跳的清理
        planned = {_real(it["path"]) for it in items if it.get("path")}
        for t in _orphan_export_residue(index, manifests, group, profile):
            if _real(t[3]) in planned:
                continue
            add(*t)

    if preserve_artifacts:
        # 只把「本地仍有完整成品」的版本（preserved）显式标为保留：好活不动，
        # 防归档冲突误删；失败/不完整任务已在上方正常纳入清理。
        keep_reason = "归档未通过但本地有完整成品：已保留防误删（请检查归档冲突后重归档）"
        seen_keep = set()
        for prof in sorted(preserved):
            ent = index[prof]
            draft = ent["draft"]
            ef, ed = ent.get("export_file") or "", ent.get("export_dir") or ""
            parent = os.path.dirname(os.path.abspath(ef)) if ef else ""
            bundle = ""
            if ed and os.path.basename(os.path.abspath(ed)) == draft:
                bundle = os.path.abspath(ed)
            elif ef and os.path.basename(parent) == draft:
                bundle = parent
            if bundle and _isdir(bundle) and _real(bundle) not in seen_keep:
                add("keep", "export_bundle", "export_bundle", bundle, keep_reason, prof)
                seen_keep.add(_real(bundle))
            elif ef and _isfile(ef) and _real(ef) not in seen_keep:
                add("keep", "export_file", "export_file", os.path.abspath(ef),
                    keep_reason, prof)
                seen_keep.add(_real(ef))
            dd = ent.get("draft_dir") or ""
            if dd and _isdir(dd) and _real(dd) not in seen_keep:
                add("keep", "draft_dir", "draft_dir", dd, keep_reason, prof)
                seen_keep.add(_real(dd))

    # 所有来源汇总后统一执行归档硬保护，避免 orphan 残留发现把已跳过项重新加入。
    archived_profiles = {prof for prof, ent in index.items()
                         if ent.get("state") == "archived"}
    for it in items:
        if it.get("action") != "delete" or not it.get("path"):
            continue
        in_pool = _in_archive(it["path"])
        archived_product = (it.get("kind") in ("export_bundle", "export_file")
                            and it.get("version") in archived_profiles)
        if in_pool or archived_product:
            it["action"] = "protected"
            it["reason"] = ("归档池内路径受保护，禁止清理" if in_pool
                            else "已归档版本的成品路径受保护")
    return items, conflicts, errors


def _mark_cleaned(ent, profile):
    """把该版本清单标 cleaned（幂等重跑不再判缺件）；只写清单，不读 job。"""
    name = ent["draft"]
    mp = sm._manifest_path(name)
    try:
        with open(mp, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    ver = data.setdefault("versions", {}).setdefault(profile, {})
    ver.setdefault("draft", name)
    if ent.get("export_file"):
        ver.setdefault("export_file", ent["export_file"])
    if ent.get("export_dir"):
        ver.setdefault("export_dir", ent["export_dir"])
    ver["state"] = "cleaned"
    try:
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"  [warn] 回写清单 state=cleaned 失败: {e}")


def run(draft_name, dry_run=False, include_drafts=False, require_receipts=False,
        intermediates_only=False, profile=None, force=False, manifest_dir=None,
        archive_clean=False, extra_drafts=None, preserve_artifacts=False):
    """手工清理单部剧；返回 0/1/2（与默认 clean 的 rc 语义一致）。"""
    if manifest_dir:
        sm.MANIFEST_DIR = os.path.abspath(manifest_dir)
    if require_receipts:
        print("  [错误] --require-receipts 依赖 cover_job 回执，手工模式不支持")
        return 1
    profile = str(profile or "").strip().lower()
    if profile and intermediates_only:
        print("  [错误] --intermediates-only 不能与 --profile 同用")
        return 1
    manifests = sm._all_manifests()
    if draft_name not in manifests:
        print(f"无记录: {draft_name}")
        return 1
    group = _group(manifests, draft_name)
    base = min(group, key=len) or draft_name
    index = _index(manifests, group, base)
    if profile and profile not in index:
        print(f"  [错误] 该剧没有 profile={profile} 的版本；现有: "
              + "、".join(f"{p}={index[p]['draft']}" for p in sorted(index)))
        return 1
    source_dir = ""
    for n in group:
        source_dir = source_dir or ((manifests[n][1].get("paths") or {})
                                    .get("source_dir") or "")
    title = manifests[draft_name][1].get("draft_name", draft_name)
    print(f"清理 [{title}]（手工判定层，profile={profile or '全部'}）:")
    print("  [模式] 只读清单 + 磁盘事实；不读 job.json / cover_job / 锁状态文件")
    if preserve_artifacts:
        print("  [模式] 归档未通过保护：只保留本地仍有完整成品的版本；失败任务照常清理")
    elif intermediates_only:
        print("  [模式] intermediates-only：只清 __jycache__ / _work_*，成品不动"
              + ("；归档后流程可显式连草稿删除" if archive_clean and include_drafts else ""))
    elif profile:
        print(f"  [模式] 单版本清理：共享中间产物保留（共 {len(index)} 个版本）")

    items, conflicts, errors = build_plan(
        index, group, manifests, include_drafts=include_drafts, profile=profile,
        intermediates_only=intermediates_only, archive_clean=archive_clean,
        extra_drafts=extra_drafts, preserve_artifacts=preserve_artifacts)

    total = 0
    ready = []
    seen = set()

    def emit_meta(it):
        if not dry_run or not (it.get("referencers") or it.get("depends_on")
                               or it.get("planned_referencers")):
            return
        meta = {k: it[k] for k in (
            "action", "label", "kind", "path", "reason", "referencers",
            "planned_referencers", "depends_on", "draft_dependencies") if k in it}
        print("  [plan-meta] " + json.dumps(meta, ensure_ascii=False))

    for it in items:
        act, label, p, reason = it["action"], it["label"], it["path"], it["reason"]
        if p:
            rp = _real(p)
            if rp in seen:
                continue
            seen.add(rp)
        if act == "error":
            print(f"  [错误] {label}: {reason}")
            continue
        if act == "protected":
            print(f"  [受保护] {label}: {p}（{reason}）")
            continue
        if act == "warn":
            print(f"  [warn] {label}: {reason}")
            continue
        if act == "keep":
            print(f"  [保留] {label}: {p}（{reason}）")
            emit_meta(it)
            continue
        it["size"] = sm._entry_size(it["kind"], p)
        total += it["size"]
        ready.append(it)
        suffix = f"（{reason}）" if reason else ""
        print(f"  [{'计划' if dry_run else '待删'}] {label}: {p} "
              f"({sm._fmt(it['size'])}){suffix}")
        emit_meta(it)
    print(f"  合计: {sm._fmt(total)}")
    if errors:
        print("  [中止] 计划存在错误，未执行任何删除")
        return 2
    if conflicts:
        if force:
            print("  [提示] --force：跳过成品三件套校验（手工层不写强制留痕）")
        else:
            tag = "（dry-run 仅提示）" if dry_run else ""
            print(f"  [告警] 导出未完成（缺 mp4 / progress.done），按失败任务残留处理{tag}：")
            for n, _p, missing in conflicts:
                for m in missing:
                    print(f"    - {n}: {m}")
            if preserve_artifacts:
                # 归档未通过保护：缺件如实列出；本地仍有完整成品的版本保留，失败任务照常清理。
                print("  本地仍有完整成品的版本已保留（防归档冲突误删）；失败任务本次照常清理")
            elif not dry_run:
                # 「清空重跑」场景（独立 clean，非归档联动）：成品不全本身就是
                # 待清理的残留（典型是任务在分离音频/收尾阶段失败，只留下半成品）。
                # 只把缺件如实列出，其余产物照常清理；真删不掉的由 had_failures 汇总。
                print("  仍按清理执行：不完整成品视作残留，与中间产物一并清理")
    if dry_run:
        print("  （dry-run：未执行任何删除，记录未改动）")
        if source_dir:
            print(f"  （{'剧集目录将由归档步骤整体迁移' if archive_clean else '源视频目录保留不动'}"
                  f": {source_dir}）")
        return 0

    ok, lock_note = mg.acquire_export_lock(f"manual_clean {draft_name}")
    if not ok:
        print(f"  ⛔ {lock_note}")
        return 1
    if lock_note:
        print(f"  [锁] {lock_note}")
    try:
        deleted = []
        deleted_drafts = set()
        had_failures = False
        # 无依赖的中间产物/成品仍先删；草稿其次；依赖这些草稿的目录最后。
        # 同层内按路径深度倒序：先删子项再删父目录，避免「workdir 已删掉
        # 里面的 mp4，再删 mp4 时报不存在」被误判为失败。
        ready.sort(key=lambda it: (2 if it.get("depends_on") else
                                   1 if it.get("kind") == "draft_dir" else 0,
                                   -len(it["path"] or "")))
        for it in ready:
            label, p = it["label"], it["path"]
            deps = it.get("depends_on") or []
            missing_deps = [d for d in deps if _real(d) not in deleted_drafts]
            if missing_deps:
                had_failures = True
                names = it.get("draft_dependencies") or missing_deps
                print(f"  [跳过] {label}: {p}（引用草稿未成功删除: "
                      + "、".join(names) + "）")
                continue
            if not os.path.exists(p):
                # 已随上级目录（如 workdir）一起删掉，不算失败。
                print(f"  [跳过] {label}: {p}（已随上级目录删除）")
                if it.get("kind") == "draft_dir":
                    deleted_drafts.add(_real(p))
                continue
            # 执行前最后防线：计划生成后新出现的 MP4 同样受保护，不能整目录 rmtree。
            if (intermediates_only and it.get("kind") == "workdir"
                    and os.path.isdir(p) and _has_mp4(p)):
                print(f"  [保留] {label}: {p}（含 MP4，只清中间产物时禁止整目录删除）")
                continue
            if label == "progress_side":
                print(f"  [心跳] {p}（残留，随成品目录一并清理）")
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            else:
                try:
                    os.remove(p)
                except OSError as e:
                    had_failures = True
                    print(f"  [fail] {label}: {e}")
                    continue
            if not os.path.exists(p):
                print(f"  [已删] {label}: {p} ({sm._fmt(it['size'])})")
                deleted.append(it)
                if it.get("kind") == "draft_dir":
                    deleted_drafts.add(_real(p))
            else:
                had_failures = True
                print(f"  [失败] {label}: {p}")
        marks = [it for it in deleted
                 if it["kind"] == "export_bundle"
                 or (it["kind"] == "export_file" and it["label"] == "export_file")]
        for prof in sorted({it["version"] for it in marks if it["version"]}):
            _mark_cleaned(index[prof], prof)
    finally:
        mg.release_export_lock()
    if source_dir:
        print(f"  （{'剧集目录将由归档步骤整体迁移' if archive_clean else '源视频目录保留不动'}"
              f": {source_dir}）")
    return 1 if had_failures else 0


def main(opt):
    """CLI 分流入口：opt 来自 stream_manifest._parse_clean_args。"""
    if opt.get("manifest_dir"):
        sm.MANIFEST_DIR = os.path.abspath(opt["manifest_dir"])
    if not opt.get("all") and not opt.get("job"):
        print(sm.__doc__)
        return 1
    if opt.get("all") and opt.get("profile"):
        print("[错误] --all 与 --profile 不能同时使用")
        return 1
    names = sm._manifest_names() if opt.get("all") else [opt["job"]]
    if not names:
        print("（无任何记录）")
        return 0
    skipped = []
    for n in names:
        rc = run(n, dry_run=opt.get("dry_run", False),
                 include_drafts=opt.get("include_drafts", False),
                 require_receipts=opt.get("require_receipts", False),
                 intermediates_only=opt.get("intermediates_only", False),
                 profile=opt.get("profile"), force=opt.get("force", False),
                 extra_drafts=opt.get("extra_drafts") or [])
        if rc != 0:
            skipped.append(n)
        print()
    if skipped:
        print("跳过（严格模式/无记录/产物缺件）:")
        for n in skipped:
            print(f"  - {n}")
        return 1
    return 0
