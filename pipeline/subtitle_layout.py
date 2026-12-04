"""双语字幕排版常量 —— 串流任务与 UI 任务共用同一套坐标。

来源：pipeline/pipeline.py add_text_segments()（严格复刻剪映原生双语字幕结构），
坐标对齐「被踹下悬崖，我化身海东青赶山宠妻_第01-80集串流」实测草稿：
  中文字幕 transform.y = -0.56
  英文字幕 transform.y = -0.7523595505617979

单独成模块是为了让 UI 侧（不 import pipeline.py 那套重依赖）也能复用同一份数值，
避免两处各写一份导致串流与 UI 导出错位。
"""

SUBTITLE_Y_CN = -0.56
SUBTITLE_Y_EN = -0.7523595505617979


def is_english_text(text: str, ratio: float = 0.5) -> bool:
    """ASCII 字母占非空白字符比例 > ratio 视为英文字幕（与 ui_recognize_translate 同判据）。"""
    visible = sum(1 for c in text if not c.isspace())
    letters = sum(1 for c in text if c.isascii() and c.isalpha())
    return bool(visible) and letters >= 2 and letters / visible > ratio
