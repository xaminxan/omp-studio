<script setup lang="ts">
// §2.3 审计轨迹时间线。字段映射逐行照表：
// ts->时间戳、actor->操作者、admin->是否 admin、verb->动作类型、phase->目标阶段卡号、
// draft->草案文件名、signed->是否签名、reason->拒绝原因 / trace_id、action/chars 等在额外键里。
// 只渲染 store.audit，不发请求；limit 由页面调用 store.fetchAudit 时给。
import { NButton, NSelect, NSpace, NTag, NTimeline, NTimelineItem } from 'naive-ui'
import { computed } from 'vue'
import type { OrchestraAuditEvent } from '../../types/orchestra'
import { auditExtras } from './format'
import { formatTs } from '../../utils/time'

const props = defineProps<{ events: OrchestraAuditEvent[]; loading?: boolean }>()
const emit = defineEmits<{
  (e: 'limit', limit: number): void
}>()

// §2.3「[限制: 20 条 ▼]」：可选的条数档，选中即让页面重取。
const LIMIT_OPTIONS = [10, 20, 50, 100].map((n) => ({ label: `${n} 条`, value: n }))
const limit = defineModel<number>('limit', { default: 20 })

// 动词 -> 时间线节点类型，纯展示配色，不做判据。
const VERB_TYPE: Record<string, 'success' | 'error' | 'warning' | 'info' | 'default'> = {
  directive: 'info',
  approve: 'warning',
  control: 'default',
  'directive-rejected': 'error',
}

const rows = computed(() =>
  props.events.map((ev) => ({
    key: `${ev.ts}|${ev.verb}|${ev.draft}|${ev.phase}`,
    ev,
    type: VERB_TYPE[ev.verb] ?? 'default',
    extras: auditExtras(ev),
  })),
)
</script>

<template>
  <div class="audit">
    <div class="audit-head">
      <span class="muted">限制</span>
      <NSelect
        v-model:value="limit"
        :options="LIMIT_OPTIONS"
        size="tiny"
        style="width: 100px"
        @update:value="(v: number) => emit('limit', v)"
      />
    </div>
    <NTimeline v-if="rows.length" size="medium">
      <NTimelineItem
        v-for="r in rows"
        :key="r.key"
        :type="r.type"
        :title="`${formatTs(r.ev.ts)}  ${r.ev.actor || '—'}  ${r.ev.verb || '—'}`"
      >
        <div class="fields">
          <div v-if="r.ev.phase"><span class="k">阶段</span>{{ r.ev.phase }}</div>
          <div v-if="r.ev.draft"><span class="k">草案</span>{{ r.ev.draft }}</div>
          <div>
            <span class="k">签名</span>
            <NTag v-if="r.ev.signed" size="tiny" type="success">已签名</NTag>
            <NTag v-else size="tiny" type="warning">无签名</NTag>
          </div>
          <div v-if="r.ev.reason"><span class="k">原因 / Trace</span>{{ r.ev.reason }}</div>
          <div v-for="[k, v] in r.extras" :key="k">
            <span class="k">{{ k }}</span>{{ v }}
          </div>
        </div>
      </NTimelineItem>
    </NTimeline>
    <p v-else class="muted">暂无审计记录</p>
    <NSpace>
      <NButton size="tiny" :loading="props.loading" @click="emit('limit', limit)">刷新</NButton>
    </NSpace>
  </div>
</template>

<style scoped>
.audit-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}
.fields {
  font-size: 12px;
  line-height: 1.9;
  word-break: break-all;
}
.k {
  display: inline-block;
  min-width: 84px;
  color: var(--text-3);
}
.muted {
  color: var(--text-3);
  font-size: 12px;
}
</style>
