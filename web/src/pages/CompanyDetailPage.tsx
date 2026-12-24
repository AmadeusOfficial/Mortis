import {
  Alert,
  Button,
  Group,
  Loader,
  Modal,
  SimpleGrid,
  TextInput,
  Textarea,
} from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router";
import {
  type CompanyDetail,
  type CompanyUpdate,
  fetchCompany,
  updateCompany,
} from "../api";
import { PosterCard } from "../components/PosterCard";
import { PageBackdrop } from "../components/detail/PageBackdrop";
import { Pill } from "../components/ui";
import { useDataTypes } from "../dataTypes";
import { IconCompany } from "../icons";
import classes from "./CompanyDetailPage.module.css";

function yearSpan(company: CompanyDetail): string | null {
  if (company.year_start === null && company.year_end === null) {
    return null;
  }
  if (company.year_start === null) {
    return String(company.year_end);
  }
  if (company.year_end === null) {
    return String(company.year_start);
  }
  return company.year_start === company.year_end
    ? String(company.year_start)
    : `${company.year_start} – ${company.year_end}`;
}

export function CompanyDetailPage() {
  const { companyId = "" } = useParams();
  const queryClient = useQueryClient();
  const dataTypes = useDataTypes();
  const [editing, setEditing] = useState<"edit" | "alias" | null>(null);
  const [nameDraft, setNameDraft] = useState("");
  const [aliasesDraft, setAliasesDraft] = useState("");
  const [websiteDraft, setWebsiteDraft] = useState("");
  const [logoDraft, setLogoDraft] = useState("");

  const company = useQuery({
    queryKey: ["company", companyId],
    queryFn: () => fetchCompany(companyId),
    enabled: companyId !== "",
  });

  const save = useMutation({
    mutationFn: (body: CompanyUpdate) => updateCompany(companyId, body),
    onSuccess: (updated) => {
      queryClient.setQueryData(["company", companyId], updated);
      void queryClient.invalidateQueries({ queryKey: ["item"] });
      notifications.show({ message: "会社信息已保存", color: "teal" });
      setEditing(null);
    },
    onError: (error) => {
      notifications.show({
        color: "red",
        title: "保存失败",
        message: error instanceof Error ? error.message : String(error),
      });
    },
  });

  if (company.isPending) {
    return (
      <div className={classes.center}>
        <Loader size="sm" />
      </div>
    );
  }
  if (company.isError || company.data === undefined) {
    return (
      <Alert color="red" title="打不开这个会社">
        {company.error instanceof Error ? company.error.message : "没有这个会社"}
      </Alert>
    );
  }

  const detail = company.data;
  const posters = detail.works
    .map((work) => work.poster_url)
    .filter((url): url is string => url !== null && url !== "");
  const type = dataTypes.data?.find((entry) => entry.id === detail.data_type_id);
  const span = yearSpan(detail);

  const openEditor = (mode: "edit" | "alias") => {
    setNameDraft(detail.name);
    setAliasesDraft(detail.aliases.join("\n"));
    setWebsiteDraft(detail.website ?? "");
    setLogoDraft(detail.logo_url ?? "");
    setEditing(mode);
  };

  const submit = () => {
    save.mutate({
      name: nameDraft.trim(),
      aliases: aliasesDraft
        .split(/\r?\n/)
        .map((alias) => alias.trim())
        .filter((alias) => alias !== ""),
      website: websiteDraft.trim() === "" ? null : websiteDraft.trim(),
      logo_url: logoDraft.trim() === "" ? null : logoDraft.trim(),
    });
  };

  return (
    <div className={classes.pageRoot}>
      <PageBackdrop url={detail.backdrop_url} />

      <Link
        to={detail.library_id !== null ? `/libraries/${detail.library_id}` : "/libraries"}
        className={classes.crumb}
      >
        ‹ {type?.name ?? "媒体库"}
      </Link>

      <div className={classes.hero}>
        <div className={classes.collage} aria-label="会社作品拼贴封面">
          {posters.length > 0 ? (
            posters.slice(-4).map((url, index) => (
              <img key={`${url}-${index}`} src={url} alt="" />
            ))
          ) : (
            <div className={classes.collageBlank}>
              <IconCompany size={32} />
            </div>
          )}
        </div>
        <div className={classes.heroText}>
          <h1 className={classes.title}>{detail.name}</h1>
          {detail.aliases.length > 0 && (
            <div className={classes.subtitle}>{detail.aliases.join(" · ")}</div>
          )}
          <div className={classes.meta}>
            <Pill tone="accent">{detail.work_count} 部作品</Pill>
            {span !== null && <Pill>{span}</Pill>}
          </div>
          <div className={classes.actions}>
            <Button variant="default" size="sm" onClick={() => openEditor("edit")}>
              编辑会社
            </Button>
            <Button variant="default" size="sm" onClick={() => openEditor("alias")}>
              添加别名
            </Button>
          </div>
        </div>
      </div>

      <div className={classes.section}>
        <div className={classes.worksHead}>
          <h3>本库作品</h3>
          <small>
            {detail.work_count} 部 · 按发售日从旧到新
          </small>
        </div>
        {detail.works.length === 0 ? (
          <div className={classes.empty}>这个会社还没有作品</div>
        ) : (
          <SimpleGrid cols={{ base: 3, sm: 5, md: 6, lg: 7 }}>
            {detail.works.map((work) => (
              <PosterCard key={work.id} item={work} />
            ))}
          </SimpleGrid>
        )}
        <div className={classes.foot}>
          作品按刮削到的「开发」信息自动聚合，新刮削到的作品会自动出现在这里。
        </div>
      </div>

      <Modal
        opened={editing !== null}
        onClose={() => {
          if (!save.isPending) {
            setEditing(null);
          }
        }}
        title={editing === "alias" ? "添加会社别名" : "编辑会社"}
        centered
        size="md"
      >
        <div className={classes.form}>
          <TextInput
            label="显示名称"
            description="莫提斯里显示的中文名，例如「紫社」"
            value={nameDraft}
            onChange={(event) => setNameDraft(event.currentTarget.value)}
            maxLength={120}
            required
          />
          <Textarea
            label="别名"
            description="每行一个；用于把不同来源的写法归到同一家会社"
            value={aliasesDraft}
            onChange={(event) => setAliasesDraft(event.currentTarget.value)}
            autosize
            minRows={4}
            maxRows={8}
          />
          <TextInput
            label="官网"
            description="可选，填 http:// 或 https:// 开头的地址"
            placeholder="https://"
            value={websiteDraft}
            onChange={(event) => setWebsiteDraft(event.currentTarget.value)}
          />
          <TextInput
            label="图标地址"
            description="可选，填会社 logo 的图片地址；不填就用默认线性图标"
            placeholder="https://"
            value={logoDraft}
            onChange={(event) => setLogoDraft(event.currentTarget.value)}
          />
          <Group justify="flex-end" gap="xs" mt="xs">
            <Button
              variant="default"
              disabled={save.isPending}
              onClick={() => setEditing(null)}
            >
              取消
            </Button>
            <Button
              loading={save.isPending}
              disabled={nameDraft.trim() === ""}
              onClick={submit}
            >
              保存
            </Button>
          </Group>
        </div>
      </Modal>
    </div>
  );
}