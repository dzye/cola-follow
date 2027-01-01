import { Connections } from "./connections";
import { EditorDialog, Paged } from "./overlays";
import { useState } from "react";
import { date, api, useJob, useRead } from "./client";
import Button from "./sera/button";
import MultiSelect from "./sera/multiselector";
import Badge from "./sera/badge";
import {
  Loading,
  EmptyState,
  Field,
  Message,
  Picker,
  fields,
  Remote,
} from "./ui";

export type Site = {
  id: string;
  label: string;
  adapter: string;
  domain: string;
  priority: number;
  minutes: number;
  seeding: string;
  extra_categories: string;
  category: number;
  enabled: boolean;
  members: boolean;
  follow: boolean;
  packs: string;
  handoff: boolean;
  ready: boolean;
  session?: { state: string; seed: boolean } | null;
  delivery: boolean;
  sample: boolean;
  kind: string;
  availableKinds?: string[];
  supportedKinds?: string[];
  followKinds?: string[];
  rssOnly?: boolean;
  revision: number;
};
type Definitions = { templates: Site[] };
export const kinds: Record<string, string> = {
  tv: "剧集",
  anime: "动画",
  movie: "电影",
  music: "音乐",
  private: "私有站",
};
const protocols = {
  nexusphp: "NexusPHP",
  torznab: "Torznab",
  unit3d: "UNIT3D",
  digitalcore: "DigitalCore",
};
const toggle = { on: "允许", off: "禁止" };
const flag = (v: boolean) => (v ? "on" : "off");

function Edit({
  site,
  data,
  back,
  refresh,
}: {
  site?: Site;
  data: Definitions;
  back: () => void;
  refresh: () => void;
}) {
  const [template, setTemplate] = useState("custom"),
    [kind, setKind] = useState("tv"),
    [protocol, setProtocol] = useState("nexusphp");
  const current =
    site || data.templates.find((t) => t.id + "-" + t.kind === template);
  const [searchTypes, setSearchTypes] = useState<string[]>();
  const [extra, setExtra] = useState(site?.extra_categories ?? "");
  const primary = current?.kind ?? kind;
  const choices =
    extra.trim() && current?.adapter === "nexusphp"
      ? [primary]
      : (current?.availableKinds ?? [primary]);
  const effective = (searchTypes ?? current?.supportedKinds ?? choices).filter(
    (k) => choices.includes(k),
  );
  const [enabled, enable] = useState(flag(!!site?.enabled)),
    [members, allow] = useState(flag(!!site?.members)),
    [follow, auto] = useState(flag(!!site?.follow));
  const job = useJob();
  const [handoff, permitSwitch] = useState(flag(!!site?.handoff));
  const [packs, changePacks] = useState(site?.packs ?? "off");
  const special = ["music", "private"].includes(current?.kind ?? kind);
  const animationFeed =
    !!current?.rssOnly ||
    (current?.id === "retro" && current?.adapter === "torznab");
  const canFollow =
    animationFeed ||
    (!special &&
      (current?.kind ?? kind) !== "movie" &&
      ["nexusphp", "colapt", "sample"].includes(current?.adapter ?? protocol));
  const eligible =
    !current?.rssOnly &&
    !special &&
    (current?.adapter ?? protocol) === "nexusphp" &&
    (current?.kind ?? kind) !== "movie";
  return (
    <EditorDialog
      title={site ? "编辑站点" : "新增站点"}
      close={back}
      busy={job.busy}
      wide
    >
      <form
        className="site-editor"
        onSubmit={(e) => {
          e.preventDefault();
          const v = fields(e.currentTarget);
          void job.run(async () => {
            const policy = {
              label: v.label.trim(),
              ...(searchTypes !== undefined ? { searchKinds: effective } : {}),
              priority: Number(v.priority),
              ...(!site?.sample
                ? {
                    minutes: Number(v.minutes),
                    seeding: v.seeding || "",
                    extra_categories: v.extra_categories || "",
                  }
                : {}),
              members: members === "on",
              enabled: enabled === "on",
              follow: canFollow && follow === "on",
              handoff: eligible && follow === "on" && handoff === "on",
              packs:
                eligible ||
                (canFollow && (current?.adapter ?? protocol) === "colapt")
                  ? packs
                  : "off",
            };
            if (site)
              await api("/admin/sites/" + site.id, "PATCH", policy, {
                "If-Match": String(site.revision),
              });
            else
              await api("/admin/sites", "POST", {
                ...policy,
                id: current?.id ?? v.id,
                adapter: current?.adapter ?? protocol,
                domain: current?.domain ?? v.domain,
                kind: current?.kind ?? kind,
                category: Number(current?.category || v.category || 0),
              });
            back();
            refresh();
          });
        }}
      >
        {site ? (
          <small>
            {site.id} · {site.sample ? "本地样本" : site.domain} · 主分类{" "}
            {kinds[site.kind]}
          </small>
        ) : (
          <>
            <div className="field">
              站点模板
              <Picker
                label="站点模板"
                value={template}
                onChange={(v) => {
                  setTemplate(v);
                  setSearchTypes(undefined);
                  setExtra("");
                }}
                items={{
                  custom: "自定义站点",
                  ...Object.fromEntries(
                    data.templates.map((t) => [
                      t.id + "-" + t.kind,
                      t.label + " · " + (t.rssOnly ? "RSS" : kinds[t.kind]),
                    ]),
                  ),
                }}
              />
            </div>
            {current ? (
              <small>
                {current.domain} · {current.adapter}
              </small>
            ) : (
              <>
                <Field
                  name="id"
                  label="站点 ID"
                  required
                  minLength={2}
                  maxLength={31}
                  hint="小写字母开头，可用数字和下划线。保存后不能更改。"
                />
                <Field
                  name="domain"
                  label="公网域名"
                  required
                  placeholder="tracker.example.org"
                  hint="只填域名。域名、协议和主分类保存后不能更改。"
                />
                <div className="field">
                  协议
                  <Picker
                    label="站点协议"
                    items={protocols}
                    value={protocol}
                    onChange={setProtocol}
                  />
                </div>
                <div className="field">
                  资源类型
                  <Picker
                    label="资源类型"
                    items={kinds}
                    value={kind}
                    onChange={(value) => {
                      setKind(value);
                      setSearchTypes(undefined);
                    }}
                  />
                </div>
                {protocol === "nexusphp" && (
                  <Field
                    label="站内分类编号"
                    type="number"
                    name="category"
                    required
                    min={1}
                    max={999999}
                  />
                )}
              </>
            )}
            <small>保存后可在「凭据与验证」绑定站点令牌。</small>
          </>
        )}
        <Field
          label="站点名称"
          key={template}
          name="label"
          required
          maxLength={32}
          defaultValue={current?.label}
        />
        <Field
          label="优先级"
          name="priority"
          type="number"
          min={1}
          max={9999}
          required
          defaultValue={site?.priority ?? 30}
          hint="数字越小越优先，同值按站点 ID 排序。"
        />
        {!site?.sample && (
          <>
            {!current?.rssOnly &&
              (current?.adapter ?? protocol) === "nexusphp" && (
                <Field
                  label="附加分类编号"
                  name="extra_categories"
                  value={extra}
                  onChange={(e) => setExtra(e.target.value)}
                  hint={
                    (site?.category ? "主分类 " + site.category + "。" : "") +
                    "同类型的多个编号用英文逗号分隔。"
                  }
                />
              )}
            <Field
              label="保种要求"
              name="seeding"
              defaultValue={site?.seeding}
              maxLength={300}
              hint="仅作记录，不会自动解除保种保护。"
            />
            <Field
              label="RSS 最短间隔（分钟）"
              type="number"
              min={15}
              max={1440}
              required
              name="minutes"
              defaultValue={site?.minutes ?? (current?.rssOnly ? 60 : 15)}
            />
          </>
        )}
        <div className="field site-search-types">
          找资源 · 搜索类型
          <MultiSelect
            aria-label="搜索类型"
            options={choices.map((k) => ({ value: k, label: kinds[k] }))}
            value={effective}
            onValueChange={setSearchTypes}
            placeholder="不在找资源中显示"
            searchPlaceholder="选择类型"
            emptyText="没有匹配的类型"
          />
          {!effective.length && <small>此站将从找资源中隐藏。</small>}
        </div>
        <div className="field">
          状态
          <Picker
            label="站点状态"
            items={{ on: "启用", off: "停用" }}
            value={enabled}
            onChange={enable}
          />
        </div>
        <div className="field">
          普通成员使用
          <Picker
            label="成员授权"
            value={members}
            onChange={allow}
            items={toggle}
          />
        </div>
        {!canFollow ? (
          <small>该类型或协议不支持自动追更。</small>
        ) : (
          <div className="field">
            允许追更
            <Picker
              label="追更授权"
              value={follow}
              onChange={auto}
              items={toggle}
            />
            <small>
              {animationFeed
                ? "仅追更动画单集。费用或 H&R 状态未确认时跳过。"
                : "开启后，匹配类型的全局订阅会向此站发送搜索词。优先级数字越小越优先。"}
            </small>
          </div>
        )}
        {(eligible ||
          (canFollow && (current?.adapter ?? protocol) === "colapt")) && (
          <div className="field">
            整季合集
            <Picker
              label="整季合集"
              items={packModes}
              value={packs}
              onChange={changePacks}
            />
            <small>
              仅在站点允许部分下载时开启选集。有 H&R 或规则不明时只允许整包。
            </small>
          </div>
        )}
        {eligible && follow === "on" && (
          <div className="field">
            参与跨站换源
            <Picker
              label="参与跨站换源"
              value={handoff}
              onChange={permitSwitch}
              items={toggle}
            />
            <small>确认站规允许暂停无 H&R 且从未传输的任务后再开启。</small>
          </div>
        )}
        {site && (
          <small>
            保存将使旧核验失效。已有订阅需重新确认来源，共享下载不停止。
          </small>
        )}
        <Message text={job.error} />
        <div className="line">
          <Button disabled={job.busy}>保存站点</Button>
          <Button variant="ghost" type="button" onClick={back}>
            取消
          </Button>
        </div>
      </form>
    </EditorDialog>
  );
}

export function Sites() {
  const { data, error, refresh, loading } = useRead<{ items: Site[] }>(
    "/admin/sites",
  );
  const [credentials, choose] = useState<Site>();
  const [editing, set] = useState<Site | null>();
  const back = () => {
    set(undefined);
  };

  return (
    <>
      <div className="heading">
        <h1>站点管理</h1>
        {credentials && (
          <EditorDialog
            title={credentials.label + " · 凭据与验证"}
            wide
            close={() => {
              choose(undefined);
              refresh();
            }}
          >
            <Connections embedded={credentials.id} />
          </EditorDialog>
        )}
        {editing === null && (
          <Remote<Site[]> path="/admin/site-templates">
            {(templates) => (
              <Edit data={{ templates }} back={back} refresh={refresh} />
            )}
          </Remote>
        )}
        {editing && (
          <Remote<Site> path={"/admin/sites/" + encodeURIComponent(editing.id)}>
            {(site) => (
              <Edit
                site={site}
                data={{ templates: [] }}
                back={back}
                refresh={refresh}
              />
            )}
          </Remote>
        )}
        <div className="line">
          <Protection />
          <Button disabled={!data} onClick={() => set(null)}>
            新增站点
          </Button>
        </div>
      </div>
      <Message text={error} />
      {!data && !error && <Loading>正在加载…</Loading>}
      {data && !data.items.length && (
        <EmptyState loading={loading}>暂无站点</EmptyState>
      )}
      <Paged>
        {data?.items.map((s) => (
          <article className="row" key={s.id}>
            <div>
              <div className="line">
                <strong>{s.label}</strong>
                <Badge variant={s.enabled && s.ready ? "success" : "secondary"}>
                  {!s.enabled
                    ? "停用"
                    : s.sample
                      ? "本地样本"
                      : !s.ready
                        ? "未配置凭据"
                        : s.delivery || s.follow
                          ? "已配置"
                          : "仅搜索"}
                </Badge>
              </div>
              <small>
                {(s.supportedKinds ?? [s.kind])
                  .map((k) => kinds[k])
                  .join(" / ") || "不参与搜索"}{" "}
                · 优先级 {s.priority} · {s.members ? "全体成员" : "仅管理员"} ·{" "}
                {s.follow
                  ? s.followKinds?.length === 1 && s.followKinds[0] === "anime"
                    ? "动画可追更"
                    : "可追更"
                  : "禁用追更"}
              </small>
              {!s.sample && (
                <small>
                  {s.adapter} · {s.domain} · {packModes[s.packs]}
                  {s.handoff ? " · 可换源" : ""}
                </small>
              )}
              {s.session && (
                <small>
                  搜索凭据{" "}
                  <Badge variant={s.ready ? "success" : "warning"}>
                    {s.ready ? "已配置" : "未配置"}
                  </Badge>{" "}
                  · {s.session.seed ? "签到与保种" : "签到"}登录态{" "}
                  <Badge variant="secondary">{s.session.state}</Badge>
                </small>
              )}
            </div>
            <div className="line">
              {!s.sample && (
                <Button variant="ghost" onClick={() => choose(s)}>
                  凭据与验证
                </Button>
              )}
              <Button variant="outline" onClick={() => set(s)}>
                编辑
              </Button>
            </div>
          </article>
        ))}
      </Paged>
    </>
  );
}

const packModes: Record<string, string> = {
  off: "禁用合集",
  full: "仅完整下载",
  partial: "允许选集",
};
const limits = [
  ["minimum", "每站最低健康做种数", 0, 9999],
  ["minutes", "停滞分钟数（0 关闭换源）", 0, 1440],
  ["observations", "连续停滞次数", 2, 100],
  ["limit_count", "每个任务最多换源次数", 1, 63],
  ["cooldown", "换源冷却时间（小时）", 0, 720],
] as const;
type Policy = { revision: number; ready: boolean } & Record<
  (typeof limits)[number][0],
  number
>;
type Inventory = {
  checked: number;
  unknown: number;
  items: {
    id: string;
    label: string;
    healthy: number;
    gap: number;
    total: number;
    seeding: number;
  }[];
};
function Protection() {
  const path = "/admin/protection";
  const { data, error, refresh } = useRead<Policy>(path);
  const [visible, setVisible] = useState(false);
  const [stats, show] = useState<Inventory>();
  const [saved, done] = useState(false);
  const job = useJob();
  return (
    <>
      <Button variant="outline" onClick={() => setVisible(true)}>
        保种保护与换源
      </Button>
      {visible && (
        <EditorDialog
          title="保种保护与换源"
          close={() => setVisible(false)}
          busy={job.busy}
        >
          {!data && !error && <Loading />}
          {data && (
            <>
              <form
                key={data.revision}
                onChange={() => done(false)}
                onSubmit={(e) => {
                  e.preventDefault();
                  const fieldsByName = fields(e.currentTarget);
                  void job.run(async () => {
                    await api(
                      path,
                      "PATCH",
                      Object.fromEntries(
                        limits.map(([key]) => [key, Number(fieldsByName[key])]),
                      ),
                      { "If-Match": String(data.revision) },
                    );
                    show(undefined);
                    done(true);
                    refresh();
                  });
                }}
              >
                <div className="protection-fields">
                  {limits.map(([key, label, min, max]) => (
                    <Field
                      key={key}
                      label={label}
                      name={key}
                      required
                      type="number"
                      min={min}
                      max={max}
                      defaultValue={data[key]}
                    />
                  ))}
                </div>
                <small>
                  调低下限将从下次检查起放宽换源限制，设为 0
                  会停用数量保护。换源还需站点和个人订阅授权。
                </small>
                <div className="line top">
                  <Button disabled={job.busy}>保存保护设置</Button>
                  <Button
                    variant="outline"
                    type="button"
                    loading={job.action === "inspect"}
                    disabled={!data.ready || job.busy}
                    onClick={() =>
                      void job.run(async () => {
                        show(undefined);
                        show(await api<Inventory>(path + "/inspect", "POST"));
                      }, "inspect")
                    }
                  >
                    核对做种数
                  </Button>
                  {saved && <span role="status">保护设置已保存</span>}
                </div>
              </form>
              {!data.ready && <small>未接入专用下载器，无法核对做种数。</small>}
              {stats && (
                <>
                  <p>
                    核对于 {date(stats.checked)} · 未识别 {stats.unknown} 个任务
                  </p>
                  {!stats.items.length && (
                    <EmptyState compact>暂无做种统计</EmptyState>
                  )}
                  <Paged>
                    {stats.items.map((s) => (
                      <div key={s.id} className="row">
                        <strong>{s.label}</strong>
                        <span>
                          整包健康 {s.healthy} / 整包做种 {s.seeding} · 共{" "}
                          {s.total} 个任务
                        </span>
                        <Badge variant={s.gap ? "warning" : "success"}>
                          {s.gap ? "缺 " + s.gap + " 个" : "达到下限"}
                        </Badge>
                      </div>
                    ))}
                  </Paged>
                </>
              )}
            </>
          )}
          <Message text={error || job.error} />
        </EditorDialog>
      )}
    </>
  );
}
