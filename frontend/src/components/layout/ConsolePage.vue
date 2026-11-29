<script setup lang="ts">
// 页面骨架 v2：页头（标题 / 说明 / 操作）+ 可选页签 + 正文。
//
// 不再有第二栏导航：分区多到需要列表时，用页签横排在标题下方。
// 这样正文在 1024 宽度也能拿到整行，左栏消失后不再出现「总览 228px、
// 右侧空白」这种断点错位。对话页仍需要自己的会话侧栏，由页面内部实现。
//
// flush：正文不做内边距、不滚动，给对话页的消息流 + 输入区使用。
// wide：详情页需要更宽（排盘结果）时放宽正文上限。
import { computed, useSlots } from 'vue'

const props = defineProps<{
  title: string
  subtitle?: string
  flush?: boolean
  wide?: boolean
}>()

const slots = useSlots()
const hasTabs = computed(() => !!slots.tabs)
</script>

<template>
  <main
    class="console-page"
    :class="{
      'console-page--flush': props.flush,
      'console-page--wide': props.wide,
      'console-page--tabs': hasTabs,
    }"
  >
    <header class="page-head">
      <div class="page-head-inner">
        <div class="page-titles">
          <h1 class="page-title">{{ title }}</h1>
          <p v-if="subtitle" class="page-sub">{{ subtitle }}</p>
        </div>
        <div v-if="$slots.actions" class="page-actions">
          <slot name="actions" />
        </div>
      </div>
    </header>

    <nav v-if="hasTabs" class="page-tabs" aria-label="页内分区">
      <div class="page-tabs-inner" role="tablist">
        <slot name="tabs" />
      </div>
    </nav>

    <div class="page-body">
      <div class="page-body-inner">
        <slot />
      </div>
    </div>
  </main>
</template>

<style scoped>
.console-page {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
  background: var(--bg);
}
.page-head {
  flex: 0 0 auto;
  padding-top: var(--sp-5);
  background: var(--surface);
}
.page-head-inner {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: 0 var(--sp-6);
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--sp-4);
}
.page-titles {
  min-width: 0;
}
.page-title {
  margin: 0;
  font-size: var(--fs-2xl);
  font-weight: 650;
  letter-spacing: -0.025em;
  line-height: 1.15;
}
.page-sub {
  max-width: 80ch;
  margin: var(--sp-2) 0 0;
  color: var(--text-3);
  font-size: var(--fs-sm);
  line-height: 1.5;
}
.page-actions {
  flex: none;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: flex-end;
  gap: var(--sp-2);
  padding-top: 2px;
}
.page-tabs {
  flex: 0 0 auto;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
}
.page-tabs-inner {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-3) var(--sp-6) 0;
  display: flex;
  align-items: flex-end;
  gap: var(--sp-1);
  overflow-x: auto;
  scrollbar-width: none;
}
.page-tabs-inner::-webkit-scrollbar {
  display: none;
}
.page-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}
.page-body-inner {
  max-width: var(--page-max);
  margin: 0 auto;
  padding: var(--sp-5) var(--sp-6) var(--sp-7);
}
/* 没有页签的页面：页头自己收口，正文从分隔线下方开始。 */
.console-page:not(.console-page--tabs) .page-head {
  padding-bottom: var(--sp-4);
  border-bottom: 1px solid var(--border);
}
.console-page--wide .page-head-inner,
.console-page--wide .page-tabs-inner,
.console-page--wide .page-body-inner {
  max-width: calc(var(--page-max) + 280px);
}
/* 对话页：正文自己分配高度。 */
.console-page--flush .page-body {
  overflow: hidden;
}
.console-page--flush .page-body-inner {
  max-width: none;
  height: 100%;
  padding: 0;
}
.console-page--flush .page-body-inner > * {
  height: 100%;
}
@media (max-width: 900px) {
  .page-head {
    padding-top: var(--sp-4);
  }
  .page-head-inner {
    padding: 0 var(--sp-4);
  }
  .page-tabs-inner {
    padding: var(--sp-2) var(--sp-4) 0;
  }
  .page-body-inner {
    padding: var(--sp-4) var(--sp-4) var(--sp-6);
  }
}
@media (max-width: 720px) {
  .page-head-inner {
    flex-direction: column;
    align-items: stretch;
    gap: var(--sp-2);
    padding: 0 var(--sp-3);
  }
  .page-title {
    font-size: var(--fs-xl);
  }
  .page-sub {
    margin-top: var(--sp-1);
  }
  .page-actions {
    justify-content: flex-start;
  }
  .page-tabs-inner {
    padding: var(--sp-2) var(--sp-3) 0;
    /* 手机上页签折行，所有分区一眼可见；横滑会把「槽位」这类末尾分区藏起来。 */
    flex-wrap: wrap;
    overflow-x: visible;
  }
  .page-body-inner {
    padding: var(--sp-3) var(--sp-3) var(--sp-5);
  }
}
</style>
