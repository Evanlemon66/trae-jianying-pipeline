# -*- coding: utf-8 -*-
"""step_finalize 英文字幕位置对齐的时序回归测试。

回归背景（真实事故）：apply_stream_subtitle_layout 改的是磁盘 draft_content.json，
而剪映对「打开中」的草稿有 autosave 异步写回，会用内存里的旧值(-0.64)覆盖 apply 写入
的串流标准(-0.752)。本批 爱的保质期/错嫁惊梦碎 曾因此终检后仍停在 -0.64。

根治：apply 必须在「回首页关闭草稿 switch_to_home + 等写回静默 _wait_target_quiesce」
之后调用，此后 step_export 的 open_draft 重新从磁盘打开才读到对齐后的值。
本测试真实 import 后 patch 各依赖函数，断言调用顺序，防止时序被改回去。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "pipeline_ui"))

CALLS = []


def _rec(tag, ret=None):
    def _f(*a, **k):
        CALLS.append(tag)
        return {"ok": True} if ret is None else ret
    return _f


def _apply(workdir=None, draft_path=None):
    CALLS.append("apply")
    return {"ok": True, "changed": 3, "already": 0, "tracks": [{"track": "x"}]}


def _draft_path(workdir, draft_path):
    CALLS.append("_draft_path")
    return (r"C:\x\draft_content.json", "剧X")


import ui_pipeline  # noqa: E402
import ui_extract_audio, ui_verify, ui_nav, ui_core, init_draft, ui_subtitle_layout  # noqa: E402


def _patch_all(page):
    CALLS.clear()
    ui_extract_audio.run_extract_audio = _rec("extract_audio")
    ui_verify.run_verify = _rec("run_verify")
    ui_nav.switch_to_home = _rec("switch_to_home")
    ui_core.connect_jianying = _rec("connect_jianying", (object(), page))
    init_draft._wait_target_quiesce = _rec("wait_quiesce")
    ui_subtitle_layout.apply_stream_subtitle_layout = _apply
    ui_subtitle_layout._draft_path = _draft_path
    ui_pipeline.dprint = lambda *a, **k: None


_failed = []


def check(name, cond):
    print(("✅" if cond else "❌"), name)
    if not cond:
        _failed.append(name)


check("JSON content 中的短英文 OK 可识别",
      ui_subtitle_layout._text_of({"content": '{"text":"OK"}'}) == "OK")
check("非 JSON 普通字幕文本保持原样",
      ui_subtitle_layout._text_of({"content": "Hello"}) == "Hello")

# 场景1：草稿在编辑页打开（page='edit'）——必须先回首页关草稿再对齐
_patch_all("edit")
res = ui_pipeline.step_finalize(workdir=".")
print("调用顺序:", CALLS)
print("返回:", res)
check("extract_audio 最先", CALLS[0] == "extract_audio")
check("run_verify 在 apply 之前", CALLS.index("run_verify") < CALLS.index("apply"))
check("switch_to_home 在 apply 之前", CALLS.index("switch_to_home") < CALLS.index("apply"))
check("wait_quiesce 在 apply 之前", CALLS.index("wait_quiesce") < CALLS.index("apply"))
check("switch_to_home 在 run_verify 之后（先校验再关草稿）",
      CALLS.index("switch_to_home") > CALLS.index("run_verify"))
check("wait_quiesce 在 switch_to_home 之后（关草稿后等写回静默）",
      CALLS.index("wait_quiesce") > CALLS.index("switch_to_home"))
check("返回 ok=True", res.get("ok") is True)

# 场景2：草稿未在编辑页（page='home'）——不回首页，但仍等静默+对齐
_patch_all("home")
res2 = ui_pipeline.step_finalize(workdir=".")
print("\n[草稿未打开] 调用顺序:", CALLS)
check("未打开时不调 switch_to_home", "switch_to_home" not in CALLS)
check("未打开时仍等静默+对齐", "wait_quiesce" in CALLS and "apply" in CALLS)
check("未打开时 apply 仍在 wait_quiesce 后", CALLS.index("apply") > CALLS.index("wait_quiesce"))

# 场景3：开关关闭 subtitle_align=False —— 跳过回首页+等静默+对齐，保留 UI 原生位置
_patch_all("edit")
res3 = ui_pipeline.step_finalize(workdir=".", subtitle_align=False)
print("\n[开关关闭] 调用顺序:", CALLS)
check("关闭时不调 switch_to_home", "switch_to_home" not in CALLS)
check("关闭时不调 wait_quiesce", "wait_quiesce" not in CALLS)
check("关闭时不调 apply", "apply" not in CALLS)
check("关闭时仍跑 extract_audio + run_verify", "extract_audio" in CALLS and "run_verify" in CALLS)
check("关闭时返回 ok=True", res3.get("ok") is True)

print("\n" + ("全部通过" if not _failed else f"失败 {len(_failed)}: {_failed}"))
sys.exit(1 if _failed else 0)
