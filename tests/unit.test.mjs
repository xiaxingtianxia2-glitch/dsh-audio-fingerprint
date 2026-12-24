import assert from 'node:assert/strict'
import test from 'node:test'

import { createRecognizeTool, formatResult, name } from '../index.js'

test('plugin entry exports a valid name and tool definition', () => {
  assert.equal(name, 'dsh-audio-fingerprint')
  const tool = createRecognizeTool()
  assert.equal(tool.name, 'recognize_audio')
  assert.deepEqual(tool.parameters.required, ['path'])
  assert.equal(tool.parameters.properties.durationSeconds.minimum, 3)
  assert.equal(tool.parameters.properties.durationSeconds.maximum, 30)
  assert.equal(tool.parameters.additionalProperties, false)
  assert.equal(tool.isConcurrencySafe(), true)
})

test('successful result includes track, offset, segment processing and verification', () => {
  const text = formatResult({
    ok: true,
    found: true,
    track: {
      title: '示例歌曲',
      artist: '示例歌手',
      trackId: '123456789',
      album: '示例专辑',
      genres: ['Example'],
      shazamUrl: 'https://www.shazam.com/track/123456789/example',
    },
    match: { offsetSeconds: 59.4539, timeSkew: 0.0001, frequencySkew: -0.0002 },
    segment: {
      startSeconds: 60,
      requestedDurationSeconds: 12,
      analyzedMilliseconds: 12000,
      sourceChannels: 2,
      sourceCodec: 'mp3',
      sourceDurationSeconds: 141,
      centerSuppression: { requested: true, applied: true, note: '已执行 L−R。' },
    },
    verification: {
      verdict: 'consistent',
      secondStartSeconds: 72,
      offsetDeltaSeconds: 11.98,
      expectedOffsetDeltaSeconds: 12,
      offsetErrorSeconds: -0.02,
      toleranceSeconds: 2.4,
    },
  })
  assert.match(text, /识别成功/)
  assert.match(text, /示例歌曲/)
  assert.match(text, /123456789/)
  assert.match(text, /59\.454 秒/)
  assert.match(text, /00:59\.454/)
  assert.match(text, /已启用（左声道 − 右声道）/)
  assert.match(text, /相邻片段校验通过/)
  assert.match(text, /不上传原始音频/)
  assert.doesNotMatch(text, /未公开.*undefined/)
})

test('no-match result is explicit and keeps segment diagnostics', () => {
  const text = formatResult({
    ok: true,
    found: false,
    message: '未在 Shazam 中找到匹配曲目。',
    hint: '尝试更换起点。',
    segment: {
      startSeconds: 0,
      requestedDurationSeconds: 12,
      analyzedMilliseconds: 12000,
      sourceChannels: 1,
      sourceCodec: 'wav',
      centerSuppression: { applied: false, note: '源音频是单声道。' },
    },
  })
  assert.match(text, /未识别到匹配曲目/)
  assert.match(text, /尝试更换起点/)
  assert.match(text, /源音频是单声道/)
  assert.doesNotMatch(text, /Shazam 曲目 ID/)
})

test('structured worker error is rendered with code and hint', () => {
  const text = formatResult({
    ok: false,
    error: { code: 'DEPENDENCY_MISSING', message: '找不到 ffmpeg。', hint: '安装 FFmpeg。' },
  })
  assert.match(text, /识曲失败/)
  assert.match(text, /DEPENDENCY_MISSING/)
  assert.match(text, /安装 FFmpeg/)
})

test('worker rejects a missing file without querying the network', async () => {
  const tool = createRecognizeTool()
  const text = await tool.execute({ path: 'C:\\definitely-not-a-real-audio-file-8f2a.mp3' })
  assert.match(text, /FILE_NOT_FOUND/)
  assert.match(text, /找不到音频\/视频文件/)
})

test('worker rejects an out-of-range duration with a clear error', async () => {
  const tool = createRecognizeTool()
  const text = await tool.execute({ path: import.meta.filename, durationSeconds: 2 })
  assert.match(text, /INVALID_INPUT/)
  assert.match(text, /durationSeconds/)
})
