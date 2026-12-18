"""转封装进度日志：编码期每 10s 一行，且百分比按 ffmpeg out_time_us 折算。

用假 Popen 锁住「日志节奏 + 百分比换算」，不跑真实 ffmpeg（避免整季转码时
界面长时间无输出被误判卡死这个回归再次出现）。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (os.path.join(_ROOT, "scripts"), _ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import utils.media_normalizer as mn  # noqa: E402


class _FakeProc:
    def __init__(self, cmd, lines):
        self._lines = lines
        self.stderr = []
        # 模拟 ffmpeg 写出临时文件
        self._out = cmd[-1]
        with open(self._out, "wb") as f:
            f.write(b"fake")

    @property
    def stdout(self):
        return iter(self._lines)

    def wait(self):
        return 0


def test_normalize_prints_progress_every_10s(monkeypatch, tmp_path, capsys):
    src = tmp_path / "第1集.mp4"
    src.write_bytes(b"src")

    lines = [
        "out_time_us=5000000\n",    # 5s / 共 30s
        "out_time_us=12000000\n",   # 12s → 40%
        "out_time_us=20000000\n",   # 20s → 66%
        "progress=end\n",
    ]
    fake_times = iter([0.0, 12.0, 25.0])

    captured = {}

    def _fake_popen(cmd, **kw):
        captured["cmd"] = cmd
        return _FakeProc(cmd, lines)

    monkeypatch.setattr(mn, "_probe_video",
                        lambda p: {"codec_name": "hevc", "width": 1280, "height": 1000,
                                   "pix_fmt": "yuv420p"})
    monkeypatch.setattr(mn, "_probe_duration_s", lambda p: 30.0)
    monkeypatch.setattr(mn, "_is_cache_fresh", lambda s, d: False)
    monkeypatch.setattr(mn.time, "time", lambda: next(fake_times, 99.0))
    monkeypatch.setattr(mn.subprocess, "Popen", _fake_popen)

    out = mn.normalize_video_for_jianying(str(src))

    assert out == str(tmp_path / "__jycache__" / "第1集.__jy_norm__.mp4")
    assert os.path.exists(out)
    text = capsys.readouterr().out
    assert "▶ 转封装开始 第1集: 1920x1080@30 crf23" in text
    assert "⏳ 转封装 第1集 40%（已 12s / 共 30s" in text
    assert "⏳ 转封装 第1集 66%（已 20s / 共 30s" in text
    cmd = captured["cmd"]
    assert ["-crf", "23"] == cmd[cmd.index("-crf"):cmd.index("-crf") + 2]
    assert "-progress" in cmd


def test_normalize_reports_ffmpeg_failure(monkeypatch, tmp_path, capsys):
    src = tmp_path / "第2集.mp4"
    src.write_bytes(b"src")

    class _FailProc(_FakeProc):
        def wait(self):
            return 1

    monkeypatch.setattr(mn, "_probe_video",
                        lambda p: {"codec_name": "hevc", "width": 1280, "height": 1000,
                                   "pix_fmt": "yuv420p"})
    monkeypatch.setattr(mn, "_probe_duration_s", lambda p: 30.0)
    monkeypatch.setattr(mn, "_is_cache_fresh", lambda s, d: False)
    monkeypatch.setattr(mn.subprocess, "Popen",
                        lambda cmd, **kw: _FailProc(cmd, []))

    assert mn.normalize_video_for_jianying(str(src)) is None
    assert "Video normalization failed" in capsys.readouterr().out
