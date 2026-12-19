"""剧集批量流水线：整季视频 → 跑 pipeline（剪映云ASR + 翻译 + 人声分离 + 草稿）。

用法:
  python batch_runner.py "<剧集根>\\10-六零糙汉：我靠打猎养全家"              # 整季（默认单草稿串流）
  python batch_runner.py <剧集目录> --per-episode                            # 逐集独立草稿（需多草稿并合并时才用）
  python batch_runner.py <剧集目录> --pattern "__jycache__\\*.mp4"           # 指定匹配
  python batch_runner.py <剧集目录> --only 3 --only 7                        # 只跑第3、7集
  python batch_runner.py <剧集目录> --only 20..30                            # 只跑第20到30集（区间）
  python batch_runner.py <剧集目录> --limit 2                                # 先跑2集试试
  python batch_runner.py <剧集目录> --no-cache                               # 忽略产物缓存，全量重算

特性:
- 默认单草稿串流：所有集按文件名 a→z 注入同一草稿主轨，一条中文字幕轨 + 一条英文字幕轨 + 每集一条 vocals 音轨
- --per-episode 逐集独立草稿：状态机 pending → running → done / failed，记录在 <workdir>/_batch_state.json，
  中断后重跑自动跳过 done，失败集可单独 --only 重试，跑完可 --auto-merge 合并
- 串行 + 每集间隔(--delay)，降低剪映云接口风控概率；单集失败不阻塞后续集
- 默认导出完成后自动质检（verify_export.py，隐含等待导出完成）；--no-verify 关闭
"""

import os
import re
import sys
import json
import time
import glob
import argparse
import traceback
import uuid

# 作为库被窗口化进程（pythonw，无控制台）导入时 sys.stdout 为 None，
# 这里不能在导入期无条件 reconfigure，否则控制台「仅导出」直接 import 失败。
for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None:
            _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(_HERE)                    # pipeline/ → 项目根
_SCRIPTS_DIR = os.path.join(_PROJECT_ROOT, "scripts")     # scripts/utils/notifier.py 在这里
sys.path.insert(0, _HERE)
sys.path.insert(0, _SCRIPTS_DIR)
sys.path.insert(0, os.path.join(_PROJECT_ROOT, "lib"))

import pipeline as pl  # noqa: E402
from no_window import NO_WINDOW, install_default_hidden, hidden_child_env  # noqa: E402
install_default_hidden()  # 无控制台托管时兜底隐藏所有子进程窗口（有控制台不生效）
from utils.notifier import toast as _toast  # noqa: E402
from export_config import export_mp4_path, parse_preset_profiles, preset_profile_name  # noqa: E402
import preset_ops as _po  # noqa: E402
import job_manifest as jm  # noqa: E402
import subtitle_guard  # noqa: E402


def _record_export_freshness(draft_name, out_mp4):
    """导出成功后记录成品出身（sidecar + E2 基线）；失败只告警。"""
    try:
        import freshness
        jd = freshness.job_dir_for_draft(draft_name)
        if jd and out_mp4 and os.path.isfile(out_mp4):
            freshness.record_export(jd, freshness.version_for_draft(jd, draft_name),
                                    draft_name, out_mp4)
    except Exception as e:
        print(f"  [warn] 记录成品新鲜度失败（忽略）: {e}")

try:
    import export_lock as _elock  # noqa: E402
except Exception:  # 锁模块缺失时退化为无锁（保持旧行为）
    _elock = None


def _ensure_jianying_closed(grace_s=15.0):
    """开跑前确保剪映已退出。

    剪映运行中会持有草稿的内存旧副本：pipeline 写盘 draft_content.json 后，
    剪映随后的自动保存会用旧副本回写，把封面 composition / 字幕改动整个覆盖
    （八仙 2026-11-02 实测：04:08 剪映回写导致封面丢失）。
    先优雅退出，超时未退再强杀；导出阶段会自动重新拉起剪映。
    """
    import jianying_proc as jp

    if not jp.running():
        return
    print("🛑 检测到剪映正在运行：为避免草稿被其内存旧副本回写覆盖（封面/字幕丢失），先关闭剪映")
    if jp.stop_jianying(grace_s=grace_s, force=False,
                        log_fn=lambda m: print(f"  {m}")):  # 优雅关闭（含子进程）
        return
    t0 = time.time()
    while time.time() - t0 < grace_s:
        if not jp.running():
            print("  ✅ 剪映已退出")
            return
        time.sleep(1)
    print("  ⚠️ 剪映未在时限内退出，强制结束")
    jp.stop_jianying(force=True, log_fn=lambda m: print(f"  {m}"))
    time.sleep(2)


def _close_jianying_after_batch(reason="批量导出结束"):
    """批内复用收尾：统一走 jianying_proc 的 WM_CLOSE（异常路径由 finally 保证调用）。"""
    import jianying_proc as jp

    if not jp.running():
        return
    print(f"🛑 {reason}：WM_CLOSE 关闭复用的剪映实例")
    if not jp.stop_jianying(grace_s=20.0, force=False,
                            log_fn=lambda m: print(f"  {m}")):
        print("  ⚠️ 剪映未在时限内正常退出（不影响已完成成品）")


def _ep_number(path, idx):
    """从文件名提取集数；提不出来就用序号。"""
    m = re.search(r"[第E]\s*(\d{1,3})\s*集", os.path.basename(path))
    if m:
        return int(m.group(1))
    m = re.search(r"(\d{1,3})", os.path.basename(path))
    if m:
        return int(m.group(1))
    return idx + 1


def _natural_key(path):
    """文件名自然排序（第2集 < 第10集）。"""
    s = os.path.basename(path)
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _parse_only(values):
    """把 --only 参数解析成 (集数集合, 开区间下限)。支持单个集数、闭区间（20..30 / 20-30）
    与只有下限的开区间（20..，表示第20集到最后一集），可混用。"""
    eps = set()
    open_min = None
    for v in values or []:
        raw = str(v).strip()
        m = re.fullmatch(r"(\d{1,4})\s*(?:\.\.|-)\s*(\d{1,4})", raw)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            eps.update(range(min(a, b), max(a, b) + 1))
            continue
        m = re.fullmatch(r"(\d{1,4})\s*\.\.", raw)
        if m:
            start = int(m.group(1))
            open_min = start if open_min is None else min(open_min, start)
            continue
        eps.add(int(raw))
    return eps, open_min


def _parse_version_covers(values, known_profiles, flag="--version-cover"):
    """解析逐版本封面：<预设组>=<图片路径>，可多次传入。

    只接受本次 --profile 里确实存在的克隆组（首组/主草稿封面仍由 --cover-image 指定）。
    组名拼错、路径为空、重复指定都直接报错，避免封面静默失效。
    返回 {归一化组名: 图片路径}。
    """
    covers = {}
    if not values:
        return covers
    known = list(known_profiles or [])
    for raw in values:
        text = str(raw or "").strip()
        if "=" not in text:
            raise ValueError(f"{flag} 需要 <预设组>=<图片路径>，收到: {text!r}")
        name, path = text.split("=", 1)
        prof = preset_profile_name(name)
        path = path.strip()
        if not prof:
            raise ValueError(f"{flag} 缺少预设组名: {text!r}")
        if not path:
            raise ValueError(f"{flag} 缺少图片路径: {text!r}")
        if prof not in known:
            raise ValueError(
                f"{flag} 的组 {prof!r} 不在本次 --profile 中"
                f"（{', '.join(known) or '未指定'}）；首组封面请用 --cover-image")
        if known and prof == known[0]:
            # 首组就是主草稿本身，--version-cover 只服务后续克隆组，避免"给了却不生效"
            raise ValueError(
                f"{flag} 不接受首组 {prof!r}（主草稿封面请用 --cover-image）")
        if prof in covers:
            raise ValueError(f"{flag} 重复指定组 {prof!r}")
        covers[prof] = path
    return covers


def _only_match(ep, only_eps, open_min):
    """单集是否命中 --only 选择：空选择=全选；开区间按「>= 下限」命中。"""
    if not only_eps and open_min is None:
        return True
    return ep in only_eps or (open_min is not None and ep >= open_min)


def _write_episode_map(draft_dir, draft_name, series_dir, cut_s):
    """写 episode_map.json 到草稿目录：草稿内集身份的唯一收口。

    结构 v1: {version, draft, series_dir, cut_s, created_at,
              episodes:[{seq 串流序号, ep 真实集号, demucs 目录名,
                         material 视频材质名, slot_start_us, slot_dur_us}]}
    供 _framefix_draft 按真实集号重排音频（旧实现误把 demucs 串流序号当集号，
    剧集从非第1集开始时整体错位）。原子写（.tmp + os.replace），全量覆盖幂等。
    """
    dp = os.path.join(draft_dir, "draft_content.json")
    with open(dp, encoding="utf-8") as f:
        d = json.load(f)
    mats_v = {m.get("id"): m for m in (d.get("materials") or {}).get("videos") or []}
    vtracks = [t for t in d.get("tracks") or [] if t.get("type") == "video"]
    if not vtracks:
        raise RuntimeError("草稿没有视频轨，无法生成 episode_map")
    main = max(vtracks, key=lambda t: len(t.get("segments") or []))
    segs = sorted(main.get("segments") or [],
                  key=lambda s: (s.get("target_timerange") or {}).get("start", 0))
    episodes = []
    for seq, s in enumerate(segs, 1):
        m = mats_v.get(s.get("material_id"), {})
        mname = m.get("material_name") or ""
        mt = re.search(r"第(\d+)集", mname)
        if not mt:
            continue
        tt = s.get("target_timerange") or {}
        episodes.append({
            "seq": seq, "ep": int(mt.group(1)),
            "demucs": f"demucs_ep{seq:02d}", "material": mname,
            "slot_start_us": tt.get("start", 0), "slot_dur_us": tt.get("duration", 0),
        })
    payload = {
        "version": 1, "draft": draft_name, "series_dir": series_dir,
        "cut_s": cut_s, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "episodes": episodes,
    }
    tmp = os.path.join(draft_dir, "episode_map.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp, os.path.join(draft_dir, "episode_map.json"))
    print(f"  🗺️ episode_map.json: {len(episodes)} 集（串流序号↔真实集号）→ 草稿目录")
    return payload


def load_state(workdir):
    p = os.path.join(workdir, "_batch_state.json")
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_state(workdir, state):
    p = os.path.join(workdir, "_batch_state.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def _register_cleanup_artifacts(workdir, series_dir, draft_names, export_dir=None):
    """Console 显式开启的轻量账本；watcher 不传开关，绝不走这里。"""
    try:
        from cleanup import manifest as cm
        run_id = os.path.basename(os.path.abspath(workdir))
        common = {"run_id": run_id, "series_dir": series_dir}
        for name, scope, reason in (
                ("_batch_state.json", "state", "串流断点状态"),
                ("_run.json", "state", "最近一次运行状态"),
                ("_timings.jsonl", "intermediate", "阶段耗时")):
            cm.record(workdir, os.path.join(workdir, name), scope, reason, **common)
        try:
            with open(os.path.join(workdir, "_run.json"), encoding="utf-8") as f:
                log_path = (json.load(f).get("log_path") or "")
            if log_path:
                cm.record(workdir, log_path, "log", "串流运行日志", **common)
        except (OSError, ValueError):
            pass
        for draft in dict.fromkeys(draft_names or []):
            meta = dict(common, draft=draft)
            dp, _, _ = pl.find_draft_by_name(draft)
            if dp:
                cm.record(workdir, dp, "draft", "串流剪映草稿",
                          owner={"kind": "draft", "ref": run_id}, **meta)
            out_mp4 = export_mp4_path(draft, export_dir)
            for path in (out_mp4, out_mp4 + ".progress.json",
                         os.path.splitext(out_mp4)[0] + "-封面.jpg"):
                cm.record(workdir, path, "artifact", "串流成品三件套",
                          owner={"kind": "artifact", "ref": run_id}, **meta)
    except Exception as e:
        print(f"  [warn] 登记清理账本失败（不影响主流程）: {e}")


# ── 运行记录（_run.json + run-<id>.log，只增不改历史）────────────────
# 目的：出问题能回答「这次跑的是哪条命令、哪个目录、什么时候开始/结束、退出码、日志在哪」。
# 只写 <workdir>/_run.json（最近一次）与 run-<id>.log（每次一份），不参与任何判定逻辑。
_RUN = {"rec": None, "fh": None}


class _Tee:
    """stdout/stderr 双写：控制台照常输出，同时落 run-<id>.log。"""

    def __init__(self, stream, fh):
        self._stream, self._fh = stream, fh

    def write(self, s):
        try:
            self._stream.write(s)
        except Exception:
            pass
        try:
            self._fh.write(s)
            self._fh.flush()
        except Exception:
            pass
        return len(s)

    def flush(self):
        for t in (self._stream, self._fh):
            try:
                t.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def __getattr__(self, name):
        """把 reconfigure / encoding / buffer 等原样交给底层流，做个忠实代理。"""
        return getattr(self._stream, name)


def _write_run(workdir):
    rec = _RUN.get("rec")
    if not rec:
        return
    try:
        os.makedirs(workdir, exist_ok=True)
        tmp = os.path.join(workdir, "_run.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        os.replace(tmp, os.path.join(workdir, "_run.json"))
    except Exception as e:
        print(f"  [warn] 写 _run.json 失败（忽略）: {e}")


def _start_run(workdir, series_dir=""):
    """开跑即落 _run.json 并接管 stdout/stderr 的 tee。失败不影响主流程。"""
    try:
        started = time.strftime("%Y-%m-%d %H:%M:%S")
        run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        log_path = os.path.join(workdir, f"run-{run_id}.log")
        rec = {
            "schema_version": 1,
            "run_id": run_id,
            "source": "batch_runner",
            "argv": sys.argv,
            "cwd": os.getcwd(),
            "series_dir": series_dir,
            "workdir": workdir,
            "started_at": started,
            "ended_at": None,
            "exit_code": None,
            "status": "running",
            "log_path": log_path,
        }
        _RUN["rec"] = rec
        _write_run(workdir)
        fh = open(log_path, "a", encoding="utf-8", buffering=1)
        _RUN["fh"] = fh
        sys.stdout = _Tee(sys.stdout, fh)
        sys.stderr = _Tee(sys.stderr, fh)
        state = load_state(workdir)
        state["run"] = {k: rec[k] for k in
                        ("run_id", "started_at", "ended_at", "exit_code", "status",
                         "log_path", "series_dir")}
        save_state(workdir, state)
        print(f"🧾 运行记录: {os.path.join(workdir, '_run.json')}（日志 {log_path}）")
    except Exception as e:
        print(f"  [warn] 运行记录初始化失败（忽略）: {e}")


def _finish_run(exit_code, status=""):
    rec = _RUN.get("rec")
    if not rec:
        return
    try:
        rec["ended_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        rec["exit_code"] = int(exit_code)
        rec["status"] = status or ("ok" if exit_code == 0 else "failed")
        _write_run(rec["workdir"])
        state = load_state(rec["workdir"])
        state["run"] = {k: rec[k] for k in
                        ("run_id", "started_at", "ended_at", "exit_code", "status",
                         "log_path", "series_dir")}
        save_state(rec["workdir"], state)
        fh = _RUN.get("fh")
        if fh:
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass
            _RUN["fh"] = None
    except Exception as e:
        print(f"  [warn] 收尾运行记录失败（忽略）: {e}")


def _draft_duration_s(draft_name):
    """草稿时间线总时长（秒）：首次导出没有旧成品时，导出进度靠它 × 1.05MB/s 估总量。

    与 series_runner/_draft_duration_s 同口径（watcher 路径传的就是这个值）；
    读不到返回 None：导出照常，只是进度没有百分比。
    """
    if not draft_name:
        return None
    try:
        from utils.formatters import get_default_drafts_root
        root = get_default_drafts_root()
    except Exception:
        return None
    path = os.path.join(root, draft_name, "draft_content.json")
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


# ── 导出「停滞检测」：有进展就不杀 ───────────────────────────────────
# 取代旧的 wall-clock 总时长硬超时（它会误杀慢机器/长剧的正常导出）。
# 注意分层：导出器 robust_auto_export 自带「体积停滞看门狗」——出产物后 180s 无增长、
# 启动阶段最长 1800s(30min) 无产物即判卡死并退出。平时的卡死由内层先抓到。
# 本外层只是「兜底」：仅当导出器进程整个冻死、内层看门狗也跑不动时，连续零进展才杀。
# 因此窗口必须 > 内层最大 30min，否则会在长草稿启动阶段抢跑误杀。默认 35min。
# 参数统一由 presets.json 的 ui_tuning 提供（与 UI 模式同源，改一处全生效）。
_EXPORT_STALL_MIN_MIN = float(_tuning('export_stall_min', 35))  # 外层无进展兜底窗口（分钟）
_EXPORT_STALL_POLL_S = float(_tuning('export_stall_poll_s', 5))  # 轮询间隔（秒）


def _progress_json_candidates(dn, out_mp4, export_root):
    return [
        out_mp4 + ".progress.json",
        os.path.join(export_root, dn + ".progress.json"),
        os.path.join(export_root, dn, dn + ".mp4.progress.json"),
        os.path.join(os.path.dirname(out_mp4), dn + ".mp4.progress.json"),
    ]


def _export_progress_metrics(dn, out_mp4, export_root):
    """导出进展指标 {名: 数值}。各指标独立比较，任一「变化」即算有进展。
    - mp4：输出成品实际大小（字节）。
    - jsize / pct：导出器 robust_auto_export 持续写入的 progress.json 的 size / percent_value。
    用「变化」而非「增大」是为了兼容重导出时旧文件被重置（size 下降也是活动）。"""
    m = {}
    for c in ([out_mp4] if out_mp4.lower().endswith(".mp4") else [out_mp4, out_mp4 + ".mp4"]):
        try:
            if os.path.isfile(c):
                m["mp4"] = os.path.getsize(c)
                break
        except Exception:
            pass
    for p in _progress_json_candidates(dn, out_mp4, export_root):
        try:
            if not os.path.isfile(p):
                continue
            with open(p, encoding="utf-8") as f:
                rec = json.load(f)
        except Exception:
            continue
        if not isinstance(rec, dict):
            continue
        v = rec.get("percent_value")
        if isinstance(v, (int, float)):
            m["pct"] = float(v)
        sz = rec.get("size")
        if isinstance(sz, (int, float)) and sz > 0:
            m["jsize"] = float(sz)
        if "pct" in m or "jsize" in m:
            break   # 用最新一份 progress.json 即可
    return m


def _wait_export_with_stall(proc, dn, out_mp4, export_root, stall_s, poll_s=_EXPORT_STALL_POLL_S):
    """有进展就不杀的导出等待：轮询产物指标，连续 stall_s 秒零进展才判负并 kill。
    返回是否成功。进程退出按 returncode 判定；成功但成品未落盘也判负。"""
    prev = {}
    last_change = time.time()
    while True:
        rc = proc.poll()
        if rc is not None:
            ok = (rc == 0)
            if ok and not os.path.isfile(out_mp4):
                print(f"  ⚠️ 导出子进程成功但成品未落盘: {out_mp4}")
                ok = False
            return ok
        cur = _export_progress_metrics(dn, out_mp4, export_root)
        # 任一指标相对上一拍发生变化（含新指标出现、重置下降）= 有进展
        if any(prev.get(k) != cur[k] for k in cur):
            last_change = time.time()
        prev = cur
        idle = time.time() - last_change
        if idle > stall_s:
            print(f"  ⚠️ 导出停滞：连续 {idle/60:.1f}min 零进展（窗口 {stall_s/60:.1f}min），"
                  f"判定卡死并终止: {dn}（本机制有进展就不杀，此次确属无进展）")
            try:
                proc.kill()
                proc.wait()
            except Exception:
                pass
            return False
        time.sleep(poll_s)


def _export_drafts_sequential(drafts, export_root, timeout_min=None, verify=True,
                              on_process=None):
    """多账号草稿串行导出：剪映同一时刻只能导一份，必须逐份同步导出 + 质检。

    返回 {草稿名: 是否成功}。单份失败不阻塞后续份（各自独立成品）。
    超时为「停滞检测」：有进展就不杀，只有连续无进展才判负；
    timeout_min 指「无进展停滞窗口（分钟）」的下限（默认 _EXPORT_STALL_MIN_MIN），留空用默认。
    on_process 可选：导出子进程启动/结束时回调，供 Console 停止任务时终止进程树。
    """
    import subprocess as _sp

    exporter = os.path.join(
        _PROJECT_ROOT, ".trae", "skills", "jianying-editor",
        "examples", "robust_auto_export.py")
    verify_script = os.path.join(_HERE, "verify_export.py")
    results = {}
    # 批内复用：第一份负责拉起，之后每份 --keep-open 接在同一实例上；
    # 批量结束（含异常/中断）由 finally 统一 WM_CLOSE 关闭，绝不把实例留在那儿。
    try:
        for i, dn in enumerate(drafts, 1):
            out_mp4 = export_mp4_path(dn, export_root)
            fallback = os.path.dirname(os.path.dirname(out_mp4))
            os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
            print(f"\n📤 串行导出 {i}/{len(drafts)}: {dn} → {out_mp4}")
            _toast("📤 导出中", f"{dn}（{i}/{len(drafts)}）")
            ok = False
            proc = None
            cmd = [sys.executable, "-u", exporter, dn, out_mp4, "--move",
                   "--fallback-dir", fallback, "--keep-open"]
            # 剪映 5.9 不再自动落 <剧名>-封面.jpg：草稿里有 draft_cover.jpg 就用它补位过门禁，
            # 没有则显式声明不校验封面（只验 mp4 + progress）。不声明会让门禁按缺封面判失败，
            # 出现「成品已完整导出、Console 却显示 export_failed」。
            try:
                from utils.formatters import get_default_drafts_root as _drafts_root
                _cover_src = os.path.join(_drafts_root(), dn, "draft_cover.jpg")
            except Exception:
                _cover_src = None
            if _cover_src and os.path.isfile(_cover_src):
                cmd += ["--cover-fallback-image", _cover_src]
                print(f"  封面补位来源：{_cover_src}")
            else:
                cmd += ["--no-cover"]
                print("  三件套口径：无草稿封面 → 只校验 mp4 + progress（封面缺失仅记录）")
            expect_s = _draft_duration_s(dn)
            if expect_s:
                # 首次导出（无旧成品）也能量出百分比；同时启用成品时长截断校验
                cmd += ["--expect-duration", ("%g" % expect_s)]
                print(f"  草稿时长 {expect_s}s → 预估成品约 {expect_s * 1.05:.0f} MB")
            # 有进展就不杀：只有连续 stall_min 分钟零进展才判负；--export-timeout 指停滞窗口下限
            stall_min = max(_EXPORT_STALL_MIN_MIN, float(timeout_min) if timeout_min else 0.0)
            stall_s = stall_min * 60
            stall_note = f"，用户设置 {timeout_min}min" if timeout_min else ""
            print(f"  导出停滞兜底 {stall_min:g}min（有进展就不杀；卡死多由导出器看门狗更早判定{stall_note}）")
            try:
                proc = _sp.Popen(
                    cmd,
                    cwd=_PROJECT_ROOT, env=hidden_child_env(),
                    creationflags=NO_WINDOW)
                if on_process:
                    on_process(proc)
                ok = _wait_export_with_stall(proc, dn, out_mp4, export_root, stall_s)
            except Exception as e:
                print(f"  ❌ 导出异常: {dn}: {e}")
                ok = False
            finally:
                if on_process:
                    on_process(None)
            results[dn] = ok
            if ok:
                pl.clear_export_stale(dn)  # 成品已对应当前草稿内容
                _record_export_freshness(dn, out_mp4)
            _toast("✅ 导出完成" if ok else "❌ 导出失败", dn,
                   icon="success" if ok else "error")
            if ok and verify:
                if os.path.exists(verify_script):
                    rc = _sp.call([sys.executable, verify_script, dn, out_mp4],
                                  cwd=_HERE, env=hidden_child_env(),
                                  creationflags=NO_WINDOW)
                    _toast("✅ 验证全部通过" if rc == 0 else "❌ 验证未通过", dn)
                else:
                    print("    verify_export.py 不存在，跳过质检")
            if not ok:
                # 半途失败：实例可能停在编辑页/导出视图，先收干净，下一份重新拉起
                _close_jianying_after_batch(f"{dn} 导出失败，收尾复用实例")
    finally:
        _close_jianying_after_batch()
    return results


def main():
    ap = argparse.ArgumentParser(description="整季批量流水线")
    ap.add_argument("series_dir", help="剧集目录")
    ap.add_argument("--pattern", default=None,
                    help="视频 glob（相对剧集目录），默认自动探测 *.mp4/*.mkv")
    ap.add_argument("--draft-prefix", default=None, help="草稿名前缀，默认取目录名")
    ap.add_argument("--only", action="append",
                    help="只处理指定集数（可多次），支持区间如 20..30 或 20-30")
    ap.add_argument("--limit", type=int, default=None, help="本次最多处理几集")
    ap.add_argument("--cover-image", default=None,
                    help="草稿封面图片路径（传入则直接使用该图，不从视频抽帧）")
    ap.add_argument("--cover-any-image", action="store_true",
                    help="封面自动探测允许用剧目录里任意图片兜底（默认关闭：只认 "
                         "cover_job 契约图 / 封面.*，都没有则抽帧）")
    ap.add_argument("--delay", type=float, default=5.0, help="每集之间间隔秒数")
    ap.add_argument("--retries", type=int, default=2, help="单集失败重试次数")
    ap.add_argument("--workdir", default=None,
                    help="工作目录（默认按剧名自动派生，避免多部剧互相覆盖音频素材）")
    ap.add_argument("--register-artifacts", action="store_true",
                    help="登记 cleanup_manifest v2（Console 新任务显式开启；默认关闭）")
    ap.add_argument("--fresh", action="store_true", help="忽略状态从头跑")
    ap.add_argument("--no-cache", action="store_true",
                    help="忽略产物缓存（demucs/ASR/翻译全量重算）")
    ap.add_argument("--clean-workdir", action="store_true",
                    help="批量结束后清理中间产物（默认不清理；只删未被草稿引用的文件）")
    ap.add_argument("--auto-merge", action="store_true",
                    help="跑完所有集后自动合并为一个串集草稿（等价于 merge_drafts.py --state）")
    ap.add_argument("--stream", dest="stream", action="store_true",
                    help="(默认) 单草稿串流模式：所有视频按文件名排序一次注入同一草稿（一条主轨）")
    ap.add_argument("--per-episode", dest="stream", action="store_false",
                    help="逐集独立草稿模式：每集一个草稿（可配合 --auto-merge 合并），仅在明确需要多草稿并合并时使用")
    ap.add_argument("--cut", type=float, default=None,
                    help="裁掉开头 N 秒之前的内容（透传 pipeline --cut，单位秒）")
    ap.add_argument("--no-export", dest="auto_export", action="store_false",
                    help="串流草稿生成后不自动导出（默认自动导出到默认目录）")
    ap.set_defaults(auto_export=True)
    ap.add_argument("--export-dir", default=None,
                    help="自动导出落点根目录（默认读 pipeline/presets.json 的 export_dir）")
    ap.add_argument("--wait-export", action="store_true",
                    help="后台导出启动后轮询 progress.json 等待完成（默认由 --verify 隐含开启）")
    ap.add_argument("--verify", dest="verify", action="store_true", default=True,
                    help="(默认) 导出完成后自动跑 verify_export.py 质检（隐含 --wait-export）")
    ap.add_argument("--no-verify", dest="verify", action="store_false",
                    help="跳过导出后自动质检（同时不再等待导出完成）")
    ap.add_argument("--export-timeout", type=float, default=None,
                    help="导出「无进展兜底窗口」分钟数下限（默认 35，仅在导出器进程冻死时生效；"
                         "有进展就不杀，不按总时长限制；卡死多由导出器自带看门狗更早判定）")
    ap.add_argument("--presets", default=None, metavar="'名1,名2:0.03'",
                    help="显式指定组合预设（透传 pipeline；不指定则走 presets.json/前缀自动发现）")
    ap.add_argument("--profile", default=None, metavar="presets_a[,presets_b]",
                    help="预设组名（presets.json 里的 presets_<组名>），多账号各用各的预设；"
                         "支持多组逗号分隔（如 a,b 或 presets_a,presets_b）：第一组正常构建，"
                         "其余组复制草稿只换预设层，生成多份草稿并分别串行导出；"
                         "与 --presets 同时给时 --presets 优先")
    ap.add_argument("--cover-fallback", choices=("abort", "source"), default="abort",
                    help="多组预设时，组封面缺失的兜底：abort=抽帧/中止（默认）；"
                         "source=复用源草稿封面")
    ap.add_argument("--version-cover", action="append", default=[], metavar="组=图片",
                    help="逐版本封面：<预设组>=<图片路径>，可多次传入"
                         "（如 --version-cover b=D:\\covers\\b.png）。首组/主草稿封面仍用 "
                         "--cover-image；未指定的组按组封面自动发现与 --cover-fallback 兜底")
    ap.add_argument("--watch", dest="watch", action="store_true", default=True,
                    help="(默认) 启动 watcher 守护进程（后台监控状态变化，桌面通知，脚本崩溃也能告知）")
    ap.add_argument("--no-watch", dest="watch", action="store_false",
                    help="关闭 watcher 守护进程")
    ap.add_argument("--force", action="store_true",
                    help="忽略全局导出锁（.export.lock）强跑（watcher 持锁调用时自动加）")
    ap.add_argument("--kill-jianying", action="store_true",
                    help="开跑前先退出剪映（可选防护：防止其内存旧草稿回写覆盖；默认不关，"
                         "封面已由 pipeline 末尾落盘保证 mtime 最新）")
    ap.set_defaults(stream=True)
    args = ap.parse_args()

    series_dir = os.path.abspath(args.series_dir)
    # 多账号预设组：--profile a / a,b / presets_a,presets_b（--presets 显式列表优先）
    profiles = [] if args.presets else parse_preset_profiles(args.profile)
    if len(profiles) > 1 and not args.stream:
        print("✗ --profile 多组仅支持默认串流模式（逐集模式一次只生成一个草稿）")
        sys.exit(1)
    if profiles:
        print(f"👥 预设组: {', '.join(profiles)}"
              + ("（第一组正常构建，其余复制草稿换预设）" if len(profiles) > 1 else ""))
    version_covers = _parse_version_covers(args.version_cover, profiles)
    if version_covers:
        print("🖼️ 逐版本封面: "
              + "；".join(f"{k} → {v}" for k, v in version_covers.items()))
    job_dir = os.path.join(series_dir, "cover_job")  # 缺字幕清单所在任务目录
    if not os.path.isdir(series_dir):
        print(f"✗ 目录不存在: {series_dir}")
        sys.exit(1)

    # 全局导出锁：同一时刻只允许一个导出（防剪映云并发/草稿冲突）
    if _elock is not None and not args.force:
        if not _elock.acquire(owner=f"batch_runner {os.path.basename(series_dir)}"):
            holder = _elock.read_lock() or {}
            print(f"✗ 已有导出在跑（pid={holder.get('pid')} owner={holder.get('owner')}）；"
                  f"等它完成，或用 --force 强跑")
            sys.exit(1)
        import atexit
        atexit.register(_elock.release)

    # 可选防护：剪映运行中持有草稿内存旧副本，可能被其自动保存回写覆盖；
    # 默认不关（封面过期根因已由 pipeline 末尾落盘修复），--kill-jianying 时先退出。
    if args.kill_jianying:
        _ensure_jianying_closed()

    # 未指定 workdir 时按剧名派生独立目录：demucs 产物按 demucs_epNN 同名写入，
    # 共用 _work 会让后一次运行覆盖前一部剧草稿引用的音频素材。
    if not args.workdir:
        import hashlib
        base = os.path.basename(series_dir)
        safe = re.sub(r'[<>:"/\\|?*\s]+', "", base)[:24] or "series"
        args.workdir = os.path.join(
            _HERE, f"_work_{safe}_{hashlib.md5(base.encode('utf-8')).hexdigest()[:8]}")
    os.makedirs(args.workdir, exist_ok=True)  # 状态文件在首集开跑前就要写入
    _start_run(args.workdir, series_dir=series_dir)  # _run.json + run-<id>.log（tee 之后所有输出）

    # 自动启动 watcher 守护进程（默认开启，不阻塞主流程；运行中会反查重启）
    _watcher_proc = None

    def _start_watcher():
        nonlocal _watcher_proc
        import subprocess as _sp
        watcher_path = os.path.join(_SCRIPTS_DIR, "utils", "watcher.py")
        _watcher_proc = _sp.Popen(
            [sys.executable, watcher_path, "--dir", args.workdir, "--pid", str(os.getpid())],
            creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0),
            stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
        )
        print(f"👁️  Watcher 已后台启动: {args.workdir}")

    def _ensure_watcher():
        """互监：watcher 死了就重启（watcher 盯主进程，主进程盯 watcher）。"""
        if not args.watch:
            return
        try:
            if _watcher_proc is None or _watcher_proc.poll() is not None:
                _start_watcher()
        except Exception as e:
            print(f"  ⚠️ Watcher 启动失败（不影响主流程）: {e}")

    if args.watch:
        _ensure_watcher()

    # 收集视频
    if args.pattern:
        videos = sorted(glob.glob(os.path.join(series_dir, args.pattern)))
    else:
        videos = []
        for pat in ("*.mp4", "*.mkv", "*.mov"):
            videos += glob.glob(os.path.join(series_dir, pat))
        if not videos:  # 探测 __jycache__ 子目录
            for pat in ("__jycache__/*.mp4", "**/*.mp4"):
                videos += sorted(glob.glob(os.path.join(series_dir, pat), recursive=True))
                if videos:
                    break
    videos = sorted(set(videos))
    if not videos:
        print(f"✗ 目录里没找到视频: {series_dir}")
        sys.exit(1)

    # 封面自动探测：首组是 b/c 时先取该组自己的竖版图 → cover_job 通用竖版图 →
    # 封面.png/jpg → 任意图片（--cover-any-image，默认关）→ 抽帧
    auto_cover = not args.cover_image
    if not args.cover_image and profiles:
        _first = str(profiles[0] or "").strip().lower()
        if _first.startswith("presets_"):
            _first = _first[len("presets_"):]
        for _suf in ("_group", "-group", "组"):
            if _first.endswith(_suf):
                _first = _first[: -len(_suf)].strip("_-")
                break
        if _first and _first not in ("a", "base"):
            args.cover_image = jm.resolve_profile_cover(
                os.path.join(series_dir, "cover_job"), profiles[0]) or None
    if not args.cover_image:
        for ext in (".png", ".jpg", ".jpeg", ".webp"):
            p = os.path.join(series_dir, "cover_job", "04_covers", f"cover_04_vertical{ext}")
            if os.path.isfile(p):
                args.cover_image = p
                break
    if not args.cover_image:
        for name in ("封面.png", "封面.jpg", "封面.jpeg", "封面.webp"):
            p = os.path.join(series_dir, name)
            if os.path.isfile(p):
                args.cover_image = p
                break
        else:
            # 任意图片兜底是显式开关：默认关闭，避免随便拿一张图当封面
            if args.cover_any_image:
                imgs = sorted(
                    f for f in os.listdir(series_dir)
                    if os.path.splitext(f)[1].lower() in (".png", ".jpg", ".jpeg", ".webp", ".bmp")
                    and os.path.isfile(os.path.join(series_dir, f))
                )
                if imgs:
                    args.cover_image = os.path.join(series_dir, imgs[0])
    if auto_cover and args.cover_image:
        print(f"🖼️ 自动封面: {os.path.relpath(args.cover_image, series_dir)}")

    prefix = args.draft_prefix or os.path.basename(series_dir.rstrip("\\/"))
    state = {} if args.fresh else load_state(args.workdir)
    only_eps, only_open_min = _parse_only(args.only)

    # ── 单草稿串流模式：按文件名 a→z 全部注入同一草稿主轨，一次跑完 ──
    if args.stream:
        sel = []
        for i, v in enumerate(videos):
            ep = _ep_number(v, i)
            if not _only_match(ep, only_eps, only_open_min):
                continue
            sel.append((ep, v))
        sel.sort(key=lambda x: _natural_key(x[1]))
        if args.limit:
            sel = sel[:args.limit]
        if not sel:
            print("✗ 没有可处理的视频")
            sys.exit(1)

        eps = [ep for ep, _ in sel]
        if len(eps) > 1:
            draft_name = f"{prefix}_第{eps[0]:02d}-{eps[-1]:02d}集串流"
        else:
            draft_name = f"{prefix}_第{eps[0]:02d}集"

        print(f"\n🎬 单草稿串流: {len(sel)} 集 → {draft_name}")
        for ep, v in sel:
            print(f"   第{ep:02d}集  {os.path.basename(v)}")
        print()

        cover_kw = ({"cover_image": args.cover_image} if args.cover_image
                    else {"cover_extract_from_video": sel[0][1]})
        _ensure_watcher()  # 串流主流程开跑前反查 watcher
        if args.register_artifacts:
            _register_cleanup_artifacts(args.workdir, series_dir, [draft_name], args.export_dir)
        try:
            pl.run_pipeline(
                draft_name_or_path=draft_name,
                video_paths=[v for _, v in sel],
                cut_us=int(args.cut * 1_000_000) if args.cut is not None else None,
                do_export=False,
                skip_local_ai=False,
                workdir=args.workdir,
                presets=pl.parse_presets_arg(args.presets) if args.presets else None,
                preset_profile=profiles[0] if profiles else None,
                job_dir=job_dir,
                use_cache=not args.no_cache,
                defer_timing=True,  # 由本进程收口写 _timings.jsonl（覆盖导出/收尾）
                **cover_kw,
            )
        finally:
            # 失败也保留当前 attempt 的归属信息，供 b 策略 dry-run/重置使用。
            if args.register_artifacts:
                _register_cleanup_artifacts(args.workdir, series_dir, [draft_name], args.export_dir)

        # ---- episode_map.json：集身份收口，写草稿目录，供 framefix 按真实集号重排 ----
        try:
            dp_map, _, _ = pl.find_draft_by_name(draft_name)
            if dp_map:
                _write_episode_map(dp_map, draft_name, series_dir, args.cut)
            else:
                print(f"  ⚠️ 未找到草稿 {draft_name}，episode_map 跳过")
        except Exception as e:
            print(f"  ⚠️ episode_map.json 写入失败（framefix 将走几何兜底）: {e}")

        for ep, v in sel:
            state.setdefault(v, {})
            state[v].update({
                "status": "done",
                "ep": ep,
                "draft": draft_name,
                "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
        save_state(args.workdir, state)
        print(f"\n🏁 串流草稿完成: {draft_name}")

        # ---- 帧对齐修复（必须在剪映关着的时候改磁盘草稿；pipeline 内部已关剪映）----
        _t_ff = time.time()
        try:
            import _framefix_draft as _ff
            ff_result = _ff.fix_draft(draft_name, run_tests=True)
            if ff_result.get("assert_failed"):
                print(f"  ❌ 帧对齐断言失败，终止本次导出: {ff_result['assert_failed']}")
                _toast("❌ 帧对齐断言失败", f"{draft_name}：草稿保持帧对齐前状态，请检查")
                return
            if ff_result["test_passed"] is False:
                print(f"  ⚠️ 帧对齐字幕测试失败（不阻塞导出）: {ff_result['test_details']}")
            print(f"  📐 帧对齐: {ff_result['ep_count']}集, 总长 {ff_result['old_total']:.1f}s → {ff_result['new_total']:.1f}s"
                  + ("" if ff_result.get("map_used") else "  [几何兜底]"))
        except Exception as e:
            print(f"  ⚠️ 帧对齐跳过（不阻塞导出）: {e}")
            ff_result = None
        pl._TIMINGS.append(("帧对齐", time.time() - _t_ff))

        _toast("🎬 串流草稿已就绪", f"{draft_name}（{len(sel)} 集）")
        # 整轮结束：缺字幕清单非空只收尾通知一条（不按集弹）
        subtitle_guard.notify(job_dir)

        # ---- 多账号预设：复制首组草稿 → 只替换预设层，生成独立草稿 ----
        # 必须在 framefix 之后克隆：复制的是已帧对齐的成品草稿，不再重跑 ASR/翻译/人声分离。
        export_drafts = [draft_name]
        _t_clone = time.time()
        for prof in profiles[1:]:
            try:
                rep = _po.clone_draft_with_presets(
                    draft_name, preset_profile=prof, overwrite=True,
                    job_dir=job_dir, cover_fallback=args.cover_fallback,
                    cover_image=version_covers.get(prof))
                export_drafts.append(rep["target"])
                print(f"  👥 账号预设草稿就绪: {rep['target']}（{prof}）")
            except Exception as e:
                print(f"  ❌ 克隆账号预设草稿失败（{prof}）: {e}")
                _toast("❌ 账号预设草稿失败", f"{draft_name} → {prof}: {e}", icon="error")
                raise SystemExit(1)
        if args.register_artifacts:
            _register_cleanup_artifacts(args.workdir, series_dir, export_drafts, args.export_dir)
        if len(profiles) > 1:
            pl._TIMINGS.append(("账号克隆", time.time() - _t_clone))

        # ---- 导出（后台 WMI + pythonw + CREATE_NO_WINDOW，零弹窗、不阻塞）----
        _t_exp = time.time()
        export_blocked = False
        try:
            jm.require_export_allowed(job_dir)
        except jm.ExportBlocked as e:
            print(f"\n⛔ {e}")
            print("   请重剪这些集，确认字幕非空后重跑；未修复前不会导出。")
            export_blocked = True
        if args.auto_export and export_blocked:
            print("   ⏭️ 已跳过后台导出（缺字幕未修复）")
        elif args.auto_export and len(export_drafts) > 1:
            # 多账号：剪映同一时刻只能导一份，必须串行同步导出
            print(f"\n👥 多账号串行导出 {len(export_drafts)} 份: {'、'.join(export_drafts)}")
            results = _export_drafts_sequential(
                export_drafts, args.export_dir,
                timeout_min=args.export_timeout, verify=args.verify)
            failed = [d for d, ok in results.items() if not ok]
            # 回填成品路径（只记成功的；_artifacts 不是集，进度统计会跳过）
            st = load_state(args.workdir)
            arts = dict(st.get("_artifacts") or {})
            for _d, _ok in results.items():
                if _ok:
                    arts[_d] = export_mp4_path(_d, args.export_dir)
            if arts:
                st["_artifacts"] = arts
                save_state(args.workdir, st)
            if failed:
                print(f"  ⚠️ 以下账号草稿导出失败: {'、'.join(failed)}")
        elif args.auto_export:
            import subprocess as _sp
            import tempfile as _tf
            exporter = os.path.join(
                _PROJECT_ROOT, ".trae", "skills", "jianying-editor",
                "examples", "robust_auto_export.py")
            # 成品按「一部剧一个文件夹」归置：<export_dir>/<草稿名>/<草稿名>.mp4
            out_mp4 = export_mp4_path(draft_name, args.export_dir)
            export_root = os.path.dirname(os.path.dirname(out_mp4))
            os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
            st = load_state(args.workdir)
            st.setdefault("_artifacts", {})[draft_name] = out_mp4
            save_state(args.workdir, st)
            print(f"\n📤 后台导出 → {out_mp4}")

            # 构造临时 pythonw 启动器（写一次，复用）
            launcher_dir = os.path.join(_tf.gettempdir(), "jy_logs")
            os.makedirs(launcher_dir, exist_ok=True)
            launcher_path = os.path.join(launcher_dir, f"_launch_export_{os.getpid()}.py")
            log_out = os.path.join(launcher_dir, f"export_{os.getpid()}.out.log")
            log_err = os.path.join(launcher_dir, f"export_{os.getpid()}.err.log")
            with open(launcher_path, "w", encoding="utf-8") as lf:
                lf.write(f'''"""WMI 启动器：后台导出 {draft_name}，零弹窗随即退出。"""
import os, subprocess, sys
LOG_DIR = r"{launcher_dir}"
PY = r"{sys.executable}"
os.makedirs(LOG_DIR, exist_ok=True)
env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
# 让导出进程也走 sitecustomize 补丁：它自己会 popen ffprobe 等外部程序
_pp = r"{_HERE}"
env["PYTHONPATH"] = _pp + ((os.pathsep + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
env["JY_HIDE_WINDOW"] = "1"
out = open(r"{log_out}", "w", encoding="utf-8", errors="replace")
err = open(r"{log_err}", "w", encoding="utf-8", errors="replace")
subprocess.Popen(
    [PY, "-u", r"{exporter}", r"{draft_name}", r"{out_mp4}", "--move",
     "--fallback-dir", r"{export_root}"],
    cwd=r"{_PROJECT_ROOT}", stdout=out, stderr=err, env=env,
    creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
    close_fds=True,
)
''')
            # WMI 方式启动（父进程 WmiPrvSE，脱离 job object；用 PowerShell Invoke-CimMethod 不依赖 pywin32）
            ps_cmd = (
                f'Invoke-CimMethod -ClassName Win32_Process -MethodName Create '
                f'-Arguments @{{ CommandLine = \'"{sys.executable.replace("python.exe", "pythonw.exe")}" "{launcher_path}"\' }} '
                f'| Out-Null'
            )
            try:
                rc = _sp.run(
                    ["powershell", "-NoProfile", "-Command", ps_cmd],
                    capture_output=True, timeout=30, creationflags=NO_WINDOW)
                if rc.returncode == 0:
                    print(f"  WMI 后台启动完成（pythonw，零弹窗）")
                else:
                    raise RuntimeError(f"CIM rc={rc.returncode}")
            except Exception:
                _sp.Popen(
                    [sys.executable, "-u", launcher_path],
                    creationflags=_sp.CREATE_NO_WINDOW | _sp.CREATE_NEW_PROCESS_GROUP,
                    close_fds=True,
                )
                print(f"  回退启动完成（CREATE_NO_WINDOW）")
            import export_guard as _eg
            print(f"  进度文件: {_eg.progress_paths(out_mp4)[0]}")
            print(f"  日志: {log_out}")
            _toast("📤 后台导出中", draft_name)

            # ---- 等待导出 + 自动验证 ----
            wait = args.wait_export or args.verify
            if wait:
                import time as _time, json as _json
                # 进度侧写运行中在剧名目录同级、完成后搬到 mp4 旁，两处都要看；
                # 只拼 out_mp4 + ".progress.json" 会在整个导出期间都读不到文件。
                pjsons = _eg.progress_paths(out_mp4)
                deadline = _time.time() + args.export_timeout * 60
                print(f"\n  ⏳ 等待导出完成（上限 {args.export_timeout}min，每 25s 轮询一次）...")
                print(f"    进度侧写: {pjsons[0]}（完成后搬到 {pjsons[1]}）")
                last_pct = -1
                export_error = None
                while _time.time() < deadline:
                    rec, rec_mtime = None, -1.0
                    for cand in pjsons:
                        try:
                            mtime = os.path.getmtime(cand)
                        except OSError:
                            continue
                        if mtime <= rec_mtime:
                            continue
                        try:
                            with open(cand, encoding="utf-8") as f:
                                data = _json.load(f)
                        except Exception:
                            continue
                        rec, rec_mtime = data, mtime
                    if rec:
                        cur_pct = rec.get("percent", "")
                        if cur_pct and cur_pct != last_pct:
                            print(f"    {rec.get('updated_at','')}  {cur_pct}  "
                                  f"{rec.get('exported_mb',0):.0f}MB  已跑 {rec.get('elapsed_s',0)/60:.1f}min")
                            last_pct = cur_pct
                        if rec.get("done"):
                            print(f"    ✅ 导出完成（耗时 {rec.get('elapsed_s',0)/60:.1f}min，"
                                  f"最终 {rec.get('final_mb',0):.0f}MB）")
                            # 导出成功：清掉草稿的导出失效标记
                            pl.clear_export_stale(draft_name)
                            _record_export_freshness(draft_name, out_mp4)
                            break
                        # 导出进程重试用尽会写 status=failed 后退出，done 恒为 False；
                        # 不在这里收口就只能空等到 export_timeout（实测白等 50 分钟）。
                        if rec.get("status") == "failed":
                            errs = rec.get("errors") or []
                            export_error = errs[-1] if errs else "导出失败（progress 侧写 status=failed）"
                            print(f"    ❌ 导出失败：{export_error}")
                            _toast("❌ 导出失败", draft_name)
                            break
                    _time.sleep(25)
                else:
                    print(f"    ⚠️ 导出超时（>{args.export_timeout}min），不阻塞继续")
                    _toast("📤 导出超时", draft_name)

                if export_error:
                    print(f"\n  ⏭️ 导出未成功，跳过自动验证")
                if args.verify and not export_error:
                    print(f"\n  🔍 自动验证帧级漂移 + 字幕帧位...")
                    verify_script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                  "verify_export.py")
                    if os.path.exists(verify_script):
                        rc = _sp.call([sys.executable, verify_script, draft_name, out_mp4],
                                      cwd=os.path.dirname(verify_script),
                                      env=hidden_child_env(),
                                      creationflags=NO_WINDOW)
                        if rc == 0:
                            _toast("✅ 验证全部通过", draft_name)
                        else:
                            _toast("❌ 验证未通过", draft_name)
                    else:
                        print(f"    verify_export.py 不存在，跳过")

        pl._TIMINGS.append(("导出", time.time() - _t_exp))
        # 收口写盘：一次运行一条记录，覆盖导出与收尾（run_pipeline 已 defer）
        pl._timing_summary(args.workdir, tag=os.path.basename(series_dir), final=True)

        if args.clean_workdir:
            pl.clean_workdir(args.workdir)
        return

    todo = []
    for i, v in enumerate(videos):
        ep = _ep_number(v, i)
        if not _only_match(ep, only_eps, only_open_min):
            continue
        st = state.get(v, {}).get("status")
        if st == "done":
            print(f"⏭️  第{ep}集 已完成, 跳过")
            continue
        todo.append((ep, v))

    if args.limit:
        todo = todo[:args.limit]

    print(f"\n🎬 批量流水线: {os.path.basename(series_dir)}")
    print(f"   共 {len(videos)} 个视频, 待处理 {len(todo)} 集, 草稿前缀: {prefix}\n")

    ok, fail = 0, 0
    t0 = time.time()
    for n, (ep, video) in enumerate(todo, 1):
        _ensure_watcher()  # 每集开跑前反查 watcher
        draft_name = f"{prefix}_第{ep:02d}集"
        print(f"\n{'━'*60}")
        print(f"📺 [{n}/{len(todo)}] 第{ep}集  {os.path.basename(video)}")
        print(f"🎬 草稿: {draft_name}")
        print(f"{'━'*60}")

        state.setdefault(video, {})
        state[video]["status"] = "running"
        state[video]["ep"] = ep
        state[video]["started_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save_state(args.workdir, state)

        # 每集独立 workdir：单集调用时 pipeline 内部集序号恒为 1，
        # 共用目录会让所有逐集草稿都指向 demucs_ep01，互相覆盖。
        wd_ep = os.path.join(args.workdir, f"ep{ep:02d}")
        os.makedirs(wd_ep, exist_ok=True)

        done = False
        last_err = ""
        for attempt in range(1, args.retries + 2):
            try:
                pl.run_pipeline(
                    draft_name_or_path=draft_name,
                    video_paths=[video],
                    cut_us=int(args.cut * 1_000_000) if args.cut is not None else None,
                    do_export=False,
                    skip_local_ai=False,
                    cover_image=args.cover_image or None,
                    cover_extract_from_video=None if args.cover_image else video,
                    workdir=wd_ep,
                    presets=pl.parse_presets_arg(args.presets) if args.presets else None,
                    preset_profile=profiles[0] if profiles else None,
                    job_dir=job_dir,
                    use_cache=not args.no_cache,
                )
                done = True
                break
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                print(f"⚠️ 第{ep}集 第{attempt}次尝试失败:")
                traceback.print_exc()
                time.sleep(3)

        if done:
            state[video]["status"] = "done"
            state[video]["draft"] = draft_name
            state[video].pop("error", None)
            state[video].pop("error_class", None)
            ok += 1
        else:
            state[video]["status"] = "failed"
            state[video]["error"] = last_err or "未知错误"
            state[video]["error_class"] = "pipeline_error"
            fail += 1
        state[video]["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        state[video]["attempts"] = attempt
        save_state(args.workdir, state)

        if n < len(todo):
            time.sleep(args.delay)

    mins = (time.time() - t0) / 60
    print(f"\n{'='*60}")
    print(f"🏁 批量完成: 成功 {ok}, 失败 {fail}, 耗时 {mins:.1f} 分钟")
    if fail:
        print("   失败集可重跑: python batch_runner.py <目录> --only <集数>")
    print(f"{'='*60}")
    _toast("🎬 批量制作完成", f"成功 {ok} 集, 失败 {fail} 集, 耗时 {mins:.0f} 分钟")
    # 整轮结束：缺字幕清单非空只收尾通知一条（不按集弹）
    subtitle_guard.notify(job_dir)

    if args.auto_merge and ok > 0:
        try:
            import subprocess as _sp
            merge_out = f"{prefix}_全季合并"
            state_path = os.path.join(args.workdir, "_batch_state.json")
            print(f"\n🧩 自动合并 → {merge_out}")
            _sp.check_call(
                [sys.executable, os.path.join(_HERE, "merge_drafts.py"),
                 "--state", state_path, "--out", merge_out],
                cwd=_HERE,
                creationflags=NO_WINDOW,
            )
        except Exception as e:
            print(f"  ✗ 合并失败: {e}")

    if args.clean_workdir:
        print()
        pl.clean_workdir(args.workdir)
        for d in sorted(glob.glob(os.path.join(args.workdir, "ep*"))):
            if os.path.isdir(d):
                pl.clean_workdir(d)


if __name__ == "__main__":
    _code = 0
    try:
        main()
    except SystemExit as e:
        try:
            _code = int(e.code or 0)
        except (TypeError, ValueError):
            _code = 1
    except KeyboardInterrupt:
        _code = 130
        _finish_run(_code, "aborted")
        raise
    except BaseException:
        _code = 1
        _finish_run(_code, "failed")
        raise
    _finish_run(_code)
    sys.exit(_code)
