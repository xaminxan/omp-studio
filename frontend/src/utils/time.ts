// 展示层时间格式化：后端给 ISO 字符串、本地历史给毫秒数，统一成
// `YYYY-MM-DD HH:mm`。解析失败就原样返回，绝不猜一个日期出来。
export function formatTs(value: string | number | Date | null | undefined): string {
  if (value === null || value === undefined || value === '') return '—'
  const d = value instanceof Date ? value : new Date(value)
  if (Number.isNaN(d.getTime())) return String(value)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}
