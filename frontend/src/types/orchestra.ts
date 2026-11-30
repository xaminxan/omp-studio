export type OrchestraErrorCode =
  | 'missing_token'
  | 'invalid_token'
  | 'forbidden'
  | 'bad_input'
  | 'not_found'
  | 'no_projects'
  | 'conflict'
  | 'card_rejected'
  | 'engine_missing'
  | 'plan_timeout'
  | 'plan_failed'

export interface OrchestraErrorBody {
  error?: string
  error_code?: string
}

export type OrchestraCardStatus = 'done' | 'running' | 'failed' | 'queued'

export type OrchestraDiagnosisState =
  | 'waiting_llm'
  | 'diagnosed'
  | 'stopped_by_llm'
  | 'action_pending'

export type OrchestraRecoverAction =
  | 'retry'
  | 'retry_with_hint'
  | 'rediagnose'
  | 'mark_done'

export interface OrchestraCardRecommendation {
  action: OrchestraRecoverAction | 'wait'
  title: string
  reason: string
  suggested_hint?: string
}

export interface OrchestraRecoverCardRequest {
  project?: string
  phase: string
  action: OrchestraRecoverAction
  hint?: string
  trigger_run?: boolean
}

export interface OrchestraRecoverCardResult {
  ok: boolean
  project: string
  phase: string
  action: OrchestraRecoverAction
  detail: string
  run_result?: OrchestraRunResult | null
  dispatch?: { ran: boolean; rc: number | null; detail: string }
  error?: string
  error_code?: OrchestraErrorCode
}

export interface OrchestraStatusCard {
  phase: string
  status: OrchestraCardStatus
  fails: number
  source?: string
  title?: string
  errors?: string[]
  failed_ts?: string
  log_tail?: string[]
  autoresolve_count?: number
  verdict?: string | null
  root_cause?: string
  diagnosis_model?: string
  diagnosis_state?: OrchestraDiagnosisState | null
  diagnosis_summary?: string
  recommendation?: OrchestraCardRecommendation | null
}

export interface OrchestraStatusDraft {
  draft: string
  phase: string
  ts: string
  rejected: boolean
  approvable: boolean
}

export interface OrchestraStatusToken {
  path: string
  ts: string
  text: string
}

export interface OrchestraRunner {
  log: string
  last: string
  age_seconds: number | null
  alive: boolean | null
  state?: 'running' | 'idle' | 'offline' | 'unknown'
  tail: string[]
}

export interface OrchestraCounts {
  total: number
  done: number
  running?: number
  failed: number
  queued: number
  drafts_pending: number
}

export interface OrchestraWorktree {
  is_git: boolean
  dirty: boolean
  count: number
  files: string[]
}

export interface OrchestraGitCommitResult {
  ok: boolean
  committed: boolean
  project: string
  sha: string
  files_count: number
  worktree?: OrchestraWorktree
  detail: string
  error?: string
  error_code?: string
}

export interface OrchestraStatus {
  project: string
  repo: string
  engine: string
  stopped: boolean
  stop: OrchestraStatusToken | null
  stalled: OrchestraStatusToken | null
  halted: boolean
  complete: boolean
  cycle: { running: boolean }
  gate_red?: { text: string; log_tail?: string[] } | null
  counts: OrchestraCounts
  cards: OrchestraStatusCard[]
  drafts: OrchestraStatusDraft[]
  runner: OrchestraRunner
  action_pending?: { phase: string; action: string; ts: string } | null
  dispatch?: { last: string; tail: string[] } | null
  systemd?: OrchestraSystemdSummary
  worktree?: OrchestraWorktree
  ts: string
  ok?: boolean
  error?: string
  error_code?: string
}

export interface OrchestraBacklogItem {
  phase: string
  status: OrchestraCardStatus
  queued: boolean
}

export interface OrchestraBacklog {
  ok: boolean
  total: number
  done: number
  failed: number
  items: OrchestraBacklogItem[]
  error?: string
  error_code?: string
}

export interface OrchestraAuditEvent {
  ts: string
  actor: string
  verb: string
  phase: string
  draft: string
  signed: boolean
  reason: string
  [extra: string]: unknown
}

export interface OrchestraAudit {
  ok: boolean
  events: OrchestraAuditEvent[]
  error?: string
  error_code?: string
}

export interface OrchestraDirectiveResult {
  ok: boolean
  approved: boolean
  phase: string
  draft: string
  card?: string
  confidence: number | string | null
  error_code?: OrchestraErrorCode
  error?: string
  detail?: string
  rejected_card?: string
  forbidden_hits?: string[]
  [extra: string]: unknown
}

export interface OrchestraApproveResult {
  ok: boolean
  phase: string
  signed: boolean
  error_code?: OrchestraErrorCode
  detail: string
  error?: string
  [extra: string]: unknown
}

export type OrchestraControlKind = 'stop' | 'resume' | 'halt' | 'resume-halt' | 'enable'

export interface OrchestraControlResult {
  ok: boolean
  kind: OrchestraControlKind
  token: string
  created?: boolean
  removed?: boolean
  error_code?: OrchestraErrorCode
  error?: string
  [extra: string]: unknown
}

export interface OrchestraCardSection {
  title: '目标' | '允许改动' | '必须遵守' | '完成证据' | '禁止'
  content: string
}

export interface OrchestraDraftDetail {
  ok: boolean
  project: string
  draft: OrchestraStatusDraft
  content: string
}

export interface OrchestraCurrentDraft {
  name: string
  content: string
  parsed: OrchestraCardSection[]
  confidence: number | string | null
}

export interface OrchestraProjectSummary {
  project: string
  repo: string
  config: string
  stopped: boolean
  halted: boolean
  complete: boolean
  cycle?: { running: boolean }
  cycle_running?: boolean
  counts: OrchestraCounts & { backlog_total?: number; backlog_done?: number }
  runner_alive: boolean | null
  runner_last?: string | null
  failure_summary?: {
    phase: string
    errors: string[]
    diagnosis_state?: OrchestraDiagnosisState | null
    diagnosis_summary?: string
  } | null
  systemd?: OrchestraSystemdSummary
}

export interface OrchestraProjectsResult {
  ok: boolean
  default: string
  hidden_count?: number
  workspace_root?: string
  projects: OrchestraProjectSummary[]
  error?: string
  error_code?: OrchestraErrorCode
}

export interface OrchestraRemoveProjectResult {
  ok: boolean
  project: string
  repo: string
  removed: boolean
  default: string
  detail: string
  error?: string
  error_code?: OrchestraErrorCode
}

export interface OrchestraFactoryRequest {
  spec_path?: string
  spec_text?: string
  target_repo: string
  project_id?: string
  port?: number
  db_name?: string
  dry_run?: boolean
  force?: boolean
  async_mode?: boolean
}

export interface OrchestraRegisterRequest {
  target_repo: string
  project_id?: string
  description?: string
  evals_cmd?: string
}

export interface OrchestraRegisterSystemd {
  installed: boolean
  mode: string
  install_cmd: string
  detail: string
}

export interface OrchestraRegisterResult {
  ok: boolean
  restored?: boolean
  project: string
  repo: string
  config: string
  created: string[]
  git_initialized?: boolean
  git_committed?: boolean
  systemd: OrchestraRegisterSystemd
  systemd_install_cmd: string
  detail: string
  error?: string
  error_code?: string
  [extra: string]: unknown
}

export interface OrchestraEnqueueResult {
  ok: boolean
  project: string
  draft: string
  phase: string
  git_committed: boolean
  backlog: string
  detail: string
  error?: string
  error_code?: string
  [extra: string]: unknown
}

export interface OrchestraRunResult {
  ok: boolean
  triggered: boolean
  needs_sudo?: boolean
  project: string
  unit: string
  mode?: string
  command: string
  detail?: string
  error?: string
  error_code?: string
  [extra: string]: unknown
}

export interface OrchestraLogsResult {
  ok: boolean
  project: string
  log: string
  lines: string[]
  tail: string[]
  cycle_running: boolean
  error?: string
  error_code?: string
}

export interface OrchestraFactoryResult {
  ok: boolean
  project: string
  repo: string
  spec: string
  dry_run: boolean
  total_cards?: number | null
  first_phase?: string | null
  config_path?: string
  detail?: string
  error?: string
  error_code?: OrchestraErrorCode
  queued?: boolean
  job_id?: string
  [extra: string]: unknown
}

export interface OrchestraFactoryJob {
  job_id: string
  status: 'running' | 'succeeded' | 'failed'
  project: string
  repo: string
  spec: string
  spec_source: string
  dry_run: boolean
  stage: string
  label: string
  percent: number
  started_at: string
  finished_at?: string
  error?: string
  result?: OrchestraFactoryResult | null
}

export interface OrchestraFactoryStatusResult {
  ok: boolean
  has_job?: boolean
  job?: OrchestraFactoryJob
  error?: string
}

export interface OrchestraSystemdUnit {
  unit: string
  scope: 'user' | 'system'
  kind: 'timer' | 'service'
  role: string
  active_state: string
  sub_state: string
  unit_file_state: string
  active: boolean
  enabled: boolean
}

export interface OrchestraSystemdSummary {
  state: 'running' | 'enabled_idle' | 'stopped' | 'none'
  timers_active: number
  timers_enabled: number
  timers_total: number
  services_active: number
  services_total: number
  user_active: number
  system_active: number
  user_enabled: number
  system_enabled: number
  units: OrchestraSystemdUnit[]
}

export interface OrchestraTimersActionResult {
  ok: boolean
  project: string
  needs_sudo: boolean
  command: string
  user_stopped?: string[]
  system_stopped?: string[]
  user_started?: string[]
  system_started?: string[]
  system_pending: string[]
  skipped_runner_service?: boolean
  systemd: OrchestraSystemdSummary
  detail: string
  error?: string
  error_code?: string
}
