# -*- coding: utf-8 -*-
"""回归用例：dprint 在 GBK stdout 下不得抛 UnicodeEncodeError。

背景（2026-12-19）：Console 服务被重定向到文件/管道后 stdout 编码是 GBK，
UI 准入页加载即 500，前端提示
`加载失败：'gbk' codec can't encode character '\u2705' in position 6`。
根因是 ui_core.dprint 裸 print，遇到日志里的 ✅ / ⚠️ 直接抛异常，
把 ui_admission.collect() 整条链路打断。

覆盖：
  ① GBK 严格编码的 stdout 下，含 emoji 的 dprint 不抛异常，中文仍完整；
  ② stdout 为 None（pythonw 无控制台）时 dprint 静默跳过。
"""
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "pipeline_ui"))

import ui_core  # noqa: E402


def test_dprint_gbk_stdout_no_crash():
    buf = io.BytesIO()
    wrapper = io.TextIOWrapper(buf, encoding="gbk", errors="strict", newline="")
    old = sys.stdout
    sys.stdout = wrapper
    try:
        ui_core.dprint("  ✅ 命中多文件 calibration: env_2560x1440.json")
        ui_core.dprint("  ⚠️ 警告：剪映未启动")
        ui_core.dprint("纯中文正常输出")
        wrapper.flush()
    finally:
        sys.stdout = old

    text = buf.getvalue().decode("gbk", errors="replace")
    assert "命中多文件 calibration" in text, text
    assert "剪映未启动" in text, text
    assert "纯中文正常输出" in text, text


def test_dprint_stdout_none_is_noop():
    old = sys.stdout
    sys.stdout = None
    try:
        ui_core.dprint("  ✅ 无控制台时不输出")
    finally:
        sys.stdout = old


def test_console_app_locks_streams_to_utf8():
    """服务入口 import 后，即使外部强制 GBK，stdout/stderr 也必须已是 UTF-8。

    这是「谁启动都不崩」的兜底：手动 python app.py、启动器、python -m 都覆盖。
    """
    import subprocess

    console_dir = os.path.join(ROOT, "pipeline_ui", "console")
    code = (
        "import sys; sys.path.insert(0, %r); import app; "
        "print(sys.stdout.encoding, sys.stderr.encoding); "
        "print('验证 emoji: ✅ ⚠️')" % console_dir
    )
    env = dict(os.environ, PYTHONIOENCODING="gbk")
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT, env=env, capture_output=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")[-800:]
    out = proc.stdout.decode("utf-8", errors="replace")
    assert "utf-8 utf-8" in out, out
    assert "验证 emoji: ✅ ⚠️" in out, out

