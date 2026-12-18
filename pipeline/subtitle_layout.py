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

SUBTITLE_Y_CN = -0.56
SUBTITLE_Y_EN = -0.7523595505617979

# 横屏（1920x1080）校准值，来源：仙门杂役：我被大女主系统选中了_第01-02集串流
SUBTITLE_Y_EN_LANDSCAPE = -0.4515
# 横屏中文字幕 y，来源：破庙/丹途/五行杂灵根/五灵根废体/御兽（均为剪映原生识别+翻译）
SUBTITLE_Y_CN_LANDSCAPE = -0.73

# 字号以「UI 剪辑模式（剪映原生识别+翻译）」为唯一基准（2026-12-18 实测）：
#   横屏原生 = 5.0（破庙/丹途/五行/五灵根/御兽/凡人修仙 全部 5.0）
#   竖屏原生 = 8.0（半生账 1080x1920、ui_pipeline_ac 1080x1920 均 8.0）
# 换算（route_c_verify: 字高 = size × 5.7，1080 高画面）：8.0≈46px / 5.0≈29px，
# 即竖屏原生确实更大（1.6 倍），不是等比例缩放，故必须按方向区分。
SUBTITLE_FONT_SIZE_LANDSCAPE = 5.0
SUBTITLE_FONT_SIZE_PORTRAIT = 8.0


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


def is_english_text(text: str, ratio: float = 0.5) -> bool:
    """ASCII 字母占非空白字符比例 > ratio 视为英文字幕（与 ui_recognize_translate 同判据）。"""
    visible = sum(1 for c in text if not c.isspace())
    letters = sum(1 for c in text if c.isascii() and c.isalpha())
    return bool(visible) and letters >= 2 and letters / visible > ratio
