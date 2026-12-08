/** 静态交付验收接口封装：候选、双编码实测、放行、回执与回滚单。 */
import { request } from './client'

export type Encoding = 'identity' | 'gzip' | 'deflate' | 'br'

export interface AcceptanceError {
  asset: string
  encoding: string
  encoding_label?: string
  code: string
  message: string
}

export interface EntryResult {
  asset: string
  encoding: Encoding | string
  encoding_label?: string
  ok: boolean
  status: string
  checked_at: string
  http_status?: number | null
  content_encoding?: string | null
  wire_sha256?: string | null
  decoded_sha256?: string | null
  expected_sha256?: string | null
  decoded_digest?: string
  wire_digest?: string
  expected_digest?: string
  observed_version?: string | null
  cache_status?: string | null
  cache_headers?: Record<string, string>
  debug_codes?: string[]
  manifest_status?: string | null
  license?: string | null
  reasons?: Array<{ code: string; message: string }>
}

export interface VerificationReport {
  ok: boolean
  checked_at: string
  base_url: string
  fingerprint?: string | null
  version?: string | null
  summary: Record<string, number>
  entries: EntryResult[]
  errors: AcceptanceError[]
  receipt_id?: string
}

export interface CompressedCopy {
  encoding: string
  sidecar: string
  exists: boolean
  wire_sha256?: string | null
  decoded_sha256?: string | null
  decode_error?: string | null
  matches_plain?: boolean | null
  size?: number | null
}

export interface AssetExpectation {
  path: string
  plain_sha256: string
  plain_size: number
  observed_version?: string | null
  license?: string | null
  manifest_sha256?: string | null
  manifest_public?: boolean | null
  manifest_match?: boolean | null
  debug_findings: Array<{ code: string; detail: string; offset?: number | null }>
  debug_path: boolean
  copies: Record<string, CompressedCopy>
}

export interface Candidate {
  cid: string
  release_id?: number | null
  release_code?: string | null
  version?: string | null
  root?: string | null
  base_url?: string | null
  edge_id?: string | null
  fingerprint: string
  created_at: string
  spec: {
    version?: string | null
    root?: string | null
    fingerprint: string
    asset_paths: string[]
    manifest?: { path?: string; version?: string; default_license?: string; assets: Record<string, unknown>; debug_materials: string[] } | null
    debug_materials?: Array<{ path: string; declared: boolean; exists: boolean; sha256?: string | null; findings: unknown[] }>
    assets: AssetExpectation[]
  }
}

export interface Receipt {
  rid: string
  kind: string
  round?: string | null
  release_id?: number | null
  ticket_tid?: string | null
  candidate_cid?: string | null
  ok: boolean
  source: string
  created_at: string
  delivered_at?: string | null
  payload?: Record<string, unknown>
}

export interface TicketEntry {
  id?: number
  tid?: string
  asset: string
  encoding: string
  state: 'pending' | 'verified' | 'mismatch' | 'error' | string
  observed_version?: string | null
  decoded_sha256?: string | null
  wire_sha256?: string | null
  expected_sha256?: string | null
  cache_status?: string | null
  origin_decoded_sha256?: string | null
  origin_correct?: number | null
  http_status?: number | null
  detail?: EntryResult | null
  checked_at?: string | null
}

export interface RollbackTicket {
  tid: string
  release_id?: number | null
  release_code?: string | null
  candidate_cid?: string | null
  from_version?: string | null
  to_version?: string | null
  base_url?: string | null
  edge_id?: string | null
  status: 'open' | 'completed' | string
  created_at: string
  updated_at: string
  completed_at?: string | null
  expected: Record<string, Record<string, string>>
  late_receipts: string[]
  entries: TicketEntry[]
  events?: Array<{ kind: string; message: string; created_at: string }>
  entry_states?: Record<string, number>
}

export interface ActionEnvelope<T> {
  ok: boolean
  message?: string
  [key: string]: unknown
}

async function readJson<T>(response: Response): Promise<T> {
  let body: unknown = null
  try {
    body = await response.json()
  } catch {
    body = null
  }
  if (!response.ok) {
    const detail = (body as { detail?: unknown })?.detail
    const message =
      typeof detail === 'string' ? detail
      : detail && typeof detail === 'object' && 'message' in detail
        ? String((detail as { message: unknown }).message)
        : `接口返回 ${response.status}`
    throw new Error(message)
  }
  return body as T
}

function post<T>(path: string, body?: unknown): Promise<T> {
  return request(path, { method: 'POST', body: JSON.stringify(body ?? {}) }).then(readJson<T>)
}

function get<T>(path: string): Promise<T> {
  return request(path).then(readJson<T>)
}

export const acceptanceApi = {
  overview: () => get<{ ok: boolean; candidates: number; tickets: number; open_tickets: number; receipts: number; pending_entries: number }>('/api/release-accept/overview'),

  createCandidate: (body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; candidate: Candidate }>('/api/release-accept/candidates', body),
  listCandidates: () => get<{ ok: boolean; items: Array<Pick<Candidate, 'cid' | 'version' | 'release_id' | 'release_code' | 'created_at' | 'fingerprint'>> }>('/api/release-accept/candidates'),
  getCandidate: (cid: string) => get<{ ok: boolean; candidate: Candidate }>(`/api/release-accept/candidates/${encodeURIComponent(cid)}`),
  verifyCandidate: (cid: string, body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; message: string; report: VerificationReport }>(`/api/release-accept/candidates/${encodeURIComponent(cid)}/verify`, body),
  releaseCandidate: (cid: string, body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; released?: boolean; message: string; receipt_id?: string; report?: VerificationReport; errors?: AcceptanceError[]; release?: Record<string, unknown> }>(
      `/api/release-accept/candidates/${encodeURIComponent(cid)}/release`, body),

  listReceipts: (params: Record<string, string | number> = {}) => {
    const query = new URLSearchParams(Object.entries(params).map(([k, v]) => [k, String(v)])).toString()
    return get<{ ok: boolean; items: Receipt[] }>(`/api/release-accept/receipts${query ? `?${query}` : ''}`)
  },
  getReceipt: (rid: string) => get<{ ok: boolean; receipt: Receipt }>(`/api/release-accept/receipts/${encodeURIComponent(rid)}`),
  ingestReceipt: (body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; receipt: Receipt }>('/api/release-accept/receipts/ingest', body),

  createRollback: (body: Record<string, unknown>) =>
    post<{ ok: boolean; message: string; ticket: RollbackTicket }>('/api/release-accept/rollbacks', body),
  listRollbacks: () => get<{ ok: boolean; items: RollbackTicket[] }>('/api/release-accept/rollbacks'),
  getRollback: (tid: string) => get<{ ok: boolean; ticket: RollbackTicket }>(`/api/release-accept/rollbacks/${encodeURIComponent(tid)}`),
  probeRollback: (tid: string, body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; message: string; ticket: RollbackTicket }>(`/api/release-accept/rollbacks/${encodeURIComponent(tid)}/probe`, body),
  cacheSnapshot: (tid: string) =>
    get<{ ok: boolean; cache: { edge_id?: string; cache?: Array<Record<string, unknown>> } | Array<Record<string, unknown>> }>(
      `/api/release-accept/rollbacks/${encodeURIComponent(tid)}/cache`),
  cacheAction: (tid: string, action: 'purge' | 'revalidate' | 'root' | 'ttl', body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; result: Record<string, unknown> }>(`/api/release-accept/rollbacks/${encodeURIComponent(tid)}/cache/${action}`, body),
  lateReceipt: (tid: string, body: Record<string, unknown>) =>
    post<{ ok: boolean; ticket: RollbackTicket; receipt: Receipt }>(`/api/release-accept/rollbacks/${encodeURIComponent(tid)}/late-receipt`, body),
  completeRollback: (tid: string, body: Record<string, unknown> = {}) =>
    post<{ ok: boolean; completed?: boolean; message: string; ticket?: RollbackTicket; receipt?: Receipt; pending?: Array<Record<string, unknown>> }>(
      `/api/release-accept/rollbacks/${encodeURIComponent(tid)}/complete`, body),

  provisionEdge: (body: { edge_id?: string; root: string; ttl?: number }) =>
    post<{ ok: boolean; edge_id: string; root: string; ttl: number; base_url: string; base_path: string }>('/api/release-accept/edges', body),
  listEdges: () => get<{ ok: boolean; items: Array<{ edge_id: string; root: string; ttl: number; cache_entries: number }> }>('/api/release-accept/edges'),
}

export function encodingLabel(encoding: string): string {
  if (encoding === 'identity') return '普通'
  if (encoding === 'gzip') return '压缩(gzip)'
  if (encoding === 'br') return '压缩(brotli)'
  if (encoding === 'deflate') return '压缩(deflate)'
  return encoding
}

export function shortDigest(digest?: string | null, length = 12): string {
  return digest ? digest.slice(0, length) : '—'
}
