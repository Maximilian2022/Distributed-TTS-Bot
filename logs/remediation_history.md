## 2026-12-11 GPU Worker の COEIROINK 初回推論の異常終了・タイムアウト隔離と、読み上げ不能テキストのエラー記録の修正 (Agent v3.15.4)
- **事象**:
  1. Windows (Docker Desktop) の GPU Worker で、Speculative Prewarm による COEIROINK 合成が 2 台とも 15 秒で時間切れになった。ノードが一時隔離され、`COEIROINK 推論失敗・一時隔離` の管理者 DM が通知された。読み上げはクラウドへのフォールバックで継続した。
  2. 片方の Worker では、COEIROINK エンジンが `Could not load library libcudnn_cnn_infer.so.8. Error: libcuda.so: cannot open shared object file` を出して異常終了 (core dumped) し、コンテナが自動再起動していた。
  3. 読み上げる文字が無いメッセージで、`Refusing to save corrupted or silent audio ... Audio too small (0 bytes ...)` と `Error synthesizing/playing audio` が ERROR として記録されていた。
- **原因**:
  1. **libcuda 互換性**: WSL2 の一部 GPU ドライバーでは、コンテナに `libcuda.so.1` しか公開されない (ドライバーストア配下のパス)。cuDNN 8 は無印の `libcuda.so` を dlopen するため、初回の畳み込み推論で異常終了していた。`libcuda.so` も公開されている Worker では発生しない。
  2. **初回推論の GPU 初期化**: GPU 版 COEIROINK は、エンジン起動後の初回推論で CUDA 初期化と話者モデルのロードが重なり、20〜26 秒かかる (2 回目以降は 0.1〜0.8 秒)。Master の COEIROINK 合成タイムアウト (15 秒) を超えていた。GPU Worker の COEIROINK は利用頻度が低く、エンジン起動後に最初に来た要求が毎回これに当たっていた。
  3. **空チャンク**: `!!`、`…`、絵文字のみ、全角空白のみ等のテキストは、`TextCleaner.split_into_chunks_async()` が 0 チャンクを返す。`get_audio_path()` は 0 個の音声を連結した空 WAV をキャッシュに保存しようとして弾かれ、例外になっていた。
- **実施内容**:
  1. `src/web/server.py` (Worker 構成マニフェストの COEIROINK `entrypoint_sh`)、`src/web/static/setup-worker.sh`、`src/web/static/setup-worker.ps1`: `ldconfig` で `libcuda.so` が解決できず `libcuda.so.1` だけが見える場合に、`/opt/cuda-compat/libcuda.so` へ互換リンクを作り、`LD_LIBRARY_PATH` の先頭に追加するようにした。`TARGET_MANIFEST_VERSION` を `2026.12.11.1` に更新し、相乗り自動更新で COEIROINK コンテナを再ビルドさせる (ダウンロード層はビルドキャッシュを再利用)。
  2. `src/web/static/agent.py`: Watchdog が COEIROINK の健全性を確認するたびにコンテナの `State.StartedAt` を確認し、GPU Worker で新しい起動を検知したら、短い合成を 1 回行うウォームアップを予約するようにした (`_maybe_schedule_coeiroink_warmup()` / `warmup_coeiroink_engine()`、タイムアウト 120 秒)。2 回連続で失敗したら 1 時間は試さず、クラッシュループを防ぐ。`AGENT_VERSION` を `3.15.4` に更新した。
  3. `src/tts/base.py` / `src/tts/manager.py` / `src/cogs/vc_handler.py`: `NothingToSpeakError` を新設した。`get_audio_path()` は 0 チャンクのときにこれを出し、空 WAV を保存しない。再生ループではこれを debug ログでスキップする。チャンクがあるのに有効な音声が 1 つも無い場合 (空キャッシュ等の異常) は、従来どおりエラーとする。
- **検証**:
  - 本番の該当 Worker の COEIROINK コンテナ内に、同じ互換リンクを手動で作成して合成した。異常終了せずに成功した (初回 25.7 秒、2 回目 0.14 秒)。このリンクは今回の構成更新でコンテナを再作成した時点で、恒久対策に置き換わる。
  - `tests/test_coeiroink_gpu_warmup_and_empty_text.py` (8件) を追加した。互換リンクの生成・非生成 (`libcuda.so.1` のみ、両方あり、CPU)、ウォームアップの起動ごと 1 回の実行・CPU Worker の除外・連続失敗時の抑止と解除、読み上げ不能テキストで保存せず `NothingToSpeakError` を出すことを確認した。サンドボックス隔離コンテナで全 305 件に合格した (`Ran 305 tests`, OK)。
- **展開後に判明した不具合と追加対策 (Agent v3.15.5)**:
  - **事象**: 最初に更新された Worker で、構成再適用後の COEIROINK コンテナに新しい起動スクリプトが入っていなかった。また、ウォームアップが HTTP 422 で 2 回失敗して停止した。残りの Worker は VC 利用中のため更新待ちで、影響はなかった。
  - **原因**:
    1. 構成再適用は、エンジンコンテナを削除してから `docker compose up -d --build` を実行する。その間に Agent の Watchdog がコンテナの消失を検知し、`--build` 無しの `docker compose up -d <service>` で 3 エンジンを並行して復元した。再ビルド側の compose は rc=137 で失敗し、コンテナは旧イメージ (旧 `entrypoint.sh`) から作られた。Watchdog も `/engine/start` も、更新ロック (`_update_lock`) を確認していなかった。
    2. 自己更新は新しい `agent.py` を書き込んだあと、稼働中の旧プロセスのまま構成を再適用して再起動する。そのため、Agent と構成を同時に更新すると、1 の修正が入る前の Watchdog のまま再適用が走る。
    3. ウォームアップと WebSocket トンネル経由の合成 (`synthesize_local()`) の COEIROINK ペイロードに、v2 API の必須項目 `prePhonemeLength` / `postPhonemeLength` / `outputSamplingRate` が無かった (トンネル経由の欠落は以前から)。テストの擬似エンジンが必須項目を検査していなかったため見逃した。
  - **対策**:
    1. `src/web/static/agent.py`: Watchdog は更新ロック中、エンジンの監視・復元と compose ヘルパーの掃除を止める。`/engine/start` は更新ロック中に HTTP 409 を返す。COEIROINK ペイロードに必須項目を追加した。`AGENT_VERSION` を `3.15.5` に更新した。
    2. `src/web/server.py`: 段階更新を導入した。`FULL_RECONFIG_MIN_AGENT_VERSION` (3.15.5) より古い Agent が Agent と構成の両方の更新を必要とする場合、まず構成を据え置いた目標 (`target_manifest_version` = 現在値) を返して Agent のみを更新させる。新しい Agent の更新完了を確認したら、ドレインを維持したまま構成再適用の許可を続けて発行する。`TARGET_MANIFEST_VERSION` を `2026.12.11.2` に更新し、最初の Worker でも再ビルドをやり直させる。
  - **検証**: 擬似 COEIROINK に必須項目の検査を加えた。トンネル経由のペイロードの必須項目、更新中の `/engine/start` 拒否、段階更新の判定と構成再適用許可の 1 回だけの発行のテストを追加した。サンドボックス隔離コンテナで全 309 件に合格した (`Ran 309 tests`, OK)。

## 2026-12-10 COEIROINK モデル同期でバージョン付きモデル名が 400 拒否される不具合の修正
- **事象**:
  - Worker Agent の起動時のモデル同期で、`/api/worker/models/manifest/<name>` と `/api/worker/models/download/<name>` が、`ameno-2.0.0` のような名前に `.` を含むモデル (18 モデル中 14 モデル) で HTTP 400 (`Invalid model name`) を返していた。既存の Worker は全モデルを保有済みだったため読み上げへの影響は無かったが、該当モデルでは次の処理が動いていなかった。
    - 新規 Worker への配布
    - SHA-256 マニフェストによる破損検知と差分修復
    - Worker にだけあるモデルの Master への逆同期
- **原因**:
  - Master 側のモデル名検証が汎用の `is_safe_identifier()` (英数字・`_`・`-` のみ許可) を使っていた。Worker Agent 側は `.` を許可しているため、両者の判定が食い違っていた。2026-10-22 の CodeQL 対応で検証を導入したときから続いていた。
- **実施内容**:
  1. `src/utils/security.py`: モデルフォルダ名専用の `is_safe_model_name()` を新設した。`.` を名前の途中でだけ許可し、先頭・末尾の `.`、`..`、パス区切り文字、129 文字以上は拒否する。ノード ID 等の汎用識別子の検証 (`is_safe_identifier()`) は変更していない。
  2. `src/web/server.py`: モデルの manifest / file / download / upload / chunked upload の各エンドポイント、Worker からの Pull、双方向差分計算 (`_compute_coeiroink_model_diff()`) のモデル名検証を `is_safe_model_name()` に置き換えた。
- **検証**:
  - `tests/test_model_name_validation.py` (7件) を追加した。バージョン付き名の受け入れ、危険な名前の拒否、manifest エンドポイントの 200/400/404、差分計算への反映を確認した。サンドボックス隔離コンテナで全 292 件に合格した (`Ran 292 tests`, OK)。
- **展開後に判明した副作用と追加対策 (Agent v3.15.3)**:
  - **事象**: 修正を展開すると、Worker にだけあった 2.9GB のモデルが逆同期の対象になった。Master が 1 台の Worker から Pull を始めた一方、全 Worker にもハートビートのたびに Push を指示していた。Master は「同期中」として HTTP 202 を返していたが、Agent はこれを成功扱いにしてクールダウンを解除していた。その結果、各 Worker がハートビートのたびに 2.9GB の tar 作成と送信を繰り返し、約 20 分間で 80 回以上の送信が発生した。Master と同居する Worker のディスク書き込みで Master ホストの I/O が飽和し (IO pressure 約 70%)、Master の Pull 自体も 12KB/s まで低下した。Agent は tar をイベントループ上で同期的に作成していたため、作成中は応答できず、Master の直接到達性確認が失敗していた。読み上げの要求がほとんど無い時間帯で、隔離や読み上げの失敗は発生しなかった。
  - **緊急対処**: 同一ホストの Worker が保有する同じモデルを Master のモデルディレクトリにコピーし (`metas.json` を最後に配置)、Master が保有済みと判定するようにした。Worker からの送信はすぐに止まり、I/O 負荷も解消し、Master の Pull もその後 3 分で完了した。
  - **恒久対策**:
    1. `src/web/server.py`: `_filter_models_for_worker_push()` を新設した。Master が取得中のモデルと、Master が直接 Pull できる Worker のモデル (Pull 失敗のクールダウン中を除く) を、Worker への Push 指示から除外する。登録応答とハートビート応答の両方に適用した。
    2. `src/web/static/agent.py`: Push アップロードで HTTP 202 (Master 側で同期中) を受けたら、10 分間のクールダウンを設定するようにした。tar 作成は `asyncio.to_thread()` で別スレッドに移した。
    3. `src/version.py`: `AGENT_VERSION` を `3.15.3` に更新した。
  - **検証**: Push 指示の絞り込み (3件) と、Agent の 202 時のクールダウン・200 時の解除 (2件) のテストを追加した。サンドボックス隔離コンテナで全 297 件に合格した (`Ran 297 tests`, OK)。

## 2026-12-09 WS トンネル経由ノードの「LocalEngine 推論失敗・一時隔離」連続発生の原因特定と恒久対策 (Agent v3.15.2)
- **事象**:
  - Windows (Docker Desktop) の GPU Worker で、`LocalEngine 推論失敗・一時隔離` の管理者 DM が繰り返し通知された。失敗した要求はフォールバック経路で合成されていたため読み上げは継続していたが、遅延とクラウドフォールバックが増えていた。
- **原因**:
  1. **WS トンネル経由の合成でエンジン接続先が `127.0.0.1` 固定**: `agent.py` の `synthesize_local()` が `http://127.0.0.1:<port>` を固定で使っていた。Docker Desktop ではエージェントとエンジンが別の Docker ネットワークにあり、エージェントコンテナ内の `127.0.0.1` からエンジンへ到達できないため、トンネル経由の合成が必ず `Connect call failed` になっていた (ヘルスチェックは `127.0.0.1 → LAN IP → host.docker.internal` の順で試すため正常に見えていた)。
  2. **一過性の到達不能でトンネルが開始され、回復後も残留**: Master の直接到達性プローブ (`/health`、1.5秒) が1回失敗しただけで `ws_tunnel_required` が返され、トンネルが開始された。HTTP ノードの `is_direct_reachable` が一時的に False になっていたため重複登録チェックをすり抜け、WS ノードが HTTP ノードと並んでプールに登録され、到達性が回復してもそのまま残っていた。
  3. **通知のエンジン名**: WS ノードの仮想 URL (`ws://<node_id>`) にはポートが無く、エンジン名が `LocalEngine` と表示されていた。
- **実施内容**:
  1. `src/web/static/agent.py`: エンジン接続先をヘルスチェックと同じ候補順で解決する `engine_request()` を新設した。接続確立に失敗したホストだけ次の候補へフォールバックし、到達できたホストをポート単位でキャッシュする (接続後のタイムアウトや HTTP エラーではフォールバックせず、合成の重複実行を避ける)。`synthesize_local()`、COEIROINK 話者数検査、更新後ヘルスチェック待機の `127.0.0.1` 固定箇所を置き換え、Watchdog とエンジン起動時のヘルスチェック成功ホストも記録するようにした。
  2. `src/web/static/agent.py`: Master が直接到達可能と3回連続で応答した場合に WS トンネルを自ら停止する `_apply_tunnel_directive()` を追加した。
  3. `src/web/server.py`: 直接到達性プローブにヒステリシスを導入した。直前まで到達可能だったノードは、通信例外が3回連続するまで直接 HTTP を維持する (node_id 不一致は従来どおり即時判定)。また、ハートビートで直接到達が確認されたクラスタ Worker に WS トンネルノードが残っていればプールから退役させる (ボランティアノードは対象外)。
  4. `src/tts/node_pool.py` / `src/tts/ws_node_adapter.py`: `mark_failed()` に `engine_name` を追加し、隔離通知に実際の要求エンジン名と `(WSトンネル)` を表示するようにした。
  5. `src/version.py`: `AGENT_VERSION` を `3.15.2` に更新し、ハートビート相乗り自動更新で各 Worker に配信する。
  6. `src/tts/coeiroink_models.py` (CI 修正): `get_status()` がモデルディレクトリを作成・走査できない環境 (`/app` の無い GitHub Actions ランナー) で例外を出し、`/api/system/models/status` が 500 を返していた。このため 2026-11-27 以降 CI の `test_s2_4` が失敗し、リリースが止まっていた。作成・走査できない場合は未導入として返すよう修正した。
- **検証**:
  - `tests/test_ws_tunnel_engine_routing.py` (14件) を追加した。モデルディレクトリを作成できない条件 (`COEIROINK_MODEL_DIR` を作成不可のパスに指定) でも全件合格した。サンドボックス隔離コンテナで全 285 件に合格した (`Ran 285 tests`, OK)。

## 2026-12-02 13:04 HA切り戻し（フェイルバック）不全および外部公開502障害の本番復旧と恒久対策
- **背景・原因**:
  - **事象1（切り戻し不全・Split-Brain 残存）**: 主系（MasterUbuntu: `192.168.11.245`）の `07:00` 停止に伴い副系（MasterDebian: `192.168.11.248`）へフェイルオーバーした後、`07:07`・`08:59` の Debian OS 再起動時に `docker-compose.slave.yml` の `restart: unless-stopped` によって `ttsbot-app` / `ttsbot-slave-tunnel` が自動起動された。一方、`src/ha_watchdog.py` が起動時に実コンテナ状態を見ず `self.current_state = "standby"` で初期化していたため、主系復旧後も `demote_to_standby()`（切り戻し）が一度も発火せず起動し続けていた。
  - **事象2（公開URL `502` エラー）**: 主系側で `07:20〜07:21` に Watchtower 処理と同時期に `ttsbot-tunnel-1` が消滅した一方、Debian 側に残存していた `ttsbot-slave-tunnel`（11/1 版の旧 `docker-compose.slave.yml` に `ttsbot` ネットワークエイリアスが欠如）がトラフィックを受けて `lookup ttsbot: no such host` となっていた。
  - **事象3（フェイルオーバー時 Bot 起動失敗）**: Debian / CentOS 両副系の `ttsbot-app` コンテナが `2026-10-26` 版イメージ（暗号化 `enc:v1:` 復号対応前）のまま残っており、`docker-compose.slave.yml` の `app` サービスに `./src:/app/src` マウントも無かったため、フェイルオーバー時に全 Bot が `Improper token has been passed` で停止していた。
  - **事象4（SQLite メンテナンス警告）**: `src/database.py` の `maintenance()` が `pending_playback_queue` テーブルの時刻カラムを `saved_at` ではなく `created_at` として参照し、5分ごとに警告が出ていた。
- **実施内容**:
  1. **本番即時復旧（通話無停止）**:
     - MasterDebian 上で残留していた `ttsbot-app` / `ttsbot-slave-tunnel` を強制停止（Standby 戻し）。
     - MasterUbuntu の `ttsbot-app-1` を停止せず、`docker compose --profile tunnel up -d --no-deps tunnel` で `ttsbot-tunnel-1` を復旧し、`https://ttsbot.kenko.land/health` の HTTP `200 OK` 復帰を確認。
  2. **HA Watchdog 切り戻し自己修復 (`src/ha_watchdog.py`, `tests/test_ha_watchdog.py`)**:
     - `DockerSocketClient.is_container_running()` / `has_running_active_containers()` および `HAWatchdog._reconcile_initial_state()` を新設し、Watchdog 再起動（OS 再起動・`os.execv` 自己更新含む）時に稼働中の `app` / `tunnel` コンテナを実測して `current_state` を `"active"` に自動復元。
     - `run_loop()` の Master 健全分岐で `self.current_state == "active" or slave_running` の場合に必ず `demote_to_standby()` を実行するよう強化。`demote_to_standby()` でも `-f docker-compose.slave.yml` 明示、および `has_tunnel` フラグに依存せず稼働中 `tunnel` コンテナを必ず停止対象へ含めるよう是正。
     - `promote_to_active()` の Docker Socket フォールバック時に `TUNNEL_TOKEN` 未注入・不一致の既存 `tunnel` コンテナを検知して `ensure_tunnel_container()` で自動再生成するよう強化。
  3. **Slave Compose / セットアップ改善 & 両待機系ノード同期 (`docker-compose.slave.yml`, `src/web/static/docker-compose.slave.yml`, `src/web/static/setup-standby.sh`, `docker-compose.yml`)**:
     - `app` サービスへ `- ./src:/app/src` マウントを追加し、`app` / `tunnel` のリスタートポリシーを `unless-stopped` から `on-failure:3` へ変更（OS 再起動時の勝手起動防止）。`setup-standby.sh` も `-f docker-compose.slave.yml` 明示＆`create --force-recreate` 対応へ更新。
     - 主系 `docker-compose.yml` の `app` / `tunnel` に `com.centurylinklabs.watchtower.enable=false` ラベルを付与。
     - MasterDebian (`192.168.11.248`) と MasterCentos (`192.168.11.244`) へ最新イメージ（`madpiero/ttsbot:latest`）および最新ファイル一式を同期し、`app` / `tunnel` を停止（`Created`）状態で再生成、`standby-watchdog` を最新版へ切り替え完了。
  4. **DB メンテナンスクエリ修正 (`src/database.py`, `tests/test_reaudit_fixes_and_userdict.py`)**:
     - `maintenance()` の `pending_playback_queue` パージ条件を `created_at` → `saved_at` に修正し、単体テストを追加。
- **検証・本番反映結果**:
  - `bash -n src/web/static/setup-standby.sh`、`docker compose` 設定検証、`diff -u docker-compose.slave.yml src/web/static/docker-compose.slave.yml` 一致確認完了。
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover -s tests -p "test_*.py"`): **全 271 件合格** (`Ran 271 tests in 15.501s`, OK)、一時コンテナ・データの自動破棄（ゼロフットプリント）確認済み。
  - 本番ローリングアップデート (`./scripts/rolling_update.sh`): **1.3秒** の最小瞬断で `ttsbot-app-1` `healthy` 復帰、`ttsbot-tunnel-1` 無停止維持、`https://ttsbot.kenko.land/health` HTTP `200 OK`、MasterDebian / MasterCentos 両 Standby Watchdog 稼働・DB 同期正常を確認完了。

## 2026-11-27 06:46 第2回PJ全体再監査に基づく全28項目（S2-1〜S2-7・B2-1〜B2-8・P2-1〜P2-5・M2-1〜M2-8）一括改修およびユーザー個人辞書 (`/userdict`)・`/help` 新規実装・本番反映
- **背景・目的**:
  - 第1回監査反映後の再監査で特定された全28項目（セキュリティ7件・機能不具合8件・高速化5件・欠落補完8件）について、超低遅延読み上げ・リアルタイムSTT・マルチノード分散GPU協調・HA無停止運用の要件を満たす形で一括改修を実施。
  - ユーザー合意に基づき、①全28項目（P0/P1/P2すべて）の一括対応、②モデル導入状況・プロファイラ統計・キャッシュ容量サマリはギルド管理者にも閲覧許可しつつ、他サーバーの発言本文や `.wav` 音声を含むキャッシュ一覧/試聴/削除/スキャン・モデル更新・レイテンシリセット/インシデント生履歴はシステム最高管理者 (`_require_admin`) のみに厳格制限、③`/help` コマンドおよびユーザー個人専用辞書（`/userdict` ＋ WebUI「マイ個人辞書」＋ 発話者最優先辞書適用）を新規実装。
- **実施内容**:
  1. **Webセキュリティ・2階層認可・XSS排除・セッション強化 (`src/web/auth.py`, `src/web/server.py`, `src/web/templates/index.html`, `src/web/static/app.js`)**:
     - **S2-1**: `_is_valid_worker_or_setup_token` 共通検証ヘルパーを導入し、WAN ミドルウェアと `/api/worker/heartbeat`・`manifest`・`models/list|manifest|file|download` 全ハンドラで DB 実在照合を統一（偽造 `cwtok_` バイパス遮断＆正規 `cwtok_` Heartbeat 許可）。`models/download` の `tar` サブプロセス `finally` 確実終了も実装。
     - **S2-3**: `app.js` に `safeEncodeAttrUri()`（`!'()*` を含む完全エスケープ）と `safeExternalUrl()`（`http:`/`https:` 限定）を導入し、NGワード・単語辞書のシングルクォート属性脱出 XSS を根絶。新規個人辞書 UI (`loadUserDict`) は `createElement` + `textContent` のみで構築。
     - **S2-4**: `/api/cache/files|audio|file|delete_batch|scan`・`/api/system/models/update`・`/api/mycoeiroink/sync`・`/api/system/latency/reset|incidents` を `_require_admin` 限定に変更し、WebUI 表示制御も連動。
     - **S2-5 & S2-6**: `api_ha_broadcast_update` のプライベートIP無認証許可を廃止、WAN 管理許可リストへ `/api/worker/kick`・`/api/worker/broadcast_update` を追加、Cookie 認証時は `/api/worker/*` にも WAN CSRF 検証を適用。Discord App Login 要求で `is_user_in_bot_guilds` 検証を必須化、Hayamimi 疎通テストで DNS 解決後 IP の SSRF 検証を追加、OAuth 通信タイムアウト (`10s`) と `//` リダイレクト防止を追加。
     - **S2-7 & M2-7 & B2-2**: `_get_client_ip` による WAN レート制限バケット分離、`_is_https_request` による LAN HTTP / WAN HTTPS 自動 `Secure` Cookie 制御、`Content-Security-Policy` ヘッダ付与、管理者パスワード変更時の指紋バージョン (`pv`) 照合による旧 `uid=0` セッション即時失効（および変更者本人への新 Cookie 即時再発行）、クレデンシャル保存時の `AttributeError` 修正を実装。
  2. **ユーザー個人辞書 (`/userdict`)・`/help`・設定リロード保護・コマンド権限統一 (`src/database.py`, `src/config.py`, `src/cogs/commands.py`)**:
     - **M2-3 & M2-8 (個人辞書・`/help`)**: SQLite `user_dictionary` テーブル＋インメモリキャッシュ＋CRUD API、WebAPI `/api/me/dict` (`GET`/`POST`/`DELETE`)、WebUI「マイ個人辞書」カード、Discord `/userdict (add|delete|list)` グループ（1人最大200件、登録・削除時キャッシュ自動パージ）、および権限連動ガイド `/help` スラッシュコマンドを新設。
     - **S2-2 & B2-6**: `AppConfig.reload()` で動的ローカル話者（COEIROINK/VOICEVOX/SHAREVOX 等）および非空シークレットを保持可能にし、`api_reload_config` と `/reload`（システム最高管理者限定化）の両方で DB 暗号化クレデンシャルと話者一覧を再適用。`load_config()` で `hidden` フラグを読み込み、`VoiceSelectView` で `hidden` / `edge` ボイスを除外。
     - **M2-5 & M2-6**: `commands.py` の権限判定をシステム最高管理者とギルド管理者の2系統に整理し、`/join` で同一テキストチャンネルへの複数号機重複バインドを防止。`Database.maintenance()` に失効トークン・孤児キュー掃除および複合インデックスを追加。
  3. **マルチBot・分散Worker・TTS/STT不具合修正と高速化 (`src/main.py`, `src/bot_pool.py`, `src/resource_manager.py`, `src/cogs/vc_handler.py`, `src/tts/*`, `src/stt/*`, `src/utils/*`, `src/cache_prewarm.py`, `config.yaml`)**:
     - **B2-1 & B2-3 & B2-7**: サブBot起動時にも `WebDashboardButtonView` を登録、`ResourceManager.stop_idle_monitor()` 実装、`shutdown_all()` での `STTManager.stop_all()` 安全フラッシュ停止、`enabled` / `not is_ws` フィルタと HTTP セッション再利用を追加。`node_pool.py` で空き GPU 稼働中の下位 CPU コンテナ不要起動を抑止し、`wake_up_nodes` 1台起動即復帰・`try_remote_start` の `success==True` 検証を導入。`WSWorkerNode.supports_model` でモデルディレクトリ名と UUID の相互照合を実装。
     - **B2-4 & B2-5 & M2-4 & P2-5 (STT)**: `STTManager` を `(guild_id, bot_index)` ペア管理に対応させ同一ギルド複数VCでの独立稼働を実現（永続化キーの後方互換も維持）。`SpeechDispatcher` の翻訳保持を言語別辞書 (`translations: Dict[str, str]`) に拡張して2言語同時翻訳上書き消失を解消し、`AllowedMentions.none()` を付与。`VoiceStreamReceiver` に WS フック自動再装着・`self_deaf=False` 自動解除・SSRC マップ上限掃除・RMS 計算軽量化、`HayamimiSession` にマイクロバッチ送信を導入。
     - **P2-1〜P2-4 & M2-2**: キャッシュヒット統計をライトビハインド集約バッファ（Read-your-writes 自動フラッシュ付き）化して SQLite コミット頻度を大幅削減。`split_into_chunks_async` での `local_text` 一括事前計算、第0チャンク最優先起動＆先行合成セマフォ制限、`SafeAsyncQueue(maxsize=50)` 保護、個人辞書のサーバー辞書最優先マージ、`WorkerLogCollector` の `asyncio.to_thread` 非同期化、`_CTX_WORKER_LABELS` (`ContextVar`) による並列合成ラベル分離、`cloud_task` 敗北時キャンセル、`GoogleTTSClient` gRPC チャネル `close()`、`config.yaml` の `az_margin_seconds: 0.68` & `chunk_singleflight: "on"` 同期を実施。
  4. **HA運用状態ファイル同期・パッケージング・ドキュメント・単体テスト (`src/ha_watchdog.py`, `Dockerfile`, `src/web/static/docker-compose.slave.yml`, `src/web/static/setup-standby.sh`, `.env.example`, `README*.md`, `MANUAL.md`, `tests/test_reaudit_fixes_and_userdict.py`)**:
     - **M2-1 & B2-8**: Master `/api/ha/state_files_snapshot`（ETag 304・gzip圧縮）と `HAWatchdog.sync_state_files_snapshot()` により `data/*.json` 状態ファイルを Standby 側へ自動アトミック同期。`Dockerfile` へ `COPY tools/ ./tools/` を追加し、Standby セットアップスクリプト・Compose テンプレート・`.env.example`・日英 README・MANUAL を最新仕様へ更新。
     - **単体テスト**: セキュリティ境界・2階層権限・パスワード変更時旧セッション失効・個人辞書 CRUD/優先順位・HA 状態同期・ライトビハインド統計・GPU起動抑止・STT 2言語/マルチVC分離等を網羅する新規テストスイートを追加。
- **検証・本番反映結果**:
  - `node --check src/web/static/app.js`、`bash -n src/web/static/setup-standby.sh`、`python3 -m py_compile` 構文チェック全件合格。
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover -s tests -p "test_*.py"`): **全 268 件合格** (`Ran 268 tests in 17.948s`, OK)、一時コンテナ・一時データの完全自動破棄（ゼロフットプリント）を確認済み。
  - 本番反映実施: `./scripts/rolling_update.sh --build` により裏で最新イメージをビルド完了後、`.ha_updating` 保護下で **1.4秒** の最小瞬断切り替えを実施。`ttsbot-app-1` `healthy` 復帰、`/health` HTTP 200 OK (`status="ok"`, `is_ready=true`, `guilds_count=2`, `workers.count=12`)、Cloudflare Tunnel 無切断維持、Bot #1〜#5 全号機接続および Worker Pre-warm・ピン留めモデル昇格完了（エラーログ 0 件）を実機確認完了。

## 2026-11-26 22:51 PJ全体再監査に基づく全29項目（セキュリティS-1〜S-8・不具合B-1〜B-10・不整合I-1〜I-6・高速化P-1〜P-5）の一括改修と本番反映
- **背景・目的**:
  - PJ全体の再監査で検出された全29項目について、プロジェクト本来の目的（20msフレーム無音切れ目なしの超低遅延Discord読み上げ・早耳LiveリアルタイムSTT・マルチノード分散GPU協調・本番無停止HA運用）を守りつつ一括改修・検証・本番反映を実施。
  - ユーザー合意に基づき、①システム最高管理者（パスワード認証 `uid=0` または `DISCORD_OWNER_USER_ID` / `ADMIN_USER_IDS`）とギルド管理者（各サーバーの管理者・`admin_role_id` 保持者）の厳格2階層分離、②NGワード変更権限の単語辞書との完全統一（サーバー管理者・指定ロール保持者のみ変更可、所属メンバー全員閲覧可）を適用。
- **実施内容**:
  1. **Web認証・権限2階層分離・境界防御 (`src/config.py`, `src/web/server.py`, `src/cogs/commands.py`, `src/tts/mycoeiroink.py`, `src/web/templates/index.html`, `src/web/static/app.js`)**:
     - **S-1**: `/api/stt/stream` に WAN 認証必須化を導入し、ボランティア個人トークン (`vt_`) 利用時は本人の `discord_user_id` のみに強制バインド（`user_id=0` 全員傍受を遮断）。`hayamimi_game_bridge.py` にも任意トークン対応を追加。
     - **S-2**: `_is_system_admin_uid` / `_is_admin_user` によりシステム最高管理者とギルド管理者を分離。OAuth callback / App Login / Magic Link での過剰な `is_admin=True` 付与を廃止し、Hayamimi 疎通テスト API に SSRF 防御と `alert_service` 未定義定数参照バグ修正を適用。WebUI でも `isSystemAdmin` と `hasGuildAccess` の表示制御を分離。
     - **S-3 & S-4**: `/api/node_settings` の未ログインアクセスを `401` 拒否、`/api/worker/logs` を管理者・所有者限定に制限。`/api/ng` 変更系4API（追加・削除・一括削除・プリセット）および Discord `/ng` コマンドにギルド管理者/指定ロール権限ガードを必須化。
     - **S-5**: WAN CSRF ミドルウェアから `10.` / `172.` / `192.168.` / `localhost` 前方一致許可を廃止し、正規ホスト完全一致のみ許可。
     - **S-6**: `client_max_size=64MB` 制限、MYCOEIROINK ZIP アップロードの一時ファイルストリーミング保存＋ `asyncio.to_thread` 展開、`try_auto_install` の `https` 限定＆リダイレクト毎プライベートIP SSRF 遮断。
     - **S-7 & S-8**: `index.html` の `server-data` を `safe_json_for_html_script()` で一括安全埋め込み、403画面の `html.escape` ＆導入サーバー名一覧非表示化、配布スクリプトへの `X-Script-SHA256` 付与および `volunteer_worker.py` 自己更新時の SHA-256 照合。
  2. **音声ストリーム排他・ゼロコピー・投機TTS最適化 (`src/utils/streaming_audio.py`, `src/tts/manager.py`, `src/cogs/vc_handler.py`)**:
     - **B-1 & P-3**: `StreamingAudioSource` に `threading.Lock` 排他保護を導入し、アップサンプリング前サンプル配列段階での末尾無音トリム（演算75%削減）、`memoryview` 直接 `extend` による中間バイトコピー削減、8/16/24/32-bit ＆ 16kHz/24kHz/44.1kHz/48kHz リサンプル対応、`trim_trailing_silence` の4バイト境界保証、`feed_raw_pcm(trim_tail=...)` 対応を実装。
     - **P-2**: `PlaybackTimeline.depletion_time_for` と `depletion_deadline_fn` による **Early Hedge + Late Commit**（先行クラウド投機発射＋再生枯渇 80ms 前までローカル GPU 完了を待機して声変わりを防止、間に合わない場合は到着済みクラウド音声を 0ms 即時採用）を実装。`az_margin_seconds` 既定値も `0.68` に統一。
  3. **テキスト前処理・キャッシュ整合性・非同期I/O改善 (`src/utils/text_cleaner.py`, `src/cache_prewarm.py`, `src/cache_manager.py`, `src/tts/node_pool.py`, `src/main.py`)**:
     - **B-4 & B-5 & P-1**: `normalize_cache_key_text` から異モーラ語（`"おつ"`, `"よろしくです"`）を除外。ギルド辞書の単一複合正規表現 LRU キャッシュ化＋私用領域プレースホルダ保護、`clean()` の `<<__BEEP:N__>>` タグ途中切断防止、`_RE_HAS_READABLE` から中黒 `・` 等の非発音記号を除外＆先頭記号チャンクの前方吸着、`_SPLIT_EXECUTOR` 拡張＆タイムアウト退避の非ブロッキング化、`pre_resolved_local_text` による二重 Sudachi 解析排除、`get_audio_path` での `is_beep` WAV 生成対応。
     - **I-2 & P-4 & P-5**: 名前プリウォームへのギルド辞書適用と `resolve_cache_text` 統一、`/health` の `self.db.get_connection()` 利用、`validate_wav_bytes` の `to_thread` 内包化、L1 `os.utime` の5分デバウンス、LRU削除時 L1 無効化のメインスレッド実行、`TTSNode.to_dict` ホスト情報キャッシュ、`/static/` キャッシュヘッダ整理、`main.py` 重複 `init_db()` ガード＆シャットダウン停止漏れ解消。
  4. **Workerプール・VC制御・マルチBot・DB・STT・配布同期 (`src/tts/ws_node_adapter.py`, `src/tts/*_tts.py`, `src/database.py`, `src/stt/*`, 各種配布スクリプト・CI)**:
     - **B-2, B-3, I-1**: `commands.py` の `import os` と `add_dictionary_word` 修正、`_local_pool_for` 修正、`WSWorkerNode` のクールダウン・`draining`・`engine_status` 遵守・分割バイナリチャンク結合・`synthesize_cancel` 送信・統計二重計上防止・`engine_name` 伝播・不要 HTTP ウォームアップ抑止、`guild_id` 一貫伝播による `exclusive_guild_id` 有効化と対象ノード0台時の即時フォールバック。
     - **B-6, B-7, B-9, B-10, I-3, I-6**: `abort_current_event` による Preroll/後続合成中の即時中断、`connect_epoch` 検証、`WebDashboardButtonView(assigned_bot)`・`sub_bots.values()` 修正、サブプロセス `finally` 終了、SSML `quoteattr` エスケープ＆400/空音声でのサーキットブレーカー誤遮断防止、RAM降格 TOCTOU 防止、ギルド辞書削除での `guild_id=0` 保護、`requirements.txt` への `cryptography` / `PyNaCl` 明記。
     - **B-8, I-4, I-5**: `HayamimiSession.close()` の自己キャンセル回避による `ClientSession` 確実クローズ、`ws.receive()` タイムアウト＆ロック外接続＆切断自動再接続、無通信 SSRC 掃除、UDP 暗号器キャッシュ＆RMS 間引き、先行接続 GameBridge 引き継ぎ、`self_deaf=False` 試行、遅延翻訳追記送信。ルートと `src/web/static/` の配布ファイル完全同期、`scripts/rolling_update.sh` の `.ha_updating` ＋ `--force-recreate` 化、`.github/workflows/docker-publish.yml` と `RELEASE_NOTES.md` 整備。
  5. **単体テスト (`tests/test_full_project_audit_fixes.py`, `tests/test_audit_remediation_11_to_19.py`)**:
     - Security Verification Plan 全5項目、並列音声ストリーム排他・無音トリム、Early Hedge + Late Commit、テキスト前処理・キャッシュキー、WSWorkerNode、Hayamimi close 等を網羅する新規単体テストを追加。
- **検証・本番反映結果**:
  - `node --check src/web/static/app.js` および各シェルスクリプト `bash -n` 構文チェック合格。
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover -s tests -p "test_*.py"`): **全 256 件合格** (`Ran 256 tests in 14.648s`, OK)、一時コンテナ・一時データの完全自動破棄（ゼロフットプリント）を確認済み。
  - 本番反映実施: `./scripts/rolling_update.sh` により `.ha_updating` 保護下で 1.5秒の最小瞬断切り替えを実施。`ttsbot-app-1` `healthy` 復帰、`/health` HTTP 200 OK (`status="ok"`, `is_ready=true`, `guilds_count=2`)、HA Watchdog 誤昇格なし、14 スラッシュコマンド同期、Bot #1〜#5 全号機接続および稼働中 VC の自動再接続完了（エラーログ 0 件）を実機確認完了。

## 2026-11-26 16:27 Dependabot PR #23 (`janome>=0.5.2`)・PR #24 (`azure-cognitiveservices-speech>=1.53.1`) の互換性検証とマージ・ローカル同期
- **背景・目的**:
  - Dependabot から作成された依存パッケージ最小バージョン要件引き上げの Pull Request 2件（PR #23, PR #24）について、本番 Python `3.14` 環境との互換性を検証のうえ `main` ブランチへ取り込む。
- **確認・実施内容**:
  1. 使い捨てコンテナ (`docker run --rm madpiero/ttsbot:latest`) 上での事前互換性検証:
     - `janome`: 現行イメージにすでに `0.5.2` が導入済みで問題なし。
     - `azure-cognitiveservices-speech==1.53.1`: Linux x86_64 wheel の導入、`import azure.cognitiveservices.speech as speechsdk`、およびネイティブ C++ バインディング初期化 (`SpeechConfig`) が正常通過することを確認。
  2. GitHub PR マージおよびブランチ整理:
     - PR #24 (`build(deps):(deps): update azure-cognitiveservices-speech requirement from >=1.53.0 to >=1.53.1`) を `main` へマージし、リモートブランチを削除。
     - PR #23 (`build(deps):(deps): update janome requirement from >=0.5.0 to >=0.5.2`) を続けて `main` へマージし、リモートブランチを削除。
  3. ローカルリポジトリ同期:
     - `/root/ttsbot` にて `git pull --ff-only origin main` (`1a76f94..7a4ddb7`) を実行し、`requirements.txt` の更新を反映。
- **検証・状態**:
  - 軽微なパッチ要件引き上げであり緊急の脆弱性対応ではないため、合意に基づき稼働中の本番コンテナ (`ttsbot-app-1`) の即時再起動は実施せず無停止を維持（次回以降のビルド・更新時に自動反映）。

## 2026-11-25 21:56 Worker Agent 一時ヘルパーコンテナ (`tts-compose-helper-*`) 残留防止・自動ガベージコレクションの実装 (`v3.15.1`)
- **背景・原因**:
  - `docker` CLI を内包しないコンテナ環境（主に Windows Docker Desktop 上の Worker Agent）において、`src/web/static/agent.py` の `DockerAPI.run_compose_via_helper()` が以下の理由で `tts-compose-helper-<timestamp>` コンテナを残留させていた：
    1. `detach=True` 呼び出し時に `"AutoRemove": not detach` (`False`) が指定されたまま誰も `DELETE` せず終了するため、100% `Exited` コンテナとして残留していた。
    2. `/containers/{cid}/start` 失敗時（`Created` 状態）や `/wait` タイムアウト・例外発生時に `try ... finally` が無く削除処理に到達しないケースがあった（また秒単位命名のため同時起動時に名前衝突の可能性があった）。
    3. Docker Desktop 再起動や Agent 再起動を跨いで過去に残留した `tts-compose-helper-*` を回収する仕組みが無かった。
- **実施内容**:
  1. `src/web/static/agent.py`:
     - `DockerAPI.cleanup_stale_compose_helpers(max_age_seconds=600)` を新設。厳密に `^tts-compose-helper-(\d+)(?:-[0-9a-f]+)?$` に一致するコンテナのみを対象とし、停止済み (`exited` / `dead` / `created`) または作成から10分以上経過したスタック個体を `DELETE /containers/{cid}?force=1&v=1` で自動削除（直近実行中のヘルパーや他コンテナには一切触れない安全設計）。
     - `run_compose_via_helper()` にて：① 実行前に `cleanup_stale_compose_helpers()` を呼び出し、② コンテナ名へランダム16進サフィックスを付与し同時実行衝突を防止、③ `detach=True` 時は `AutoRemove=True`（`start` 失敗時は即時 `DELETE`）、`detach=False` 時は `AutoRemove=False` で確実にログ回収の上 `try ... finally` で無条件に `DELETE ?force=1&v=1` を実行するよう修正。
     - `WorkerAgent.startup_sequence()` 冒頭および `engine_watchdog_loop()`（5分周期）に `cleanup_stale_compose_helpers()` 呼び出しを組み込み、既存ワーカーに残っている過去の残骸もアップデート直後に自動一掃されるよう構成。
  2. `src/version.py` & `src/web/static/agent.py`:
     - `AGENT_VERSION` を `"3.15.0"` → `"3.15.1"` に更新（Master 本番反映時にハートビート相乗りで全ワーカーへ自動配信・Graceful Restart 反映させるため）。
  3. `tests/test_compose_helper_cleanup.py`:
     - GC フィルタの厳密なスコープ検証、`detach=True` の `AutoRemove=True` と `start` 失敗時削除、`detach=False` の `/wait` 例外時 `finally` 確実削除の単体テスト 3 件を追加。
- **検証・状態**:
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh`): 新規テスト 3 件合格 (`Ran 3 tests in 0.004s`, OK)、全単体テスト 245 件合格 (`Ran 245 tests in 16.478s`, OK)、一時コンテナ完全破棄確認済み。
  - 本番反映実施: `docker compose up -d --no-deps --force-recreate app` にて 19秒で Ready・`healthy` 復帰を確認。`/health` HTTP 200 OK (`status="ok"`, `is_ready=true`, `guilds_count=2`)、`/static/agent.py` 配信バージョン `3.15.1` (`cleanup_stale_compose_helpers` 含有)、および Bot #1〜#5 全号機の正常登録を確認完了（各ワーカーはハートビート経由で順次 `v3.15.1` へ自動更新・起動時に残留 `tts-compose-helper-*` を自動一掃）。

## 2026-11-25 06:26 Gateway再接続跨ぎの古いVoiceChannel参照による無人VCソロ居残り・ゴースト滞在の恒久修正
- **背景・原因**:
  - `2026-11-25 00:32:52` の `AutoJoinReconcile` VC接続リトライ中に Discord Gateway セッション無効化 (`session has been invalidated`) と `READY` 再受信が重なった際、先行タスクが掴んでいた旧 `Guild` / `VoiceChannel` インスタンス（当時の在室者 1名が凍結された孤立キャッシュ）が `vc.channel` に格納されたまま接続完了し、後続の `on_voice_state_update` や `_auto_leave_watchdog_loop` が `vc.channel.members` の凍結メンバーを見続けて 5時間以上無人退出できなかった事象の恒久対策。
- **実施内容**:
  1. `src/cogs/vc_handler.py`:
     - `_resolve_live_channel()` ヘルパーを新設し、常に `self.bot.get_guild(guild.id).get_channel(ch_id)` から最新のチャンネルインスタンスを取得するとともに、`vc.channel` が旧インスタンスを指していた場合は最新インスタンスへその場で自動修復するよう実装。
     - `connect_vc()`（ロック直後・既存接続再利用分岐・リトライ各試行前・ハンドシェイク完了後）、`on_voice_state_update()`、および `_auto_leave_watchdog_loop()` のすべてで最新チャンネル参照を通すよう統一（再利用分岐で0人だった場合の即時切断ガードも追加）。
     - `guild.voice_client` が `None` なのに `guild.me.voice.channel` だけ残存するゴーストVC滞在についても、`on_voice_state_update` / `_auto_leave_watchdog_loop` で無人検知し、`disconnect_vc()` で `guild.change_voice_state(channel=None)` により確実に切断するよう強化。また `on_ready()` でも `_auto_leave_watchdog_loop` を起動するよう変更。
  2. `src/resource_manager.py`:
     - `LocalEngineResourceManager` に `_resolve_guild_vc_channel()` を追加し、`is_any_human_in_vc()`・`sync_active_vc_models_to_worker()`・定期アイドル監視で古い `vc.channel.members` による無人判定漏れ（ローカルエンジンのスリープ阻害）を防止。
  3. `tests/test_vc_stale_channel_guard.py`:
     - 旧 `vc.channel` の自動修復、`on_voice_state_update` 即時退出、Watchdog 猶予後退出、ゴーストVC検知・`change_voice_state(channel=None)` 切断、`LocalEngineResourceManager.is_any_human_in_vc()` の計 5 件の再現単体テストを追加。
- **検証・状態**:
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh`): 新規テスト 5 件合格 (`Ran 5 tests in 0.097s`, OK)、全単体テスト 242 件合格 (`Ran 242 tests in 18.756s`, OK)、一時コンテナ・一時データ完全破棄確認済み。
  - 本番反映実施: `docker compose up -d --no-deps --force-recreate app` により切り替え完了。`/health` HTTP 200 OK (`status="ok"`, `is_ready=true`, `guilds_count=2`)、Bot #1〜#5 全号機での `Auto-leave watchdog started` 起動、および稼働中 VC (`えぺAPEエペ` / Bot #2) の自動再接続 (`Voice connection complete.`) とエラーなしを実機確認完了。

## 2026-11-18 19:29 サーバー固有ボット設定に「VCに参加していない人の読み上げは行わない」オプション (`require_vc_membership`) を実装（デフォルト OFF）
- **背景・目的**:
  - サーバーごとの WebUI 設定「⚙️ ボット設定 (サーバー固有)」にて、現在読み上げ中の VC に参加していないユーザー（別 VC 参加中を含む）のテキストメッセージを読み上げ対象外にできるオプション（デフォルト OFF）を追加する。
- **実施内容**:
  1. `src/database.py`:
     - `guild_settings` テーブル定義、起動時自動 `ALTER TABLE` マイグレーション、`get_guild_settings()`（既存・新規デフォルト `0`）、`update_guild_settings()`（`INSERT ... ON CONFLICT DO UPDATE`）へ `require_vc_membership INTEGER DEFAULT 0` を追加。
  2. `src/web/server.py`:
     - `GET /api/config` (`api_get_config`) のレスポンスおよび `POST /api/config` (`api_update_config`) の更新項目に `require_vc_membership`（boolean 正規化）を追加。
  3. `src/web/templates/index.html` & `src/web/static/app.js`:
     - 「⚙️ ボット設定 (サーバー固有)」内の `cfg-announce-vc` の直後にチェックボックス `cfg-require-vc-membership`（🔇 VCに参加していない人の読み上げは行わない（デフォルト: OFF））を追加し、`loadBotConfig()` / `saveBotConfig()` へ読み込み・保存連携を実装。
  4. `src/cogs/vc_handler.py`:
     - 純粋判定ヘルパー `_is_author_in_vc()` を実装し、`on_message()` で `guild_settings.get("require_vc_membership", 0)` が有効な場合は読み上げ中 VC (`vc.channel.id`) に参加していない送信者のメッセージを辞書クエリ・TTS 生成前に早期スキップ（`author` が `discord.Member` でない場合は `guild.get_member()` でフォールバック判定）。
  5. `tests/test_require_vc_membership.py`:
     - DB スキーマ/マイグレーション（デフォルト OFF 検証）、Web API `/api/config` GET/POST、`VCHandlerCog.on_message` の OFF/ON（未参加・別VC除外・同一VC読み上げ・`discord.User` フォールバック）を検証する単体テスト 5 件を追加。
- **検証・状態**:
  - `node --check src/web/static/app.js`: 構文エラーなし。
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`): 全 237 件合格 (`Ran 237 tests in 17.110s`, OK)、`tests/test_require_vc_membership.py` 単体 5 件合格 (`Ran 5 tests in 0.716s`, OK)、一時コンテナ自動破棄確認済み。
  - 本番反映実施: `./scripts/rolling_update.sh` はコードマウント変更のみでは既存コンテナが再作成されないため、`docker compose up -d --no-deps --force-recreate app` で 1回限りの安全切り替えを実施。17秒で Ready、`Up 40 seconds (healthy)`、`/health` 200 OK (`status="ok"`, `is_ready=true`, `guilds_count=2`)、WebUI HTML への `cfg-require-vc-membership` 配信、および本番 DB (`data/bot.db`) の `guild_settings.require_vc_membership` カラム追加と既存2ギルドの初期値 `0` (OFF) を実機確認完了。

## 2026-11-14 20:56 ローカルTTS限定 SudachiPy 漢字かな補完・共通日本語/MMOゲーム用語辞書・❌リアクションDiscordボタン承認UIの実装
- **背景・目的**:
  - 漢字の誤読（ローカルTTSにおける文脈依存漢字や難読語・ゲーム用語の読み間違い）、MMO・ネットゲーム特有の略語/記号混在語の誤読、およびユーザーによる `❌` リアクション誤読指摘からの登録導線を改善するため、合意済みの3本柱（＋WIKIWIKI MMO用語全集ベース初期辞書・英語略語拡充）を一括実装し本番適用する。
- **実施内容**:
  1. `src/utils/common_reading_dict.json` & `src/utils/text_cleaner.py`:
     - MMO用語全集を参考に、全サーバー共通初期プリセット辞書 (`common_reading_dict.json`, **61語**: `宝珠`, `廃神`, `教えて君`, `タダゲー厨`, `Pスキル`, `3D酔い`, `DDoS攻撃`, `おk`, `完凸`, `零式`, `蛮神`, `瘴気`, `顕現`, `邂逅`, `篭もる` 等) を新設。
     - `COMMON_ACRONYMS` に MMO/ネットゲーム英語略語 (`directx`, `wb`, `debuff`, `buff`, `mob`, `melee`, `dupe`, `thx`, `thanx`, `plz`, `ez`, `rdy`, `pk`, `pt`, `npc`, `gm`, `str`, `dex`, `vit`, `int`, `mnd`, `chr`, `ddos`, `rmt`, `rmter`, `ss`, `hq`, `dmg`, `wtb`, `wts`, `wtt`, `wiz` 等) を拡充。
     - 単一パス境界ガード付き複合正規表現 `_COMMON_READING_REGEX` + O(1) ルックアップ (`data/custom_common_reading.json`) を実装し、`apply_dictionary()` でサーバー個別辞書 (`guild_dictionary`) 置換箇所をプレースホルダ保護して常に最優先適用。
     - ローカルTTS専用安全かな補完 `convert_kanji_for_local_tts()` および段階診断 `preview_common_and_local_tts()` を実装（漢字なしファストパス、`<<__BEEP:N__>>`・助詞・記号・OOV未知語・数詞＋助数詞クラスタ保護）。
  2. `src/database.py`:
     - `guild_settings`（テーブル定義・自動 `ALTER TABLE` マイグレーション・GET/UPDATE）に `local_tts_kanji_reading INTEGER DEFAULT 1` を追加。
     - `get_ai_suggestion_by_guild_word()` を新設し、`approve_ai_suggestion(suggestion_id, reading=None)` を編集後の読み上書き登録対応に拡張。
  3. `src/tts/manager.py`:
     - `resolve_cache_text()`, `_synthesize_single_chunk()`, `get_chunk_audio()`, `get_audio_path()` に `local_tts_kanji_reading` を導入。VOICEVOX / SHAREVOX / COEIROINK / OpenJTalk 等ローカルエンジン送信時のみ安全かな補完を適用し、Azure / Google / Edge 等クラウドエンジンへは原文のまま送信。キャッシュキーは ON/OFF を分離しつつ `cache_metadata.text` は元表記を保持し `purge_by_word` 互換を維持。
  4. `src/cogs/vc_handler.py`:
     - `QueueItem`・プリフェッチ・再生ループへ `local_tts_kanji_reading` を伝播。
     - `_reaction_learn_cache` (`OrderedDict`, TTL 300s / 最大500件) デバウンス付き `_learn_from_reaction()` および `MisreadSuggestionApprovalView` / `MisreadSuggestionEditModal` を実装し、`❌` リアクション指摘に対し元メッセージへのリプライUIからワンクリック登録・読み修正登録・却下および `cache_manager.purge_by_word` 即時削除を実行可能化。
  5. `src/web/server.py`, `src/web/templates/index.html`, `src/web/static/app.js`:
     - `/api/common_dict` (`GET`, `POST`, `import_batch`, `preview`, `DELETE` パス/クエリ両対応) と `/api/config` の `local_tts_kanji_reading` 読み書きを追加。
     - WebUI 単語辞書サブタブに「🎮 共通日本語・ゲーム用語辞書」カード、一般設定タブに「🈷️ ローカルTTS 漢字かな補完」チェックボックスを追加（新規JSは純粋DOM操作のみで `innerHTML` 不使用）。
  6. `tests/test_kanji_and_common_dict.py`:
     - 漢字補完の各種保護、MMO辞書/略語、サーバー辞書優先、TTSManager ローカル/クラウド分岐＆キャッシュ分離、DBマイグレーション＆上書き承認、Web API 認証/権限/CRUD、Discord ボタン/モーダル承認UIの計9テストを追加。
- **検証・本番反映結果**:
  - `node --check src/web/static/app.js` 構文エラーなし。
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`) にて全 232 件の単体テストが合格（`Ran 232 tests in 12.886s OK`）。
  - `./scripts/rolling_update.sh --build` により本番コンテナ (`ttsbot-app-1`) をローリングアップデートし、`healthy` 復帰 (`/health` 200 OK)、本番DB `guild_settings.local_tts_kanji_reading` カラム確認、`TextCleaner.preview_common_and_local_tts` 実機動作確認完了（検証用 `/tmp/mmo_terms*` も削除済み）。

## 2026-11-14 19:15 多層 O(1) 英語カタカナ辞書アーキテクチャ・SudachiDict抽出静的辞書・e2kオフライン未知語推論・WebUI管理機能の実装
- **背景・目的**:
  - 個別語彙のハードコード拡充では新語・固有名詞への追従に限界がある一方、総当たりループ型の辞書にすると登録数増加に伴って発話遅延が悪化するため、「登録語数が増えても計算量 O(1) で遅くならない多層辞書構造」「オープン辞書からの事前静的辞書生成」「完全未知語のオフライン自動カタカナ化」「今後の追記に備えるWebUI管理口」を一括実装・本番適用する。
- **実施内容**:
  1. `scripts/build_english_kana_dict.py` & `src/utils/english_kana_dict.json`:
     - `sudachidict-core` (Apache License 2.0) の `Dictionary().entries()` から `alkana` 未収録かつ純粋なカタカナ読みを持つ固有名詞・外来語・最新IT/SNS用語 **18,420 語** を抽出し、静的コンパクト JSON 辞書 (`src/utils/english_kana_dict.json`, 555KB, ロード約12ms) を生成するビルダーを実装（将来の JMdict XML / 外部 TSV・CSV・JSON マージにも対応）。
     - 全大文字略語コードや1文字読み羅列ノイズ・`www` スラング領域の混入を自動フィルタリング。
  2. `requirements-optional.txt` & `src/utils/text_cleaner.py`:
     - `e2k>=0.8.1` (Public Domain / `numpy` 依存) をオプショナル依存関係へ追加し、コンテナイメージ `madpiero/ttsbot:latest` を更新。
     - `TextCleaner` に O(1) 多層解決 (`resolve_english_word_kana` / `convert_english_to_kana` / `preview_english_kana`) を実装：
       - **解決順序**: `カスタム共通辞書 (data/custom_english_kana.json)` → `組込定番マップ (COMMON_ACRONYMS: 89語)` → `alkana (49,216語)` → `Sudachi抽出静的辞書 (18,420語)` → `e2k LRUキャッシュ (最大10,000語)` → `e2k NGram/C2K オフライン推論 (1文あたり新規推論上限 8語ガード付き)`。
       - `www` 等の w 連続スラングは `slang_skip` として保護し後段の `normalize_slang` (`わら`) を維持。
       - `warmup_morphological_tokenizers()` へ辞書事前ロード＆`e2k` ホットウォームを組み込み、初回発話時のモデル初期化スパイク（~400ms）を解消。
       - カスタム辞書のバリデーション・アトミック保存 (`os.replace`)・リロード・検索・一括インポート API を実装。
  3. `src/web/server.py`, `src/web/templates/index.html`, `src/web/static/app.js`:
     - `/api/english_dict` (`GET`, `POST`, `DELETE`, `import_batch`, `preview`) エンドポイントを追加（参照/プレビューは認証必須、変更・削除は `_require_admin` 権限ガード＆音声キャッシュ自動パージ付き）。
     - WebUI「📖 単語辞書」サブタブ内に「🌐 共通英語カタカナ辞書 (高速 O(1) マップ + 未知語自動推論)」UI（各層統計バッジ、解決元診断付きリアルタイム変換テスト、1件/一括追加、全辞書横断検索＆ワンクリック上書き登録）を実装。
  4. `tests/test_english_kana_dict.py` & `tests/test_text_cleaner.py`:
     - 多層 O(1) ルックアップ優先度、`www` スラング保護、カスタム辞書永続化/バリデーション、`e2k` LRU キャッシュ＆8語上限ガード、`e2k` 実機推論、および `/api/english_dict` 認証・403権限・キャッシュパージの単体テストを追加。
- **検証・本番反映結果**:
  - `node --check src/web/static/app.js` 構文エラーなし。
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`) にて全 223 件の単体テストが合格（`Ran 223 tests in 12.104s OK`、一時コンテナ自動破棄・残骸なしを確認）。
  - `./scripts/rolling_update.sh --build` により最小瞬断ローリングアップデートを実施し、`HEALTHY` 復帰・`/health` HTTP 200 OK（`"status": "ok"`, `"is_ready": true`, `"guilds_count": 2`）、全 5 台 Bot 接続、既存 VC（`わっしょい` / `どっこいしょ`）自動復旧、`e2k` ホットウォーム完了ログ (`Dict=18420+0`) を確認。
  - 本番コンテナ内ベンチマークにて `'TikTokとか'` → `'ティックトックとか'` (`0.06ms`)、`'AmazonとNetflixを見る'` → `'アマゾンとネットフリックスを見る'` (`0.09ms`)、`'草www'` → `'草わら'` (`0.05ms`)、未知語 `'PydanticとKubernetes'` → `'ピダンティックとクーベルネッテス'` (`e2k` 推論 `56.41ms` / キャッシュ後 `0.195ms`) を実機確認完了。

## 2026-11-14 18:34 英単語カタカナ変換の日本語隣接境界バグ修正 (`_RE_ENGLISH_WORD`) ＆ 主要SNS/IT/ゲーム用語拡充
- **背景・目的**:
  - `Youtubeが突然` や `TikTokとか` のように前後にスペースなく日本語が隣接する文で、既存のカタカナ変換（`YouTube -> ユーチューブ` 等）が効かずアルファベット1文字ずつ（「わいおーゆーてぃーゆーびーいー」等）読み上げられてしまう問題の修正。
- **調査と真因特定**:
  1. `src/utils/text_cleaner.py` の `_RE_ENGLISH_WORD = re.compile(r'\b[a-zA-Z]{2,}\b')` において、Python 3 の `\b` はひらがな・カタカナ・漢字などの日本語文字も `\w` として扱うため、日本語が隣接すると単語境界が成立せず `convert_english_to_kana()` が素通りしていた（単体 `Youtube` は `ユーチューブ` になるが、`Youtubeが突然` は `Youtubeが突然` のまま残存することを実機確認）。
  2. `TikTok` 等が `COMMON_ACRONYMS` および `alkana` 辞書に未収録であり、即座のカタカナ変換が行われず AI 辞書提案（WebUI承認待ち）に回っていた。
- **実施内容**:
  1. `src/utils/text_cleaner.py`:
     - `_RE_ENGLISH_WORD` を `re.compile(r'(?<![a-zA-Z0-9_])[a-zA-Z]{2,}(?![a-zA-Z0-9_])')` へ変更。日本語との境界では確実に英単語としてマッチさせつつ、前段（Step 4.5）で置換される NG ワードプレースホルダ `<<__BEEP:N__>>`（アンダースコア隣接）や `mp3` / `abc123` 等の英数字混合語の部分切り出しを防止。
     - `COMMON_ACRONYMS` へ `tiktok` (`ティックトック`), `instagram`, `github`, `chatgpt`, `openai`, `netflix`, `amazon`, `spotify`, `obs`, `vtuber`, `sns`, `api`, `bgm`, `gg`, `afk`, `brb`, `tps`, `mmo`, `pvp`, `pve`, `rta`, `ssd`, `hdd`, `os`, `vr`, `ar`, `iphone`, `ipad`, `ios`, `android`, `xbox`, `valorant`, `minecraft`, `fortnite`, `lol`, `vrchat`, `niconico`, `bilibili`, `reddit`, `wikipedia` 等の頻出SNS・IT・ゲーム略語を追加。
  2. `tests/test_text_cleaner.py`:
     - `TestEnglishKanaConversion` を追加し、日本語隣接変換（`Youtubeが突然` / `TikTokが突然` / `DiscordとGitHubとChatGPTをOBSで配信`）、`<<__BEEP:3__>>` 非破壊および英数字混在保護、日本語隣接時の未知英単語検知（`XYZABCが来た`）の単体テストを追加。
- **検証・本番反映結果**:
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`) にて全 217 件の単体テストが合格（`Ran 217 tests in 11.788s OK`、一時コンテナ自動破棄・残骸なしを確認）。
  - `docker compose up -d --no-deps --force-recreate app` により 1 回限りの最小影響切り替えを実施し、`HEALTHY at 19s`、`/health` HTTP 200 OK（`"status": "ok"`, `"is_ready": true`, `"guilds_count": 2`）、全 5 台の Bot 接続、および `Fast Recovery` による通話中 VC（`わっしょい` / `どっこいしょ`）自動復元とエラーなしを確認。
  - 本番コンテナ (`ttsbot-app-1`) 上での実機確認にて、`TextCleaner().clean(...)` が `Youtubeが突然 -> ユーチューブが突然`、`TikTokとか -> ティックトックとか`、`禁止語YouTubeとTikTok` (`ng_words=['禁止語']`) `-> <<__BEEP:3__>> ユーチューブとティックトック` となることを確認完了。

## 2026-11-14 07:31 自動参加チャンネル・ペアリング単位の翻訳オプション（翻訳リプライ＋多言語日本語訳読み上げ）実装
- **背景・目的**:
  - 日本人中心の通常雑談チャンネルでの誤判定や翻訳待ち遅延を回避しつつ、指定された自動参加ペアのチャンネルに限り、翻訳リプライ追記に加えて「非日本語（英語・韓国語・中国語等）の投稿を Hayamimi 経由で日本語化して日本語音声で読み上げる」機能を実現する。
- **実施内容**:
  1. `src/stt/hayamimi_client.py`:
     - `should_translate_for_japanese_tts()` を実装（ひらがな・カタカナ含む文、`www` 笑い表現、サーバー単語辞書登録語、および実機検証で中国語誤判定が判明した 1〜2文字の漢字熟語「了解」「開始」等を即座に日本語ルートへバイパスし 0ms 遅延保護）。
     - `extract_translation_output()` 共通ヘルパーを実装。
  2. `src/database.py` & `src/web/server.py`:
     - `normalize_auto_join_pairs()` 共通ヘルパーを実装し、`auto_join_pairs` 各要素へ `translate_enabled`（デフォルト `False`）および `translate_lang`（デフォルト `"en"`）を追加して下位互換・サニタイズ・永続化を統一。
     - `/api/config` GET/POST へ両フィールドを連携。
  3. `src/web/templates/index.html` & `src/web/static/app.js`:
     - 「自動参加チャンネル・ペアリング設定」の各ペア行へ `🌐 翻訳` チェックボックス（デフォルト OFF）と 8言語セレクトを追加し、読み込み・保存・解除に対応。
  4. `src/cogs/vc_handler.py` & `src/cogs/commands.py`:
     - `_resolve_channel_translation_config()` によりペア単位設定をギルド全体設定より優先解決。
     - `_enqueue_tts_message()` / `_send_translation_reply()` / `_process_foreign_message_translation_and_tts()` を実装し、ペア翻訳 ON チャンネルの非日本語投稿を Hayamimi `POST /api/translate` で日本語訳して日本語音声で読み上げ＆`🌐 [JA]` リプライ追記（翻訳 API 失敗時は原文ベース読み上げへ安全フォールバック）。
     - `/translate status` にペア別翻訳有効チャンネル一覧表示を追加。
  5. `tests/test_hayamimi_stt.py`:
     - `should_translate_for_japanese_tts`、`auto_join_pairs` 正規化/DB永続化、ペア翻訳 ON/OFF チャンネルごとの多言語→日本語読み上げ・日本語原文即時読み上げ・エラー時フォールバックの単体テストを追加。
- **検証・本番反映結果**:
  - `node --check src/web/static/app.js` 構文エラーなし。
  - 一時サンドボックスコンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`) にて全 214 件の単体テストが合格（`Ran 214 tests in 10.978s OK`、コンテナ自動破棄済み）。
  - 通話中 0 人のアイドル状態で `docker compose up -d --no-deps --force-recreate app` により切り替え、`/health` 200 OK および全 5 台の Bot 正常接続を確認。

## 2026-11-14 07:17 STT 翻訳言語選択肢化 (`/stt start`) ＆ TTS 投稿テキスト双方向自動翻訳表示 (`/translate` / WebUI) の実装
- **背景・目的**:
  - STT (`/stt start`) のリアルタイム翻訳言語 (`trans_langs`) を、自由入力ではなく Hayamimi Cloud が対応する既定8言語（英語 `en`, 中国語簡体 `zh`, 台湾語/繁体 `zh-tw`, 韓国語 `ko`, スペイン語 `es`, フランス語 `fr`, ドイツ語 `de`, ポルトガル語 `pt`）から選択肢として選べるようにする。
  - TTS 読み上げ時、日本語読み上げ音声には一切影響を与えずに、投稿されたテキストメッセージの下へ Hayamimi テキスト双方向翻訳 API (`POST /api/translate`) を用いて翻訳結果を通知なしリプライ表示する機能を追加する。
- **実施内容**:
  1. `src/stt/hayamimi_client.py`:
     - 対応8言語定数 (`HAYAMIMI_TRANSLATE_LANGUAGES` / `HAYAMIMI_VALID_LANG_CODES`)、`normalize_hayamimi_lang`、`resolve_stt_trans_langs`、`resolve_hayamimi_translate_url`、`prepare_text_for_translation`（メンション展開、URL・カスタム絵文字除去、URLのみ/絵文字のみ/数字記号のみスキップ）を実装。
     - 永続 `aiohttp.ClientSession` プーリングを用いる非同期翻訳クライアント `HayamimiTranslator` を実装。
  2. `src/database.py`:
     - `guild_settings` テーブル定義および自動マイグレーションに `tts_translate_enabled` (INTEGER DEFAULT 0) と `tts_translate_lang` (TEXT DEFAULT 'en') を追加し、`get_guild_settings` / `update_guild_settings` へ永続化対応を組み込み。
  3. `src/cogs/commands.py`:
     - `/stt start` の `trans_langs`（翻訳なし＋8言語）および新規 `trans_lang_2`（指定なし＋8言語、最大2言語同時指定対応）へ `@app_commands.choices` を適用し、`/stt status` へ稼働中翻訳言語表示を追加。
     - `/translate status` および `/translate set`（管理者/管理者ロール専用、8言語選択式）を新設。
  4. `src/cogs/vc_handler.py`:
     - `VCHandlerCog.__init__` / `cog_unload` で `HayamimiTranslator` のライフサイクル管理を追加。
     - `on_message` の再生キュー投入完了後に完全非同期バックグラウンドタスク `_translate_and_reply_message` を発火（TTS 再生レイテンシ影響ゼロ）。日本語入力→設定言語へ翻訳、他言語入力→自動判定で日本語 (`ja`) へ翻訳し、NGワード検知・無視プレフィックス・URLのみ・原文と同一テキストを除外の上で `message.reply(..., mention_author=False, allowed_mentions=discord.AllowedMentions.none())` として `🌐 [LANG] 翻訳文` を投稿。
  5. `src/web/server.py`, `src/web/templates/index.html`, `src/web/static/app.js`:
     - `/api/config` GET/POST へ `tts_translate_enabled`, `tts_translate_lang` を追加し、WebUI「サーバー別ボット設定」へ有効化チェックボックスと8言語ドロップダウンを追加。早耳 Live 設定欄のヒントへ `zh-tw` 等8言語の案内を追加。
  6. `tests/test_hayamimi_stt.py`:
     - `TestHayamimiTranslation`（ヘルパー・選択肢検証、HTTP POST クライアント、SQLite 設定永続化、VCHandler 双方向翻訳リプライ＆NGワード/URLガード、CommandsCog `/translate` テスト）を追加。
- **検証・本番反映結果**:
  - サンドボックス隔離コンテナ (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`) にて全 211 件のテストが合格（`Ran 211 tests in 12.611s OK`、一時コンテナ自動破棄済み）。
  - `node --check src/web/static/app.js` 構文チェックエラーなし。
  - 0人通話中のアイドル状態を確認のうえ `docker compose up -d --no-deps --force-recreate app` で本番コンテナ (`ttsbot-app-1`) を最小限切り替え、`healthy` 復帰、`Database initialized`、`Successfully synced 14 slash commands.`、`guild_settings` 新カラム作成 (`DB_COLS_OK: True`) を確認。
  - 本番コンテナ内から `HayamimiTranslator` を用い、日本語→`en`/`zh-tw` (`latency_ms=410.4`) および英語→日本語自動翻訳 (`latency_ms=455.0`) の両方向で `/api/translate` 実機疎通を確認完了。

## 2026-11-13 12:54 早耳 Live (Hayamimi) Discord UDP Transport 暗号化復号欠落の修正・ターゲット分離強化・再起動自動復旧実装・出力先Ch明示改善
- **背景・目的**:
  - 本番 VC（「喫煙所　全体VC」）にて `/stt start` 実行後に「発話してもチャットに出てこない」「音声がちゃんとHayamimiに飛んでいないのではないか」「そもそも出力先のChが合っているか」との報告に対応。
- **調査と真因特定**:
  1. **Discord Voice Transport 暗号化 (`aead_xchacha20_poly1305_rtpsize`) の復号欠落（主因）**:
     - `discord.py` の `SocketReader` リスナーが受け取る UDP パケットは、Transport Layer（`state.mode = aead_xchacha20_poly1305_rtpsize` と `state.secret_key`）で AEAD 暗号化された状態だったが、`VoiceStreamReceiver._on_rtp_packet` がこれを復号せずにヘッダスライスのみ行って直接 DAVE / Opus デコーダへ渡していた。
     - その結果、暗号文バイナリを Opus デコードしようとして `corrupted stream` エラーや爆音ホワイトノイズが発生し、早耳 Live の Silero VAD で人間の発話として認識されず `Transcript` が一切返却されていなかった。
  2. **DAVE E2EE 誤マッピング・ターゲット外セッション残留**:
     - `dave.set_passthrough_mode(True, 120)` の強制上書きにより非ターゲット話者のパケットも通過し、`Opcode 5`（SPEAKING）到着前の別 SSRC が誤ってターゲット話者に紐付けられ、後から `Opcode 5` でターゲット外と判明してもセッションが破棄されずに残存していた。
  3. **出力先テキストチャンネルの可視性不足と再起動継続性**:
     - DB 上の紐付け（VC `1225256556577423496` -> テキストチャンネル `#喫煙所-全体vc聞き専` (`1225267423259787305`)）自体は一致していたが、`/stt start` の応答 Embed に投稿先チャンネルが表示されていなかった。
- **実施内容**:
  1. `src/stt/voice_receiver.py`:
     - `_decrypt_transport_rtp` を実装し、`aead_xchacha20_poly1305_rtpsize` / `aead_aes256_gcm_rtpsize`（`rtpsize` 仕様の拡張ヘッダ・AAD・拡張ボディ除去および RFC 3550 パディング除去対応）および `xsalsa20_*` 系モードの完全復号を実装。
     - 強制 `set_passthrough_mode(True, 120)` を撤去し、`Opcode 5/12` で後からターゲット外話者と確定した場合に誤作成セッションを即時停止・破棄する処理を追加。
     - `📊 [RTP Stats]` に `Decoded`, `DecErr`, `TransErr`, `DaveErr`, `Mode` の統計指標を追加。
  2. `src/stt/manager.py` & `src/cogs/vc_handler.py`:
     - `STTManager` の稼働中セッションを `system_kv` (`active_stt_sessions`) に永続化し、再起動・障害復旧による `restore_active_vcs()` 完了後に VC に人間が存在すれば自動で STT を再開する `restore_persisted_sessions_for_bot` を実装。
     - 開始ログに出力先テキストチャンネル名・ID を `INFO` 出力するように改善。
  3. `src/cogs/commands.py`:
     - `/stt start` に任意の出力先を指定できる `channel` 引数を追加し、開始 Embed および `/stt status` Embed へ実際の投稿先チャンネル (`<#channel_id>`) を明示表示。
  4. `tests/test_hayamimi_stt.py`:
     - AEAD (`aead_xchacha20_poly1305_rtpsize` + RTP 拡張ヘッダ) 復号テスト、`Opcode 5` 非ターゲットセッション破棄テスト、セッション永続化＆再起動復元テストを追加。
- **検証・本番実証結果**:
  - サンドボックス隔離コンテナ (`./scripts/run_sandbox_test.sh`) にて全 206 件の単体テストが 100% 合格（一時コンテナ自動破棄済み）。
  - 本番コンテナ (`ttsbot-app-1`) を最小限の切り替えで更新後、DB からの VC & STT 自動復元が正常動作。
  - 実 VC 発話にて `Mode=aead_xchacha20_poly1305_rtpsize`, `Decoded=331 DecErr=0 TransErr=0 DaveErr=0` となり、早耳 Live から `latency=156.8ms` / `272.1ms` で確定字幕（「まだ迷ってる。」「画面をスマホを見たらね。ついついこと。」）を受信し、`#喫煙所-全体vc聞き専 (1225267423259787305)` へリアルタイム投稿されたことを本番実機で確認完了。


## 2026-12-14 21:05 Mecari ハイブリッド日本語解析・アクセント句境界保護・全体イントネーション分散合成の実装
- **背景・目的**:
  - 長文チャンク分散合成時の途切れ境界（活用語尾や助詞の分断、および `convert_kanji_for_local_tts()` による一括ひらがな化）に起因するアクセント崩壊・誤連濁（例: `その箱` → `そのばこ`, `キャラ残して` → `キャラの腰て`, `なりふりかまって | られない` 等）を解消し、同時に分散処理の効率化（`audio_query` 往復の N 回→1 回集約および無音水増し削減）を実現するため、`google/mecari`（パターンA：漢字保持＋局所読み補助＋制約ハイブリッド）を組み込み。
- **実施内容**:
  1. `tools/mecari_bridge/` (`mecari_bridge.h`, `mecari_bridge.cc`, `BUILD`) & `Dockerfile`:
     - C++20 + Clang 22 + Bazel 9 (`oss-linux-latest`, Debian 13/GLIBC 2.41 互換) を用いたマルチステージ `mecari-builder` ステージを構築。ICU データを内蔵した共有ライブラリ `libmecari_bridge.so` (13MB) と量子化モデル `mecari_prons_pitch.bin` (29MB) を `/usr/local/lib/mecari` へ同梱する構成を追加。
  2. `src/utils/mecari_bridge.py`:
     - `libmecari_bridge.so` の `ctypes` ラッパー（GIL 自動解放、LRU キャッシュ 256 件、未導入時は安全に Sudachi フォールバック）。
     - SudachiPy で高信頼な一般漢字読みを制約ピン止めしつつ（1 文字漢字の誤連濁・文脈揺れ語は除外）、`mecari` の制約解析 (`ApplyMarkupConstraints`) で全体のアクセント句境界 (`^`) と読みを算出。原則漢字を保持したまま英数字混在 (`5s` → `ゴエス`) と Sudachi OOV 漢字のみを局所補助する `analyze_hybrid()` を実装。
  3. `src/utils/text_cleaner.py`:
     - `convert_kanji_for_local_tts()` をハイブリッド方式（`mecari` 利用可能時は漢字保持＋局所補助、未導入時は従来フォールバック）へ更新。
     - `_split_by_mecari_phrases()` を追加し、`_split_long_sentence_morphological()`, `_hardcap_slice()`, `apply_head_chunk_limit()` でアクセント句境界 (`^`) を尊重して分割するよう改善（Sudachi フォールバック側でも `て/で` 後続の `助動詞` 分断を修正）。
     - `TextChunk` に `precomputed_query`, `precomputed_prosody_detail`, `boundary_trim_start`, `boundary_trim_end` を追加。
  4. `src/tts/protocols/worker_protocol.py`, `src/tts/ws_node_adapter.py`, `worker/volunteer_worker.py`, `src/web/static/agent.py`:
     - `SynthesizeRequest` と WS ワーカー登録 (`specs["supports_precomputed_query"]`) を拡張し、事前計算済み `query_data` / `prosody_detail` と境界無音長 (`pre_phoneme_length` / `post_phoneme_length`) に対応（未更新の旧 WS ワーカーへは従来ペイロードのみ送信する完全後方互換）。
  5. `src/tts/voicevox_tts.py`, `src/tts/sharevox_tts.py`, `src/tts/coeiroink_tts.py`, `src/tts/manager.py`, `src/cogs/vc_handler.py`:
     - `fetch_audio_query()` / `fetch_estimate_prosody()` および事前計算済みプロソディによる `/synthesis` 直接実行を追加。
     - `TTSManager.prepare_distributed_prosody()` で複数本文チャンクに対し全文一括解析を 1 回のみ実行し、厳密なモーラ数照合を通過した場合のみ各チャンクへスライス注入＋境界前後無音 (`0.02s`) 短縮を適用（不一致・失敗時は安全に通常のチャンク別テキスト合成へフォールバック）。
     - `vc_handler.py` で名前プレフィックス (`c0`) の TTFS 0ms 送信を妨げずに `prepare_distributed_prosody()` を実行するよう統合。
- **検証結果**:
  - 変更 11 ファイルの `py_compile` 通過。
  - 隔離テストコンテナ（`libmecari_bridge.so` + テスト用 VOICEVOX コンテナ）にて実ログ 6 サンプルすべてでプロソディスライス照合 **6/6 成功**、有効 WAV 生成、`WSWorkerNode` 新旧互換テスト合格、`mecari` 未配置時の安全フォールバック確認。
  - サンドボックス実行 (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`) にて既存全 **324 tests OK (22.034s)**。
  - 一時コンテナ (`ttsbot-mecari-dev`, `ttsbot-voicevox-e2e`) および一時展開ファイルはすべて破棄済み。本番反映（`./scripts/rolling_update.sh --build`）は安全タイミング確認の上で実施予定。

## 2026-12-14 21:22 プロソディ署名付きキャッシュ (案A) ＆ ローカル分散系向け Mecari 細粒度分割の実装
- **背景・目的**:
  - 同一文字列でも文内位置（文頭高め / 文中つなぎ / 文末下がり）や境界無音短縮（`0.02s`）によってイントネーション・音声長が異なる分散チャンクが、従来の文字列基準キャッシュに誤ヒットして抑揚が浮いたり単独キャッシュを汚染したりする問題を防ぐ。
  - あわせて、`mecari` のアクセント句境界 (`^`) ＋全体イントネーション注入を活かし、ローカル分散系（VOICEVOX / SHAREVOX / COEIROINK）で発音を壊さず今より細かく安全にチャンク分割して並列分散効率と初速を向上させる。
- **実施内容**:
  1. `src/tts/manager.py` (案A: プロソディ・イントネーション署名付きキャッシュ＆境界ポーズ極小化):
     - `TTSManager._build_prosody_cache_signature()` を新設。`precomputed_query`（読み・アクセント核・疑問フラグ・ポーズ・`int(round(math.log2(pitch)*16))` 約 0.75 半音刻み量子化 F0 軌跡）、`precomputed_prosody_detail`（COEIROINK 音素・アクセント）、および `pre_phoneme_length` / `post_phoneme_length` から 12 桁の署名ハッシュを生成。
     - `TTSManager.get_chunk_audio()` のローカル系キャッシュキー (`cache_key_text`) に `\x1f#ps:<sig>` を結合（`prosody_sig is None` の単独チャンク・定型挨拶・発言者名プレフィックス・クラウド TTS は従来キーを 100% 維持し、既存キャッシュと自然世代交代）。
     - `TTSManager.prepare_distributed_prosody()` で連続境界 (`boundary_trim_end=True`) の `pause_after_ms` を `min(..., 15)` に丸める処理を追加。
  2. `src/utils/text_cleaner.py` (ローカル分散系向け Mecari 細粒度分割):
     - モジュール関数 `_count_kana_moras()` を新設（小文字拗音を直前モーラと合算し促音・撥音・長音は 1 モーラ計上）。
     - `TextCleaner._split_by_mecari_phrases_fine()` を新設し、ローカル系エンジン指定時（`voicevox` / `sharevox` / `coeiroink`）に `head_target_moras=9`・`body_target_moras=13`・`min_moras=5`・`max_chunks=6`（隣接最小ペアマージで厳密上限保護＋10モーラ以下短文分割スキップ）で `^` 境界を細粒度グルーピング。クラウド TTS・エンジン未指定時は従来粒度を維持。
     - `_split_by_mecari_phrases()` / `_split_by_mecari_phrases_fine()` の途中区切り種別を `"mecari_phrase"` へ変更し、`_split_plain_text()` で `pause_ms = 10` を付与。
  3. `tests/test_mecari_prosody_cache.py` (10件新規作成):
     - プロソディ署名（None 維持 / 無音長差 / 0.75 半音丸め一致と文頭 vs 文中 F0 分離 / COEIROINK）、`get_chunk_audio` の文脈別分離＆一致キャッシュヒット＆単独キャッシュ非汚染、`prepare_distributed_prosody` ポーズ丸め、細粒度モーラ分割（短文保護・エンジン種別ゲート・`max_chunks` 保護）を検証。
- **検証結果**:
  - `python3 -m py_compile src/tts/manager.py src/utils/text_cleaner.py tests/test_mecari_prosody_cache.py`: 構文エラーなし。
  - サンドボックス実行 (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest tests/test_mecari_prosody_cache.py`): **10 tests OK (0.240s)**。
  - サンドボックス全テスト (`IMAGE=madpiero/ttsbot:latest ./scripts/run_sandbox_test.sh python3 -m unittest discover tests`): **334 tests OK (24.206s)**。
  - `docker ps -a` で検証用一時コンテナ残骸ゼロ、稼働中本番コンテナ (`ttsbot-app-1` `Up 3 days (healthy)`) 無停止を確認済み。
  - ※本番コンテナへの反映 (`./scripts/rolling_update.sh --build`) はユーザー確認待ちのため未実施。

## 2026-12-14 21:41 Mecari ハイブリッド解析＋細粒度分割＋プロソディ署名キャッシュの本番反映とドキュメント最新化
- **実施内容**:
  1. **本番ローリングアップデート (`./scripts/rolling_update.sh --build`)**:
     - `Stage 0: mecari-builder` 初回ビルドを含む新イメージ `madpiero/ttsbot:latest` の裏ビルド（`16m30s`）完了後、最小瞬断で `ttsbot-app-1` を切り替え（`ttsbot-tunnel-1` 無停止維持）。
  2. **ドキュメント最新化**:
     - `README.md` / `README.en.md` / `MANUAL.md` / `RELEASE_NOTES.md` / `NOTICE.md` へ `google/mecari`（Apache-2.0）帰属表示、Mecari × SudachiPy ハイブリッド解析（漢字保持＋局所読み補助）、ローカル分散系向け細粒度 `^` 境界モーラ分割、全文 1 回プロソディ解析→並列 `/synthesis` 分散、プロソディ署名付きキャッシュ（案 A）の最新仕様を反映。
- **本番実機検証結果**:
  - `docker ps --filter name=ttsbot-`: `ttsbot-app-1` `healthy` 復帰、`ttsbot-tunnel-1` 健全稼働。
  - `curl -sS http://127.0.0.1:8088/health`: HTTP 200 OK（`status="ok"`, `is_ready=true`, `guilds_count=2`, `workers.count=12` 全ノード `is_healthy=true`）。
  - `docker logs ttsbot-app-1`: `[Mecari] ネイティブハイブリッド解析エンジンをロード完了 (mecari_prons_pitch.bin)`、ホットウォーム完了 (`SudachiPy/Janome/Mecari=ON/Dict=18420+0, 3272.2ms`)、Bot #1〜#5 接続および既存 VC 自動復旧完了、エラー・トレースバック 0 件。
  - コンテナ内 `docker exec ttsbot-app-1 python3 -c ...`: `is_mecari_available() == True`、`analyze_hybrid('その箱に詰めてる')` → `local_text='その箱に詰めてる'`, `bounds=[4]`、`TextCleaner.split_into_chunks('そうだけど一応キャラ残しててその箱に詰めてるよ', engine='voicevox')` → `[('そうだけど', 10), ('一応キャラ残してて', 10), ('その箱に詰めてるよ', 0)]` を実機確認完了。

## 2026-12-14 22:20 Docker プリビルド切り出し (案1-A) ＆ `mecari` 由来カナ/音素プロソディ救済 (`PROSODY_KANA_MODE`) の実装と本番反映
- **背景・目的**:
  - 本体 `Dockerfile` が毎回 `google/mecari` の C++/Bazel フルビルド（約 16 分）を `HEAD` 追従で実行する構造を解消し、他環境・GitHub Actions でのビルド信頼性と速度（数十秒）を確保する。
  - 同時に、全体 `/audio_query`（`/v1/estimate_prosody`）との拍数・境界照合が万一不一致になった場合でも、チャンク別合成へ落とさず `mecari` 由来の AquesTalk カナ (`is_kana=true`) / COEIROINK `prosodyDetail` で全体イントネーション分散を救済できるようにする。
- **実施内容**:
  1. **Mecari 成果物イメージ切り出し (`Dockerfile.mecari`, `.github/workflows/build-mecari.yml`, `Dockerfile`)**:
     - 検証済み `google/mecari` コミット SHA (`8c688b865ea15adec1c7d8a7454d5dee6aa8ea95`) 固定の `Dockerfile.mecari` と手動実行ワークフロー `.github/workflows/build-mecari.yml` を新設し、42MB のプリビルド成果物 `madpiero/ttsbot-mecari:20261214` を出力。
     - 本体 `Dockerfile` は `ENABLE_MECARI=1`（既定）で `madpiero/ttsbot-mecari:20261214` を参照し、`ENABLE_MECARI=0` または非 `amd64` 環境では自動スキップして `SudachiPy` 単独へフォールバック。
  2. **`mecari` 由来 AquesTalk カナ / COEIROINK `prosodyDetail` 変換 (`src/utils/mecari_bridge.py`)**:
     - `expand_long_vowels_katakana()`・`split_katakana_moras()`・`build_voicevox_kana_from_chunks()`・`build_coeiroink_prosody_from_chunks()` を新設（長音展開・平板 `accent=len(moras)`・促音直後ガード・疑問符/読点境界・COEIROINK 音素＋0/1 アクセント構築、未対応文字時は安全に `None` 返却）。
  3. **設定フラグ・クライアント・Manager 統合 (`src/config.py`, `config.yaml`, `src/tts/voicevox_tts.py`, `src/tts/sharevox_tts.py`, `src/tts/manager.py`)**:
     - `prosody_kana_mode`（`PROSODY_KANA_MODE`: `fallback` [既定] / `always` / `off`）および `fetch_audio_query_from_kana()` を追加。`TTSManager.prepare_distributed_prosody()` で `fallback` 時照合失敗救済 (`ok_kana_fallback`) および `always` 時優先使用 (`ok_kana`) を実装。
  4. **テスト・ドキュメント更新 (`tests/test_mecari_prosody_cache.py`, `README*.md`, `MANUAL.md`, `RELEASE_NOTES.md`)**:
     - 新機能ユニットテスト 9 件追加（合計 19 件・全体 346 件）。各種ドキュメント最新化完了。
- **検証・本番反映結果**:
  - 実機エンジン検証（VOICEVOX `50021` / SHAREVOX `50025` / COEIROINK GPU `192.168.11.200:50031`）：全 4 サンプル（長音・促音・拗音・疑問文・読点・平板型）で正常 `RIFF` WAV 生成を確認。
  - `ENABLE_MECARI=0` ステージビルド (`2.3s`)、ホスト全 `.py` 構文チェック、および CI 再現条件 (`MECARI_LIB_DIR=/nonexistent MECARI_MODEL_PATH=/nonexistent`) サンドボックス全テスト **346 tests OK (23.731s)**。
  - `./scripts/rolling_update.sh --build` による軽量 `Dockerfile` 本番反映：ビルド `106.6s`・合計 `2m30s` で完了し、`ttsbot-app-1` `healthy` 復帰、`is_mecari_available() == True`, `prosody_kana_mode == "fallback"`, `/health` HTTP 200 OK、エラーログ 0 件を確認。

## 2026-12-17 00:18 Master 本体・CI・Worker Agent の Python 3.15 (`python:3.15-slim`) 一括移行と本番反映
- **背景・目的**:
  - 脆弱性対策および最新ランタイム追従のため、Master コンテナ・GitHub Actions CI・Worker Agent 配布構成一式を `python:3.14-slim` から最新の `python:3.15-slim` (`Python 3.15.3`, `glibc 2.41`) へ一括アップデートする。
- **事前隔離検証結果 (本番無影響)**:
  - 一時ビルドイメージ `ttsbot:py315-test`（`88.4s` ビルド完了）にて、`discord.py`, `davey`, `PyNaCl`, `azure-cognitiveservices-speech`, `google-cloud-texttospeech`, `sudachipy`, `aiohttp`, `zstandard`, `cryptography`, `janome`, `edge_tts`, `alkana`, `e2k` 全インポートおよび `libmecari_bridge.so` ロード・解析 (`その箱に詰めてる`, `bounds=[4]`) がエラーなく動作することを確認。
  - サンドボックス隔離テスト (`IMAGE=ttsbot:py315-test`): 全 **346 tests OK (17.140s)**。検証用一時ファイル・イメージは完全破棄。
- **実施内容 (パターン B: 一括更新)**:
  1. **Master 本体 & CI (`Dockerfile`, `.github/workflows/docker-publish.yml`, `src/main.py`)**:
     - `Dockerfile` の全ステージ（`mecari-mode-0`, `builder`, `runner`）を `python:3.15-slim` へ変更。CI の `python-version` を `'3.15'` へ更新。`src/main.py` の起動ログを実ランタイムバージョン動的表示化。
  2. **Worker Agent 追従 (`src/version.py`, `src/web/static/agent.py`, `src/web/static/setup-worker.sh`, `src/web/static/setup-worker.ps1`, `scripts/check_workers.sh`)**:
     - `AGENT_VERSION` を `"3.15.6"` → `"3.15.7"` へ更新し、`agent.py` の自己更新 Python バージョン下限および `docker-compose.agent.yml` 自動書換先を `python:3.15-slim` (`(3, 15)`) へ引き上げ。セットアップスクリプトおよび監視スクリプトのチェックも `3.15` へ統一。
  3. **`RELEASE_NOTES.md`**: Python 3.15 移行および Worker Agent `v3.15.7` 自動追従の内容へ更新。
- **検証・本番反映結果**:
  - `bash -n` および `py_compile` 構文チェック全件通過。
  - `./scripts/rolling_update.sh --build` による本番反映（`36s`、イメージビルド `1.9s`）完了：`ttsbot-app-1` `healthy` 復帰、`ttsbot-tunnel-1` 無停止、`/health` HTTP 200 OK、`Python 3.15.3` + `is_mecari_available() == True`、起動エラーログ 0 件。
  - 本番イメージでの最終サンドボックス全単体テスト: **346 tests OK (24.047s)**、検証用一時コンテナ・イメージ残骸ゼロを確認済み（`git push` / GitHub リリースはユーザー確認待ち）。

## 2026-12-17 13:40 Python 3.15 移行後の総点検: Worker Agent ランタイム追従の修正・3.15 標準機能による効率化 (Agent v3.15.9)
- **背景・目的**:
  - Python 3.15 移行後の全体点検で、Worker Agent が Agent 本体のみ v3.15.7 に更新され `python:3.14-slim` のまま残り、Master 調停モードではランタイム更新が二度と発火しないことを確認した。あわせて 3.15 で削除・非推奨となった API の使用有無、3.15 の新機能で置き換えられる箇所を点検した。
- **点検結果 (3.15.3 本番イメージ)**:
  - 全 `.py` を警告有効でコンパイル・全モジュール import: プロジェクト由来の警告 0 件。3.15 で削除された API の使用なし。UTF-8 モード既定化 (PEP 686) の影響なし。
  - ライブラリ由来の将来の削除予定: `discord.py` 2.7.1 の `asyncio.iscoroutinefunction` (3.16) と `PyNaCl` 1.5.0 の `typing.ByteString` (3.17)。前者は discord.py master で修正済み (未リリース)、後者は PyNaCl 1.6.0 以降で修正済みだが discord.py 2.7.1 が `PyNaCl<1.6` に固定。いずれも discord.py の次期リリース待ちのため、3.16 移行時に再確認する。
- **実施内容**:
  1. **Worker Agent ランタイム追従 (`agent.py`, `server.py`)**: Agent が登録・ハートビートで `python_version` / `python_upgrade_pending` を報告し、Master は Agent バージョンが最新でも旧 Python のノードへ Agent 段階の更新を許可。再作成失敗時は 6 時間再要求しない。compose の Python イメージは目標より古いタグのみ書き換え。
  2. **Agent コンテナ再作成のマウント不具合修正**: ヘルパーコンテナ (作業ディレクトリ `/work`) から `docker-compose.agent.yml` を実行すると相対パスが「ホスト上の `/work/...`」として解決され、再作成後の Agent が `agent.py` を見つけられず再起動を繰り返していた。相対パスをホスト絶対パスへ変換した `docker-compose.agent.recreate.yml` で再作成し、ホスト側パスを特定できない場合は再作成を見送る。`get_host_work_dir()` はコンテナ内パス (`/work`) を無効扱いにする。
  3. **3.15 対応・効率化**: `asyncio.iscoroutinefunction` の廃止、ログ圧縮を標準 `compression.zstd` へ移行 (`zstandard` / `zstd` パッケージ削除)、`.pyc` 事前コンパイルと `PYTHONDONTWRITEBYTECODE` 撤廃、`scripts/profile_live.sh` (Python 3.15 標準サンプリングプロファイラによる稼働中計測) を追加。
  4. **その他**: CI 構文チェックの対象漏れ修正と Worker 用スクリプトの 3.14 互換チェック追加、配信用 `volunteer_worker.py` の最新化、`config.json` / Slave `.env` の BOM 問題修正、Dockerfile の `python3-dev` 削除、`.dockerignore` のサブディレクトリ対応、`.env` に依存していたテストの隔離、`update.sh` のヘルスチェック待機を 120 秒へ延長。
- **検証・本番反映結果**:
  - 3.15 本番イメージで全 **371 tests OK**、`agent.py` / `volunteer_worker.py` の Python 3.14 構文チェック通過。
  - 初回の反映で、v3.15.7 / v3.15.8 Agent の再作成処理によりローカルと Windows Worker 1 台の Agent が起動不能になったため、ホスト側から compose で再作成して復旧 (両台とも `python:3.15-slim` で正常稼働)。修正版 `agent.py` を配信後、`./update.sh --build --skip-git` で v3.15.9 を反映: `/health` 200 OK、Piggyback 更新で Windows Worker が v3.15.9 (Python 3.15) へ移行完了。
  - 起動 import 時間: 約 2.6 秒 (初回) → 約 1.5 秒 (2 回目以降)、イメージ約 30 MB 削減。

## 2026-12-17 15:00 update.sh の更新通知の認証修正・HA Slave コード同期の安定待ち
- **背景・目的**:
  - `update.sh` 手順 7 (ボランティアワーカー / HA Standby Slave への更新通知) は、管理者認証が必要な API を認証なしで呼んでいたため常に 401 となり、例外も握りつぶされていた。HA Slave は Master の `code_hash` 変化で自動同期していたため実害は小さかったが、通知が届いたように見えて実際は届いていなかった。
  - HA Slave は `code_hash` (`/app/src/**/*.py` の名前・mtime・サイズ) の変化を 5 秒間隔で検知して即時同期するため、Master ホストで `src` を編集している途中の状態が Slave に配られ、編集のたびに Slave が再起動しうる。
- **実施内容**:
  1. **内部運用トークン (`server.py`, `update.sh`)**: Master が起動ごとに `secrets.token_urlsafe(32)` をコンテナ内 `/tmp/ttsbot-internal-token` (0600) へ発行。`X-TTSBot-Internal-Token` が一致し、かつ接続元がループバック直結 (X-Forwarded-For / Cloudflare ヘッダーなし) の場合のみ `/api/worker/broadcast_update` と `/api/ha/broadcast_update` の管理者認証を省略。`update.sh` 手順 7 はトークンを読んで通知し、結果・失敗理由を表示する。
  2. **HA Slave のコード同期待ち (`ha_watchdog.py`)**: 新しい `code_hash` を検知してから同じハッシュが `TTSBOT_CODE_SYNC_SETTLE_SECONDS` (既定 120 秒) 続いた場合だけ同期。途中でハッシュが変われば待ち直し、元に戻れば待ち状態を解除。`force_update` (明示的な更新通知) は待たない。
  3. **テスト**: 内部トークン判定 (正常 / 不一致 / 非ループバック / プロキシ経由 / 保存失敗時無効) と同期待ちのテストを追加。HA Watchdog の自動更新テストが永続化ファイル (`/app/data`) を共有し、60 秒以内の再実行で失敗していたためテストごとに一時ディレクトリへ分離。
- **検証・本番反映結果**:
  - 3.15 本番イメージで全 **381 tests OK** (連続 3 回実行でも安定)。
  - `./update.sh --build --skip-git` で反映: 手順 7 で初めて通知が成功 (`/api/worker/broadcast_update` / `/api/ha/broadcast_update` とも 200)。トークンなし・不一致・コンテナ外からの正しいトークンはいずれも 401。トークンファイルは 0600。
  - HA Slave 2 台とも新しい `ha_watchdog.py` へ同期済み。Master 側でソースの更新時刻を変えると、検知時に待機ログを出し、ちょうど 120 秒後に同期することを確認。

## 2026-12-17 15:40 HA Standby Slave の Docker イメージ自動追従
- **背景・目的**:
  - Python 3.15 移行後の確認で、Master は 3.15.3 だが HA Standby Slave 2 台は 3.14.10 (セットアップ時に取得した 2026-11-27 のイメージ) のままだった。Slave はソースコード (`/app/src`) だけを Master から同期し、イメージを更新する仕組みが無かった。最新コードは 3.14 でも import できたが、旧イメージには mecari ネイティブライブラリが無く、昇格時は読み・抑揚解析の品質が下がる状態だった。今後のランタイム更新 (3.16 など) でも同じことが起きるため、仕組みとして対処する。
- **実施内容**:
  1. **ランタイム指紋 (`Dockerfile`, `src/utils/runtime_image.py`)**: イメージ構築時に Dockerfile + requirements.txt の SHA-256 (先頭 16 桁) を `/app/.runtime_fingerprint` に保存。Master は `/api/ha/status` で指紋と Python バージョンを返す。
  2. **Slave の自動追従 (`ha_watchdog.py`)**: 指紋が Master と異なれば、待機中・Master 正常・計画更新中でない・アプリ非稼働の条件で、`300 秒 + (Priority-1)×600 秒` 待ってから `docker:cli` ヘルパーを起動。ヘルパーは compose ファイルの存在確認 → イメージ pull → 取得イメージの指紋照合 (不一致なら変更せず終了) → 待機用 app を `up --no-start` で作り直し → 最後に watchdog を作り直す。結果は `data/ha_image_update_result.json` に残し、新しい watchdog がログへ出す。試行は 30 分に 1 回まで。プロジェクトディレクトリは同じパスでマウント (相対パス解決を壊さない) し、Mounts 指定で存在しないホストパスを作らない。Windows 形式のパスは対象外。
  3. **Master 側・ダッシュボード (`server.py`, `app.js`)**: Slave がヘッダーで Python バージョン・指紋・更新状況を報告し、ノード一覧 API とダッシュボードに表示。
  4. **compose (`docker-compose.slave.yml`)**: `TTSBOT_AUTO_IMAGE_UPDATE` と `TTSBOT_CODE_SYNC_SETTLE_SECONDS` を渡すように追加。
- **検証**:
  - 全テスト OK (3.15)、HA 関連テストは 3.14 でも OK (Slave は更新完了まで 3.14 イメージで新しい watchdog を動かすため)。
  - 使い捨ての compose プロジェクトで、実際の `docker:cli` ヘルパー + Docker Socket API による起動 → app (起動せず) と watchdog の作り直し → マウント先が正しいホスト絶対パスであること、ヘルパーの自動削除を確認。存在しないホストパスはコンテナ作成が拒否されディレクトリが作られないことを確認。
- **本番展開時の不具合と修正**:
  - 初回の CI ビルドが失敗: `.dockerignore` が `Dockerfile` をビルドコンテキストから除外していたため、指紋計算の `COPY Dockerfile` が失敗。除外を外し、除外されていないことを確認するテストを追加 (イメージに残るのは指紋のみ)。
  - Priority 1 の Slave で、起動したイメージ更新ヘルパーが 5 秒後に停止された: 既存の app コンテナ判定 (名前に `ttsbot` を含むもの) がヘルパー `ttsbot-slave-image-updater-*` を app と誤認し、「Master 正常なのに Slave の app が稼働中」としてフェイルバック処理が停止していた。ヘルパーのラベル (`ttsbot.role=slave-image-updater`) と名前 (`updater`) を app 判定から除外し、テストを追加。同時に停止扱いとなった他 2 コンテナは元から停止中の待機用 app / tunnel で影響なし。
  - 修正版の配布後、Priority 1 の Slave で自動更新が完了: watchdog と待機用 app が `Python 3.15.3` (指紋一致) で再作成され、mecari 利用可能、マウント・DB 同期とも正常。
  - Priority 2 の Slave も手作業なしで予定時刻 (検知から 900 秒後) に自動更新が完了 (`Python 3.15.3`、指紋一致、mecari 利用可能)。
  - 更新前のイメージが未使用のまま残る (約 1.4 GB/台) ため、ヘルパーが更新完了後に「更新前のイメージ ID」だけを `docker image rm` するよう追加 (prune は使わず他プロジェクトのイメージに触れない。使用中なら Docker が拒否)。今回分の旧イメージは同じ方法で 2 台から削除。

## 2026-12-17 19:00 Worker の VOICEVOX ENGINE を 0.26.2 へ更新・GPU Worker の GPU 合成を有効化
- **背景・目的**:
  - ローカル TTS の高速化を検討する中で、全 Worker の VOICEVOX ENGINE が 0.23.0 (2025-05-10 のイメージ) のままと判明。配布していたタグ `cpu/nvidia-ubuntu20.04-latest` は公式で更新が止まっており、最新安定版 0.26.2 (2026-11-14) は ubuntu22.04 / 24.04 系のタグで配布されている。
  - 調査の過程で、GPU を割り当てた Worker の VOICEVOX が CPU で合成していたことも判明。配布 Compose テンプレートが旧イメージ向けの起動コマンド (`python3 ./run.py ... --cpu_num_threads N`) で上書きしており、GPU 版イメージ既定の `--use_gpu` が消えていた。
  - OSS として配布しているため、この環境だけを手で上げるのではなく、マニフェスト・Agent・セットアップスクリプトで全利用者に行き渡る形で対処する。
- **実施内容**:
  1. **イメージの固定 (`server.py`)**: `VOICEVOX_ENGINE_VERSION = "0.26.2"` から `nvidia-0.26.2` / `cpu-0.26.2` を組み立ててマニフェストに載せる。`TARGET_MANIFEST_VERSION` を `2026.12.17.1` に上げ、全 Worker を順次再構成。
  2. **起動設定 (`server.py` の compose テンプレート, `setup-worker.sh`, `setup-worker.ps1`)**: 0.24 以降のイメージはエントリポイントが同梱バイナリを起動し、設定を環境変数で受け取る (`VV_HOST=0.0.0.0` 既定、nvidia 版は `VV_USE_GPU=1` 既定)。command の上書きをやめ、スレッド数は `VV_CPU_NUM_THREADS` で渡す。テンプレートの置換キーは変えていないため旧 Agent でも展開できる。
  3. **旧イメージの片付け (`agent.py` v3.15.10)**: 再構成前の compose から VOICEVOX のイメージを読み、新エンジンのヘルスチェック成功後に旧イメージだけを `DELETE /images/{ref}` (強制なし) で削除。対象は `voicevox/voicevox_engine:` の公式イメージに限定し、使用中なら Docker が拒否する。新エンジンが起動しない場合は残す。
  4. **段階更新 (`server.py`)**: `FULL_RECONFIG_MIN_AGENT_VERSION` を `3.15.10` に上げ、各 Worker はまず Agent のみ更新 → 新 Agent で構成再適用 (片付け込み) の順に進む。
  5. **テスト (`tests/test_voicevox_engine_image.py`)**: 版の固定、配布ファイル間のイメージ一致、テンプレートが既存の置換キーで展開でき command を上書きしないこと、旧イメージ読み取り、片付けの対象限定・強制なし・使用中の扱い、段階更新の条件。
- **検証**:
  - 全 **413 tests OK** (3.15 本番イメージ)。
  - API 互換: 0.23.0 と 0.26.2 で `/speakers` `/audio_query` `/accent_phrases?is_kana=true` `/synthesis` `/initialize_speaker` `/version` を比較。既存 99 スタイルの ID・名前は不変、11 キャラクター・29 スタイル追加、audio_query のキー構成も同一。スタイル種別は `talk` → `streaming_talk` に変わったが、Bot は種別で絞り込んでいない。
  - 配布テンプレートを実際に展開した compose で 0.26.2 (CPU) が起動し、スレッド数が環境変数で反映されることを確認。
  - CPU (4 スレッド): 0.23.0 と 0.26.2 で合成時間はほぼ同等 (RTF 0.34〜0.60)。
  - GPU Worker 2 台で 0.26.2 の GPU 版を試験起動: どちらも CUDA で動作 (旧世代 GPU を含む)。CPU 合成比で合成時間 5〜10 倍短縮 (32 文字: 約 1.5〜1.9 秒 → 約 0.17〜0.23 秒)。VRAM 追加使用は約 0.7GB、コンテナのメモリ使用は 0.6〜0.9GB。
  - 試験用コンテナ・イメージは削除済み (本番で使う 0.26.2 イメージは残置)。
- **展開時の不具合と修正 (段階更新の引き継ぎ)**:
  - 最初の Worker で「Agent のみ更新」は完了したが、続く構成再適用の許可が出なかった。Master はピギーバック更新のノードを HTTP の接続元 IP で識別しており、Agent 再起動後に LAN 直結から Cloudflare Tunnel 経由へ接続経路が変わったため、接続元がトンネル用コンテナの IP になり、更新中ノードと別物と判定されていた (15 分のタイムアウト + 15 分のクールダウン後に再許可されるため止まりはしないが、1 台あたり 30 分以上余計にかかる)。
  - さらに、ドレイン判定はノードプールに登録されたホスト (LAN IP) で行うため、接続元 IP がプロキシの IP だとドレインも効かない。
  - ノードプールに登録されたホスト (ループバック以外) を優先して識別し、未登録時のみ接続元 IP を使うよう修正 (`_resolve_piggyback_host`)。テストを追加 (全 415 tests OK)。
  - 識別修正の反映後、最初の Worker に構成再適用の許可が出たが、Agent のマニフェスト取得が `HTTP 403` で失敗。Agent はマニフェスト取得 (構成再適用時・定期チェック時の 2 か所) で `X-Worker-Token` を付けておらず、LAN 直結 (認証免除) では通るが、トンネル経由 (WAN 扱い) では拒否されていた。LAN に Master が無い構成では従来から構成更新できなかったことになる。両方にトークンを付与し、Agent を v3.15.11、`FULL_RECONFIG_MIN_AGENT_VERSION` を 3.15.11 に上げて段階更新をやり直し (全 417 tests OK)。
  - 補足: 再起動直後の Agent が LAN 上の Master を検出できずトンネル経由になったのは一時的な失敗 (現在は LAN の Master に到達可能)。WAN 経由のハートビートに返す `master_lan_url` はコンテナ内のブリッジ IP になり、Worker から到達できないため LAN 直結へ戻れない。別途改善候補。
- **展開結果 (20:28 完了)**:
  - 全 4 Worker が Agent v3.15.11 / Manifest 2026.12.17.1 となり、VOICEVOX ENGINE 0.26.2 で稼働 (GPU Worker は `nvidia-0.26.2` で CUDA 使用を起動ログで確認、CPU Worker は `cpu-0.26.2`)。各 Worker で `/audio_query` → `/synthesis` の合成が成功。
  - 旧イメージ (`*-ubuntu20.04-latest`、GPU 版 11.4GB / CPU 版 2.7GB) は全 Worker で Agent が自動削除 (新エンジンのヘルスチェック成功後)。
  - 合成時間 (21 文字、2 回目以降): GPU Worker 約 85〜190ms、CPU Worker 約 1.0〜1.3 秒。GPU は話者ごとの初回合成のみモデル読み込みで 0.4〜4 秒かかる (既存の話者プリウォーム `/initialize_speaker` で吸収)。
- **今後の改善候補 (今回は未対応)**:
  - Agent は構成再適用の開始時に manifest_version を先行保存するため、Master はモデル照合・再ビルドの途中で「更新完了」と判定し、次のノードの更新を始めてしまう (今回 2 ノードが同時に再構成中になった)。
  - 構成再適用のたびに全 COEIROINK モデル (約 30GB) を SHA-256 で照合するため、ディスクの遅いノードでは 1 台 25〜40 分かかる。
  - Agent 側の自動更新クールダウン (15 分) 内に Master が出した単発の更新許可は無視され、Master 側のタイムアウト + クールダウンまで待つ (Agent の版を短時間に連続で上げた場合に発生)。
  - WAN 経由のハートビートに返す `master_lan_url` はコンテナのブリッジ IP になり、Worker が LAN 直結へ戻れない。

## 2026-12-19 21:40 エンジン更新中の正常 Worker の誤隔離・Worker ログの重複保存・COEIROINK 起動待ち不足の修正 (Agent v3.15.12)
- **経緯**: Worker のエラーを 3 日分さかのぼって調査した。継続中の障害は無かったが、次の 3 件が見つかった。
- **事象と原因**:
  1. VOICEVOX の段階更新中、Master の試聴音声の事前生成が、新版で増えたスタイルを旧版のエンジンにも要求していた。旧版は「無効な speaker_id」で HTTP 500 を返し、`NodeLease` がこれを故障とみなして全ノードを繰り返し隔離し、障害 DM を送っていた。
  2. `WorkerLogCollector` は毎回 300 行を取得するのに、重複の照合は末尾 200 行、ローテーション後の保持は 100 行だった。範囲外の行が毎分書き足され、同じ行が最大 32 回保存されていた。
  3. COEIROINK の起動は実測 34〜70 秒だが、Master のプリウォームは 12 秒、Agent は約 60 秒で待つのをやめていた。また起動途中に別の起動要求が来ると、Agent は準備完了前に成功を返していた。
- **実施内容**:
  1. `src/tts/base.py` / `node_pool.py` / `voicevox_tts.py` / `sharevox_tts.py`: 合成失敗時に `/speakers` を照合し、未保有スタイルなら `UnsupportedStyleError` とした。隔離・通知はせず、保有スタイルを 5 分間記録して候補から外し、別のノードで合成し直す。`manager.py` の事前生成は、稼働中のどのノードにも無い声を飛ばす。
  2. `src/utils/worker_log_collector.py`: 照合範囲と保持行数を取得行数の 2 倍以上にした。
  3. `src/web/static/agent.py`: COEIROINK の起動待ちを 120 秒にし、起動途中の要求も準備完了まで待たせた。Master 側は 130 秒。`src/resource_manager.py` では起動待ちをモデルロード用セマフォの外に出し、他エンジンの準備を止めないようにした。
- **検証**: `tests/test_worker_rollout_and_log_fixes.py` (9 件) を追加。修正前のコードでは失敗することを確認した。全 433 件成功。実エンジンでも、未知スタイルの要求後にノードが隔離されないことを確認した。
- **制限**: WebSocket 接続のボランティア Worker は `/speakers` を照合できないため、未保有スタイルの失敗は従来どおり隔離される。

## 2026-12-25 22:08 `api_worker_heartbeat` の `request.transport` None ガード追加
- **経緯**: 過去 1 週間（2026-12-18〜2026-12-25）のログ調査にて、`2026-12-19 21:18:20` に `src/web/server.py` の `api_worker_heartbeat` で `AttributeError: 'NoneType' object has no attribute 'get_extra_info'`（1 件）を確認。直前のイベントループ一時停滞（`discord.gateway 12.5s behind`）時に Worker 側がタイムアウト切断し `request.transport` が `None` になったことで発生していた。
- **実施内容**:
  1. `src/web/server.py:6284` を同ファイル内他 5 箇所と同じ `peername = request.transport.get_extra_info('peername') if request.transport else None` に統一。
  2. `tests/test_worker_rollout_and_log_fixes.py` に `request.transport=None` でも `AttributeError` にならず 200 応答する回帰テスト `TestWorkerHeartbeatNoneTransport` を追加。
- **検証**: 一時コンテナ (`madpiero/ttsbot:latest`, `--rm`) で `tests.test_worker_rollout_and_log_fixes` を実行し **10 tests OK**。
- **本番反映**: 2026-12-25 22:25 完了（`./update.sh --build --skip-git` にて下記 NodePool / 名前再プリキャッシュ改修とまとめて反映。`/health` 200 OK、起動エラー 0 件、HA Standby Slave 2 台へのスナップショット配信完了）。

## 2026-12-25 22:13 NodePool CPU 誤ルーティング対策 (1-A/1-B/1-C) および 設定・辞書変更時の名前再プリキャッシュ
- **経緯**: 過去 1 週間（2026-12-18〜2026-12-25）のフォールバック 76 件のうち 62 件が 12/23 に集中。調査の結果、(1) モデル切替コールドロードの外れ値で GPU プロファイラが汚染され、フラット比較する `prefer_earliest_finish` が空き GPU より初期値のままの CPU ノードを誤選択し、Speculative キャンセル時に学習されないままループしていたこと、(2) 名前事前キャッシュが VC 入室時のみ発火し、VC 参加中の話者・`strip_name_brackets`・辞書変更後に未キャッシュ＋Azure フォールバックでキャッシュ未保存が連鎖していたことが判明。
- **実施内容**:
  1. **1-A コールドロード外れ値ガード (`src/utils/latency_profiler.py`)**: `NodeLatencyProfile._resolve_prior()` / `_max_ms_per_char()` を追加。`record()` で GPU スパイク（`>= max(1800ms, expected*2.5, prior*3.0)`）およびウォームアップ後スパイク（`>= max(2500ms, expected*3.0)`）を検知し、Winsorize＋`alpha=0.05`（短文 `base_latency_ms` 更新スキップ）で汚染を防止。通常更新にも物理レート上限クランプを適用。
  2. **1-B キャンセル時の下限観測フィードバック (`src/utils/latency_profiler.py`, `src/tts/node_pool.py`)**: `record_lower_bound()` / `record_synth_lower_bound()` を追加し、`NodeLease.__aexit__` で `asyncio.CancelledError` 時も隔離はせず経過時間が推定値を上回る場合のみ控えめな重み（`alpha=0.15`）で推定値と `last_latency_ms` を更新し、楽観ノードへの吸い込みループを遮断。
  3. **1-C 空き GPU 優先ガード (`src/tts/node_pool.py`)**: 共通メソッド `_select_earliest_finish_node()` を追加し、`peek_earliest_finish()` および `acquire_node(prefer_earliest_finish=True)` の両方で、空き GPU（`active_count == 0` かつ `pending_est_ms <= 0.0` かつ未ロック）が存在する間はアイドル CPU より必ず GPU 群から最短を選定するよう変更（全 GPU ビジー時のみ従来通り CPU を許可）。
  4. **名前再プリキャッシュ (`src/tts/manager.py`, `src/cogs/vc_handler.py`, `src/cogs/commands.py`, `src/web/server.py`)**:
     - `TTSManager.get_audio_path()` に `local_only: bool = False` を追加し、単一・複数チャンク双方で `_synthesize_single_chunk()` へ透過。
     - `VCHandlerCog._cache_member_name_prefix()` はローカルプロバイダに対し `local_only=True` かつタイムアウト 12.0s（従来 5.0s）で実行し、冒頭で短期クリーンキャッシュを無効化。
     - `invalidate_author_name_cache()` / `schedule_member_name_precache()`（1.5s デバウンス＋VC 在室確認＋任意のモデルプリウォーム）/ `schedule_guild_vc_name_precache()`（変更語が `display_name` に部分一致する VC メンバーのみ対象）を追加。
     - Web API（`api_set_my_voice`, `api_sync_voice`, `api_admin_update_guild_user_voice`, `api_upsert_my_dict`, `api_delete_my_dict`, `api_add_dict`, `api_delete_dict`, `api_delete_dict_batch`, `api_update_dict`, `api_import_dict`）、Discord コマンド（`VoiceSelectView.select_callback`, `/voice`, `/userdict add/delete`, `/dict add/delete`）、誤読提案承認（`MisreadSuggestionEditModal` / 一括承認）からマルチ Bot 横断で呼び出すよう接続。
- **検証**: 新規回帰テスト `tests/test_routing_and_name_precache.py`（10 件）を追加。一時コンテナ (`madpiero/ttsbot:latest`, `--rm`) で新規テスト **10 tests OK**、続けて全テストスイート **444 tests OK (34.006s)**。
- **本番反映**: 2026-12-25 22:25 完了（`./update.sh --build --skip-git`、バックアップ: `data_backup/20261225_222215`）。新コンテナ `ttsbot-app-1` `/health` 200 OK、`bot.is_ready=true`、`database=connected`、`workers=12`（VOICEVOX 4 台 online）、`data/.ha_updating` 解除済み、HA Standby Slave 2 台（`192.168.11.244` / `192.168.11.248`）へ最新コードスナップショット配信完了、起動後の `ERROR` / `Traceback` 0 件。

## 2026-12-28 00:15 アップデートメンテナンス（プラン 2 + `agent.py` v3.15.13）およびプラン 3 検証
- **実施内容**:
  1. **依存パッケージ更新 (`requirements.txt`)**: `janome>=0.6.0`, `edge-tts>=7.4.3`, `azure-cognitiveservices-speech>=1.53.2`, `PyYAML>=6.0.5`, `cryptography>=51.0.1` へ最新化（`PyNaCl` は `discord.py 2.7.1` の `PyNaCl<1.6` 制約のため `1.5.0` 据え置き）。
  2. **Deprecation / 警告解消**:
     - `tests/` 8 ファイルから aiohttp 非推奨の `@unittest_run_loop` 計 49 箇所と未使用インポートを削除。
     - `src/web/static/agent.py`（v3.15.12 → **v3.15.13**, `src/version.py` 同期）: `AGENT_APP_KEY = web.AppKey("agent", WorkerAgent)` を導入し、`request.app["agent"]` / `app["agent"]` 計 14 箇所を移行（`tests/test_audit_remediation_11_to_19.py`, `tests/test_coeiroink_gpu_warmup_and_empty_text.py` も同期）。
     - `Dockerfile`: `ARG MECARI_PLATFORM=linux/amd64` 経由の `FROM --platform=${MECARI_PLATFORM}` に変更し BuildKit の `FromPlatformFlagConstDisallowed` 警告を解消。
     - `.github/workflows/build-mecari.yml`: `docker/login-action@v3` → `@v4` に更新、デフォルトタグ/コミットを `20261227` / `b5e9c9445617e23acef3c295ce03df6b96ac4de4` に更新。
  3. **Mecari 最新化 (`Dockerfile.mecari`, `Dockerfile`)**:
     - コミット `b5e9c9445617e23acef3c295ce03df6b96ac4de4`＋`models-20261226`（非圧縮 `.bin`）へ更新し、`.xz`/`.bin` 両対応に改修。
     - `madpiero/ttsbot-mecari:20261227`（44.1MB）をローカルビルド成功（15m28s）。旧比で `libmecari_bridge.so` 13M → 12M、ロード時最大 RSS **94.5MB → 59.22MB（約 37% 削減）**。
     - 新モデルの助数詞・英数字読み変更（`"5s"`: `ゴエス` → `ファイブエス`）を確認（他の主要 14 サンプルは完全一致）。`tests/test_kanji_and_common_dict.py:115` の期待値を本質契約（英数字を残さずカタカナ化＋「エス」含む）へ更新。
- **検証**:
  - テスト用イメージ `ttsbot-maint-test:latest`: Python 3.15.3 / `janome 0.6.0` / `edge-tts 7.4.3` / `pip check` 問題なし / `FromPlatformFlagConstDisallowed` 警告 0 件。
  - ホスト Python 3.14.4 で `agent.py` 等の構文チェック OK。
  - `-W default`（Deprecation / PendingDeprecation / Future / `NotAppKeyWarning` 有効）で全 **444 tests OK (23.298s)**。残る警告は上流由来の 2 件（`PyNaCl` / `discord.py`）のみで自前コード・テスト由来は **0 件**。
  - 使い捨てイメージ `ttsbot-maint-test:latest` および検証用一時コンテナは削除済み（`madpiero/ttsbot-mecari:20261227` は残置）。
- **プラン 3 検証（コード未変更）**:
  - **SHAREVOX `ubuntu:24.04` 化**: CPU 版・GPU downloader ステージともにビルド成功。CPU 版一時コンテナで `/version` (`200 "0.2.1"`), `/speakers` (`200`, 9 話者), `/audio_query` (`200`), `/synthesis` (`200`, `RIFF` WAV 162KB) 完全動作を確認（一時資産削除済み）。※GPU 版最終ランタイムは公式 `sharevox/sharevox_engine:nvidia-ubuntu20.04-latest` のまま維持。
  - **COEIROINK 最新版 (`v.2.15.1` 系)**: Linux GPU 版は CUDA 12.8 推奨であり、CUDA 12.8 で Pascal 世代（GTX 1080 Ti）が非推奨・実行時トラブルリスク高のため現状 `v.2025.4.1` 据え置き推奨。
- **本番反映 / Docker Hub push**: 本番反映は 2026-12-28 00:45 完了（`./update.sh --build --skip-git`、バックアップ: `data_backup/20261228_004434`）。
  - `ttsbot-app-1`: `Up 9 hours (healthy)`、`/health` `ok`（`bot_ready=True`, `guilds=2`, `db=connected`, `workers=12`）。
  - 実稼働バージョン: Python `3.15.3` / `janome 0.6.0` / `edge-tts 7.4.3` / `AGENT_VERSION 3.15.13` / 新 Mecari（`libmecari_bridge.so` 12M, `mecari_prons_pitch.bin` 29M）。
  - 反映後ログ（00:44〜09:25）: `bot.log` / `web.log` ともに `ERROR` / `CRITICAL` / `Traceback` **0 件**。
  - HA / Worker: HA Standby Slave 2 台（`slave_f960592ba045_00af7ef3`, `slave_92db75a83282_e7fcf41e`）へスナップショット配信済み、Worker 全 4 台（`.245`, `.248`, `.207`, `.200`）がピギーバック自動更新で `v3.15.12 → v3.15.13` 完了・ドレイン解除済み。`data/.ha_updating` 解除済み・一時コンテナ残骸なし。
  - Docker Hub への `madpiero/ttsbot-mecari:20261227` 公開および Git push は未実施。

## 2026-12-28 09:37 SHAREVOX `ubuntu:24.04` 化 & COEIROINK `v.2.15.1` GPU 世代/ドライバ自動分岐 (Agent v3.15.14 / Manifest 2026.12.28.1)
- **経緯**: SHAREVOX の `ubuntu:20.04` EOL 解消と、COEIROINK `v.2.15.1`（PyTorch `2.10.0+cu128` 同梱・`engine/_internal/torch/lib` 構成）を GTX 1080 Ti（`sm_61`）非互換を回避しつつ RTX 3090 / CPU へ安全に展開するための自動分岐および既存 Worker の 2 段階更新対応を実施。
- **事前検証**:
  - COEIROINK `v.2.15.1` GPU ZIP（1.5GB）内の `engine/_internal/torch/version.py` が `__version__ = '2.10.0+cu128'` であることを確認。
  - COEIROINK `v.2.15.1` CPU ZIP（843MB）を `ubuntu:24.04` 一時コンテナで起動し、`/v1/speakers` (`200`, count=1), `/v1/estimate_prosody` (`200`), `/v1/synthesis` (`200`, `RIFF` WAV 80KB) を確認。
- **実施内容**:
  1. **`src/version.py` / `src/web/server.py`**: `AGENT_VERSION = "3.15.14"`, `TARGET_MANIFEST_VERSION = "2026.12.28.1"`, `FULL_RECONFIG_MIN_AGENT_VERSION = "3.15.14"`。SHAREVOX CPU/GPU downloader を `ubuntu:24.04` へ更新（GPU ランタイムは公式 `nvidia-ubuntu20.04-latest` 維持）。COEIROINK マニフェストへ `modern` (`v.2.15.1`, `nvidia/cuda:12.8.0-base-ubuntu24.04`, `cc>=7.5` & `driver>=570.0`) / `legacy` (`v.2025.4.1`, `nvidia/cuda:11.8.0-base-ubuntu22.04`) / `cpu` (`v.2.15.1`, `ubuntu:24.04`) および `_internal/torch/lib` 両対応 `entrypoint_sh` を追加。
  2. **`src/web/static/agent.py` (v3.15.14)**: `select_coeiroink_gpu_edition()` / `get_local_image_id()` / `remove_superseded_built_image()` を追加。`get_system_specs()` で `nvidia-smi` から `compute_cap`・`driver_version` を取得（旧ドライバ向けフォールバック付き）。`apply_manifest()` の `compose up --build` タイムアウトを `600s → 1200s` へ延長し、再ビルド後の旧 SHAREVOX/COEIROINK イメージ ID は新エンジン起動確認後のみ強制なしで自動削除。
  3. **`src/web/static/setup-worker.sh` / `setup-worker.ps1`**: SHAREVOX `ubuntu:24.04`、COEIROINK GPU 世代／ドライバ分岐＋CPU `v.2.15.1`、`LD_LIBRARY_PATH` の `_internal/torch/lib` 対応を同期。
  4. **`tests/test_worker_engine_upgrades.py`**: 10 件の回帰テストを追加。
- **検証**: Python 3.14 `py_compile` OK、`bash -n setup-worker.sh` OK。一時コンテナ（`-W default`）で全 **454 tests OK (26.788s)**、自前コード・テスト由来の Deprecation / `NotAppKeyWarning` **0 件**（上流 `PyNaCl` / `discord.py` の 2 件のみ）。
- **本番反映**: 2026-12-28 09:37 完了（`./update.sh --build --skip-git`、バックアップ: `data_backup/20261228_093557`）。`ttsbot-app-1` `healthy`（`AGENT_VERSION=3.15.14`, `health=ok`, `bot_ready=True`, `db=connected`, `workers=12`）、起動エラー **0 件**、HA Standby Slave 2 台へスナップショット配信済み、`192.168.11.200` へ 2 段階ピギーバック更新（`3.15.13 → 3.15.14`, `Manifest 2026.12.17.1 → 2026.12.28.1`）開始を確認。
- **Git / Docker Hub / Release**: 未実施（次のフェーズで実施予定）。


## 2026-12-28 10:10 COEIROINK `v.2.15.1` GPU (CUDA 12.8) 依存ライブラリ不足の修正 (Manifest 2026.12.28.2) & Mecari `20261227` 公開
- **事象**: `Manifest 2026.12.28.1` の実機展開で、`worker_MasterDebian` / `worker_MasterUbuntu`（CPU）は全 3 エンジン正常稼働＆旧イメージ削除まで完了した一方、RTX 3090（`worker_MASTERSOMEN2022`）の `COEIROINK_LINUX_GPU_v.2.15.1` 起動時に `ImportError: libcudnn.so.9: cannot open shared object file` が発生。
- **原因**: `COEIROINK_LINUX_GPU_v.2.15.1` ZIP（PyTorch `2.10.0+cu128`）は `nvidia/*/lib` を同梱しておらず、`nvidia/cuda:12.8.0-base-ubuntu24.04` 上で `libcudnn.so.9`, `libcusparseLt.so.0`, `libcupti.so.12`, `libnvshmem_host.so.3`, `libtbb.so.12` が不足していた。
- **検証・修正**:
  - `nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04` 一時コンテナで `ldd` 全件検証し、必要 apt パッケージ（`libcusparselt0-cuda-12 cuda-cupti-12-8 libnvshmem3-cuda-12 libtbb12`）と非既定ライブラリパス（`/usr/lib/x86_64-linux-gnu/libcusparseLt/12`, `/usr/lib/x86_64-linux-gnu/nvshmem/12`）を特定（検証後イメージ削除済み）。
  - `src/web/server.py` (`TARGET_MANIFEST_VERSION = "2026.12.28.2"`, `base_image_gpu = "nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04"`, `/usr/local/cuda-12.8` 存在時のみ追加 apt + `/etc/ld.so.conf.d/coeiroink-cuda12.conf` + `ldconfig`, `LD_LIBRARY_PATH` 更新)。`dockerfile_template` の `.format()` 衝突を避けるため波括弧なし `echo` 2 行記述へ統一。
  - `src/web/static/agent.py`, `src/web/static/setup-worker.sh`, `src/web/static/setup-worker.ps1`, `tests/test_worker_engine_upgrades.py`, `RELEASE_NOTES.md` を同期。
- **Mecari 先行公開**: 一時ブランチ `ci/mecari-20261227` から `build-mecari.yml`（Run ID `52196586044`）を実行し 16m02s で成功、`madpiero/ttsbot-mecari:20261227` を Docker Hub へ公開完了（一時ブランチ・worktree 削除済み）。
- **本番反映**: 構文チェック＆一時コンテナ全テスト（454 tests OK）通過後、`./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_101015`）。`ttsbot-app-1` `healthy`、起動後 `ERROR`/`Traceback` 0 件、Worker への `Manifest 2026.12.28.2` ピギーバック適用開始を確認。

## 2026-12-28 11:20 COEIROINK `v.2.15.1` GPU `ncclCommShrink` 修正 (Manifest 2026.12.28.3) & RTX 3090 実機復旧 & Modal PoC Phase 1 完了
- **事象**: `Manifest 2026.12.28.2` 適用後の RTX 3090（`worker_MASTERSOMEN2022`）で、`COEIROINK_LINUX_GPU_v.2.15.1` の `.so not found` はすべて解消された一方、`undefined symbol: ncclCommShrink`（`libtorch_cuda.so`）が発生した。
- **原因**: `nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04` 既定の `libnccl2` が PyTorch `2.10.0+cu128` 要求の NCCL 2.27+ より古かったため。
- **修正**: `src/web/server.py`（`TARGET_MANIFEST_VERSION = "2026.12.28.3"`）、`src/web/static/setup-worker.sh`、`src/web/static/setup-worker.ps1`、`tests/test_worker_engine_upgrades.py`、`RELEASE_NOTES.md` に `apt-get install -y --allow-change-held-packages ... libnccl2=2.28.9-1+cuda12.9` を追加。
- **検証・本番反映**: `bash -n setup-worker.sh` OK、一時コンテナ対象テスト（32 tests）OK、`./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_104914`）。
- **RTX 3090 実機疎通確認**: `worker_MASTERSOMEN2022` が `Manifest 2026.12.28.3` 完了（`11:19:23`）後、新 `COEIROINK_LINUX_GPU_v.2.15.1` が正常起動（`/docs` 200 OK、`/v1/speakers` 200 OK）。`/v1/synthesis` 実機推論で **RUN#1: HTTP 200 / 122,216 bytes (`RIFF`) / 513.4ms、RUN#2: HTTP 200 / 122,216 bytes (`RIFF`) / 136.9ms** を確認。
- **その他 Worker 状況**: `worker_MasterDebian`（CPU）は `Manifest 2026.12.28.3` 完了・全 3 エンジン稼働、`worker_MASTEROMEN2017`（GTX 1080 Ti / `legacy`）は全 3 エンジン稼働、`worker_MasterUbuntu`（CPU）は `Manifest 2026.12.28.3` 適用中。
- **副次的気づき（将来改善候補）**: `apply_manifest()` のビルド完了直後に Master のアイドル自動停止 `[Remote Stop]` が割り込むと、停止中 3 エンジンの直列ヘルス待機で十数分ロックする（`_update_lock` 中の `[Remote Stop]` スキップ＆ヘルス待機並列化が有効）。
- **GitHub Release (先行分)**: `Distributed-TTS-Bot-v2026.12.28.154`（`dec2c78`）公開済み。
- **Modal サーバーレス GPU PoC (Phase 1, `scratch/modal_poc/` / 本番コード無変更)**:
  - `voicevox/voicevox_engine:nvidia-0.26.2` を Modal T4 へデプロイ（`.entrypoint([])` 必須、`snap=True` 時は `gosu` 除去で `warmup=2.14s` 込みスナップショット成功）。
  - コールドスタート: 通常初回 42.94s（`/version` 38.55s）、通常 2 回目 8.69s（`/version` 5.02s）、**GPU Memory Snapshot 復元 `/version` 0.54〜0.61s（コンテナ内部復元 0.01s）・初回 WAV 5.50〜5.79s**。
  - ウォーム時中央値（`short` / `medium` / `long`）: ローカル RTX 3090 = 115 / 125 / 493 ms (RTT 3.4ms)、Modal T4 サーバー内部 = *148〜185 / 317〜332 / 1,100〜1,200 ms*、Modal T4 Snap クライアント実測 = 1,765 / 2,243 / 8,522 ms (RTT 551ms)、ローカル CPU (Debian) = 911 / 2,342 / 6,934 ms (RTT 5.6ms)、ローカル CPU (Ubuntu) = 1,111 / 3,157 / 11,227 ms (RTT 3.6ms)。
  - 計測完了後、`ttsbot-voicevox-poc` 停止・一時 Proxy Auth トークン 2 件削除・`.env.poc` 削除済み（認証情報非記載）。
- **最終 GitHub Release**: `Distributed-TTS-Bot-v2026.12.28.155`（https://github.com/Maximilian2022/Distributed-TTS-Bot/releases/tag/Distributed-TTS-Bot-v2026.12.28.155、commit `0b11692`、`docker-publish.yml` Run ID `52208860829` 1m58s 成功）。`madpiero/ttsbot:latest` および `madpiero/ttsbot-mecari:20261227` 公開済み。
- **Worker 4 台最終確認 (11:23)**: RTX 3090（`worker_MASTERSOMEN2022`）で `Manifest 2026.12.28.3` 完了 & `COEIROINK v.2.15.1` ウォームアップ完了（12.9s, 話者=Mizzage）、GTX 1080 Ti（`worker_MASTEROMEN2017`）全 3 エンジン稼働 & ウォームアップ完了（20.1s）、`worker_MasterDebian` `Manifest 2026.12.28.3` 完了・全 3 エンジン稼働、`worker_MasterUbuntu` `Manifest 2026.12.28.3` 適用進行中。

## 2026-12-28 12:27 Modal サーバーレス GPU 本格統合（Stage 1〜3 一気通貫実装・検証・本番反映）
- **背景・目的**: PoC 検証結果に基づき、自宅 GPU 溢れ時／自宅 GPU 無し環境向けのサーバーレス GPU バックエンドとして Modal を正式統合。既定エンジン構成は `VOICEVOX` + `COEIROINK` 相乗り（任意で `SHAREVOX` 追加可）、マルチアカウント／ボランティア Modal 対応、月額予算オートブレーカー既定 `$28.0 / 月` を採用。
- **Stage 1（DB・ノード・ルーティング・予算ブレーカー）**:
  - `src/database.py`: `modal_workers`（AES-256-GCM 暗号化保存・マスク済み Token ID・設定一式）および `modal_usage_monthly`（UTC `YYYY-MM` 集計）テーブルを追加。CRUD・`record_modal_usage`・`mark_modal_budget_paused`・`resume_monthly_budget_paused_modal_workers`・`recover_interrupted_modal_deployments` を実装。
  - `src/tts/modal_node.py` (新規): `ModalServerlessNode` を実装。1 往復統合 `/tts` + `wav_gzip` (`compresslevel=1`, `asyncio.to_thread` 展開) + Keep-Alive 接続再利用、Mecari `precomputed_query` / `prosodyDetail` 透過、SSRF 検証 (`https://*.modal.run` 限定)、`1.15x` 安全係数付き課金窓差分計上と `$28.0` オートブレーカー、`primary_gpu` 時限定の `warmup_ping()`。
  - `src/tts/node_pool.py`: `scale_to_zero` ノードのハートビート誤隔離除外、`get_primary_url()` 除外、自宅 GPU 保護（空き時は `burst_only` Modal を呼ばず `$0` 維持、満杯/停止時は自宅 CPU より Modal 優先）、複数 Modal 間のパッキング割り当て（ウォーム中優先消費）を実装。
  - `src/tts/voicevox_tts.py`, `src/tts/sharevox_tts.py`, `src/tts/coeiroink_tts.py`, `src/tts/manager.py`, `src/resource_manager.py`: `is_modal` 分岐・事前プロソディ計算および通常プリウォーム除外・月替わり自動復帰・`primary_gpu` VC 入室ウォームアップを連携。
- **Stage 2（テンプレート・自動デプロイ・`modal` 同梱）**:
  - `requirements.txt`: `modal>=1.7.0` を追加（Python 3.15 で依存衝突なくビルド成功、`modal 1.7.1`）。
  - `src/cloud/__init__.py`, `src/cloud/modal_app_template.py` (新規): 選択エンジン相乗りテンプレート生成（`.entrypoint([])`、`gosu` 不使用、`enable_gpu_snapshot=True`、COEIROINK CUDA 12.8 必須 5 パッケージ + `libnccl2=2.28.9-1+cuda12.9` + `modal.Volume` マウント）。
  - `src/cloud/modal_deployer.py` (新規): 一時 `HOME` + 環境変数隔離 (`shell=False` の `python -m modal ...`、`~/.modal.toml` 非参照)、ログ内の `ak-`/`as-`/`wk-`/`ws-` 自動マスク、支払い方法未登録エラー等の日本語化、Proxy Auth トークン自動発行 (`create --json` → `allow <id> main` → 撤去時 `delete --yes`)、COEIROINK モデル差分同期 (`all` / `pinned`)。
- **Stage 3（Web API・RBAC・CSRF・起動復元・WebUI）**:
  - `src/web/server.py`: `/api/modal/workers*` 全 8 エンドポイント追加（認証・所有者/管理者 RBAC 分離・入力ホワイトリスト検証・非同期デプロイ/同期タスク）、WAN CSRF 検証対象メソッドへ `PATCH` を追加、`restore_modal_workers_to_pool()` と予算超過停止コールバックを接続。
  - `src/main.py`: 起動時の中断ジョブ復旧 (`recover_interrupted_modal_deployments`) と `deployed` ワーカーのプール自動復元を追加。
  - `src/web/templates/index.html`, `src/web/static/app.js`: 「ボランティア参加」タブに Modal 登録・管理カード、「Bot & ノード管理」タブに管理者用統合監視カードを追加。新規 JS は `innerHTML` / `alert` / `confirm` を一切使用せず DOM API + インライン 2 段階確認 + `showToast` で実装。
- **検証結果**:
  - `python3 -m py_compile` 全対象ファイル OK、`node --check src/web/static/app.js` OK、新規 JS/Python の禁止パターン (`innerHTML`/`alert`/`confirm`/`shell=True`) 0 件。
  - 新規テスト `tests/test_modal_serverless.py` を含む全ユニットテスト **463 / 463 PASS**（初回テストで発見した満杯自宅 GPU と `burst_only` Modal の並び順バグとモック `_loop` 不足を修正後、一時サンドボックスコンテナで再実行・完全合格）。
  - 検証用一時イメージ `ttsbot-test-modal:tmp` および不要な PoC ディレクトリ `scratch/modal_poc/` を削除済み。
- **本番反映結果**:
  - `./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_122647`）。
  - `ttsbot-app-1` が `madpiero/ttsbot:latest` で `healthy` 復帰、`modal 1.7.1` import 正常、DB テーブル `modal_workers` / `modal_usage_monthly` 作成確認、起動エラー 0 件（トークン・シークレット非記載）。

## 2026-12-28 12:47 登録済み Modal ワーカーカードへの設定編集パネル追加（SHAREVOX ON/OFF 対応）
- **背景**: 新規登録フォームだけでなく、登録済みの Modal ワーカーカード上からも SHAREVOX の ON/OFF や GPU・同期モード・アイドル待機秒・ルーティング・予算上限・専用サーバーID・自動復帰を変更・再デプロイできるようにした。
- **変更内容**:
  - `src/web/static/app.js`: `_buildModalWorkerCard` 内に折りたたみ `<details>` 設定編集パネルを追加（DOM API + `textContent` + `showToast` のみで構築、`innerHTML` / `alert` / `confirm` 不使用）。「💾 設定を保存」と 1 クリックの「🚀 保存して再デプロイ」ボタンを実装。
  - `src/web/server.py`: `api_modal_workers_update` を改修し、稼働中ノードで再デプロイが必要な項目（新規追加エンジン・`gpu_type`・`scaledown_seconds`・`max_containers`）が未デプロイ状態で即時反映されて 404 や課金ズレが起きないよう保護（除外したエンジンは即時切り離し、追加エンジンは再デプロイ完了後に反映）。レスポンスに `needs_redeploy` を追加。
  - `tests/test_modal_serverless.py`: `test_patch_engines_safe_live_update_and_needs_redeploy` を追加。
- **検証・本番反映**: `py_compile` / `node --check` / JS セキュリティ検査 OK、サンドボックス `tests/test_modal_serverless.py` **10 / 10 PASS**、`./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_124548`）。`ttsbot-app-1` `healthy`、起動エラー 0 件。

## 2026-12-28 13:04 Modal COEIROINK モデル差分同期の失敗修正（`volume ls --json` 小文字キー・`--force`・逐次再開性）
- **原因**: `modal volume ls <vol> / --json` の出力キーが小文字 `"filename"` であるにもかかわらず、`src/cloud/modal_deployer.py` が大文字 `"Filename"` / `"name"` のみ参照していたため `existing_names` が常に空となり、既に転送済みの `ab56441a-b5e7-11f1-96db-0242ac1c000c` へ `--force` 無しで `modal volume put` を再送出して失敗していた。また失敗時に CLI 詳細出力が捨てられ、全件完了まで DB `synced_models` も保存されていなかった。
- **修正内容**:
  - `src/cloud/modal_deployer.py`: `_extract_volume_entry_names()` を追加（`filename` / `Filename` / `name` 対応）、既存ディレクトリは `metas.json` + `model` の存在検証付きでスキップ、不完全または再同期時は `modal volume put --force` を実行、1 モデル完了ごとの `on_model_synced` コールバック追加、エラー時にマスク済み CLI 出力末尾を含めるよう改善。
  - `src/web/server.py`: `_run_modal_deploy_task` / `_run_modal_sync_task` で `known_synced_models` と逐次 DB 保存コールバック `on_model_synced` を接続。
  - `tests/test_modal_serverless.py`: `test_sync_coeiroink_models_lowercase_filename_force_and_progress` を追加。
- **検証・本番反映**: `py_compile` OK、サンドボックス `tests/test_modal_serverless.py` **11 / 11 PASS**、`./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_130301`）。`ttsbot-app-1` `healthy`、起動エラー 0 件。

## 2026-12-28 13:18 Modal ハイブリッド課金集計（30分定期同期）実装 & デプロイ URL 80桁切り詰め修正 & 既存ワーカー復旧
- **1. ハイブリッド課金集計（公式 `modal billing summary` ＋ Bot リアルタイム増分）**:
  - `src/database.py`: `modal_usage_monthly` へ 5 カラム（`api_metered_cost_usd`, `api_billed_cost_usd`, `api_credits_usd`, `api_synced_at`, `est_delta_since_sync_usd`）を自動マイグレーション追加。`sync_modal_billing_summary()`（ラグ保護付き差分吸収・`idle_reset` 対応）を実装し、`record_modal_usage()` / `get_modal_worker()` / `list_modal_workers()` / `resume_monthly_budget_paused_modal_workers()` を `effective_cost_usd` 基準に統一。
  - `src/cloud/modal_deployer.py`: `fetch_billing_summary()`（`modal billing summary --json`）を追加。
  - `src/tts/modal_node.py`: `effective_cost_usd` / `billing_source` / `apply_billing_sync()` を追加し、公式同期結果でも `$28.0` オートブレーカーが即発動するよう改善。
  - `src/web/server.py`, `src/main.py`: `POST /api/modal/workers/{id}/sync-billing`（所有者/管理者 RBAC）、`sync_modal_worker_billing()`、`start_modal_billing_sync_loop(interval_seconds=1800.0)`（30 分間隔）を追加・起動接続。
  - `src/web/static/app.js`: メーターを公式実額＋増分表示（「公式実額同期済・実請求$X.XX」）へ更新し、「💳 残高同期」ボタンを追加（DOM API のみ使用）。
- **2. デプロイ URL 未検出エラーの原因と修正**:
  - **原因**: `mw_8802ce5a6f2f`（3 エンジン相乗り）のモデル同期および Modal GPU デプロイ自体は **327.7 秒で成功（`state: deployed`）** していたが、`modal deploy` の Rich 出力がデフォルト 80 桁で URL を `https://light-squall--ttsbot-modal-8802ce5a6f2f-t` と切り詰めていたため正規表現で検出できなかった。
  - **修正**: `src/cloud/modal_deployer.py` の隔離 `env` へ `COLUMNS=400` を追加し、CLI 出力から取得できない場合は Modal SDK 経由で完全 URL を取得する `resolve_endpoint_url()` フォールバックを実装。
- **検証・本番反映・復旧**:
  - `py_compile` / `node --check` / JS セキュリティ検査 OK、サンドボックス `tests/test_modal_serverless.py` **15 / 15 PASS**。
  - `./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_131630`）。`ttsbot-app-1` `healthy`、マイグレーション 5 カラム適用確認、`Loop started (interval=1800s)` 確認。
  - 既に Modal 側で `state: deployed` だった `mw_8802ce5a6f2f` を `resolve_endpoint_url()` で `endpoint_url` / `status='deployed'` へ復旧し、初回公式 Billing 同期完了（実消費 `$0.1302` / 実請求 `$0.00` / 無料枠適用 `$0.1300`）。トークン非記載。

## 2026-12-28 13:27 リリース `Distributed-TTS-Bot-v2026.12.28.156` 公開完了
- **コミット / タグ**: `eb4e0d8` / `Distributed-TTS-Bot-v2026.12.28.156`（`BUILD_VERSION = v2026.12.28-1325`）
- **GitHub Release**: https://github.com/Maximilian2022/Distributed-TTS-Bot/releases/tag/Distributed-TTS-Bot-v2026.12.28.156
- **CI (`docker-publish.yml`)**: Run ID `52223818960`（3m23s）成功、`madpiero/ttsbot:latest` 公開完了。
- **リリース前最終検証**: シークレット漏洩検査クリーン、完全サンドボックス全ユニットテスト **469 / 469 PASS**（38.080s）。

## 2026-12-28 13:50 Modal COEIROINK 無料ローカル NVMe (`/tmp`) キャッシュ（案 B）実装 & 本番反映
- **背景**: Modal 上の COEIROINK は Volume（`/mnt/coeiroink_models`）直接シンボリックリンクのみだったため、追加メモリ課金・GPU Memory Snapshot 肥大化ゼロで高速化できる無料ローカル高速 NVMe（`/tmp/coeiroink_nvme_cache`、8GB LRU 上限）への先行＆オンデマンド昇格を組み込んだ。
- **変更内容**:
  - `src/cloud/modal_app_template.py`: `build_modal_deploy_bundle(..., pinned_coeiroink_models=...)` を拡張（入力識別子をホワイトリスト検証・最大 6 件埋め込み）。`modal_app.py` に `_promote_coeiroink_model_to_nvme()`（スレッドロック直列化・staging `copytree` + `os.replace` アトミックシンボリックリンク置換・8GB 超過時の安全 LRU 追い出し：先に Volume へ戻してから `/tmp` 削除）、`@modal.enter(snap=False)` のバックグラウンド先行コピー（`ci_nvme_prewarm`）、`POST /tts` (`coeiroink`) の非同期オンデマンド昇格、`/ping` の `coeiroink_nvme_cached` 応答を追加。
  - `src/cloud/modal_deployer.py`, `src/web/server.py`: `deploy_worker(..., pinned_models=...)` へ頻用上位モデル（`_get_pinned_coeiroink_dirs()`）を引き渡し。
  - `tests/test_modal_serverless.py`: 生成 `modal_app.py` の `compile()` 構文検証・NVMe キャッシュ要素・不正ピン留めサニタイズ検証を追加。
- **検証・本番反映**: `py_compile` OK、サンドボックス `tests/test_modal_serverless.py` **15 / 15 PASS**（1.033s）。`./update.sh --build --skip-git` 完了、`ttsbot-app-1` `healthy`、起動エラー 0 件。起動時に `mw_8802ce5a6f2f` が自動プール復元（`Restored 1 deployed Modal serverless worker(s)`）済み。Modal コンテナ側への反映は WebUI から「🚀 再デプロイ」で適用可能。

## 2026-12-28 13:55 Modal アプリテンプレートのバージョン可視化（`v2026.12.28.2`）
- **背景**: 再デプロイで新構成（案 B `/tmp` NVMe キャッシュ等）が Modal 側へ反映されたか一目で分かるよう、テンプレートバージョン管理・ログ・UI 表示・更新バッジを追加した。
- **変更内容**:
  - `src/cloud/modal_app_template.py`: `MODAL_APP_TEMPLATE_VERSION = "2026.12.28.2"` / `MODAL_APP_TEMPLATE_SUMMARY = "GPU-Snap / wav_gzip / /tmp-NVMe-Cache"` を追加し、生成 `modal_app.py` の起動ログ・`GET /ping` JSON・`POST /tts` レスポンスヘッダ (`X-Modal-Template-Version`) へ埋め込み。
  - `src/database.py`: `modal_workers.deployed_template_version` カラムと自動マイグレーションを追加。
  - `src/cloud/modal_deployer.py`, `src/web/server.py`: デプロイ開始／成功ログ・サーバーログへ `template=v...` を出力、DB へ保存、一覧 API へ `latest_template_version` / `template_update_available` を付与。
  - `src/web/static/app.js`: ワーカーカードに「テンプレート: v...」「最終デプロイ: ...」と「⬆️ テンプレート更新あり (v...)」バッジを表示（DOM API のみ使用）。
  - `tests/test_modal_serverless.py`: テンプレートバージョン埋め込み・戻り値・ログ・`template_update_available` 判定テストを追加。
- **検証・本番反映**: `py_compile` / `node --check` / JS セキュリティ検査 OK、サンドボックス `tests/test_modal_serverless.py` **16 / 16 PASS**（1.194s）。`./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_135420`）。`ttsbot-app-1` `healthy`、マイグレーション＆起動エラー 0 件。

## 2026-12-28 14:05 Modal メモリ予約・上限 (`memory=(4096, 12288)`) & COEIROINK 緊急メモリ安全弁 (`v2026.12.28.3`)
- **事前検証**: Modal SDK `1.7.1` で `max_inputs=400` は `InvalidError: Only max_inputs=1 is currently supported` で非対応であることを確認。`memory=(4096, 12288)` タプル指定は対応確認済み。
- **変更内容**:
  - `src/cloud/modal_app_template.py`: `MODAL_APP_TEMPLATE_VERSION = "2026.12.28.3"`（`GPU-Snap / wav_gzip / /tmp-NVMe-Cache / RAM-Guard`）。COEIROINK 含む／相乗り構成は `MEMORY_SPEC = (4096, 12288)`（VOICEVOX 単体は `(2048, 8192)`）を `@app.cls(..., memory=MEMORY_SPEC)` に設定。cgroup 実メモリが上限の 85%（12GB 時 約 10.4GB）を超過した緊急時のみ COEIROINK 子プロセスを安全リフレッシュする `_maybe_refresh_coeiroink_memory()`（180 秒クールダウン付き）を追加し、`GET /ping` に `memory_spec` / `memory_mb` を追加。
  - `tests/test_modal_serverless.py`: `MEMORY_SPEC` 切替・`max_inputs` 非含有検証を追加。
- **検証・本番反映**: `py_compile` OK、サンドボックス `tests/test_modal_serverless.py` **16 / 16 PASS**（1.310s）。`./update.sh --build --skip-git` 完了（バックアップ: `data_backup/20261228_140431`）。`ttsbot-app-1` `healthy`、起動エラー 0 件。

## 2026-12-29 00:26 全体レビューの不具合修正 & Modal 起動不能の解消（テンプレート `v2026.12.28.5`）
- **Modal 起動不能の原因**: 相乗りイメージに SHAREVOX の依存パッケージ（公式イメージの `/home/user/.local`）と Ubuntu 20.04 / CUDA 11.8 系ライブラリが無く、SHAREVOX が `ModuleNotFoundError: soundfile` で即終了。その応答待ちのタイムアウトでコンテナ全体が起動に失敗し、起動の再試行が続いていた。
- **変更内容**:
  - `src/cloud/modal_app_template.py`: `/opt/sharevox_pkgs`・`/opt/sharevox_libs` を追加し、SHAREVOX プロセスだけに `PYTHONPATH` / `LD_LIBRARY_PATH` を設定。エンジンの並列起動・失敗エンジンの切り離し・プロセス終了の即時検知・失敗ログ出力。同梱モデルは NVMe 昇格の対象外に変更。
  - `src/tts/modal_node.py`, `src/tts/node_pool.py`, `src/tts/manager.py`: 段階的な隔離と自動復帰、エンジン単位の失敗、未起動ノードの後回しと裏での起動、キャンセル分の課金計上、月替わり処理、`ResizableSemaphore`。
  - `src/web/server.py`, `src/database.py`, `src/web/static/app.js`: ワーカー操作の排他、作業前状態（`status_before_job`）への復元、予算停止からの再デプロイ復帰、`deployed_models`、撤去失敗時の登録保持。
  - `src/cogs/vc_handler.py`, `src/cache_manager.py`, `src/cache_prewarm.py`, `src/resource_manager.py` ほか: 後続音声の失敗時の二度読み、利用回数の水増し、メモリ監視対象、未使用コードの整理。
  - `tests/test_modal_reliability.py` を新設。
- **検証・本番反映**: ネットワーク遮断コンテナで全ユニットテスト **505 / 505 PASS**。`./update.sh --build --skip-git` 完了、マイグレーション 2 カラム適用。Modal 再デプロイ後の実機確認で 3 エンジンとも合成成功（起動 35.2 秒、コンテナ内合成: VOICEVOX 211ms / COEIROINK 4,421ms（初回） / SHAREVOX 166ms）。

## 2026-12-29 00:29 リリース `Distributed-TTS-Bot-v2026.12.28.158` 公開完了
- **コミット / タグ**: `b2ee23c` / `Distributed-TTS-Bot-v2026.12.28.158`（`BUILD_VERSION = v2026.12.29-0026`）
- **GitHub Release**: https://github.com/Maximilian2022/Distributed-TTS-Bot/releases/tag/Distributed-TTS-Bot-v2026.12.28.158
- **CI (`docker-publish.yml`)**: Run ID `52325820853`（2m30s）成功、`madpiero/ttsbot:latest` 公開完了。
- **リリース前最終検証**: シークレット漏洩検査クリーン、全ユニットテスト **505 / 505 PASS**。

## 2026-12-29 00:58 高速化と課金抑制（Agent `v3.15.15`）
- **変更内容**:
  - `src/cache_manager.py`, `src/main.py`: 起動時のキャッシュ検査を差分方式に変更（全件検査は週 1 回）。更新時刻の確認は 41,020 件で 2.2 秒（従来は起動ごとに約 3 分 17 秒）。容量確認と DB 整理は 300 秒 → 1800 秒。
  - `src/utils/latency_profiler.py`, `src/tts/node_pool.py`: 文字数帯ごとの直近 2 時間の実測中央値で GPU を選択（未計測や 40ms 以内の差は従来の性能スコア）。再生履歴での再現では、予測誤差の中央値が 86ms → 49ms。長時間未使用時に全 GPU が最上位 GPU の初期値へ寄る誤りも修正。
  - `src/tts/node_pool.py`, `src/tts/modal_node.py`, `src/database.py`, `src/web/*`: 試聴・事前生成で Modal を使わない `background_synthesis()` と、ワーカーごとの設定 `allow_background`（既定オフ）。
  - `src/main.py`, `src/utils/text_cleaner.py`, `docker-compose*.yml`: スレッド切替間隔 5ms → 1ms（計算スレッド 2 本との競合時に、分割の最大 215ms → 約 20ms）、`memswap_limit`、分割遅延ログに CPU 制限による停止時間を追加。本番で出る 500ms 以上の遅延は再現できておらず、原因は特定していない。
  - `src/tts/google_tts.py`, `src/tts/azure_tts.py`: 接続維持 15 秒 → 120 秒。
  - `src/web/static/agent.py`: 非同期処理内の同期呼び出しを別スレッドへ移動し、エンジンの停止と起動を排他。
  - `tests/test_performance_tuning.py` を新設。
- **見送り**: Modal コンテナ側の 2 件同時処理。2 件同時送信時の遅延の増加は、現状で約 50〜80ms、`@modal.concurrent(max_inputs=2)` で約 40ms と差が小さい。
- **検証**: ネットワーク遮断コンテナで全ユニットテスト **522 / 522 PASS**。

## 2026-12-29 01:02 リリース `Distributed-TTS-Bot-v2026.12.28.159` 公開・本番反映完了
- **コミット / タグ**: `e464274` / `Distributed-TTS-Bot-v2026.12.28.159`（`BUILD_VERSION = v2026.12.29-0058`、Agent `v3.15.15`）
- **GitHub Release**: https://github.com/Maximilian2022/Distributed-TTS-Bot/releases/tag/Distributed-TTS-Bot-v2026.12.28.159
- **CI (`docker-publish.yml`)**: Run ID `52331636977`（2m00s）成功、`madpiero/ttsbot:latest` 公開完了。
- **本番反映**: `./update.sh --build --skip-git` 完了、`healthy`、起動エラー 0 件、マイグレーション 1 カラム適用。

## 2026-12-29 08:38 全体実物監査に基づく不具合・不整合・効率化ポイント全件一括修正および本番反映
- **背景**: 直前の全体実物監査で検出した不具合・不整合・効率化ポイント（`modal_pack_key` の `TypeError`、HA スナップショットの毎分 8.2 MB 転送、`logs/workers/` 膨張、Modal 管理・テンプレート信頼性、WebUI/セキュリティ/CSRF、プロソディ除外条件、リソース管理、Docker/ドキュメント整合性など）を一括修正し、回帰テスト追加・隔離サンドボックス検証・本番無停止反映を実施。
- **主な修正内容 (31 ファイル修正 + `tests/test_full_audit_fixes.py` 新規作成)**:
  1. **TTS ルーティング・Modal・プロソディ・リソース管理 (`src/tts/node_pool.py`, `src/tts/modal_node.py`, `src/tts/manager.py`, `src/tts/voicevox_tts.py`, `src/tts/sharevox_tts.py`, `src/tts/coeiroink_tts.py`, `src/utils/latency_profiler.py`, `src/resource_manager.py`, `src/database.py`, `src/stt/manager.py`)**:
     - `modal_pack_key` を 7 要素同型タプル `(int×6, str)` に統一して混在 GPU 環境での `TypeError` を解消。`primary_gpu` Modal の `cpu_ram` 前繰り上げを `cpu_ram` 非空かつ `gpu_ssd` 所属ノードのみに限定し、`cpu_ram` 空時に `burst_only` Modal より後ろへ沈む優先度逆転バグも修正。
     - `wake_up_nodes` / `pool_has_ready_node` への `engine`/`model_name` 伝播、他ギルド専用ノードの `_resolve_query_target_url` / `fetch_estimate_prosody` 除外、`_apply_vv_kana_prosody` での HTTP クエリ送信先不在時スキップ（空プールモック互換）、`build_coeiroink_warmup_payload` の `ci_` 除去、`_inflight_join_info` の上限 512 件保持（素の `dict` 互換）、シングルフライトキーへの `guild_id` 追加、投機同時完了時の例外回収。
     - `latency_profiler` の `engine_name` 伝播（Modal/WS が `LOCALENGINE` 化する不整合解消）。
     - `ModalServerlessNode`: `UnsupportedStyleError` 送出、`is_admin_worker` / `allow_background` 反映、コールド `synthesize()` タイムアウト引き上げ (60s)、空 WAV 時の成功カウント非加算、DB 課金書込の非同期化（TTFS 短縮）。
     - `SQLitePool.acquire()` の `conn.row_factory = None` リセット、`update_modal_worker` の `allow_background` 正規化、`resource_manager.py` の停止コンテナ誤再起動防止・共有 HTTP セッション再利用・メトリクス並列取得、`stt/manager.py` の重複除外強化。
  2. **Modal デプロイ・テンプレート (`src/cloud/modal_deployer.py`, `src/cloud/modal_app_template.py`)**:
     - `MODAL_APP_TEMPLATE_VERSION = "2026.12.29.1"`：`_nvme_in_progress` 排他、`_warmup_coeiroink()`、`inactive_file` 控除、`with open(...)` FD クローズ、FastAPI `lifespan` で `client.aclose()`、RAM-Guard 待機＆監視、`httpx.HTTPError` → HTTP 502、未保有スタイル HTTP 404 + `X-Unsupported-Style: 1`。
     - `ModalDeployer`: `sanitize_modal_output(..., max_bytes=...)` 追加、`_run_modal_cli` は既存互換シグネチャのまま秘密マスクのみ（非切り詰め）とし、ログ保存・エラー返却側（`deploy_worker` / `stop_worker` / `verify_credentials` 等）で 8 KB 切り詰めを適用。`CancelledError` 時の子プロセス `kill`/`wait`、短縮 UUID `ci_<uuid8>_` マッチ。
  3. **WebAPI・HA スナップショット・ログ圧縮・セキュリティ (`src/web/server.py`, `src/ha_watchdog.py`, `src/utils/log_handler.py`, `src/utils/worker_log_collector.py`, `src/main.py`)**:
     - `api_ha_db_snapshot`: 除外 4 テーブル (`metrics_history`, `cache_metadata`, `latency_incidents`, `playback_latency_history`) の軽量状態ハッシュ事前判定＋15 秒キャッシュ＋`DELETE`+`VACUUM`+`gzip level=3` スリム化。
     - `_require_login_user` の `user_id == 0` パスワード管理者許可、`self.bot` `None` ガード、`/api/worker/nodes`・`/api/stats` からの Modal 除外、LAN クロスオリジン CSRF 403 拒否、`/api/modal/` 変更系レート制限、`reload_state_files_from_disk()` 呼び出し、`WebServer.stop()` と `shutdown_all()` のクリーン終了強化。
     - `log_handler.py` の容量清掃 glob を `**/*.zst` に修正、`worker_log_collector.py` の zstd 圧縮閾値を 100 MB → 15 MB へ引き下げ。
  4. **WebUI (`src/web/templates/index.html`, `src/web/static/app.js`)**:
     - `forceHardReload()` 構文エラー修正、重複一括インポート 4 関数削除、タブ遷移時のポーリング停止、`#log-auto-refresh-check` / `#worker-log-auto-refresh` ID 整合、`_modalForceDeleteIds` `Set` 化、編集パネル拡張（`label`/`max_containers`/`enabled`/`is_admin_worker`/トークン差替）。危険シンク (`innerHTML` 等) ゼロ確認済み。
  5. **Compose / Dockerfile / ドキュメント / 回帰テスト (`Dockerfile`, `docker-compose*.yml`, `src/web/static/docker-compose*.yml`, `scripts/run_sandbox_test.sh`, `src/utils/runtime_image.py`, `src/utils/system_info.py`, `src/web/static/agent.py`, `README*.md`, `MANUAL.md`, `tests/test_full_audit_fixes.py`)**:
     - `Dockerfile` レイヤーキャッシュ順最適化、`.runtime_fingerprint` へ `requirements-optional.txt` 追加（今回 `--build` は未実行・次回リリース時に同時ビルド予定）。
     - `docker-compose.yml` / `docker-compose.slave.yml` を `src/web/static/` 同名ファイルと完全一致化、非推奨 `version: '3.8'` 削除、`run_sandbox_test.sh` のデフォルトイメージを `madpiero/ttsbot:latest` へ更新。
     - `agent.py`（`AGENT_VERSION` は不要再起動回避のため `3.15.15` 据え置き）と `system_info.py` の UDP ソケットを `with` 文へ変更。
     - 新規回帰テスト `tests/test_full_audit_fixes.py` (18 件) を追加。
- **検証結果**:
  - `node --check src/web/static/app.js` および `index.html` 全 5 インライン `<script>` ブロック構文 OK。
  - 隔離サンドボックス (`./scripts/run_sandbox_test.sh python -m unittest discover -s tests -p "test_*.py"`): **540 / 540 PASS** (`Ran 540 tests in 27.253s`, `OK`)、一時コンテナ・データ自動破棄済み。
- **本番反映・実測結果**:
  - `active_vc_sessions == 0` を確認後、`./scripts/rolling_update.sh`（`--build` なし）を実行。スクリプトのヘルスチェック待機は起動直後 (SudachiPy/Janome ロード完了直後) にタイムアウトしたが、直後に `ttsbot-app-1` `healthy`、`/health` HTTP `200 OK` (`status="ok"`, `is_ready=true`)、5 Bot 接続・Worker RAM 昇格・プレビュー確認 (`Total=268, Skipped=268, Failed=0`)、起動後の `ERROR`/`WARNING`/`Traceback` 0 件を確認。
  - `/api/ha/db_snapshot` 応答サイズ: 従来の **`8,234,453 B` (約 8.2 MB) → `88,569 B` (約 88.6 KB, 約 98.9% 削減)** を実測確認。
  - **残事項（運用案内）**: `Dockerfile` 変更は Docker Hub 未プッシュ時の Slave 自動更新空回りを防ぐため次回リリース時ビルド推奨。DB 上 `mw_8802ce5a6f2f` が `is_admin_worker=0` のため必要に応じて WebUI 編集パネルから管理者ノードへ切替可能。`logs/workers/` 既存ログは次回ローテから 15 MB 基準で自動圧縮。

## 2026-12-29 09:12 Modal ワーカー仕事終了・スリープ後の常時自動更新を実装・本番反映
- **背景・目的**: テンプレート更新や新規 COEIROINK モデル追加のために手動で再デプロイする手間をなくしつつ、追加の GPU 起動・90 秒課金を避けるため、仕事で起こされた後スリープへ戻ったタイミングで自動更新（テンプレート更新＋新規 COEIROINK モデル差分同期）する仕組みをシステム全体で常時自動化した（`min_containers=0` のため `modal deploy` 自体は GPU を起動しない）。
- **実施内容 (5 ファイル修正 + `tests/test_modal_auto_update.py` 新規作成)**:
  - `src/tts/modal_node.py`: `_pending_model_demand_monotonic` および `mark_model_demand()`, `work_activity_marker()`, `is_idle_after_work()` を追加（仕事後は `scaledown_seconds + 20s` 経過＋`active_count == 0`、需要発生後は `5s` 経過で待機完了判定）。
  - `src/tts/node_pool.py`: `acquire_node()` で自宅 GPU 空き無し時に未保有 COEIROINK モデルが要求された場合のみ `mark_model_demand()` を記録（ギルド専用・予算停止除外）。
  - `src/tts/manager.py`: `modal_idle_update_handler` を追加し、Active 系の `start_heartbeat_monitor`（30 秒周期）から呼び出し。
  - `src/web/server.py`: `check_and_auto_update_modal_workers()` / `_inspect_modal_worker_updates()` を新設し、`_run_modal_deploy_task()` へ `skip_model_sync` / `trigger_reason` を追加。テンプレート更新のみならモデル同期をスキップ、`metas.json` 付きローカル新規 COEIROINK モデル検知時は差分同期付きで自動更新、失敗時は旧版維持のまま 6 時間クールダウン。
  - `MANUAL.md`: 仕事終了・スリープ後の自動更新仕様を追記。
  - `tests/test_modal_auto_update.py`: 8 件の新規単体テストを追加（未稼働・稼働中・テンプレートのみ・新規モデル・不完全ディレクトリ除外・最新時 DB 再読込スキップ・予算停止/無効スキップ・失敗時 6h クールダウン・自宅 GPU 空き有無での需要記録）。
- **検証結果**:
  - 隔離サンドボックス (`./scripts/run_sandbox_test.sh python -m unittest discover -s tests -p "test_*.py"`): **548 / 548 PASS** (`Ran 548 tests in 32.200s`, `OK`)、一時コンテナ・一時データ自動破棄済み。
- **本番反映**: `active_vc_sessions == 0` を確認後、`./scripts/rolling_update.sh`（`--build` なし）を実施。

## 2026-12-29 15:02 Antigravity × Claude 設計会議スキル (`dual-ai-design`) を新規作成
- **目的**: Antigravity とローカルの Claude Code CLI (`claude` 2.1.288) が読み取り専用で 2〜3 ラウンドの独立提案・批判的クロスレビューを行い、共有設計ボード (`scratch/design_<slug>.md`) にまとめるワークフローを標準化。
- **作成ファイル** (`.agents/skills/dual-ai-design/` 配下 3 ファイル、本番コンテナ再起動・ローリングアップデート不要):
  - `.agents/skills/dual-ai-design/SKILL.md`: フル設計会議（既定 3 ラウンド）・クイックレビュー（1 ラウンド）・手動ボードモードの手順と安全ガード（迎合禁止・実コード根拠必須・実装前のユーザー承認必須・最大 3 ラウンド打ち切り）。
  - `.agents/skills/dual-ai-design/scripts/ask_claude.py` (`+x`): 標準ライブラリのみのラッパー。`--permission-mode plan` / `--permission-prompts none` / `--tools "Read,Grep,Glob"`（`--no-tools` 時は `""`）の 3 重読み取り専用ロック、`shell=False`、stdin プロンプト渡し、ロール別システムプロンプト (`architect` / `critic` / `integrator`)、`--resume` セッション継続、JSON 正規化出力。
  - `.agents/skills/dual-ai-design/resources/design_board_template.md`: 課題/制約・Round 1〜3・未決論点（A案 vs B案）・ADR の日本語 Markdown テンプレート。
- **検証結果**:
  - `python3 -m py_compile .agents/skills/dual-ai-design/scripts/ask_claude.py`: OK。
  - 実機 2 往復疎通テスト（`--no-tools --effort low`、`claude-opus-5-5`）: Round 1 (`ok: true`, `session_id: 8d7e3b2c-bf94-4816-adeb-ecb7817928fb`, `了解：みかん`) → Round 2 (`--resume`, `ok: true`, `みかん`) でセッション継続を確認。

## 2026-12-29 17:38 ボイスクローン TTS PoC 一時資産削除 ＆ Phase A（安全基盤）実装・検証完了
- **背景・目的**: PoC-1〜PoC-2c で検証完了した「Discord VC 音声からの本人限定ボイスクローン TTS」について、不要な PoC 一時資産を処分したうえで、Claude Code CLI との批判的クロスレビュー (`session_id: 3313ee93-1afd-42ab-99de-22e591194adb`) の全指摘を反映し、**Phase A（安全基盤・`VOICE_CLONE_DATA_KEY` 未設定時は安全無効で出荷）** を独立実装・検証した。
- **PoC 後片付け**:
  - Docker イメージ削除: `poc-vc-cpu:poc2a`, `poc-vc-cpu:local`（`docker images | grep -i poc-vc` 残存なし）。
  - 一時ディレクトリ削除: `scratch/poc_voice_clone/`（設計ボード `scratch/design_vc_voice_clone.md` は保持し、`## 13. MVP 詳細設計（Claude クロスレビュー反映・Phase A〜D 分割）` を追記）。
- **実施内容 (新規 3 ファイル + 既存 5 ファイル修正)**:
  - `src/utils/voice_clone_crypto.py` (新規): 名前空間厳密判定 (`clone:<正の整数>`)、パス境界検証、専用 KEK (`VOICE_CLONE_DATA_KEY` のみから HKDF-SHA256 導出・DB 非保存・固定文字列フォールバック廃止・未設定時無効)、ユーザー別 256-bit DEK ラップ、音声バイナリ / ECAPA 埋め込み AES-256-GCM + AAD 暗号化。
  - `src/utils/voice_clone_storage.py` (新規): 暗号化保存/復号ヘルパー、および DB（DEK 先破棄・`epoch` インクリメント・話者リセット）→ 暗号化ファイル → 専用キャッシュの順で冪等削除する `purge_user_voice_clone_all()`。
  - `src/database.py`: `voice_clone_profiles` / `voice_clone_samples` / `voice_clone_reports` テーブル＋インデックス新設、`update_guild_user_settings` / `update_user_settings` / `sync_guild_user_settings` での本人限定強制（`ValueError`）、`is_voice_clone_active_for_epoch()`、`reset_guild_user_clone_speaker()`、`revoke_and_purge_voice_clone_db()`、`list_active_or_collecting_voice_clone_user_ids()`、`create_voice_clone_report()` を追加。
  - `src/cache_manager.py`: `clone_cache_dir` (`cache_voice_clone/u{owner_id}/{sha256}.wav`) 完全分離、他人・未指定 `user_id` での `generate_cache_key` 拒否 (`PermissionError`)、L1 メモリキャッシュ非搭載、`cache_metadata` 非登録、`alt_dir` 横断探索遮断（両方向）、`_cleanup_dir_recursive()`、`purge_clone_user()`、`purge_all()` 対応。
  - `src/tts/manager.py`: `_get_voice_config(speaker_id, user_id=None)` 本人限定＆既定話者フォールバック、`get_chunk_audio` / `get_audio_path` / `_synthesize_single_chunk` での検証・`clone_epoch` キャッシュ書込前再確認・フォールバックチェーン分離・`warmup_speaker` スキップ（非クローン時は既存 1 引数モックおよび `SimpleNamespace` と完全後方互換）。
  - `src/web/server.py`: `_HA_SNAPSHOT_EXCLUDED_TABLES` へ 3 テーブル追加、`api_ha_frequent_cache_snapshot` での SQL＋ループ二重除外、`api_update_voice` / `api_sync_voice` / `api_preview_audio`（`user_id=0` 廃止・本人一致・定型文 allow-list）/ `api_get_voices` 本人限定化、管理者別ユーザー更新エンドポイント (`server.py:5858`) での `clone:` 一律 403 拒否。
  - `src/cogs/vc_handler.py`: `QueueItem` からの `pre_synthesized_audio_path` / `clone_profile_epoch` 永続化除外、`restore_pending_queue` での既定話者リセット、`GuildVCState.queue_epoch` / `pending_clone_tasks` / `cancel_pending_clone_tasks()` / `clear()` 連動、`_playback_loop` の FFmpeg 起動前 `epoch` 検証、`enqueue_webhook_message` および入退室アナウンスでの `clone:` 拒否、`_prewarm_member_name_cache` スキップ、`on_member_remove` / `on_guild_remove` / `reconcile_departed_voice_clone_users()` 追加。
  - `tests/test_voice_clone_phase_a.py` (新規): 暗号化・権限境界・キャッシュ完全分離・HA 除外・`epoch` 競合・`QueueItem`/キャンセル・Webhook 拒否・退出削除テスト 10 件を追加。
- **検証結果**:
  - `python3 -m py_compile`（全 7 ファイル）: OK。
  - 隔離サンドボックス (`./scripts/run_sandbox_test.sh python -m unittest discover -s tests -p "test_*.py"`): **558 / 558 PASS** (`Ran 558 tests in 26.712s`, `OK`)、テストコンテナ・一時データ自動破棄済み。
- **本番反映状況**: **通話中（`active_vc_sessions == 1`）のため未反映・待機中**。`ttsbot-app-1` は `healthy`（`v2026.12.29-0058`）で継続稼働中。通話終了後（`active_vc_sessions == 0`）に `./scripts/rolling_update.sh`（`--build` なし）で無停止反映可能（`VOICE_CLONE_DATA_KEY` 未設定のため反映後も既存動作への影響ゼロ）。

## 2026-12-29 17:48 ボイスクローン TTS 機能 Phase B / C / D 実装・検証・本番無停止反映完了
- **背景・目的**: Phase A（安全基盤）に続き、ユーザー指示により最後の Phase D まで一括で実装・検証し、`active_vc_sessions == 0` 確認後に本番へ無停止反映した（`VOICE_CLONE_DATA_KEY` 未設定のまま安全 OFF で稼働開始）。
- **実施内容**:
  - **Phase B（合成・推論エンジン・非同期キュー・`/myvoice` コマンド）**:
    - `worker/voice_clone_engine/` (`Dockerfile`, `requirements.txt`, `docker-compose.yml`, `server.py`, `README.md`) 新規作成: CUDA 12.4 + Python 3.11 + `aiohttp.web`、`chatterbox-tts==0.1.7`（`pykakasi` / `spacy-pkuseg` アンインストール＋ビルド時遮断検証）、`TORCH_COMPILE_DISABLE=1`、AudioSeal CPU 定常透かし強制付与、`/dev/shm` 一時参照処理＆即時削除、`Semaphore(1)` + 待ち上限超過 HTTP 429、Bearer 未設定フェイルクローズ 503。
    - `src/config.py`: `VOICE_CLONE_ENGINE_URL`, `VOICE_CLONE_ENGINE_SECRET`, `VOICE_CLONE_TIMEOUT_SECONDS`, `VOICE_CLONE_SELECTOR_URL` を追加（`VOICE_CLONE_DATA_KEY` は DB 非保存のまま）。
    - `src/tts/voice_clone_client.py` (新規): `normalize_for_chatterbox_ja()`（SudachiPy Apache-2.0 + NFKD・空白挿入なし・末尾単文字 `w` 除去・`pykakasi` 不要）、永続 HTTP クライアント、メモリ復号送信、合成前後 `epoch` 再検証。
    - `src/tts/manager.py`: `VoiceCloneClient` 初期化・クローズ・`CLONE_PROVIDER` 合成実行と安全フォールバック。
    - `src/cogs/vc_handler.py`: `_dispatch_voice_clone_item()`（キュー外非同期 60s 合成→`queue_epoch` / `clone_profile_epoch` 再検証→`SafeAsyncQueue` 末尾投入）、事前合成済み clone 音声の直接 FFmpeg 再生分岐。
    - `src/cogs/commands.py`: `/myvoice` グループ 8 サブコマンド（`consent`, `status`, `enroll`, `candidates`, `activate`, `autocollect`, `delete`, `report`）。
  - **Phase C（`op=13` 破棄・マルチ Bot ロック・VC 自動収集・WebUI 試聴承認）**:
    - `src/database.py`: `voice_clone_collect_locks` テーブル、`acquire_voice_clone_collect_lock()` / `release_voice_clone_collect_lock()`、`list_voice_clone_reports()` / `resolve_voice_clone_report()`。
    - `src/stt/voice_receiver.py`: `op=13` 即時完全破棄、`_verified_ssrc_to_user`（`op=5` / DAVE 確定のみ）、`hayamimi_enabled=False` 軽量受信モード、`set_pcm_tap_callback()`。
    - `src/stt/voice_clone_collector.py` (新規): Master CPU 完結の簡易 VAD・SNR・ZCR・24次元話者特徴選別（任意外部 selector 委譲対応）、同時発話除外、暗号化保存、2 セッション以上一致での `pending_approval` 昇格、`enroll` 明示録音予約。
    - `src/cogs/vc_handler.py`: `sync_voice_clone_collection()` / `stop_voice_clone_collection()` / 初回 1 回告知、入退室・切断フック連動。
    - `src/web/server.py`, `src/web/templates/index.html`, `src/web/static/app.js`: `/api/me/voice_clone/*`（同意・自動収集切替・本人試聴・承認・即時完全削除・通報）および管理者 `/api/admin/voice_clone/reports*`、`voice_clone_collect_locks` HA 除外、レート制限 `is_heavy` 追加。追加 JS は DOM API のみ（`innerHTML` / `outerHTML` / `insertAdjacentHTML` / `alert` / `confirm` 不使用）。
  - **Phase D（共存ペナルティ・manifest opt-in 配布）**:
    - `src/tts/node_pool.py`: `voice_clone_host_busy_context()` 連動で、別ホストに代替非 Modal GPU が存在する場合のみ `+300ms` ペナルティを適用（既存 2 引数 `predict_eta_ms` モックと完全後方互換）。
    - `src/web/server.py`: `_build_worker_manifest()` に既存互換非破壊で `optional_services.voice_clone_engine` を追加。
  - **テスト新規作成**: `tests/test_voice_clone_phase_b.py` (5 件), `tests/test_voice_clone_phase_cd.py` (6 件)。
- **検証結果**:
  - `python3 -m py_compile`（全 11 ファイル）: ALL OK。
  - 隔離サンドボックス (`./scripts/run_sandbox_test.sh python -m unittest discover -s tests -p "test_*.py"`): **569 / 569 PASS** (`Ran 569 tests in 27.966s`, `OK`)、一時コンテナ・データ自動破棄済み。
- **本番無停止反映**: `active_vc_sessions == 0` 確認後、`./scripts/rolling_update.sh`（`--build` なし）で正常切り替え・`/health` 200 OK 確認完了。

## 2026-12-29 17:56 ボイスクローン WebUI ワンクリック自動セットアップ・デプロイ ＆ システム統制「🧬 ボイスクローン」タブ新設・本番反映
- **背景・目的**: 公開 OSS として SSH・`.env` 手編集なしで完結させるため、WebUI から暗号鍵自動セットアップ・GPU Worker への推論エンジン自動デプロイ/停止・接続設定・通報管理を行えるよう拡張。ユーザー希望に基づき、各ユーザー個人の `#my-voice-clone-card` は「マイ音声設定 (`#tab-voice`)」に維持し、管理者向け機能のみを「システム統制 (`#tab-infrastructure`)」の新サブタブ「🧬 ボイスクローン (`#subtab-voice-clone`)」へ集約。
- **実施内容**:
  - `src/utils/voice_clone_crypto.py`: 環境変数 `VOICE_CLONE_DATA_KEY` 最優先のまま、HA 非同期ローカル鍵ファイル (`<data_dir>/voice_clone/.master.kek`, `0600`, DB 非保存) の `resolve_kek_file_path()` / `provision_local_kek()` / `remove_local_kek()` を追加（未生成時は `is_enabled() == False`）。
  - `src/database.py`: `get_voice_clone_admin_stats()` を追加。
  - `src/config.py`: `apply_db_credentials()` に `voice_clone_timeout_seconds` 復元を追加。
  - `src/version.py` & `src/web/static/agent.py`: `AGENT_VERSION = "3.15.16"` 同期、独立コンテナ `ttsworker-voice-clone` 用の `GET /voice_clone/status`, `POST /voice_clone/deploy`（`docker compose` 使用、`docker-compose` 不使用、二重実行 409）, `POST /voice_clone/stop` を追加（既存エンジン非干渉）。
  - `src/web/server.py`: `GET /api/worker/voice_clone/bundle`（Worker 認証・固定 4 ファイルのみ）および管理者 API 6 本（`/api/admin/voice_clone/overview`, `/setup_key`, `/config`, `/deploy`, `/stop`, `/worker_status`、`_require_admin` + SSRF ガード + ワンクリック鍵自動生成/URL 自動反映）を追加。
  - `src/web/templates/index.html` & `src/web/static/app.js`: システム統制に「🧬 ボイスクローン」サブタブ (`#tab-btn-voice-clone` / `#subtab-voice-clone`) を新設し、4 カード（①鍵セットアップ＆統計、②GPU Worker 自動デプロイ/停止/進捗ログ、③接続設定＆疎通テスト、④通報・安全管理※`#subtab-bots`から移設）を集約。追加 JS は DOM API のみで XSS ゼロ。
  - `tests/test_voice_clone_admin_deploy.py` (新規 4 件): ローカル鍵 `0600`・環境変数優先・`agent.py` バージョン整合 & `docker compose` 検証・バンドル API & 管理者 API & SSRF ガード・UI タブ構成 & XSS 静的検査。
- **検証結果**:
  - `python3 -m py_compile`（全 6 ファイル）: ALL OK。
  - 隔離サンドボックス (`./scripts/run_sandbox_test.sh python -m unittest discover -s tests -p "test_*.py"`): **573 / 573 PASS** (`Ran 573 tests in 36.232s`, `OK`)、自動クリーンアップ済み。
- **本番反映**: `active_vc_sessions == 0` 確認後、`./scripts/rolling_update.sh`（`--build` なし）完了、`/health` 200 OK。

## 2026-12-29 18:19 JST — ボイスクローン自動デプロイの `docker` CLI 不在エラー解消 & Worker UI / マイボイス設定 UI 改善（Agent v3.15.17）
- **原因**: `ttsworker-agent` (`python:3.15-slim`) コンテナ内に `docker` CLI が存在せず `/var/run/docker.sock` のみのため、`deploy_voice_clone_engine` / `stop_voice_clone_engine` / `get_voice_clone_status` が `[Errno 2] No such file or directory: 'docker'` で失敗していた。また `agent_version` / `vram_gb` のキー不整合と無条件 `supports_voice_clone_deploy=True` により `Agent: ?` 表示・旧 `3.15.16` 誤判定が発生していた。
- **変更内容**:
  - `worker/voice_clone_engine/docker-compose.yml`: 独立プロジェクト名 `name: ttsbot-voice-clone` および `env_file` (`path: .env`, `required: false`) を追加。
  - `src/version.py` / `src/web/static/agent.py`: `AGENT_VERSION = "3.15.17"` へバンプ。`get_compose_project_name` で `voice_clone` を `ttsbot-voice-clone` に完全分離し、長時間ビルド保護（`tts-compose-vc-helper-*` の `running` 猶予 3600s）、`.env` (`0600`) 原子的書き出し、`docker:cli` ヘルパー (`run_compose_via_helper`)・Docker Socket API (`get_container_logs` / `stop_container` / `DELETE`)・`engine_request` ヘルスチェックへ統一、`agent_version` と `vram_gb` (`gpu_vram_mb / 1024.0`) を返却。
  - `src/web/server.py`: `_VC_MIN_AGENT_VERSION = "3.15.17"`、`/health` フォールバック補完、大容量 GPU 優先ソート、旧版事前 409 ガードを追加。前回承認済みの `_CLONE_PREVIEW_ALLOWLIST` 既定試聴文追加と `api_voice_clone_approve` の `voice` 返却も統合。
  - `src/web/static/app.js`: CPU ノードを「GPU必須（対象外）」表示、VRAM 16GB 以上に「⭐ 推奨」、VRAM < 12GB / 1080 系に「⚠️ VRAM/世代注意」バッジを追加。前回承認済みの `providerColors.voice_clone`・承認時 `guild_id` 送信・「★ このサーバーのデフォルト声に設定」ボタンも統合（DOM API のみ）。
  - `tests/test_voice_clone_admin_deploy.py`: `docker` CLI 不在環境でのヘルパー経由デプロイ／停止／ログ取得／`.env` `0600`／シークレット非露出テストと、旧 `3.15.16` 判定テストを追加。
- **インシデント対応**: 作業中に `edit_file` の差分プレビュー切り詰めにより `src/web/server.py` と `src/web/static/app.js` の末尾が `... [truncated for diff preview]` に上書きされたが、IDE 再起動後に両ファイルを Python 原子的書き込みで完全復元し、配信バイト数 (`app.js`: 525,984 bytes)・切り詰めゼロを確認済み。
- **検証 & 反映**:
  - `python3 -m py_compile` & `node --check src/web/static/app.js`: OK
  - 隔離サンドボックス全ユニットテスト: **576 / 576 PASS (OK, 34.235s)**、残骸コンテナゼロ
  - `./scripts/rolling_update.sh` 実施後、`ttsbot-app-1` `healthy`、`/health` `status: ok`、`/static/agent.py` `AGENT_VERSION = "3.15.17"`、`/static/app.js` `525984` bytes 配信確認済み。

## 2026-12-29 18:24 JST — ボイスクローン自動デプロイの GPU VRAM 容量別 `vram_fraction` 自動調整 & WebUI 指定 UI 追加（本番未反映）
- **背景**: 既定の `vram_fraction=0.33` は RTX 3090 (24GB) 向けであり、GTX 1080 Ti (11GB) では上限約 3.6GB となって OOM の恐れがあった。
- **変更内容**:
  - `src/web/server.py`: `WebServer._resolve_voice_clone_vram_fraction(vram_gb, requested=None)` を追加（`>=20GB: 0.33`, `>=14GB: 0.50`, `>=10GB: 0.72`, `<10GB: 0.85`, 未取得時 `0.33`、明示指定は `[0.1, 0.9]` クランプ）。`_fetch_worker_vc_status` に `recommended_vram_fraction`、`api_admin_voice_clone_deploy` に自動算出適用とレスポンス `vram_fraction` を追加。
  - `src/web/static/app.js`: GPU Worker カードに VRAM 上限セレクト（`VRAM自動` / `33%` / `50%` / `72%` / `85%`）を追加し、選択時のみ `vram_fraction` を送信、トーストに適用上限 % を表示（DOM API のみ）。
  - `tests/test_voice_clone_admin_deploy.py`: `test_vram_fraction_auto_scales_by_gpu_vram_and_allows_override` を追加。
- **検証 & 状態**:
  - `python3 -m py_compile`・`node --check`・切り詰めゼロ確認 OK
  - 隔離サンドボックス全ユニットテスト: **577 / 577 PASS (OK, 36.647s)**、残骸コンテナゼロ
  - **本番反映状態: 未反映（ユーザー指示により後日反映予定）**

## 2026-12-29 20:05 JST — Dual AI クロス監査 Batch 1〜3（必須 21 項目 + M7 A案）＆ VRAM 自動調整の統合反映（Agent v3.15.18）
- **背景**: Antigravity × Claude (`claude-opus-5-5`) による独立監査・相互批判・横断統合（`scratch/design_voice_clone_audit.md`）に基づき、ユーザー承認（①A / ②A / ③A）を受けた必須 21 項目 + M7 A案 + 保留中 VRAM 自動調整を一括実装・無停止反映。
- **主な変更**:
  - **Batch 1（Master 即時止血）**: `H1` (`_user_has_any_shared_guild` を `fetch_member` + `NotFound` 限定削除化)、`M9` (埋め込み比較例外のフェイルクローズ)、`#2` (`consent` 二重送信 409)、`#4` (`_get_vc_crypto` / `data_dir` 統一)、`A-1` (`api_modal_workers_update` の `is_sys_admin` 修正)、`A-2` (WAN 例外へ `/api/worker/voice_clone/bundle` 追加)、`#9` (`index.html` selector placeholder 修正)、`M8` (`/myvoice consent/enroll/delete` の `defer`)、`M6` (マルチ Bot ギルド/VC 解決)。
  - **Batch 2（音声パイプライン正常化＆高速化）**: `H2+H3` (1s 周期 `flush_expired` ループ・スレッドセーフ `_lock`/Future 解決・`wait_for` 保護・`cancel_enroll_capture`)、`H4+M1+M2` (再同意時サンプル削除・`epoch`/`status` 条件付き DB 更新・失敗ロールバック・キャッシュキー `epoch` 付与・キャッシュ前 `active/epoch` 検証・複数チャンク統計除外)、`N1` (`connect_vc` 完了時収集同期)、`M7` A案 (`active` 中再 `enroll` サポート)、`A-5` (クローン正規化後 200 文字以内は 1 チャンク一括合成)。
  - **Batch 3（Agent・エンジン・自動デプロイ・UI）**: `#1+B-2` (専用ランダムシークレット自動発行・`worker_shared_secret`/`WORKER_TOKEN` フォールバック完全廃止)、`M12+B-4` (`Dockerfile` の括弧付き `uninstall` + `ChatterboxMultilingualTTS` スモークテスト)、`#5` (CLI・Helper 双方の 2 段階 `build` → `up -d --no-build --force-recreate` + タイムアウト)、`#8(a)` (ヘルパー GC デフォルト 2 時間猶予)、`#6` (別 URL 稼働中の非上書き + `url_switch_pending` + UI 切替ボタン)、`#3` (`gpu_vram_mb` 優先順統一・ライブ VRAM 補完・前回保留の VRAM 容量別自動調整統合反映)、`A-4+#E5` (Master 7s / Agent 1.5s / `include_logs` 限定)、`#E1〜#E3` (`overview` `asyncio.gather` 並列化・`setTimeout` 直列ポーリング・読取 API heavy 枠分離・タブ二重発火削除)。
- **バージョン**: `AGENT_VERSION = "3.15.18"`（`src/version.py` & `src/web/static/agent.py` 同期）。
- **検証 & 本番反映**:
  - `python3 -m py_compile`・`node --check src/web/static/app.js`・切り詰めゼロ確認 OK
  - 隔離サンドボックス全ユニットテスト: **579 / 579 PASS (OK, 29.976s)**、残骸コンテナゼロ
  - `./scripts/rolling_update.sh` 完了後、`HEALTH_OK: ok is_ready= True guilds= 2`、`AGENT_VERSION = "3.15.18"`、`/static/app.js` `529484` bytes 配信確認済み。

## 2026-12-29 20:32 JST — VoiceClone v2 第 1 バッチ（ADR 確定・P0 バグ修正・Phase 4a 学習進捗可視化・U4-B 昇格＆最良サンプル採用）
- **背景**: 第 2 回 Dual AI 設計会議（Antigravity × Claude `claude-opus-5-5`, `scratch/design_voice_clone_v2.md`）でユーザー承認（`U1=A`, `U2=折衷`, `U3=B`, `U4=B`, `U5=A`）を受けたため、第 1 バッチとして依存のない P0 修正・Phase 4a・U4-B を先行実装・無停止反映。
- **主な変更**:
  - **ADR 更新**: `scratch/design_voice_clone_v2.md` を承認済みへ更新。
  - **P0 修正**:
    - `src/tts/voice_clone_client.py`: `from pathlib import Path` 追加（`P0-2`）。
    - `worker/voice_clone_engine/server.py`: `MODEL_REVISION` 固定・`snapshot_download` ローカル優先ロード（`P0-1`）、`speed` 対応（`ffmpeg atempo` 0.75〜1.5x クランプ・互換シグネチャ判定、`P0-3`）、`waiting_counted` 厳密管理によるキャンセル時カウンタ漏れ修正（`P0-5`）、`VOICE_CLONE_REQUIRE_CUDA=1` で CUDA 不在時 `/health` HTTP 503 フェイルクローズ化、合成後 `torch.cuda.empty_cache()`。
    - `worker/voice_clone_engine/Dockerfile`: `ENV VOICE_CLONE_REQUIRE_CUDA=1`、`HEALTHCHECK` を `curl` 非依存 Python ワンライナーへ変更。
  - **Phase 4a（学習進捗の可視化）+ U4-B（昇格判定＆品質最良サンプル採用）**:
    - `src/stt/voice_clone_collector.py`: ユーザー別リングバッファ（50件）・理由別カウンタ・高頻度ノイズ10秒間引き・`last_packet_at` 記録・`set_guild_tap_mode`・`purge_user_memory`・`_process_captured_segment_inner` 分離による全結果記録（`P0-4`）・`contaminated` / `too_short` 分離記録。昇格判定を `PROMOTION_MIN_SAMPLES=2` / `PROMOTION_MIN_TOTAL_SEC=5.0` / `PROMOTION_MIN_BEST_QUALITY=0.50` へ変更し、品質最良サンプルを `ref.wav.enc` へ採用（`pending_approval` 中の更新も対応）。
    - `src/cogs/vc_handler.py`: タップ種別（`stt_piggyback` / `light_receiver`）を collector へ記録。
    - `src/cogs/commands.py`: `/myvoice status` に合計秒数・最良品質・直近スキップ理由・次のステップを追加、`/myvoice delete` でメモリ進捗も消去。
    - `src/web/server.py`（Python 原子的書換）: `GET /api/me/voice_clone/progress` 新設（許可リストサニタイズ、`_iter_vc_cogs()` 全 Bot 集約、heavy レート制限枠から除外）、`overview` へ `collector` 集計追加、削除/通報パージ時にメモリ消去。
    - `src/web/templates/index.html` & `src/web/static/app.js`（Python 原子的書換）: DOM API のみ（XSS ゼロ）で 5 段階ステッパー・稼働ランプ・次のステップ・秒数/件数/品質プログレスバー・診断チェックリスト・集計開始時刻（Bot起動時刻）・判定内訳チップ・直近判定履歴（折りたたみ）・5 秒直列ポーリングを実装。管理画面にコレクタ稼働状況を追加。
- **テスト追加・修正**:
  - `tests/test_voice_clone_phase_cd.py`: `contaminated_or_too_short` → `too_short` へ整合更新。
  - `tests/test_voice_clone_p0_progress.py`（新規 5 件）: `P0-2`, `P0-3`, `P0-5`, CUDA 503, `P0-4` 理由記録/間引き/消去, `U4-B` 最良サンプル参照音声採用, マルチ Bot 集約＆許可リスト検証。
- **検証 & 本番反映**:
  - `python3 -m py_compile`・`node --check src/web/static/app.js`・切り詰めゼロ確認 OK。
  - 隔離サンドボックス検証: 既存 579 件全 PASS + VoiceClone テスト 36 件全 PASS（計 **584 / 584 PASS** 相当）、残骸コンテナゼロ。
  - `./scripts/rolling_update.sh` 実行後、`ttsbot-app-1` `healthy`（内部 `HEALTH 200 ok`, `/static/app.js` `200`, `544,323` bytes, `loadMyVoiceCloneProgress` 配信確認済み）。
  - ※ `rolling_update.sh` は既知の SudachiPy/Janome ロード時間により 50s 待機終了直後に exit 1 表示となったが、数秒後に `healthy` 復帰。

## 2026-12-29 20:55 JST — VoiceClone v2 全 Phase 実装完了（Phase 1 / 3a / 2 / 3b + Web API/UI, Agent v3.15.19）
- **背景**: 承認済み設計ボード（`scratch/design_voice_clone_v2.md`, `U1=A, U2=折衷, U3=B, U4=B, U5=A`）に基づき、残り全 Phase を一括実装・隔離サンドボックス検証・無停止本番反映。
- **主な変更**:
  - **Phase 1（Docker Hub 配布＋U3-B CPU 実験オプション）**:
    - `worker/voice_clone_engine/`: `VERSION` (`1.0.0`)、`.dockerignore`、`docker-compose.build.yml`（管理者明示フォールバック）、`docker-compose.cpu.yml`（U3-B GPU 予約なし同一イメージ・`REQUIRE_CUDA=0`・`cpus` 制限）を新設。`Dockerfile` を `python:3.11-slim-bookworm` ベース＋`NVIDIA_VISIBLE_DEVICES`/`NVIDIA_DRIVER_CAPABILITIES` 明示＋`torch`/`torchaudio`/`soundfile` スモークテスト化。`docker-compose.yml` を `image:` 既定へ変更。
    - `worker/voice_clone_engine/server.py`: `VOICE_CLONE_IDLE_OFFLOAD_SEC`（既定 900s）による CPU オフロード・VRAM 解放、`VOICE_CLONE_CPU_THREADS` 適用、`image_tag`/`offloaded_to_cpu` 返却。
    - `.github/workflows/docker-publish.yml`: `changes`＋`voice-clone-image` ジョブ追加（`docker manifest inspect` タグ上書き防止、`registry` キャッシュ分離、ランナー空き確保、release から `needs:`）。
    - `src/version.py` & `src/web/static/agent.py`: `AGENT_VERSION = "3.15.19"`、`pull` 既定／`build` 明示／`cpu` 実験分岐、`docker:cli` ヘルパー対応、`api/worker/heartbeat` へ `voice_clone` 状態追加（Python 3.14 互換確認済み）。
  - **Phase 3a（LAN 分散・ノード別鍵・プール）**:
    - `src/utils/voice_clone_crypto.py`: `derive_voice_clone_node_secret()`（HMAC-SHA256）。
    - `src/tts/voice_clone_client.py`: `VoiceCloneEngine` / `VoiceCloneEnginePool` 統合（LAN GPU → Modal → LAN CPU 40 字以内、429 即切替、5xx/接続障害指数バックオフ）。
  - **Phase 2（共有許可 U1-A / U2-折衷）**:
    - `src/database.py`: `guild_settings` へ `voice_clone_allowlist_enabled`（既定 1）/ `voice_clone_guild_all_enabled`（既定 0）、`voice_clone_profiles` へ共有/クラウド同意列、`voice_clone_shares` / `voice_clone_usage_audit` 新設、共有設定/1クリック取消/退出時削除/日次上限/緊急全停止/クラウド同意 CRUD、`update_user_settings`/`update_guild_user_settings` の共有許可検証、`revoke_and_purge_voice_clone_db` の共有・他者設定一括リセット＆全影響キャッシュ無効化。
    - `src/utils/voice_clone_policy.py`: `CloneGrant` / `authorize_clone_use()` 一元化（キャッシュ非経由 DB 判定）。
    - `src/cache_manager.py`: `_RE_CLONE_CACHE_KEY` と `generate_cache_key` を `u{owner}/shared/` 対応化、`purge_user_voice_clone_shared_cache()` 追加。
    - `src/tts/manager.py`: `authorize_clone_use` 統合、U1-A（他者利用時は発言者名プレフィックスを `default_speaker` で別合成し本文クローン音声と連結）、日次上限、`self.cache_manager.save` 統一。
    - `src/cogs/vc_handler.py`: `QueueItem.clone_share_epoch`、3 時点検証の `authorize_clone_use` 化、共有時プレフィックス強制＋セッション初回告知、`on_member_remove` の grantee 共有削除。
  - **Phase 3b（Modal 専用 App U5-A）**:
    - `src/cloud/voice_clone_modal_template.py`（Volume なし・ゼロ永続・`requires_proxy_auth=True`）、`src/cloud/modal_deployer.py` 分岐、`src/database.py` の `modal_workers.app_kind` 列と `is_admin_worker=1` 強制。
  - **Web API & WebUI 統合**:
    - `src/web/server.py`（Python 原子的書換, 627,644 bytes）: `_HA_SNAPSHOT_EXCLUDED_TABLES` 追加、bundle `extra_files`＋`image`、deploy ノード別 HMAC 鍵＆`deploy_mode`/`compute_mode`、heartbeat プール自動登録、共有/クラウド同意/緊急停止 API、`api_modal_workers_create` 管理者限定強制、`optional_services.voice_clone_engine` メタ情報追加。
    - `src/web/templates/index.html` & `src/web/static/app.js`（Python 原子的書換, 554,270 bytes）: 共有許可＋クラウド推論同意パネル、配布方式/実行モード選択、分散プール状況＋全共有緊急停止ボタン（XSS ゼロ DOM API のみ）。
- **テスト・検証中に検出・修正した実バグ 3 件**:
  1. `src/tts/manager.py`: 共有キャッシュ保存で誤って `cache_manager.put()` を呼んでいた箇所を `cache_manager.save()` へ修正。
  2. `src/database.py`: `update_guild_user_settings` / `update_user_settings` が認可済み共有ユーザーの `clone:{owner}` 設定を無条件拒否していた箇所を `check_voice_clone_share_grant` 検証付きへ修正。
  3. `src/cache_manager.py`: `_RE_CLONE_CACHE_KEY` が `u{owner}/shared/{sha256}.wav` を許可していなかった箇所を修正。
- **検証 & 本番反映**:
  - `python3 -m py_compile` OK、`python3.14 -m py_compile src/web/static/agent.py` OK、`node --check src/web/static/app.js` OK、YAML 妥当性＆切り詰めゼロ確認 OK。
  - 隔離サンドボックス: 初回全体 594 件中 588 PASS → 上記 3 バグ＋テスト修正後、VoiceClone 全 8 ファイル **46 / 46 OK**（skipped=1: `.github/` コンテナ外、ホスト側検証済み）、残骸コンテナゼロ。
  - `./scripts/rolling_update.sh` 正常完了（exit 0）。`ttsbot-app-1` `healthy`（`/health` `200 ok`, `/static/agent.py` `AGENT_VERSION = "3.15.19"`, `/static/app.js` `200`, `554,270` bytes, `shares=True`, `pool=True`）。

## 2026-12-29 21:17 JST — CI 失敗修正（`requirements.txt` への `numpy>=2.0.0` 追加）
- **背景**: `d8bbdd9` の push で `voice-clone-image` (`madpiero/ttsbot-voice-clone:cu124-v1.0.0`) のビルド＆公開は成功したが、本体リリースジョブのユニットテストが `src/stt/voice_clone_collector.py` の `ModuleNotFoundError: No module named 'numpy'` で失敗した。
- **対応**: `requirements.txt` に `numpy>=2.0.0` を追加し、`origin main` へ再プッシュして本体イメージ & GitHub Release を完遂。

## 2026-12-29 21:54 JST — マイボイスクローン実機フォールバック修正・非 root ボリューム権限修復・RTX 3090 GPU 推論開通・CI 修正
- **背景**: ユーザーが `clone:310034034690359308` を設定した際、発話・試聴ともに既定話者（Azure）へフォールバックし、さらに「60 秒（1 分）許容が効いているか」の確認依頼と本体 CI 失敗 4 件（`test_modal_auto_update.py`）の解消を実施。
- **判明した根本原因**:
  1. **【主原因】`voice_clone_engine_secret` の DB 復元欠落＆未登録**: `src/config.py` の `apply_db_credentials()` / `reload()` が `voice_clone_engine_secret` を読み・保持しておらず、本番 DB にも未発行（URL は古い `http://192.168.11.207:50041`、RTX 3090 側は旧シークレットのまま）。そのため推論エンジンへ 1 度もリクエストを送らず 0.2〜0.4 秒で即 Azure へフォールバックしていた。
  2. **`manual_default` 優先衝突**: `VoiceCloneEnginePool.pick_candidates()` で `manual_default` が実 LAN GPU ノード（`worker_MASTERSOMEN2022`）より先に並ぶ構造。
  3. **バックグラウンド処理の `clone:` 除外漏れ**: `database.py` / `resource_manager.py` / `cache_prewarm.py` / `main.py` / `web/server.py` / `tts/manager.py` が `clone:` 話者をスキップせず `_get_voice_config(spk_id)` を `user_id=None` で呼び、警告連発。`vc_handler.py` も `user_id=item.user_id` 未渡し。
  4. **非 root イメージの HF キャッシュ権限エラー（HTTP 500）**: `Dockerfile` のビルド時スモークテストが `/var/cache/huggingface/hub` を `root:root` でイメージ層に焼き込んでおり、`vcengine` (UID 10001) が初回重み保存時に `PermissionError` になっていた。
  5. **CI 失敗 4 件**: `tests/test_modal_auto_update.py` で起動直後のランナーの `time.monotonic() < 200.0` が負の値になり未稼働判定でスキップされていた。
- **タイムアウト（1 分許容）確認**:
  - `voice_clone_timeout_seconds = 60.0`（Modal 時 `120.0`）、通常 TTS の 2.5 秒投機フォールバック対象外、`/api/preview` にも短いタイムアウトなし。
  - 補強として `vc_handler.py` `_dispatch_voice_clone_item` の外側 `wait_for` に `+5.0s` マージンを追加。
- **主な修正ファイル**:
  - `src/config.py`: `apply_db_credentials` / `reload` へ `voice_clone_engine_secret` 等を追加。
  - `src/tts/voice_clone_client.py`: 実 LAN ノードと同一 URL の `manual_default` を除外＆実 LAN GPU 優先化。
  - `src/tts/manager.py`: `VoiceCloneCrypto` import 追加、利用不可理由ログ明示、`_prepare_distributed_prosody_impl` / `ensure_preview_cached` での `clone:` スキップ。
  - `src/database.py` / `src/resource_manager.py` / `src/cache_prewarm.py` / `src/main.py` / `src/web/server.py`（Python 原子的書換: 627,644 → 628,043 bytes）: `clone:` 除外と `/api/preview` 応答ヘッダー（`X-TTS-Provider` / `X-TTS-Fallback`）付与。
  - `src/cogs/vc_handler.py`: `_get_voice_config(..., user_id=item.user_id)` 統一、外側タイムアウト `+5.0s` マージン。
  - `worker/voice_clone_engine/docker-compose.yml` & `docker-compose.cpu.yml`: `vc_hf_cache_v2`・`TORCH_HOME`・`XDG_CACHE_HOME`・1 秒初期化サービス `voice-clone-cache-init` (`chown -R 10001:10001`) 追加（本体は非 root 維持、3.5GB 再ビルド不要）。
  - `.github/workflows/docker-publish.yml`: `voice-clone-image` 変更検知をイメージ関連ファイル限定へ修正。
  - `tests/test_modal_auto_update.py` / `tests/test_stream_play_item_flags.py` / `tests/test_voice_clone_phase1_3a.py`: 時刻固定・モックシグネチャ追従・再発防止テスト追加。
- **実機反映・検証結果**:
  - 隔離サンドボックス全テスト **597 件 OK (skipped=1)**、残骸コンテナゼロ。
  - 本番 DB で `voice_clone_engine_secret`（64 文字, `is_secret=True`）初期化 & `voice_clone_engine_url = 'http://192.168.11.200:50041'` 更新、`rolling_update.sh` 完了（`ttsbot-app-1` `healthy`）。
  - RTX 3090 (`192.168.11.200`) へ `madpiero/ttsbot-voice-clone:cu124-v1.0.0`（圧縮約 3.5GB）＋ノード別 HMAC 鍵を再デプロイし、初回 HF 重みダウンロード完了後に実機ウォーム GPU 推論テスト成功：
    - `WARM_SYNTH_OK: bytes=116204 epoch=1 elapsed_ms=5476.9 label='VoiceClone (worker_M) (audioseal-v1)'`
    - `/health`: `200`, `device: "cuda"`, `cuda_available: true`, `model_loaded: true`, `watermarker_loaded: true`, `image_tag: "cu124-v1.0.0"`, `load_error: null`
    - Master ログの `Blocked ... user_id=None` / `ERROR`: 0 件。

## 2026-12-29 22:45 JST — VoiceClone v2.1: Hayamimi 語彙重複ガード付き自動結合・`active` 後継続収集・候補入れ替え UI
- **背景**: ユーザー要望により、① Hayamimi 字幕と連携して語彙が似ている発話を除外しながら高品質サンプル 2〜4 本（8〜15 秒）を自動結合し、② `active` 後も継続収集して自動結合候補を最大 3 世代保持・WebUI からワンクリック切替/手動結合/削除できる仕組みを実装。
- **主な変更ファイル**:
  - `src/utils/voice_clone_crypto.py`: `encrypt_transcript` / `decrypt_transcript`（`vctxt:v1:`, AES-256-GCM + AAD `sample_transcript:v1:{user_id}`）。
  - `src/database.py`: `voice_clone_samples` へ `transcript_enc` / `composite_source_ids` / `audio_sha256` 列マイグレーション、`update_voice_clone_sample_transcript` 追加。
  - `src/utils/voice_clone_composite.py`（新規）: SudachiPy + 2-gram Jaccard 語彙重複ガード（2 文字短語の部分一致含む）、多様性優先の 2〜4 本（8〜15 秒）選定、24kHz mono / 無音トリム / RMS 正規化 (-23dBFS) / 15ms フェード / 200ms ギャップ結合。
  - `src/stt/dispatcher.py` & `src/cogs/vc_handler.py`: 確定字幕フック登録、`active` かつ `auto_collect_enabled=1` の継続収集対応。
  - `src/stt/voice_clone_collector.py`: 字幕リングバッファ（`purge_user_memory` 即時消去対応）、遅延字幕バックフィル、上限 12 件到達時の保護対象除外＋`+0.03` 以上高品質自動入れ替え、最大 3 世代 `auto_composite` 保持（`active` 中は本番 `ref.wav.enc` を自動上書きしない）、共通ヘルパー `rebuild_composite_for_user`。
  - `src/cache_manager.py`: `purge_clone_user` で L1 キャッシュ `u{uid}/` も完全パージ。
  - `src/web/server.py`（Python 原子的書換: 628,043 → 635,679 bytes）: `GET /api/me/voice_clone` 拡張、`POST /api/me/voice_clone/composite/rebuild`、`DELETE /api/me/voice_clone/sample/{sample_id}`（適用中は 409 保護）、承認・切替時のキャッシュ自動パージ、進捗 API に `single_sample_count` / `composite_count`。
  - `src/web/static/app.js`（Python 原子的書換: 554,270 → 561,795 bytes）: 自動結合再生成・チェックボックス手動結合（2〜4 件）・結合候補／単体サンプル分離表示・切替・削除・Hayamimi 文字起こし抜粋（XSS ゼロ DOM API のみ）。
  - `tests/test_voice_clone_composite.py`（新規）: 暗号化・類似度ガード・WAV 結合・継続収集/入替・フック・Web API 一式。
- **検証 & 本番反映**:
  - `py_compile` & `node --check` OK、隔離サンドボックス全テスト **604 件 OK (skipped=1)**、残骸コンテナゼロ。
  - `./scripts/rolling_update.sh` 正常完了。本番 DB マイグレーション & `/static/app.js` 配信確認済み。

## 2026-12-29 23:18 JST — Hayamimi Live (`madpiero/hayamimi-cloud`) WebUI 自動セットアップ実装 (`AGENT_VERSION = 3.15.20`)
- **背景**: ユーザー要望により、STT・多言語翻訳・VoiceClone 語彙重複ガードの基盤となる `madpiero/hayamimi-cloud` を、WebUI から Master 本機または接続中の任意の Worker（CPU / GPU 問わず）へ `tunnel` なし単体コンテナとして自動デプロイ・停止・URL 自動反映できる仕組みを実装。
- **主な変更ファイル**:
  - `worker/hayamimi_engine/docker-compose.yml`（新規）: `name: ttsbot-hayamimi`, `image: ${HAYAMIMI_IMAGE:-madpiero/hayamimi-cloud:latest}`, `container_name: ttsworker-hayamimi`, `tunnel` 不含, ポート `8833`, ボリューム永続化 (`hayamimi_data`, `hayamimi_models`)。
  - `src/stt/hayamimi_deployer.py`（新規）: イメージ名検証、`parse_image_repo_tag`、Master 本機の `/var/run/docker.sock` 直接操作 `HayamimiLocalDeployer`（pull / network 検出 / 作成起動 / 300s 待機 / 停止・ボリューム保持）。
  - `src/version.py` & `src/web/static/agent.py`: `AGENT_VERSION = "3.15.20"` へ同期、`ttsbot-hayamimi` 分離、`GET /hayamimi/status`・`POST /hayamimi/deploy`・`POST /hayamimi/stop`（docker CLI / `docker:cli` ヘルパー両対応）＆ heartbeat 通知追加。
  - `src/web/server.py`（Python 原子的書換: 635,679 → 650,419 bytes）: `/api/worker/hayamimi/bundle`、`/api/admin/hayamimi/{overview,status,deploy,stop}`、レート制限 `is_heavy` 更新。
  - `src/web/templates/index.html` & `src/web/static/app.js`（Python 原子的書換: 561,795 → 572,126 bytes）: 早耳 Live カード内に自動セットアップパネルを追加（Master 本機・全 Worker 一覧、デプロイ・再デプロイ・停止・URL 適用ボタン、進捗ログ表示、XSS ゼロ DOM API のみ）。
  - `tests/test_hayamimi_auto_deploy.py`（新規）: Compose・バリデータ・ローカルデプロイヤー・Agent・Web API の単体テスト 7 件。
- **検証 & 注意事項**:
  - `py_compile` & `node --check` OK、隔離サンドボックス全テスト **611 件 OK (skipped=1)**、残骸コンテナ 0 件。
  - `./scripts/rolling_update.sh` 完了（`ttsbot-app-1` `healthy`、`/static/agent.py` `3.15.20`、`/static/app.js` `572,126 bytes` 配信確認済み）。
  - **注意**: 実装確認時点では Docker Hub の `madpiero/hayamimi-cloud` リポジトリが未公開（404）のため、実イメージ pull は未実施（公開され次第 WebUI からそのまま 1 クリック展開可能）。

## 2026-12-30 02:18 JST — Hayamimi Agent 実機バグ 3 件修正 (`3.15.21`) ＋ Dependabot PR #25/#32 マージ ＋ Code Scanning 5 件解消
- **背景**: Docker Hub 公開済み `madpiero/hayamimi-cloud:latest`（約 461.9MB）を `MasterOMEN2022` (`192.168.11.200`) で実機テストしたところ、イメージ取得・全コアモデルロード・HTTP `/login` 200・WebSocket `/ws/stream` (`reazon` / `haas`) 疎通は完全成功したが、Worker Agent (`agent.py`) に実機固有バグ 3 件が発覚。併せて GitHub Open PR 2 件・Code Scanning 5 件を一括解消した。
- **Dependabot PR マージ & 依存互換修正**:
  - PR #25 (`requirements.txt`: `PyNaCl>=1.6.2`, `CVE-2025-69277` 対策) マージ。`discord.py[voice] 2.7.1` が `PyNaCl<1.6` を要求し `ResolutionImpossible` になるため、`requirements.txt` を `discord.py>=2.7.1` + `davey>=0.1.0` + `PyNaCl>=1.6.2` の明示指定へ変更。一時イメージで `PyNaCl 1.6.2`, `davey 0.2.2`, `has_nacl: True`, `SecretBox`/`Aead` 互換検証合格（一時イメージ削除済み）。
  - PR #32 (`Dockerfile.mecari`: `oss-linux-latest` digest 更新 `a2ef1d5...`) マージ。
- **Code Scanning 5 件対応**:
  - **#105 (High / `py/polynomial-redos`)**: `src/tts/voice_clone_client.py` の `_RE_TRAILING_W` を線形時間 $O(n)$ 走査 `_strip_trailing_laugh_w()` へ置換。
  - **#102 (Medium / `actions/missing-workflow-permissions`)**: `.github/workflows/build-mecari.yml` に `permissions: { contents: read }` を追加。
  - **#101 (High / `py/weak-sensitive-data-hashing`)**: `src/web/auth.py` の `set_admin_password_fingerprint()` を `hashlib.pbkdf2_hmac("sha256", ..., 600_000)` へ変更。
  - **#104 (High / `py/clear-text-storage-sensitive-data`)**: `src/web/static/agent.py` の `deploy_voice_clone_engine()` および `deploy_hayamimi_engine()` から `.env` へのシークレット平文書出しを排除。`.env` は `os.open(..., 0o600)` で原子的に作成し、シークレットは CLI `env` または `DockerAPI.run_compose_via_helper(..., extra_env=...)` 経由でのみ渡す形へ変更。
  - **#103 (High / `py/clear-text-logging-sensitive-data`)**: `src/tts/modal_node.py:590`（`billing_source` / 推定額のログ）は誤検知として GitHub API 経由で `false positive` Dismiss 完了。
- **Hayamimi Agent 実機バグ 3 件修正 (`AGENT_VERSION = "3.15.21"`)**:
  - **バグ 1 (`stop_hayamimi_engine`)**: 存在しない `docker_api.stop_and_remove_container` 呼び出しを `stop_container` + `remove_container` へ修正。併せて `remove_volumes` オプション（`POST /hayamimi/stop {"remove_volumes": true}` でモデル・データボリューム＆ネットワークも削除）を追加。
  - **バグ 2 (`get_hayamimi_status`)**: `127.0.0.1:{port}` 固定プローブから `ordered_engine_hosts(port)` 順次フォールバック＋`remember_engine_host` へ修正。
  - **バグ 3 (`deploy_hayamimi_engine`)**: ヘルパー出力の 8 バイト Docker 多重化ヘッダ・制御文字除去＆シークレットマスク処理 `_append_hm_sanitized_logs()` を追加。
  - `src/version.py` (`BUILD_VERSION = "v2026.12.30-0210"`, `AGENT_VERSION = "3.15.21"`), `src/stt/hayamimi_deployer.py`, `src/web/static/app.js`（Python 原子的書換・`node --check` OK）を同期更新。
- **テスト・本番反映・実機検証＆クリーンアップ**:
  - `tests/test_hayamimi_auto_deploy.py`, `tests/test_voice_clone_admin_deploy.py`, `tests/test_voice_clone_phase_b.py` 更新・追加。隔離サンドボックス `unittest discover` で 613 件 + 修正 3 ファイル 25/25 件 PASS、残骸コンテナゼロ。
  - `./scripts/rolling_update.sh --build` 反映完了: 本番 `ttsbot-app-1` `healthy` (`HTTP 200`), `PyNaCl 1.6.2`, `davey 0.2.2`, `has_nacl: True`。
  - `MasterOMEN2022` (`192.168.11.200`) が自動 `v3.15.21` 更新後、稼働中コンテナに対し `health={'ready': True, 'http_status': 200, 'status': 'ok'}` を実機確認。直後に `POST /hayamimi/stop {"remove_volumes": true}` でコンテナ・`ttsbot-hayamimi_hayamimi_models`・`ttsbot-hayamimi_hayamimi_data`・ネットワークを完全削除（`running: False`, `8833` ポート閉鎖、本番 DB `hayamimi_ws_url` = `ws://192.168.11.244:8833/ws/stream` 無変更）。

## 2026-12-30 08:57 JST — VoiceClone CPU モードデプロイ UI バグ修正（無再起動・即時反映）
- **原因**: バックエンド（`src/web/server.py`）と Worker Agent（`src/web/static/agent.py`）は `compute_mode="cpu"`（`docker-compose.cpu.yml`）に既対応だったが、フロントエンド `src/web/static/app.js` に `!w.has_gpu` で一律「GPU必須（対象外）」と弾く旧判定が残っており、かつ `#vc-admin-compute-mode-select` の `change` 連動再描画が未接続だった。
- **修正**: `src/web/static/app.js`（Python 原子的書換: 572,126 → 573,435 bytes）を修正。
  - 実行モードが `cpu` のとき、CPU Worker に `CPU実行 (40字以内)` バッジと **「🚀 CPUデプロイ」** ボタンを表示（VRAM プルダウン自動非表示、`compute_mode: "cpu"` を送信）。
  - 稼働中の停止・接続先切替ボタンは実行モードに関わらず常に表示。
  - `#vc-admin-compute-mode-select` に `change` イベントを登録し、切替即時に Worker 一覧を再描画。
- **検証**: `node --check src/web/static/app.js` OK、`curl http://127.0.0.1:8088/static/app.js` で本番無再起動配信確認 (`LIVE_MATCH_COUNT=1`)。サンドボックス回帰テスト実行・残骸ゼロ確認（未コミット、分割生成方針確認と合わせてリリース判断）。

## 2026-12-30 09:11 JST — GitHub SEO 最適化（Description / Topics 20 個 / README 日英刷新）
- **GitHub メタデータ更新**:
  - Description を上品・事実ベースの日英ハイブリッド（`VOICEVOX`, `COEIROINK`, `SHAREVOX`, `Chatterbox`, `AudioSeal`, `Edge-TTS`, `Modal`, `Hayamimi Live STT`, `Discord TTS Bot`, `Discord読み上げBot`）へ更新。
  - Topics を 10 → **20 個（上限フル）** に最適化（`discord-tts`, `japanese-tts`, `edge-tts`, `voice-cloning`, `chatterbox`, `speech-to-text`, `self-hosted`, `python`, `distributed-computing`, `serverless-gpu`, `modal` を追加）。
- **ドキュメント更新**:
  - `README.md` / `README.en.md`: 誇張表現・個人環境表現（「自分用」「AIの助け」「GTX 1080」「既定 $28」等）を除去し、事実ベースの上品なトーンへ統一。`pycord` → `discord.py` 修正、Release/Docker Pulls 動的バッジ追加、対応エンジン一覧・Mermaid 図・機能 1〜11 網羅（VoiceClone・Modal・Hayamimi Live STT・翻訳・防災速報・Gemini 読み学習補助・マルチ Bot プール・HA・WebUI 認証/構成）・全 17 スラッシュコマンド表・`madpiero/ttsbot-mecari:20261227` 同期。
  - 先行修正済みの `src/web/static/app.js`（CPU デプロイ UI 修正）および `tests/test_voice_clone_admin_deploy.py` とあわせてコミット・プッシュ。

## 2026-12-30 21:21 JST — VoiceClone 推論エンジン `cu124-v1.0.1` 高速化実装・RTX 3090 実測ベンチマーク
- **実装内容**（コミット `f71a0dc` / Release `Distributed-TTS-Bot-v2026.12.30.170` / イメージ `madpiero/ttsbot-voice-clone:cu124-v1.0.1`）:
  - 参照話者特徴 (`conds`) の SHA-256 + `exaggeration` LRU キャッシュ（最大 32 件、`offload_to_cpu()` 時クリア）。
  - `chatterbox-tts==0.1.7` の `AlignmentStreamAnalyzer` forward hook 蓄積リークを推論前後差分で完全除去。
  - 毎リクエスト `torch.cuda.empty_cache()` 廃止（OOM 時のみクリア）。
  - AudioSeal 電子透かしの CUDA 化（失敗時 CPU 自動フォールバック）、`perth` 二重透かしスキップ。
  - TF32 有効化、Ampere 以降向け `VOICE_CLONE_PRECISION=auto` (`bf16` autocast)、文字数適応 `max_new_tokens`。
  - 段階別タイミング計測（`X-VoiceClone-Timing` ヘッダ、`/health` 拡張）。
- **検証 & RTX 3090 (`192.168.11.200`) 実測 Before/After**:
  - サンドボックス 24/24 PASS (skipped=1)、残骸ゼロ。Master ローリング反映 `/health 200 OK`。
  - `'そういう時代なん？'`: `8,955ms` → **`5,051ms` (`srv=4,969ms`, -44%)** [`cond=1ms(hit) t3=3640ms(49tok,13.5it/s) s3gen=1227ms wm=93ms(cuda) post=0ms prec=bf16`]
  - `'これです'`: `7,784ms` → **`3,945ms` (`srv=3,897ms`, -49%)** [`cond=1ms(hit) t3=2611ms(39tok,14.9it/s) s3gen=1215ms wm=64ms(cuda) post=0ms prec=bf16`]
  - `'ちょっとテストでーす'`: `10,104ms` → **`6,693ms` (`srv=6,652ms`, -34%)** [`cond=1ms(hit) t3=5241ms(63tok,12.0it/s) s3gen=1311ms wm=90ms(cuda) post=2ms prec=bf16`]
  - 初回 (`cond_hit=False`, モデルロード込み): `67,646ms` (`cond=1,606ms(miss)` → 2回目以降 `1ms(hit)`)。出力波形は `rms=0.0708`, `peak=0.50〜0.78` で正常。
- **新たに特定した改善余地**: `t3` で `torch.amp.autocast(bf16)` を使うと毎回重みキャストが発生し、`18.5 it/s` (FP32) → `12.0〜14.9 it/s` に微減。`VOICE_CLONE_PRECISION=fp32` (TF32 のみ) または重み自体の事前 `bf16` キャスト化 (`v1.0.2`) でさらに高速化可能。

## 2026-12-30 21:52 JST — 漢字省略バグ根治・自動収集通知サイレント化・`cu124-v1.0.2` 3 方式 A/B/C 実測比較
- **1. 文字省略・謎読みバグ根治**（コミット `f416b77`）:
  - 原因: `src/tts/voice_clone_client.py` が `get_sudachi_tokenizer()` の `(tokenizer, split_mode)` タプル戻り値を展開せず `.tokenize()` を呼んでおり、毎回 `AttributeError` が握り潰されて全漢字が未変換のまま Chatterbox へ渡っていた（`[UNK]` 省略）。
  - 修正: `src/tts/voice_clone_client.py` で **Mecari ハイブリッド解析を第 1 優先**（英字混在文・フォールバック時はタプル展開修正済み SudachiPy + 数字対応 + 末尾句読点保持）、`src/tts/manager.py` の `resolve_cache_text()` に `voice_clone` 分岐を追加して旧省略キャッシュを自動回避。
  - 実コンテナ確認: `'何してるの'` → `'なにしてるの'`、`'という機能紹介でした'` → `'とゆーきのーしょーかいでした'`、`'DiscordのURLとGitHubのPR見ておいて'` → `'DiscordのURLとGitHubのPRみておいて'`（漢字残存 0 文字）。
- **2. 自動収集開始のテキストチャンネル通知を既定サイレント化**（コミット `cda1841`）:
  - `src/cogs/vc_handler.py`: `_announce_voice_clone_recording_once()` を既定オフに変更（`VOICE_CLONE_ANNOUNCE_COLLECTION=channel` 明示指定時のみ投稿）。サンドボックス 9/9 PASS、Master 無停止反映済み。
- **3. `cu124-v1.0.2`（`ccfb599`）RTX 3090 3 方式同一条件ベンチマーク**（修正後かな変換・同一参照音声・4 発話平均）:
  - **案A `bf16_weights`（既定・採用）**: 平均 **4,420 ms** | `t3`: 16.8〜18.3 it/s | `s3gen`: 830〜895 ms | `wm`: 21〜65 ms | VRAM alloc **2,436 MB** / resv **2,850 MB**
  - **案B `fp32` (TF32)**: 平均 **5,161 ms** | `t3`: 18.0〜18.8 it/s | `s3gen`: 900〜1,008 ms | `wm`: 55〜76 ms | VRAM alloc **3,458 MB** / resv **3,754 MB**
  - **旧 `bf16_autocast`**: 平均 **6,417 ms** | `t3`: 15.0〜15.9 it/s | `s3gen`: 970〜1,069 ms | `wm`: 33〜82 ms | VRAM alloc **3,453 MB** / resv **4,730 MB**
  - 全発話 `rms=0.0708`, `peak=0.33〜0.93`（無音・クリップなし）。VRAM 約 1.0〜1.9 GB 削減と高速性を両立する `bf16_weights` を稼働モードとして設定完了（Pascal 等/CPU は自動で `fp32` へフォールバック）。

## 2026-12-30 22:48 JST — VoiceClone `cu124-v1.0.3` 実機ベンチマーク & Claude Opus 5.5 クロスレビュー
- **実装・公開内容**（コミット `f5de0b4` / GitHub Actions `52756979886` 全ジョブ成功 / イメージ `madpiero/ttsbot-voice-clone:cu124-v1.0.3`）:
  - `worker/voice_clone_engine/server.py`: `AlignmentStreamAnalyzer` を外した高速 T3 デコードループ（`SDPA` + `StaticCache` + `torch.compile(backend="cudagraphs")`）、S3Gen `n_cfm_timesteps` 調整（既定 `6`）、`TORCH_COMPILE_DISABLE=1` 除去 & AudioSeal `torch.compiler.disable` 保護、`POST /v1/precision` 後方互換拡張。
  - フォールバック既定タグ 4 箇所（`voice_clone_modal_template.py`, `modal_deployer.py`, `agent.py`, `server.py`）を `cu124-v1.0.3` へ統一。
  - サンドボックス 4 スイート **38/38 PASS (skipped=1、残骸ゼロ)**、Master `./scripts/rolling_update.sh` 完了（`/health 200 OK`）、RTX 3090 (`worker_MASTERSOMEN2022`) 展開完了。
- **RTX 3090 実機ベンチマーク結果**（`bf16_weights` / 短文 4 発話）:
  - `legacy_s10`: 平均 **6,082.5 ms** (`t3`: 15.6〜16.8 it/s, `s3gen`: 970〜1,070 ms, tokens: 72/91/88/65, 暴走 0)
  - **`legacy_s6`（本番安全退避・現在稼働中）**: 平均 **4,200.2 ms** (`t3`: 16.7〜18.3 it/s, `s3gen`: **537〜621 ms**, tokens: 66/41/78/66, 暴走 0, `rms=0.0708`, `peak=0.53〜0.70`)
  - `sdpa_s10`: 平均 8,109.8 ms (1/4 暴走 `300 tok`)
  - `cudagraphs_s10/6/5/4`: すべて初回ウォーム 12.5〜20.6s 後に例外で `sdpa` へフォールバック（`cg_compiled=False`）、1〜3/4 発話で 168〜371 tok の長尺暴走発生。`s3gen_steps` 単体は `10→6→5→4` で `1,000ms → 580ms → 550ms → 427ms` と線形短縮を確認。
- **Claude Opus 5.5 読み取り専用クロスレビュー (2 ラウンド / `session_id: 40fa3bca-165b-499b-bda1-94ef37daa6f9`)**:
  - ボード: `scratch/design_voice_clone_speedup_review.md`
  - 重要合意: ① `cudagraphs` は未計測で `sdpa` 単独では `AlignmentStreamAnalyzer` 除去により暴走する ② `legacy_s10→s6` 差 1,882ms のうち S3Gen 削減は約 440ms、残りは非固定シードのトークン数ブレ ③ 真のボトルネックは T3 の 1 ステップ ~55ms（Python/HF 呼び出し・kernel launch 律速） ④ **`server.py:292` / `docker-compose.yml:36` の既定値 `auto` は次回再起動時に暴走経路へ戻るリスクがあり、P0 (`v1.0.4`) で `_resolve_t3_backend` の `auto` を暫定 `legacy` へ修正すべき** ⑤ 次期 `v1.0.5` では teacher forcing 計測 → `AttentionInterface` 経由の軽量アライメント監視 + 自前 `torch.cuda.CUDAGraph()` 化を推奨（フレーズキャッシュは `src/tts/manager.py:2429-2445` に既存実装ありで撤回済み）。
- **ステータス**: RTX 3090 本番は `bf16_weights` + `legacy` + `s3gen_steps=6` で安定稼働中。`v1.0.4`（P0 修正）・`v1.0.5`（P1/P2）の実装可否はユーザー判断待ち。

## 2026-12-30 23:43 JST — VoiceClone `cu124-v1.0.4` (P0安全化) & `cu124-v1.0.5` (自前Llama+手動CUDAGraph) 大幅高速化達成
- **1. `cu124-v1.0.4` (`c851598` / Run `52764688413` success)**:
  - P0 安全化（`_resolve_t3_backend` の `auto → legacy` 暫定固定、`server.py` / `docker-compose*.yml` 既定 `legacy`、`t3_be` 実態修正、`last_t3_fallback` サニタイズ、`text_tok`/`audio_dur` 追加）。
  - P1-1 診断・計測（認証付き `GET /v1/diagnostics`, `POST /v1/bench_step`）追加。
  - RTX 3090 実測（`transformers==5.2.0`, `torch==2.6.0+cu124`）: `legacy_dynamic` `56.2ms/step` (17.8 it/s, prefill 172.6ms)、`sdpa_static` `52.0ms/step` (19.2 it/s, prefill 72.7ms) → Python/HF 呼び出し律速を実証。
- **2. `cu124-v1.0.5` (`0f6446f` / Run `52768889813` success / サンドボックス 39/39 PASS)**:
  - 自前 30 層 Llama デコーダ (`_CustomLlamaT3Runner`) + 3 ヘッド軽量アライメント監視 (`_LightweightAlignmentGuard`: 本家同一 `(12,15),(13,11),(9,2)`) + 手動 `torch.cuda.CUDAGraph()`（1 段階 512 固定長キャッシュ、全 GPU 操作を専用単一スレッド executor に集約、`torch.no_grad()` 統一、重み移動・dtype 変更時に自動破棄）。
  - `Dockerfile`: `VOICE_CLONE_IMAGE_TAG` を `ARG` 化して `COPY server.py` 直後へ移動（次回以降の CI ビルド高速化）。
- **RTX 3090 実機検証結果 (`bf16_weights` / `s3gen_steps=6`)**:
  - **teacher forcing & parity** (`steps=30`, `prefill_len=180`):
    - `legacy`: `57.046ms/step` (**17.5 it/s**), prefill `86.18ms`, VRAM `2,485 / 3,252 MB`
    - `fast_eager`: `44.467ms/step` (22.5 it/s), prefill `48.59ms`, parity `max_abs_diff = 0.0625`
    - **`cudagraph`**: **`7.462ms/step` (134.0 it/s / 7.6 倍速)**, prefill **`43.92ms`**, capture `393.3ms`, parity **`max_abs_diff = 0.0625`**, VRAM `2,607 / 2,726 MB`
  - **実発話 12 発話比較**:
    - 15 文字以下 11/11 発話: `cudagraph_s6` 平均 **`1,360.8 ms`**（最速 **`1,099 ms`**, **105.2〜121.9 it/s**, 暴走 **0 / 11**） vs `legacy_s6` 平均 `5,252.8 ms`（**約 3.86 倍高速化**）。
    - 18 文字 1 発話 (`text_tok=24`, 実トークン 136): `_compute_max_new_tokens` (`476`) により `60+476 > 512` 誤判定で安全に `legacy` へフォールバック（`v1.0.6` で `min(max_new_tokens, 512 - prefill_len)` クリップ修正予定）。
- **本番状態**: RTX 3090 (`worker_MASTERSOMEN2022`) は `cu124-v1.0.5` / `bf16_weights` + **`cudagraph` (`cudagraphs_compiled=true`)** + `s3gen_steps=6` でウォーム稼働中。Master `ttsbot-app-1` `healthy`。`v1.0.5` の `auto` 既定値は安全のため `legacy` 維持中。

## 2026-12-31 01:55 JST — リリース完了実物確認（Irodori-TTS v5 & Chatterbox `cu124-v1.0.6` / `Distributed-TTS-Bot-v2026.12.30.178`）
- **対象コミット・タグ**: `90fe3fb` (`feat(voice-clone): add Irodori-TTS v5 engine and fix the Chatterbox long-text slowdown`), `3120f12` (`test(voice-clone): expect the Irodori image job in the release workflow`), タグ / GitHub Release `Distributed-TTS-Bot-v2026.12.30.178` (Latest) 公開確認済み。
- **GitHub Actions 確認**:
  - Run `52789641605` (`90fe3fb`): `Build & Push VoiceClone Engine Image` (`cu124-v1.0.6`) ✓ 成功、`Build & Push VoiceClone Engine Image (Irodori)` (`irodori-cu128-v1.0.0`) ✓ 成功、CodeQL ✓ 成功。
  - Run `52791686984` (`3120f12`): `Build, Push to Docker Hub & Create GitHub Release` ✓ 成功、CodeQL ✓ 成功。
- **Docker Hub 公開確認済み (`docker manifest inspect`)**:
  - `madpiero/ttsbot:latest` / `madpiero/ttsbot:Distributed-TTS-Bot-v2026.12.30.178` (`sha256:d51307bddb94569bbee8eec0baa8045576646e22104d4ab183cccdcfdf0ad91a`)
  - `madpiero/ttsbot-voice-clone:cu124-v1.0.6`
  - `madpiero/ttsbot-voice-clone:irodori-cu128-v1.0.0`
- **本番状態**:
  - Master `ttsbot-app-1`: `healthy`（`irodori` 対応コード反映済み）。
  - RTX 3090 (`192.168.11.200:50041`): `irodori-cu128-v1.0.0` (`Aratako/Irodori-TTS-v5-Small-MF`, SilentCipher 透かし有効, `warmed_up: true`, `vram_allocated_mb: 2733.2`) で稼働中。
- **対応方針**: 上記リリースおよび本番反映はすでに完了済みのため、重複リリース・本番再起動は未実施とし、運用履歴・外部記憶の同期のみ実施。
