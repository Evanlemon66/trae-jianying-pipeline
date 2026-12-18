# -*- coding: utf-8 -*-
"""多剧批量剪辑 v2 契约（schema_version=2）。

阶段 0：仅冻结请求结构、字段约束与错误分类，**不实现执行**。
后续阶段（runner 父子调度、app.py dry-run/start、前端）复用本模块做同一套
校验，保证「契约只有一份真源」，不在多处漂移。

边界：
- 本模块只做**结构校验**（类型、范围、枚举、不变量），不检查路径是否真实存在、
  不读取 presets.json、不启动进程。路径存在性与真实解析在 dry-run/start 阶段
  复用 paths.check / status 完成（阶段 2）。
- profile 归一化口径与 runner._norm_profiles 保持一致（去 presets_ 前缀、小写、
  去重保序）；此处内联一份以避免循环导入，阶段 2 可统一收口。
"""
from __future__ import annotations

MODES = ("batch", "ui")
SELECTION_MODES = ("all", "range", "first")
COVER_FALLBACKS = ("abort", "source")
RESOLUTIONS = ("480P", "720P", "1080P", "2K", "4K")
VOCAL_MODES = ("none", "vocal", "background")

# v2 顶层禁止出现的 v1 / 仅导出字段（防混合）
TOP_FORBIDDEN_KEYS = ("series_dir", "draft_name", "items", "profiles", "profile",
                      "cover_image", "cover_fallback", "selection", "cut")
# 单个 job 内禁止出现的字段（防混合模式 / 递归批次）
JOB_FORBIDDEN_KEYS = ("mode", "draft_name", "items", "jobs", "schema_version",
                      "profiles", "profile")


class BatchContractError(ValueError):
    """v2 契约校验失败。code + job_index + field 用于前端定位到 jobs[i].field。"""

    def __init__(self, code, message, job_index=None, field=None):
        super().__init__(message)
        self.code = code
        self.job_index = job_index
        self.field = field

    def to_dict(self):
        return {"code": self.code, "message": str(self),
                "job_index": self.job_index, "field": self.field}


class UnsupportedBatchContract(BatchContractError):
    """v2 结构合法，但执行尚未实施（阶段 0 占位）。阶段 2 落地后移除。"""

    def __init__(self, message=None):
        super().__init__("unsupported", message or "v2 多剧批量剪辑尚未实施")


def _norm_profile_name(name):
    """与 runner._norm_profiles 同口径：去 presets_ 前缀、小写、空串丢弃。"""
    s = str(name or "").strip()
    if s.lower().startswith("presets_"):
        s = s[len("presets_"):].strip()
    return s.lower()


def _check(cond, code, message, job_index=None, field=None):
    if not cond:
        raise BatchContractError(code, message, job_index, field)


def _validate_selection(sel, job_index):
    _check(isinstance(sel, dict), "bad_selection", "selection 必须是对象",
           job_index, "selection")
    mode = sel.get("mode") or "all"
    _check(mode in SELECTION_MODES, "bad_selection_mode",
           f"selection.mode 必须是 {SELECTION_MODES}", job_index, "selection.mode")
    out = {"mode": mode}
    if mode == "range":
        try:
            a = int(sel.get("from") or 0)
            b = int(sel.get("to") or 0)
        except (TypeError, ValueError):
            _check(False, "bad_selection_range", "selection.from/to 必须是整数",
                   job_index, "selection")
            a = b = 0
        _check(a >= 1 and b >= a, "bad_selection_range",
               "selection 区间非法（from>=1 且 to>=from）", job_index, "selection")
        out.update({"from": a, "to": b})
    elif mode == "first":
        try:
            n = int(sel.get("n") or 0)
        except (TypeError, ValueError):
            _check(False, "bad_selection_first", "selection.n 必须是整数",
                   job_index, "selection.n")
            n = 0
        _check(n >= 1, "bad_selection_first", "selection.n 必须是正整数",
               job_index, "selection.n")
        out["n"] = n
    return out


def _validate_cut(cut, job_index):
    if cut in (None, ""):
        return None
    try:
        c = float(cut)
    except (TypeError, ValueError):
        _check(False, "bad_cut", "裁剪秒数必须是数字", job_index, "cut")
        c = 0.0
    _check(c == c, "bad_cut", "裁剪秒数必须是数字", job_index, "cut")  # NaN
    _check(0 <= c <= 3600, "bad_cut", "裁剪秒数应在 0–3600 秒之间", job_index, "cut")
    c = round(c, 3)
    return None if c == 0 else c


def _validate_versions(versions, job_index):
    _check(isinstance(versions, list) and versions,
           "empty_versions", "versions 必须是非空数组", job_index, "versions")
    out = []
    seen = set()
    for vi, ver in enumerate(versions):
        f = f"versions[{vi}]"
        _check(isinstance(ver, dict), "bad_version", f"{f} 必须是对象", job_index, f)
        raw_profile = ver.get("profile", "")
        profile = _norm_profile_name(raw_profile)
        # 首项 profile 可为空（= 默认首组）；后续项必须明确
        if vi == 0:
            _check(isinstance(raw_profile, str), "bad_version_profile",
                   f"{f}.profile 必须是字符串", job_index, f + ".profile")
        else:
            _check(bool(profile), "bad_version_profile",
                   f"{f}.profile 不能为空（克隆版必须指定预设组）",
                   job_index, f + ".profile")
        if profile:
            _check(profile not in seen, "duplicate_version_profile",
                   f"versions 存在重复预设组：{profile}", job_index, f + ".profile")
            seen.add(profile)
        cover_image = str(ver.get("cover_image") or "").strip()
        fb = str(ver.get("cover_fallback") or "").strip().lower()
        if not fb or fb in ("0", "false", "abort", "no", "off"):
            cover_fallback = "abort"
        elif fb in ("1", "true", "source", "yes", "on"):
            cover_fallback = "source"
        else:
            # 拼错的兜底值不静默当 abort：直接报错，避免"以为开了其实没开"
            _check(False, "bad_cover_fallback",
                   f"{f}.cover_fallback 必须是 {COVER_FALLBACKS}", job_index, f + ".cover_fallback")
            cover_fallback = "abort"
        out.append({"profile": profile, "cover_image": cover_image,
                    "cover_fallback": cover_fallback})
    return out


def _validate_export(exp, mode, job_index):
    _check(isinstance(exp, dict), "bad_export", "export 必须是对象", job_index, "export")
    enabled = bool(exp.get("enabled", True))
    dir_ = str(exp.get("dir") or "").strip()
    resolution = exp.get("resolution") or None
    if resolution is not None:
        _check(resolution in RESOLUTIONS, "bad_resolution",
               f"export.resolution 必须是 {RESOLUTIONS} 或 null",
               job_index, "export.resolution")
    raw_t = exp.get("timeout_min")
    timeout_min = None
    if raw_t not in (None, ""):
        try:
            timeout_min = int(raw_t)
        except (TypeError, ValueError):
            _check(False, "bad_timeout", "export.timeout_min 必须是整数", job_index, "export.timeout_min")
            timeout_min = None
    if timeout_min is not None and not (1 <= timeout_min <= 600):
        _check(False, "bad_timeout", "export.timeout_min 应在 1–600 分钟", job_index, "export.timeout_min")
        timeout_min = None
    # 留空/非法：UI 与 batch 均已统一为「停滞检测」——
    # timeout_min 语义 = 零进展窗口下限（None 用各自默认：UI/batch 均 35min），
    # 有进展就不杀、不按总时长限制（2026-12-16 统一，此前是总时长上限/自适应）。
    try:
        retries = int(exp.get("retries") if exp.get("retries") not in (None, "") else 2)
    except (TypeError, ValueError):
        _check(False, "bad_retries", "export.retries 必须是整数", job_index, "export.retries")
        retries = 2
    _check(0 <= retries <= 5, "bad_retries",
           "export.retries 应在 0–5", job_index, "export.retries")
    delay_s = exp.get("delay_s")
    if delay_s in (None, ""):
        delay_s = None
    else:
        try:
            delay_s = float(delay_s)
        except (TypeError, ValueError):
            _check(False, "bad_delay", "export.delay_s 必须是数字",
                   job_index, "export.delay_s")
            delay_s = None
    if delay_s is not None:
        _check(delay_s >= 0, "bad_delay", "export.delay_s 不能为负", job_index, "export.delay_s")
    verify = bool(exp.get("verify", True))

    # 模式适配约束
    if mode == "batch":
        _check(resolution is None, "batch_no_resolution",
               "标准串流不支持 export.resolution（须为 null）",
               job_index, "export.resolution")
    else:  # ui
        _check(delay_s is None, "ui_no_delay",
               "UI 自动剪辑不支持 export.delay_s（须为 null）",
               job_index, "export.delay_s")
        _check(verify is True, "ui_verify_mandatory",
               "UI 自动剪辑必须保持 export.verify=true（不能绕过 exporter 门禁）",
               job_index, "export.verify")
    return {"enabled": enabled, "dir": dir_, "resolution": resolution,
            "timeout_min": timeout_min, "retries": retries,
            "delay_s": delay_s, "verify": verify}


def _validate_ui(ui, mode, job_index):
    if mode == "batch":
        _check(ui is None, "batch_no_ui",
               "标准串流下 ui 必须为 null", job_index, "ui")
        return None
    # ui
    _check(isinstance(ui, dict), "bad_ui",
           "UI 自动剪辑下 ui 必须是对象", job_index, "ui")
    vocal = str(ui.get("vocal_mode") or "none")
    _check(vocal in VOCAL_MODES, "bad_vocal",
           f"ui.vocal_mode 必须是 {VOCAL_MODES}", job_index, "ui.vocal_mode")
    normalize = bool(ui.get("normalize", False))
    subtitle_align = bool(ui.get("subtitle_align", True))
    return {"vocal_mode": vocal, "normalize": normalize, "subtitle_align": subtitle_align}


def _validate_job(job, job_index, require_series, mode):
    """校验单个 job（或 defaults 模板）结构，返回规范化副本。"""
    for key in JOB_FORBIDDEN_KEYS:
        _check(key not in job, "job_forbidden_field",
               f"job 不允许出现字段 {key!r}", job_index, key)
    out = {}
    if require_series:
        series = str(job.get("series_dir") or "").strip()
        _check(bool(series), "missing_series_dir",
               "job.series_dir 不能为空", job_index, "series_dir")
        out["series_dir"] = series
    sel = job.get("selection") or {"mode": "all"}
    out["selection"] = _validate_selection(sel, job_index)
    out["cut"] = _validate_cut(job.get("cut"), job_index)
    prefix = str(job.get("draft_prefix") or "").strip()
    import re as _re
    _check(not (prefix and _re.search(r'[<>:"/\\|?*]', prefix)),
           "bad_prefix", "草稿前缀含非法字符", job_index, "draft_prefix")
    out["draft_prefix"] = prefix
    out["versions"] = _validate_versions(job.get("versions"), job_index)
    exp = job.get("export")
    if exp is None:
        exp = {}
    out["export"] = _validate_export(exp, mode, job_index)
    out["ui"] = _validate_ui(job.get("ui"), mode, job_index)
    return out


def validate_v2_request(payload):
    """校验 v2 请求结构，返回规范化契约副本。

    不合规抛 BatchContractError；合规但尚未实施时由调用方抛 UnsupportedBatchContract。
    """
    _check(isinstance(payload, dict), "not_object", "请求必须是 JSON 对象")
    sv = payload.get("schema_version")
    _check(sv == 2, "bad_schema_version",
           "schema_version 必须为 2（v2 多剧批量剪辑）", field="schema_version")
    mode = payload.get("mode")
    _check(mode in MODES, "bad_mode", f"mode 必须是 {MODES}", field="mode")

    # 顶层禁止夹带 v1 / 仅导出字段
    for key in TOP_FORBIDDEN_KEYS:
        _check(key not in payload, "top_forbidden_field",
               f"v2 请求不允许顶层字段 {key!r}", field=key)

    defaults = payload.get("defaults")
    norm_defaults = None
    if defaults is not None:
        _check(isinstance(defaults, dict), "bad_defaults",
               "defaults 必须是对象", field="defaults")
        # defaults 是模板：结构必须合法，但不要求 series_dir
        norm_defaults = _validate_job(defaults, -1, require_series=False, mode=mode)

    jobs = payload.get("jobs")
    _check(isinstance(jobs, list) and jobs, "empty_jobs",
           "jobs 必须是非空数组", field="jobs")
    norm_jobs = []
    for i, job in enumerate(jobs):
        _check(isinstance(job, dict), "job_not_object",
               f"jobs[{i}] 必须是对象", i)
        norm_jobs.append(_validate_job(job, i, require_series=True, mode=mode))

    return {"schema_version": 2, "mode": mode,
            "defaults": norm_defaults, "jobs": norm_jobs}
