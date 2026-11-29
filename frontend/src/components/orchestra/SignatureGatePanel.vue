<script setup lang="ts">
// §2.4 签名门禁状态面板。
// 契约：App/orchestra 侧永远拿不到批准密钥（~/.omp-approve.key 只在引擎主机上），
// 因此这里绝不画出「点批准 = 执行」，也绝不画出任何「在本页签名」的入口。
// 数据只用 28 卡的 status.drafts / status.runner 与最近一条 approve 审计，不额外请求。
import { NCard, NTag } from 'naive-ui'
import { computed } from 'vue'
import type {
  OrchestraAuditEvent,
  OrchestraRunner,
  OrchestraStatusDraft,
} from '../../types/orchestra'
import { formatTs } from '../../utils/time'

const props = defineProps<{
  approval: OrchestraAuditEvent | null
  drafts: OrchestraStatusDraft[]
  runner: OrchestraRunner | null
}>()

// §2.4「最近一次批准」卡片：草案 / 动作 / 签名 / 结果。
// audit 的额外键是服务端按动词附带的（service.py:_audit），这里只读、不猜。
const recent = computed(() => {
  const a = props.approval
  if (!a) return null
  const extra = a as Record<string, unknown>
  return {
    ts: formatTs(a.ts),
    actor: a.actor || '—',
    draft: a.draft || '—',
    action: typeof extra.action === 'string' ? extra.action : '—',
    signed: a.signed,
    detail:
      typeof extra.approval === 'string'
        ? extra.approval
        : typeof extra.detail === 'string'
          ? extra.detail
          : a.reason || '—',
  }
})

const pendingCount = computed(() => props.drafts.filter((d) => !d.rejected).length)
</script>

<template>
  <div class="gate">
    <p class="core">
      核心规则：批准密钥<strong>只存在引擎主机</strong>（<code>~/.omp-approve.key</code>），
      App/orchestra 侧<strong>永远拿不到</strong>。本页没有、也不会有「在本页签名」的按钮。
    </p>

    <NCard size="small" title="最近一次批准">
      <template #header-extra>
        <NTag v-if="recent" size="tiny" :type="recent.signed ? 'success' : 'warning'">
          {{ recent.signed ? '已签名' : '无签名' }}
        </NTag>
      </template>
      <div v-if="recent" class="fields">
        <div>
          <span class="k">时间</span><span>{{ recent.ts }}</span>
        </div>
        <div>
          <span class="k">操作者</span><span>{{ recent.actor }}</span>
        </div>
        <div>
          <span class="k">草案</span><span>{{ recent.draft }}</span>
        </div>
        <div>
          <span class="k">动作</span><span>{{ recent.action }}（投递到 control/action.json）</span>
        </div>
        <div>
          <span class="k">签名</span>
          <span>{{ recent.signed ? '已签名（引擎主机签名）' : '无签名（App 侧无密钥）' }}</span>
        </div>
        <div v-if="!recent.signed">
          <span class="k">结果</span>
          <span>
            引擎归档为 <code>actions/*-unsigned.json</code>，<strong>卡未晋升，下一轮不执行</strong>
          </span>
        </div>
        <div>
          <span class="k">审计</span><span>{{ recent.detail }}</span>
        </div>
      </div>
      <p v-else class="muted">还没有批准记录（audit 时间线里没有 approve 行）。</p>
      <p class="muted">
        待批准草案：{{ pendingCount }} 份（status.drafts 中未标记 rejected 的数量）。
      </p>
    </NCard>

    <h4>正式批准流程（运维侧，SSH 到引擎主机）</h4>
    <ol class="steps">
      <li><code>ssh user@引擎主机</code></li>
      <li>
        <code
          >engine/omp_sign.py approve configs/&lt;项目&gt;.env
          control/inbox/pending/&lt;草案名&gt;.md</code
        >
      </li>
      <li>
        产出 <code>control/actions/{ts}-retry-{phase}.json</code>（含 sig）；runner 下一轮消费 →
        <code>validate_card</code> → 晋升 <code>phases/</code> → 执行
      </li>
    </ol>

    <h4>运行器心跳</h4>
    <div v-if="props.runner" class="fields">
      <div>
        <span class="k">日志</span><span>{{ props.runner.log }}</span>
      </div>
      <div>
        <span class="k">最近活动</span><span>{{ formatTs(props.runner.last) }}</span>
      </div>
      <div>
        <span class="k">心跳年龄</span><span>{{ props.runner.age_seconds ?? '—' }} 秒</span>
      </div>
      <div>
        <span class="k">状态</span>
        <span v-if="props.runner.alive === null">尚无日志，无法判断</span>
        <span v-else-if="props.runner.alive">心跳正常</span>
        <span v-else class="offline">运行器离线（心跳超时，不是前端轮询失败）</span>
      </div>
      <div v-if="props.runner.tail.length">
        <span class="k">日志尾</span>
        <pre class="tail">{{ props.runner.tail.join('\n') }}</pre>
      </div>
    </div>
    <p v-else class="muted">—</p>

    <h4>常见误区</h4>
    <ul class="myths">
      <li>
        在 App 点「批准」就以为卡会执行 →
        <strong>只是投递到邮箱（control/action.json），无签名， 卡不会晋升，也不会被执行</strong>
      </li>
      <li>
        以为从旧界面或无签名入口批准就能直接跑卡 → <strong>私钥不在工作区网关里，无签名不会晋升</strong>
      </li>
      <li>
        只有<strong>引擎主机上的 <code>omp_sign.py approve</code></strong> 才是正式批准
      </li>
    </ul>
  </div>
</template>

<style scoped>
.core {
  font-size: 13px;
  line-height: 1.8;
  margin: 0 0 12px;
}
.fields {
  font-size: 12px;
  line-height: 1.9;
}
.fields > div {
  display: flex;
  gap: 8px;
  word-break: break-all;
}
.k {
  flex: 0 0 72px;
  color: var(--text-3);
}
.offline {
  color: var(--err);
  font-weight: 600;
}
.muted {
  color: var(--text-3);
  font-size: 12px;
}
.steps {
  font-size: 12px;
  line-height: 1.9;
  margin: 0;
  padding-left: 20px;
}
.myths {
  font-size: 13px;
  line-height: 2;
  margin: 0;
  padding-left: 18px;
}
h4 {
  margin: 16px 0 8px;
  font-size: 13px;
}
code {
  background: var(--code-bg);
  padding: 0 4px;
  border-radius: 3px;
}
.tail {
  margin: 0;
  font-size: 11px;
  white-space: pre-wrap;
  word-break: break-all;
  background: var(--surface-2);
  padding: 4px 6px;
  border-radius: 4px;
}
</style>
