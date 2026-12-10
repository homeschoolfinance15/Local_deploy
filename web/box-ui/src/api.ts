// Typed client for boxd's /api/ui. Every request carries X-Box-UI: 1 (boxd's CSRF check).

export type Flags = { chat: boolean; training_data: boolean } & Record<string, boolean>;
export type BoxInfo = { box_name: string; version: string; dev: boolean; chat_port: number; flags: Flags };
export type Health = {
  status: string;
  version: string;
  engine: { ok: true; version: string } | { ok: false; error: string };
};
export type Role = "admin" | "user";
/** The installed release and its notes, from box-manager (SPEC §11.4). */
export type WhatsNew = { release: string | null; notes: string; updated_at: string | null; unseen: boolean };
export type Me = { id: number; email: string; role: Role; must_change_password: boolean };
export type User = Me & { created_at: string; group_ids: number[] };

// ── Assistants and groups (SPEC §13.2) ──────────────────────────────────
export type Group = {
  id: number;
  name: string;
  description: string;
  builtin: boolean;
  member_ids: number[];
  created_at: string;
};
/** An assistant's model settings; null = the model's default. */
export type ModelSettings = { temperature: number | null; top_p: number | null; max_tokens: number | null };
export const NO_MODEL_SETTINGS: ModelSettings = { temperature: null, top_p: null, max_tokens: null };
/** Last 30 days for one assistant; ``days`` = calls per day, today last. */
export type Usage = { calls: number; errors: number; people: number; last_used: string | null; days: number[] };
export type UsageByItem = Record<string, Usage>;
export type AssistantInput = {
  name: string;
  slug: string;
  base_model: string;
  instructions: string;
  welcome: string;
  starters: string[];
  group_ids: number[];
  /** Chat (Open WebUI) knowledge collections it answers from, by id. */
  collections: string[];
  enabled: boolean;
  model_settings: ModelSettings;
};
export type Assistant = AssistantInput & { id: number; created_at: string; updated_at: string };
/** A document collection in Chat, for the Documents picker. */
export type Collection = { id: string; name: string; description: string; owner: string | null; files: number | null };
export type Collections = { collections: Collection[]; error: string | null };
export type BaseModels = { models: { name: string; label: string }[]; error: string | null };
/** An add-on this person may open (SPEC §19.2): a tile on Home, opened on its own port. */
export type AddonTile = {
  id: string;
  name: string;
  summary: string;
  port: number;
  has_icon: boolean;
  running: boolean;
  preview: boolean;
};
export type MyItems = {
  assistants: { slug: string; name: string; welcome: string; preview: boolean }[];
  plain_chat: boolean;
  addons: AddonTile[];
};
/** An installed add-on, for the admins' Add-ons page. */
export type Addon = {
  id: string;
  name: string;
  version: string;
  summary: string;
  has_icon: boolean;
  port: number | null;
  source: "cc" | "local";
  status: "installing" | "updating" | "running" | "failed" | "stopped";
  status_message: string;
  enabled: boolean;
  group_ids: number[];
  services: Record<string, string>;
  installed_at: string;
  updated_at: string;
};

export type AppRow = {
  id: number;
  name: string;
  preset: string;
  key_prefix: string;
  recording: boolean;
  retention_days: number | null;
  disabled: boolean;
  builtin: boolean;
  created_at: string;
};

export type Category = "chat" | "embed";
export type Fit = "fits" | "tight" | "wont_fit";
export type CatalogCard = {
  ref: string;
  name: string;
  category: Category;
  summary: string;
  size_bytes: number;
  min_memory_bytes: number;
  context_tokens: number;
  languages: string[];
  license: string;
  speed: number;
  quality: number;
  fit: Fit;
  fit_reason: string;
  installed: boolean;
};
export type InstalledModel = {
  name: string;
  size_bytes: number;
  category: Category;
  verified: boolean;
  display_name: string;
  running: boolean;
  default_for: string[];
};
export type DefaultSlot = {
  category: Category;
  alias: string;
  model: string | null;
  suggested: string | null;
};
export type MemoryBar = {
  kind: "gpu" | "unified" | "system";
  total_bytes: number;
  budget_bytes: number;
  models: { name: string; bytes: number; default_for: string[] }[];
  other_bytes: number;
};
export type Hardware = {
  os: string;
  os_version: string;
  arch: string;
  accelerator: string;
  cpu_model: string;
  cpu_cores: number;
  ram_bytes: number;
  gpu_names: string[];
  vram_bytes: number;
  unified_memory: boolean;
  disk_total_bytes: number;
  disk_free_bytes: number;
};
export type ModelPolicy = "default_only" | "any_installed";
export type ModelsOverview = {
  engine: { ok: boolean; error: string | null };
  policy: ModelPolicy;
  hardware: Hardware & { model_memory_bytes: number; dedicated_gpu: boolean };
  defaults: DefaultSlot[];
  installed: InstalledModel[];
  catalog: CatalogCard[];
  catalog_version: string;
  memory: MemoryBar;
};
export type Job = {
  id: string;
  kind: "install" | "upload";
  ref: string;
  category: Category | null;
  status: "running" | "done" | "failed" | "cancelled";
  phase: string;
  completed: number;
  total: number;
  progress: number | null;
  error: string | null;
  became_default: string | null;
  started_at: number;
  finished_at: number | null;
};
export type CommandCenterStatus = {
  configured: boolean;
  url: string | null;
  enrolled: boolean;
  device_id: string | null;
  revoked: boolean;
  assigned: boolean | null;
  client_name: string | null;
  config_version: number | null;
  last_config_at: string | null;
  last_heartbeat_at: string | null;
  last_error: string | null;
  health_sharing: boolean;
};
export type BoxDetails = {
  box_name: string;
  version: string;
  engine: { name: string; version: string | null; error?: string };
  hardware: Hardware;
  catalog_version: string;
  command_center: CommandCenterStatus;
};
export type BoxSettings = { model_policy: ModelPolicy; metrics_enabled: boolean };

// ── Training data (traces) ─────────────────────────────────────────────────
export type TraceFilter = {
  app_id?: number;
  model?: string;
  agent?: string;
  since?: number;
  until?: number;
  tag?: string;
  rating?: "good" | "bad" | "unrated" | "reviewed";
  background?: "exclude" | "include" | "only";
  q?: string;
};
export type TreeApp = {
  app_id: number;
  app_name: string;
  preset: string | null;
  sessions: number;
  models: {
    model: string;
    sessions: number;
    last_at: number;
    embedding_calls: number;
    agents: { agent: string; sessions: number }[];
  }[];
};
export type TraceStats = { sessions: number; calls: number; good: number; bad: number; reviewed: number };
export type TraceSession = {
  id: string;
  app_id: number;
  external_id: string | null;
  agent: string | null;
  end_user: string | null;
  model: string;
  tags: string[];
  preview: string;
  started_at: number;
  last_at: number;
  call_count: number;
  background: boolean;
  rating: 1 | -1 | null;
};
export type ChatMessage = {
  role: string;
  content?: unknown;
  name?: string;
  reasoning?: string;
  tool_call_id?: string;
  tool_calls?: { id?: string; type?: string; function: { name: string; arguments: string } }[];
};
/** A stored request/response body that was too large: boxd keeps only a preview. */
export type TruncatedBody = { _box_truncated: true; bytes: number; preview: string };
export function isTruncated(body: unknown): body is TruncatedBody {
  return !!body && typeof body === "object" && (body as { _box_truncated?: unknown })._box_truncated === true;
}

export type TraceCall = {
  id: string;
  parent_id: string | null;
  kind: "chat" | "background" | "completion" | "embedding";
  alias: string;
  model: string;
  started_at: number;
  latency_ms: number;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  status: "ok" | "error" | "aborted";
  error: string | null;
  // Either the recorded JSON body or a TruncatedBody (check with isTruncated). Recorded
  // bodies come from apps, so treat their insides as untrusted shapes when rendering.
  request: Record<string, any>;
  response: Record<string, any> | null;
  correction: ChatMessage | null;
  rating: 1 | -1 | null;
};
/** One page of a session: `calls` holds calls_offset .. calls_offset + calls.length of calls_total. */
export type SessionDetail = TraceSession & {
  app_name: string;
  calls: TraceCall[];
  calls_total: number;
  calls_offset: number;
};

export function filterQuery(f: TraceFilter, extra: Record<string, string | number | undefined> = {}): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries({ ...f, ...extra })) {
    if (v !== undefined && v !== null && v !== "") q.set(k, String(v));
  }
  const s = q.toString();
  return s ? `?${s}` : "";
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

// A 401 from any call (other than logging in) means the session ended: the App
// subscribes and goes back to the login screen, which also stops page polling.
const unauthorizedListeners = new Set<() => void>();
export function onUnauthorized(listener: () => void): () => void {
  unauthorizedListeners.add(listener);
  return () => void unauthorizedListeners.delete(listener);
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { "X-Box-UI": "1" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
  });
  if (!res.ok) {
    let message = `${res.status} ${res.statusText}`;
    try {
      const data = await res.json();
      if (typeof data.detail === "string") message = data.detail;
      else if (Array.isArray(data.detail))
        message = data.detail.map((d: { msg: string }) => d.msg).join("; ");
    } catch {
      // not JSON: keep the status text
    }
    if (res.status === 401 && path !== "/api/ui/login") unauthorizedListeners.forEach((l) => l());
    throw new ApiError(res.status, message);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

/** Sends a GGUF file as the raw body (XHR, for upload progress). ``abort`` stops it. */
export function uploadModel(
  file: File,
  name: string,
  onProgress: (sent: number, total: number) => void,
): { done: Promise<Job>; abort: () => void } {
  const xhr = new XMLHttpRequest();
  const done = new Promise<Job>((resolve, reject) => {
    xhr.open("PUT", `/api/ui/models/upload?name=${encodeURIComponent(name)}`);
    xhr.setRequestHeader("X-Box-UI", "1");
    xhr.setRequestHeader("Content-Type", "application/octet-stream");
    xhr.upload.onprogress = (e) => onProgress(e.loaded, e.total || file.size);
    xhr.onload = () => {
      let data: any = null;
      try {
        data = JSON.parse(xhr.responseText);
      } catch {
        // not JSON
      }
      if (xhr.status >= 200 && xhr.status < 300) return resolve(data as Job);
      if (xhr.status === 401) unauthorizedListeners.forEach((l) => l());
      const detail = data?.detail;
      reject(new ApiError(xhr.status, typeof detail === "string" ? detail : `${xhr.status} ${xhr.statusText}`));
    };
    xhr.onerror = () => reject(new ApiError(0, "The upload failed: the connection to the box was lost."));
    xhr.onabort = () => reject(new ApiError(0, "Upload cancelled."));
    xhr.send(file);
  });
  return { done, abort: () => xhr.abort() };
}

const get = <T>(path: string) => request<T>("GET", path);
const post = <T>(path: string, body: unknown = {}) => request<T>("POST", path, body);
const patch = <T>(path: string, body: unknown) => request<T>("PATCH", path, body);
const put = <T>(path: string, body: unknown) => request<T>("PUT", path, body);
const del = <T>(path: string) => request<T>("DELETE", path);

export type ComponentStatus = { state: "ok" | "not_set_up" | "failed" | "off"; detail: string };
export type AccessStatus =
  | { available: false; error: string }
  | {
      available: true;
      version: string;
      install_result: string | null;
      tunnel: "connected" | "off" | "not_set_up" | "unknown";
      tailscale_ip: string | null;
      tailscale_name: string | null;
      support_access: "granted" | "revoked" | "unknown";
      support_key_available: boolean;
      components: Record<string, ComponentStatus>;
      services: Record<string, string>;
      ssh_command: string;
    };
export type SupportSession = {
  user: string;
  from_ip: string;
  started_at: string;
  ended_at: string | null;
  commands: string[];
};

export const api = {
  info: () => get<BoxInfo>("/api/ui/info"),
  health: () => get<Health>("/healthz"),

  me: () => get<Me>("/api/ui/me"),
  login: (email: string, password: string) => post<Me>("/api/ui/login", { email, password }),
  logout: () => post<{ ok: boolean }>("/api/ui/logout"),
  changePassword: (current_password: string, new_password: string) =>
    post<Me>("/api/ui/password", { current_password, new_password }),

  apps: () => get<AppRow[]>("/api/ui/apps"),
  createApp: (name: string, preset: string) =>
    post<{ app: AppRow; key: string }>("/api/ui/apps", { name, preset }),
  updateApp: (
    id: number,
    change: { name?: string; disabled?: boolean; recording?: boolean; retention_days?: number | null },
  ) => patch<AppRow>(`/api/ui/apps/${id}`, change),

  traceTree: (f: TraceFilter) => get<TreeApp[]>(`/api/ui/traces/tree${filterQuery(f)}`),
  traceStats: (f: TraceFilter) => get<TraceStats>(`/api/ui/traces/stats${filterQuery(f)}`),
  traceTags: () => get<string[]>("/api/ui/traces/tags"),
  traceSessions: (f: TraceFilter, cursor?: string) =>
    get<{ sessions: TraceSession[]; next_cursor: string | null }>(
      `/api/ui/traces/sessions${filterQuery(f, { cursor })}`,
    ),
  traceSession: (id: string, offset = 0, limit = 50) =>
    get<SessionDetail>(
      `/api/ui/traces/sessions/${encodeURIComponent(id)}?offset=${offset}&limit=${limit}`,
    ),
  updateTraceSession: (id: string, change: { rating?: 1 | -1 | null; tags?: string[] }) =>
    patch<TraceSession>(`/api/ui/traces/sessions/${encodeURIComponent(id)}`, change),
  deleteTraceSession: (id: string) => del<void>(`/api/ui/traces/sessions/${encodeURIComponent(id)}`),
  correct: (callId: string, correction: { content: string; tool_calls?: ChatMessage["tool_calls"] }) =>
    put<{ ok: boolean; correction: ChatMessage }>(
      `/api/ui/traces/calls/${encodeURIComponent(callId)}/correction`,
      correction,
    ),
  removeCorrection: (callId: string) => del<void>(`/api/ui/traces/calls/${encodeURIComponent(callId)}/correction`),
  exportUrl: (f: TraceFilter, format: "finetune" | "raw") =>
    `/api/ui/traces/export${filterQuery(f, { format })}`,

  models: () => get<ModelsOverview>("/api/ui/models"),
  install: (ref: string, force = false) => post<Job>("/api/ui/models/install", { ref, force }),
  setDefault: (category: Category, model: string) =>
    post<{ alias: string; model: string; loaded: boolean; warning: string | null }>(
      "/api/ui/models/default",
      { category, model },
    ),
  removeModel: (name: string) =>
    del<{ removed: string }>(`/api/ui/models/${name.split("/").map(encodeURIComponent).join("/")}`),
  jobs: () => get<Job[]>("/api/ui/jobs"),
  cancelJob: (id: string) => del<Job>(`/api/ui/jobs/${encodeURIComponent(id)}`),

  users: () => get<User[]>("/api/ui/users"),
  addUser: (email: string, role: Role, group_ids?: number[]) =>
    post<{ user: User; temp_password: string }>("/api/ui/users", { email, role, group_ids }),
  setRole: (id: number, role: Role) => patch<User>(`/api/ui/users/${id}`, { role }),
  setUserGroups: (id: number, group_ids: number[]) => patch<User>(`/api/ui/users/${id}`, { group_ids }),

  groups: () => get<Group[]>("/api/ui/groups"),
  addGroup: (g: { name: string; description: string; member_ids: number[] }) =>
    post<Group>("/api/ui/groups", g),
  updateGroup: (id: number, change: { name?: string; description?: string; member_ids?: number[] }) =>
    patch<Group>(`/api/ui/groups/${id}`, change),
  deleteGroup: (id: number) => del<{ deleted: string }>(`/api/ui/groups/${id}`),

  assistants: () => get<Assistant[]>("/api/ui/assistants"),
  baseModels: () => get<BaseModels>("/api/ui/assistants/base-models"),
  collections: () => get<Collections>("/api/ui/assistants/collections"),
  usage: () => get<UsageByItem>("/api/ui/usage/assistant"),
  addAssistant: (a: AssistantInput) => post<Assistant>("/api/ui/assistants", a),
  updateAssistant: (id: number, a: AssistantInput) => put<Assistant>(`/api/ui/assistants/${id}`, a),
  deleteAssistant: (id: number) => del<{ deleted: string }>(`/api/ui/assistants/${id}`),

  my: () => get<MyItems>("/api/ui/my"),

  addons: () => get<Addon[]>("/api/ui/addons"),
  setAddonGroups: (id: string, group_ids: number[]) => put<Addon>(`/api/ui/addons/${id}/groups`, { group_ids }),
  addonLogs: (id: string, lines = 200) =>
    get<{ services: Record<string, string> }>(`/api/ui/addons/${id}/logs?lines=${lines}`),
  restartAddon: (id: string) => post<{ ok: boolean; message: string }>(`/api/ui/addons/${id}/restart`),
  setAddonEnabled: (id: string, on: boolean) =>
    put<{ ok: boolean; message: string }>(`/api/ui/addons/${id}/enabled`, { on }),
  resetPassword: (id: number) =>
    post<{ user: User; temp_password: string }>(`/api/ui/users/${id}/reset-password`),
  deleteUser: (id: number) => del<{ deleted: string }>(`/api/ui/users/${id}`),
  settings: () => get<BoxSettings>("/api/ui/settings"),
  updateSettings: (change: Partial<BoxSettings>) => patch<BoxSettings>("/api/ui/settings", change),
  box: () => get<BoxDetails>("/api/ui/box"),

  access: () => get<AccessStatus>("/api/ui/access"),
  supportAccess: (action: "grant" | "revoke") =>
    post<{ ok: boolean; message: string }>("/api/ui/access/support", { action }),
  tunnel: (action: "connect" | "disconnect") =>
    post<{ ok: boolean; message: string }>("/api/ui/access/tunnel", { action }),
  setSshPassword: (password: string) =>
    post<{ ok: boolean; message: string }>("/api/ui/access/ssh-password", { password }),
  supportSessions: () => get<{ sessions: SupportSession[] }>("/api/ui/access/sessions"),

  whatsNew: () => get<WhatsNew>("/api/ui/whats-new"),
  whatsNewSeen: () => post<{ ok: boolean }>("/api/ui/whats-new/seen"),
};

/** Chat (Open WebUI), optionally with a model (an assistant) selected for a new chat. */
export function chatUrl(info: BoxInfo, model?: string): string {
  const base = `${window.location.protocol}//${window.location.hostname}:${info.chat_port}/`;
  return model ? `${base}?models=${encodeURIComponent(model)}` : base;
}

/** An add-on opens on its own port of the box, behind the box login (SPEC §19.2). */
export function addonUrl(port: number): string {
  return `${window.location.protocol}//${window.location.hostname}:${port}/`;
}

export function addonIconUrl(id: string): string {
  return `/api/ui/addons/${encodeURIComponent(id)}/icon`;
}
