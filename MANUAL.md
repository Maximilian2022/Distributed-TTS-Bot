# Discord TTS Bot 動作仕様詳細説明書 (MANUAL)

本書は、分散型音声合成システム「Distributed-TTS-Bot」のシステム設計、コンポーネント動作仕様、ネットワーク通信プロトコル、データベース設計、および運用・保守手順に関する技術仕様書です。機能の概要と導入手順は [README.md](README.md) を参照してください。

**目次**

1. [システム概要と基本設計思想](#1-システム概要と基本設計思想)
2. [システムアーキテクチャ](#2-システムアーキテクチャ)
3. [コアコンポーネント詳細仕様](#3-コアコンポーネント詳細仕様)（Bot プール / テキスト処理 / ルーティング / 合成 / モデレーション / HA / 監視 / マイボイスクローン / カスタム音声 / 音声認識・翻訳 / 防災速報 / Webhook）
4. [分散コンピュート & ボランティア Worker ネットワーク](#4-分散コンピュート--ボランティア-worker-ネットワーク)（Modal サーバーレス GPU を含む）
5. [データベース設計](#5-データベース設計-sqlite3--wal-mode)
6. [WebUI & 内部 API 仕様](#6-webui--内部-api-仕様)
7. [キャッシュ & ログストレージ仕様](#7-キャッシュ--ログストレージ仕様)
8. [設定ファイルと環境変数](#8-設定ファイルと環境変数)
9. [運用・保守・アップデート手順](#9-運用保守アップデート手順)

---

## 1. システム概要と基本設計思想

本システムは、Discord の音声通話（Voice Channel）環境において、テキストメッセージを低遅延で合成・再生することを目的とした分散型 Text-to-Speech（TTS）システムです。

### 1.1 設計原則
1. **低遅延音声ストリーミング (Low-Latency Streaming)**
   - 句読点や終助詞、口語境界に基づくテキスト分割（スマートチャンキング）、先行並列推論、および 20ms PCM フレーム単位でのストリーミング供給により、文章全体の生成完了を待たずに音声再生を開始します。
2. **多層フェイルオーバー耐性 (Multi-Tier Resilience)**
   - 音声合成エンジンを外部クラウド、分散コンピュートノード、およびローカルエンジンに階層化し、上位プロバイダのタイムアウトやレート制限、ネットワーク障害時には下位プロバイダへ切り替えます。
3. **分散コンピュート構成とNAT越え通信**
   - 推論負荷の高いニューラル音声合成（VOICEVOX / COEIROINK / SHAREVOX 等）を外部のGPU搭載ノードへオフロード可能です。
   - ルーター配下や動的IP環境にあるノードからMasterへ外向き接続する WebSocket リバーストンネルを採用し、ルーターのポート開放を不要としています。
4. **動的Botプール管理 (Dynamic Bot Scaling)**
   - Discord APIの接続仕様（1 Botクライアントにつき全サーバー通じて同時1VC接続）に対応するため、最大10台のBotアカウントを動的にプール管理し、複数VCへの同時参加・負荷分散を実現します。
5. **高可用性 (HA) 冗長構成**
   - Master-Slave Active-Standby 構成を標準でサポートし、死活監視デーモン（HA Watchdog）による自動フェイルオーバーと、SQLiteオンラインバックアップによる継続的なデータ同期を提供します。
   - 同期スナップショットは高頻度ログ系テーブル（`metrics_history`・`cache_metadata`・`latency_incidents`・`playback_latency_history`）と、ボイスクローン関連テーブルを除外し、事前フィンガープリント判定と短期キャッシュで SSD への書き込みと転送量を抑えます。
6. **ランタイム & サーバーレス GPU 拡張（2026-12 更新）**
   - **Python 3.15** ランタイム、`google/mecari` × `SudachiPy` ハイブリッド解析、COEIROINK **v2.15.1 (CUDA 12.8)** に対応。
   - **Modal サーバーレス GPU ワーカー**: Scale-to-Zero・GPU Memory Snapshot・1 往復 `/tts` (`wav_gzip`)・`/tmp` NVMe キャッシュ・月額予算オートブレーカー（既定 `\$28`）・公式 Billing API 30 分ハイブリッド同期を統合。
     - **仕事完了後の常時自動更新**: テンプレート更新やローカルへの新規 COEIROINK モデル追加があった場合、スリープ中のワーカーはすぐには再デプロイせず、合成の仕事が終わってスリープへ戻った後（または自宅 GPU 空き無し時に未保有モデル需要が発生した 5 秒後）に裏で自動差分同期＋再デプロイします（`min_containers=0` のため追加の GPU 起動・90 秒課金は発生しません）。失敗時は稼働中の旧版を維持したまま 6 時間のクールダウン後に再試行します。
   - **実測速度ルーティング**: 同一文字数バケットの直近中央値レイテンシで GPU ノードを優先選定し、サンプル不足時のみハードウェアスコアへフォールバック。

---

## 2. システムアーキテクチャ

システム全体の構成およびデータフローは以下の通りです。

```mermaid
flowchart TD
    subgraph DiscordPlatform["Discord Platform"]
        Gateway["Discord Gateway (WebSocket)"]
        VoiceServer["Discord Voice Server (WebRTC / UDP)"]
    end

    subgraph MasterHost["Master Node (主系: Active)"]
        direction TB
        Main["Orchestrator (main.py)"]
        BotPool["BotPoolManager (1〜10号機)"]
        TextProc["TextCleaner & Hot Warmup<br>(SudachiPy Mode C / Janome)"]
        AudioPipe["Audio Pipeline (Stream & Opus 20ms)"]
        TTSMgr["TTSManager (4-Tier Router)"]
        CacheMgr["Dual LRU Cache (Memory / Disk)"]
        LatencyTrk["LatencyTracker (Metrics & Incidents)"]
        DB[(SQLite DB / WAL Mode)]
        WebServer["WebServer (WebUI & REST API)"]
        WSBridge["Worker WS Bridge (/api/worker/ws)"]
        STT["STTManager & Voice Clone Collector"]
        Disaster["Disaster Service (防災速報)"]
        Cloudflare["Cloudflare Tunnel (Public Ingress)"]
    end

    subgraph SlaveHost["Standby Slave Node (副系: Standby)"]
        Watchdog["HA Watchdog (ha_watchdog.py)"]
        StandbyDB[(Standby SQLite Replica)]
        StandbyApp["Standby Bot App (Disabled / Failover Target)"]
    end

    subgraph CloudEngines["Cloud TTS Providers"]
        EdgeTTS["Edge-TTS (Keyless Neural)"]
        AzureTTS["Azure AI Speech"]
        GoogleTTS["Google Cloud TTS"]
    end

    subgraph LocalEngines["Local / In-Container Engines"]
        OpenJTalk["OpenJTalk (C-Lib / Standalone)"]
        LocalVV["Local VOICEVOX Container"]
    end

    subgraph WorkerNodes["Distributed Worker Nodes (LAN / WAN)"]
        direction TB
        VolAgent["Volunteer Worker (Native Script / GUI)"]
        DockerWorker["Dedicated Cluster Worker (Docker Engine)"]
        GPU_VV["VOICEVOX Engine (GPU / CPU)"]
        GPU_CI["COEIROINK Engine (GPU / CPU)"]
        GPU_SV["SHAREVOX Engine (GPU / CPU)"]
        VCEngine["Voice Clone Engine (Irodori-TTS / Chatterbox)"]
        Hayamimi["Hayamimi Live (STT / 翻訳)"]
    end

    subgraph Serverless["Serverless GPU"]
        Modal["Modal (VOICEVOX / COEIROINK / SHAREVOX)"]
    end

    %% Discord接続
    Gateway <--> BotPool
    BotPool --> AudioPipe
    AudioPipe --> VoiceServer

    %% 内部制御フロー
    BotPool --> TextProc
    TextProc --> TTSMgr
    TTSMgr <--> CacheMgr
    TTSMgr <--> DB
    TTSMgr --> LatencyTrk
    WebServer <--> DB
    WebServer <--> BotPool
    Cloudflare --> WebServer

    %% HA同期
    WebServer -.->|"/api/ha/status & db_snapshot"| Watchdog
    Watchdog -.->|Snapshot Pull| StandbyDB
    Watchdog -->|Master障害時 昇格制御| StandbyApp

    %% TTSエンジンルーティング
    TTSMgr --> EdgeTTS
    TTSMgr --> AzureTTS
    TTSMgr --> GoogleTTS
    TTSMgr --> LocalVV
    TTSMgr --> OpenJTalk

    %% 分散Worker連携
    WSBridge <== "Outbound WSS (Zero-Copy Binary)" ==> VolAgent
    WSBridge <== "Outbound WSS / LAN REST" ==> DockerWorker
    VolAgent --> GPU_VV
    VolAgent --> GPU_CI
    DockerWorker --> GPU_VV
    DockerWorker --> GPU_CI
    DockerWorker --> GPU_SV
    TTSMgr -.-> WSBridge
    TTSMgr --> Modal
    TTSMgr --> VCEngine

    %% 音声認識・防災速報
    VoiceServer -->|VC 音声| STT
    STT <--> Hayamimi
    Disaster --> AudioPipe
```

---

## 3. コアコンポーネント詳細仕様

### 3.1 BotPoolManager (動的Botプール管理)
Discord APIの制約（1クライアントは同時に単一VCのみ接続可能）に対応するため、最大10台のBotクライアントを一元管理します。

- **インフライト接続予約 (In-Flight Reservation)**:
  - 複数ギルドからの同時参加要求による競合を防止するため、`reserve_vc_connection` による原子的ロックを確保し、同一VCへの重複接続を遮断します。
- **号機探索アルゴリズム**:
  1. 対象ギルドに参加していること。
  2. 現在いずれのVCにも接続しておらず、インフライト予約も入っていないこと（`is_bot_busy == False`）。
  3. 若番号機（1号機優先）から順に割り当て。
- **手動切断制御**:
  - `/leave` コマンドまたは切断ボタンにより退出したVCは内部フラグに記録され、全メンバーが退室してチャンネルが空になるまで、自動再参加（Auto-Join）を抑制します。
- **動的スケール (Hot Reload)**:
  - WebUIまたはDB経由でトークンが追加された場合、プロセスを再起動することなく対象号機のインスタンスを生成してGatewayへ接続します（`start_bot(idx, token)`）。

### 3.2 テキスト前処理 & 形態素解析ホットウォーム (`TextCleaner`)
音声合成前のテキスト正規化および文分割を行うコンポーネントです。

- **形態素・発音解析エンジンのホットウォーム機構 & 軽量プリビルド構成**:
  - 高精度形態素解析器（SudachiPy Mode C）および Janome に加え、`google/mecari` C++ 共有ライブラリ (`libmecari_bridge.so`) に対し、プロセス起動時にウォームアップ処理（`warmup_morphological_tokenizers()` / `warmup_mecari()`）を実行。辞書インデックスや ICU データの事前展開により初回発話時のコールドスタート遅延を抑えます（共有ライブラリがない環境では SudachiPy / Janome で処理します）。
  - 本番 `Dockerfile` はコミット SHA 固定の専用 `Dockerfile.mecari`（`.github/workflows/build-mecari.yml`）から作成されたプリビルド成果物イメージ `madpiero/ttsbot-mecari:20261227`（約 42MB）を参照するため再ビルド時間が数十秒に短縮され、`--build-arg ENABLE_MECARI=0` 指定時および非 `amd64` 環境では自動的にスキップされます。
- **ハイブリッド漢字保持＆多段細粒度チャンキング (30文字ハードキャップ併用)**:
  - パターン A（漢字保持＋局所読み補助）を採用し、SudachiPy で高信頼な語を制約ピン止めしつつ `mecari` の制約解析で全体のアクセント句境界（`^`）と読みを算出。原則として漢字を残したまま英数字混在（例: `5s` → `ゴエス`）や OOV 難読漢字のみ局所補助します。
  - ローカル分散系エンジン（VOICEVOX / SHAREVOX / COEIROINK）利用時は `mecari` の `^` 境界に沿ったモーラ基準の細粒度分割（先頭目標 9 モーラ / 後続目標 13 モーラ / 最小 5 モーラ / 1 セグメント最大 6 チャンク、10 モーラ以下短文保護、連続 `^` 境界ポーズ `10ms`）を適用し（段階導入フラグ `MECARI_FINE_SPLIT` = `off` / `shadow` / `on`。設定がなければ `off`、同梱の `config.yaml` は `shadow`。詳細は [8.2](#82-ストリーミングの段階導入フラグ)）、クラウド TTS では従来粒度（句読点・スペース・スラング・終助詞・30 文字ハードキャップ）を維持します。
- **音声パイプラインストリーミング**:
  - 合成されたWAVデータ（16bit Mono PCM、48kHz/24kHz）をDiscord標準の 20ms フレーム（960サンプル）へ逐次変換して供給。
  - チャンク境界には自然な発話を促す無音PCM（100〜150ms）を挿入し、音切れやノイズを抑えます。

### 3.3 動的 4段階 Tier ルーティング (`TTSNodePool`)
接続されている各推論ノードのハードウェア構成（GPUの有無、常駐メモリ、ストレージ種別）を識別し、レイテンシと負荷のバランスに応じた最適なノードへタスクを割り当てます。

| Tier | 名称 | 特徴・用途 |
| :--- | :--- | :--- |
| **Tier 1** | **GPU + RAMDisk** | GPU 推論とメモリ常駐モデルの組み合わせ（既定で最優先） |
| **Tier 2** | **CPU + RAMDisk** | メモリ常駐モデルを CPU で推論し、GPU の負荷を抑える |
| **Tier 3** | **GPU + SSD** | 大容量モデルや多様な話者をカバーするGPU推論 |
| **Tier 4** | **CPU + SSD** | 汎用CPUとディスクモデルによる安定フォールバック |

- **エンジン別優先順位のリアルタイム制御**:
  - WebUI「システム統制 → Worker・負荷分散」から、エンジンごと（COEIROINK, VOICEVOX, SHAREVOX, 共通デフォルト）に Tier の優先順序を動的にカスタマイズ可能です。
- **話者モデル自動判定 (Smart Model Pinpoint Routing)**:
  - リモートノードが保有しているモデル情報（MYCOEIROINK等のUUIDを含む）を自動検出し、該当モデルが存在するノードへ優先してリクエストを振り分けます。

### 3.4 音声合成階層 & 投機的並行フォールバック
指定された話者のプロバイダに応じて、以下の優先順位と保護機構のもとで合成が実行されます。

| プロバイダ | 種別 | 認証 | フェイルオーバー条件 |
| :--- | :--- | :--- | :--- |
| **Edge-TTS** | クラウド (オープン) | 不要 | ネットワークタイムアウト (8秒)、HTTPエラー |
| **Azure Speech** | クラウド | APIキー + リージョン | キー未設定、401/403/429、タイムアウト (5秒) |
| **Google Cloud** | クラウド | サービスアカウントJSON / APIキー | 認証不備、月間無料枠 (95万字) 超過ガード、429 |
| **VOICEVOX** | ローカル / 分散Worker | 共有トークン (Worker) | ノード未応答、VRAM枯渇、タイムアウト |
| **SHAREVOX** | ローカル / 分散Worker | 共有トークン (Worker) | ノード未応答、タイムアウト |
| **COEIROINK** | ローカル / 分散Worker | 共有トークン (Worker) | ノード未応答、タイムアウト |
| **OpenJTalk** | スタンドアロン (C言語) | 不要 | 外部通信を行わないローカルセーフティネット |

- **全体イントネーション 1 回解析からの並列分散合成 (`prepare_distributed_prosody`)**:
  - 複数の本文チャンクへ分散合成する際、名前プレフィックス（`c0`）の送信を待たせずに、全文で 1 回のみ `/audio_query`（COEIROINK は `/v1/estimate_prosody`）を実行します。
  - 厳密なモーラ数照合を通過した場合のみ各チャンクへスライス済みプロソディと短縮境界無音長（`prePhonemeLength` / `postPhonemeLength` = `0.02s`、連続境界 `pause_after_ms <= 15ms`）を注入し、各ワーカーへ `/synthesis` のみを並列投入します。WebSocket ワーカーは `supports_precomputed_query` フラグにより旧版ワーカーへは従来ペイロードのみを送る後方互換を維持します。
  - エンジン側との拍数・境界照合が不一致となった場合や `always` 検証指定時には、`PROSODY_KANA_MODE`（`fallback` [既定] / `always` / `off`、`config.yaml` では `tts.streaming.prosody_kana_mode`）に基づき、`mecari` 由来の AquesTalk カナ（VOICEVOX / SHAREVOX `/accent_phrases?is_kana=true`、句数境界厳密一致スライス）および COEIROINK `prosodyDetail` を生成して全体イントネーション分散を救済適用します（解析不能文字やエラー時は安全にチャンク別通常合成へフォールバック）。
- **投機的デュアルストリーミング (Speculative Dual-Streaming)**:
  - ローカル推論ノードの応答が締切までに得られない場合、クラウドエンジン（Azure）へ並行リクエストを発行し、先に完成した方を採用します。
  - `STREAM_TL_SPECULATIVE=on` のときの締切は、各パーツの再生予定時刻からクラウド応答マージン（0.68 秒）を引いた時刻で、再生の進行に合わせて再評価します。ギルド設定の「最大許容沈黙」（既定 1.5 秒、1.0〜2.5 秒）が、再生の順番が来てから最初の音が出るまでの上限になります。
  - `off` / `shadow` のときは従来どおり、合成開始からの秒数（ギルド設定 `speculative_timeout_seconds` を上限）で判定します。

### 3.5 モデレーション & 多層辞書システム
- **NGワードフィルタ (モデレーション)**:
  - ギルドごとに登録された語を検知し、ピー音に置き換えます。マイボイス・共有マイボイス・カスタム音声の読み上げにも適用します。
  - 長い語から順に照合し、登録語はメモリに保持します。
  - スラッシュコマンド（`/ng add`, `/ng delete`, `/ng list`, `/ng preset`）および WebUI の双方から管理可能です。
- **効果音**:
  - 登録した言葉が投稿に含まれると、その部分を読み上げる代わりに効果音を鳴らします。すべての話者で使えます。
  - WebUI「辞書・NGワード・効果音 → 効果音」で登録します。音声ファイルは無音を除いて 5 秒以内・10 MB まで、1 サーバー 50 件、1 件につき言葉 10 個（各 20 文字）までです。音量は読み上げの声に近くなるように自動でそろえ、登録後に 10〜200% で変えられます。
  - 「効果音ライブラリから追加」を使うと、無料の効果音（[VoxForge Sounds](https://github.com/maddoxdunlap1-glitch/voxforge-sounds)、CC0 1.0）を取得して登録できます。「おすすめをまとめて追加」は 40 種類の音を対応する言葉と一緒に登録し、「一覧から選ぶ」は約 980 種類から試聴して 1 件ずつ登録します。登録済みの言葉は変更しません。
  - 鳴らす条件は「文の中でも鳴らす」と「その言葉だけの投稿で鳴らす」から選べます。「文の中でも鳴らす」では、漢字だけ・英数字だけの言葉は、別の単語の一部なら鳴らしません。
  - 1 つの投稿で鳴るのは 2 回までです。同じ人が 5 秒以内に続けて投稿したときは鳴らさず、言葉をそのまま読み上げます。
  - NG ワードにも登録されている言葉は、ピー音を優先します。
- **多層辞書システム**:
  - 発話者本人の **マイ個人辞書**（`/userdict add|delete|list` または WebUI）を最優先とし、**サーバー辞書**（`/dict`）、**全サーバー共通日本語/ゲーム用語辞書**、**O(1) 英語カタカナ辞書 + `e2k` オフライン未知語推論**、**ローカルTTS限定 `SudachiPy` × `mecari` ハイブリッド漢字保持・局所読み補助** の順に適用し、読みを整えます。
  - 発言に ❌ のリアクションを付けると、Gemini API が誤読の箇所を推測し、読みの登録を提案します（Gemini API キーを設定した場合のみ）。モデルは `gemini-flash-latest` で、応答がないときは `gemini-flash-lite-latest` を使います。
- **読み上げの除外**: `/ignore` で設定した記号（既定 `;` `；`）から始まる投稿は読み上げません。
- **読み上げキャンセル用ワード**:
  - 投稿全体がワード（既定 `；：`）と一致すると、投稿者本人の再生中・順番待ちの読み上げをまとめて取り消し、⏹️ のリアクションを付けます。ほかの人の順番待ちは残ります。本人の分がないときは `/skip` と同じく再生中の音声を止めます。
  - WebUI「サーバー管理 → ボット設定」で、1 サーバー 10 個・1 個 20 文字まで登録できます。全角・半角と大文字・小文字は区別しません。すべて削除すると無効になります。
- **`/skip`**: 再生中の音声を 1 件止めます。再生中のものがなければ、待機キューの先頭を 1 件取り消します。

### 3.6 高可用性 (HA) 冗長化仕様
主系（Master）と 1 台以上の副系（Standby Slave）による Active-Standby 構成です。Slave は通常 Master と同じ LAN に置きますが、物理的に別拠点に置き、Cloudflare Tunnel 経由（WAN）で Master と通信する構成にも対応します。

#### 3.6.1 構成
- **Slave の構成要素**: 監視デーモン `standby-watchdog`（`src/ha_watchdog.py`、compose の profile `standby`）と、通常は停止している `app`（および `CLOUDFLARE_TUNNEL_TOKEN` 設定時は `tunnel`、profile `active`）。
- **Watchdog** は Docker Engine API（`/var/run/docker.sock`）で `app` / `tunnel` の起動・停止を行います。
- **認証**: Master ⇔ Slave 間の API（`/api/ha/*`）は HA 共有シークレット（`TTSBOT_HA_SECRET`）で認証します。
- **ノード識別**: Slave はノード ID（`data/ha_node_id`）、Master はインスタンス ID（`data/ha_master_instance_id`、再起動しても不変）を永続化します。

#### 3.6.2 Master への経路（LAN / WAN）の決定
1. **起動時判定**: Watchdog は起動直後に、次の候補へ HA シークレット付きで `/api/ha/status` を照会し、`role: master` が返った最初の候補を LAN 直通経路として採用します。どれも応答しなければ WAN（`TTSBOT_MASTER_URL`）を使います。
   - `TTSBOT_MASTER_LAN_URL`（任意・カンマ区切り）
   - 前回確定した LAN 直通 URL（`data/ha_master_cache.json`）
   - `TTSBOT_MASTER_URL` 自体がプライベート IP の場合はそれ
   - 前回取得した Master のローカル IP
2. **稼働中の再検証**: WAN 経由の応答に含まれる Master のローカル IP を用いて、LAN 直通を定期的に再検証します（確立済みは 5 分ごと、未確立は 60 秒ごと）。照合の根拠は「HA シークレット認証が通り `role: master` であること」で、Master の再起動でインスタンス ID が変わっても受け入れます。
3. **通信の優先順位**: 死活確認・DB 同期・キャッシュ同期は LAN 直通を優先し、失敗時は WAN にフォールバックします。

#### 3.6.3 監視と同期
| 処理 | 周期・契機 | 内容 |
| :--- | :--- | :--- |
| 死活確認 | 5 秒（+0.1〜0.8 秒のジッター） | `/api/ha/status`（認証付き）。失敗時は `/health` で生存確認 |
| DB 同期 | 60 秒（`TTSBOT_SYNC_INTERVAL`） | `/api/ha/db_snapshot` から SQLite オンラインバックアップを取得（ETag で差分なしはスキップ、ヘッダ検証後にアトミック配置） |
| 運用状態 JSON 同期 | `state_files_hash` 変化時 & 起動時 | `/api/ha/state_files_snapshot` から共通辞書・Tier ルーティング・話者キャッシュ等の `data/*.json` をアトミック同期 |
| コード同期 | Master のコードハッシュ変化時（60 秒のクールダウン） | `/api/ha/code_snapshot` を取得し、全 Python ファイルの構文検証に合格した場合のみ配置して Watchdog を再起動 |
| ランタイム同期 | Master のイメージとの差を検知し、5 分間落ち着いた後 | Slave の Docker イメージを自動更新（Priority ごとに 10 分ずつずらし、失敗時は 30 分後に再試行）。`TTSBOT_AUTO_IMAGE_UPDATE=0` で無効 |
| 頻出キャッシュ同期 | 毎日 JST 5:00〜5:30、または WebUI から手動 | 再利用実績のある音声キャッシュを取得 |
| キャッシュ容量ガード | 1 時間ごと | `config.yaml` の上限と Slave のディスク空き容量に応じて、古いキャッシュを削除（順番は 7.1 と同じ） |

> **同期されないデータ**: 効果音の音声ファイルは Slave へ同期しないため、昇格中は言葉をそのまま読み上げます。マイボイスクローンとカスタム音声の設定・参照音声・暗号鍵は、Slave へ同期しません。昇格中はこれらの声を使えず、既定の話者で読み上げます。Master に戻ると元どおり使えます。

#### 3.6.4 昇格（フェイルオーバー）
- 死活確認の連続失敗が閾値に達すると昇格します。閾値は Slave の Priority（Master から割り当て）で変わります。

  | Priority | 連続失敗回数 | 目安時間 |
  | :--- | :--- | :--- |
  | 1 | 18 回（`TTSBOT_FAIL_THRESHOLD`） | 約 90 秒 |
  | 2 | 36 回 | 約 3 分 |
  | 3 以降 | 36 + (Priority − 2) × 24 回 | 約 5 分〜 |

- 昇格では `docker compose --profile active up -d app`（トンネル設定時は `tunnel` も）を実行します。CLI が使えない場合は Docker Engine API で直接起動します。

#### 3.6.5 誤昇格（スプリットブレイン）の防止
1. **LAN 最終確認**: 昇格直前に LAN 直通で Master の生存を再確認し、応答があれば WAN／トンネルのみの障害とみなして昇格しません。
2. **自ノードの外部疎通確認**: Slave 自身がインターネットに出られない場合は、自分側の障害とみなして昇格しません。
3. **上位ノードの確認**: Priority 2 以降は、昇格直前に Master と上位 Priority の Slave の稼働を確認します。稼働中の Active 時に上位ノードの稼働を検知した場合は、自ら降格します。
4. **Master 復帰時の即時降格**: Active 中に Master の正常応答を検知すると、直ちに Standby へ戻ります。
5. **計画更新中の猶予**: Master が `data/.ha_updating` を出している間（`update.sh` が自動で付与・解除）は失敗回数を数えません。
6. **登録解除**: WebUI で解除した Slave には Master が HTTP 410 を返し、Watchdog は直ちに停止します。

#### 3.6.6 Standby の追加手順 (Zero-Config Standby)
- WebUI「システム統制 → Bot・冗長化」の「待機ノード自動セットアップ」に表示されるワンライナーを、Slave にするサーバーで実行します。HA シークレットはワンライナーの引数（Windows は環境変数）として渡され、配信スクリプト自体には含まれません。
- **認証情報の自動配布 (Zero-Config Standby)**:
  - クラスタ共通の `TTSBOT_HA_SECRET` から導出した 256bit 鍵（AES-256-GCM）により、全認証情報（Discord Bot トークン、OAuth2 設定、Cloudflare Tunnel トークン、各種 API キー等）が Master のデータベース内で暗号化管理されます。
  - 毎分の DB スナップショット同期で、暗号化したまま副系（Slave）へ配布されるため、Slave 側の `.env` に各種トークンや API キーを手動設定する必要はありません。
  - **待機中の扱い**: 待機中はアプリとトンネルのコンテナが停止しており、配布された認証情報はディスク上で暗号化されています。昇格したときにメモリ上で復号し、降格するとコンテナの停止とともに破棄します。
- **Slave の `.env` 最小構成例**:
  ```env
  TTSBOT_HA_ROLE=slave
  TTSBOT_MASTER_URL=https://ttsbot.example.com
  TTSBOT_HA_SECRET=your_cluster_ha_secret
  ```
- `.env` を変更した場合は `docker compose -f docker-compose.slave.yml --profile standby up -d standby-watchdog` で Watchdog を再作成します（停止中の `app` は起動しません）。

### 3.7 レイテンシ監視 & インシデント解析 (`LatencyTracker`)
すべての発話において、発言検知から音声再生開始までの各工程（文分割、推論、ストリーミング供給）の所要時間を記録します。

- **メトリクス指標**:
  - **TTFS (Time-To-First-Sound / Turn-TTFS)**: 発言受領から最初の20msフレームがVCへ送出されるまでの所要時間。
  - **RTF (Real-Time Factor)**: 合成所要時間 / 音声尺。
  - **Under-run (バッファアンダーラン)**: 再生中の音声フレーム枯渇回数。
- **ボイスクローンの記録**: マイボイス・共有ボイス・カスタム音声は、合成が終わってから再生します。前の人の読み上げを待った時間は「待機」に、その後に合成を待った時間は初動ラグに含めます。担当したマシン、キャッシュの使用、声の名前も記録します。
- **インシデント自動分類**: 性能低下を検知すると、症状（`incident_types`）と推定原因（`root_causes`）を付けて DB とログ（`logs/latency_incidents.log`）へ記録します。

  | 症状 | 意味 |
  | :--- | :--- |
  | `A_UNDERRUN` | 再生中に音声フレームが不足した |
  | `B_PREROLL_TIMEOUT` | 発言者名などの先行再生が終わっても、本文の準備ができていなかった |
  | `C_SLOW_FIRST_AUDIO` | 最初の音が出るまでが遅い |
  | `D_RTF_OVER` | 音声の長さに対して合成が遅い |
  | `E_FALLBACK` | 別のエンジンへ切り替えた |
  | `F_QUEUE_WAIT` | 前の読み上げの待ち時間が長い |

  | 推定原因 | 意味 |
  | :--- | :--- |
  | `UNDERRUN_CHUNK_n` | 最初に間に合わなかったのが n 番目のパーツ |
  | `TEXT_SPLIT_OVERHEAD` | 形態素解析・文章分割の遅延 |
  | `WORKER_SLOW_CHUNK_n` | n 番目のパーツで Worker の推論が遅延 |
  | `COEIROINK_COLD_LOAD_CHUNK_n` | n 番目のパーツで COEIROINK のモデル読み込みが発生 |
  | `CLOUD_API_LATENCY_CHUNK_n` | n 番目のパーツでクラウド API の応答が遅延 |
  | `SHORT_TEXT_RTF_SPIKE` | 極端に短い文で、往復時間の比率が大きくなった |
  | `SPECULATIVE_FALLBACK` | 締切に間に合わず、投機リクエストを採用した |
  | `VOICE_CLONE_FAILED` | ボイスクローンを使えず、既定の話者で読み上げた（エンジンの起動を待っている間を含む） |
  | `QUEUE_CONGESTION` | 読み上げの順番待ちが混雑 |
  | `PREROLL_WAIT_DOMINANT` | 先行再生の待ち時間が大半を占めた |
  | `DISCORD_GATEWAY_DELAY` | Discord からの通知が遅れた |
  | `VOICE_PIPELINE_STALL` | VC 再接続や先行ストリームの待ち合わせで停止 |

- **障害通知 (`AlertService`)**: Bot 本体・Master エンジン・Worker ノード・Worker エンジンの異常を、管理者へ Discord DM で通知します。同じエラーの通知は 5 分間まとめます。`/alert_test` で動作を確認できます。

### 3.8 マイボイスクローン
同意した本人の声を参照音声として使い、その声で読み上げる機能です。話者 ID は `clone:<ユーザー ID>` です。

#### 3.8.1 利用の流れ
1. **管理者の準備**: WebUI「システム統制 → ボイスクローン」で暗号鍵を作成し、推論エンジンを Worker へデプロイします。
2. **本人の同意**: `/myvoice consent` または WebUI「マイ音声設定 → マイボイスクローン」で同意します。同意するまで音声は収集しません。
3. **参照音声の用意**: 次のどちらかで候補を作ります。
   - **自動収集**（`/myvoice autocollect`）: VC での発話から集めます。
   - **台本録音**（`/myvoice enroll`）: VC で台本を読みます（10〜30 秒、既定 20 秒）。
4. **承認**: 候補を試聴し、WebUI または `/myvoice activate` で有効にします。
5. **話者に設定**: WebUI または `/voice` でマイボイスを選びます。

`/myvoice delete` で同意を撤回すると、参照音声・文字起こし・笑い声・生成済み音声を含む全データを削除します。

#### 3.8.2 自動収集の条件
- 1.5〜15 秒の発話を対象とし、ほかの人と同時に話している区間や、雑音・短すぎる発話は捨てます。
- 音質で選別し、1 人 12 件まで保存します。採用数が 2 件以上・合計 5 秒以上・最良の品質スコアが 0.50 以上で「承認待ち」になります。
- 録音した声は、キーボードの音や BGM などの雑音を減らしてから保存します。声がほとんど残らない録音は採用しません。笑い声の録音は対象外です。採用済みの録音は変わりません。
- Hayamimi Live の字幕が使える場合は、語彙の重複を避けて 2〜4 本を結合した候補（8〜15 秒、最大 3 世代）を自動で作ります。
- 選別は Master の CPU で行い、GPU は使いません。複数の Bot が同じ人の声を重複して集めないよう、DB のロックで排他します。
- 収集中のチャンネル告知は既定で行いません。`VOICE_CLONE_ANNOUNCE_COLLECTION=channel` を設定すると告知します。

#### 3.8.3 推論エンジン
| | Irodori-TTS v5 Small (MeanFlow) | Chatterbox Multilingual |
| :--- | :--- | :--- |
| **対象** | GTX 10・RTX 20 世代、RTX 30 世代以降（いずれも VRAM 6 GB 以上）、GPU のない Worker（CPU・実験・40 文字以内） | 上記以外の GPU（GTX 16 シリーズ、VRAM 6 GB 未満など）、Modal |
| **イメージ** | `madpiero/ttsbot-voice-clone:irodori-cu128-v*`（RTX 30 世代以降）、`irodori-cu126-v*`（GTX 10・RTX 20 世代）、`irodori-cpu-v*`（CPU） | `madpiero/ttsbot-voice-clone:cu124-v*` |
| **本文の読み方** | 漢字かな混じり文を直接読む | Master が読みに変換した文を読む |
| **電子透かし** | SilentCipher | AudioSeal |
| **笑い声・テンション・話し方の指定** | 対応 | 非対応（通常の読み方になる） |
| **VC に人がいる間の無通信時** | 読み込んだまま待機 | CPU へ退避して VRAM を空ける |

- Irodori-TTS の合成時間の実測は次のとおりです（4〜56 文字。声を最初に読み込む 1 回を除きます）。RTX 20 世代と、VRAM 6 GB の実機では確認していません。

  | 環境 | 合成時間 | 使用メモリ |
  | :--- | :--- | :--- |
  | RTX 3090 | 約 0.03〜0.07 秒 | VRAM 最大 約 4.4 GB |
  | GTX 1080 Ti | 約 0.35〜0.5 秒 | VRAM 最大 約 3.9 GB |
  | Core i5-9300H（4 コア割り当て） | 約 1.2〜5 秒（40 文字で約 3.5 秒） | メモリ 約 1.3 GB（ほかにモデル約 4.7 GB をキャッシュとして使用） |

- 管理画面からデプロイすると、GPU に合うエンジンを自動で選びます。稼働中のエンジンは自動では切り替わらないため、変えるときは再デプロイしてください。
- 実行モードを「CPU混在モード」にすると、GPU のない Worker にもデプロイできます。GPU のある Worker は、このモードでも GPU で動きます。CPU のエンジンは、ほかのエンジンが使えないときに、40 文字以内の文だけを担当します。
- デプロイしたエンジンは、Worker の定期連絡で自動的に登録されます。接続先 URL の設定は不要です。登録中のエンジンの状態は、「システム統制 → ボイスクローン」の「③ エンジンの状態と動作設定」に表示します。「全エンジンの疎通テスト」は、稼働中の LAN 内のエンジンすべてに問い合わせます。
- 別に起動したエンジンを使う場合は、同じ欄の「自分で用意したエンジンを使う場合」に URL を入力します。共有鍵は `.env` の `VOICE_CLONE_ENGINE_SECRET` をエンジン側と揃えてください。
- 複数の Worker にデプロイすると、LAN 内のエンジンをまとめて使います。
  - **割り当て**: 1 つの文は分割せず、1 台で合成します。同じ種類のエンジンの中では、「待ち件数 × 実測の合成時間」が最も短い台を選びます。種類の優先順は、LAN の GPU、Modal、CPU です。
  - **遅延時**: 応答が普段の約 3 倍（1〜10 秒の範囲）を超えると、次の LAN エンジンにも同じ文を送り、先に完成した音声を使います。Modal には、ほかのエンジンが失敗したときだけ切り替えます。
  - **停止時**: 定期連絡が 90 秒以上途絶えた Worker は候補から外します。合成に失敗した台は、25 秒〜10 分の範囲で段階的に休ませます。
  - **声の事前読み込み**: ボイスクローンを話者にしているメンバーが VC に入ると、その声を LAN 内の Irodori-TTS エンジンへ先に読み込ませます。
- **自動停止と起動**: VC が無人のまま 15 分たつと、Worker Agent がエンジンのコンテナを止め、メモリと VRAM を空けます。ボイスクローンやカスタム音声を使うメンバーが VC に入ると起動し、その声を読み込みます。途中で話者を切り替えたときと、WebUI で試聴したときにも起動します。
  - 起動には 2〜4 分ほどかかります（時間はマシンの性能とディスクの速さで変わります）。その間の投稿は既定の話者で読み上げ、準備ができると本来の声に切り替わります。
  - GPU のエンジンを優先して起動します。CPU のエンジンは、使える GPU のエンジンがないときだけ起動します。
  - 停止までの時間の変更と「停止しない」の選択は、Worker ごとの「エンジン自動停止」で行います（[4.4](#44-待機と自動停止)）。「停止しない」にした Worker では、起動を待たずに使えます。
  - 管理画面の「停止」はコンテナを削除する操作です。自動では起動しないため、もう一度使うときはデプロイしてください。
- 合成は通常の読み上げキューとは別に進み、ほかの人の読み上げを止めません。エンジンが使えないときは既定の話者で読み上げます。

#### 3.8.4 笑い声・テンション・話し方の指定（Irodori-TTS のみ）
- **笑い声**: 「笑」「（笑）」「w」は軽い笑い声、「www」「（爆笑）」「笑笑」は大きな笑い声になります。「笑顔」「苦笑」などの単語はそのまま読みます。自動収集で見つけた本人の笑い声（最大 6 件）を合成の手本に使い、録音をそのまま再生することはありません。`/myvoice laugh` で無効にすると、収集済みの笑い声も削除します。
- **テンション**: 既定の「自動」は、投稿の「！」や言葉から話し方を選びます。WebUI でマイボイスを選ぶと「ハイテンション」「明るめ」「ふつう（指示なし）」「落ち着き」に固定できます。
- **話し方の指定**: 投稿に次の言葉をかっこ付きで書くと、その部分の話し方が変わります。かっこの中は読み上げません。共有ボイスとカスタム音声でも使え、テンションの設定より優先します。

  | 書き方 | 話し方 |
  | :--- | :--- |
  | （小声）（ささやき） | 小さな声。投稿全体が小声のときは、再生の音量も下げます |
  | （叫び）（大声） | 張り上げた声 |
  | （早口）/（ゆっくり） | 速い / 遅い話し方 |
  | （眠い）（眠そう） | 眠そうな声 |
  | （泣）（号泣） | 泣き声 |
  | （棒）（棒読み） | 抑揚の少ない声 |
  | （普通） | ここから元の話し方に戻す |

  - 後ろに文が続くときは、次の指定までかかります。「聞いて（叫び）合格したよ」では「合格したよ」だけが変わります。
  - 文の終わりに書くと、直前の 1 文にかかります。「（泣）」と「（棒）」は、前に文があればその文にかかります。
  - ボイスクローン以外の話者では指定として扱わず、これまでどおり読み上げます。Chatterbox エンジンと、合成に失敗して既定の話者で読む場合は、かっこの部分を省いて普通に読みます。

#### 3.8.5 共有
声の持ち主が、サーバーごとに共有先を選びます。既定は「本人のみ」で、共有には追加の同意が必要です。

| 共有先 | 必要なサーバー設定 |
| :--- | :--- |
| 本人のみ（既定） | なし |
| 指定ユーザーに許可 | 既定で使える |
| サーバー全員に許可 | サーバー管理者が「サーバー管理 → 声の共有・カスタム音声」の「マイボイスの共有」を ON にする（既定 OFF） |

- **表示**: 共有された声は、話者リスト・`/voice`・メンバー音声設定一覧に「◯◯さんの声」と表示します。
- **なりすまし対策**: ほかの人が使うときは、先に発言者の名前を既定の話者で読みます。
- **利用回数**: 声・利用者・サーバーの組み合わせごとに 1 日 50 回までです（日付は UTC で切り替え）。回数だけを記録し、本文は保存しません。
- **試聴**: 許可された人は、決まった文だけを試聴できます。回数には数えません。
- **テンション・笑い声**: 話し方は持ち主の設定に従います。笑い声は汎用のものになり、持ち主の笑い声サンプルは使いません。
- **停止**: 共有をやめるか、管理者がスイッチを OFF にすると、すぐに使えなくなります。使っていた人は既定の話者に戻ります。Bot 管理者は、全サーバーの共有をまとめて緊急停止できます。

#### 3.8.6 データ保護
- 参照音声・特徴ベクトル・文字起こしは、ユーザーごとの鍵（AES-256-GCM）で暗号化します。ユーザーごとの鍵は、マスター鍵で暗号化して DB に保存します。
- マスター鍵は `.env` の `VOICE_CLONE_DATA_KEY`（32 文字以上）、または WebUI が作成する `data/voice_clone/.master.kek` です。DB には保存しません。**鍵を失うと、登録済みの声は復元できません。**
- 利用の可否は、読み上げのたびに DB の最新の値で確認します。
- **クラウド推論（Modal）**: 自宅の GPU が使えないときだけ使う予備です。Bot 管理者が「システム統制 → ボイスクローン」で全体を ON にし、さらに声の持ち主が許可した場合だけ、声のデータを LAN の外へ送ります。全体設定が OFF の間は送りません。
- **通報**: `/myvoice report` で管理者へ通報できます。管理者は WebUI で確認し、必要ならデータを削除できます。

### 3.9 カスタム音声
サーバー管理者が登録した音声の声を、そのサーバーの話者として使う機能です。推論エンジンと暗号化の仕組みはマイボイスクローンと共通です。

- **有効化**: 既定は OFF です。Bot 管理者が「システム統制 → ボイスクローン」で許可します。YouTube からの取り込みには別のスイッチがあります。
- **登録**: 「サーバー管理 → 声の共有・カスタム音声」の「カスタム音声」から、次のどちらかで登録します。登録時に、声の本人の許可または利用権があることの確認が必要です。
  - 音声ファイル（50 MB まで）
  - YouTube の URL と開始・終了時間（20〜180 秒）。取り込み中は、進み具合と経過時間を表示します。
- **BGM・雑音の除去**: 登録画面の「BGM・雑音を消す」（既定 ON）で、声以外の音を [DeepFilterNet](https://github.com/Rikorose/DeepFilterNet) で減らしてから登録します。対象は先頭（YouTube では指定した区間）から 180 秒までです。歌や、ほかの人の話し声は残ることがあります。登録済みの声は変わりません。
- **参照音声**: 無音を除いた先頭 30 秒を使います。発話が 5 秒未満のファイルは登録できません。1 人だけが話す、BGM や雑音のない 20 秒以上の音声が適しています。
- **公開**: 登録直後は話者リストに出ません。試聴してから「話者リストに載せる」を ON にします。
- **範囲**: 登録したサーバーの中だけで使えます（1 サーバー 20 件、名前は 30 文字まで）。リストから外すか削除すると、使っていた人は既定の話者に戻ります。
- **別のサーバーへのコピー**: 「別のサーバーへコピー」で、1 件ずつコピーできます。両方のサーバーの管理者であることが必要です。テンションと、話者リストに載せるかどうかの設定も引き継ぎます。コピーは独立した登録になり、その後の変更や削除はもう一方に影響しません。
- YouTube の利用規約は許可のないダウンロードを禁止しています。自分の動画か、許可を得た動画だけに使ってください。

### 3.10 音声認識（STT）・翻訳・ゲーム PC 連携
- **文字起こし（`/stt start`）**: VC の音声を Hayamimi Live へ送り、字幕を投稿します。対象は実行者（既定）・指定した 1 人・VC の全員から選べ、同時に 2 言語まで翻訳できます。ログに記録するのは、先頭の 4 文字と文字数だけです。
- **出力先**: Discord のチャンネル・ゲーム PC・両方（既定）から選べます。ゲーム PC 側では [Hayamimi Game Bridge](tools/game_bridge/README.md) を動かします。
- **ゲーム PC への配信（`/api/stt/stream`）**: 個人トークン（`vt_...`）で接続すると、本人の発話だけが届きます。インターネット経由の接続には認証が必要です。
- **サーバーの用意**: WebUI「システム統制 → 外部連携・鍵」から `madpiero/hayamimi-cloud` を Master または Worker へデプロイできます（ポート 8833）。既存のサーバーを使う場合は `HAYAMIMI_WS_URL` を設定します。
- **投稿の翻訳（`/translate set`）**: 読み上げチャンネルの投稿を翻訳し、返信として投稿します。既定は OFF です。

### 3.11 防災速報
- [P2P地震情報](https://www.p2pquake.net/) と気象庁の警報データを 15 秒ごとに確認し、接続中の VC とテキストチャンネルへ、ほかの読み上げに割り込んで配信します。
- 対象は、緊急地震速報・地震情報・津波予報・気象警報です。
- サーバーごとに、ON/OFF（既定 ON）・地震情報の最小震度（既定は震度 3）・都道府県・気象警報の有無・音量を設定できます（`/disaster set` または WebUI）。
- 配信元の遅延や停止により、届かないことがあります。命に関わる判断には、公式の警報も確認してください。

### 3.12 外部 Webhook
外部のスクリプトから、指定した VC で文を読み上げます。「サーバー管理 → Webhook」で作成し、表示されたトークンを使います。

```bash
curl -X POST "https://<YOUR_DOMAIN>/api/webhook/<WEBHOOK_ID>" \
  -H "Authorization: Bearer <TOKEN>" -H "Content-Type: application/json" \
  -d '{"text": "ビルドが完了しました", "priority": false}'
```

| 項目 | 仕様 |
| :--- | :--- |
| `text` | 必須。200 文字まで |
| `priority` | `true` で優先して読み上げる（既定 `false`） |
| 上限 | 1 Webhook につき 1 分 10 回、1 サーバー 20 個、本文 4 KB |
| 成功時 | `{"delivered": true}` |
| 読み上げなかったとき | `{"delivered": false, "reason": "..."}`。VC に Bot がいない（`no_bot_in_vc`）、人がいない（`no_humans`）など |
| エラー | `401` 認証失敗、`400` 本文が不正、`413` 本文が大きすぎる、`429` 回数超過 |

トークンはハッシュだけを保存します。漏れたときは、WebUI で再発行してください。

---

## 4. 分散コンピュート & ボランティア Worker ネットワーク

コミュニティメンバーや外部拠点のGPU / CPU を提供してもらい、推論処理を分散する仕組みです。

### 4.1 通信仕様
- **ポート開放不要のアウトバウンド接続 (Outbound WSS)**:
  - 各WorkerからMasterの `/api/worker/ws` エンドポイントへ向けて外向きに WebSocket（WSS）接続を確立します。ルーターのポート開放や固定IPアドレスは不要です。
- **バイナリフレームによる音声転送**:
  - 音声データの送受信には固定長ヘッダーを持つ独自バイナリフレームを採用しています：
    `[32-byte req_id][4-byte chunk_idx][1-byte flags][raw audio binary]`
  - 音声を JSON や Base64 に変換せずに送るため、変換の負荷と転送量を抑えられます。

### 4.2 Worker クライアントの実装形態
1. **Windows ネイティブ GUI ランチャー (`run_volunteer_gui.ps1`)**:
   - 初心者向けのGUI画面を備え、接続設定・エンジン検出・稼働ログを一元表示。
2. **バッチ / シェルスクリプト (`run_volunteer.bat` / `run_volunteer.sh`)**:
   - ダブルクリックまたは引数指定で起動。
3. **専用常時稼働クラスタ (Docker 版 / `setup-worker.ps1` / `setup-worker.sh`)**:
   - Dockerコンテナとして各エンジン（VOICEVOX, COEIROINK, SHAREVOX）とWorkerエージェントを自動起動。
   - 管理画面からの操作で、ボイスクローンエンジンと Hayamimi Live も追加できます。

### 4.3 認証とトークン
| 種類 | 用途 |
| :--- | :--- |
| 共有トークン（`WORKER_SHARED_SECRET`） | Worker 全体の共有鍵。未設定なら初回起動時に自動生成 |
| セットアップトークン | WebUI「システム統制」に表示されるワンライナーに含まれる、所有者ごとのトークン。再発行できる |
| 個人トークン（`vt_...`） | 「ボランティア参加」タブで各自が発行。いつでも取り消せる |

配信されるセットアップスクリプト自体に、トークンは含まれません。トークンを付けない接続は、LAN 内からだけ受け付けます。

### 4.4 待機と自動停止
Docker 版 Worker は、15 分間リクエストがないとエンジンのコンテナを停止し、次のリクエストで起動します。WebUI のノード設定で、待機時間の変更や「停止しない」の選択ができます。この設定は、ボイスクローンのエンジンにも適用します（[3.8.3](#383-推論エンジン)）。

使わないエンジンは、「Worker・負荷分散」の「使うエンジン」で Worker ごとに止められます。変更できるのは、管理者とその Worker の所有者です。

| 設定 | コンテナ | Docker イメージ | 「使う」に戻すとき |
| :--- | :--- | :--- | :--- |
| 使う | 通常どおり動作 | 残る | - |
| 一時停止 | 停止 | 残る | すぐに起動する。止めている間に構成が更新されていた場合は、ビルドし直す |
| 削除 | 停止 | 削除 | ダウンロードやビルドをしてから起動する |

- COEIROINK の声のモデルと、Docker のビルドキャッシュは「削除」でも残ります。
- 設定は 1 分ほどで Worker に反映されます。Worker がオフラインのときは、次に接続したときに反映されます。
- すべての Worker で止めたエンジンの声は、ほかの音声で読み上げます。
- Master に内蔵のエンジンとボランティア端末では、「一時停止」だけを選べます。ボランティア端末では合成の割り当てだけを止めます。

### 4.5 Modal サーバーレス GPU
自分の Modal アカウントに VOICEVOX / COEIROINK / SHAREVOX をデプロイし、必要なときだけ GPU を使います。

| 設定 | 既定値 | 説明 |
| :--- | :--- | :--- |
| GPU | `T4` | `T4` / `L4` / `A10G` から選択 |
| 利用方針 | `burst_only` | 自宅の Worker が足りないときだけ使う。`primary_gpu` にすると優先的に使う |
| 停止までの時間 | 90 秒 | 最後のリクエストから、コンテナを止めるまでの時間 |
| 最大コンテナ数 | 1 | 同時に起動する数の上限 |
| 月額予算 | $28 | 推定額が上限に達すると自動停止し、翌月に再開 |

- 使用額は実行時間から多めに見積もり、30 分ごとに Modal の Billing API の値で補正します。
- ボイスクローン用の Modal App は通常の App と分かれており、声のデータを Modal 側に保存しません（[3.8.6](#386-データ保護)）。

---

## 5. データベース設計 (SQLite3 / WAL Mode)

データベースは `/app/data/bot.db` に保管され、`PRAGMA journal_mode=WAL;` および `PRAGMA synchronous=NORMAL;` により高頻度な並行アクセスに対応します。

### 5.1 主要テーブルスキーマ

#### `bot_tokens` (動的Botプール管理)
```sql
CREATE TABLE IF NOT EXISTS bot_tokens (
    bot_index INTEGER PRIMARY KEY,
    token TEXT NOT NULL,
    label TEXT DEFAULT '',
    is_enabled INTEGER DEFAULT 1,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

#### `system_credentials` (認証情報・設定キーバリューストア)
```sql
CREATE TABLE IF NOT EXISTS system_credentials (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

#### `guild_settings` (ギルド共通設定)
| 列 | 既定値 | 内容 |
| :--- | :--- | :--- |
| `guild_id` | - | サーバー ID（主キー） |
| `command_prefix` | `!` | テキストコマンドの接頭辞 |
| `default_speaker` | `nanami` | 既定の話者 |
| `max_text_length` | 50 | 読み上げる最大文字数 |
| `dedup_window_seconds` / `dedup_max_length` | 5.0 / 10 | 同じ短文を連続で読まない秒数と、対象の最大文字数 |
| `read_username` / `announce_vc_events` | 0 / 0 | 発言者名の読み上げ / 入退出のアナウンス |
| `require_vc_membership` | 0 | VC に参加中の人の投稿だけを読み上げる |
| `voice_panning_enabled` | 0 | 発言者ごとに左右の位置を分ける |
| `ignore_prefixes` | `[";", "；"]` | 読み上げを除外する開始文字 |
| `skip_words` | NULL（`；：`） | 読み上げキャンセル用ワード |
| `auto_join_pairs` | `[]` | 自動参加する VC とテキストチャンネルの組（JSON） |
| `auto_join_vc_id` / `auto_join_text_channel_id` | 0 / 0 | 自動参加の旧設定（1 組だけ） |
| `admin_role_id` | 0 | 辞書などの設定を変更できるロール |
| `max_silence_seconds` / `speculative_timeout_seconds` | 1.5 / 1.5 | 最大許容沈黙 / 投機リクエストまでの秒数 |
| `local_tts_kanji_reading` | 1 | ローカル TTS の漢字読み補助 |
| `tts_translate_enabled` / `tts_translate_lang` | 0 / `en` | 投稿の自動翻訳 / 翻訳先 |
| `disaster_alert_enabled` / `disaster_min_scale` | 1 / 30 | 防災速報 / 最小震度（30 = 震度 3） |
| `disaster_pref_filter` / `disaster_alert_weather` / `disaster_volume` | 空 / 1 / 1.0 | 都道府県の絞り込み / 気象警報 / 音量 |
| `error_contact_user_id` | 0 | 障害通知の送信先 |
| `voice_clone_allowlist_enabled` / `voice_clone_guild_all_enabled` | 1 / 0 | マイボイスの「指定ユーザーに許可」/「サーバー全員に許可」 |

#### `guild_dictionary` / `guild_ng_words` (辞書 & モデレーション)
```sql
CREATE TABLE IF NOT EXISTS guild_dictionary (
    guild_id INTEGER NOT NULL,
    word TEXT NOT NULL,
    reading TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP,
    hit_count INTEGER DEFAULT 0,
    PRIMARY KEY (guild_id, word)
);

CREATE TABLE IF NOT EXISTS guild_ng_words (
    guild_id INTEGER NOT NULL,
    word TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, word)
);
```

#### `latency_incidents` (遅延・障害インシデント履歴)
```sql
CREATE TABLE IF NOT EXISTS latency_incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    guild_id INTEGER,
    incident_types TEXT,
    root_causes TEXT,
    incident_json TEXT NOT NULL
);
```

### 5.2 そのほかのテーブル

| 分類 | テーブル | 内容 |
| :--- | :--- | :--- |
| 辞書 | `user_dictionary` / `ai_suggested_words` | 個人辞書 / AI による読みの提案 |
| 効果音 | `sound_effects` | 言葉・鳴らす条件・音量・音の長さ（音声本体は `data/sound_effects/`） |
| ボイスクローン | `voice_clone_profiles` | 同意・状態・暗号化済みの鍵・共有設定・笑い声・テンション |
| | `voice_clone_samples` | 参照音声の候補（音声本体は暗号化ファイル） |
| | `voice_clone_shares` / `voice_clone_usage_audit` | 共有先（`grantee_user_id = 0` はサーバー全員）/ 日ごとの利用回数 |
| | `voice_clone_reports` / `voice_clone_collect_locks` | 通報 / 収集の排他制御 |
| | `custom_voices` | カスタム音声の名前・サーバー・公開状態・登録者 |
| Worker | `volunteer_tokens` / `volunteer_devices` / `node_setup_tokens` | 個人トークン（ハッシュ）/ 接続した PC / セットアップトークン |
| | `worker_settings` | ノードの自動停止の方針・使わないエンジン・所有者 |
| | `modal_workers` / `modal_usage_monthly` | Modal の接続設定（暗号化）/ 月ごとの使用量 |
| 連携 | `guild_webhooks` | 外部 Webhook（トークンはハッシュ） |
| 統計 | `tts_usage` / `tts_cache_savings` | 月ごとの合成文字数 / キャッシュで節約した文字数 |
| | `cache_metadata` / `metrics_history` / `playback_latency_history` | キャッシュ情報 / 負荷の履歴 / 再生遅延の履歴 |
| 内部 | `guild_member_cache` / `system_kv` / `schema_migrations` | メンバー名のキャッシュ / 汎用の保存領域 / 適用済みの DB 変更 |

---

## 6. WebUI & 内部 API 仕様

### 6.1 画面構成

| メニュー | ページ | 主な内容 |
| :--- | :--- | :--- |
| マイ音声設定 | 話者を選ぶ | 話者・速度・ピッチ・音量、別サーバーの設定の引き継ぎ |
| | マイボイスクローン | 同意、声の収集と候補の確認、共有する相手 |
| 辞書・NGワード・効果音 | サーバー辞書 / マイ個人辞書 / 共通辞書 / NGワード / 効果音 | 単語の読み方、伏せる言葉、音に置き換える言葉 |
| ボランティア参加 | − | 参加トークンの発行、導入コマンド |
| サーバー管理 | ボット設定 | 自動参加、読み上げ方、読み上げない条件・取り消し、翻訳、入退室・防災の通知、権限・障害の連絡先 |
| | 声の共有・カスタム音声 | マイボイスの共有の許可、音声ファイルからの話者の追加 |
| | メンバー音声設定 / Webhook | メンバーごとの設定の確認・変更、外部からの読み上げ |
| システム統制 | 稼働状況 / ログ | 遅延、負荷、接続中のサーバー、利用量、動作ログ |
| | Bot・冗長化 | Bot のトークン、招待 URL、Manager Node と待機ノードの追加 |
| | Worker・負荷分散 | Worker の追加と監視、Tier の優先順位、Modal |
| | ボイスクローン | 暗号鍵、推論エンジンのデプロイ、クラウド推論、カスタム音声の許可、通報 |
| | 音声モデル / キャッシュ | エンジンとモデルの更新、保存済み音声の診断・削除・事前生成 |
| | 外部連携・鍵 | Azure / Google、Worker の認証、Cloudflare Tunnel、早耳 Live、公開 URL、管理者パスワード |
| ヘルプ | − | クレジット表記、キャラクター一覧、使い方とコマンド |

「サーバー管理」はサーバー管理者と `admin_role_id` のロール、「システム統制」は Bot 全体の管理者に表示します。「声の共有・カスタム音声」はサーバー管理者だけが使えます。

### 6.2 認証とセキュリティ
- WebUI へのアクセスは、署名付きのセッション Cookie で保護します。有効期間は、Discord でのログインが 30 日、管理者パスワードでのログインが 7 日です。
- ログイン方法は、Discord OAuth2・Discord アプリでの承認・マジックリンク・管理者パスワードの 4 つです。
- 管理者パスワードは `.env` の `ADMIN_PASSWORD` です。5 分以内に 5 回間違えると、その IP アドレスからのログインを一時的に止めます。パスワードを変えると、変更前のセッションは無効になります。
- Bot トークンや API キーは、`TTSBOT_HA_SECRET` から作った鍵で暗号化して DB に保存します。
- 外部公開時は Cloudflare Tunnel 経由での暗号化通信を標準とします。

### 6.3 主要APIエンドポイント一覧

認証の「管理者」は Bot 全体の管理者です。「サーバー管理者」は対象サーバーの管理者で、設定画面の項目には `admin_role_id` のロールでも操作できるものがあります。

**システム・管理**

| メソッド | パス | 説明 | 認証 |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | 稼働確認 (HTTP 200) | 不要 |
| `GET` | `/api/stats` | Bot の稼働状態・接続 VC・キャッシュなどの統計 | サーバー管理者 |
| `GET` / `POST` | `/api/system/bots` | Bot トークンの一覧 / 追加・更新と接続 | 管理者 |
| `POST` | `/api/system/bots/{idx}/toggle` | 指定した号機の有効・無効 | 管理者 |
| `DELETE` | `/api/system/bots/{idx}` | 指定した号機のトークン削除と切断 | 管理者 |
| `GET` / `POST` | `/api/system/credentials` | API キーの一覧 / 保存と即時反映 | 管理者 |
| `GET` / `POST` | `/api/system/tier_routing` | Tier の優先順序 | 管理者 |
| `GET` | `/api/system/latency/incidents` | 遅延インシデントの履歴 | 管理者 |

**ユーザー・サーバー設定**

| メソッド | パス | 説明 | 認証 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/voices` | 使える話者の一覧（マイボイス・カスタム音声・共有された声を含む） | 要セッション |
| `POST` | `/api/preview` | 話者の試聴 | 要セッション |
| `POST` | `/api/me/voice` | 自分の話者・速度・ピッチ・音量 | 要セッション |
| `GET` / `POST` | `/api/config` | サーバー設定 | サーバー管理者 |
| `GET` / `POST` | `/api/dict` / `/api/ng` / `/api/me/dict` | サーバー辞書 / NG ワード / 個人辞書 | 要セッション（サーバー辞書と NG ワードの変更はサーバー管理者） |
| `GET` / `POST` | `/api/sound_effects` | 効果音の一覧・登録（変更と削除は `/api/sound_effects/{id}`） | 要セッション（変更はサーバー管理者と管理ロール） |
| `GET` / `POST` | `/api/sound_effects/library` | 効果音ライブラリの一覧・登録（試聴は `/audio`、まとめて追加は `/recommended`） | 要セッション（サーバー管理者と管理ロール） |
| `GET` / `POST` | `/api/webhooks` | 外部 Webhook の管理 | サーバー管理者 |
| `POST` | `/api/webhook/{webhook_id}` | 外部からの読み上げ（[3.12](#312-外部-webhook)） | Webhook トークン |

**ボイスクローン・カスタム音声**

| メソッド | パス | 説明 | 認証 |
| :--- | :--- | :--- | :--- |
| `GET` / `DELETE` | `/api/me/voice_clone` | 自分の状態の取得 / 同意の撤回と全データの削除 | 本人 |
| `POST` | `/api/me/voice_clone/consent` / `autocollect` / `approve` / `laugh` | 同意 / 自動収集 / 候補の承認 / 笑い声 | 本人 |
| `GET` / `POST` | `/api/me/voice_clone/tension` | テンション | 本人 |
| `GET` / `POST` | `/api/me/voice_clone/shares` | 共有先 | 本人 |
| `POST` | `/api/me/voice_clone/cloud_consent` | クラウド推論の許可 | 本人 |
| `GET` / `POST` | `/api/voice_clone/share_policy` | 「サーバー全員に許可」のスイッチ | サーバー管理者 |
| `GET` / `POST` | `/api/custom_voices` | カスタム音声の一覧・登録（YouTube は `/api/custom_voices/youtube`） | サーバー管理者 |
| `POST` | `/api/custom_voices/{id}/copy` | 別のサーバーへのコピー | 両方のサーバーの管理者 |
| `GET` / `POST` | `/api/admin/custom_voice/config` | カスタム音声の許可 | 管理者 |
| `GET` / `POST` | `/api/admin/voice_clone/cloud` | クラウド推論の全体設定 | 管理者 |
| `POST` | `/api/admin/voice_clone/deploy` / `stop` | 推論エンジンのデプロイ・停止 | 管理者 |
| `POST` | `/api/admin/voice_clone/emergency_stop_sharing` | 全共有の緊急停止 | 管理者 |

**Worker・HA・配信**

| メソッド | パス | 説明 | 認証 |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/worker/ws` | Worker の WebSocket 接続先 | Worker トークン |
| `GET` | `/api/stt/stream` | ゲーム PC への字幕配信（WebSocket） | セッションまたはトークン（LAN 内は省略可） |
| `GET` / `POST` | `/api/modal/workers` | Modal の接続設定 | 要セッション |
| `GET` | `/setup-worker.ps1` / `/setup-worker.sh` | Worker のセットアップスクリプト | 不要 |
| `GET` | `/setup-standby.ps1` / `/setup-standby.sh` | Slave のセットアップスクリプト | 不要 |
| `GET` | `/api/ha/status` | Master の状態 | HA Secret |
| `GET` | `/api/ha/db_snapshot` / `state_files_snapshot` / `code_snapshot` | Slave への同期データ | HA Secret |

---

## 7. キャッシュ & ログストレージ仕様

### 7.1 キャッシュ分離 (L1/L2 Dual LRU Storage & プロソディ署名付きキャッシュ)
- **L1/L2 2階層構造**:
  - ホストおよび cgroup メモリ上限に応じて自動スケーリング（16MB〜128MB、単一ファイル 256KB 以下）するオンメモリ L1 LRU キャッシュと、ディスク上の永続 L2 LRU キャッシュ（クラウド用 `/app/cache` 最大 10GB・目標 8.5GB / ローカル専用 `/app/cache_voicevox` 最大 20GB・目標 17GB）を組み合わせ、合成済みの音声を再利用します。
  - 上限は `config.yaml` の `storage` で変更できます。ディスクの空きが総容量の 10%（最低 3GB。20GB 以下のディスクでは 15%、最低 512MB）を下回らないよう、実際の上限は空き容量に応じて自動で下がります。
  - 空きが足りないときは、自前のエンジンで作り直せる音声（ローカル、ボイスクローン）から、使われていない順に削除します。作り直すと API の利用枠を使うクラウドの音声は、それでも足りない場合に削除します。
- **プロソディ署名付きキャッシュ分離 (案 A)**:
  - 全体プロソディを注入して分散合成されるローカルチャンクでは、**読み・アクセント核・疑問フラグ・ポーズ・約 0.75 半音刻み量子化 F0 ピッチ軌跡 (`int(round(math.log2(pitch) * 16))`)・境界無音長 (`0.02s` 等)** から生成した 12 桁の署名（`\x1f#ps:<sig>`）をキャッシュキーに含めます。
  - これにより、同一文字列であっても文頭（高め）と文中（低め）など抑揚が異なるキャッシュへの誤ヒットや単独キャッシュの汚染を防ぎつつ、同一文脈・同一イントネーションのパーツではキャッシュを再利用します（単独短文・定型挨拶・発言者名プレフィックス・クラウド TTS は従来キーのまま継続利用）。

### 7.2 ログローテーション (Two-Stage Hybrid Zstandard Rotation)
- ロギングハンドラ（`TwoStageZstdRotatingHandler`）により、ディスク消費とI/Oを制御。
- アクティブログファイルは最大3,000行に達した時点で直近100行を残して切り詰められ、超過分は `.zst`（Zstandard）形式で圧縮アーカイブされます。
- アーカイブ総容量が上限（1GB）に達した場合は、最古世代から自動パージされます。

---

## 8. 設定ファイルと環境変数

### 8.1 設定の場所
| 場所 | 内容 |
| :--- | :--- |
| `.env` | 秘密情報と、環境ごとの設定。見本は `.env.example` |
| `config.yaml` | 話者の定義・タイムアウト・キャッシュ容量・ストリーミングの初期値 |
| WebUI | Bot トークン・API キー・サーバーごとの設定。DB に保存し、再起動せずに反映 |

- `.env` を変更したら `docker compose up -d` でコンテナを作り直します。`docker compose restart` では反映されません。
- `config.yaml` はイメージに含まれます。変更したら `./update.sh --build` で再ビルドするか、ストリーミングの設定のように環境変数でも指定できる項目は `.env` で上書きします。

### 8.2 ストリーミングの段階導入フラグ
値は `off`（使わない）・`shadow`（結果をログに記録するだけで、動作は変えない）・`on` です。環境変数が `config.yaml` の `tts.streaming` より優先されます。

| 環境変数 | 同梱 `config.yaml` | 内容 |
| :--- | :--- | :--- |
| `STREAM_TL_SPECULATIVE` | `shadow` | 投機リクエストの締切を、再生の予定時刻から決める |
| `HEAD_ROUTE_EARLIEST` | `shadow` | 最初のパーツを、最も早く完了しそうなノードへ送る |
| `HEAD_DYNAMIC_LENGTH` | `shadow` | 最初のパーツの長さを自動で決める（`STREAM_TL_SPECULATIVE=on` のときだけ有効） |
| `CHUNK_SINGLEFLIGHT` | `on` | 同じパーツの二重合成を防ぐ |
| `MECARI_FINE_SPLIT` | `shadow` | アクセント句の境界で細かく分割する |
| `PROSODY_KANA_MODE` | `fallback` | `fallback` / `always` / `off`（[3.4](#34-音声合成階層--投機的並行フォールバック)） |

### 8.3 主な環境変数
| 環境変数 | 内容 |
| :--- | :--- |
| `ADMIN_PASSWORD` / `WEB_BASE_URL` | 管理者パスワード / 外部公開 URL |
| `HOST_WEB_PORT` | ホスト側のポート（既定 8088。コンテナ内は 8080） |
| `DISCORD_TOKEN` / `DISCORD_TOKEN_2`〜`_10` | Bot トークン（1 号機 / 2〜10 号機） |
| `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` / `DISCORD_REDIRECT_URI` | Discord ログイン |
| `ADMIN_USER_IDS` / `DISCORD_OWNER_USER_ID` | Bot 管理者 / 所有者の Discord ユーザー ID |
| `WORKER_SHARED_SECRET` | Worker の共有トークン |
| `TTSBOT_HA_SECRET` / `TTSBOT_HA_ROLE` / `TTSBOT_MASTER_URL` | HA の共有鍵 / 役割 / Master の URL |
| `CLOUDFLARE_TUNNEL_TOKEN` | Cloudflare Tunnel |
| `VOICE_CLONE_DATA_KEY` | ボイスクローンのマスター鍵（WebUI で作成する場合は不要） |
| `VOICE_CLONE_ENGINE_URL` / `VOICE_CLONE_ENGINE_SECRET` | 推論エンジンの接続先 / 共有鍵（WebUI からデプロイする場合は不要） |
| `HAYAMIMI_WS_URL` / `GEMINI_API_KEY` | 音声認識サーバー / 読みの提案と翻訳 |
| `VOICE_DENOISE_ENABLED` | `0` にすると、カスタム音声とマイボイスの雑音除去を使いません（既定は使用） |
| `GEMINI_MODEL` | 読みの提案に使うモデル（既定は `gemini-flash-latest`） |

---

## 9. 運用・保守・アップデート手順

### 9.1 安全なシステムのアップデート手順 (`update.sh`)
更新用のスクリプトを用意しています。切り替えのあいだは、Bot の再接続が終わるまで読み上げが止まります。

```bash
# 推奨: スクリプトによるアップデート実行
./update.sh
```

- **イメージの事前取得**:
  - 稼働中のコンテナを止めずに新しいイメージを取得し、停止するのはコンテナを切り替えるあいだだけにします。
- **HA誤昇格の防止 (Split-Brain Guard)**:
  - 更新開始時に `data/.ha_updating` シグナルを発行し、Standbyノードが更新による停止を障害とみなして昇格しないようにします。
- **ボランティア Worker への自動再起動通知**:
  - Master 本体の更新完了と同時に、接続中の全 Worker へ WebSocket 経由で更新通知を送信し、自動で最新環境へ追従させます。
- **データベース自動バックアップ**:
  - アップデート前に `data/` 直下の SQLite データベース（`*.db`）と設定（`*.json`）を `data_backup/` へ自動退避します。最新 10 回分を残し、それより古いものは削除します。残す回数は環境変数 `TTSBOT_BACKUP_KEEP` で変更でき、`0` で無制限になります。名前を変えたフォルダは削除しません。

| オプション | 内容 |
| :--- | :--- |
| `--build` | Docker Hub から取得せず、手元の `Dockerfile` からビルド |
| `--no-cache` | キャッシュを使わずにビルド（`--build` と併用） |
| `--skip-git` | `git pull` を行わず、いまのコードで更新 |
| `--clean` | 更新後に、使わなくなった古いイメージを削除 |

### 9.2 バックアップとリストア
- **手動バックアップ**:
  ```bash
  # 稼働中のまま、整合性のあるバックアップを作成
  sqlite3 data/bot.db ".backup 'data/bot_backup.db'"
  ```
- **ボイスクローンのデータ**: 参照音声とマスター鍵は `data/voice_clone/` にあり、`update.sh` の自動退避には含まれません。使っている場合は、このフォルダと `.env` も別に保管してください。DB だけを戻しても、鍵と音声ファイルがなければ声は使えません。
- **効果音のデータ**: 音声ファイルは `data/sound_effects/` にあり、こちらも `update.sh` の自動退避には含まれません。効果音ライブラリは GitHub から取得するため、使うときだけ外部への接続が必要です。取得したファイルは `data/sound_library/` に保存し、削除しても次に使うときに取得し直します。
- **リストア**: `docker compose stop app` で止め、`data/bot.db-wal` と `data/bot.db-shm` を退避してから `data/bot.db` を置き換え、`docker compose up -d app` で起動します。

### 9.3 障害対応 (Troubleshooting)
1. **BotがVCに接続しない場合**:
   - WebUI の「システム統制 → Bot・冗長化」で各号機のステータスが `Ready` になっているか確認します。
   - Discord Developer Portalで対象Botの `SERVER MEMBERS INTENT` および `MESSAGE CONTENT INTENT` が有効になっているか確認します。
2. **音声の遅延やアンダーランが発生する場合**:
   - WebUI の「システム統制 → 稼働状況」でインシデントの履歴を開き、自動分類された原因タグ（`WORKER_SLOW_CHUNK`, `TEXT_SPLIT_OVERHEAD` 等）を確認します。
   - リモートWorkerのネットワーク往復遅延およびGPU負荷状況を確認します。
3. **マイボイスやカスタム音声が既定の話者で読まれる場合**:
   - 「システム統制 → ボイスクローン」で、登録中のエンジンの状態を確認し、「全エンジンの疎通テスト」を実行します。
   - 「起動中」のときは、準備ができるまで既定の話者で読み上げます。
   - 共有された声の場合は、持ち主の共有設定と 1 日の上限（50 回）を確認します。
   - HA の Slave が昇格している間は使えません（[3.6.3](#363-監視と同期)）。
4. **YouTube からの取り込みに失敗する場合**:
   - YouTube 側の都合で一時的に失敗することがあります。時間をおいて試すか、音声ファイルで登録してください。
   - 続けて失敗する場合は、イメージを更新して `yt-dlp` を新しくしてください。
