import { EditorDialog } from "./overlays";
import { DownloadStatus, type DownloadEvidence } from "./download-status";
import { useState, useEffect } from "react";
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
import { MultiSelect } from "./sera/multiselector";
import { api, useRead, useJob, date, percent, type Page } from "./client";
import { Message, Picker, Pager, Field, fields } from "./ui";
import { kinds, type Site } from "./sites";

type Work = {
  title: string;
  id: string;
  release: string;
  episodes: number[];
  label: string;
  reason: string;
  hr: number | null;
  quality: string;
  cost: string;
  seeds: number;
  size: number;
  site: string;
};
function supports(site: Site, kind: string) {
  return (site.supportedKinds ?? [site.kind]).includes(kind);
}
type Preview = Work & {
  verificationId: string;
  season: number;
  follow: boolean;
  sample: boolean;
  rule: string;
  files: { episode: number; name: string; size: number }[];
  partial: boolean;
};
type Row = DownloadEvidence & {
  legacy?: boolean;
  quality?: string;
  seedSeconds?: number | null;
  startMode?: string;
  recordedEpisodes?: number;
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
  count: number;
  more: boolean;
};
type Results = { items: Work[]; sources: Report[] };
const states: Record<string, string> = {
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
function status(row: Row) {
  if (row.legacy && row.transfer === "seeding") return "下载器等待上传";
  if (row.legacy && row.transfer === "paused") return "已停止";
  if (row.state === "accepted" && row.transfer)
    return transfers[row.transfer] || "已接收";
  return row.state === "accepted" && row.sample
    ? "模拟已接收"
    : states[row.state];
}
function describe(w: Work) {
  return [
    w.label,
    w.quality,
    w.cost,
    w.hr === 1 ? "有保种标记" : w.hr === null ? "保种状态未知" : "",
    w.seeds + " 人做种",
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
    (s) => supports(s, kind) && s.follow && s.ready && s.sample === sample,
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
          追更站点（按站点优先级）
          <MultiSelect
            aria-label="追更站点"
            disabled={!options.length}
            value={selected}
            options={options.map((s) => ({ value: s.id, label: s.label }))}
            onValueChange={(v) =>
              select(first && !v.includes(first) ? [first, ...v] : v)
            }
            placeholder="选择追更站点"
            searchPlaceholder="查找站点"
            emptyText="没有匹配的追更站点"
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
    [results, set] = useState<Results>(),
    [choice, choose] = useState<Preview>(),
    [episodes, pick] = useState<number[]>([]);
  const episode = episodes[0];
  const plan = useSchedule();
  const { data: destinations } = useRead<{
    items: { id: string; revision: number; label: string }[];
    interval: number;
  }>("/destinations");
  const [directory, selectDirectory] = useState("default");
  const [requestKey, key] = useState(""),
    [pending, hold] = useState(""),
    [result, show] = useState<Row>();
  const [mode, schedule] = useState("manual"),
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
  const targets = sites.filter((s) => selected.includes(s.id));
  const [movieNotification, toggleNotification] = useState("off");
  function clear() {
    toggleNotification("off");
    choose(undefined);
    set(undefined);
    show(undefined);
    hold("");
    schedule("manual");
    expand("global");
    job.setError("");
  }
  function search(p = 1, only?: string) {
    if (!q.trim() || !targets.length || job.busy) return;
    clear();
    if (only) select([only]);
    number(p);
    void job.run(async () =>
      set(
        await api<Results>("/searches", "POST", {
          query: q,
          kind,
          season: Number(season),
          quality: quality === "all" ? "" : quality,
          freeOnly: free === "free",
          page: p,
          sites: only ? [only] : selected,
          revisions: Object.fromEntries(targets.map((s) => [s.id, s.revision])),
        }),
      ),
    );
  }
  function verify(w: Work) {
    void job.run(async () => {
      const info = await api<Preview>("/resource-verifications", "POST", {
        work: w.id,
      });
      choose(info);
      pick(
        info.partial
          ? [info.sample && info.episodes.includes(8) ? 8 : info.episodes[0]]
          : info.episodes,
      );
      plan.reset(info.sample ? 30 : destinations?.interval);
      selectDirectory("default");
      schedule("manual");
      expand("global");
      setCustom([info.site]);
      key(crypto.randomUUID());
    });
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
          notify: episode === 0 && movieNotification === "on",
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
      show(r);
      choose(undefined);
      hold("");
    });
  }
  const eligible = followOptions(sites, kind, !!choice?.sample);
  const multi =
    range === "global"
      ? eligible
      : eligible.filter((s) => custom.includes(s.id));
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
          <strong>{choice.release}</strong>
          <p className="subtle">{describe(choice)}</p>
          <p>{choice.rule}</p>
          {!choice.sample && (
            <div className="field">
              {destinations?.items.length && !pending ? (
                <>
                  下载目录
                  <Picker
                    label="下载目录"
                    value={directory}
                    onChange={selectDirectory}
                    items={{
                      default: "默认目录",
                      ...Object.fromEntries(
                        destinations.items.map(({ id, revision, label }) => [
                          JSON.stringify({ id, revision }),
                          label,
                        ]),
                      ),
                    }}
                  />
                </>
              ) : null}
              <small>
                已有共享任务沿用原目录。取消订阅不会移除已提交的任务。
              </small>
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
                {choice.partial && !pending && (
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
                  <small>文件共用分片时，实际传输量可能略大于所选大小。</small>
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
          {episode === 0 && !pending && (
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
          {choice.follow && !pending && (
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
          <Message text={job.error} />
          <div className="line top">
            {(!pending || pending === "deliveries") && (
              <Button
                disabled={job.busy || !episodes.length}
                onClick={() => submit("deliveries")}
              >
                {choice.season === 0
                  ? "确认下载电影"
                  : episodes.length > 1
                    ? `仅下载所选 ` + episodes.length + " 集"
                    : episode
                      ? `仅补第 ${episode} 集`
                      : "单次下载"}
              </Button>
            )}
            {choice.follow && (!pending || pending === "subscriptions") && (
              <Button
                variant="outline"
                disabled={
                  job.busy ||
                  !episodes.length ||
                  (mode === "auto" && !plan.valid)
                }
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
      <div className="line finder">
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
        <Button
          disabled={!q.trim() || job.busy || !selected.length}
          onClick={() => search()}
        >
          搜索
        </Button>
      </div>
      <div inert={job.busy}>
        <div className="criteria top">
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
        <div className="field top">
          {kinds[kind]}搜索站点{data && "（" + sites.length + " 个）"}
          <MultiSelect
            key={kind}
            disabled={!sites.length}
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
            searchPlaceholder="添加站点"
            emptyText="没有可选站点"
          />
        </div>
      </div>
      <Message text={error || (!choice ? job.error : undefined)} />
      {!data && !error && <p>正在读取站点…</p>}
      {data && !sites.length && <p className="empty">此类型暂无已授权站点</p>}
      {targets.length > 0 && targets.every((t) => t.sample) && (
        <p className="subtle">
          本地样本含《远岸》《森林来信》《夜航》。不会连接外部站点或下载文件。
        </p>
      )}
      {job.busy && <p role="status">正在查询或核验所选来源…</p>}
      {result ? (
        <div className="row">
          <p>
            {result.title} ·{" "}
            {result.episodes.length > 1
              ? "已提交 " + result.episodes.length + " 集"
              : result.episode
                ? "第 " + result.episode + " 集"
                : "电影"}{" "}
            · {status(result)}
          </p>
          <Button asChild variant="outline">
            <a href="/records">查看下载记录</a>
          </Button>
        </div>
      ) : (
        <>
          {results?.sources.map((r) =>
            r.error ? (
              <div className="row" key={r.site}>
                <Message text={r.label + " · " + r.error} />
                <Button variant="outline" onClick={() => search(page, r.site)}>
                  仅重查本站
                </Button>
              </div>
            ) : null,
          )}
          {results?.items.map((w) => (
            <div className="row" key={w.id}>
              <div>
                <strong>{w.release}</strong>
                <small>{describe(w)}</small>
                {w.reason && <small>{w.reason}</small>}
              </div>
              {!w.reason && (
                <Button
                  variant="outline"
                  disabled={job.busy}
                  onClick={() => verify(w)}
                >
                  {sites.find((s) => s.id === w.site)?.sample
                    ? "选择集数"
                    : "取种核验"}
                </Button>
              )}
            </div>
          ))}
          {results &&
            results.items.length === 0 &&
            !results.sources.every((s) => s.error) && (
              <p className="empty">没有匹配的资源</p>
            )}
          {results && (page > 1 || results.sources.some((r) => r.more)) && (
            <div className="line top">
              <Button
                variant="outline"
                disabled={page === 1}
                onClick={() => search(page - 1)}
              >
                上一页
              </Button>
              {page}
              <Button
                variant="outline"
                disabled={!results.sources.some((r) => r.more)}
                onClick={() => search(page + 1)}
              >
                下一页
              </Button>
            </div>
          )}
        </>
      )}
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
      : (selection ??
        options.filter((s) => row.sources.includes(s.id)).map((s) => s.id));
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
                        options
                          .filter((s) => selected.includes(s.id))
                          .map((s) => [s.id, s.revision]),
                      ),
              },
              { "If-Match": String(row.revision) },
            );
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
        {!data && !error && <small>正在读取站点…</small>}
        {data && !options.length && (
          <small>
            暂无可用的{kinds[row.category]}
            追更站点，请核对站点类型、凭据和追更授权。
          </small>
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
          <Button disabled={job.busy || !selected.length}>保存订阅</Button>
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
function title(row: Row) {
  return (
    (row.metadata?.title || row.title) +
    (row.season ? " · 第 " + row.season + " 季" : " · 电影")
  );
}
function facts(row: Row) {
  const m = row.metadata;
  return [m?.year, m?.genres?.join(" / "), row.quality]
    .filter(Boolean)
    .join(" · ");
}
function Shelf() {
  const { data, error } = useRead<Page<Row>>("/me/subscriptions?pageSize=6");
  if (error) return <Message text={error} />;
  if (!data?.items.length) return null;
  return (
    <section className="shelf">
      <div className="heading">
        <h2>我的订阅</h2>
        <Button asChild variant="ghost">
          <a href="/subscriptions">全部订阅 →</a>
        </Button>
      </div>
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
function Transfer({ row }: { row: Row }) {
  return (
    <Badge
      variant={
        row.cleaned
          ? "secondary"
          : ["missing", "error"].includes(row.transfer)
            ? "destructive"
            : row.state === "unknown" || row.transfer === "unknown"
              ? "warning"
              : ["downloading", "uploading", "moving", "checking"].includes(
                    row.transfer,
                  )
                ? "default"
                : row.transfer === "seeding"
                  ? "success"
                  : "secondary"
      }
    >
      {row.cleaned ? "已清理" : status(row)}
      {row.progress != null &&
      row.progress < 1 &&
      !row.cleaned &&
      ["downloading", "paused", "waiting", "stalled"].includes(row.transfer)
        ? (row.pack && !row.legacy ? " · 本集 " : " · 下载器 ") +
          percent(row.progress)
        : ""}
    </Badge>
  );
}

function Entry({
  row,
  subscription,
  home,
  rehearsal,
  refresh,
}: {
  row: Row;
  subscription: boolean;
  home: boolean;
  rehearsal: boolean;
  refresh: () => void;
}) {
  const [confirm, set] = useState(false);
  const [editing, edit] = useState(false);
  const job = useJob();
  function act(action: string) {
    void job.run(async () => {
      const path = subscription ? "/me/subscriptions/" : "/me/records/";
      await api(
        path + row.id + (action ? "/" + action : ""),
        action === "protection" ? "PATCH" : action ? "POST" : "DELETE",
        action === "protection" ? { pinned: !row.pinned } : undefined,
        subscription ? { "If-Match": String(row.revision) } : {},
      );
      set(false);
      refresh();
    });
  }
  if (home)
    return (
      <article className="recent">
        <Cover row={row} />
        <div>
          <strong>
            {title(row)}
            {row.episode ? " · 第 " + row.episode + " 集" : ""}
          </strong>
          <small>
            {[facts(row), row.site, date(row.created)]
              .filter(Boolean)
              .join(" · ")}
          </small>
        </div>
        <Transfer row={row} />
      </article>
    );
  return (
    <article className="library-row">
      {editing && (
        <Policy
          row={row}
          close={() => {
            edit(false);
            refresh();
          }}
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
          {subscription ? (
            <Badge variant={row.status === "paused" ? "secondary" : "success"}>
              {row.legacy
                ? row.status === "paused"
                  ? "原订阅已暂停"
                  : "原订阅启用"
                : row.status === "paused"
                  ? "已暂停"
                  : "已登记"}
            </Badge>
          ) : (
            <Transfer row={row} />
          )}
        </div>
        {facts(row) && <small>{facts(row)}</small>}

        <small>
          {subscription && !!row.recordedEpisodes && (
            <>已记录 {row.recordedEpisodes} 集 · </>
          )}
          {subscription && row.legacy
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
            : subscription
              ? `从第 ${row.start} 集开始 · ${row.automatic ? "自动检查" : "手动检查"}`
              : `${row.episode ? "第 " + row.episode + " 集 · " : ""}${row.kind === "once" ? "单次下载" : "订阅"} · ${row.site}`}{" "}
          {!subscription && <span>· {date(row.created).split(" ")[0]}</span>}
        </small>
        {subscription && row.metadata?.overview && (
          <p className="synopsis">{row.metadata.overview}</p>
        )}
        {subscription && row.automatic && row.status === "active" && (
          <small>
            每 {row.interval} 分钟
            {row.switch && (
              <>
                {" "}
                <Badge variant="secondary">已开启跨站换源</Badge>
              </>
            )}
            {row.due ? " · 下次 " + date(row.due) : ""}
          </small>
        )}
        {!subscription && (
          <>
            <div className="tag-list">
              {row.pack && <Badge variant="outline">合集</Badge>}
              {row.protection && (
                <Badge
                  variant={row.pinned || row.legacy ? "warning" : "secondary"}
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
                <Badge variant="warning">选集配置待核对</Badge> 确认前不会启动。
              </small>
            )}
            {row.note &&
              (!row.legacy ||
                row.transfer === "missing" ||
                row.transfer === "error") && <small>{row.note}</small>}
          </>
        )}
        {subscription && row.summary && <small>{row.summary}</small>}
        {!subscription && (
          <details className="record-info">
            <summary>记录详情</summary>
            {row.metadata?.original && (
              <small>原名 · {row.metadata.original}</small>
            )}
            {row.metadata?.overview && <small>{row.metadata.overview}</small>}
            {row.legacy &&
              row.note &&
              row.transfer !== "missing" &&
              row.transfer !== "error" && <small>{row.note}</small>}
            {row.release && row.release !== row.title && (
              <small>发布名称 · {row.release}</small>
            )}
            <small>记录时间 · {date(row.created)}</small>
            {row.history?.map((h) => (
              <small key={h.at}>
                {date(h.at)} · {h.source} → {h.target} · 零传输 {h.minutes}{" "}
                分钟，连续 {h.hits} 次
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
          </details>
        )}
        {!confirm && <Message text={job.error} />}
      </div>
      {!row.legacy && (
        <div className="library-actions">
          {confirm && (
            <EditorDialog
              title={
                (subscription ? "移除订阅" : "删除我的记录") + " · " + row.title
              }
              busy={job.busy}
              close={() => {
                job.setError("");
                set(false);
              }}
            >
              {" "}
              <small role="status">
                {subscription
                  ? "移除后停止追更和后续自动清理，保留已有记录和文件。"
                  : "仅从我的下载记录中移除本条。订阅、做种、文件和其他人的记录均保留。"}
              </small>
              <Message text={job.error} />
              <div className="line top">
                <Button
                  disabled={job.busy}
                  variant="destructive"
                  onClick={() => act("")}
                >
                  {subscription ? "确认移除" : "确认删除记录"}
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
          {subscription ? (
            <>
              {(row.sourceMode === "global" || row.sources?.length > 0) && (
                <Button
                  variant="ghost"
                  disabled={job.busy}
                  onClick={() => edit(true)}
                >
                  设置
                </Button>
              )}

              {row.status === "active" && (
                <Button
                  disabled={job.busy}
                  variant="outline"
                  onClick={() => act("check")}
                >
                  立即检查
                </Button>
              )}
              <Button
                disabled={job.busy}
                variant="ghost"
                onClick={() =>
                  act(row.status === "active" ? "pause" : "resume")
                }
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
          ) : (
            <>
              <Button variant="ghost" asChild>
                <a href={"/metadata?id=" + row.id}>影视资料</a>
              </Button>
              {!row.cleaned && (
                <Button variant="ghost" asChild>
                  <a href={"/subtitles?id=" + row.id}>字幕</a>
                </Button>
              )}
              {row.canResume && (
                <Button disabled={job.busy} onClick={() => act("continue")}>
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
                    onClick={() => act("protection")}
                  >
                    {row.pinned ? "解除锁定" : "锁定保留"}
                  </Button>
                )}
              {!row.sample && !row.canResume && (
                <Button
                  disabled={job.busy}
                  variant="outline"
                  onClick={() => act("reconcile")}
                >
                  核对进度
                </Button>
              )}
              <Button
                variant="ghost"
                disabled={job.busy}
                onClick={() => set(true)}
              >
                仅删除我的记录
              </Button>
            </>
          )}
        </div>
      )}
    </article>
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
  const [n, go] = useState(1);
  const { data, error, refresh } = useRead<Page<Row>>(
    home
      ? "/me/records?pageSize=5"
      : `/me/${subscriptions ? "subscriptions" : "records"}?page=${n}`,
  );
  useEffect(() => {
    if (subscriptions || rehearsal) return;
    const timer = setInterval(() => {
      if (!document.hidden) refresh();
    }, 30000);
    return () => clearInterval(timer);
  }, [subscriptions, rehearsal]);
  useEffect(() => {
    if (data && !data.items.length && n > 1) go(n - 1);
  }, [data, n]);
  return (
    <>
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
            <Button variant="outline" onClick={refresh}>
              刷新
            </Button>
          </div>
        )}
      </div>
      <Message text={error} />
      {!data && !error && <p>正在加载…</p>}
      {data && !data.items.length && (
        <p className="empty">{subscriptions ? "暂无订阅" : "暂无下载记录"}</p>
      )}
      {data?.items.map((row) => (
        <Entry
          key={row.id}
          row={row}
          subscription={subscriptions}
          home={home}
          rehearsal={rehearsal}
          refresh={refresh}
        />
      ))}
      {!home && data && data.total > 0 && (
        <Pager number={n} next={data.nextPage} total={data.total} go={go} />
      )}
    </>
  );
}
