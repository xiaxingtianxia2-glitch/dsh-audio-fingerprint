import assert from 'node:assert/strict'
import test from 'node:test'

import { createRecognizeTool } from '../index.js'

// Opt-in network smoke test. No audio fixture is bundled or referenced by a
// machine-specific path: set BOTH variables to use your own >=24 second file.
const optedIn = process.env.DSH_AUDIO_FINGERPRINT_LIVE === '1'
const file = process.env.DSH_AUDIO_FINGERPRINT_LIVE_FILE || ''
const expectedTrackId = process.env.DSH_AUDIO_FINGERPRINT_LIVE_TRACK_ID || ''
const enabled = optedIn && Boolean(file)

test('live: recognizes the known song and passes adjacent-segment verification', {
  skip: enabled
    ? false
    : 'set DSH_AUDIO_FINGERPRINT_LIVE=1 and DSH_AUDIO_FINGERPRINT_LIVE_FILE to allow a Shazam request',
  timeout: 190_000,
}, async () => {
  const tool = createRecognizeTool()
  const text = await tool.execute({
    path: file,
    startSeconds: 60,
    durationSeconds: 12,
    suppressCenter: true,
    verify: true,
  })
  assert.match(text, /识别成功/)
  if (expectedTrackId) {
    assert.ok(text.includes(`Shazam 曲目 ID：${expectedTrackId}`), 'recognized a different Shazam track ID')
  }
  assert.match(text, /相邻片段校验通过/)
})
