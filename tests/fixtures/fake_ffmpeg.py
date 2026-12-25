"""测试用的假 ffmpeg。当外部程序调用，不真的解码。

只认两种用法：

- `fake_ffmpeg.py -hide_banner -nostdin -i <文件>`：把编好的信息写到 stderr，退出码 1
  （真 ffmpeg 也这样）。
- `fake_ffmpeg.py ... -f hls ... -hls_segment_filename <模板> ... <index.m3u8>`：
  在输出目录里写 init.mp4、seg0.m4s、seg1.m4s、index.m3u8，往 stdout 按 -progress 的格式打两行。

文件名里带 `badcodec` 时视频报成 `mpeg2video`，用来测白名单。
文件名里带 `boom` 时转封装失败，退出码 1 并往 stderr 写一行。
"""

import sys
from pathlib import Path

INFO = """Input #0, matroska,webm, from '{name}':
  Duration: 00:00:10.50, start: 0.000000, bitrate: 1000 kb/s
  Stream #0:0: Video: {video} (High), yuv420p(tv, bt709), 1920x1080, 24 fps, 24 tbr
  Stream #0:1(jpn): Audio: aac (LC), 48000 Hz, stereo, fltp, 128 kb/s
"""


def _value(args: list[str], flag: str) -> str | None:
    if flag in args:
        index = args.index(flag)
        if index + 1 < len(args):
            return args[index + 1]
    return None


def main(argv: list[str]) -> int:
    source = _value(argv, "-i")
    if source is None:
        sys.stderr.write("fake ffmpeg: 没给 -i\n")
        return 1
    name = Path(source).name
    video = "mpeg2video" if "badcodec" in name else "h264"
    if "boom" in name:
        sys.stderr.write("Conversion failed!\n")
        return 1
    if "-f" not in argv:
        sys.stderr.write(INFO.format(name=name, video=video))
        return 1
    playlist = Path(argv[-1])
    folder = playlist.parent
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "init.mp4").write_bytes(b"init:" + name.encode())
    for index in range(2):
        (folder / f"seg{index}.m4s").write_bytes(b"seg:" + name.encode())
    playlist.write_text(
        "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:4\n#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-MAP:URI=\"init.mp4\"\n"
        "#EXTINF:4.0,\nseg0.m4s\n#EXTINF:4.0,\nseg1.m4s\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    sys.stdout.write("out_time_us=5000000\nprogress=continue\n")
    sys.stdout.write("out_time_us=10500000\nprogress=end\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
