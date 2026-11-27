# NORN コード地図

_対象：Google Drive フォルダ内のバックエンド一式（Python 30ファイル、約8,300行＋テスト約4,700行）_
_目的：新機能を足すとき・壊れたとき・AIに修正を頼むときに「どこを見ればいいか」が分かるようにする_

---

## 1. このプログラムは何か

FastAPI 製のローカル AI アシスタント「NORN」のバックエンド。

- 頭脳は外部 LLM（OpenAI 互換 API、`.env` の `LLM_BASE_URL` / `LLM_MODEL` で指定。今は Gemini 前提の痕跡あり）
- 仕事の範囲は **予定・タスク・ルーティン・記憶・目標** の管理＋音声入出力
- データは全部 SQLite 1ファイル（`data/norn.sqlite3`）に保存
- フロントエンドは別リポジトリ（このフォルダには無い）。`127.0.0.1` 上で動く前提

## 2. 全体像（層で見る）

```
[フロントエンド（別置き）]
        │ HTTP / WebSocket
        ▼
[入口]  app.py ── 各モジュールの router を束ねるだけ
        │
        ├─[会話の司令塔] chat.py ── LLMを呼び、ツールを回す
        │        │ import
        │        ▼
        │   [ツール群] events / tasks / memory / planning / routines
        │              routine_planning / reminders / schedule_actions
        │              execution_tools
        │        │ import
        │        ▼
        ├─[ドメイン本体] 各モジュールが「API」と「DB操作」を両方持つ
        │
        ├─[外部連携] google_calendar.py（同期ワーカーが常駐）
        │
        ├─[音声] voice.py(STT) / tts.py＋tts_worker.py(TTS) / wake.py(ウェイクワード)
        │
        ▼
[基盤]  database.py（全テーブル定義＋接続） / settings.py（環境変数）
        │
        ▼
   SQLite (norn.sqlite3)
```

**依存の中心は2つだけ覚えればいい：**

- `database.py` … ほぼ全モジュールが import する。テーブル定義はここにしかない
- `chat.py` … ツール群を全部 import する司令塔。逆にツール側は chat を import しない（schedule_actions などが llm を直接叩く例外あり）

## 3. 起動の流れ

| ファイル | 役割 |
|---|---|
| `desktop_service.py` | デスクトップ版の起動器。空きポートに uvicorn を立て、フロントに URL を知らせる |
| `app.py` | FastAPI 本体。起動時に DB 初期化 → TTS サービス開始 → Google カレンダー同期ワーカー開始。`/api/status` だけ自前で持ち、残りは各 router を include |
| `settings.py` | 環境変数の集約。全モジュールがここ経由で設定を読む。LLM接続先・DBパス・キャラ設定パス・Google認証情報など |

## 4. モジュール地図

### 4-1. 会話・LLM

| ファイル | 行数 | 中身 |
|---|---|---|
| `chat.py` | 1,021 | **最重要＆最難関**。下記に内部地図あり |
| `llm_limits.py` | 49 | LLM が 429 を返したら全体をクールダウンで止める係 |

**chat.py の内部地図**（上から順に）：

| 行あたり | ブロック | 役割 |
|---|---|---|
| 36–128 | LLM 呼び出し基盤＋記憶ポリシー文 | `post_llm_request` と、記憶に保存してよい/いけない情報の規則文 |
| 130–470 | 自動タスク意図の抽出 | ユーザーの発言から「タスク化すべきもの」を先回りで判定し、裏で登録する仕掛け（`prepare_automatic_tasks`、`allocate_automatic_task`） |
| 473–503 | `build_system_prompt` | キャラ設定 `characters/active.json` ＋機能規則を合成してシステムプロンプトを作る |
| 504–564 | `generate_action_reply` | ツール実行結果をもとに返答文を作る。DBの実状態と返答が食い違ったら1回だけ作り直す |
| 565–772 | `generate_llm_reply` | **ツール実行ループ本体**。最大8回転。重複した変更ツールの再実行ガード付き |
| 773–918 | 記憶の自動抽出 | 会話後に未処理メッセージを拾い、LLMに記憶候補を抽出させる（`extract_due_memories`） |
| 918–1,021 | 会話 API | `GET /api/conversations`、`POST /api/chat` など |

ツール定義の出どころ（chat が束ねる9系統）：

- 予定 … `events.py` の `SCHEDULE_TOOLS`
- タスク … `tasks.py` の `TASK_TOOLS`
- 記憶 … `memory.py` の `MEMORY_TOOLS`
- 目標/プロジェクト … `planning.py` の `GOAL_PROJECT_TOOLS`
- リマインド … `reminders.py` の `REMINDER_TOOLS`（実体は予定延長のみ）
- 一括スケジュール … `schedule_actions.py` の `BATCH_TOOLS`
- ルーティン … `routines.py` の `ROUTINE_TOOLS`
- ルーティン計画 … `routine_planning.py` の `ROUTINE_PLAN_TOOLS`
- 実績記録 … `execution_tools.py` の `EXECUTION_TOOLS`

※発言内容が予定・タスク系と判定されたターンは、渡すツールが読み取り＋スケジュール系だけに絞られる（chat.py 605行目あたり）。

### 4-2. ドメイン本体（API＋DB操作が同居）

| ファイル | 行数 | 担当 |
|---|---|---|
| `events.py` | 488 | 予定（ローカルDB上のイベント）の CRUD とツール定義 |
| `tasks.py` | 1,419 | **最大ファイル**。タスク、依存関係、作業枠（allocation）、空き枠計算、配置プランまで全部 |
| `planning.py` | 587 | 目標（goals）とプロジェクト。期限が来た目標の見直しを会話に差し込む係もここ |
| `routines.py` | 517 | ルーティンの定義と計画（plans） |
| `routine_planning.py` | 378 | ルーティンの実施枠（occurrences）を空き時間に自動配置する計算 |
| `schedule_actions.py` | 334 | 複数の予定変更を一括適用するバッチ処理＋**返答が実状態と一致するか検証**する係 |
| `reminders.py` | 333 | 予定の開始/終了に合わせた通知文の生成（フロントのポーリングで取得）と、予定の延長処理 |
| `execution.py` | 156 | 作業実績ログの API |
| `execution_tools.py` | 242 | 「終わった/できなかった」報告を実績に結びつけるツール |
| `work_sessions.py` | 219 | 作業セッションの開始/終了と、期間内の実績サマリー |
| `work_calendar.py` | 166 | 勤務カレンダー（就業日・就業時間と例外日）。空き枠計算の土台 |
| `google_calendar.py` | 644 | Google カレンダーとの双方向同期。OAuth、5分ごとの同期ワーカー、競合の記録と解決 API |

### 4-3. 記憶

| ファイル | 役割 |
|---|---|
| `memory.py` | 記憶の保存・検索・削除。検索は fastembed のローカル埋め込み＋コサイン類似度とキーワードの併用。**機微情報は保存しないフィルタ**（`SENSITIVE_MEMORY_PATTERN`）付き |
| `memory_eval.py` | 記憶検索のしきい値を評価する単体スクリプト（API ではない） |

### 4-4. 音声

| ファイル | 役割 |
|---|---|
| `voice.py` | 音声→文字（faster-whisper）。`POST /api/transcribe` |
| `tts.py` | 文字→音声の窓口。実体は別プロセスの `tts_worker.py`（Style-BERT-VITS2）を子プロセスとして管理 |
| `wake.py` | ウェイクワード検出。WebSocket `/api/wake/listen` で音声フレームを受ける |
| `personal_wake.py` | 自分の声の特徴で判定する個人ウェイク検出 |
| `wake_calibration.py` | ウェイク判定の調整用スクリプト |
| `voice_metrics.py` / `analyze_voice_latency.py` | 音声の遅延計測と分析 |
| `setup_voice_models.py` | 音声モデルの初期セットアップ |

### 4-5. テスト

| ファイル | 役割 |
|---|---|
| `test_app.py` | **4,662行・175テスト**。バックエンド全体の回帰テストが1ファイルに集約 |
| `test_voice_metrics.py` | 音声計測のテスト |

## 5. 主要フロー（処理の通り道）

### ① チャット1往復

```
POST /api/chat (chat.py)
  → 履歴取得（直近20件、database.get_conversation_messages）
  → 目標レビューの差し込み（planning、期限到来分）
  → 自動タスク意図の抽出（LLM 1回）
  → ツール実行ループ（最大8回、LLM＋各ツールモジュール）
  → 返答の整合性検証（schedule_actions.verify_schedule_reply 等）
  → 会話を DB に保存
  → 記憶の自動抽出（extract_due_memories、LLM 1回）
```

### ② 予定を変える場合の通り道

LLM → `schedule_actions.apply_schedule` → `events` / `tasks` の記録関数 → 最終競合チェック → 返答検証。**「保存した」と言う前に実状態で裏を取る**のがこのコードの流儀。

### ③ 記憶が効くまで

会話後の自動抽出 or LLM の `save_memory` ツール → `memory.save_memory_record`（機微フィルタ→埋め込み生成→保存）→ 次回以降、`search_memories` ツールで類似検索。

### ④ Google カレンダー同期

`app.py` 起動時に `sync_worker` が常駐し、5分ごとに双方向同期。ローカルとリモートが両方変わっていたら競合として記録され、`POST /api/google-calendar/conflicts/{event_id}/resolve` で解決する。

### ⑤ リマインド通知

サーバーから能動送信はしない。フロントが `POST /api/schedule-notices` を定期ポーリング → `reminders.claim_notices` が「いま通知すべき予定」を判定し、通知文を生成して返す。

### ⑥ 音声

マイク → `wake.py`（WebSocket、ウェイクワード検出）→ `voice.py`（Whisper で文字起こし）→ 通常のチャット → `tts.py` → `tts_worker.py`（音声合成）。

## 6. DB テーブル地図（全22テーブル、定義は database.py）

| 群 | テーブル |
|---|---|
| 会話 | `conversations`、`messages` |
| 記憶 | `memories`、`memory_embeddings`、`memory_extraction_state` |
| 予定 | `events` |
| Google連携 | `google_calendar_sync_state`、`google_calendar_preferences`、`google_calendar_oauth_states` |
| 目標 | `goals`、`projects` |
| タスク | `tasks`、`task_dependencies`、`task_allocations`、`task_occurrence_links` |
| 勤務 | `work_calendar_exceptions` |
| ルーティン | `routines`、`routine_plans`、`routine_occurrences` |
| 実績 | `execution_logs`、`work_sessions` |
| 通知 | `schedule_notices` |

## 7. API 早見表（全67ルート）

| 群 | 代表エンドポイント | 実装 |
|---|---|---|
| 状態 | `GET /api/status` | app.py |
| 会話 | `POST /api/chat`、会話・履歴の取得 | chat.py |
| 予定 | `/api/events` CRUD | events.py |
| タスク | `/api/tasks`、`/api/task-allocations`、空き枠・配置プラン取得 | tasks.py |
| 目標 | `/api/goals`、`/api/projects` | planning.py |
| ルーティン | `/api/routines`、`/api/routine-plans`、`/api/routine-occurrences` | routines.py、routine_planning.py |
| 実績 | `/api/execution-logs`、`/api/execution-summary`、`/api/work-sessions/*` | execution.py、work_sessions.py |
| 勤務 | `/api/work-calendar` | work_calendar.py |
| 記憶 | `/api/memories` | memory.py |
| 通知 | `POST /api/schedule-notices` | reminders.py |
| Google | `/api/google-calendar/*`（状態・認可・同期・競合解決） | google_calendar.py |
| 音声 | `/api/transcribe`、`/api/speech`、`/api/wake/*`、`/api/voice-metrics` | voice.py、tts.py、wake.py、voice_metrics.py |

## 8. 「○○したい」ときはどこを見る

| やりたいこと | 最初に開くファイル |
|---|---|
| 口調・人格を変えたい | `characters/active.json`（このフォルダ外）。無ければ chat.py の `DEFAULT_PERSONA` |
| 機能上の規則（システムプロンプト）を変えたい | chat.py の `SYSTEM_PROMPT` と `build_system_prompt` |
| LLM の接続先・モデルを変えたい | `.env`（`LLM_BASE_URL` / `LLM_API_KEY` / `LLM_MODEL`）、読み込みは settings.py |
| 新しいツールを LLM に使わせたい | 定義は担当モジュールの `*_TOOLS`、実行は `execute_*_tool`、登録は chat.py 605行目の束ね |
| 予定の仕様を変えたい | events.py（＋競合が絡むなら google_calendar.py） |
| タスクの割り当て計算を変えたい | tasks.py の allocation 系関数、勤務条件は work_calendar.py |
| ルーティンの自動配置を変えたい | routine_planning.py |
| 記憶の保存ルールを変えたい | memory.py のフィルタと chat.py 冒頭の記憶ポリシー文 |
| 通知の文面・タイミングを変えたい | reminders.py の `generate_notice_text` / `claim_notices` |
| テーブルを足したい | database.py の初期化処理（マイグレーションの前例もここ） |
| 音声まわりを変えたい | STT は voice.py、TTS は tts.py＋tts_worker.py、起動検出は wake.py |

## 9. おすすめの読書順序

1. `app.py`（82行）… 全体の入口。これで「部品の名前」が揃う
2. `settings.py`（42行）… 何が設定で変えられるか
3. `database.py` のテーブル定義だけ … データの形を先に掴む
4. `chat.py` の `generate_llm_reply` と `_handle_chat` … 司令塔の動き
5. 興味のあるドメインを1つ（例：`reminders.py` は333行で完結してて読みやすい）

## 10. 既知の弱点（地図上の「未整備区間」）

- LLM は単一接続先のみで、フォールバックなし。429 では全体が止まる（llm_limits.py）
- 会話履歴は直近20件のみで、要約圧縮がない
- トークン使用量の計測がない
- Web検索・メール・ファイル操作のツールがない（道具は予定/タスク/記憶/ルーティンのみ）
- 通知はフロントのポーリング依存で、アプリを閉じると届かない
- バックアップ/書き出し/取り消しの仕組みがない
- API に認証がない（127.0.0.1 前提）。Google のトークンは平文 JSON 保存
- README・.env.example が無く、この地図がその代替

## 11. 追補：cron（定期実行）機能の設計メモ

_未実装機能の追加設計。AIに実装を頼むときは、この節ごと渡せば前提が揃うように書いてある。_

### 11-1. 方針

- 新しい仕組みは作らない。**既存の2パターンを流用する**
  - 常駐ワーカーの型 … `google_calendar.py` の `sync_worker`（`while True` ＋ `asyncio.sleep` ＋例外をログして継続）。`app.py` の lifespan で `asyncio.create_task` して起動し、終了時に cancel する
  - 二重実行防止の型 … `reminders.py` の `claim_notices` と同じく、DBトランザクション内で「対象をclaimしてから処理する」
- cron式の解釈は自作しない。`croniter` を requirements.txt に追加して使う
- ジョブの結果は新規の通知経路を作らず、`schedule_notices` 経由でフロントのポーリングに乗せる。会話として残したい場合は `conversations` / `messages` にも書き込む

### 11-2. 追加するテーブル（database.py）

```sql
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    cron_expr TEXT NOT NULL,          -- 例 '30 22 * * *'
    kind TEXT NOT NULL,               -- 'llm' = LLMに頼む仕事 / 'call' = 決まった関数を呼ぶ
    payload TEXT NOT NULL,            -- llm: 指示文 / call: 関数識別子と引数のJSON
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at TEXT NOT NULL,        -- ISO 8601（Asia/Tokyo）
    last_run_at TEXT,
    last_status TEXT,                 -- 'ok' / 'error' / 'deferred' / 'skipped_overlap'
    last_result TEXT,
    claimed_at TEXT,                  -- claim中フラグ（クラッシュ時は次回起動で回収）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
```

### 11-3. 新規モジュール jobs.py（目安200行前後）

| 関数 | 役割 |
|---|---|
| `compute_next_run(cron_expr, after)` | croniter で次回実行時刻を計算する純関数 |
| `claim_due_jobs(now)` | 期限到来ジョブをトランザクション内で claim し、`next_run_at` を先に次々回へ進める（処理中に落ちても再実行が暴走しない） |
| `run_job(job)` | kind で分岐。`llm` は chat の処理をヘッドレス実行（下記 11-4）、`call` は登録済み関数のホワイトリストから呼ぶ |
| `finish_job(job, status, result)` | 結果を記録し、必要なら `schedule_notices` に通知を差し込む |
| `jobs_worker()` | 60秒ごとに起きて `claim_due_jobs` → 順次 `run_job`。`sync_worker` と同型 |
| router | `GET/POST /api/jobs`、`PATCH/DELETE /api/jobs/{id}`、`POST /api/jobs/{id}/run`（手動実行） |

`app.py` の lifespan に `jobs_worker` の create_task を1行追加（sync_worker の隣）。

### 11-4. LLMジョブの実行方法

- chat の `_handle_chat` を直接呼ばず、**「ジョブ専用の会話」を1本作って通常のチャット処理に流す**のが安全（履歴・記憶抽出・ツール検証が全部そのまま効く）
- ジョブの指示文は system ではなく user メッセージとして渡し、先頭に `[定期実行] ジョブ名` の印を付ける（会話一覧で見分けられるように）
- ツールは通常会話と同じ9系統を渡す。ただし削除系など破壊的操作は、ジョブ経由では結果を「提案」として通知に留める運用を推奨（承認フローが無いため）

### 11-5. 失敗と取りこぼしの扱い（必須仕様）

| ケース | 扱い |
|---|---|
| PCがスリープ/電源OFFで実行時刻を過ぎた | 起動直後のワーカー初回チェックで検知し、**1回だけ追いつき実行**する。複数回分はまとめ、古すぎるもの（例：24時間超）は `skipped_overlap` として記録のみ |
| LLM が 429（枠枯れ） | 失敗にせず `deferred` として30〜60分後に再試行。`llm_limits.py` のクールダウン明け時刻に合わせるのが理想 |
| ジョブ実行中にアプリ終了 | `claimed_at` が残ったジョブは次回起動時に回収し、未実行として扱う |
| 同じジョブの実行が重なった | claim の時点で `next_run_at` を進めているため重ならない。前回が実行中なら今回はスキップ |

### 11-6. LLMツール化（任意・第2段階）

- `JOB_TOOLS` を jobs.py に定義し、chat.py の束ね（605行目）に追加すると、「毎晩22:30に実績チェックして」と話しかけるだけでジョブが作れるようになる
- 作成・削除は確認なしで実行される既存流儀と揃えるが、削除だけは対象ジョブ名を返答に必ず含めること

### 11-7. 実装の順番とテスト

1. テーブル＋ `compute_next_run` ＋単体テスト（cron式→次回時刻の変換ケースを先に固める）
2. ワーカー＋ claim ＋ `call` 型ジョブ（LLMなしで骨格を動かす）
3. 通知への結果差し込み
4. `llm` 型ジョブ（チャット処理の流用）
5. API と、必要なら LLM ツール化

テストは `test_app.py` の流儀に合わせ、時刻を引数で差し替えられる設計にする（ワーカー本体に `datetime.now` を直書きしない。`claim_notices` が `now` を引数で受ける前例あり）。

### 11-8. サンプルジョブ

```json
{
  "name": "毎晩の実績チェック",
  "cron_expr": "30 22 * * *",
  "kind": "llm",
  "payload": "今日のルーティン実施予定と実績記録を確認して、未記録があれば声をかけて。終わっていれば短く労って。"
}
```

---
_作成：2026-11-24、Drive 上のコード実物を読んで作成。行数は作成時点のもの。_
_追補（11章）：2026-11-24 追加。_
