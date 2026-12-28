/**
 * Project Phoenix — API client
 * Typed REST client for the self-healing FastAPI backend.
 */

const BACKEND_URL = import.meta.env.VITE_BACKEND_URL ?? "http://localhost:8000";

const TOKEN_KEY = "phoenix_token";

// ─────────────────────────────────────────────
//  Types
// ─────────────────────────────────────────────
export type TargetKind = "http" | "container";

export interface Target {
  name: string;
  kind: TargetKind;
  url: string | null;
  container: string | null;
  timeout_seconds: number;
  unhealthy_after: number;
  max_restarts: number;
  last_status: string | null;
  last_detail: string | null;
  last_checked: string | null;
  restarts: number;
  cpu_threshold?: number;
  mem_threshold?: number;
  latency_sigma?: number;
  driver?: string;
  max_replicas?: number;
  muted?: boolean;
  depends_on?: string[];
}

export interface NewTarget {
  name: string;
  kind: TargetKind;
  url?: string;
  container?: string;
  timeout_seconds?: number;
  unhealthy_after?: number;
  max_restarts?: number;
  cpu_threshold?: number;
  mem_threshold?: number;
  latency_sigma?: number;
  driver?: string;
  max_replicas?: number;
  muted?: boolean;
  depends_on?: string[];
}

export interface Incident {
  id: string;
  target: string;
  failure: string;
  detail: string;
  action: string;
  outcome: string;
  result_detail: string;
  timestamp: string;
  recovery_time_ms?: number | null;
}

export interface StatEntry {
  attempts: number;
  successes: number;
}

export type StatsMap = Record<string, StatEntry>;

export interface Webhook {
  name: string;
  url: string;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

// ─────────────────────────────────────────────
//  Token storage
// ─────────────────────────────────────────────
export function getToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string): void {
  localStorage.setItem(TOKEN_KEY, token);
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
}

// ─────────────────────────────────────────────
//  Fetch helpers
// ─────────────────────────────────────────────
export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
    this.name = "ApiError";
  }
}

async function authFetch<T>(path: string, opts: RequestInit = {}): Promise<T> {
  const token = getToken();
  const headers = new Headers(opts.headers);
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (opts.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }

  const res = await fetch(`${BACKEND_URL}${path}`, { ...opts, headers });
  if (!res.ok) {
    // a 401 means the stored token is gone or stale — drop it so the UI falls back to login
    if (res.status === 401) clearToken();
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body?.detail ?? detail;
    } catch { /* non-json error body */ }
    throw new ApiError(res.status, detail);
  }
  if (res.status === 204) return undefined as T;
  return res.json() as Promise<T>;
}

// ─────────────────────────────────────────────
//  Auth
// ─────────────────────────────────────────────
export async function login(username: string, password: string): Promise<TokenResponse> {
  // the backend takes creds as query params, not a json body
  const qs = new URLSearchParams({ username, password });
  const res = await fetch(`${BACKEND_URL}/auth/token?${qs}`, { method: "POST" });
  if (!res.ok) {
    if (res.status === 401) throw new ApiError(401, "Invalid username or password");
    throw new ApiError(res.status, `Login failed (${res.status})`);
  }
  const data = (await res.json()) as TokenResponse;
  setToken(data.access_token);
  return data;
}

// ─────────────────────────────────────────────
//  Self-healing
// ─────────────────────────────────────────────
export function getTargets() {
  return authFetch<{ targets: Target[]; count: number }>("/healing/targets");
}

export function addTarget(target: NewTarget) {
  return authFetch<{ status: string; target: Target }>("/healing/targets", {
    method: "POST",
    body: JSON.stringify(target),
  });
}

export function deleteTarget(name: string) {
  return authFetch<{ status: string; name: string }>(
    `/healing/targets/${encodeURIComponent(name)}`,
    { method: "DELETE" }
  );
}

export function runCycle() {
  return authFetch<{ incidents: Incident[]; count: number }>("/healing/run", {
    method: "POST",
  });
}

export function getIncidents(limit = 100) {
  return authFetch<{ incidents: Incident[]; count: number }>(
    `/healing/incidents?limit=${limit}`
  );
}

export function getStats() {
  return authFetch<{ stats: StatsMap; mttr_ms: Record<string, number> }>("/healing/stats");
}

export function muteTarget(name: string) {
  return authFetch<{ status: string; name: string }>(
    `/healing/targets/${encodeURIComponent(name)}/mute`,
    { method: "POST" }
  );
}

export function unmuteTarget(name: string) {
  return authFetch<{ status: string; name: string }>(
    `/healing/targets/${encodeURIComponent(name)}/unmute`,
    { method: "POST" }
  );
}

// ─────────────────────────────────────────────
//  Webhooks
// ─────────────────────────────────────────────
export function getWebhooks() {
  return authFetch<{ webhooks: Webhook[]; count: number }>("/healing/webhooks");
}

export function addWebhook(hook: Webhook) {
  return authFetch<{ status: string; name: string }>("/healing/webhooks", {
    method: "POST",
    body: JSON.stringify(hook),
  });
}

export function deleteWebhook(name: string) {
  return authFetch<{ status: string; name: string }>(
    `/healing/webhooks/${encodeURIComponent(name)}`,
    { method: "DELETE" }
  );
}

export function getHealth() {
  // no auth required
  return fetch(`${BACKEND_URL}/health`).then((r) => {
    if (!r.ok) throw new ApiError(r.status, "health check failed");
    return r.json() as Promise<Record<string, unknown>>;
  });
}
