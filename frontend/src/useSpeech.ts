import { useEffect, useRef, useState } from 'react'

type SpeechState = 'idle' | 'loading' | 'generating' | 'playing' | 'blocked' | 'failed'
export type SpeechTiming = { ttsMs: number; playbackMs: number }
const playbackRate = 1.1

function waitForPlaybackEnd(player: HTMLAudioElement, signal: AbortSignal) {
  let finish = (_completed: boolean) => {}
  const promise = new Promise<boolean>((resolve) => {
    const cleanup = () => {
      player.removeEventListener('ended', onEnded)
      player.removeEventListener('error', onError)
      signal.removeEventListener('abort', onAbort)
    }
    finish = (completed) => { cleanup(); resolve(completed) }
    const onEnded = () => finish(true)
    const onError = () => finish(false)
    const onAbort = () => finish(false)
    player.addEventListener('ended', onEnded, { once: true })
    player.addEventListener('error', onError, { once: true })
    signal.addEventListener('abort', onAbort, { once: true })
    if (signal.aborted) onAbort()
    else if (player.ended) onEnded()
  })
  return { promise, cancel: () => finish(false) }
}

export default function useSpeech() {
  const [enabled, setEnabled] = useState(() => localStorage.getItem('norn.speechEnabled') !== '0')
  const [state, setState] = useState<SpeechState>('idle')
  const [error, setError] = useState('')
  const [fillerError, setFillerError] = useState('')
  const [hasAudio, setHasAudio] = useState(false)
  const audio = useRef<HTMLAudioElement | null>(null)
  const enabledRef = useRef(enabled)
  const request = useRef<AbortController | null>(null)
  const url = useRef<string | null>(null)
  const fillerAudio = useRef<HTMLAudioElement | null>(null)
  const fillerRequest = useRef<AbortController | null>(null)
  const fillerUrl = useRef<string | null>(null)

  useEffect(() => {
    const player = new Audio()
    player.defaultPlaybackRate = playbackRate
    player.playbackRate = playbackRate
    audio.current = player
    const fillerPlayer = new Audio()
    fillerPlayer.defaultPlaybackRate = playbackRate
    fillerPlayer.playbackRate = playbackRate
    fillerAudio.current = fillerPlayer
    player.onended = () => setState('idle')
    player.onerror = () => { setState('failed'); setError('音声を再生できませんでした。') }
    return () => {
      request.current?.abort()
      fillerRequest.current?.abort()
      player.pause()
      player.removeAttribute('src')
      fillerPlayer.pause()
      fillerPlayer.removeAttribute('src')
      if (url.current) URL.revokeObjectURL(url.current)
      if (fillerUrl.current) URL.revokeObjectURL(fillerUrl.current)
      fillerAudio.current = null
    }
  }, [])

  function stopFiller() {
    if (!fillerRequest.current) return
    fillerRequest.current.abort()
    fillerRequest.current = null
    fillerAudio.current?.pause()
    fillerAudio.current?.removeAttribute('src')
    if (fillerUrl.current) URL.revokeObjectURL(fillerUrl.current)
    fillerUrl.current = null
    setState((current) => current === 'playing' ? 'idle' : current)
  }

  function stop() {
    stopFiller()
    request.current?.abort()
    request.current = null
    audio.current?.pause()
    if (audio.current) audio.current.currentTime = 0
    setState('idle')
  }

  async function speakFiller(signal: AbortSignal) {
    if (!enabledRef.current || signal.aborted || !fillerAudio.current) return
    stopFiller()
    setFillerError('')
    const controller = new AbortController()
    fillerRequest.current = controller
    const abort = () => controller.abort()
    signal.addEventListener('abort', abort, { once: true })
    if (signal.aborted) abort()
    try {
      const response = await fetch('/api/speech/filler', { signal: controller.signal })
      if (!response.ok) {
        const result = await response.json().catch(() => null)
        throw new Error(result?.detail ?? '相づち音声を取得できませんでした。')
      }
      const blob = await response.blob()
      if (controller.signal.aborted || !fillerAudio.current) return
      const player = fillerAudio.current
      fillerUrl.current = URL.createObjectURL(blob)
      player.src = fillerUrl.current
      const playbackEnd = waitForPlaybackEnd(player, controller.signal)
      try {
        await player.play()
      } catch (reason) {
        playbackEnd.cancel()
        throw reason
      }
      if (controller.signal.aborted) return
      setState('playing')
      if (!await playbackEnd.promise && !controller.signal.aborted) {
        throw new Error('相づち音声を再生できませんでした。')
      }
    } catch (reason) {
      if (!controller.signal.aborted) {
        setFillerError(reason instanceof DOMException && reason.name === 'NotAllowedError'
          ? '相づち音声を再生できませんでした。画面を操作してからお試しください。'
          : reason instanceof Error ? reason.message : '相づち音声を再生できませんでした。')
      }
    } finally {
      signal.removeEventListener('abort', abort)
      if (fillerRequest.current === controller) stopFiller()
    }
  }

  function toggle() {
    const next = !enabled
    localStorage.setItem('norn.speechEnabled', next ? '1' : '0')
    enabledRef.current = next
    setEnabled(next)
    if (!next) { stop(); setFillerError('') }
  }

  async function play() {
    if (!audio.current?.src) return false
    try {
      await audio.current.play()
      setState('playing')
      setError('')
      return true
    } catch (reason) {
      setState(reason instanceof DOMException && reason.name === 'NotAllowedError' ? 'blocked' : 'failed')
      setError('再生ボタンを押して音声を再生してください。')
      return false
    }
  }

  async function speak(text: string): Promise<SpeechTiming | null> {
    stop()
    setError('')
    if (audio.current) audio.current.removeAttribute('src')
    if (url.current) URL.revokeObjectURL(url.current)
    url.current = null
    setHasAudio(false)
    if (!enabledRef.current) return null
    const controller = new AbortController()
    request.current = controller
    setState('loading')
    const ttsStartedAt = performance.now()
    try {
      const deadline = Date.now() + 15 * 60 * 1000
      while (true) {
        const statusResponse = await fetch('/api/speech/status', { signal: controller.signal })
        if (!statusResponse.ok) throw new Error('音声サービスに接続できません。')
        const status = await statusResponse.json() as { state: string; error?: string }
        if (status.state === 'ready') break
        if (status.state !== 'loading' || Date.now() > deadline) {
          throw new Error(status.error ?? '音声サービスを利用できません。')
        }
        await new Promise<void>((resolve, reject) => {
          const abort = () => { window.clearTimeout(timer); reject(new DOMException('Aborted', 'AbortError')) }
          const timer = window.setTimeout(() => {
            controller.signal.removeEventListener('abort', abort)
            resolve()
          }, 1500)
          controller.signal.addEventListener('abort', abort, { once: true })
          if (controller.signal.aborted) abort()
        })
      }
      setState('generating')
      const response = await fetch('/api/speech', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text }), signal: controller.signal,
      })
      if (!response.ok) {
        const result = await response.json().catch(() => null)
        throw new Error(result?.detail ?? '音声生成に失敗しました。')
      }
      const blob = await response.blob()
      if (controller.signal.aborted || !audio.current) return null
      url.current = URL.createObjectURL(blob)
      audio.current.src = url.current
      setHasAudio(true)
      const player = audio.current
      const playbackEnd = waitForPlaybackEnd(player, controller.signal)
      const playbackStartedAt = performance.now()
      if (!await play()) {
        playbackEnd.cancel()
        return null
      }
      if (!await playbackEnd.promise) return null
      return {
        ttsMs: playbackStartedAt - ttsStartedAt,
        playbackMs: performance.now() - playbackStartedAt,
      }
    } catch (reason) {
      if (controller.signal.aborted) return null
      setState('failed')
      setError(reason instanceof Error ? reason.message : '音声生成に失敗しました。')
      return null
    }
  }

  return { enabled, state, error, fillerError, hasAudio, toggle, stop, stopFiller, speakFiller, play, speak }
}