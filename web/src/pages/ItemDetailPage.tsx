import {
  ActionIcon,
  Alert,
  Avatar,
  Button,
  Group,
  Loader,
  Menu,
  Modal,
  SimpleGrid,
  Text,
  TextInput,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import {
  type FieldOut,
  type ImageValue,
  type ItemDetail,
  type MovieHit,
  type PersonValue,
  type RatingValue,
  addItemSource,
  dissolveCollection,
  removeCollectionMembers,
  renameCollection,
  arrangeItem,
  fetchItem,
  fetchItemArrangePreview,
  fetchSettings,
  fetchSources,
  rematchItem,
  rematchItemToSource,
  revealMediaFile,
  scrapeItem,
  updateItemFields,
  updateItemLocks,
  updateItemMissing,
} from "../api";
import { ArrangePreviewModal } from "../components/ArrangePreviewModal";
import { DeleteItemModal } from "../components/DeleteItemModal";
import { ExcludeModal } from "../components/ExcludeModal";
import { FieldActions } from "../components/detail/FieldActions";
import { PageBackdrop } from "../components/detail/PageBackdrop";
import { FieldEditModal } from "../components/FieldEditModal";
import { FieldValue } from "../components/FieldValue";
import {
  ImagePickerModal,
  TRANSPARENT_KEYS,
} from "../components/ImagePickerModal";
import { useAgent } from "../components/agent/AgentContext";
import { rematchDraft } from "../components/agent/drafts";
import { usePlayItem } from "../components/PlayItem";
import { CoverModeModal } from "../components/collections/CoverModeModal";
import { CoverCollage } from "../components/CoverCollage";
import { PosterCard } from "../components/PosterCard";
import { SeasonDetailView } from "../components/episodes/SeasonDetailView";
import {
  SeasonGrid,
  formatSeasonHeading,
  sortSeasons,
} from "../components/episodes/SeasonGrid";
import { SourceSearchModal } from "../components/SourceSearchModal";
import { TmdbSearchModal } from "../components/TmdbSearchModal";
import { Pill, ratingText, sourceLabel } from "../components/ui";
import { isPluginType, isSeriesType, useDataTypes } from "../dataTypes";
import { formatSize, formatTime } from "../format";
import {
  IconBack,
  IconCompany,
  IconEdit,
  IconExternal,
  IconFile,
  IconFolder,
  IconGame,
  IconGlobe,
  IconExclude,
  IconImage,
  IconInfo,
  IconLink,
  IconMore,
  IconOrganize,
  IconPlay,
  IconRefresh,
  IconRemove,
  IconScrape,
  IconSparkle,
  IconStar,
  IconSubtitle,
  IconTrash,
  IconVideo,
} from "../icons";
import { useTaskWatcher } from "../useTaskWatcher";
import classes from "./ItemDetailPage.module.css";

function externalLink(
  provider: string,
  id: string,
  kind: string,
  series: boolean,
): string | null {
  if (provider === "tmdb") {
    const path = kind === "collection" ? "collection" : series ? "tv" : "movie";
    return `https://www.themoviedb.org/${path}/${id}`;
  }
  if (provider === "imdb") {
    return `https://www.imdb.com/title/${id}/`;
  }
  if (provider === "bangumi") {
    return `https://bgm.tv/subject/${id}`;
  }
  if (provider === "vndb") {
    return `https://vndb.org/${id}`;
  }
  if (provider === "ymgal") {
    return `https://www.ymgal.games/ga${id}`;
  }
  if (provider === "cngal") {
    return `https://www.cngal.org/entries/index/${id}`;
  }
  return null;
}

// 只列视频、字幕和游戏文件夹；写出的 NFO、图片、演员头像不在这里显示。
const FILE_KIND_LABELS: Record<string, string> = {
  video: "视频",
  subtitle: "字幕",
  game: "游戏文件夹",
};
const FILE_KIND_ICONS: Record<string, ReactNode> = {
  video: <IconVideo size={16} />,
  subtitle: <IconSubtitle size={16} />,
  game: <IconFolder size={16} />,
};

// 概览里放的字段；资料栏不再重复列出。
const OVERVIEW_KEYS = new Set(["overview"]);
const MAIN_CAST_KEYS = ["actors", "cast"];
const CAST_SHOWN = 12;

const TAGS_SHOWN = 8;

function websiteHost(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function companySpan(company: {
  work_count: number;
  year_start: number | null;
  year_end: number | null;
}): string {
  const parts = [`${company.work_count} 部作品`];
  if (company.year_start !== null && company.year_end !== null) {
    parts.push(
      company.year_start === company.year_end
        ? String(company.year_start)
        : `${company.year_start}–${company.year_end}`,
    );
  } else if (company.year_start !== null) {
    parts.push(String(company.year_start));
  }
  return parts.join(" · ");
}

function TagsValue({ tags }: { tags: string[] }) {
  const [all, setAll] = useState(false);
  const shown = all ? tags : tags.slice(0, TAGS_SHOWN);
  return (
    <div className={classes.tags}>
      {shown.map((tag) => (
        <Pill key={tag}>{tag}</Pill>
      ))}
      {tags.length > TAGS_SHOWN && (
        <button
          type="button"
          className={classes.tagsMore}
          onClick={() => setAll(!all)}
        >
          {all ? "收起" : `等 ${tags.length} 个`}
        </button>
      )}
    </div>
  );
}

function isEmpty(value: unknown): boolean {
  return (
    value === null ||
    value === undefined ||
    value === "" ||
    (Array.isArray(value) && value.length === 0)
  );
}

function firstImage(field: FieldOut | undefined): string | null {
  if (field === undefined || !Array.isArray(field.value)) {
    return null;
  }
  return (
    (field.value as ImageValue[]).find((image) => image.url !== null)?.url ??
    null
  );
}

function textValue(fields: Map<string, FieldOut>, key: string): string | null {
  const value = fields.get(key)?.value;
  return typeof value === "string" && value !== "" ? value : null;
}

export function ItemDetailPage() {
  const id = Number(useParams().itemId);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  useEffect(() => {
    window.scrollTo(0, 0);
  }, [id]);
  const item = useQuery({
    queryKey: ["item", id],
    queryFn: () => fetchItem(id),
  });
  const dataTypes = useDataTypes();
  const [editing, setEditing] = useState<FieldOut | null>(null);
  const [rematching, setRematching] = useState(false);
  const [supplementing, setSupplementing] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [arranging, setArranging] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [excluding, setExcluding] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [nameDraft, setNameDraft] = useState("");
  const [covering, setCovering] = useState(false);
  const [dissolving, setDissolving] = useState(false);
  const [pickingRemove, setPickingRemove] = useState(false);
  const [removeIds, setRemoveIds] = useState<number[]>([]);
  const [picking, setPicking] = useState<string | null>(null);
  const [tab, setTab] = useState<string | null>("overview");
  const setDetail = (detail: ItemDetail) => {
    queryClient.setQueryData(["item", id], detail);
    void queryClient.invalidateQueries({
      queryKey: ["wall", detail.library_id],
    });
  };
  const missing = useMutation({
    mutationFn: (value: string | null) =>
      updateItemMissing(id, value === "show" ? true : value === "hide" ? false : null),
    onSuccess: (saved) => {
      setDetail(saved);
      notifications.show({ color: "green", message: "已更新缺少的集怎么显示" });
    },
    onError: (error) => notifications.show({ color: "red", message: error.message }),
  });
  const watcher = useTaskWatcher((task) => {
    setArranging(false);
    void queryClient.invalidateQueries({ queryKey: ["item", id] });
    void queryClient.invalidateQueries({
      queryKey: ["item-arrange-preview", id],
    });
    void queryClient.invalidateQueries({ queryKey: ["wall"] });
    notifications.show(
      task.status === "succeeded"
        ? { color: "green", message: `${task.type_label}完成` }
        : {
            color: "red",
            title: `${task.type_label}失败`,
            message: task.error ?? "任务没有完成",
          },
    );
  });
  const player = usePlayItem();
  const settings = useQuery({ queryKey: ["settings"], queryFn: fetchSettings });
  const hasWebPlayer = Boolean(settings.data?.playback.web_player);
  const scrape = useMutation({
    mutationFn: () => scrapeItem(id, true),
    onSuccess: ({ task_id }) => watcher.watch(task_id),
    onError: (error) =>
      notifications.show({ color: "red", message: error.message }),
  });
  const reveal = useMutation({
    mutationFn: revealMediaFile,
    onError: (error) =>
      notifications.show({ color: "red", message: error.message }),
  });
  const preview = useQuery({
    queryKey: ["item-arrange-preview", id],
    queryFn: () => fetchItemArrangePreview(id),
    enabled: previewing,
    retry: false,
  });
  const arrange = useMutation({
    mutationFn: () => arrangeItem(id),
    onMutate: () => setArranging(true),
    onSuccess: ({ task_id }) => {
      setPreviewing(false);
      watcher.watch(task_id);
      notifications.show({ message: "已开始整理" });
    },
    onError: () => setArranging(false),
  });
  const rematch = useMutation({
    mutationFn: (
      target: { tmdbId: number } | { source: string; externalId: string },
    ) =>
      "tmdbId" in target
        ? rematchItem(id, target.tmdbId)
        : rematchItemToSource(id, target.source, target.externalId),
    onSuccess: ({ task_id }) => {
      setRematching(false);
      watcher.watch(task_id);
      notifications.show({ message: "已换成新的条目，正在刮削" });
    },
  });
  const supplement = useMutation({
    mutationFn: ({
      source,
      externalId,
    }: {
      source: string;
      externalId: string;
    }) => addItemSource(id, source, externalId),
    onSuccess: ({ task_id }) => {
      setSupplementing(false);
      watcher.watch(task_id);
      notifications.show({ message: "已补充来源，正在刮削" });
    },
  });
  const rename = useMutation({
    mutationFn: () => renameCollection(id, nameDraft),
    onSuccess: (saved) => {
      setDetail(saved);
      setRenaming(false);
      notifications.show({ color: "green", message: "已改名" });
    },
    onError: (error) => notifications.show({ color: "red", message: error.message }),
  });
  const dropMembers = useMutation({
    mutationFn: (workIds: number[]) => removeCollectionMembers(id, workIds),
    onSuccess: (saved) => {
      setPickingRemove(false);
      setRemoveIds([]);
      if (saved === null) {
        const libraryId = item.data?.library_id;
        if (libraryId !== undefined) {
          navigate(`/libraries/${libraryId}`);
        }
        return;
      }
      setDetail(saved);
    },
    onError: (error) => notifications.show({ color: "red", message: error.message }),
  });
  const dissolve = useMutation({
    mutationFn: () => dissolveCollection(id),
    onSuccess: ({ library_id }) => navigate(`/libraries/${library_id}`),
    onError: (error) => notifications.show({ color: "red", message: error.message }),
  });
  const agent = useAgent();
  const dataTypeId = item.data?.data_type_id ?? "";
  const pluginType = isPluginType(dataTypes.data, dataTypeId);
  const sources = useQuery({
    queryKey: ["sources", dataTypeId],
    queryFn: () => fetchSources(dataTypeId),
    enabled: pluginType,
  });
  const edit = useMutation({
    mutationFn: ({ key, value }: { key: string; value: unknown }) =>
      updateItemFields(id, { [key]: value }),
    onSuccess: (detail) => {
      setDetail(detail);
      notifications.show({
        color: "green",
        message: `已保存「${editing?.label ?? ""}」并锁定`,
      });
      setEditing(null);
    },
  });
  const locks = useMutation({
    mutationFn: (keys: string[]) => updateItemLocks(id, keys),
    onSuccess: setDetail,
    onError: (error) =>
      notifications.show({ color: "red", message: error.message }),
  });

  if (item.isPending) {
    return <Loader size="sm" />;
  }
  if (item.isError) {
    return (
      <Alert color="red" title="读不到条目">
        {item.error.message}
      </Alert>
    );
  }
  const detail = item.data;
  const series = isSeriesType(dataTypes.data, detail.data_type_id);
  const missingChoice =
    detail.show_missing_episodes === true
      ? "show"
      : detail.show_missing_episodes === false
        ? "hide"
        : "inherit";
  const allFields = detail.sections.flatMap((section) => section.fields);
  const byKey = new Map(allFields.map((field) => [field.key, field]));
  const lockedKeys = allFields
    .filter((field) => field.locked)
    .map((field) => field.key);
  const originalTitle = textValue(byKey, "original_title");
  const toggleLock = (field: FieldOut) =>
    locks.mutate(
      field.locked
        ? lockedKeys.filter((key) => key !== field.key)
        : [...lockedKeys, field.key],
    );
  const startEdit = (field: FieldOut) => {
    edit.reset();
    setEditing(field);
  };
  const sourceName = (source: string) =>
    sources.data?.find((entry) => entry.id === source)?.name ??
    sourceLabel(source);
  const actions = (field: FieldOut) => (
    <FieldActions
      field={field}
      sourceName={sourceName}
      lockBusy={locks.isPending}
      onEdit={startEdit}
      onToggleLock={toggleLock}
    />
  );

  const busy = watcher.watching || scrape.isPending;
  const hasVideo =
    detail.files.some((file) => file.file_kind === "video") ||
    detail.seasons.some((season) => season.file_count > 0);
  const sourceFiles = detail.files.filter(
    (file) => file.file_kind in FILE_KIND_LABELS,
  );
  // 刮削、重新匹配和整理只对剧或电影（work）显示，季和集不显示。
  const isWork = detail.kind === "work";
  const galgameCollection = detail.data_type_id === "galgame" && detail.kind === "collection";
  // 手动条目没有来源编号，不能刮削，但可以整理；插件类型不整理。
  const canScrape = isWork && !detail.is_manual;
  const canArrange =
    isWork && hasVideo && !pluginType && (detail.scraped_at !== null || detail.is_manual);
  // 剧、季和系列不能直接播放；电影、集和单条目有视频文件才显示。
  const canPlay =
    (detail.kind === "episode" || (isWork && !series)) &&
    detail.files.some((file) => file.file_kind === "video");
  // 本地文件是游戏文件夹的条目（Galgame）按钮叫「启动」，启动的是文件夹里选定的程序。
  const canLaunch = isWork && detail.files.some((file) => file.file_kind === "game");
  // 作品都能删，季、集和系列不能。剧会连同季和集一起删。
  const canDelete = dataTypes.data !== undefined && isWork;
  const landscape = detail.kind === "episode";

  const peopleFields = allFields.filter(
    (field) => field.value_type === "people",
  );
  const imageFields = allFields.filter(
    (field) => field.value_type === "images",
  );
  // 额外同人画一个字段存多张，不在这里换。集的剧照可以上传或从季快照里选。
  const pickableFields = ["work", "collection", "season", "episode"].includes(
    detail.kind,
  )
    ? imageFields.filter((field) => field.key !== "extrafanart")
    : [];
  const overviewFields = allFields.filter((field) =>
    OVERVIEW_KEYS.has(field.key),
  );
  const panelSections = detail.sections
    .map((section) => ({
      name: section.name,
      fields: section.fields.filter(
        (field) =>
          field.value_type !== "people" &&
          field.value_type !== "images" &&
          !OVERVIEW_KEYS.has(field.key),
      ),
    }))
    .filter((section) => section.fields.length > 0);
  const peopleCount = peopleFields.reduce(
    (sum, field) => sum + (Array.isArray(field.value) ? field.value.length : 0),
    0,
  );
  const imagesFilled = imageFields.filter(
    (field) => firstImage(field) !== null,
  ).length;
  const mainCast =
    MAIN_CAST_KEYS.map((key) => byKey.get(key)).find(
      (field) => field !== undefined,
    ) ??
    [...peopleFields].sort(
      (a, b) =>
        (Array.isArray(b.value) ? b.value.length : 0) -
        (Array.isArray(a.value) ? a.value.length : 0),
    )[0];
  const crewFields = peopleFields.filter(
    (field) => field !== mainCast && !isEmpty(field.value),
  );

  const logo = firstImage(byKey.get("clearlogo"));
  const tagline = textValue(byKey, "tagline");
  const metaPills: ReactNode[] = [];
  const rating = allFields.find(
    (field) => field.value_type === "rating" && !isEmpty(field.value),
  );
  if (rating !== undefined) {
    const best = (rating.value as RatingValue[])[0];
    metaPills.push(
      <Pill key="rating" tone="accent">
        <IconStar size={12} /> {ratingText(best.rating, best.max_rating)}{" "}
        {sourceLabel(best.source)}
      </Pill>,
    );
  }
  const released = textValue(byKey, "release_date");
  if (released !== null) {
    metaPills.push(<Pill key="date">{released}</Pill>);
  } else if (detail.year !== null) {
    metaPills.push(<Pill key="year">{detail.year}</Pill>);
  }
  const runtime = byKey.get("runtime")?.value;
  if (typeof runtime === "number" && runtime > 0) {
    metaPills.push(<Pill key="runtime">{runtime} 分钟</Pill>);
  }
  const certification = textValue(byKey, "certification");
  if (certification !== null) {
    metaPills.push(<Pill key="cert">{certification}</Pill>);
  }
  const genres = byKey.get("genres")?.value;
  if (Array.isArray(genres)) {
    for (const genre of genres.slice(0, 4)) {
      metaPills.push(<Pill key={`genre-${genre}`}>{String(genre)}</Pill>);
    }
  }
  if (detail.collection !== null) {
    metaPills.push(
      <Link
        key="collection"
        to={`/items/${detail.collection.id}`}
        className={classes.ext}
      >
        {detail.data_type_id === "galgame" ? "合集" : "系列"} <b>{detail.collection.title}</b>
      </Link>,
    );
  }
  const companies = detail.companies ?? [];
  for (const company of companies) {
    metaPills.push(
      <Link
        key={`company-${company.id}`}
        to={`/companies/${company.id}`}
        className={classes.companyPill}
        title={`查看会社：${company.name}`}
      >
        {company.name}
      </Link>,
    );
  }
  const companyWebsites: { url: string; company: string }[] = [];
  for (const company of companies) {
    if (
      company.website !== null &&
      company.website !== "" &&
      !companyWebsites.some((entry) => entry.url === company.website)
    ) {
      companyWebsites.push({ url: company.website, company: company.name });
    }
  }

  const backdropUrl =
    detail.fanart_url ??
    firstImage(byKey.get("fanart")) ??
    firstImage(byKey.get("backdrop")) ??
    firstImage(byKey.get("background")) ??
    firstImage(imageFields[0]) ??
    detail.poster_url ??
    detail.show?.poster_url ??
    null;

  const hero = (
    <div className={classes.hero}>
      {!galgameCollection && (
        <span className={classes.scrapedAt}>
          {detail.is_manual
            ? "手动条目"
            : detail.scraped_at !== null
              ? `上次刮削 ${formatTime(detail.scraped_at)}`
              : "还没刮削"}
        </span>
      )}
      <div className={classes.heroInner}>
        <div
          className={`${classes.poster} ${landscape ? classes.landscape : ""}`}
        >
          {detail.cover_mode === "auto" || detail.cover_mode === "grid" ? (
            <CoverCollage urls={detail.cover_urls ?? []} />
          ) : detail.poster_url !== null ? (
            <img src={detail.poster_url} alt={detail.title} />
          ) : (
            <div
              className={classes.posterBlank}
              style={landscape ? { aspectRatio: "16 / 9" } : undefined}
            >
              <IconImage size={32} />
            </div>
          )}
        </div>
        <div className={classes.heroText}>
          {detail.show !== null && (
            <Link
              to={`/items/${detail.show.id}`}
              className={classes.crumb}
              style={{ marginBottom: 8 }}
            >
              {detail.show.title}
              {detail.position !== null ? ` · ${detail.position}` : ""}
            </Link>
          )}
          {logo !== null ? (
            <>
              <img className={classes.logo} src={logo} alt={detail.title} />
              <h1 className="mo-sr-only">{detail.title}</h1>
            </>
          ) : (
            <h1 className={classes.title}>{detail.title}</h1>
          )}
          {(detail.subtitle !== null ||
            (logo !== null && detail.year !== null)) && (
            <div className={classes.subtitle}>
              {logo !== null
                ? `${detail.title}${detail.year !== null ? `（${detail.year}）` : ""}`
                : detail.subtitle}
            </div>
          )}
          {metaPills.length > 0 && (
            <div className={classes.meta}>{metaPills}</div>
          )}
          {tagline !== null && (
            <div className={classes.tagline}>「{tagline}」</div>
          )}
          {(isWork || canPlay || canLaunch || galgameCollection) && (
            <div className={classes.actions}>
              {canLaunch ? (
                <>
                  <Button
                    leftSection={<IconPlay size={16} />}
                    loading={player.playingId === detail.id}
                    disabled={player.rechoosingId === detail.id}
                    onClick={() =>
                      player.play(detail.id, detail.title, { game: true })
                    }
                  >
                    启动
                  </Button>
                  <Button
                    variant="default"
                    leftSection={<IconGame size={16} />}
                    loading={player.rechoosingId === detail.id}
                    disabled={player.playingId === detail.id}
                    onClick={() =>
                      player.play(detail.id, detail.title, {
                        game: true,
                        choose: true,
                      })
                    }
                  >
                    更换启动程序
                  </Button>
                </>
              ) : (
                canPlay &&
                (hasWebPlayer ? (
                  <>
                    <Button
                      component={Link}
                      to={`/play/${detail.id}`}
                      leftSection={<IconPlay size={16} />}
                    >
                      网页播放
                    </Button>
                    <Button
                      variant="default"
                      loading={player.playingId === detail.id}
                      onClick={() => player.play(detail.id, detail.title)}
                    >
                      本机播放
                    </Button>
                  </>
                ) : (
                  <Button
                    leftSection={<IconPlay size={16} />}
                    loading={player.playingId === detail.id}
                    onClick={() => player.play(detail.id, detail.title)}
                  >
                    播放
                  </Button>
                ))
              )}
              {canScrape && (
                <Button
                  variant={canPlay || canLaunch ? "default" : "filled"}
                  leftSection={<IconScrape size={16} />}
                  loading={busy && !arranging}
                  disabled={busy}
                  onClick={() => scrape.mutate()}
                >
                  刮削
                </Button>
              )}
              {isWork && (
                <Button
                  variant="default"
                  leftSection={<IconRefresh size={16} />}
                  disabled={busy}
                  onClick={() => {
                    rematch.reset();
                    setRematching(true);
                  }}
                >
                  重新匹配
                </Button>
              )}
              {isWork && pluginType && !detail.is_manual && (
                <Button
                  variant="default"
                  leftSection={<IconLink size={16} />}
                  disabled={busy}
                  onClick={() => {
                    supplement.reset();
                    setSupplementing(true);
                  }}
                >
                  补充来源
                </Button>
              )}
              {galgameCollection && (
                <>
                  <Button
                    variant="default"
                    leftSection={<IconEdit size={16} />}
                    onClick={() => {
                      setNameDraft(detail.title);
                      setRenaming(true);
                    }}
                  >
                    改名
                  </Button>
                  <Button
                    variant="default"
                    leftSection={<IconImage size={16} />}
                    onClick={() => setCovering(true)}
                  >
                    封面
                  </Button>
                  <Button
                    variant={pickingRemove ? "light" : "default"}
                    color={pickingRemove ? "red" : undefined}
                    leftSection={<IconRemove size={16} />}
                    onClick={() => {
                      if (pickingRemove) {
                        setPickingRemove(false);
                        setRemoveIds([]);
                      } else {
                        setPickingRemove(true);
                      }
                    }}
                  >
                    {pickingRemove ? "取消移除" : "移除"}
                  </Button>
                  <Button
                    variant="default"
                    color="red"
                    leftSection={<IconTrash size={16} />}
                    onClick={() => setDissolving(true)}
                  >
                    解散
                  </Button>
                </>
              )}
              {canArrange && (
                <Button
                  variant="default"
                  leftSection={<IconOrganize size={16} />}
                  loading={arranging}
                  disabled={busy}
                  onClick={() => {
                    arrange.reset();
                    setPreviewing(true);
                  }}
                >
                  整理
                </Button>
              )}
              {isWork && (
                <Menu position="bottom-end" withinPortal>
                  <Menu.Target>
                    <Button variant="default" aria-label="更多操作">
                      <IconMore size={16} />
                    </Button>
                  </Menu.Target>
                  <Menu.Dropdown>
                    {series && (
                      <>
                        <Menu.Label>缺少的集</Menu.Label>
                        {(
                          [
                            ["inherit", "跟随媒体库"],
                            ["show", "显示"],
                            ["hide", "不显示"],
                          ] as const
                        ).map(([value, label]) => (
                          <Menu.Item
                            key={value}
                            disabled={missing.isPending}
                            leftSection={
                              <span className={classes.menuMark}>
                                {missingChoice === value ? "✓" : ""}
                              </span>
                            }
                            onClick={() => {
                              if (missingChoice !== value) missing.mutate(value);
                            }}
                          >
                            {label}
                          </Menu.Item>
                        ))}
                        <Menu.Divider />
                      </>
                    )}
                    <Menu.Item
                      leftSection={<IconSparkle size={14} />}
                      onClick={() => agent.openWithDraft(rematchDraft(detail))}
                    >
                      让 AI 重新识别
                    </Menu.Item>
                    <Menu.Item
                      leftSection={<IconExclude size={14} />}
                      disabled={busy}
                      onClick={() => setExcluding(true)}
                    >
                      排除识别
                    </Menu.Item>
                    {canDelete && (
                      <Menu.Item
                        color="red"
                        leftSection={<IconTrash size={14} />}
                        disabled={busy}
                        onClick={() => setDeleting(true)}
                      >
                        删除
                      </Menu.Item>
                    )}
                  </Menu.Dropdown>
                </Menu>
              )}
            </div>
          )}
          {Object.keys(detail.external_ids).length > 0 && (
            <div className={classes.actions} style={{ marginTop: 14, gap: 6 }}>
              {Object.entries(detail.external_ids).map(([provider, value]) => {
                const href = externalLink(provider, value, detail.kind, series);
                const body = (
                  <>
                    <b>{sourceLabel(provider)}</b> {value}
                    {href !== null && <IconExternal size={11} />}
                  </>
                );
                return href !== null ? (
                  <a
                    key={provider}
                    className={classes.ext}
                    href={href}
                    target="_blank"
                    rel="noreferrer"
                  >
                    {body}
                  </a>
                ) : (
                  <span key={provider} className={classes.ext}>
                    {body}
                  </span>
                );
              })}
            </div>
          )}
        </div>
      </div>
    </div>
  );

  const sectionHead = (
    title: string,
    extra?: ReactNode,
    more?: { label: string; tab: string },
  ) => (
    <div className={classes.sectionHead}>
      <h3>{title}</h3>
      {extra}
      {more !== undefined && (
        <button
          type="button"
          className={classes.more}
          onClick={() => setTab(more.tab)}
        >
          {more.label}
        </button>
      )}
    </div>
  );

  const personGrid = (people: PersonValue[]) => (
    <div className={classes.people}>
      {people.map((person, index) => (
        <div key={`${person.id}-${index}`} className={classes.person}>
          <Avatar
            src={person.photo_url}
            alt={person.name}
            size={72}
            radius={999}
            mx="auto"
          >
            {person.name.slice(0, 1)}
          </Avatar>
          <b title={person.name}>{person.name}</b>
          {(person.character ?? person.original_name) !== null && (
            <small title={person.character ?? person.original_name ?? ""}>
              {person.character ?? person.original_name}
            </small>
          )}
        </div>
      ))}
    </div>
  );

  const imageSlot = (field: FieldOut) => {
    const images = Array.isArray(field.value)
      ? (field.value as ImageValue[]).filter((image) => image.url !== null)
      : [];
    const url = images[0]?.url ?? null;
    const transparent = TRANSPARENT_KEYS.has(field.key);
    const pickable = pickableFields.includes(field);
    const pic =
      url !== null ? (
        <div
          className={`${classes.slotPic} ${transparent ? classes.checker : ""} ${
            ["fanart", "thumb", "landscape", "banner"].includes(field.key)
              ? classes.cover
              : ""
          }`}
        >
          <img src={url} alt={field.label} loading="lazy" />
        </div>
      ) : (
        <div className={classes.slotPic}>
          <IconImage size={22} />缺{field.label}
        </div>
      );
    return (
      <div
        key={field.key}
        className={`${classes.slot} ${classes.hoverRow} ${url === null ? classes.slotEmpty : ""}`}
      >
        {pickable ? (
          <button
            type="button"
            className={classes.slotButton}
            aria-label={`换${field.label}`}
            onClick={() => setPicking(field.key)}
          >
            {pic}
          </button>
        ) : (
          pic
        )}
        <div className={classes.slotCap}>
          <Text size="sm" fw={600} c="var(--mo-text)">
            {field.label}
          </Text>
          {images.length > 1 && (
            <span className="mo-mono">{images.length} 张</span>
          )}
          <span style={{ marginLeft: "auto" }}>{actions(field)}</span>
          {pickable && (
            <Button
              size="compact-xs"
              variant="subtle"
              color="gray"
              onClick={() => setPicking(field.key)}
            >
              换图
            </Button>
          )}
        </div>
      </div>
    );
  };

  const overviewTab = (
    <>
      {overviewFields.map((field) => (
        <div
          key={field.key}
          className={`${classes.section} ${classes.hoverRow}`}
        >
          {sectionHead(field.label, actions(field))}
          {isEmpty(field.value) ? (
            <div className={classes.empty}>还没有{field.label}</div>
          ) : (
            <div className={classes.overview}>{String(field.value)}</div>
          )}
        </div>
      ))}
      {detail.parts.length > 0 && (
        <div className={classes.section}>
          {sectionHead(
            galgameCollection ? "合集里的游戏" : "系列里的电影",
            <small>{detail.parts.length} 部</small>,
          )}
          {galgameCollection && pickingRemove && (
            <div className={classes.pickBar}>
              <span className={classes.pickCount}>已选 {removeIds.length} 部</span>
              <Button
                size="xs"
                variant="subtle"
                color="gray"
                onClick={() => {
                  const all = detail.parts.map((row) => row.id);
                  setRemoveIds(removeIds.length === all.length ? [] : all);
                }}
              >
                {removeIds.length === detail.parts.length ? "取消全选" : "全选"}
              </Button>
              <div className={classes.pickBarRight}>
                <Button
                  size="xs"
                  variant="default"
                  onClick={() => {
                    setPickingRemove(false);
                    setRemoveIds([]);
                  }}
                >
                  取消
                </Button>
                <Button
                  size="xs"
                  color="red"
                  disabled={removeIds.length === 0}
                  loading={dropMembers.isPending}
                  onClick={() => dropMembers.mutate(removeIds)}
                >
                  移出合集{removeIds.length > 0 ? `（${removeIds.length}）` : ""}
                </Button>
              </div>
            </div>
          )}
          <SimpleGrid cols={{ base: 3, sm: 5, md: 6, lg: 7 }}>
            {detail.parts.map((part, index) => (
              <PosterCard
                key={part.id}
                item={part}
                selecting={galgameCollection && pickingRemove}
                selected={removeIds.includes(part.id)}
                onToggle={(event) => {
                  if (event.shiftKey && removeIds.length > 0) {
                    const anchor = detail.parts.findIndex((row) => row.id === removeIds[removeIds.length - 1]);
                    const [start, end] = anchor < index ? [anchor, index] : [index, anchor];
                    const range = detail.parts.slice(start, end + 1).map((row) => row.id);
                    setRemoveIds((current) => [...new Set([...current, ...range])]);
                    return;
                  }
                  setRemoveIds((current) =>
                    current.includes(part.id)
                      ? current.filter((itemId) => itemId !== part.id)
                      : [...current, part.id],
                  );
                }}
              />
            ))}
          </SimpleGrid>
        </div>
      )}
      {isWork && detail.seasons.length > 0 && (
        <div className={classes.section}>
          {sectionHead("季", <small>{detail.seasons.length} 季</small>)}
          <SeasonGrid
            seasons={detail.seasons}
            showMissing={detail.show_missing_effective ?? true}
            playingId={player.playingId}
            onPlayEpisode={(episode) => {
              if (hasWebPlayer) {
                void navigate(`/play/${episode.id}`);
                return;
              }
              player.play(
                episode.id,
                `第 ${episode.number ?? "?"} 集 ${episode.title}`,
              );
            }}
          />
        </div>
      )}
      {mainCast !== undefined && !isEmpty(mainCast.value) && (
        <div className={classes.section}>
          {sectionHead(
            mainCast.label,
            <small>{(mainCast.value as PersonValue[]).length} 人</small>,
            { label: "全部演职员", tab: "people" },
          )}
          {crewFields.length > 0 && (
            <div className={classes.crew}>
              {crewFields.map((field) => (
                <div key={field.key}>
                  <span>{field.label}</span>
                  <b>
                    {(field.value as PersonValue[])
                      .slice(0, 3)
                      .map((person) => person.name)
                      .join("、")}
                  </b>
                </div>
              ))}
            </div>
          )}
          {personGrid((mainCast.value as PersonValue[]).slice(0, CAST_SHOWN))}
        </div>
      )}
      {imagesFilled > 0 && (
        <div className={classes.section}>
          {sectionHead(
            "图片",
            <small>
              {imagesFilled} / {imageFields.length}
            </small>,
            {
              label: "全部图片",
              tab: "images",
            },
          )}
          <div className={classes.images}>
            {imageFields
              .filter((field) => firstImage(field) !== null)
              .slice(0, 4)
              .map(imageSlot)}
          </div>
        </div>
      )}
      {companies.length > 0 && (
        <div className={classes.section}>
          {sectionHead(
            "会社",
            companies.length === 1 ? (
              <Link to={`/companies/${companies[0].id}`} className={classes.more}>
                会社详情
              </Link>
            ) : undefined,
          )}
          <div className={classes.entityList}>
            {companies.map((company) => (
              <Link
                key={company.id}
                to={`/companies/${company.id}`}
                className={classes.entityRow}
                title={`进入会社详情：${company.name}`}
              >
                <span className={classes.entityIcon} aria-hidden="true">
                  {company.logo_url !== null && company.logo_url !== "" ? (
                    <img src={company.logo_url} alt="" />
                  ) : (
                    <IconCompany size={18} />
                  )}
                </span>
                <span className={classes.entityText}>
                  <span className={classes.entityTitle}>{company.name}</span>
                  {company.aliases.length > 0 && (
                    <span className={classes.entitySub}>
                      {company.aliases.join("、")}
                    </span>
                  )}
                </span>
                <span className={classes.entityMeta}>{companySpan(company)}</span>
              </Link>
            ))}
            {companyWebsites.map((entry) => (
              <a
                key={`site-${entry.url}`}
                className={classes.entityRow}
                href={entry.url}
                target="_blank"
                rel="noreferrer"
                title="打开官网"
              >
                <span className={classes.entityIcon} aria-hidden="true">
                  <IconGlobe size={18} />
                </span>
                <span className={classes.entityText}>
                  <span className={`${classes.entityTitle} ${classes.entityTitleSoft}`}>
                    {websiteHost(entry.url)}
                  </span>
                  <span className={classes.entitySub}>官方网站</span>
                </span>
                <span className={classes.entityMeta}>外部链接</span>
              </a>
            ))}
          </div>
        </div>
      )}
    </>
  );

  const peopleTab =
    peopleFields.length === 0 ? (
      <div className={classes.empty}>这个类型没有人员字段</div>
    ) : (
      peopleFields.map((field) => (
        <div
          key={field.key}
          className={`${classes.section} ${classes.hoverRow}`}
        >
          {sectionHead(
            field.label,
            <>
              <small>
                {Array.isArray(field.value) ? field.value.length : 0} 人
              </small>
              <span style={{ marginLeft: "auto" }}>{actions(field)}</span>
            </>,
          )}
          {isEmpty(field.value) ? (
            <div className={classes.empty}>没有{field.label}</div>
          ) : (
            personGrid(field.value as PersonValue[])
          )}
        </div>
      ))
    );

  const seasonFileGroups = isWork && series
    ? sortSeasons(detail.seasons)
        .map((season) => ({
          season,
          entries: season.episodes.flatMap((ep) =>
            (ep.files ?? []).map((file) => ({ episode: ep, file })),
          ),
        }))
        .filter((group) => group.entries.length > 0)
    : [];
  const totalFileCount =
    isWork && series
      ? seasonFileGroups.reduce((sum, g) => sum + g.entries.length, 0)
      : sourceFiles.length;
  const filledFieldsCount = allFields.filter(
    (field) => !isEmpty(field.value),
  ).length;

  const filesTab =
    isWork && series ? (
      seasonFileGroups.length === 0 ? (
        <div className={classes.empty}>还没有绑定到集的文件</div>
      ) : (
        <div className={classes.fileGroups}>
          {seasonFileGroups.map(({ season, entries }) => (
            <div key={season.id} className={classes.section}>
              {sectionHead(
                formatSeasonHeading(season),
                <small className="mo-mono">{entries.length} 个文件</small>,
              )}
              <div className={classes.fileList}>
                {entries.map(({ episode, file }) => (
                  <div key={file.id} className={classes.file}>
                    <span className={`${classes.fileEpTag} mo-mono`}>
                      {episode.number !== null
                        ? `E${String(episode.number).padStart(2, "0")}`
                        : "SP"}
                    </span>
                    <span
                      className={`${classes.fileIcon} ${file.file_kind === "video" ? "" : classes.minor}`}
                    >
                      {FILE_KIND_ICONS[file.file_kind] ?? <IconFile size={16} />}
                    </span>
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div className={classes.path}>{file.path}</div>
                      <Text size="xs" c="dimmed" mt={2}>
                        {episode.number !== null
                          ? `第 ${episode.number} 集 `
                          : ""}
                        {episode.title} · {FILE_KIND_LABELS[file.file_kind]} ·{" "}
                        {formatSize(file.size)}
                      </Text>
                    </div>
                    <div className={classes.fileTools}>
                      {file.file_kind === "video" && episode.playable && (
                        <ActionIcon
                          variant="subtle"
                          color="gray"
                          aria-label={`播放第 ${episode.number ?? "?"} 集`}
                          title="播放"
                          loading={player.playingId === episode.id}
                          onClick={() => {
                            if (hasWebPlayer) {
                              void navigate(
                                `/play/${episode.id}?file_id=${file.id}`,
                              );
                              return;
                            }
                            player.play(
                              episode.id,
                              `第 ${episode.number ?? "?"} 集 ${episode.title}`,
                            );
                          }}
                        >
                          <IconPlay size={15} />
                        </ActionIcon>
                      )}
                      <ActionIcon
                        variant="subtle"
                        color="gray"
                        aria-label="在资源管理器中显示"
                        title="在资源管理器中显示"
                        loading={reveal.isPending && reveal.variables === file.id}
                        onClick={() => reveal.mutate(file.id)}
                      >
                        <IconFolder size={16} />
                      </ActionIcon>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ))}
        </div>
      )
    ) : sourceFiles.length === 0 ? (
      <div className={classes.empty}>没有关联的文件</div>
    ) : (
      <div className={classes.fileList}>
        {sourceFiles.map((file) => (
          <div key={file.id} className={classes.file}>
            <span
              className={`${classes.fileIcon} ${file.file_kind === "video" ? "" : classes.minor}`}
            >
              {FILE_KIND_ICONS[file.file_kind] ?? <IconFile size={16} />}
            </span>
            <div style={{ minWidth: 0, flex: 1 }}>
              <div className={classes.path}>{file.path}</div>
              <Text size="xs" c="dimmed" mt={2}>
                {FILE_KIND_LABELS[file.file_kind]} · {formatSize(file.size)}
              </Text>
            </div>
            <ActionIcon
              variant="subtle"
              color="gray"
              aria-label="在资源管理器中显示"
              title="在资源管理器中显示"
              loading={reveal.isPending && reveal.variables === file.id}
              onClick={() => reveal.mutate(file.id)}
            >
              <IconFolder size={16} />
            </ActionIcon>
          </div>
        ))}
      </div>
    );

  const detailsTab = (
    <div className={classes.detailsWrap}>
      {panelSections.map((section) => (
        <div key={section.name} className={classes.section}>
          {panelSections.length > 1 && (
            <div className={classes.group}>{section.name}</div>
          )}
          <div className={classes.kvGrid}>
            {section.fields.map((field) => (
              <div
                key={field.key}
                className={`${classes.kv} ${classes.hoverRow}`}
              >
                <span className={classes.kvLabel}>{field.label}</span>
                <div className={classes.kvValue}>
                  {field.value_type === "tags" &&
                  Array.isArray(field.value) &&
                  field.value.length > 0 ? (
                    <TagsValue tags={field.value as string[]} />
                  ) : (
                    <FieldValue field={field} />
                  )}
                </div>
                {actions(field)}
              </div>
            ))}
          </div>
        </div>
      ))}
      <div className={classes.hint}>
        <IconInfo size={14} />
        手改的字段会自动锁定，再次刮削不覆盖。
      </div>
    </div>
  );

  const modals = (
    <>
      {editing !== null && (
        <FieldEditModal
          field={editing}
          saving={edit.isPending}
          error={edit.isError ? edit.error.message : null}
          onSave={(value) => edit.mutate({ key: editing.key, value })}
          onClose={() => setEditing(null)}
        />
      )}
      {rematching && pluginType && (
        <SourceSearchModal
          title="重新匹配"
          dataType={detail.data_type_id}
          initialQuery={detail.title}
          picking={rematch.isPending}
          error={rematch.isError ? rematch.error.message : null}
          onPick={(source, hit) =>
            rematch.mutate({ source, externalId: hit.external_id })
          }
          onClose={() => setRematching(false)}
        />
      )}
      {supplementing && (
        <SourceSearchModal
          title="补充来源"
          dataType={detail.data_type_id}
          initialQuery={originalTitle ?? detail.title}
          exclude={Object.keys(detail.external_ids).slice(0, 1)}
          picking={supplement.isPending}
          error={supplement.isError ? supplement.error.message : null}
          onPick={(source, hit) =>
            supplement.mutate({ source, externalId: hit.external_id })
          }
          onClose={() => setSupplementing(false)}
        />
      )}
      {rematching && !pluginType && (
        <TmdbSearchModal
          title="重新匹配"
          kind={series ? "tv" : "movie"}
          initialQuery={detail.title}
          initialYear={detail.year}
          picking={rematch.isPending}
          error={rematch.isError ? rematch.error.message : null}
          onPick={(hit: MovieHit) => rematch.mutate({ tmdbId: hit.tmdb_id })}
          onClose={() => setRematching(false)}
        />
      )}
      {picking !== null && (
        <ImagePickerModal
          itemId={detail.id}
          fields={pickableFields}
          initialKey={picking}
          manual={detail.is_manual}
          onChanged={setDetail}
          onClose={() => setPicking(null)}
        />
      )}
      {deleting && (
        <DeleteItemModal
          itemId={detail.id}
          title={detail.title}
          onClose={() => setDeleting(false)}
        />
      )}
      {excluding && (
        <ExcludeModal
          target={{ kind: "item", id: detail.id }}
          name={detail.title}
          onClose={() => setExcluding(false)}
          onDone={(libraryId) => {
            setExcluding(false);
            navigate(`/libraries/${libraryId}`);
            queryClient.removeQueries({ queryKey: ["item", detail.id] });
          }}
        />
      )}
      {renaming && (
        <Modal opened onClose={() => setRenaming(false)} title="改名">
          <TextInput
            label="合集名"
            value={nameDraft}
            onChange={(event) => setNameDraft(event.currentTarget.value)}
          />
          <Group justify="flex-end" mt="md">
            <Button variant="default" onClick={() => setRenaming(false)}>
              取消
            </Button>
            <Button
              loading={rename.isPending}
              disabled={nameDraft.trim() === ""}
              onClick={() => rename.mutate()}
            >
              保存
            </Button>
          </Group>
        </Modal>
      )}
      {covering && (
        <CoverModeModal detail={detail} onClose={() => setCovering(false)} onSaved={(saved) => {
          setDetail(saved);
          setCovering(false);
        }} />
      )}
      {dissolving && (
        <Modal opened onClose={() => setDissolving(false)} title="解散合集">
          <Text size="sm">解散后游戏还在库里，只是不再属于这个合集。</Text>
          <Group justify="flex-end" mt="md">
            <Button variant="default" onClick={() => setDissolving(false)}>
              取消
            </Button>
            <Button color="red" loading={dissolve.isPending} onClick={() => dissolve.mutate()}>
              解散
            </Button>
          </Group>
        </Modal>
      )}
      <ArrangePreviewModal
        opened={previewing}
        onClose={() => setPreviewing(false)}
        plan={
          preview.data === undefined
            ? undefined
            : {
                rename: preview.data.rename,
                write: preview.data.write,
                scope: "整理这部电影",
                empty: null,
                previews: [preview.data],
                canConfirm:
                  preview.data.problems.length === 0 &&
                  (preview.data.write || preview.data.changes),
              }
        }
        loading={preview.isFetching}
        error={
          preview.isError
            ? preview.error.message
            : arrange.isError
              ? arrange.error.message
              : null
        }
        onConfirm={() => arrange.mutate()}
        confirming={arrange.isPending}
      />
    </>
  );

  if (detail.kind === "season") {
    const seasonOverview = textValue(byKey, "overview");
    const seasonRelease = textValue(byKey, "release_date");
    const posterPick = pickableFields.find((f) => f.key === "poster");
    return (
      <>
        <SeasonDetailView
          detail={detail}
          playingId={player.playingId}
          onPlayEpisode={(ep) => {
            if (hasWebPlayer) {
              void navigate(`/play/${ep.id}`);
              return;
            }
            player.play(ep.id, `第 ${ep.number ?? "?"} 集 ${ep.title}`);
          }}
          onPickPoster={
            posterPick !== undefined ? () => setPicking("poster") : undefined
          }
          overviewText={seasonOverview}
          releaseDate={seasonRelease}
        />
        {player.chooser}
        {modals}
      </>
    );
  }

  const activeTab = tab ?? "overview";
  const backTo =
    detail.kind === "episode" && detail.season !== null
      ? `/items/${detail.season.id}`
      : `/libraries/${detail.library_id}`;
  const backLabel =
    detail.kind === "episode" && detail.season !== null
      ? detail.season.title
      : detail.library_name;

  return (
    <div className={classes.pageRoot}>
      <PageBackdrop url={backdropUrl} />
      <Link to={backTo} className={classes.crumb}>
        <IconBack size={14} /> {backLabel}
      </Link>
      {hero}
      {player.chooser}
      <div className={classes.body}>
        <nav className={classes.tabBar} role="tablist" aria-label="详情分页">
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "overview"}
            className={`${classes.tabBtn} ${
              activeTab === "overview" ? classes.tabBtnActive : ""
            }`}
            onClick={() => setTab("overview")}
          >
            概览
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "details"}
            className={`${classes.tabBtn} ${
              activeTab === "details" ? classes.tabBtnActive : ""
            }`}
            onClick={() => setTab("details")}
          >
            资料{" "}
            <span className={`${classes.tabCount} mo-mono`}>
              {filledFieldsCount}/{allFields.length}
            </span>
          </button>
          {detail.kind !== "collection" && (
            <button
              type="button"
              role="tab"
              aria-selected={activeTab === "people"}
              className={`${classes.tabBtn} ${
                activeTab === "people" ? classes.tabBtnActive : ""
              }`}
              onClick={() => setTab("people")}
            >
              演职员{" "}
              {peopleCount > 0 && (
                <span className={`${classes.tabCount} mo-mono`}>
                  {peopleCount}
                </span>
              )}
            </button>
          )}
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "images"}
            className={`${classes.tabBtn} ${
              activeTab === "images" ? classes.tabBtnActive : ""
            }`}
            onClick={() => setTab("images")}
          >
            图片{" "}
            <span className={`${classes.tabCount} mo-mono`}>
              {imagesFilled}/{imageFields.length}
            </span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "files"}
            className={`${classes.tabBtn} ${
              activeTab === "files" ? classes.tabBtnActive : ""
            }`}
            onClick={() => setTab("files")}
          >
            文件{" "}
            {totalFileCount > 0 && (
              <span className={`${classes.tabCount} mo-mono`}>
                {totalFileCount}
              </span>
            )}
          </button>
        </nav>

        {activeTab === "overview" && overviewTab}
        {activeTab === "details" && detailsTab}
        {activeTab === "people" && peopleTab}
        {activeTab === "images" &&
          (imageFields.length === 0 ? (
            <div className={classes.empty}>这个类型没有图片字段</div>
          ) : (
            <div className={classes.images}>{imageFields.map(imageSlot)}</div>
          ))}
        {activeTab === "files" && filesTab}
      </div>
      {modals}
    </div>
  );
}
