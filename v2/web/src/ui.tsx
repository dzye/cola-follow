import Spinner from "./sera/loaders";
import { EditorDialog, Paged } from "./overlays";
export { Pager } from "./overlays";
import { type InputHTMLAttributes, type ReactNode, useState } from "react";
import { inputClass } from "./sera/login";
import Password from "./sera/password";
import Button from "./sera/button";
import ComboBox from "./sera/combo-box";
import Card from "./sera/card";
import MultiSelect, { type MultiSelectOption } from "./sera/multiselector";
import { Inbox, Search, SearchX } from "lucide-react";
import { api, useJob, useRead, date, type User } from "./client";

export function Loading({ children = "加载中…" }: { children?: string }) {
  return (
    <span className="loading-state" role="status">
      <Spinner size="sm" label="" aria-hidden="true" />
      {children}
    </span>
  );
}

export function EmptyState({
  children,
  kind = "empty",
  compact = false,
  loading = false,
}: {
  children: ReactNode;
  kind?: "empty" | "search" | "filtered";
  compact?: boolean;
  loading?: boolean;
}) {
  if (loading) return <Loading />;
  const Icon = { empty: Inbox, search: Search, filtered: SearchX }[kind];
  return (
    <Card role="status" className="empty" size={compact ? "sm" : "default"}>
      <Icon aria-hidden="true" size={compact ? 22 : 32} strokeWidth={1.5} />
      <div>{children}</div>
    </Card>
  );
}

// The search, watch, subscription and refill APIs accept at most 32 explicit sites.
const siteLimit = 32;
export function SiteSelect({
  options,
  value,
  onValueChange,
  requiredSite,
  ...props
}: {
  "aria-label": string;
  options: MultiSelectOption[];
  value: string[];
  onValueChange: (ids: string[]) => void;
  requiredSite?: string;
  placeholder: string;
  emptyText: string;
}) {
  const available = options.filter((o) => !o.disabled).map((o) => o.value);
  const all =
    available.length > 0 && available.every((id) => value.includes(id));
  const tooMany = available.length > siteLimit;
  const locked = requiredSite ? [requiredSite] : [];
  function change(ids: string[]) {
    onValueChange(
      requiredSite && !ids.includes(requiredSite)
        ? [requiredSite, ...ids]
        : ids,
    );
  }
  return (
    <div className="site-select">
      <MultiSelect
        {...props}
        placeholder={available.length ? props.placeholder : props.emptyText}
        compact
        searchPlaceholder="查找站点"
        disabled={!available.length}
        options={options.map((o) => ({
          ...o,
          disabled:
            o.disabled ||
            o.value === requiredSite ||
            (value.length >= siteLimit && !value.includes(o.value)),
        }))}
        value={value}
        onValueChange={change}
        clearable={!all && value.length > locked.length}
      />
      <Button
        type="button"
        variant="outline"
        disabled={tooMany || available.length <= locked.length}
        onClick={() =>
          change(
            all
              ? locked
              : [
                  ...value.filter((id) => available.includes(id)),
                  ...available.filter((id) => !value.includes(id)),
                ],
          )
        }
      >
        {all ? "清空" : "全选"}
      </Button>
      {tooMany && <small>最多选择 {siteLimit} 个站点，请逐个选择。</small>}
    </div>
  );
}

export function Remote<T>({
  path,
  children,
}: {
  path: string;
  children: (data: T) => ReactNode;
}) {
  const { data, error, refresh } = useRead<T>(path);
  if (error)
    return (
      <>
        <Message text={error} />
        <Button variant="outline" onClick={refresh}>
          重试
        </Button>
      </>
    );
  return data === undefined ? <Loading>正在读取…</Loading> : children(data);
}

export function Message({ text }: { text?: string }) {
  return text ? (
    <p role="alert" className="error">
      {text}
    </p>
  ) : null;
}
// The text field is extracted from Sera Login. All pages share one implementation.
export function Field({
  label,
  hint,
  ...props
}: InputHTMLAttributes<HTMLInputElement> & { label: string; hint?: string }) {
  return (
    <label className="field">
      {label}
      <input className={inputClass} {...props} />
      {hint && <small>{hint}</small>}
    </label>
  );
}
export function Name({ initial = "" }: { initial?: string }) {
  const [bad, set] = useState(false);
  return (
    <Field
      label="用户名"
      name="username"
      required
      defaultValue={initial}
      pattern={String.raw`[a-zA-Z0-9._\-]{3,32}`}
      autoComplete="off"
      onInvalid={() => set(true)}
      onChange={() => set(false)}
      aria-invalid={bad}
      hint="3–32 位字母、数字、点、短横线或下划线"
    />
  );
}
export function Secret({
  label,
  name,
  create = false,
}: {
  label: string;
  name: string;
  create?: boolean;
}) {
  return (
    <div className="field">
      <label htmlFor={name}>{label}</label>
      <Password
        id={name}
        name={name}
        required
        autoComplete={create ? "new-password" : "current-password"}
        minLength={create ? 15 : 1}
        maxLength={128}
      />
      {create && name === "password" && <small>15–128 个字符</small>}
    </div>
  );
}
export function NewPassword() {
  return (
    <>
      <Secret label="新密码" name="password" create />
      <Secret label="确认新密码" name="confirm" create />
    </>
  );
}
export function Picker({
  label,
  value,
  items,
  onChange,
}: {
  label: string;
  value: string;
  items: Record<string, string>;
  onChange: (v: string) => void;
}) {
  return (
    <ComboBox
      options={Object.entries(items).map(([value, label]) => ({
        value,
        label,
      }))}
      value={value}
      aria-label={label}
      placeholder={label}
      emptyMessage="无匹配项"
      clearable={false}
      onValueChange={(v) => {
        if (v) onChange(v);
      }}
    />
  );
}
export function fields(form: HTMLFormElement) {
  return Object.fromEntries(new FormData(form)) as Record<string, string>;
}
export function Account({ user }: { user: User }) {
  const a = useJob(),
    b = useJob();
  const [saved, set] = useState(false);
  return (
    <section className="account-settings">
      <form
        className="settings-form"
        onSubmit={(e) => {
          e.preventDefault();
          const values = fields(e.currentTarget);
          void a.run(async () => {
            await api("/me", "PATCH", values, {
              "If-Match": String(user.revision),
            });
            location.reload();
          });
        }}
      >
        <div className="heading">
          <h1>我的账号</h1>
          <Button loading={a.busy}>保存显示名</Button>
        </div>
        <div className="settings-grid">
          <div className="field">
            账号
            <span className="account-identity">
              {user.username} · {user.role === "admin" ? "管理员" : "普通用户"}
            </span>
          </div>
          <Field
            label="显示名"
            name="display"
            maxLength={40}
            defaultValue={user.display}
          />
        </div>
        <Message text={a.error} />
      </form>
      <form
        className="settings-form settings-section"
        onSubmit={(e) => {
          e.preventDefault();
          const form = e.currentTarget;
          const { current, password, confirm } = fields(form);
          set(false);
          void b.run(async () => {
            if (password !== confirm) throw Error("两次输入的密码不一致");
            await api("/me/password", "PATCH", { current, password });
            form.reset();
            set(true);
          });
        }}
      >
        <div className="heading">
          <h2>修改密码</h2>
          <Button loading={b.busy}>更新密码</Button>
        </div>
        <div className="settings-grid settings-triple">
          <Secret label="当前密码" name="current" />
          <NewPassword />
        </div>
        <small>修改后其他设备将退出登录，现有 Agent 令牌将失效。</small>
        <Message text={b.error} />
        {saved && <p role="status">密码已修改</p>}
      </form>
      <Agents key={String(saved)} />
    </section>
  );
}
interface AgentPanel {
  sites: Record<string, string>;
  keys: {
    id: string;
    name: string;
    site: string;
    writable: number;
    status: string;
    used: number | null;
    expires: number;
  }[];
  events: {
    name: string;
    site: string;
    action: string;
    outcome: string;
    at: number;
  }[];
}
const actions: Record<string, string> = {
  issue: "创建令牌",
  revoke: "撤销令牌",
  search_series: "搜索剧集",
  list_subscriptions: "查询订阅",
  list_directories: "查询目录",
  create_subscription: "创建订阅",
  pause_subscription: "暂停订阅",
  resume_subscription: "恢复订阅",
};
const outcomes: Record<string, string> = {
  ok: "成功",
  SCOPE: "权限不足",
  NOT_FOUND: "订阅不可用",
  EXPIRED: "搜索结果失效",
  ALREADY_SUBSCRIBED: "已订阅",
  CLEANUP: "未确认清理",
  STALE: "站点已变更",
  QUALITY: "画质不可用",
  DIRECTORY: "目录不可用",
  STATUS: "状态已变化",
  FAILED: "未完成",
};
function Agents() {
  const { data, error, refresh, loading } = useRead<AgentPanel>("/me/agent");
  const job = useJob();
  const [creating, show] = useState(false);
  const [site, select] = useState("");
  const [mode, scope] = useState("read");
  const [raw, reveal] = useState("");
  const [removing, confirm] = useState("");
  const [copied, copiedSet] = useState(false);
  const [audit, history] = useState(false);
  return (
    <>
      <div className="heading settings-section">
        <h2>我的 Agent</h2>
        <div className="line">
          {data && (
            <Button variant="outline" onClick={() => history(true)}>
              操作记录
            </Button>
          )}
          {data && !creating && !raw && Object.keys(data.sites).length > 0 && (
            <Button
              variant="outline"
              onClick={() => {
                scope("read");
                select("");
                show(true);
                job.setError("");
              }}
            >
              创建令牌
            </Button>
          )}
        </div>
      </div>
      <p>
        MCP 地址{" "}
        <code style={{ overflowWrap: "anywhere" }}>{location.origin}/mcp</code>
      </p>
      <Message text={error} />
      {!data && !error && <Loading>正在读取令牌…</Loading>}
      {data && !Object.keys(data.sites).length && (
        <EmptyState compact>没有可授权的剧集站点。</EmptyState>
      )}
      {data && creating && (
        <EditorDialog
          title="创建令牌"
          close={() => {
            show(false);
            job.setError("");
          }}
          busy={job.busy}
        >
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const value = fields(e.currentTarget);
              void job.run(async () => {
                if (!site) throw Error("请选择授权站点");
                const result = await api<{ token: string }>(
                  "/me/agent",
                  "POST",
                  {
                    password: value.agentPassword,
                    name: value.agentName,
                    days: Number(value.days),
                    site,
                    writable: mode === "write",
                  },
                );
                show(false);
                reveal(result.token);
                copiedSet(false);
                refresh();
              });
            }}
          >
            <Field
              label="令牌名称"
              name="agentName"
              maxLength={40}
              required
              autoComplete="off"
            />
            <div className="field">
              <span>授权站点</span>
              <Picker
                label="选择站点"
                value={site}
                items={data.sites}
                onChange={select}
              />
            </div>
            <div className="field">
              <span>操作权限</span>
              <Picker
                label="操作权限"
                value={mode}
                items={{ read: "只读", write: "读取和管理订阅" }}
                onChange={scope}
              />
              <small>
                可查询授权站点的单站订阅、搜索剧集和查看可用下载目录。
                {mode === "write" &&
                  "可创建、暂停和恢复订阅。创建时可确认到期清理，可能删除文件。"}
              </small>
            </div>
            <Field
              label="有效天数"
              name="days"
              type="number"
              min={1}
              max={365}
              defaultValue={30}
              required
            />
            <Secret label="验证当前密码" name="agentPassword" />
            <div className="foot">
              <Button disabled={job.busy}>生成令牌</Button>
              <Button
                variant="outline"
                type="button"
                disabled={job.busy}
                onClick={() => {
                  show(false);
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
      {raw && (
        <EditorDialog title="保存令牌" close={() => reveal("")} busy>
          <p>令牌仅显示这一次，请立即保存。</p>
          <code
            style={{
              display: "block",
              overflowWrap: "anywhere",
              userSelect: "all",
            }}
          >
            {raw}
          </code>
          <div className="row">
            <Button
              onClick={() =>
                void job.run(async () => {
                  try {
                    await navigator.clipboard.writeText(raw);
                    copiedSet(true);
                  } catch {
                    throw Error("请选中上方令牌手动复制");
                  }
                })
              }
            >
              {copied ? "已复制" : "复制令牌"}
            </Button>
            <Button
              variant="outline"
              onClick={() => {
                reveal("");
                job.setError("");
              }}
            >
              完成
            </Button>
          </div>
          <Message text={job.error} />
        </EditorDialog>
      )}
      {!creating && !raw && <Message text={job.error} />}
      {data &&
        !!Object.keys(data.sites).length &&
        !data.keys.length &&
        !creating && (
          <EmptyState loading={loading} compact>
            暂无令牌
          </EmptyState>
        )}
      <Paged>
        {data?.keys.map((k) => (
          <div className="row" key={k.id}>
            <div>
              <strong>{k.name}</strong> · {k.status}
              <br />
              {data.sites[k.site] || k.site} ·{" "}
              {k.writable ? "管理订阅" : "只读"}
              <br />
              <small>
                最近认证 {k.used ? date(k.used) : "未使用"}
                <br />
                到期 {date(k.expires)}
              </small>
            </div>
            {k.status === "有效" &&
              (removing === k.id ? (
                <div>
                  <p>撤销后，使用此令牌的客户端将无法连接。</p>
                  <div className="foot">
                    <Button
                      disabled={job.busy}
                      onClick={() =>
                        void job.run(async () => {
                          await api("/me/agent/" + k.id, "DELETE");
                          confirm("");
                          reveal("");
                          refresh();
                        })
                      }
                    >
                      确认撤销
                    </Button>
                    <Button variant="outline" onClick={() => confirm("")}>
                      取消
                    </Button>
                  </div>
                </div>
              ) : (
                <Button variant="outline" onClick={() => confirm(k.id)}>
                  撤销
                </Button>
              ))}
          </div>
        ))}
      </Paged>
      {audit && data && (
        <EditorDialog
          title="Agent 操作记录 · 最近 50 条"
          close={() => history(false)}
        >
          <Remote<AgentPanel["events"]> path="/me/agent/events">
            {(events) =>
              !events.length ? (
                <EmptyState compact>暂无操作记录</EmptyState>
              ) : (
                <Paged>
                  {events.map((e, i) => (
                    <div className="row" key={i}>
                      <div>
                        {actions[e.action] || e.action} ·{" "}
                        {outcomes[e.outcome] || e.outcome}
                        <br />
                        <small>
                          {e.name} · {data.sites[e.site] || e.site} ·{" "}
                          {date(e.at)}
                        </small>
                      </div>
                    </div>
                  ))}
                </Paged>
              )
            }
          </Remote>
        </EditorDialog>
      )}
    </>
  );
}
