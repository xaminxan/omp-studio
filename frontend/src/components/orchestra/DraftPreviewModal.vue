<script setup lang="ts">
// §2.2 草案预览：五段结构高亮 + 只读预检结果 + 置信度。
//
// 纪律（§2.2 末段、§九 第 552 行）：
//   - 只渲染 + 只读预检（utils/cardValidator，判据与引擎同源，只可更窄）；
//   - 界面必须显式写「前端预检，最终以引擎校验为准」，**禁止**画成「通过即执行」；
//   - 不持有、不模拟批准密钥：签名只能在引擎主机执行（docs/om-approve-signature.md），
//     本组件既不给假签名，也不把「批准」按钮画成已签状态。
// 正文来自 GET /v1/orchestra/drafts/{name}（只读）：调用方在打开预览时读取，
// 本组件不自己发请求、不改文件。加载中 / 读取失败与「正文为空」是三种状态，
// 不能混成一句「未提供」：空正文同样不跑预检，不拿空串冒充「校验通过」。
import { computed } from 'vue'
import { NAlert, NButton, NCard, NModal, NSpace, NTag } from 'naive-ui'
import type { OrchestraStatusDraft } from '../../types/orchestra'
import { draftPhase } from './format'
import { formatTs } from '../../utils/time'
import {
  SECTION_TITLES,
  validateCard,
  type ValidationResult,
  type SectionTitle,
} from '../../utils/cardValidator'

const props = defineProps<{
  show: boolean
  draft: OrchestraStatusDraft | null
  // 草案正文字符串；null = 还没读到，空串 = 文件为空（两种情况都不跑预检）。
  content?: string | null
  // planner 的置信度原值（§2.2 第 5 步）；原样显示，不换算、不编造。
  confidence?: number | string | null
  // 批准按钮是否可用：服务端 `approvable` 判据透传；签名与否由引擎决定，见下方警示。
  busy?: boolean
  // 正文请求进行中 / 失败原因。失败时禁止批准：不能在没看到正文时盲签。
  loading?: boolean
  error?: string
}>()
const emit = defineEmits<{
  (e: 'update:show', v: boolean): void
  (e: 'approve'): void
  (e: 'enqueue'): void
  (e: 'enqueue-run'): void
}>()

const body = computed(() => (typeof props.content === 'string' ? props.content : ''))
const hasContent = computed(() => body.value.trim().length > 0)

// 来源指令：草案首行 `<!-- orchestra directive（OMP-Plan 分解）：... -->`（service.py:_directive）。
const directiveNote = computed(() => {
  const m = /^<!--\s*orchestra directive(?:（[^）]*）|\([^)]*\))?\s*[:：]?\s*([\s\S]*?)\s*-->/.exec(
    body.value,
  )
  return m ? m[1] : ''
})

const result = computed<ValidationResult | null>(() =>
  hasContent.value ? validateCard(body.value, props.draft?.draft) : null,
)

const phase = computed(() =>
  props.draft ? props.draft.phase || draftPhase(props.draft.draft) : '',
)

// 置信度原样展示 + 粗档位标签（§2.2 的「[高]」）；解析不出数字就不贴档位，不猜。
const confidenceView = computed(() => {
  const raw = props.confidence
  const text = raw === null || raw === undefined || raw === '' ? '—' : String(raw)
  const n = typeof raw === 'number' ? raw : Number(raw)
  let level: { text: string; type: 'success' | 'warning' | 'default' } | null = null
  if (Number.isFinite(n) && n >= 0 && n <= 1) {
    level =
      n >= 0.8
        ? { text: '高', type: 'success' }
        : n >= 0.5
          ? { text: '中', type: 'warning' }
          : { text: '低', type: 'default' }
  }
  return { text, level }
})

// 五段逐段结论：只把 validator 的 issues 翻成文案，不新增判据。
function sectionIssueText(title: SectionTitle): string {
  const s = result.value?.sections.find((x) => x.title === title)
  if (!s) return ''
  return s.issues.join('；')
}

const sectionOf = (title: SectionTitle) => result.value?.sections.find((s) => s.title === title)

function close() {
  emit('update:show', false)
}
</script>

<template>
  <NModal
    :show="props.show"
    preset="card"
    style="width: min(880px, 94vw)"
    :title="`草案预览：${props.draft?.draft ?? ''}`"
    :bordered="false"
    size="small"
    @update:show="(v: boolean) => emit('update:show', v)"
  >
    <div v-if="!props.draft" class="muted">没有选中草案</div>
    <div v-else class="wrap">
      <p class="meta">
        阶段：{{ phase || '—' }} · 时间：{{ formatTs(props.draft.ts) }} ·
        <NTag v-if="props.draft.rejected" size="tiny" type="warning">已拒绝</NTag>
        <NTag v-else size="tiny" :type="props.draft.approvable ? 'success' : 'default'">
          {{ props.draft.approvable ? '可投递' : '不可投递' }}
        </NTag>
        <span v-if="props.draft.rejected">· 引擎已拒绝该草案</span>
      </p>

      <blockquote v-if="directiveNote" class="directive">
        <!-- orchestra directive（OMP-Plan 分解）：{{ directiveNote }} -->
      </blockquote>

      <template v-if="props.loading">
        <NAlert type="info" :bordered="false" class="block">正在读取草案正文…</NAlert>
      </template>
      <NAlert v-else-if="props.error" type="error" :bordered="false" class="block">
        草案正文读取失败：{{ props.error }}
      </NAlert>
      <template v-else-if="hasContent">
        <section
          v-for="title in SECTION_TITLES"
          :key="title"
          class="section"
          :class="{ bad: sectionOf(title) && !sectionOf(title)!.valid }"
        >
          <h4>
            <span>{{ title }}</span>
            <NTag v-if="sectionOf(title)?.valid" size="tiny" type="success">通过</NTag>
            <NTag v-else size="tiny" type="error">不通过</NTag>
          </h4>
          <pre v-if="sectionOf(title)?.content.trim()">{{ sectionOf(title)!.content.trim() }}</pre>
          <p v-else class="muted">（空）</p>
          <p v-if="sectionIssueText(title)" class="issue">{{ sectionIssueText(title) }}</p>
        </section>
      </template>
      <NAlert v-else type="warning" :bordered="false" class="block">
        草案正文为空，预检不跑——空正文不等于通过。
      </NAlert>

      <NCard v-if="result" size="small" title="校验结果（前端预检）" class="block">
        <ul class="checks">
          <li>
            <span v-if="result.sections.every((s) => s.valid)"
              >通过：五段结构完整且非空（目标/允许改动/必须遵守/完成证据/禁止）</span
            >
            <span v-else class="bad-text">不通过：五段结构不完整或有空段</span>
          </li>
          <li>
            <span v-if="!sectionIssueText('允许改动')">通过：允许改动非空，未碰门禁路径</span>
            <span v-else class="bad-text">不通过：{{ sectionIssueText('允许改动') }}</span>
          </li>
          <li>
            <span v-if="result.phaseValid">通过：卡号合法（{{ phase }}）</span>
            <span v-else class="bad-text"
              >不通过：{{ result.errors.find((e) => e.startsWith('卡号')) || '卡号不合法' }}</span
            >
          </li>
        </ul>
        <p class="confidence">
          置信度：{{ confidenceView.text }}
          <NTag v-if="confidenceView.level" size="tiny" :type="confidenceView.level.type">
            [{{ confidenceView.level.text }}]
          </NTag>
        </p>
      </NCard>

      <NAlert type="info" :bordered="false" class="block">
        队列状态：草案目前在 <code>control/inbox/pending/</code>，<strong>尚未</strong>进入
        <code>docs/omp-backlog.json</code>。「加入无人值守队列」会追加进 backlog（git
        仓库会顺带提交）；「入队并立即开跑」还会触发一轮 runner。
      </NAlert>

      <NAlert type="warning" :bordered="false" class="block">
        前端预检，最终以引擎校验为准。预检通过 ≠ 可晋升；批准只把草案投进引擎邮箱 （signed:
        false），能晋升卡的签名只存在于引擎主机（<code>omp_sign.py approve</code>）。
        本界面不持有、不模拟签名密钥，也不显示任何「已签名」状态。
      </NAlert>
    </div>

    <template #footer>
      <NSpace justify="end">
        <NButton @click="close">关闭</NButton>
        <NButton
          tertiary
          :disabled="!props.draft || props.busy || props.loading || !!props.error || props.draft.rejected"
          :title="props.draft?.rejected ? '被拒留档草案不可入队：对照拒因改写需求后重新生成' : undefined"
          :loading="props.busy"
          @click="emit('enqueue')"
        >
          加入无人值守队列
        </NButton>
        <NButton
          type="success"
          :disabled="!props.draft || props.busy || props.loading || !!props.error || props.draft.rejected"
          :title="props.draft?.rejected ? '被拒留档草案不可入队：对照拒因改写需求后重新生成' : undefined"
          :loading="props.busy"
          @click="emit('enqueue-run')"
        >
          入队并立即开跑
        </NButton>
        <NButton
          type="primary"
          :disabled="!props.draft?.approvable || props.busy || props.loading || !!props.error"
          :loading="props.busy"
          @click="emit('approve')"
        >
          批准并投递（无签名）
        </NButton>
      </NSpace>
    </template>
  </NModal>
</template>

<style scoped>
.wrap {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.meta {
  margin: 0;
  color: var(--text-3);
  font-size: 12px;
  display: flex;
  gap: 8px;
  align-items: center;
}
.directive {
  margin: 0;
  padding: 8px 12px;
  border-left: 3px solid var(--note);
  background: var(--info-soft);
  color: var(--text-2);
  font-size: 13px;
  white-space: pre-wrap;
}
.section {
  border: 1px solid var(--border);
  border-radius: 6px;
  padding: 8px 12px;
  background: var(--surface);
}
.section.bad {
  border-color: var(--err-line);
  background: var(--err-soft);
}
.section h4 {
  margin: 0 0 4px;
  font-size: 13px;
  display: flex;
  gap: 8px;
  align-items: center;
  color: var(--note);
}
.section pre {
  margin: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
}
.issue {
  margin: 4px 0 0;
  color: var(--err);
  font-size: 12px;
}
.block {
  margin-top: 4px;
}
.checks {
  margin: 0;
  padding-left: 4px;
  list-style: none;
  font-size: 13px;
  line-height: 1.9;
}
.bad-text {
  color: var(--err);
}
.confidence {
  margin: 6px 0 0;
  font-size: 13px;
  display: flex;
  gap: 8px;
  align-items: center;
}
.muted {
  color: var(--text-3);
  font-size: 12px;
}
</style>
