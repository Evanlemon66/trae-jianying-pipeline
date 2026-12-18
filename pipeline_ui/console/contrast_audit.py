# -*- coding: utf-8 -*-
"""零依赖对比度审计：检查 style.css 里 token 组合是否满足 WCAG AA。

用法：
    python pipeline_ui/console/contrast_audit.py          # 只看违规项
    python pipeline_ui/console/contrast_audit.py -v       # 打印全部检查项

为什么不用 Lighthouse：本机没有 Node，为一个本地运维面板装整套 Node 工具链
不划算；这个脚本只读 style.css，能覆盖「颜色组合」这一项的 90% 价值，
而且改配色后可以随时重跑。
"""
from __future__ import annotations

import re
import sys

CSS = __file__.replace('contrast_audit.py', 'static/style.css')

# 前景 × 背景 的检查矩阵（语义组合，不做全笛卡尔积，避免噪声）
PAIRS = [
    ('正文', '--text', ('--panel', '--panel-2', '--panel-3', '--bg')),
    ('次级正文', '--text-2', ('--panel', '--panel-2', '--panel-3', '--bg')),
    ('说明文字', '--muted', ('--panel', '--panel-2', '--panel-3', '--bg')),
    ('三级文字', '--faint-text', ('--panel', '--panel-2', '--panel-3')),
    ('品牌色文字', '--brand', ('--panel', '--brand-soft')),
    ('成功色文字', '--ok', ('--panel', '--ok-soft')),
    ('警告色文字', '--warn', ('--panel', '--warn-soft')),
    ('危险色文字', '--danger', ('--panel', '--danger-soft')),
    ('信息色文字', '--info', ('--panel', '--info-soft')),
    ('色块前景', '--on-accent', ('--brand', '--ok', '--warn', '--danger', '--info')),
]

AA_TEXT = 4.5      # 正文
AA_LARGE = 3.0     # 大字/图形


def parse_tokens(css, selector):
    """取某个选择器块内的 --token: 值 对。"""
    i = css.find(selector)
    if i < 0:
        return {}
    depth, j = 0, css.find('{', i)
    start = j
    while j < len(css):
        if css[j] == '{':
            depth += 1
        elif css[j] == '}':
            depth -= 1
            if depth == 0:
                break
        j += 1
    block = css[start:j]
    return {k: v.strip() for k, v in re.findall(r'(--[\w-]+)\s*:\s*([^;]+);', block)}


def rgb(value):
    v = value.strip()
    m = re.fullmatch(r'#([0-9a-fA-F]{6})', v)
    if m:
        h = m.group(1)
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    m = re.fullmatch(r'#([0-9a-fA-F]{3})', v)
    if m:
        h = m.group(1)
        return tuple(int(c * 2, 16) for c in h)
    return None


def lum(c):
    def f(x):
        x = x / 255
        return x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4
    r, g, b = (f(x) for x in c)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def ratio(fg, bg):
    a, b = lum(fg), lum(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def audit(verbose=False):
    """执行审计，返回 (检查组数, 违规组数, 违规明细列表)。供 doctor 自检复用。"""
    css = open(CSS, encoding='utf-8').read()
    themes = {
        '浅色': parse_tokens(css, ':root {'),
        '深色': parse_tokens(css, 'html[data-theme="dark"] {'),
    }
    total = bad = 0
    rows = []
    for theme, tok in themes.items():
        for label, fg_key, bg_keys in PAIRS:
            fg_val = tok.get(fg_key)
            fg = rgb(fg_val) if fg_val else None
            if not fg:
                continue
            for bg_key in bg_keys:
                bg_val = tok.get(bg_key)
                bg = rgb(bg_val) if bg_val else None
                if not bg:
                    continue
                r = ratio(fg, bg)
                total += 1
                if r < AA_TEXT:
                    bad += 1
                    msg = ('%s %s on %s %.2f:1' % (theme, fg_key, bg_key, r))
                    rows.append(msg)
                    print('  FAIL %s' % msg)
                elif verbose:
                    print('  OK   %s %s on %s %.2f:1' % (theme, fg_key, bg_key, r))
    return total, bad, rows


def main():
    verbose = '-v' in sys.argv
    total, bad, rows = audit(verbose)
    print()
    print('检查 %d 组，违规 %d 组（正文门槛 %.1f:1，图形门槛 %.1f:1）'
          % (total, bad, AA_TEXT, AA_LARGE))
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main())
