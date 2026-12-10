// Typed client for cc-api's /api. Every request carries X-CC-UI: 1 (the CSRF check).

export type Operator = {
  id: number;
  email: string;
  name: string;
  must_change_password: boolean;
  totp_enabled: boolean;
};
export type OperatorRow = Operator & { disabled: boolean; last_login_at: string | null };

export type Client = {
  id: number;
  name: string;
  slug: string;
  contact_name: string;
  contact_email: string;
  notes: string;
  flags: Record<string, boolean>;
  created_at: string;
  box_count?: number;
};

export type Status = "pending" | "installing" | "ready" | "failed" | "unassigned" | "revoked";
export type Connection = "online" | "reporting_off" | "offline" | "never";
export type Alert = { level: "warning" | "error"; code: string; message: string };
export type MachineType = "custom_pc" | "dgx_spark" | "mac";
export type Category = "chat" | "embed";
export type Fit = "fits" | "tight" | "wont_fit";

export type Summary = {
  cpu_percent: number | null;
  ram_percent: number | null;
  disk_percent: number | null;
  gpu_percent: number | null;
  vram_percent: number | null;
  default_models: Record<string, string>;
  loaded_models: string[];
  requests: { window_s?: number; count?: number; errors?: number; p50_ms?: number | null; p95_ms?: number | null };
  tunnel: string;
  support_access: string;
  lan_ip: string | null;
  uptime_s: number | null;
  trace_storage_bytes: number | null;
};

export type BoxRow = {
  id: number;
  device_id: string;
  name: string | null;
  client: { id: number; name: string } | null;
  machine_type: MachineType;
  status: Status;
  install_result: string | null;
  connection: Connection;
  metrics_enabled: boolean | null;
  last_seen_at: string | null;
  last_heartbeat_at: string | null;
  versions: Record<string, string>;
  hardware: {
    platform: string;
    gpu_names: string[];
    memory_bytes: number;
    memory_kind: "unified" | "vram" | "ram";
    ram_bytes: number;
    cpu_model: string;
  } | null;
  summary: Summary | null;
  alerts: Alert[];
  /** Unassigned machines: assigning needs the code shown on the machine's screen. */
  assign_code_required?: boolean;
};

export type ModelPlan = { preload: string[]; defaults: Partial<Record<Category, string>> };
export type Planned = { memory_gb: number; vram_gb: number; accelerator: string; disk_gb: number };
export type BoxSettings = {
  metrics_enabled: boolean;
  trace_recording: boolean;
  model_policy: "default_only" | "any_installed";
  support_access: boolean;
};
export type UpdatePolicy = {
  channel: "stable" | "beta" | "lab";
  window: { start: string; end: string; timezone: string };
};
export type Spec = {
  machine_type: MachineType;
  planned: Planned;
  admin_email: string;
  models: ModelPlan;
  wifi_ssid: string | null;
  settings: BoxSettings;
  updates: UpdatePolicy;
  flags: Record<string, boolean>;
};
export type InstallStep = {
  step: string;
  status: "running" | "ok" | "warning" | "failed" | "skipped";
  message: string;
  required: boolean;
  at: string;
};

export type BoxDetail = BoxRow & {
  hardware_profile: Record<string, any> | null;
  hostname: string;
  install_steps: InstallStep[];
  notes: string;
  created_at: string;
  enrolled_at: string | null;
  revoked_at: string | null;
  latest_heartbeat: Record<string, any> | null;
  config: { version: number; spec: Spec; has_secrets: boolean; has_wifi_password: boolean; updated_at: string } | null;
  claim_code: { code: string; expires_at: string; install_command: string } | null;
};

export type BoxEvent = { at: string; kind: string; message: string; operator: string | null };

// ── Releases (SPEC §11.4) ───────────────────────────────────────────────────
export type Stage = "none" | "lab" | "beta" | "stable";
export type Channel = "lab" | "beta" | "stable";
export type Release = {
  version: string;
  stage: Stage;
  withdrawn: boolean;
  prerelease: boolean;
  notes: string;
  source: string;
  key_id: string;
  manifest_url: string;
  components: Record<string, string[]>;
  platforms: string[];
  published_at: string | null;
  imported_at: string;
  staged_at: string | null;
  boxes_on: number;
  boxes_failing: number;
};
export type Releases = {
  releases: Release[];
  channels: Record<Channel, string | null>;
  repo: string | null;
  keys: string[];
};
export type UpdateReport = {
  release: string;
  state: "downloading" | "applying" | "ok" | "failed" | "rolled_back";
  message: string;
  at: string;
};
export type BoxUpdate = {
  channel: Channel;
  window: { start: string; end: string; timezone: string };
  pin: string | null;
  update_now: boolean;
  target: string | null;
  current: string | null;
  report: UpdateReport | null;
  failed: boolean;
};
export type MetricPoint = {
  t: string;
  cpu: number | null;
  ram: number | null;
  gpu: number | null;
  vram: number | null;
  disk: number | null;
  requests: number;
  errors: number;
  p95_ms: number | null;
};
export type Metrics = { start: string; end: string; bucket_s: number; points: MetricPoint[] };

export type CatalogEntry = {
  ref: string;
  name: string;
  category: Category;
  summary: string;
  size_bytes: number;
  min_memory_bytes: number;
  context_tokens: number;
  license: string;
  speed: number;
  quality: number;
  fit: Fit;
  fit_reason: string;
};
export type Plan = {
  hardware: Record<string, any>;
  real_hardware: boolean;
  memory_budget_bytes: number;
  disk_free_bytes: number;
  entries: CatalogEntry[];
  suggested: Partial<Record<Category, string | null>>;
  check?: { errors: string[]; warnings: string[] };
};
export type WizardOptions = {
  machine_types: { id: MachineType; label: string }[];
  catalog_version: string;
  flags: Record<string, string>;
  get_url: string;
};
export type SpecIn = Spec & {
  name: string;
  client_id: number | null;
  new_client_name: string | null;
  wifi_password: string | null;
  /** Assigning an unassigned machine only: the code from its console screen. */
  assign_code?: string;
};
export type Card = {
  box_name: string;
  client_name: string;
  url: string;
  chat_url: string;
  qr_svg: string;
  admin_email: string;
  admin_temp_password: string | null;
  wifi_ssid: string | null;
};
/** A catalog entry as the operator edits it (no fit: that's per box). */
export type CatalogModel = Omit<CatalogEntry, "fit" | "fit_reason"> & { languages: string[] };
export type CatalogRow = { id: number; published: boolean; updated_at: string; entry: CatalogModel };
export type CatalogInfo = {
  version: string;
  entries: CatalogRow[];
  defaults: Partial<Record<Category, string[]>>;
  boxes: { total: number; current: number };
};
export type CCSettings = {
  public_url: string;
  get_url: string;
  placeholder_domain: boolean;
  remote_access: { provider: string; configured: boolean; tailnet: string | null; tags: string[] };
  usb_enrollment_key: { created_at: string } | null;
  support_keys: string[];
  catalog_version: string;
  claim_code_days: number;
  heartbeat_retention_days: number;
};

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public code?: string,
  ) {
    super(message);
  }
}

function errorMessage(detail: unknown, fallback: string): { message: string; code?: string } {
  if (typeof detail === "string") return { message: detail };
  if (detail && typeof detail === "object" && "message" in detail) {
    const d = detail as { message: string; code?: string };
    return { message: d.message, code: d.code };
  }
  if (Array.isArray(detail)) {
    // Pydantic validation errors: "field: problem"
    return {
      message: detail
        .map((e: { loc?: unknown[]; msg?: string }) => `${(e.loc ?? []).slice(1).join(".")}: ${e.msg}`)
        .join("; "),
    };
  }
  return { message: fallback };
}

// A 401 from any call (other than logging in) means the session ended: the App
// subscribes and goes back to the login screen, which also stops page polling.
const unauthorizedListeners = new Set<() => void>();
export function onUnauthorized(listener: () => void): () => void {
  unauthorizedListeners.add(listener);
  return () => void unauthorizedListeners.delete(listener);
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { "X-CC-UI": "1" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const r = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
  });
  const text = await r.text();
  let data: any = null;
  let parsed = true;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    parsed = false; // e.g. an HTML error page from a proxy
  }
  if (!r.ok) {
    const { message, code } = errorMessage(data?.detail, `${r.status} ${r.statusText}`);
    if (r.status === 401 && path !== "/api/login") unauthorizedListeners.forEach((l) => l());
    throw new ApiError(r.status, message, code);
  }
  if (!parsed) throw new ApiError(r.status, `Unexpected response from the server (${r.status} ${r.statusText}).`);
  return data as T;
}

const get = <T>(p: string) => request<T>("GET", p);
const post = <T>(p: string, b?: unknown) => request<T>("POST", p, b ?? {});
const put = <T>(p: string, b: unknown) => request<T>("PUT", p, b);
const del = <T>(p: string) => request<T>("DELETE", p);

export const api = {
  info: () => get<{ version: string; dev: boolean }>("/api/info"),
  me: () => get<Operator>("/api/me"),
  login: (email: string, password: string, totp?: string) =>
    post<Operator>("/api/login", { email, password, totp: totp || null }),
  logout: () => post("/api/logout"),
  changePassword: (current_password: string, new_password: string) =>
    post<Operator>("/api/password", { current_password, new_password }),
  totpSetup: () => post<{ secret: string; uri: string; qr_svg: string }>("/api/me/totp/setup"),
  totpEnable: (code: string) => post<Operator>("/api/me/totp/enable", { code }),
  totpDisable: (password: string) => post<Operator>("/api/me/totp/disable", { password }),

  boxes: (clientId?: number) => get<BoxRow[]>(`/api/boxes${clientId ? `?client_id=${clientId}` : ""}`),
  box: (id: number) => get<BoxDetail>(`/api/boxes/${id}`),
  metrics: (id: number, hours: number) => get<Metrics>(`/api/boxes/${id}/metrics?hours=${hours}`),
  events: (id: number) => get<BoxEvent[]>(`/api/boxes/${id}/events`),
  card: (id: number) => get<Card>(`/api/boxes/${id}/card`),
  createBox: (body: SpecIn) =>
    post<{ box: BoxDetail; claim_code: string; warnings: string[] }>("/api/boxes", body),
  updateBox: (id: number, body: SpecIn) =>
    put<{ box: BoxDetail; warnings: string[] }>(`/api/boxes/${id}/config`, body),
  newClaimCode: (id: number) =>
    post<{ code: string; expires_at: string; install_command: string }>(`/api/boxes/${id}/claim-code`),
  revoke: (id: number) => post<BoxDetail>(`/api/boxes/${id}/revoke`),
  deleteBox: (id: number) => del(`/api/boxes/${id}`),
  setNotes: (id: number, notes: string) => put(`/api/boxes/${id}/notes`, { notes }),

  wizardOptions: () => get<WizardOptions>("/api/wizard/options"),
  plan: (body: { machine_type: MachineType; planned: Planned; box_id?: number | null; models?: ModelPlan }) =>
    post<Plan>("/api/wizard/plan", body),

  catalog: () => get<CatalogInfo>("/api/catalog"),
  addCatalogEntry: (entry: CatalogModel, published: boolean) =>
    post<CatalogRow>("/api/catalog", { entry, published }),
  editCatalogEntry: (id: number, entry: CatalogModel, published: boolean) =>
    put<CatalogRow>(`/api/catalog/${id}`, { entry, published }),
  deleteCatalogEntry: (id: number) => del(`/api/catalog/${id}`),
  setCatalogDefaults: (defaults: Partial<Record<Category, string[]>>) =>
    put<{ defaults: Partial<Record<Category, string[]>> }>("/api/catalog/defaults", { defaults }),

  clients: () => get<Client[]>("/api/clients"),
  client: (id: number) => get<Client>(`/api/clients/${id}`),
  addClient: (c: Partial<Client>) => post<Client>("/api/clients", c),
  updateClient: (id: number, c: Partial<Client>) => put<Client>(`/api/clients/${id}`, c),
  deleteClient: (id: number) => del(`/api/clients/${id}`),

  operators: () => get<OperatorRow[]>("/api/operators"),
  addOperator: (email: string, name: string) =>
    post<{ operator: OperatorRow; temp_password: string }>("/api/operators", { email, name }),
  resetOperator: (id: number) =>
    post<{ operator: OperatorRow; temp_password: string }>(`/api/operators/${id}/reset-password`),
  setOperatorDisabled: (id: number, disabled: boolean) =>
    put<OperatorRow>(`/api/operators/${id}/disabled`, { disabled }),
  settings: () => get<CCSettings>("/api/settings"),
  newUsbKey: () => post<{ key: string }>("/api/settings/usb-key"),
  setSupportKeys: (keys: string) => put<{ support_keys: string[] }>("/api/settings/support-keys", { keys }),

  releases: () => get<Releases>("/api/releases"),
  checkReleases: () =>
    post<{ imported: string[]; skipped: { tag: string; reason: string }[] }>("/api/releases/check"),
  importRelease: (manifest_url: string) => post<Release>("/api/releases/import", { manifest_url }),
  setRelease: (version: string, change: { stage?: Stage; withdrawn?: boolean }) =>
    put<Release>(`/api/releases/${encodeURIComponent(version)}`, change),
  boxUpdate: (id: number) => get<BoxUpdate>(`/api/boxes/${id}/update`),
  setPin: (id: number, pin: string | null) => put<BoxUpdate>(`/api/boxes/${id}/update`, { pin }),
  updateNow: (id: number) => post<BoxUpdate>(`/api/boxes/${id}/update-now`),
};
