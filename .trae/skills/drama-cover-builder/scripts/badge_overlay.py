# -*- coding: utf-8 -*-
"""左上角标叠加 + 尺寸归一化收口脚本。

用途：Stage 2b 收口阶段，把成品封面统一缩放到契约尺寸，并在左上角叠加统一频道角标。
本地 PIL 只做归一化与角标叠加，不渲染标题字形（榜书金字由 AI 双参考直出）。

依赖：Pillow（pip install pillow）。

CLI 示例：
    # 横版：归一化到 2848×1600 后叠角标
    python badge_overlay.py --input cover_01.png --output out/cover_01.png \
        --orientation horizontal

    # 竖版：1080×1920
    python badge_overlay.py --input cover_04.png --output out/cover_04.png \
        --orientation vertical

    # 覆盖文案 / 字体
    python badge_overlay.py --input in.png --output out.png --orientation horizontal \
        --zh "短劇社" --en "AmberTale" \
        --font-black "C:\\Windows\\Fonts\\NotoSansCJKtc-Black.otf" \
        --font-bold  "C:\\Windows\\Fonts\\NotoSansCJKtc-Bold.otf"
"""
import argparse
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# ---- 频道角标文案（统一全批）----
BADGE_ZH = "琥珀短劇社"
BADGE_EN = "AmberTale Drama"

# ---- 契约尺寸 ----
SIZE_HORIZONTAL = (2848, 1600)
SIZE_VERTICAL = (1080, 1920)

# ---- 角标位置与字号：(x, y), (zh_size, en_size) ----
BADGE_LAYOUT = {
    "horizontal": {"pos": (60, 50), "size": (46, 28)},
    "vertical": {"pos": (48, 44), "size": (38, 22)},
}

# ---- 字体候选（Black 中文主行 / Bold 英文副行），按顺序探测 ----
_FONT_CANDIDATES = {
    "black": [
        r"C:\Windows\Fonts\NotoSansCJKtc-Black.otf",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Windows\Fonts\NotoSansCJKtc-Black.otf"),
        "/usr/share/fonts/opentype/noto/NotoSansCJKtc-Black.otf",
    ],
    "bold": [
        r"C:\Windows\Fonts\NotoSansCJKtc-Bold.otf",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\Windows\Fonts\NotoSansCJKtc-Bold.otf"),
        "/usr/share/fonts/opentype/noto/NotoSansCJKtc-Bold.otf",
    ],
}


def _resolve_font(role, explicit=None):
    if explicit:
        if os.path.exists(explicit):
            return explicit
        raise FileNotFoundError(f"字体不存在: {explicit}")
    for cand in _FONT_CANDIDATES[role]:
        if os.path.exists(cand):
            return cand
    raise FileNotFoundError(
        f"未找到 {role} 字体，请用 --font-{role} 指定 Noto Sans CJK TC Black/Bold 路径。"
    )


def draw_badge(img: Image.Image, zh: str, en: str, pos, size,
               font_black_path: str, font_bold_path: str) -> Image.Image:
    """在图片左上角叠加深色半透明胶囊 + 黄描边角标，返回 RGBA 图像。"""
    img = img.convert("RGBA")
    d = ImageDraw.Draw(img)
    f_zh = ImageFont.truetype(font_black_path, size[0])
    f_en = ImageFont.truetype(font_bold_path, size[1])

    pad_x, pad_y = 24, 16
    zh_w = d.textlength(zh, font=f_zh)
    en_w = d.textlength(en, font=f_en)
    zh_h = f_zh.getbbox(zh)[3]
    en_h = f_en.getbbox(en)[3]
    w = max(zh_w, en_w) + pad_x * 2
    h = zh_h + en_h + pad_y * 2 + 4

    x, y = pos
    d.rounded_rectangle(
        [x, y, x + w, y + h], radius=18,
        fill=(18, 18, 18, 150), outline=(255, 230, 0, 220), width=2,
    )
    d.text((x + pad_x, y + pad_y), zh, font=f_zh, fill=(255, 230, 0))
    d.text((x + pad_x, y + pad_y + zh_h + 4), en, font=f_en, fill=(255, 255, 255))
    return img


def normalize(img: Image.Image, target_size) -> Image.Image:
    """LANCZOS 归一化到目标契约尺寸。"""
    if img.size != tuple(target_size):
        img = img.resize(tuple(target_size), Image.LANCZOS)
    return img


def main() -> int:
    ap = argparse.ArgumentParser(description="封面归一化 + 左上角标叠加")
    ap.add_argument("--input", required=True, help="输入成品图")
    ap.add_argument("--output", required=True, help="输出 PNG")
    ap.add_argument("--orientation", choices=["horizontal", "vertical"],
                    default="horizontal")
    ap.add_argument("--width", type=int, default=None, help="覆盖归一化宽")
    ap.add_argument("--height", type=int, default=None, help="覆盖归一化高")
    ap.add_argument("--zh", default=BADGE_ZH, help="角标中文主行")
    ap.add_argument("--en", default=BADGE_EN, help="角标英文副行")
    ap.add_argument("--font-black", default=None, help="Black 字体路径")
    ap.add_argument("--font-bold", default=None, help="Bold 字体路径")
    ap.add_argument("--no-normalize", action="store_true", help="跳过尺寸归一化")
    args = ap.parse_args()

    target = (args.width, args.height) if args.width and args.height else (
        SIZE_HORIZONTAL if args.orientation == "horizontal" else SIZE_VERTICAL
    )

    img = Image.open(args.input).convert("RGBA")
    if not args.no_normalize:
        img = normalize(img, target)

    layout = BADGE_LAYOUT[args.orientation]
    f_black = _resolve_font("black", args.font_black)
    f_bold = _resolve_font("bold", args.font_bold)
    img = draw_badge(img, args.zh, args.en, layout["pos"], layout["size"],
                     f_black, f_bold)

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out, "PNG")
    print(f"[ok] {args.output}  size={img.size}  zh={args.zh}  en={args.en}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
