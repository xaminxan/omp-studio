// 草案卡只读预检（OMP-FRONTEND-GUIDE §2.2 第 4 步、§四）。
//
// 判据来源是**引擎本体**，不是 §四 的示例代码：
//   orchestra/service.py:SECTIONS     五段标题（目标/允许改动/必须遵守/完成证据/禁止）
//   orchestra/service.py:_ALLOW       `^#+ ?允许改动[ \t]*\n(.*?)(?=^#+ |\Z)`，re.S | re.M
//   orchestra/service.py:_FORBIDDEN   六项禁触词，re.search 在允许改动段体上
//   orchestra/service.py:CARD_RE      卡号 `^[0-9]{2}[a-z]?-.+`
//   orchestra/service.py:_directive   允许改动为空 / 碰门禁 / 卡号不合法 -> card_rejected
//
// 与引擎的唯一差异在**标题行**：引擎的 `_HEADING = r"^#+ ?%s[ \t]*$"` 经
// `re.search(.., re.M)` 命中任意行，但 `$` 允许匹配文本末尾的**换行符之前**，
// 所以 `\Z` 结尾的文件里最后一段（常见是 `# 禁止`）永远匹配不上——这是引擎侧的
// 缺陷，前端复制它只会让真卡的预检变红。这里把「文件末尾」也认成行尾，
// 是对所有卡都放宽到「仅修该缺陷」的那一位，其余（前缀命中即算标题、
// `[ \t]*` 内不含换行、空白段体算空）与引擎逐字一致。
//
// 前端预检**通过不等于引擎通过**：引擎还会核对引擎源码里的正则字面量，
// 前端不持有那套字面量，只会随版本漂移（§2.2 警示）。本文件因此只读、
// 无 IO、无状态：同一个输入永远同一个结论。

export const SECTION_TITLES = ['目标', '允许改动', '必须遵守', '完成证据', '禁止'] as const
export type SectionTitle = (typeof SECTION_TITLES)[number]

export const ALLOW_SECTION: SectionTitle = '允许改动'

// 六项禁触词：判据是**字面量**（引擎把它们拼成 `run_tests\.py|tests/|...`）。
// 逐字照抄 orchestra/service.py:_FORBIDDEN，一个字符都不许少：少一项就是
// 「前端放行、引擎拒绝」的假通过，比多拦一项坏得多。
export const FORBIDDEN_TERMS = [
  'run_tests.py',
  'tests/',
  'control/',
  'report/',
  'chmod',
  'git config',
] as const

// 卡号：两位数字 + 可选一个小写字母 + 连字符 + 至少一个字符（引擎 CARD_RE）。
// `m` 不改变单行卡号的行为（`^`/`$` 按行）；`.` 不跨行，与 Python 默认同侧。
export const PHASE_REGEX = /^[0-9]{2}[a-z]?-.+$/m

// 引擎头部 `^#+ ?` 的前半段：`#` 后最多一个空格（有则必须只有一个）。
// `/gm`：`^` 认每个行首；`/g` 让 `exec` 记住 `lastIndex`（不带 `g` 时 `lastIndex`
// 被忽略，扫不过第一个行首）。所有 `lastIndex` 都先归零，不跨卡残留。
// 扫描在**原串**上推进，不切片——切片会把行内 `#` 当成新行首。
const HEAD_PREFIX = /^#+ ?/gm
// 引擎段尾 `(?=^#+ |\Z)`：下一个 `#` 标题行（`^#+ ` 要求井号后有一个空格）或文本末尾。
// 只有这一位——不能把行尾也算成段尾，否则多行段体被截在第一行，禁触词漏检即放宽判据。
// `/g` 只为让每次 `exec` 从段头起扫（等价于引擎每次 `re.search` 都从头扫）。
const BODY_END = /^#+ /gm

export interface CardSection {
  title: SectionTitle
  content: string
  valid: boolean
  issues: string[]
}

export interface ValidationResult {
  ok: boolean
  sections: CardSection[]
  phaseValid: boolean
  // 全部问题（段内 + 卡号），按段序排列；界面「校验结果」逐条列出这里的内容。
  errors: string[]
}

// 引擎 `re.search(HEAD + 标题 + TAIL, card, re.M)` 的标题行定位：从行首起扫，
// 返回 `#` 行首与段体
// 起点（标题行换行符的位置，文件末尾则为文本末尾）。
function findHeading(card: string, title: string): { index: number; body: number } | null {
  HEAD_PREFIX.lastIndex = 0
  for (;;) {
    const head = HEAD_PREFIX.exec(card)
    if (!head) return null
    const at = head.index
    const rest = at + head[0].length
    if (card.startsWith(title, rest)) {
      // 标题之后的 `[ \t]*$`：先吃同行空白，再看行尾。
      // 段体从**换行符本身**起算：引擎 `_ALLOW` 的 `\n` 在组外，组 1 从下一行开始。
      let tail = rest + title.length
      while (tail < card.length && (card[tail] === ' ' || card[tail] === '\t')) tail++
      if (tail === card.length) return { index: at, body: tail }
      // 唯一对引擎的放宽：`$` 在文本末尾的换行前不匹配（`\Z` 只认绝对末尾），
      // 所以真实卡的最后一段（常见是「禁止」）在引擎正则下恒不命中——那不是卡错。
      if (card[tail] === '\n') return { index: at, body: tail }
    }
    // 前进一个字符：`/gm` 的 `^` 只在真行首命中，行内 `#` 不会被当标题。
    HEAD_PREFIX.lastIndex = at + 1
  }
}

// 段体：标题行的换行之后，到下一个 `^#+ ` 或文本末尾（引擎 _ALLOW 的 `.*?` + lookahead）。
// `body` 指在标题行的换行符上；标题行就是最后一行（无换行）则段体为空。
function sectionBody(card: string, body: number): string {
  if (card[body] === '\n') return card.slice(body + 1, bodyEnd(card, body + 1))
  return ''
}

function bodyEnd(card: string, from: number): number {
  BODY_END.lastIndex = from
  const m = BODY_END.exec(card)
  return m ? m.index : card.length
}

// 卡号的取值顺序与引擎 `_directive` 一致：plan 的 `_phase`/`next_phase` 先于卡体；
// 前端拿不到 plan，先看 frontmatter `phase:`（§四 的同一顺序），再取卡体首个匹配，
// 最后由调用方用文件名兜底（引擎落盘的文件名就是 `<stamp>-<safe phase>.md`）。
export function extractPhase(cardMd: string, cardName?: string): string {
  const fm = /^phase:[ \t]*(.+)$/m.exec(cardMd)
  if (fm) return fm[1].trim()
  const body = /^[0-9]{2}[a-z]?-.+/m.exec(cardMd)
  if (body) return body[0].trim()
  if (cardName) {
    // `20261124-231412-13-p1-xxx.md` -> `13-p1-xxx`（orchestra/service.py:_directive）。
    const m = /^[0-9]{8}-[0-9]{6}-(.+)\.md$/.exec(cardName)
    if (m) return m[1]
  }
  return ''
}

export function validateCard(cardMd: string, cardName?: string): ValidationResult {
  const sections: CardSection[] = []
  const errors: string[] = []

  for (const title of SECTION_TITLES) {
    const head = findHeading(cardMd, title)
    const content = head ? sectionBody(cardMd, head.body) : ''
    const issues: string[] = []

    // 缺标题与空段体都按引擎的「允许改动为空 / 缺一节」口径报出来。
    if (!head) issues.push(`缺一段：${title}（引擎口径「缺一节 ${title}」）`)
    if (!content.trim()) issues.push(`${title} 为空`)
    if (title === ALLOW_SECTION) {
      for (const term of FORBIDDEN_TERMS) {
        if (content.includes(term)) issues.push(`${title} 碰门禁：${term}`)
      }
    }

    sections.push({ title, content, valid: issues.length === 0, issues })
    errors.push(...issues)
  }

  const phase = extractPhase(cardMd, cardName)
  const phaseValid = PHASE_REGEX.test(phase)
  if (!phaseValid) errors.push(phase ? `卡号不合法：${phase}` : '卡号不合法：取不到卡号')

  return {
    ok: sections.every((s) => s.valid) && phaseValid,
    sections,
    phaseValid,
    errors,
  }
}
