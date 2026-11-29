"""调 ffmpeg 换容器。只复制码流，不重新编码，画面和声音保持原样。

这个模块只管 ffmpeg 本身：找一个能用的程序、读出文件的时长和码流、跑一次转封装。
条目、会话、HTTP 都在别的地方。
"""

import logging
import re
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("mortis.playback.ffmpeg")

VIDEO_OK = frozenset({"h264", "hevc", "vp9", "av1"})
"""浏览器（fMP4 + MSE）能解的视频编码。hevc 要看系统和显卡，解不了时前端会报错。"""

AUDIO_OK = frozenset({"aac", "mp3", "opus", "flac", "ac3", "eac3", "alac"})
"""浏览器能解的音频编码。dts、truehd、pcm 都不在里面。"""

SEGMENT_SECONDS = 4
"""分片时长的建议值；复制码流时 ffmpeg 只能在关键帧上切，实际分段会更长。"""

_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_STREAM = re.compile(r"Stream #\d+:\d+[^:]*: (Video|Audio): ([\w\-]+)")
_CONTAINER = re.compile(r"^Input #0, ([^,]+)", re.MULTILINE)


class FfmpegError(Exception):
    """ffmpeg 找不到、读不出文件或转封装失败。消息直接给用户看。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Ffmpeg:
    """一个可用的 ffmpeg。prefix 放在程序后面、参数前面，测试里用来套一个脚本。"""

    program: str
    prefix: tuple[str, ...] = ()
    version: str = ""

    def argv(self, *args: str) -> list[str]:
        return [self.program, *self.prefix, *args]


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    video: str
    audio: str | None
    container: str


def locate(configured: str) -> Ffmpeg | None:
    """设置里填了就用填的，留空时查 PATH。找不到返回 None。"""
    candidate = configured.strip()
    if candidate:
        path = Path(candidate)
        if not path.is_file():
            return None
        return Ffmpeg(str(path), (), _version(str(path)))
    found = shutil.which("ffmpeg")
    return Ffmpeg(found, (), _version(found)) if found else None


def _version(program: str) -> str:
    try:
        done = subprocess.run(
            [program, "-hide_banner", "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    first = done.stdout.splitlines()[0] if done.stdout else ""
    return first.replace("ffmpeg version ", "", 1).strip()


def probe(path: Path, ffmpeg: Ffmpeg) -> MediaInfo:
    """读时长和第一条视频、音频的编码。只给 `-i`，ffmpeg 会以非零退出，正常。"""
    try:
        done = subprocess.run(
            ffmpeg.argv("-hide_banner", "-nostdin", "-i", str(path)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise FfmpegError(f"调不起 ffmpeg：{error}") from None
    text = done.stderr
    duration = _duration(text)
    video = None
    audio = None
    for kind, codec in _STREAM.findall(text):
        if kind == "Video" and video is None:
            video = codec
        elif kind == "Audio" and audio is None:
            audio = codec
    if "Input #0" not in text or duration is None or video is None:
        raise FfmpegError(f"读不出这个文件的码流：{path.name}")
    container = _CONTAINER.search(text)
    return MediaInfo(
        duration=duration,
        video=video,
        audio=audio,
        container=container.group(1).strip() if container else "",
    )


def _duration(text: str) -> float | None:
    found = _DURATION.search(text)
    if found is None:
        return None
    hours, minutes, seconds = found.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def remux(
    path: Path,
    out_dir: Path,
    ffmpeg: Ffmpeg,
    duration: float,
    on_progress: Callable[[float], None],
    on_ready: Callable[[], None] | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """把容器换成 fMP4 分片，写进 out_dir。码流原样复制，不重新编码。

    使用 HLS event 模式边切边播：首个分片落盘后立刻触发 on_ready，后续分片在后台继续写出。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    argv = ffmpeg.argv(
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-y",
        "-i",
        str(path.resolve()),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c:v",
        "copy",
        "-c:a",
        "copy",
        "-f",
        "hls",
        "-hls_time",
        str(SEGMENT_SECONDS),
        "-hls_playlist_type",
        "event",
        "-hls_segment_type",
        "fmp4",
        "-hls_flags",
        "independent_segments+temp_file",
        "-hls_fmp4_init_filename",
        "init.mp4",
        "-hls_segment_filename",
        str(out_dir / "seg%d.m4s"),
        "-progress",
        "pipe:1",
        "-nostats",
        str(out_dir / "index.m3u8"),
    )
    logger.info("换容器 %s", path)
    try:
        process = subprocess.Popen(
            argv,
            cwd=str(out_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError as error:
        raise FfmpegError(f"调不起 ffmpeg：{error}") from None

    stderr_chunks: list[str] = []
    done_event = threading.Event()

    def _drain_stderr() -> None:
        assert process.stderr is not None
        try:
            stderr_chunks.append(process.stderr.read())
        except ValueError:
            pass

    def _watch_stop() -> None:
        assert stop_event is not None
        while not done_event.is_set():
            if stop_event.wait(timeout=0.1):
                if process.poll() is None:
                    process.terminate()
                return

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()
    stop_thread: threading.Thread | None = None
    if stop_event is not None:
        stop_thread = threading.Thread(target=_watch_stop, daemon=True)
        stop_thread.start()

    ready_fired = False
    playlist = out_dir / "index.m3u8"
    init_file = out_dir / "init.mp4"
    first_seg = out_dir / "seg0.m4s"

    def _maybe_ready() -> None:
        nonlocal ready_fired
        if ready_fired or on_ready is None:
            return
        if playlist.is_file() and init_file.is_file() and first_seg.is_file():
            ready_fired = True
            on_ready()

    try:
        assert process.stdout is not None
        for line in process.stdout:
            if stop_event is not None and stop_event.is_set():
                break
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and duration > 0:
                try:
                    progress = int(value) / 1_000_000 / duration
                except ValueError:
                    continue
                on_progress(max(0.0, min(0.99, progress)))
                _maybe_ready()
            elif key == "progress":
                _maybe_ready()
        code = process.wait()
    finally:
        done_event.set()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if process.stdout is not None:
            process.stdout.close()
        stderr_thread.join(timeout=5)
        if process.stderr is not None:
            process.stderr.close()
        if stop_thread is not None:
            stop_thread.join(timeout=2)

    if stop_event is not None and stop_event.is_set():
        return
    stderr = "".join(stderr_chunks)
    if code != 0 or not playlist.is_file() or not init_file.is_file():
        detail = stderr.strip().splitlines()[-1] if stderr.strip() else f"退出码 {code}"
        raise FfmpegError(f"换容器失败：{detail}")
    on_progress(1.0)
    _maybe_ready()
