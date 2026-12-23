"""FfmpegClipEncoder 单元测试：命令构造、写帧、幂等关闭与异常隔离（不启动真实 ffmpeg）。"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from camwatch.recording import encoder as enc_mod
from camwatch.recording.encoder import FfmpegClipEncoder


class _FakeStdin:
    def __init__(self, *, fail_close: bool = False) -> None:
        self.writes: list[bytes] = []
        self.closed = False
        self._fail_close = fail_close

    def write(self, data: bytes) -> int:
        self.writes.append(data)
        return len(data)

    def close(self) -> None:
        self.closed = True
        if self._fail_close:
            raise BrokenPipeError("already closed")


class _FakeStderr:
    def __init__(self, data: bytes = b"", *, fail_read: bool = False) -> None:
        self.data = data
        self._fail_read = fail_read

    def read(self) -> bytes:
        if self._fail_read:
            raise OSError("read error")
        return self.data


class _FakeProc:
    def __init__(
        self,
        *,
        stdin: _FakeStdin | None = None,
        stderr: _FakeStderr | None = None,
        wait_error: bool = False,
        kill_error: bool = False,
    ) -> None:
        self.stdin = stdin if stdin is not None else _FakeStdin()
        self.stderr = stderr if stderr is not None else _FakeStderr()
        self.wait_error = wait_error
        self.kill_error = kill_error
        self.killed = False
        self.wait_calls: list[float] = []

    def wait(self, timeout: float = 0) -> int:
        self.wait_calls.append(timeout)
        if self.wait_error:
            raise TimeoutError("ffmpeg did not exit")
        return 0

    def kill(self) -> None:
        self.killed = True
        if self.kill_error:
            raise OSError("kill failed")


def _install_popen(monkeypatch: pytest.MonkeyPatch, proc: _FakeProc) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def _popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return proc

    monkeypatch.setattr(enc_mod.subprocess, "Popen", _popen)
    return captured


def test_encoder_builds_command_and_writes_frames(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc = _FakeProc()
    cap = _install_popen(monkeypatch, proc)
    out = tmp_path / "nested" / "clip.mp4"
    enc = FfmpegClipEncoder(out, 640, 480, 0, ffmpeg_bin="/opt/ffmpeg", crf=23, preset="veryfast")

    assert out.parent.is_dir(), "输出目录应自动创建"
    cmd = cap["cmd"]
    assert cmd[0] == "/opt/ffmpeg" and cmd[1] == "-y"
    assert "rawvideo" in cmd and "bgr24" in cmd and "libx264" in cmd
    assert "640x480" in cmd
    # fps<=0 被钳到 1
    assert cmd[cmd.index("-r") + 1] == "1"
    assert "23" in cmd and "veryfast" in cmd and cmd[-1] == str(out)
    assert cap["kwargs"]["stdin"] == enc_mod.subprocess.PIPE
    assert cap["kwargs"]["stderr"] == enc_mod.subprocess.PIPE

    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    enc.write(frame)
    assert proc.stdin.writes == [frame.tobytes()]

    # 非 numpy、有 tobytes 的对象直接写；无 tobytes 走 bytes()
    class _Raw:
        def __array__(self, *a: Any, **k: Any) -> Any:
            raise TypeError("not array-compatible")

        def tobytes(self) -> bytes:
            return b"RAWFRAME"

    class _BytesLike:
        def __array__(self, *a: Any, **k: Any) -> Any:
            raise TypeError("not array-compatible")

        def __bytes__(self) -> bytes:
            return b"BYTES"

    enc.write(_Raw())
    enc.write(_BytesLike())
    assert proc.stdin.writes[1:] == [b"RAWFRAME", b"BYTES"]


def test_encoder_close_idempotent_and_error_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stdin = _FakeStdin(fail_close=True)
    stderr = _FakeStderr(b"x264 warning: noisy")
    proc = _FakeProc(stdin=stdin, stderr=stderr)
    _install_popen(monkeypatch, proc)
    enc = FfmpegClipEncoder(tmp_path / "a.mp4", 32, 32, 10)

    with caplog.at_level(logging.WARNING, logger="camwatch.recording"):
        enc.close()
    # stdin.close 异常被吞掉；仍等待进程；stderr 有内容 → 记告警
    assert stdin.closed and proc.wait_calls == [15]
    assert "ffmpeg 录像编码告警" in caplog.text and "a.mp4" in caplog.text
    # 写帧在关闭后静默丢弃
    enc.write(b"x")
    assert proc.stdin.writes == []
    # 二次 close 直接返回
    calls_before = list(proc.wait_calls)
    enc.close()
    assert proc.wait_calls == calls_before


def test_encoder_close_kills_on_timeout_and_swallows_io_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    proc = _FakeProc(
        stderr=_FakeStderr(fail_read=True),
        wait_error=True,
    )
    _install_popen(monkeypatch, proc)
    enc = FfmpegClipEncoder(tmp_path / "b.mp4", 32, 32, 10)
    with caplog.at_level(logging.WARNING, logger="camwatch.recording"):
        enc.close()
    assert proc.killed is True
    assert "ffmpeg 录像编码告警" not in caplog.text

    # 进程句柄缺 stdin/stderr，wait/kill 都抛错也被吞掉
    proc2 = _FakeProc(wait_error=True, kill_error=True)
    proc2.stdin = None  # type: ignore[assignment]
    proc2.stderr = None  # type: ignore[assignment]
    _install_popen(monkeypatch, proc2)
    enc2 = FfmpegClipEncoder(tmp_path / "c.mp4", 32, 32, 10)
    enc2.write(np.zeros((2, 2, 3), dtype=np.uint8))  # stdin is None → 直接 return
    enc2.close()
    assert proc2.killed is True
