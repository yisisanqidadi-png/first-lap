/**
 * Host-half smoke test. Runs without the DSH app: `@deepseek-ai/dsh-tools` is
 * shimmed by test/node_modules so apply() can be exercised directly.
 *
 * Verifies the parts that would otherwise only fail inside a live profile:
 *   - six tools register, with JSON-Schema parameters and a renderer
 *   - the workspace fence accepts an in-workspace file and rejects an outside one
 *   - a relative path resolves against the Session working directory
 *   - every resolution lands in ~/.dsh/logs/dsh-hearing.log
 *   - a context WITHOUT the workingDirectory service degrades to the process
 *     cwd and says so, instead of crashing or silently using the wrong base
 *   - media_fetch picks a workspace even when the cwd is unknown, audits the
 *     attempt before downloading, and re-throws the sidecar's own error
 *   - audio_probe actually reaches the Python sidecar
 *
 * Usage: node test/host-smoke.mjs [path-to-audio-file]
 */

import assert from 'node:assert'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

import * as contract from './dsh-tools-contract.mjs'

const here = path.dirname(fileURLToPath(import.meta.url))
const pkgRoot = path.resolve(here, '..')
const sample = process.argv[2] ?? path.join(here, 'sample-zh.wav')
const LOG_FILE = path.join(os.homedir(), '.dsh', 'logs', 'dsh-hearing.log')

const mod = await import('../lib/index.js')
assert.equal(typeof mod.apply, 'function', 'apply() must be exported')

const registered = []
const toolsCtx = {
  tools: {
    register(tool) {
      registered.push(tool)
      return () => {}
    },
  },
}
const ctx = {
  // Stand-in for @deepseek-ai/dsh-working-directory: the Session's directory.
  workingDirectory: { get: () => pkgRoot },
  inject(services, factory) {
    assert.deepEqual(services, ['tools'], 'only the tools service is required')
    factory(toolsCtx)
  },
}

mod.apply(ctx)

const names = registered.map((tool) => tool.name).sort()
assert.deepEqual(names, [
  'audio_probe',
  'audio_transcribe',
  'media_fetch',
  'ocr_text',
  'subtitle_extract',
  'video_frames',
], `unexpected tools: ${names}`)

// media_fetch takes a URL, so the path contract below applies to the rest.
const specs = mod.toolSpecs()
const SPEC_BY_NAME = new Map(specs.map((spec) => [spec.name, spec]))
const PATH_TOOLS = specs.filter((spec) => spec.name !== 'media_fetch')

// The host compiles `parameters` (a property map) and validates arguments
// against it. That package only resolves inside a running host, so this test
// checks the *authored* spec against a restatement of the same contract and
// says out loud when the host compiler itself was not exercised.
const hostDefineTool = typeof mod.usingRealDefineTool === 'function' && mod.usingRealDefineTool()
assert.equal(specs.length, registered.length, 'every tool must expose the spec it was registered from')

for (const spec of specs) {
  assert.deepEqual(contract.checkToolSpec(spec), [], `${spec.name}: host contract`)
  assert.equal(contract.compileParameters(spec.parameters).type, 'object', `${spec.name}: parameters must compile to an object root`)
}

for (const tool of registered) {
  assert.equal(typeof tool.execute, 'function', `${tool.name}: needs execute`)
  assert.equal(typeof tool.output?.render, 'function', `${tool.name}: needs a renderer`)
  assert.equal(typeof tool.timeoutMs, 'number', `${tool.name}: needs a timeout`)
}

if (!hostDefineTool) {
  console.warn('!! @deepseek-ai/dsh-tools did not resolve here: the authored specs were checked against the contract, but the host compiler and its argument validator were NOT exercised.')
}

for (const spec of PATH_TOOLS) {
  assert.equal(spec.parameters.path?.type, 'string', `${spec.name}: needs a string path`)
  assert.equal(spec.parameters.path?.required, true, `${spec.name}: path must be required`)
}

const fetchSpec = SPEC_BY_NAME.get('media_fetch')
assert.equal(fetchSpec.parameters.url?.required, true, 'media_fetch: url must be required')
console.log('ok  registration (6 tools, authoring-spec params, json output, renderers)')

// --- fence: inside the workspace passes, outside is refused -----------------
const probe = registered.find((tool) => tool.name === 'audio_probe')

let rejectedOutside = false
try {
  await probe.execute({ path: 'C:\\Windows\\win.ini' })
} catch (error) {
  rejectedOutside = /不在任何已登记的工作区/.test(error.message)
}
assert.ok(rejectedOutside, 'a path outside every workspace must be refused')
console.log('ok  fence rejects an outside path')

let rejectedMissing = false
try {
  await probe.execute({ path: path.join(pkgRoot, 'no-such-file.wav') })
} catch (error) {
  rejectedMissing = /不存在/.test(error.message)
}
assert.ok(rejectedMissing, 'a missing file must be refused')
console.log('ok  fence rejects a missing file')

let rejectedDirectory = false
try {
  await probe.execute({ path: pkgRoot })
} catch (error) {
  rejectedDirectory = /不是文件/.test(error.message)
}
assert.ok(rejectedDirectory, 'a directory must be refused as "not a file"')

let rejectedEmpty = false
try {
  await probe.execute({ path: '   ' })
} catch (error) {
  rejectedEmpty = /path 不能为空/.test(error.message)
}
assert.ok(rejectedEmpty, 'a blank path must be refused before touching the filesystem')
console.log('ok  fence rejects a directory and a blank path')

// --- UNC / device paths never reach a network or device lookup --------------
for (const raw of ['\\\\127.0.0.1\\C$\\Windows\\win.ini', '\\\\.\\NUL', '\\\\?\\C:\\Windows\\win.ini']) {
  let refused = null
  try {
    await probe.execute({ path: raw })
  } catch (error) {
    refused = error.message
  }
  assert.ok(refused !== null, `UNC/device path must be refused: ${raw}`)
  assert.ok(/UNC\/设备路径/.test(refused), `refusal must name the reason for ${raw}: ${refused}`)
}
console.log('ok  UNC and device paths are refused before resolving')

// --- session cwd: relative input resolves against it and is audited --------
const exec = { agent: { session: {} } }
const relative = await probe.execute({ path: path.join('test', 'sample-zh.wav') }, exec)
assert.equal(relative.ok, true, 'a path relative to the session cwd must resolve')
console.log('ok  relative path resolves against the session cwd')

let rejectedEscape = false
const escape = path.relative(pkgRoot, 'C:\\Windows\\win.ini')
assert.ok(escape.includes('..'), 'test setup: the outside file must be reachable via ..')
try {
  await probe.execute({ path: escape }, exec)
} catch (error) {
  rejectedEscape = /不在任何已登记的工作区/.test(error.message)
}
assert.ok(rejectedEscape, 'a relative path escaping every workspace must be refused')

const log = fs.readFileSync(LOG_FILE, 'utf8')
assert.ok(log.includes(relative.path), 'the resolved absolute path must be in the audit log')
assert.ok(log.includes('audio_probe:'), 'the log line must name the tool')
console.log(`ok  resolution audited to ${LOG_FILE}`)

// --- download target: never let a missing cwd become a boolean ---------------
const otherRoot = path.join(os.tmpdir(), 'dsh-hearing-other-workspace')
const roots = [pkgRoot, otherRoot]
assert.equal(mod.downloadHome(roots, null), pkgRoot, 'a null cwd must fall back to the first root')
assert.equal(mod.downloadHome(roots, path.join(pkgRoot, 'sub')), pkgRoot, 'a cwd inside a root must win')
assert.equal(mod.downloadHome(roots, os.tmpdir()), pkgRoot, 'a cwd outside every root must fall back')
let refusedEmptyRegistry = false
try {
  mod.downloadHome([], pkgRoot)
} catch (error) {
  refusedEmptyRegistry = /读不到工作区登记表/.test(error.message)
}
assert.ok(refusedEmptyRegistry, 'an empty registry must be refused, not guessed at')
console.log('ok  downloadHome survives a null/outside cwd')

// --- a host context without workingDirectory must degrade, not crash ---------
// A live Desktop profile has already shown this: the service is not reachable
// from the plugin context, so `sessionCwd()` returned null and media_fetch
// handed `false` to path.join. Both halves are covered here.
const registered2 = []
const registerInto = (tool) => {
  registered2.push(tool)
  return () => {}
}
mod.apply({
  tools: { register: registerInto },
  inject(services, factory) {
    assert.deepEqual(services, ['tools'], 'only the tools service is required')
    factory({ tools: { register: registerInto } })
  },
})

const probe2 = registered2.find((tool) => tool.name === 'audio_probe')
const withoutService = await probe2.execute({ path: sample }, exec)
assert.equal(withoutService.ok, true, 'an absolute path must still work without a cwd service')
const degradedLog = fs.readFileSync(LOG_FILE, 'utf8')
assert.ok(
  degradedLog.includes('宿主没有暴露 workingDirectory 服务'),
  'a missing cwd service must be audited, not swallowed',
)
console.log('ok  missing cwd service is audited and absolute paths still work')

const fetchWithoutCwd = registered2.find((tool) => tool.name === 'media_fetch')
let fetchError = null
try {
  await fetchWithoutCwd.execute({ url: 'ftp://example.invalid/x' }, exec)
} catch (error) {
  fetchError = error
}
assert.ok(fetchError, 'a non-http URL must be refused')
assert.ok(
  !/boolean/.test(fetchError.message),
  `media_fetch must not crash on an unknown cwd: ${fetchError.message}`,
)
assert.ok(
  /http\/https/.test(fetchError.message),
  `expected the sidecar's own refusal, got: ${fetchError.message}`,
)
assert.ok(
  fs.readFileSync(LOG_FILE, 'utf8').includes('media_fetch: ftp://example.invalid/x -> 下载到'),
  'a download attempt must be audited before it can fail',
)
console.log('ok  media_fetch without a cwd picks a workspace, audits, and re-throws')

// --- live sidecar -----------------------------------------------------------
const probed = await probe.execute({ path: sample })
assert.equal(probed.ok, true, 'probe must succeed')
assert.equal(probed.has_audio, true, 'sample must carry an audio stream')
assert.ok(probed.duration_s > 0, 'sample must have a duration')
console.log(`ok  sidecar probe: ${probed.duration_human}, ${probed.audio_streams[0].codec} @ ${probed.audio_streams[0].sample_rate}Hz`)

// --- subtitle stream numbers are the ones audio_probe reports ---------------
const subsSample = path.join(here, 'sample-subs.mkv')
const subsProbe = await probe.execute({ path: subsSample })
assert.equal(subsProbe.has_subtitles, true, 'test setup: the sample must embed a subtitle track')
const subsTool = registered.find((tool) => tool.name === 'subtitle_extract')
const streamIndex = subsProbe.subtitle_streams[0].index
const subtitled = await subsTool.execute({ path: subsSample, stream: streamIndex })
assert.equal(subtitled.ok, true, `stream ${streamIndex} from audio_probe must be accepted`)
assert.equal(subtitled.stream, streamIndex, 'the answer must echo the stream actually used')
let badStream = null
try {
  await subsTool.execute({ path: subsSample, stream: 99 })
} catch (error) {
  badStream = error.message
}
assert.ok(badStream !== null && /没有 99 号字幕流/.test(badStream), `an unknown stream must be named, got: ${badStream}`)
console.log(`ok  subtitle stream ${streamIndex} (probe's index) extracts; unknown streams are refused`)

// --- frame timestamps are the ones that were really captured ----------------
const framesTool = registered.find((tool) => tool.name === 'video_frames')
const videoSample = path.join(here, 'sample-hardsub.mp4')
const mixedFrames = await framesTool.execute({ path: videoSample, times: '2,99999' })
assert.equal(mixedFrames.ok, true, 'a time past the end must not fail the call')
assert.equal(mixedFrames.skipped_past_end, 1, 'a time past the end must be dropped and counted')
assert.ok(
  Math.abs(mixedFrames.frames[0].time_s - 2) <= 1,
  `the frame must be reported at its real time, got ${mixedFrames.frames[0].time_s}`,
)
let badTimes = null
try {
  await framesTool.execute({ path: videoSample, times: 'abc,2' })
} catch (error) {
  badTimes = error.message
}
assert.ok(badTimes !== null && /无法解析的时间点/.test(badTimes), `a non-numeric time must be named, got: ${badTimes}`)

// The refusal must name the real reason: a negative is not "past the end".
let negativeTimes = null
try {
  await framesTool.execute({ path: videoSample, times: '-1' })
} catch (error) {
  negativeTimes = error.message
}
assert.ok(
  negativeTimes !== null && /负数/.test(negativeTimes) && !/超出视频时长/.test(negativeTimes),
  `an all-negative list must be reported as such, got: ${negativeTimes}`,
)
console.log('ok  frame times: real timestamps, past-the-end dropped, junk named, negatives named')

// --- grid layout: one image, every cell at the source resolution ------------
const sheet = await framesTool.execute({ path: videoSample, count: 2, layout: 'grid' })
assert.equal(sheet.ok, true, 'grid layout must succeed')
assert.equal(sheet.layout, 'grid')
assert.equal(sheet.frames.length, 2, 'both frames must land in the sheet')
assert.ok(fs.existsSync(sheet.sheet_path), `the sheet must exist: ${sheet.sheet_path}`)
assert.equal(
  sheet.sheet_size[0],
  sheet.cell_size[0] * sheet.columns,
  'sheet width must be columns x cell width (no downscaling)',
)
assert.equal(sheet.sheet_size[1], sheet.cell_size[1] * sheet.rows, 'sheet height must be rows x cell height')
assert.deepEqual(sheet.frames[0].cell, { row: 0, column: 0 }, 'the first frame must be the top-left cell')

let badLayout = null
try {
  await framesTool.execute({ path: videoSample, count: 2, layout: 'mosaic' })
} catch (error) {
  badLayout = error.message
}
assert.ok(badLayout !== null && /layout 只支持/.test(badLayout), `an unknown layout must be refused, got: ${badLayout}`)
console.log(`ok  grid: ${sheet.columns}x${sheet.rows} sheet at ${sheet.cell_size.join('x')} per cell`)

// --- scene mode: sample at changes, then spend the rest on the widest gaps --
const scene = await framesTool.execute({ path: videoSample, count: 3, mode: 'scene' })
assert.equal(scene.ok, true, 'scene mode must succeed')
assert.equal(scene.mode, 'scene')
assert.ok(scene.scene.samples > 0, 'scene mode must report how many samples it compared')
assert.ok(scene.scene.cuts >= 0, 'scene mode must report its cut count')
assert.equal(scene.count, 3, 'scene mode must still return the requested number of frames')
assert.equal(new Set(scene.frames.map((frame) => frame.time_s)).size, 3, 'scene frames must be distinct moments')

let badMode = null
try {
  await framesTool.execute({ path: videoSample, count: 2, mode: 'keyframe' })
} catch (error) {
  badMode = error.message
}
assert.ok(badMode !== null && /mode 只支持/.test(badMode), `an unknown mode must be refused, got: ${badMode}`)
console.log('ok  scene mode: changes first, gaps filled, unknown mode refused')

// --- a parameter the runtime cannot honour is refused, not silently swapped --
const transcribeTool = registered.find((tool) => tool.name === 'audio_transcribe')
let badModel = null
try {
  await transcribeTool.execute({ path: sample, model: 'large-v3' })
} catch (error) {
  badModel = error.message
}
assert.ok(badModel !== null && /model 只支持/.test(badModel), `an unavailable model must be named, got: ${badModel}`)

const ocrTool = registered.find((tool) => tool.name === 'ocr_text')
let badRegion = null
try {
  await ocrTool.execute({ path: videoSample, region: 'left' })
} catch (error) {
  badRegion = error.message
}
assert.ok(badRegion !== null && /region 只支持/.test(badRegion), `an unknown region must be refused, got: ${badRegion}`)
console.log('ok  model/region are validated instead of silently swapped')

console.log('\nall host-half checks passed')
