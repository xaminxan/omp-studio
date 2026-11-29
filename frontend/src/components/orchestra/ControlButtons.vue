<script setup lang="ts">
// 运行控制三态按钮：运行 / 暂停 / 停止。
// 当前所处状态对应的按钮呈灰色不可点击（disabled），一目了然；其余可切换动作高亮可点。
import { computed } from 'vue'
import { NButton, NSpace, NTag } from 'naive-ui'
import type { OrchestraControlKind } from '../../types/orchestra'

const props = defineProps<{
  stopped: boolean
  halted: boolean
  cycleRunning: boolean
  loading?: boolean
}>()
const emit = defineEmits<{
  (e: 'control', kind: OrchestraControlKind): void
}>()

const isRunActive = computed(() => !props.stopped && !props.halted)

const stateBadge = computed<{ text: string; type: 'success' | 'warning' | 'error' | 'info' }>(() => {
  if (props.stopped) return { text: '当前：已停止', type: 'error' }
  if (props.halted) return { text: '当前：已暂停', type: 'warning' }
  if (props.cycleRunning) return { text: '当前：运行中（周期执行中）', type: 'info' }
  return { text: '当前：运行中（自动调度）', type: 'success' }
})
</script>

<template>
  <NSpace align="center" :size="8" :wrap="true">
    <NTag size="small" :type="stateBadge.type" :bordered="false">
      {{ stateBadge.text }}
    </NTag>

    <NButton
      size="small"
      :type="isRunActive ? 'default' : 'success'"
      :secondary="!isRunActive"
      :disabled="isRunActive || props.loading"
      :title="isRunActive ? '当前已处于运行调度状态' : '恢复运行：解除停止/暂停令牌，允许继续调度'"
      aria-label="运行"
      @click="emit('control', 'enable')"
    >
      {{ isRunActive ? '运行中' : '运行' }}
    </NButton>

    <NButton
      size="small"
      :type="props.halted ? 'default' : 'warning'"
      :secondary="!props.halted"
      :disabled="props.halted || props.loading"
      :title="props.halted ? '当前已处于暂停状态（.stalled）' : '暂停：不再启动新周期，保留当前状态'"
      aria-label="暂停"
      @click="emit('control', 'halt')"
    >
      {{ props.halted ? '已暂停' : '暂停' }}
    </NButton>

    <NButton
      size="small"
      :type="props.stopped ? 'default' : 'error'"
      :secondary="!props.stopped"
      :disabled="props.stopped || props.loading"
      :title="props.stopped ? '当前已处于停止状态（.stop）' : '停止：创建 .stop 令牌，不再启动新周期'"
      aria-label="停止"
      @click="emit('control', 'stop')"
    >
      {{ props.stopped ? '已停止' : '停止' }}
    </NButton>
  </NSpace>
</template>
