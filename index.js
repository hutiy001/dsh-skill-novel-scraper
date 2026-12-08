// 小说抓取器技能插件（Host half）
// 把 assets/novel-scraper/SKILL.md 作为 ctx.skills 运行时技能注册，
// 任何智能体/会话/预设都能在技能目录中发现并加载它。
//
// 设计要点：
//  - 技能正文从 assets/<name>/SKILL.md 每次加载重读，改 SKILL.md 无需重启、无需改版本号；
//  - resourceBase 指向 assets/<name>/，技能里引用的 scripts/、references/ 相对资源据此解析；
//  - 只依赖 Node 内置模块，无第三方依赖、无构建步骤、无网络访问。

import { readFile } from 'node:fs/promises'
import { isAbsolute, join, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'skill-novel-scraper'
export const inject = ['skills']

const PROVIDER = 'dsh-skill-novel-scraper'
const SKILL_NAME = 'novel-scraper'

// 注意：包根 index.js 里必须用 './assets/'。
// 写成 '../assets/' 会解析到包的父目录，首次安装即踩过这个坑。
const DEFAULT_ASSET_ROOT = fileURLToPath(new URL('./assets/', import.meta.url))

/**
 * 解析 SKILL.md 的 YAML frontmatter，只取 description。
 * 支持单行标量与块标量（>、>-、|、|-）两种写法。
 */
function parseFrontmatter(raw, path) {
  const m = /^---\r?\n([\s\S]*?)\r?\n---(?:\r?\n|$)/u.exec(raw)
  if (m === undefined) throw new Error(`${PROVIDER}: ${path} 缺少 YAML frontmatter`)
  const lines = m[1].split(/\r?\n/)
  const start = lines.findIndex((line) => /^description:/.test(line))
  if (start < 0) throw new Error(`${PROVIDER}: ${path} 缺少 description`)
  const inline = lines[start].replace(/^description:\s*/, '').trim()
  let description = inline
  if (inline === '' || inline === '>-' || inline === '>' || inline === '|' || inline === '|-') {
    const body = []
    for (const line of lines.slice(start + 1)) {
      if (!/^\s+\S/.test(line)) break
      body.push(line.trim())
    }
    description = body.join('')
  }
  if (description.length === 0) throw new Error(`${PROVIDER}: ${path} 的 description 为空`)
  return { description, content: raw.slice(m[0].length).trim() }
}

/** 路径不存在属于持久失败（重试无用），其它读错误（如文件被占用）可重试。 */
function persistentReadFailure(error) {
  const code = error instanceof Error && 'code' in error ? error.code : undefined
  return code === 'ENOENT' || code === 'ENOTDIR'
}

export function apply(ctx, config = {}) {
  const root =
    typeof config.assetRoot === 'string' && config.assetRoot !== ''
      ? config.assetRoot
      : DEFAULT_ASSET_ROOT
  if (!isAbsolute(root)) throw new Error(`${PROVIDER}: assetRoot 必须是绝对路径`)

  const dir = join(root, SKILL_NAME)
  const file = join(dir, 'SKILL.md')
  let lastFailure = ''

  async function readSkill(signal) {
    let raw
    try {
      raw = await readFile(file, { encoding: 'utf8', signal })
    } catch (error) {
      if (signal?.aborted === true) throw error
      const failure = String(error)
      if (failure !== lastFailure) {
        lastFailure = failure
        ctx.logger.warn(`${PROVIDER}: 技能不可用：${failure}`)
      }
      return { kind: 'failed', error, persistent: persistentReadFailure(error) }
    }
    try {
      lastFailure = ''
      return { kind: 'loaded', ...parseFrontmatter(raw, file) }
    } catch (error) {
      lastFailure = String(error)
      ctx.logger.warn(`${PROVIDER}: ${String(error)}`)
      return { kind: 'failed', error, persistent: true }
    }
  }

  ctx.skills.registerProvider((control) => ({
    name: PROVIDER,
    async list(options) {
      const read = await readSkill(options.signal)
      if (read.kind === 'failed') return { candidates: [], complete: read.persistent }
      return {
        candidates: [
          {
            name: SKILL_NAME,
            description: read.description,
            invocation: { modelInvocable: true, userInvocable: true },
            provider: PROVIDER,
            source: 'bundled',
            rank: 600,
            resourceBase: { kind: 'directory', path: dir.split(sep).join('/') },
            locator: file,
          },
        ],
        complete: true,
      }
    },
    async get(candidate, options) {
      const { rank: _rank, locator: _locator, ...summary } = candidate
      const read = await readSkill(options.signal)
      if (read.kind === 'failed') {
        if (!read.persistent) throw read.error
        control.invalidate()
        return undefined
      }
      return { ...summary, content: read.content }
    },
  }))
}
