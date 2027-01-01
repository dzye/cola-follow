import { kinds } from "./resource-kinds";
import { toast } from "./sera/toast";
import { EditorDialog, Paged } from "./overlays";
import { useState } from "react";
import Button from "./sera/button";
import Password from "./sera/password";
import Badge from "./sera/badge";
import { api, date, useRead, useJob } from "./client";
import { Loading, EmptyState, Message, Field, Picker, fields } from "./ui";

type Binding = { revision: number; pending: boolean; override: boolean };
type Directory = {
  id: string;
  label: string;
  revision: number;
  path: string;
  members: boolean;
};
type Config = {
  qb: Binding & {
    instance: string;
    qb_url: string;
    qb_user: string;
    directory: string;
    sync_minutes: number;
    interval: number;
    allow_add: boolean;
    password: boolean;
  };
  site?: Binding & {
    id: string;
    label: string;
    adapter: string;
    domain: string;
    configured: boolean;
    auth: string;
    session?: {
      state: string;
      ready: boolean;
      seed: boolean;
      synced: number | null;
    } | null;
    works: Record<string, string>;
    series: Record<string, string>;
    rss: boolean;
    rss_bt: boolean;
  };
  directories: Directory[];
  defaults: Record<string, string>;
  directoryVersion: string;
  mapping: string | null;
  impact: {
    tasks: number;
    seeds: number;
    subscriptions: number;
    pending: string[];
  };
};
type Folder = {
  root: string;
  folders: string[];
  path: string;
  destination: string;
};
const endpoint = "/admin/connections";
const presets = "/admin/destinations";
const version = (revision: number) => ({ "If-Match": String(revision) });

export function FolderPicker({
  select,
  download = false,
}: {
  select: (s: string) => void;
  download?: boolean;
}) {
  const [folder, set] = useState<Folder>();

  const job = useJob();
  function browse(path?: string) {
    void job.run(async () => {
      set(
        await api<Folder>(
          (download ? "/admin/download-folders" : "/admin/folders") +
            (path === undefined ? "" : "?path=" + encodeURIComponent(path)),
        ),
      );
    }, "browse");
  }
  return (
    <>
      <div className="line">
        <Button
          type="button"
          variant="outline"
          disabled={job.busy}
          loading={job.action === "browse"}
          onClick={() => (folder ? set(undefined) : browse())}
        >
          {folder ? "关闭浏览" : "浏览 NAS"}
        </Button>
        {(folder || job.error) && (
          <Button
            type="button"
            variant="ghost"
            disabled={job.busy}
            onClick={() => browse("")}
          >
            授权根目录
          </Button>
        )}
      </div>
      <Message text={job.error} />
      {folder && (
        <div>
          <strong style={{ overflowWrap: "anywhere" }}>
            {folder.destination}
          </strong>
          <div className="line">
            {folder.path && (
              <Button
                type="button"
                variant="outline"
                disabled={job.busy}
                onClick={() =>
                  browse(folder.path.split("/").slice(0, -1).join("/"))
                }
              >
                上一级
              </Button>
            )}
            <Button
              type="button"
              disabled={job.busy}
              onClick={() => {
                select(folder.destination);
                set(undefined);
              }}
            >
              选用此目录
            </Button>
            {!download && (
              <Button
                type="button"
                variant="ghost"
                loading={job.action === "submit"}
                disabled={job.busy}
                onClick={() =>
                  void job.run(async () => {
                    await api("/admin/folders/start", "PUT", {
                      root: folder.root,
                      path: folder.path,
                    });
                    toast.success(
                      folder.path ? "已保存浏览起点" : "已恢复根目录起点",
                    );
                  })
                }
              >
                设为浏览起点
              </Button>
            )}
          </div>

          <div style={{ maxHeight: 240, overflow: "auto" }}>
            {!job.error && folder.folders.length === 0 && (
              <EmptyState compact>无可浏览的子目录</EmptyState>
            )}
            {folder.folders.map((name) => (
              <div key={name}>
                <Button
                  type="button"
                  disabled={job.busy}
                  variant="ghost"
                  className="max-w-full"
                  onClick={() =>
                    browse([folder.path, name].filter(Boolean).join("/"))
                  }
                >
                  <span className="truncate">{name}</span> ›
                </Button>
              </div>
            ))}
          </div>
        </div>
      )}
    </>
  );
}

function DirectoryDefaults({
  data,
  close,
  refresh,
}: {
  data: Config;
  close: () => void;
  refresh: () => void;
}) {
  const job = useJob();
  const [rules, setRules] = useState<Record<string, string>>(() =>
    Object.fromEntries(
      Object.keys(kinds).map((k) => [k, data.defaults?.[k] ?? "auto"]),
    ),
  );
  const options = {
    auto: "自动匹配",
    default: "下载器默认目录",
    ...Object.fromEntries(
      data.directories.map((d) => [
        d.id,
        d.label + (d.members ? "" : " · 仅管理员"),
      ]),
    ),
  };
  return (
    <EditorDialog title="下载目录映射" close={close} busy={job.busy}>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void job.run(async () => {
            await api(
              "/admin/destination-defaults",
              "PUT",
              { defaults: rules },
              { "If-Match": data.directoryVersion },
            );
            toast.success("下载目录映射已保存", { id: "directory-feedback" });
            close();
            refresh();
          });
        }}
      >
        <p className="subtle" data-autofocus tabIndex={-1}>
          自动匹配常用目录的名称或末级文件夹名。未找到唯一匹配或无权使用时，沿用下载器默认目录。
        </p>
        {Object.entries(kinds).map(([id, label]) => (
          <div className="field" key={id}>
            {label}
            <Picker
              label={label + "默认目录"}
              value={rules[id]}
              items={options}
              onChange={(value) =>
                setRules((prev) => ({ ...prev, [id]: value }))
              }
            />
          </div>
        ))}
        <Message text={job.error} />
        <div className="line settings-actions">
          <Button loading={job.busy}>保存映射</Button>
          <Button
            type="button"
            variant="ghost"
            disabled={job.busy}
            onClick={close}
          >
            取消
          </Button>
        </div>
      </form>
    </EditorDialog>
  );
}

function DirectoryList({
  data,
  refresh,
}: {
  data: Config;
  refresh: () => void;
}) {
  const [edit, open] = useState<Directory>();
  const [mapping, mapTypes] = useState(false);
  const [path, select] = useState("");
  const [access, allow] = useState("admin");
  const [remove, confirm] = useState("");
  const job = useJob();
  function change(d: Directory) {
    toast.dismiss("directory-feedback");
    open(d);
    select(d.path);
    allow(d.members ? "all" : "admin");
    confirm("");
    job.setError("");
  }
  return (
    <section className="settings-section">
      <div className="heading">
        <h2>常用下载目录</h2>
        <div className="line">
          <Button
            variant="outline"
            onClick={() => {
              toast.dismiss("directory-feedback");
              mapTypes(true);
            }}
          >
            类型映射
          </Button>
          {!edit && (
            <Button
              variant="outline"
              onClick={() =>
                change({
                  id: "",
                  label: "",
                  path: "",
                  revision: 0,
                  members: false,
                })
              }
            >
              新增目录
            </Button>
          )}
        </div>
      </div>
      {mapping && (
        <DirectoryDefaults
          data={data}
          close={() => mapTypes(false)}
          refresh={refresh}
        />
      )}
      {edit && (
        <EditorDialog
          title={edit.id ? "编辑目录" : "新增目录"}
          close={() => {
            open(undefined);
            job.setError("");
          }}
          busy={job.busy}
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const { label } = fields(e.currentTarget);
              void job.run(async () => {
                await api(
                  presets + (edit.id ? "/" + edit.id : ""),
                  edit.id ? "PUT" : "POST",
                  { label, path, members: access === "all" },
                  version(edit.revision),
                );
                toast.success("目录已保存", { id: "directory-feedback" });
                open(undefined);
                refresh();
              });
            }}
          >
            <Field
              label="目录名称"
              name="label"
              required
              maxLength={40}
              defaultValue={edit.label}
            />
            <Field
              label="下载器目录"
              name="path"
              required
              value={path}
              onChange={(e) => select(e.target.value)}
              hint="须位于专用根目录内。修改或删除预设不影响已有订阅与文件。"
            />
            {data.mapping && <FolderPicker select={select} />}
            <div className="field">
              可用范围
              <Picker
                label="可用范围"
                items={{ admin: "仅管理员", all: "全体成员" }}
                value={access}
                onChange={allow}
              />
            </div>
            <div className="line settings-actions">
              <Button loading={job.busy}>保存目录</Button>
              <Button
                type="button"
                variant="ghost"
                disabled={job.busy}
                onClick={() => {
                  open(undefined);
                  job.setError("");
                }}
              >
                取消
              </Button>
            </div>
          </form>
          <Message text={job.error} />
        </EditorDialog>
      )}
      {!data.directories.length && (
        <EmptyState compact>暂无目录预设</EmptyState>
      )}
      <Paged>
        {data.directories.map((d) => (
          <div className="row" key={d.id}>
            <div>
              <strong>{d.label}</strong> · {d.members ? "全体成员" : "仅管理员"}
              <small>{d.path}</small>
              {remove === d.id && (
                <small>仅移除预设，文件和下载任务均保留。</small>
              )}
            </div>
            <div className="line">
              {remove === d.id ? (
                <>
                  <Button
                    variant="destructive"
                    loading={job.busy}
                    disabled={job.busy}
                    onClick={() =>
                      void job.run(async () => {
                        await api(
                          presets + "/" + d.id,
                          "DELETE",
                          undefined,
                          version(d.revision),
                        );
                        confirm("");
                        toast.success("目录预设已删除", {
                          id: "directory-feedback",
                        });
                        refresh();
                      })
                    }
                  >
                    确认删除预设
                  </Button>
                  <Button
                    variant="ghost"
                    disabled={job.busy}
                    onClick={() => confirm("")}
                  >
                    取消
                  </Button>
                </>
              ) : (
                <>
                  <Button variant="outline" onClick={() => change(d)}>
                    编辑
                  </Button>
                  <Button variant="ghost" onClick={() => confirm(d.id)}>
                    删除
                  </Button>
                </>
              )}
            </div>
          </div>
        ))}
      </Paged>
      {!edit && <Message text={job.error} />}
    </section>
  );
}

type BindingRow = { pattern: string; work: string; template: boolean };
function Editor({
  embedded,
  data,
  id,
  refresh,
}: {
  embedded: boolean;
  data: Config;
  id: string;
  refresh: () => void;
}) {
  const site = data.site;
  const [rules, setRules] = useState<BindingRow[]>(() => [
    ...Object.entries(site?.works || {}).map(([pattern, work]) => ({
      pattern,
      work,
      template: false,
    })),
    ...Object.entries(site?.series || {}).map(([pattern, work]) => ({
      pattern,
      work,
      template: true,
    })),
  ]);
  function alter(values: BindingRow[]) {
    setRules(values);
    ask("");
  }
  const q = data.qb;
  const info = site || q;
  const sessionJob = useJob();

  const job = useJob();
  const [directory, set] = useState(q?.directory || "");
  const [add, enable] = useState(q?.allow_add ? "yes" : "no");
  const [bt, setBt] = useState("keep");
  const [clear, rss] = useState("keep");

  const [confirm, ask] = useState("");
  const impact = data.impact;
  if (id && !site) return <Message text="站点不存在，请返回站点管理重新选择" />;
  return (
    <>
      <form
        className="settings-form"
        key={info.revision}
        onChange={() => {
          ask("");
        }}
        onSubmit={(e) => {
          e.preventDefault();
          const form = e.currentTarget;
          const action =
            (e.nativeEvent as SubmitEvent).submitter?.getAttribute("value") ||
            "test";
          const testing =
            action === "test" || action === "rss" || action === "rss_bt";
          if (!testing && confirm !== action) {
            ask(action);

            return;
          }
          const inputs = fields(form);
          const mapping = (template: boolean) =>
            Object.fromEntries(
              rules
                .filter((r) => r.template === template)
                .map((r) => [r.pattern.trim(), r.work.trim()]),
            );
          const works = mapping(false),
            series = mapping(true);
          if (
            site &&
            action === "save" &&
            (Object.keys(works).length + Object.keys(series).length !==
              rules.length ||
              rules.some(
                (r) =>
                  !r.pattern.trim() ||
                  !r.work.trim() ||
                  (r.template && !r.pattern.includes("{episode}")),
              ))
          ) {
            job.setError(
              "请填写完整且不重复的作品映射，分集模板须含 {episode}",
            );
            ask("");
            return;
          }
          const body =
            action === "restore"
              ? {}
              : site
                ? {
                    ...inputs,
                    works,
                    series,
                    clearRSS: clear === "clear",
                    clearBT: bt === "clear",
                  }
                : {
                    ...inputs,
                    allow_add: add === "yes",
                    sync_minutes: Number(inputs.sync_minutes),
                    interval: Number(inputs.interval),
                  };
          void job.run(async () => {
            const result = await api<{ message: string }>(
              endpoint + "/" + (site ? "site:" + id : "qb"),
              "POST",
              { ...body, action, confirm: !testing },
              version(info.revision),
            );
            toast.success(result.message);
            ask("");
            if (!testing) {
              refresh();
              form.reset();
            }
          }, action);
        }}
      >
        <div className="heading">
          {!embedded && (
            <h1>{site ? site.label + " · 凭据与验证" : "下载器与目录"}</h1>
          )}
          <div className="line settings-actions">
            {!embedded && (
              <Button variant="ghost" asChild>
                <a href="/admin/sites">站点管理</a>
              </Button>
            )}

            <Button
              value="test"
              loading={job.action === "test"}
              type="submit"
              variant="outline"
              disabled={job.busy}
              formNoValidate
            >
              {site ? "测试搜索" : "只读测试"}
            </Button>
            {site && (
              <Button
                type="submit"
                value="rss"
                loading={job.action === "rss"}
                variant="outline"
                disabled={job.busy}
                formNoValidate
              >
                {site.adapter === "nexusphp" ? "测试 Reader RSS" : "测试 RSS"}
              </Button>
            )}
            {site?.adapter === "nexusphp" && (
              <Button
                type="submit"
                value="rss_bt"
                loading={job.action === "rss_bt"}
                variant="outline"
                disabled={job.busy}
                formNoValidate
              >
                测试 BT RSS
              </Button>
            )}
            <Button
              loading={job.action === "save"}
              value="save"
              type="submit"
              disabled={job.busy}
            >
              {confirm === "save" ? "确认保存" : "保存配置"}
            </Button>
            {info.override && (
              <Button
                type="submit"
                loading={job.action === "restore"}
                value="restore"
                variant="ghost"
                formNoValidate
                disabled={job.busy}
              >
                {confirm === "restore" ? "确认恢复" : "恢复部署配置"}
              </Button>
            )}
            {confirm && (
              <Button type="button" variant="ghost" onClick={() => ask("")}>
                取消
              </Button>
            )}
          </div>
        </div>
        {confirm && (
          <p role="status">
            当前有 {impact.tasks} 个下载任务、{impact.seeds} 个补种任务、
            {impact.subscriptions} 条订阅。
            {impact.pending.length
              ? "待核对任务 " + impact.pending.join("、") + "。"
              : ""}
            {confirm === "restore"
              ? "清除后台覆盖，恢复部署配置。"
              : "配置将在新版服务重启后生效。"}
            已有订阅可能需要重新核对连接。
          </p>
        )}
        <Message text={job.error} />

        <div className="line connection-status">
          {!site && <h2>qBittorrent</h2>}
          <Badge>
            {info.override
              ? "后台配置"
              : (site ? site.configured : q.qb_url)
                ? "部署配置"
                : "未配置"}
          </Badge>
          {site ? (
            <small>
              {site.adapter} · {site.domain}
            </small>
          ) : null}
          {info.pending && (
            <small role="status">已保存，重启新版服务后生效</small>
          )}
        </div>
        {site?.session && (
          <div className="line">
            <strong>浏览器登录态</strong>
            <span>
              {site.session.state}
              {site.session.synced ? " · " + date(site.session.synced) : ""}
            </span>
            <small>
              {site.session.seed ? "签到与保种查询共用" : "自动签到"}
            </small>
            <Button
              variant="outline"
              type="button"
              loading={sessionJob.busy}
              disabled={job.busy || !site.session.ready}
              onClick={() =>
                void sessionJob.run(async () => {
                  const r = await api<{ message: string }>(
                    endpoint + "/" + site.id + "/session",
                    "POST",
                    {},
                  );
                  toast.info(r.message);
                })
              }
            >
              验证登录态
            </Button>
            <Button asChild variant="ghost">
              <a href="/tasks/system?view=plans">签到计划</a>
            </Button>
            {site.session.seed && (
              <Button asChild variant="ghost">
                <a href="/admin/seed-issues">异常做种</a>
              </Button>
            )}
            <Message text={sessionJob.error} />
          </div>
        )}
        {site ? (
          <>
            <div className="settings-grid">
              <label className="field">
                搜索凭据 · {site.auth}
                <Password
                  name="credential"
                  autoComplete="new-password"
                  placeholder={
                    site.configured ? "已保存，留空沿用" : "填写站点凭据"
                  }
                />
              </label>
              <Field
                label="验证搜索词"
                name="query"
                placeholder="仅测试时使用"
                maxLength={80}
              />
            </div>
            <div className="settings-grid">
              <label className="field">
                {site.adapter === "nexusphp" ? "Reader RSS 地址" : "RSS 地址"}
                <Password
                  name="rss"
                  autoComplete="new-password"
                  placeholder={
                    site.rss ? "已保存，留空沿用" : "可选，同域 HTTPS 地址"
                  }
                />
              </label>
              {site.rss && (
                <div className="field">
                  RSS 处理方式
                  <Picker
                    label="RSS 处理方式"
                    value={clear}
                    onChange={(v) => {
                      rss(v);
                      ask("");
                    }}
                    items={{ keep: "保留或更新 RSS", clear: "清除 RSS" }}
                  />
                </div>
              )}
            </div>
            {site.adapter === "nexusphp" && (
              <div className="settings-grid">
                <label className="field">
                  BT RSS 地址
                  <Password
                    name="rss_bt"
                    autoComplete="new-password"
                    placeholder={
                      site.rss_bt ? "已保存，留空沿用" : "可选，同域 HTTPS 地址"
                    }
                  />
                </label>
                {site.rss_bt && (
                  <div className="field">
                    BT RSS 处理方式
                    <Picker
                      label="BT RSS 处理方式"
                      value={bt}
                      onChange={(v) => {
                        setBt(v);
                        ask("");
                      }}
                      items={{
                        keep: "保留或更新 BT RSS",
                        clear: "清除 BT RSS",
                      }}
                    />
                  </div>
                )}
              </div>
            )}
            <div className="heading settings-section">
              <h2>可信作品映射</h2>
              <div className="line">
                {[false, true].map((template) => (
                  <Button
                    key={String(template)}
                    type="button"
                    variant="outline"
                    onClick={() =>
                      alter([...rules, { template, work: "", pattern: "" }])
                    }
                  >
                    {template ? "新增分集模板" : "新增资源映射"}
                  </Button>
                ))}
              </div>
            </div>
            <small>
              相同作品跨站使用同一作品键。分集模板用 {"{episode}"}{" "}
              代替集号。未映射的资源只能搜索。
            </small>
            {rules.map((r, i) => (
              <div key={i} className="mapping-fields">
                <Field
                  label={r.template ? "分集标题模板" : "站内资源编号"}
                  value={r.pattern}
                  maxLength={300}
                  onChange={(e) =>
                    alter(
                      rules.map((x, j) =>
                        j === i ? { ...x, pattern: e.target.value } : x,
                      ),
                    )
                  }
                />
                <Field
                  label="统一作品键"
                  value={r.work}
                  maxLength={80}
                  pattern={String.raw`[a-zA-Z0-9_.\-]+`}
                  onChange={(e) =>
                    alter(
                      rules.map((x, j) =>
                        j === i ? { ...x, work: e.target.value } : x,
                      ),
                    )
                  }
                />
                <Button
                  type="button"
                  variant="ghost"
                  onClick={() => alter(rules.filter((_, j) => j !== i))}
                >
                  移除此映射
                </Button>
              </div>
            ))}
          </>
        ) : (
          <>
            <div className="settings-grid">
              <Field
                label="实例名称"
                name="instance"
                defaultValue={q.instance}
                placeholder="例如 NAS 主下载器"
                maxLength={80}
              />
              <Field
                label="WebUI 地址"
                name="qb_url"
                defaultValue={q.qb_url}
                placeholder="http://下载器地址:8080"
              />
              <Field
                label="下载器用户名"
                name="qb_user"
                defaultValue={q.qb_user}
                autoComplete="off"
              />
              <label className="field">
                下载器密码
                <Password
                  name="qb_pass"
                  autoComplete="new-password"
                  placeholder={
                    q.password ? "地址与账号不变时留空沿用" : "填写密码"
                  }
                />
              </label>
            </div>
            <div className="folder-field">
              <Field
                label="默认下载根目录"
                name="directory"
                value={directory}
                onChange={(e) => set(e.target.value)}
              />
              {data.mapping && (
                <FolderPicker
                  select={(v) => {
                    set(v);
                    ask("");
                  }}
                />
              )}
              <small>
                {data.mapping
                  ? "NAS 只读映射至 " + data.mapping
                  : "未挂载 NAS 浏览目录，可手动填写下载器绝对路径。"}
              </small>
            </div>
            <div className="settings-grid settings-triple">
              <Field
                label="下载状态同步间隔（分钟）"
                name="sync_minutes"
                type="number"
                min={1}
                max={1440}
                defaultValue={q.sync_minutes}
              />
              <Field
                label="新订阅默认检查间隔（分钟）"
                name="interval"
                type="number"
                min={15}
                max={1440}
                defaultValue={q.interval}
              />
              <div className="field">
                下载授权
                <Picker
                  label="下载授权"
                  items={{ no: "仅配置，不允许提交", yes: "允许提交下载" }}
                  value={add}
                  onChange={(v) => {
                    enable(v);
                    ask("");
                  }}
                />
              </div>
            </div>
          </>
        )}
      </form>
      {!site && <DirectoryList data={data} refresh={refresh} />}
    </>
  );
}

export function Connections({ embedded = "" }: { embedded?: string }) {
  const id = embedded || new URLSearchParams(location.search).get("site") || "";
  const { data, error, refresh } = useRead<Config>(
    id ? endpoint + "/sites/" + encodeURIComponent(id) : endpoint,
  );
  return (
    <section className="connection-settings">
      <Message text={error} />
      {data ? (
        <Editor
          embedded={!!embedded}
          key={id ? data.site?.revision : data.qb.revision}
          data={data}
          id={id}
          refresh={refresh}
        />
      ) : (
        !error && <Loading>正在加载连接配置…</Loading>
      )}
    </section>
  );
}
