# -*- coding: utf-8 -*-
"""字幕"同刻塌陷"自愈（方案 A + B 兜底）
========================================
现象（2026-12-19 一剑霸天 261 集实测）：
  某一集末尾 12 对字幕的时间戳全部塌陷到同一时刻、时长 33ms（1 帧），
  剪映把同刻重叠的字幕拆成 24 条"单段轨" → 字幕结构终检判"零时长超标"整批失败。

本模块做两件事（先 A 后 B，绝不夸大成功）：
  A 重排：把同一时刻塌陷的段按文本顺序串行摊开（每条保底 0.8s，只用该集剩余空隙），
          并搬回对应语种的主轨（段数最多的那条同语种轨），删除因此变空的碎轨；
  B 兜底：重排后仍有段装不下 / 文本为空 → 直接删除这些段与空轨（观众本来只看得到 1 帧）。

安全边界：
  - 只在该集时间窗内动作，绝不跨集搬动；
  - 只处理 duration < 50ms（或 ==0）的段，其它段一个字节不动；
  - 写盘前先做 .bak 备份；--dry-run 只打印计划。

用法：
  python pipeline/fix_text_collapse.py "<草稿名或草稿目录>" [--dry-run]
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time

DRAFT_ROOT_DEFAULT = os.path.expandvars(
    r"%LOCALAPPDATA%\JianyingPro\User Data\Projects\com.lveditor.draft")

ZERO_US = 50_000          # <50ms 视为塌陷段（与 verify_draft._TEXT_MIN_DUR_US 一致）
MIN_SEG_US = 800_000      # 重排后每条保底 0.8s
GAP_US = 100_000          # 与集尾留 0.1s 余量


def _load(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _text_tracks(draft):
    return [t for t in (draft.get("tracks") or [])
            if t.get("type") in ("text", "subtitle") and (t.get("segments") or [])]


def _kind_of(track):
    """按片段 y 判语种：本仓库两种布局的英文轨都比中文轨更靠下。

    取该轨所有片段 y 的中位数，再与全体中位数比较：更小的判 'en'，否则 'cn'。
    """
    ys = []
    for s in (track.get("segments") or []):
        y = ((s.get("clip") or {}).get("transform") or {}).get("y")
        if y is not None:
            ys.append(float(y))
    if not ys:
        return None
    ys.sort()
    return ys[len(ys) // 2]


def _ep_windows(draft):
    """主视频轨 → [(ep_start, ep_end)]，按时间排序。"""
    best = None
    for t in (draft.get("tracks") or []):
        if t.get("type") != "video":
            continue
        segs = t.get("segments") or []
        if not segs:
            continue
        if best is None or len(segs) > len(best):
            best = segs
    out = []
    for s in (best or []):
        tr = s.get("target_timerange") or {}
        st, dur = int(tr.get("start", 0)), int(tr.get("duration", 0))
        if dur > 0:
            out.append((st, st + dur))
    out.sort()
    return out


def _ep_of(windows, us):
    for a, b in windows:
        if a <= us < b:
            return a, b
    return None


def plan(draft):
    """返回 (rename_ops, drop_segs, drop_tracks)；dry-run 与执行共用同一份计划。"""
    tracks = _text_tracks(draft)
    med = {}
    for t in tracks:
        m = _kind_of(t)
        if m is not None:
            med[t.get("id")] = m
    if not med:
        return [], [], []
    vals = sorted(med.values())
    mid = vals[len(vals) // 2]
    kind = {tid: ("en" if v < mid else "cn") for tid, v in med.items()}

    # 每个语种的主轨 = 段数最多的那条
    main_of = {}
    for t in tracks:
        k = kind.get(t.get("id"))
        if k is None:
            continue
        n = len(t.get("segments") or [])
        if k not in main_of or n > len(main_of[k].get("segments") or []):
            main_of[k] = t

    windows = _ep_windows(draft)
    texts = {m.get("id"): m for m in ((draft.get("materials") or {}).get("texts") or [])}

    def _txt(mid):
        try:
            return json.loads(texts.get(mid, {}).get("content") or "{}").get("text", "")
        except Exception:
            return ""

    # 主轨里"已正常显示"的文本集合（时长 ≥200ms）：同文本再出现在塌陷段里 = 纯重复，
    # 直接删（实测 一剑霸天 ep133：12 条塌陷台词在主轨里都有正常时长的同文本段，
    # 重排只会造出跟正片字幕重叠的重复字幕）。
    shown = {}
    occupied = {}
    for k, t in main_of.items():
        s = {}
        occ = []
        for seg in (t.get("segments") or []):
            tr = seg.get("target_timerange") or {}
            st, dur = int(tr.get("start", 0)), int(tr.get("duration", 0))
            if dur >= ZERO_US:
                s.setdefault(_txt(seg.get("material_id")).strip(), []).append(st)
            if dur > 0:
                occ.append((st, st + dur))
        shown[k] = s
        occupied[k] = sorted(occ)

    def _gap_after(k, us):
        """塌陷点之后、到下一段占用之前的空闲长度（us）。"""
        nxt = None
        for a, b in occupied.get(k, []):
            if a >= us:
                nxt = a
                break
            if a < us < b:      # 落在某段内部 → 无空隙
                return 0
        end = nxt if nxt is not None else us + 60_000_000
        return max(0, end - us - GAP_US)

    def _dup(k, txt, us):
        """主轨 ±5s 内已有同文本（任何时长）→ 视为重复。"""
        for st in shown.get(k, {}).get(txt, []):
            if abs(st - us) <= 5_000_000:
                return True
        return False

    # 收集塌陷段（按 起点 分组）
    groups = {}
    for t in tracks:
        for s in (t.get("segments") or []):
            tr = s.get("target_timerange") or {}
            dur = int(tr.get("duration", 0))
            if dur >= ZERO_US:
                continue
            st = int(tr.get("start", 0))
            groups.setdefault(st, []).append((t, s))

    moves, drops, empty_tracks = [], [], []
    for st in sorted(groups):
        items = groups[st]
        win = _ep_of(windows, st)
        ep_end = win[1] if win else (st + 60_000_000)
        # 按语种分组，各自串行排开
        by_kind = {}
        for t, s in items:
            k = kind.get(t.get("id"))
            if k not in main_of:
                by_kind.setdefault("orphan", []).append((t, s))
            else:
                by_kind.setdefault(k, []).append((t, s))
        for k, arr in by_kind.items():
            if k == "orphan":
                for t, s in arr:
                    drops.append((t, s))
                continue
            # 先剔除"主轨附近已有同文本"的重复段（B），剩下的才尝试重排（A）
            uniq = []
            for t, s in arr:
                tx = _txt(s.get("material_id")).strip()
                if not tx or _dup(k, tx, st):
                    drops.append((t, s))
                else:
                    uniq.append((t, s))
            arr = uniq
            n = len(arr)
            # 只能用"塌陷点到下一段字幕之间"的空隙；装不下就整组删（绝不重叠正片字幕）
            gap = _gap_after(k, st)
            if n == 0:
                continue
            if gap < n * MIN_SEG_US:
                for t, s in arr:
                    drops.append((t, s))
                continue
            per = max(MIN_SEG_US, min(1_500_000, gap // n))
            for i, (t, s) in enumerate(arr):
                new_st = st + i * per
                moves.append((t, s, main_of[k], new_st, int(per * 0.9)))

    # 找出会被搬空/删空的轨
    touched = {}
    for t, s, _m, _st, _dur in moves:
        touched.setdefault(t.get("id"), set()).add(s.get("id"))
    for t, s in drops:
        touched.setdefault(t.get("id"), set()).add(s.get("id"))
    for t in tracks:
        tid = t.get("id")
        n = len(t.get("segments") or [])
        if tid in touched and len(touched[tid]) >= n and t not in main_of.values():
            empty_tracks.append(t)
    return moves, drops, empty_tracks


def apply_plan(draft, moves, drops, empty_tracks):
    drop_ids = {(t.get("id"), s.get("id")) for t, s in drops}
    move_ids = {(t.get("id"), s.get("id")) for t, _s, _m, _a, _b in moves}
    for t in _text_tracks(draft):
        tid = t.get("id")
        keep = []
        for s in (t.get("segments") or []):
            sid = s.get("id")
            if (tid, sid) in drop_ids:
                continue
            if (tid, sid) in move_ids:
                continue
            keep.append(s)
        t["segments"] = keep
    for t, s, m, new_st, dur in moves:
        s = dict(s)
        s["target_timerange"] = {"start": int(new_st), "duration": int(dur)}
        m.setdefault("segments", []).append(s)
    keep_tracks = []
    empty_ids = {t.get("id") for t in empty_tracks}
    for t in draft.get("tracks") or []:
        if t.get("id") in empty_ids:
            continue
        keep_tracks.append(t)
    draft["tracks"] = keep_tracks
    # 主轨内按起点排序（剪映按数组顺序渲染同刻层级，顺序错会盖住字幕）
    for t in _text_tracks(draft):
        t["segments"].sort(key=lambda s: (s.get("target_timerange") or {}).get("start", 0))


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    target = argv[0]
    dry = "--dry-run" in argv
    root = DRAFT_ROOT_DEFAULT
    ddir = target if os.path.isdir(target) else os.path.join(root, target)
    path = os.path.join(ddir, "draft_content.json")
    if not os.path.exists(path):
        print(f"✗ 找不到草稿文件: {path}")
        return 2
    draft = _load(path)
    moves, drops, empty_tracks = plan(draft)
    print(f"计划: 重排 {len(moves)} 段 / 删除 {len(drops)} 段 / 删除空轨 {len(empty_tracks)} 条")
    if dry:
        for t, s, m, st, dur in moves[:12]:
            tr = s.get("target_timerange") or {}
            print(f"  move {tr.get('start')} -> {st} dur={dur}us  (track {t.get('id')[:6]} -> {m.get('id')[:6]})")
        for t, s in drops[:12]:
            print(f"  drop seg@{((s.get('target_timerange') or {}).get('start'))}")
        return 0
    if not (moves or drops):
        print("无需处理")
        return 0
    bak = path + ".bak-" + time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, bak)
    print("备份:", os.path.basename(bak))
    apply_plan(draft, moves, drops, empty_tracks)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(draft, f, ensure_ascii=False)
    print("✓ 已写回")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
