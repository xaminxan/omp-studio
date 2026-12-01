<script setup lang="ts">
// 编排页（OMP-FRONTEND-GUIDE §2.1 / FRONTEND-REDESIGN-V2 §4）。
// 结构：页头（运行概览条 + 项目选择 + 刷新）→ 页签（草稿 / 阶段 / 审计 / 签名）
// → 正文（常驻运行控制 + 当前页签的面板）。数据全部来自 store 与
// useOrchestraStatus 的 10s 轮询；本页只编排布局、把事件转成 store 调用，
// 不发直接请求，不做判据。
import { computed, nextTick, onMounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NPopconfirm,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpin,
  NSpace,
  NSwitch,
  NTag,
  useMessage,
} from 'naive-ui'
import { useOrchestraStatus } from '../composables/useOrchestraStatus'
import { useOrchestraStore } from '../stores/orchestra'
import ConsolePage from '../components/layout/ConsolePage.vue'
import type { OrchestraAuditEvent, OrchestraRecoverAction, OrchestraStatusCard, OrchestraStatusDraft } from '../types/orchestra'
import PhaseCardTable from '../components/orchestra/PhaseCardTable.vue'
import DraftList from '../components/orchestra/DraftList.vue'
import DraftPreviewModal from '../components/orchestra/DraftPreviewModal.vue'
import ControlButtons from '../components/orchestra/ControlButtons.vue'
import AuditTimeline from '../components/orchestra/AuditTimeline.vue'
import SignatureGatePanel from '../components/orchestra/SignatureGatePanel.vue'
import ProjectTimersPanel from '../components/orchestra/ProjectTimersPanel.vue'
import { formatTs } from '../utils/time'

const store = useOrchestraStore()
const message = useMessage()
const route = useRoute()
const router = useRouter()

// 页签分五块：草稿（待办）/ 阶段（卡表）/ 审计（时间线）/ 签名（门禁说明）/ 日志。
// 运行控制、添加项目与「输入编程需求」不占页签，常驻正文顶部，任何页签下都能操作。
type OrcTab = 'drafts' | 'phases' | 'audit' | 'signature' | 'logs'
const TABS: ReadonlyArray<{ key: OrcTab; label: string }> = [
  { key: 'drafts', label: '草稿' },
  { key: 'phases', label: '阶段' },
  { key: 'audit', label: '审计' },
  { key: 'signature', label: '签名' },
  { key: 'logs', label: '日志' },
]
const tab = ref<OrcTab>('drafts')

// 未登录 / 无权限：直接打回登录页，并把当前地址带上以便登录后回跳。
// 判据只在 store.authError（由 http 的 401/403 error_code 归一而来）——
// 页面不自查 localStorage，否则「有 token 但已失效」就被判成已登录。
const redirecting = ref(false)
watch(
  () => store.authError,
  (code) => {
    if (!code || redirecting.value) return
    redirecting.value = true
    localStorage.removeItem('omp_studio_token')
    const back = route.fullPath.startsWith('/login') ? '/' : route.fullPath
    void router.replace({ name: 'login', query: { next: back } })
  },
  { immediate: true },
)

// status：immediate 首轮 + 10s 轮询；页面内没有第二个轮询源。
useOrchestraStatus()

const auditLimit = ref(20)
const busy = ref(false)
// 预览正文是读端点的一次性请求：打开即读，不缓存、不轮询。
// seq 防止「先点 A 再点 B，A 的慢响应覆盖 B」。
const preview = reactive({
  show: false,
  draft: null as OrchestraStatusDraft | null,
  content: null as string | null,
  error: '',
  loading: false,
  confidence: null as number | string | null,
})
let previewSeq = 0
const addOpen = ref(false)
const addBusy = ref(false)
const addCardRef = ref<{ $el?: HTMLElement } | null>(null)
// 两个接入模式：register = 快速纳管已有目录；factory = 0→1 Spec 建仓。
const addMode = ref<'register' | 'factory'>('factory')
const registerForm = reactive({
  target_repo: '',
  project_id: '',
  description: '',
})
const factoryForm = reactive({
  spec_source: 'auto' as 'auto' | 'text' | 'path',
  spec_text: '',
  spec_path: '',
  target_repo: '',
  project_id: '',
  port: null as number | null,
  db_name: '',
  dry_run: false,
  force: false,
})

// 常驻「输入编程需求」：自然语言 -> directive 生成草案 -> 自动打开预览。
const demandText = ref('')
const demandBusy = ref(false)
const runBusy = ref(false)
const commitMsg = ref('')

async function onCommitWorktree() {
  const r = await store.commitWorktree(commitMsg.value)
  if (r?.ok) {
    commitMsg.value = ''
    message.success(r.detail)
  } else if (store.error) {
    message.error(store.error)
  }
}

const projectOptions = computed(() =>
  store.projects.map((p) => {
    const total = p.counts.total
    const done = p.counts.done
    const mark = p.complete
      ? '[完成]'
      : (p.cycle?.running ?? p.cycle_running)
        ? '[运行]'
        : p.stopped || p.halted
          ? '[停]'
          : '[空闲]'
    const sd = p.systemd
    const timerMark = !sd || sd.state === 'none'
      ? ''
      : sd.state === 'running'
        ? ` · Timer ${sd.timers_active}/${sd.timers_total}`
        : sd.state === 'enabled_idle'
          ? ' · Timer待触发'
          : ' · 后台已停'
    return {
      label: `${mark} ${p.project} (${done}/${total})${timerMark}`,
      value: p.project,
    }
  }),
)

async function onSelectProject(project: string) {
  store.setProject(project)
  await Promise.all([
    store.fetchStatus(false, project),
    store.fetchAudit(auditLimit.value, project),
  ])
}

// 手动刷新只重取既有三个读端点，行为与轮询/首轮一致。
async function refreshAll() {
  await Promise.all([
    store.fetchStatus(false),
    store.fetchAudit(auditLimit.value),
    store.fetchProjects(),
  ])
}

async function onRegisterSubmit() {
  if (!registerForm.target_repo.trim()) {
    message.warning('请填写项目目录路径')
    return
  }
  addBusy.value = true
  try {
    const res = await store.register({
      target_repo: registerForm.target_repo.trim(),
      ...(registerForm.project_id.trim() ? { project_id: registerForm.project_id.trim() } : {}),
      ...(registerForm.description.trim() ? { description: registerForm.description.trim() } : {}),
    })
    if (res) {
      message.success(res.detail || `项目 ${res.project} 已纳管`)
      registerForm.description = ''
      addOpen.value = false
    } else if (store.error) {
      message.error(store.error)
    }
  } finally {
    addBusy.value = false
  }
}

const workspacePrefix = computed(() => (store.workspaceRoot || '/path/to/workspace').replace(/\/+$/, ''))

async function onFactorySubmit() {
  if (!factoryForm.target_repo.trim()) {
    message.warning(`请填写项目文件夹路径（如 ${workspacePrefix.value}/my-app）`)
    return
  }
  if (factoryForm.spec_source === 'text' && !factoryForm.spec_text.trim()) {
    message.warning('请粘贴需求正文，或切回「自动识别目录内 .md」')
    return
  }
  if (factoryForm.spec_source === 'path' && !factoryForm.spec_path.trim()) {
    message.warning('请填写 .md 说明书路径，或切回「自动识别目录内 .md」')
    return
  }
  addBusy.value = true
  try {
    const res = await store.factory({
      target_repo: factoryForm.target_repo.trim(),
      ...(factoryForm.spec_source === 'text'
        ? { spec_text: factoryForm.spec_text.trim() }
        : factoryForm.spec_source === 'path'
          ? { spec_path: factoryForm.spec_path.trim() }
          : {}),
      ...(factoryForm.project_id.trim() ? { project_id: factoryForm.project_id.trim() } : {}),
      ...(factoryForm.port ? { port: factoryForm.port } : {}),
      ...(factoryForm.db_name.trim() ? { db_name: factoryForm.db_name.trim() } : {}),
      dry_run: factoryForm.dry_run,
      force: factoryForm.force,
    })
    if (res) {
      message.success(res.detail || `项目 ${res.project} 完成`)
      if (!factoryForm.dry_run) addOpen.value = false
    } else if (store.error) {
      message.error(store.error)
    }
  } finally {
    addBusy.value = false
  }
}

async function onAddSubmit() {
  if (addMode.value === 'register') await onRegisterSubmit()
  else await onFactorySubmit()
}

// 需求 -> 草案：directive 成功后立即打开预览弹窗，用户不用再从列表里找。
// 被拒（card_rejected）不抛：拒因/命中词/被拒卡正文留在需求卡下方，输入不清空。
const demandRejected = ref<{ reason: string; card: string; draft: string; detail: string; hits?: string } | null>(null)

async function onGenerateDemand() {
  const text = demandText.value.trim()
  if (!text) {
    message.warning('请输入编程需求')
    return
  }
  demandBusy.value = true
  demandRejected.value = null
  try {
    const r = await store.directive(text)
    if (!r) {
      report()
      return
    }
    if (!r.ok) {
      // 草案被静态校验拒绝：展示拒因与被拒卡正文，让用户对照改写需求。
      const hits = Array.isArray(r.forbidden_hits) ? (r.forbidden_hits as string[]).join('、') : ''
      demandRejected.value = {
        reason: r.error || '草案被引擎校验拒绝',
        card: typeof r.rejected_card === 'string' ? r.rejected_card : '',
        draft: r.card || '',
        detail: r.detail || '',
        hits,
      }
      message.error(r.error || '草案校验失败，请对照拒因改写需求')
      return
    }
    message.success(store.notice || `草案 ${r.draft} 已生成`)
    demandText.value = ''
    void store.fetchStatus(true)
    void store.fetchAudit(auditLimit.value)
    if (r.draft) {
      await onPreview({
        draft: r.draft,
        phase: r.phase || '',
        ts: new Date().toISOString(),
        rejected: false,
        approvable: true,
      })
    }
  } finally {
    demandBusy.value = false
  }
}

// 立即运行：只有 triggered=true 才报成功；needs_sudo 时把主机命令原样提示。
async function onRun() {
  runBusy.value = true
  try {
    const r = await store.run()
    if (r?.ok && r.triggered) {
      message.success(store.notice)
      setTimeout(() => {
        void store.fetchStatus(true)
        void store.fetchLogs(120)
      }, 2200)
      setTimeout(() => {
        void store.fetchStatus(true)
        if (store.status?.gate_red) {
          message.error(`基线门禁阻断：${store.status.gate_red.log_tail?.[0] || store.status.gate_red.text}`)
        }
      }, 4500)
    } else if (r?.needs_sudo) message.warning(store.notice)
    else if (store.error) message.error(store.error)
    else if (r) message.warning(store.notice || 'runner 未启动')
  } finally {
    runBusy.value = false
  }
}

// 入队（可选立刻开跑）。入队成功才关闭预览，失败原因留在弹窗/页面上。
async function enqueueDraft(d: OrchestraStatusDraft, thenRun: boolean): Promise<boolean> {
  busy.value = true
  try {
    const r = await store.enqueue(d.draft)
    if (!r) {
      report()
      return false
    }
    message.success(store.notice)
    if (thenRun) {
      const run = await store.run()
      if (run?.ok && run.triggered) message.success(store.notice)
      else if (store.error) message.error(store.error)
      else message.warning(store.notice || '已入队，但 runner 未启动')
    }
    await Promise.all([store.fetchStatus(true), store.fetchAudit(auditLimit.value)])
    return true
  } finally {
    busy.value = false
  }
}

async function onEnqueue(d: OrchestraStatusDraft) {
  await enqueueDraft(d, false)
}

async function onEnqueueRun(d: OrchestraStatusDraft) {
  await enqueueDraft(d, true)
}

async function onPreviewEnqueue() {
  if (!preview.draft) return
  if (await enqueueDraft(preview.draft, false)) closePreview()
}

async function onPreviewEnqueueRun() {
  if (!preview.draft) return
  if (await enqueueDraft(preview.draft, true)) closePreview()
}

const logReverse = ref(true)
const displayLogs = computed(() =>
  logReverse.value ? [...store.logs].reverse() : store.logs,
)

function loadLogs() {
  void store.fetchLogs(160)
}

// 打开日志页签立即读一次；之后由 status 轮询（ts 变化）在运行中顺带刷新。
watch(tab, (t) => {
  if (t === 'logs') loadLogs()
})
watch(
  () => store.status?.ts,
  () => {
    if (tab.value === 'logs' && store.status?.cycle?.running) loadLogs()
  },
)

// 运行概览条：周期 / 运行器 / 当前阶段 / 计划标识 / 更新时间，全部来自 status 快照。
const engineTag = computed(() => {
  if (store.status?.stopped) return { text: '已停止', type: 'warning' as const }
  if (store.status?.halted) return { text: '已暂停', type: 'warning' as const }
  if (store.status?.cycle?.running) return { text: '运行中', type: 'success' as const }
  return { text: '空闲', type: 'default' as const }
})

const runnerTag = computed(() => {
  const r = store.status?.runner
  if (r?.state === 'running') return { text: '运行中（心跳正常）', type: 'success' as const }
  if (r?.state === 'idle') return { text: '空闲待命', type: 'default' as const }
  const alive = store.runnerAlive
  if (alive === null) return { text: '无心跳记录', type: 'default' as const }
  return alive
    ? { text: '心跳正常', type: 'success' as const }
    : { text: '离线', type: 'error' as const }
})

const timerTag = computed(() => {
  const sd = store.status?.systemd
  if (!sd || sd.state === 'none') return { text: '无定时器', type: 'default' as const }
  if (sd.state === 'running') {
    const svc = sd.services_active > 0 ? `+${sd.services_active}服务` : ''
    return { text: `运行中 (${sd.timers_active}/${sd.timers_total}${svc})`, type: 'success' as const }
  }
  if (sd.state === 'enabled_idle') {
    return { text: `待触发 (${sd.timers_enabled}/${sd.timers_total})`, type: 'warning' as const }
  }
  return { text: `已停止 (0/${sd.timers_total})`, type: 'default' as const }
})

async function onStopTimers(project: string) {
  const r = await store.stopTimers(project)
  if (!r) {
    report()
    return
  }
  if (r.needs_sudo) message.warning(r.detail)
  else message.success(r.detail)
}

async function onStartTimers(project: string) {
  const r = await store.startTimers(project)
  if (!r) {
    report()
    return
  }
  if (r.needs_sudo) message.warning(r.detail)
  else message.success(r.detail)
}

async function onRemoveProject(project: string) {
  const r = await store.removeProject(project)
  if (!r) {
    report()
    return
  }
  message.success(r.detail)
}

async function onOpenAdd() {
  addMode.value = 'factory'
  addOpen.value = true
  await nextTick()
  addCardRef.value?.$el?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
}

const pendingDrafts = computed(() => store.status?.drafts ?? [])
const failedCards = computed(() =>
  (store.status?.cards ?? []).filter((c) => c.status === 'failed'),
)
const runTriggerDisabled = computed(
  () =>
    runBusy.value ||
    !!store.status?.cycle?.running ||
    !!store.status?.stopped ||
    !!store.status?.halted,
)

function diagMeta(state?: string | null): {
  label: string
  type: 'warning' | 'info' | 'error' | 'default'
} {
  if (state === 'waiting_llm') return { label: '等待 LLM 诊断中', type: 'warning' }
  if (state === 'action_pending') return { label: '已生成恢复动作，待执行', type: 'info' }
  if (state === 'stopped_by_llm') return { label: 'LLM 裁决 STOP（需人工介入）', type: 'error' }
  if (state === 'diagnosed') return { label: 'LLM 已诊断，待重跑', type: 'info' }
  return { label: '待排查', type: 'default' }
}


const hintEditorPhase = ref<string | null>(null)
const hintText = ref('')
const triggerAfterRecover = ref(true)

function isRecommended(fc: OrchestraStatusCard, action: OrchestraRecoverAction): boolean {
  return fc.recommendation?.action === action
}

function openHintEditor(fc: OrchestraStatusCard) {
  if (hintEditorPhase.value === fc.phase) {
    hintEditorPhase.value = null
    return
  }
  hintEditorPhase.value = fc.phase
  hintText.value = fc.recommendation?.suggested_hint || fc.root_cause || ''
}

async function onRecoverCard(
  fc: OrchestraStatusCard,
  action: OrchestraRecoverAction,
  customHint?: string,
) {
  const hintVal = action === 'retry_with_hint' ? (customHint ?? hintText.value).trim() : customHint
  if (action === 'retry_with_hint' && !hintVal) {
    message.warning('请先写一句给 OMP 的修正提示')
    return
  }
  const r = await store.recoverCard({
    phase: fc.phase,
    action,
    hint: hintVal,
    trigger_run:
      action === 'retry' || action === 'retry_with_hint' ? triggerAfterRecover.value : false,
  })
  if (r?.ok) {
    message.success(r.detail)
    if (hintEditorPhase.value === fc.phase) {
      hintEditorPhase.value = null
      hintText.value = ''
    }
  } else if (store.error) {
    message.error(store.error)
  }
}

function openLogsTab() {
  tab.value = 'logs'
}

// 概览进度：只做展示，不参与控制。分母为 0 时按 0% 处理，避免 NaN。
const progress = computed(() => {
  const total = store.counts?.total ?? 0
  const done = store.counts?.done ?? 0
  return {
    total,
    done,
    pct: total > 0 ? Math.round((done / total) * 100) : 0,
  }
})

// 「阶段」一栏取第一张未完成的卡（cards 顺序即引擎阶段顺序）。
// 全部完成就明说完成，不拿最后一张卡冒充「当前」。
const currentPhase = computed(() => {
  const cards = store.status?.cards ?? []
  const running = cards.find((c) => c.status === 'running')
  if (running) return `${running.phase}（正在运行中）`
  const next = cards.find((c) => c.status !== 'done')
  if (next) return next.phase
  return cards.length ? '全部完成' : '—'
})

// 计划标识：编排以项目配置（configs/<项目>.env）为计划单位，status 无独立 plan 字段，
// 这里显示当前项目 id，不虚构 plan id。
const planId = computed(() => store.activeProject || store.status?.project || '—')

const stageCounts = computed(() => {
  const c = store.counts
  if (!c) return '暂无计数'
  const runPart = c.running ? ` · 运行中 ${c.running}` : ''
  return `总计 ${c.total} · 完成 ${c.done}${runPart} · 失败 ${c.failed} · 排队 ${c.queued}`
})

const approvableCount = computed(
  () => pendingDrafts.value.filter((d) => d.approvable && !d.rejected).length,
)
const rejectedCount = computed(() => pendingDrafts.value.filter((d) => d.rejected).length)

// 最近一条 approve 审计（service.py:_audit 的 verb="approve"），给签名门禁面板用。
const lastApproval = computed<OrchestraAuditEvent | null>(
  () => store.audit.find((e) => e.verb === 'approve') ?? null,
)

function tabCount(key: OrcTab): number {
  if (key === 'drafts') return pendingDrafts.value.length
  if (key === 'phases') return store.status?.cards?.length ?? 0
  if (key === 'audit') return store.audit.length
  if (key === 'logs') return store.logs.length
  return 0
}

async function refreshAudit(limit: number) {
  auditLimit.value = limit
  await store.fetchAudit(limit)
}

onMounted(async () => {
  await store.fetchProjects()
  if (store.selectedProject || store.projects.length > 0) {
    await Promise.all([
      store.fetchStatus(false),
      store.fetchAudit(auditLimit.value),
    ])
  } else if (store.projectsLoaded && !store.authError) {
    addOpen.value = true
  }
})

// 提示统一走 store.notice / store.error，页面只转成 toast，不自行解释错误码。
function report() {
  if (store.error) message.error(store.error)
  else if (store.notice) message.info(store.notice)
}

async function approveDraft(d: OrchestraStatusDraft): Promise<boolean> {
  busy.value = true
  try {
    const r = await store.approve(d.draft)
    if (r) {
      report()
      // 批准后草案已被引擎消费或归档，刷新两侧快照。
      await Promise.all([store.fetchStatus(true), store.fetchAudit(auditLimit.value)])
      return true
    }
    report()
    return false
  } finally {
    busy.value = false
  }
}

async function onApprove(d: OrchestraStatusDraft) {
  await approveDraft(d)
}

async function onControl(kind: Parameters<typeof store.control>[0]) {
  busy.value = true
  try {
    await store.control(kind)
    report()
  } finally {
    busy.value = false
  }
}

// 预览：打开即读正文（只读端点），加载失败留在弹窗里说明；
// 批准按钮在正文读到之前禁用，避免没看见正文就盲投。
async function onPreview(d: OrchestraStatusDraft) {
  const seq = ++previewSeq
  preview.draft = d
  preview.content = null
  preview.error = ''
  preview.loading = true
  preview.show = true
  const r = await store.fetchDraft(d.draft)
  if (seq !== previewSeq) return
  preview.loading = false
  if (r) {
    preview.draft = r.draft
    preview.content = r.content
  } else {
    preview.error = store.error || '读取草案正文失败'
  }
}

async function onPreviewApprove() {
  const d = preview.draft
  if (!d) return
  if (await approveDraft(d)) preview.show = false
  else preview.error = store.error || '批准失败'
}

function closePreview() {
  preview.show = false
  previewSeq += 1
}

// 查看证据：证据文件约定 report/evidence/<phase>.md，复制路径方便在编辑器/终端打开。
async function onEvidence(phase: string) {
  const path = `report/evidence/${phase}.md`
  try {
    await navigator.clipboard.writeText(path)
    message.success(`已复制证据路径：${path}`)
  } catch {
    message.info(`证据路径：${path}`)
  }
}
</script>

<template>
  <!-- 鉴权失败：不画任何面板，正在跳登录页。 -->
  <main v-if="store.authError" class="auth-redirect">
    <p class="muted">需要登录，正在跳转到登录页…</p>
  </main>

  <ConsolePage
    v-else
    title="编排"
    subtitle="状态每 10 秒轮询；控制只动引擎令牌，批准只投递邮箱，签名只在引擎主机完成"
  >
    <template #actions>
      <NSelect
        v-if="projectOptions.length"
        :value="store.activeProject"
        :options="projectOptions"
        size="small"
        style="min-width: 210px"
        placeholder="选择项目"
        @update:value="onSelectProject"
      />
      <NButton
        size="small"
        :loading="store.loading"
        title="刷新状态、审计与项目列表"
        aria-label="刷新状态、审计与项目列表"
        @click="refreshAll"
      >
        刷新
      </NButton>
    </template>

    <template #tabs>
      <button
        v-for="t in TABS"
        :id="`orc-tab-${t.key}`"
        :key="t.key"
        type="button"
        role="tab"
        class="tab-btn"
        :aria-selected="tab === t.key"
        :aria-controls="`orc-panel-${t.key}`"
        :tabindex="tab === t.key ? 0 : -1"
        @click="tab = t.key"
      >
        {{ t.label }}
        <span v-if="tabCount(t.key)" class="tab-count">{{ tabCount(t.key) }}</span>
      </button>
    </template>

    <ProjectTimersPanel
      :projects="store.projects"
      :active-project="store.activeProject"
      :busy-project="store.timerBusyProject"
      :removing-project="store.removingProject"
      :hidden-count="store.hiddenCount"
      :sudo-hint="store.timerSudoHint"
      @select="onSelectProject"
      @stop-timers="onStopTimers"
      @start-timers="onStartTimers"
      @remove-project="onRemoveProject"
      @open-add="onOpenAdd"
      @dismiss-sudo="store.clearTimerSudoHint()"
    />

    <section class="run-strip" role="group" aria-label="运行概览">
      <div class="run-cell">
        <span class="run-k">周期</span>
        <span class="run-v">
          <span class="run-dot" :class="`run-dot--${engineTag.type}`" aria-hidden="true" />
          {{ engineTag.text }}
        </span>
      </div>
      <div class="run-cell">
        <span class="run-k">运行器</span>
        <span class="run-v">
          <span class="run-dot" :class="`run-dot--${runnerTag.type}`" aria-hidden="true" />
          {{ runnerTag.text }}
        </span>
      </div>
      <div class="run-cell">
        <span class="run-k">阶段</span>
        <span class="run-v" :title="currentPhase">{{ currentPhase }}</span>
      </div>
      <div class="run-cell">
        <span class="run-k">计划</span>
        <span class="run-v" :title="`配置单位：configs/${planId}.env`">{{ planId }}</span>
      </div>
      <div class="run-cell">
        <span class="run-k">后台 Timer</span>
        <span class="run-v">
          <span class="run-dot" :class="`run-dot--${timerTag.type}`" aria-hidden="true" />
          {{ timerTag.text }}
        </span>
      </div>
      <div class="run-cell">
        <span class="run-k">更新</span>
        <span class="run-v">{{ formatTs(store.status?.ts ?? '') }}</span>
      </div>
    </section>

    <NAlert
      v-if="failedCards.length"
      type="error"
      class="fail-alert"
      :bordered="true"
    >
      <template #header>
        <div class="fail-head">
          <span>当前存在 {{ failedCards.length }} 张失败卡（自动阻塞后续调度）</span>
          <NButton size="tiny" tertiary @click="openLogsTab">查看完整日志</NButton>
        </div>
      </template>
      <div class="fail-list">
        <div v-for="fc in failedCards" :key="fc.phase" class="fail-item">
          <div class="fail-title-row">
            <strong class="fail-phase">{{ fc.phase }}</strong>
            <NTag size="tiny" :type="diagMeta(fc.diagnosis_state).type">
              {{ diagMeta(fc.diagnosis_state).label }}
            </NTag>
            <span class="muted">
              失败 {{ fc.fails }} 次
              <template v-if="fc.autoresolve_count"> · 自动修复 {{ fc.autoresolve_count }}/3</template>
              <template v-if="fc.failed_ts"> · {{ formatTs(fc.failed_ts) }}</template>
            </span>
          </div>
          <ul v-if="fc.errors?.length" class="fail-errors">
            <li v-for="(errMsg, idx) in fc.errors" :key="idx">{{ errMsg }}</li>
          </ul>
          <p v-if="fc.diagnosis_summary" class="fail-diag">{{ fc.diagnosis_summary }}</p>

          <div v-if="fc.recommendation" class="fail-advice">
            <div class="fail-advice-title">
              <NTag size="tiny" type="warning">💡 小白建议</NTag>
              <strong>{{ fc.recommendation.title }}</strong>
            </div>
            <p class="fail-advice-reason">{{ fc.recommendation.reason }}</p>
          </div>

          <div class="fail-actions">
            <NButton
              size="tiny"
              :type="isRecommended(fc, 'retry') ? 'primary' : 'default'"
              :secondary="!isRecommended(fc, 'retry')"
              :loading="store.recoveringPhase === fc.phase"
              :disabled="!!store.status?.cycle?.running || (store.recoveringPhase !== null && store.recoveringPhase !== fc.phase)"
              @click="onRecoverCard(fc, 'retry')"
            >
              🔄 重置并重试{{ isRecommended(fc, 'retry') ? '（推荐）' : '' }}
            </NButton>

            <NButton
              size="tiny"
              :type="isRecommended(fc, 'retry_with_hint') ? 'primary' : 'default'"
              :secondary="!isRecommended(fc, 'retry_with_hint')"
              :disabled="!!store.status?.cycle?.running || (store.recoveringPhase !== null && store.recoveringPhase !== fc.phase)"
              @click="openHintEditor(fc)"
            >
              ✍️ 带提示重跑{{ isRecommended(fc, 'retry_with_hint') ? '（推荐）' : '' }}
            </NButton>

            <NButton
              size="tiny"
              :type="isRecommended(fc, 'rediagnose') ? 'primary' : 'default'"
              :secondary="!isRecommended(fc, 'rediagnose')"
              :loading="store.recoveringPhase === fc.phase"
              :disabled="!!store.status?.cycle?.running || (store.recoveringPhase !== null && store.recoveringPhase !== fc.phase)"
              @click="onRecoverCard(fc, 'rediagnose')"
            >
              🩺 重新诊断{{ isRecommended(fc, 'rediagnose') ? '（推荐）' : '' }}
            </NButton>

            <NPopconfirm
              positive-text="确认标为完成"
              negative-text="取消"
              @positive-click="onRecoverCard(fc, 'mark_done')"
            >
              <template #trigger>
                <NButton
                  size="tiny"
                  :type="isRecommended(fc, 'mark_done') ? 'primary' : 'warning'"
                  :secondary="!isRecommended(fc, 'mark_done')"
                  :loading="store.recoveringPhase === fc.phase"
                  :disabled="!!store.status?.cycle?.running || (store.recoveringPhase !== null && store.recoveringPhase !== fc.phase)"
                >
                  ✅ 人工标为完成{{ isRecommended(fc, 'mark_done') ? '（推荐）' : '' }}
                </NButton>
              </template>
              确认卡 {{ fc.phase }} 的代码与测试已实际达标？标为完成后会跳过本卡并解除后续调度阻塞。
            </NPopconfirm>

            <NCheckbox v-model:checked="triggerAfterRecover" size="small" class="fail-run-check">
              重置后立即跑一轮
            </NCheckbox>
          </div>

          <div v-if="hintEditorPhase === fc.phase" class="fail-hint-box">
            <NInput
              v-model:value="hintText"
              type="textarea"
              :autosize="{ minRows: 2, maxRows: 5 }"
              placeholder="用一句人话告诉 OMP 下一轮怎么做（例如：文件在 report/ 下，请先 git add -f 再提交）"
            />
            <div class="fail-hint-actions">
              <NButton
                size="tiny"
                type="primary"
                :loading="store.recoveringPhase === fc.phase"
                @click="onRecoverCard(fc, 'retry_with_hint')"
              >
                提交提示并重跑
              </NButton>
              <NButton size="tiny" quaternary @click="hintEditorPhase = null">取消</NButton>
            </div>
          </div>

          <pre v-if="fc.log_tail?.length" class="fail-tail">{{ (logReverse ? [...fc.log_tail].reverse() : fc.log_tail).join('\n') }}</pre>
        </div>
      </div>
    </NAlert>

    <NAlert
      v-if="store.factoryJob && store.factoryJob.status === 'running'"
      type="info"
      :title="`正在后台自动建仓：${store.factoryJob.project} (${store.factoryJob.percent}%)`"
      style="margin-bottom: 10px"
    >
      {{ store.factoryJob.label }} · 说明书：{{ store.factoryJob.spec }}
    </NAlert>
    <NAlert
      v-if="store.status?.worktree?.dirty && !store.status?.cycle?.running"
      type="warning"
      :title="`工作区有 ${store.status.worktree.count} 项未提交改动（会阻塞入队与无人值守执行）`"
      style="margin-bottom: 10px"
    >
      <div class="muted" style="margin-bottom: 6px">
        OMP 要求入队和执行前 Git 工作区干净，避免阶段卡失败回滚时覆盖未提交代码。确认改动保留后可直接一键提交：
      </div>
      <pre v-if="store.status.worktree.files?.length" class="fail-tail" style="max-height: 140px; overflow: auto; margin-bottom: 8px">{{ store.status.worktree.files.join('\n') }}</pre>
      <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center">
        <NInput
          v-model:value="commitMsg"
          size="small"
          style="flex: 1; min-width: 240px"
          placeholder="提交说明（可选，默认：chore: save workspace changes via OMP Studio）"
          :disabled="store.committingWorktree || !!store.status?.cycle?.running"
        />
        <NPopconfirm
          positive-text="确认提交"
          negative-text="取消"
          @positive-click="onCommitWorktree"
        >
          <template #trigger>
            <NButton
              size="small"
              type="warning"
              :loading="store.committingWorktree"
              :disabled="!!store.status?.cycle?.running"
            >
              一键提交工作区改动
            </NButton>
          </template>
          确认对当前项目（{{ store.activeProject }}）执行 git add -A && git commit 收口全部 {{ store.status.worktree.count }} 项未提交改动？
        </NPopconfirm>
      </div>
    </NAlert>
    <NAlert
      v-if="store.status?.gate_red"
      type="error"
      title="基线门禁未通过（runner 已自动挂起，点击立即运行会立刻退出）"
      style="margin-bottom: 10px"
    >
      <div>{{ store.status.gate_red.text }}</div>
      <pre v-if="store.status.gate_red.log_tail?.length" class="fail-tail">{{ store.status.gate_red.log_tail.join('\n') }}</pre>
    </NAlert>
    <NAlert
      v-if="store.projectsLoaded && !store.projects.length && !store.authError"
      type="info"
      title="欢迎使用 OMP Studio — 还没有纳管的编排项目"
      style="margin-bottom: 10px"
    >
      允许的工作区根目录：<code>{{ workspacePrefix }}</code>。点击下方「＋ 添加项目目录」即可接入已有仓库，或提供一份 Markdown 说明书一键建仓并启动无人值守开发。
    </NAlert>
    <p v-if="store.error" class="err">{{ store.error }}</p>
    <p v-if="store.notice" class="notice">{{ store.notice }}</p>

    <!-- 常驻「输入编程需求」：选中项目 + 自然语言 -> directive -> 自动打开草案预览。 -->
    <NCard size="small" class="demand-card">
      <template #header>
        <div class="demand-head">
          <span class="demand-title">输入编程需求（无人值守任务）</span>
          <NTag size="small" :type="store.activeProject ? 'info' : 'warning'">
            {{ store.activeProject || '未选择项目' }}
          </NTag>
        </div>
      </template>
      <NInput
        v-model:value="demandText"
        type="textarea"
        :autosize="{ minRows: 3, maxRows: 8 }"
        placeholder="例如：把前端编排页升级为多项目工作台，补齐入队与日志页签"
      />
      <div class="demand-actions">
        <span class="muted">
          生成的是待批准草案（control/inbox/pending），入队前不会进 docs/omp-backlog.json
        </span>
        <NButton
          type="primary"
          :loading="demandBusy"
          :disabled="!store.activeProject && !store.status"
          @click="onGenerateDemand"
        >
          生成任务卡
        </NButton>
      </div>

      <!-- 草案被静态校验拒绝：拒因 + 命中保留词 + 被拒卡正文（仅留档，不可批准），留在需求卡下方供改写。 -->
      <NAlert
        v-if="demandRejected"
        type="error"
        :bordered="true"
        class="demand-rejected"
      >
        <template #header>
          <div class="demand-rejected-head">
            <span>草案被引擎校验拒绝：{{ demandRejected.reason }}</span>
            <NTag v-if="demandRejected.draft" size="tiny" type="warning">
              留档 {{ demandRejected.draft }}
            </NTag>
          </div>
        </template>
        <div v-if="demandRejected.hits" class="demand-rejected-hits">
          命中的门禁保留词：<code>{{ demandRejected.hits }}</code>
          <span class="muted">
            （允许改动段只写要改的源码文件；run_tests.py、tests/、report/ 等验证/门禁字样一律写进「完成证据」）
          </span>
        </div>
        <div v-else class="muted">
          常见原因：「允许改动」段里写了门禁/测试文件（run_tests.py、tests/、control/、report/、chmod、git config）或散文提到它们。把验证命令挪进「完成证据」，允许改动只留源码路径。
        </div>
        <p v-if="demandRejected.detail" class="muted demand-rejected-detail">{{ demandRejected.detail }}</p>
        <details v-if="demandRejected.card">
          <summary class="muted" style="cursor: pointer; margin: 4px 0">查看被拒草案正文（只读留档）</summary>
          <pre class="demand-rejected-card">{{ demandRejected.card }}</pre>
        </details>
      </NAlert>
    </NCard>

    <!-- 常驻运行控制：不占页签，任何页签下都能停 / 恢复 / 暂停 / 立即运行；添加项目按需展开。 -->
    <section class="run-bar" aria-label="运行控制">
      <div class="run-bar-main">
        <span class="run-bar-title">运行控制</span>
        <ControlButtons
          :stopped="store.status?.stopped ?? false"
          :halted="store.status?.halted ?? false"
          :cycle-running="store.status?.cycle?.running ?? false"
          :loading="busy"
          @control="onControl"
        />
        <span class="run-bar-sep" aria-hidden="true" />
        <NButton
          size="small"
          :type="runTriggerDisabled ? 'default' : 'primary'"
          secondary
          :loading="runBusy"
          :disabled="runTriggerDisabled"
          :title="
            store.status?.cycle?.running
              ? '当前已有周期正在运行中'
              : store.status?.stopped || store.status?.halted
                ? '当前已停止或暂停，请先点击「运行」恢复调度'
                : '立即触发一轮 runner；需要 sudo 时会照实提示命令'
          "
          @click="onRun"
        >
          {{ store.status?.cycle?.running ? '周期运行中…' : '立即触发一轮' }}
        </NButton>
      </div>
      <div class="run-bar-side">
        <span class="run-bar-hint">控制只动引擎既有令牌（.stop / .stalled）</span>
        <NButton size="small" quaternary :aria-expanded="addOpen" @click="addOpen = !addOpen">
          {{ addOpen ? '收起添加项目' : '＋ 添加项目目录' }}
        </NButton>
      </div>
    </section>

    <NCard v-if="addOpen" ref="addCardRef" title="＋ 添加项目（给文件夹 + MD 即可全自动开发）" size="small" class="factory-card">
      <NRadioGroup v-model:value="addMode" size="small" class="add-mode">
        <NRadioButton value="factory">一键建仓并自动开发（推荐）</NRadioButton>
        <NRadioButton value="register">仅接入已有代码库</NRadioButton>
      </NRadioGroup>

      <NForm v-if="addMode === 'register'" label-placement="top" size="small" class="add-form">
        <NFormItem label="项目目录路径（必填）">
          <div style="width: 100%">
            <NInput
              v-model:value="registerForm.target_repo"
              :placeholder="`${workspacePrefix}/existing-app`"
            />
            <div class="muted" style="margin-top: 4px">
              支持接入工作区（{{ workspacePrefix }}）下的新目录，或输入此前从页面移除的项目目录重新恢复显示
            </div>
          </div>
        </NFormItem>
        <NFormItem label="项目 ID（可选）">
          <NInput
            v-model:value="registerForm.project_id"
            placeholder="默认取目录名（小写字母/数字/连字符）"
          />
        </NFormItem>
        <NFormItem label="项目说明（可选）">
          <NInput
            v-model:value="registerForm.description"
            type="textarea"
            :autosize="{ minRows: 2, maxRows: 5 }"
            placeholder="目录里没有 docs/SPEC.md 时会写入这段说明"
          />
        </NFormItem>
        <NButton type="primary" :loading="addBusy" @click="onAddSubmit">
          接入并启用无人值守
        </NButton>
      </NForm>

      <NForm v-else label-placement="top" size="small" class="add-form">
        <NFormItem label="项目文件夹路径（必填，把 .md 说明书放进该目录即可）">
          <NInput
            v-model:value="factoryForm.target_repo"
            :placeholder="`${workspacePrefix}/my-app`"
          />
        </NFormItem>
        <NFormItem label="需求说明书来源">
          <NRadioGroup v-model:value="factoryForm.spec_source" size="small">
            <NRadioButton value="auto">自动识别目录内 .md（推荐）</NRadioButton>
            <NRadioButton value="path">指定 .md 路径</NRadioButton>
            <NRadioButton value="text">直接粘贴需求正文</NRadioButton>
          </NRadioGroup>
        </NFormItem>
        <NFormItem v-if="factoryForm.spec_source === 'text'" label="需求正文（spec_text）">
          <NInput
            v-model:value="factoryForm.spec_text"
            type="textarea"
            :autosize="{ minRows: 4, maxRows: 12 }"
            placeholder="用自然语言写清目标，工厂会据此拆成阶段卡"
          />
        </NFormItem>
        <NFormItem v-else-if="factoryForm.spec_source === 'path'" label="Spec 文件路径">
          <NInput
            v-model:value="factoryForm.spec_path"
            :placeholder="`${workspacePrefix}/my-app/docs/ARCHITECTURE.md`"
          />
        </NFormItem>
        <details style="margin: 6px 0 12px">
          <summary class="muted" style="cursor: pointer">高级选项（通常无需填写：项目 ID / 端口 / 库名 / 强行重建）</summary>
          <div style="margin-top: 8px">
            <NFormItem label="项目 ID (可选)">
              <NInput
                v-model:value="factoryForm.project_id"
                placeholder="默认取仓库目录名（小写字母/数字/连字符）"
              />
            </NFormItem>
            <NFormItem label="端口 / 库名">
              <NSpace :wrap="true" align="center">
                <NInputNumber
                  v-model:value="factoryForm.port"
                  :min="1024"
                  :max="65535"
                  placeholder="端口(可选)"
                  style="width: 160px; max-width: 100%"
                />
                <NInput
                  v-model:value="factoryForm.db_name"
                  placeholder="数据库名(可选)"
                  style="width: 220px; max-width: 100%"
                />
              </NSpace>
            </NFormItem>
            <NFormItem label="其他开关">
              <NSpace :wrap="true" align="center">
                <NSwitch v-model:value="factoryForm.dry_run" />
                <span class="muted">仅预演拆卡</span>
                <NSwitch v-model:value="factoryForm.force" />
                <span class="muted">覆盖已有配置重建</span>
              </NSpace>
            </NFormItem>
          </div>
        </details>
        <NButton type="primary" :loading="addBusy" @click="onAddSubmit">
          {{ addBusy && store.factoryJob ? `后台建仓中 (${store.factoryJob.percent}%)…` : (factoryForm.dry_run ? '预演拆卡 (Dry-Run)' : '一键建仓并自动启动') }}
        </NButton>
      </NForm>
    </NCard>

    <NSpin :show="store.loading">
      <section
        v-if="tab === 'drafts'"
        id="orc-panel-drafts"
        class="tab-panel panel"
        role="tabpanel"
        aria-labelledby="orc-tab-drafts"
      >
        <header class="panel-head">
          <div>
            <h2 class="panel-title">待批准草案</h2>
            <p class="panel-sub">
              可批准 {{ approvableCount }} 份 · 已拒绝 {{ rejectedCount }} 份 · 引擎
              counts.drafts_pending =
              {{ store.counts?.drafts_pending ?? 0 }}
            </p>
          </div>
          <NTag size="small" :type="pendingDrafts.length ? 'warning' : 'default'">
            {{ pendingDrafts.length }} 份待处理
          </NTag>
        </header>
        <div class="panel-body">
          <div v-if="pendingDrafts.length" class="table-scroll table-scroll--drafts">
            <DraftList
              :drafts="pendingDrafts"
              @preview="onPreview"
              @approve="onApprove"
              @enqueue="onEnqueue"
              @enqueue-run="onEnqueueRun"
            />
          </div>
          <div v-else class="empty">
            <strong>没有待批准草案</strong>
            <p>引擎 control/inbox/pending 为空，或草案已被消费。可在上方「输入编程需求」生成新草案。</p>
          </div>
        </div>
      </section>

      <section
        v-else-if="tab === 'phases'"
        id="orc-panel-phases"
        class="tab-panel panel"
        role="tabpanel"
        aria-labelledby="orc-tab-phases"
      >
        <header class="panel-head">
          <div>
            <h2 class="panel-title">阶段卡</h2>
            <p class="panel-sub">
              {{ stageCounts }} · 进度 {{ progress.done }}/{{ progress.total }}（{{
                progress.pct
              }}%）
            </p>
          </div>
          <NTag size="small" :type="(store.counts?.failed ?? 0) > 0 ? 'error' : 'default'">
            失败 {{ store.counts?.failed ?? 0 }}
          </NTag>
        </header>
        <div class="panel-body">
          <div v-if="store.status?.cards?.length" class="table-scroll table-scroll--phases">
            <PhaseCardTable :cards="store.status.cards" @evidence="onEvidence" />
          </div>
          <div v-else class="empty">
            <strong>没有阶段卡</strong>
            <p>引擎 state/phases 为空或未接入。确认项目配置后点右上角「刷新」。</p>
          </div>
        </div>
      </section>

      <section
        v-else-if="tab === 'audit'"
        id="orc-panel-audit"
        class="tab-panel panel"
        role="tabpanel"
        aria-labelledby="orc-tab-audit"
      >
        <header class="panel-head">
          <div>
            <h2 class="panel-title">审计轨迹</h2>
            <p class="panel-sub">最近 {{ store.audit.length }} 条 · 显示上限 {{ auditLimit }} 条</p>
          </div>
        </header>
        <div class="panel-body">
          <AuditTimeline
            :events="store.audit"
            :loading="store.loading"
            :limit="auditLimit"
            @limit="refreshAudit"
          />
        </div>
      </section>

      <section
        v-else-if="tab === 'signature'"
        id="orc-panel-signature"
        class="tab-panel panel"
        role="tabpanel"
        aria-labelledby="orc-tab-signature"
      >
        <header class="panel-head">
          <div>
            <h2 class="panel-title">签名门禁</h2>
            <p class="panel-sub">批准密钥只在引擎主机；本页没有、也不会有签名入口</p>
          </div>
        </header>
        <div class="panel-body">
          <SignatureGatePanel
            :approval="lastApproval"
            :drafts="pendingDrafts"
            :runner="store.status?.runner ?? null"
          />
        </div>
      </section>

      <section
        v-else
        id="orc-panel-logs"
        class="tab-panel panel"
        role="tabpanel"
        aria-labelledby="orc-tab-logs"
      >
        <header class="panel-head">
          <div>
            <h2 class="panel-title">运行日志</h2>
            <p class="panel-sub">
              {{ store.logsMeta?.log || 'report/logs/runner.log' }} · 最新
              {{ store.logs.length }} 行（{{ logReverse ? '倒序 · 最新在上' : '正序 · 最新在下' }}） ·
              {{ store.status?.cycle?.running ? '运行中自动刷新' : '空闲，点刷新读取' }}
            </p>
          </div>
          <NSpace align="center" :size="8">
            <NButton size="small" secondary @click="logReverse = !logReverse">
              {{ logReverse ? '切换为正序' : '切换为倒序' }}
            </NButton>
            <NButton size="small" :loading="store.logsLoading" @click="loadLogs">刷新日志</NButton>
          </NSpace>
        </header>
        <div class="panel-body">
          <p v-if="store.logsError" class="err">日志读取失败：{{ store.logsError }}</p>
          <pre v-if="displayLogs.length" class="log-view">{{ displayLogs.join('\n') }}</pre>
          <div v-else class="empty">
            <strong>暂无日志</strong>
            <p>该项目还没有 report/logs/runner.log，或日志为空。先点「立即运行」触发一轮。</p>
          </div>
        </div>
      </section>
    </NSpin>

    <DraftPreviewModal
      :show="preview.show"
      :draft="preview.draft"
      :content="preview.content"
      :confidence="preview.confidence"
      :loading="preview.loading"
      :error="preview.error"
      :busy="busy"
      @approve="onPreviewApprove"
      @enqueue="onPreviewEnqueue"
      @enqueue-run="onPreviewEnqueueRun"
      @update:show="(v: boolean) => (v ? (preview.show = true) : closePreview())"
    />
  </ConsolePage>
</template>

<style scoped>
.auth-redirect {
  padding: var(--sp-6);
}

/* 运行概览条独占正文一行：页头只留项目选择与刷新，中等宽度不再互相挤压。 */
.run-strip {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 1px;
  min-width: 0;
  margin-bottom: var(--sp-4);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--border);
  overflow: hidden;
}
.run-cell {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
  padding: 6px 12px;
  background: var(--surface-2);
}
.run-k {
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.2;
}
.run-v {
  display: flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  max-width: 160px;
  overflow: hidden;
  color: var(--text);
  font-size: var(--fs-sm);
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.run-dot {
  flex: none;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: var(--text-3);
}
.run-dot--success {
  background: var(--ok);
}
.run-dot--warning {
  background: var(--warn);
}
.run-dot--error {
  background: var(--err);
}
.run-dot--default {
  background: var(--text-3);
}

.err {
  color: var(--err);
  font-size: var(--fs-sm);
  margin: var(--sp-2) 0;
}
.notice {
  color: var(--note);
  font-size: var(--fs-sm);
  background: var(--note-soft);
  padding: var(--sp-2) var(--sp-3);
  border-radius: var(--r-sm);
}

/* 常驻运行控制条：破坏性的「停止」由 ControlButtons 用 error 色，与刷新等加载动作分开。 */
.run-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-bottom: var(--sp-4);
  padding: var(--sp-3) var(--sp-4);
  border: 1px solid var(--border);
  border-radius: var(--r-lg);
  background: var(--surface);
}
.run-bar-main,
.run-bar-side {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--sp-3);
  min-width: 0;
}
.run-bar-side {
  gap: var(--sp-2);
}
.run-bar-title {
  color: var(--text);
  font-size: var(--fs-sm);
  font-weight: 600;
}
.run-bar-sep {
  width: 1px;
  height: 18px;
  background: var(--border);
}
.run-bar-hint {
  color: var(--text-3);
  font-size: var(--fs-xs);
}
.fail-alert {
  margin-bottom: var(--sp-4);
}
.fail-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.fail-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.fail-item {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.fail-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.fail-phase {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--fs-sm);
}
.fail-errors {
  margin: 2px 0 0;
  padding-left: 18px;
  color: var(--err);
  font-size: var(--fs-sm);
}
.fail-diag {
  margin: 0;
  font-size: var(--fs-xs);
  color: var(--text-2);
}

.fail-advice {
  margin-top: 4px;
  padding: 8px 10px;
  border-radius: var(--r-sm);
  border: 1px solid rgba(250, 173, 20, 0.38);
  background: rgba(250, 173, 20, 0.08);
}
.fail-advice-title {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: var(--fs-sm);
  color: var(--text);
}
.fail-advice-reason {
  margin: 4px 0 0;
  font-size: var(--fs-xs);
  color: var(--text-2);
  line-height: 1.5;
}
.fail-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
}
.fail-run-check {
  font-size: var(--fs-xs);
  color: var(--text-2);
}
.fail-hint-box {
  margin-top: 6px;
  padding: 8px;
  border-radius: var(--r-sm);
  border: 1px solid var(--border);
  background: var(--surface-2);
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.fail-hint-actions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.fail-tail {
  margin: 4px 0 0;
  padding: 6px 8px;
  max-height: 140px;
  overflow: auto;
  border-radius: var(--r-sm);
  border: 1px solid var(--border);
  background: var(--surface-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}
.factory-card {
  margin-bottom: var(--sp-4);
}
.add-mode {
  margin-bottom: var(--sp-3);
}
.add-form {
  margin-top: var(--sp-2);
}
/* 常驻需求卡：输入框占满一行，操作与说明右对齐，窄屏自动换行。 */
.demand-card {
  margin-bottom: var(--sp-4);
}
.demand-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.demand-title {
  color: var(--text);
  font-size: var(--fs-sm);
  font-weight: 600;
}
.demand-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-3);
  margin-top: var(--sp-3);
}
.demand-rejected {
  margin-top: var(--sp-3);
}
.demand-rejected-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.demand-rejected-hits {
  font-size: var(--fs-sm);
  line-height: 1.6;
}
.demand-rejected-detail {
  margin: 6px 0 0;
}
.demand-rejected-card {
  margin: 6px 0 2px;
  padding: 8px 10px;
  max-height: 320px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: var(--r-sm);
  background: var(--surface-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}
/* 日志是等宽原文，横向可滚、纵向限高，避免整页被日志撑长。 */
.log-view {
  margin: 0;
  max-height: 60vh;
  overflow: auto;
  padding: var(--sp-3);
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--surface-2);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: var(--fs-xs);
  line-height: 1.6;
  white-space: pre;
}

/* 页签面板：共享 .panel 提供边框，这里只处理页签内的间距与表格横向滚动。 */
.tab-panel {
  margin-bottom: var(--sp-4);
}
.tab-panel .panel-body {
  padding: var(--sp-4) var(--sp-5) var(--sp-5);
}
.table-scroll {
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
}
.table-scroll--drafts :deep(.n-data-table) {
  min-width: 760px;
}
.table-scroll--phases :deep(.n-data-table) {
  min-width: 640px;
}
/* 签名门禁里的长命令是单个不可断词，窄屏必须允许断行，否则整页横向溢出。 */
.tab-panel :deep(code) {
  overflow-wrap: anywhere;
  word-break: break-word;
}
.tab-panel :deep(pre) {
  max-width: 100%;
  overflow-x: auto;
}
.empty {
  padding: var(--sp-5) 0;
  color: var(--text-3);
  font-size: var(--fs-sm);
  line-height: 1.7;
}
.empty strong {
  display: block;
  margin-bottom: var(--sp-1);
  color: var(--text-2);
  font-size: var(--fs-md);
}
.empty p {
  margin: 0;
  max-width: 60ch;
}
.empty-action {
  margin-top: var(--sp-3);
}
.muted {
  color: var(--text-3);
  font-size: 12px;
}

@media (max-width: 900px) {
  .run-strip {
    grid-template-columns: repeat(3, minmax(0, 1fr));
  }
  .tab-panel .panel-body {
    padding: var(--sp-3);
  }
  .tab-panel .panel-head {
    padding: var(--sp-3) var(--sp-4);
  }
}

@media (max-width: 720px) {
  .run-cell {
    padding: 5px 9px;
  }
  .run-v {
    max-width: 100%;
  }
  .run-bar {
    align-items: flex-start;
  }
  .run-bar-hint {
    display: none;
  }
}

@media (max-width: 600px) {
  /* 五格状态两列排，最后一格占满，避免单格孤零零挂在第三行。 */
  .run-strip {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .tab-panel .panel-head {
    align-items: flex-start;
    flex-direction: column;
  }
}
</style>
