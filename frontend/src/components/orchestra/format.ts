// orchestra 五个展示组件共用的纯格式化：零 IO、零请求、不碰 store。
// 只做「后端字段 -> 显示文本」的映射，判据一律在服务端（薄客户端纪律，§11.7）。
// 状态文案：§2.1 表格里 done/failed/queued 三态。
// 卡片上的 status 是后端透传的字符串（类型声明写得再窄，运行期也只照抄）。
export function cardStatusLabel(status: string, source?: string): string {
  if (status === 'done') return '已完成'
  if (status === 'running') return '正在运行中'
  if (status === 'failed') return '失败'
  if (status === 'queued') return source === 'backlog' ? '待投递排队' : '排队中'
  return status
}

// 草案名 -> 目标卡号：`20261124-231412-13-p1-xxx.md` -> `13-p1-xxx`。
// 解析不出来就原样返回草案名，绝不猜一个卡号出来。
export function draftPhase(draft: string): string {
  const base = draft.replace(/\.md$/i, '')
  const m = /^\d{8}-\d{6}-(.+)$/.exec(base)
  return m ? m[1] : base
}

// 审计行的额外键（服务端按动词附带，service.py:_audit）按 §2.3 表给出中文名。
const AUDIT_EXTRA_LABEL: Readonly<Record<string, string>> = {
  admin: '是否 admin',
  chars: '字符数',
  confidence: '置信度',
  action: '动作',
  token: '令牌',
  created: '令牌新建',
  removed: '令牌移除',
  trace: 'Trace',
  approval: '批准说明',
  detail: '说明',
}

// 契约必备七个键（ts/actor/verb/phase/draft/signed/reason）由组件逐行渲染；
// 其余键原样列出，名字认识就给中文名，不认识就保留原键名。
export function auditExtras(ev: Record<string, unknown>): Array<[string, string]> {
  const skip = new Set(['ts', 'actor', 'verb', 'phase', 'draft', 'signed', 'reason'])
  const out: Array<[string, string]> = []
  for (const [k, v] of Object.entries(ev)) {
    if (skip.has(k)) continue
    const text =
      typeof v === 'string'
        ? v
        : typeof v === 'number' || typeof v === 'boolean'
          ? String(v)
          : JSON.stringify(v)
    out.push([AUDIT_EXTRA_LABEL[k] ?? k, text])
  }
  return out
}
