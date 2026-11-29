"""网页播放：建会话、看状态、关会话，以及把文件和分片发给页面。"""

import re
from pathlib import Path

from fastapi import APIRouter, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict

from mortis.api.deps import PlaybackDep, ServicesDep, SessionDep
from mortis.api.routes.items import get_item
from mortis.api.routes.play import PlayChoices, _candidate, _choices, playable_videos
from mortis.errors import UserError
from mortis.hooks.dispatch import enqueue_events
from mortis.playback import PlaybackSessions
from mortis.playback import Session as PlaySession
from mortis.plugin_api import PlayerError, PlayStarted
from mortis.plugins.player import choose_web_player

router = APIRouter(prefix="/api")

SEGMENT = re.compile(r"^seg\d+\.m4s$")
"""会话目录里允许直接发的分片名，避免拼出目录穿越。"""


class WebPlayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: int | None = None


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


class SessionOut(BaseModel):
    session_id: str
    item_id: int
    file_id: int
    player: str
    mode: str
    state: str
    progress: float
    error: str | None = None


class FfmpegOut(BaseModel):
    found: bool
    path: str | None = None
    version: str = ""


def _session_url(session: PlaySession) -> str:
    tail = "file" if session.mode == "direct" else "index.m3u8"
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
    plugin, host = choose_web_player(services.plugins, services.launcher, services.config_store)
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
