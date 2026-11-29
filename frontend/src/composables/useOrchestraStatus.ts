// 编排 status 轮询（OMP-FRONTEND-GUIDE §六「状态轮询 Hook」）。
// 间隔 10 秒；停口四个：组件卸载、页面隐藏（visibilitychange）、快照 stopped、调用方 stop()。
// 单飞：上一轮没回来不开下一轮；轮询只读 status，不发写请求。
import { getCurrentInstance, getCurrentScope, onBeforeUnmount, onScopeDispose, ref, watch } from 'vue'
import { useOrchestraStore } from '../stores/orchestra'

export const POLL_INTERVAL_MS = 10_000

export function useOrchestraStatus(options: { immediate?: boolean } = {}) {
  const store = useOrchestraStore()
  const polling = ref(false)

  let timer: ReturnType<typeof setTimeout> | null = null
  let running = false
  let disposed = false

  // 页面隐藏不轮询；引擎 .stop 令牌在（stopped）时也不轮询——快照不会变。
  // 鉴权失败同样停：否则每 10 秒打一次 401，登录页刚跳过去又被冲一次。
  const pauseTick = () =>
    (typeof document !== 'undefined' && document.hidden) ||
    store.status?.stopped === true ||
    store.authError !== null

  function clear() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
    polling.value = false
  }

  async function tick() {
    timer = null
    if (disposed || running) return
    if (pauseTick()) {
      clear()
      return
    }
    running = true
    polling.value = true
    try {
      await store.fetchProjects()
      if (store.selectedProject || store.projects.length > 0) {
        await store.fetchStatus(true)
      }
    } finally {
      running = false
    }
    if (disposed || pauseTick()) {
      clear()
      return
    }
    timer = setTimeout(tick, POLL_INTERVAL_MS)
  }

  function start() {
    if (disposed || polling.value) return
    void tick()
  }

  function onVisibility() {
    // 隐藏即停；重新可见时立刻补一轮，避免挂着 10 秒前的旧快照。
    if (typeof document !== 'undefined' && document.hidden) clear()
    else start()
  }

  // 开跑与收尾都挂在当前 Vue 作用域上：组件里即 setup 与卸载。
  if (options.immediate ?? true) start()
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibility)
  }

  const dispose = () => {
    disposed = true
    clear()
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }
  // 组件内卸载用 onBeforeUnmount 先停；作用域整体销毁（effectScope.stop）走 onScopeDispose。
  // 无组件也无 effectScope 时 onScopeDispose 只会告警且什么都不挂——此时靠调用方 stop()，
  // 绝不能假装收尾成功（否则 visibilitychange 监听器就漏在 document 上）。
  if (getCurrentInstance()) onBeforeUnmount(dispose)
  else if (getCurrentScope()) onScopeDispose(dispose)

  // dispose：完整收口（置 disposed + 停表 + 摘 visibilitychange），供页面手动收尾；
  // 新增导出，既有四个字段与行为不变。
  watch(
    () => store.status?.stopped,
    (stopped) => {
      if (stopped === false && !disposed) start()
    },
  )

  return { store, polling, start, stop: clear, dispose }
}
