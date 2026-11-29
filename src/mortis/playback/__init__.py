"""网页播放：把本机文件交给页面，或在宿主里换容器后交给页面。"""

from mortis.playback.ffmpeg import Ffmpeg, FfmpegError, MediaInfo
from mortis.playback.sessions import MAX_SESSIONS, PlaybackSessions, Session

__all__ = [
    "Ffmpeg",
    "FfmpegError",
    "MAX_SESSIONS",
    "MediaInfo",
    "PlaybackSessions",
    "Session",
]
