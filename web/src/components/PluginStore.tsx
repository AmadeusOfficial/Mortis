import { Alert, Button, Group, Modal, Stack, Switch, Text, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation } from "@tanstack/react-query";
import { useState } from "react";
import {
  addPluginSource,
  type PluginSource,
  type PluginSourceKind,
  type PluginStore,
  type PluginStoreEntry,
  removePluginSource,
  togglePluginSource,
} from "../api";
import { IconCheck, IconRefresh, IconWarning } from "../icons";
import styles from "../pages/SettingsPage.module.css";
import { Pill } from "./ui";

const SOURCE_KIND_LABELS: Record<PluginSourceKind, string> = {
  official: "内置",
  curated: "官方收录",
  custom: "自定义",
};

function syncLabel(seconds: number | null): string {
  if (seconds === null) {
    return "未同步";
  }
  const date = new Date(seconds * 1000);
  const now = new Date();
  const pad = (part: number) => String(part).padStart(2, "0");
  const time = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  if (date.toDateString() === now.toDateString()) {
    return `同步于 ${time}`;
  }
  return `同步于 ${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${time}`;
}

export function pluginStoreCount(store: PluginStore | undefined): number {
  return (
    store?.sources
      .filter((source) => source.enabled)
      .reduce((sum, source) => sum + source.plugins.length, 0) ?? 0
  );
}

export function PluginStorePanel({
  store,
  loading,
  refreshing,
  storeError,
  installedCount,
  previewingId,
  onRefresh,
  onOpenSources,
  onPreview,
}: {
  store: PluginStore | undefined;
  loading: boolean;
  refreshing: boolean;
  storeError: string | null;
  installedCount: number;
  previewingId: string | null;
  onRefresh: () => void;
  onOpenSources: () => void;
  onPreview: (entry: PluginStoreEntry, source: PluginSource) => void;
}) {
  const active = (store?.sources ?? []).filter((source) => source.enabled);
  const entries = active.flatMap((source) => source.plugins);
  const officialCount = entries.filter((entry) => entry.official).length;
  const communityCount = entries.length - officialCount;
  const errorCount = active.filter((source) => source.error !== null).length;
  const meta = [`${officialCount} 个官方`];
  if (communityCount > 0) {
    meta.push(`${communityCount} 个社区`);
  }
  if (errorCount > 0) {
    meta.push(`${errorCount} 个源失败`);
  }
  meta.push(`已安装 ${installedCount}`);

  return (
    <Stack gap="md">
      <div className={`${styles.card} ${styles.sourceCard}`}>
        <div className={styles.sourceCardTop}>
          <div>
            <div className={styles.sourceCardTitle}>插件源</div>
            <Text className={styles.sourceCardDesc}>
              官方源已内置；非官方插件均未审核，安装前需确认信任。
            </Text>
          </div>
          <Group gap="xs" wrap="nowrap">
            <Button variant="default" size="sm" onClick={onOpenSources}>
              管理插件源
            </Button>
            <Button
              variant="default"
              size="sm"
              leftSection={<IconRefresh size={15} />}
              loading={refreshing}
              onClick={onRefresh}
            >
              刷新列表
            </Button>
          </Group>
        </div>
        <div className={styles.sourceCardMeta}>
          <span className={styles.syncText}>
            <span
              className={styles.syncDot}
              data-warn={errorCount > 0 || storeError !== null ? "true" : "false"}
              aria-hidden="true"
            />
            {loading && store === undefined
              ? "正在同步…"
              : storeError !== null
                ? "同步失败"
                : syncLabel(store?.synced_at ?? null)}
          </span>
          <span data-warn={errorCount > 0 ? "true" : "false"}>{meta.join(" · ")}</span>
        </div>
      </div>

      {storeError !== null && (
        <Alert color="red" title="无法获取插件列表">
          {storeError}
        </Alert>
      )}
      {loading && store === undefined && (
        <Text size="sm" c="var(--mo-dim)">
          正在读取插件列表…
        </Text>
      )}
      {active.map((source) => (
        <section key={source.id} className={styles.sourceSection}>
          <div className={styles.sourceSectionHead}>
            <span className={styles.sourceTitle}>{source.name}</span>
            <Pill tone={source.kind === "official" ? "accent" : "neutral"}>
              {SOURCE_KIND_LABELS[source.kind]}
            </Pill>
            <Pill tone="neutral">{source.plugins.length}</Pill>
          </div>
          {source.error !== null ? (
            <div className={`${styles.card} ${styles.sourceErrorCard}`}>
              <IconWarning size={18} />
              <Stack gap={1} style={{ flex: 1, minWidth: 0 }}>
                <Text size="sm" fw={600}>
                  无法获取这个插件源
                </Text>
                <Text size="xs" c="var(--mo-muted)">
                  {source.error}。其他源不受影响。
                </Text>
              </Stack>
              <Button variant="default" size="xs" loading={refreshing} onClick={onRefresh}>
                重试
              </Button>
            </div>
          ) : (
            <>
              {source.warning !== null && <Alert color="yellow">{source.warning}</Alert>}
              {source.plugins.length === 0 ? (
                <div className={`${styles.card} ${styles.sourceEmpty}`}>
                  <Text size="sm" c="var(--mo-dim)">
                    这个源里暂时没有插件。
                  </Text>
                </div>
              ) : (
                <div className={`${styles.card} ${styles.storeList}`}>
                  {source.plugins.map((entry) => (
                    <StorePluginRow
                      key={`${source.id}:${entry.id}`}
                      entry={entry}
                      source={source}
                      loading={previewingId === entry.id}
                      onPreview={onPreview}
                    />
                  ))}
                </div>
              )}
            </>
          )}
        </section>
      ))}
    </Stack>
  );
}

function StorePluginRow({
  entry,
  source,
  loading,
  onPreview,
}: {
  entry: PluginStoreEntry;
  source: PluginSource;
  loading: boolean;
  onPreview: (entry: PluginStoreEntry, source: PluginSource) => void;
}) {
  const update = entry.update_available && entry.installed_version !== null;
  let action;
  if (!entry.compatible) {
    action = (
      <Button size="xs" variant="default" disabled>
        不可安装
      </Button>
    );
  } else if (update) {
    action = (
      <Button size="xs" loading={loading} onClick={() => onPreview(entry, source)}>
        更新
      </Button>
    );
  } else if (entry.installed) {
    action = (
      <span className={styles.installedState}>
        <IconCheck size={14} />
        已安装
      </span>
    );
  } else {
    action = (
      <Button size="xs" loading={loading} onClick={() => onPreview(entry, source)}>
        安装
      </Button>
    );
  }

  return (
    <div className={styles.pluginRow}>
      <div className={styles.pluginMain}>
        <div className={styles.pluginTitleLine}>
          <span className={styles.pluginName}>{entry.name}</span>
          {entry.official ? (
            <Pill tone="accent">官方</Pill>
          ) : (
            <Pill tone="warn">社区（未审核）</Pill>
          )}
          {update ? (
            <span className={styles.versionTransition}>
              <span className={styles.versionOld}>{entry.installed_version}</span>
              <span>→</span>
              <span>{entry.version}</span>
            </span>
          ) : (
            <span className="mo-mono">{entry.version}</span>
          )}
        </div>
        {entry.summary !== "" && <p className={styles.pluginSummary}>{entry.summary}</p>}
        <div className={styles.pluginMeta}>
          <span>作者 {entry.author !== "" ? entry.author : "未知"}</span>
          <span className="mo-mono">{entry.id}</span>
          {update && <span>已安装 {entry.installed_version}</span>}
        </div>
        {!entry.compatible && entry.reason !== null && (
          <p className={styles.pluginReason}>{entry.reason}</p>
        )}
        {update && entry.changelog !== "" && (
          <p className={styles.pluginChangelog}>
            <b>更新说明</b>　{entry.changelog}
          </p>
        )}
      </div>
      <div className={styles.pluginAction}>{action}</div>
    </div>
  );
}

export function SourceManagerModal({
  opened,
  onClose,
  store,
  loading,
  onChanged,
}: {
  opened: boolean;
  onClose: () => void;
  store: PluginStore | undefined;
  loading: boolean;
  onChanged: () => void;
}) {
  const [url, setUrl] = useState("");
  const add = useMutation({
    mutationFn: () => addPluginSource(url.trim()),
    onSuccess: () => {
      setUrl("");
      onChanged();
      notifications.show({ color: "green", message: "已添加插件源" });
    },
  });
  const toggle = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      togglePluginSource(id, enabled),
    onSuccess: (source) => {
      onChanged();
      notifications.show({
        message: source.enabled ? `已启用 ${source.name}` : `已停用 ${source.name}`,
      });
    },
    onError: (error) => notifications.show({ color: "red", message: error.message }),
  });
  const remove = useMutation({
    mutationFn: (source: PluginSource) => removePluginSource(source.id),
    onSuccess: (source) => {
      onChanged();
      notifications.show({ message: `已移除 ${source.name}` });
    },
    onError: (error) => notifications.show({ color: "red", message: error.message }),
  });
  const sources = store?.sources ?? [];
  const official = sources.filter((source) => source.kind === "official");
  const curated = sources.filter((source) => source.kind === "curated");
  const custom = sources.filter((source) => source.kind === "custom");
  const busyToggle = toggle.isPending ? toggle.variables?.id : undefined;
  const busyRemove = remove.isPending ? remove.variables?.id : undefined;

  const row = (source: PluginSource) => (
    <SourceRow
      key={source.id}
      source={source}
      toggling={busyToggle === source.id}
      removing={busyRemove === source.id}
      onToggle={(enabled) => toggle.mutate({ id: source.id, enabled })}
      onRemove={() => remove.mutate(source)}
    />
  );

  return (
    <Modal opened={opened} onClose={onClose} title="管理插件源" size="xl">
      <Stack gap="sm">
        <Text size="sm" c="var(--mo-dim)">
          插件源是 index.json 地址。非官方插件均未审核，安装前需确认信任。
        </Text>
        <div className={styles.sourceGroupHead}>
          <span>内置官方源</span>
        </div>
        <div className={styles.sourceRows}>{official.map(row)}</div>
        <div className={styles.sourceGroupHead}>
          <span>官方收录的社区源</span>
          <span>{curated.length} 个</span>
        </div>
        {curated.length > 0 ? (
          <div className={styles.sourceRows}>{curated.map(row)}</div>
        ) : (
          <Text size="xs" c="var(--mo-muted)">
            暂未收录社区源。
          </Text>
        )}
        <div className={styles.sourceGroupHead}>
          <span>自定义插件源</span>
          <span>{custom.length} 个</span>
        </div>
        {custom.length > 0 ? (
          <div className={styles.sourceRows}>{custom.map(row)}</div>
        ) : (
          <Text size="xs" c="var(--mo-muted)">
            还没有自定义源。
          </Text>
        )}
        {loading && store === undefined && (
          <Text size="sm" c="var(--mo-dim)">
            正在读取插件源…
          </Text>
        )}
        <form
          onSubmit={(event) => {
            event.preventDefault();
            if (url.trim() !== "") {
              add.mutate();
            }
          }}
        >
          <Group align="center" gap="xs" wrap="nowrap">
            <TextInput
              aria-label="自定义插件源地址"
              placeholder="https://example.com/mortis-plugins/index.json"
              value={url}
              onChange={(event) => {
                setUrl(event.currentTarget.value);
                if (add.isError) {
                  add.reset();
                }
              }}
              style={{ flex: 1 }}
              classNames={{ input: "mo-mono" }}
            />
            <Button type="submit" loading={add.isPending} disabled={url.trim() === ""}>
              添加源
            </Button>
          </Group>
        </form>
        {add.isError && (
          <Alert color="red" title="没有添加">
            {add.error.message}
          </Alert>
        )}
        <Text size="xs" c="var(--mo-muted)">
          填入 index.json 地址；移除源不会卸载已安装的插件。
        </Text>
      </Stack>
    </Modal>
  );
}

function SourceRow({
  source,
  toggling,
  removing,
  onToggle,
  onRemove,
}: {
  source: PluginSource;
  toggling: boolean;
  removing: boolean;
  onToggle: (enabled: boolean) => void;
  onRemove: () => void;
}) {
  const meta =
    source.error !== null ? (
      <Text size="xs" c="var(--mo-bad)">
        获取失败：{source.error}
      </Text>
    ) : (
      <Text size="xs" c="var(--mo-muted)">
        {source.plugin_count === null ? "未同步" : `${source.plugin_count} 个插件`}
      </Text>
    );
  let right;
  if (source.kind === "official") {
    right = (
      <Text size="xs" c="var(--mo-muted)">
        不可移除
      </Text>
    );
  } else {
    right = (
      <>
        <Switch
          aria-label={`启用 ${source.name}`}
          checked={source.enabled}
          disabled={toggling}
          onChange={(event) => onToggle(event.currentTarget.checked)}
        />
        {source.kind === "custom" && (
          <Button variant="subtle" color="red" size="xs" loading={removing} onClick={onRemove}>
            移除
          </Button>
        )}
      </>
    );
  }
  return (
    <div className={styles.sourceRow}>
      <div className={styles.sourceRowMain}>
        <div className={styles.sourceRowName}>{source.name}</div>
        <div className={`${styles.sourceRowUrl} mo-mono`}>{source.url}</div>
        {meta}
      </div>
      <div className={styles.sourceRowRight}>{right}</div>
    </div>
  );
}