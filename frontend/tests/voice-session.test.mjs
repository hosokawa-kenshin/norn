import test from 'node:test'
import assert from 'node:assert/strict'
import { StreamingTranscription, UtteranceBuffer, VoiceSession, isConversationEnd, stripWakePhrase } from '../src/voiceSession.ts'

test('waiting audio is discarded even when speech is already in progress at wake', () => {
	const buffer = new UtteranceBuffer()
	buffer.push(new Float32Array([0.9]), false)
	buffer.begin()
	buffer.push(new Float32Array([0.2]), true)
	assert.deepEqual(buffer.take(), new Float32Array([0.2]))
})

test('active preroll and utterance length are bounded', () => {
	const buffer = new UtteranceBuffer()
	for (let index = 0; index < 30; index++) buffer.push(new Float32Array(320).fill(index), true)
	buffer.begin()
	const audio = buffer.take()
	assert.equal(audio.length, 6400)
	assert.equal(audio[0], 10)
	buffer.begin()
	buffer.push(new Float32Array(16000 * 30), true)
	assert.equal(buffer.push(new Float32Array(1), true), false)
	assert.equal(buffer.take().length, 0)
})

test('streaming transcription processes speech before it ends and preserves ordered overlap boundaries', async () => {
	const buffer = new UtteranceBuffer()
	const calls = []
	let release
	const first = new Promise((resolve) => { release = resolve })
	const stream = new StreamingTranscription(async (audio, start, end) => {
		calls.push({ length: audio.length, start, end })
		if (calls.length === 1) await first
		return `${calls.length}`
	})
	buffer.begin()
	buffer.push(new Float32Array(38400), true)
	stream.advance(buffer)
	await Promise.resolve()
	assert.deepEqual(calls, [{ length: 38400, start: 0, end: 2 }])
	buffer.push(new Float32Array(32000), true)
	stream.advance(buffer)
	const result = stream.finish(buffer)
	release()
	assert.equal(await result, '123')
	assert.deepEqual(calls, [
		{ length: 38400, start: 0, end: 2 },
		{ length: 44800, start: 0.4, end: 2.4 },
		{ length: 12800, start: 0.4, end: 0.8 },
	])
})

test('streaming transcription reports failures instead of returning partial text', async () => {
	const buffer = new UtteranceBuffer()
	const stream = new StreamingTranscription(async () => { throw new Error('STT failed') })
	buffer.begin()
	buffer.push(new Float32Array(38400), true)
	stream.advance(buffer)
	await assert.rejects(stream.finish(buffer), /STT failed/)
})

test('cancelled streaming transcription cannot produce a result', async () => {
	const buffer = new UtteranceBuffer()
	const stream = new StreamingTranscription(async () => 'partial')
	buffer.begin()
	buffer.push(new Float32Array(1000), true)
	stream.cancel()
	await assert.rejects(stream.finish(buffer), { name: 'AbortError' })
})

test('one wake enables continuous conversation with a 60-second timeout', () => {
	const session = new VoiceSession()
	session.standby(0)
	session.tick(120000, false, false)
	assert.equal(session.active, false)
	assert.equal(session.wake(120000), true)
	assert.equal(session.wake(120001), false)
	session.activity(150000)
	session.tick(209999, false, false)
	assert.equal(session.phase, 'listening')
	session.tick(210000, false, false)
	assert.equal(session.phase, 'standby')
})

test('processing and playback do not consume idle time', () => {
	const session = new VoiceSession()
	session.standby(0)
	session.wake(0)
	session.tick(90000, true, false)
	session.tick(180000, false, true)
	session.tick(239999, false, false)
	assert.equal(session.phase, 'listening')
	session.tick(240000, false, false)
	assert.equal(session.phase, 'standby')
})

test('stop phrases match only a complete utterance', () => {
	assert.equal(isConversationEnd('待機して。'), true)
	assert.equal(isConversationEnd('またね！'), true)
	assert.equal(isConversationEnd('またねって言ってた'), false)
})

test('Nee Norn is stripped without losing the following command', () => {
	assert.equal(stripWakePhrase('ねぇノルン、今日の予定は？'), '今日の予定は？')
	assert.equal(stripWakePhrase('ねえ、のるん。こんにちは'), 'こんにちは')
	assert.equal(stripWakePhrase('ねー Norn, こんにちは'), 'こんにちは')
	assert.equal(stripWakePhrase('ねぇノルン'), '')
	assert.equal(stripWakePhrase('ノルン、今日の予定は？'), 'ノルン、今日の予定は？')
	assert.equal(stripWakePhrase('Norn, こんにちは'), 'Norn, こんにちは')
	assert.equal(stripWakePhrase('Hey Emma, こんにちは'), 'Hey Emma, こんにちは')
})
