import { useEffect, useState } from "react";
export interface User {
  rehearsal?: boolean;
  id: string;
  username: string;
  display: string;
  role: "admin" | "member";
  status: "pending" | "active" | "disabled" | "deleted";
  created: number;
  last_login: number | null;
  revision: number;
}
export interface Page<T> {
  items: T[];
  total: number;
  nextPage: number | null;
}
const channel =
  typeof BroadcastChannel !== "undefined"
    ? new BroadcastChannel("cola2-session")
    : null;
channel?.addEventListener("message", () => {
  document.getElementById("root")?.replaceChildren();
  location.replace("/login");
});
let identity = "";
export function identify(id: string) {
  identity = id;
}

export async function api<T = unknown>(
  path: string,
  method = "GET",
  data?: unknown,
  headers: Record<string, string> = {},
): Promise<T> {
  const response = await fetch("/api/v2" + path, {
    method,
    cache: "no-store",
    headers: {
      "Content-Type": "application/json",
      "X-Cola-Request": "v2",
      ...(identity ? { "X-Cola-Actor": identity } : {}),
      ...headers,
    },
    body: data === undefined ? undefined : JSON.stringify(data),
  }).catch(() => {
    throw Error("无法连接本地服务，请恢复连接后核对结果");
  });
  const value = await response.json();
  if (!response.ok) {
    if (response.status === 401 && identity) location.replace("/login");
    throw Error(value.message || "服务暂不可用");
  }
  if (
    path === "/sessions" ||
    path === "/sessions/current" ||
    path === "/me/password"
  )
    channel?.postMessage("changed");
  return value;
}

export function useJob() {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function run(fn: () => Promise<void>) {
    if (busy) return;
    setError("");
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      setError(e instanceof Error ? e.message : "无法读取数据");
    } finally {
      setBusy(false);
    }
  }
  return { error, busy, run, setError };
}

export function useRead<T>(path: string) {
  const [state, set] = useState<{ data?: T; error?: string; path: string }>({
    path,
  });
  const [version, reload] = useState(0);
  useEffect(() => {
    let live = true;
    api<T>(path).then(
      (data) => {
        if (live) set({ data, path });
      },
      (err) => {
        if (live) set({ error: err.message, path });
      },
    );
    return () => {
      live = false;
    };
  }, [path, version]);
  return {
    ...(state.path === path ? state : {}),
    refresh: () => reload((x) => x + 1),
  };
}
export function percent(value: number) {
  if (value === 1) return "100%";
  if (value > 0 && value < 0.0001) return "<0.01%";
  return Math.floor(value * 10000) / 100 + "%";
}
export function date(t: number | null) {
  return t
    ? new Date(t * 1000).toLocaleString("zh-CN", {
        dateStyle: "short",
        timeStyle: "short",
      })
    : "尚未登录";
}
