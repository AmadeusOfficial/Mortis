import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from mortis.playback.ffmpeg import (
    AUDIO_OK,
    VIDEO_OK,
    Ffmpeg,
    FfmpegError,
    locate,
    probe,
    remux,
)

FAKE = Path(__file__).parent / "fixtures" / "fake_ffmpeg.py"


@pytest.fixture
def fake() -> Ffmpeg:
    return Ffmpeg(sys.executable, (str(FAKE),), "fake")


def _video(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.write_bytes(b"x")
    return path


def test_locate_uses_configured_path_and_reports_version(tmp_path: Path) -> None:
    exe = tmp_path / "ffmpeg.exe"
    exe.write_bytes(b"")
    found = locate(str(exe))
    assert found is not None and found.program == str(exe)
    assert locate(str(tmp_path / "missing.exe")) is None


def test_locate_reports_nothing_when_ffmpeg_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert locate("") is None


def test_probe_reads_duration_and_codecs(tmp_path: Path, fake: Ffmpeg) -> None:
    info = probe(_video(tmp_path, "黑客帝国.mkv"), fake)
    assert info.duration == pytest.approx(10.5)
    assert info.video == "h264"
    assert info.audio == "aac"
    assert info.video in VIDEO_OK and info.audio in AUDIO_OK


def test_probe_flags_codec_the_browser_cannot_decode(tmp_path: Path, fake: Ffmpeg) -> None:
    info = probe(_video(tmp_path, "老片.badcodec.mkv"), fake)
    assert info.video == "mpeg2video"
    assert info.video not in VIDEO_OK


def test_probe_reports_unreadable_input(tmp_path: Path) -> None:
    broken = Ffmpeg(sys.executable, ("-c", "pass", "not-a-real-file"), "")
    with pytest.raises(FfmpegError, match="读不出"):
        probe(_video(tmp_path, "a.mkv"), broken)


def test_remux_writes_segments_and_reports_progress(tmp_path: Path, fake: Ffmpeg) -> None:
    source = _video(tmp_path, "电影.mkv")
    out = tmp_path / "out"
    seen: list[float] = []
    remux(source, out, fake, 10.5, seen.append)
    assert (out / "init.mp4").read_bytes() == b"init:" + "电影.mkv".encode()
    assert (out / "seg0.m4s").is_file() and (out / "seg1.m4s").is_file()
    playlist = (out / "index.m3u8").read_text(encoding="utf-8")
    assert "#EXT-X-ENDLIST" in playlist and "seg0.m4s" in playlist
    assert seen and seen[-1] == pytest.approx(1.0)


def test_remux_failure_raises_with_reason(tmp_path: Path, fake: Ffmpeg) -> None:
    with pytest.raises(FfmpegError, match="换容器失败"):
        remux(_video(tmp_path, "boom.mkv"), tmp_path / "out", fake, 10.0, lambda _p: None)


def test_remux_uses_stream_copy_only(
    tmp_path: Path, fake: Ffmpeg, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[list[str]] = []
    real_popen = subprocess.Popen

    def spy_popen(argv: list[str], *args: object, **kwargs: object) -> subprocess.Popen[str]:
        captured.append(list(argv))
        return real_popen(argv, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    remux(_video(tmp_path, "电影.mkv"), tmp_path / "out", fake, 10.5, lambda _p: None)
    assert len(captured) == 1
    args = captured[0]
    v_idx = args.index("-c:v")
    a_idx = args.index("-c:a")
    assert args[v_idx + 1] == "copy"
    assert args[a_idx + 1] == "copy"


def test_remux_terminates_process_and_clamps_progress_when_callback_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "slow_ffmpeg.py"
    script.write_text(
        "import sys, time\n"
        "sys.stdout.write('out_time_us=-500000\\n')\n"
        "sys.stdout.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    slow = Ffmpeg(sys.executable, (str(script),), "slow")
    started: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    def spy_popen(argv: list[str], *args: object, **kwargs: object) -> subprocess.Popen[str]:
        proc = real_popen(argv, *args, **kwargs)  # type: ignore[call-overload]
        started.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    seen: list[float] = []

    def fail_on_progress(progress: float) -> None:
        seen.append(progress)
        raise RuntimeError("用户取消")

    with pytest.raises(RuntimeError, match="用户取消"):
        remux(_video(tmp_path, "电影.mkv"), tmp_path / "out", slow, 10.0, fail_on_progress)

    assert seen == [0.0]
    assert len(started) == 1
    proc = started[0]
    assert proc.poll() is not None
    assert proc.stdout is not None and proc.stdout.closed
    assert proc.stderr is not None and proc.stderr.closed


def test_remux_drains_large_stderr_without_deadlock(tmp_path: Path) -> None:
    script = tmp_path / "noisy_ffmpeg.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.stderr.write('warn line\\n' * 30000)\n"
        "sys.stderr.flush()\n"
        "playlist = Path(sys.argv[-1])\n"
        "folder = playlist.parent\n"
        "folder.mkdir(parents=True, exist_ok=True)\n"
        "(folder / 'init.mp4').write_bytes(b'init')\n"
        "playlist.write_text('#EXTM3U\\n#EXT-X-ENDLIST\\n', encoding='utf-8')\n"
        "sys.stdout.write('out_time_us=10000000\\nprogress=end\\n')\n"
        "sys.stdout.flush()\n",
        encoding="utf-8",
    )
    noisy = Ffmpeg(sys.executable, (str(script),), "noisy")
    seen: list[float] = []
    remux(_video(tmp_path, "电影.mkv"), tmp_path / "out", noisy, 10.0, seen.append)
    assert seen and seen[-1] == pytest.approx(1.0)


def test_extract_ass_reads_external_file_without_ffmpeg(tmp_path: Path) -> None:
    from mortis.playback.ffmpeg import SubtitleTrack, extract_ass

    video = _video(tmp_path, "动漫.mkv")
    ass_file = tmp_path / "动漫.chs.ass"
    content = (
        "[Script Info]\nTitle: Test\n[Events]\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,{\\c&H00FFFF&}你好世界\n"
    )
    ass_file.write_text(content, encoding="utf-8-sig")
    track = SubtitleTrack(
        id="f0",
        label="简体中文",
        language="chs",
        codec="ass",
        source="external",
        path=str(ass_file),
    )
    assert extract_ass(video, track, ffmpeg=None) == content


def test_extract_ass_copies_embedded_stream_via_ffmpeg(tmp_path: Path) -> None:
    from mortis.playback.ffmpeg import SubtitleTrack, extract_ass

    script = tmp_path / "ass_ffmpeg.py"
    script.write_text(
        "import sys\n"
        "assert all(arg in sys.argv for arg in ('-c:s', 'copy', '-f', 'ass'))\n"
        "sys.stdout.write("
        "'[Script Info]\\n[Events]\\n"
        "Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,测试\\n')\n",
        encoding="utf-8",
    )
    tool = Ffmpeg(sys.executable, (str(script),), "fake")
    track = SubtitleTrack(
        id="e0",
        label="简日双语",
        language="chi",
        codec="ass",
        source="embedded",
        stream_index=0,
    )
    result = extract_ass(_video(tmp_path, "动漫.mkv"), track, ffmpeg=tool)
    assert "Dialogue: 0,0:00:00.00,0:00:02.00" in result
