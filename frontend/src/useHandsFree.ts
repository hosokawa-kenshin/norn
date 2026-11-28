import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { StreamingTranscription, UtteranceBuffer, VoiceSession, isConversationEnd, stripWakePhrase, type SessionPhase } from './voiceSession'
import type { MicVAD } from '@ricky0123/vad-web'

export type VoiceReplyTiming = {
	chatMs: number
	serverMs: number
	llmMs: number
	processingMs: number
	playback: Promise<{ ttsMs: number; playbackMs: number } | null>
}

type Options = {
	processing: boolean
	playing: boolean
	onText: (text: string, signal: AbortSignal) => Promise<VoiceReplyTiming | null>
	onInterrupt: () => void
}

export default function useHandsFree(options: Options) {
	const latest = useRef(options)
	useEffect(() => { latest.current = options }, [options])
	const session = useRef(new VoiceSession())
	const utterance = useRef(new UtteranceBuffer())
	const transcription = useRef<StreamingTranscription | null>(null)
	const streamingEnabled = useRef(false)
	const [phase, setPhase] = useState<SessionPhase>('off')
	const [error, setError] = useState('')
	const [phrase, setPhrase] = useState('ねぇノルン')
	const vad = useRef<MicVAD | null>(null)
	const socket = useRef<WebSocket | null>(null)
	const context = useRef<AudioContext | null>(null)
	const stream = useRef<MediaStream | null>(null)
	const request = useRef<AbortController | null>(null)
	const timer = useRef<number | null>(null)
	const epoch = useRef(0)
	const inSpeech = useRef(false)
	const capture = useRef(false)
	const speechStartedAt = useRef<number | null>(null)
	const turnStartedAt = useRef<number | null>(null)
	const firstUtterance = useRef(false)
	const requestBusy = useRef(false)

	function publish() { setPhase(session.current.phase) }

	function startTranscription() {
		if (!streamingEnabled.current || transcription.current) return
		transcription.current = new StreamingTranscription(async (audio, start, end, signal) => {
			const form = new FormData()
			form.append('audio', new Blob([new Float32Array(audio).buffer], { type: 'application/octet-stream' }), 'chunk.pcm')
			form.append('start', String(start))
			form.append('end', String(end))
			const response = await fetch('/api/transcribe/chunk', { method: 'POST', body: form, signal })
			if (!response.ok) throw new Error('発話中の音声認識に失敗しました。')
			const result = await response.json() as { text: string }
			return result.text
		})
	}

	function beginReply() {
		if (session.current.phase !== 'standby') return
		if (!session.current.wake(Date.now())) return
		utterance.current.reset()
		capture.current = false
		speechStartedAt.current = null
		turnStartedAt.current = null
		firstUtterance.current = false
		publish()
	}

	function endSession() {
		request.current?.abort()
		transcription.current?.cancel()
		transcription.current = null
		capture.current = false
		utterance.current.reset()
		firstUtterance.current = false
		latest.current.onInterrupt()
		if (session.current.phase === 'off' || session.current.phase === 'starting') return
		session.current.standby(Date.now())
		if (socket.current?.readyState === WebSocket.OPEN) socket.current.send('reset')
		publish()
	}

	async function disable() {
		epoch.current += 1
		request.current?.abort()
		transcription.current?.cancel()
		transcription.current = null
		streamingEnabled.current = false
		latest.current.onInterrupt()
		const previous = vad.current
		vad.current = null
		const previousContext = context.current
		context.current = null
		socket.current?.close()
		socket.current = null
		if (timer.current !== null) window.clearInterval(timer.current)
		timer.current = null
		stream.current?.getTracks().forEach((track) => track.stop())
		stream.current = null
		session.current.phase = 'off'
		capture.current = false
		speechStartedAt.current = null
		turnStartedAt.current = null
		utterance.current.reset()
		inSpeech.current = false
		requestBusy.current = false
		publish()
		await previous?.destroy().catch(() => undefined)
		await previousContext?.close().catch(() => undefined)
	}

	async function enable() {
		const ticket = epoch.current + 1
		await disable()
		if (epoch.current !== ticket) return
		setError('')
		session.current.phase = 'starting'
		publish()
		const startup = new AbortController()
		request.current = startup
		try {
			if (!navigator.mediaDevices?.getUserMedia || typeof AudioContext === 'undefined') throw new Error('このブラウザーでは連続音声入力を利用できません。')
			const audioContext = new AudioContext()
			context.current = audioContext
			await audioContext.resume()
			const response = await fetch('/api/wake/status', { signal: startup.signal })
			if (!response.ok) throw new Error('ウェイクワードの状態を取得できません。')
			const status = await response.json() as { available: boolean; phrase: string }
			if (!status.available) throw new Error('日本語ウェイクワードモデルを配置してください。')
			setPhrase(status.phrase)
			const streamingStatus = await fetch('/api/transcribe/streaming-status', { signal: startup.signal })
			if (!streamingStatus.ok) throw new Error('音声認識の状態を取得できません。')
			const streaming = await streamingStatus.json() as { enabled: boolean }
			streamingEnabled.current = streaming.enabled
			if (streaming.enabled) {
				const ready = await fetch('/api/transcribe/prepare', { method: 'POST', signal: startup.signal })
				if (!ready.ok) throw new Error('GPU音声認識を開始できません。CUDAの設定を確認してください。')
			}
			const { MicVAD: VAD, utils } = await import('@ricky0123/vad-web')
			if (epoch.current !== ticket) return
			const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/wake/listen`)
			socket.current = ws
			let waitingForPostWakeSpeech = false
			await new Promise<void>((resolve, reject) => {
				let ready = false
				const timeout = window.setTimeout(() => reject(new Error('ウェイクワード検出の接続がタイムアウトしました。')), 15000)
				ws.onmessage = (event) => {
					if (epoch.current !== ticket) return
					const message = JSON.parse(event.data) as { ready?: boolean; wake?: boolean; error?: string }
					if (message.error) { window.clearTimeout(timeout); reject(new Error(message.error)); return }
					if (message.ready) { ready = true; window.clearTimeout(timeout); resolve() }
					if (message.wake && session.current.wake(Date.now())) {
						utterance.current.reset()
						capture.current = false
						turnStartedAt.current = null
						waitingForPostWakeSpeech = inSpeech.current
						firstUtterance.current = true
						const oscillator = audioContext.createOscillator()
						const gain = audioContext.createGain()
						gain.gain.value = 0.045
						oscillator.frequency.value = 880
						oscillator.connect(gain).connect(audioContext.destination)
						oscillator.start()
						oscillator.stop(audioContext.currentTime + 0.09)
						publish()
					}
				}
				ws.onerror = () => { window.clearTimeout(timeout); reject(new Error('ウェイクワード検出へ接続できません。')) }
				ws.onclose = () => {
					window.clearTimeout(timeout)
					if (!ready) reject(new Error('ウェイクワード検出との接続が終了しました。'))
					if (epoch.current === ticket) { setError('ウェイクワード検出との接続が終了しました。'); void disable() }
				}
			})
			const microphone = await VAD.new({
				model: 'v5', startOnLoad: false, audioContext,
				baseAssetPath: '/voice/', onnxWASMBasePath: '/voice/',
				redemptionMs: 768, minSpeechMs: 192, preSpeechPadMs: 300,
				positiveSpeechThreshold: 0.55, negativeSpeechThreshold: 0.35,
				getStream: async () => {
					const media = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 } })
					if (epoch.current !== ticket) { media.getTracks().forEach((track) => track.stop()); throw new Error('Aborted') }
					stream.current = media
					return media
				},
				onFrameProcessed: (probabilities, frame) => {
					if (epoch.current !== ticket) return
					if (session.current.phase === 'standby' && ws.readyState === WebSocket.OPEN) {
						if (ws.bufferedAmount > 65536) { setError('ウェイクワード処理が追いつきません。'); void disable(); return }
						ws.send(frame.slice().buffer)
					}
					const active = session.current.active && !requestBusy.current && !latest.current.processing
					if (active && waitingForPostWakeSpeech && probabilities.isSpeech >= 0.55) {
						waitingForPostWakeSpeech = false
						capture.current = true
						turnStartedAt.current = performance.now()
						utterance.current.begin()
						startTranscription()
					}
					if (!utterance.current.push(frame, active)) {
						capture.current = false
						transcription.current?.cancel()
						transcription.current = null
						setError('発話が30秒を超えました。短く区切って話してください。')
					}
					if (capture.current) transcription.current?.advance(utterance.current)
					if (capture.current) session.current.activity(Date.now())
				},
				onSpeechStart: () => {
					if (epoch.current !== ticket) return
					inSpeech.current = true
					speechStartedAt.current = performance.now()
				},
				onSpeechRealStart: () => {
					if (epoch.current !== ticket) return
					if (!session.current.active || requestBusy.current || latest.current.processing) return
					if (waitingForPostWakeSpeech) return
					capture.current = true
					turnStartedAt.current ??= speechStartedAt.current
					utterance.current.begin()
					startTranscription()
					session.current.activity(Date.now())
					if (latest.current.playing) latest.current.onInterrupt()
				},
				onVADMisfire: () => {
					if (epoch.current === ticket) {
						inSpeech.current = false
						capture.current = false
						waitingForPostWakeSpeech = false
						transcription.current?.cancel()
						transcription.current = null
						if (session.current.active) utterance.current.reset()
						speechStartedAt.current = null
						turnStartedAt.current = null
					}
				},
				onSpeechEnd: () => {
					if (epoch.current !== ticket) return
					inSpeech.current = false
					waitingForPostWakeSpeech = false
					const accepted = capture.current
					capture.current = false
					const speechEndedAt = performance.now()
					const startedAt = turnStartedAt.current ?? speechStartedAt.current ?? speechEndedAt
					speechStartedAt.current = null
					turnStartedAt.current = null
					if (!accepted) { utterance.current.reset(); return }
					void submitUtterance(speechEndedAt - startedAt, startedAt)
				},
			})

			async function submitUtterance(listeningMs: number, startedAt: number) {
					const current = transcription.current
					if (!session.current.active || !utterance.current.length || requestBusy.current || latest.current.processing) return
					requestBusy.current = true
					session.current.phase = 'processing'
					publish()
					const controller = new AbortController()
					request.current = controller
					try {
						const sttStartedAt = performance.now()
						let result: string
						if (streamingEnabled.current) {
							if (!current) throw new Error('発話中の音声認識が開始されませんでした。')
							const pending = current.finish(utterance.current)
							utterance.current.reset()
							result = await pending
						} else {
							const samples = utterance.current.take()
							const form = new FormData()
							form.append('audio', new Blob([utils.encodeWAV(samples)], { type: 'audio/wav' }), 'utterance.wav')
							form.append('hands_free', 'true')
							const response = await fetch('/api/transcribe', { method: 'POST', body: form, signal: controller.signal })
							if (!response.ok) throw new Error('音声を文字起こしできませんでした。')
							result = (await response.json() as { text: string }).text
						}
						const sttMs = performance.now() - sttStartedAt
						let text = result.trim()
						if (firstUtterance.current) text = stripWakePhrase(text)
						firstUtterance.current = false
						if (controller.signal.aborted || epoch.current !== ticket) return
						if (isConversationEnd(text)) { endSession(); return }
						if (text) {
							const reply = await latest.current.onText(text, controller.signal)
							if (reply) {
								void reply.playback.then(async (playback) => {
									if (!playback) return
									const saveResponse = await fetch('/api/voice-metrics', {
										method: 'POST',
										headers: { 'Content-Type': 'application/json' },
										body: JSON.stringify({
											listening_ms: listeningMs,
											stt_ms: sttMs,
											chat_ms: reply.chatMs,
											server_ms: reply.serverMs,
											llm_ms: reply.llmMs,
											processing_ms: reply.processingMs,
											tts_ms: playback.ttsMs,
											playback_ms: playback.playbackMs,
											total_ms: performance.now() - startedAt,
										}),
									})
									if (!saveResponse.ok && epoch.current === ticket) {
										setError('音声の計測データをCSVへ保存できませんでした。')
									}
								}).catch((reason: unknown) => {
									if (epoch.current === ticket) {
										setError(reason instanceof Error ? reason.message : '音声の計測データを保存できませんでした。')
									}
								})
							}
						}
					} catch (reason) {
						if (!controller.signal.aborted && epoch.current === ticket) setError(reason instanceof Error ? reason.message : '音声処理に失敗しました。')
					} finally {
						if (transcription.current === current) transcription.current = null
						if (epoch.current === ticket) {
							requestBusy.current = false
							session.current.activity(Date.now())
							session.current.tick(Date.now(), latest.current.processing, latest.current.playing)
							publish()
						}
					}
			}
			if (epoch.current !== ticket) { await microphone.destroy(); return }
			vad.current = microphone
			session.current.standby(Date.now())
			await microphone.start()
			if (epoch.current !== ticket) { await microphone.destroy(); return }
			publish()
			timer.current = window.setInterval(() => {
				const wasActive = session.current.active
				session.current.tick(Date.now(), requestBusy.current || latest.current.processing, latest.current.playing)
				if (wasActive && !session.current.active) {
					utterance.current.reset()
					if (ws.readyState === WebSocket.OPEN) ws.send('reset')
				}
				publish()
			}, 150)
		} catch (reason) {
			if (epoch.current !== ticket) return
			setError(reason instanceof DOMException && reason.name === 'NotAllowedError'
				? 'マイクへのアクセスが許可されていません。ブラウザーのサイト設定を確認してください。'
				: reason instanceof Error ? reason.message : 'マイク待機を開始できませんでした。')
			await disable()
		}
	}

	const cleanup = useEffectEvent(() => { void disable() })
	useEffect(() => () => { cleanup() }, [])
	useEffect(() => window.nornDesktop?.onCommand(() => cleanup()), [])
	useEffect(() => { window.nornDesktop?.reportVoiceState(phase) }, [phase])
	return { phase, error, phrase, enable, disable, endSession, beginReply }
}
