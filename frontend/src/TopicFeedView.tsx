import { useEffect, useState, type FormEvent } from 'react'
import { AudioLines, CircleAlert, Trash2 } from 'lucide-react'

type TopicJob = {
  id: string
  time: string
  weekdays: number[]
  last_status: string | null
  last_error: string | null
}
type TopicItem = {
  id: number
  genre: string
  content: string
  created_at: string
  sources: { url: string; title: string }[]
}
type TopicPage = { items: TopicItem[]; next_before: number | null }
type TopicInterest = { topic: string; enabled: boolean }

const days = ['月', '火', '水', '木', '金', '土', '日']

function scheduleLabel(job: TopicJob) {
  return `${job.weekdays.length ? job.weekdays.map((day) => days[day]).join('・') + '曜日' : '毎日'} ${job.time}`
}

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init)
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(typeof body?.detail === 'string' ? body.detail : `リクエストに失敗しました (${response.status})`)
  }
  if (response.status === 204) return undefined as T
  return response.json() as Promise<T>
}

export default function TopicFeedView() {
  const [jobs, setJobs] = useState<TopicJob[]>([])
  const [interests, setInterests] = useState<TopicInterest[]>([])
  const [items, setItems] = useState<TopicItem[]>([])
  const [before, setBefore] = useState<number | null>(null)
  const [newTopic, setNewTopic] = useState('')
  const [time, setTime] = useState('12:00')
  const [repeat, setRepeat] = useState<'daily' | 'weekly'>('daily')
  const [weekdays, setWeekdays] = useState<number[]>([])
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [loading, setLoading] = useState(true)

  async function refresh() {
    const [newJobs, page, newInterests] = await Promise.all([
      request<TopicJob[]>('/api/topic-jobs'),
      request<TopicPage>('/api/topic-feed'),
      request<TopicInterest[]>('/api/topic-interests'),
    ])
    setJobs(newJobs)
    setInterests(newInterests)
    setItems(page.items)
    setBefore(page.next_before)
  }

  useEffect(() => {
    let active = true
    void Promise.all([
      request<TopicJob[]>('/api/topic-jobs'),
      request<TopicPage>('/api/topic-feed'),
      request<TopicInterest[]>('/api/topic-interests'),
    ]).then(([newJobs, page, newInterests]) => {
      if (!active) return
      setJobs(newJobs)
      setInterests(newInterests)
      setItems(page.items)
      setBefore(page.next_before)
    }).catch((reason: unknown) => {
      if (active) setError(reason instanceof Error ? reason.message : '読み込みに失敗しました。')
    }).finally(() => {
      if (active) setLoading(false)
    })
    return () => { active = false }
  }, [])

  async function create(event: FormEvent) {
    event.preventDefault()
    if (repeat === 'weekly' && weekdays.length === 0) {
      setError('曜日を一つ以上選んでください。')
      return
    }
    setBusy(true)
    setError('')
    try {
      await request<TopicJob>('/api/topic-jobs', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ time, weekdays: repeat === 'daily' ? [] : weekdays }),
      })
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '登録に失敗しました。')
    } finally {
      setBusy(false)
    }
  }

  async function remove(job: TopicJob) {
    if (!window.confirm(`${scheduleLabel(job)}の話題紹介を削除しますか？`)) return
    setBusy(true)
    setError('')
    try {
      await request<void>(`/api/topic-jobs/${encodeURIComponent(job.id)}`, { method: 'DELETE' })
      await refresh()
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '削除に失敗しました。')
    } finally {
      setBusy(false)
    }
  }

  async function loadOlder() {
    if (before === null) return
    setBusy(true)
    setError('')
    try {
      const page = await request<TopicPage>(`/api/topic-feed?before=${before}`)
      setItems((current) => [...current, ...page.items])
      setBefore(page.next_before)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '過去のフィードを読み込めませんでした。')
    } finally {
      setBusy(false)
    }
  }

  async function setInterest(topic: string, enabled: boolean): Promise<boolean> {
    setBusy(true)
    setError('')
    try {
      const updated = await request<TopicInterest>('/api/topic-interests', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ topic, enabled }),
      })
      setInterests((current) => current.some((item) => item.topic === updated.topic)
        ? current.map((item) => item.topic === updated.topic ? updated : item)
        : [...current, updated])
      return true
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'トピックを変更できませんでした。')
      return false
    } finally {
      setBusy(false)
    }
  }

  async function addInterest(event: FormEvent) {
    event.preventDefault()
    if (await setInterest(newTopic, true)) setNewTopic('')
  }

  return <section className="conversation-stage topic-stage" aria-label="話題フィード">
    <div className="task-toolbar">
      <div><div className="eyebrow">TOPIC FEED</div><h2>話題フィード</h2><p>登録した公開トピックから、検索結果に基づく話題を紹介します。</p></div>
      <button className="dialog-close" type="button" disabled={busy} onClick={() => {
        setBusy(true); setError('')
        void refresh().catch((reason: unknown) => setError(reason instanceof Error ? reason.message : '読み込みに失敗しました。')).finally(() => setBusy(false))
      }}>更新</button>
    </div>
    {error && <div className="error-banner task-error" role="alert"><CircleAlert size={15} /><span>{error}</span></div>}
    <details className="topic-schedules">
      <summary>紹介するトピックの設定（{interests.filter((item) => item.enabled).length}件）</summary>
      <p>トピックを追加・選択してください。記憶から見つかったトピックも自動追加されます。検索時にトピック名を検索サービスへ送信します。</p>
      <form className="topic-form" onSubmit={(event) => void addInterest(event)}>
        <label>トピック <input required maxLength={100} value={newTopic} onChange={(event) => setNewTopic(event.target.value)} /></label>
        <button className="dialog-close" type="submit" disabled={busy}>追加</button>
      </form>
      <div className="topic-interest-list">{interests.map((item) => <label key={item.topic}>
        <input type="checkbox" checked={item.enabled} disabled={busy} onChange={(event) => void setInterest(item.topic, event.target.checked)} />{item.topic}
      </label>)}</div>
    </details>
    <details className="topic-schedules">
      <summary>定期紹介の設定</summary>
      <p>日本時間。NORNやPCの停止中に逃した回は実行しません。</p>
      {jobs.map((job) => <div className="topic-job" key={job.id}>
        <div><strong>{job.time}</strong> {job.weekdays.length ? job.weekdays.map((day) => days[day]).join('・') + '曜日' : '毎日'}
          {job.last_status === 'failed' && <p role="status">前回の処理に失敗: {job.last_error}</p>}
        </div>
        <button className="calendar-icon-button danger" type="button" disabled={busy} onClick={() => void remove(job)} aria-label={`${scheduleLabel(job)}の定期紹介を削除`}><Trash2 size={15} /></button>
      </div>)}
      <form className="topic-form" onSubmit={(event) => void create(event)}>
        <label>時刻 <input required type="time" value={time} onChange={(event) => setTime(event.target.value)} /></label>
        <label>繰り返し <select value={repeat} onChange={(event) => setRepeat(event.target.value === 'weekly' ? 'weekly' : 'daily')}><option value="daily">毎日</option><option value="weekly">曜日指定</option></select></label>
        {repeat === 'weekly' && <fieldset><legend>曜日</legend>{days.map((day, index) => <label key={day}><input type="checkbox" checked={weekdays.includes(index)} onChange={(event) => setWeekdays((current) => event.target.checked ? [...current, index] : current.filter((value) => value !== index))} />{day}</label>)}</fieldset>}
        <button className="dialog-close" type="submit" disabled={busy}>登録</button>
      </form>
    </details>
    {loading ? <p>読み込み中…</p> : items.length === 0 ? <p className="task-empty-state">話題はまだありません。</p> : <div className="message-list">
      {items.map((item) => <article className="message-row assistant" key={item.id}>
        <div className="message-avatar" aria-hidden="true"><AudioLines size={16} /></div>
        <div className="message-body">
          <div className="message-label">NORN / {item.genre}<time>{new Intl.DateTimeFormat('ja-JP', { timeZone: 'Asia/Tokyo', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' }).format(new Date(item.created_at))}</time></div>
          <p>{item.content}</p>
          {item.sources.length > 0 && <div className="search-sources"><span>参考リンク</span>{item.sources.map((source) => <a key={source.url} href={source.url} target="_blank" rel="noopener noreferrer">{source.title || source.url}</a>)}</div>}
        </div>
      </article>)}
      {before !== null && <button className="older-messages" type="button" disabled={busy} onClick={() => void loadOlder()}>{busy ? '読み込み中…' : '過去の話題を読み込む'}</button>}
    </div>}
  </section>
}
