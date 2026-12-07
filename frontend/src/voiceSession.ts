export type SessionPhase = 'off' | 'starting' | 'standby' | 'listening' | 'processing' | 'playing'

export class UtteranceBuffer {
	private preroll: Float32Array[] = []
	private prerollSize = 0
	private frames: Float32Array[] = []
	private size = 0
	private recording = false

	get length() { return this.size }

	reset() { this.preroll = []; this.prerollSize = 0; this.frames = []; this.size = 0; this.recording = false }

	begin() {
		if (this.recording) return
		this.frames = this.preroll
		this.preroll = []
		this.size = this.prerollSize
		this.prerollSize = 0
		this.recording = true
	}

	push(frame: Float32Array, active: boolean) {
		if (!active) { this.reset(); return true }
		if (!this.recording) {
			const limit = 6400
			const retained = frame.slice(-limit)
			this.preroll.push(retained)
			this.prerollSize += retained.length
			while (this.prerollSize > limit) {
				const oldest = this.preroll[0]
				const excess = this.prerollSize - limit
				if (oldest.length <= excess) {
					this.preroll.shift()
					this.prerollSize -= oldest.length
				} else {
					this.preroll[0] = oldest.subarray(excess)
					this.prerollSize -= excess
				}
			}
			return true
		}
		if (this.size + frame.length > 16000 * 30) { this.reset(); return false }
		this.frames.push(frame.slice())
		this.size += frame.length
		return true
	}

	take() {
		const audio = this.slice(0, this.size)
		this.reset()
		return audio
	}

	slice(start: number, end: number) {
		const audio = new Float32Array(end - start)
		let offset = 0
		let position = 0
		for (const frame of this.frames) {
			const from = Math.max(start - position, 0)
			const to = Math.min(end - position, frame.length)
			if (to > from) { audio.set(frame.subarray(from, to), offset); offset += to - from }
			position += frame.length
			if (position >= end) break
		}
		return audio
	}
}

type ChunkTranscriber = (audio: Float32Array, start: number, end: number, signal: AbortSignal) => Promise<string>

export class StreamingTranscription {
	private boundary = 0
	private chain: Promise<void> = Promise.resolve()
	private pieces: string[] = []
	private failure: unknown = null
	private failed = false
	private controller = new AbortController()
	private finished = false
	private transcribe: ChunkTranscriber
	private static readonly step = 32000
	private static readonly overlap = 6400

	constructor(transcribe: ChunkTranscriber) { this.transcribe = transcribe }

	advance(buffer: UtteranceBuffer) {
		if (this.finished || this.controller.signal.aborted) return
		const { step, overlap } = StreamingTranscription
		while (buffer.length >= this.boundary + step + overlap) {
			this.enqueue(buffer, this.boundary, this.boundary + step, this.boundary + step + overlap)
			this.boundary += step
		}
	}

	async finish(buffer: UtteranceBuffer) {
		if (this.finished) throw new Error('文字起こしは既に終了しています。')
		this.advance(buffer)
		this.finished = true
		if (buffer.length > this.boundary) this.enqueue(buffer, this.boundary, buffer.length, buffer.length)
		await this.chain
		if (this.controller.signal.aborted) throw new DOMException('Aborted', 'AbortError')
		if (this.failed) throw this.failure
		return this.pieces.join('').trim()
	}

	cancel() { this.controller.abort() }

	private enqueue(buffer: UtteranceBuffer, start: number, end: number, audioEnd: number) {
		const audioStart = Math.max(0, start - StreamingTranscription.overlap)
		const audio = buffer.slice(audioStart, audioEnd)
		this.chain = this.chain.then(async () => {
			if (this.failed || this.controller.signal.aborted) return
			try {
				this.pieces.push(await this.transcribe(audio, (start - audioStart) / 16000, (end - audioStart) / 16000, this.controller.signal))
			} catch (error) {
				this.failed = true
				this.failure = error instanceof Error ? error : new Error('発話中の音声認識に失敗しました。')
			}
		})
	}
}

export class VoiceSession {
	phase: SessionPhase = 'off'
	lastActivity = 0
	idleMs = 60000

	get active() { return ['listening', 'processing', 'playing'].includes(this.phase) }
	standby(now: number) { this.phase = 'standby'; this.lastActivity = now }

	wake(now: number) {
		if (this.phase !== 'standby') return false
		this.phase = 'listening'
		this.lastActivity = now
		return true
	}

	activity(now: number) { if (this.active) this.lastActivity = now }

	tick(now: number, processing: boolean, playing: boolean) {
		if (!this.active) return
		if (processing || playing) {
			this.phase = playing ? 'playing' : 'processing'
			this.lastActivity = now
		} else if (now - this.lastActivity >= this.idleMs) {
			this.standby(now)
		} else {
			this.phase = 'listening'
		}
	}
}

export function isConversationEnd(text: string) {
	return /^(またね|待機して|会話を終了|会話を終わりにして|おやすみ)$/.test(text.replace(/[\s。、！？!?.,]/g, ''))
}

export function stripWakePhrase(text: string) {
	return text.replace(/^ね[ぇえー]+[、,。\s]*(?:ノルン|のるん|norn)[、,。\s]*/i, '').trim()
}
