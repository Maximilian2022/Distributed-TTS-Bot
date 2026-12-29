# Discord TTS Bot 動作仕様詳細説明書 (MANUAL)

本書は、分散型音声合成システム「Distributed-TTS-Bot」のシステム設計、コンポーネント動作仕様、ネットワーク通信プロトコル、データベース設計、および運用・保守手順に関する技術仕様書です。

---

## 1. システム概要と基本設計思想

本システムは、Discord の音声通話（Voice Channel）環境において、テキストメッセージを低遅延で合成・再生することを目的とした分散型 Text-to-Speech（TTS）システムです。

### 1.1 設計原則
1. **低遅延音声ストリーミング (Low-Latency Streaming)**
   - 句読点や終助詞、口語境界に基づくテキスト分割（スマートチャンキング）、先行並列推論、および 20ms PCM フレーム単位でのストリーミング供給により、文章全体の生成完了を待たずに音声再生を開始します。
2. **多層フェイルオーバー耐性 (Multi-Tier Resilience)**
   - 音声合成エンジンを外部クラウド、分散コンピュートノード、およびローカルエンジンに階層化し、上位プロバイダのタイムアウトやレート制限、ネットワーク障害時に透過的に下位プロバイダへフォールバックします。
3. **分散コンピュート構成とNAT越え通信**
   - 推論負荷の高いニューラル音声合成（VOICEVOX / COEIROINK / SHAREVOX 等）を外部のGPU搭載ノードへオフロード可能です。
   - ルーター配下や動的IP環境にあるノードからMasterへ外向き接続する WebSocket リバーストンネルを採用し、ルーターのポート開放を不要としています。
4. **動的Botプール管理 (Dynamic Bot Scaling)**
   - Discord APIの接続仕様（1 Botクライアントにつき全サーバー通じて同時1VC接続）に対応するため、最大10台のBotアカウントを動的にプール管理し、複数VCへの同時参加・負荷分散を実現します。
5. **高可用性 (HA) 冗長構成**
   - Master-Slave Active-Standby 構成を標準でサポートし、死活監視デーモン（HA Watchdog）による自動フェイルオーバーと、SQLiteオンラインバックアップによる継続的なデータ同期を提供します。
   - 同期スナップショットは高頻度ログ系テーブル（`metrics_history`・`cache_metadata`・`latency_incidents`・`playback_latency_history`）を除外し、事前フィンガープリント判定と短期キャッシュで SSD 書込・転送量を最小化します。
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
  - 高精度形態素解析器（SudachiPy Mode C）および Janome に加え、`google/mecari` C++ 共有ライブラリ (`libmecari_bridge.so`) に対し、プロセス起動時にウォームアップ処理（`warmup_morphological_tokenizers()` / `warmup_mecari()`）を実行。辞書インデックスや ICU データの事前展開により初回発話時のコールドスタート遅延を解消しています（共有ライブラリ未導入環境では既存の SudachiPy / Janome ルートへ安全にフォールバック）。
  - 本番 `Dockerfile` はコミット SHA 固定の専用 `Dockerfile.mecari`（`.github/workflows/build-mecari.yml`）から作成されたプリビルド成果物イメージ `madpiero/ttsbot-mecari:20261214`（約 42MB）を参照するため再ビルド時間が数十秒に短縮され、`--build-arg ENABLE_MECARI=0` 指定時および非 `amd64` 環境では自動的にスキップされます。
- **ハイブリッド漢字保持＆多段細粒度チャンキング (30文字ハードキャップ併用)**:
  - パターン A（漢字保持＋局所読み補助）を採用し、SudachiPy で高信頼な語を制約ピン止めしつつ `mecari` の制約解析で全体のアクセント句境界（`^`）と読みを算出。原則として漢字を残したまま英数字混在（例: `5s` → `ゴエス`）や OOV 難読漢字のみ局所補助します。
  - ローカル分散系エンジン（VOICEVOX / SHAREVOX / COEIROINK）利用時は `mecari` の `^` 境界に沿ったモーラ基準の細粒度分割（先頭目標 9 モーラ / 後続目標 13 モーラ / 最小 5 モーラ / 1 セグメント最大 6 チャンク、10 モーラ以下短文保護、連続 `^` 境界ポーズ `10ms`）を適用し（段階導入フラグ `MECARI_FINE_SPLIT` = `off` / `shadow` / `on`、既定 `off`。`config.yaml` では `tts.streaming.mecari_fine_split`）、クラウド TTS では従来粒度（句読点・スペース・スラング・終助詞・30 文字ハードキャップ）を維持します。
- **音声パイプラインストリーミング**:
  - 合成されたWAVデータ（16bit Mono PCM、48kHz/24kHz）をDiscord標準の 20ms フレーム（960サンプル）へ逐次変換して供給。
  - チャンク境界には自然な発話を促す無音PCM（100〜150ms）を自動挿入し、音切れやノイズの混入を防止します。

### 3.3 動的 4段階 Tier ルーティング (`TTSNodePool`)
接続されている各推論ノードのハードウェア構成（GPUの有無、常駐メモリ、ストレージ種別）を識別し、レイテンシと負荷のバランスに応じた最適なノードへタスクを割り当てます。

| Tier | 名称 | 特徴・用途 |
| :--- | :--- | :--- |
| **Tier 1** | **GPU + RAMDisk** | GPU高速推論とメモリ常駐モデルによる最速応答（最優先） |
| **Tier 2** | **CPU + RAMDisk** | メモリ常駐モデルによる高速推論。GPU負荷を温存しつつ迅速に応答 |
| **Tier 3** | **GPU + SSD** | 大容量モデルや多様な話者をカバーするGPU推論 |
| **Tier 4** | **CPU + SSD** | 汎用CPUとディスクモデルによる安定フォールバック |

- **エンジン別優先順位のリアルタイム制御**:
  - WebUI（「Bot & ノード管理」）から、エンジンごと（COEIROINK, VOICEVOX, SHAREVOX, 共通デフォルト）に Tier の優先順序を動的にカスタマイズ可能です。
- **話者モデル自動判定 (Smart Model Pinpoint Routing)**:
  - リモートノードが保有しているモデル情報（MYCOEIROINK等のUUIDを含む）を自動検出し、該当モデルが存在するノードへ優先してリクエストを振り分けます。

### 3.4 音声合成階層 & 投機的並行フォールバック
指定された話者のプロバイダに応じて、以下の優先順位と保護機構のもとで合成が実行されます。

| プロバイダ | 種別 | 認証 | フェイルオーバー条件 |
| :--- | :--- | :--- | :--- |
| **Edge-TTS** | クラウド (オープン) | 不要 | ネットワークタイムアウト (8秒)、HTTPエラー |
| **Azure Speech** | クラウド (高速) | APIキー + リージョン | キー未設定、401/403/429、タイムアウト (5秒) |
| **Google Cloud** | クラウド (高品質) | サービスアカウントJSON / APIキー | 認証不備、月間無料枠 (95万字) 超過ガード、429 |
| **VOICEVOX** | ローカル / 分散Worker | 共有トークン (Worker) | ノード未応答、VRAM枯渇、タイムアウト |
| **SHAREVOX** | ローカル / 分散Worker | 共有トークン (Worker) | ノード未応答、タイムアウト |
| **COEIROINK** | ローカル / 分散Worker | 共有トークン (Worker) | ノード未応答、タイムアウト |
| **OpenJTalk** | スタンドアロン (C言語) | 不要 | 外部通信を行わないローカルセーフティネット |

- **全体イントネーション 1 回解析からの並列分散合成 (`prepare_distributed_prosody`)**:
  - 複数の本文チャンクへ分散合成する際、名前プレフィックス（`c0`）の TTFS 0ms 送信を妨げずに全文で 1 回のみ `/audio_query`（COEIROINK は `/v1/estimate_prosody`）を実行します。
  - 厳密なモーラ数照合を通過した場合のみ各チャンクへスライス済みプロソディと短縮境界無音長（`prePhonemeLength` / `postPhonemeLength` = `0.02s`、連続境界 `pause_after_ms <= 15ms`）を注入し、各ワーカーへ `/synthesis` のみを並列投入します。WebSocket ワーカーは `supports_precomputed_query` フラグにより旧版ワーカーへは従来ペイロードのみを送る後方互換を維持します。
  - エンジン側との拍数・境界照合が不一致となった場合や `always` 検証指定時には、`PROSODY_KANA_MODE`（`fallback` [既定] / `always` / `off`、`config.yaml` では `tts.streaming.prosody_kana_mode`）に基づき、`mecari` 由来の AquesTalk カナ（VOICEVOX / SHAREVOX `/accent_phrases?is_kana=true`、句数境界厳密一致スライス）および COEIROINK `prosodyDetail` を生成して全体イントネーション分散を救済適用します（解析不能文字やエラー時は安全にチャンク別通常合成へフォールバック）。
- **投機的デュアルストリーミング (Speculative Dual-Streaming)**:
  - ローカル推論ノードの応答が締切までに得られない場合、クラウドエンジン（Azure）へ並行リクエストを発行し、先に完成した方を採用します。
  - `STREAM_TL_SPECULATIVE=on` のときの締切は、各パーツの再生予定時刻からクラウド応答マージン（0.68 秒）を引いた時刻で、再生の進行に合わせて再評価します。ギルド設定の「最大許容沈黙」（既定 1.5 秒、1.0〜2.5 秒）が、再生の順番が来てから最初の音が出るまでの上限になります。
  - `off` / `shadow` のときは従来どおり、合成開始からの秒数（ギルド設定 `speculative_timeout_seconds` を上限）で判定します。

### 3.5 モデレーション & 多層辞書システム
- **NGワードフィルタ (モデレーション)**:
  - ギルドごとに登録された不適切語・暴言をミリ秒単位で検知し、自主規制ピー音へ安全に自動置換します。
  - 最長一致スキャンアルゴリズムとインメモリキャッシュにより、部分一致の誤爆を防止しつつ遅延ゼロで処理します。
  - スラッシュコマンド（`/ng add`, `/ng delete`, `/ng list`, `/ng preset`）および WebUI の双方から管理可能です。
- **多層辞書システム**:
  - 発話者本人の **マイ個人辞書**（`/userdict add|delete|list` または WebUI）を最優先とし、**サーバー辞書**（`/dict`）、**全サーバー共通日本語/ゲーム用語辞書**、**O(1) 英語カタカナ辞書 + `e2k` オフライン未知語推論**、**ローカルTTS限定 `SudachiPy` × `mecari` ハイブリッド漢字保持・局所読み補助** の多段パイプラインで高精度な読み上げを実現します。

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
| 頻出キャッシュ同期 | 毎日 JST 5:00〜5:30、または WebUI から即時 | 再利用実績のある音声キャッシュを取得 |
| キャッシュ容量ガード | 1 時間ごと | Slave のディスク空き容量に応じて古いキャッシュを削除 |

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
- WebUI「Bot & ノード管理」の Manager Node 欄に表示されるワンライナーを、Slave にするサーバーで実行します。HA シークレットはワンライナーの引数（Windows は環境変数）として渡され、配信スクリプト自体には含まれません。
- **Zero-Config Standby (ゼロ設定待機系)**:
  - クラスタ共通の `TTSBOT_HA_SECRET` から導出した 256bit 鍵（AES-256-GCM）により、全認証情報（Discord Bot トークン、OAuth2 設定、Cloudflare Tunnel トークン、各種 API キー等）が Master のデータベース内で暗号化管理されます。
  - 毎分の DB スナップショット同期経由で副系（Slave）ノードへ安全に自動配布されるため、Slave 側の `.env` に各種トークンや API キーを手動設定する必要はありません。
  - **待機中・降格時のゼロフットプリント保護**: Standby 待機中はアプリ・トンネルコンテナが停止しており、ディスク上にも平文データは一切存在しません。Master 障害による昇格時のみメモリ上へ一時展開され、Master 復旧時の自動降格（Preempt Demote）に伴いコンテナ停止によってメモリから即時破棄されます。
- **Slave の `.env` 最小構成例**:
  ```env
  TTSBOT_HA_ROLE=slave
  TTSBOT_MASTER_URL=https://ttsbot.example.com
  TTSBOT_HA_SECRET=your_cluster_ha_secret
  ```
- `.env` を変更した場合は `docker compose -f docker-compose.slave.yml --profile standby up -d standby-watchdog` で Watchdog を再作成します（停止中の `app` は起動しません）。

### 3.7 レイテンシ監視 & インシデント解析 (`LatencyTracker`)
すべての発話において、発言検知から音声再生開始までの各工程（文分割、推論、ストリーミング供給）のミリ秒単位プロファイリングを実施します。

- **メトリクス指標**:
  - **TTFS (Time-To-First-Sound / Turn-TTFS)**: 発言受領から最初の20msフレームがVCへ送出されるまでの所要時間。
  - **RTF (Real-Time Factor)**: 合成所要時間 / 音声尺。
  - **Under-run (バッファアンダーラン)**: 再生中の音声フレーム枯渇回数。
- **インシデント自動分類**:
  - パフォーマンス低下が検知された場合、原因を自動タグ付けしてDBへ記録：
    - `TEXT_SPLIT_OVERHEAD`: 形態素解析・文章分割処理の遅延。
    - `WORKER_SLOW_CHUNK`: リモートWorkerノードの推論遅延。
    - `CLOUD_API_LATENCY_CHUNK`: 外部クラウドAPIのネットワーク・応答遅延。
    - `SHORT_TEXT_RTF_SPIKE`: 極短文特有の計算比率スパイク。
    - `VOICE_PIPELINE_STALL`: VC再接続や先行ストリーム待ち合わせによる待機。

---

## 4. 分散コンピュート & ボランティア Worker ネットワーク

コミュニティメンバーや外部拠点の余剰GPU/CPUリソースを安全に結集し、推論処理を分散する仕組みです。

### 4.1 通信仕様
- **ポート開放不要のアウトバウンド接続 (Outbound WSS)**:
  - 各WorkerからMasterの `/api/worker/ws` エンドポイントへ向けて外向きに WebSocket（WSS）接続を確立します。ルーターのポート開放や固定IPアドレスは不要です。
- **ゼロコピー・バイナリストリーミングプロトコル**:
  - 音声データの送受信には固定長ヘッダーを持つ独自バイナリフレームを採用しています：
    `[32-byte req_id][4-byte chunk_idx][1-byte flags][raw audio binary]`
  - JSONパースやBase64デコードのオーバーヘッドを完全に排除し、高速なデータ転送を実現しています。

### 4.2 Worker クライアントの実装形態
1. **Windows ネイティブ GUI ランチャー (`run_volunteer_gui.ps1`)**:
   - 初心者向けのGUI画面を備え、接続設定・エンジン検出・稼働ログを一元表示。
2. **バッチ / シェルスクリプト (`run_volunteer.bat` / `run_volunteer.sh`)**:
   - ダブルクリックまたは引数指定で即座にバックグラウンド起動。
3. **専用常時稼働クラスタ (Docker 版 / `setup-worker.ps1` / `setup-worker.sh`)**:
   - Dockerコンテナとして各エンジン（VOICEVOX, COEIROINK, SHAREVOX）とWorkerエージェントを自動起動。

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
```sql
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    command_prefix TEXT DEFAULT '!',
    max_text_length INTEGER DEFAULT 50,
    dedup_window_seconds REAL DEFAULT 5.0,
    dedup_max_length INTEGER DEFAULT 10,
    auto_join_vc_id INTEGER DEFAULT 0,
    auto_join_text_channel_id INTEGER DEFAULT 0,
    admin_role_id INTEGER DEFAULT 0,
    default_speaker TEXT DEFAULT 'nanami',
    read_username INTEGER DEFAULT 0,
    announce_vc_events INTEGER DEFAULT 0,
    speculative_timeout_seconds REAL DEFAULT 1.5,
    ignore_prefixes TEXT DEFAULT '[";", "；"]',
    volume REAL DEFAULT 1.0,
    disaster_volume REAL DEFAULT 1.0,
    enable_disaster_alert INTEGER DEFAULT 0,
    disaster_alert_channel_id INTEGER DEFAULT 0,
    disaster_jma_regions TEXT DEFAULT '',
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
```

#### `user_settings` / `guild_user_settings` (ユーザー個別・ギルド別設定)
```sql
CREATE TABLE IF NOT EXISTS user_settings (
    user_id INTEGER PRIMARY KEY,
    speaker_id TEXT NOT NULL,
    pitch TEXT NOT NULL DEFAULT '0%',
    speed REAL NOT NULL DEFAULT 1.0,
    volume REAL NOT NULL DEFAULT 0.8,
    strip_name_brackets INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS guild_user_settings (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    speaker_id TEXT NOT NULL,
    pitch TEXT NOT NULL DEFAULT '0%',
    speed REAL NOT NULL DEFAULT 1.0,
    volume REAL NOT NULL DEFAULT 0.8,
    strip_name_brackets INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (guild_id, user_id)
);
```

#### `guild_dictionary` / `guild_ng_words` (辞書 & モデレーション)
```sql
CREATE TABLE IF NOT EXISTS guild_dictionary (
    guild_id INTEGER NOT NULL,
    word TEXT NOT NULL,
    reading TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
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

---

## 6. WebUI & 内部 API 仕様

### 6.1 認証とセキュリティ
- WebUIへのアクセスはセッションCookieにより保護されます。
- パスワードは PBKDF2-SHA256 で暗号学的ハッシュ化され検証されます。
- 外部公開時は Cloudflare Tunnel 経由での暗号化通信を標準とします。

### 6.2 主要APIエンドポイント一覧

| メソッド | パス | 説明 | 認証 |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | システム稼働健全性チェック (HTTP 200) | 不要 |
| `GET` | `/api/system/status` | Botプール稼働状態、接続VC、メモリ、キャッシュ統計を取得 | 要セッション |
| `GET` | `/api/system/bots` | 登録済みBotトークン一覧と各号機の接続状態を取得 | 管理者 |
| `POST` | `/api/system/bots` | Botトークンの追加・更新・即時接続起動 | 管理者 |
| `POST` | `/api/system/bots/{idx}/toggle` | 指定号機の有効/無効切替（動的接続/切断） | 管理者 |
| `DELETE` | `/api/system/bots/{idx}` | 指定号機のBotトークン削除および切断 | 管理者 |
| `GET` | `/api/system/credentials` | 登録済みAPIキー・クレデンシャル一覧の取得 | 管理者 |
| `POST` | `/api/system/credentials` | APIキーの保存・即時ホットリロード | 管理者 |
| `GET` | `/api/worker/ws` | リモートWorkerノード用WebSocket接続エンドポイント | Worker Token |
| `GET` | `/setup-worker.ps1` | Windows Worker 自動セットアップスクリプト配信 | 不要 (LAN/WAN適応) |
| `GET` | `/setup-worker.sh` | Linux Worker 自動セットアップスクリプト配信 | 不要 (LAN/WAN適応) |
| `GET` | `/api/ha/status` | 主系HA状態確認用エンドポイント | HA Secret |
| `GET` | `/api/ha/db_snapshot` | 副系同期用 SQLite オンラインバックアップ取得 | HA Secret |

---

## 7. キャッシュ & ログストレージ仕様

### 7.1 キャッシュ分離 (L1/L2 Dual LRU Storage & プロソディ署名付きキャッシュ)
- **L1/L2 2階層構造**:
  - ホストおよび cgroup メモリ上限に応じて自動スケーリング（16MB〜128MB、単一ファイル 256KB 以下）するオンメモリ L1 LRU キャッシュと、ディスク上の永続 L2 LRU キャッシュ（クラウド用 `/app/cache` 最大 10GB・目標 8.5GB / ローカル専用 `/app/cache_voicevox` 最大 20GB・目標 17GB）を組み合わせて 0ms 即答を実現します。
- **プロソディ署名付きキャッシュ分離 (案 A)**:
  - 全体プロソディを注入して分散合成されるローカルチャンクでは、**読み・アクセント核・疑問フラグ・ポーズ・約 0.75 半音刻み量子化 F0 ピッチ軌跡 (`int(round(math.log2(pitch) * 16))`)・境界無音長 (`0.02s` 等)** から生成した 12 桁の署名（`\x1f#ps:<sig>`）をキャッシュキーに含めます。
  - これにより、同一文字列であっても文頭（高め）と文中（低め）など抑揚が異なるキャッシュへの誤ヒットや単独キャッシュの汚染を防ぎつつ、同一文脈・同一イントネーションのパーツでは 0ms ヒットを維持します（単独短文・定型挨拶・発言者名プレフィックス・クラウド TTS は従来キーのまま継続利用）。

### 7.2 ログローテーション (Two-Stage Hybrid Zstandard Rotation)
- ロギングハンドラ（`TwoStageZstdRotatingHandler`）により、ディスク消費とI/Oを制御。
- アクティブログファイルは最大3,000行に達した時点で直近100行を残して切り詰められ、超過分は `.zst`（Zstandard）形式で圧縮アーカイブされます。
- アーカイブ総容量が上限（1GB）に達した場合は、最古世代から自動パージされます。

---

## 8. 運用・保守・アップデート手順

### 8.1 安全なシステムのアップデート手順 (`update.sh`)
本番通話への影響を最小限に抑えるため、専用のアップデートスクリプトが用意されています。

```bash
# 推奨: スクリプトによるアップデート実行
./update.sh
```

- **事前Pullによる最小瞬断（約2秒）**:
  - 稼働中のコンテナを停止させずにバックグラウンドで最新イメージを事前ダウンロードし、コンテナ切り替え時間を約2秒に短縮します。
- **HA誤昇格の防止 (Split-Brain Guard)**:
  - 更新開始時に `data/.ha_updating` シグナルを発行し、Standbyノードが意図しないフェイルオーバーを起こす事故を防止します。
- **ボランティア Worker への自動再起動通知**:
  - Master 本体の更新完了と同時に、接続中の全 Worker へ WebSocket 経由で更新通知を送信し、自動で最新環境へ追従させます。
- **データベース自動バックアップ**:
  - アップデート前に `data/` 配下の SQLite データベースを `data_backup/` へ自動退避します。

### 8.2 バックアップとリストア
- **手動バックアップ**:
  ```bash
  # WALチェックポイントを実行して安全にオンラインバックアップ
  sqlite3 data/bot.db ".backup 'data/bot_backup.db'"
  ```

### 8.3 障害対応 (Troubleshooting)
1. **BotがVCに接続しない場合**:
   - WebUIの「Bot管理」画面で各号機のステータスが `Ready` になっているか確認します。
   - Discord Developer Portalで対象Botの `SERVER MEMBERS INTENT` および `MESSAGE CONTENT INTENT` が有効になっているか確認します。
2. **音声の遅延やアンダーランが発生する場合**:
   - WebUIの「インシデント履歴」画面を開き、自動分類された原因タグ（`WORKER_SLOW_CHUNK`, `TEXT_SPLIT_OVERHEAD` 等）を確認します。
   - リモートWorkerのネットワーク往復遅延およびGPU負荷状況を確認します。
