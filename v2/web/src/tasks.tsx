import { toast } from "./sera/toast";
import { EditorDialog, Paged } from "./overlays";
import { DownloadStatus, type DownloadEvidence } from "./download-status";
import { useState, useEffect, createContext, useContext } from "react";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { api, useJob, useRead, percent } from "./client";
import Button from "./sera/button";
import Badge from "./sera/badge";
import Tabs from "./sera/tabs";
import {
  Loading,
  EmptyState,
  Field,
  Message,
  Picker,
  Pager,
  fields,
} from "./ui";
import "./tasks.css";

const tabs: Record<string, string> = {
  overview: "任务概览",
  calendar: "任务日历",
  plans: "定时任务",
  history: "执行记录",
  issues: "异常任务",
};
const manage: Record<string, string> = {
  metadata: "/metadata",
  subtitle: "/subtitles",
  notify: "/notifications",
  system_notify: "/admin/notifications",
  scrape: "/admin/scrape",
  pipeline: "/admin/scrape#pipeline",
  rss: "/watches",
  watch: "/watches",
  cleanup: "/cleanup",
  reclaim: "/admin/reclaim",
  refill: "/admin/refill",
  seed_sync: "/admin/seed-issues",
};
const kinds: Record<string, string> = {
  rss: "共享 RSS",
  watch: "资源监听",
  cleanup: "文件清理",
  metadata: "影视资料",
  subtitle: "字幕管理",
  notify: "消息通知",
  reclaim: "共享资源回收",
  refill: "自动补种",
  seed_sync: "站方保种同步",
  scrape: "媒体刮削",
  pipeline: "自动入库",
  system_notify: "系统通知",
  attendance: "自动签到",
  follow: "追更检查",
  delivery: "下载交付",
};
const states: Record<string, string> = {
  success: "成功",
  handled: "已处理",
  failed: "失败",
  partial: "部分成功",
  unknown: "待核对",
  running: "执行中",
  pending: "未到点",
  missed: "未见执行",
  skipped: "已跳过",
  forecast: "预计",
  legacy: "历史记录",
};
const triggers: Record<string, string> = {
  scheduled: "定时",
  manual: "手动",
  event: "事件",
  unknown: "来源未知",
};
type Cell = {
  day: string;
  known: boolean;
  forecast: boolean;
  expected: number;
  done: number;
  total: number;
  issues: number;
  pending: number;
  success: number;
  running: number;
  other: number;
  failed: number;
  unknown: number;
  missed: number;
};
const TaskQuery = createContext("");
type Run = {
  episodes?: number[];
  episodeCount?: number;
  object?: string;
  id: string;
  day: string;
  title: string;
  kind: string;
  status: string;
  trigger: string;
  scheduled?: number;
  started?: number;
  ended?: number;
  count?: number;
  first?: number;
  revision?: number;
  summary: string;
  reward?: string;
  weekly?: string;
  conditions?: {
    episodes?: number[];
    verify?: boolean;
    targets?: number[];
    freeOnly?: boolean;
    start: number;
    season: number;
    interval: number;
    revision: number;
    quality: string;
  };
  items?: (DownloadEvidence & {
    episode: number;
    transfer: string;
    progress: number | null;
    checked?: number;
    id: string;
  })[];
};
type Plan = {
  id: string;
  title: string;
  kind: string;
  due?: number;
  time: string;
  enabled: boolean;
  synced?: number;
  checked?: number;
  summary: string;
  revision: number;
  interval?: number;
  season: number;
  start: number;
};
type Policy = { revision: number; detail: number; daily: number };
type Receiver = {
  checked?: number;
  online: boolean;
  linked: boolean;
  configured: boolean;
  revision: number;
  labels: Record<string, string>;
  changes: {
    at: number;
    revision: number;
    plan: Record<string, { enabled: boolean; time: string }>;
  }[];
};
type Board = {
  shared: Record<string, number> | null;
  sites: string[];
  today: string;
  day: string;
  asOf: number;
  receiver: Receiver | null;
  plans: Plan[];
  calendar: Cell[];
  details: Run[];
  attendanceToday?: Cell;
  trend: Cell[];
  issues: Run[];
  issueCount: number;
  recent: Run[];
  items: Run[];
  total: number;
  nextPage: number | null;
  report: {
    through: string;
    rate: number | null;
    done: number;
    expected: number;
    full: number;
    streak: number;
    complete: boolean;
    boundary: boolean;
  } | null;
  retention: Policy;
  detailFrom: string;
};
type Route = {
  view: string;
  day: string;
  kind: string;
  site: string;
  trigger: string;
  status: string;
  page: number;
  onlyDay: boolean;
  q: string;
  week: boolean;
};
type Go = (next: Partial<Route>) => void;
const initial: Route = {
  view: "overview",
  day: "",
  kind: "",
  site: "",
  trigger: "",
  status: "",
  page: 1,
  onlyDay: false,
  q: "",
  week: false,
};
const stamp = (n?: number) =>
  n
    ? new Date((n + 28800) * 1000).toISOString().slice(0, 16).replace("T", " ")
    : "未知";
function failure(s: string) {
  return ["failed", "partial", "unknown", "missed"].includes(s);
}
function Runs({
  rows,
  refresh,
  empty = "暂无执行记录",
}: {
  rows: Run[];
  refresh: () => void;
  empty?: string;
}) {
  return rows.length ? (
    <>
      {rows.map((r) => (
        <RunRow key={r.id} row={r} refresh={refresh} />
      ))}
    </>
  ) : (
    <EmptyState compact>{empty}</EmptyState>
  );
}
function Timeline({ id }: { id: string }) {
  const { data, error } = useRead<{ at: number; transfer: string }[]>(
    "/me/records/" + id + "/timeline",
  );
  return (
    <>
      <Message text={error} />
      {!data && !error && <Loading />}
      {data && !data.length && <EmptyState compact>暂无状态记录</EmptyState>}
      {data?.map((entry, n) => (
        <small key={n}>
          {stamp(entry.at)} · {entry.transfer}
        </small>
      ))}
    </>
  );
}
function RunRow({ row: r, refresh }: { row: Run; refresh: () => void }) {
  const [open, set] = useState(false);
  const done = ["handled", "success"].includes(r.status);
  const episodes = r.episodes || [];
  const summary = r.summary
    ?.split(" · ")
    .filter((part) => part.trim() !== states[r.status])
    .join(" · ");
  return (
    <article className="tc-run">
      <div className="row">
        <div>
          <strong>{r.title}</strong>
          {episodes.length > 0 && (
            <span>
              {" "}
              · 第 {episodes.slice(0, 3).join("、")} 集
              {(r.episodeCount || 0) > 3 ? "等 " + r.episodeCount + " 集" : ""}
            </span>
          )}
          {r.count && r.count > 1 ? " · " + r.count + " 次" : ""}
          <small>
            {kinds[r.kind]} · {triggers[r.trigger]} ·{" "}
            {r.started
              ? stamp(r.started)
              : r.scheduled
                ? "计划 " + stamp(r.scheduled)
                : r.day}
          </small>
        </div>
        <div className="tc-result">
          <Badge
            variant={
              r.status === "unknown"
                ? "warning"
                : failure(r.status)
                  ? "destructive"
                  : done
                    ? "success"
                    : r.status === "running"
                      ? "default"
                      : "secondary"
            }
          >
            {states[r.status]}
          </Badge>
          {summary && <span>{summary}</span>}
          {r.reward && <b>+{r.reward}</b>}
        </div>
        <Button variant="ghost" aria-expanded={open} onClick={() => set(!open)}>
          {open ? "收起" : "详情"}
        </Button>
      </div>
      {open && <RunDetail row={r} refresh={refresh} />}
    </article>
  );
}

function RunDetail({ row, refresh }: { row: Run; refresh: () => void }) {
  const query = useContext(TaskQuery);
  const {
    data: r,
    error,
    refresh: retry,
  } = useRead<Run>(
    query + "&" + new URLSearchParams({ runId: row.id, runKind: row.kind }),
  );
  const job = useJob();
  if (error)
    return (
      <>
        <Message text={error} />
        <Button variant="outline" onClick={retry}>
          重试
        </Button>
      </>
    );
  if (!r) return <Loading>正在读取详情…</Loading>;
  const cond = r.conditions,
    sign = r.kind === "attendance";
  return (
    <div className="tc-detail">
      {row.summary !== r.summary && <p>{r.summary}</p>}
      <p>
        {r.scheduled ? "计划 " + stamp(r.scheduled) + " · " : ""}开始{" "}
        {stamp(r.started)} · 结束 {stamp(r.ended)} · 耗时{" "}
        {r.started && r.ended
          ? Math.max(0, r.ended - r.started) + " 秒"
          : "未知"}
      </p>
      {r.first && (
        <p>
          首次 {stamp(r.first)} · 末次 {stamp(r.started)}
        </p>
      )}
      {r.revision && <p>计划版本 {r.revision} · 北京时间</p>}
      {r.weekly && <p>周奖励单独核对 · {r.weekly}</p>}
      {r.kind === "watch" && cond && (
        <p>
          目标 {cond.targets?.join("、") || "以本次记录为准"} ·{" "}
          {cond.quality || "不限画质"} · {cond.freeOnly ? "仅免费" : "不限费用"}{" "}
          · {cond.verify ? "取种核验" : "仅搜索"}
        </p>
      )}
      {cond?.revision && (
        <p>
          第 {cond.season} 季 · 从第 {cond.start} 集开始 · {cond.quality} ·
          规则版本 {cond.revision}
        </p>
      )}
      {r.items?.map((i) => (
        <p key={i.id}>
          {i.episode ? "第 " + i.episode + " 集" : "电影"} ·{" "}
          <Badge variant="secondary">
            {i.transfer}
            {i.progress != null && i.progress < 1
              ? " · 下载器 " + percent(i.progress)
              : ""}
          </Badge>{" "}
          · 核对时间 {stamp(i.checked)}
          <DownloadStatus row={i} />
        </p>
      ))}
      {!!r.items?.length && <Timeline id={r.items[0].id} />}
      <div className="line">
        {sign ? (
          <Button
            variant="outline"
            loading={job.busy}
            onClick={() =>
              void job.run(async () => {
                try {
                  await api("/system/attendance/sync", "POST");
                } finally {
                  refresh();
                }
              })
            }
          >
            核对接收器回执
          </Button>
        ) : (
          <Button variant="outline" asChild>
            <a
              href={
                r.kind === "metadata" && r.object
                  ? "/metadata?id=" + r.object
                  : manage[r.kind] || (r.items ? "/records" : "/subscriptions")
              }
            >
              {manage[r.kind]
                ? kinds[r.kind]
                : r.items
                  ? "下载记录"
                  : "我的订阅"}
            </a>
          </Button>
        )}
      </div>
      <Message text={job.error} />
    </div>
  );
}
function PlanRow({
  p,
  info,
  refresh,
}: {
  p: Plan;
  info: Receiver | null;
  refresh: () => void;
}) {
  const [editing, set] = useState(false),
    [enabled, enable] = useState(p.enabled),
    job = useJob();
  if (manage[p.kind])
    return (
      <article className="row">
        <div>
          <strong>{p.title}</strong>
          <small>
            {kinds[p.kind]} ·{" "}
            <Badge variant={p.enabled ? "success" : "secondary"}>
              {p.enabled ? "已启用" : "已暂停"}
            </Badge>
            {p.enabled && p.interval ? " 每 " + p.interval + " 分钟" : ""}
            {p.due ? " · 下次 " + stamp(p.due) : ""}
          </small>
          {p.summary && (
            <small>
              {stamp(p.checked)} · {p.summary}
            </small>
          )}
        </div>
        <Button variant="outline" asChild>
          <a href={manage[p.kind]}>管理{kinds[p.kind]}</a>
        </Button>
      </article>
    );
  return (
    <article>
      <div className="row">
        <div>
          <strong>{p.title}</strong>
          <small>
            {info
              ? "每天 " + p.time
              : "第 " +
                p.season +
                " 季 · " +
                (p.interval ? "每 " + p.interval + " 分钟" : "手动检查")}
            {p.due ? " · 下次 " + stamp(p.due) : ""}
          </small>
          {info && (
            <small>
              {p.synced ? (
                "登录状态同步 " + stamp(p.synced)
              ) : (
                <Badge variant="warning">未同步登录状态</Badge>
              )}
            </small>
          )}
          {p.summary && (
            <small>
              最近{info ? "诊断" : "检查"} {stamp(p.checked)} · {p.summary}
            </small>
          )}
        </div>
        <Badge variant={p.enabled ? "success" : "secondary"}>
          {p.enabled ? "已启用" : "已暂停"}
        </Badge>
        {info ? (
          <Button
            disabled={!info.online || !info.linked}
            variant="outline"
            onClick={() => {
              set(!editing);
              enable(p.enabled);
              job.setError("");
            }}
          >
            {editing ? "取消" : "编辑计划"}
          </Button>
        ) : (
          <div className="line">
            <Button
              variant="outline"
              loading={job.busy}
              onClick={() =>
                void job.run(async () => {
                  await api(
                    "/me/subscriptions/" +
                      p.id +
                      (p.enabled ? "/pause" : "/resume"),
                    "POST",
                    undefined,
                    { "If-Match": String(p.revision) },
                  );
                  refresh();
                })
              }
            >
              {p.enabled ? "暂停" : "恢复"}
            </Button>
            <Button variant="ghost" asChild>
              <a href="/subscriptions">订阅设置</a>
            </Button>
          </div>
        )}
      </div>
      {editing && info && (
        <EditorDialog
          title={"编辑计划 · " + p.title}
          close={() => {
            set(false);
            job.setError("");
          }}
          busy={job.busy}
        >
          <form
            className="tc-detail"
            onSubmit={(e) => {
              e.preventDefault();
              const val = fields(e.currentTarget);
              void job.run(async () => {
                try {
                  await api(
                    "/system/attendance/" + p.id,
                    "PATCH",
                    { enabled, time: val.time },
                    { "If-Match": String(info.revision) },
                  );
                  toast.success("签到计划已保存");
                  set(false);
                } finally {
                  refresh();
                }
              });
            }}
          >
            <div className="line">
              <Field
                label="北京时间"
                type="time"
                name="time"
                required
                defaultValue={p.time}
              />
              <Picker
                label="签到计划状态"
                items={{ on: "启用", off: "暂停" }}
                value={enabled ? "on" : "off"}
                onChange={(s) => enable(s === "on")}
              />
            </div>
            <small>
              {enabled
                ? "到点后由独立接收器执行。未同步登录状态时，请在配对扩展同步。"
                : "暂停将移除此站登录态，共用该登录态的保种查询也会停止。搜索凭据、历史回执和防重锁保留。"}
            </small>
            <div>
              <Button loading={job.busy} disabled={!info.online}>
                {enabled ? "保存计划" : "暂停并移除登录状态"}
              </Button>
            </div>
          </form>
          <Message text={job.error} />
        </EditorDialog>
      )}
      {!editing && <Message text={job.error} />}
    </article>
  );
}
function Retention({
  policy,
  refresh,
}: {
  policy: Policy;
  refresh: () => void;
}) {
  const [preview, set] = useState<{ count: number; first: number } | null>(
      null,
    ),
    job = useJob();
  const [editing, edit] = useState(false);
  return (
    <>
      <Button variant="outline" onClick={() => edit(true)}>
        执行历史保留
      </Button>
      {editing && (
        <EditorDialog
          title="执行历史保留"
          close={() => {
            edit(false);
            set(null);
            job.setError("");
          }}
          busy={job.busy}
        >
          <form
            onChange={() => set(null)}
            onSubmit={(e) => {
              e.preventDefault();
              const v = fields(e.currentTarget);
              void job.run(async () => {
                const next = await api<{ count: number; first: number }>(
                  preview ? "/system/history" : "/system/history/preview",
                  preview ? "PATCH" : "POST",
                  { detail: Number(v.detail), daily: Number(v.daily) },
                  { "If-Match": String(policy.revision) },
                );
                if (preview) {
                  edit(false);
                  refresh();
                  set(null);
                } else set(next);
              });
            }}
          >
            <div className="line">
              {(["detail", "daily"] as const).map((k) => (
                <Field
                  key={k}
                  label={k === "detail" ? "执行明细（天）" : "日汇总（天）"}
                  defaultValue={policy[k]}
                  type="number"
                  name={k}
                  required
                  min={1}
                  max={365}
                />
              ))}
            </div>
            {preview && (
              <p>
                将清理 {preview.count} 条下载状态变化
                {preview.first ? "，最早 " + stamp(preview.first) : ""}
                。原业务记录、防重锁及未决证据保留。任务中心仅展示保留期内的历史。
              </p>
            )}
            <Message text={job.error} />
            <div>
              <Button variant="outline" loading={job.busy}>
                {preview ? "确认保存" : "预览影响"}
              </Button>
            </div>
          </form>
        </EditorDialog>
      )}
    </>
  );
}
function Overview({
  b,
  go,
  refresh,
}: {
  b: Board;
  go: Go;
  refresh: () => void;
}) {
  const c = b.attendanceToday || b.trend[6],
    all = b.trend[6],
    info = b.receiver;
  const plans = b.plans
    .filter((p) => p.due && (p.kind !== "attendance" || info?.online))
    .slice(0, 4);
  return (
    <>
      <div className="tc-bar">
        <h2>今天 · {b.today.slice(5)}</h2>
        <small>北京时间 · {stamp(b.asOf).slice(-5)} 更新</small>
      </div>
      {(all.total > 0 ||
        !info ||
        (info.linked && info.checked && (c.known || c.expected > 0))) && (
        <div className="tc-metrics">
          {[
            ["触发", all.total],
            ["成功", all.success],
            ["执行中", all.running],
            ["异常", all.issues],
            ["其他", all.other],
          ].map(([label, n]) => (
            <div key={label}>
              {label}
              <strong className={label === "异常" && n ? "tc-bad" : ""}>
                {n}
              </strong>
            </div>
          ))}
        </div>
      )}
      {info && (
        <section className="tc-sign">
          <div>
            <strong>自动签到</strong>
            {info.linked && !c.known && (
              <small>今日计划不完整，仅展示已有证据。</small>
            )}
            {info.linked && info.checked && (c.known || c.expected > 0) && (
              <span>
                {" "}
                · {c.done} / {c.expected} 站完成
              </span>
            )}
            {info.linked && info.checked && (c.known || c.expected > 0) && (
              <small>
                失败 {c.failed} · 待核对 {c.unknown} · 未到点 {c.pending} ·
                未见执行 {c.missed}
              </small>
            )}
          </div>
          <div className="line">
            <Button variant="ghost" onClick={() => go({ view: "plans" })}>
              站点计划
            </Button>
            <Button onClick={() => go({ view: "calendar", day: b.today })}>
              今日明细
            </Button>
          </div>
        </section>
      )}
      {b.shared && Object.keys(b.shared).length > 0 && (
        <div className="row">
          <strong>共享交付</strong>
          <span>
            已接收 {b.shared.accepted || 0} · 待核对 {b.shared.unknown || 0} ·
            排队 {b.shared.queued || 0}
          </span>
        </div>
      )}
      <div className="tc-bar">
        <h2>近七天</h2>
        <small>成功 / 已触发</small>
      </div>
      <div className="tc-grid tc-week">
        {b.trend.map((d) => (
          <Button
            key={d.day}
            variant="ghost"
            onClick={() => go({ view: "calendar", day: d.day })}
          >
            <small>{d.day.slice(5)}</small>
            <span className={d.issues || d.missed ? "tc-bad" : ""}>
              {!d.known ? "未知" : d.total ? d.success + "/" + d.total : "—"}
            </span>
          </Button>
        ))}
      </div>
      {b.issueCount > 0 && (
        <>
          <div className="tc-bar">
            <h2>待处理 · {b.issueCount}</h2>
            <Button variant="link" onClick={() => go({ view: "issues" })}>
              全部异常
            </Button>
          </div>
          <Runs rows={b.issues.slice(0, 3)} refresh={refresh} />
        </>
      )}
      <div className="tc-bar">
        <h2>即将执行</h2>
        <Button variant="link" onClick={() => go({ view: "plans" })}>
          定时任务
        </Button>
      </div>
      {plans.length ? (
        plans.map((p) => (
          <div className="row" key={p.kind + p.id}>
            <strong>
              {kinds[p.kind]} · {p.title}
            </strong>
            <span>{stamp(p.due)}</span>
          </div>
        ))
      ) : (
        <EmptyState compact>
          {info && !info.online ? "无法核实下次执行时间" : "暂无待执行计划"}
        </EmptyState>
      )}
      <div className="tc-bar">
        <h2>最近执行</h2>
        <Button variant="link" onClick={() => go({ view: "history" })}>
          全部记录
        </Button>
      </div>
      <Runs rows={b.recent} refresh={refresh} />
    </>
  );
}
function Calendar({
  b,
  r,
  go,
  refresh,
}: {
  b: Board;
  r: Route;
  go: Go;
  refresh: () => void;
}) {
  const index = b.calendar.findIndex((c) => c.day === b.day),
    start = Math.floor(index / 7) * 7;
  const cells = r.week ? b.calendar.slice(start, start + 7) : b.calendar;
  const report = b.report;
  function move(delta: number) {
    const d = new Date(b.day + "T00:00Z");
    if (r.week) d.setUTCDate(d.getUTCDate() + 7 * delta);
    else {
      d.setUTCDate(1);
      d.setUTCMonth(d.getUTCMonth() + delta);
    }
    go({ day: d.toISOString().slice(0, 10) });
  }
  return (
    <>
      <div className="tc-bar">
        <div className="line">
          <Button
            aria-label="上一周期"
            variant="outline"
            size="icon"
            onClick={() => move(-1)}
          >
            <ChevronLeft />
          </Button>
          <strong>{b.day.slice(0, 7).replace("-", " 年 ")} 月</strong>
          <Button
            aria-label="下一周期"
            size="icon"
            variant="outline"
            onClick={() => move(1)}
          >
            <ChevronRight />
          </Button>
        </div>
        <div className="line">
          <Button variant="outline" onClick={() => go({ day: b.today })}>
            今天
          </Button>
          <Button
            aria-pressed={!r.week}
            variant={r.week ? "ghost" : "secondary"}
            onClick={() => go({ week: false })}
          >
            月
          </Button>
          <Button
            aria-pressed={r.week}
            variant={r.week ? "secondary" : "ghost"}
            onClick={() => go({ week: true })}
          >
            周
          </Button>
        </div>
      </div>
      {report && (
        <p className="tc-report">
          {!report.through
            ? "本月暂无已结束日期"
            : !report.complete
              ? "历史计划不完整，无法计算整月完成率"
              : report.rate == null
                ? "本月无计划"
                : "截至 " +
                  report.through.slice(5) +
                  " · " +
                  report.done +
                  "/" +
                  report.expected +
                  " 站次 · " +
                  report.rate.toFixed(1) +
                  "% · 全勤 " +
                  report.full +
                  " 天 · 连续 " +
                  report.streak +
                  " 天" +
                  (report.boundary ? "（更早记录不完整）" : "")}
        </p>
      )}
      <div
        className="tc-grid tc-month"
        aria-label="执行日历"
        onKeyDown={(e) => {
          const offset: Record<string, number> = {
            ArrowLeft: -1,
            ArrowRight: 1,
            ArrowDown: 7,
            ArrowUp: -7,
          };
          const buttons = Array.from(
            e.currentTarget.querySelectorAll("button"),
          );
          const pos = buttons.indexOf(e.target as HTMLButtonElement);
          if (offset[e.key] && pos >= 0) {
            e.preventDefault();
            buttons[pos + offset[e.key]]?.focus();
          }
        }}
      >
        {Array.from("一二三四五六日").map((w) => (
          <small key={w}>{w}</small>
        ))}
        {cells.map((c) => {
          const bad = c.issues + c.missed;
          const text =
            !c.known && !c.expected
              ? "未知"
              : c.forecast
                ? "预 " + c.expected
                : c.expected
                  ? b.receiver
                    ? c.done + "/" + c.expected
                    : c.expected + " 项"
                  : "—";
          return (
            <Button
              key={c.day}
              aria-label={c.day + " " + text + (bad ? " 异常 " + bad : "")}
              aria-pressed={c.day === b.day}
              variant={c.day === b.day ? "secondary" : "ghost"}
              className={
                c.day === b.today
                  ? "tc-today"
                  : !r.week && c.day.slice(0, 7) !== b.day.slice(0, 7)
                    ? "tc-out"
                    : ""
              }
              onClick={() => go({ day: c.day })}
            >
              <span>{Number(c.day.slice(-2))}</span>
              <small className={bad ? "tc-bad" : ""}>
                {bad ? "! " : ""}
                {text}
              </small>
            </Button>
          );
        })}
      </div>
      <small>
        {b.receiver ? "完成 / 应签" : "当日记录数"} · ! 有异常 · 预为预计计划 ·
        北京时间
      </small>
      <h2>{b.day} · 当日明细</h2>
      {!b.calendar[index]?.known && (
        <p className="tc-empty">计划或历史证据不完整</p>
      )}
      {b.day < b.detailFrom && (
        <small>明细已超出保留期，仅保留待处理证据。</small>
      )}
      <Runs rows={b.details} refresh={refresh} empty="暂无匹配记录" />
    </>
  );
}

function Filters({
  loading,
  info,
  r: applied,
  go,
  sites,
}: {
  loading: boolean;
  info?: Pick<Receiver, "labels"> | null;
  r: Route;
  go: Go;
  sites: string[];
}) {
  const calendar = applied.view === "calendar";
  const [draft, setDraft] = useState<Partial<Route>>({});
  const r = { ...applied, ...draft };
  const change: Go = calendar
    ? go
    : (patch) => setDraft((d) => ({ ...d, ...patch }));
  const reset = (
    <Button
      type="button"
      variant="ghost"
      onClick={() => {
        setDraft({});
        go({ ...initial, view: r.view, week: r.week });
      }}
    >
      重置
    </Button>
  );
  return (
    <div className={calendar ? "tc-filters tc-cal-filters" : "tc-filters"}>
      {info ? (
        <>
          <Picker
            label="任务类型"
            items={{
              all: "全部类型",
              rss: "共享 RSS",
              attendance: "自动签到",
              reclaim: "共享资源回收",
              refill: "自动补种",
              seed_sync: "站方保种同步",
              scrape: "媒体刮削",
              pipeline: "自动入库",
              system_notify: "系统通知",
            }}
            value={r.kind || "all"}
            onChange={(v) => change({ kind: v === "all" ? "" : v, site: "" })}
          />
          <Picker
            label={sites.some((s) => !info.labels[s]) ? "系统站点" : "签到站点"}
            items={{
              all: "全部站点",
              ...Object.fromEntries(sites.map((s) => [s, s])),
              ...info.labels,
            }}
            value={r.site || "all"}
            onChange={(v) => change({ site: v === "all" ? "" : v })}
          />
        </>
      ) : (
        <Picker
          label="任务类型"
          items={{
            all: "全部类型",
            watch: "资源监听",
            cleanup: "文件清理",
            metadata: "影视资料",
            subtitle: "字幕管理",
            notify: "消息通知",
            follow: "追更检查",
            delivery: "下载交付",
          }}
          value={r.kind || "all"}
          onChange={(v) => change({ kind: v === "all" ? "" : v })}
        />
      )}
      {!info && sites.length > 0 && (
        <Picker
          label="任务站点"
          value={r.site || "all"}
          items={{
            all: "全部站点",
            ...Object.fromEntries(sites.map((s) => [s, s])),
          }}
          onChange={(s) => change({ site: s === "all" ? "" : s })}
        />
      )}
      <Picker
        label="执行状态"
        items={{ all: "全部状态", ...states }}
        value={r.status || "all"}
        onChange={(v) => change({ status: v === "all" ? "" : v })}
      />
      {!calendar && (
        <Picker
          label="触发方式"
          items={{ all: "全部触发方式", ...triggers }}
          value={r.trigger || "all"}
          onChange={(v) => change({ trigger: v === "all" ? "" : v })}
        />
      )}
      <Field
        label={calendar ? "选择日期" : "执行日期"}
        type="date"
        value={calendar || r.onlyDay ? r.day : ""}
        onChange={(e) =>
          change({ day: e.target.value, onlyDay: !!e.target.value })
        }
      />
      {calendar ? (
        <div className="line filter-actions">{reset}</div>
      ) : (
        <form
          className="tc-search"
          onSubmit={(e) => {
            e.preventDefault();
            go({ ...draft, q: r.q.trim() });
            setDraft({});
          }}
        >
          <Field
            name="q"
            value={r.q}
            onChange={(e) => change({ q: e.target.value })}
            maxLength={80}
            label="关键词"
          />
          <div className="line filter-actions">
            <Button loading={loading}>搜索</Button>
            {reset}
          </div>
        </form>
      )}
    </div>
  );
}
function Scope({ system }: { system: boolean }) {
  const query = new URLSearchParams(location.search);
  const [r, set] = useState({
    ...initial,
    kind: query.get("kind") || "",
    view: Object.hasOwn(tabs, query.get("view") || "")
      ? query.get("view")!
      : "overview",
  });
  const go: Go = (patch) => set((prev) => ({ ...prev, page: 1, ...patch }));
  useEffect(() => {
    const address = new URL(location.href);
    address.searchParams.set("view", r.view);
    if (r.kind) address.searchParams.set("kind", r.kind);
    else address.searchParams.delete("kind");
    history.replaceState(null, "", address);
  }, [r.view, r.kind]);
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(r))
    if (v && k !== "week") params.set(k, String(v));
  const {
    data: b,
    loading,
    poll,
    error,
    refresh,
  } = useRead<Board>((system ? "/system" : "/me") + "/tasks?" + params);
  const info = b?.receiver,
    job = useJob();
  useEffect(() => {
    const timer = setInterval(() => {
      if (!document.hidden) poll();
    }, 30000);
    return () => clearInterval(timer);
  }, []);
  const filter = ["history", "issues", "calendar"].includes(r.view);
  const waiting = loading && !b;
  const content = (
    <>
      <Message text={error || job.error} />
      {info && (
        <div className="tc-connection">
          <div>
            {info.online ? (
              <strong>签到接收器已连接</strong>
            ) : (
              <strong className="tc-bad">
                {info.configured ? "接收器暂不可达" : "未接入签到接收器"}
              </strong>
            )}
            {info.checked && <span> 最近核对 {stamp(info.checked)}</span>}
            {!info.configured ? (
              <small>
                请先连接独立接收器，在配对扩展中保存站点计划并同步登录状态。
              </small>
            ) : !info.online ? (
              <small>
                {info.checked
                  ? "仅显示上次可核实的数据。"
                  : "没有可核实的回执。"}
                恢复连接后请核对回执。
              </small>
            ) : !info.linked ? (
              <small>请在配对扩展中保存初始计划。</small>
            ) : null}
          </div>
          {info.configured && (
            <Button
              variant="outline"
              loading={job.busy}
              onClick={() =>
                void job.run(async () => {
                  try {
                    await api("/system/attendance/sync", "POST");
                  } finally {
                    refresh();
                  }
                })
              }
            >
              刷新回执
            </Button>
          )}
        </div>
      )}
      {filter && (
        <Filters
          key={r.view}
          r={{ ...r, day: r.day || b?.day || "" }}
          info={system ? info || { labels: {} } : null}
          sites={b?.sites || []}
          loading={loading}
          go={(patch) => {
            go(patch);
            refresh();
          }}
        />
      )}
      {waiting && <Loading>正在核对任务…</Loading>}
      {b &&
        !waiting &&
        (r.view === "overview" ? (
          <Overview b={b} go={go} refresh={refresh} />
        ) : r.view === "calendar" ? (
          <Calendar b={b} r={r} go={go} refresh={refresh} />
        ) : r.view === "plans" ? (
          <>
            <div className="tc-bar">
              <h2>{info ? "系统计划 · 北京时间" : "个人计划"}</h2>
              <div className="line">
                {(info
                  ? [
                      "seed_sync",
                      "refill",
                      "reclaim",
                      "scrape",
                      "pipeline",
                      "system_notify",
                    ]
                  : ["watch", "cleanup", "metadata", "subtitle", "notify"]
                ).map((k) => (
                  <Button key={k} asChild variant="outline">
                    <a href={manage[k]}>{kinds[k]}</a>
                  </Button>
                ))}
                {info && (
                  <Retention
                    key={b.retention.revision}
                    policy={b.retention}
                    refresh={refresh}
                  />
                )}
              </div>
            </div>
            {info && info.changes.length > 0 && (
              <details className="tc-policy">
                <summary>最近计划变更</summary>
                <Paged>
                  {info.changes.map((c) => (
                    <div key={c.revision} className="row">
                      <div>
                        版本 {c.revision} · {stamp(c.at)}
                        <small>
                          {Object.entries(c.plan)
                            .map(
                              ([id, p]) =>
                                info.labels[id] +
                                " " +
                                (p.enabled ? p.time : "暂停"),
                            )
                            .join(" · ") || "未配置"}
                        </small>
                      </div>
                    </div>
                  ))}
                </Paged>
              </details>
            )}
            <Paged>
              {b.plans.map((p) => (
                <PlanRow
                  key={p.kind + p.id + ":" + (info?.revision || p.revision)}
                  p={p}
                  info={b.receiver}
                  refresh={refresh}
                />
              ))}
            </Paged>
            {!b.plans.length && (
              <EmptyState compact>
                {info ? "暂无可核实的站点计划" : "暂无个人计划"}
              </EmptyState>
            )}
          </>
        ) : (
          <>
            <h2>
              {r.view === "issues" ? "待处理问题" : "执行记录"} · {b.total}
            </h2>
            <Runs
              rows={b.items}
              refresh={refresh}
              empty={r.view === "issues" ? "暂无匹配异常" : "暂无匹配记录"}
            />
            <Pager
              number={r.page}
              total={b.total}
              next={b.nextPage}
              go={(page) => go({ page })}
            />
          </>
        ))}
    </>
  );
  return (
    <TaskQuery.Provider
      value={(system ? "/system" : "/me") + "/tasks/detail?" + params}
    >
      <Tabs
        value={r.view}
        className="tc-tabs"
        onValueChange={(v) => go({ ...initial, view: String(v) })}
        items={Object.entries(tabs).map(([id, name]) => ({
          id,
          name,
          content,
        }))}
      />
    </TaskQuery.Provider>
  );
}
export function Tasks({ admin }: { admin: boolean }) {
  const [system, set] = useState(location.pathname === "/tasks/system");
  function switchTo(v: boolean) {
    history.replaceState(null, "", v ? "/tasks/system" : "/tasks/me");
    set(v);
  }
  if (system && !admin) return <Message text="需要管理员权限" />;
  return (
    <section className="tc">
      <div className="heading">
        <h1>任务中心</h1>
        {admin && (
          <div className="line">
            <Button
              variant={!system ? "secondary" : "ghost"}
              aria-pressed={!system}
              onClick={() => switchTo(false)}
            >
              我的任务
            </Button>
            <Button
              variant={system ? "secondary" : "ghost"}
              aria-pressed={system}
              onClick={() => switchTo(true)}
            >
              系统任务
            </Button>
          </div>
        )}
      </div>
      <Scope key={String(system)} system={system} />
    </section>
  );
}
