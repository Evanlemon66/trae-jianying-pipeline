# -*- coding: utf-8 -*-
"""
初始化测试草稿（复用 pipeline 标准流程）—— 供 ui_pipeline [0] 步与 admission_test 直接调用

流程：
  1. create_empty_draft(staging=True)  → 暂存区(__jybuild__)构建干净草稿，剪映不可见
  2. inject_videos_into_draft          → 注入指定目录的视频到主轨
  3. merge_preset_into_draft           → 合并预设（拉伸到总时长）
  4. save_draft                        → 保存到暂存区
  5. publish_staged_draft              → shutil.move 原子发布到 com.lveditor.draft + 注册 root_meta_info
  6. ui_nav.open_draft                 → 在剪映中打开草稿

函数调用：
  from init_draft import init_draft
  init_draft()                                  # 草稿名/素材目录取 presets.json admission 段
  init_draft(draft_name='X', video_dir=r'D:/path/to/videos') # 自定义

CLI（不带参数时 --draft-name/--video-dir/--limit 等默认值同样来自 admission 段）：
  py -3.12 pipeline_ui/init_draft.py
  py -3.12 pipeline_ui/init_draft.py --draft-name X --video-dir "<素材目录>" --limit 5 --no-open
"""
import os, sys, glob, time, unicodedata, re

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(0, os.path.normpath(os.path.join(_HERE, '..', 'pipeline')))
sys.path.insert(0, os.path.normpath(os.path.join(_HERE, '..', 'lib')))

import job_manifest as jm  # noqa: E402

from pipeline import (
    create_empty_draft,
    inject_videos_into_draft,
    merge_preset_into_draft,
    publish_staged_draft,
    find_preset_by_name,
    resolve_presets,
    save_draft,
    set_cover_composition,
    set_draft_cover,
    write_preset_manifest,
    DRAFT_ROOT,
)

# ====== 默认配置 ======
# 草稿名/素材目录不写死：独立 CLI 与 init_draft() 缺省时由 presets.json 的 admission 段推导
# （draft_name + video 的 root_index/series_index/glob/limit/range），推导失败直接报错。
# 预设默认从 pipeline/presets.json 读取（可用 profile 选 presets_<组名>）；
# 传 presets=[("名", alpha), ...] 可显式覆盖
VIDEO_GLOB = "第*集.mp4"
VIDEO_LIMIT = 5                          # 取前 N 集，None 表示全部
# ================================


def admission_defaults(need_video=True, need_name=True):
    """独立 CLI 的默认值来源：presets.json 的 admission 段（唯一真源）。

    素材：admission.video.root 显式优先；否则 series_root 下第 series_index 个剧集目录
          （没有匹配视频就顺延下一个），glob/limit/range 原样复用既有解析；
    草稿名：admission.draft_name。
    推导不出来抛 ValueError，不回落任何写死的剧名/路径。
    """
    from export_config import get_admission_config
    from admission_draft import normalize_config, resolve_series_dir
    raw = get_admission_config()
    if not need_name and not str(raw.get('draft_name') or '').strip():
        # --draft-name 已显式给出，草稿名无需推导；补占位只为通过 normalize 校验
        raw = {**raw, 'draft_name': '__cli_override__'}
    cfg = normalize_config(raw)
    out = {
        'draft_name': cfg['draft_name'] if need_name else None,
        'video_dir': None,
        'video_glob': cfg['video']['glob'],
        'video_limit': cfg['video']['limit'],
        'video_range': cfg['video']['range'],
    }
    if need_video:
        out['video_dir'], _hits = resolve_series_dir(cfg['video'])
    return out


def natural_sort_key(s):
    import re
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r'(\d+)', s)]


def _probe_duration_sec(path):
    """ffprobe 时长（秒），失败返回 0。"""
    try:
        from utils.formatters import get_duration_ffprobe_cached
        return float(get_duration_ffprobe_cached(path) or 0)
    except Exception as e:
        print(f"  [warn] ffprobe 失败 {os.path.basename(path)}: {e}")
        return 0.0


def _main_track_segments(draft):
    for tr in draft.get('tracks') or []:
        if tr.get('type') == 'video':
            return tr.get('segments') or []
    return []


def _validate_built_draft(draft, episodes, expected_us):
    """构建后校验：主轨段数=视频数、轨道数>1、总时长与源文件一致。返回错误列表。"""
    errs = []
    segs = _main_track_segments(draft)
    if len(segs) != len(episodes):
        errs.append(f'主轨段数 {len(segs)} != 视频数 {len(episodes)}')
    n_tracks = len(draft.get('tracks') or [])
    if n_tracks <= 1:
        errs.append(f'轨道数 {n_tracks} <= 1（预设未合并成功？）')
    got_us = int(draft.get('duration') or 0)
    if expected_us > 0:
        diff_us = abs(got_us - expected_us)
        tol_us = max(2_000_000, int(expected_us * 0.01))
        if diff_us > tol_us:
            errs.append(f'总时长 {got_us/1e6:.1f}s 与源文件 {expected_us/1e6:.1f}s '
                        f'偏差 {diff_us/1e6:.1f}s（容差 {tol_us/1e6:.1f}s）')
    return errs


def _wait_target_quiesce(content_path, stable_rounds=2, probe_gap=1.0, max_wait=12.0):
    """发布前等待剪映 autosave 落盘：目标 draft_content.json 的 mtime 连续 stable_rounds 次探测不变。
    目标不存在（首次发布）直接返回，零开销。"""
    if not os.path.exists(content_path):
        return
    t0 = time.time()
    last = os.path.getmtime(content_path)
    stable = 0
    while stable < stable_rounds and time.time() - t0 < max_wait:
        time.sleep(probe_gap)
        try:
            m = os.path.getmtime(content_path)
        except OSError:
            return
        if m == last:
            stable += 1
        else:
            stable, last = 0, m
    print(f"   静默检查通过: 目标草稿 mtime 已稳定（{time.time()-t0:.1f}s）")


def parse_video_range(spec, total):
    """把区间字符串解析为 1-based 集号列表（升序去重）。
    支持：'5'（单集）、'5-15'（第5到15集，含端点）、'5-'（第5集到末尾）、
    '-10'（前10集）、'1,3,5-8'（逗号组合）。越界集号自动忽略并提示。
    非法格式抛 ValueError。"""
    picked = set()
    for raw in str(spec).split(','):
        part = raw.strip()
        if not part:
            continue
        m = re.fullmatch(r'(\d*)-(\d*)', part)   # 同时覆盖 '5-15' / '5-' / '-10'
        if m:
            lo = int(m.group(1)) if m.group(1) else 1
            hi = int(m.group(2)) if m.group(2) else total
            if lo < 1 or hi < lo:
                raise ValueError(f'非法区间: {part!r}')
            picked.update(range(lo, hi + 1))
        elif part.isdigit():
            picked.add(int(part))
        else:
            raise ValueError(f'非法集号: {part!r}')
    out = sorted(i for i in picked if 1 <= i <= total)
    if not out:
        raise ValueError(f'区间 {spec!r} 未命中任何集（共 {total} 集）')
    if len(out) < len(picked):
        print(f"  ⚠️ 区间 {spec!r} 有 {len(picked) - len(out)} 个集号超出范围（共 {total} 集），已忽略")
    return out


COVER_IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.webp')


def find_series_cover(video_dir, allow_any_image=False, profile=None):
    """在剧目录里找现成封面图，返回路径或 None。

    首组是 b/c 时先取该组自己的竖版封面（与克隆版口径一致），再走通用顺序；
    默认组/A 组行为不变。其余级别与 `pipeline/batch_runner.py` 的封面自动探测一致：
      1) `cover_job/04_covers/cover_04_vertical.<ext>`  —— 封面契约图（drama-cover-builder 产物）
      2) `封面.<ext>`
      3) 目录下任意图片按文件名排序取第一张（仅 allow_any_image=True 时）
      4) 都没有 → 返回 None，交给首集抽帧兜底
    """
    if not video_dir or not os.path.isdir(video_dir):
        return None

    key = str(profile or "").strip().lower()
    if key.startswith("presets_"):
        key = key[len("presets_"):]
    for suf in ("_group", "-group", "组"):
        if key.endswith(suf):
            key = key[: -len(suf)].strip("_-")
            break
    if key and key not in ("a", "base"):
        p = jm.resolve_profile_cover(os.path.join(video_dir, "cover_job"), profile)
        if p:
            return p

    # 1) 封面契约竖版图
    for ext in COVER_IMAGE_EXTS:
        p = os.path.join(video_dir, 'cover_job', '04_covers', f'cover_04_vertical{ext}')
        if os.path.isfile(p):
            return p

    # 2) 封面.<ext>
    for ext in COVER_IMAGE_EXTS:
        p = os.path.join(video_dir, f'封面{ext}')
        if os.path.isfile(p):
            return p

    if not allow_any_image:
        return None

    # 3) 目录下任意图片（含 bmp，与 batch_runner 口径一致）
    exts = COVER_IMAGE_EXTS + ('.bmp',)
    imgs = sorted(
        f for f in os.listdir(video_dir)
        if os.path.splitext(f)[1].lower() in exts
        and os.path.isfile(os.path.join(video_dir, f))
    )
    if imgs:
        return os.path.join(video_dir, imgs[0])
    return None


def init_draft(draft_name: str = None,
               video_dir: str = None,
               presets=None,
               preset_profile: str = None,
               video_glob: str = VIDEO_GLOB,
               video_limit=VIDEO_LIMIT,
               video_range: str = None,
               cut_s: float = None,
               cover_image: str = None,
               cover_any_image: bool = False,
               normalize: bool = False,
               open_after: bool = True) -> dict:
    """构建并（可选）打开测试草稿。返回 {'ok': bool, 'episodes': int, 'duration_s': float, 'error': str|None}
    normalize=False 时直接引用原始视频（HEVC/非常规尺寸也不重编码，剪映原生支持），省去逐集编码。
    draft_name/video_dir 传 None 时从 presets.json 的 admission 段推导，推导失败返回 ok=False。"""
    if draft_name is None or video_dir is None:
        try:
            _d = admission_defaults(need_video=video_dir is None,
                                    need_name=draft_name is None)
        except ValueError as e:
            return {'ok': False, 'episodes': 0, 'duration_s': 0,
                    'error': f'无法从 presets.json 的 admission 段推导默认值: {e}'}
        draft_name = draft_name or _d['draft_name']
        video_dir = video_dir or _d['video_dir']
    presets_from_config = presets is None
    if presets_from_config:
        try:
            presets, _src = resolve_presets(preset_profile)
        except RuntimeError as e:
            print(f"❌ {e}")
            return {'ok': False, 'episodes': 0, 'duration_s': 0, 'error': str(e)}
        if _src:
            print(f"🧩 预设来源: {_src}")
    from ui_core import op_stage, op_stage_end
    op_stage('1 生成草稿（包含预设+时间线裁剪）')

    # ── 分段计时：本步骤几乎全是非 UI 工作（ffprobe/文件发布/等编辑器），
    #    op_mark 只有 1 个点击，光看操作时间线会误以为不耗时 ──
    _phases = []
    _t_phase = [time.time()]

    def _phase(name):
        now = time.time()
        _phases.append((name, now - _t_phase[0]))
        print(f"   ⏱ {name}: {now - _t_phase[0]:.1f}s")
        _t_phase[0] = now

    # ── Step 1: 扫视频 ──
    episodes = sorted(
        glob.glob(os.path.join(video_dir, video_glob)),
        key=lambda p: natural_sort_key(os.path.basename(p)),
    )
    if not episodes:
        return {'ok': False, 'episodes': 0, 'duration_s': 0,
                'error': f'没找到视频: {video_dir}/{video_glob}'}
    if video_range:
        idxs = parse_video_range(video_range, len(episodes))   # 非法区间直接抛错终止
        episodes = [episodes[i - 1] for i in idxs]
        print(f"📼 video_range={video_range} → 取第 {idxs[0]}~{idxs[-1]} 集共 {len(episodes)} 个")
    if video_limit:
        episodes = episodes[:video_limit]
    print(f"📼 取 {len(episodes)} 个视频")
    _phase('扫视频')

    # ── Step 2: 暂存区构建干净草稿（剪映不可见）──
    print(f"\n📝 暂存区构建草稿: {draft_name}")
    stage_dir, jp_new, draft = create_empty_draft(draft_name, staging=True)
    _phase('构建草稿骨架')
    if not stage_dir:
        return {'ok': False, 'episodes': 0, 'duration_s': 0,
                'error': '创建草稿失败（未找到模板草稿 default/pipeline_test/demo_test）'}

    # ── Step 3: 注入视频 + 合并预设 ──
    print(f"\n🎬 注入视频")
    episodes_info = inject_videos_into_draft(draft, episodes, normalize=normalize)
    _phase(f'注入视频（ffprobe {len(episodes)} 集）')
    if presets_from_config:
        # 注入后画布已取首集真实分辨率，此时再决定 presets_<组>_landscape 是否生效。
        canvas = draft.get('canvas_config') or {}
        orientation = ('landscape' if float(canvas.get('width') or 0) >
                       float(canvas.get('height') or 0) else 'portrait')
        try:
            presets, _src = resolve_presets(preset_profile, orientation=orientation)
        except RuntimeError as e:
            print(f"❌ {e}")
            return {'ok': False, 'episodes': 0, 'duration_s': 0, 'error': str(e)}
        if _src:
            print(f"🧩 按目标画布解析预设: {_src}")
    total_us = draft.get("duration", 0)
    print(f"   总时长: {total_us/1e6:.1f}s")

    preset_manifest = {"profile": preset_profile, "presets": [], "tracks": [], "materials": {},
                       "built_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    for preset_item in presets:
        pn, alpha = preset_item[:2]
        layout = preset_item[2] if len(preset_item) > 2 else {}
        pp = find_preset_by_name(pn)
        if not pp:
            print(f"  ⚠️ 未找到预设: {pn}，跳过")
            continue
        print(f"\n🎨 合并预设: {pn}" + (f" (clip.alpha={alpha})" if alpha is not None else ""))
        one = {}
        merge_preset_into_draft(draft, pp, stretch_to_duration_us=total_us,
                                clip_alpha=alpha, out_manifest=one, layout=layout)
        preset_manifest["presets"].append({"name": pn, "alpha": alpha, **layout})
        preset_manifest["tracks"].extend(one.get("tracks") or [])
        for _mk, _ids in (one.get("materials") or {}).items():
            preset_manifest["materials"].setdefault(_mk, []).extend(_ids)
    _phase('合并预设')

    # ── Step 3.5: 构建期校验（段数 / 轨道数 / 总时长）──
    if not normalize:
        # 不编码时注入的就是原文件，直接复用注入阶段已探测的时长（省 80 次 ffprobe，~1-2 分钟）
        src_durations = [e['duration_us'] / 1e6 for e in episodes_info]
    else:
        src_durations = [_probe_duration_sec(p) for p in episodes]
    expected_us = int(round(sum(src_durations) * 1e6))
    print(f"   源文件总时长: {expected_us/1e6:.1f}s（{', '.join(f'{d:.1f}' for d in src_durations)}）")
    errs = _validate_built_draft(draft, episodes, expected_us)
    for msg in errs:
        print(f"  ❌ 校验失败: {msg}")
    if errs:
        return {'ok': False, 'episodes': len(episodes_info),
                'duration_s': round(total_us / 1e6, 1), 'error': '; '.join(errs)}
    print(f"  ✅ 校验通过: 主轨 {len(episodes_info)} 段 / 轨道 {len(draft.get('tracks') or [])} 条 / "
          f"总时长 {total_us/1e6:.1f}s")
    _phase('构建期校验')

    # ── Step 3.6: 时间线裁剪（发布前执行——剪映尚未打开本稿，写入不会被覆盖；
    #    旧方案在 [2] 改盘上 JSON，会被打开中草稿的后续保存覆盖回未裁剪版）──
    if cut_s and float(cut_s) > 0:
        from pipeline import crop_before_us, rebase_timeline, get_main_video_duration
        cut_us = int(round(float(cut_s) * 1e6))   # 新稿主轨从 0 起，裁点 = cut_s
        cut_segs = crop_before_us(draft, cut_us)
        moved = rebase_timeline(draft, cut_us)
        after_us = int(get_main_video_duration(draft) or 0)
        main_after_us = 0
        for seg in _main_track_segments(draft):
            target = seg.get('target_timerange') or {}
            end = int(target.get('start', 0) or 0) + int(target.get('duration', 0) or 0)
            main_after_us = max(main_after_us, end)
        if main_after_us <= 0:
            error = (f'裁剪后主轨时长为 0（cut_s={float(cut_s):g}s，裁剪前总时长 '
                     f'{total_us/1e6:.1f}s），请确保 cut_s 小于总时长；已取消保存和发布')
            print(f"  ❌ {error}")
            return {'ok': False, 'episodes': len(episodes_info),
                    'duration_s': 0.0, 'error': error}
        draft['duration'] = after_us
        total_us = after_us
        print(f"  ✂️ 发布前裁剪 {float(cut_s):g}s：裁段 {len(cut_segs)} 条，左移 {moved} 段，"
              f"总时长 → {total_us/1e6:.1f}s")
        _phase('发布前时间线裁剪')

    # ── Step 3.6: 封面（① 上传 > ② 剧目录契约图/封面.* > ③ 任意图（开关）> ④ 抽帧）──
    cover_src = cover_image or find_series_cover(
        video_dir, allow_any_image=cover_any_image, profile=preset_profile)
    if cover_src:
        if cover_image:
            print(f"  🖼️ 封面来源：上传图 {os.path.basename(cover_src)}")
        else:
            print(f"  🖼️ 封面来源：剧目录现成图 {os.path.basename(cover_src)}（未上传封面）")
        # 只写 draft_cover.jpg 不够：剪映 5.9 打开草稿时若顶层 cover 字段为 None，
        # 会用首帧覆盖 draft_cover.jpg（实测 cover_job 设计图 1080x1920 被换成
        # 405x720 首帧）。必须同时建 composition 材质 + 顶层 cover 字段，并随
        # 下方 save_draft 一起落盘，设计封面才能活到导出成品上（与串流侧同口径）。
        try:
            comp_ok = set_cover_composition(draft, stage_dir, cover_src)
        except Exception as e:
            comp_ok = False
            print(f"  ⚠️ 封面 composition 异常（已忽略，继续发布）: {e}")
        if not comp_ok:
            print("  ⚠️ 封面 composition 未写入：剪映打开草稿时可能用首帧覆盖封面")
        try:
            cover_ok = set_draft_cover(stage_dir, cover_image=cover_src)
        except Exception as e:
            cover_ok = False
            print(f"  ⚠️ 封面写入异常（已忽略，继续发布）: {e}")
        if cover_ok:
            print(f"  🖼️ 已写入封面: {os.path.basename(cover_src)}")
        else:
            print("  ⚠️ 封面写入失败，继续（导出将用剪映默认首帧封面）")
    else:
        # 既没上传、剧目录也没有现成封面图：从首集视频抽帧生成草稿封面。
        # 不抽帧会导致导出后「缺封面」把整条 pipeline 判失败（剪映 5.9 不再自动落封面图）。
        try:
            cover_ok = set_draft_cover(stage_dir, extract_from_video=episodes[0],
                                       video_start_s=float(cut_s or 0.0))
        except Exception as e:
            cover_ok = False
            print(f"  ⚠️ 抽帧封面异常（已忽略，继续发布）: {e}")
        if cover_ok:
            print(f"  🖼️ 封面来源：首集抽帧 {os.path.basename(episodes[0])}"
                  "（未上传封面、剧目录无现成图）")
            # 抽帧结果同样要建 composition：否则剪映打开草稿会用第 0 帧覆盖掉
            # 智能选帧挑出来的封面。
            try:
                set_cover_composition(draft, stage_dir,
                                      os.path.join(stage_dir, 'draft_cover.jpg'))
            except Exception as e:
                print(f"  ⚠️ 抽帧封面 composition 异常（已忽略，继续发布）: {e}")
        else:
            print("  ⚠️ 抽帧封面失败，继续（导出将用剪映默认首帧封面）")
    _phase('写入封面')

    # ── Step 4: 保存到暂存区 ──
    save_draft(draft, jp_new)
    write_preset_manifest(stage_dir, preset_manifest)
    print(f"\n💾 暂存区草稿已保存")
    _phase('保存暂存区')

    # ── Step 5: 原子发布到剪映目录 + 注册索引 ──
    # 发布前先回首页：剪映打开着同名草稿时目录被占用，rename 会 PermissionError。
    # 回首页还会触发剪映对该草稿的 autosave 异步写回，必须等目标文件 mtime 静默后再发布，
    # 否则写回会覆盖刚发布的新草稿（热复用路径的核心风险）。
    print(f"\n🚀 发布草稿")
    try:
        import ui_nav
        from ui_core import connect_jianying as _cj
        _w, _pt = _cj(retry=False)
        if _w is not None and _pt == 'edit':
            ui_nav.switch_to_home(max_wait=15)
            time.sleep(1)
    except Exception as e:
        print(f"  [warn] 回首页失败（若同名草稿未打开可忽略）: {e}")
    _wait_target_quiesce(os.path.join(DRAFT_ROOT, draft_name, 'draft_content.json'))
    target, content_path = publish_staged_draft(stage_dir, draft_name, duration_us=total_us)
    print(f"   发布目录: {target}")
    _phase('发布到剪映目录（含静默检查）')

    # ── Step 6: 用 UI 自动化打开草稿 ──
    if open_after:
        print(f"\n⏳ 切换到剪映首页 → 打开草稿...")
        time.sleep(2)
        import ui_nav
        ui_nav.switch_to_home()
        time.sleep(2)
        _phase('切换首页')
        ui_nav.open_draft(draft_name, timeout=60)
        print(f"\n✅ 草稿已在剪映中打开！")
        _phase('打开草稿（含进编辑页轮询）')

    _total = sum(d for _n, d in _phases)

    def _dw(s):
        # 中文/全角算 2 列，保证秒数落在同一列
        return sum(2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1 for ch in s)

    _w = max(_dw(n) for n, _d in _phases)
    print(f"\n   ⏱ [0] 初始化草稿分段汇总（合计 {_total:.1f}s）:")
    for _n, _d in _phases:
        print(f"      {_n}{' ' * (_w - _dw(_n))}  {_d:6.1f}s")

    return {'ok': True, 'episodes': len(episodes_info), 'draft_name': draft_name,
            'duration_s': round(total_us / 1e6, 1), 'error': None}


def main():
    import argparse
    ap = argparse.ArgumentParser(
        description='初始化测试草稿（--draft-name/--video-dir/--limit 缺省值来自 presets.json 的 admission 段）')
    ap.add_argument('--draft-name', default=None, help='默认 admission.draft_name')
    ap.add_argument('--video-dir', default=None,
                    help='默认 admission.video（根目录索引 + 剧集索引解析，无匹配视频自动顺延）')
    ap.add_argument('--video-glob', default=None, help='默认 admission.video.glob')
    ap.add_argument('--limit', type=int, default=None,
                    help='默认 admission.video.limit；0 表示全部')
    ap.add_argument('--video-range', default=None,
                    help='默认 admission.video.range，如 "3-10" / "5-" / "1,3,5-8"')
    ap.add_argument('--profile', default=None, metavar='A',
                    help='预设组名（presets.json 里的 presets_<组名>），多账号各用各的预设')
    ap.add_argument('--no-open', action='store_true', help='只发布，不在剪映中打开')
    ap.add_argument('--cover-any-image', action='store_true',
                    help='封面兜底允许用剧目录里任意图片（默认关闭：只认 cover_job 契约图 / 封面.*，'
                         '都没有则抽帧）')
    args = ap.parse_args()
    try:
        d = admission_defaults(need_video=args.video_dir is None,
                               need_name=args.draft_name is None)
    except ValueError as e:
        print(f'❌ 无法从 presets.json 的 admission 段推导默认值: {e}')
        sys.exit(1)
    r = init_draft(draft_name=args.draft_name or d['draft_name'],
                   video_dir=args.video_dir or d['video_dir'],
                   preset_profile=args.profile,
                   video_glob=args.video_glob or d['video_glob'],
                   video_limit=args.limit if args.limit is not None else d['video_limit'],
                   video_range=args.video_range if args.video_range is not None else d['video_range'],
                   cover_any_image=args.cover_any_image,
                   open_after=not args.no_open)
    if not r['ok']:
        print(f"❌ {r['error']}")
        sys.exit(1)
    print(f"   总时长: {r['duration_s']}s，视频: {r['episodes']} 集")


if __name__ == '__main__':
    main()
