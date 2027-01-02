import { toast } from "./sera/toast";
import { EditorDialog } from "./overlays";
import { useState } from "react";
import { api, useRead, useJob, date, type Page, type User } from "./client";
import {
  Loading,
  EmptyState,
  Remote,
  Message,
  Picker,
  Name,
  Field,
  Secret,
  Pager,
  fields,
} from "./ui";
import Button from "./sera/button";
import Search from "./sera/search";
import Badge from "./sera/badge";
import Divider from "./sera/divider";

const roles = { member: "普通用户", admin: "管理员" };
const statuses = {
  pending: "未激活",
  active: "正常",
  disabled: "已停用",
  deleted: "已删除",
};
const actions: Record<string, string> = {
  create: "新增用户",
  edit: "保存修改",
  disable: "停用",
  enable: "启用",
  restore: "恢复",
  "revoke-sessions": "强制退出",
  "reset-grant": "签发新凭据",
  delete: "删除用户",
};
const effect: Record<string, string> = {
  disable: "所有设备将退出登录，已登记的共享交付保留。",
  restore: "恢复后仍为停用状态。",
  enable: "启用后用户需要重新登录。未设置密码的用户还需签发激活码。",
  "revoke-sessions": "该账号所有设备将退出登录。",
  "reset-grant": "旧密码、会话和旧凭据将立即失效。用户需要重新设置密码。",
  delete: "删除后不能登录，用户名保留占用，个人记录和共享交付保留。",
};
type UserRow = Omit<User, "created">;
type View = { action: string; user?: UserRow };
function Details({ user, back }: { user: User; back: () => void }) {
  const [n, go] = useState(1);
  const { data, error } = useRead<
    Page<{ id: number; actor: string; at: number; action: string }>
  >("/admin/audit?uid=" + user.id + "&page=" + n);
  const labels: Record<string, string> = {
    ...actions,
    activate: "激活账号",
    reset: "完成密码重置",
    claim: "设置首位管理员",
    password: "修改密码",
    profile: "编辑个人资料",
  };
  return (
    <section>
      <div className="heading">
        <Button variant="outline" onClick={back}>
          返回列表
        </Button>
      </div>
      <p>
        {user.display || user.username} · {roles[user.role]} ·{" "}
        {statuses[user.status]}
      </p>
      <small>
        创建于 {date(user.created)}　最近登录 {date(user.last_login)}
      </small>
      <h2>账号管理记录</h2>
      <Message text={error} />
      {!data && !error && <Loading>正在读取记录…</Loading>}
      {data && !data.items.length && (
        <EmptyState compact>暂无账号管理记录</EmptyState>
      )}
      {data?.items.map((e) => (
        <div className="row" key={e.id}>
          <span>{labels[e.action] || e.action}</span>
          <small>
            {e.actor === user.id ? "本人" : "管理员"} · {date(e.at)}
          </small>
        </div>
      ))}
      {data && (
        <Pager number={n} next={data.nextPage} total={data.total} go={go} />
      )}
    </section>
  );
}
function Editor({ view, back }: { view: View; back: () => void }) {
  const { user, action } = view;
  const [role, set] = useState<string>(user?.role || "member");
  const [code, show] = useState("");
  const job = useJob();
  const form = action === "create" || action === "edit";
  const dangerous = action === "delete" || action === "reset-grant";
  if (code)
    return (
      <EditorDialog title="一次性凭据" close={back} busy>
        <p>
          仅展示一次，30
          分钟内有效。请私下交给本人，在登录页选择「激活账号或重置密码」。
        </p>
        <output className="code">{code}</output>
        <div className="line">
          <Button onClick={back}>已保存，返回列表</Button>
        </div>
      </EditorDialog>
    );
  return (
    <EditorDialog
      title={
        (action === "edit" ? "编辑用户" : actions[action]) +
        (user ? " · " + user.username : "")
      }
      close={back}
      busy={job.busy}
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          const values = fields(e.currentTarget);
          void job.run(async () => {
            const suffix = user ? "/" + user.id : "";
            const url =
              "/admin/users" +
              suffix +
              (!form && action !== "delete" ? "/" + action : "");
            const method =
              action === "delete"
                ? "DELETE"
                : action === "edit"
                  ? "PATCH"
                  : "POST";
            const r = await api<{ code?: string }>(
              url,
              method,
              form ? { ...values, role } : dangerous ? values : undefined,
              user ? { "If-Match": String(user.revision) } : {},
            );
            if (r.code) show(r.code);
            else {
              toast.success(actions[action] + "成功");
              back();
            }
          });
        }}
      >
        {form && (
          <>
            <Name initial={user?.username} />
            <Field
              name="display"
              maxLength={40}
              label="显示名"
              defaultValue={user?.display}
            />
            <div className="field">
              角色
              <Picker label="角色" value={role} items={roles} onChange={set} />
            </div>
            {user && role !== user.role && (
              <small>调整角色会清退该用户的会话并使未用凭据失效。</small>
            )}
          </>
        )}
        {dangerous && (
          <>
            <Field
              name="username"
              label="确认目标用户名"
              required
              autoComplete="off"
            />
            <Secret label="你的管理员密码" name="password" />
          </>
        )}
        {effect[action] && <p>{effect[action]}</p>}
        <Message text={job.error} />
        <div className="line">
          <Button
            loading={job.busy}
            variant={
              dangerous || action === "disable" ? "destructive" : "default"
            }
          >
            {form
              ? user
                ? "保存修改"
                : "创建并生成激活码"
              : "确认" + actions[action]}
          </Button>
          <Button
            type="button"
            variant="ghost"
            disabled={job.busy}
            onClick={back}
          >
            取消
          </Button>
        </div>
      </form>
    </EditorDialog>
  );
}

export function Users({ me }: { me: User }) {
  const [q, type] = useState(""),
    [role, choose] = useState("all"),
    [status, filter] = useState("all");
  const [params, search] = useState(""),
    [n, go] = useState(1),
    [size, limit] = useState("10");
  const [view, open] = useState<View>();
  const {
    data: rows,
    error,
    refresh,
    loading,
  } = useRead<Page<UserRow>>(
    `/admin/users?page=${n}&pageSize=${size}&${params}`,
  );
  const data = rows;
  function controls(u: User) {
    const list: string[] = u.status === "deleted" ? ["restore"] : ["edit"];
    if (u.id !== me.id && u.status !== "deleted") {
      if (u.status === "disabled") list.push("enable", "delete");
      else {
        list.push("disable", "reset-grant");
        if (u.status === "active") list.push("revoke-sessions");
      }
    }
    return (
      <div className="line">
        {list.map((k) => (
          <Button
            key={k}
            variant="ghost"
            onClick={() => open({ action: k, user: u })}
          >
            {k === "edit" ? "编辑" : actions[k]}
          </Button>
        ))}
      </div>
    );
  }
  return (
    <>
      <div className="heading">
        <h1>用户管理</h1>
        {view?.action === "detail" && view.user ? (
          <EditorDialog
            title={view.user.username}
            close={() => open(undefined)}
          >
            <Remote<User> path={"/admin/users/" + view.user.id}>
              {(user) => (
                <>
                  {controls(user)}
                  <Details user={user} back={() => open(undefined)} />
                </>
              )}
            </Remote>
          </EditorDialog>
        ) : (
          view && (
            <Editor
              key={view.action}
              view={view}
              back={() => {
                open(undefined);
                refresh();
              }}
            />
          )
        )}
        <Button onClick={() => open({ action: "create" })}>新增用户</Button>
      </div>
      <form
        className="filters"
        onSubmit={(e) => {
          e.preventDefault();
          go(1);
          search(
            new URLSearchParams({
              q,
              role: role === "all" ? "" : role,
              status: status === "all" ? "" : status,
            }).toString(),
          );
          refresh();
        }}
      >
        <Search
          aria-label="用户关键词"
          placeholder="用户名或显示名"
          value={q}
          onValueChange={type}
        />
        <Picker
          label="筛选角色"
          value={role}
          items={{ all: "全部角色", ...roles }}
          onChange={choose}
        />
        <Picker
          label="筛选状态"
          value={status}
          items={{ all: "未删除", ...statuses }}
          onChange={filter}
        />
        <div className="line filter-actions">
          <Button loading={loading} variant="outline">
            查询
          </Button>
          <Button
            variant="ghost"
            type="button"
            onClick={() => {
              go(1);
              search("");
              filter("all");
              choose("all");
              type("");
              refresh();
            }}
          >
            重置
          </Button>
        </div>
      </form>
      <Divider />
      <Message text={error} />
      {!data && !error && <Loading>正在读取用户…</Loading>}
      {data?.items.length === 0 && (
        <EmptyState kind="filtered">没有符合条件的用户</EmptyState>
      )}
      {data?.items.map((u) => (
        <article className="person" key={u.id}>
          <div>
            <Button
              className="person-name"
              variant="link"
              onClick={() => open({ action: "detail", user: u })}
            >
              {u.username}
            </Button>
            {u.display && <small>{u.display}</small>}
          </div>
          <div>
            {roles[u.role]}　
            <Badge variant={u.status === "active" ? "success" : "secondary"}>
              {statuses[u.status]}
            </Badge>
          </div>
          <div>
            <small>最近登录 {date(u.last_login)}</small>
          </div>
          <div className="line">
            <Button
              variant="link"
              onClick={() => open({ action: "detail", user: u })}
            >
              详情
            </Button>
            {u.status !== "deleted" && (
              <Button
                variant="ghost"
                onClick={() => open({ action: "edit", user: u })}
              >
                编辑
              </Button>
            )}
          </div>
        </article>
      ))}
      {data && (
        <Pager number={n} total={data.total} next={data.nextPage} go={go}>
          <Picker
            label="每页条数"
            value={size}
            items={{ 10: "每页 10 条", 20: "每页 20 条", 50: "每页 50 条" }}
            onChange={(v) => {
              limit(v);
              go(1);
            }}
          />
        </Pager>
      )}
    </>
  );
}
