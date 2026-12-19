"""双语字幕排版常量 —— 串流任务与 UI 任务共用同一套坐标。

来源：pipeline/pipeline.py add_text_segments()（严格复刻剪映原生双语字幕结构），
坐标对齐「被踹下悬崖，我化身海东青赶山宠妻_第01-80集串流」实测草稿（1080x1920 竖屏）：
  中文字幕 transform.y = -0.56
  英文字幕 transform.y = -0.7523595505617979
横屏校准自「仙门杂役：我被大女主系统选中了_第01-02集串流」实测草稿（1920x1080 横屏）：
  英文字幕 transform.y = -0.4515
  （同草稿中文字幕 y = -0.73；本模块暂只按用户要求切换英文轨，中文轨如需对齐可补 SUBTITLE_Y_CN_LANDSCAPE）

按画布方向选值：canvas_orientation == 'landscape' 用横屏校准值，其余（含竖屏 / 读不到尺寸）用竖屏值。

单独成模块是为了让 UI 侧（不 import pipeline.py 那套重依赖）也能复用同一份数值，
避免两处各写一份导致串流与 UI 导出错位。
"""

from __future__ import annotations

import glob
import json
import os
import uuid

SUBTITLE_Y_CN = -0.56
SUBTITLE_Y_EN = -0.7523595505617979

# 横屏英文字幕 y：2026-12-19 按用户手动调整后的基准草稿「异世炼妖录_第01-30集串流」
# （1882x1080）实测：英文轨 y = -0.9294（单行）/ -0.8779（双行，剪映按行数上移）。
# 用户要求英文默认贴底 → 单行基准取 -0.9294；旧值 -0.4515（居中式）作废。
SUBTITLE_Y_EN_LANDSCAPE = -0.9294
# 同一草稿里双行英文的 y（仅作参考/后续按行数切换时使用）
SUBTITLE_Y_EN_LANDSCAPE_MULTILINE = -0.8779
# 横屏中文字幕 y，来源：破庙/丹途/五行杂灵根/五灵根废体/御兽（均为剪映原生识别+翻译）
SUBTITLE_Y_CN_LANDSCAPE = -0.73

# 字号以「UI 剪辑模式（剪映原生识别+翻译）」为唯一基准（2026-12-18 实测）：
#   横屏原生 = 5.0（破庙/丹途/五行/五灵根/御兽/凡人修仙 全部 5.0）
#   竖屏原生 = 8.0（半生账 1080x1920、ui_pipeline_ac 1080x1920 均 8.0）
# 换算（route_c_verify: 字高 = size × 5.7，1080 高画面）：8.0≈46px / 5.0≈29px，
# 即竖屏原生确实更大（1.6 倍），不是等比例缩放，故必须按方向区分。
SUBTITLE_FONT_SIZE_LANDSCAPE = 5.0
SUBTITLE_FONT_SIZE_PORTRAIT = 8.0

# 横屏英文字幕视觉缩放：剪映字号下限就是 5（写 4.5 能存盘但不生效），
# 用户 2026-12-19 在「异世炼妖录_第01-30集串流」上确认「5.0 + scale 0.9」的观感合适，
# 定为横屏英文字幕默认值（等效视觉字号 4.5）。中文轨不动，竖屏也不动。
SUBTITLE_SCALE_EN_LANDSCAPE = 0.9


def subtitle_y_en(orientation: str | None = None) -> float:
    """按画布方向返回英文字幕 y；非 'landscape'（含 None）一律用竖屏值。"""
    return SUBTITLE_Y_EN_LANDSCAPE if orientation == "landscape" else SUBTITLE_Y_EN


def subtitle_y_cn(orientation: str | None = None) -> float:
    """按画布方向返回中文字幕 y；非 'landscape'（含 None）一律用竖屏值。"""
    return SUBTITLE_Y_CN_LANDSCAPE if orientation == "landscape" else SUBTITLE_Y_CN


def subtitle_font_size(orientation: str | None = None) -> float:
    """按画布方向返回字幕字号（基准＝剪映原生识别+翻译的默认值）。"""
    return (SUBTITLE_FONT_SIZE_LANDSCAPE if orientation == "landscape"
            else SUBTITLE_FONT_SIZE_PORTRAIT)


def subtitle_scale_en(orientation: str | None = None) -> float:
    """按画布方向返回英文字幕 clip.scale；只有横屏缩到 0.9（视觉等效字号 4.5）。"""
    return SUBTITLE_SCALE_EN_LANDSCAPE if orientation == "landscape" else 1.0


# 英文字幕字体：用户定稿选剪映字体库的 Montserrat-Black（横屏参考稿「异世炼妖录」）。
# 竖屏沿用同一字体，字号 8.0 / y -0.7524 / scale 1.0 等其余参数不变。
SUBTITLE_FONT_EN_TITLE = "Montserrat-Black"
SUBTITLE_FONT_EN_EFFECT_ID = "7314592902414340609"
_SUBTITLE_FONT_EN_CACHE = (
    r"%LOCALAPPDATA%\JianyingPro\User Data\Cache\effect\37039624"
    r"\93753515f71befcab33fb82a861ae668\Montserrat-Black.ttf"
)


def english_font() -> dict | None:
    """定位剪映字体库里的 Montserrat-Black。

    返回 {'title','effect_id','path'}；字体没下载 / 缓存被清时返回 None，
    调用方保持原字体（系统字体）不阻断流程。
    """
    p = os.path.expandvars(_SUBTITLE_FONT_EN_CACHE)
    if not os.path.isfile(p):
        # 剪映重新下载字体可能换 hash 目录，兜底全盘搜一层（找不到才放弃）
        hits = glob.glob(os.path.expandvars(
            r"%LOCALAPPDATA%\JianyingPro\User Data\Cache\effect\*\*\Montserrat-Black.ttf"))
        if not hits:
            return None
        p = hits[0]
    return {"title": SUBTITLE_FONT_EN_TITLE,
            "effect_id": SUBTITLE_FONT_EN_EFFECT_ID,
            "path": p.replace("\\", "/")}


def apply_english_font(mat: dict, spec: dict | None = None) -> bool:
    """把一条英文字幕材质（materials.texts[i]）改成 Montserrat-Black。

    剪映的字体要两处同时改才生效：材质上的 font_title/font_path/font_resource_id，
    以及 content.styles[].font（实际渲染读的是后者）。返回是否真的写入。
    """
    if spec is None:
        spec = english_font()
    if not spec:
        return False
    content = mat.get("content")
    # 幂等：材质字段和 content 里的 styles 字体都已是目标值 → 不再改（避免每次运行都写盘）
    if (mat.get("font_title") == spec["title"] and mat.get("font_path") == spec["path"]
            and isinstance(content, str) and spec["path"] in content):
        return False
    mat["font_title"] = spec["title"]
    mat["font_path"] = spec["path"]
    mat["font_resource_id"] = spec["effect_id"]
    mat["fonts"] = [{
        "category_id": "user", "category_name": "最近使用",
        "effect_id": spec["effect_id"], "file_uri": "",
        "id": str(uuid.uuid4()).upper(), "path": "",
        "request_id": "", "resource_id": spec["effect_id"],
        "source_platform": 0, "team_id": "", "title": spec["title"],
    }]
    dumped = isinstance(content, str)
    if dumped:
        try:
            content = json.loads(content)
        except ValueError:
            return False
    if not isinstance(content, dict):
        return False
    for st in content.get("styles") or []:
        if isinstance(st, dict):
            st["font"] = {"id": spec["effect_id"], "path": spec["path"]}
    if dumped:
        mat["content"] = json.dumps(content, ensure_ascii=False)
    return True


def is_english_text(text: str, ratio: float = 0.5) -> bool:
    """ASCII 字母占非空白字符比例 > ratio 视为英文字幕（与 ui_recognize_translate 同判据）。"""
    visible = sum(1 for c in text if not c.isspace())
    letters = sum(1 for c in text if c.isascii() and c.isalpha())
    return bool(visible) and letters >= 2 and letters / visible > ratio
