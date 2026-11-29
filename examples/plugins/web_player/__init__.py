"""网页播放器：把这个文件交给播放页。

只描述方式，不碰字节：MP4、WebM 这类浏览器认的原样发；MKV 等容器由宿主用 ffmpeg
把码流复制进 fMP4，画面和声音不变。真正的编码检查由宿主做，这里只看扩展名。

装上之后到 设置 → 播放，把「网页播放器」选成它。ffmpeg 的路径也在那一页填。
"""

import os

from pydantic import BaseModel, ConfigDict, Field

from mortis.plugin_api import PlayerError, PlayerHost, PlayerPlugin, StreamPlan


class Settings(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        json_schema_extra={"ui:order": ["direct_extensions", "remux_others"]},
    )

    direct_extensions: list[str] = Field(
        default=[".mp4", ".m4v", ".webm"],
        title="原样发送的扩展名",
        description="这些容器浏览器直接能放，宿主按字节发给页面。",
    )
    remux_others: bool = Field(
        default=True,
        title="其它容器换成 MP4",
        description="MKV、AVI 等由宿主用 ffmpeg 复制码流换容器。关掉时这些文件不能在网页里播。",
    )


class WebPlayer(PlayerPlugin):
    id = "amadeus.web_player"
    name = "网页播放器"
    Settings = Settings
    stream_kinds = ("direct", "remux")

    def play(self, host: PlayerHost, path: str) -> None:
        """这个插件不在本机开播放器。用本机看片请把「默认播放器」设成别的插件。"""
        raise PlayerError("网页播放器只在网页里播放，本机播放请换一个播放插件")

    def stream(self, host: PlayerHost, path: str) -> StreamPlan | None:
        extension = os.path.splitext(path)[1].lower()
        wanted = {item.lower() for item in host.settings.direct_extensions}
        if extension in wanted:
            return StreamPlan(mode="direct")
        if host.settings.remux_others:
            return StreamPlan(mode="remux", note="换成 MP4 容器，画面和声音不变")
        return None


PLUGIN = WebPlayer()
