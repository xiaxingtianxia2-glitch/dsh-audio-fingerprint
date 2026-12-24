#!/usr/bin/env node
// Manual CLI for the same worker used by the recognize_audio DSH tool.
// Usage: node scripts/recognize.mjs <file> [startSeconds] [durationSeconds] [--no-suppress] [--verify]

import { createRecognizeTool } from '../index.js'

const argv = process.argv.slice(2)
const flags = new Set(argv.filter((value) => value.startsWith('--')))
const positional = argv.filter((value) => !value.startsWith('--'))
const [file, start, duration] = positional

if (!file) {
  console.error('用法: node scripts/recognize.mjs <音频或视频文件> [起点秒=0] [时长秒=12] [--no-suppress] [--verify]')
  process.exit(2)
}

const args = {
  path: file,
  startSeconds: start === undefined ? 0 : Number(start),
  durationSeconds: duration === undefined ? 12 : Number(duration),
  suppressCenter: !flags.has('--no-suppress'),
  verify: flags.has('--verify'),
}

const tool = createRecognizeTool()
const text = await tool.execute(args)
process.stdout.write(text + '\n')
