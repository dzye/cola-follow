import Password from "./sera/password";
import { toast } from "./sera/toast";
import { EditorDialog } from "./overlays";
import { useState, useEffect, type ReactNode } from "react";
import Badge from "./sera/badge";
import Button from "./sera/button";
import Tabs from "./sera/tabs";
import { MultiSelect } from "./sera/multiselector";
import {
  Loading,
  EmptyState,
  Remote,
  Field,
  Secret,
  Message,
  Picker,
  Pager,
  fields,
} from "./ui";
import { api, date, useJob, useRead, type Page } from "./client";
import "./maintenance.css";
import "./media.css";
const object = new URLSearchParams(location.search).get("id") || "";
const kinds: Record<string, string> = {
  "/subtitles": "subtitle",
  "/admin/scrape": "scrape",
  "/notifications": "notify",
  "/admin/notifications": "system_notify",
  "/metadata": "metadata",
};
const titles: Record<string, string> = {
  subtitle: "字幕管理",
  scrape: "媒体刮削",
  notify: "消息通知",
  system_notify: "系统通知",
  metadata: "影视资料",
};
const actions: Record<string, string> = {
  check: "本地体检",
  trial: "单片试刮",
  jav: "番号多源补缺",
  tmdb: "TMDB 电影",
  translate: "补译 NFO",
  match: "核对飞牛路径",
  sync: "同步已有资料到飞牛",
};
const states: Record<string, string> = {
  running: "执行中",
  failed: "失败",
  partial: "待确认",
  skipped: "已跳过",
  handled: "已处理",
  success: "成功",
  unknown: "待核对",
  saved: "已保存",
  missing: "暂无字幕",
  exists: "已有中文",
  review: "待确认",
  ignored: "无需字幕",
};
const sources = { assrt: "射手网", subdl: "SubDL" };
type Policy = {
  enabled: boolean;
  hide: boolean;
  events: string[];
  sources: string[];
  languages: string[];
  formats: string[];
  types: string[];
  external: boolean;
  tag: string;
  category: string;
  hardsub: boolean;
  retry: boolean;
  days: number;
  minutes: number;
  folder: string;
  takeover: boolean;
  images: boolean;
  translate: boolean;
  sync: boolean;
  settle: number;
};
type Run = {
  id: string;
  title: string;
  started: number;
  status: string;
  summary: string;
  hasDetail?: boolean;
};
type Info = {
  writer_verified?: boolean;
  external?: boolean;
  revision: number;
  policy: Policy;
  history: Run[];
  pending: number;
  warning: string;
  events: Record<string, string>;
  sources: string[];
  ocr: boolean;
  write: boolean;
  endpoint: string;
  host: string;
  fnos: boolean;
  due?: number;
};
type Props = { kind: string; data: Info; refresh: () => void };
function Heading({
  loading,
  kind,
  refresh,
  children,
}: {
  kind: string;
  loading: boolean;
  refresh: () => void;
  children?: ReactNode;
}) {
  return (
    <div className="heading">
      <h1>{titles[kind]}</h1>
      <div className="line">
        {children}
        <Button variant="ghost" asChild>
          <a
            href={
              "/tasks/" +
              (["scrape", "system_notify"].includes(kind) ? "system" : "me") +
              "?view=history&kind=" +
              kind
            }
          >
            执行记录
          </a>
        </Button>
        <Button variant="outline" loading={loading} onClick={refresh}>
          刷新
        </Button>
      </div>
    </div>
  );
}
function History({
  rows,
  loading,
  kind = "metadata",
}: {
  rows: Run[];
  loading: boolean;
  kind?: string;
}) {
  const [open, show] = useState("");
  return (
    <section>
      <h2>最近执行</h2>
      {!rows.length && (
        <EmptyState compact loading={loading}>
          暂无执行记录
        </EmptyState>
      )}
      {rows.map((r) => (
        <article key={r.id || r.started + r.summary} className="row">
          <div>
            <strong>{r.title || "影视资料"}</strong>{" "}
            <Badge
              variant={
                r.status === "failed"
                  ? "destructive"
                  : r.status === "running"
                    ? "default"
                    : ["success", "handled", "saved"].includes(r.status)
                      ? "success"
                      : ["unknown", "partial", "review"].includes(r.status)
                        ? "warning"
                        : "secondary"
              }
            >
              {states[r.status] || r.status}
            </Badge>
            <small>{r.summary}</small>
            {!!r.hasDetail && r.id && (
              <>
                <Button
                  variant="link"
                  aria-expanded={open === r.id}
                  onClick={() => show(open === r.id ? "" : r.id!)}
                >
                  {open === r.id ? "收起日志" : "查看日志"}
                </Button>
                {open === r.id && (
                  <Remote<{ detail: string }>
                    path={
                      "/media/" + kind + "/history/" + encodeURIComponent(r.id)
                    }
                  >
                    {(log) => <pre>{log.detail}</pre>}
                  </Remote>
                )}
              </>
            )}
          </div>
          <small>{date(r.started)}</small>
        </article>
      ))}
    </section>
  );
}
function Choice(p: Parameters<typeof Picker>[0]) {
  return (
    <div className="field">
      <span>{p.label}</span>
      <Picker {...p} />
    </div>
  );
}
function Toggle({
  label,
  value,
  set,
}: {
  label: string;
  value: boolean;
  set: (b: boolean) => void;
}) {
  return (
    <Choice
      label={label}
      items={{ off: "关闭", on: "开启" }}
      value={value ? "on" : "off"}
      onChange={(v) => set(v === "on")}
    />
  );
}
function Multiple({
  label,
  value,
  items,
  set,
}: {
  label: string;
  value: string[];
  items: Record<string, string>;
  set: (s: string[]) => void;
}) {
  return (
    <div className="field">
      <span>{label}</span>
      <MultiSelect
        compact
        aria-label={label}
        options={Object.entries(items).map(([value, label]) => ({
          value,
          label,
        }))}
        value={value}
        onValueChange={set}
        placeholder="选择项目"
        searchPlaceholder="查找"
        emptyText="无匹配项"
      />
    </div>
  );
}
function choices(items: string[]) {
  return Object.fromEntries(items.map((x) => [x, x]));
}
function ScanFolder({
  folder,
  host,
  select,
}: {
  folder: string;
  host: string;
  select: (v: string) => void;
}) {
  const { data, error, loading, refresh } = useRead<{
    path: string;
    writable: boolean;
    children: string[];
  }>("/admin/scrape/scan-directory?folder=" + encodeURIComponent(folder));
  return (
    <div className="scan-folder">
      <div className="line">
        <Choice
          label="扫描子目录"
          items={choices([
            ...(folder ? [folder] : []),
            ...(data?.children || []),
          ])}
          value={folder}
          onChange={select}
        />
        {folder && (
          <Button
            type="button"
            variant="outline"
            onClick={() => select(folder.split("/").slice(0, -1).join("/"))}
          >
            上一级
          </Button>
        )}
        <Button
          type="button"
          variant="ghost"
          loading={loading}
          onClick={refresh}
        >
          刷新目录
        </Button>
      </div>
      <small>
        {data?.path || host + "/" + folder}
        {data &&
          folder &&
          (data.writable ? " · 可写" : " · 不可写，请检查容器挂载和目录权限")}
      </small>
      {data && !folder && !data.children.length && (
        <small>媒体根目录下没有可选子目录</small>
      )}
      <Message text={error} />
    </div>
  );
}
function Settings({ kind, data, refresh }: Props) {
  const [confirmSend, askSend] = useState(false);
  const [p, set] = useState(data.policy),
    job = useJob();
  useEffect(() => {
    set(data.policy);
  }, [data.revision]);
  function change(k: keyof Policy) {
    return (v: string | number | boolean | string[]) => {
      set({ ...p, [k]: v });
    };
  }
  function toggle(k: keyof Policy, label: string) {
    return <Toggle label={label} value={!!p[k]} set={change(k)} />;
  }
  const notice = kind.endsWith("notify");
  function test(path: string) {
    void job.run(async () => {
      const r = await api<{ summary?: string }>(path, "POST");
      askSend(false);
      toast.info(r.summary || "已排队，请核对投递结果");
      refresh();
    }, "test");
  }
  return (
    <>
      <form
        onSubmit={(e) => {
          e.preventDefault();

          void job.run(async () => {
            await api("/media/" + kind, "PUT", p, {
              "If-Match": String(data.revision),
            });
            toast.success("已保存");
            refresh();
          });
        }}
      >
        <div className="settings-bar">
          <p className="subtle">
            {notice
              ? "保存后取消未发送的旧消息，只通知新事件。测试会向已绑定的 WXPush 目标发送一条消息。"
              : kind === "subtitle"
                ? "自动处理新记录，85 分及以上可写入视频旁。修改设置会取消等待任务并清空候选。"
                : "递归扫描子目录，按番号补缺。启用后会写入媒体目录。"}
          </p>
          <div className="line">
            {data.due && <small>下次检查 {date(data.due)}</small>}
            <Button loading={job.action === "submit"} disabled={job.busy}>
              保存设置
            </Button>
            {notice && (
              <Button
                type="button"
                variant="outline"
                disabled={job.busy}
                loading={job.action === "test"}
                onClick={() => {
                  if (confirmSend) test("/media/" + kind + "/test");
                  else askSend(true);
                }}
              >
                {confirmSend ? "确认发送测试" : "发送测试消息"}
              </Button>
            )}
            {confirmSend && (
              <Button
                variant="ghost"
                type="button"
                disabled={job.busy}
                onClick={() => askSend(false)}
              >
                取消发送
              </Button>
            )}
          </div>
        </div>
        {kind === "scrape" && (
          <ScanFolder
            folder={p.folder}
            host={data.host}
            select={(v) => {
              job.setError("");
              change("folder")(v);
            }}
          />
        )}
        <div className="mgrid">
          {toggle(
            "enabled",
            notice ? "自动通知" : kind === "scrape" ? "定时扫描" : "自动补字幕",
          )}
          {notice ? (
            <>
              {kind === "notify" && toggle("hide", "隐藏片名")}
              <Multiple
                label="通知事件"
                items={data.events}
                value={p.events}
                set={change("events")}
              />
            </>
          ) : kind === "subtitle" ? (
            <>
              <Multiple
                label="来源优先级"
                items={sources}
                value={p.sources}
                set={change("sources")}
              />
              <Multiple
                label="媒体类型"
                items={{
                  movie: "电影",
                  tv: "剧集",
                  anime: "动漫",
                  documentary: "纪录片",
                }}
                value={p.types}
                set={change("types")}
              />
              <Multiple
                label="语言优先级"
                value={p.languages}
                items={choices(["简英", "简中", "繁英", "繁中"])}
                set={change("languages")}
              />
              <Multiple
                label="格式优先级"
                value={p.formats}
                items={choices(["ass", "srt", "ssa", "vtt"])}
                set={change("formats")}
              />
              {data.external && (
                <>
                  {toggle("external", "同时监听外部下载")}
                  {p.external && (
                    <>
                      <Field
                        label="外部标签"
                        value={p.tag}
                        onChange={(e) => change("tag")(e.target.value)}
                      />
                      <Field
                        label="外部分类"
                        value={p.category}
                        onChange={(e) => change("category")(e.target.value)}
                        hint="会处理符合条件的历史视频。标签和分类都填时须同时匹配。"
                      />
                    </>
                  )}
                </>
              )}
              {toggle("hardsub", "硬字幕抽样")}
              {toggle("retry", "暂无结果时重试")}
              <Field
                label="重试期限（天）"
                type="number"
                min={1}
                max={30}
                required
                value={p.days || ""}
                onChange={(e) => change("days")(+e.target.value)}
              />
            </>
          ) : (
            <>
              <Field
                label="间隔（分钟）"
                type="number"
                required
                min={1}
                max={10080}
                value={p.minutes || ""}
                onChange={(e) => change("minutes")(+e.target.value)}
              />
              <Field
                label="文件稳定期（分钟）"
                type="number"
                required
                min={1}
                max={1440}
                value={p.settle || ""}
                onChange={(e) => change("settle")(+e.target.value)}
              />
              {toggle("images", "补图片")}
              {toggle("translate", "发送简介补译")}
              {toggle("sync", "同步飞牛影视")}
              {data.writer_verified ? (
                <small>新版已独占写入，旧版任务已隔离</small>
              ) : (
                <Choice
                  label="旧版自动刮削"
                  items={{ off: "尚未确认", on: "确认已关闭旧版任务" }}
                  value={p.takeover ? "on" : "off"}
                  onChange={(v) => change("takeover")(v === "on")}
                />
              )}
            </>
          )}
        </div>
      </form>
      {kind === "subtitle" && (
        <>
          <div className="heading settings-section">
            <h2>字幕服务</h2>
            <div className="line">
              {Object.entries(sources).map(([id, name]) => (
                <Button
                  key={id}
                  variant="outline"
                  disabled={job.busy || !data.sources.includes(id)}
                  onClick={() => test("/me/subtitles/test/" + id)}
                >
                  {data.sources.includes(id)
                    ? "测试 " + name
                    : name + " 未配置"}
                </Button>
              ))}
            </div>
          </div>
          <p>
            中文识别模型{data.ocr ? "可用" : "未就绪"} · 字幕写入
            {data.write ? "已授权" : "未授权"}
          </p>
        </>
      )}
      <Message text={job.error} />
    </>
  );
}

type Candidate = {
  id: string;
  site: string;
  lang: string;
  format: string;
  score: number;
  name: string;
  reason: string;
};
type Video = {
  blockedReason?: string;
  checkOnly?: boolean;
  external?: boolean;
  id: string;
  title: string;
  episode: number;
  season: number;
  ready: boolean;
  state?: string;
  summary?: string;
  choiceCount: number;
  queue?: { started: string; due: number; attempts: number };
};
function Videos({ refresh, poll }: { refresh: () => void; poll: () => void }) {
  const [n, go] = useState(1),
    [open, show] = useState(""),
    [candidates, view] = useState(""),
    [site, setSite] = useState("all"),
    [batch, ask] = useState(false),
    job = useJob();
  const list = useRead<Page<Video>>(
    "/me/subtitles?number=" + n + "&recordId=" + encodeURIComponent(object),
  );
  const items = list.data?.items || [],
    ready = items.filter((r) => r.ready && !r.checkOnly && !r.queue);
  function run(
    records: string[],
    action: string,
    extra: Record<string, string> = {},
  ) {
    void job.run(
      async () => {
        const r = await api<{ queued: number }>("/me/subtitles", "POST", {
          records,
          action,
          ...extra,
        });
        toast.info(
          r.queued
            ? "已排队 " + r.queued + " 项"
            : "没有符合条件的视频，请核对选集和下载状态",
        );
        ask(false);
        view("");
        show("");
        list.refresh();
        refresh();
      },
      action === "supplement"
        ? action
        : action + ":" + (extra.choice || records[0]),
    );
  }
  useEffect(() => {
    if (items.some((r) => r.queue && !r.queue.attempts)) {
      const timer = setTimeout(() => {
        list.poll();
        poll();
      }, 2000);
      return () => clearTimeout(timer);
    }
  }, [list.data]);
  return (
    <>
      <div className="heading">
        <h2>{object ? "当前视频" : "下载视频"}</h2>
        <div className="line">
          {object && (
            <Button asChild variant="ghost">
              <a href="/subtitles">全部视频</a>
            </Button>
          )}
          <Button
            variant="outline"
            onClick={() => ask(!batch)}
            disabled={job.busy || !ready.length}
          >
            {batch ? "取消" : object ? "补字幕" : "补本页字幕"}
          </Button>
        </div>
      </div>
      {batch && (
        <div className="line">
          <p>先检查本地，再在线匹配。高分候选将写入视频目录。</p>
          <Button
            disabled={job.busy}
            loading={job.action === "supplement"}
            onClick={() =>
              run(
                ready.map((i) => i.id),
                "supplement",
              )
            }
          >
            确认处理 {ready.length} 项
          </Button>
        </div>
      )}
      <Message
        text={list.error || (!open && !candidates ? job.error : undefined)}
      />

      {!list.error && !list.data && <Loading>正在读取下载记录…</Loading>}
      {list.data && !items.length && (
        <EmptyState loading={list.loading}>暂无可用下载记录</EmptyState>
      )}
      {items.map((r) => (
        <section key={r.id}>
          <article className="row">
            <div>
              <strong>
                {r.title}
                {r.external ? " · 外部" : ""}
                {r.episode
                  ? " · 第 " + r.season + " 季 第 " + r.episode + " 集"
                  : ""}
              </strong>
              <small>
                <Badge
                  variant={
                    r.queue
                      ? "default"
                      : r.state === "failed"
                        ? "destructive"
                        : "secondary"
                  }
                >
                  {r.queue
                    ? r.queue.started
                      ? "执行中"
                      : r.queue.attempts
                        ? "下次重试 " + date(r.queue.due)
                        : "已排队"
                    : !r.ready
                      ? r.blockedReason || "等待下载完成"
                      : r.state
                        ? states[r.state]
                        : "未检查"}
                </Badge>
                {r.checkOnly && " · 仅本地检查"}
                {r.summary ? " · " + r.summary : ""}
              </small>
            </div>
            {(r.choiceCount > 0 ||
              (r.ready && (!r.queue || !!r.queue.attempts))) && (
              <div className="line">
                {r.ready && (!r.queue || !!r.queue.attempts) && (
                  <>
                    <Button
                      variant="outline"
                      disabled={job.busy}
                      loading={job.action === "local:" + r.id}
                      onClick={() => run([r.id], "local")}
                    >
                      本地复查
                    </Button>
                    {!r.checkOnly && (
                      <Button
                        variant="outline"
                        onClick={() => show(open === r.id ? "" : r.id)}
                      >
                        {open === r.id ? "收起" : "在线搜索"}
                      </Button>
                    )}
                    <Button
                      variant="ghost"
                      disabled={job.busy}
                      loading={job.action === "ignore:" + r.id}
                      onClick={() => run([r.id], "ignore")}
                    >
                      无需字幕
                    </Button>
                  </>
                )}
                {r.choiceCount > 0 && (
                  <Button variant="link" onClick={() => view(r.id)}>
                    查看候选（{r.choiceCount}）
                  </Button>
                )}
              </div>
            )}
          </article>
          {open === r.id && (
            <EditorDialog
              title="在线搜索字幕"
              busy={job.busy}
              close={() => {
                show("");
                job.setError("");
              }}
            >
              {" "}
              <form
                onReset={() => {
                  setSite("all");
                  job.setError("");
                }}
                onSubmit={(e) => {
                  e.preventDefault();
                  run([r.id], "search", {
                    site: site === "all" ? "" : site,
                    keyword: fields(e.currentTarget).keyword,
                  });
                }}
              >
                <div className="mgrid">
                  <Field
                    label="关键词"
                    name="keyword"
                    placeholder="默认使用片名和季集"
                  />
                  <Choice
                    label="字幕来源"
                    value={site}
                    onChange={setSite}
                    items={{ all: "按设置顺序", ...sources }}
                  />
                </div>
                <div className="line filter-actions">
                  <Button
                    disabled={job.busy}
                    loading={job.action === "search:" + r.id}
                  >
                    搜索候选
                  </Button>
                  <Button type="reset" variant="outline" disabled={job.busy}>
                    重置
                  </Button>
                </div>
                <small>会向字幕站发送片名或关键词，手动搜索不自动写入。</small>
              </form>
              <Message text={job.error} />
            </EditorDialog>
          )}
          {r.choiceCount > 0 && candidates === r.id && (
            <EditorDialog
              title={"字幕候选 · " + r.title}
              busy={job.busy}
              close={() => {
                view("");
                job.setError("");
              }}
            >
              <Remote<Candidate[]>
                path={"/me/subtitles/" + encodeURIComponent(r.id) + "/choices"}
              >
                {(choices) =>
                  choices.length ? (
                    choices.map((x) => (
                      <article key={x.id} className="row">
                        <div>
                          <strong>
                            {x.score} 分 · {x.lang} · {x.format} · {x.site}
                          </strong>
                          <small>
                            {x.name} · {x.reason}
                          </small>
                        </div>
                        <Button
                          disabled={job.busy || !!r.queue}
                          loading={job.action === "apply:" + x.id}
                          onClick={() => run([r.id], "apply", { choice: x.id })}
                        >
                          确认写入或替换托管字幕
                        </Button>
                      </article>
                    ))
                  ) : (
                    <EmptyState>候选已过期，请重新搜索。</EmptyState>
                  )
                }
              </Remote>
              <Message text={job.error} />
            </EditorDialog>
          )}
        </section>
      ))}
      {list.data && list.data.total > 0 && (
        <Pager
          total={list.data.total}
          next={list.data.nextPage}
          number={n}
          go={(v) => {
            go(v);
            ask(false);
          }}
        />
      )}
    </>
  );
}
type Preview = {
  preview: string;
  videos: string[];
  total: number;
  title: string;
};
function Scrape({ data, refresh }: Props) {
  const [kind, setKind] = useState("check"),
    [folder, set] = useState(""),
    [dir, browse] = useState(""),
    [preview, show] = useState<Preview>(),
    [recursive, recurse] = useState(false),
    [images, pictures] = useState(true),
    [translate, language] = useState(false),
    [sync, push] = useState(false),
    job = useJob();
  const folders = useRead<string[]>(
    "/admin/scrape/folders?folder=" + encodeURIComponent(dir),
  );
  const online = ["jav", "tmdb", "translate"].includes(kind),
    single = kind === "tmdb" || kind === "trial";
  function submit(form: HTMLFormElement) {
    const f = fields(form);
    void job.run(async () => {
      try {
        if (preview) {
          await api("/admin/scrape/run", "POST", { preview: preview.preview });
          show(undefined);
        } else
          show(
            await api<Preview>("/admin/scrape/preview", "POST", {
              kind,
              folder,
              recursive: !single && recursive,
              images,
              translate: kind === "jav" && translate,
              sync: online && sync,
              id: kind === "tmdb" ? +f.tmdb : null,
              settle: +f.settle,
            }),
          );
      } finally {
        refresh();
      }
    });
  }
  return (
    <>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          submit(e.currentTarget);
        }}
      >
        <div className="settings-bar">
          <p className="subtle">
            {kind === "check"
              ? "只读取视频、NFO 与海报状态。"
              : kind === "trial"
                ? "请求在线数据源，仅在临时目录生成文件。"
                : kind === "match"
                  ? "按完整路径只读核对飞牛影视。"
                  : kind === "sync"
                    ? "将本地资料同步至飞牛，原图片不备份。"
                    : kind === "translate"
                      ? "发送已有简介补译，备份后更新 NFO。"
                      : "访问在线数据源，将缺少的元数据写入所选目录。"}
            {online && sync && " 同步飞牛后无法还原原图。"}
          </p>
          <div className="line">
            <Button
              loading={job.busy && !data.pending}
              disabled={job.busy || !!data.pending || preview?.total === 0}
            >
              {preview ? "确认" + actions[kind] : "预览范围"}
            </Button>
            {preview && (
              <Button
                variant="outline"
                type="button"
                onClick={() => show(undefined)}
              >
                取消预览
              </Button>
            )}
            {!!data.pending && (
              <Button
                type="button"
                variant="outline"
                onClick={() =>
                  void job.run(async () => {
                    await api("/admin/scrape/stop", "POST");
                    refresh();
                  })
                }
              >
                请求停止
              </Button>
            )}
          </div>
        </div>
        {preview && (
          <section>
            <strong>
              {preview.title} · {preview.total} 个视频
            </strong>
            {!preview.total && (
              <EmptyState compact>暂无可处理的视频</EmptyState>
            )}
            {preview.videos.map((v) => (
              <p key={v}>{v}</p>
            ))}
            {preview.total > 20 && <small>仅显示前 20 项</small>}
          </section>
        )}
        <fieldset disabled={!!preview || job.busy}>
          <div className="mgrid">
            <Choice
              label="处理方式"
              value={kind}
              items={actions}
              onChange={setKind}
            />
            <Field
              label="媒体子目录"
              name="folder"
              required
              value={folder}
              onChange={(e) => set(e.target.value)}
              placeholder="例如 电影/片名"
            />
            {kind === "tmdb" && (
              <Field
                label="TMDB 电影 ID"
                type="number"
                name="tmdb"
                required
                min={1}
                max={999999999999}
              />
            )}
            <Field
              label="稳定期（分钟）"
              type="number"
              name="settle"
              min={1}
              max={1440}
              required
              defaultValue={10}
            />
            {!single && (
              <Toggle label="递归子目录" value={recursive} set={recurse} />
            )}
            {["jav", "tmdb"].includes(kind) && (
              <Toggle label="下载图片" value={images} set={pictures} />
            )}
            {kind === "jav" && (
              <Toggle label="发送简介补译" value={translate} set={language} />
            )}
            {online && <Toggle label="同步到飞牛" value={sync} set={push} />}
          </div>
          {folders.loading && <Loading>正在读取目录…</Loading>}
          {folders.data && (
            <div className="line">
              {dir && (
                <Button
                  type="button"
                  variant="ghost"
                  onClick={() => browse(dir.split("/").slice(0, -1).join("/"))}
                >
                  上一级
                </Button>
              )}
              {!folders.data.length && !data.warning && (
                <EmptyState compact>无可浏览的子目录</EmptyState>
              )}
              {!!folders.data.length && (
                <Choice
                  label="浏览目录"
                  value={dir}
                  items={choices(folders.data)}
                  onChange={(v) => {
                    browse(v);
                    set(v);
                  }}
                />
              )}
            </div>
          )}
        </fieldset>
        <Message
          text={job.error || (!data.warning && folders.error) || undefined}
        />
      </form>
    </>
  );
}
function Login({ data, refresh }: Props) {
  const job = useJob();
  return (
    <form
      className="settings-form"
      onSubmit={(e) => {
        e.preventDefault();
        const form = e.currentTarget;
        void job.run(async () => {
          const creds = fields(form);
          form.reset();
          await api("/admin/scrape/login", "POST", creds);
          toast.success("飞牛影视授权已保存");
          refresh();
        });
      }}
    >
      <p>
        {data.endpoint || "飞牛影视服务尚未配置"} ·{" "}
        {data.host || "未配置宿主路径"} ·{" "}
        <Badge variant={data.fnos ? "success" : "warning"}>
          {data.fnos ? "已保存授权" : "未授权"}
        </Badge>
      </p>
      <div className="settings-bar">
        <small>
          仅使用飞牛影视账号。登录信息加密保存，密钥与密文在同一数据卷。撤销后暂停扫描。
        </small>
        <div className="line">
          <Button
            loading={job.action === "submit"}
            disabled={job.busy || !data.endpoint}
          >
            登录并保存授权
          </Button>
          {data.fnos && (
            <Button
              type="button"
              variant="outline"
              disabled={job.busy}
              loading={job.action === "revoke"}
              onClick={() =>
                void job.run(async () => {
                  await api("/admin/scrape/login", "DELETE");
                  toast.success("飞牛影视授权已撤销");
                  refresh();
                }, "revoke")
              }
            >
              撤销授权
            </Button>
          )}
        </div>
      </div>
      <div className="settings-grid">
        <Field label="影视账号" name="username" autoComplete="off" required />
        <Secret label="影视密码" name="password" />
      </div>
      <Message text={job.error} />
    </form>
  );
}
type ImportJob = {
  id: string;
  stage: string;
  label: string;
  revision: number;
  updated: number;
  due: number | null;
  summary: string;
  caption?: string;
  attempts: number;
};
type ImportConfig = {
  revision: number;
  host: string;
  tmdb: boolean;
  assrt: boolean;
  subdl: boolean;
  allow_write: boolean;
  allow_scrape: boolean;
  allow_subtitles: boolean;
};
type ImportPlan = Page<ImportJob> & {
  settings?: ImportConfig;
  revision: number;
  enabled: boolean;
  warning: string;
  folder: string;
};
function ImportEditor({
  initial,
  folder,
  refresh,
}: {
  initial: ImportConfig;
  folder: string;
  refresh: () => void;
}) {
  const [dir, setDir] = useState(folder);
  const [parent, browse] = useState(folder.split("/").slice(0, -1).join("/"));
  const folders = useRead<string[]>(
    "/admin/scrape/folders?folder=" + encodeURIComponent(parent),
  );
  const [cfg, set] = useState(initial);
  const job = useJob();
  const headers = { "If-Match": String(initial.revision) };
  const [checks, report] = useState<Record<string, string>>({});
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        const values = fields(e.currentTarget);
        void job.run(async () => {
          await api(
            "/admin/pipeline/settings",
            "PUT",
            {
              tmdb: values.tmdb,
              assrt: values.assrt,
              subdl: values.subdl,
              import_folder: dir,
              allow_write: cfg.allow_write,
              allow_scrape: cfg.allow_scrape,
              allow_subtitles: cfg.allow_subtitles,
            },
            headers,
          );
          toast.success("已保存入库设置");
          refresh();
        });
      }}
    >
      <fieldset disabled={job.busy}>
        <div className="line">
          <Choice
            label="入库子目录"
            items={choices([
              ...new Set([...(dir ? [dir] : []), ...(folders.data || [])]),
            ])}
            value={dir}
            onChange={setDir}
          />
          {parent && (
            <Button
              type="button"
              variant="ghost"
              onClick={() => {
                setDir(parent);
                browse(parent.split("/").slice(0, -1).join("/"));
              }}
            >
              上一级
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            disabled={!dir || dir === parent}
            onClick={() => browse(dir)}
          >
            查看子目录
          </Button>
          <small>
            {initial.host}/{dir}
          </small>
        </div>
        <Message text={folders.error} />
        {folders.data?.length === 0 && <small>没有可选子目录</small>}
        <p>
          选择与飞牛影视独立媒体库根目录一致的可写目录。密钥留空保留原值，ASSRT
          和 SubDL 至少配置一个。
        </p>
        <div className="settings-grid">
          {(["tmdb", "assrt", "subdl"] as const).map((k) => (
            <div className="field" key={k}>
              <label htmlFor={"import-" + k}>
                {
                  {
                    tmdb: "TMDB 读取令牌",
                    assrt: "ASSRT 令牌",
                    subdl: "SubDL 密钥",
                  }[k]
                }
              </label>
              <Password
                name={k}
                id={"import-" + k}
                autoComplete="new-password"
                placeholder={initial[k] ? "已配置" : "未配置"}
                maxLength={k === "tmdb" ? 2048 : 512}
              />
            </div>
          ))}
        </div>
        <small>以下权限也用于其他刮削和字幕任务。</small>
        <div className="settings-grid">
          {(["allow_scrape", "allow_write", "allow_subtitles"] as const).map(
            (k) => (
              <Toggle
                key={k}
                label={
                  {
                    allow_scrape: "在线刮削",
                    allow_write: "写入元数据",
                    allow_subtitles: "字幕处理",
                  }[k]
                }
                value={cfg[k]}
                set={(v) => set({ ...cfg, [k]: v })}
              />
            ),
          )}
        </div>
        <div className="line">
          <Button
            type="submit"
            disabled={!dir}
            loading={job.action === "submit"}
          >
            保存入库设置
          </Button>
          <Button
            type="button"
            variant="outline"
            loading={job.action === "check"}
            onClick={() =>
              void job.run(async () => {
                report({});
                report(
                  (
                    await api<{ results: Record<string, string> }>(
                      "/admin/pipeline/check",
                      "POST",
                      undefined,
                      headers,
                    )
                  ).results,
                );
              }, "check")
            }
          >
            检测已保存配置
          </Button>
        </div>
      </fieldset>
      <Message text={job.error} />
      <div aria-live="polite">
        {Object.entries(checks).map(([name, result]) => (
          <p key={name}>
            {name} · {result}
          </p>
        ))}
      </div>
    </form>
  );
}
function Imports() {
  const [edit, editing] = useState(false);
  const [number, go] = useState(1);
  const [confirm, ask] = useState(false);
  const path = "/admin/pipeline";
  const { data, error, refresh, loading, poll } = useRead<ImportPlan>(
    path + "?number=" + number,
  );
  const job = useJob();
  useEffect(() => {
    if (data?.enabled && !job.busy) {
      const timer = setTimeout(poll, 10000);
      return () => clearTimeout(timer);
    }
  }, [data, job.busy]);
  if (!data)
    return error ? (
      <>
        <Message text={error} />
        <Button variant="outline" loading={loading} onClick={refresh}>
          重试加载
        </Button>
      </>
    ) : (
      <Loading>正在读取入库任务…</Loading>
    );
  const { enabled, revision } = data;
  function change(item?: ImportJob) {
    void job.run(
      async () => {
        if (item)
          await api(path + "/" + item.id + "/retry", "POST", undefined, {
            "If-Match": String(item.revision),
          });
        else
          await api(
            path,
            "PUT",
            { enabled: !enabled, takeover: confirm },
            { "If-Match": String(revision) },
          );
        ask(false);
        toast.success(
          item ? "已提交重试" : enabled ? "已暂停自动入库" : "已开启自动入库",
        );
        refresh();
      },
      item ? "retry:" + item.id : "toggle",
    );
  }
  return (
    <>
      <div className="tc-bar">
        <h2>
          下载后自动入库{" "}
          <Badge variant={enabled ? "success" : "secondary"}>
            {enabled ? "已开启" : "已关闭"}
          </Badge>
        </h2>
        <div className="line">
          <Button asChild variant="ghost">
            <a href="/tasks/system?view=history&kind=pipeline">入库记录</a>
          </Button>
          <Button variant="outline" loading={loading} onClick={refresh}>
            刷新队列
          </Button>
        </div>
      </div>
      {data.settings && !enabled && (
        <Button
          variant="outline"
          onClick={() => {
            editing(!edit);
            ask(false);
          }}
        >
          {edit ? "收起入库设置" : "入库设置"}
        </Button>
      )}
      {edit && data.settings && !enabled && (
        <ImportEditor
          key={data.settings.revision}
          initial={data.settings}
          folder={data.folder}
          refresh={refresh}
        />
      )}
      {data.folder && (
        <p>
          入库目录 · {data.settings?.host}/{data.folder}
        </p>
      )}
      {data.warning && <p className="mwarn">{data.warning}</p>}
      {!enabled && !data.warning && (
        <p>
          仅接收启用后完成的新版下载，并继续未完成的入库任务。向 TMDB
          和字幕源查询资料，复制视频到独立库，保留做种文件。库内其他用户可能看到影片。
        </p>
      )}
      {confirm && (
        <p role="alert">
          请确认目标库已开启自动索引，且与旧版任务隔离。每个视频将额外占用一份存储空间。
        </p>
      )}
      <div className="line">
        <Button
          variant={enabled ? "outline" : "default"}
          loading={job.action === "toggle"}
          disabled={job.busy || (!enabled && (edit || !!data.warning))}
          onClick={() => (enabled || confirm ? change() : ask(true))}
        >
          {enabled
            ? "暂停自动入库"
            : confirm
              ? "确认隔离并开启"
              : "开启自动入库"}
        </Button>
        {confirm && (
          <Button
            variant="ghost"
            onClick={() => ask(false)}
            disabled={job.busy}
          >
            取消
          </Button>
        )}
      </div>
      <Message text={job.error || error} />
      {!data.total && (
        <EmptyState loading={loading} compact>
          暂无入库任务
        </EmptyState>
      )}
      {data.items.map((item) => {
        const held = !item.due && item.stage !== "done";
        return (
          <article className="row" key={item.id}>
            <div>
              <strong>
                {item.label} · {item.id.slice(0, 8)}
                {held ? " · 待核对" : ""}
              </strong>
              <small>
                {item.summary}
                {item.caption && item.caption !== item.summary
                  ? " · " + item.caption
                  : ""}
              </small>
              <small>
                更新于 {date(item.updated)}
                {enabled && item.due && item.attempts
                  ? " · 下次重试 " + date(item.due)
                  : ""}
              </small>
            </div>
            {held && (
              <Button
                variant="outline"
                disabled={job.busy || !enabled}
                loading={job.action === "retry:" + item.id}
                onClick={() => change(item)}
              >
                重试此步骤
              </Button>
            )}
          </article>
        );
      })}
      {data.total > 20 && (
        <Pager
          total={data.total}
          next={data.nextPage}
          number={number}
          go={go}
        />
      )}
    </>
  );
}

function Panel({ kind }: { kind: string }) {
  const { data, error, refresh, loading, poll } = useRead<Info>(
    "/media/" + kind,
  );
  const [tab, select] = useState<string | number | undefined>(
    kind === "scrape" && location.hash === "#pipeline" ? "pipeline" : undefined,
  );
  useEffect(() => {
    if (data?.pending) {
      const t = setTimeout(poll, 2200);
      return () => clearTimeout(t);
    }
  }, [data]);
  if (!data)
    return (
      <>
        <Heading loading={loading} kind={kind} refresh={refresh} />
        {error ? <Message text={error} /> : <Loading>正在加载…</Loading>}
      </>
    );
  const props = { data, kind, refresh },
    settings = <Settings {...props} />;
  let main: ReactNode = settings;
  if (kind === "subtitle" || kind === "scrape")
    main = (
      <Tabs
        className="tc-tabs"
        value={tab}
        onValueChange={(key) => {
          select(key);
          if (kind === "scrape")
            history.replaceState(
              null,
              "",
              location.pathname +
                location.search +
                (key === "pipeline" ? "#pipeline" : ""),
            );
        }}
        items={
          kind === "subtitle"
            ? [
                {
                  id: "videos",
                  name: "字幕任务",
                  content: <Videos refresh={refresh} poll={poll} />,
                },
                { id: "sources", name: "自动字幕与来源", content: settings },
              ]
            : [
                { id: "run", name: "手动处理", content: <Scrape {...props} /> },
                { id: "pipeline", name: "自动入库", content: <Imports /> },
                { id: "auto", name: "定时扫描", content: settings },
                {
                  id: "login",
                  name: "飞牛授权",
                  content: <Login {...props} />,
                },
              ]
        }
      />
    );
  return (
    <>
      {tab === "pipeline" ? (
        <div className="heading">
          <h1>{titles[kind]}</h1>
        </div>
      ) : (
        <Heading loading={loading} kind={kind} refresh={refresh} />
      )}
      {tab !== "pipeline" && data.warning && (
        <p className="mwarn">{data.warning}</p>
      )}
      {tab !== "pipeline" && !!data.pending && (
        <p role="status">等待或执行中 {data.pending} 项</p>
      )}
      {main}
      {tab !== "pipeline" && (
        <History loading={loading} kind={kind} rows={data.history} />
      )}
    </>
  );
}

type Item = {
  id: number;
  title: string;
  original: string;
  date: string;
  genres?: string[];
  regions?: string[];
  rating?: number;
  originalLanguage?: string;
  background?: string;
  overview?: string;
  poster: string | boolean;
  type: string;
  candidate: string;
};
type MetaPrefs = {
  language: string;
  scope: string;
  enabled: boolean;
  minutes: number;
};
function MetadataPolicy() {
  const { data, error, refresh, loading } = useRead<{
    admin: boolean;
    calls: number;
    cache: number;
    policy: MetaPrefs;
    revision: number;
    warning: string;
    history: Run[];
  }>("/media/metadata");
  const [p, change] = useState<MetaPrefs>(),
    job = useJob();
  useEffect(() => change(data?.policy), [data?.revision]);
  if (!p || !data)
    return error ? <Message text={error} /> : <Loading>正在读取设置…</Loading>;
  function test(action: string) {
    void job.run(async () => {
      const r = await api<{ summary: string }>(
        "/admin/metadata/" + action,
        "POST",
      );
      toast.info(r.summary);
      refresh();
    }, action);
  }
  return (
    <>
      <Heading loading={loading} kind="metadata" refresh={refresh}>
        <Button asChild variant="outline">
          <a href="/records">从下载记录关联</a>
        </Button>
        <Button variant="outline" asChild>
          <a href="/subscriptions">从订阅关联</a>
        </Button>
      </Heading>
      {data.warning && <p className="mwarn">{data.warning}</p>}
      <form
        onSubmit={(e) => {
          e.preventDefault();

          void job.run(async () => {
            await api("/media/metadata", "PUT", p, {
              "If-Match": String(data.revision),
            });
            toast.success("已保存");
            refresh();
          });
        }}
      >
        <div className="settings-bar">
          <p className="subtle">
            仅按管理员配置的可信 TMDB ID 查询新增条目，保留人工修改。
          </p>
          <Button loading={job.action === "submit"} disabled={job.busy}>
            保存设置
          </Button>
        </div>
        <div className="mgrid">
          <Toggle
            label="自动补全"
            value={p.enabled}
            set={(enabled) => change({ ...p, enabled })}
          />
          <Choice
            label="范围"
            value={p.scope}
            onChange={(scope) => change({ ...p, scope })}
            items={{
              subscriptions: "新订阅",
              records: "新下载",
              both: "新订阅和下载",
            }}
          />
          <Choice
            label="资料语言"
            value={p.language}
            onChange={(language) => change({ ...p, language })}
            items={{
              "zh-CN": "简体中文",
              "zh-TW": "繁體中文",
              "en-US": "English",
            }}
          />
          <Field
            type="number"
            label="间隔（分钟）"
            min={15}
            max={1440}
            required
            value={p.minutes || ""}
            onChange={(e) => change({ ...p, minutes: +e.target.value })}
          />
        </div>
      </form>
      {data.admin && (
        <>
          <div className="heading settings-section">
            <h2>TMDB 服务</h2>
            <div className="line">
              {Object.entries({
                api: "测试公开条目",
                image: "测试海报",
                clear: "清除共享缓存",
              }).map(([k, v]) => (
                <Button
                  variant="outline"
                  disabled={job.busy}
                  key={k}
                  loading={job.action === k}
                  onClick={() => test(k)}
                >
                  {v}
                </Button>
              ))}
            </div>
          </div>
          <small>
            本次启动后请求 {data.calls} 次 · 当前缓存 {data.cache} 项
          </small>
        </>
      )}
      <Message text={job.error} />

      <History loading={loading} rows={data.history} />
    </>
  );
}
function Metadata() {
  const { data, error, refresh, loading } = useRead<{
    title: string;
    season: number;
    ready: boolean;
    current?: Item;
    canUndo: boolean;
    revision: number;
    history: Run[];
  }>("/me/metadata/" + encodeURIComponent(object));
  const [expanded, expand] = useState("");
  const [result, set] = useState<Item[]>(),
    [type, select] = useState(""),
    [language, choose] = useState("zh-CN"),
    job = useJob();
  function save(action: string, candidate?: string) {
    void job.run(
      async () => {
        await api(
          "/me/metadata",
          "POST",
          { object, action, candidate },
          { "If-Match": String(data?.revision) },
        );
        toast.success(
          action === "bind"
            ? "已关联影视资料"
            : action === "undo"
              ? "已撤销上次修改"
              : "已恢复原名",
        );
        set(undefined);
        refresh();
      },
      action + ":" + (candidate || ""),
    );
  }
  function description(m: Item) {
    return (
      <>
        {" "}
        <small>
          {[
            m.originalLanguage,
            ...(m.regions || []),
            ...(m.genres || []),
            m.rating ? "TMDB " + m.rating + " / 10" : "",
          ]
            .filter(Boolean)
            .join(" · ")}
        </small>
        <p>{m.overview}</p>
      </>
    );
  }
  function card(m: Item) {
    return (
      <article className="row" key={m.id}>
        <div className="media-summary">
          {m.poster && (
            <img
              alt=""
              src={
                "/api/v2/me/poster/" +
                encodeURIComponent(object) +
                (m.candidate
                  ? "?candidate=" + encodeURIComponent(m.candidate)
                  : "?v=" + data?.revision)
              }
              onError={(e) => (e.currentTarget.hidden = true)}
            />
          )}
          <div>
            <strong>
              {m.title} · {m.date}
            </strong>
            <small>
              {m.original} · TMDB {m.type === "tv" ? "剧集" : "电影"} #{m.id}
            </small>
            {m.candidate ? (
              <>
                <Button
                  variant="link"
                  aria-expanded={expanded === m.candidate}
                  onClick={() =>
                    expand(expanded === m.candidate ? "" : m.candidate)
                  }
                >
                  {expanded === m.candidate ? "收起" : "详情"}
                </Button>
                {expanded === m.candidate && (
                  <Remote<Item>
                    path={
                      "/me/metadata/" +
                      encodeURIComponent(object) +
                      "/candidate?candidate=" +
                      encodeURIComponent(m.candidate)
                    }
                  >
                    {description}
                  </Remote>
                )}
              </>
            ) : (
              description(m)
            )}
            {!m.candidate && m.background && (
              <img
                style={{ width: "min(100%,480px)" }}
                alt=""
                src={
                  "/api/v2/me/poster/" +
                  encodeURIComponent(object) +
                  "?background=true&v=" +
                  data?.revision
                }
                onError={(e) => (e.currentTarget.hidden = true)}
              />
            )}
          </div>
        </div>
        {m.candidate ? (
          <Button
            disabled={job.busy}
            variant="outline"
            loading={job.action === "bind:" + m.candidate}
            onClick={() => save("bind", m.candidate)}
          >
            确认关联
          </Button>
        ) : (
          <Button
            variant="outline"
            disabled={job.busy}
            loading={job.action === "clear:"}
            onClick={() => save("clear")}
          >
            恢复原名
          </Button>
        )}
      </article>
    );
  }
  return (
    <>
      <Heading loading={loading} kind="metadata" refresh={refresh}>
        {object && (
          <Button variant="ghost" asChild>
            <a href="/metadata">自动补全设置</a>
          </Button>
        )}
      </Heading>
      <Message text={error} />
      {!data && !error && <Loading />}
      {data && (
        <>
          <div className="line">
            <strong>原名 · {data.title}</strong>
            {data.canUndo && (
              <Button
                variant="ghost"
                disabled={job.busy}
                loading={job.action === "undo:"}
                onClick={() => save("undo")}
              >
                撤销上次修改
              </Button>
            )}
          </div>
          {data.current && card(data.current)}
          {!data.ready && (
            <p className="mwarn">尚未配置 TMDB 读取令牌，继续显示原有资料。</p>
          )}
          <form
            onReset={() => {
              select("");
              choose("zh-CN");
              set(undefined);
              job.setError("");
            }}
            onSubmit={(e) => {
              e.preventDefault();
              const f = fields(e.currentTarget);
              void job.run(async () => {
                set(undefined);
                try {
                  set(
                    await api<Item[]>("/me/metadata/search", "POST", {
                      object,
                      type: type || (data.season ? "tv" : "movie"),
                      query: f.query,
                      year: +f.year || null,
                      id: +f.tmdb || null,
                      language,
                    }),
                  );
                } finally {
                  refresh();
                }
              }, "search");
            }}
          >
            <div className="mgrid">
              <Field
                label="片名"
                defaultValue={data.title}
                name="query"
                maxLength={80}
              />
              <Choice
                label="类型"
                value={type || (data.season ? "tv" : "movie")}
                items={{ movie: "电影", tv: "剧集" }}
                onChange={select}
              />
              <Field
                label="年份"
                type="number"
                name="year"
                min={1880}
                max={2200}
              />
              <Field
                label="指定 TMDB ID"
                name="tmdb"
                type="number"
                min={1}
                max={999999999999}
              />
              <Choice
                label="语言"
                value={language}
                items={{
                  "zh-CN": "简体中文",
                  "zh-TW": "繁體中文",
                  "en-US": "English",
                }}
                onChange={choose}
              />
            </div>
            <div className="line filter-actions">
              <Button disabled={job.busy} loading={job.action === "search"}>
                查询资料
              </Button>
              <Button type="reset" variant="outline" disabled={job.busy}>
                重置
              </Button>
            </div>
            <small>只更改本账号的显示，不改下载规则和媒体文件。</small>
          </form>
          <Message text={job.error} />
          {result && !result.length && (
            <EmptyState kind="filtered">
              没有匹配结果，请尝试原名、年份或 TMDB ID。
            </EmptyState>
          )}
          {result?.map(card)}
          <History loading={loading} rows={data.history} />
          <small>
            This product uses the TMDB API but is not endorsed or certified by
            TMDB.
          </small>
        </>
      )}
    </>
  );
}
export default function Media({ route }: { route: string }) {
  return (
    <section className="tc maintenance media-page">
      {route === "/metadata" ? (
        object ? (
          <Metadata />
        ) : (
          <MetadataPolicy />
        )
      ) : (
        <Panel kind={kinds[route]} />
      )}
    </section>
  );
}
