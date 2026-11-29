<script setup lang="ts">
import { computed, ref } from 'vue'
import { NAlert, NButton, NCard, NPopconfirm, NSpace, NTag, useMessage } from 'naive-ui'
import type { OrchestraProjectSummary, OrchestraSystemdSummary } from '../../types/orchestra'

const props = defineProps<{
  projects: OrchestraProjectSummary[]
  activeProject: string
  busyProject: string | null
  removingProject?: string | null
  hiddenCount?: number
  sudoHint: { project: string; command: string; detail: string; pending: string[] } | null
}>()

const emit = defineEmits<{
  (e: 'select', project: string): void
  (e: 'stop-timers', project: string): void
  (e: 'start-timers', project: string): void
  (e: 'remove-project', project: string): void
  (e: 'open-add'): void
  (e: 'dismiss-sudo'): void
}>()

const message = useMessage()
const expanded = ref<Record<string, boolean>>({})

const runningCount = computed(() =>
  props.projects.filter((p) => {
    const s = p.systemd
    return s && (s.timers_active > 0 || s.services_active > 0)
  }).length,
)

function projectProgressTag(p: OrchestraProjectSummary): {
  text: string
  type: 'success' | 'info' | 'warning' | 'error' | 'default'
} {
  const total = p.counts.total
  const done = p.counts.done
  const running = p.cycle?.running ?? p.cycle_running ?? false
  if (p.complete) return { text: `已结束 ${done}/${total}`, type: 'success' }
  if (running) return { text: `周期运行中 ${done}/${total}`, type: 'info' }
  if (p.stopped) return { text: `已停止 ${done}/${total}`, type: 'warning' }
  if (p.halted) return { text: `已暂停 ${done}/${total}`, type: 'warning' }
  if (p.counts.failed > 0) return { text: `${done}/${total} · ${p.counts.failed} 失败`, type: 'error' }
  return { text: `空闲 ${done}/${total}`, type: 'default' }
}

function timerTag(s?: OrchestraSystemdSummary): {
  text: string
  type: 'success' | 'warning' | 'default'
} {
  if (!s || s.state === 'none') return { text: '无定时器', type: 'default' }
  if (s.state === 'running') {
    const parts = [`Timer ${s.timers_active}/${s.timers_total} 运行中`]
    if (s.services_active > 0) parts.push(`服务 ${s.services_active} 运行中`)
    return { text: parts.join(' · '), type: 'success' }
  }
  if (s.state === 'enabled_idle') {
    return { text: `已启用待触发 (${s.timers_enabled}/${s.timers_total})`, type: 'warning' }
  }
  return { text: `后台已停止 (0/${s.timers_total})`, type: 'default' }
}

function scopeHint(s?: OrchestraSystemdSummary): string {
  if (!s || s.state === 'none') return ''
  const parts: string[] = []
  if (s.user_active > 0 || s.user_enabled > 0) {
    parts.push(`用户级 ${s.user_active} 活跃/${s.user_enabled} 自启`)
  }
  if (s.system_active > 0 || s.system_enabled > 0) {
    parts.push(`系统级 ${s.system_active} 活跃/${s.system_enabled} 自启`)
  }
  return parts.join(' · ')
}

function canStop(p: OrchestraProjectSummary): boolean {
  const s = p.systemd
  if (!s) return false
  return s.timers_active > 0 || s.timers_enabled > 0 || s.services_active > 0
}

function canStart(p: OrchestraProjectSummary): boolean {
  const s = p.systemd
  if (!s) return false
  return s.timers_total > 0 && !canStop(p)
}

function isDirectStop(p: OrchestraProjectSummary): boolean {
  const running = p.cycle?.running ?? p.cycle_running ?? false
  return p.complete && !running
}

function canRemove(p: OrchestraProjectSummary): boolean {
  const running = p.cycle?.running ?? p.cycle_running ?? false
  if (running) return false
  const s = p.systemd
  if (!s) return true
  return s.timers_active === 0 && s.timers_enabled === 0 && s.services_active === 0
}

function toggleExpand(project: string) {
  expanded.value[project] = !expanded.value[project]
}

async function copySudo() {
  if (!props.sudoHint?.command) return
  try {
    await navigator.clipboard.writeText(props.sudoHint.command)
    message.success('已复制 sudo 命令，在 NAS 终端粘贴执行后点「刷新」即可')
  } catch {
    message.info(props.sudoHint.command)
  }
}
</script>

<template>
  <NCard size="small" class="repos-card">
    <template #header>
      <div class="repos-head">
        <span class="repos-title">各仓库状态与后台 Timer</span>
        <NSpace :size="6" align="center">
          <NTag size="small" :type="runningCount > 0 ? 'success' : 'default'">
            {{ runningCount }}/{{ projects.length }} 个仓库后台运行中
          </NTag>
          <NTag v-if="hiddenCount" size="small" type="default" :bordered="false">
            已隐藏 {{ hiddenCount }} 个
          </NTag>
          <NButton size="tiny" quaternary type="primary" @click="emit('open-add')">
            ＋ 添加项目目录
          </NButton>
        </NSpace>
      </div>
    </template>

    <NAlert
      v-if="sudoHint"
      type="warning"
      size="small"
      closable
      class="sudo-alert"
      @close="emit('dismiss-sudo')"
    >
      <template #header>{{ sudoHint.project }}：系统级单元需要 sudo 权限</template>
      <div class="sudo-body">
        <p>{{ sudoHint.detail }}。请在 NAS 终端执行以下命令完成停用/启用：</p>
        <code class="sudo-cmd">{{ sudoHint.command }}</code>
        <div class="sudo-actions">
          <NButton size="tiny" type="warning" @click="copySudo">复制命令</NButton>
        </div>
      </div>
    </NAlert>

    <div v-if="projects.length" class="repos-list">
      <div
        v-for="p in projects"
        :key="p.project"
        class="repo-row"
        :class="{ 'repo-row--active': p.project === activeProject }"
      >
        <div class="repo-main" @click="emit('select', p.project)">
          <div class="repo-name-line">
            <span class="repo-name">{{ p.project }}</span>
            <NTag v-if="p.project === activeProject" size="tiny" type="info">当前</NTag>
            <NTag size="tiny" :type="projectProgressTag(p).type">
              {{ projectProgressTag(p).text }}
            </NTag>
            <NTag size="tiny" :type="timerTag(p.systemd).type">
              <span
                class="timer-dot"
                :class="p.systemd?.state === 'running' ? 'timer-dot--on' : 'timer-dot--off'"
              />
              {{ timerTag(p.systemd).text }}
            </NTag>
          </div>
          <div class="repo-meta">
            <span class="repo-path">{{ p.repo }}</span>
            <span v-if="scopeHint(p.systemd)" class="repo-scope">· {{ scopeHint(p.systemd) }}</span>
          </div>
          <div v-if="p.failure_summary" class="repo-fail-line">
            <span class="repo-fail-badge">
              {{
                p.failure_summary.diagnosis_state === 'waiting_llm'
                  ? '等待LLM诊断'
                  : p.failure_summary.diagnosis_state === 'stopped_by_llm'
                    ? 'LLM已停止'
                    : p.failure_summary.diagnosis_state === 'action_pending'
                      ? '动作待执行'
                      : '已诊断'
              }}
            </span>
            <span>
              {{ p.failure_summary.phase }}：{{
                p.failure_summary.errors?.[0] || p.failure_summary.diagnosis_summary || '失败待排查'
              }}
            </span>
          </div>
        </div>

        <div class="repo-actions">
          <NButton
            v-if="(p.systemd?.units?.length ?? 0) > 0"
            size="tiny"
            quaternary
            @click="toggleExpand(p.project)"
          >
            {{ expanded[p.project] ? '收起单元' : `单元(${p.systemd?.units.length})` }}
          </NButton>

          <NButton
            v-if="canStop(p) && isDirectStop(p)"
            size="tiny"
            type="error"
            secondary
            :loading="busyProject === p.project"
            :disabled="busyProject !== null && busyProject !== p.project"
            title="项目已结束，一键停用所有 Timer 与后台服务"
            @click="emit('stop-timers', p.project)"
          >
            一键停止后台
          </NButton>

          <NPopconfirm
            v-else-if="canStop(p)"
            positive-text="确认停止"
            negative-text="取消"
            @positive-click="emit('stop-timers', p.project)"
          >
            <template #trigger>
              <NButton
                size="tiny"
                type="warning"
                secondary
                :loading="busyProject === p.project"
                :disabled="busyProject !== null && busyProject !== p.project"
              >
                一键停止后台
              </NButton>
            </template>
            项目「{{ p.project }}」{{
              (p.cycle?.running ?? p.cycle_running)
                ? '当前有周期正在运行（将保留 in-flight runner，先停掉所有 Timer 与其他后台服务）'
                : '尚未标记 .complete'
            }}，确认停用全部 Timer 与后台服务？
          </NPopconfirm>

          <NButton
            v-else-if="canStart(p)"
            size="tiny"
            quaternary
            type="primary"
            :loading="busyProject === p.project"
            :disabled="busyProject !== null && busyProject !== p.project"
            @click="emit('start-timers', p.project)"
          >
            启用定时器
          </NButton>

          <NPopconfirm
            v-if="canRemove(p)"
            positive-text="确认移除"
            negative-text="取消"
            @positive-click="emit('remove-project', p.project)"
          >
            <template #trigger>
              <NButton
                size="tiny"
                quaternary
                type="error"
                :loading="removingProject === p.project"
                :disabled="removingProject !== null && removingProject !== p.project"
                title="后台心跳与 Timer 已停止，可从页面移除（不删仓库和配置）"
              >
                从页面移除
              </NButton>
            </template>
            项目「{{ p.project }}」{{
              p.complete ? '已完成且后台已停止' : '后台 Timer 与服务已全部停止'
            }}。仅从页面隐藏显示，不删除仓库与配置文件，后续可通过「＋ 添加项目目录」重新加入。
          </NPopconfirm>

          <NButton
            v-if="p.project !== activeProject"
            size="tiny"
            quaternary
            @click="emit('select', p.project)"
          >
            切换
          </NButton>
        </div>

        <div v-if="expanded[p.project] && p.systemd?.units?.length" class="repo-units">
          <span
            v-for="u in p.systemd.units"
            :key="`${u.scope}-${u.unit}`"
            class="unit-pill"
            :class="{
              'unit-pill--active': u.active,
              'unit-pill--enabled': !u.active && u.enabled,
            }"
            :title="`${u.scope} | ${u.active_state}/${u.sub_state} | ${u.unit_file_state}`"
          >
            <span class="unit-scope">{{ u.scope === 'user' ? 'U' : 'S' }}</span>
            {{ u.unit }}
            <em>{{ u.active ? u.sub_state || 'active' : u.enabled ? 'enabled' : u.active_state }}</em>
          </span>
        </div>
      </div>
    </div>
    <div v-else class="muted">
      当前页面没有展示中的项目，可点击右上角「＋ 添加项目目录」接入或恢复已移除的项目。
    </div>
  </NCard>
</template>

<style scoped>
.repos-card {
  margin-bottom: var(--sp-4);
}
.repos-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--sp-2);
}
.repos-title {
  color: var(--text);
  font-size: var(--fs-sm);
  font-weight: 600;
}
.sudo-alert {
  margin-bottom: var(--sp-3);
}
.sudo-body p {
  margin: 0 0 6px;
  font-size: var(--fs-xs);
}
.sudo-cmd {
  display: block;
  padding: 6px 8px;
  border-radius: var(--r-sm);
  background: var(--surface-2);
  border: 1px solid var(--border);
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  overflow-wrap: anywhere;
  user-select: all;
}
.sudo-actions {
  margin-top: 6px;
}
.repos-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.repo-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 12px;
  padding: 8px 12px;
  border: 1px solid var(--border);
  border-radius: var(--r-md);
  background: var(--surface-2);
}
.repo-row--active {
  border-color: var(--accent, #2563eb);
  background: var(--surface);
}
.repo-main {
  flex: 1 1 320px;
  min-width: 0;
  cursor: pointer;
}
.repo-name-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.repo-name {
  font-weight: 600;
  font-size: var(--fs-sm);
  color: var(--text);
}
.repo-meta {
  margin-top: 2px;
  font-size: var(--fs-xs);
  color: var(--text-3);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.repo-scope {
  color: var(--text-2);
}
.repo-fail-line {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 4px;
  font-size: var(--fs-xs);
  color: var(--err, #d03050);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.repo-fail-badge {
  flex: none;
  padding: 0 5px;
  border-radius: 3px;
  background: rgba(208, 48, 80, 0.12);
  font-size: 11px;
  font-weight: 600;
}
.repo-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.timer-dot {
  display: inline-block;
  width: 6px;
  height: 6px;
  border-radius: 50%;
  margin-right: 4px;
  vertical-align: middle;
}
.timer-dot--on {
  background: #18a058;
}
.timer-dot--off {
  background: #9ca3af;
}
.repo-units {
  flex: 1 0 100%;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding-top: 6px;
  border-top: 1px dashed var(--border);
}
.unit-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 7px;
  border-radius: 4px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-3);
  font-size: 11px;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
}
.unit-pill--active {
  border-color: rgba(24, 160, 88, 0.45);
  color: var(--text);
}
.unit-pill--enabled {
  border-color: rgba(240, 160, 32, 0.45);
  color: var(--text-2);
}
.unit-pill em {
  font-style: normal;
  opacity: 0.75;
}
.unit-scope {
  display: inline-block;
  padding: 0 3px;
  border-radius: 3px;
  background: var(--surface-2);
  font-weight: 600;
}
.muted {
  color: var(--text-3);
  font-size: var(--fs-xs);
}
</style>
