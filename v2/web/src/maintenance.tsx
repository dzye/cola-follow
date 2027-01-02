import { toast } from "./sera/toast";
import { EditorDialog, Paged } from "./overlays";
import { useState, useEffect } from "react";
import Button from "./sera/button";
import Badge from "./sera/badge";
import Tabs from "./sera/tabs";
import { api, date, useJob, useRead } from "./client";
import {
  Loading,
  EmptyState,
  SiteSelect,
  Remote,
  Field,
  Message,
  Pager,
  Picker,
  fields,
} from "./ui";
import { kinds, type Site } from "./sites";
import "./maintenance.css";

const stamp = (v?: number) => (v ? date(v) : "—");
function Title({
  name,
  loading,
  kind,
  refresh,
}: {
  name: string;
  loading: boolean;
  kind: string;
  refresh: () => void;
}) {
  return (
    <div className="heading">
      <h1>{name}</h1>
      <div className="line">
        <Button variant="ghost" asChild>
          <a
            href={
              "/tasks/" +
              (kind === "refill" || kind === "reclaim" ? "system" : "me") +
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
function Choice(p: Parameters<typeof Picker>[0]) {
  return (
    <div className="field">
      <span>{p.label}</span>
      <Picker {...p} />
    </div>
  );
}
function Numeric({
  label,
  name,
  start,
  max,
  min = 0,
}: {
  label: string;
  name: string;
  start: number;
  max: number;
  min?: number;
}) {
  return (
    <Field
      type="number"
      label={label}
      min={min}
      max={max}
      name={name}
      required
      defaultValue={start}
    />
  );
}
const options = (sites: Pick<Site, "id" | "label">[]) =>
  sites.map((s) => ({ value: s.id, label: s.label }));
type Watch = {
  query: string;
  id: string;
  kind: string;
  enabled: boolean;
  quality: string;
  season: number;
  sites: string[];
  labels: string[];
  interval: number;
  summary: string;
  checked?: number;
  due?: number;
  targets: number[];
  queued?: string;
  revision: number;
  verify: boolean;
  followOrder: boolean;
  freeOnly: boolean;
};
type WatchesData = {
  items: Watch[];
  feeds: {
    label: string;
    baseline: boolean;
    checked: number;
    due: number;
    summary: string;
  }[];
};
function CreateWatch({
  data,
  done,
  cancel,
}: {
  data: {
    subscriptions: {
      id: string;
      title: string;
      season: number;
      kind: string;
    }[];
  };
  done: () => void;
  cancel: () => void;
}) {
  const src = useRead<{ items: Site[] }>("/sources"),
    job = useJob();
  const [sites, select] = useState<string[]>([]),
    [kind, setKind] = useState("tv"),
    [order, setOrder] = useState("fixed"),
    [quality, setQuality] = useState("any"),
    [free, setFree] = useState("all"),
    [verify, setVerify] = useState("no"),
    [sub, setSub] = useState("manual");
  const standalone = ["movie", "music", "private"].includes(kind);
  const special = ["music", "private"].includes(kind);
  const choices = (src.data?.items ?? []).filter(
    (s) => s.ready && ((!special && s.sample) || s.kind === kind),
  );
  const season = data.subscriptions.find((s) => s.id === sub)?.season;
  return (
    <EditorDialog title="新建监听" close={cancel} busy={job.busy} wide>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const f = fields(e.currentTarget);
          void job.run(async () => {
            if (!sites.length) throw Error("请至少选择一个站点");
            const episodes =
              standalone || season
                ? []
                : f.episodes
                    .trim()
                    .split(/[，,、\s]+/)
                    .map(Number);
            if (
              episodes.length > 30 ||
              episodes.some((n) => !Number.isInteger(n) || n < 1 || n > 9999)
            )
              throw Error("请输入 1–9999 的集号，最多 30 集");
            await api("/me/watches", "POST", {
              query: f.query,
              kind,
              sites,
              season: season || Number(f.season || 1),
              quality: quality === "any" ? "" : quality,
              interval: Number(f.interval),
              episodes,
              subscription: season ? sub : "",
              followOrder: order === "follow",
              verify: !special && verify === "yes",
              freeOnly: free === "only",
            });
            toast.success("监听已保存");
            done();
          });
        }}
      >
        <div className="mgrid">
          <Field label="关键词" name="query" maxLength={80} required />
          <Choice
            label="类型"
            items={kinds}
            value={kind}
            onChange={(v) => {
              setKind(v);
              setVerify("no");
              setQuality("any");
              select([]);
              setSub("manual");
            }}
          />
          {kind !== "music" && (
            <Choice
              label="画质"
              items={{
                any: "不限画质",
                "2160p": "2160p",
                "1080p": "1080p",
                "720p": "720p",
              }}
              value={quality}
              onChange={setQuality}
            />
          )}
          <Choice
            label="费用"
            items={{ all: "不限费用", only: "仅免费" }}
            value={free}
            onChange={setFree}
          />
        </div>
        {!standalone && (
          <div className="mgrid">
            <Choice
              label="监听目标"
              value={sub}
              items={{
                manual: "指定集数",
                ...Object.fromEntries(
                  data.subscriptions
                    .filter((s) => s.kind === kind)
                    .map((s) => [
                      s.id,
                      s.title + " · 第 " + s.season + " 季缺口",
                    ]),
                ),
              }}
              onChange={setSub}
            />
            {season ? (
              <small>
                按本人登记检查前 30 个缺口，最多查到已登记最高集的下一集。
              </small>
            ) : (
              <>
                <Numeric
                  name="season"
                  label="季号"
                  min={1}
                  start={1}
                  max={999}
                />
                <Field
                  label="集号"
                  name="episodes"
                  placeholder="例如 1, 3, 5"
                  hint="逗号分隔，最多 30 集"
                  required
                />
              </>
            )}
          </div>
        )}
        <div className="mgrid">
          <div className="field mwide">
            监听站点
            {src.loading && !src.data ? (
              <Loading>正在读取站点…</Loading>
            ) : (
              <SiteSelect
                aria-label="监听站点"
                placeholder="选择站点"
                emptyText="没有可用站点"
                options={choices.map((s) => ({
                  value: s.id,
                  label: s.label + (!special && s.rssOnly ? " · 仅搜索" : ""),
                  disabled: !special && verify === "yes" && s.rssOnly,
                }))}
                value={sites}
                onValueChange={select}
              />
            )}
            {!special && verify === "yes" && choices.some((s) => s.rssOnly) && (
              <small>已排除仅支持搜索的站点。</small>
            )}
          </div>
          <Choice
            label="检查顺序"
            items={{ fixed: "按选择顺序", follow: "跟随站点优先级" }}
            value={order}
            onChange={setOrder}
          />
          <Numeric
            label="间隔（分钟）"
            min={15}
            max={1440}
            name="interval"
            start={30}
          />
          {!special && (
            <Choice
              label="核验方式"
              items={{ no: "仅搜索", yes: "取种核验文件" }}
              value={verify}
              onChange={(v) => {
                setVerify(v);
                if (v === "yes")
                  select(
                    sites.filter((id) =>
                      choices.some((s) => s.id === id && !s.rssOnly),
                    ),
                  );
              }}
            />
          )}
        </div>
        <small>
          监听不会提交下载。
          {verify === "yes" && "取种可能产生站点记录和保种义务。"}
        </small>
        <Message text={src.error || job.error} />
        <div className="line">
          <Button loading={job.busy}>保存监听</Button>
          <Button
            variant="ghost"
            type="button"
            disabled={job.busy}
            onClick={cancel}
          >
            取消
          </Button>
        </div>
      </form>
    </EditorDialog>
  );
}
export function Watches() {
  const { data, error, refresh, loading, poll } =
      useRead<WatchesData>("/me/watches"),
    job = useJob();
  const [show, set] = useState(false),
    [removing, remove] = useState(""),
    [selected, inspect] = useState("");
  useEffect(() => {
    if (!data?.items.some((w) => w.enabled && (!w.checked || w.queued))) return;
    const t = setInterval(poll, 3000);
    return () => clearInterval(t);
  }, [data]);
  function act(w: Watch, a: string) {
    void job.run(
      async () => {
        await api("/me/watches/" + w.id + "/" + a, "POST", undefined, {
          "If-Match": String(w.revision),
        });
        remove("");
        toast.success(
          a === "remove"
            ? "已移除监听"
            : a === "pause"
              ? "已暂停监听"
              : a === "resume"
                ? "已恢复监听"
                : "已提交检查",
        );
        refresh();
      },
      w.id + ":" + a,
    );
  }
  return (
    <section className="maintenance tc">
      <Title loading={loading} name="资源监听" kind="watch" refresh={refresh} />
      <Message text={error || job.error} />
      {data ? (
        <>
          <div className="heading">
            <strong>监听规则 · {data.items.length}</strong>
            {!show && <Button onClick={() => set(true)}>新建监听</Button>}
          </div>
          {show && (
            <Remote<
              { id: string; title: string; season: number; kind: string }[]
            > path="/me/watches/subscriptions">
              {(subscriptions) => (
                <CreateWatch
                  data={{ subscriptions }}
                  cancel={() => set(false)}
                  done={() => {
                    set(false);
                    refresh();
                  }}
                />
              )}
            </Remote>
          )}
          {!show && !data.items.length && (
            <EmptyState loading={loading}>暂无监听规则</EmptyState>
          )}
          <Paged>
            {data.items.map((w) => (
              <div className="row" key={w.id}>
                <div>
                  <div className="line">
                    <strong>{w.query}</strong>
                    <Badge variant={w.enabled ? "success" : "secondary"}>
                      {!w.enabled
                        ? "已暂停"
                        : w.queued || !w.checked
                          ? "排队中"
                          : "监听中"}
                    </Badge>
                  </div>
                  {selected === w.id && (
                    <EditorDialog
                      title={"监听详情 · " + w.query}
                      close={() => inspect("")}
                    >
                      <Remote<Watch> path={"/me/watches/" + w.id}>
                        {(w) => (
                          <>
                            <small>
                              {["movie", "music", "private"].includes(w.kind)
                                ? kinds[w.kind]
                                : "第 " +
                                  w.season +
                                  " 季 · 目标集 " +
                                  (w.targets.join("、") || "待核对")}{" "}
                              · {w.quality || "不限画质"}
                              {w.freeOnly ? " · 仅免费" : ""} ·{" "}
                              {w.verify ? "取种核验" : "仅搜索"}
                            </small>
                            <small>
                              {w.followOrder ? "跟随优先级" : "固定顺序"} ·{" "}
                              {w.labels.join(" → ")} · 每 {w.interval} 分钟
                            </small>
                            {w.summary && <p>{w.summary}</p>}
                          </>
                        )}
                      </Remote>
                    </EditorDialog>
                  )}
                  {w.summary && <p>{w.summary}</p>}
                  <small>
                    {kinds[w.kind]} · 上次 {stamp(w.checked)} · 下次{" "}
                    {stamp(w.due)}
                  </small>
                </div>
                <div className="line">
                  {removing === w.id ? (
                    <>
                      <Button
                        variant="destructive"
                        disabled={job.busy}
                        loading={job.action === w.id + ":remove"}
                        onClick={() => act(w, "remove")}
                      >
                        确认移除监听
                      </Button>
                      <Button variant="ghost" onClick={() => remove("")}>
                        取消
                      </Button>
                    </>
                  ) : (
                    <>
                      <Button variant="link" onClick={() => inspect(w.id)}>
                        详情
                      </Button>
                      {!!w.enabled && (
                        <Button
                          variant="outline"
                          disabled={!!w.queued || job.busy}
                          loading={job.action === w.id + ":check"}
                          onClick={() => act(w, "check")}
                        >
                          立即检查
                        </Button>
                      )}
                      <Button
                        variant="ghost"
                        disabled={job.busy}
                        loading={
                          job.action ===
                          w.id + (w.enabled ? ":pause" : ":resume")
                        }
                        onClick={() => act(w, w.enabled ? "pause" : "resume")}
                      >
                        {w.enabled ? "暂停" : "恢复"}
                      </Button>
                      <Button variant="ghost" onClick={() => remove(w.id)}>
                        移除
                      </Button>
                    </>
                  )}
                </div>
              </div>
            ))}
          </Paged>
          {!!data.feeds.length && <h2>共享 RSS</h2>}
          <Paged>
            {data.feeds.map((f) => (
              <div className="row" key={f.label}>
                <div>
                  {f.label} · {f.baseline ? "已建基线" : "等待基线"}
                  <small>{f.summary}</small>
                </div>
                <small>
                  最近读取 {stamp(f.checked)} · 下次 {stamp(f.due)}
                </small>
              </div>
            ))}
          </Paged>
        </>
      ) : (
        !error && <Loading>正在读取监听…</Loading>
      )}
    </section>
  );
}

type Item = {
  id: string;
  title: string;
  season: number;
  episode: number;
  site: string;
  operation: string;
  path: string;
  reason: string;
  auto: string;
  due?: number;
  pending?: number;
  lastCheck?: number;
  pinned: boolean;
  cleaned?: number;
  affected: number[];
};
type Rule = {
  sub: string;
  title: string;
  season: number;
  revision: number;
  days: number;
  hours: number;
  latest: number;
  summary?: string;
};
const title = (i: FileSummary) =>
  i.title +
  (i.episode ? " · 第 " + i.season + " 季 第 " + i.episode + " 集" : " · 电影");
type FileSummary = Omit<Item, "affected" | "path" | "operation" | "cleaned">;
function FileLine({ i }: { i: FileSummary | Item }) {
  return (
    <div>
      <strong>{title(i)}</strong>
      <small>
        {i.site} ·{" "}
        {i.due
          ? (i.due * 1000 <= Date.now() ? "已到期 " : "到期 ") + stamp(i.due)
          : i.auto || "完成后计算"}
        {i.reason ? " · " + i.reason : ""}
      </small>
      {"path" in i && i.path && <small>{i.path}</small>}
      {"affected" in i && i.affected.length > 1 && (
        <small>首次清理将停止整包做种 · 第 {i.affected.join("、")} 集</small>
      )}
    </div>
  );
}
function SeasonRule({ r, refresh }: { r: Rule; refresh: () => void }) {
  const job = useJob(),
    [history, set] = useState("no"),
    [edit, toggle] = useState(false),
    [preview, show] = useState<{ preview: string; items: Item[] }>();
  return (
    <article>
      <div className="row">
        <div>
          <strong>
            {r.title} · 第 {r.season} 季
          </strong>
          <small>
            {r.days
              ? "保留 " +
                r.days +
                " 天 · 保护最新 " +
                r.latest +
                " 集 · 最低做种 " +
                r.hours +
                " 小时"
              : "自动清理已关闭"}
          </small>
          {r.summary && <small>{r.summary}</small>}
        </div>
        <Button
          variant="outline"
          onClick={() => {
            toggle(!edit);
            show(undefined);
          }}
        >
          {edit ? "取消" : "设置规则"}
        </Button>
      </div>
      {edit && (
        <EditorDialog
          title={"清理规则 · " + r.title}
          close={() => {
            toggle(false);
            show(undefined);
            job.setError("");
          }}
          busy={job.busy}
          wide
        >
          <form
            onChange={() => show(undefined)}
            onSubmit={(e) => {
              e.preventDefault();
              const f = fields(e.currentTarget);
              void job.run(async () => {
                const result = await api<{ preview: string; items: Item[] }>(
                  "/me/cleanup/rules/" +
                    r.sub +
                    (preview ? "/save" : "/preview"),
                  "POST",
                  {
                    days: Number(f.days),
                    latest: Number(f.latest),
                    hours: Number(f.hours),
                    history: history === "yes",
                    preview: preview?.preview || "",
                  },
                );
                if (preview) {
                  toast.success("清理规则已保存");
                  toggle(false);
                  refresh();
                } else show(result);
              });
            }}
          >
            <div className="mgrid">
              <Numeric
                name="days"
                start={r.revision ? r.days : 30}
                label="保留天数（0 关闭）"
                max={3650}
              />
              <Numeric
                name="latest"
                start={r.latest}
                label="保护最新集数"
                max={999}
              />
              <Numeric
                name="hours"
                start={r.hours}
                label="最低做种小时"
                max={8760}
              />
              <Choice
                label="历史文件"
                value={history}
                onChange={(v) => {
                  set(v);
                  show(undefined);
                }}
                items={{
                  no: r.days ? "维持原纳入范围" : "仅后续新记录",
                  yes: "纳入历史文件",
                }}
              />
            </div>
            {preview && (
              <>
                <strong>影响清单 · {preview.items.length} 条</strong>
                {preview.items.map((i) => (
                  <FileLine key={i.id} i={i} />
                ))}
                <p className="mwarn">
                  按原完成时间计算。已到期文件可能在下轮被永久删除，暂停追更不会停止清理。
                </p>
              </>
            )}
            <Message text={job.error} />
            <div className="line">
              <Button loading={job.busy}>
                {preview ? "确认保存规则" : "预览影响"}
              </Button>
            </div>
          </form>
        </EditorDialog>
      )}
    </article>
  );
}
function FileAction({ i, refresh }: { i: FileSummary; refresh: () => void }) {
  const [open, show] = useState(false);
  if (open)
    return (
      <Remote<Item> path={"/me/cleanup/" + i.id}>
        {(detail) => (
          <FileControls
            i={detail}
            refresh={() => {
              show(false);
              refresh();
            }}
            close={() => show(false)}
            expanded
          />
        )}
      </Remote>
    );
  return <FileControls i={i} refresh={refresh} expand={() => show(true)} />;
}
function FileControls({
  i,
  refresh,
  expand,
  close,
  expanded,
}: {
  i: Item | FileSummary;
  refresh: () => void;
  expand?: () => void;
  close?: () => void;
  expanded?: boolean;
}) {
  const job = useJob(),
    [preview, set] = useState(""),
    [delay, extend] = useState(false);
  function run(action: string, days?: number) {
    void job.run(async () => {
      if (action === "pin")
        await api("/me/records/" + i.id + "/protection", "PATCH", {
          pinned: !i.pinned,
        });
      else {
        const result = await api<{
          preview: string;
          confirmed: boolean;
          item: Item;
        }>(
          "/me/cleanup/" + i.id + "/" + action,
          "POST",
          days ? { days } : { preview },
        );
        if (action === "preview") {
          if (
            !("operation" in i) ||
            result.item.operation !== i.operation ||
            result.item.path !== i.path ||
            JSON.stringify(result.item.affected) !== JSON.stringify(i.affected)
          ) {
            refresh();
            throw Error("原任务已变化，请核对并重新预览");
          }
          set(result.preview);
          return;
        }
      }
      set("");
      extend(false);
      refresh();
    }, action);
  }
  return (
    <article>
      <div className="row">
        <FileLine i={i} />
        <div className="line">
          <Button
            variant="link"
            disabled={job.busy}
            onClick={expanded ? close : expand}
          >
            {expanded ? "收起" : "详情"}
          </Button>
          {i.pending ? (
            <>
              <small>
                最近核对 {stamp(i.lastCheck)} · 满 60 秒可核对，无法撤回已发请求
              </small>
              <Button
                variant="outline"
                disabled={job.busy || Date.now() < i.pending * 1000 + 60000}
                loading={job.action === "retain"}
                onClick={() => run("retain")}
              >
                核对并保留
              </Button>
            </>
          ) : (
            <>
              <Button
                variant="ghost"
                disabled={job.busy}
                loading={job.action === "pin"}
                onClick={() => run("pin")}
              >
                {i.pinned ? "解除永久保留" : "永久保留"}
              </Button>
              {i.due && !i.pinned && (
                <Button variant="ghost" onClick={() => extend(!delay)}>
                  延期
                </Button>
              )}
              {expanded && !i.reason && (
                <Button
                  variant="outline"
                  disabled={job.busy}
                  loading={job.action === "preview"}
                  onClick={() => run("preview")}
                >
                  预览删除
                </Button>
              )}
            </>
          )}
        </div>
      </div>
      {delay && (
        <EditorDialog
          title={"延期清理"}
          close={() => {
            extend(false);
            job.setError("");
          }}
          busy={job.busy}
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              run("extend", Number(fields(e.currentTarget).days));
            }}
          >
            <div className="line">
              <Numeric
                name="days"
                start={3}
                label="延期天数"
                min={1}
                max={3650}
              />
              <Button loading={job.busy}>确认延期</Button>
            </div>
          </form>
          <Message text={job.error} />
        </EditorDialog>
      )}
      {preview && "affected" in i && (
        <>
          <p className="mwarn">
            将永久删除 {title(i)} · {i.site} · 任务 {i.operation} · {i.path}。
            {i.affected.length > 1
              ? "整份任务的第 " +
                i.affected.join("、") +
                " 集都将停止做种，其他视频保留。"
              : i.affected.length
                ? "原任务将停止做种。"
                : ""}
            文件无法恢复。
          </p>
          <div className="line">
            <Button
              variant="destructive"
              disabled={job.busy}
              loading={job.action === "delete"}
              onClick={() => run("delete")}
            >
              确认永久删除
            </Button>
            <Button variant="ghost" onClick={() => set("")}>
              取消
            </Button>
          </div>
        </>
      )}
      {!delay && <Message text={job.error} />}
    </article>
  );
}
export function Cleanup() {
  const { data, error, refresh, loading, poll } = useRead<{
    items: FileSummary[];
    rules: Rule[];
  }>("/me/cleanup");
  useEffect(() => {
    if (!data?.items.some((i) => i.pending)) return;
    const t = setInterval(poll, 10000);
    return () => clearInterval(t);
  }, [data]);
  function list(pin: boolean) {
    const rows = data!.items.filter((i) => i.pinned === pin);
    return rows.length ? (
      <Paged>
        {rows.map((i) => (
          <FileAction key={JSON.stringify(i)} i={i} refresh={refresh} />
        ))}
      </Paged>
    ) : (
      <EmptyState loading={loading}>
        {pin ? "暂无永久保留的文件" : "暂无待清理文件"}
      </EmptyState>
    );
  }
  return (
    <section className="maintenance tc">
      <Title
        loading={loading}
        name="文件清理"
        kind="cleanup"
        refresh={refresh}
      />
      <Message text={error} />
      {data ? (
        <Tabs
          className="tc-tabs"
          defaultValue={location.search.includes("rules") ? "rules" : "files"}
          items={[
            { id: "files", name: "待清理文件", content: list(false) },
            { id: "pinned", name: "永久保留", content: list(true) },
            {
              id: "rules",
              name: "清理规则",
              content: data.rules.length ? (
                <Paged>
                  {data.rules.map((r) => (
                    <SeasonRule
                      key={r.sub + r.revision}
                      r={r}
                      refresh={refresh}
                    />
                  ))}
                </Paged>
              ) : (
                <EmptyState loading={loading}>
                  暂无订阅，可先在「找资源」订阅剧集。
                </EmptyState>
              ),
            },
          ]}
        />
      ) : (
        !error && <Loading>正在读取文件…</Loading>
      )}
    </section>
  );
}

type Policy = {
  enabled: boolean;
  sites: string[];
  minutes: number;
  rounds: number;
  parallel: number;
  max_mb: number;
  min_seeds: number;
  reserve_gb: number;
  days: number;
  order: string;
  free: string;
  hr: string;
};
type RefillData = {
  ready: boolean;
  directory: string;
  minimum: number;
  sites: Site[];
  policy: Policy;
  revision: number;
  checked?: number;
  due?: number;
  summary: string;
  jobs: {
    id: string;
    site: string;
    client: string;
    note: string;
    created: number;
    state: string;
    due?: number;
    canCheck: boolean;
  }[];
};
function RefillForm({
  data: d,
  refresh,
}: {
  data: RefillData;
  refresh: () => void;
}) {
  const job = useJob(),
    [p, set] = useState(d.policy),
    [confirm, ask] = useState(false);
  function update(v: Partial<Policy>) {
    set({ ...p, ...v });
    ask(false);
  }
  const numbers: [keyof Policy, string, number, number][] = [
    ["minutes", "检查间隔（分钟）", 1, 1440],
    ["rounds", "连续不足轮数", 1, 100],
    ["parallel", "每站并发", 1, 10],
    ["max_mb", "单种上限（MB）", 1, 1000000],
    ["min_seeds", "最低做种人数", 1, 1000000],
    ["reserve_gb", "预留空间（GB）", 0, 1000000],
    ["days", "保留天数（0 永久）", 0, 3650],
  ];
  return (
    <form
      onChange={() => ask(false)}
      onSubmit={(e) => {
        e.preventDefault();
        const f = fields(e.currentTarget);
        if (p.enabled && !confirm) {
          ask(true);
          return;
        }
        void job.run(async () => {
          await api(
            "/admin/refill",
            "PATCH",
            {
              ...p,
              ...Object.fromEntries(numbers.map(([k]) => [k, Number(f[k])])),
            },
            { "If-Match": String(d.revision) },
          );
          toast.success("补种策略已保存");
          refresh();
        });
      }}
    >
      <div className="settings-bar">
        <small>
          独立目录 · {d.directory || "未配置"}
          {!d.ready ? " · 需在 v2 连接文件中授权独立下载器和挂载。" : ""}
        </small>
        <div className="line">
          <Button
            loading={job.busy}
            disabled={job.busy || (p.enabled && (!d.ready || !p.sites.length))}
          >
            {confirm ? "确认启用补种" : "保存策略"}
          </Button>
          {confirm && (
            <Button type="button" variant="ghost" onClick={() => ask(false)}>
              取消
            </Button>
          )}
        </div>
      </div>
      {confirm && (
        <p className="mwarn">
          将向 {p.sites.join("、") || "未选站点"}{" "}
          提交独立下载，消耗流量和磁盘空间。
          {p.free !== "only" && "可能产生费用。"}
          {p.hr !== "exclude" && "可能承担保种义务。"}保留天数大于 0
          时，符合条件的到期文件会被永久删除。
        </p>
      )}
      <Message text={job.error} />
      <div className="mgrid">
        <Choice
          label="自动补种"
          items={{ off: "关闭", on: "开启" }}
          value={p.enabled ? "on" : "off"}
          onChange={(v) => update({ enabled: v === "on" })}
        />
        <div className="field mwide">
          授权站点
          <SiteSelect
            aria-label="授权站点"
            options={options(d.sites)}
            placeholder="选择允许补种的站点"
            emptyText="暂无已绑定的兼容站点"

            value={p.sites}
            onValueChange={(sites) => update({ sites })}
          />
        </div>
      </div>
      <div className="mgrid">
        {numbers.map(([k, label, min, max]) => (
          <Numeric
            key={k}
            name={k}
            min={min}
            max={max}
            start={Number(p[k])}
            label={label}
          />
        ))}
        <Choice
          label="费用"
          items={{
            only: "仅免费",
            prefer: "优先免费（可收费）",
            any: "不限费用",
          }}
          value={p.free}
          onChange={(free) => update({ free })}
        />
        <Choice
          label="候选排序"
          items={{ small: "体积从小到大", popular: "做种人数优先" }}
          value={p.order}
          onChange={(order) => update({ order })}
        />
        <Choice
          label="保种要求"
          items={{
            exclude: "仅明确无 H&R",
            known: "允许明确有 H&R",
            all: "允许未知及有 H&R",
          }}
          value={p.hr}
          onChange={(hr) => update({ hr })}
        />
      </div>
    </form>
  );
}
export function Refill() {
  const {
      data: d,
      error,
      refresh,
      loading,
    } = useRead<RefillData>("/admin/refill"),
    job = useJob();
  const [version, reload] = useState(0);
  const [stats, set] = useState<{
    items: {
      label: string;
      healthy: number;
      downloading: number;
      gap: number;
    }[];
  }>();
  return (
    <section className="maintenance tc">
      <Title
        loading={loading}
        name="自动补种"
        kind="refill"
        refresh={() => {
          refresh();
          reload((x) => x + 1);
        }}
      />
      <Message text={error || job.error} />
      {d ? (
        <>
          <div className="row">
            <div>
              <div className="line">
                <Badge variant={d.policy.enabled ? "success" : "secondary"}>
                  {d.policy.enabled ? "已开启" : "已关闭"}
                </Badge>
                <strong>每站做种下限 · {d.minimum}</strong>
              </div>
              <small>
                {!d.minimum
                  ? "下限为 0，补种与回收已暂停。"
                  : "上次检查 " + stamp(d.checked) + " · 下次 " + stamp(d.due)}
              </small>
              {d.summary && <small>{d.summary}</small>}
            </div>
            <div className="line">
              <Button variant="ghost" asChild>
                <a href="/admin/sites">调整做种下限</a>
              </Button>
              <Button
                variant="outline"
                disabled={job.busy}
                loading={job.action === "inspect"}
                onClick={() =>
                  void job.run(async () => {
                    set(undefined);
                    set(await api("/admin/protection/inspect", "POST"));
                  }, "inspect")
                }
              >
                刷新做种统计
              </Button>
            </div>
          </div>
          {stats && !stats.items.length && (
            <EmptyState compact>暂无做种统计</EmptyState>
          )}
          {stats?.items.map((s) => (
            <div key={s.label} className="row">
              <strong>{s.label}</strong>
              <span>
                健康 {s.healthy} · 下载中 {s.downloading} · 缺口 {s.gap}
              </span>
            </div>
          ))}
          <Tabs
            className="tc-tabs"
            items={[
              {
                id: "policy",
                name: "补种策略",
                content: (
                  <RefillForm key={d.revision} data={d} refresh={refresh} />
                ),
              },
              {
                id: "jobs",
                name: "补种记录",
                content: (
                  <Remote<RefillData["jobs"]>
                    path="/admin/refill/jobs"
                    key={version}
                  >
                    {(jobs) =>
                      jobs.length ? (
                        <Paged>
                          {jobs.map((j) => (
                            <div className="row" key={j.id}>
                              <div>
                                <strong>
                                  {j.site} · {j.client}
                                </strong>
                                <small>
                                  {stamp(j.created)} · {j.note}{" "}
                                  {j.due ? " · 到期 " + stamp(j.due) : ""}
                                </small>
                              </div>
                              {j.state === "pending" && (
                                <Button
                                  disabled={!j.canCheck || job.busy}
                                  onClick={() =>
                                    void job.run(async () => {
                                      await api(
                                        "/admin/refill/" + j.id + "/skip",
                                        "POST",
                                      );
                                      refresh();
                                      reload((x) => x + 1);
                                    })
                                  }
                                >
                                  核对并跳过
                                </Button>
                              )}
                            </div>
                          ))}
                        </Paged>
                      ) : (
                        <EmptyState>暂无补种记录</EmptyState>
                      )
                    }
                  </Remote>
                ),
              },
            ]}
          />
        </>
      ) : (
        !error && <Loading>正在读取策略…</Loading>
      )}
    </section>
  );
}

type UnusedDownload = {
  id: string;
  title: string;
  site: string;
  season: number;
  episodes: number[];
  size: number | null;
  allocated: number | null;
  seconds: number | null;
  status: string;
  reason: string;
  extended: number | null;
};
type ReclaimPreview = {
  preview: string;
  expires: number;
  files: number;
  size: number;
  seconds: number;
  minimum: number;
  healthyAfter: number;
  episodes: number[];
};
function disk(value: number | null) {
  if (value === null) return "待核对";
  const unit = Math.min(4, Math.floor(Math.log2(Math.max(1, value)) / 10));
  return (
    (value / 1024 ** unit).toLocaleString("zh-CN", {
      maximumFractionDigits: 2,
    }) +
    " " +
    ["B", "KiB", "MiB", "GiB", "TiB"][unit]
  );
}
function duration(seconds: number | null) {
  if (seconds === null) return "时长未知";
  const minutes = Math.floor(seconds / 60);
  return minutes < 1
    ? "不足 1 分钟"
    : (minutes >= 60 ? Math.floor(minutes / 60) + " 小时 " : "") +
        (minutes % 60) +
        " 分钟";
}
function ReclaimRow({
  item,
  finish,
}: {
  item: UnusedDownload;
  finish: (message: string) => void;
}) {
  const job = useJob();
  const [check, set] = useState<ReclaimPreview>();
  const root = "/admin/reclaim/" + item.id;
  function inspect() {
    void job.run(async () => {
      const data = await api<ReclaimPreview>(root + "/preview", "POST");
      if (
        data.size !== item.size ||
        JSON.stringify(item.episodes) !== JSON.stringify(data.episodes)
      )
        throw Error("回收范围已变化，请刷新列表");
      set(data);
    });
  }
  function remove() {
    if (!check) return;
    void job.run(async () => {
      try {
        const result = await api<{ summary: string }>(
          root + "/confirm",
          "POST",
          { preview: check.preview, expires: check.expires },
        );
        finish(item.title + " · " + result.summary);
      } finally {
        set(undefined);
      }
    });
  }
  return (
    <article className="row">
      <div>
        <strong>
          {item.title}
          {item.season ? " · 第 " + item.season + " 季" : ""}
        </strong>
        <small>
          {item.site} ·{" "}
          {item.season ? "第 " + item.episodes.join("、") + " 集" : "电影"} ·
          文件大小 {disk(item.size)}
        </small>
        <small>
          磁盘占用 {disk(item.allocated)} ·{" "}
          <Badge variant="secondary">{item.status}</Badge> ·{" "}
          {duration(check?.seconds ?? item.seconds)}
        </small>
        {item.reason && (
          <small>
            <Badge variant="outline">受保护</Badge> {item.reason}
            {item.reason.includes("延期")
              ? " · 至 " + stamp(item.extended ?? undefined)
              : ""}
          </small>
        )}
        {check && (
          <div role="status">
            <small>
              <Badge variant="success">检查通过</Badge> 回收后本站健康做种{" "}
              {check.healthyAfter} 个，下限 {check.minimum} 个 · 确认有效至{" "}
              {stamp(check.expires)}
            </small>
            <strong>
              将停止做种，永久删除 {check.files} 个下载文件，共{" "}
              <span className="whitespace-nowrap">{disk(check.size)}。</span>
            </strong>
            <small>
              仅清理下载目录，保留入库副本和历史记录。快照或回收站可能影响释放空间。
            </small>
          </div>
        )}
        <Message text={job.error} />
      </div>
      {!item.reason && (
        <div className="line">
          {check ? (
            <>
              <Button
                variant="destructive"
                disabled={job.busy}
                loading={job.busy}
                onClick={remove}
              >
                确认回收并删除文件
              </Button>
              <Button
                variant="ghost"
                disabled={job.busy}
                onClick={() => set(undefined)}
              >
                取消
              </Button>
            </>
          ) : (
            <Button variant="outline" loading={job.busy} onClick={inspect}>
              安全检查
            </Button>
          )}
        </div>
      )}
    </article>
  );
}
export function Reclaim() {
  const { data, error, refresh, loading } = useRead<{
    items: UnusedDownload[];
    minimum: number;
    checked: number;
  }>("/admin/reclaim");

  const [page, go] = useState(1);
  const [filter, choose] = useState("all");
  const all = data?.items ?? [];
  const rows = all.filter(
    (i) => filter === "all" || (filter === "protected" ? i.reason : !i.reason),
  );
  const n = Math.min(page, Math.max(1, Math.ceil(rows.length / 10)));
  const amount = all.reduce((a, i) => a + (i.allocated ?? 0), 0);
  const unknown = all.filter((i) => i.allocated === null).length;
  function finish(text: string) {
    if (text) toast.info(text);
    refresh();
  }
  return (
    <>
      <Title
        loading={loading}
        name="共享资源回收"
        kind="reclaim"
        refresh={() => finish("")}
      />
      <Message text={error} />

      {loading && !data && <Loading>正在核对占用和做种状态…</Loading>}
      {data && !all.length && <EmptyState>暂无无人使用的下载资源</EmptyState>}
      {data && !!all.length && (
        <div className="maintenance">
          <div className="line list-filter">
            <div className="filter-picker">
              <Picker
                label="回收状态"
                items={{
                  all: "全部状态",
                  check: "待检查",
                  protected: "受保护",
                }}
                value={filter}
                onChange={(v) => {
                  choose(v);
                  go(1);
                }}
              />
            </div>
            <small>
              无人使用 {all.length} 份 · 已核实占用 {disk(amount)}
              {unknown ? " · 另有 " + unknown + " 份待核对" : ""} · 做种下限{" "}
              {data.minimum} 个
            </small>
            <div className="line filter-actions">
              <Button
                variant="ghost"
                onClick={() => {
                  choose("all");
                  go(1);
                }}
              >
                重置
              </Button>
            </div>
          </div>
          {!rows.length && (
            <EmptyState loading={loading} kind="filtered">
              没有符合条件的资源
            </EmptyState>
          )}
          {rows.slice((n - 1) * 10, n * 10).map((item) => (
            <ReclaimRow
              key={item.id + ":" + data.checked}
              item={item}
              finish={finish}
            />
          ))}
          <Pager
            number={n}
            next={rows.length > 10 * n ? n + 1 : null}
            total={rows.length}
            go={go}
          />
        </div>
      )}
    </>
  );
}
