/**
 * dsh-hearing — the host half.
 *
 * Registers six model-facing tools and nothing else. There is deliberately no
 * `webServer` route here: every route is an unauthenticated surface on the
 * loopback interface, and this plugin has nothing a browser needs to ask it.
 *
 *   audio_probe        what is inside this file (streams, duration, subtitles)
 *   audio_transcribe   speech to Markdown, written to disk, summary returned
 *   subtitle_extract   an embedded text subtitle track, exactly as authored
 *   ocr_text           on-screen text at timestamps, via RapidOCR
 *   video_frames       video to PNG stills, so a text-only model can look
 *   media_fetch        download a user-supplied URL into the workspace
 *
 * All decoding and inference happens in `py/ears.py`, spawned with an argv
 * array (never a shell string). Paths are fenced to registered workspaces.
 *
 * Relative paths resolve against the *session* working directory, the same
 * base the host's own `read`/`pwsh` tools use — not against the server process
 * cwd, which is the profile directory and would silently look elsewhere. Every
 * resolved path is appended to `~/.dsh/logs/dsh-hearing.log` before use.
 *
 * @module dsh-hearing
 */

import { spawn } from 'node:child_process'
import fs from 'node:fs'
import fsp from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

/**
 * `defineTool` normalises and validates a tool definition. It is imported
 * dynamically with an identity fallback: a static import that fails would take
 * the whole plugin (and possibly the profile boot) down with it, and the only
 * thing this module needs is the object shape.
 */
let defineTool = (spec) => spec
let hasRealDefineTool = false
try {
  const toolsModule = await import('@deepseek-ai/dsh-tools')
  if (typeof toolsModule.defineTool === 'function') {
    defineTool = toolsModule.defineTool
    hasRealDefineTool = true
  }
} catch (error) {
  console.warn('[dsh-hearing] @deepseek-ai/dsh-tools unavailable, using raw tool definitions:', error?.message)
}

/**
 * Whether the host's `defineTool` was resolvable in this process.
 *
 * With the identity fallback the definitions reach the registry uncompiled —
 * which is exactly what happens in a plain `node` run — so a test that asserts
 * on the registered object is testing the fallback path, not the host's. The
 * smoke test reads this to say so out loud instead of passing quietly.
 *
 * @returns {boolean} True when the host package was imported.
 */
export function usingRealDefineTool() {
  return hasRealDefineTool
}

/** The uncompiled definitions, for tests that need the authored spec. */
const TOOL_SPECS = []

/**
 * Wrap `defineTool` so the pre-compilation spec is kept.
 *
 * `defineTool` turns the property map into JSON Schema, and the registry then
 * holds the compiled object. Tests need the authored shape (that is what the
 * host contract is written against), so both are kept in step here.
 *
 * @param {object} spec - A tool definition as authored.
 * @returns {object} Whatever `defineTool` returned.
 */
function defineToolRecorded(spec) {
  TOOL_SPECS.push(spec)
  return defineTool(spec)
}

/**
 * The specs registered by the most recent `apply()`.
 *
 * @returns {object[]} Uncompiled tool definitions.
 */
export function toolSpecs() {
  return TOOL_SPECS
}

/** Absolute path of this package, used to locate `py/ears.py`. */
const PACKAGE_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')

/** Where setup.ps1 puts the venv and the Whisper weights. */
const RUNTIME_DIR = process.env.DSH_HEARING_RUNTIME
  ?? path.join(os.homedir(), '.dsh', 'plugin-runtime', 'dsh-hearing')

/** The interpreter setup.ps1 created. Kept as a constant so the error is exact. */
const PYTHON = path.join(RUNTIME_DIR, 'venv', 'Scripts', 'python.exe')

/** The sidecar script. */
const SIDECAR = path.join(PACKAGE_ROOT, 'py', 'ears.py')

/** Output cap for one sidecar run, well above any realistic transcript. */
const MAX_STDOUT_BYTES = 8 * 1024 * 1024

/**
 * Append-only audit log for path resolution.
 *
 * The tools accept relative paths, and "relative to what" is the kind of thing
 * that is impossible to reconstruct after the fact from the model transcript
 * alone. One line per resolution makes the answer checkable: raw input,
 * session cwd, and the final absolute path actually handed to the sidecar.
 */
const LOG_FILE = path.join(os.homedir(), '.dsh', 'logs', 'dsh-hearing.log')

/** Keep the log bounded without a daemon: one previous generation is plenty. */
const LOG_MAX_BYTES = 1024 * 1024

/**
 * A local timestamp carrying its offset, e.g. `2026-11-04T22:43:34+08:00`.
 *
 * `toISOString()` writes UTC: a line written at 22:43 local read `14:43Z`, so
 * correlating the log with the session timeline was off by the offset. The
 * offset is explicit, which keeps the value unambiguous outside the machine.
 *
 * @param {Date} [date] - The instant to format.
 * @returns {string} ISO-8601 with a numeric offset.
 */
function localTimestamp(date = new Date()) {
  const pad = (value) => String(value).padStart(2, '0')
  const offsetMinutes = -date.getTimezoneOffset()
  const sign = offsetMinutes >= 0 ? '+' : '-'
  const absolute = Math.abs(offsetMinutes)
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`
    + `${sign}${pad(Math.floor(absolute / 60))}:${pad(absolute % 60)}`
}

/**
 * Append one line to the audit log, rotating when it outgrows the cap.
 *
 * Logging must never fail a tool call (a full disk or a locked file is not a
 * reason to refuse to transcribe), so every failure here is swallowed.
 *
 * @param {string} message - What happened, without a timestamp.
 * @returns {string} The message, for the caller to mirror to the host logger.
 */
function audit(message) {
  try {
    fs.mkdirSync(path.dirname(LOG_FILE), { recursive: true })
    try {
      if (fs.statSync(LOG_FILE).size > LOG_MAX_BYTES) fs.renameSync(LOG_FILE, `${LOG_FILE}.1`)
    } catch {
      // No log yet: nothing to rotate.
    }
    fs.appendFileSync(LOG_FILE, `${localTimestamp()} [dsh-hearing] ${message}\n`, 'utf8')
  } catch {
    // Never let auditing break the tool.
  }
  return message
}

/**
 * Audit without ever surfacing a logging failure.
 *
 * `audit()` already swallows its own errors, but a call site that is *already*
 * handling a failure must not risk replacing the original exception with a
 * logging one. That is the difference between "download failed: 403" and
 * "logging failed" in the user's face, so error paths go through here.
 *
 * @param {string} message - What happened, without a timestamp.
 */
function auditQuietly(message) {
  try {
    audit(message)
  } catch {
    // Nothing to do: the caller's own error is the one worth reporting.
  }
}

/**
 * The Session's current working directory, when the host can supply one.
 *
 * `workingDirectory` is a host service, and the host's own file tools resolve
 * relative paths through `ensure(agent, signal)` — so this does the same rather
 * than inventing a second answer. The service lives on the *Agent's* context:
 * a plugin context does not necessarily see every host service, and that is
 * exactly the failure this function has to survive.
 *
 * `ensure()` is preferred over `get()` because `get()` reads a projection that
 * can be unset, in which case it falls back to the deployment's launch
 * directory — a plausible-looking path that is silently the wrong one. Both
 * return strings, but every failure below is audited: a wrong directory is far
 * harder to notice than a missing one, and an empty log is what hid this bug.
 *
 * @param {object} ctx - Cordis context that may expose the service.
 * @param {object} [exec] - Tool execution carrying the owning agent.
 * @returns {Promise<string|null>} Absolute session directory, or null.
 */
async function sessionCwd(ctx, exec) {
  if (!exec?.agent) {
    auditQuietly(`cwd: exec.agent 缺失，相对路径回落到进程目录 ${process.cwd()}`)
    return null
  }

  const found = workingDirectoryService(ctx, exec)
  if (found === null) return null

  try {
    if (typeof found.service.ensure === 'function') {
      const dir = await found.service.ensure(exec.agent, exec.signal)
      if (typeof dir === 'string' && dir !== '') return dir
      auditQuietly(`cwd: ${found.label}.ensure() 返回了非字符串（${typeof dir}）`)
    }
  } catch (error) {
    // Keep going: `get()` may still know the directory.
    auditQuietly(`cwd: ${found.label}.ensure() 抛错：${errorText(error)}`)
  }

  try {
    if (typeof found.service.get === 'function') {
      const dir = found.service.get(exec.agent.session)
      if (typeof dir === 'string' && dir !== '') return dir
      auditQuietly(`cwd: ${found.label}.get() 返回了非字符串（${typeof dir}）`)
    }
  } catch (error) {
    auditQuietly(`cwd: ${found.label}.get() 抛错：${errorText(error)}`)
  }

  auditQuietly(`cwd: 服务没给出目录，相对路径回落到进程目录 ${process.cwd()}`)
  return null
}

/**
 * Find the host's working-directory service, trying the contexts that can
 * carry it. Each read is guarded on its own so one hostile getter cannot hide
 * the next candidate, and every miss is audited.
 *
 * @param {object} ctx - Cordis context the plugin was applied to.
 * @param {object} exec - Tool execution carrying the owning agent.
 * @returns {{service: object, label: string}|null} The service and where it was found.
 */
function workingDirectoryService(ctx, exec) {
  const candidates = [
    ['exec.agent.ctx', () => exec?.agent?.ctx?.get?.('workingDirectory')],
    ['ctx.workingDirectory', () => ctx?.workingDirectory],
    ["ctx.get('workingDirectory')", () => (typeof ctx?.get === 'function' ? ctx.get('workingDirectory') : undefined)],
  ]
  for (const [label, read] of candidates) {
    try {
      const service = read()
      if (service !== null && typeof service === 'object') return { service, label }
    } catch (error) {
      auditQuietly(`cwd: ${label} 取服务失败：${errorText(error)}`)
    }
  }
  auditQuietly('cwd: 宿主没有暴露 workingDirectory 服务，相对路径只能回落到进程目录')
  return null
}

/** One-line rendering of a thrown value, for audit lines. */
function errorText(error) {
  if (error instanceof Error) return `${error.name}: ${error.message}`
  return String(error)
}

/** Render a value as the single text block tools return. */
function text(value) {
  return [{ type: 'text', text: value }]
}

/** Render a value as pretty JSON. */
function json(value) {
  return text(JSON.stringify(value, null, 2))
}

/** Strip characters that would break a workspace path comparison. */
function normalizeForCompare(target) {
  const resolved = path.resolve(target)
  return process.platform === 'win32' ? resolved.toLowerCase() : resolved
}

/** Whether `child` is `parent` or lives underneath it. */
function isInside(child, parent) {
  const a = normalizeForCompare(child)
  const b = normalizeForCompare(parent)
  return a === b || a.startsWith(b.endsWith(path.sep) ? b : b + path.sep)
}

/**
 * Read the workspaces DSH has registered.
 *
 * The registry is the same one the GUI writes, so this fence matches what the
 * user sees rather than a separate allowlist that can drift.
 *
 * @returns {string[]} Absolute workspace roots.
 */
function workspaceRoots() {
  const registry = path.join(os.homedir(), '.dsh', 'storages', 'workspace.json')
  try {
    const parsed = JSON.parse(fs.readFileSync(registry, 'utf8'))
    const tables = parsed?.tables?.workspaces ?? {}
    const roots = []
    for (const entry of Object.values(tables)) {
      if (typeof entry?.path === 'string' && entry.path !== '') roots.push(path.resolve(entry.path))
    }
    return roots
  } catch {
    return []
  }
}

/**
 * Resolve a user-supplied path and refuse it unless it is a file inside a
 * registered workspace.
 *
 * Relative input is joined to the Session's working directory — the same base
 * the host's own file tools use — never to the server process cwd. The final
 * absolute path is audited before it is handed to the sidecar, so a tool call
 * can always be traced back to the file it actually touched.
 *
 * @param {string} rawPath - Path as the model passed it.
 * @param {string|null} cwd - Session working directory, or null.
 * @param {string} tool - Tool name, for the log line.
 * @returns {Promise<string>} Absolute path, safe to hand to the sidecar.
 * @throws {Error} When the file is missing or outside every workspace.
 */
async function fencePath(rawPath, cwd, tool) {
  if (typeof rawPath !== 'string' || rawPath.trim() === '') {
    throw new Error('path 不能为空')
  }
  const raw = rawPath.trim()
  const shown = raw.replace(/[\r\n]+/g, ' ')
  // Refuse UNC and device paths *before* realpath touches them. On Windows
  // resolving `\\host\share\file` opens an SMB session — it leaks the machine's
  // credentials to that host and hangs when the host is unreachable — and the
  // workspace fence only gets to run after the path has been resolved.
  // `\\?\C:\...` and `\\.\NUL` are device namespaces rather than files.
  if (/^[\\/]{2}/.test(raw)) {
    auditQuietly(`${tool}: "${shown}" (拒绝：UNC/设备路径)`)
    throw new Error(
      `拒绝 UNC/设备路径：${shown}\n`
      + '这类路径会先发起 SMB/设备访问再谈围栏，只接受本机磁盘上的文件。',
    )
  }
  // A ternary, not `cwd ?? process.cwd()`: `??` only replaces null/undefined,
  // so a caller that ever produced `false` would hand it straight to
  // path.resolve and raise "path argument must be a string". A bad cwd means
  // "no session directory", which is a fallback, not a crash.
  const base = typeof cwd === 'string' && cwd !== '' ? cwd : process.cwd()
  const target = path.isAbsolute(raw) ? path.resolve(raw) : path.resolve(base, raw)
  let real
  let stat
  try {
    real = await fsp.realpath(target)
    // Resolve and stat in one guarded step: a file removed between the two
    // calls used to escape as a bare ENOENT with no audit line.
    stat = await fsp.stat(real)
  } catch (error) {
    const code = error?.code
    auditQuietly(`${tool}: "${shown}" -> ${target} (读取失败：${code ?? errorText(error)}；cwd=${base})`)
    // Only ENOENT means "there is no such file". EACCES, ELOOP and a path over
    // the length limit are different problems, and reporting them as "not
    // found" sends the caller looking for a typo that is not there.
    if (code === 'ENOENT') throw new Error(`文件不存在：${target}`)
    throw new Error(`读不到这个路径：${target}${code ? `（${code}）` : ''}`)
  }
  if (!stat.isFile()) {
    auditQuietly(`${tool}: "${shown}" -> ${real} (不是文件；cwd=${base})`)
    throw new Error(`不是文件：${real}`)
  }

  const roots = workspaceRoots()
  if (roots.length === 0) {
    // No registry readable: fail closed rather than guessing at a boundary.
    auditQuietly(`${tool}: "${shown}" -> ${real} (拒绝：读不到工作区登记表)`)
    throw new Error('读不到工作区登记表（~/.dsh/storages/workspace.json），拒绝访问以策安全。')
  }
  if (!roots.some((root) => isInside(real, root))) {
    auditQuietly(`${tool}: "${shown}" -> ${real} (拒绝：不在已登记工作区内；cwd=${base})`)
    throw new Error(
      `路径不在任何已登记的工作区内，拒绝访问：${real}\n允许的根目录：\n${roots.map((r) => `  - ${r}`).join('\n')}`,
    )
  }
  audit(`${tool}: "${shown}" -> ${real} (cwd=${base})`)
  return real
}

/**
 * The registered workspace that contains `file`, if any.
 *
 * Artifacts belong beside the media inside the user's workspace — the sidecar
 * runs with cwd = the runtime dir, so its default `.dsh-hearing/out` would land
 * outside every workspace and be unreadable by the file tools.
 *
 * @param {string} file - Absolute path already accepted by fencePath.
 * @returns {string|null} Workspace root, or null when none matches.
 */
function workspaceFor(file) {
  return workspaceRoots().find((root) => isInside(file, root)) ?? null
}

/** Where artifacts for `file` go: `<workspace>/.dsh-hearing/out`. */
function outDirFor(file) {
  const root = workspaceFor(file)
  return root === null ? null : path.join(root, '.dsh-hearing', 'out')
}

/**
 * Which registered workspace a download belongs in.
 *
 * The session's own workspace wins, because that is where the user will look
 * for the file. The first registered root is only a fallback for tool runs with
 * no session at all (tests, direct execute calls).
 *
 * Written as an explicit branch on purpose: `(cwd !== null && roots.find(...))
 * ?? roots[0]` evaluates to the boolean `false` when `cwd` is null, and `??`
 * does not replace `false` — the result was then handed to `path.join`, which
 * threw "The path argument must be of type string. Received type boolean" before
 * the tool could even start downloading.
 *
 * @param {string[]} roots - Registered workspace roots; must be non-empty.
 * @param {string|null} cwd - Session working directory, when known.
 * @returns {string} Absolute workspace root to download into.
 * @throws {Error} When no workspace is registered.
 */
export function downloadHome(roots, cwd) {
  if (roots.length === 0) throw new Error('读不到工作区登记表，拒绝下载。')
  const inside = typeof cwd === 'string' && cwd !== '' ? roots.find((root) => isInside(cwd, root)) : undefined
  return inside === undefined ? roots[0] : inside
}

/**
 * Kill a sidecar and everything it started.
 *
 * `child.kill()` only signals the Python process: yt-dlp and ffmpeg keep
 * running as orphans, hold `.part` files open and race the next download for
 * the same output name. `taskkill /T` walks the whole process tree on Windows.
 *
 * @param {import('node:child_process').ChildProcess} child - The sidecar.
 */
function killTree(child) {
  if (child.exitCode !== null || child.signalCode !== null) return
  if (process.platform === 'win32' && typeof child.pid === 'number') {
    try {
      spawn('taskkill', ['/pid', String(child.pid), '/T', '/F'], {
        windowsHide: true,
        stdio: 'ignore',
      })
      return
    } catch {
      // Fall through to the single-process kill.
    }
  }
  try {
    child.kill()
  } catch {
    // Already gone.
  }
}

/**
 * Run one sidecar verb and parse its JSON answer.
 *
 * The child is killed on three edges — the tool's own deadline, the caller's
 * abort signal (the user pressing stop), and the stdout cap — and each of them
 * kills the process tree, not just Python. Without the signal edge a cancelled
 * transcribe kept a CPU core busy for the rest of its hour-long timeout.
 *
 * @param {string[]} args - Verb and flags; never interpolated into a shell.
 * @param {object} options - Run options.
 * @param {number} options.timeoutMs - Hard kill deadline.
 * @param {AbortSignal} [options.signal] - Host cancellation for this tool call.
 * @returns {Promise<object>} Parsed stdout.
 */
function runSidecar(args, { timeoutMs, signal }) {
  return new Promise((resolve, reject) => {
    if (!fs.existsSync(PYTHON)) {
      reject(new Error(
        `找不到 Python 运行时：${PYTHON}\n先运行 dsh-hearing/setup.ps1 建立环境并下载模型。`,
      ))
      return
    }
    if (!fs.existsSync(SIDECAR)) {
      reject(new Error(`找不到 sidecar 脚本：${SIDECAR}`))
      return
    }

    const child = spawn(PYTHON, [SIDECAR, ...args], {
      cwd: RUNTIME_DIR,
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONIOENCODING: 'utf-8',
        PYTHONUTF8: '1',
        // The weights sit beside the venv. setup.ps1 only ever set this inside
        // its own process, so pass it explicitly or the sidecar falls back to
        // the global HF cache and finds nothing.
        DSH_HEARING_MODEL_DIR: process.env.DSH_HEARING_MODEL_DIR ?? path.join(RUNTIME_DIR, 'models'),
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })

    const out = []
    const err = []
    let outBytes = 0
    let settled = false
    let timer = null
    const detach = () => {
      if (timer !== null) clearTimeout(timer)
      if (signal && typeof signal.removeEventListener === 'function') {
        signal.removeEventListener('abort', onAbort)
      }
    }
    const settle = (fn, value) => {
      if (settled) return
      settled = true
      detach()
      fn(value)
    }

    const onAbort = () => {
      killTree(child)
      settle(reject, new Error(`已取消：${args[0]}`))
    }

    timer = setTimeout(() => {
      killTree(child)
      settle(reject, new Error(`sidecar 超时（${Math.round(timeoutMs / 1000)}s）：${args[0]}`))
    }, timeoutMs)

    if (signal && typeof signal.addEventListener === 'function') {
      signal.addEventListener('abort', onAbort, { once: true })
      if (signal.aborted) onAbort()
    }

    child.stdout.on('data', (chunk) => {
      outBytes += chunk.length
      if (outBytes > MAX_STDOUT_BYTES) {
        killTree(child)
        settle(reject, new Error('sidecar 输出超过上限，已中止'))
        return
      }
      out.push(chunk)
    })
    child.stderr.on('data', (chunk) => err.push(chunk))

    child.on('error', (cause) => {
      settle(reject, new Error(`无法启动 sidecar：${cause.message}`))
    })

    child.on('close', (code) => {
      if (settled) return
      const stdout = Buffer.concat(out).toString('utf8')
      const stderr = Buffer.concat(err).toString('utf8').trim()
      if (code !== 0) {
        let detail = stderr
        try {
          const parsed = JSON.parse(stderr)
          const message = typeof parsed?.error === 'string' ? parsed.error : ''
          const hint = typeof parsed?.hint === 'string' ? parsed.hint : ''
          if (message !== '') detail = hint === '' ? message : `${message}\n${hint}`
        } catch {
          // Not JSON: keep the raw text, capped so a traceback cannot flood.
        }
        // `detail` is a string by construction now: a JSON error without a
        // string `error` used to make `detail.slice` throw inside this listener,
        // which left the promise pending forever.
        settle(reject, new Error(`${detail}`.slice(0, 4000) || `sidecar 退出码 ${code}`))
        return
      }
      try {
        settle(resolve, JSON.parse(stdout))
      } catch {
        settle(reject, new Error(`sidecar 输出不是 JSON：${stdout.slice(0, 500)}`))
      }
    })
  })
}

/** Render a finished transcription as the model-facing summary. */
function renderTranscript(value) {
  const minutes = (value.elapsed_s / 60).toFixed(1)
  const lines = [
    `已转写「${value.name}」`,
    '',
    `- 时长：${value.duration_human}　语种：${value.language}（${value.language_probability.toFixed(2)}）`,
    `- 模型：faster-whisper \`${value.model}\`（CPU int8）`,
    `- 规模：${value.segments} 段 / ${value.chars} 字`,
    `- 耗时：${minutes} 分钟（${value.speed_vs_realtime}× 实时）`,
    `- 全文：${value.transcript_path}`,
    '',
    '预览（前 1200 字，全文在文件里）：',
    '',
    value.preview,
  ]
  if (value.truncated) lines.push('', '…（已截断，继续读文件拿全文）')
  return text(lines.join('\n'))
}

/**
 * Register the tools on the host.
 *
 * @param {object} ctx - Cordis context.
 */
export function apply(ctx) {
  TOOL_SPECS.length = 0
  ctx.inject(['tools'], (toolsCtx) => {
    toolsCtx.tools.register(defineToolRecorded({
      name: 'audio_probe',
      description:
        '检查一个音频/视频文件的构成：时长、音视频流、编码、以及是否带字幕轨。'
        + '在决定「要不要转写」或「怎么抽帧」之前先调用它，比直接转写省时间。'
        + '只读，不产生任何文件。',
      parameters: {
        path: { type: 'string', required: true, description: '文件路径，必须在已登记的工作区内；可传相对路径，按会话工作目录解析。' },
      },
      output: { schema: { type: 'json' }, render: (_args, value) => json(value) },
      timeoutMs: 60_000,
      isConcurrencySafe: () => true,
      async execute(args, exec) {
        const file = await fencePath(args.path, await sessionCwd(ctx, exec), 'audio_probe')
        return runSidecar(['probe', '--path', file], { timeoutMs: 60_000, signal: exec?.signal })
      },
    }))

    toolsCtx.tools.register(defineToolRecorded({
      name: 'audio_transcribe',
      description:
        '把音频或视频里的语音转写成文字（本地 faster-whisper，CPU，完全离线，音频不出本机）。'
        + '全文写入工作区 .dsh-hearing/out/*.transcript.md，本工具只回摘要和预览，'
        + '所以长录音不会撑爆上下文，需要细节再用 read 读那个文件。'
        + '用户发来录音、会议、播客、带人声的视频，或问「这段说了什么」时使用。'
        + '耗时约 3× 实时（本机实测：11 秒音频 3.5 秒转完），10 分钟音频约 3-4 分钟。'
        + '调用前可先用 audio_probe 确认有音频流。',
      parameters: {
        path: { type: 'string', required: true, description: '音频或视频文件路径，必须在已登记的工作区内；可传相对路径，按会话工作目录解析。' },
        language: {
          type: 'string',
          description: '语种代码，如 zh / en / ja；默认 auto 自动识别。已知语种时填上可减少误判。',
        },
        context: {
          type: 'string',
          description:
            '术语/专有名词提示，例如「DeepSeek Harness、faster-whisper、DSH」。'
            + '把这段音频里会出现的人名、产品名、行话填进来，能显著减少同音错字。',
        },
        model: {
          type: 'string',
          description: '模型档位：small（默认，已下载）或 medium（更准但慢约 3 倍，需先下载）。',
        },
      },
      output: { schema: { type: 'json' }, render: (_args, value) => renderTranscript(value) },
      timeoutMs: 3_600_000,
      isConcurrencySafe: () => false,
      async execute(args, exec) {
        const file = await fencePath(args.path, await sessionCwd(ctx, exec), 'audio_transcribe')
        // No silent downgrade: a caller that asks for a model the runtime does
        // not have must hear about it, not receive `small` under another name.
        const model = typeof args.model === 'string' && args.model.trim() !== ''
          ? args.model.trim().toLowerCase()
          : 'small'
        if (!['small', 'medium'].includes(model)) {
          throw new Error(
            `model 只支持 small / medium（收到 ${JSON.stringify(args.model)}）。`
            + 'large 系列没有下载权重，先改 setup.ps1 里的模型名再装。',
          )
        }
        const flags = [
          'transcribe',
          '--path', file,
          '--language', typeof args.language === 'string' && args.language !== '' ? args.language : 'auto',
          '--model', model,
        ]
        if (typeof args.context === 'string' && args.context.trim() !== '') {
          flags.push('--prompt', args.context.trim().slice(0, 600))
        }
        const outDir = outDirFor(file)
        if (outDir) flags.push('--outdir', outDir)
        return runSidecar(flags, { timeoutMs: 3_600_000, signal: exec?.signal })
      },
    }))

    toolsCtx.tools.register(defineToolRecorded({
      name: 'video_frames',
      description:
        '从视频里抽取静止帧，返回时间点与图片路径，供 read_image 查看。'
        + '用于「看视频」：判断画面内容、读数、看界面操作、看动画效果。'
        + 'layout=grid 会把所有帧拼成**一张**带时间码的图（每格保持原始分辨率），'
        + '一次 read_image 就能看完整段，比逐张打开省一半以上上下文；'
        + '要盯某一格细节再用 times 单独取那一秒。'
        + 'mode=scene 按**镜头切换**取样而不是等间隔：先以 1 秒为步长指纹比对，'
        + '只保留画面真正变化的位置，同样帧数能看到更多「事件」；静态画面会自动退回均匀取样。'
        + '默认等间隔抽 6 帧；也可用 times 指定精确时间点（秒），例如 12.5,30,95。'
        + '注意：拿到的是静止画面，理解不了连续动作和声音；要听声音就配 audio_transcribe。',
      parameters: {
        path: { type: 'string', required: true, description: '视频文件路径，必须在已登记的工作区内。' },
        count: { type: 'number', description: '抽多少帧，1–32，默认 6；grid 模式最多 16 格。' },
        times: { type: 'string', description: '精确时间点，逗号分隔的秒数，例如 "12.5,30,95"；给了就忽略 count。' },
        layout: { type: 'string', description: 'separate（默认，每帧一个 PNG）或 grid（拼成一张 contact sheet）。' },
        mode: { type: 'string', description: 'interval（默认，等间隔）或 scene（按镜头切换取样，适合长视频与录屏）。' },
      },
      output: { schema: { type: 'json' }, render: (_args, value) => json(value) },
      timeoutMs: 300_000,
      isConcurrencySafe: () => false,
      async execute(args, exec) {
        const file = await fencePath(args.path, await sessionCwd(ctx, exec), 'video_frames')
        const layout = typeof args.layout === 'string' && args.layout.trim() !== ''
          ? args.layout.trim().toLowerCase()
          : 'separate'
        if (!['separate', 'grid'].includes(layout)) {
          throw new Error(`layout 只支持 separate / grid（收到 ${JSON.stringify(args.layout)}）`)
        }
        const mode = typeof args.mode === 'string' && args.mode.trim() !== ''
          ? args.mode.trim().toLowerCase()
          : 'interval'
        if (!['interval', 'scene'].includes(mode)) {
          throw new Error(`mode 只支持 interval / scene（收到 ${JSON.stringify(args.mode)}）`)
        }
        const flags = ['frames', '--path', file, '--layout', layout, '--mode', mode]
        if (typeof args.times === 'string' && args.times.trim() !== '') {
          // `--times=VALUE` rather than two argv items: a list that starts with
          // a negative number ("-1,5") would otherwise be parsed as an option.
          flags.push(`--times=${args.times.trim()}`)
        } else if (typeof args.count === 'number' && Number.isFinite(args.count)) {
          flags.push('--count', String(Math.trunc(args.count)))
        }
        const outDir = outDirFor(file)
        if (outDir) flags.push('--outdir', outDir)
        return runSidecar(flags, { timeoutMs: 300_000, signal: exec?.signal })
      },
    }))

    toolsCtx.tools.register(defineToolRecorded({
      name: 'subtitle_extract',
      description:
        '抽取媒体文件内嵌的字幕轨，输出带时间点的精确文本（字幕原文，不是 OCR，逐字准确）。'
        + '这是「听错」的第一道解法：有字幕轨就以它为准，用来校对转写或直接作为内容依据。'
        + '先用 audio_probe 看 has_subtitles；没有字幕轨会明确报错，此时改用 ocr_text。',
      parameters: {
        path: { type: 'string', required: true, description: '视频/音频文件路径，必须在已登记的工作区内；可传相对路径，按会话工作目录解析。' },
        stream: { type: 'number', description: '字幕轨的流号，默认取第一条；用 audio_probe 的 subtitle_streams[].index 填这里。' },
      },
      output: { schema: { type: 'json' }, render: (_args, value) => json(value) },
      timeoutMs: 180_000,
      isConcurrencySafe: () => true,
      async execute(args, exec) {
        const file = await fencePath(args.path, await sessionCwd(ctx, exec), 'subtitle_extract')
        const flags = ['subs', '--path', file]
        if (typeof args.stream === 'number' && Number.isFinite(args.stream)) {
          flags.push('--stream', String(Math.trunc(args.stream)))
        }
        const outDir = outDirFor(file)
        if (outDir) flags.push('--outdir', outDir)
        return runSidecar(flags, { timeoutMs: 180_000, signal: exec?.signal })
      },
    }))

    toolsCtx.tools.register(defineToolRecorded({
      name: 'ocr_text',
      description:
        '对视频画面做 OCR，读出屏幕上的文字（硬字幕、PPT、界面、代码），按时间点输出。'
        + '用于：没有字幕轨但画面有字；或核对转写里专有名词的拼写。'
        + 'region=bottom 只读下方字幕带（默认，最省时），full 读整屏（幻灯片、界面用它）。'
        + '长视频会自动放宽采样间隔以覆盖全片，返回的 sampling 字段给出实际间隔与覆盖到哪一秒——'
        + '先看它，再判断「后半段没字」是否成立。'
        + 'OCR 有误差：专有名词以字幕轨或画面原文为准，不要用 OCR 结果去改写别人的字幕。',
      parameters: {
        path: { type: 'string', required: true, description: '视频文件路径，必须在已登记的工作区内；可传相对路径，按会话工作目录解析。' },
        region: { type: 'string', description: 'bottom（默认）/ top / full。' },
        interval: { type: 'number', description: '每隔多少秒采样一帧，默认 2 秒；文字变化快就调小。视频很长时会自动放宽以覆盖全片。' },
        times: { type: 'string', description: '精确时间点，逗号分隔的秒数；给了就忽略 interval。' },
      },
      output: { schema: { type: 'json' }, render: (_args, value) => json(value) },
      timeoutMs: 900_000,
      isConcurrencySafe: () => false,
      async execute(args, exec) {
        const file = await fencePath(args.path, await sessionCwd(ctx, exec), 'ocr_text')
        // Normalise instead of silently dropping: `region: "Full"` used to fall
        // through to the default crop, so the answer said "no text" while the
        // whole screen was never read.
        const region = typeof args.region === 'string' && args.region.trim() !== ''
          ? args.region.trim().toLowerCase()
          : 'bottom'
        if (!['bottom', 'top', 'full'].includes(region)) {
          throw new Error(`region 只支持 bottom / top / full（收到 ${JSON.stringify(args.region)}）`)
        }
        const flags = ['ocr', '--path', file, '--region', region]
        if (typeof args.times === 'string' && args.times.trim() !== '') {
          // `--times=VALUE` rather than two argv items: a list that starts with
          // a negative number ("-1,5") would otherwise be parsed as an option.
          flags.push(`--times=${args.times.trim()}`)
        } else if (typeof args.interval === 'number' && Number.isFinite(args.interval) && args.interval > 0) {
          flags.push('--interval', String(args.interval))
        }
        const outDir = outDirFor(file)
        if (outDir) flags.push('--outdir', outDir)
        return runSidecar(flags, { timeoutMs: 900_000, signal: exec?.signal })
      },
    }))

    toolsCtx.tools.register(defineToolRecorded({
      name: 'media_fetch',
      description:
        '把用户给的视频/音频链接下载到工作区（yt-dlp），返回本地路径，随后用 audio_probe / audio_transcribe 处理。'
        + '只接受 http/https 公网地址，拒绝本机与内网地址；单文件上限 2 GB。'
        + '这是本插件唯一的联网工具，只在用户明确给出链接时使用——不要自己去找或猜链接。',
      parameters: {
        url: { type: 'string', required: true, description: '用户提供的视频/音频页面链接。' },
        audio_only: { type: 'boolean', description: '只要音轨（更快更小），默认 false。' },
      },
      output: { schema: { type: 'json' }, render: (_args, value) => json(value) },
      timeoutMs: 1_800_000,
      isConcurrencySafe: () => false,
      async execute(args, exec) {
        const url = typeof args.url === 'string' ? args.url.trim() : ''
        if (url === '') throw new Error('url 不能为空')
        const roots = workspaceRoots()
        const cwd = await sessionCwd(ctx, exec)
        const outdir = path.join(downloadHome(roots, cwd), '.dsh-hearing', 'in')
        const flags = [
          'fetch',
          '--url', url,
          '--outdir', outdir,
        ]
        if (args.audio_only === true) flags.push('--audio-only')
        // Audit the attempt before the sidecar runs: a call that never reaches
        // its success line should still leave evidence of what it aimed at.
        audit(`media_fetch: ${url} -> 下载到 ${outdir}`)
        try {
          const result = await runSidecar(flags, { timeoutMs: 1_800_000, signal: exec?.signal })
          audit(`media_fetch: ${url} -> ${result.path} (${result.size_bytes} bytes)`)
          return result
        } catch (error) {
          // Re-throw the sidecar's own failure: a logging hiccup must never
          // replace the error the user needs to read.
          auditQuietly(`media_fetch: ${url} -> 失败：${errorText(error)}`)
          throw error
        }
      },
    }))
  })
}
