# -*- coding: utf-8 -*-
"""同一条剧分账号发布：复用已剪辑好的草稿，只换预设组，生成独立新草稿。

典型流程：
  A 账号：正常跑 pipeline，得到「剧名_第01-20集串流」
  B 账号：不改视频/字幕/翻译/人声分离，只把自己的预设层换上去

  py -3.12 pipeline/rebase_presets.py "剧名_第01-20集串流" --profile B
  py -3.12 pipeline/rebase_presets.py "剧名_第01-20集串流" --profile B --export

默认新草稿名 = 源草稿名 + "_" + 预设组名（如 剧名_第01-20集串流_B）；
导出落点按草稿名分目录，两条草稿互不覆盖。
"""
import argparse
import json
import os
import subprocess
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from preset_ops import clone_draft_with_presets  # noqa: E402


def _infer_job_dir(source):
    """从源草稿引用的视频路径反推 cover_job（找不到返回 None）。"""
    from pipeline import DRAFT_ROOT
    d = source if os.path.isdir(source) else os.path.join(DRAFT_ROOT, source)
    cp = os.path.join(d, "draft_content.json")
    if not os.path.isfile(cp):
        return None
    try:
        with open(cp, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    for m in (data.get("materials") or {}).get("videos") or []:
        p = m.get("path")
        if not (p and os.path.isabs(p)):
            continue
        cur = os.path.dirname(p)
        for _ in range(4):
            jd = os.path.join(cur, "cover_job")
            if os.path.isdir(jd):
                return jd
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    return None


def _draft_duration_s(draft_name):
    """草稿时间线总时长（秒）：换预设重导时没有旧成品，导出进度靠它估总量。

    与 series_runner / batch_runner 同口径；读不到返回 None（导出照常，仅无百分比）。
    """
    from pipeline import DRAFT_ROOT
    path = os.path.join(DRAFT_ROOT, draft_name, "draft_content.json")
    try:
        with open(path, encoding="utf-8-sig") as f:
            draft = json.load(f)
        us = 0
        for track in draft.get("tracks") or []:
            for seg in track.get("segments") or []:
                tr = seg.get("target_timerange") or {}
                us = max(us, int(tr.get("start", 0)) + int(tr.get("duration", 0)))
        return round(us / 1e6, 3) if us > 0 else None
    except Exception:
        return None


def _tuning(key, default):
    """读 presets.json → ui_tuning.<key>（白名单策略参数）；失败/未配用 default。"""
    try:
        from export_config import get_ui_tuning
        v = get_ui_tuning(key, default)
        return default if v is None else v
    except Exception:
        return default


# 导出「停滞检测」：有进展就不杀（与 pipeline_ui/ui_pipeline.py、
# pipeline/batch_runner.py 同口径）。不按总时长截断，慢机器/长剧只要还在写盘就一直导。
# 真卡死由导出器自带看门狗先判（出产物后 180s、启动最长 1800s 无增长），
# 本窗口只兜「子进程整体冻死」的极小概率场景，故须 > 1800s。
_EXPORT_STALL_MIN_S = float(_tuning('export_stall_min', 35)) * 60
_EXPORT_STALL_POLL_S = float(_tuning('export_stall_poll_s', 5))


def _export_stall_metrics(draft_name, out_path, export_root=None):
    """导出进展指标 {名: 数值}，任一变化即算有进展。
    用「变化」而非「增大」，兼容重导出时体积/百分比归零重置（也是活动）。"""
    m = {}
    bundle = os.path.dirname(out_path)
    cands = [out_path + '.progress.json',
             os.path.join(bundle, draft_name + '.progress.json'),
             os.path.join(os.path.dirname(bundle),
                          os.path.basename(bundle) + '.progress.json')]
    if export_root:
        cands.append(os.path.join(export_root, draft_name + '.progress.json'))
    for p in cands:
        try:
            if not os.path.isfile(p):
                continue
            with open(p, encoding='utf-8') as f:
                rec = json.load(f)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        for key, name in (('size', 'jsize'), ('exported_mb', 'mb'),
                          ('percent_value', 'pct')):
            try:
                v = float(rec[key])
            except (KeyError, TypeError, ValueError):
                continue
            if v > 0:
                m[name] = v
        break
    try:
        if os.path.isfile(out_path):
            m['mp4'] = float(os.path.getsize(out_path))
    except OSError:
        pass
    return m


def _cleanup_export_timeout(proc):
    """超时后定向停止剪映与包装进程；任一状态无法确认都返回 False。"""
    confirmed = True
    try:
        examples = os.path.join(_REPO, ".trae", "skills", "jianying-editor", "examples")
        if examples not in sys.path:
            sys.path.insert(0, examples)
        from jy_instance import JyInstance
        if JyInstance().kill() is not True:
            print("⚠️ 剪映旧进程尚未确认消失")
            confirmed = False
    except Exception as e:
        print(f"⚠️ 停止剪映状态无法确认: {e}")
        confirmed = False
    try:
        if proc.poll() is None:
            proc.kill()
        proc.communicate(timeout=10)
    except Exception as e:
        print(f"⚠️ 回收导出包装进程失败: {e}")
        confirmed = False
    try:
        stopped = proc.poll() is not None
    except Exception:
        stopped = False
    return confirmed and stopped


def _export(draft_name, export_dir=None, export_timeout_min=None, retries=None):
    import export_config as pc
    exporter = os.path.join(_REPO, ".trae", "skills", "jianying-editor",
                            "examples", "robust_auto_export.py")
    if not os.path.isfile(exporter):
        print(f"⚠️ 找不到导出脚本: {exporter}")
        return False
    out = pc.export_mp4_path(draft_name, export_dir or None)
    cmd = [sys.executable, exporter, draft_name, out,
           "--move", "--fallback-dir", export_dir or pc.get_export_dir()]
    if retries is not None:
        cmd += ["--retries", str(retries)]
    expect_s = _draft_duration_s(draft_name)
    if expect_s:
        cmd += ["--expect-duration", ("%g" % expect_s)]
    print(f"\n🎬 导出: {draft_name} → {out}"
          + (f"（草稿 {expect_s}s，预估约 {expect_s * 1.05:.0f} MB）" if expect_s else ""))
    # 停滞检测（与 UI/batch 统一）：有进展就不杀，不按总时长截断。
    # export_timeout_min 语义 = 零进展窗口下限（None 用默认 _EXPORT_STALL_MIN_S）。
    stall_s = max(_EXPORT_STALL_MIN_S,
                  float(export_timeout_min) * 60
                  if export_timeout_min is not None else 0.0)
    print(f"  导出停滞窗口 {stall_s/60:g}min（有进展就不杀，零进展才判卡死）")
    proc = subprocess.Popen(cmd)
    prev_metrics = {}
    last_change = time.time()
    while proc.poll() is None:
        cur = _export_stall_metrics(draft_name, out, export_dir)
        if any(prev_metrics.get(k) != cur[k] for k in cur):
            last_change = time.time()
        prev_metrics = cur
        if time.time() - last_change >= stall_s:
            print(f"❌ 导出停滞（{stall_s/60:g}min 零进展）: {draft_name}")
            # None = 清理未确认；main 用专用退出码阻止 UI 继续下一克隆版。
            return False if _cleanup_export_timeout(proc) else None
        time.sleep(_EXPORT_STALL_POLL_S)
    return proc.returncode == 0


def main():
    ap = argparse.ArgumentParser(description="复用已剪辑草稿，替换预设组后生成独立新草稿")
    ap.add_argument("source", help="源草稿名或草稿目录（A 已剪辑好的草稿）")
    ap.add_argument("--profile", default=None, metavar="b",
                    help="预设组名（配置里写 presets_b；这里写 b 或 presets_b 均可）；"
                         "不传则用 default_preset_profile / presets 默认组")
    ap.add_argument("--name", default=None, help="新草稿名（默认 源草稿名_预设组名）")
    ap.add_argument("--overwrite", action="store_true", help="新草稿已存在时覆盖")
    ap.add_argument("--job-dir", default=None,
                    help="cover_job 目录（用于取该预设组的竖版封面）；不传则从草稿视频路径反推")
    ap.add_argument("--export", action="store_true", help="生成后立即导出")
    ap.add_argument("--export-dir", default=None, help="本作业成品导出根目录（默认读 presets.json）")
    ap.add_argument("--export-timeout", type=float, default=None, metavar="分钟",
                    help="本作业单次导出超时分钟数（默认不限外层等待）")
    ap.add_argument("--retries", type=int, default=None,
                    help="本作业导出重试次数（默认 exporter 内置值）")
    ap.add_argument("--cover-fallback", choices=("abort", "source"), default="abort",
                    help="预设组缺少竖版封面时：abort=抽帧兜底（抽不到则中止）；"
                         "source=直接复用源草稿封面")
    ap.add_argument("--cover-image", default=None,
                    help="该版本的显式封面图（优先级最高：高于组封面自动发现与 --cover-fallback）")
    args = ap.parse_args()

    job_dir = args.job_dir or _infer_job_dir(args.source)
    if job_dir:
        print(f"🗂️ 版本封面来源: {job_dir}")
    else:
        print("⚠️ 未定位到 cover_job：扩展版本将改用源草稿主轨视频抽帧兜底（A 版沿用源封面）")

    try:
        r = clone_draft_with_presets(
            source=args.source,
            target_name=args.name,
            preset_profile=args.profile,
            overwrite=args.overwrite,
            job_dir=job_dir,
            cover_fallback=args.cover_fallback,
            cover_image=args.cover_image,
        )
    except Exception as e:
        print(f"❌ {e}")
        sys.exit(1)

    print(f"\n✅ 新草稿已生成: {r['target']}")
    print(f"   源草稿 : {r['source']}")
    print(f"   预设组 : {r['profile'] or '(无)'} → {r['presets'] or '未合并任何预设'}")
    print(f"   封面   : {r['cover'] or '(无)'}（来源: {r.get('cover_source') or 'source_draft'}）")
    print(f"   剥离   : 轨道 {r['stripped']['tracks']} / 素材 {r['stripped']['materials']}")
    print(f"   时长   : {r['duration_us'] / 1e6:.2f}s")

    if args.export:
        ok = _export(r["target"], export_dir=args.export_dir,
                     export_timeout_min=args.export_timeout, retries=args.retries)
        if ok is None:
            print("⛔ 上次导出清理未确认，禁止继续后续版本")
            sys.exit(3)
        if ok:
            try:
                from pipeline import clear_export_stale
                clear_export_stale(r["target"])
            except Exception:
                pass
            # 写时确权：同步记一份成品出身（sidecar + E2），失败不影响结果
            try:
                import freshness
                from pipeline import export_mp4_path
                _jd = _infer_job_dir(r["target"])
                _out = export_mp4_path(r["target"], args.export_dir or None)
                if _jd and os.path.isfile(_out):
                    freshness.record_export(
                        _jd, freshness.version_for_draft(_jd, r["target"]),
                        r["target"], _out)
            except Exception:
                pass
        else:
            sys.exit(1)


if __name__ == "__main__":
    main()
