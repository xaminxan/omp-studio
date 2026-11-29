<script setup lang="ts">
// §2.1 阶段卡列表：卡号 / 名称 / 状态 / 失败数 / 报错与诊断 / 操作。
import { NDataTable } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'
import { h, resolveComponent } from 'vue'
import type { OrchestraStatusCard } from '../../types/orchestra'
import { cardStatusLabel } from './format'

const props = defineProps<{ cards: OrchestraStatusCard[] }>()
const emit = defineEmits<{
  (e: 'evidence', phase: string): void
}>()

function diagTagInfo(r: OrchestraStatusCard): { text: string; type: 'warning' | 'info' | 'error' | 'default' } | null {
  if (r.status !== 'failed') return null
  if (r.diagnosis_state === 'waiting_llm') return { text: '等待 LLM 诊断', type: 'warning' }
  if (r.diagnosis_state === 'action_pending') return { text: '恢复动作待执行', type: 'info' }
  if (r.diagnosis_state === 'stopped_by_llm') return { text: 'LLM 裁决 STOP', type: 'error' }
  if (r.diagnosis_state === 'diagnosed') return { text: `LLM: ${r.verdict || '已诊断'}`, type: 'info' }
  return null
}

const cols: DataTableColumns<OrchestraStatusCard> = [
  { title: '卡号', key: 'phase', width: 70, render: (r) => r.phase.split('-')[0] },
  {
    title: '名称',
    key: 'name',
    width: 220,
    render: (r) => r.title ? `${r.phase.replace(/^[0-9]{2}[a-z]?-/, '')}（${r.title}）` : r.phase.replace(/^[0-9]{2}[a-z]?-/, ''),
  },
  {
    title: '状态',
    key: 'status',
    width: 96,
    render: (r) =>
      h(
        resolveComponent('NTag'),
        {
          size: 'small',
          type: r.status === 'done' ? 'success' : r.status === 'running' ? 'info' : r.status === 'failed' ? 'error' : 'default',
        },
        { default: () => cardStatusLabel(r.status, r.source) },
      ),
  },
  { title: '失败数', key: 'fails', width: 72 },
  {
    title: '报错与诊断状态',
    key: 'detail',
    minWidth: 260,
    render: (r) => {
      if (r.status !== 'failed') {
        if (r.verdict && r.fails > 0) {
          return h('span', { style: 'color: var(--text-3); font-size: 12px;' }, `历史裁决 ${r.verdict} 已恢复`)
        }
        return h('span', { style: 'color: var(--text-3);' }, '—')
      }
      const tag = diagTagInfo(r)
      const errText = (r.errors && r.errors.length ? r.errors.join('；') : '') || r.root_cause || '暂无详细报错（查看日志）'
      const subText = r.diagnosis_summary || ''
      return h('div', { style: 'display:flex; flex-direction:column; gap:4px;' }, [
        h('div', { style: 'display:flex; align-items:center; gap:6px; flex-wrap:wrap;' }, [
          tag
            ? h(
                resolveComponent('NTag'),
                { size: 'tiny', type: tag.type, bordered: false },
                { default: () => tag.text },
              )
            : null,
          h('span', { style: 'color: var(--err); font-size: 12px; word-break: break-word;' }, errText),
        ]),
        subText && subText !== errText
          ? h('span', { style: 'color: var(--text-3); font-size: 11px; word-break: break-word;' }, subText)
          : null,
      ])
    },
  },
  {
    title: '操作',
    key: 'ops',
    width: 100,
    render: (r) =>
      h(
        resolveComponent('NButton'),
        {
          size: 'tiny',
          quaternary: true,
          disabled: r.status !== 'done',
          onClick: () => emit('evidence', r.phase),
        },
        { default: () => (r.status === 'done' ? '查看证据' : '—') },
      ),
  },
]
</script>

<template>
  <NDataTable
    :columns="cols"
    :data="props.cards"
    :row-key="(r: OrchestraStatusCard) => r.phase"
    :max-height="360"
    size="small"
  />
</template>
