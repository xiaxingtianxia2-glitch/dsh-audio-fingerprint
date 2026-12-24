#!/usr/bin/env node
// Dependency diagnostics for the audio fingerprint plugin (no network request).

import { spawnSync } from 'node:child_process'

const isWindows = process.platform === 'win32'
const python = process.env.DSH_AUDIO_FINGERPRINT_PYTHON || (isWindows ? 'python' : 'python3')
const ffmpeg = process.env.DSH_AUDIO_FINGERPRINT_FFMPEG || 'ffmpeg'
const ffprobe = process.env.DSH_AUDIO_FINGERPRINT_FFPROBE || 'ffprobe'
let failed = false

function check(label, command, args) {
  const result = spawnSync(command, args, {
    encoding: 'utf8',
    windowsHide: true,
    env: { ...process.env, PYTHONUTF8: '1' },
    timeout: 20_000,
  })
  const ok = result.status === 0
  const output = (result.stdout || result.stderr || result.error?.message || '').trim().split(/\r?\n/)[0]
  console.log(`${ok ? '[OK]' : '[MISSING]'} ${label}: ${command}${output ? ` — ${output}` : ''}`)
  if (!ok) failed = true
}

check('Python', python, [
  '-c',
  'import sys, importlib.metadata as m; import shazamio_core; print(sys.executable, "| shazamio-core", m.version("shazamio-core"))',
])
check('FFmpeg', ffmpeg, ['-hide_banner', '-version'])
check('FFprobe', ffprobe, ['-hide_banner', '-version'])

if (failed) {
  console.log('\n修复: python -m pip install shazamio-core==2.0.0；并把含 ffmpeg、ffprobe 的目录加入 PATH。')
  console.log('可用 DSH_AUDIO_FINGERPRINT_PYTHON / DSH_AUDIO_FINGERPRINT_FFMPEG / DSH_AUDIO_FINGERPRINT_FFPROBE 指定可执行文件。')
  process.exitCode = 1
}
