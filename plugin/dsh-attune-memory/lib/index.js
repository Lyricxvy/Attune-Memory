/**
 * dsh-attune-memory —— DeepSeek Harness 的长期记忆插件（宿主侧接线）。
 *
 * 三条通道各管一段（ADR-005，ADR-019 改过一次）：
 *   S1 通道 `systemPrompt.section(order=150)`：常量"记忆怎么用"手册。
 *   S2 通道 `systemPrompt.section(order=155)`：always 层的稳定事实。
 *     两者都在 system prompt 里，而不是历史消息里 —— 因为历史会被**任何一层**压缩器折叠：
 *     DSH 自己的 `compaction-basic` 会发 `compaction/end`（我们能听见），而代理层的 ACP
 *     （billion-context）在服务端重写请求体，既不发事件、也不改会话状态，我们什么都收不到。
 *     放 system prompt 是唯一不依赖"谁能通知我"的位置：DSH 每个请求都重新渲染它，
 *     `compaction-basic` 的每个区间也只从"第一个不是 system/message 的节点"开始。
 *   T 通道 `agent/pre-step`：与当前问题相关的记忆，插在最后一条真人消息之前；压缩后由
 *     本插件的 `reinjectPending` 负责整块重建，另有一条"注入过的内容 N 轮后允许重发"的兜底。
 *
 * 写入（ADR-006）：模型工具为主，`turn/end` 的确定性句式抽取为辅。
 * 引擎（ADR-008）：常驻 Python 子进程 + stdio JSON-RPC；任何一步失败都 fail-open。
 */
import { existsSync, mkdirSync, readFileSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { EngineClient } from './engine.js'
import { extractCandidates } from './extract.js'
import { isHumanMessage, messageText } from './message.js'
import { Recall, guessDomain } from './recall.js'
import { registerRoutes } from './routes.js'
import { buildTools } from './tools.js'

export const name = 'dsh-attune-memory'
/** Cordis 只允许访问声明过的服务；漏了不会编译报错，而是运行时报 "cannot get property ... without inject"。 */
export const inject = ['tools', 'systemPrompt']

/** S1 通道位置：排在第一方指引之后、harness/source 之类靠后的段落之前。 */
const MANUAL_ORDER = 150
/** S2 通道位置：紧跟手册之后、仍在 system prompt 内。 */
const STABLE_ORDER = 155
const MAINTENANCE_INTERVAL_MS = 60 * 60 * 1000

export function apply(ctx, config = {}) {
  const settings = resolveConfig(config)
  const log = ctx.logger ?? console
  const manualSupplement = readSupplement(settings.manualFile, log)

  const engine = new EngineClient({
    python: settings.python,
    engineDir: settings.engineDir,
    dbPath: settings.dbPath,
    // 发布树里包名是 attune_memory（rename.py 改名），源码树里是 memory。
    // 默认按发布树走；源码树里跑测试时用 engineModule 配置覆盖。
    engineModule: settings.engineModule,
    timeoutMs: settings.timeoutMs,
    log,
    debug: settings.debug,
  })
  const recall = new Recall({ engine, log })
  const manualFor = (context) => [recall.manualFor(String(context?.agent?.session?.id ?? '')), manualSupplement]
    .filter(Boolean).join('\n\n')
  let disposed = false

  /** 会话 → 本回合待抽取的真人消息（turn/end 时消费）。 */
  const pendingTexts = new Map()
  /** M2：会话 → 最近 5 句真人原话（只在内存里，用来把碎片拼成一句可读的自述）。 */
  const recentTexts = new Map()
  /** 会话 → 该回合是否已经通过模型工具写入。 */
  const turns = new Map()

  ctx.effect(() => {
    const timer = setInterval(() => {
      void engine.call('tick').catch((error) => {
        log.warn?.(`dsh-attune-memory: 计划维护失败：${error?.message ?? error}`)
      })
    }, MAINTENANCE_INTERVAL_MS)
    timer.unref?.()
    return () => {
      disposed = true
      clearInterval(timer)
      recall.forgetSession('*')
      engine.close()
    }
  })

  // ---------------------------------------------------------------- S 通道
  ctx.systemPrompt.section({
    name: 'memory:manual',
    order: MANUAL_ORDER,
    // 常量手册：文本一旦稳定，system 节点就不动，KV 前缀不会被我们自己打断。
    interpolate: false,
    text: manualFor,
  })

  // ---------------------------------------------------------------- S2 通道
  // 稳定事实放 section，不放 context：section 由 DSH 每个请求重新渲染，天然在"前缀"里；
  // context 会变成历史里的一条快照消息，被任何压缩层（尤其代理层 ACP）折叠后无声消失。
  ctx.systemPrompt.section({
    name: 'memory:stable',
    order: STABLE_ORDER,
    interpolate: false,
    // 绝不能带时间词：文本每轮都变，system 节点就每轮变，KV 前缀每轮断一次。
    text: () => recall.stableText,
  })

  // 新版宿主在 agent/pre-step 之前就取好了 system sections。
  // 在装配 waterfall 内等待读取，首个请求也能拿到当前授权的内容。
  ctx.on('system-prompt/assemble', async (_assembly, context, next) => {
    const presentation = await next()
    if (disposed) return presentation
    const available = await recall.refresh()
    return {
      ...presentation,
      sections: presentation.sections.map((section) => {
        if (section.name === 'memory:manual') {
          return { ...section, text: manualFor(context) }
        }
        if (section.name === 'memory:stable') return { ...section, text: available ? recall.stableText : '' }
        return section
      }),
    }
  })

  // ---------------------------------------------------------------- 写点
  // W-1.3：task 作用域的默认任务键 = 当前会话。任务级状态（"这轮在打包"）写进来
  // 只在本会话可见，不会漏成别人的全局事实。
  const sessionFromTool = (execution) => execution?.session ?? execution?.agent?.session
  for (const tool of buildTools(engine, {
    onWrite: (turn) => {
      if (turn && turns.get(turn.sessionId) === turn) turn.written = true
      void recall.refresh({ afterWrite: true })
    },
    domainFor: (value) => guessDomain(String(value ?? '')),
    probe: (execution) => recall.probe(String(sessionFromTool(execution)?.id ?? '')),
    toolTurn: (execution) => {
      const id = sessionFromTool(execution)?.id
      return id == null ? undefined : turns.get(String(id))
    },
    taskKey: (execution) => {
      const id = sessionFromTool(execution)?.id
      return id == null ? undefined : `session:${id}`
    },
  })) {
    try {
      ctx.tools.register(tool)
    } catch (error) {
      // 单个工具注册失败不该拖垮整个插件（重名、schema 不支持都可能）。
      log.warn?.(`dsh-attune-memory: 工具 ${tool.name} 注册失败：${error?.message ?? error}`)
    }
  }

  // ---------------------------------------------------------------- 管理页（P9）
  // 用 ctx.inject 而不是把 webServer 写进顶层 inject：记忆本体在无 Web 的组合
  // （headless）里也必须能用，管理页只是"在场就挂"的附加能力。
  ctx.inject?.(['connection', 'webServer'], (webCtx) => {
    try {
      const disposeRoutes = registerRoutes(webCtx, { engine, log, onWrite: () => { void recall.refresh({ afterWrite: true }) } })
      webCtx.effect(() => () => {
        try {
          disposeRoutes?.()
        } catch {
          /* 卸载时的清理失败不值得炸掉整个宿主 */
        }
      })
      log.info?.('dsh-attune-memory: 管理页已挂载（/dsh-attune-memory/）')
    } catch (error) {
      log.warn?.(`dsh-attune-memory: 管理页挂载失败：${error?.message ?? error}`)
    }
  })

  // ---------------------------------------------------------------- 会话事件
  ctx.on('session/event', (session, event) => {
    try {
      if (disposed || !event || typeof event.type !== 'string') return
      const sessionId = String(session?.id ?? 'unknown')

      if (event.type === 'compaction/end') {
        // data.error 为真表示压缩失败，此时历史没被替换，不需要重注入。
        if (event.data?.error) return
        recall.noteCompaction(sessionId)
        log.info?.('dsh-attune-memory: 检测到压缩完成，下一轮重建记忆上下文')
        return
      }

      if (event.type === 'user/message') {
        const message = event.data
        if (!isHumanMessage(message)) return
        const body = messageText(message).trim()
        if (!body) return
        // M2：跨轮缓冲。单句太短（"大三了""本校"）时，只有把前后几句拼起来才读得懂；
        // 这里只留最近 5 句，且不落盘，进程退出就没了。
        const history = recentTexts.get(sessionId) ?? []
        history.push(body)
        while (history.length > 5) history.shift()
        recentTexts.set(sessionId, history)
        if (body.length < 6) return
        const list = pendingTexts.get(sessionId) ?? []
        list.push(body)
        if (list.length > 20) list.shift() // 只关心最近几句，别把整个会话攒在内存里
        pendingTexts.set(sessionId, list)
        return
      }

      if (event.type === 'turn/start') {
        recall.noteTurn(sessionId)
        turns.set(sessionId, { sessionId, written: false })
        return
      }

      if (event.type === 'turn/end') {
        const texts = pendingTexts.get(sessionId)
        pendingTexts.delete(sessionId)
        const turn = turns.get(sessionId)
        turns.delete(sessionId)
        if (settings.extractFallback && texts && texts.length > 0 && turn) {
          void extractAndStore(texts, turn, recentTexts.get(sessionId) ?? [])
        }
        // 回合结束顺手刷新稳定块：别的地方（工具/另一个会话）可能刚写过库。
        void recall.refresh()
        return
      }

      if (event.type === 'session/disposed') {
        pendingTexts.delete(sessionId)
        recentTexts.delete(sessionId)
        turns.delete(sessionId)
        recall.forgetSession(sessionId)
      }
    } catch (error) {
      log.warn?.(`dsh-attune-memory: 会话事件处理失败（忽略）：${error?.message ?? error}`)
    }
  })

  /**
   * 兜底抽取：只认明确的自述句式，一条消息最多 3 条，全部按 inferred 记。
   *
   * 但先问一句"这轮模型自己写过吗"：主通道已经记过的东西，兜底再记一遍就是重复。
   * P8 真跑时这里翻过车 —— 同一句自我介绍被写了两遍，一条 0.95 一条 0.65，
   * 只检查宿主明确关联到本轮的工具写入。缺少会话上下文时走正常准入和去重。
   */
  async function extractAndStore(texts, turn, history = []) {
    // 四计数：抽取通道以前是"静默失败"的代名词 —— preview 挂了几个月，
    // 落库 0 条，界面上看不出任何异常。现在每次 turn/end 都把"试了几次/写成几条/
    // 被闸门拦下几条/失败几次"记进 memory_counter，诊断面板与 memory_probe 都能看见。
    const tally = { attempt: 0, written: 0, blocked: 0, failed: 0 }
    if (turn.written) {
      await recordExtract(tally, { skipped: 1 })
      return
    }

    const tryOne = async (body) => {
      const candidates = extractCandidates(body, { sourceConversationId: turn.sessionId })
      for (const candidate of candidates) {
        candidate.metadata = { ...candidate.metadata, operation_origin: 'fallback_extraction' }
        tally.attempt += 1
        try {
          // W2：先走候选预览，拿到"会怎么落库"再决定写不写。
          const plan = await engine.call('preview', candidate)
          if (plan?.would === 'ignore') {
            tally.blocked += 1
            log.debug?.(`dsh-attune-memory: 候选被闸门拦下（${plan.reason ?? '未给出理由'}）`)
            continue
          }
          if (!plan?.would) throw new Error('preview 响应缺少 would')
          const result = await engine.call('add', candidate)
          if (result?.action === 'ignore') {
            tally.blocked += 1
            log.debug?.(`dsh-attune-memory: 候选提交时被拦下（${result.reason ?? '未给出理由'}）`)
          } else if (['add', 'touch', 'update', 'supersede'].includes(result?.action)) {
            tally.written += 1
          } else {
            throw new Error(`add 响应中的 action 无效：${result?.action}`)
          }
        } catch (error) {
          tally.failed += 1
          log.debug?.(`dsh-attune-memory: 抽取写入失败（忽略）：${error?.message ?? error}`)
        }
      }
    }

    try {
      for (const body of texts) await tryOne(body)
      // M2：逐句抽不到、但上下文里有碎片时，把最近三句拼起来再试一次
      // （"我叫张三" + "大三" + "郑州的" 单独看都记不下完整画像）。
      if (tally.written === 0 && history.length >= 2) await tryOne(history.slice(-3).join('，'))
    } finally {
      await recordExtract(tally)
    }
  }

  /**
   * 把一轮抽取的四个数字记进引擎。
   *
   * 为什么不在这里直接 log：日志只在开启 debug 时可见，而"抽取默默死了"恰恰是
   * 没人开 debug 时才发生的。计数落库后，`memory_probe` / 诊断面板能直接读出来。
   */
  async function recordExtract(tally, extra = {}) {
    const counters = {
      extract_attempt: tally.attempt,
      extract_written: tally.written,
      extract_blocked: tally.blocked,
      extract_failed: tally.failed,
      ...(extra.skipped ? { extract_skipped: extra.skipped } : {}),
    }
    // 全零且没跳过就不必每次 turn/end 都写库（空轮次太多了）。
    const total = Object.values(counters).reduce((sum, n) => sum + n, 0)
    if (!total) return
    try {
      await engine.call('record', { counters })
    } catch (error) {
      log.debug?.(`dsh-attune-memory: 记抽取计数失败（忽略）：${error?.message ?? error}`)
    }
  }

  // ---------------------------------------------------------------- T 通道
  ctx.on('agent/pre-step', async (payload, next) => {
    const decision = await next()
    if (disposed) return decision
    try {
      if (!recall.manualFor()) await recall.refresh()
      return await recall.inject(payload, decision)
    } catch (error) {
      // 注入失败必须放行原始消息：宁可这一轮没有记忆，也不能没有用户的话。
      log.warn?.(`dsh-attune-memory: 注入失败（fail-open）：${error?.message ?? error}`)
      return decision
    }
  })

  // 启动时就拉一次，让第一轮的 S1/S2 通道就有内容（失败也无所谓，pre-step 会再试）。
  void recall.refresh()

  log.info?.('dsh-attune-memory: 服务已挂载')
}

function readSupplement(path, log) {
  if (!path) return ''
  try {
    const info = statSync(path)
    if (!info.isFile() || info.size > 4096) throw new Error('invalid file')
    return readFileSync(path, 'utf8').trim()
  } catch {
    log.warn?.('dsh-attune-memory: 无法加载补充提示，请检查配置文件与 4 KiB 长度限制')
    return ''
  }
}

function resolveConfig(config) {
  const engineDir = config.engineDir || process.env.DSH_ATTUNE_MEMORY_ENGINE_DIR
    || fileURLToPath(new URL('../../../engine/', import.meta.url))
  const home = process.env.DSH_HOME ?? join(homedir(), '.dsh')
  const currentDb = join(home, 'attune-memory', 'memory.db')
  const legacyDb = join(home, 'memory', 'memory.db')
  const dbPath = config.dbPath || process.env.ATTUNE_DB_PATH?.trim() || process.env.DSH_ATTUNE_MEMORY_DB?.trim()
    || (statSync(legacyDb, { throwIfNoEntry: false })?.isFile() && !existsSync(currentDb) ? legacyDb : currentDb)
  // SQLite 不会替我们建目录；第一次跑就崩在这里会让人以为是引擎坏了。
  try {
    mkdirSync(dirname(dbPath), { recursive: true })
  } catch {
    /* 权限问题留给引擎报，这里不该拦启动 */
  }
  return {
    engineDir,
    dbPath,
    engineModule: config.engineModule ?? process.env.DSH_ATTUNE_MEMORY_ENGINE_MODULE ?? 'attune_memory.rpc',
    python: config.python ?? process.env.DSH_ATTUNE_MEMORY_PYTHON ?? 'python',
    timeoutMs: Number(config.timeoutMs ?? 5000),
    manualFile: config.manualFile || process.env.ATTUNE_DSH_PROMPT_FILE,
    extractFallback: config.extractFallback ?? !['0', 'false', 'off'].includes(
      String(process.env.ATTUNE_DSH_EXTRACT_FALLBACK || '').toLowerCase()),
    debug: config.debug === true,
  }
}

export default { name, inject, apply }
