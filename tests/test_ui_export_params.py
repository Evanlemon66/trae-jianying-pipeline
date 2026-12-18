"""阶段 2：UI 单作业导出目录 / 超时 / 重试透传（不真实导出）。"""
import io
import os
import sys
from types import SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_ROOT, "pipeline"), os.path.join(_ROOT, "pipeline_ui"), _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import export_config as ec  # noqa: E402
import rebase_presets as rp  # noqa: E402
import ui_pipeline as up  # noqa: E402


def test_step_kwargs_carries_job_export_config():
    kw = up.step_kwargs("export", "work", "none", "草稿", "videos",
                        export_dir=r"D:\out", export_timeout_min=17, export_retries=4)
    assert kw["export_dir"] == r"D:\out"
    assert kw["export_timeout_min"] == 17
    assert kw["export_retries"] == 4


def test_export_progress_text_reads_child_heartbeat():
    """父进程日志口径跟子进程心跳一致：不再统计文件体积（剪映 5.9 编码完才落盘）。"""
    text = up._export_progress_text(
        {"exported_mb": 2741.4, "total_mb": 7268.5, "percent_value": 37,
         "eta_s": 576, "attempt": 2, "attempts_max": 3}, 424)
    assert "424s" in text
    assert "2741/7268MB" in text
    assert "37%" in text
    assert "约剩 10 分钟" in text
    assert "第 2/3 次尝试" in text


def test_export_progress_text_handles_missing_heartbeat():
    """心跳还没写出来时明确说明，而不是显示「临时 0MB / 成品 0MB」。"""
    text = up._export_progress_text({}, 61)
    assert "心跳未就绪" in text
    assert "0MB" not in text



def test_base_export_uses_job_dir_timeout_and_retries(monkeypatch, tmp_path):
    captured = {}
    export_root = str(tmp_path / "custom")

    class FakeProc:
        returncode = 0

        def wait(self, timeout=None):
            captured["wait_timeout"] = timeout
            return 0

        def poll(self):
            return self.returncode

    monkeypatch.setattr(up.export_lock, "acquire", lambda **kwargs: True)
    monkeypatch.setattr(up.export_lock, "release", lambda: None)

    def popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return FakeProc()

    import subprocess
    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(up, "open", lambda *args, **kwargs: io.StringIO(), raising=False)
    monkeypatch.setattr(up, "_step_timeout", lambda *args: (_ for _ in ()).throw(
        AssertionError("显式 export_timeout_min 时不应读取动态超时")))

    result = up.step_export(str(tmp_path / "work"), draft_name="草稿A",
                            export_dir=export_root, export_timeout_min=0.01,
                            export_retries=3)

    assert result["ok"] is True
    cmd = captured["cmd"]
    assert cmd[3] == ec.export_mp4_path("草稿A", export_root)
    assert cmd[cmd.index("--retries") + 1] == "3"
    assert cmd[cmd.index("--fallback-dir") + 1] == export_root
    # 导出等待已改为停滞检测（轮询产物体积/百分比），不再有固定 wait 超时


def test_extra_profiles_forward_job_export_config(monkeypatch, tmp_path):
    calls = []
    export_root = str(tmp_path / "out")
    import subprocess
    monkeypatch.setattr(subprocess, "run",
                        lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=0))

    ok = up._export_extra_profiles("首组", ["b", "c"], export_dir=export_root,
                                   export_timeout_min=23, export_retries=5)

    assert ok is True
    assert len(calls) == 2
    for cmd in calls:
        assert cmd[cmd.index("--export-dir") + 1] == export_root
        assert cmd[cmd.index("--export-timeout") + 1] == "23"
        assert cmd[cmd.index("--retries") + 1] == "5"


def _popen_success(captured):
    class Proc:
        returncode = 0

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            captured["timeout"] = timeout
            return 0

    def popen(cmd):
        captured["cmd"] = cmd
        return Proc()

    return popen


def test_rebase_export_uses_custom_output_timeout_and_retries(monkeypatch, tmp_path):
    captured = {}
    export_root = str(tmp_path / "rebase-out")
    monkeypatch.setattr(rp.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(rp, "_draft_duration_s", lambda draft: None)
    monkeypatch.setattr(rp.subprocess, "Popen", _popen_success(captured))
    assert rp._export("草稿B", export_dir=export_root,
                      export_timeout_min=9, retries=2) is True
    cmd = captured["cmd"]
    assert cmd[3] == ec.export_mp4_path("草稿B", export_root)
    assert cmd[cmd.index("--fallback-dir") + 1] == export_root
    assert cmd[cmd.index("--retries") + 1] == "2"
    # 导出已改为停滞检测（轮询产物指标），不再有固定 wait 超时


def test_rebase_export_defaults_keep_existing_behavior(monkeypatch):
    captured = {}
    monkeypatch.setattr(rp.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(rp, "_draft_duration_s", lambda draft: None)
    monkeypatch.setattr(ec, "get_export_dir", lambda: r"D:\default-export")
    monkeypatch.setattr(rp.subprocess, "Popen", _popen_success(captured))
    assert rp._export("草稿C") is True
    assert "--retries" not in captured["cmd"]


def test_rebase_timeout_returns_uncertain_only_when_cleanup_unconfirmed(monkeypatch):
    class Proc:
        """永不退出的导出进程：靠停滞检测判负。"""

        def poll(self):
            return None

    monkeypatch.setattr(rp.os.path, "isfile", lambda path: True)
    monkeypatch.setattr(rp, "_draft_duration_s", lambda draft: None)
    monkeypatch.setattr(rp, "_EXPORT_STALL_MIN_S", 0)   # 首个轮询即判零进展
    monkeypatch.setattr(rp.subprocess, "Popen", lambda cmd: Proc())
    monkeypatch.setattr(rp, "_cleanup_export_timeout", lambda proc: False)
    assert rp._export("草稿D") is None
    monkeypatch.setattr(rp, "_cleanup_export_timeout", lambda proc: True)
    assert rp._export("草稿D") is False


def test_timeout_cleanup_rejects_false_jianying_kill(monkeypatch):
    class FakeJyInstance:
        def kill(self):
            return False

    class Proc:
        def poll(self):
            return 0  # 包装进程已停止，只有剪映停止未确认

        def communicate(self, timeout=None):
            return "", ""

    monkeypatch.setitem(sys.modules, "jy_instance",
                        SimpleNamespace(JyInstance=FakeJyInstance))
    assert rp._cleanup_export_timeout(Proc()) is False


def test_rebase_main_exits_3_when_timeout_cleanup_is_uncertain(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["rebase_presets.py", "源草稿", "--export"])
    monkeypatch.setattr(rp, "_infer_job_dir", lambda source: None)
    monkeypatch.setattr(rp, "clone_draft_with_presets", lambda **kwargs: {
        "target": "目标草稿", "source": "源草稿", "profile": "b", "presets": "预设",
        "cover": "", "cover_source": "source_draft",
        "stripped": {"tracks": 0, "materials": 0}, "duration_us": 0,
    })
    monkeypatch.setattr(rp, "_export", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit) as exc:
        rp.main()
    assert exc.value.code == 3


def test_extra_profiles_stop_after_uncertain_timeout_cleanup(monkeypatch):
    calls = []
    import subprocess
    monkeypatch.setattr(subprocess, "run",
                        lambda cmd, **kwargs: calls.append(cmd) or SimpleNamespace(returncode=3))
    ok = up._export_extra_profiles("首组", ["b", "c"], export_timeout_min=1)
    assert ok is False
    assert len(calls) == 1


def test_ui_tuning_presets_wins_and_whitelist_blocks(monkeypatch, tmp_path):
    """ui_tuning：白名单键 presets 最高优先；坐标类键写进 presets 一律被拦。"""
    p = tmp_path / "presets.json"
    p.write_text('{"ui_tuning": {"confirm_poll_timeout": 99, '
                 '"export_stall_min": 12, "eye_x": 200}}', encoding="utf-8")
    monkeypatch.setattr(ec, "CONFIG_PATH", str(p))
    import ui_calibration as uc

    # 白名单内 → presets 生效（用户显式意图优先）
    assert uc.get_tuning("confirm_poll_timeout", 20) == 99
    assert uc.get_tuning("export_stall_min", 35) == 12
    # 坐标/像素类不在白名单 → 忽略并回落默认（防跨机器误点）
    assert uc.get_tuning("eye_x", 110) == 110
    # 模块级常量同源读取
    assert up._tuning("export_stall_min", 35) == 12
