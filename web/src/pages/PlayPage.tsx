import { useQuery } from "@tanstack/react-query";
import Hls from "hls.js";
import type JASSUB from "jassub";
import {
  type PointerEvent as ReactPointerEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import {
  type EpisodeInfo,
  type ItemDetail,
  type PlayCandidate,
  type WebPlay,
  closeWebPlay,
  closeWebPlayKeepalive,
  fetchItem,
  fetchWebPlay,
  playCandidates,
  playItemInWeb,
} from "../api";
import { usePlayItem } from "../components/PlayItem";
import { formatSeasonHeading, sortSeasons } from "../components/episodes/SeasonGrid";
import { formatSize } from "../format";
import styles from "./PlayPage.module.css";

const POLL_MS = 500;
const HIDE_DELAY_MS = 3000;
const SPEEDS = [0.5, 0.75, 1, 1.25, 1.5, 2] as const;
const DIRECT_EXTS = new Set([".mp4", ".m4v", ".webm"]);

type DrawerTab = "eps" | "files" | "tech";

type StageState =
  | { kind: "loading" }
  | { kind: "preparing"; sessionId: string; mode: "direct" | "remux"; note: string; progress: number }
  | { kind: "ready"; session: WebPlay }
  | { kind: "choose"; candidates: PlayCandidate[] }
  | { kind: "error"; message: string };

function baseName(path: string): string {
  return path.split(/[\\/]/).pop() ?? path;
}

function fileExt(path: string): string {
  const name = baseName(path);
  const dot = name.lastIndexOf(".");
  return dot >= 0 ? name.slice(dot).toLowerCase() : "";
}

function isLikelyDirect(path: string): boolean {
  return DIRECT_EXTS.has(fileExt(path));
}

interface SubtitleCue {
  start: number;
  end: number;
  text: string;
}

const VTT_TIME_RE =
  /^(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})\s*-->\s*(?:(\d{2,}):)?(\d{2}):(\d{2})\.(\d{3})/;

function parseVttTime(h: string | undefined, m: string, s: string, ms: string): number {
  return (h ? Number(h) : 0) * 3600 + Number(m) * 60 + Number(s) + Number(ms) / 1000;
}

function parseWebVtt(vtt: string): SubtitleCue[] {
  const lines = vtt.replace(/\r\n/g, "\n").split("\n");
  const cues: SubtitleCue[] = [];
  for (let i = 0; i < lines.length; i += 1) {
    const match = VTT_TIME_RE.exec(lines[i].trim());
    if (!match) continue;
    const start = parseVttTime(match[1], match[2], match[3], match[4]);
    const end = parseVttTime(match[5], match[6], match[7], match[8]);
    const textLines: string[] = [];
    i += 1;
    while (i < lines.length && lines[i].trim() !== "") {
      textLines.push(lines[i].replace(/<[^>]+>/g, ""));
      i += 1;
    }
    const text = textLines.join("\n").trim();
    if (text) {
      cues.push({ start, end, text });
    }
  }
  return cues;
}

function formatVideoTime(sec: number): string {
  if (!Number.isFinite(sec) || sec < 0) {
    return "00:00";
  }
  const total = Math.floor(sec);
  const hours = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const mm = String(mins).padStart(2, "0");
  const ss = String(secs).padStart(2, "0");
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

function fieldText(detail: ItemDetail, key: string): string | null {
  for (const section of detail.sections) {
    for (const field of section.fields) {
      if (field.key === key && typeof field.value === "string" && field.value.trim() !== "") {
        return field.value.trim();
      }
    }
  }
  return null;
}

function fieldNumber(detail: ItemDetail, key: string): number | null {
  for (const section of detail.sections) {
    for (const field of section.fields) {
      if (field.key === key && typeof field.value === "number" && Number.isFinite(field.value)) {
        return field.value;
      }
    }
  }
  return null;
}

function isFfmpegError(message: string): boolean {
  return /ffmpeg/i.test(message);
}

// 独立沉浸影院播放页 /play/:itemId（可选 ?file_id=）：
// 直连原样播，换容器轮询进度后交由 hls.js；离开页面或切换集/版本时自动关闭后端会话。
export function PlayPage() {
  const params = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const itemId = Number(params.itemId);
  const validItemId = Number.isInteger(itemId) && itemId > 0;
  const requestedFileId = searchParams.get("file_id") ?? searchParams.get("file");
  const parsedFileId =
    requestedFileId !== null && /^\d+$/.test(requestedFileId) ? Number(requestedFileId) : undefined;

  const detail = useQuery({
    queryKey: ["item", itemId],
    queryFn: () => fetchItem(itemId),
    enabled: validItemId,
  });

  const showId = detail.data?.kind === "episode" ? detail.data.show?.id ?? null : null;
  const showDetail = useQuery({
    queryKey: ["item", showId],
    queryFn: () => fetchItem(showId as number),
    enabled: showId !== null,
  });

  const localPlayer = usePlayItem();
  const videoFiles = useMemo(
    () => (detail.data?.files ?? []).filter((file) => file.file_kind === "video"),
    [detail.data],
  );
  // 多版本时没传 file_id 默认选第一个视频，抽屉「版本」页可随时切换。
  const activeFileId = parsedFileId ?? videoFiles[0]?.id;
  const activeFile = videoFiles.find((file) => file.id === activeFileId) ?? null;

  const seasons = useMemo(
    () => sortSeasons(showDetail.data?.seasons ?? []),
    [showDetail.data?.seasons],
  );
  const isEpisode = detail.data?.kind === "episode" && seasons.length > 0;
  const initialSeasonId = detail.data?.season?.id ?? seasons[0]?.id ?? null;
  const [selectedSeasonId, setSelectedSeasonId] = useState<number | null>(null);
  const currentSeasonId = selectedSeasonId ?? initialSeasonId;
  const currentSeason = seasons.find((s) => s.id === currentSeasonId) ?? seasons[0] ?? null;

  // 切到新剧集时重置手动选中的季，跟随新集所在季。
  useEffect(() => {
    setSelectedSeasonId(null);
  }, [itemId]);

  // 下一集：先找当前季紧随其后的可播集，若已是本季末集则找下一季第一集可播集。
  const nextEpisode: EpisodeInfo | null = useMemo(() => {
    if (detail.data?.kind !== "episode" || seasons.length === 0) {
      return null;
    }
    const ownSeasonIndex = seasons.findIndex((s) => s.episodes.some((ep) => ep.id === itemId));
    if (ownSeasonIndex < 0) {
      return null;
    }
    const ownSeason = seasons[ownSeasonIndex];
    const epIndex = ownSeason.episodes.findIndex((ep) => ep.id === itemId);
    const inSame = ownSeason.episodes.slice(epIndex + 1).find((ep) => ep.playable);
    if (inSame !== undefined) {
      return inSame;
    }
    for (let i = ownSeasonIndex + 1; i < seasons.length; i += 1) {
      const first = seasons[i].episodes.find((ep) => ep.playable);
      if (first !== undefined) {
        return first;
      }
    }
    return null;
  }, [detail.data?.kind, seasons, itemId]);

  const [stage, setStage] = useState<StageState>({ kind: "loading" });
  const [playerError, setPlayerError] = useState<string | null>(null);
  const cinemaRef = useRef<HTMLDivElement>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const jassubRef = useRef<JASSUB | null>(null);
  const assCompleteRef = useRef<boolean>(false);
  const streamOffsetRef = useRef<number>(0);
  const scrubberRef = useRef<HTMLDivElement>(null);

  // 播控状态
  const [playing, setPlaying] = useState(false);
  const [currentTime, setCurrentTime] = useState(0);
  const [streamOffset, setStreamOffset] = useState(0);
  const [duration, setDuration] = useState(0);
  const [bufferedPct, setBufferedPct] = useState(0);
  const [volume, setVolume] = useState(1);
  const [muted, setMuted] = useState(false);
  const [playbackRate, setPlaybackRate] = useState(1);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [controlsHidden, setControlsHidden] = useState(false);

  // 字幕状态
  const [activeSubId, setActiveSubId] = useState<string | null>(null);
  const [subMenuOpen, setSubMenuOpen] = useState(false);
  const [subCues, setSubCues] = useState<SubtitleCue[]>([]);

  // 抽屉与浮层状态
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerTab, setDrawerTab] = useState<DrawerTab>("eps");
  const [speedMenuOpen, setSpeedMenuOpen] = useState(false);
  const [kbdOpen, setKbdOpen] = useState(false);
  const [dockHidden, setDockHidden] = useState(false);

  // 进度条拖拽与悬停预览
  const [draggingScrub, setDraggingScrub] = useState(false);
  const [hoverPct, setHoverPct] = useState(0);
  const [hoverTime, setHoverTime] = useState(0);

  // 中央轻触播放/暂停反馈
  const [pulse, setPulse] = useState<{ visible: boolean; playing: boolean }>({
    visible: false,
    playing: true,
  });
  const pulseTimerRef = useRef<number | null>(null);
  const hideTimerRef = useRef<number | null>(null);

  // 电影单片没有选集，自动切到「版本」Tab。
  useEffect(() => {
    if (!isEpisode && drawerTab === "eps") {
      setDrawerTab("files");
    }
  }, [isEpisode, drawerTab]);

  // 建播放会话、轮询换容器进度、卸载或切换时关闭旧会话。
  useEffect(() => {
    if (!validItemId || detail.isPending || detail.isError) {
      return undefined;
    }
    let cancelled = false;
    let sessionId: string | null = null;
    let timer: number | null = null;
    setStage({ kind: "loading" });
    setPlayerError(null);
    setPlaying(false);
    setCurrentTime(0);
    setStreamOffset(0);
    setDuration(0);
    setBufferedPct(0);
    setActiveSubId(null);

    const stopTimer = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
    };

    const handlePageHide = () => {
      if (sessionId !== null) {
        const sid = sessionId;
        sessionId = null;
        closeWebPlayKeepalive(sid);
      }
    };
    window.addEventListener("pagehide", handlePageHide);
    window.addEventListener("beforeunload", handlePageHide);

    void (async () => {
      try {
        const created = await playItemInWeb(
          itemId,
          activeFileId === undefined ? {} : { file_id: activeFileId },
        );
        if (cancelled) {
          void closeWebPlay(created.session_id).catch(() => undefined);
          return;
        }
        sessionId = created.session_id;
        if (created.state === "failed") {
          setStage({
            kind: "error",
            message: created.error ?? "换容器失败，请用本机播放器打开",
          });
          return;
        }
        if (created.state === "ready") {
          if (created.duration !== null && created.duration > 0) {
            setDuration(created.duration);
          }
          const externalSubs = created.subtitles.filter((s) => s.source === "external");
          const pickSub = (list: typeof created.subtitles) =>
            list.find((s) => /简|chs|sc|zh|chi|zho/i.test(`${s.label} ${s.language}`)) ??
            list.find((s) => s.default) ??
            list[0] ??
            null;
          const preferredSub = pickSub(externalSubs) ?? pickSub(created.subtitles);
          setActiveSubId(preferredSub ? preferredSub.id : null);
          setStage({ kind: "ready", session: created });
          return;
        }
        setStage({
          kind: "preparing",
          sessionId: created.session_id,
          mode: created.mode,
          note: created.note,
          progress: 0,
        });
        const pollOnce = async () => {
          if (cancelled || sessionId === null) {
            return;
          }
          try {
            const status = await fetchWebPlay(sessionId);
            if (cancelled) {
              return;
            }
            if (status.state === "ready") {
              stopTimer();
              setStage({ kind: "ready", session: { ...created, state: "ready" } });
            } else if (status.state === "failed") {
              stopTimer();
              setStage({
                kind: "error",
                message: status.error ?? "换容器失败，请用本机播放器打开",
              });
            } else {
              setStage({
                kind: "preparing",
                sessionId,
                mode: created.mode,
                note: created.note,
                progress: status.progress,
              });
              timer = window.setTimeout(() => void pollOnce(), POLL_MS);
            }
          } catch (error) {
            stopTimer();
            if (!cancelled) {
              setStage({
                kind: "error",
                message: error instanceof Error ? error.message : "读不到播放状态",
              });
            }
          }
        };
        timer = window.setTimeout(() => void pollOnce(), POLL_MS);
      } catch (error) {
        if (cancelled) {
          return;
        }
        const candidates = playCandidates(error);
        if (candidates !== null && candidates.length > 0) {
          setStage({ kind: "choose", candidates });
          return;
        }
        setStage({
          kind: "error",
          message: error instanceof Error ? error.message : "网页播放打不开，请用本机播放器",
        });
      }
    })();

    return () => {
      cancelled = true;
      stopTimer();
      window.removeEventListener("pagehide", handlePageHide);
      window.removeEventListener("beforeunload", handlePageHide);
      if (sessionId !== null) {
        void closeWebPlay(sessionId).catch(() => undefined);
      }
    };
  }, [validItemId, itemId, activeFileId, detail.isPending, detail.isError]);

  const readySession = stage.kind === "ready" ? stage.session : null;

  // 挂载直连视频源或实时 fMP4 管道流（或旧 HLS 源）。
  useEffect(() => {
    const video = videoRef.current;
    if (video === null || readySession === null) {
      return undefined;
    }
    setPlayerError(null);
    if (readySession.mode === "direct" || !readySession.url.endsWith(".m3u8")) {
      const nextUrl =
        readySession.mode === "remux" && streamOffset > 0.05
          ? `${readySession.url}?start=${streamOffset.toFixed(2)}`
          : readySession.url;
      video.src = nextUrl;
      void video.play().catch(() => undefined);
      return () => {
        video.pause();
        video.removeAttribute("src");
        video.load();
      };
    }
    if (Hls.isSupported()) {
      const hls = new Hls({ startPosition: 0 });
      hls.loadSource(readySession.url);
      hls.attachMedia(video);
      hls.on(Hls.Events.MANIFEST_PARSED, () => {
        void video.play().catch(() => undefined);
      });
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (data.fatal) {
          hls.destroy();
          setPlayerError("播放失败：这个文件的编码浏览器解不了，请改用本机播放器");
        }
      });
      return () => {
        video.pause();
        hls.destroy();
      };
    }
    if (video.canPlayType("application/vnd.apple.mpegurl") !== "") {
      video.src = readySession.url;
      void video.play().catch(() => undefined);
      return () => {
        video.pause();
        video.removeAttribute("src");
        video.load();
      };
    }
    setPlayerError("这个浏览器不支持 MSE，请用 Edge 或 Chrome，或者改用本机播放器");
    return undefined;
  }, [readySession, streamOffset]);

  // 监听全屏状态变化。
  useEffect(() => {
    const onFsChange = () => {
      setIsFullscreen(Boolean(document.fullscreenElement));
    };
    document.addEventListener("fullscreenchange", onFsChange);
    return () => document.removeEventListener("fullscreenchange", onFsChange);
  }, []);

  // 点击页面空白处关闭倍速与字幕菜单。
  useEffect(() => {
    if (!speedMenuOpen && !subMenuOpen) {
      return undefined;
    }
    const close = () => {
      setSpeedMenuOpen(false);
      setSubMenuOpen(false);
    };
    window.addEventListener("click", close);
    return () => window.removeEventListener("click", close);
  }, [speedMenuOpen, subMenuOpen]);

  const errorMessage = detail.isError
    ? detail.error.message
    : !validItemId
      ? "条目编号无效"
      : playerError ?? (stage.kind === "error" ? stage.message : null);

  const isOverlayState =
    errorMessage !== null ||
    stage.kind === "loading" ||
    stage.kind === "preparing" ||
    stage.kind === "choose";

  const canAutoHideDock =
    playing && !drawerOpen && !speedMenuOpen && !subMenuOpen && !kbdOpen && !isOverlayState && !draggingScrub;

  // 鼠标静止自动隐藏播控。
  const scheduleHide = useCallback(() => {
    if (hideTimerRef.current !== null) {
      window.clearTimeout(hideTimerRef.current);
      hideTimerRef.current = null;
    }
    setControlsHidden(false);
    if (playing && !drawerOpen && !speedMenuOpen && !subMenuOpen && !kbdOpen && !isOverlayState) {
      hideTimerRef.current = window.setTimeout(() => {
        setControlsHidden(true);
      }, HIDE_DELAY_MS);
    }
  }, [playing, drawerOpen, speedMenuOpen, subMenuOpen, kbdOpen, isOverlayState]);

  // 暂停或打开任何菜单/抽屉/拖动进度条时强制显示底部播控岛。
  useEffect(() => {
    if (!canAutoHideDock) {
      setDockHidden(false);
    }
  }, [canAutoHideDock]);

  // 鼠标挪到画面上方位置时立刻隐藏底部进度条，不等待 3 秒超时；移回底部 26% 热区时立即显示。
  const handleStagePointerMove = useCallback(
    (event: ReactPointerEvent<HTMLDivElement>) => {
      scheduleHide();
      if (!canAutoHideDock) {
        setDockHidden(false);
        return;
      }
      const rect = cinemaRef.current?.getBoundingClientRect();
      if (!rect || rect.height <= 0) {
        return;
      }
      const relY = (event.clientY - rect.top) / rect.height;
      setDockHidden(relY < 0.74);
    },
    [scheduleHide, canAutoHideDock],
  );

  const handleStagePointerLeave = useCallback(() => {
    if (canAutoHideDock) {
      setDockHidden(true);
    }
  }, [canAutoHideDock]);

  useEffect(() => {
    scheduleHide();
    return () => {
      if (hideTimerRef.current !== null) {
        window.clearTimeout(hideTimerRef.current);
      }
    };
  }, [scheduleHide]);

  const flashPulse = useCallback((nextPlaying: boolean) => {
    setPulse({ visible: true, playing: nextPlaying });
    if (pulseTimerRef.current !== null) {
      window.clearTimeout(pulseTimerRef.current);
    }
    pulseTimerRef.current = window.setTimeout(() => {
      setPulse((prev) => ({ ...prev, visible: false }));
    }, 480);
  }, []);

  const togglePlay = useCallback(() => {
    const video = videoRef.current;
    if (video === null || isOverlayState) {
      return;
    }
    if (video.paused) {
      void video.play().catch(() => undefined);
      flashPulse(true);
    } else {
      video.pause();
      flashPulse(false);
    }
  }, [isOverlayState, flashPulse]);

  const totalDuration =
    readySession !== null && readySession.duration !== null && readySession.duration > 0
      ? readySession.duration
      : duration;

  const seekBy = useCallback(
    (deltaSec: number) => {
      const video = videoRef.current;
      if (video === null) {
        return;
      }
      const max = totalDuration > 0 ? totalDuration : Infinity;
      const target = Math.max(0, Math.min(max, streamOffset + video.currentTime + deltaSec));
      if (readySession !== null && readySession.mode === "remux") {
        setCurrentTime(0);
        setStreamOffset(target);
      } else {
        video.currentTime = target;
      }
    },
    [readySession, streamOffset, totalDuration],
  );

  const seekToRatio = useCallback(
    (ratio: number) => {
      const video = videoRef.current;
      if (video === null || totalDuration <= 0) {
        return;
      }
      const clamped = Math.max(0, Math.min(1, ratio));
      const target = clamped * totalDuration;
      if (readySession !== null && readySession.mode === "remux") {
        setCurrentTime(0);
        setStreamOffset(target);
      } else {
        video.currentTime = target;
        setCurrentTime(target);
      }
    },
    [readySession, totalDuration],
  );

  const adjustVolume = useCallback((nextVolume: number) => {
    const video = videoRef.current;
    const clamped = Math.max(0, Math.min(1, nextVolume));
    if (video !== null) {
      video.volume = clamped;
      video.muted = clamped === 0;
    }
    setVolume(clamped);
    setMuted(clamped === 0);
  }, []);

  const toggleMute = useCallback(() => {
    const video = videoRef.current;
    if (video === null) {
      return;
    }
    if (video.muted || video.volume === 0) {
      const restored = volume > 0 ? volume : 0.8;
      video.muted = false;
      video.volume = restored;
      setMuted(false);
      setVolume(restored);
    } else {
      video.muted = true;
      setMuted(true);
    }
  }, [volume]);

  const applySpeed = useCallback((rate: number) => {
    const video = videoRef.current;
    if (video !== null) {
      video.playbackRate = rate;
    }
    setPlaybackRate(rate);
    setSpeedMenuOpen(false);
  }, []);

  const toggleFullscreen = useCallback(() => {
    const root = cinemaRef.current;
    if (root === null) {
      return;
    }
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => undefined);
    } else {
      void root.requestFullscreen().catch(() => undefined);
    }
  }, []);

  // 键盘快捷键
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) {
        return;
      }
      const target = event.target as HTMLElement | null;
      if (
        target !== null &&
        ((target.tagName === "INPUT" &&
          (target as HTMLInputElement).type !== "range" &&
          (target as HTMLInputElement).type !== "button") ||
          target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT" ||
          target.isContentEditable)
      ) {
        return;
      }
      if (localPlayer.chooser !== null) {
        return;
      }
      scheduleHide();
      if (event.key === " ") {
        event.preventDefault();
        togglePlay();
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        seekBy(-10);
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        seekBy(10);
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        adjustVolume((muted ? 0 : volume) + 0.1);
      } else if (event.key === "ArrowDown") {
        event.preventDefault();
        adjustVolume((muted ? 0 : volume) - 0.1);
      } else if (event.key.toLowerCase() === "m") {
        toggleMute();
      } else if (event.key.toLowerCase() === "e") {
        setDrawerOpen((open) => !open);
      } else if (event.key.toLowerCase() === "f") {
        toggleFullscreen();
      } else if (event.key === "Escape") {
        setSpeedMenuOpen(false);
        setKbdOpen(false);
        setDrawerOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [
    localPlayer.chooser,
    scheduleHide,
    togglePlay,
    seekBy,
    adjustVolume,
    muted,
    volume,
    toggleMute,
    toggleFullscreen,
  ]);

  // 进度条拖拽与悬停
  const ratioFromClientX = (clientX: number): number => {
    const el = scrubberRef.current;
    if (el === null) {
      return 0;
    }
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0) {
      return 0;
    }
    return Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
  };

  const handleScrubPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    setDraggingScrub(true);
    const ratio = ratioFromClientX(event.clientX);
    setHoverPct(ratio * 100);
    setHoverTime(ratio * totalDuration);
    if (readySession === null || readySession.mode === "direct") {
      seekToRatio(ratio);
    }
  };

  const handleScrubPointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const ratio = ratioFromClientX(event.clientX);
    setHoverPct(ratio * 100);
    setHoverTime(ratio * totalDuration);
    if (draggingScrub && (readySession === null || readySession.mode === "direct")) {
      seekToRatio(ratio);
    }
  };

  const handleScrubPointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (draggingScrub) {
      const ratio = ratioFromClientX(event.clientX);
      setDraggingScrub(false);
      if (event.currentTarget.hasPointerCapture(event.pointerId)) {
        event.currentTarget.releasePointerCapture(event.pointerId);
      }
      if (readySession !== null && readySession.mode === "remux") {
        seekToRatio(ratio);
      }
    }
  };

  const openLocalPlayer = () => {
    if (detail.data !== undefined) {
      localPlayer.play(itemId, detail.data.title);
    }
  };

  const switchVersion = (fileId: number) => {
    setSearchParams({ file_id: String(fileId) }, { replace: true });
  };

  // 页面元信息
  const backTo =
    detail.data?.kind === "episode" && detail.data.show !== null
      ? `/items/${detail.data.show.id}`
      : validItemId
        ? `/items/${itemId}`
        : "/libraries";

  const topTitle =
    detail.data === undefined
      ? "正在载入…"
      : detail.data.show !== null
        ? `${detail.data.show.title} · ${detail.data.position ?? ""} ${detail.data.title}`.replace(
            /\s+/g,
            " ",
          )
        : detail.data.title;

  const overview = detail.data !== undefined ? fieldText(detail.data, "overview") : null;
  const releaseDate =
    detail.data !== undefined
      ? fieldText(detail.data, "air_date") ?? fieldText(detail.data, "release_date")
      : null;
  const runtimeMin = detail.data !== undefined ? fieldNumber(detail.data, "runtime") : null;

  const topSub = useMemo(() => {
    if (detail.data === undefined) {
      return "";
    }
    const parts: string[] = [];
    if (detail.data.season !== null) {
      parts.push(detail.data.season.title);
    } else if (detail.data.library_name) {
      parts.push(detail.data.library_name);
    }
    if (releaseDate !== null) {
      parts.push(releaseDate);
    } else if (detail.data.year !== null) {
      parts.push(String(detail.data.year));
    }
    if (runtimeMin !== null && runtimeMin > 0) {
      parts.push(`${runtimeMin} 分钟`);
    }
    return parts.join(" · ");
  }, [detail.data, releaseDate, runtimeMin]);

  const backdropUrl =
    detail.data?.fanart_url ??
    detail.data?.poster_url ??
    detail.data?.show?.poster_url ??
    null;

  const drawerPosterUrl =
    detail.data?.show?.poster_url ?? detail.data?.poster_url ?? null;

  const drawerShowTitle =
    detail.data?.show?.title ?? detail.data?.title ?? "正在载入…";

  const drawerShowSub = isEpisode && currentSeason !== null
    ? `${formatSeasonHeading(currentSeason)} · 共 ${currentSeason.episode_count} 集`
    : `${detail.data?.year !== null && detail.data?.year !== undefined ? `${detail.data.year} · ` : ""}${videoFiles.length} 个本地版本`;

  // 顶部状态胶囊文案与指示灯
  const streamIndicator = useMemo(() => {
    if (errorMessage !== null) {
      if (isFfmpegError(errorMessage)) {
        return { dotClass: styles.dotWarn, text: "未配置 ffmpeg" };
      }
      return { dotClass: styles.dotError, text: "网页播不了" };
    }
    if (stage.kind === "preparing") {
      const pct = Math.round(stage.progress * 100);
      return { dotClass: styles.dotRemux, text: `换容器 · ${pct}%` };
    }
    if (stage.kind === "loading") {
      return { dotClass: styles.dotRemux, text: "正在准备…" };
    }
    if (stage.kind === "choose") {
      return { dotClass: styles.dotWarn, text: "请选择版本" };
    }
    if (stage.kind !== "ready") {
      return { dotClass: styles.dotError, text: "网页播不了" };
    }
    const ext = activeFile !== null ? fileExt(activeFile.path).replace(".", "").toUpperCase() : "";
    if (stage.session.mode === "direct") {
      return { dotClass: "", text: ext ? `直连 · ${ext}` : "直连" };
    }
    return {
      dotClass: styles.dotRemux,
      text: stage.session.note || "换容器",
    };
  }, [errorMessage, stage, activeFile]);

  const displayTime = draggingScrub && readySession?.mode === "remux" ? hoverTime : streamOffset + currentTime;
  const progressPct =
    totalDuration > 0 ? Math.max(0, Math.min(100, (displayTime / totalDuration) * 100)) : 0;
  const remainingSec = totalDuration > 0 ? Math.max(0, totalDuration - displayTime) : 0;
  const effectiveVol = muted ? 0 : Math.round(volume * 100);
  const remuxPct = stage.kind === "preparing" ? Math.max(0, Math.min(100, Math.round(stage.progress * 100))) : 0;
  const subtitles = readySession?.subtitles ?? [];
  const activeSub = subtitles.find((s) => s.id === activeSubId) ?? null;
  const isAssSub = activeSub?.format === "ass";
  const activeVttUrl =
    readySession !== null && activeSub !== null && !isAssSub
      ? `/api/playback/sessions/${readySession.session_id}/subtitles/${activeSub.id}.vtt`
      : null;
  const activeAssUrl =
    readySession !== null && activeSub !== null && isAssSub
      ? `/api/playback/sessions/${readySession.session_id}/subtitles/${activeSub.id}.ass`
      : null;

  // 同步最新的起跳偏移给正在运行的 jassub 实例；如果内嵌 ASS 尚未完整提取完，按新起跳点秒拉窗口热替换。
  useEffect(() => {
    streamOffsetRef.current = streamOffset;
    const instance = jassubRef.current;
    if (instance === null) {
      return;
    }
    instance.timeOffset = streamOffset;
    if (activeAssUrl !== null && !assCompleteRef.current) {
      let cancelled = false;
      void fetch(`${activeAssUrl}?start=${Math.floor(streamOffset)}`)
        .then(async (res) => {
          if (!res.ok) return null;
          const complete = res.headers.get("X-Subtitle-Complete") === "1";
          const text = await res.text();
          return { text, complete };
        })
        .then(async (data) => {
          if (cancelled || data === null || jassubRef.current !== instance) return;
          assCompleteRef.current = data.complete;
          await instance.ready;
          if (!cancelled && jassubRef.current === instance) {
            await instance.renderer.setTrack(data.text);
          }
        })
        .catch(() => undefined);
      return () => {
        cancelled = true;
      };
    }
    return undefined;
  }, [streamOffset, activeAssUrl]);

  // 仅在选中 ASS/SSA 字幕时按需懒加载 jassub (libass WASM)，内嵌字幕走“极速首窗 + 后台全量热替换”。
  const fallbackFontFamily = readySession?.fallback_font_family ?? null;
  useEffect(() => {
    const video = videoRef.current;
    if (video === null || activeAssUrl === null) {
      return undefined;
    }
    let cancelled = false;
    let instance: JASSUB | null = null;
    let pollTimer: number | null = null;
    assCompleteRef.current = false;

    const loadAssWindow = async (startSec: number) => {
      const res = await fetch(`${activeAssUrl}?start=${Math.floor(Math.max(0, startSec))}`);
      if (!res.ok) {
        throw new Error(`ASS 字幕拉取失败 (${res.status})`);
      }
      const complete = res.headers.get("X-Subtitle-Complete") === "1";
      const text = await res.text();
      return { text, complete };
    };

    const scheduleFullCheck = () => {
      if (cancelled || assCompleteRef.current) return;
      pollTimer = window.setTimeout(() => {
        if (cancelled || assCompleteRef.current || instance === null) return;
        const pos = streamOffsetRef.current + (videoRef.current?.currentTime ?? 0);
        void loadAssWindow(pos)
          .then(async ({ text, complete }) => {
            if (cancelled || instance === null) return;
            assCompleteRef.current = complete;
            await instance.ready;
            if (!cancelled && jassubRef.current === instance) {
              await instance.renderer.setTrack(text);
            }
            if (!complete) {
              scheduleFullCheck();
            }
          })
          .catch(() => {
            if (!cancelled) scheduleFullCheck();
          });
      }, 6000);
    };

    void Promise.all([import("jassub"), loadAssWindow(streamOffsetRef.current)])
      .then(([{ default: JassubCtor }, { text, complete }]) => {
        if (cancelled) {
          return;
        }
        assCompleteRef.current = complete;
        instance = new JassubCtor({
          video,
          subContent: text,
          timeOffset: streamOffsetRef.current,
          ...(fallbackFontFamily
            ? {
                fonts: ["/api/playback/fallback-font"],
                defaultFont: fallbackFontFamily,
              }
            : {}),
          queryFonts: "local",
        });
        jassubRef.current = instance;
        if (!complete) {
          scheduleFullCheck();
        }
      })
      .catch((error) => {
        console.error("初始化 ASS 字幕渲染器失败:", error);
      });

    return () => {
      cancelled = true;
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
      }
      if (instance !== null) {
        if (jassubRef.current === instance) {
          jassubRef.current = null;
        }
        void instance.destroy().catch(() => undefined);
      }
    };
  }, [activeAssUrl, fallbackFontFamily]);

  // 拉取 WebVTT 并解析成时间轴字幕（供 SRT/VTT/mov_text 使用；内嵌字幕同样支持首窗秒出 + 后台全量替换）。
  useEffect(() => {
    if (activeVttUrl === null) {
      setSubCues([]);
      return;
    }
    let cancelled = false;
    let pollTimer: number | null = null;
    setSubCues([]);

    const loadVtt = () => {
      const pos = streamOffsetRef.current + (videoRef.current?.currentTime ?? 0);
      void fetch(`${activeVttUrl}?start=${Math.floor(Math.max(0, pos))}`)
        .then(async (res) => {
          if (!res.ok) return null;
          const complete = res.headers.get("X-Subtitle-Complete") === "1";
          const text = await res.text();
          return { text, complete };
        })
        .then((data) => {
          if (cancelled || data === null) return;
          setSubCues(data.text ? parseWebVtt(data.text) : []);
          if (!data.complete) {
            pollTimer = window.setTimeout(loadVtt, 6000);
          }
        })
        .catch(() => {
          if (!cancelled) {
            setSubCues([]);
          }
        });
    };
    loadVtt();

    return () => {
      cancelled = true;
      if (pollTimer !== null) {
        window.clearTimeout(pollTimer);
      }
    };
  }, [activeVttUrl, streamOffset]);

  const activeCueTexts = useMemo(() => {
    if (subCues.length === 0 || isOverlayState) {
      return [];
    }
    const now = streamOffset + currentTime;
    return subCues.filter((c) => now >= c.start && now <= c.end).map((c) => c.text);
  }, [subCues, isOverlayState, streamOffset, currentTime]);

  return (
    <div
      ref={cinemaRef}
      className={[
        styles.cinema,
        drawerOpen ? styles.drawerOpen : "",
        controlsHidden ? styles.controlsHidden : "",
        dockHidden ? styles.dockHidden : "",
        isOverlayState ? styles.isOverlayState : "",
      ]
        .filter(Boolean)
        .join(" ")}
      onPointerMove={handleStagePointerMove}
      onPointerLeave={handleStagePointerLeave}
    >
      {/* 视频舞台 */}
      <div
        className={styles.stageMedia}
        onClick={() => {
          if (!isOverlayState) {
            togglePlay();
          }
        }}
        onDoubleClick={() => {
          if (!isOverlayState) {
            toggleFullscreen();
          }
        }}
      >
        {backdropUrl !== null && isOverlayState && (
          <img className={styles.stageBackdrop} src={backdropUrl} alt="" aria-hidden="true" />
        )}
        {readySession !== null && (
          <video
            ref={videoRef}
            className={styles.video}
            playsInline
            onPlay={() => setPlaying(true)}
            onPause={() => setPlaying(false)}
            onLoadedMetadata={(event) => {
              const el = event.currentTarget;
              if (Number.isFinite(el.duration)) {
                setDuration(el.duration);
              }
              el.playbackRate = playbackRate;
              el.volume = volume;
              el.muted = muted;
            }}
            onDurationChange={(event) => {
              if (Number.isFinite(event.currentTarget.duration)) {
                setDuration(event.currentTarget.duration);
              }
            }}
            onTimeUpdate={(event) => {
              if (!draggingScrub) {
                setCurrentTime(event.currentTarget.currentTime);
              }
            }}
            onProgress={(event) => {
              const el = event.currentTarget;
              if (el.duration > 0 && el.buffered.length > 0) {
                const end = el.buffered.end(el.buffered.length - 1);
                setBufferedPct(Math.max(0, Math.min(100, (end / el.duration) * 100)));
              }
            }}
            onVolumeChange={(event) => {
              setVolume(event.currentTarget.volume);
              setMuted(event.currentTarget.muted);
            }}
            onRateChange={(event) => {
              setPlaybackRate(event.currentTarget.playbackRate);
            }}
            onEnded={() => setPlaying(false)}
            onError={() =>
              setPlayerError("播放失败：容器或编码这个浏览器解不了，请改用本机播放器")
            }
          />
        )}
        {activeCueTexts.length > 0 && (
          <div className={styles.subtitleOverlay} aria-live="off">
            {activeCueTexts.map((text, idx) => (
              <div key={idx} className={styles.subtitleLine}>
                {text}
              </div>
            ))}
          </div>
        )}
      </div>

      <div className={styles.vignette} />

      {/* 顶部左右 Clear Glass 双胶囊 */}
      <header className={styles.topChrome}>
        <div className={`${styles.capsule} ${styles.glassClear} ${styles.glassDim}`}>
          <Link to={backTo} className={styles.capsuleBtn} aria-label="返回详情">
            <svg
              width="18"
              height="18"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2.2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="m15 18-6-6 6-6" />
            </svg>
            <span>返回详情</span>
          </Link>
          <div className={styles.pillDivider} />
          <div className={styles.titlePill}>
            <strong title={topTitle}>{topTitle}</strong>
            {topSub !== "" && <span title={topSub}>{topSub}</span>}
          </div>
        </div>

        <div className={`${styles.capsule} ${styles.glassClear} ${styles.glassDim}`}>
          <div className={styles.streamTag}>
            <span className={`${styles.dot} ${streamIndicator.dotClass}`} />
            <span>{streamIndicator.text}</span>
          </div>
          <div className={styles.pillDivider} />
          <button
            className={`${styles.capsuleBtn} ${drawerOpen ? styles.capsuleBtnActive : ""}`}
            type="button"
            aria-expanded={drawerOpen}
            onClick={() => setDrawerOpen((open) => !open)}
          >
            <svg
              width="17"
              height="17"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01" />
            </svg>
            <span>{isEpisode ? "选集与版本" : "版本与码流"}</span>
          </button>
          <button
            className={styles.capsuleBtn}
            type="button"
            disabled={detail.data === undefined || localPlayer.playingId === itemId}
            onClick={openLocalPlayer}
          >
            <svg
              width="17"
              height="17"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              aria-hidden="true"
            >
              <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
              <polyline points="15 3 21 3 21 9" />
              <line x1="10" y1="14" x2="21" y2="3" />
            </svg>
            <span>{localPlayer.playingId === itemId ? "正在打开…" : "本机播放"}</span>
          </button>
        </div>
      </header>

      {/* 中央轻触反馈 & 加载 / 换容器 / 报错 / 多版本选择状态卡 */}
      <div className={styles.centerOverlay}>
        <div
          className={`${styles.pulseBadge} ${styles.glassClear} ${styles.glassDim} ${
            pulse.visible ? styles.pulseBadgeShow : ""
          }`}
          aria-hidden="true"
        >
          {pulse.playing ? (
            <svg width="32" height="32" viewBox="0 0 24 24" fill="currentColor">
              <path d="M8 5l11 7-11 7z" />
            </svg>
          ) : (
            <svg width="32" height="32" viewBox="0 0 24 24" fill="currentColor">
              <rect x="6" y="4" width="4" height="16" rx="1" />
              <rect x="14" y="4" width="4" height="16" rx="1" />
            </svg>
          )}
        </div>

        {/* 加载中 */}
        {errorMessage === null && stage.kind === "loading" && (
          <div className={`${styles.stateCard} ${styles.glass}`}>
            <div className={styles.stateHead}>
              <div className={`${styles.stateIcon} ${styles.stateIconBlue}`}>
                <svg
                  className={styles.spin}
                  width="20"
                  height="20"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
                  <path d="M21 3v5h-5" />
                </svg>
              </div>
              <h2>正在准备播放</h2>
            </div>
            <p>正在检查视频封装与可用播放会话，请稍候…</p>
          </div>
        )}

        {/* 换容器进度态 */}
        {errorMessage === null && stage.kind === "preparing" && (
          <div className={`${styles.stateCard} ${styles.glass}`}>
            <div className={styles.stateHead}>
              <div className={`${styles.stateIcon} ${styles.stateIconBlue}`}>
                <svg
                  className={styles.spin}
                  width="20"
                  height="20"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
                  <path d="M21 3v5h-5" />
                </svg>
              </div>
              <h2>{stage.note || "正在换容器"}</h2>
            </div>
            <p>画面与声音原样复制（-c copy），不做重新编码。首个分片就绪后会自动开始播放。</p>
            <div className={styles.remuxTrack}>
              <div className={styles.remuxFill} style={{ width: `${remuxPct}%` }} />
            </div>
            <div className={`${styles.remuxMeta} ${styles.tnum}`}>
              <span>已完成 {remuxPct}%</span>
              <span>
                {activeFile !== null
                  ? `${fileExt(activeFile.path).replace(".", "").toUpperCase() || "VIDEO"} → fMP4`
                  : "重封装中"}
              </span>
            </div>
            <div className={styles.stateActions}>
              <button className={styles.ghostBtn} type="button" onClick={openLocalPlayer}>
                改用本机播放器
              </button>
            </div>
          </div>
        )}

        {/* 多版本候选态 */}
        {errorMessage === null && stage.kind === "choose" && (
          <div className={`${styles.stateCard} ${styles.glass}`}>
            <div className={styles.stateHead}>
              <div className={`${styles.stateIcon} ${styles.stateIconBlue}`}>
                <svg
                  width="20"
                  height="20"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <rect x="3" y="5" width="18" height="14" rx="2" />
                  <path d="m10 9 5 3-5 3z" />
                </svg>
              </div>
              <h2>选择要播放的版本</h2>
            </div>
            <p>这个条目有多个本地视频文件，请选择一个版本开始播放：</p>
            <div className={styles.listGroup}>
              {stage.candidates.map((candidate) => (
                <button
                  key={candidate.file_id}
                  type="button"
                  className={styles.verCard}
                  disabled={!candidate.exists}
                  onClick={() => switchVersion(candidate.file_id)}
                >
                  <div className={styles.verTop}>
                    <span className={styles.verName}>{candidate.name}</span>
                    <span
                      className={`${styles.verBadge} ${
                        isLikelyDirect(candidate.path) ? "" : styles.verBadgeRemux
                      }`}
                    >
                      {isLikelyDirect(candidate.path) ? "直连" : "换容器"}
                    </span>
                  </div>
                  <div className={styles.verPath}>
                    {candidate.path}
                    {candidate.size !== null ? ` · ${formatSize(candidate.size)}` : ""}
                  </div>
                </button>
              ))}
            </div>
          </div>
        )}

        {/* 报错 / 缺少 ffmpeg 引导态 */}
        {errorMessage !== null &&
          (isFfmpegError(errorMessage) ? (
            <div className={`${styles.stateCard} ${styles.glass}`}>
              <div className={styles.stateHead}>
                <div className={`${styles.stateIcon} ${styles.stateIconOrange}`}>
                  <svg
                    width="20"
                    height="20"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  >
                    <path d="M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.77-3.77a6 6 0 0 1-7.94 7.94l-6.91 6.91a2.12 2.12 0 0 1-3-3l6.91-6.91a6 6 0 0 1 7.94-7.94l-3.76 3.76z" />
                  </svg>
                </div>
                <h2>需要配置 ffmpeg 才能换容器</h2>
              </div>
              <p>{errorMessage}</p>
              <div className={styles.stateActions}>
                <Link to="/settings?section=playback" className={styles.primaryBtn}>
                  前往播放设置
                </Link>
                {detail.data !== undefined && (
                  <button className={styles.ghostBtn} type="button" onClick={openLocalPlayer}>
                    改用本机播放器
                  </button>
                )}
              </div>
            </div>
          ) : (
            <div className={`${styles.stateCard} ${styles.glass}`}>
              <div className={styles.stateHead}>
                <div className={`${styles.stateIcon} ${styles.stateIconRed}`}>
                  <svg
                    width="20"
                    height="20"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  >
                    <circle cx="12" cy="12" r="10" />
                    <line x1="12" y1="8" x2="12" y2="12" />
                    <line x1="12" y1="16" x2="12.01" y2="16" />
                  </svg>
                </div>
                <h2>{detail.isError ? "找不到这个条目" : "网页播不了"}</h2>
              </div>
              <p>{errorMessage}</p>
              <div className={styles.stateActions}>
                {detail.data !== undefined && (
                  <button className={styles.primaryBtn} type="button" onClick={openLocalPlayer}>
                    <svg
                      width="17"
                      height="17"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2.2"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    >
                      <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
                      <polyline points="15 3 21 3 21 9" />
                      <line x1="10" y1="14" x2="21" y2="3" />
                    </svg>
                    <span>改用本机播放器打开</span>
                  </button>
                )}
                {videoFiles.length > 1 && (
                  <button
                    className={styles.ghostBtn}
                    type="button"
                    onClick={() => {
                      setDrawerOpen(true);
                      setDrawerTab("files");
                    }}
                  >
                    切换其他版本
                  </button>
                )}
                <Link to={backTo} className={styles.ghostBtn}>
                  返回详情
                </Link>
              </div>
            </div>
          ))}
      </div>

      {/* 底部悬浮液态玻璃播控岛 */}
      <section
        className={`${styles.bottomDock} ${styles.glassClear} ${styles.glassDim}`}
        aria-label="播放控制"
      >
        <div className={styles.scrubRow}>
          <span className={`${styles.timeLabel} ${styles.tnum}`}>
            {formatVideoTime(displayTime)}
          </span>
          <div
            ref={scrubberRef}
            className={`${styles.scrubber} ${draggingScrub ? styles.scrubberDragging : ""}`}
            role="slider"
            tabIndex={0}
            aria-label="播放进度"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(progressPct)}
            onPointerDown={handleScrubPointerDown}
            onPointerMove={handleScrubPointerMove}
            onPointerUp={handleScrubPointerUp}
            onPointerCancel={handleScrubPointerUp}
          >
            <div className={`${styles.scrubTip} ${styles.tnum}`} style={{ left: `${hoverPct}%` }}>
              {formatVideoTime(hoverTime)}
            </div>
            <div className={styles.scrubberRail}>
              <div className={styles.scrubberBuf} style={{ width: `${bufferedPct}%` }} />
              <div className={styles.scrubberProg} style={{ width: `${progressPct}%` }} />
            </div>
          </div>
          <span className={`${styles.timeLabel} ${styles.timeLabelEnd} ${styles.tnum}`}>
            -{formatVideoTime(remainingSec)}
          </span>
        </div>

        <div className={styles.controlsRow}>
          <div className={styles.ctrlGroup}>
            <button
              className={`${styles.capsuleBtn} ${styles.capsuleBtnIconOnly}`}
              type="button"
              aria-label="快退 10 秒"
              title="快退 10 秒 (←)"
              onClick={() => seekBy(-10)}
            >
              <svg
                width="20"
                height="20"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M3 12a9 9 0 1 0 9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
                <path d="M3 3v5h5" />
              </svg>
            </button>

            <button
              className={styles.playMain}
              type="button"
              aria-label={playing ? "暂停" : "播放"}
              title="播放 / 暂停 (Space)"
              onClick={togglePlay}
            >
              {playing ? (
                <svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor">
                  <rect x="6" y="4" width="4" height="16" rx="1" />
                  <rect x="14" y="4" width="4" height="16" rx="1" />
                </svg>
              ) : (
                <svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor">
                  <path d="M8 5l11 7-11 7z" />
                </svg>
              )}
            </button>

            <button
              className={`${styles.capsuleBtn} ${styles.capsuleBtnIconOnly}`}
              type="button"
              aria-label="快进 10 秒"
              title="快进 10 秒 (→)"
              onClick={() => seekBy(10)}
            >
              <svg
                width="20"
                height="20"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <path d="M21 12a9 9 0 1 1-9-9c2.52 0 4.93 1 6.74 2.74L21 8" />
                <path d="M21 3v5h-5" />
              </svg>
            </button>

            {nextEpisode !== null && (
              <button
                className={styles.capsuleBtn}
                type="button"
                onClick={() => void navigate(`/play/${nextEpisode.id}`)}
              >
                <span>下一集</span>
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M5 12h14m-6-6 6 6-6 6" />
                </svg>
              </button>
            )}
          </div>

          <div className={styles.ctrlGroup}>
            <button
              className={`${styles.capsuleBtn} ${styles.capsuleBtnIconOnly}`}
              type="button"
              aria-label={effectiveVol === 0 ? "取消静音" : "静音"}
              title="静音 (M)"
              onClick={toggleMute}
            >
              {effectiveVol === 0 ? (
                <svg
                  width="19"
                  height="19"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
                  <line x1="23" y1="9" x2="17" y2="15" />
                  <line x1="17" y1="9" x2="23" y2="15" />
                </svg>
              ) : (
                <svg
                  width="19"
                  height="19"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
                  <path d="M15.54 8.46a5 5 0 0 1 0 7.07" />
                  {effectiveVol > 50 && <path d="M19.07 4.93a10 10 0 0 1 0 14.14" />}
                </svg>
              )}
            </button>

            <input
              className={styles.volSlider}
              type="range"
              min={0}
              max={100}
              value={effectiveVol}
              aria-label="音量大小"
              onChange={(event) => adjustVolume(Number(event.currentTarget.value) / 100)}
            />

            {subtitles.length > 0 && (
              <>
                <button
                  className={`${styles.capsuleBtn} ${styles.iconOnly} ${activeSub !== null ? styles.active : ""}`}
                  type="button"
                  aria-label="字幕"
                  aria-haspopup="menu"
                  aria-expanded={subMenuOpen}
                  title={activeSub !== null ? `字幕：${activeSub.label}` : "字幕：已关闭"}
                  onClick={(event) => {
                    event.stopPropagation();
                    setSpeedMenuOpen(false);
                    setSubMenuOpen((open) => !open);
                  }}
                >
                  <svg
                    width="19"
                    height="19"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  >
                    <rect x="2" y="4" width="20" height="16" rx="3" />
                    <path d="M7 15h4M15 15h2M7 11h2M13 11h4" />
                  </svg>
                </button>
                {subMenuOpen && (
                  <div
                    className={`${styles.popover} ${styles.subPopover} ${styles.glassClear} ${styles.glassDim}`}
                    role="menu"
                    onClick={(event) => event.stopPropagation()}
                  >
                    <button
                      type="button"
                      role="menuitemradio"
                      aria-checked={activeSubId === null}
                      onClick={() => {
                        setActiveSubId(null);
                        setSubMenuOpen(false);
                      }}
                    >
                      <span>关闭字幕</span>
                    </button>
                    {subtitles.map((sub) => (
                      <button
                        key={sub.id}
                        type="button"
                        role="menuitemradio"
                        aria-checked={activeSubId === sub.id}
                        onClick={() => {
                          setActiveSubId(sub.id);
                          setSubMenuOpen(false);
                        }}
                      >
                        <span>{sub.label}</span>
                        <span className={styles.subTag}>
                          {sub.source === "external" ? "外挂" : "内嵌"}
                        </span>
                      </button>
                    ))}
                  </div>
                )}
              </>
            )}

            <button
              className={styles.capsuleBtn}
              type="button"
              aria-haspopup="menu"
              aria-expanded={speedMenuOpen}
              onClick={(event) => {
                event.stopPropagation();
                setSubMenuOpen(false);
                setSpeedMenuOpen((open) => !open);
              }}
            >
              {Number.isInteger(playbackRate) ? `${playbackRate}.0x` : `${playbackRate}x`}
            </button>

            {speedMenuOpen && (
              <div
                className={`${styles.popover} ${styles.glassClear} ${styles.glassDim}`}
                role="menu"
                onClick={(event) => event.stopPropagation()}
              >
                {SPEEDS.map((rate) => (
                  <button
                    key={rate}
                    type="button"
                    role="menuitemradio"
                    aria-checked={playbackRate === rate}
                    onClick={() => applySpeed(rate)}
                  >
                    <span>{rate === 1 ? "1.0x" : `${rate}x`}</span>
                    {rate === 1 && <span>正常</span>}
                  </button>
                ))}
              </div>
            )}

            <button
              className={`${styles.capsuleBtn} ${styles.capsuleBtnIconOnly}`}
              type="button"
              aria-label="快捷键"
              title="快捷键"
              onClick={() => setKbdOpen(true)}
            >
              <svg
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
                strokeLinejoin="round"
              >
                <rect x="2" y="4" width="20" height="16" rx="2" />
                <path d="M6 8h.01M10 8h.01M14 8h.01M18 8h.01M8 12h.01M12 12h.01M16 12h.01M7 16h10" />
              </svg>
            </button>

            <button
              className={`${styles.capsuleBtn} ${styles.capsuleBtnIconOnly}`}
              type="button"
              aria-label={isFullscreen ? "退出全屏" : "全屏"}
              title="全屏 (F)"
              onClick={toggleFullscreen}
            >
              {isFullscreen ? (
                <svg
                  width="18"
                  height="18"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M8 3v3a2 2 0 0 1-2 2H3m18 0h-3a2 2 0 0 1-2-2V3m0 18v-3a2 2 0 0 1 2-2h3M3 16h3a2 2 0 0 1 2 2v3" />
                </svg>
              ) : (
                <svg
                  width="18"
                  height="18"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                  strokeLinecap="round"
                  strokeLinejoin="round"
                >
                  <path d="M8 3H5a2 2 0 0 0-2 2v3m18 0V5a2 2 0 0 0-2-2h-3m0 18h3a2 2 0 0 0 2-2v-3M3 16v3a2 2 0 0 0 2 2h3" />
                </svg>
              )}
            </button>
          </div>
        </div>
      </section>

      {/* 右侧 Edge-to-edge Liquid Glass 抽屉 */}
      <aside className={`${styles.drawer} ${styles.glass}`} aria-label="选集与片源">
        {backdropUrl !== null && (
          <div className={styles.bgExtend} aria-hidden="true">
            <img src={backdropUrl} alt="" />
          </div>
        )}
        <div className={styles.drawerHead}>
          <div className={styles.drawerTitleRow}>
            <div className={styles.drawerShow}>
              {drawerPosterUrl !== null ? (
                <img src={drawerPosterUrl} alt={drawerShowTitle} />
              ) : (
                <div className={styles.drawerPosterBlank} aria-hidden="true">
                  M
                </div>
              )}
              <div style={{ minWidth: 0 }}>
                <h3 title={drawerShowTitle}>{drawerShowTitle}</h3>
                <span>{drawerShowSub}</span>
              </div>
            </div>
            <button
              className={styles.iconBtn}
              type="button"
              aria-label="关闭抽屉"
              onClick={() => setDrawerOpen(false)}
            >
              <svg
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2.2"
                strokeLinecap="round"
              >
                <path d="M18 6 6 18M6 6l12 12" />
              </svg>
            </button>
          </div>

          <div className={styles.segmented} role="tablist" aria-label="抽屉分类">
            {isEpisode && (
              <button
                type="button"
                role="tab"
                aria-selected={drawerTab === "eps"}
                onClick={() => setDrawerTab("eps")}
              >
                选集
              </button>
            )}
            <button
              type="button"
              role="tab"
              aria-selected={drawerTab === "files"}
              onClick={() => setDrawerTab("files")}
            >
              版本
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={drawerTab === "tech"}
              onClick={() => setDrawerTab("tech")}
            >
              码流
            </button>
          </div>
        </div>

        <div className={styles.drawerBody}>
          {/* Tab 1: 选集（仅剧集显示） */}
          {isEpisode && drawerTab === "eps" && currentSeason !== null && (
            <>
              {seasons.length > 1 && (
                <div className={styles.segmented} role="tablist" aria-label="切换季">
                  {seasons.map((season) => (
                    <button
                      key={season.id}
                      type="button"
                      role="tab"
                      aria-selected={season.id === currentSeason.id}
                      onClick={() => setSelectedSeasonId(season.id)}
                    >
                      {formatSeasonHeading(season)}
                    </button>
                  ))}
                </div>
              )}
              <div className={styles.listGroup}>
                {currentSeason.episodes.map((ep) => {
                  const active = ep.id === itemId;
                  const metaParts: string[] = [];
                  if (ep.air_date !== null) {
                    metaParts.push(ep.air_date);
                  }
                  if (ep.runtime !== null && ep.runtime !== undefined && ep.runtime > 0) {
                    metaParts.push(`${ep.runtime} 分钟`);
                  }
                  return (
                    <button
                      key={ep.id}
                      className={styles.epCard}
                      type="button"
                      aria-current={active ? "true" : undefined}
                      disabled={!ep.playable}
                      onClick={() => void navigate(`/play/${ep.id}`)}
                    >
                      {ep.still_url !== null ? (
                        <img className={styles.epThumb} src={ep.still_url} alt={ep.title} />
                      ) : (
                        <div className={styles.epThumbBlank}>
                          {ep.number !== null ? `E${String(ep.number).padStart(2, "0")}` : "—"}
                        </div>
                      )}
                      <div className={styles.epMeta}>
                        <strong>
                          {ep.number !== null ? `${ep.number}. ` : ""}
                          {ep.title}
                        </strong>
                        <span>
                          {ep.playable ? metaParts.join(" · ") || "可播放" : "缺视频文件"}
                        </span>
                      </div>
                    </button>
                  );
                })}
              </div>
            </>
          )}

          {/* Tab 2: 片源版本 + 简介 */}
          {drawerTab === "files" && (
            <>
              {overview !== null && (
                <div className={styles.overviewBox}>
                  <strong>
                    {detail.data?.position
                      ? `${detail.data.position} · ${detail.data.title}`
                      : detail.data?.title || "剧情简介"}
                  </strong>
                  <span>{overview}</span>
                </div>
              )}
              <div>
                <div className={styles.sectionTitle}>可选片源版本</div>
                <div className={styles.listGroup}>
                  {videoFiles.length === 0 ? (
                    <div className={styles.kvRow}>
                      <span>状态</span>
                      <span>没有视频文件</span>
                    </div>
                  ) : (
                    videoFiles.map((file) => {
                      const direct = isLikelyDirect(file.path);
                      const active = file.id === activeFileId;
                      return (
                        <button
                          key={file.id}
                          className={styles.verCard}
                          type="button"
                          aria-current={active ? "true" : undefined}
                          onClick={() => switchVersion(file.id)}
                        >
                          <div className={styles.verTop}>
                            <span className={styles.verName} title={baseName(file.path)}>
                              {baseName(file.path)}
                            </span>
                            <span
                              className={`${styles.verBadge} ${
                                direct ? "" : styles.verBadgeRemux
                              }`}
                            >
                              {direct ? "直连" : "换容器"}
                            </span>
                          </div>
                          <div className={styles.verPath}>
                            {file.path}
                            {file.size !== null ? ` · ${formatSize(file.size)}` : ""}
                          </div>
                        </button>
                      );
                    })
                  )}
                </div>
              </div>
            </>
          )}

          {/* Tab 3: 码流与播放策略 */}
          {drawerTab === "tech" && (
            <div className={styles.listGroup}>
              <div className={styles.kvRow}>
                <span>播放策略</span>
                <span>
                  {readySession !== null
                    ? readySession.mode === "direct"
                      ? "直连优先（按字节发送）"
                      : "换容器重封装（-c copy）"
                    : stage.kind === "preparing"
                      ? "正在换容器重封装"
                      : errorMessage !== null
                        ? "网页无法播放"
                        : "准备中"}
                </span>
              </div>
              {readySession !== null && (
                <>
                  <div className={styles.kvRow}>
                    <span>播放插件</span>
                    <span>{readySession.player_name}</span>
                  </div>
                  {readySession.note !== "" && (
                    <div className={styles.kvRow}>
                      <span>说明</span>
                      <span>{readySession.note}</span>
                    </div>
                  )}
                </>
              )}
              {activeFile !== null && (
                <>
                  <div className={styles.kvRow}>
                    <span>封装容器</span>
                    <span>
                      {fileExt(activeFile.path).replace(".", "").toUpperCase() || "未知"}
                    </span>
                  </div>
                  <div className={styles.kvRow}>
                    <span>文件大小</span>
                    <span className={styles.tnum}>{formatSize(activeFile.size)}</span>
                  </div>
                  <div className={styles.kvRow}>
                    <span>本地路径</span>
                    <span className="mo-mono">{activeFile.path}</span>
                  </div>
                </>
              )}
            </div>
          )}
        </div>
      </aside>

      {/* 快捷键说明弹窗 */}
      {kbdOpen && (
        <div
          className={styles.kbdModal}
          role="dialog"
          aria-modal="true"
          aria-label="播放快捷键"
          onClick={(event) => {
            if (event.target === event.currentTarget) {
              setKbdOpen(false);
            }
          }}
        >
          <div className={`${styles.kbdSheet} ${styles.glass}`}>
            <div className={styles.kbdHead}>
              <h3>播放快捷键</h3>
              <button
                className={styles.iconBtn}
                type="button"
                aria-label="关闭"
                onClick={() => setKbdOpen(false)}
              >
                <svg
                  width="18"
                  height="18"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                  strokeLinecap="round"
                >
                  <path d="M18 6 6 18M6 6l12 12" />
                </svg>
              </button>
            </div>
            <div className={styles.kbdGrid}>
              <div className={styles.kbdItem}>
                <span>播放 / 暂停</span>
                <kbd>Space</kbd>
              </div>
              <div className={styles.kbdItem}>
                <span>快退 / 快进 10 秒</span>
                <span>
                  <kbd>←</kbd> <kbd>→</kbd>
                </span>
              </div>
              <div className={styles.kbdItem}>
                <span>调节音量 / 静音</span>
                <span>
                  <kbd>↑</kbd> <kbd>↓</kbd> <kbd>M</kbd>
                </span>
              </div>
              <div className={styles.kbdItem}>
                <span>选集与版本抽屉</span>
                <kbd>E</kbd>
              </div>
              <div className={styles.kbdItem}>
                <span>进入 / 退出全屏</span>
                <kbd>F</kbd>
              </div>
              <div className={styles.kbdItem}>
                <span>关闭抽屉 / 弹窗</span>
                <kbd>Esc</kbd>
              </div>
            </div>
          </div>
        </div>
      )}

      {localPlayer.chooser}
    </div>
  );
}
