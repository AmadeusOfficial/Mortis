"""网页播放：建会话、看状态、关会话，以及把文件和分片发给页面。"""

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Query, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict

from mortis.api.deps import PlaybackDep, ServicesDep, SessionDep
from mortis.api.routes.items import get_item
from mortis.api.routes.play import PlayChoices, _candidate, _choices, playable_videos
from mortis.errors import UserError
from mortis.hooks.dispatch import enqueue_events
from mortis.playback import PlaybackSessions
from mortis.playback import Session as PlaySession
from mortis.playback.ffmpeg import ASS_SUBTITLE_CODECS, find_fallback_font, stream_fmp4_argv
from mortis.playback.players import choose_web_player
from mortis.plugin_api import PlayerError, PlayStarted

router = APIRouter(prefix="/api")

SEGMENT = re.compile(r"^seg\d+\.m4s$")
"""会话目录里允许直接发的分片名，避免拼出目录穿越。"""


class WebPlayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: int | None = None


class SubtitleOut(BaseModel):
    id: str
    label: str
    language: str
    codec: str = ""
    format: Literal["ass", "vtt"] = "vtt"
    source: str
    default: bool = False


class WebPlayOut(BaseModel):
    session_id: str
    item_id: int
    file_id: int
    player: str
    player_name: str
    mode: str
    note: str
    url: str
    state: str
    duration: float | None = None
    subtitles: list[SubtitleOut] = []
    fallback_font_family: str | None = None
    error: str | None = None


class SessionOut(BaseModel):
    session_id: str
    item_id: int
    file_id: int
    player: str
    mode: str
    state: str
    progress: float
    error: str | None = None
    duration: float | None = None
    subtitles: list[SubtitleOut] = []


class FfmpegOut(BaseModel):
    found: bool
    path: str | None = None
    version: str = ""


def _subtitles_out(session: PlaySession) -> list[SubtitleOut]:
    return [
        SubtitleOut(
            id=sub.id,
            label=sub.label,
            language=sub.language,
            codec=sub.codec,
            format="ass" if sub.codec in ASS_SUBTITLE_CODECS else "vtt",
            source=sub.source,
            default=sub.default,
        )
        for sub in session.subtitles
    ]


def _session_url(session: PlaySession) -> str:
    tail = "file" if session.mode == "direct" else "stream.mp4"
    return f"/api/playback/sessions/{session.id}/{tail}"


@router.get("/playback/ffmpeg", response_model=FfmpegOut)
def ffmpeg_status(playback: PlaybackDep) -> FfmpegOut:
    tool = playback.ffmpeg()
    if tool is None:
        return FfmpegOut(found=False)
    return FfmpegOut(found=True, path=tool.program, version=tool.version)


@router.post(
    "/items/{item_id}/play-web",
    response_model=WebPlayOut,
    responses={409: {"model": PlayChoices}},
)
def play_web(
    item_id: int,
    session: SessionDep,
    services: ServicesDep,
    playback: PlaybackDep,
    body: WebPlayRequest | None = None,
) -> WebPlayOut | JSONResponse:
    item = get_item(session, item_id)
    plugin, host = choose_web_player(services.extensions, services.launcher, services.config_store)
    videos = playable_videos(session, item)
    if not videos:
        raise UserError("这个条目没有视频文件", status_code=404)
    request = body or WebPlayRequest()
    if request.file_id is None:
        if len(videos) > 1:
            return JSONResponse(
                status_code=409,
                content=_choices(
                    f"有 {len(videos)} 个视频，选一个再播放",
                    [_candidate(row) for row in videos],
                ).model_dump(mode="json"),
            )
        row = videos[0]
    else:
        row = next((found for found in videos if found.id == request.file_id), None)
        if row is None:
            raise UserError("这个条目没有这个视频文件", status_code=404)
    if not Path(row.path).is_file():
        raise UserError(f"文件不在了：{row.path}", status_code=404)
    try:
        plan = plugin.stream(host, row.path)
    except PlayerError as error:
        raise UserError(f"{plugin.name} 准备失败：{error}", status_code=502) from None
    except Exception as error:  # noqa: BLE001 - 插件异常不能把宿主炸成 500
        raise UserError(f"{plugin.name} 出错：{error}", status_code=502) from None
    if plan is None:
        raise UserError(
            f"{plugin.name} 认为这个文件不能在网页里播，请用本机播放器打开", status_code=422
        )
    opened = playback.open(
        item_id=item.id,
        file_id=row.id,
        path=row.path,
        player_id=plugin.id,
        plan=plan,
    )
    enqueue_events(
        session,
        services,
        PlayStarted(
            data_type=item.data_type_id, item_id=item.id, file_id=row.id, player=plugin.id
        ),
    )
    fallback_font = find_fallback_font()
    return WebPlayOut(
        session_id=opened.id,
        item_id=item.id,
        file_id=row.id,
        player=plugin.id,
        player_name=plugin.name,
        mode=opened.mode,
        note=opened.note,
        url=_session_url(opened),
        state=opened.state,
        duration=opened.duration,
        subtitles=_subtitles_out(opened),
        fallback_font_family=fallback_font[1] if fallback_font is not None else None,
        error=opened.error,
    )


@router.get("/playback/sessions/{session_id}", response_model=SessionOut)
def read_session(session_id: str, playback: PlaybackDep) -> SessionOut:
    found = playback.get(session_id)
    if found is None:
        raise UserError("这个播放会话已经结束", status_code=404)
    return SessionOut(
        session_id=found.id,
        item_id=found.item_id,
        file_id=found.file_id,
        player=found.player_id,
        mode=found.mode,
        state=found.state,
        progress=found.progress,
        error=found.error,
        duration=found.duration,
        subtitles=_subtitles_out(found),
    )


@router.delete("/playback/sessions/{session_id}", status_code=204)
def close_session(session_id: str, playback: PlaybackDep) -> Response:
    playback.close(session_id)
    return Response(status_code=204)


def _ready(playback: PlaybackSessions, session_id: str) -> PlaySession:
    found = playback.get(session_id)
    if found is None:
        raise UserError("这个播放会话已经结束", status_code=404)
    if found.state == "failed":
        raise UserError(found.error or "准备失败", status_code=502)
    if found.state != "ready":
        raise UserError("还在准备，稍等一下", status_code=425)
    return found


@router.get("/playback/sessions/{session_id}/file")
def send_file(session_id: str, playback: PlaybackDep) -> FileResponse:
    found = _ready(playback, session_id)
    if found.mode != "direct":
        raise UserError("这个会话不是直连", status_code=404)
    path = Path(found.path)
    if not path.is_file():
        raise UserError(f"文件不在了：{found.path}", status_code=404)
    return FileResponse(path, headers={"Cache-Control": "no-store"})


@router.get("/playback/sessions/{session_id}/stream.mp4")
async def send_stream(
    session_id: str,
    playback: PlaybackDep,
    start: float = Query(default=0.0, ge=0.0),
) -> StreamingResponse:
    """实时 fMP4 管道流：只复制码流，不落缓存盘，支持 ?start= 秒级起跳。"""
    found = _ready(playback, session_id)
    if found.mode == "direct":
        raise UserError("这个会话是直连，请请求 /file", status_code=404)
    path = Path(found.path)
    if not path.is_file():
        raise UserError(f"文件不在了：{found.path}", status_code=404)
    tool = found.tool or playback.ffmpeg()
    if tool is None:
        raise UserError("这台机器上没有 ffmpeg", status_code=503)
    argv = stream_fmp4_argv(path, tool, start_seconds=start)
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )

    async def _chunks() -> AsyncIterator[bytes]:
        assert process.stdout is not None
        try:
            while True:
                chunk = await process.stdout.read(65536)
                if not chunk:
                    break
                found.touch()
                yield chunk
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=3.0)
                except TimeoutError:
                    process.kill()
                    await process.wait()

    return StreamingResponse(
        _chunks(),
        media_type="video/mp4",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/playback/sessions/{session_id}/subtitles/{sub_id}.vtt")
def send_subtitle(
    session_id: str,
    sub_id: str,
    playback: PlaybackDep,
    offset: float = Query(default=0.0, ge=0.0),
    start: float | None = Query(default=None, ge=0.0),
) -> Response:
    found = _ready(playback, session_id)
    vtt, complete = playback.get_subtitle_vtt(found, sub_id, offset=offset, start=start)
    return Response(
        content=vtt,
        media_type="text/vtt; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Subtitle-Complete": "1" if complete else "0",
        },
    )


@router.get("/playback/sessions/{session_id}/subtitles/{sub_id}.ass")
def send_subtitle_ass(
    session_id: str,
    sub_id: str,
    playback: PlaybackDep,
    start: float | None = Query(default=None, ge=0.0),
) -> Response:
    found = _ready(playback, session_id)
    ass, complete = playback.get_subtitle_ass(found, sub_id, start=start)
    return Response(
        content=ass,
        media_type="text/x-ssa; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            "X-Subtitle-Complete": "1" if complete else "0",
        },
    )


@router.get("/playback/fallback-font")
def send_fallback_font() -> FileResponse:
    found = find_fallback_font()
    if found is None:
        raise UserError("本机没有可用的兜底中文字体", status_code=404)
    font_path, family = found
    return FileResponse(
        font_path,
        media_type="font/ttf",
        headers={
            "Cache-Control": "public, max-age=86400",
            "X-Font-Family": family,
        },
    )


@router.get("/playback/sessions/{session_id}/index.m3u8")
def send_playlist(session_id: str, playback: PlaybackDep) -> FileResponse:
    found = _ready(playback, session_id)
    if found.folder is None:
        raise UserError("这个会话没有分片", status_code=404)
    path = found.folder / "index.m3u8"
    if not path.is_file():
        raise UserError("播放列表不在了", status_code=404)
    return FileResponse(
        path,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/playback/sessions/{session_id}/init.mp4")
def send_init(session_id: str, playback: PlaybackDep) -> FileResponse:
    found = _ready(playback, session_id)
    if found.folder is None:
        raise UserError("这个会话没有分片", status_code=404)
    path = found.folder / "init.mp4"
    if not path.is_file():
        raise UserError("初始化分片不在了", status_code=404)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "no-store"})


@router.get("/playback/sessions/{session_id}/{name}")
def send_segment(session_id: str, name: str, playback: PlaybackDep) -> FileResponse:
    if not SEGMENT.fullmatch(name):
        raise UserError("没有这个分片", status_code=404)
    found = _ready(playback, session_id)
    if found.folder is None:
        raise UserError("这个会话没有分片", status_code=404)
    path = found.folder / name
    if not path.is_file():
        raise UserError("没有这个分片", status_code=404)
    return FileResponse(path, media_type="video/iso.segment", headers={"Cache-Control": "no-store"})
