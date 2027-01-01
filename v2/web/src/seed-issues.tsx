import { Paged, EditorDialog } from "./overlays";
import { useState } from "react";
import Button from "./sera/button";
import Badge from "./sera/badge";
import { date, useRead } from "./client";
import { Loading, EmptyState, Picker, Message, Remote } from "./ui";
import "./seed-issues.css";

const actions = {
  blocked: "禁止清理",
  verify: "待核实",
  review: "仅复核移除任务",
};
const files: Record<string, string> = {
  inactive_seed: "做种已中断",
  incomplete: "下载未完成",
  matched: "大小相符",
  renamed: "疑似改名",
  unverified: "未核实",
  size_mismatch: "大小不符",
  files_missing: "文件缺失",
};
const rules: Record<string, string> = {
  partial: "部分下载",
  unknown: "要求未知",
  disabled: "全站 H&R 未开启",
  remaining: "站方记录",
  minimum: "条件时长",
};
type Issue = {
  id: string;
  account: null | {
    site: string;
    release: number;
    reference: number | null;
    seconds: number | null;
    seeding?: boolean | null;
    under_hour: boolean;
    observed: number;
    match: string;
    rule: string;
    minimum: number | null;
    hr: boolean | null;
  };
  qb: number;
  files: string;
  selected: number;
  missing: number | null;
  alternate: number | null;
  tracker: string;
  problem: boolean;
  remaining: number | null;
  stale: boolean;
  action: keyof typeof actions;
  reason: string;
};
function hours(s: number | null) {
  if (s === null) return "未知";
  return [
    Math.floor(s / 3600) + " 小时",
    Math.floor((s % 3600) / 60) ? Math.floor((s % 3600) / 60) + " 分" : "",
    s % 60 ? Math.floor(s % 60) + " 秒" : "",
  ]
    .filter(Boolean)
    .join(" ");
}
function Row({ item: i }: { item: Issue }) {
  const a = i.account;
  return (
    <article className="seed-row">
      <div>
        <strong>
          {a ? (
            <>
              {a.reference && "#" + a.reference + " · "}
              {a.site} {a.release}
            </>
          ) : (
            i.id
          )}
        </strong>
        <small>
          {a
            ? date(a.observed) +
              " · " +
              (a.match === "hash"
                ? "哈希绑定"
                : a.match === "manual"
                  ? "人工匹配"
                  : "未匹配")
            : "无站方记录"}
        </small>
        {i.stale && <small>证据超过 24 小时</small>}
      </div>
      <div>
        <span>原路径</span>
        <Badge
          variant={
            i.missing === null
              ? "warning"
              : i.missing
                ? "destructive"
                : "success"
          }
        >
          {i.missing === null
            ? "未核实"
            : "缺 " + i.missing + " / " + i.selected}
        </Badge>
        <small>
          {i.alternate ? "改名候选 " + i.alternate + " 个" : files[i.files]}
        </small>
      </div>
      <div>
        <span>站方做种时长</span>
        {a && (
          <small>
            <Badge
              variant={
                !i.stale &&
                a.match === "hash" &&
                a.rule !== "partial" &&
                a.seeding === true
                  ? "success"
                  : "warning"
              }
            >
              {i.stale
                ? "回执已过期"
                : a.match !== "hash"
                  ? "站方身份待核实"
                  : a.rule === "partial"
                    ? "部分下载，未计整种"
                    : a.seeding === true
                      ? "站方已认可做种"
                      : "当前做种待核实"}
            </Badge>
          </small>
        )}
        {a?.under_hour ? "不足 1 小时" : hours(a?.seconds ?? null)}
        <small>qB {hours(i.qb)}</small>
      </div>
      <div>
        <span>剩余保种</span>
        {i.remaining === null ? (
          <Badge variant="warning">待核实</Badge>
        ) : (
          hours(i.remaining)
        )}
        <small>
          {a
            ? rules[a.rule] +
              (a.minimum ? " " + hours(a.minimum) : "") +
              (a.hr === null ? "" : a.hr ? " · 有 H&R" : " · 无 H&R 标记")
            : "缺少依据"}
        </small>
      </div>
      <div>
        <span>Tracker</span>
        {i.problem ? (
          <Badge variant="destructive">{i.tracker}</Badge>
        ) : (
          i.tracker
        )}
      </div>
      <div>
        <Badge
          variant={
            i.action === "blocked"
              ? "destructive"
              : i.action === "review"
                ? "info"
                : "warning"
          }
        >
          {actions[i.action]}
        </Badge>
        <small>{i.reason}</small>
      </div>
    </article>
  );
}
export default function SeedIssues() {
  const { data, error, refresh, loading } = useRead<{
    observed: number | null;
    items: (Pick<
      Issue,
      "id" | "action" | "missing" | "problem" | "remaining" | "reason"
    > & { title: string })[];
    sync?: { summary: string; due: number | null };
  }>("/admin/seed-issues");
  const [open, show] = useState("");
  const [filter, choose] = useState("all");
  const all = data?.items ?? [];
  const rows = all.filter(
    (i) =>
      filter === "all" ||
      filter === i.action ||
      (filter === "tracker" && i.problem) ||
      (filter === "missing" && !!i.missing),
  );
  return (
    <section className="seed-audit">
      <div className="heading">
        <h1>异常做种</h1>
        <div className="line">
          {data?.sync && (
            <Button variant="ghost" asChild>
              <a href="/tasks/system?kind=seed_sync&view=history">同步记录</a>
            </Button>
          )}
          <Button variant="outline" loading={loading} onClick={refresh}>
            重读快照
          </Button>
        </div>
      </div>
      <Message text={error} />
      {!data && !error && <Loading>正在读取做种快照…</Loading>}
      {data?.sync && (
        <p role="status">
          {data.sync.summary || "等待首次同步"}
          {data.sync.due ? " · 下次 " + date(data.sync.due) : ""}
        </p>
      )}
      {data && !data.sync && !data.observed && (
        <EmptyState loading={loading}>
          <strong>还没有做种快照，暂时无法判断异常</strong>
          <p>请在部署配置中指定快照文件，或检查站方同步计划。</p>
          <Button variant="outline" asChild>
            <a href="/tasks/system?kind=seed_sync&view=plans">查看同步计划</a>
          </Button>
          <details>
            <summary>部署配置</summary>
            <code>COLA2_SEED_AUDIT_FILE</code>
          </details>
        </EmptyState>
      )}
      {!!data?.observed && (
        <>
          <div className="line list-filter">
            <div className="filter-picker">
              <Picker
                label="异常类型"
                value={filter}
                items={{
                  all: "全部异常 (" + all.length + ")",
                  missing: "文件缺失",
                  tracker: "Tracker 异常或未知",
                  ...actions,
                }}
                onChange={choose}
              />
            </div>
            <p>
              下载器快照 {date(data.observed)} · 只读，所有项目均禁止删除文件
            </p>
            <div className="line filter-actions">
              <Button
                variant="ghost"
                onClick={() => {
                  choose("all");
                }}
              >
                重置
              </Button>
            </div>
          </div>
          {!rows.length ? (
            <EmptyState
              loading={loading}
              kind={all.length ? "filtered" : "empty"}
            >
              {all.length ? "没有符合条件的任务" : "此快照未发现异常做种"}
            </EmptyState>
          ) : (
            <>
              <div className="seed-line seed-head">
                <span>发布</span>
                <span>剩余保种</span>
                <span>清理状态</span>
                <span>操作</span>
              </div>
              <Paged key={filter}>
                {rows.map((i) => (
                  <article key={i.id} className="seed-line">
                    <strong>{i.title}</strong>
                    <span>剩余 {hours(i.remaining)}</span>
                    <div>
                      <Badge
                        variant={
                          i.action === "blocked" ? "destructive" : "warning"
                        }
                      >
                        {actions[i.action]}
                      </Badge>
                      <small>{i.reason}</small>
                    </div>
                    <Button variant="link" onClick={() => show(i.id)}>
                      详情
                    </Button>
                    {open === i.id && (
                      <EditorDialog title="异常做种详情" close={() => show("")}>
                        <Remote<Issue> path={"/admin/seed-issues/" + i.id}>
                          {(row) => <Row item={row} />}
                        </Remote>
                      </EditorDialog>
                    )}
                  </article>
                ))}
              </Paged>
            </>
          )}
        </>
      )}
    </section>
  );
}
