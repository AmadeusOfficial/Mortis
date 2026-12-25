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
from typing import Literal

logger = logging.getLogger("mortis.playback.ffmpeg")

VIDEO_OK = frozenset({"h264", "hevc", "vp9", "av1"})
"""浏览器（fMP4 + MSE）能解的视频编码。hevc 要看系统和显卡，解不了时前端会报错。"""

AUDIO_OK = frozenset({"aac", "mp3", "opus", "flac", "ac3", "eac3", "alac"})
"""浏览器能解的音频编码。dts、truehd、pcm 都不在里面。"""

TEXT_SUBTITLE_OK = frozenset({"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"})
"""能直接转成 WebVTT 给浏览器显示的文本字幕编码（跳过 PGS/VobSub 等图像字幕）。"""

ASS_SUBTITLE_CODECS = frozenset({"ass", "ssa"})
"""需要原样导出并交由前端 libass (jassub) 渲染特效的字幕编码。"""

EXTERNAL_SUBTITLE_EXTS = frozenset({".vtt", ".srt", ".ass", ".ssa"})
"""视频同目录支持自动挂载的外挂字幕扩展名。"""

SEGMENT_SECONDS = 4
"""分片时长的建议值；复制码流时 ffmpeg 只能在关键帧上切，实际分段会更长。"""

_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_STREAM_LINE = re.compile(
    r"^\s*Stream #\d+:\d+(?:\(([^)]+)\))?[^:]*:\s*(Video|Audio|Subtitle):\s*([\w\-]+)(.*)$"
)
_TITLE_LINE = re.compile(r"^\s*title\s*:\s*(.+?)\s*$", re.IGNORECASE)
_CONTAINER = re.compile(r"^Input #0, ([^,]+)", re.MULTILINE)
_VTT_CUE_TIME = re.compile(
    r"^(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})(.*)$"
)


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
class SubtitleTrack:
    id: str
    label: str
    language: str
    codec: str
    source: Literal["embedded", "external"]
    stream_index: int | None = None
    path: str | None = None
    default: bool = False


@dataclass(frozen=True)
class MediaInfo:
    duration: float
    video: str
    audio: str | None
    container: str
    subtitles: tuple[SubtitleTrack, ...] = ()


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
    subtitles: list[SubtitleTrack] = []
    sub_stream_index = 0
    pending_sub_pos: int | None = None
    for line in text.splitlines():
        matched = _STREAM_LINE.match(line)
        if matched:
            pending_sub_pos = None
            lang_raw, kind, codec_raw, rest = matched.groups()
            codec = codec_raw.lower()
            if kind == "Video" and video is None:
                video = codec
            elif kind == "Audio" and audio is None:
                audio = codec
            elif kind == "Subtitle":
                idx = sub_stream_index
                sub_stream_index += 1
                if codec in TEXT_SUBTITLE_OK:
                    language = (lang_raw or "").strip()
                    is_default = "(default)" in rest.lower()
                    label = _lang_label(language) or f"内嵌字幕 {idx + 1}"
                    subtitles.append(
                        SubtitleTrack(
                            id=f"e{idx}",
                            label=label,
                            language=language,
                            codec=codec,
                            source="embedded",
                            stream_index=idx,
                            default=is_default,
                        )
                    )
                    pending_sub_pos = len(subtitles) - 1
            continue
        if pending_sub_pos is not None:
            if line.startswith("  ") and not line.startswith("    "):
                pending_sub_pos = None
                continue
            title_match = _TITLE_LINE.match(line)
            if title_match:
                current = subtitles[pending_sub_pos]
                subtitles[pending_sub_pos] = SubtitleTrack(
                    id=current.id,
                    label=title_match.group(1).strip(),
                    language=current.language,
                    codec=current.codec,
                    source=current.source,
                    stream_index=current.stream_index,
                    default=current.default,
                )
    if "Input #0" not in text or duration is None or video is None:
        raise FfmpegError(f"读不出这个文件的码流：{path.name}")
    container = _CONTAINER.search(text)
    return MediaInfo(
        duration=duration,
        video=video,
        audio=audio,
        container=container.group(1).strip() if container else "",
        subtitles=tuple(subtitles),
    )


_LANG_NAMES = {
    "chi": "中文",
    "zho": "中文",
    "zh": "中文",
    "chs": "简体中文",
    "cht": "繁体中文",
    "sc": "简体中文",
    "tc": "繁体中文",
    "eng": "英文",
    "en": "英文",
    "jpn": "日文",
    "ja": "日文",
}


def _lang_label(code: str) -> str:
    if not code:
        return ""
    return _LANG_NAMES.get(code.lower(), code)


def find_external_subtitles(video: Path) -> list[SubtitleTrack]:
    """扫描视频同目录下同主文件名的外挂字幕（.vtt/.srt/.ass/.ssa）。"""
    folder = video.parent
    if not folder.is_dir():
        return []
    stem = video.stem.lower()
    found: list[SubtitleTrack] = []
    try:
        candidates = sorted(folder.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    for item in candidates:
        if not item.is_file():
            continue
        suffix = item.suffix.lower()
        if suffix not in EXTERNAL_SUBTITLE_EXTS:
            continue
        item_stem = item.stem.lower()
        if item_stem != stem and not item_stem.startswith(stem + "."):
            continue
        tag = item.stem[len(video.stem) :].lstrip("._- ").strip()
        label = _lang_label(tag) if tag else f"外挂字幕 ({suffix.lstrip('.').upper()})"
        if tag and label == tag:
            label = f"{tag} ({suffix.lstrip('.').upper()})"
        found.append(
            SubtitleTrack(
                id=f"f{len(found)}",
                label=label,
                language=tag.lower(),
                codec=suffix.lstrip("."),
                source="external",
                path=str(item),
                default=False,
            )
        )
    return found


def stream_fmp4_argv(path: Path, ffmpeg: Ffmpeg, start_seconds: float = 0.0) -> list[str]:
    """构造实时 fMP4 管道流参数：只复制码流，边读边输出，支持 -ss 快速起跳。"""
    args: list[str] = ["-hide_banner", "-loglevel", "error", "-nostdin"]
    if start_seconds > 0.05:
        args.extend(["-ss", f"{start_seconds:.3f}"])
    args.extend(
        [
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
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            "-f",
            "mp4",
            "pipe:1",
        ]
    )
    return ffmpeg.argv(*args)


def extract_webvtt(
    video: Path,
    track: SubtitleTrack,
    ffmpeg: Ffmpeg | None,
    *,
    start: float | None = None,
    duration: float | None = None,
) -> str:
    """提取或转换字幕为标准 WebVTT 文本；内嵌字幕支持 start/duration 局部极速提取。"""
    if track.source == "external" and track.path is not None:
        sub_path = Path(track.path)
        if not sub_path.is_file():
            raise FfmpegError("字幕文件不在了")
        if sub_path.suffix.lower() == ".vtt":
            return sub_path.read_text(encoding="utf-8-sig", errors="replace")
        if ffmpeg is None:
            raise FfmpegError("需要 ffmpeg 才能把外挂字幕转成网页字幕")
        argv = ffmpeg.argv(
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-i",
            str(sub_path),
            "-f",
            "webvtt",
            "pipe:1",
        )
    else:
        if ffmpeg is None or track.stream_index is None:
            raise FfmpegError("需要 ffmpeg 才能提取内嵌字幕")
        args: list[str] = ["-hide_banner", "-loglevel", "error", "-nostdin"]
        if start is not None:
            args.extend(["-ss", f"{max(0.0, start):.3f}"])
        if duration is not None:
            args.extend(["-t", f"{max(1.0, duration):.3f}"])
        args.extend(["-i", str(video.resolve()), "-map", f"0:s:{track.stream_index}"])
        if start is not None:
            args.append("-copyts")
        args.extend(["-f", "webvtt", "pipe:1"])
        argv = ffmpeg.argv(*args)
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise FfmpegError(f"提取字幕失败：{error}") from None
    if done.returncode != 0:
        detail = (
            done.stderr.strip().splitlines()[-1]
            if done.stderr.strip()
            else f"退出码 {done.returncode}"
        )
        raise FfmpegError(f"提取字幕失败：{detail}")
    if not done.stdout.strip():
        if start is not None:
            return "WEBVTT\n\n"
        raise FfmpegError("提取字幕失败：输出为空")
    return done.stdout


def _read_text_auto(path: Path) -> str:
    """读取外挂字幕文本，兼容 UTF-8 BOM、UTF-16 与常见中文编码。"""
    raw = path.read_bytes()
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030", errors="replace")
    return text.replace("\r\n", "\n")


def extract_ass(
    video: Path,
    track: SubtitleTrack,
    ffmpeg: Ffmpeg | None,
    *,
    start: float | None = None,
    duration: float | None = None,
) -> str:
    """原样提取 ASS/SSA 字幕脚本，保留全部样式、定位与动画特效；内嵌字幕支持局部极速提取。"""
    if track.codec not in ASS_SUBTITLE_CODECS:
        raise FfmpegError("这条字幕不是 ASS/SSA 格式")
    if track.source == "external" and track.path is not None:
        sub_path = Path(track.path)
        if not sub_path.is_file():
            raise FfmpegError("字幕文件不在了")
        return _read_text_auto(sub_path)
    if ffmpeg is None or track.stream_index is None:
        raise FfmpegError("需要 ffmpeg 才能提取内嵌 ASS 字幕")
    args: list[str] = ["-hide_banner", "-loglevel", "error", "-nostdin"]
    if start is not None:
        args.extend(["-ss", f"{max(0.0, start):.3f}"])
    if duration is not None:
        args.extend(["-t", f"{max(1.0, duration):.3f}"])
    args.extend(["-i", str(video.resolve()), "-map", f"0:s:{track.stream_index}", "-c:s", "copy"])
    if start is not None:
        args.append("-copyts")
    args.extend(["-f", "ass", "pipe:1"])
    argv = ffmpeg.argv(*args)
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise FfmpegError(f"提取 ASS 字幕失败：{error}") from None
    if done.returncode != 0:
        detail = (
            done.stderr.strip().splitlines()[-1]
            if done.stderr.strip()
            else f"退出码 {done.returncode}"
        )
        raise FfmpegError(f"提取 ASS 字幕失败：{detail}")
    if not done.stdout.strip():
        if start is not None:
            return "[Script Info]\nScriptType: v4.00+\n[Events]\n"
        raise FfmpegError("提取 ASS 字幕失败：输出为空")
    return done.stdout


_FALLBACK_FONT_CANDIDATES: tuple[tuple[Path, str], ...] = (
    # Windows 常见中文字体（优先单文件 TTF 体积更轻，其次 TTC）
    (Path(r"C:\Windows\Fonts\simhei.ttf"), "simhei"),
    (Path(r"C:\Windows\Fonts\Deng.ttf"), "dengxian"),
    (Path(r"C:\Windows\Fonts\msyh.ttc"), "microsoft yahei"),
    # macOS / Linux 常见中文字体
    (Path("/System/Library/Fonts/PingFang.ttc"), "pingfang sc"),
    (Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"), "noto sans cjk sc"),
    (Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"), "noto sans cjk sc"),
)


def find_fallback_font() -> tuple[Path, str] | None:
    """查找本机系统中文字体及真实 family 名，供网页端 libass 渲染中文 ASS 字幕时兜底。"""
    for candidate, family in _FALLBACK_FONT_CANDIDATES:
        if candidate.is_file():
            return candidate, family
    return None


def _to_sec(h: str | None, m: str, s: str, ms: str) -> float:
    return (int(h) if h else 0) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0


def _fmt_vtt(sec: float) -> str:
    total_ms = max(0, round(sec * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def shift_webvtt(vtt: str, offset_seconds: float) -> str:
    """将 WebVTT 字幕整体前移 offset_seconds，供 -ss 起跳播放时同步时间轴。"""
    if offset_seconds <= 0.05:
        return vtt
    lines = vtt.splitlines()
    out: list[str] = ["WEBVTT", ""]
    i = 0
    while i < len(lines):
        line = lines[i]
        matched = _VTT_CUE_TIME.match(line.strip())
        if not matched:
            i += 1
            continue
        sh, sm, ss, sms, eh, em, es, ems, tail = matched.groups()
        start = _to_sec(sh, sm, ss, sms) - offset_seconds
        end = _to_sec(eh, em, es, ems) - offset_seconds
        cue_lines: list[str] = []
        i += 1
        while i < len(lines) and lines[i].strip() != "":
            cue_lines.append(lines[i])
            i += 1
        if end <= 0:
            continue
        out.append(f"{_fmt_vtt(max(0.0, start))} --> {_fmt_vtt(end)}{tail}")
        out.extend(cue_lines)
        out.append("")
    return "\n".join(out)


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
