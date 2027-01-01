import Toaster from "./sera/toast";
import { useState, useEffect } from "react";
import { createRoot } from "react-dom/client";
import { House, Search, Bookmark, Download, ListChecks } from "lucide-react";
import Login from "./sera/login";
import Button from "./sera/button";
import {
  Navbar,
  NavbarContent,
  NavbarBrand,
  NavbarNav,
  NavbarLink,
} from "./sera/navbar";
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
} from "./sera/dropdown";
import { Dock, DockItem } from "./sera/dock";
import {
  Loading,
  Message,
  Name,
  Field,
  NewPassword,
  fields,
  Account,
} from "./ui";

import { Sites } from "./sites";
import { Users } from "./users";
import { Find, Listing } from "./workspace";
import { lazy, Suspense } from "react";
const Connections = lazy(() =>
  import("./connections").then((m) => ({ default: m.Connections })),
);
const Media = lazy(() => import("./media"));
const Watches = lazy(() =>
  import("./maintenance").then((m) => ({ default: m.Watches })),
);
const Cleanup = lazy(() =>
  import("./maintenance").then((m) => ({ default: m.Cleanup })),
);
const SeedIssues = lazy(() => import("./seed-issues"));
const Reclaim = lazy(() =>
  import("./maintenance").then((m) => ({ default: m.Reclaim })),
);
const Refill = lazy(() =>
  import("./maintenance").then((m) => ({ default: m.Refill })),
);
import { Tasks } from "./tasks";
import { api, identify, useJob, type User } from "./client";
import "./style.css";
const route = location.pathname;
function Auth({ setup }: { setup: boolean }) {
  const job = useJob(),
    activate = route === "/activate";
  const [done, set] = useState(false);
  return (
    <main className="auth">
      <div className="wordmark">Cola</div>
      {done ? (
        <>
          <h1>{setup ? "管理员已创建" : "密码已设置"}</h1>
          <Button asChild data-variant="default">
            <a href="/login">返回登录</a>
          </Button>
        </>
      ) : setup || activate ? (
        <>
          <h1>{setup ? "设置首位管理员" : "激活账号或重置密码"}</h1>
          <form
            onSubmit={(e) => {
              e.preventDefault();
              const { confirm, ...values } = fields(e.currentTarget);
              void job.run(async () => {
                if (values.password !== confirm)
                  throw Error("两次密码不一致，请重新确认");
                await api(
                  setup ? "/bootstrap/claim" : "/activations/redeem",
                  "POST",
                  values,
                );
                set(true);
              });
            }}
          >
            <Field
              label={setup ? "初始化凭据" : "一次性凭据"}
              name="code"
              type="password"
              autoComplete="off"
              required
              minLength={24}
              maxLength={128}
              hint={
                setup
                  ? "从新版服务的 .runtime/setup-code 文件读取。"
                  : "凭据由管理员签发，30 分钟内有效。"
              }
            />
            {setup && <Name />}
            <NewPassword />
            <Message text={job.error} />
            <Button loading={job.busy}>
              {setup ? "创建管理员" : "设置密码"}
            </Button>
          </form>
          {!setup && (
            <Button variant="link" asChild>
              <a href="/login">返回登录</a>
            </Button>
          )}
        </>
      ) : (
        <>
          <Login
            variant="plain"
            title="登录 Cola"
            icon={null}
            description={null}
            providers={[]}
            forgotHref=""
            signupHref=""
            showRemember
            submitLabel="登录"
            error={job.error}
            onSubmit={(v) =>
              job.run(async () => {
                await api("/sessions", "POST", v);
                location.replace("/home");
              })
            }
          />
          <Button variant="link" asChild>
            <a href="/activate">激活账号或重置密码</a>
          </Button>
        </>
      )}
    </main>
  );
}
const menu = [
  ["/home", "首页", House],
  ["/search", "找资源", Search],
  ["/subscriptions", "我的订阅", Bookmark],
  ["/records", "下载记录", Download],
  ["/tasks/me", "任务中心", ListChecks],
] as const;
function Shell({ me }: { me: User }) {
  const admin = me.role === "admin",
    job = useJob();
  if (me.rehearsal)
    return (
      <main className="content">
        <div className="heading">
          <strong>旧库迁移演练 · 只读</strong>
          <div className="line">
            {admin && (
              <Button asChild variant="outline">
                <a href="/admin/seed-issues">异常做种</a>
              </Button>
            )}
            <Button asChild variant="outline">
              <a
                href={
                  route === "/subscriptions" ? "/records" : "/subscriptions"
                }
              >
                {route === "/subscriptions" ? "下载记录" : "我的订阅"}
              </a>
            </Button>
            <Button
              variant="ghost"
              loading={job.busy}
              onClick={() =>
                void job.run(async () => {
                  await api("/sessions/current", "DELETE");
                  location.replace("/login");
                })
              }
            >
              退出登录
            </Button>
          </div>
        </div>
        <Message text={job.error} />
        {admin && route === "/admin/seed-issues" ? (
          <Suspense fallback={<Loading>正在加载…</Loading>}>
            <SeedIssues />
          </Suspense>
        ) : (
          <Listing rehearsal subscriptions={route === "/subscriptions"} />
        )}
      </main>
    );
  return (
    <>
      <Navbar>
        <NavbarContent>
          <NavbarBrand className="wordmark" href="/home">
            Cola
          </NavbarBrand>
          <NavbarNav className="desk">
            {menu.map(([path, name]) => (
              <NavbarLink
                variant="underline"
                key={path}
                href={path}
                active={
                  route === path ||
                  (route === "/watches" && path === "/subscriptions") ||
                  (route === "/cleanup" && path === "/records") ||
                  (route === "/tasks/system" && path === "/tasks/me")
                }
              >
                {name}
              </NavbarLink>
            ))}
          </NavbarNav>
          <div className="ml-auto nav-tools">
            {admin && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="ghost"
                    className="account"
                    aria-label="系统管理"
                  >
                    系统管理 ▾
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="system-menu">
                  {[
                    ["/admin/sites", "站点管理"],
                    ["/admin/connections", "下载器与目录"],
                    ["/admin/users", "用户管理"],
                    ["/admin/notifications", "系统通知"],
                    ["/tasks/system?view=plans", "自动签到"],
                    ["/tasks/system?view=calendar", "执行日历"],
                    ["/admin/refill", "自动补种"],
                    ["/admin/seed-issues", "异常做种"],
                    ["/admin/scrape", "媒体刮削"],
                    ["/admin/reclaim", "共享资源回收"],
                  ].map(([path, label]) => (
                    <DropdownMenuItem
                      key={path}
                      onSelect={() => location.assign(path)}
                    >
                      {label}
                    </DropdownMenuItem>
                  ))}
                </DropdownMenuContent>
              </DropdownMenu>
            )}
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  className="account"
                  variant="ghost"
                  aria-label="账号菜单"
                >
                  <span className="user-name">{me.display || me.username}</span>{" "}
                  ▾
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end">
                <DropdownMenuItem onSelect={() => location.assign("/account")}>
                  我的账号
                </DropdownMenuItem>
                <DropdownMenuItem onSelect={() => location.assign("/metadata")}>
                  影视资料
                </DropdownMenuItem>
                <DropdownMenuItem
                  onSelect={() => location.assign("/subtitles")}
                >
                  字幕管理
                </DropdownMenuItem>
                <DropdownMenuItem
                  onSelect={() => location.assign("/notifications")}
                >
                  消息通知
                </DropdownMenuItem>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                  onSelect={() =>
                    void job.run(async () => {
                      await api("/sessions/current", "DELETE");
                      location.replace("/login");
                    })
                  }
                >
                  退出登录
                </DropdownMenuItem>
              </DropdownMenuContent>
            </DropdownMenu>
          </div>
        </NavbarContent>
      </Navbar>
      <main className="content">
        <Message text={job.error} />
        <Suspense fallback={<Loading>正在加载…</Loading>}>
          {[
            "/subtitles",
            "/metadata",
            "/notifications",
            "/admin/scrape",
            "/admin/notifications",
          ].includes(route) ? (
            route.startsWith("/admin/") && !admin ? (
              <Message text="需要管理员权限" />
            ) : (
              <Media route={route} />
            )
          ) : route === "/watches" ? (
            <Watches />
          ) : route === "/cleanup" ? (
            <Cleanup />
          ) : route === "/admin/seed-issues" ? (
            admin ? (
              <SeedIssues />
            ) : (
              <Message text="需要管理员权限" />
            )
          ) : route === "/admin/reclaim" ? (
            admin ? (
              <Reclaim />
            ) : (
              <Message text="需要管理员权限" />
            )
          ) : route === "/admin/refill" ? (
            admin ? (
              <Refill />
            ) : (
              <Message text="需要管理员权限" />
            )
          ) : route === "/admin/connections" ? (
            admin ? (
              <Connections />
            ) : (
              <Message text="需要管理员权限" />
            )
          ) : route === "/admin/sites" ? (
            admin ? (
              <Sites />
            ) : (
              <Message text="需要管理员权限" />
            )
          ) : route === "/admin/users" ? (
            admin ? (
              <Users me={me} />
            ) : (
              <Message text="需要管理员权限" />
            )
          ) : route === "/account" ? (
            <Account user={me} />
          ) : route === "/search" ? (
            <Find />
          ) : route.startsWith("/tasks/") ? (
            <Tasks admin={admin} />
          ) : (
            <Listing
              home={route === "/home"}
              subscriptions={route === "/subscriptions"}
            />
          )}
        </Suspense>
      </main>
      <Dock
        aria-label="主导航"
        className="mobile"
        variant="minimal"
        size={52}
        gap={0}
        magnification={1}
      >
        {menu.map(([path, name, Icon]) => (
          <DockItem
            key={path}
            label={name}
            href={path}
            active={
              path === route ||
              (route === "/watches" && path === "/subscriptions") ||
              (route === "/cleanup" && path === "/records") ||
              (route === "/tasks/system" && path === "/tasks/me")
            }
          >
            <Icon size={19} />
            {name}
          </DockItem>
        ))}
      </Dock>
    </>
  );
}
function App() {
  const [view, set] = useState<"loading" | "setup" | "login" | User>("loading");
  const [error, fail] = useState("");
  useEffect(() => {
    async function start() {
      const { needsSetup } = await api<{ needsSetup: boolean }>(
        "/bootstrap/status",
      );
      if (needsSetup) {
        history.replaceState(null, "", "/setup");
        set("setup");
        return;
      }
      if (route === "/activate" || route === "/login") {
        set("login");
        return;
      }
      if (route === "/" || route === "/setup") {
        location.replace("/home");
        return;
      }
      const me = await api<User>("/me");
      identify(me.id);
      set(me);
    }
    start().catch((e) => {
      if (e.message === "请重新登录") location.replace("/login");
      else fail(e.message);
    });
  }, []);
  if (error)
    return (
      <main className="auth">
        <h1>Cola 无法启动</h1>
        <Message text={error} />
        <Button onClick={() => location.reload()}>重试</Button>
      </main>
    );
  if (view === "loading")
    return (
      <main className="auth">
        <Loading>正在连接本地服务…</Loading>
      </main>
    );
  return typeof view === "string" ? (
    <Auth setup={view === "setup"} />
  ) : (
    <Shell me={view} />
  );
}
window.addEventListener("pageshow", (e) => {
  if (e.persisted) location.reload();
});
createRoot(document.getElementById("root")!).render(
  <>
    <App />
    <Toaster position="top-center" />
  </>,
);
