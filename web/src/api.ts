// Typed client for the skillpack console API (see Task P2-1 in
// docs/superpowers/plans/2026-11-30-p2-p3-console-and-hardening.md).
//
// The one-time token arrives as `?t=` in the URL printed by `skillpack ui`.
// It is kept in memory only and sent as `X-Skillpack-Token` on every request.

// ---------- Types ----------

export interface SecurityFinding {
  rule_id: string;
  severity: 'critical' | 'high' | 'medium' | string;
  description: string;
  evidence: string;
}

export interface CatalogItem {
  skill_id: string;
  name: string;
  description: string;
  domain: string;
  repo: string;
  url: string;
  score_total: number | null;
  scores: Record<string, number>;
  security_passed: boolean;
  tree_hash: string | null;
  estimated_tokens: number;
}

export interface SkillDetail extends CatalogItem {
  raw_content: string;
  files: string[];
  security_findings: SecurityFinding[];
}

export interface CatalogQuery {
  q?: string;
  domain?: string;
  min_score?: number;
  security?: '' | 'passed' | 'failed';
}

export interface JobStarted {
  job_id: string;
}

export interface JobStatus {
  status: 'queued' | 'running' | 'done' | 'failed' | string;
  log_tail: string | string[];
}

export interface BundleSkill {
  name: string;
  pinned: boolean;
  tree_hash: string | null;
  /** Truthy when a newer version is waiting to be adopted (待採用). May carry the new hash. */
  pending_update: boolean | string | null;
}

export interface Collision {
  skill_a: string;
  skill_b: string;
  similarity: number;
}

export interface Bundle {
  name: string;
  description: string;
  from_pack: string | null;
  /** Set for builtin bundles (served by a module, tools only, no skills); these are read-only. */
  builtin?: string | null;
  skills: BundleSkill[];
  token_estimate: number;
  collisions: Collision[];
  /** Optional per-bundle etag; otherwise the ETag response header of GET /api/bundles is used. */
  etag?: string;
}

export interface BundleList {
  bundles: Bundle[];
  etag: string;
}

/** A diff is typically a unified-diff string, but the UI renders any JSON shape. */
export type DiffPayload = unknown;

export interface PlanResult {
  plan_id: string;
  diff?: DiffPayload;
  diffs?: DiffPayload;
  /** Bundle plans: newly added skills from repos labeled suspicious (acknowledged by the user). */
  suspicious?: { skill: string; repo: string; reason: string }[];
}

export interface BundlePlanBody {
  name: string;
  skills: string[];
  description: string;
  etag: string;
  /** Required (true) when a newly added skill comes from a repo the trend radar labeled suspicious. */
  acknowledge_suspicious?: boolean;
}

export type AgentAction = 'install' | 'uninstall' | 'rollback';

export interface AgentInfo {
  agent: string;
  detected: boolean;
  cli_path: string | null;
  installed_bundles: string[];
}

export interface AgentPlanBody {
  bundle: string;
  agents: string[];
  scope: string;
  action: AgentAction;
  native: boolean;
}

export interface InspectorTool {
  name: string;
  description?: string;
  inputSchema?: JsonSchema;
  input_schema?: JsonSchema;
}

export interface InspectorResource {
  uri: string;
  name?: string;
  description?: string;
  mimeType?: string;
}

export interface InspectorInfo {
  tools: InspectorTool[];
  resources: InspectorResource[];
}

export interface JsonSchema {
  type?: string | string[];
  properties?: Record<string, JsonSchema>;
  required?: string[];
  description?: string;
  enum?: unknown[];
  default?: unknown;
  items?: JsonSchema;
}

/** Spec §5.5 per-AC receipt states. */
export type AcState = 'pass' | 'fail' | 'no-test' | 'no-red' | 'tampered' | 'review-blocked';

export interface FeatureStatus {
  feature: string;
  acs: Record<string, AcState | string>;
  green: boolean;
  gaps: unknown[];
  tree_hash: string | null;
  mutation_score: number | null;
  review: 'pass' | 'blocked' | 'missing' | string;
}

export interface ProjectReceipts {
  project: string;
  path: string;
  exists: boolean;
  features: FeatureStatus[];
}

/** Hash-chained receipt record; shape varies by entry kind, so it is kept open. */
export type ReceiptEntry = Record<string, unknown>;

export interface ReceiptDetail {
  entries: ReceiptEntry[];
  status: FeatureStatus;
}

export interface UpdateItem {
  skill: string;
  bundle?: string | null;
  kind?: 'upstream' | 'candidate' | string;
  summary?: string;
  current_hash?: string | null;
  new_hash?: string | null;
  source?: string;
  diff: DiffPayload;
}

export interface UpdatePlanBody {
  skill: string;
  bundle?: string | null;
  new_hash?: string | null;
}

export type TrendLabel = 'hot' | 'rising' | 'new' | 'suspicious';

/** Evidence behind a trend score (spec §8.3). Open-ended: the radar adds keys over time. */
export interface TrendEvidence {
  url?: string;
  forks_url?: string;
  hn_url?: string | null;
  sources?: string[];
  skill_paths?: string[];
  domain?: string | null;
  forks_truncated?: boolean;
  stars?: number | null;
  stars_d7?: number | null;
  lists?: string[];
  suspicious?: string | null;
  [key: string]: unknown;
}

export interface TrendScore {
  repo: string;
  hot: number;
  rising: number;
  labels: (TrendLabel | string)[];
  reason: string;
  evidence: TrendEvidence;
  estimated: boolean;
  scanned_at: string;
}

// ---------- Errors / events ----------

export class ApiError extends Error {
  status: number;
  body: unknown;
  constructor(status: number, message: string, body: unknown) {
    super(message);
    this.status = status;
    this.body = body;
  }
}

/** Fired on window whenever any request gets a 409, so the shell can show a reload prompt. */
export const CONFLICT_EVENT = 'skillpack:conflict';
/** Fired on 401 (missing/invalid token). */
export const UNAUTHORIZED_EVENT = 'skillpack:unauthorized';

// ---------- Transport ----------

const params = new URLSearchParams(window.location.search);
const token: string = params.get('t') ?? '';
export const MOCK_MODE: boolean = import.meta.env.DEV && params.get('mock') === '1';
export const hasToken = (): boolean => token !== '' || MOCK_MODE;

interface RawResponse<T> {
  data: T;
  headers: Headers;
}

type MockHandler = (method: string, path: string, body: unknown) => Promise<RawResponse<unknown>>;
let mockHandler: Promise<MockHandler> | null = null;

async function raw<T>(method: string, path: string, body?: unknown): Promise<RawResponse<T>> {
  if (MOCK_MODE) {
    // Dynamic import keeps fixtures out of the production bundle (MOCK_MODE is false there).
    mockHandler ??= import('./mock').then((m) => m.handle);
    try {
      return (await (await mockHandler)(method, path, body)) as RawResponse<T>;
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        window.dispatchEvent(new CustomEvent(CONFLICT_EVENT, { detail: e.message }));
      }
      throw e;
    }
  }
  const headers: Record<string, string> = { 'X-Skillpack-Token': token, Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res: Response;
  try {
    res = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    throw new ApiError(0, '無法連線到本機控制台伺服器，請確認 skillpack ui 仍在執行。', null);
  }
  const text = await res.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = text;
    }
  }
  if (!res.ok) {
    const detail =
      (parsed && typeof parsed === 'object' && ('detail' in parsed || 'error' in parsed)
        ? String((parsed as Record<string, unknown>).detail ?? (parsed as Record<string, unknown>).error)
        : typeof parsed === 'string'
          ? parsed
          : '') || res.statusText;
    if (res.status === 401) window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT));
    if (res.status === 409) window.dispatchEvent(new CustomEvent(CONFLICT_EVENT, { detail }));
    throw new ApiError(res.status, detail, parsed);
  }
  return { data: parsed as T, headers: res.headers };
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
  return (await raw<T>(method, path, body)).data;
}

const enc = encodeURIComponent;

function qs(obj: Record<string, string | number | undefined | null>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(obj)) {
    if (v !== undefined && v !== null && v !== '') p.set(k, String(v));
  }
  const s = p.toString();
  return s ? `?${s}` : '';
}

// ---------- Endpoints ----------

export const api = {
  // Catalog
  catalog: (q: CatalogQuery = {}) =>
    req<CatalogItem[]>('GET', `/api/catalog${qs({ q: q.q, domain: q.domain, min_score: q.min_score, security: q.security })}`),
  skill: (skillId: string) => req<SkillDetail>('GET', `/api/skills/${enc(skillId)}`),
  sync: () => req<JobStarted>('POST', '/api/sync', {}),
  discover: () => req<JobStarted>('POST', '/api/discover', {}),
  job: (id: string) => req<JobStatus>('GET', `/api/jobs/${enc(id)}`),

  // Bundles
  bundles: async (): Promise<BundleList> => {
    const r = await raw<Bundle[]>('GET', '/api/bundles');
    return { bundles: r.data ?? [], etag: r.headers.get('ETag') ?? '' };
  },
  bundlePlan: (body: BundlePlanBody) => req<PlanResult>('POST', '/api/bundles/plan', body),
  bundleApply: (planId: string) => req<unknown>('POST', '/api/bundles/apply', { plan_id: planId }),

  // Agents
  agents: () => req<AgentInfo[]>('GET', '/api/agents'),
  agentPlan: (body: AgentPlanBody) => req<PlanResult>('POST', '/api/agents/plan', body),
  agentApply: (planId: string) => req<unknown>('POST', '/api/agents/apply', { plan_id: planId }),

  // Inspector
  inspector: (bundle: string) => req<InspectorInfo>('GET', `/api/inspector/${enc(bundle)}`),
  inspectorCall: (bundle: string, tool: string, args: Record<string, unknown>) =>
    req<{ result: unknown }>('POST', `/api/inspector/${enc(bundle)}/call`, { tool, args }),

  // Receipts (read-only; there is deliberately no API to edit receipts or approve test changes)
  receipts: () => req<ProjectReceipts[]>('GET', '/api/receipts'),
  receipt: (project: string, feature: string) =>
    req<ReceiptDetail>('GET', `/api/receipts/${enc(project)}/${enc(feature)}`),
  log: (project: string, path: string) => req<unknown>('GET', `/api/logs${qs({ project, path })}`),
  recheck: (project: string, feature: string, sample: boolean) =>
    req<unknown>('POST', `/api/receipts/${enc(project)}/${enc(feature)}/recheck`, { sample }),

  // Trends radar (read + scan job only; adding to a bundle goes through the bundle plan/apply flow)
  trends: (label?: TrendLabel | '', limit = 50) => req<TrendScore[]>('GET', `/api/trends${qs({ label, limit })}`),
  trendsScan: (topN = 40) => req<JobStarted>('POST', '/api/trends/scan', { top_n: topN }),

  // Updates
  updates: () => req<UpdateItem[]>('GET', '/api/updates'),
  updatePlan: (body: UpdatePlanBody) => req<PlanResult>('POST', '/api/updates/plan', body),
  updateApply: (planId: string) => req<unknown>('POST', '/api/updates/apply', { plan_id: planId }),
};

export function errorMessage(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 401) return '權杖無效或缺少權杖，請使用 skillpack ui 印出的完整網址開啟。';
    if (e.status === 409) return '資料已被其他分頁或程序修改，請重新載入後再試。';
    if (e.status === 404) return `找不到資源：${e.message}`;
    return e.status ? `錯誤 ${e.status}：${e.message}` : e.message;
  }
  return e instanceof Error ? e.message : String(e);
}
