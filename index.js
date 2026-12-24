// dsh-audio-fingerprint — DeepSeek Harness host half.
//
// Registers the model-facing `recognize_audio` tool. Audio extraction, channel
// processing, local fingerprinting and the Shazam request run in a Python
// worker so this Node entry has no npm runtime dependencies.

import { spawn } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'dsh-audio-fingerprint'
export const inject = ['tools']

const HERE = path.dirname(fileURLToPath(import.meta.url))
const WORKER = path.join(HERE, 'python', 'recognize.py')
const TOOL_NAME = 'recognize_audio'
const NORMAL_TIMEOUT_MS = 90_000
const VERIFY_TIMEOUT_MS = 175_000
const PRIVACY_NOTE = '提示：Shazam 客户端接口未公开、无稳定性保证；仅发送本地生成的声学指纹和必要请求元数据，不上传原始音频。'

function pythonCandidates() {
  const configured = process.env.DSH_AUDIO_FINGERPRINT_PYTHON
  if (configured && configured.trim()) {
    return [{ command: configured.trim(), prefixArgs: [] }]
  }
  if (process.platform === 'win32') {
    return [
      { command: 'python', prefixArgs: [] },
      { command: 'py', prefixArgs: ['-3'] },
    ]
  }
  return [
    { command: 'python3', prefixArgs: [] },
    { command: 'python', prefixArgs: [] },
  ]
}

function abortError() {
  const error = new Error('音频指纹识曲已取消。')
  error.name = 'AbortError'
  return error
}

/** Run one Python candidate. Rejects with code ENOENT when the launcher is absent. */
function runCandidate(candidate, request, signal, timeoutMs) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(abortError())
      return
    }

    const child = spawn(candidate.command, [...candidate.prefixArgs, WORKER], {
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
      env: {
        ...process.env,
        PYTHONUTF8: '1',
        PYTHONIOENCODING: 'utf-8',
      },
    })

    let settled = false
    let timedOut = false
    let aborted = false
    let stdoutBytes = 0
    let stderrBytes = 0
    const stdout = []
    const stderr = []

    const cleanup = () => {
      clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
    }
    const finish = (fn, value) => {
      if (settled) return
      settled = true
      cleanup()
      fn(value)
    }
    const onAbort = () => {
      aborted = true
      child.kill()
    }
    const timer = setTimeout(() => {
      timedOut = true
      child.kill()
    }, timeoutMs)
    timer.unref?.()

    signal?.addEventListener('abort', onAbort, { once: true })

    child.stdout.on('data', (chunk) => {
      stdoutBytes += chunk.length
      if (stdoutBytes > 2_000_000) {
        child.kill()
        finish(reject, new Error('识曲工作进程返回的数据过大。'))
        return
      }
      stdout.push(chunk)
    })
    child.stderr.on('data', (chunk) => {
      if (stderrBytes < 64_000) {
        stderr.push(chunk)
        stderrBytes += chunk.length
      }
    })
    child.on('error', (error) => {
      if (error?.code === 'ENOENT') finish(reject, error)
      else finish(reject, new Error(`无法启动 Python 识曲进程：${error?.message ?? error}`))
    })
    child.on('close', (code) => {
      if (aborted) {
        finish(reject, abortError())
        return
      }
      if (timedOut) {
        finish(reject, new Error(`识曲超时（超过 ${Math.round(timeoutMs / 1000)} 秒）。请稍后重试，或先用 verify=false 减少一次查询。`))
        return
      }

      const text = Buffer.concat(stdout).toString('utf8').trim()
      let parsed
      try {
        parsed = JSON.parse(text)
      } catch {
        const detail = Buffer.concat(stderr).toString('utf8').trim().slice(-1200)
        finish(reject, new Error(
          `识曲工作进程没有返回有效 JSON（退出码 ${code ?? '未知'}）。`
          + (detail ? ` Python 错误：${detail}` : ''),
        ))
        return
      }
      if (!parsed || typeof parsed !== 'object') {
        finish(reject, new Error('识曲工作进程返回了非对象结果。'))
        return
      }
      finish(resolve, parsed)
    })

    child.stdin.on('error', () => {})
    child.stdin.end(JSON.stringify(request), 'utf8')
  })
}

async function runWorker(request, signal) {
  if (signal?.aborted) throw abortError()
  const timeoutMs = request.verify === true ? VERIFY_TIMEOUT_MS : NORMAL_TIMEOUT_MS
  let missing = null
  for (const candidate of pythonCandidates()) {
    try {
      return await runCandidate(candidate, request, signal, timeoutMs)
    } catch (error) {
      if (error?.code === 'ENOENT') {
        missing = candidate.command
        continue
      }
      throw error
    }
  }
  throw new Error(
    `找不到可用的 Python（尝试过：${missing ?? 'python'}）。`
    + '请安装 Python 3.10+ 和 shazamio-core，或用 DSH_AUDIO_FINGERPRINT_PYTHON 指定 python.exe 的完整路径。',
  )
}

function formatClock(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) return '未知'
  const clamped = Math.max(0, seconds)
  const minutes = Math.floor(clamped / 60)
  const remainder = clamped - minutes * 60
  return `${String(minutes).padStart(2, '0')}:${remainder.toFixed(3).padStart(6, '0')}`
}

function formatNumber(value, digits = 3) {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '未知'
}

function formatSegment(segment) {
  if (!segment || typeof segment !== 'object') return []
  const lines = [
    `分析片段：起点 ${formatNumber(segment.startSeconds, 2)} 秒，请求 ${segment.requestedDurationSeconds ?? '未知'} 秒`
      + `，分析 ${formatNumber((segment.analyzedMilliseconds ?? 0) / 1000, 2)} 秒；`
      + `源文件 ${segment.sourceChannels ?? '未知'} 声道，编码 ${segment.sourceCodec ?? '未知'}`
      + (typeof segment.sourceDurationSeconds === 'number' ? `，总时长 ${segment.sourceDurationSeconds.toFixed(2)} 秒` : '') + '。',
  ]
  const suppression = segment.centerSuppression
  if (suppression && typeof suppression === 'object') {
    lines.push(`居中声道削弱：${suppression.applied ? '已启用（左声道 − 右声道）' : '未启用'}。`
      + (suppression.note ? ` ${suppression.note}` : ''))
  }
  return lines
}

function formatVerification(verification) {
  if (!verification || verification.verdict === undefined) return []
  const lines = []
  const seconds = verification.secondStartSeconds
  if (verification.verdict === 'consistent') {
    lines.push(`✅ 相邻片段校验通过：从 ${formatNumber(seconds, 2)} 秒起再次命中同一曲目 ID；`
      + `原曲偏移增加 ${formatNumber(verification.offsetDeltaSeconds, 3)} 秒（预期约 ${formatNumber(verification.expectedOffsetDeltaSeconds, 1)} 秒，`
      + `偏差 ${formatNumber(verification.offsetErrorSeconds, 3)} 秒，容差 ±${formatNumber(verification.toleranceSeconds, 1)} 秒）。`)
  } else if (verification.verdict === 'inconsistent') {
    lines.push(`⚠️ 相邻片段校验不一致：两段命中同一曲目，但原曲偏移增加 ${formatNumber(verification.offsetDeltaSeconds, 3)} 秒，`
      + `与预期 ${formatNumber(verification.expectedOffsetDeltaSeconds, 1)} 秒相差 ${formatNumber(verification.offsetErrorSeconds, 3)} 秒。`
      + '这可能来自剪辑、变速或匹配偏移噪声，建议再选一段核对。')
  } else if (verification.verdict === 'different-track') {
    const secondTitle = verification.secondTrack?.title
    lines.push(`⚠️ 相邻片段校验未通过：下一段返回了另一首曲目${secondTitle ? `「${secondTitle}」` : ''}。结果需人工复核。`)
  } else {
    lines.push(`ℹ️ 第二段校验未完成：${verification.reason ?? '未知原因'}`)
  }
  return lines
}

/** Render the worker's structured result as model- and human-readable text. */
export function formatResult(result) {
  if (!result || typeof result !== 'object') return '音频指纹识曲失败：工作进程返回了无效结果。'
  if (!result.ok) {
    const error = result.error ?? {}
    const lines = [
      '音频指纹识曲失败。',
      `错误代码：${error.code ?? 'UNKNOWN'}`,
      `原因：${error.message ?? '未知错误'}`,
    ]
    if (error.hint) lines.push(`建议：${error.hint}`)
    return lines.join('\n')
  }

  if (!result.found) {
    const lines = [
      '未识别到匹配曲目。',
      ...(result.message ? [result.message] : []),
      ...(result.hint ? [`建议：${result.hint}`] : []),
      ...formatSegment(result.segment),
      ...(Array.isArray(result.warnings) ? result.warnings.map((value) => `注意：${value}`) : []),
      PRIVACY_NOTE,
    ]
    return lines.join('\n')
  }

  const track = result.track ?? {}
  const match = result.match ?? {}
  const offset = match.offsetSeconds
  const lines = [
    '🎵 识别成功',
    `曲名：${track.title ?? '未知'}`,
    `艺人：${track.artist ?? '未知'}`,
  ]
  if (track.album) lines.push(`专辑：${track.album}`)
  if (Array.isArray(track.genres) && track.genres.length > 0) lines.push(`流派：${track.genres.join(' / ')}`)
  lines.push(`Shazam 曲目 ID：${track.trackId ?? '未知'}`)
  if (typeof offset === 'number') {
    lines.push(`原曲偏移：${offset.toFixed(3)} 秒（${formatClock(offset)}）`)
  } else {
    lines.push('原曲偏移：未知')
  }
  lines.push(`匹配偏斜：时间 ${formatNumber(match.timeSkew, 6)}，频率 ${formatNumber(match.frequencySkew, 6)}`)
  if (track.shazamUrl) lines.push(`Shazam 页面：${track.shazamUrl}`)
  if (track.appleMusicId) lines.push(`Apple Music ID：${track.appleMusicId}`)
  lines.push(...formatSegment(result.segment))
  lines.push(...formatVerification(result.verification))
  if (Array.isArray(result.warnings)) {
    for (const warning of result.warnings) lines.push(`注意：${warning}`)
  }
  lines.push(PRIVACY_NOTE)
  return lines.join('\n')
}

/** Raw JSON-Schema tool definition (the registry validates model arguments). */
export function createRecognizeTool() {
  return {
    name: TOOL_NAME,
    description:
      '识别本地音频或视频中的歌曲（声学指纹识曲）。当用户想知道一段音频/视频里是什么歌、要识曲或 Shazam 识别时使用。'
      + '用 FFmpeg 截取指定片段并默认以立体声左减右（L−R）削弱居中人声，shazamio-core 在本地生成声学指纹，再查询 Shazam 未公开的客户端接口，'
      + '返回曲名、艺人、Shazam 曲目 ID、原曲偏移和片段处理信息。'
      + '可设 verify=true 再分析紧接着的下一段，校验是否同一曲目及原曲偏移是否同步推进。'
      + '需要本机有 ffmpeg/ffprobe 和安装了 shazamio-core 的 Python；只发送声学指纹与请求元数据，不上传原始音频。',
    parameters: {
      type: 'object',
      properties: {
        path: {
          type: 'string',
          description: '本地音频或视频文件的路径（mp3、wav、flac、m4a、mp4、mkv 等，必须包含音轨）；建议传绝对路径。',
        },
        startSeconds: {
          type: 'number',
          minimum: 0,
          description: '要分析的片段起点（秒，默认 0）。可用来跳过前奏、对白或选择其他片段重试。',
        },
        durationSeconds: {
          type: 'integer',
          minimum: 3,
          maximum: 30,
          description: '分析片段长度（秒，默认 12）。通常 9–12 秒最稳；达到 15 秒或更长可能更容易无匹配。',
        },
        suppressCenter: {
          type: 'boolean',
          description: '立体声时是否用左声道减右声道削弱居中的人声（默认 true）。单声道或相减后静音会自动回退到普通混音。',
        },
        verify: {
          type: 'boolean',
          description: '是否再识别从 startSeconds + durationSeconds 开始的相邻片段并核对曲目 ID 与偏移增量（默认 false，会多一次网络查询）。',
        },
      },
      required: ['path'],
      additionalProperties: false,
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: String(value) }],
    },
    isConcurrencySafe: () => true,
    timeoutMs: VERIFY_TIMEOUT_MS + 15_000,
    async execute(args, exec) {
      if (!args || typeof args !== 'object' || Array.isArray(args)) {
        return '音频指纹识曲失败：参数必须是 JSON 对象。'
      }
      const request = {
        path: args.path,
        startSeconds: args.startSeconds,
        durationSeconds: args.durationSeconds,
        suppressCenter: args.suppressCenter,
        verify: args.verify,
      }
      try {
        const result = await runWorker(request, exec?.signal)
        return formatResult(result)
      } catch (error) {
        if (error?.name === 'AbortError') throw error
        return `音频指纹识曲失败 [WORKER_ERROR]：${error?.message ?? String(error)}`
      }
    },
  }
}

export function apply(ctx) {
  ctx.effect(
    () => ctx.tools.register(createRecognizeTool()),
    'dsh-audio-fingerprint: register recognize_audio',
  )
  console.log(`[${name}] registered ${TOOL_NAME}`)
}
