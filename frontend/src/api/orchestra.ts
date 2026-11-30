import axios from 'axios'
import { http } from './http'
import type {
  OrchestraApproveResult,
  OrchestraAudit,
  OrchestraBacklog,
  OrchestraControlKind,
  OrchestraControlResult,
  OrchestraDirectiveResult,
  OrchestraDraftDetail,
  OrchestraEnqueueResult,
  OrchestraErrorBody,
  OrchestraErrorCode,
  OrchestraFactoryRequest,
  OrchestraFactoryResult,
  OrchestraFactoryStatusResult,
  OrchestraGitCommitResult,
  OrchestraLogsResult,
  OrchestraProjectsResult,
  OrchestraRecoverCardRequest,
  OrchestraRecoverCardResult,
  OrchestraRegisterRequest,
  OrchestraRegisterResult,
  OrchestraRemoveProjectResult,
  OrchestraRunResult,
  OrchestraStatus,
  OrchestraTimersActionResult,
} from '../types/orchestra'

const DIRECTIVE_REQUEST_TIMEOUT_MS = 960_000
const FACTORY_REQUEST_TIMEOUT_MS = 660_000

export const ORCHESTRA_ERROR_TABLE: Readonly<
  Record<OrchestraErrorCode, { http: number; message: string }>
> = {
  missing_token: { http: 401, message: '请先登录' },
  invalid_token: { http: 401, message: 'Token 无效或已过期' },
  forbidden: { http: 403, message: '仅限 admin 角色' },
  bad_input: { http: 400, message: '参数错误：{error}' },
  not_found: { http: 404, message: '资源不存在：{error}' },
  no_projects: { http: 404, message: '{error}' },
  conflict: { http: 409, message: '冲突：{error}' },
  card_rejected: { http: 400, message: '草案校验失败：{error}' },
  engine_missing: { http: 503, message: '编排引擎未就绪' },
  plan_timeout: { http: 504, message: 'Planner 超时，稍后重试' },
  plan_failed: { http: 502, message: 'Planner 失败：{error}' },
}

export interface OrchestraApiError {
  code: OrchestraErrorCode | 'unknown'
  message: string
  httpStatus: number | null
  retryable: boolean
}

export class OrchestraRequestError extends Error {
  readonly code: OrchestraErrorCode | 'unknown'
  readonly httpStatus: number | null
  readonly retryable: boolean

  constructor(info: OrchestraApiError) {
    super(info.message)
    this.name = 'OrchestraRequestError'
    this.code = info.code
    this.httpStatus = info.httpStatus
    this.retryable = info.retryable
  }
}

function isKnownCode(code: unknown): code is OrchestraErrorCode {
  return typeof code === 'string' && code in ORCHESTRA_ERROR_TABLE
}

export function normalizeOrchestraError(
  body: unknown,
  httpStatus: number | null,
  axiosCode?: string,
): OrchestraApiError {
  const b = (body && typeof body === 'object' ? body : {}) as OrchestraErrorBody
  const detail = typeof b.error === 'string' ? b.error : ''
  let code: OrchestraErrorCode | 'unknown' = isKnownCode(b.error_code) ? b.error_code : 'unknown'

  if (code === 'unknown' && httpStatus !== null) {
    const byStatus: Record<number, OrchestraErrorCode> = {
      400: 'bad_input',
      401: 'missing_token',
      403: 'forbidden',
      404: 'not_found',
      409: 'conflict',
      502: 'plan_failed',
      503: 'engine_missing',
      504: 'plan_timeout',
    }
    code = byStatus[httpStatus] ?? 'unknown'
  }

  if (code === 'unknown') {
    const msg =
      axiosCode === 'ECONNABORTED'
        ? '请求等待超时（后台任务可能仍在执行，请稍后点「刷新」查看）'
        : httpStatus === null
          ? '网络失败：无法连接编排接口'
          : `编排接口失败（HTTP ${httpStatus}）`
    return { code, message: msg, httpStatus, retryable: false }
  }

  const message = ORCHESTRA_ERROR_TABLE[code].message.replace('{error}', detail || '未知原因')
  return { code, message, httpStatus, retryable: code !== 'conflict' }
}

function fail(e: unknown): never {
  if (axios.isAxiosError(e)) {
    throw new OrchestraRequestError(
      normalizeOrchestraError(e.response?.data, e.response?.status ?? null, e.code),
    )
  }
  throw new OrchestraRequestError({
    code: 'unknown',
    message: e instanceof Error ? e.message : String(e),
    httpStatus: null,
    retryable: false,
  })
}

function unwrap<T extends { ok?: boolean; error_code?: string }>(data: T, respStatus: number): T {
  if (data && data.ok === false && data.error_code) {
    throw new OrchestraRequestError(normalizeOrchestraError(data, respStatus))
  }
  return data
}

export async function getOrchestraProjects(): Promise<OrchestraProjectsResult> {
  try {
    const r = await http.get<OrchestraProjectsResult>('/orchestra/projects')
    return unwrap(r.data, r.status)
  } catch (e) {
    fail(e)
  }
}

export async function getOrchestraStatus(project?: string): Promise<OrchestraStatus> {
  try {
    const params = project ? { project } : undefined
    const r = await http.get<OrchestraStatus>('/orchestra/status', { params })
    return unwrap(r.data, r.status)
  } catch (e) {
    fail(e)
  }
}

export async function getOrchestraAudit(limit = 20, project?: string): Promise<OrchestraAudit> {
  try {
    const params: Record<string, string | number> = { limit }
    if (project) params.project = project
    const r = await http.get<OrchestraAudit>('/orchestra/audit', { params })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function getOrchestraDraft(name: string, project?: string): Promise<OrchestraDraftDetail> {
  try {
    const params = project ? { project } : undefined
    const r = await http.get<OrchestraDraftDetail>(`/orchestra/drafts/${encodeURIComponent(name)}`, {
      params,
    })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function getOrchestraBacklog(project?: string): Promise<OrchestraBacklog> {
  try {
    const params = project ? { project } : undefined
    const r = await http.get<OrchestraBacklog>('/orchestra/backlog', { params })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function getOrchestraLogs(lines = 120, project?: string): Promise<OrchestraLogsResult> {
  try {
    const params: Record<string, string | number> = { lines }
    if (project) params.project = project
    const r = await http.get<OrchestraLogsResult>('/orchestra/logs', { params })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function postOrchestraDirective(
  text: string,
  project?: string,
): Promise<OrchestraDirectiveResult> {
  try {
    const body = project ? { text, project } : { text }
    const r = await http.post<OrchestraDirectiveResult>('/orchestra/directive', body, {
      timeout: DIRECTIVE_REQUEST_TIMEOUT_MS,
    })
    const data = r.data
    // 「草案被拒」是 HTTP 200 的业务结果（card_rejected）：不抛，把被拒卡正文/命中词
    // 原样带回，让页面可展示；其余 ok=false（conflict 等）与网络错误仍走统一路径。
    if (data && data.ok === false && data.error_code !== 'card_rejected') return unwrap(data, r.status)
    return data
  } catch (e) {
    fail(e)
  }
}

export async function postOrchestraApprove(
  draft: string,
  project?: string,
): Promise<OrchestraApproveResult> {
  try {
    const body = project ? { draft, project } : { draft }
    const r = await http.post<OrchestraApproveResult>('/orchestra/approve', body)
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function postOrchestraControl(
  kind: OrchestraControlKind,
  project?: string,
): Promise<OrchestraControlResult> {
  try {
    const body = project ? { project } : undefined
    const r = await http.post<OrchestraControlResult>(`/orchestra/control/${kind}`, body)
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function postOrchestraFactory(
  payload: OrchestraFactoryRequest,
): Promise<OrchestraFactoryResult> {
  try {
    const r = await http.post<OrchestraFactoryResult>('/orchestra/factory', payload, {
      timeout: FACTORY_REQUEST_TIMEOUT_MS,
    })
    return unwrap(r.data, r.status)
  } catch (e) {
    fail(e)
  }
}

export async function getOrchestraFactoryStatus(
  jobId?: string,
): Promise<OrchestraFactoryStatusResult> {
  try {
    const r = await http.get<OrchestraFactoryStatusResult>('/orchestra/factory/status', {
      params: jobId ? { job_id: jobId } : undefined,
      timeout: 15_000,
    })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function registerOrchestraProject(
  payload: OrchestraRegisterRequest,
): Promise<OrchestraRegisterResult> {
  try {
    const r = await http.post<OrchestraRegisterResult>('/orchestra/register', payload, {
      timeout: 60_000,
    })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function removeOrchestraProject(
  project: string,
): Promise<OrchestraRemoveProjectResult> {
  try {
    const r = await http.post<OrchestraRemoveProjectResult>('/orchestra/projects/remove', {
      project,
    })
    return unwrap(r.data, r.status)
  } catch (e) {
    fail(e)
  }
}

export async function enqueueOrchestraDraft(
  draft: string,
  project?: string,
): Promise<OrchestraEnqueueResult> {
  try {
    const body = project ? { draft, project } : { draft }
    const r = await http.post<OrchestraEnqueueResult>('/orchestra/enqueue', body)
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function runOrchestraCycle(project?: string): Promise<OrchestraRunResult> {
  try {
    const body = project ? { project } : {}
    const r = await http.post<OrchestraRunResult>('/orchestra/run', body)
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function stopOrchestraTimers(
  project?: string,
  options?: { disable?: boolean; stop_services?: boolean; include_runner_service?: boolean },
): Promise<OrchestraTimersActionResult> {
  try {
    const body = {
      ...(project ? { project } : {}),
      ...(options ?? {}),
    }
    const r = await http.post<OrchestraTimersActionResult>('/orchestra/timers/stop', body, {
      timeout: 60_000,
    })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function startOrchestraTimers(
  project?: string,
): Promise<OrchestraTimersActionResult> {
  try {
    const body = project ? { project } : {}
    const r = await http.post<OrchestraTimersActionResult>('/orchestra/timers/start', body, {
      timeout: 60_000,
    })
    return r.data
  } catch (e) {
    fail(e)
  }
}

export async function recoverOrchestraCard(
  payload: OrchestraRecoverCardRequest,
): Promise<OrchestraRecoverCardResult> {
  try {
    const r = await http.post<OrchestraRecoverCardResult>('/orchestra/cards/recover', payload, {
      timeout: 60_000,
    })
    return unwrap(r.data, r.status)
  } catch (e) {
    fail(e)
  }
}

export async function commitOrchestraWorktree(
  message?: string,
  project?: string,
): Promise<OrchestraGitCommitResult> {
  try {
    const body: Record<string, string> = {}
    if (project) body.project = project
    if (message && message.trim()) body.message = message.trim()
    const r = await http.post<OrchestraGitCommitResult>('/orchestra/git/commit', body, {
      timeout: 60_000,
    })
    return unwrap(r.data, r.status)
  } catch (e) {
    fail(e)
  }
}
