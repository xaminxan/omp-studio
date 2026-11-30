// 编排 store（OMP-FRONTEND-GUIDE §三）：状态快照、审计轨迹、当前草案、四个动作。
// 薄壳：所有判据在服务端（orchestra/service.py），这里只存形态、给提示、不重发、不签名。
import { defineStore } from 'pinia'
import {
  OrchestraRequestError,
  commitOrchestraWorktree,
  enqueueOrchestraDraft,
  getOrchestraAudit,
  getOrchestraDraft,
  getOrchestraLogs,
  getOrchestraProjects,
  getOrchestraStatus,
  postOrchestraApprove,
  postOrchestraControl,
  postOrchestraDirective,
  getOrchestraFactoryStatus,
  postOrchestraFactory,
  recoverOrchestraCard,
  registerOrchestraProject,
  removeOrchestraProject,
  runOrchestraCycle,
  startOrchestraTimers,
  stopOrchestraTimers,
} from '../api/orchestra'
import type {
  OrchestraApproveResult,
  OrchestraAuditEvent,
  OrchestraControlKind,
  OrchestraControlResult,
  OrchestraCurrentDraft,
  OrchestraDirectiveResult,
  OrchestraDraftDetail,
  OrchestraEnqueueResult,
  OrchestraFactoryJob,
  OrchestraFactoryRequest,
  OrchestraFactoryResult,
  OrchestraGitCommitResult,
  OrchestraLogsResult,
  OrchestraProjectSummary,
  OrchestraRecoverCardRequest,
  OrchestraRecoverCardResult,
  OrchestraRegisterRequest,
  OrchestraRegisterResult,
  OrchestraRemoveProjectResult,
  OrchestraRunResult,
  OrchestraStatus,
  OrchestraTimersActionResult,
} from '../types/orchestra'

function notice(e: unknown): string {
  if (e instanceof OrchestraRequestError) return e.message
  return e instanceof Error ? e.message : String(e)
}

// 鉴权类失败：401 两种码 + 403 forbidden。编排页据此跳登录，不渲染空骨架
// （33 卡实测：未登录时页面照常画出四张统计卡和全部面板，数据全是 0/空）。
const AUTH_CODES: Record<string, true> = {
  missing_token: true,
  invalid_token: true,
  forbidden: true,
}

function authCodeOf(e: unknown): string | null {
  if (!(e instanceof OrchestraRequestError)) return null
  return AUTH_CODES[e.code] ? e.code : null
}

export const useOrchestraStore = defineStore('orchestra', {
  state: () => ({
    projects: [] as OrchestraProjectSummary[],
    factoryJob: null as OrchestraFactoryJob | null,
    selectedProject: '' as string,
    status: null as OrchestraStatus | null,
    audit: [] as OrchestraAuditEvent[],
    currentDraft: null as OrchestraCurrentDraft | null,
    loading: false,
    error: null as string | null,
    // 鉴权类失败码（missing_token / invalid_token / forbidden）。非 null 时
    // 编排页直接跳登录，不画空骨架。
    authError: null as string | null,
    // 最近一次动作的提示（含 approve 的 unsigned / conflict 说明），由界面展示。
    notice: '',
    // 「日志」页签快照：lines 来自 GET /orchestra/logs，logsMeta 保留 cycle_running 等。
    logs: [] as string[],
    logsMeta: null as OrchestraLogsResult | null,
    logsLoading: false,
    logsError: null as string | null,
    hiddenCount: 0,
    workspaceRoot: '',
    projectsLoaded: false,
    removingProject: null as string | null,
    recoveringPhase: null as string | null,
    committingWorktree: false,
    timerBusyProject: null as string | null,
    timerSudoHint: null as { project: string; command: string; detail: string; pending: string[] } | null,
  }),
  getters: {
    counts: (s) => s.status?.counts ?? null,
    // §8：runner 心跳超时 -> 运行器离线（不是前端轮询挂了）。
    runnerAlive: (s): boolean | null => s.status?.runner.alive ?? null,
    // 鉴权失败时页面不渲染任何数据面板（骨架也不画）。
    unauthenticated: (s): boolean => s.authError !== null,
    activeProject: (s): string => s.selectedProject || s.status?.project || '',
  },
  actions: {
    async fetchProjects() {
      try {
        const res = await getOrchestraProjects()
        this.projects = res.projects ?? []
        this.hiddenCount = res.hidden_count ?? 0
        this.workspaceRoot = res.workspace_root || ''
        this.projectsLoaded = true
        const hasSelected = this.projects.some((p) => p.project === this.selectedProject)
        if (!this.selectedProject || !hasSelected) {
          this.selectedProject = res.default || this.projects[0]?.project || ''
        }
        this.authError = null
      } catch (e) {
        this.authError = authCodeOf(e)
      }
    },

    async removeProject(project: string): Promise<OrchestraRemoveProjectResult | null> {
      this.removingProject = project
      this.error = null
      this.notice = ''
      try {
        const r = await removeOrchestraProject(project)
        this.notice = r.detail
        await this.fetchProjects()
        const nextProj = r.default || this.projects[0]?.project || ''
        if (!this.selectedProject || this.selectedProject === project) {
          this.selectedProject = nextProj
        }
        if (this.selectedProject) {
          await Promise.all([
            this.fetchStatus(true, this.selectedProject),
            this.fetchAudit(20, this.selectedProject),
          ])
        } else {
          this.status = null
          this.audit = []
        }
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.removingProject = null
      }
    },


    async recoverCard(
      payload: OrchestraRecoverCardRequest,
    ): Promise<OrchestraRecoverCardResult | null> {
      const target = payload.project ?? (this.selectedProject || undefined)
      this.recoveringPhase = payload.phase
      this.error = null
      this.notice = ''
      try {
        const r = await recoverOrchestraCard({
          ...payload,
          ...(target ? { project: target } : {}),
        })
        this.notice = r.detail
        await Promise.all([
          this.fetchStatus(true, target),
          this.fetchProjects(),
          this.fetchAudit(20, target),
        ])
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.recoveringPhase = null
      }
    },

    setProject(project: string) {
      this.selectedProject = project
    },

    // 刷新状态快照。轮询也走这条；`quiet` 不翻 loading，免得每 10 秒闪一次加载态。
    async fetchStatus(quiet = false, project?: string) {
      if (!quiet) this.loading = true
      this.error = null
      const target = project ?? (this.selectedProject || undefined)
      try {
        this.status = await getOrchestraStatus(target)
        this.authError = null
      } catch (e) {
        if (e instanceof OrchestraRequestError && e.code === 'no_projects') {
          this.status = null
          this.error = null
          return
        }
        this.authError = authCodeOf(e)
        // 鉴权失败时必须清掉旧快照：否则页面拿着过期数据继续画，
        // 看起来像「引擎真的空了」而不是「你没登录」。
        if (this.authError) this.status = null
        this.error = notice(e)
      } finally {
        if (!quiet) this.loading = false
      }
    },

    async fetchAudit(limit = 20, project?: string) {
      this.loading = true
      this.error = null
      const target = project ?? (this.selectedProject || undefined)
      try {
        const body = await getOrchestraAudit(limit, target)
        this.audit = body.events ?? []
        this.authError = null
      } catch (e) {
        this.audit = []
        if (e instanceof OrchestraRequestError && e.code === 'no_projects') {
          this.error = null
          return
        }
        this.authError = authCodeOf(e)
        this.error = notice(e)
      } finally {
        this.loading = false
      }
    },

    // 读取一份草案的正文。返回 null 表示失败，原因已写进 error；
    // 预览面板自己决定展示位置，不依赖全局 notice。
    async fetchDraft(name: string, project?: string): Promise<OrchestraDraftDetail | null> {
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await getOrchestraDraft(name, target)
        this.currentDraft = {
          name: r.draft.draft,
          content: r.content,
          parsed: [],
          confidence: null,
        }
        this.authError = null
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      }
    },

    // 指令 -> 待批准草案。成功即把草案设为当前预览（正文由预览时再读，
    // 避免为一次生成把整份正文塞进状态）。
    async directive(text: string, project?: string): Promise<OrchestraDirectiveResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await postOrchestraDirective(text, target)
        if (r.ok) {
          this.currentDraft = {
            name: r.draft,
            content: '',
            parsed: [],
            confidence: r.confidence ?? null,
          }
          this.notice =
            typeof r.detail === 'string' && r.detail
              ? r.detail
              : `草案 ${r.draft} 已落 inbox/pending，等待批准`
        } else {
          // 被拒草案只留档（不可批准）：不置 currentDraft，拒因/被拒卡由页面展示。
          this.currentDraft = null
        }
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.loading = false
      }
    },

    // 批准：成功后 signed 恒为 false -> 明确提示需引擎侧签名（§8）。
    // conflict(409) 只提示等 runner 消费，绝不自动重发。
    async approve(name: string, project?: string): Promise<OrchestraApproveResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await postOrchestraApprove(name, target)
        this.notice = r.signed
          ? `草案 ${name} 已批准并签名`
          : `草案 ${name} 已投引擎邮箱，但未签名：引擎会归档为 *-unsigned.json 且不晋升，` +
            `正式批准需在引擎主机执行 omp_sign.py approve`
        return r
      } catch (e) {
        if (e instanceof OrchestraRequestError && e.code === 'conflict') {
          this.error = e.message
          this.notice = '已有未消费的 action.json：等 runner 消费或人工处置后再批准'
        } else {
          this.authError = authCodeOf(e)
          this.error = notice(e)
        }
        return null
      } finally {
        this.loading = false
      }
    },

    // 停 / 放行 / 暂停 / 解除暂停：只动引擎既有令牌，成功后刷新快照。
    async control(
      kind: OrchestraControlKind,
      project?: string,
    ): Promise<OrchestraControlResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await postOrchestraControl(kind, target)
        this.notice = `${kind} -> ${r.token}`
        void this.fetchStatus(true, target)
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.loading = false
      }
    },

    async pollFactoryJob(jobId: string): Promise<OrchestraFactoryResult | null> {
      while (true) {
        await new Promise((res) => setTimeout(res, 2000))
        try {
          const st = await getOrchestraFactoryStatus(jobId)
          if (!st.ok || !st.job) continue
          this.factoryJob = st.job
          if (st.job.status === 'succeeded') {
            const res = st.job.result || {
              ok: true,
              project: st.job.project,
              repo: st.job.repo,
              spec: st.job.spec,
              dry_run: st.job.dry_run,
              detail: st.job.label,
            }
            this.notice = res.detail || st.job.label || `项目 ${st.job.project} 建仓完成`
            await this.fetchProjects()
            if (!st.job.dry_run && st.job.project) {
              this.selectedProject = st.job.project
              await Promise.all([this.fetchStatus(true, st.job.project), this.fetchLogs(120, st.job.project)])
            }
            return res
          }
          if (st.job.status === 'failed') {
            this.error = st.job.error || st.job.label || '自动建仓失败'
            return null
          }
        } catch (e) {
          this.error = notice(e)
          return null
        }
      }
    },

    async factory(req: OrchestraFactoryRequest): Promise<OrchestraFactoryResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      try {
        const r = await postOrchestraFactory({ ...req, async_mode: true })
        if (r.queued && r.job_id) {
          this.factoryJob = {
            job_id: r.job_id,
            status: 'running',
            project: r.project,
            repo: r.repo,
            spec: r.spec,
            spec_source: String(r.spec_source || 'auto_discovered'),
            dry_run: !!req.dry_run,
            stage: 'queued',
            label: r.detail || '已提交后台自动建仓…',
            percent: 5,
            started_at: new Date().toISOString(),
          }
          this.notice = r.detail || `正在后台自动建仓 ${r.project}…`
          return await this.pollFactoryJob(r.job_id)
        }
        this.notice = r.detail || `项目 ${r.project} 建仓完成`
        void this.fetchProjects()
        if (!req.dry_run && r.project) {
          this.selectedProject = r.project
          void this.fetchStatus(true, r.project)
        }
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.loading = false
      }
    },

    // 快速纳管已存在目录：成功后刷新项目列表并切到新项目，让用户马上看到它的状态。
    async register(req: OrchestraRegisterRequest): Promise<OrchestraRegisterResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      try {
        const r = await registerOrchestraProject(req)
        this.notice = r.detail || `项目 ${r.project} 已纳管`
        await this.fetchProjects()
        this.selectedProject = r.project
        void this.fetchStatus(true, r.project)
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.loading = false
      }
    },

    // 草案入队：服务端写 docs/omp-backlog.json 并（git 仓库时）提交。
    // notice 明说是否真的进队列、是否已提交，避免把「仅写盘」说成「已提交」。
    async enqueue(draft: string, project?: string): Promise<OrchestraEnqueueResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await enqueueOrchestraDraft(draft, target)
        this.notice =
          `${r.detail}；目标文件：${r.backlog}` +
          (r.git_committed ? '（已提交）' : '（未提交，仅写盘）')
        void this.fetchStatus(true, target)
        void this.fetchAudit(20, target)
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.loading = false
      }
    },

    // 立即运行：只有 triggered=true 才算启动；needs_sudo 时照实给出主机命令，
    // notice 以「未启动」开头，界面不得显示成功。
    async run(project?: string): Promise<OrchestraRunResult | null> {
      this.loading = true
      this.error = null
      this.notice = ''
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await runOrchestraCycle(target)
        if (r.ok && r.triggered) {
          this.notice = `已触发 ${r.unit}（${r.mode || 'system'}）：${r.command}`
          void this.fetchStatus(true, target)
        } else if (r.needs_sudo) {
          this.notice =
            `未启动：需要 sudo 权限，请在编排主机执行：${r.command}` +
            (r.detail ? `（${r.detail}）` : '')
        } else {
          this.notice = `未启动：${r.detail || 'runner 未响应'}`
        }
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.loading = false
      }
    },

    clearTimerSudoHint() {
      this.timerSudoHint = null
    },

    async stopTimers(
      project?: string,
      options?: { disable?: boolean; stop_services?: boolean; include_runner_service?: boolean },
    ): Promise<OrchestraTimersActionResult | null> {
      const target = project ?? (this.selectedProject || undefined)
      this.timerBusyProject = target || '__default__'
      this.error = null
      this.notice = ''
      try {
        const r = await stopOrchestraTimers(target, options)
        this.notice = r.detail
        if (r.needs_sudo && r.command) {
          this.timerSudoHint = {
            project: r.project,
            command: r.command,
            detail: r.detail,
            pending: r.system_pending ?? [],
          }
        } else if (this.timerSudoHint?.project === r.project) {
          this.timerSudoHint = null
        }
        await Promise.all([
          this.fetchProjects(),
          target === this.activeProject || !target ? this.fetchStatus(true, target) : Promise.resolve(),
        ])
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.timerBusyProject = null
      }
    },

    async startTimers(project?: string): Promise<OrchestraTimersActionResult | null> {
      const target = project ?? (this.selectedProject || undefined)
      this.timerBusyProject = target || '__default__'
      this.error = null
      this.notice = ''
      try {
        const r = await startOrchestraTimers(target)
        this.notice = r.detail
        if (r.needs_sudo && r.command) {
          this.timerSudoHint = {
            project: r.project,
            command: r.command,
            detail: r.detail,
            pending: r.system_pending ?? [],
          }
        } else if (this.timerSudoHint?.project === r.project) {
          this.timerSudoHint = null
        }
        await Promise.all([
          this.fetchProjects(),
          target === this.activeProject || !target ? this.fetchStatus(true, target) : Promise.resolve(),
        ])
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.timerBusyProject = null
      }
    },

    // 读 runner.log 末尾；轮询日志独立 loading，不翻全局 loading 免得整页闪。
    async fetchLogs(lines = 160, project?: string): Promise<OrchestraLogsResult | null> {
      this.logsLoading = true
      this.logsError = null
      const target = project ?? (this.selectedProject || undefined)
      try {
        const r = await getOrchestraLogs(lines, target)
        this.logsMeta = r
        this.logs = r.lines ?? r.tail ?? []
        this.authError = null
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.logsError = notice(e)
        this.logs = []
        this.logsMeta = null
        return null
      } finally {
        this.logsLoading = false
      }
    },

    async commitWorktree(message?: string, project?: string): Promise<OrchestraGitCommitResult | null> {
      const target = project ?? (this.selectedProject || undefined)
      this.committingWorktree = true
      this.error = null
      this.notice = ''
      try {
        const r = await commitOrchestraWorktree(message, target)
        this.notice = r.detail
        await Promise.all([
          this.fetchStatus(true, target),
          this.fetchProjects(),
          this.fetchAudit(20, target),
        ])
        return r
      } catch (e) {
        this.authError = authCodeOf(e)
        this.error = notice(e)
        return null
      } finally {
        this.committingWorktree = false
      }
    },
  },
})
