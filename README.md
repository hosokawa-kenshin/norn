# NORN

## NORNとは

NORNは、音声による自然な対話を中心に設計された、個人向けAIアシスタントです。
ユーザーの呼びかけに応じて会話するだけでなく、タスク・スケジュール・目標・長期記憶を統合し、日常生活や作業をサポートします。
音声認識・音声合成をローカル環境で動作させ、ハンズフリーでの会話やWindowsデスクトップへの常駐にも対応しています。
単なる音声操作ツールではなく、日常的に会話しながら使えるパーソナルAIを目指しています。

## 主な機能

### 音声対話
- ローカル音声認識（faster-whisper）
- ローカル音声合成（Style-Bert-VITS2）
- AIの返答音声の自動再生
- ウェイクワードによるハンズフリー起動
- 音声プロフィールによる呼びかけ検出
- 音声・テキスト両方での会話

### AIアシスタント
- 会話内容に基づくタスクの自動登録
- タスク・プロジェクト・長期目標の管理
- 会話内容の長期記憶と活用
- スケジュールの確認・調整
- GeminiなどのLLMとの連携

### Google Calendar連携
- Google OAuth 2.0によるアカウント連携
- 同期先カレンダーの選択
- Google Calendarとの双方向同期
- 5分ごとの差分同期
- 繰り返し予定への対応
- 予定の競合検出・解決

### Windowsデスクトップ
- Windowsデスクトップアプリ
- システムトレイへの常駐
- ログイン時の自動起動
- バックグラウンドでのハンズフリー待機

## 必要環境

- Python 3.12推奨（3.10以上）
- Node.js 22以上
- OpenAI互換APIに対応したLLM接続先
  - Geminiなどの外部API
  - OllamaなどのローカルLLM

## 導入方法

### 1. リポジトリを取得

```bash
git clone git@github.com:hosokawa-kenshin/norn.git
cd norn
```

### 2. バックエンドのセットアップ

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r backend/requirements.txt
cp .env.example .env
```

### 3. フロントエンドのセットアップ

```bash
cd frontend
npm install
cd ..
```

### 4. LLMの設定

`.env`を編集します。

```dotenv
LLM_BASE_URL=https://api.openai.com/v1
LLM_API_KEY=your-api-key
LLM_MODEL=your-model-name
```

利用するLLMのAPI仕様に合わせて接続先を設定してください。

#### インターネット検索

必要時にTavilyで検索し、回答に参考リンクを表示できます。[Tavily](https://app.tavily.com)の無料ResearcherプランでAPIキーを取得し、従量課金を無効にした上で`.env`に`TAVILY_API_KEY`を設定してください。キーは共有・Git登録しないでください。

検索前にプランと利用状況を確認し、無料プラン・無料枠を確認できない場合や無料枠を使い切った場合は検索を停止します。従量課金の無効状態はAPIから確認できない場合があるため、管理画面で無効に保ってください。後から有効になる場合や他の利用と競合する場合、課金を完全には防げません。検索語はTavilyへ送信されます。Tavilyの料金・条件は変更されることがあるため、利用前に公式情報を確認してください。LLMの利用料金は別です。

### 5. 起動

```bash
bash start.sh
```

表示されたURLをブラウザで開き、マイクの使用を許可してください。
初回の音声認識時にはfaster-whisperのモデルがダウンロードされます。

### ハンズフリーのGPU音声認識

NVIDIA GPUと互換ドライバーがあるx86-64のLinux・WSL環境では、通常のバックエンドセットアップで、ハンズフリー発話中のGPU分割認識を利用できます。必要なCUDA 12用cuBLASはバックエンドの依存関係に含まれ、PyTorchのcuDNNを共有します。手動録音の認識設定は変更しません。

ハンズフリー開始時にGPUモデルを準備します。認識はローカルで行い、発話終了後に連結した結果を会話に送信します。分割による誤認識が起こり得るため、特に時刻や予定の内容には注意してください。GPUがない場合や対象外の環境では従来の一括認識を使います。GPUのライブラリ不足や初期化に失敗した場合はエラーを表示します。

## 会話履歴

会話は再起動後も一つのスレッドで続きます。以前の複数の会話も削除せず日時順に表示し、古い履歴は「過去の会話を読み込む」から確認できます。LLMには統合履歴の直近20件と長期記憶の要約を渡します。

## キャラクター設定

名前・性格・話し方は`characters/active.json`で設定します。各項目を文字列としたJSONオブジェクトを編集してください。`NORN_CHARACTER_PATH`で別ファイルを指定することもできます。会話や予定通知の生成時に読み直され、過去の会話・記憶と口調や人物像が異なる場合は現在の設定を優先するようLLMに指示します。過去の履歴は削除されません。LLMの口調は生成結果によって変動し、一部の操作結果には定型文を使用します。相づちのフレーズと音声はキャラクター設定とは別に管理します。キャラクターファイルはGit管理外です。

## バックエンドの開発

ファイルごとの役割と処理の流れは[バックエンドのコード地図](backend/NORN_CODE_MAP.md)を参照してください。テストと音声遅延の分析は、リポジトリのルートから実行します。

```bash
.venv/bin/python -m pytest backend/tests
.venv/bin/python -m backend.tools.analyze_voice_latency
```

## 長期記憶

長期記憶の要約は `data/memory/MEMORY.md`、会話から抽出した日々の要点は `data/memory/YYYY-MM-DD.md` に保存されます。通常の会話では要約だけを読み、日次ノートは検索や整理の際に参照します。ファイルは手動で確認・編集できます。

要約は見出しと箇条書きで整理し、各項目には原則として1つの事実を記載します。ID・出典・日時は同じディレクトリ内の別ファイルに保存します。手編集で元の項目との対応が不明になった場合、編集後の項目には新しいIDが付与され、以前の出典は引き継がれません。従来の埋め込み管理情報も起動時に分離します。

今回の既存要約の整理前の詳細は、整理日の日次ノートに残しています。ノートの日付は整理日であり、出来事の日付は各項目を参照してください。日次ノートに追記した際の統合は、処理済みの項目を除いて行います。

起動時と以後1時間ごとに、未処理の会話を日次ノートに抽出し、設定済みのLLMで要約に統合します。外部LLMを使用する場合、整理に必要な会話や記憶が送信されます。既存のSQLite内の長期記憶は起動時に移行し、移行を確認した後に記憶関連テーブルのみ削除します。

記憶の削除は要約にのみ適用され、日次ノートは残ります。そのため後の検索や整理で再び現れることがあります。`NORN_DATA_DIR` を変更した場合は、そのディレクトリ配下の `memory/` を使用します。記憶ファイルは個人情報として扱ってください。

## 音声合成（TTS）の設定

NORNはStyle-Bert-VITS2を利用した日本語音声合成に対応しています。
TTSは任意機能です。無効の場合でもテキストによる会話や音声入力は利用できます。

### 1. 音声モデルの準備

音声モデルは `.safetensors` または `.pth` 形式に対応しています。
モデルに対応する `config.json` と `style_vectors.npy` も用意してください。
日本語BERTモデルとトークナイザーも用意し、音声モデルとともにNORN内の `models/` に配置できます。モデル類はGit管理対象外です。

音声ワーカーにはバックエンドと同じPython環境と依存関係を使用します。CUDAを使用する場合は、GPUとドライバーに対応したPyTorchを用意してください。実行時はモデルの自動ダウンロードを行いません。

### 2. `.env`の設定

```dotenv
NORN_TTS_ENABLED=1

NORN_TTS_MODEL=/path/to/voice/model.safetensors
NORN_TTS_BERT_MODEL=/path/to/japanese-bert

NORN_TTS_DEVICE=auto
NORN_TTS_SPEAKER_ID=0
NORN_TTS_STYLE=Neutral
```

主な設定項目：

| 変数 | 説明 |
|---|---|
| `NORN_TTS_ENABLED` | TTSの有効・無効 |
| `NORN_TTS_MODEL` | 使用する音声モデル |
| `NORN_TTS_PYTHON` | 音声ワーカー用Pythonの上書き（省略時はバックエンドと同じ） |
| `NORN_TTS_BERT_MODEL` | 日本語BERTモデルとトークナイザーのディレクトリ |
| `NORN_TTS_DEVICE` | 推論デバイス（auto / cpu / cuda） |
| `NORN_TTS_SPEAKER_ID` | 使用する話者ID |
| `NORN_TTS_STYLE` | 使用する音声スタイル |

必要に応じて、Python実行環境やBERT、設定ファイルなどのパスも個別に指定できます。詳細は `.env.example` を参照してください。

### 3. 起動

設定を保存してNORNを再起動します。
モデルの読み込みとウォームアップが完了すると、AIの返答が音声で自動再生されます。
音声合成に失敗した場合もテキストでの会話は継続できます。

ハンズフリーの発言後に再生する相づちは、TTS設定後にリポジトリのルートで次のコマンドを実行して事前生成します。モデルの読み込みに時間がかかります。実行中のNORNとは別の音声ワーカーを起動するため、GPUメモリを確保できる状態で実行してください。

```bash
.venv/bin/python -m backend.tools.prepare_fillers
```

音声は`NORN_DATA_DIR`（既定は`data/`）の`speech-fillers/`に保存されます。Gitに含めないでください。モデル、設定、話者、スタイル、相づちのフレーズを変更した場合はNORNを再起動し、コマンドを再実行してください。準備されていない場合は画面にエラーが表示されますが、会話自体は継続します。

## Google Calendarの初期設定

1. [Google Cloud Console](https://console.cloud.google.com/)でプロジェクトを作成
2. Google Calendar APIを有効化
3. OAuth同意画面を設定
4. Desktop app形式のOAuthクライアントを作成
5. `.env`に認証情報を設定

```dotenv
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
```

6. NORNの設定画面からGoogle Calendarに接続
7. 同期先のカレンダーを選択

## Windowsデスクトップ版

Windows上で常駐アプリとして利用する場合は、WSL2上のNORNバックエンドとWindowsデスクトップアプリを組み合わせて動作させます。

初回セットアップはWindowsのPowerShellで実行します。

```powershell
pwsh -NoProfile -ExecutionPolicy Bypass -File "\\wsl.localhost\Ubuntu-22.04\home\hosokawa\voice_project\norn\desktop\install.ps1"
```

セットアップ後はスタートメニューから起動できます。
ソースを変更した場合は、トレイメニューの「終了」でNORNを終了し、`desktop/rebuild.ps1` を実行してWindows版の画面を再配布してから起動してください。単に再起動するだけでは配布済みの画面は更新されません。