import { toast } from "./sera/toast";
import { FolderPicker } from "./connections";
import { EditorDialog } from "./overlays";
import { DownloadStatus, type DownloadEvidence } from "./download-status";
import { useState, useEffect, useRef } from "react";
import Button from "./sera/button";
import Card from "./sera/card";
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuItem,
} from "./sera/dropdown";
import Search from "./sera/search";
import Badge from "./sera/badge";
import { api, useRead, useJob, date, percent, type Page } from "./client";
import {
  Loading,
  EmptyState,
  SiteSelect,
  Message,
  Picker,
  Pager,
  Field,
  fields,
} from "./ui";
import { kinds, type Site } from "./sites";

type Work = {
  id: string;
  release: string;
  hasRecord?: boolean;
  episodeCount: number;
  label: string;
  reason: string;
  hr: number | null;
  quality: string;
  cost: string;
  seeds: number | null;
  size: number;
  site: string;
};
function supports(site: Site, kind: string) {
  return (site.supportedKinds ?? [site.kind]).includes(kind);
}
type Preview = Omit<Work, "id" | "episodeCount"> & {
  episodes: number[];
  title: string;
  free: boolean;
  verificationId: string;
  season: number;
  follow: boolean;
  sample: boolean;
  rule: string;
  files: { episode: number; name: string; size: number }[];
  partial: boolean;
};
type DownloadRow = {
  id: string;
  title: string;
  season: number;
  episode: number;
  site: string;
  created: number;
  status: string;
  progress?: number | null;
};
type Row = DownloadEvidence & {
  editable?: boolean;
  legacy?: boolean;
  quality?: string;
  seedSeconds?: number | null;
  startMode?: string;
  recordedEpisodes?: number;
  advance?: boolean;
  metadata?: {
    object?: string;
    original?: string;
    genres?: string[];
    rating?: number;
    overview?: string;
    title: string;
    year: string;
    poster: boolean;
    revision: number;
  };
  sources: string[];
  sourceMode?: SourceMode;
  interval: number;
  switch: boolean;
  due: number | null;
  phase: string;
  cleaned?: number;
  transfer: string;
  checked: number | null;
  canResume: boolean;
  history: {
    at: number;
    source: string;
    target: string;
    minutes: number;
    hits: number;
  }[];
  episodes: number[];
  pinned: boolean;
  protection: string;
  importStatus?: string;
  note: string;
  changes: number;
  category: string;
  query: string;
  id: string;
  title: string;
  season: number;
  episode: number;
  start: number;
  created: number;
  kind: string;
  state: string;
  status: string;
  revision: number;
  automatic: boolean;
  summary: string;
  sample: boolean;
  release: string;
  site: string;
  progress: number | null;
};
type Report = {
  site: string;
  label: string;
  error?: string;
  more: boolean;
};
type Results = { items: Work[]; sources: Report[] };
const states: Record<string, string> = {
  cleaned: "已清理",
  sample: "模拟已接收",
  legacy_paused: "已停止",
  legacy_seeding: "下载器等待上传",
  configuring: "选集待核对",
  cleaning: "清理待核对",
  detached: "已脱离做种",
  accepted: "已接收",
  unknown: "等待核对",
  queued: "待处理",
};
const transfers: Record<string, string> = {
  paused: "已暂停",
  waiting: "排队中",
  stalled: "等待连接",
  checking: "校验中",
  moving: "移动中",
  downloading: "下载中",
  uploading: "上传中",
  seeding: "等待上传",
  missing: "文件缺失",
  error: "下载器报错",
  unknown: "等待核对",
};
function status(row: DownloadRow) {
  return transfers[row.status] || states[row.status] || "待核对";
}
function SeedCount({ seeds }: { seeds: number | null }) {
  return (
    <Badge
      size="sm"
      variant={
        seeds == null ? "secondary" : seeds === 0 ? "warning" : "success"
      }
    >
      {seeds == null ? "做种未知" : "做种 " + seeds + " 人"}
    </Badge>
  );
}

function describe(w: Work | Preview) {
  const count = "episodes" in w ? w.episodes.length : w.episodeCount;
  return [
    w.label,
    count > 1 ? count + " 集" : "",
    w.quality,
    w.cost,
    w.hr === 1 ? "有保种标记" : w.hr === null ? "保种状态未知" : "",
    w.size ? (w.size / 1024 ** 3).toFixed(2) + " GB" : "",
  ]
    .filter(Boolean)
    .join(" · ");
}
function useSchedule(initial?: Row) {
  const [minutes, setMinutes] = useState(String(initial?.interval ?? 30));
  const [fallback, setFallback] = useState(initial?.switch ? "on" : "off");
  const valid =
    Number.isInteger(Number(minutes)) &&
    Number(minutes) >= 15 &&
    Number(minutes) <= 1440;
  return {
    reset(interval = 30) {
      setMinutes(String(interval));
      setFallback("off");
    },
    valid,
    values: (auto: boolean, multi: boolean) => ({
      interval: auto ? Number(minutes) : 30,
      switch: auto && multi && fallback === "on",
    }),
    controls: (multi: boolean) => (
      <>
        <Field
          label="检查间隔（分钟）"
          name="interval"
          type="number"
          min={15}
          max={1440}
          value={minutes}
          required
          onChange={(e) => setMinutes(e.target.value)}
          hint="15 至 1440 分钟"
        />
        {multi && (
          <div className="field">
            跨站换源
            <Picker
              label="跨站换源"
              items={{ off: "关闭", on: "停滞时按站点优先级换源" }}
              value={fallback}
              onChange={setFallback}
            />
            <small>
              只处理开启后追更新增的零传输任务。换源会暂停原任务并保留文件。
            </small>
          </div>
        )}
      </>
    ),
  };
}
function volume(n: number) {
  return n < 1024 ** 2
    ? (n / 1024).toFixed(1) + " KiB"
    : n < 1024 ** 3
      ? (n / 1024 ** 2).toFixed(1) + " MiB"
      : (n / 1024 ** 3).toFixed(2) + " GiB";
}
type SourceMode = "global" | "custom";
function followOptions(sites: Site[], kind: string, sample: boolean) {
  return sites.filter(
    (s) =>
      (s.followKinds ? s.followKinds.includes(kind) : supports(s, kind)) &&
      s.follow &&
      s.ready &&
      s.sample === sample,
  );
}
function orderedOptions(options: Site[], ids: string[]) {
  return ids.flatMap((id) => options.filter((site) => site.id === id));
}
function OrderedSites({
  options,
  selected,
  select,
  first,
  auto = false,
}: {
  options: Site[];
  selected: string[];
  select: (ids: string[]) => void;
  first?: string;
  auto?: boolean;
}) {
  function move(i: number, delta: number) {
    const next = [...selected];
    next.splice(i + delta, 0, ...next.splice(i, 1));
    select(next);
  }
  return (
    <>
      <SiteSelect
        aria-label="追更站点"
        requiredSite={first}
        value={selected}
        options={options.map((s) => ({ value: s.id, label: s.label }))}
        onValueChange={select}
        placeholder={auto ? "自动选站（可多选）" : "选择追更站点"}
        emptyText="没有匹配的追更站点"
      />
      {selected.length > 1 && (
        <ol className="follow-order" aria-label="追更顺序">
          {selected.map((id, i) => {
            const name = options.find((s) => s.id === id)?.label ?? id;
            return (
              <li key={id}>
                <span>
                  {i + 1}. {name}
                </span>
                <Button
                  type="button"
                  variant="outline"
                  aria-label={"上移 " + name}
                  disabled={i === 0}
                  onClick={() => move(i, -1)}
                >
                  上移
                </Button>
                <Button
                  type="button"
                  variant="outline"
                  aria-label={"下移 " + name}
                  disabled={i === selected.length - 1}
                  onClick={() => move(i, 1)}
                >
                  下移
                </Button>
              </li>
            );
          })}
        </ol>
      )}
    </>
  );
}
function FollowScope({
  mode,
  change,
  options,
  selected,
  select,
  first,
}: {
  mode: SourceMode;
  change: (v: SourceMode) => void;
  options: Site[];
  selected: string[];
  select: (v: string[]) => void;
  first?: string;
}) {
  return (
    <>
      <div className="field">
        追更来源
        <Picker
          label="追更来源"
          value={mode}
          onChange={(v) => change(v as SourceMode)}
          items={{ global: "跟随全局站点优先级", custom: "自定义追更站点" }}
        />
      </div>
      {mode === "global" ? (
        options.length > 0 && (
          <small className="source-order">
            优先补缺 · {options.map((s) => s.label).join(" → ")}
          </small>
        )
      ) : (
        <div className="field">
          追更站点
          <OrderedSites
            options={options}
            selected={selected}
            select={select}
            first={first}
          />
          {first && <small>首次下载站点需保留，订阅后可调整。</small>}
        </div>
      )}
    </>
  );
}
export function Find() {
  const { data, error } = useRead<{ items: Site[] }>("/sources");
  const [kind, changeKind] = useState("tv"),
    [q, query] = useState(""),
    [season, setSeason] = useState("1"),
    [quality, setQuality] = useState("all"),
    [free, cost] = useState("all");
  const [scope, select] = useState<string[]>(),
    [batches, setBatches] = useState<Results[]>([]),
    [limit, setLimit] = useState(10),
    [choice, choose] = useState<Preview>(),
    [episodes, pick] = useState<number[]>([]);
  const episode = episodes[0];
  const plan = useSchedule();
  const {
    data: destinations,
    error: directoryError,
    loading: readingDirectories,
  } = useRead<{
    defaultPath?: string;
    defaults?: Record<string, string>;
    browseRoot?: string;
    items: { id: string; revision: number; label: string }[];
    interval: number;
  }>("/destinations");
  const [overrideDirectory, selectDirectory] = useState<string>();
  const suggested = destinations?.items.find(
    (d) => d.id === destinations.defaults?.[kind],
  );
  const directory =
    overrideDirectory ??
    (suggested
      ? JSON.stringify({ id: suggested.id, revision: suggested.revision })
      : "default");
  const [requestKey, key] = useState(""),
    [pending, hold] = useState(""),
    [selectedHit, setSelectedHit] = useState("");
  const [mode, schedule] = useState("auto"),
    [range, expand] = useState<SourceMode>("global"),
    [custom, setCustom] = useState<string[]>([]),
    [page, number] = useState(1);
  const job = useJob();
  const sites = data?.items.filter((s) => supports(s, kind)) ?? [];
  const selected =
    scope ??
    sites
      .filter((s) => s.sample && s.ready)
      .slice(0, 1)
      .map((s) => s.id);
  const targets = sites.filter((s) => s.ready && selected.includes(s.id));
  const searching = job.action === "search";
  const finder = useRef<HTMLDivElement>(null);
  // A site page can hold many more rows than one screen. Keep the original
  // work IDs and page boundaries when loading a further batch from the sites.
  const screens = batches.flatMap((batch) =>
    Array.from(
      { length: Math.max(1, Math.ceil(batch.items.length / limit)) },
      (_, i) => ({
        sources: batch.sources,
        items: batch.items.slice(i * limit, (i + 1) * limit),
      }),
    ),
  );
  const results = screens[page - 1];
  const last = batches.at(-1);
  const more = batches.length < 100 && last?.sources.some((r) => r.more);
  function flip(n: number) {
    if (job.busy) return;
    if (n > screens.length) {
      if (more) search(batches.length + 1);
      return;
    }
    number(n);
    finder.current?.scrollIntoView({ block: "start" });
  }
  const [movieNotification, toggleNotification] = useState("off");
  function clear() {
    toggleNotification("off");
    choose(undefined);
    setBatches([]);
    number(1);
    setSelectedHit("");
    hold("");
    schedule("auto");
    expand("global");
    job.setError("");
  }
  function search(p = 1, only?: string) {
    if (!q.trim() || !targets.length || job.busy) return;
    job.setError("");
    void job.run(async () => {
      const requested = targets.filter((s) =>
        only
          ? s.id === only
          : p === 1 || last?.sources.some((r) => r.site === s.id && r.more),
      );
      const next = await api<Results>("/searches", "POST", {
        query: q,
        kind,
        season: Number(season),
        quality: quality === "all" ? "" : quality,
        freeOnly: free === "free",
        page: p,
        sites: requested.map((s) => s.id),
        revisions: Object.fromEntries(requested.map((s) => [s.id, s.revision])),
      });
      if (only) select([only]);
      if (p === 1 || only) {
        number(1);
        setBatches([next]);
      } else {
        number(screens.length + 1);
        setBatches([...batches, next]);
        finder.current?.scrollIntoView({ block: "start" });
      }
    }, "search");
  }
  function verify(w: Work) {
    void job.run(async () => {
      toast.dismiss("verify-error");
      let info: Preview;
      try {
        info = await api<Preview>("/resource-verifications", "POST", {
          work: w.id,
        });
      } catch (error) {
        toast.error("下载核验失败 · " + w.release, {
          id: "verify-error",
          description:
            error instanceof Error ? error.message : "未收到核验结果，请重试。",
          duration: Infinity,
        });
        return;
      }
      // randomUUID is unavailable on NAS HTTP origins. Keep one key across retries.
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      key(Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join(""));
      choose(info);
      pick(
        info.partial
          ? [info.sample && info.episodes.includes(8) ? 8 : info.episodes[0]]
          : info.episodes,
      );
      plan.reset(info.sample ? 30 : destinations?.interval);
      selectDirectory(undefined);
      schedule("auto");
      expand("global");
      setCustom([info.site]);
      setSelectedHit(w.id);
    }, "verify:" + w.id);
  }
  function submit(action: string) {
    if (!choice) return;
    hold(action);
    void job.run(async () => {
      const r = await api<Row>(
        "/me/" + action,
        "POST",
        {
          verificationId: choice.verificationId,
          ...(directory === "default"
            ? {}
            : { destination: JSON.parse(directory) }),
          notify:
            kind === "movie" && episode === 0 && movieNotification === "on",
          episode,
          episodes,
          ...plan.values(
            action === "subscriptions" && mode === "auto",
            canSwitch,
          ),
          automatic: action === "subscriptions" && mode === "auto",
          ...(action === "subscriptions"
            ? {
                sourceMode: range,
                ...(range === "custom"
                  ? {
                      sources: Object.fromEntries(
                        multi.map((s) => [s.id, s.revision]),
                      ),
                    }
                  : {}),
              }
            : {}),
        },
        { "Idempotency-Key": requestKey },
      );
      const received = r.state === "accepted";
      const message =
        action === "subscriptions"
          ? "已创建订阅"
          : r.episodes.length > 1
            ? "已提交 " + r.episodes.length + " 集"
            : "下载任务已提交";
      const notify = received ? toast.success : toast.warning;
      notify(received ? message : "提交结果待核对", {
        description:
          choice.release +
          " · " +
          (received ? status(r) : states[r.state] || "请查看下载记录"),
        duration: received ? 4500 : Infinity,
        action: {
          label: "查看下载记录",
          onClick: () => location.assign("/records"),
        },
      });
      setBatches((prev) =>
        prev.map((batch) => ({
          ...batch,
          items: batch.items.map((hit) =>
            hit.id === selectedHit ? { ...hit, hasRecord: true } : hit,
          ),
        })),
      );
      choose(undefined);
      hold("");
    });
  }
  const eligible = followOptions(sites, kind, !!choice?.sample);
  const multi =
    range === "global" ? eligible : orderedOptions(eligible, custom);
  const canSwitch =
    multi.some((s) => s.id === choice?.site && s.handoff) &&
    multi.filter((s) => s.handoff).length >= 2;
  return (
    <>
      {choice && (
        <EditorDialog
          title="确认资源"
          close={() => {
            hold("");
            choose(undefined);
            job.setError("");
          }}
          busy={job.busy}
          wide
        >
          {" "}
          <strong data-autofocus tabIndex={-1}>
            {choice.release}
          </strong>
          <p className="subtle">
            <SeedCount seeds={choice.seeds} /> {describe(choice)}
          </p>
          <p>{choice.rule}</p>
          {!choice.free && (
            <p>本次下载可能计入站点流量。请确认费用和保种要求。</p>
          )}
          <div inert={!!pending}>
            {!choice.sample && (
              <div className="field">
                {directoryError && <Message text={directoryError} />}
                {destinations ? (
                  <>
                    下载目录
                    <Picker
                      label="下载目录"
                      value={directory}
                      onChange={selectDirectory}
                      items={{
                        default: destinations.defaultPath
                          ? "默认目录 · " + destinations.defaultPath
                          : "默认目录",
                        ...(directory !== "default" &&
                        JSON.parse(directory).path
                          ? { [directory]: JSON.parse(directory).path }
                          : {}),
                        ...Object.fromEntries(
                          destinations.items.map(({ id, revision, label }) => [
                            JSON.stringify({ id, revision }),
                            label,
                          ]),
                        ),
                      }}
                    />
                    {destinations.browseRoot && (
                      <FolderPicker
                        download
                        select={(path) =>
                          selectDirectory(
                            path === destinations.defaultPath
                              ? "default"
                              : JSON.stringify({ path }),
                          )
                        }
                      />
                    )}
                  </>
                ) : null}
                <small>已有共享任务沿用原目录。</small>
              </div>
            )}
            {choice.episodes.length > 1 && (
              <section className="top">
                <div className="line">
                  <strong>
                    已选 {episodes.length} / {choice.episodes.length} 集
                  </strong>
                  {choice.files.length > 0 && (
                    <span>
                      {volume(
                        choice.files
                          .filter((f) => episodes.includes(f.episode))
                          .reduce((n, f) => n + f.size, 0),
                      )}
                    </span>
                  )}
                  {choice.partial && (
                    <Button
                      variant="ghost"
                      onClick={() =>
                        pick(
                          episodes.length === choice.episodes.length
                            ? []
                            : choice.episodes,
                        )
                      }
                    >
                      {episodes.length === choice.episodes.length
                        ? "清空"
                        : "全选"}
                    </Button>
                  )}
                </div>
                {!choice.partial && (
                  <small>受站点或保种规则限制，只能整包下载。</small>
                )}
                <div className="episode-grid">
                  {choice.episodes.map((n) => (
                    <Button
                      key={n}
                      disabled={!choice.partial || !!pending}
                      aria-label={`第 ${n} 集`}
                      aria-pressed={episodes.includes(n)}
                      variant={episodes.includes(n) ? "default" : "outline"}
                      onClick={() =>
                        pick(
                          episodes.includes(n)
                            ? episodes.filter((e) => e !== n)
                            : [...episodes, n].sort((a, b) => a - b),
                        )
                      }
                    >
                      {n}
                    </Button>
                  ))}
                </div>
                {choice.files.length > 0 && (
                  <>
                    <small>
                      文件共用分片时，实际传输量可能略大于所选大小。
                    </small>
                    <details>
                      <summary>核对文件清单</summary>
                      {choice.files.map((f) => (
                        <small key={f.episode}>
                          {episodes.includes(f.episode) ? "已选" : "跳过"} · 第{" "}
                          {f.episode} 集 · {volume(f.size)} · {f.name}
                        </small>
                      ))}
                    </details>
                  </>
                )}
              </section>
            )}
            {kind === "movie" && episode === 0 && (
              <div className="field top">
                电影完成通知
                <Picker
                  label="电影完成通知"
                  items={{ off: "本次不通知", on: "按个人通知设置发送" }}
                  value={movieNotification}
                  onChange={toggleNotification}
                />
              </div>
            )}
            {choice.follow && (
              <>
                <div className="field top">
                  订阅检查
                  <Picker
                    label="订阅检查"
                    items={{ manual: "手动检查", auto: "定时自动检查" }}
                    value={mode}
                    onChange={schedule}
                  />
                </div>
                <FollowScope
                  mode={range}
                  change={expand}
                  options={eligible}
                  selected={custom}
                  select={setCustom}
                  first={choice.site}
                />
                {mode === "auto" && plan.controls(canSwitch)}
                <small>
                  订阅会从所选最早一集开始补齐同画质免费资源，包括本次跳过的集数。如只下载所选集数，请用单次下载。
                </small>
              </>
            )}
          </div>
          <Message text={job.error} />
          <div className="line top">
            {
              <Button
                loading={job.busy && pending === "deliveries"}
                disabled={
                  job.busy ||
                  (!choice.sample && readingDirectories) ||
                  pending === "subscriptions" ||
                  !requestKey ||
                  !episodes.length
                }
                onClick={() => submit("deliveries")}
              >
                {choice.season === 0
                  ? kind === "movie"
                    ? "确认下载电影"
                    : "确认下载"
                  : episodes.length > 1
                    ? `仅下载所选 ` + episodes.length + " 集"
                    : episode
                      ? `仅补第 ${episode} 集`
                      : "单次下载"}
              </Button>
            }
            {choice.follow && (
              <Button
                variant="outline"
                disabled={
                  job.busy ||
                  (!choice.sample && readingDirectories) ||
                  pending === "deliveries" ||
                  !episodes.length ||
                  (mode === "auto" && !plan.valid)
                }
                loading={job.busy && pending === "subscriptions"}
                onClick={() => submit("subscriptions")}
              >
                {episode ? `从第 ` + episode + " 集订阅" : "请选择集数"}
              </Button>
            )}
            <Button
              variant="ghost"
              disabled={job.busy}
              onClick={() => {
                hold("");
                choose(undefined);
                job.setError("");
              }}
            >
              返回列表
            </Button>
          </div>
        </EditorDialog>
      )}
      <h1>找资源</h1>
      <div ref={finder} inert={job.busy} className="finder">
        <div className="criteria">
          <Picker
            label="类型"
            items={kinds}
            value={kind}
            onChange={(v) => {
              changeKind(v);
              setQuality("all");
              setSeason("1");
              select(undefined);
              clear();
            }}
          />
          {["anime", "tv"].includes(kind) && (
            <Picker
              label="季"
              items={Object.fromEntries(
                Array.from({ length: 99 }, (_, i) => [
                  i + 1,
                  "第 " + (i + 1) + " 季",
                ]),
              )}
              value={season}
              onChange={(v) => {
                setSeason(v);
                clear();
              }}
            />
          )}
          {kind !== "music" && (
            <Picker
              label="画质"
              items={{
                all: "全部画质",
                "2160p": "2160p",
                "1080p": "1080p",
                "720p": "720p",
              }}
              value={quality}
              onChange={(v) => {
                setQuality(v);
                clear();
              }}
            />
          )}
          <Picker
            label="计费"
            value={free}
            items={{ all: "全部费用", free: "只看免费" }}
            onChange={(v) => {
              cost(v);
              clear();
            }}
          />
        </div>
        <div className="finder-options">
          <div className="finder-query">
            <Search
              aria-label="搜索资源"
              disabled={job.busy}
              placeholder={
                kind === "music"
                  ? "输入歌手或专辑"
                  : kind === "private"
                    ? "输入关键词"
                    : "输入片名"
              }
              value={q}
              onValueChange={(v) => {
                query(v);
                clear();
              }}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.nativeEvent.isComposing) search();
              }}
            />
            <SiteSelect
              key={kind}

              aria-label="站点"
              value={selected}
              onValueChange={(v) => {
                select(v);
                clear();
              }}
              options={sites.map((s) => ({
                label: s.label + (s.ready ? "" : " · 未配置凭据"),
                value: s.id,
                disabled: !s.ready,
              }))}
              placeholder="选择站点"

              emptyText={data ? "没有可选站点" : "选择站点"}
            />
          </div>
          <div className="line filter-actions">
            <Button
              loading={searching}
              disabled={!q.trim() || job.busy || !targets.length}
              onClick={() => search()}
            >
              搜索
            </Button>
            <Button
              variant="outline"
              disabled={job.busy}
              onClick={() => {
                query("");
                changeKind("tv");
                setSeason("1");
                setQuality("all");
                cost("all");
                select(undefined);
                number(1);
                clear();
              }}
            >
              重置
            </Button>
          </div>
        </div>
      </div>
      <Message text={error || (!choice ? job.error : undefined)} />
      {!data && !error && <Loading>正在读取站点…</Loading>}
      {data && !sites.length && <EmptyState>此类型暂无已授权站点</EmptyState>}
      {targets.length > 0 && targets.every((t) => t.sample) && (
        <p className="subtle">
          本地样本含《远岸》《森林来信》《夜航》。不会连接外部站点或下载文件。
        </p>
      )}
      {data &&
        sites.length > 0 &&
        !job.busy &&
        !results &&
        !job.error &&
        (!targets.length || !q.trim()) &&
        (!sites.some((s) => s.ready) ? (
          <EmptyState>站点尚未配置凭据</EmptyState>
        ) : (
          <EmptyState kind="search">
            {!targets.length
              ? "请选择搜索站点"
              : kind === "music"
                ? "请输入歌手或专辑"
                : kind === "private"
                  ? "请输入关键词"
                  : "请输入片名"}
          </EmptyState>
        ))}
      <>
        {results?.sources.map((r) =>
          r.error ? (
            <div className="row" key={r.site}>
              <Message text={r.label + " · " + r.error} />
              <Button variant="outline" onClick={() => search(1, r.site)}>
                仅重查本站
              </Button>
            </div>
          ) : null,
        )}
        {results?.items.map((w) => (
          <div className="row" key={w.id}>
            <div>
              <strong>{w.release}</strong> <SeedCount seeds={w.seeds} />
              {w.hasRecord && (
                <>
                  {" "}
                  <Badge size="sm" variant="secondary">
                    有下载记录
                  </Badge>
                </>
              )}
              <small>{describe(w)}</small>
              {w.reason && <small>{w.reason}</small>}
            </div>
            {!w.reason && (
              <Button
                variant="outline"
                disabled={job.busy}
                loading={job.action === "verify:" + w.id}
                onClick={() => verify(w)}
              >
                {sites.find((s) => s.id === w.site)?.sample
                  ? "选择集数"
                  : "下载"}
              </Button>
            )}
          </div>
        ))}
        {results &&
          results.items.length === 0 &&
          (!results.sources.length ||
            !results.sources.every((s) => s.error)) && (
            <EmptyState kind="filtered">没有匹配的资源</EmptyState>
          )}
        {results &&
          (screens.length > 1 || more || results.items.length > 10) && (
            <div inert={job.busy}>
              <Pager
                number={page}
                next={page < screens.length || more ? page + 1 : null}
                go={flip}
              >
                <Picker
                  label="每页条数"
                  items={{
                    10: "每页 10 条",
                    20: "每页 20 条",
                    50: "每页 50 条",
                  }}
                  value={String(limit)}
                  onChange={(v) => {
                    setLimit(Number(v));
                    flip(1);
                  }}
                />
              </Pager>
            </div>
          )}
      </>
    </>
  );
}

function Policy({ row, close }: { row: Row; close: () => void }) {
  const { data, error } = useRead<{ items: Site[] }>("/sources");
  const [mode, set] = useState(row.automatic ? "auto" : "manual");
  const plan = useSchedule(row);
  const [selection, select] = useState<string[]>();
  const [scope, setScope] = useState<SourceMode>(row.sourceMode ?? "custom");
  const options = followOptions(data?.items ?? [], row.category, !!row.sample);
  const selected =
    scope === "global"
      ? options.map((s) => s.id)
      : (selection ?? orderedOptions(options, row.sources).map((s) => s.id));
  const unavailable =
    scope === "custom" &&
    data &&
    row.sources.some((id) => !options.some((s) => s.id === id));
  const job = useJob();
  return (
    <EditorDialog
      title={"订阅设置 · " + row.title}
      close={close}
      busy={job.busy}
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const start = Number(fields(e.currentTarget).start);
          void job.run(async () => {
            await api(
              "/me/subscriptions/" + row.id,
              "PATCH",
              {
                start,
                ...plan.values(
                  mode === "auto",
                  options.filter((s) => selected.includes(s.id) && s.handoff)
                    .length >= 2,
                ),
                automatic: mode === "auto",
                sourceMode: scope,
                sources:
                  scope === "global"
                    ? undefined
                    : Object.fromEntries(
                        orderedOptions(options, selected).map((s) => [
                          s.id,
                          s.revision,
                        ]),
                      ),
              },
              { "If-Match": String(row.revision) },
            );
            toast.success("订阅已保存");
            close();
          });
        }}
      >
        <Field
          label="起始集"
          type="number"
          name="start"
          defaultValue={row.start}
          min={1}
          max={row.sample ? 12 : 9999}
          required
        />
        <FollowScope
          mode={scope}
          change={setScope}
          options={options}
          selected={selected}
          select={select}
        />
        {unavailable && options.length > 0 && (
          <small>部分原站点已不可用，保存后仅保留当前所选站点。</small>
        )}
        {!data && !error && <Loading>正在读取站点…</Loading>}
        {data && !options.length && (
          <EmptyState>
            暂无可用的{kinds[row.category]}
            追更站点，请核对站点类型、凭据和追更授权。
          </EmptyState>
        )}
        <Picker
          label="检查频率"
          value={mode}
          onChange={set}
          items={{ manual: "手动检查", auto: "定时自动检查" }}
        />
        {mode === "auto" &&
          plan.controls(
            options.filter((s) => selected.includes(s.id) && s.handoff)
              .length >= 2,
          )}
        <Message text={error || job.error} />
        <div className="line">
          <Button loading={job.busy} disabled={!selected.length}>
            保存订阅
          </Button>
          <Button type="button" variant="ghost" onClick={close}>
            取消
          </Button>
        </div>
      </form>
    </EditorDialog>
  );
}
function Cover({ row }: { row: Row }) {
  const m = row.metadata;
  const src = m?.poster
    ? "/api/v2/me/poster/" +
      encodeURIComponent(m.object || row.id) +
      "?v=" +
      m.revision
    : "";
  const [failed, fail] = useState("");
  return (
    <span className="cover">
      {src && failed !== src ? (
        <img
          src={src}
          alt=""
          loading="lazy"
          decoding="async"
          width="160"
          height="240"
          onError={() => fail(src)}
        />
      ) : (
        <span aria-hidden="true">
          {Array.from(m?.title || row.title)
            .slice(0, 2)
            .join("")}
        </span>
      )}
      {m?.rating && m.rating > 0 ? (
        <Badge
          variant="ghost"
          size="sm"
          className="cover-rating"
          title="TMDB 评分"
        >
          <span className="sr-only">TMDB 评分 </span>
          {m.rating.toFixed(1)}
        </Badge>
      ) : null}
    </span>
  );
}
function title(row: Pick<Row, "title" | "metadata" | "season">) {
  return (
    (row.metadata?.title || row.title) +
    (row.season ? " · 第 " + row.season + " 季" : "")
  );
}
function facts(row: Row) {
  const m = row.metadata;
  return [m?.year, m?.genres?.join(" / "), row.quality]
    .filter(Boolean)
    .join(" · ");
}
function Shelf() {
  const { data, error } = useRead<Page<Row>>(
    "/me/subscriptions?pageSize=6&shelf=true",
  );
  if (error) return <Message text={error} />;
  if (!data) return <Loading>正在读取订阅…</Loading>;
  return (
    <section className="shelf">
      <div className="heading">
        <h2>我的订阅</h2>
        <Button asChild variant="ghost">
          <a href="/subscriptions">全部订阅 →</a>
        </Button>
      </div>
      {!data.items.length && <EmptyState compact>暂无订阅</EmptyState>}
      <div
        className={
          data.items.some((row) => row.metadata?.poster)
            ? "covers"
            : "covers compact-covers"
        }
      >
        {data.items.map((row) => (
          <Card asChild key={row.id} className="show-card">
            <a href={"/metadata?id=" + (row.metadata?.object || row.id)}>
              <Cover row={row} />
              <strong>{title(row)}</strong>
              <small>
                {row.metadata?.year ? row.metadata.year + " · " : ""}
                {row.status === "paused" ? (
                  <Badge variant="secondary">已暂停</Badge>
                ) : row.recordedEpisodes ? (
                  "已记录 " + row.recordedEpisodes + " 集"
                ) : (
                  "从第 " + row.start + " 集开始"
                )}
              </small>
            </a>
          </Card>
        ))}
      </div>
    </section>
  );
}
function Transfer({ row }: { row: DownloadRow }) {
  const code = row.status;
  const progress = row.progress;
  return (
    <Badge
      variant={
        ["missing", "error"].includes(code)
          ? "destructive"
          : ["configuring", "cleaning", "unknown"].includes(code)
            ? "warning"
            : ["downloading", "uploading", "moving", "checking"].includes(code)
              ? "default"
              : code === "seeding"
                ? "success"
                : "secondary"
      }
    >
      {status(row)}
      {progress != null &&
      progress < 1 &&
      ["downloading", "paused", "waiting", "stalled"].includes(code)
        ? " · " + percent(progress)
        : ""}
    </Badge>
  );
}

function DownloadList({
  items,
  open,
}: {
  items: DownloadRow[];
  open: (id: string) => void;
}) {
  if (!items.length) return <EmptyState>暂无下载记录</EmptyState>;
  return (
    <section className="downloads">
      <div className="download-line download-head" aria-hidden="true">
        <span>名称</span>
        <span>站点</span>
        <span>记录时间</span>
        <span>状态</span>
        <span>操作</span>
      </div>
      {items.map((row) => (
        <article className="download-line" key={row.id}>
          <strong>
            {title(row)}
            {row.episode ? " · 第 " + row.episode + " 集" : ""}
          </strong>
          <span className="download-site">{row.site || "—"}</span>
          <span className="download-date">{date(row.created)}</span>
          <span className="download-state">
            <Transfer row={row} />
          </span>
          <Button variant="link" onClick={() => open(row.id)}>
            详情
          </Button>
        </article>
      ))}
    </section>
  );
}

function Details({
  id,
  mode,
  close,
  refresh,
  rehearsal,
}: {
  id: string;
  mode: "record" | "subscription" | "settings";
  close: () => void;
  refresh: () => void;
  rehearsal: boolean;
}) {
  const subscription = mode !== "record";
  const path =
    (subscription ? "/me/subscriptions/" : "/me/records/") +
    encodeURIComponent(id);
  const { data: row, error, refresh: reload } = useRead<Row>(path);
  const [confirm, set] = useState(false);
  const job = useJob();
  function act(action: string) {
    void job.run(async () => {
      await api(
        path + (action ? "/" + action : ""),
        action === "protection" ? "PATCH" : action ? "POST" : "DELETE",
        action === "protection" ? { pinned: !row?.pinned } : undefined,
      );
      refresh();
      if (action) reload();
      else close();
      if (!action) toast.success("已删除我的下载记录");
      if (action === "protection")
        toast.success(row?.pinned ? "已解除锁定" : "已锁定保留", {
          id: "record-protection",
        });
    }, action || "remove");
  }
  if (row && mode === "settings")
    return (
      <Policy
        row={row}
        close={() => {
          close();
          refresh();
        }}
      />
    );
  return (
    <EditorDialog
      title={confirm ? "删除我的记录" : subscription ? "订阅详情" : "下载详情"}
      busy={job.busy}
      close={close}
    >
      {error ? (
        <>
          <Message text={error} />
          <Button variant="outline" onClick={reload}>
            重试
          </Button>
        </>
      ) : !row ? (
        <Loading>正在读取详情…</Loading>
      ) : (
        <div className="record-info">
          <div className="line">
            <strong>
              {title(row)}
              {row.episode ? " · 第 " + row.episode + " 集" : ""}
            </strong>
            {!subscription && <Transfer row={row} />}
          </div>
          {confirm ? (
            <>
              <p>
                仅从我的下载记录中移除本条。订阅、做种、文件和其他人的记录均保留。
              </p>
              <div className="line">
                <Button
                  disabled={job.busy}
                  variant="destructive"
                  loading={job.action === "remove"}
                  onClick={() => act("")}
                >
                  确认删除记录
                </Button>
                <Button
                  variant="ghost"
                  disabled={job.busy}
                  onClick={() => {
                    set(false);
                    job.setError("");
                  }}
                >
                  取消
                </Button>
              </div>
            </>
          ) : (
            <>
              {facts(row) && <small>{facts(row)}</small>}
              {row.metadata?.original && (
                <small>原名 · {row.metadata.original}</small>
              )}
              {row.metadata?.overview && <p>{row.metadata.overview}</p>}
              {subscription ? (
                <>
                  <small>
                    从第 {row.start} 集开始 ·{" "}
                    {row.automatic ? "自动检查" : "手动检查"}
                    {row.switch ? " · 已开启跨站换源" : ""}
                  </small>
                  {row.summary && <p>{row.summary}</p>}
                  {row.checked && <small>最近检查 {date(row.checked)}</small>}
                </>
              ) : (
                <>
                  <small>
                    {row.kind === "once" ? "单次下载" : "订阅"} · {row.site}
                  </small>
                  <div className="tag-list">
                    {row.pack && <Badge variant="outline">合集</Badge>}
                    {row.protection && (
                      <Badge
                        variant={
                          row.pinned || row.legacy ? "warning" : "secondary"
                        }
                      >
                        {row.protection}
                      </Badge>
                    )}
                    {!!row.changes && (
                      <Badge variant="secondary">已换源 {row.changes} 次</Badge>
                    )}
                  </div>
                  <DownloadStatus row={row} />
                  {row.importStatus && (
                    <div className="tag-list">
                      <Badge variant="secondary">自动入库</Badge>
                      <span>{row.importStatus}</span>
                    </div>
                  )}
                  {row.phase === "configuring" && (
                    <small>
                      <Badge variant="warning">选集配置待核对</Badge>{" "}
                      确认前不会启动。
                    </small>
                  )}

                  {row.note && <p>{row.note}</p>}
                  {row.release && row.release !== row.title && (
                    <small>发布名称 · {row.release}</small>
                  )}
                  <small>记录时间 · {date(row.created)}</small>
                  {row.history?.map((h) => (
                    <small key={h.at}>
                      {date(h.at)} · {h.source} → {h.target} · 零传输{" "}
                      {h.minutes} 分钟，连续 {h.hits} 次
                    </small>
                  ))}
                  {row.legacy && !!row.seedSeconds && (
                    <small>
                      下载器累计做种 {Math.floor(row.seedSeconds / 3600)} 小时{" "}
                      {Math.floor((row.seedSeconds % 3600) / 60)} 分钟
                    </small>
                  )}
                  {row.checked && !row.sample && (
                    <small>最近核对 {date(row.checked)}</small>
                  )}

                  {!rehearsal && !row.legacy && (
                    <div className="line top">
                      <Button variant="ghost" asChild>
                        <a href={"/metadata?id=" + row.id}>影视资料</a>
                      </Button>
                      {!row.cleaned && (
                        <Button variant="ghost" asChild>
                          <a href={"/subtitles?id=" + row.id}>字幕</a>
                        </Button>
                      )}
                      {row.canResume && (
                        <Button
                          disabled={job.busy}
                          loading={job.action === "continue"}
                          onClick={() => act("continue")}
                        >
                          核验选集并启动
                        </Button>
                      )}
                      {!row.cleaned &&
                        !["switching", "held", "cleaning", "removed"].includes(
                          row.phase,
                        ) && (
                          <Button
                            variant="ghost"
                            disabled={job.busy}
                            loading={job.action === "protection"}
                            onClick={() => act("protection")}
                          >
                            {row.pinned ? "解除锁定" : "锁定保留"}
                          </Button>
                        )}
                      {!row.sample && !row.canResume && (
                        <Button
                          disabled={job.busy}
                          variant="outline"
                          loading={job.action === "reconcile"}
                          onClick={() => act("reconcile")}
                        >
                          核对进度
                        </Button>
                      )}

                      <Button
                        variant="ghost"
                        disabled={job.busy}
                        onClick={() => {
                          job.setError("");
                          set(true);
                        }}
                      >
                        仅删除我的记录
                      </Button>
                    </div>
                  )}
                  {!rehearsal && row.legacy && (
                    <Button variant="ghost" asChild>
                      <a href={"/metadata?id=" + row.id}>影视资料</a>
                    </Button>
                  )}
                </>
              )}
            </>
          )}
          <Message text={job.error} />
        </div>
      )}
    </EditorDialog>
  );
}

function SubscriptionEntry({
  row,
  rehearsal,
  refresh,
}: {
  row: Row;
  rehearsal: boolean;
  refresh: () => void;
}) {
  const [confirm, set] = useState(false);

  const [editing, edit] = useState<"settings" | "subscription">();
  const job = useJob();
  function act(action: string) {
    void job.run(async () => {
      const response = await api<{ summary?: string }>(
        "/me/subscriptions/" + row.id + (action ? "/" + action : ""),
        action ? "POST" : "DELETE",
        undefined,
        { "If-Match": String(row.revision) },
      );
      if (action === "check") toast.info(response.summary || "检查已完成");
      else
        toast.success(
          action === "pause"
            ? "已暂停订阅"
            : action === "resume"
              ? "已恢复订阅"
              : "已移除订阅",
        );
      set(false);
      refresh();
    }, action || "remove");
  }
  return (
    <article className="library-row">
      {editing && (
        <Details
          id={row.id}
          mode={editing}
          close={() => edit(undefined)}
          refresh={refresh}
          rehearsal={rehearsal}
        />
      )}
      {rehearsal ? (
        <Cover row={row} />
      ) : (
        <a
          className="library-art"
          href={"/metadata?id=" + encodeURIComponent(row.id)}
          aria-label={title(row) + " · 影视资料"}
        >
          <Cover row={row} />
        </a>
      )}
      <div className="library-info">
        <div className="library-title">
          <strong>{title(row)}</strong>
          <Badge variant={row.status === "paused" ? "secondary" : "success"}>
            {row.legacy
              ? row.status === "paused"
                ? "原订阅已暂停"
                : "原订阅启用"
              : row.status === "paused"
                ? "已暂停"
                : row.advance && !row.recordedEpisodes
                  ? "等待资源"
                  : "已登记"}
          </Badge>
        </div>
        {facts(row) && <small>{facts(row)}</small>}
        <small>
          {!!row.recordedEpisodes && <>已记录 {row.recordedEpisodes} 集 · </>}
          {row.legacy
            ? [
                (
                  {
                    future: "只追新集",
                    latest: "包含最新集",
                    from: "指定起点",
                  } as Record<string, string>
                )[row.startMode || ""] || "沿用旧起点",
                row.start ? "第 " + row.start + " 集" : "起点待确定",
              ]
                .filter(Boolean)
                .join(" · ")
            : "从第 " +
              row.start +
              " 集开始 · " +
              (row.automatic ? "自动检查" : "手动检查")}
        </small>
        {row.automatic && row.status === "active" && (
          <small>
            每 {row.interval} 分钟{row.due ? " · 下次 " + date(row.due) : ""}
          </small>
        )}

        {!confirm && <Message text={job.error} />}
      </div>
      <div className="library-actions">
        <Button variant="link" onClick={() => edit("subscription")}>
          详情
        </Button>
        {!rehearsal && !row.legacy && (
          <>
            {confirm && (
              <EditorDialog
                title={"移除订阅 · " + row.title}
                busy={job.busy}
                close={() => {
                  job.setError("");
                  set(false);
                }}
              >
                <small role="status">
                  移除后停止追更和后续自动清理，保留已有记录和文件。
                </small>
                <Message text={job.error} />
                <div className="line top">
                  <Button
                    disabled={job.busy}
                    variant="destructive"
                    loading={job.action === "remove"}
                    onClick={() => act("")}
                  >
                    确认移除
                  </Button>
                  <Button
                    variant="ghost"
                    disabled={job.busy}
                    onClick={() => {
                      job.setError("");
                      set(false);
                    }}
                  >
                    取消
                  </Button>
                </div>
              </EditorDialog>
            )}
            {row.editable && (
              <Button
                variant="ghost"
                disabled={job.busy}
                onClick={() => edit("settings")}
              >
                设置
              </Button>
            )}

            {row.status === "active" && (
              <Button
                disabled={job.busy}
                variant="outline"
                loading={job.action === "check"}
                onClick={() => act("check")}
              >
                立即检查
              </Button>
            )}
            <Button
              disabled={job.busy}
              variant="ghost"
              loading={job.action === "pause" || job.action === "resume"}
              onClick={() => act(row.status === "active" ? "pause" : "resume")}
            >
              {row.status === "active" ? "暂停" : "恢复"}
            </Button>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button variant="ghost" disabled={job.busy}>
                  更多
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem
                  onSelect={() => location.assign("/metadata?id=" + row.id)}
                >
                  影视资料
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => set(true)}>
                  移除
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </>
        )}
      </div>
    </article>
  );
}

type SeriesHit = {
  id: number;
  title: string;
  original: string;
  date: string;
  poster: boolean;
  candidate: string;
};
function SeriesDialog({
  close,
  saved,
}: {
  close: () => void;
  saved: () => void;
}) {
  const job = useJob(),
    plan = useSchedule();
  const [query, setQuery] = useState(""),
    [hits, setHits] = useState<SeriesHit[]>(),
    [chosen, choose] = useState<SeriesHit>();
  const [kind, setKind] = useState("tv"),
    [quality, setQuality] = useState("1080p"),
    [mode, setMode] = useState("auto");
  const { data, error } = useRead<{ items: Site[] }>("/sources");
  const sites = followOptions(data?.items || [], kind, false);
  const [stations, setStations] = useState<string[]>([]);
  const pinned = orderedOptions(sites, stations);
  const invalidStation = stations.length !== pinned.length;
  function cover(m: SeriesHit) {
    return (
      m.poster && (
        <img
          width={40}
          height={60}
          src={
            "/api/v2/me/poster/series?candidate=" +
            encodeURIComponent(m.candidate)
          }
          alt=""
          onError={(e) => (e.currentTarget.hidden = true)}
        />
      )
    );
  }
  return (
    <EditorDialog title="添加订阅" busy={job.busy} close={close}>
      {!chosen ? (
        <>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              setHits(undefined);
              void job.run(async () =>
                setHits(
                  await api<SeriesHit[]>("/me/series/search", "POST", {
                    query: query.trim(),
                  }),
                ),
              );
            }}
          >
            <Field
              label="剧集或动漫名称"
              value={query}
              required
              maxLength={80}
              disabled={job.busy}
              onChange={(e) => {
                setQuery(e.target.value);
                setHits(undefined);
                job.setError("");
              }}
            />
            <div className="line filter-actions">
              <Button loading={job.busy} disabled={!query.trim()}>
                搜索 TMDB
              </Button>
              <Button
                type="button"
                variant="outline"
                disabled={job.busy}
                onClick={() => {
                  setQuery("");
                  setHits(undefined);
                  job.setError("");
                }}
              >
                重置
              </Button>
            </div>
          </form>
          {hits?.length === 0 && (
            <EmptyState kind="filtered">
              没有找到作品，试试原名或其他译名。
            </EmptyState>
          )}
          {hits?.map((m) => (
            <div className="series-hit" key={m.candidate}>
              {cover(m)}
              <div>
                <strong>{m.title}</strong>
                <small>
                  {[
                    m.date?.slice(0, 4),
                    m.original !== m.title && m.original,
                    "TMDB " + m.id,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </small>
              </div>
              <Button variant="outline" onClick={() => choose(m)}>
                选择
              </Button>
            </div>
          ))}
        </>
      ) : (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (invalidStation) return;
            const f = fields(e.currentTarget);
            void job.run(async () => {
              await api("/me/series", "POST", {
                candidate: chosen.candidate,
                ...(pinned.length
                  ? {
                      sources: Object.fromEntries(
                        pinned.map((s) => [s.id, s.revision]),
                      ),
                    }
                  : {}),
                season: Number(f.season),
                start: Number(f.start),
                kind,
                quality,
                automatic: mode === "auto",
                interval: plan.values(mode === "auto", false).interval,
              });
              toast.success("已创建订阅");
              saved();
            });
          }}
        >
          <div className="series-hit">
            {cover(chosen)}
            <div>
              <strong>{chosen.title}</strong>
              <small>
                {chosen.date} · TMDB {chosen.id}
              </small>
            </div>
            <Button
              type="button"
              variant="ghost"
              disabled={job.busy}
              onClick={() => {
                choose(undefined);
                job.setError("");
              }}
            >
              重选作品
            </Button>
          </div>
          <div className="series-fields">
            <div className="field">
              类型
              <Picker
                label="类型"
                items={{ tv: "剧集", anime: "动漫" }}
                value={kind}
                onChange={setKind}
              />
            </div>
            <div className="field">
              追更站点
              <OrderedSites
                options={sites}
                selected={stations}
                select={setStations}
                auto
              />
              {error ? (
                <small>{error}</small>
              ) : invalidStation ? (
                <small>部分站点不支持当前类型，请移除或重新选择。</small>
              ) : !data ? (
                <Loading>正在读取站点…</Loading>
              ) : !sites.length ? (
                <EmptyState>暂无可用追更站点，订阅可先保存。</EmptyState>
              ) : null}
            </div>
          </div>
          <div className="field">
            画质
            <Picker
              label="画质"
              items={{ "1080p": "1080p", "2160p": "2160p", "720p": "720p" }}
              value={quality}
              onChange={setQuality}
            />
          </div>
          <div className="series-fields">
            <Field
              label="季度"
              name="season"
              required
              type="number"
              min={1}
              max={999}
              defaultValue="1"
            />
            <Field
              label="起始集"
              name="start"
              required
              type="number"
              min={1}
              max={9999}
              defaultValue="1"
            />
            <div className="field">
              订阅检查
              <Picker
                label="订阅检查"
                items={{ auto: "定时自动检查", manual: "手动检查" }}
                value={mode}
                onChange={setMode}
              />
            </div>
            {mode === "auto" && plan.controls(false)}
          </div>
          <small>
            从起始集补缺，仅下载确认免费且无 H&amp;R 的匹配资源。
            {mode === "auto"
              ? "保存后在下次定时检查时开始。"
              : "保存后需手动检查。"}
          </small>
          <div className="line">
            <Button
              loading={job.busy}
              disabled={
                job.busy || invalidStation || (mode === "auto" && !plan.valid)
              }
            >
              确认订阅
            </Button>
            <Button
              type="button"
              variant="outline"
              onClick={close}
              disabled={job.busy}
            >
              取消
            </Button>
          </div>
        </form>
      )}
      <Message text={job.error} />
    </EditorDialog>
  );
}

export function Listing({
  rehearsal = false,
  subscriptions = false,
  home = false,
}: {
  rehearsal?: boolean;
  subscriptions?: boolean;
  home?: boolean;
}) {
  const [adding, setAdding] = useState(false);
  const [n, go] = useState(1);
  const [record, open] = useState("");
  const { data, error, refresh, loading, poll } = useRead<
    Page<Row> | Page<DownloadRow>
  >(
    home
      ? "/me/records?pageSize=5"
      : `/me/${subscriptions ? "subscriptions" : "records"}?page=${n}`,
  );
  useEffect(() => {
    if (subscriptions || rehearsal) return;
    const timer = setInterval(() => {
      if (!document.hidden) poll();
    }, 30000);
    return () => clearInterval(timer);
  }, [subscriptions, rehearsal]);
  useEffect(() => {
    if (data && !data.items.length && n > 1) go(n - 1);
  }, [data, n]);
  return (
    <>
      {adding && (
        <SeriesDialog
          close={() => setAdding(false)}
          saved={() => {
            setAdding(false);
            go(1);
            refresh();
          }}
        />
      )}
      {home && <Shelf />}
      <div className="heading">
        <h1>{home ? "最近下载" : subscriptions ? "我的订阅" : "下载记录"}</h1>
        {rehearsal ? null : home ? (
          <div className="line">
            <Button asChild variant="ghost">
              <a href="/records">全部记录 →</a>
            </Button>
            <Button asChild data-variant="default">
              <a href="/search">找资源</a>
            </Button>
          </div>
        ) : (
          <div className="line">
            {subscriptions && (
              <Button onClick={() => setAdding(true)}>添加订阅</Button>
            )}
            <Button variant="outline" asChild>
              <a href={subscriptions ? "/watches" : "/cleanup"}>
                {subscriptions ? "资源监听" : "文件清理"}
              </a>
            </Button>
            {!subscriptions && (
              <Button asChild variant="outline">
                <a href="/subtitles">字幕管理</a>
              </Button>
            )}
            {subscriptions && (
              <Button variant="ghost" asChild>
                <a href="/cleanup?rules=1">清理规则</a>
              </Button>
            )}
            <Button variant="outline" loading={loading} onClick={refresh}>
              刷新
            </Button>
          </div>
        )}
      </div>
      <Message text={error} />
      {loading && !data && <Loading>正在加载…</Loading>}
      {record && (
        <Details
          id={record}
          mode="record"
          close={() => open("")}
          refresh={refresh}
          rehearsal={rehearsal}
        />
      )}
      {data &&
        (subscriptions ? (
          data.items.length ? (
            (data.items as Row[]).map((row) => (
              <SubscriptionEntry
                key={row.id}
                row={row}
                rehearsal={rehearsal}
                refresh={refresh}
              />
            ))
          ) : (
            <EmptyState>暂无订阅</EmptyState>
          )
        ) : (
          <DownloadList items={data.items} open={open} />
        ))}
      {!home && data && data.total > 0 && (
        <Pager number={n} next={data.nextPage} total={data.total} go={go} />
      )}
    </>
  );
}
