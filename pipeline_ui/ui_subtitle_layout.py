"""终检环节：把 UI 草稿的英文字幕位置对齐到串流任务标准（只改 draft_content.json）。

背景
----
UI 链路（剪映原生「识别字幕 + 翻译」）产出的英文轨 transform.y = -0.64，
串流链路（pipeline/pipeline.py add_text_segments）是 -0.7523595505617979，
导致同一部剧两种导出方式字幕高低不一致。这里在终检（ui_pipeline.step_finalize）
里补一步：按相同判据识别英文轨，把坐标改写成串流常量，不增删任何片段。

判据
----
逐 text 轨统计英文段落占比（ASCII 字母 > 50%，与 ui_recognize_translate 同口径），
占比 >= 0.5 即整条轨视为英文字幕轨 —— 轨内个别 "OK" / "S1" 这类短句会被单条判据
漏掉，按轨整体改写才不会留下半截错位。中文字幕轨（-0.56，两链路本就一致）不动。

安全性
------
* 只写 clip.transform.y（缺 transform 时补），不碰片段时间、样式、轨道顺序。
* 写盘走「临时文件 + os.replace」，保留原文件 BOM；改写前留一份
  draft_content.layout_bak.json 便于回滚。
* 剪映可能正在二次落盘，读到半截 JSON 时短暂重试。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO = os.path.dirname(_HERE)
for _p in (_HERE, os.path.join(_REPO, "pipeline")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from ui_calibration import get_param                      # noqa: E402
from subtitle_layout import (SUBTITLE_Y_EN, subtitle_y_en, subtitle_scale_en,
                             is_english_text, english_font, apply_english_font)  # noqa: E402

BAK_NAME = "draft_content.layout_bak.json"


def _cal(key, default):
    """与 ui_recognize_translate 同口径：识别/翻译相关参数取 calibration 的 recognize section。"""
    try:
        return get_param("recognize", key, default)
    except Exception:
        return default


def _orientation_of(draft) -> str | None:
    """轻量判定画布方向（不 import pipeline.py）；读不到有效尺寸返回 None。"""
    canvas = (draft or {}).get("canvas_config") or {}
    try:
        w, h = float(canvas.get("width")), float(canvas.get("height"))
    except (TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    return "landscape" if w > h else "portrait"


def _draft_path(workdir: str | None, draft_path: str | None) -> tuple[str | None, str | None]:
    """返回 (draft_content.json 路径, 草稿名)。只认 _state.json 记录的草稿名，不按 mtime 猜。"""
    if draft_path:
        return os.path.abspath(draft_path), os.path.basename(os.path.dirname(os.path.abspath(draft_path)))
    if not workdir:
        return None, None
    try:
        with open(os.path.join(workdir, "_state.json"), encoding="utf-8-sig") as f:
            name = (json.load(f).get("draft_name") or "").strip()
    except Exception:
        name = ""
    if not name:
        return None, None
    from ui_recognize_translate import DRAFT_ROOT
    return os.path.join(DRAFT_ROOT, name, "draft_content.json"), name


def _load_json(path: str) -> dict:
    last = None
    for _ in range(3):
        try:
            with open(path, encoding="utf-8-sig") as f:
                return json.load(f)
        except Exception as e:      # 剪映可能正在写盘，短暂重试
            last = e
            time.sleep(0.4)
    raise last


def _text_of(material: dict) -> str:
    c = material.get("content")
    if isinstance(c, str):
        try:
            decoded = json.loads(c)
        except (TypeError, ValueError):
            return c
        if isinstance(decoded, (dict, list)):
            return _text_of({"content": decoded})
        return c
    if isinstance(c, dict):
        return c.get("text") or ""
    if isinstance(c, list):
        return "".join(x.get("text", "") if isinstance(x, dict) else str(x) for x in c)
    return ""


def apply_stream_subtitle_layout(workdir: str | None = None,
                                 draft_path: str | None = None,
                                 y_en: float | None = None) -> dict:
    """把英文轨所有片段的 transform.y 改成串流标准值。

    返回 {'ok', 'changed', 'already', 'tracks', 'draft', 'error'}；
    没有英文轨（翻译没产出）时 ok=True / changed=0，不阻断终检。
    """
    path, name = _draft_path(workdir, draft_path)
    if not path or not os.path.exists(path):
        return {"ok": False, "changed": 0, "already": 0, "tracks": [],
                "draft": path, "error": f"找不到草稿 draft_content.json: {path}"}
    try:
        draft = _load_json(path)
    except Exception as e:
        return {"ok": False, "changed": 0, "already": 0, "tracks": [],
                "draft": path, "error": f"草稿 JSON 读取失败: {e}"}

    # y_en 未显式传入时，按草稿画布方向选值：横屏 -0.9294 / 竖屏 -0.7524
    orientation = _orientation_of(draft)
    if y_en is None:
        y_en = subtitle_y_en(orientation)
    # 横屏英文再缩 0.9（字号下限 5，等效视觉 4.5）；竖屏返回 1.0 表示不动缩放
    en_scale = subtitle_scale_en(orientation)

    ratio = float(_cal("english_ratio", 0.5))
    mats = {m.get("id"): m for m in (draft.get("materials", {}).get("texts") or [])}
    font_spec = english_font()      # 英文轨字体（Montserrat-Black）；没下载则为 None，不动字体
    fonts_changed = 0

    changed = already = 0
    scaled = 0
    tracks_info = []
    for track in draft.get("tracks") or []:
        if track.get("type") != "text":
            continue
        segs = track.get("segments") or []
        if not segs:
            continue
        en = sum(1 for s in segs
                 if is_english_text(_text_of(mats.get(s.get("material_id"), {})), ratio))
        if not en or en / len(segs) < 0.5:
            continue                    # 中文轨（或混杂轨）不动
        y_before = set()
        for seg in segs:
            clip = seg.get("clip")
            if not isinstance(clip, dict):
                clip = {"alpha": 1.0, "flip": {"horizontal": False, "vertical": False},
                        "rotation": 0.0, "scale": {"x": 1.0, "y": 1.0}}
                seg["clip"] = clip
            tf = clip.get("transform")
            if not isinstance(tf, dict):
                tf = {"x": 0.0, "y": y_en}
                clip["transform"] = tf
            old = tf.get("y")
            y_before.add(round(float(old), 4) if isinstance(old, (int, float)) else None)
            if isinstance(old, (int, float)) and abs(float(old) - y_en) < 1e-9:
                already += 1
            else:
                tf["y"] = y_en
                changed += 1
            if en_scale != 1.0:
                sc = clip.get("scale")
                if not isinstance(sc, dict):
                    sc = {"x": en_scale, "y": en_scale}
                    clip["scale"] = sc
                if (sc.get("x") != en_scale) or (sc.get("y") != en_scale):
                    sc["x"] = sc["y"] = en_scale
                    scaled += 1
        if font_spec:
            for mid in {s.get("material_id") for s in segs if s.get("material_id")}:
                mat = mats.get(mid)
                if isinstance(mat, dict) and apply_english_font(mat, font_spec):
                    fonts_changed += 1
        tracks_info.append({"track": str(track.get("id"))[:8], "segs": len(segs),
                            "en": en, "y_before": sorted(v for v in y_before if v is not None)})

    if changed or scaled or fonts_changed:
        try:
            shutil.copy2(path, os.path.join(os.path.dirname(path), BAK_NAME))
        except Exception:
            pass
        with open(path, "rb") as f:
            bom = f.read(3) == b"\xef\xbb\xbf"
        enc = "utf-8-sig" if bom else "utf-8"
        tmp = path + ".layout.tmp"
        with open(tmp, "w", encoding=enc) as f:
            json.dump(draft, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)

    return {"ok": True, "changed": changed, "already": already, "scaled": scaled,
            "fonts_changed": fonts_changed,
            "tracks": tracks_info, "draft": path, "draft_name": name, "error": None}


if __name__ == "__main__":      # 手动补跑：python ui_subtitle_layout.py <workdir>
    r = apply_stream_subtitle_layout(workdir=sys.argv[1] if len(sys.argv) > 1 else ".")
    print(json.dumps(r, ensure_ascii=False, indent=2))
