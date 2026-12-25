"""网页播放的会话：准备一次播放需要的流，记进度，播完清理临时文件。

会话只活在进程内存里，重启就没了；临时目录在启动时整个清空。
"""

import logging
import shutil
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from mortis.config.store import ConfigStore
from mortis.errors import UserError
from mortis.playback.ffmpeg import (
    AUDIO_OK,
    VIDEO_OK,
    Ffmpeg,
    FfmpegError,
    SubtitleTrack,
    extract_ass,
    extract_webvtt,
    find_external_subtitles,
    locate,
    probe,
    remux,
    shift_webvtt,
)
from mortis.plugin_api import StreamPlan

logger = logging.getLogger("mortis.playback")

MAX_SESSIONS = 4
"""同时最多准备或保留几个网页播放会话。"""

IDLE_SECONDS = 1800
"""就绪的会话超过这么久没被访问就清掉。"""

PREPARING_STATE = "preparing"
READY_STATE = "ready"
FAILED_STATE = "failed"

_NO_FFMPEG_MESSAGE = (
    "这台机器上没有 ffmpeg，网页播放只能放 MP4/WebM。"
    "在设置的「播放」里填 ffmpeg 的路径，或者装上 ffmpeg"
)


@dataclass
class Session:
    id: str
    item_id: int
    file_id: int
    path: str
    player_id: str
    mode: str
    note: str
    state: str = READY_STATE
    progress: float = 1.0
    error: str | None = None
    folder: Path | None = None
    duration: float | None = None
    subtitles: tuple[SubtitleTrack, ...] = ()
    touched_at: float = field(default_factory=time.monotonic)
    remuxing: bool = False
    tool: Ffmpeg | None = field(default=None, repr=False)
    subtitle_cache: dict[str, str] = field(default_factory=dict, repr=False)
    subtitle_inflight: set[str] = field(default_factory=set, repr=False)
    stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)

    def touch(self) -> None:
        self.touched_at = time.monotonic()


class PlaybackSessions:
    """会话表。转封装在后台线程里跑，HTTP 只读状态。"""

    def __init__(
        self,
        root: Path,
        store: ConfigStore,
        tool_factory: Callable[[str], Ffmpeg | None] | None = None,
    ) -> None:
        self.root = root
        self._store = store
        self._tool_factory = tool_factory or locate
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        shutil.rmtree(root, ignore_errors=True)

    def ffmpeg(self) -> Ffmpeg | None:
        return self._tool_factory(self._store.load_config().playback.ffmpeg)

    def open(
        self,
        *,
        item_id: int,
        file_id: int,
        path: str,
        player_id: str,
        plan: StreamPlan,
    ) -> Session:
        session = Session(
            id=uuid.uuid4().hex,
            item_id=item_id,
            file_id=file_id,
            path=path,
            player_id=player_id,
            mode=plan.mode,
            note=plan.note,
        )
        source = Path(path)
        external_subs = find_external_subtitles(source)
        if plan.mode == "direct":
            session.subtitles = tuple(external_subs)
            session.tool = self.ffmpeg()
        else:
            tool = self.ffmpeg()
            if tool is None:
                session.error = _NO_FFMPEG_MESSAGE
                session.state = FAILED_STATE
                session.progress = 0.0
            else:
                try:
                    info = probe(source, tool)
                    if info.video not in VIDEO_OK:
                        raise FfmpegError(
                            f"视频编码是 {info.video}，浏览器解不了。请用本机播放器打开这个文件"
                        )
                    if info.audio is not None and info.audio not in AUDIO_OK:
                        raise FfmpegError(
                            f"音轨编码是 {info.audio}，浏览器解不了。请用本机播放器打开这个文件"
                        )
                    session.duration = info.duration
                    session.subtitles = (*info.subtitles, *external_subs)
                    session.tool = tool
                    session.state = READY_STATE
                    session.progress = 1.0
                except FfmpegError as error:
                    session.error = error.message
                    session.state = FAILED_STATE
                    session.progress = 0.0
                    logger.warning("换容器探测失败 %s：%s", path, error.message)
                except Exception as error:  # noqa: BLE001
                    session.error = f"{type(error).__name__}: {error}"
                    session.state = FAILED_STATE
                    session.progress = 0.0
                    logger.exception("换容器探测出错 %s", path)
        with self._lock:
            stale_folders = self._sweep_locked()
            if len(self._sessions) >= MAX_SESSIONS:
                raise UserError(
                    f"同时最多准备 {MAX_SESSIONS} 个网页播放，先关掉别的播放页再试",
                    status_code=409,
                )
            self._sessions[session.id] = session
        for stale_folder in stale_folders:
            shutil.rmtree(stale_folder, ignore_errors=True)
        return session

    def _start_full_subtitle_extract(
        self,
        session: Session,
        cache_key: str,
        track: SubtitleTrack,
        tool: Ffmpeg | None,
        *,
        as_ass: bool,
    ) -> None:
        """在后台线程提取整条内嵌字幕并写入缓存，避免阻塞首次字幕显示。"""
        with self._lock:
            if cache_key in session.subtitle_cache or cache_key in session.subtitle_inflight:
                return
            session.subtitle_inflight.add(cache_key)

        def _worker() -> None:
            try:
                if session.stop_event.is_set():
                    return
                video = Path(session.path)
                content = (
                    extract_ass(video, track, tool)
                    if as_ass
                    else extract_webvtt(video, track, tool)
                )
                with self._lock:
                    if not session.stop_event.is_set():
                        session.subtitle_cache[cache_key] = content
            except Exception as error:  # noqa: BLE001
                logger.warning("后台提取完整字幕失败 %s (%s)：%s", session.path, track.id, error)
            finally:
                with self._lock:
                    session.subtitle_inflight.discard(cache_key)

        threading.Thread(
            target=_worker, daemon=True, name=f"sub-{session.id[:6]}-{track.id}"
        ).start()

    def get_subtitle_vtt(
        self,
        session: Session,
        sub_id: str,
        offset: float = 0.0,
        start: float | None = None,
    ) -> tuple[str, bool]:
        """提取指定字幕的 WebVTT，返回 (文本, 是否完整整片)。"""
        track = next((t for t in session.subtitles if t.id == sub_id), None)
        if track is None:
            raise UserError("没有这条字幕", status_code=404)
        cached = session.subtitle_cache.get(sub_id)
        if cached is not None:
            return shift_webvtt(cached, offset), True
        tool = session.tool or self.ffmpeg()
        if track.source == "embedded" and start is not None:
            try:
                partial = extract_webvtt(
                    Path(session.path),
                    track,
                    tool,
                    start=max(0.0, start - 5.0),
                    duration=240.0,
                )
            except FfmpegError as error:
                raise UserError(error.message, status_code=502) from None
            self._start_full_subtitle_extract(session, sub_id, track, tool, as_ass=False)
            return shift_webvtt(partial, offset), False
        try:
            cached = extract_webvtt(Path(session.path), track, tool)
        except FfmpegError as error:
            raise UserError(error.message, status_code=502) from None
        session.subtitle_cache[sub_id] = cached
        return shift_webvtt(cached, offset), True

    def get_subtitle_ass(
        self,
        session: Session,
        sub_id: str,
        start: float | None = None,
    ) -> tuple[str, bool]:
        """原样提取指定 ASS/SSA 字幕脚本，返回 (文本, 是否完整整片)。"""
        track = next((t for t in session.subtitles if t.id == sub_id), None)
        if track is None:
            raise UserError("没有这条字幕", status_code=404)
        cache_key = f"ass:{sub_id}"
        cached = session.subtitle_cache.get(cache_key)
        if cached is not None:
            return cached, True
        tool = session.tool or self.ffmpeg()
        if track.source == "embedded" and start is not None:
            try:
                partial = extract_ass(
                    Path(session.path),
                    track,
                    tool,
                    start=max(0.0, start - 5.0),
                    duration=240.0,
                )
            except FfmpegError as error:
                raise UserError(error.message, status_code=502) from None
            self._start_full_subtitle_extract(session, cache_key, track, tool, as_ass=True)
            return partial, False
        try:
            cached = extract_ass(Path(session.path), track, tool)
        except FfmpegError as error:
            raise UserError(error.message, status_code=502) from None
        session.subtitle_cache[cache_key] = cached
        return cached, True

    def get(self, session_id: str) -> Session | None:
        with self._lock:
            stale_folders = self._sweep_locked()
            session = self._sessions.get(session_id)
            if session is not None:
                session.touch()
        for stale_folder in stale_folders:
            shutil.rmtree(stale_folder, ignore_errors=True)
        return session

    def close(self, session_id: str) -> None:
        with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            session.stop_event.set()
            if session.thread is not None and session.thread is not threading.current_thread():
                session.thread.join(timeout=3)
            if session.folder is not None:
                shutil.rmtree(session.folder, ignore_errors=True)

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            session.stop_event.set()
        for session in sessions:
            if session.thread is not None and session.thread is not threading.current_thread():
                session.thread.join(timeout=3)
            if session.folder is not None:
                shutil.rmtree(session.folder, ignore_errors=True)

    def sweep(self) -> None:
        with self._lock:
            stale_folders = self._sweep_locked()
        for stale_folder in stale_folders:
            shutil.rmtree(stale_folder, ignore_errors=True)

    def _sweep_locked(self) -> list[Path]:
        now = time.monotonic()
        stale = [
            key
            for key, session in self._sessions.items()
            if session.state != PREPARING_STATE
            and not session.remuxing
            and now - session.touched_at > IDLE_SECONDS
        ]
        folders: list[Path] = []
        for key in stale:
            session = self._sessions.pop(key)
            if session.folder is not None:
                folders.append(session.folder)
        return folders

    def _prepare(self, session: Session, tool: Ffmpeg) -> None:
        """后台跑一次换容器。首个分片就绪立刻 ready 边切边播；失败时写进会话。"""
        folder: Path | None = None
        try:
            source = Path(session.path)
            info = probe(source, tool)
            if info.video not in VIDEO_OK:
                raise FfmpegError(
                    f"视频编码是 {info.video}，浏览器解不了。请用本机播放器打开这个文件"
                )
            if info.audio is not None and info.audio not in AUDIO_OK:
                raise FfmpegError(
                    f"音轨编码是 {info.audio}，浏览器解不了。请用本机播放器打开这个文件"
                )
            with self._lock:
                if self._sessions.get(session.id) is not session or session.stop_event.is_set():
                    session.remuxing = False
                    return
            folder = self.root / session.id

            def _mark_ready() -> None:
                with self._lock:
                    if (
                        self._sessions.get(session.id) is session
                        and not session.stop_event.is_set()
                    ):
                        session.folder = folder
                        session.state = READY_STATE
                        session.touch()

            remux(
                source,
                folder,
                tool,
                info.duration,
                lambda value: setattr(session, "progress", value),
                on_ready=_mark_ready,
                stop_event=session.stop_event,
            )
            with self._lock:
                session.remuxing = False
                still_open = (
                    self._sessions.get(session.id) is session and not session.stop_event.is_set()
                )
                if still_open:
                    session.folder = folder
                    session.progress = 1.0
                    session.state = READY_STATE
                    session.touch()
            if not still_open:
                shutil.rmtree(folder, ignore_errors=True)
                return
            logger.info("换容器完成 %s", source)
        except FfmpegError as error:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
            with self._lock:
                session.remuxing = False
                session.error = error.message
                session.state = FAILED_STATE
                session.touch()
            logger.warning("换容器失败 %s：%s", session.path, error.message)
        except Exception as error:  # noqa: BLE001 - 后台线程里的错误只能记下来
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
            with self._lock:
                session.remuxing = False
                session.error = f"{type(error).__name__}: {error}"
                session.state = FAILED_STATE
                session.touch()
            logger.exception("换容器出错 %s", session.path)
