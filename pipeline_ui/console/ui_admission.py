# -*- coding: utf-8 -*-
"""UI 模式准入检测（独立于「环境初始化」页）。

判定标准（用户口径）：**准入脚本是否成功执行 + 是否生成对应环境的校准 json**。
在此之上补充影响 UI 可执行性的硬校验：环境指纹是否仍匹配、校准必填参数是否
完整、窗口客户区尺寸是否可对齐、UI 自动化依赖是否齐全。

环境页管「依赖/目录/串流能不能跑」，本模块只回答一个问题：
**当前这台机器现在能不能直接跑 UI 自动剪辑。**
"""
import json
import os
import subprocess
import sys
import threading
import time

import paths

_UI_DIR = os.path.join(paths.REPO, "pipeline_ui")
if _UI_DIR not in sys.path:
    sys.path.insert(0, _UI_DIR)

STATE_FILE = os.path.join(paths.CONSOLE_ROOT, "ui_admission.json")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_lock = threading.Lock()
_running = None          # 进行中的准入执行：{started_at, log_path, status}


def _item(key, name, status, detail, fix="", required=True):
    return {"key": key, "name": name, "status": status, "detail": detail,
            "fix": fix, "required": required}


def _load_record():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_record(rec):
    try:
        os.makedirs(paths.CONSOLE_ROOT, exist_ok=True)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def jianying_running():
    """tasklist 在中文 Windows 输出 GBK，不能用 text=True（UTF-8 解码会崩）。"""
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq JianyingPro.exe", "/NH"],
                             capture_output=True, timeout=8, creationflags=_NO_WINDOW)
        return "JianyingPro.exe" in (out.stdout or b"").decode("gbk", errors="ignore")
    except Exception:
        return False


def _log_tail(path, n=15):
    """取准入日志末尾几行：失败时退出码本身说明不了原因，得让界面直接能看到报错。"""
    if not path:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return [l for l in f.read().splitlines() if l.strip()][-n:]
    except OSError:
        return []


def _list_calibrations():
    """列出 calibrations/ 下全部环境校准文件（多屏/多 DPI 各一份）。"""
    d = os.path.join(_UI_DIR, "calibrations")
    out = []
    if not os.path.isdir(d):
        return out
    for n in sorted(os.listdir(d)):
        if not n.endswith(".json"):
            continue
        p = os.path.join(d, n)
        try:
            c = json.load(open(p, encoding="utf-8"))
            e = c.get("env") or {}
            out.append({
                "file": n,
                "screen": "x".join(str(x) for x in (e.get("screen") or [])),
                "dpi": e.get("dpi_scale"),
                "version": e.get("jianying_version"),
                "calibrated_at": c.get("calibrated_at"),
                "bytes": os.path.getsize(p),
            })
        except Exception:
            out.append({"file": n, "error": "json 解析失败"})
    return out


class _NullIO:
    def write(self, *a):
        return 0

    def flush(self):
        pass


def collect():
    """Console 以 pythonw 运行时 sys.stdout/stderr 为 None，
    ui_calibration 的 dprint 直接 print 会抛 AttributeError，这里局部兜底。"""
    so, se = sys.stdout, sys.stderr
    if so is None:
        sys.stdout = _NullIO()
    if se is None:
        sys.stderr = _NullIO()
    try:
        return _collect()
    finally:
        sys.stdout, sys.stderr = so, se


def _collect():
    """采集 UI 准入状态；只读文件与进程，不连剪映窗口，保证页面秒开。"""
    # ui_calibration → ui_core 顶层 import uiautomation/PIL，缺包会直接抛。
    # 准入页的职责就是检测依赖：缺依赖时必须降级返回检测结果（标红 + 引导安装），
    # 绝不能让整页加载失败——否则用户连「安装 UI 依赖」按钮都看不到，陷入死锁。
    try:
        import ui_calibration as uc
        uc_error = None
    except Exception as e:
        uc = None
        uc_error = f"{type(e).__name__}: {e}"

    checks = []
    if uc is not None:
        calib, info = uc.pick_calibration(None)
    else:
        calib, info = None, None
    calib_file = info if calib is not None else None

    # ① 核心：校准 json 是否生成且命中当前环境
    if calib is None:
        if uc is None:
            # 依赖缺失：不依赖 uc，只读文件系统也能告诉用户有没有校准文件
            avail = _list_calibrations()
            detail = (f"UI 依赖缺失（{uc_error}），无法判定校准是否命中当前环境；"
                      + (f"calibrations/ 下已有 {len(avail)} 份文件，装好依赖后将自动检测命中"
                         if avail else "calibrations/ 下尚无校准文件"))
            checks.append(_item(
                "calibration_json", "校准 json 已生成并命中当前环境", "fail", detail,
                "先点「安装 UI 依赖」，再点「运行准入校准」"))
        else:
            no_file = str(info).startswith("no_calibration")
            checks.append(_item(
                "calibration_json", "校准 json 已生成并命中当前环境", "fail",
                ("尚未生成任何校准文件：准入脚本没有成功产出 json"
                 if no_file else f"已有校准文件，但当前环境不命中（{info}）"),
                "点「运行准入校准」；若已换屏/DPI/剪映版本，必须重新校准"))
    else:
        checks.append(_item(
            "calibration_json", "校准 json 已生成并命中当前环境", "ok",
            f"命中 {calib_file}"))

    # ② 核心：准入脚本执行记录（退出码才是「成功执行」的证据）
    rec = _load_record()
    last = rec.get("last_run")
    if last and last.get("exit_code"):
        last = dict(last)
        last["log_tail"] = _log_tail(last.get("log_path"))
    if not last:
        checks.append(_item(
            "admission_run", "准入脚本执行记录", "warn",
            "没有本界面的执行记录；校准文件可能是早期手工/命令行跑出来的",
            "点「运行准入校准」留一次可追溯记录", required=False))
    else:
        rc = last.get("exit_code")
        st = "ok" if rc == 0 else "fail"
        checks.append(_item(
            "admission_run", "准入脚本执行记录", st,
            f"最近执行 {last.get('started_at')}，退出码 {rc}，"
            f"耗时 {last.get('duration_s')}s",
            "" if rc == 0 else "查看日志定位失败阶段后重跑", required=False))

    # ③ 环境指纹是否仍与校准时一致（换屏/DPI/版本后坐标全部失效）
    if calib is not None:
        fp = uc.env_fingerprint(None)
        e = (calib.get("env") or {})
        diffs = []
        if fp.get("screen") != e.get("screen"):
            diffs.append(f"屏幕 {fp.get('screen')} ≠ 校准 {e.get('screen')}")
        if abs((fp.get("dpi_scale") or 1.0) - (e.get("dpi_scale") or 1.0)) >= 0.01:
            diffs.append(f"DPI {fp.get('dpi_scale')} ≠ 校准 {e.get('dpi_scale')}")
        sv = e.get("jianying_version")
        if sv and sv != fp.get("jianying_version"):
            diffs.append(f"剪映 {fp.get('jianying_version')} ≠ 校准 {sv}")
        if diffs:
            checks.append(_item(
                "env_match", "环境指纹与校准时一致", "fail",
                "；".join(diffs),
                "环境变了必须重跑准入，不能沿用旧坐标"))
        else:
            checks.append(_item(
                "env_match", "环境指纹与校准时一致", "ok",
                f"{'x'.join(str(x) for x in (e.get('screen') or []))} / "
                f"DPI {e.get('dpi_scale')} / 剪映 {e.get('jianying_version')}"))

        # ④ 校准必填参数完整性（缺键会在 UI 流程中途才炸）
        vr = uc.validate_calibration(calib=calib)
        missing = vr.get("missing") or []
        checks.append(_item(
            "params_complete", "校准必填参数完整", "fail" if missing else "ok",
            (f"缺少 {len(missing)} 项：{', '.join(missing)}"
             if missing else f"{len(uc.REQUIRED_PARAMS)} 项必填参数齐全"),
            "重跑准入补齐缺失参数" if missing else ""))

        # ⑤ 窗口客户区尺寸（坐标是绝对像素，尺寸不符全链路错位）
        fr = e.get("fullscreen_rect")
        if fr and len(fr) == 4:
            checks.append(_item(
                "window_geometry", "窗口客户区尺寸已记录", "ok",
                f"目标 {fr[2] - fr[0]}×{fr[3] - fr[1]}；"
                f"任务启动时自动最大化并严格校验（容差 {e.get('rect_tolerance', 5)}px）"))
        else:
            checks.append(_item(
                "window_geometry", "窗口客户区尺寸已记录", "fail",
                "校准缺少 fullscreen_rect，运行时无法校验窗口尺寸",
                "重跑准入以记录窗口尺寸"))

    # ⑥ UI 自动化依赖
    missing_dep = [m for m in ("uiautomation", "PIL") if not _importable(m)]
    checks.append(_item(
        "py_deps", "UI 自动化依赖", "fail" if missing_dep else "ok",
        ("缺少：" + ", ".join(missing_dep)) if missing_dep else "uiautomation / PIL 可用",
        "pip install uiautomation pillow" if missing_dep else ""))

    # ⑦ 剪映进程（提示项：不在跑不代表不能跑，启动任务时可冷启动）
    running = jianying_running()
    checks.append(_item(
        "jianying_process", "剪映进程", "ok" if running else "warn",
        "剪映正在运行" if running else "剪映未运行（任务启动时可冷启动拉起）",
        "" if running else "如需立即自检窗口，请先启动剪映", required=False))

    hard = [c for c in checks if c["required"]]
    failed = [c for c in hard if c["status"] == "fail"]
    ok = not failed
    summary = ("可以执行 UI 自动剪辑" if ok
               else "暂不能执行 UI 自动剪辑：" + "；".join(c["name"] for c in failed))
    # 执行中：把日志末尾一并带回，让界面能实时看到进展（否则用户只看到路径，
    # 以为卡住/失败）。取 60 行足够覆盖最近阶段的操作与报错。
    run = None
    if _running:
        run = dict(_running)
        run["log_tail"] = _log_tail(_running.get("log_path"), 60)
    return {
        "ok": ok, "summary": summary, "checks": checks,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "calibration_file": calib_file,
        "available": _list_calibrations(),
        "last_run": last,
        "running": run,
        "admission_cmd": "python pipeline_ui/admission_test.py --stop-after export --vocal-mode vocal",
    }


def _importable(name):
    try:
        __import__(name)
        return True
    except Exception:
        return False


def start():
    """后台执行准入脚本，记录退出码与日志（「成功执行」的判定依据）。"""
    global _running
    with _lock:
        if _running and _running.get("status") == "running":
            return False, "准入校准正在执行中，请等待完成"
        ts = time.strftime("%Y%m%d-%H%M%S")
        os.makedirs(paths.LOG_DIR, exist_ok=True)
        log_path = os.path.join(paths.LOG_DIR, f"ui_admission_{ts}.log")
        started = time.strftime("%Y-%m-%d %H:%M:%S")
        _running = {"status": "running", "started_at": started, "log_path": log_path}
        t = threading.Thread(target=_run, args=(log_path, started), daemon=True)
        t.start()
        return True, "准入校准已启动（会操作剪映界面，期间请勿动鼠标键盘）"


def stop():
    """停止进行中的准入执行：杀掉 admission_test.py 进程树（含其拉起的剪映）。

    卡死时（如冷启动等卡片、回顶振荡）p.wait() 一直阻塞，前端只能等到超时。
    这里直接 taskkill /T /F 砍进程树，让 _run 的 p.wait() 返回、finally 落记录，
    前端轮询即可看到 running 消失，从而能重新点「运行准入校准」。
    """
    global _running
    with _lock:
        if not _running or _running.get("status") != "running":
            return False, "当前没有正在执行的准入校准"
        pid = _running.get("pid")
        if not pid:
            return False, "执行进程尚未就绪，请稍后再试"
        # 标记 stopping：前端据此禁用运行/停止按钮，finally 据此记为「用户停止」
        _running["status"] = "stopping"
        _running["stop_requested"] = True
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                       capture_output=True, timeout=20, creationflags=_NO_WINDOW)
    except Exception as e:
        return False, f"停止失败: {e}"
    return True, "已停止准入校准（剪映也一并关闭），可重新运行"


def _run(log_path, started):
    global _running
    t0 = time.time()
    rc = -1
    try:
        # Console 用 pythonw 启动时 sys.executable 是 pythonw.exe，
        # 准入脚本大量 print，必须换 python.exe 否则 stdout=None 直接崩
        exe = sys.executable
        if exe.lower().endswith("pythonw.exe"):
            alt = exe[:-len("pythonw.exe")] + "python.exe"
            if os.path.isfile(alt):
                exe = alt
        cmd = [exe, os.path.join(_UI_DIR, "admission_test.py"),
               "--stop-after", "export", "--vocal-mode", "vocal"]
        # 与 runner.py:914 对齐：准入日志含 ⏱/⚠️/✅ 等 emoji，子进程若不指定
        # PYTHONIOENCODING，Windows 下 stdout 落回 GBK，print 即 UnicodeEncodeError
        # （实测在 op_stage('2 UI初始化') 处崩溃，11s 退出码 1，看似"没进编辑页"）
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        with open(log_path, "w", encoding="utf-8") as lf:
            p = subprocess.Popen(cmd, cwd=_UI_DIR, stdout=lf, stderr=subprocess.STDOUT,
                                 env=env, creationflags=_NO_WINDOW)
            with _lock:
                if _running:
                    _running["pid"] = p.pid
            rc = p.wait()
    except Exception as e:
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"\n[console] 启动准入脚本失败: {e}\n")
    finally:
        with _lock:
            stopped = bool(_running and _running.get("stop_requested"))
            _running = None
        dur = round(time.time() - t0, 1)
        rec = _load_record()
        hist = rec.get("history") or []
        entry = {"started_at": started, "exit_code": rc, "duration_s": dur,
                 "log_path": log_path}
        if stopped:
            entry["stopped"] = True
            entry["exit_code"] = -9  # 约定：用户主动停止（区别于脚本自身失败）
        hist.insert(0, entry)
        _save_record({"last_run": entry, "history": hist[:20]})
