# Distributed-TTS-Bot

<div align="center">

[![GitHub Release](https://img.shields.io/github/v/release/Maximilian2022/Distributed-TTS-Bot)](https://github.com/Maximilian2022/Distributed-TTS-Bot/releases)
[![Docker Pulls](https://img.shields.io/docker/pulls/madpiero/ttsbot)](https://hub.docker.com/r/madpiero/ttsbot)
![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)
![Python](https://img.shields.io/badge/Python-3.15-blue.svg)
![Docker](https://img.shields.io/badge/Docker-Ready-2496ED.svg)
![Discord](https://img.shields.io/badge/Discord-discord.py-5865F2.svg)

**分散コンピュート・ボイスクローン・リアルタイム音声認識に対応したセルフホスト Discord 読み上げ Bot**

[日本語ドキュメント](README.md) | [English Documentation](README.en.md) | [動作仕様詳細書 (MANUAL.md)](MANUAL.md)

</div>

---

## 📖 概要

**Distributed-TTS-Bot** は、テキストチャットを自然な日本語音声で読み上げる、セルフホスト型の Discord 音声合成（TTS）Bot です（Apache License 2.0）。

GPU や API キーを必要としない **Edge-TTS** / **Open JTalk** による単体構成から、**VOICEVOX**・**COEIROINK（MYCOEIROINK）**・**SHAREVOX** を束ねる分散ワーカー構成、**Modal** サーバーレス GPU 連携、**Irodori-TTS**（電子透かし付き）によるボイスクローン、**Hayamimi Live** 連携のリアルタイム音声認識・翻訳、防災速報配信、主系／副系の高可用性（HA）構成まで、用途に応じて段階的に拡張できます。

### 🧩 対応エンジン一覧

| カテゴリ | エンジン | 特徴・要件 |
| :--- | :--- | :--- |
| **API キー・GPU 不要** | **Edge-TTS** / **Open JTalk** | 導入直後から利用可能。ローカル・ワーカー遅延時のフォールバック先としても動作 |
| **ローカル・分散推論** | **VOICEVOX** / **COEIROINK (MYCOEIROINK)** / **SHAREVOX** | 公式話者およびカスタム話者に対応。RAMDisk 配置や複数ノードでの並列推論をサポート |
| **サーバーレス GPU** | **Modal**（`VOICEVOX` / `COEIROINK` / 任意 `SHAREVOX`） | アイドル時はスケールトゥゼロで待機。GPU Memory Snapshot・予算上限停止に対応 |
| **ボイスクローン** | **Irodori-TTS v5** + **SilentCipher** / **Chatterbox Multilingual** + **AudioSeal** | 同意制の音声収集・暗号化保存・電子透かし付与に対応。GTX 10 世代以降の対応 GPU（VRAM 6 GB 以上）と CPU（実験）は Irodori-TTS、それ以外の GPU は Chatterbox を自動選択 |
| **クラウド TTS API（任意）** | **Azure Cognitive Services Speech** / **Google Cloud Text-to-Speech** | 任意設定で多段フォールバック先として追加可能 |
| **音声認識・翻訳（STT）** | **Hayamimi Live**（`madpiero/hayamimi-cloud`） | リアルタイム字幕・多言語翻訳・ゲーム PC 連携・ボイスクローン語彙ガードに対応 |

```mermaid
graph TD
    User["Discord ユーザー (テキスト / 音声)"] --> Discord["Discord Gateway / VC"]
    Discord --> Bot["Distributed-TTS-Bot (Manager): ストリーミング再生 / 文分割 / 並列合成"]

    subgraph Pool["ワーカープール / 推論バックエンド"]
        LocalFast["軽量エンジン (Edge-TTS / Open JTalk)"]
        GPUWorker["分散 Worker (VOICEVOX / SHAREVOX / COEIROINK)"]
        WorkerVol["ボランティア Worker (WebSocket 接続)"]
        ModalGPU["Modal サーバーレス GPU (Scale-to-Zero)"]
        VoiceClone["VoiceClone (Irodori-TTS / Chatterbox)"]
        Cloud["クラウド TTS (Azure / GCP / Edge-TTS)"]
    end

    Bot --> LocalFast
    Bot --> GPUWorker
    Bot --> WorkerVol
    Bot --> ModalGPU
    Bot --> VoiceClone
    Bot -.-> Cloud

    LocalFast --> Stream["20ms Opus フレーム逐次再生"]
    GPUWorker --> Stream
    WorkerVol --> Stream
    ModalGPU --> Stream
    VoiceClone --> Stream
    Cloud --> Stream
    Stream --> Discord

    Discord -->|"VC 音声ストリーム"| STT["Hayamimi Live STT (文字起こし / 翻訳)"]
    STT --> Bot
```

> 📚 **システム設計・詳細仕様書**
> 内部アーキテクチャ、WebSocket 通信プロトコル、動的 Bot プール管理、データベース設計、HA 運用の詳細については、**[動作仕様詳細説明書 (MANUAL.md)](MANUAL.md)** を参照してください。

---

## ✨ 主な機能

### 1. 低遅延ストリーミング再生とプロソディ解析
- **ハイブリッド解析と文分割**: `google/mecari` と `SudachiPy` を組み合わせた解析により漢字表記と読みを両立し、アクセント句境界（`^`）を保ちながら分散推論向けに文を分割します（最大 30 文字目安）。
- **全体 1 回プロソディ解析と並列合成**: 分割送信時でも文全体で 1 回だけプロソディ解析（`/audio_query`・`/v1/estimate_prosody`）を行い、各ワーカーへスライス済みの抑揚情報と境界無音長を並列投入します。拍数不一致時は `mecari` 由来のカナ（`is_kana=true`）や `prosodyDetail` へフォールバックし、境界の違和感を抑えます（`prosody_kana_mode`: `fallback` / `always` / `off`）。
- **イントネーション署名付きキャッシュとプリウォーム**: 読み・アクセント核・F0 ピッチ軌跡・境界無音長をキャッシュキー署名に含め、文脈違いの誤ヒットを防ぎながら L1/L2 キャッシュと定型句プリウォームを活用します。
- **20ms Opus フレーム逐次再生**: 先頭チャンクの生成完了から順に再生を開始し、発話開始までの待ち時間を短縮します。

### 2. マイボイスクローン（Irodori-TTS / Chatterbox）
- **同意制の音声収集**: 事前同意のうえで VC 音声を自動収集するか、`/myvoice enroll` で定型台本を録音できます。自動収集はいつでも ON/OFF や撤回・データ削除が可能です。
- **語彙重複ガード付きサンプル結合**: Hayamimi Live 字幕が利用可能な場合、語彙の重複を避けながら多様な音声サンプル（2〜4 本 / 8〜15 秒）を自動結合します。最大 3 世代の候補を WebUI で比較・切替でき、手動結合にも対応しています。
- **暗号化・電子透かし・利用制御**: 参照音声と文字起こしはユーザー別鍵（`AES-256-GCM`）で暗号化保存し、生成音声には電子透かし（`SilentCipher` または `AudioSeal`）を付与します。既定は本人専用です。
- **共有**: 持ち主が選んだ相手だけが、その声を使えます。サーバー管理者が許可すると「サーバー全員」も選べます（既定 OFF）。共有された声は「◯◯さんの声」と表示し、読み上げの前に発言者の名前を既定の話者で読みます。通報機能もあります。
- **「笑」「w」の笑い声化**: Irodori-TTS エンジンでは、「笑」「w」「www」を本人の声の笑い声で読み上げます。自動収集で見つけた笑い声を手本に使い、`/myvoice laugh` でいつでも OFF にできます。
- **テンション設定**: Irodori-TTS エンジンでは、投稿の言葉や記号を手がかりに話し方を変えます。WebUI でマイボイスを選ぶと、「ハイテンション」「落ち着き」などに固定できます。
- **話し方の指定**: Irodori-TTS エンジンでは、「（小声）」「（叫び）」「（早口）」「（泣）」などを投稿に書くと、その部分の話し方が変わります（[書き方](MANUAL.md#384-笑い声テンション話し方の指定irodori-tts-のみ)）。
- **カスタム音声（既定 OFF）**: サーバー管理者が音声ファイルを登録すると、その声をサーバー内の話者として選べます。Bot 管理者が許可したときだけ使え、YouTube の動画から区間（20〜180 秒）を指定した取り込みと、別のサーバーへの 1 件ずつのコピーにも対応します。登録時に BGM・雑音を減らせます。声の本人の許可または利用権がある音声だけを登録してください。
- **推論エンジンの展開と非同期合成**: WebUI から `madpiero/ttsbot-voice-clone` を Worker へ展開できます（GPU 推奨。CPU 混在モードでは GPU のない Worker も CPU で動かせます。CPU は実験的な対応で、40 文字以内の文のみ担当します）。合成は通常キューを塞がない非同期処理として動作します。

### 3. 分散コンピュート & ボランティア Worker
- **アウトバウンド WebSocket 接続**: LAN 内の常時稼働 Docker Worker に加え、ルーターのポート開放を行わない WSS 接続のボランティア Worker が参加できます。
- **保有モデル別ルーティング**: 各ノードが保有している話者モデル（COEIROINK の MYCOEIROINK や公式話者）を自動検知し、対応ノードへリクエストを割り当てます。
- **低負荷運用オプション**: Windows 環境での低プロセスピリオティ実行、および無通信時のコンテナ自動停止に対応しています。

### 4. 4 段階 Tier ルーティング & 実測速度ルーティング
- **ハードウェア構成別 Tier**: GPU / CPU とストレージ（RAMDisk / SSD）の組み合わせから 4 段階で優先順位を管理します。WebUI の「システム統制 → Worker・負荷分散」からエンジン単位（VOICEVOX / COEIROINK / SHAREVOX 等）に並べ替え可能です。
  - Tier 1: GPU + RAMDisk
  - Tier 2: CPU + RAMDisk
  - Tier 3: GPU + SSD
  - Tier 4: CPU + SSD
- **実測速度による選択**: 同一文字数レンジにおける直近の実測合成時間（中央値）をもとにノードを選定し、履歴が不足する場合はハードウェアスコアへフォールバックします。

### 5. Modal サーバーレス GPU 連携
- **スケールトゥゼロ運用**: Modal アカウントと連携し、VOICEVOX / COEIROINK / 任意 SHAREVOX を GPU Memory Snapshot 対応コンテナとして自動デプロイできます。アイドル時はコンテナを停止して待機します。
- **コスト制御と運用機能**: 月額予算上限による自動停止（オートブレーカー）、Billing API との定期同期、一時 NVMe キャッシュ活用、メモリガード、アイドル時の自動更新機能を備えています。

### 6. リアルタイム音声認識（STT）・自動翻訳・防災速報
- **Hayamimi Live 連携（`/stt`）**: VC 音声のリアルタイム文字起こし・多言語翻訳・ゲーム PC 連携を行います。WebUI から `madpiero/hayamimi-cloud`（`tunnel` なし単体構成）を Master 本機または任意の Worker へ展開・停止・URL 切替できます。
- **テキスト双方向自動翻訳（`/translate`）**: 読み上げチャンネルに投稿された外国語メッセージの翻訳リプライと読み上げに対応します。
- **防災速報の優先配信（`/disaster`）**: 緊急地震速報・津波・気象警報を VC へ優先割り込み配信します。震度しきい値・都道府県フィルタ・専用音量をサーバーごとに設定できます。

### 7. 多段クラウドフォールバック（初期設定不要）
- **無料エンジンで開始可能**: API キーや GPU を用意しなくても、Edge-TTS / Open JTalk で導入直後から利用できます。
- **自動切り替え**: ローカルエンジンや Worker の高負荷・タイムアウト・障害時には、設定済みのクラウドエンジン（Edge-TTS / Azure Speech / Google Cloud TTS）へフォールバックして読み上げを継続します。

### 8. 辞書・テキスト前処理・モデレーション
- **階層型辞書**: サーバー共通辞書（`/dict`）、発言者本人に優先適用される個人辞書（`/userdict`）、英単語カタカナ変換辞書を組み合わせて読みを調整します。
- **読み学習補助（任意）**: Gemini API キーを設定した場合、読み上げを妨げない非同期処理として読み候補の学習補助を利用できます。
- **除外・重複抑止・NG ワード**: スキッププレフィックス（`/ignore`、既定 `;`）、連続重複発話の抑止、NG ワード検知（`/ng`、伏字・ピー音置換、標準プリセット一括登録）に対応します。

### 9. マルチ Bot プール & 自動入退出
- **複数 VC 同時対応**: 1 つの管理基盤で複数の Bot スロット（最大 10 号機）を動的に割り当て、複数ボイスチャンネルでの同時読み上げを扱います。
- **効果音**: サーバーごとに登録した言葉を、読み上げの途中で効果音に置き換えます。音声ファイル（5 秒以内）は WebUI から登録するか、無料の効果音ライブラリ（CC0）から追加します。
- **左右の位置**: 読み上げの声を、発言者ごとに中央・左寄り・右寄りに分けられます（既定は OFF）。
- **外部 Webhook**: 外部のスクリプトから HTTP で文を送り、指定した VC で読み上げられます（[仕様](MANUAL.md#312-外部-webhook)）。
- **入退出支援**: テキストチャンネルと VC の自動参加ペア設定、入退出アナウンス、無音切断時間の設定が可能です。

### 10. 高可用性（HA）冗長化 & 運用監視
- **Master / Standby Slave 構成**: 主系の死活を常時監視し、障害検知時に副系が自動昇格して運用を引き継ぎます。
- **同期の対象外**: マイボイスクローンとカスタム音声のデータは副系へ同期しません。昇格中は既定の話者で読み上げます。
- **Split-Brain 抑止**: アップデート中のメンテナンスシグナルおよび自律降格機構（HTTP 410 Gone）により多重稼働を抑止します。
- **監視・通知**: 障害や異常を Discord DM へ通知するアラート機能（`/alert_test`）と Worker ログ収集機能を備えています。

### 11. WebUI 管理ダッシュボード
- **認証方式**: Discord OAuth2、アプリ内ワンタップ承認、マジックリンク、管理者パスワードに対応しています。
- **画面構成**:
  - **マイ音声設定**: 話者・速度・ピッチ・音量、マイボイスクローン
  - **辞書・NGワード・効果音**: サーバー辞書、マイ個人辞書、共通辞書、NG ワード、効果音
  - **ボランティア参加**: 接続トークン発行と導入コマンドコピー
  - **サーバー管理**: ボット設定（自動参加、読み上げ方、読み上げない条件、翻訳、防災の通知、権限）、声の共有・カスタム音声、メンバー音声設定、Webhook
  - **システム統制**: 稼働状況、ログ、Bot・冗長化、Worker・負荷分散（Modal を含む）、ボイスクローン、音声モデル、キャッシュ、外部連携・鍵（Hayamimi Live 自動セットアップを含む）

---

## 🚀 クイックスタート

### 必要要件
- **Docker / Docker Compose**（Linux / macOS / Windows Docker Desktop）
- **Discord Bot Token**（[Discord Developer Portal](https://discord.com/developers/applications) から取得）

### インストール手順

```bash
# 1. リポジトリをクローン
git clone https://github.com/Maximilian2022/Distributed-TTS-Bot.git
cd Distributed-TTS-Bot

# 2. 環境設定ファイルを作成
cp .env.example .env

# 3. .env を編集（Bot Token や管理者パスワード等を設定）
nano .env

# 4. コンテナをビルド・起動
docker compose up -d --build
```

起動後、ブラウザで `http://localhost:8088`（またはホストの IP・ドメイン）へアクセスすると WebUI が開きます。

---

## 💬 スラッシュコマンド一覧

| コマンド | 説明 |
| :--- | :--- |
| `/join` | 実行者が参加している VC に接続し、実行チャンネルを読み上げ対象に設定 |
| `/leave` | VC から切断し、読み上げを終了 |
| `/skip` | 現在再生中の音声をスキップして次へ進行（チャットに `；：` とだけ投稿すると、自分の再生中・順番待ちの読み上げを取り消し。ワードは WebUI で変更可） |
| `/voice` | 自分の声質（話者）・速度・ピッチ・音量を設定 |
| `/volume` | 自分の読み上げ音量（0%〜200%、既定 80%）を設定・確認 |
| `/myvoice consent\|status\|enroll\|candidates\|activate\|autocollect\|laugh\|delete\|report` | ボイスクローンの同意・状態確認・台本録音・候補選択・自動収集切替・笑い声切替・削除・通報 |
| `/userdict add\|delete\|list` | 個人専用辞書（自分の発言・名前に優先適用）を管理 |
| `/dict add\|delete\|list` | サーバー共通辞書を管理 |
| `/ng add\|delete\|list\|preset` | NG ワード（伏字・ピー音置換）と標準プリセットを管理 |
| `/ignore list\|add\|delete\|set\|reset` | 読み上げ除外プレフィックス（既定 `;`）を管理 |
| `/stt start\|stop\|status` | Hayamimi Live 連携による VC 音声認識・多言語翻訳・ゲーム PC 連携 |
| `/translate status\|set` | 読み上げチャンネルの双方向自動翻訳リプライを設定 |
| `/disaster status\|test\|set` | 防災速報（地震・津波・気象警報）の設定・テスト配信 |
| `/reload` | `config.yaml` / `.env` のホットリロード（システム管理者専用） |
| `/alert_test` | エラー検知 DM 通知のテスト送信（Bot 管理者専用） |
| `/info` | 搭載エンジン一覧・各音声モデルの利用規約・クレジットを表示 |
| `/help` | 全スラッシュコマンド一覧と使い方を表示 |

---

## 🔄 アップデート手順

稼働中の影響を最小限に抑えるため、事前イメージ取得と HA フェイルオーバー抑止を備えたアップデートスクリプトを同梱しています。

```bash
# リポジトリ内のスクリプトを実行
./update.sh

# または Web 配信スクリプトを実行
curl -sSL "https://<YOUR_DOMAIN>/update.sh" | sudo bash
```

### 主な保護機能
- **事前イメージ取得**: 稼働中コンテナを停止せずに Docker Hub から最新イメージを先に取得し、切り替え時の停止時間を短縮します。
- **HA 誤昇格抑止**: 更新開始時にメンテナンスシグナル（`data/.ha_updating`）を出力し、待機側 Slave の誤昇格を抑止します。
- **Worker 自動追従**: 本体更新後に接続中のボランティア Worker へ WebSocket 経由で更新通知を送信します。
- **データベース自動退避**: 更新前に `data/` 配下の SQLite データベースおよび設定ファイルを `data_backup/` へバックアップします。最新 10 回分を残し、それより古いものは削除します（回数は `TTSBOT_BACKUP_KEEP=30 ./update.sh` のように変更でき、`0` で無制限）。ボイスクローンのデータ（`data/voice_clone/`）は含まれないため、別に保管してください。

```bash
./update.sh --build       # ローカル Dockerfile からビルド（既定でプリビルドの madpiero/ttsbot-mecari を参照）
./update.sh --clean       # 更新後に不要な古い Docker イメージを削除
./update.sh --no-cache    # ビルドキャッシュを使用せずビルド（--build と併用）
```

> ℹ️ **Mecari ネイティブ解析の切り離しとフォールバック**: 本体 `Dockerfile` はビルド済み成果物イメージ（`madpiero/ttsbot-mecari:20261227`、約 42MB）を参照します。`--build-arg ENABLE_MECARI=0` 指定時や非 `amd64` 環境では自動的にスキップされ、`SudachiPy` 単独経路へフォールバックします。再ビルドには `Dockerfile.mecari`（または `.github/workflows/build-mecari.yml`）を使用します。

---

## 🖥️ Worker ノードの追加方法

WebUI の「システム統制 → Worker・負荷分散」から、環境に応じたセットアップコマンドを取得できます。トークンが含まれるため、WebUI に表示されたものをそのまま使ってください。以下は形式の例です。

### 1. 常時稼働クラスタ用 Worker（Docker）
```powershell
# Windows（Docker Desktop / 管理者 PowerShell）
$env:TTSBOT_WORKER_SECRET="<YOUR_TOKEN>"; irm "https://<YOUR_DOMAIN>/setup-worker.ps1" | iex
```
```bash
# Linux（Debian / Ubuntu / Docker）
curl -sSL "https://<YOUR_DOMAIN>/setup-worker.sh" | sudo bash -s -- --secret "<YOUR_TOKEN>"
```

### 2. ボランティア Worker（個人 PC / ポート開放不要）
```powershell
# Windows GUI ランチャー
$env:TTSBOT_SERVER_URL="wss://<YOUR_DOMAIN>/api/worker/ws"; $env:TTSBOT_WORKER_TOKEN="<YOUR_TOKEN>"; irm "https://<YOUR_DOMAIN>/volunteer/run_volunteer_gui.ps1" | iex
```

---

## 📜 ライセンス & 免責事項

本ソフトウェアは **[Apache License, Version 2.0](LICENSE)** のもとで公開されています。

サードパーティ製ライブラリの帰属表示、同梱音声モデル、および各音声合成エンジン（VOICEVOX / COEIROINK / SHAREVOX 等）の利用ガイドラインに関する免責事項については、**[NOTICE.md](NOTICE.md)** を確認してください。

- [動作仕様詳細説明書 (MANUAL)](MANUAL.md)
- [行動規範 (Code of Conduct)](CODE_OF_CONDUCT.md) ([English](CODE_OF_CONDUCT.en.md))
- [コントリビューションガイド (Contributing Guide)](CONTRIBUTING.md) ([English](CONTRIBUTING.en.md))
- [セキュリティポリシー (Security Policy)](SECURITY.md) ([English](SECURITY.en.md))
