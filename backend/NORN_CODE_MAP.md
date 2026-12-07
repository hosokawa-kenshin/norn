# NORN バックエンドのコード地図

## どこから読むか

まず [main.py](./main.py) の `include_router` で担当機能を探します。会話とタスクは、HTTPの入口を `routes.py` / `task_routes.py` に分けています。ほかの機能では、各モジュールの `router` が入口です。

| 場所 | 担当 |
|---|---|
| [main.py](./main.py) / [desktop_service.py](./desktop_service.py) | FastAPIの組み立て・起動と終了。Windows版は後者から起動 |
| [core/](./core/) | [settings.py](./core/settings.py) が設定とパス、[database.py](./core/database.py) がSQLiteの接続・トランザクション・スキーマ管理 |
| [conversation/](./conversation/) | [routes.py](./conversation/routes.py) がHTTPの入口、[chat.py](./conversation/chat.py) が会話とツール実行の進行、[history.py](./conversation/history.py) が履歴の読み出し。キャラクター設定とシステムプロンプトは [prompts.py](./conversation/prompts.py)、自動タスク判定は [automatic_tasks.py](./conversation/automatic_tasks.py)、操作結果からの返答は [action_replies.py](./conversation/action_replies.py)。LLM待ち時間は [llm_client.py](./conversation/llm_client.py)、レート制限は [llm_limits.py](./conversation/llm_limits.py) |
| [memory/](./memory/) | [service.py](./memory/service.py) が記憶の登録・検索、[storage.py](./memory/storage.py) がMarkdownと管理情報の読み書き、[consolidation.py](./memory/consolidation.py) が会話からの日次抽出と要約への統合 |
| [schedule/](./schedule/) | [events.py](./schedule/events.py) が予定の管理、[work_calendar.py](./schedule/work_calendar.py) が勤務時間と例外日、[reminders.py](./schedule/reminders.py) が通知と延長、[actions.py](./schedule/actions.py) が予定の一括変更と結果の検証 |
| [planning/](./planning/) | [task_routes.py](./planning/task_routes.py) がタスクAPI、[task_models.py](./planning/task_models.py) が入出力の検証、[tasks.py](./planning/tasks.py) がタスク・依存関係・作業枠の永続化、[task_allocation.py](./planning/task_allocation.py) が空き枠と配分案の計算、[task_tools.py](./planning/task_tools.py) がLLM向けのタスク操作。[goals.py](./planning/goals.py) は目標とプロジェクト、[routines.py](./planning/routines.py) はルーティン、[routine_planning.py](./planning/routine_planning.py) は実施枠の配置 |
| [activity/](./activity/) | [logs.py](./activity/logs.py) が実績記録、[sessions.py](./activity/sessions.py) が作業セッションと集計、[tools.py](./activity/tools.py) がLLM向けの実績操作 |
| [integrations/](./integrations/) | [google_calendar.py](./integrations/google_calendar.py) がGoogle OAuthと利用カレンダーの選択、[web_search.py](./integrations/web_search.py) がTavilyの利用状況確認と検索。[google_events.py](./schedule/google_events.py) がGoogle予定の直接読み書きと繰り返し予定の取得。旧同期は公開経路から切り離した |
| [voice/](./voice/) | [stt.py](./voice/stt.py) が文字起こし、[tts.py](./voice/tts.py) が合成サービスと [tts_worker.py](./voice/tts_worker.py) の子プロセス管理、[fillers.py](./voice/fillers.py) が事前生成する相づちのフレーズと音声キャッシュ、[wake.py](./voice/wake.py) がウェイクワードのAPI。個人プロファイルは [personal_wake.py](./voice/personal_wake.py)、録音の検証と変換は [calibration.py](./voice/calibration.py)、モデルの配置先は [wake_model.py](./voice/wake_model.py)、遅延の記録は [metrics.py](./voice/metrics.py) |
| [tools/](./tools/) / [tests/](./tests/) | 開発・保守用CLIとテスト。`tools/` はLLM用の機能群ではなく、人が実行するコマンド |

## 主な処理の流れ

- **会話:** `POST /api/chat` → 会話ルート → 会話サービス → 履歴と長期記憶を参照 → LLMと機能ツール → 会話をSQLiteへ保存。
- **キャラクター:** [prompts.py](./conversation/prompts.py) が会話・通知の生成時にキャラクターファイルを読む。既定は `characters/active.json` でGit管理外。話し方を変更しても、相づちや一部の操作結果の定型文は別管理。
- **タスクの時間配分:** タスクAPIまたは会話のタスクツール → 空き枠・配分を計算。保存を伴う操作はタスクの永続化処理が担当。
- **長期記憶:** バックグラウンド処理が会話から日次ノートを生成し、要点を `MEMORY.md` に統合する。通常の会話では要約を参照し、日次ノートは必要時に検索する。
- **音声遅延:** 計測値の記録は [metrics.py](./voice/metrics.py)、記録済みCSVの集計は [analyze_voice_latency.py](./tools/analyze_voice_latency.py)。この2つは別の責務で、集計CLIはサーバーから呼ばれない。

## ローカルコマンド

リポジトリのルートから、NORNと同じ仮想環境で実行します。

```bash
.venv/bin/python -m pytest backend/tests
.venv/bin/python -m backend.tools.analyze_voice_latency
.venv/bin/python -m backend.tools.setup_voice_models
.venv/bin/python -m backend.tools.prepare_fillers
.venv/bin/python -m backend.tools.wake_calibration --self-test
.venv/bin/python -m backend.tools.memory_eval
```

## 追補：cron（定期実行）機能の設計メモ（未実装）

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
