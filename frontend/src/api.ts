import type {
  BackupImportResponse,
  ConfigResponse,
  ConfigValues,
  DigestResponse,
  FieldError,
  Job,
  JobsResponse,
  Legislator,
  Location,
  MembersResponse,
  Status,
  WeeksResponse,
} from "./types";

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public fields: FieldError[] = [],
  ) {
    super(message);
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (method !== "GET") headers["X-Tracker-Client"] = "web"; // required by the server for changes
  // A file is sent as the raw request body; anything else as JSON.
  const raw = body instanceof Blob;
  if (body !== undefined) headers["Content-Type"] = raw ? "application/zip" : "application/json";
  const res = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : raw ? body : JSON.stringify(body),
  });
  if (!res.ok) {
    let detail: unknown = res.statusText;
    try {
      detail = (await res.json()).detail ?? detail;
    } catch {
      /* not JSON */
    }
    if (Array.isArray(detail)) {
      const fields = detail as FieldError[];
      throw new ApiError(fields.map((f) => `${f.loc.join(".")}: ${f.msg}`).join("; "), res.status, fields);
    }
    throw new ApiError(String(detail), res.status);
  }
  return (await res.json()) as T;
}

// Members are saved on the Members tab, and by the server when a seat changes hands. A settings form
// that has been open for a while must not send back an old list.
function withoutMembers(values: ConfigValues): ConfigValues {
  const { members: _, ...rest } = values;
  return rest;
}

// Every URL is relative to the page, so the app works at the site root or under a path prefix
// (API_PATH, e.g. https://example.com/tracker/) without rebuilding.
export const api = {
  status: () => request<Status>("GET", "api/status"),
  weeks: () => request<WeeksResponse>("GET", "api/weeks"),
  digest: (week: string) => request<DigestResponse>("GET", `api/digest/${week}`),
  emailUrl: (week: string) => `api/digest/${week}/email`,
  summarize: (week: string) => request<Job>("POST", `api/digest/${week}/summarize`),
  send: (week: string) => request<Job>("POST", `api/digest/${week}/send`),
  legislators: () => request<{ legislators: Legislator[] }>("GET", "api/legislators"),
  members: () => request<MembersResponse>("GET", "api/members"),
  saveMembers: (tracked: string[], former: string[]) =>
    request<MembersResponse>("PUT", "api/members", { tracked, former }),
  locate: (lat: number, lon: number) => request<Location>("GET", `api/locate?lat=${lat}&lon=${lon}`),
  config: () => request<ConfigResponse>("GET", "api/config"),
  saveConfig: (values: ConfigValues) => request<ConfigResponse>("PUT", "api/config", { values: withoutMembers(values) }),
  validateConfig: (values: ConfigValues) =>
    request<{ errors: FieldError[] }>("POST", "api/config/validate", { values: withoutMembers(values) }),
  jobs: () => request<JobsResponse>("GET", "api/jobs"),
  startJob: (kind: string, extra: Record<string, unknown> = {}) => request<Job>("POST", "api/jobs", { kind, ...extra }),
  backupExportUrl: "api/backup/export",
  importBackup: (file: File) => request<BackupImportResponse>("POST", "api/backup/import", file),
  backupNow: () => request<Job>("POST", "api/backup/dropbox"),
};

export const isActive = (job: Job | null | undefined) => !!job && (job.status === "queued" || job.status === "running");
