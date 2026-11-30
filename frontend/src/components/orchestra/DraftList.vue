<script setup lang="ts">
// §2.1 待批准草案：草案文件 / 目标卡号 / 时间 / 操作（预览、批准）。
// 批准只是投递到引擎邮箱、无签名（§2.4、§8）；`approvable` 是服务端判据，这里只透传。
// 预览正文无端点（§一.2 的 PUT 标注「需新增」），本卡不实现草案编辑器，预览只显示元信息。
import { NDataTable } from 'naive-ui'
import type { DataTableColumns } from 'naive-ui'
import { h, resolveComponent } from 'vue'
import type { OrchestraStatusDraft } from '../../types/orchestra'
import { draftPhase } from './format'
import { formatTs } from '../../utils/time'

const props = defineProps<{ drafts: OrchestraStatusDraft[] }>()
const emit = defineEmits<{
  (e: 'preview', draft: OrchestraStatusDraft): void
  (e: 'approve', draft: OrchestraStatusDraft): void
  (e: 'enqueue', draft: OrchestraStatusDraft): void
  (e: 'enqueue-run', draft: OrchestraStatusDraft): void
}>()

// 单元格渲染里的组件要在 render 内解析：SSR 渲染时 setup 期解析不到。
const cols: DataTableColumns<OrchestraStatusDraft> = [
  {
    title: '草案文件',
    key: 'draft',
    render: (r) => r.draft,
    ellipsis: { tooltip: true },
  },
  { title: '目标卡号', key: 'phase', width: 220, render: (r) => r.phase || draftPhase(r.draft) },
  { title: '时间', key: 'ts', width: 150, render: (r) => formatTs(r.ts) },
  {
    title: '操作',
    key: 'ops',
    width: 360,
    render: (r) =>
      h(resolveComponent('NSpace'), { size: 4 }, () => [
        h(
          resolveComponent('NButton'),
          { size: 'tiny', quaternary: true, onClick: () => emit('preview', r) },
          { default: () => '预览' },
        ),
        h(
          resolveComponent('NButton'),
          {
            size: 'tiny',
            type: 'primary',
            ghost: true,
            disabled: !r.approvable,
            onClick: () => emit('approve', r),
          },
          { default: () => '批准' },
        ),
        h(
          resolveComponent('NButton'),
          {
            size: 'tiny',
            tertiary: true,
            disabled: r.rejected,
            title: r.rejected ? '被拒留档草案不可入队，改写需求重新生成' : undefined,
            onClick: () => emit('enqueue', r),
          },
          { default: () => '入队' },
        ),
        h(
          resolveComponent('NButton'),
          {
            size: 'tiny',
            type: 'success',
            tertiary: true,
            disabled: r.rejected,
            title: r.rejected ? '被拒留档草案不可入队，改写需求重新生成' : undefined,
            onClick: () => emit('enqueue-run', r),
          },
          { default: () => '入队并跑' },
        ),
        r.rejected
          ? h(
              resolveComponent('NTag'),
              { size: 'tiny', type: 'warning' },
              { default: () => '已拒绝' },
            )
          : null,
      ]),
  },
]
</script>

<template>
  <NDataTable
    :columns="cols"
    :data="props.drafts"
    :row-key="(r: OrchestraStatusDraft) => r.draft"
    size="small"
  />
</template>
