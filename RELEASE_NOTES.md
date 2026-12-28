## 🚀 アップデート内容 (Distributed-TTS-Bot-v2026.12.28.156 / Modal サーバーレス GPU 統合)

### ☁️ Modal サーバーレス GPU の本格統合（Stage 1〜3 + 公式 Billing ハイブリッド集計）
- **エンジン選択式相乗りコンテナ:** 既定で **VOICEVOX (`0.26.2`) + COEIROINK (`v.2.15.1` CUDA 12.8)** を 1 つの T4/L4/A10G コンテナに相乗りさせ、オプションとして **SHAREVOX (`0.2.1`)** の ON/OFF を新規登録時および登録済みカード上の編集パネルから切り替えられます。
- **超低遅延・完全互換パイプライン:** 1 往復統合 `/tts` エンドポイント + `wav_gzip` (`compresslevel=1`, `asyncio.to_thread` 展開) + Keep-Alive 接続再利用、Mecari 事前計算クエリ（`precomputed_query` / `prosodyDetail`）透過、GPU Memory Snapshot（`enable_gpu_snapshot=True`、`gosu` 不使用）および `.entrypoint([])` に対応しました。
- **マルチアカウント & ボランティア Modal 対応:** `modal_workers` テーブルで複数登録に対応。API / Proxy トークンは AES-256-GCM で暗号化保存し、画面・ログ・API レスポンスに平文を出さずマスク表示のみを行います。
- **スマートルーティング & パッキング割り当て:** 自宅 GPU 空き時は `burst_only` Modal を起動せず \$0 を維持し、満杯／停止時は自宅 CPU より Modal を優先。複数 Modal 間はウォーム中ノードの枠を使い切ってから次ノードへリレーするパッキング割り当てを行います（`scale_to_zero=True` のため定期ヘルスチェック誤隔離対象外）。`primary_gpu` モードでは VC 入室時の非同期 `/ping` ウォームアップにも対応します。
- **月額予算オートブレーカー（既定 \$28.0）& 30 分ごとの公式 Billing ハイブリッド同期:**
  - Modal 公式 `modal billing summary --json` で実消費額・実請求額・無料クレジット適用額を **30 分ごと（＋手動「💳 残高同期」ボタン）** に同期。
  - 同期と同期の間の推論分のみ Bot 側でリアルタイム加算（ラグ保護・20 分無推論時 `idle_reset`）し、上限到達時は即座にプール切り離し＋アプリ停止＋通知を実施（翌月 1 日 UTC 0:00 自動復帰 ON/OFF 可）。
- **COEIROINK モデル差分同期 & 自動デプロイ安全性:**
  - `modal.Volume`（1 TiB/月 無料）へ差分同期（全モデル同期 / 頻用・ピン留めのみ軽量同期）。`volume ls --json` の小文字 `"filename"` キー判定・`metas.json`/`model` 確認スキップ・`--force` 修復・1 モデル完了ごとの逐次 DB 保存で中断再開に対応。
  - サブプロセスを一時 `HOME` + `MODAL_TOKEN_ID`/`MODAL_TOKEN_SECRET` 環境変数のみで完全隔離し（`shell=False`、`~/.modal.toml` 非参照）、ログ内の `ak-`/`as-`/`wk-`/`ws-` を自動マスク。
  - `modal deploy` 時の Rich 出力 80 桁切り詰め対策として `COLUMNS=400` を付与し、URL 未検出時は Modal SDK（`Cls.from_name(...).api.get_web_url()`）で完全な `.modal.run` URL をフォールバック取得します。

### 🖥️ WebUI 管理画面 & セキュリティ強化
- **ボランティア参加タブ:** Modal サーバーレス GPU 登録フォーム、接続テスト、ワーカーカード一覧（公式実額メーター、残高同期、デプロイ、モデル同期、停止、インライン 2 段階完全撤去、折りたたみ設定編集パネル）を追加。
- **Bot & ノード管理タブ:** 管理者向けの全ユーザー統合監視カードを追加。
- **セキュリティ:** `/api/modal/workers*` 全 9 エンドポイントにログイン認証＋所有者／管理者 RBAC を実装、WAN CSRF 検証対象メソッドへ `PATCH` を追加。新規 Modal 管理 JS は DOM API のみ（`innerHTML` / `alert` / `confirm` 不使用）で実装。

### 📦 依存パッケージ
- `requirements.txt` に `modal>=1.7.0` を追加（Python 3.15 でビルド・動作確認済み、`modal 1.7.1`）。
