# TTSBot Volunteer Worker (ボランティア Worker)

お使いの PC の GPU / CPU を、TTSBot の音声合成に提供するためのプログラムです。

---

## 特徴
- **ポート開放は不要**: PC からサーバーへ暗号化された WebSocket (WSS) で接続します。ルーターの設定は変更しません。
- **バイナリ転送**: 生成した音声を、変換せずにバイナリで返します。
- **自動再接続**: 通信が切れたときは、自動で接続し直します。

---

## 前提条件
1. **Python 3.9 以上**
2. **音声合成エンジン (自動用意または既存アプリ)**
   - エンジンがない PC では、ランチャーが VOICEVOX をダウンロードして起動します。
   - 既存アプリをご利用の場合も自動検出されます：
     - VOICEVOX 公式アプリ または Docker (ポート `50021`)
     - COEIROINK 公式アプリ または Docker (ポート `50031` または `50032`)
     - SHAREVOX 公式アプリ または Docker (ポート `50021` または `50025`)

---

## 使い方

### トークンの取得
WebUI の「ボランティア参加」タブで、自分用のトークン（`vt_...`）を発行します。同じ画面に、サーバーの URL とトークンが入った導入コマンドも表示されます。トークンは他の人に渡さないでください。不要になったら、同じ画面で取り消せます。

### 方法 A: 起動ツール

#### Windows の場合:
`run_volunteer.bat` をダブルクリックします。画面で操作する場合は `run_volunteer_gui.ps1` を使います。
初回は、接続先の URL とトークンを入力してください。必要なライブラリ（`aiohttp`）は自動でインストールされます。

```cmd
# 引数を直接渡して起動することも可能です
run_volunteer.bat wss://<あなたのTTSBotドメイン>/api/worker/ws <あなたのトークン> "My-PC"
```

#### Linux / macOS の場合:
```bash
chmod +x run_volunteer.sh
./run_volunteer.sh wss://<あなたのTTSBotドメイン>/api/worker/ws <あなたのトークン> "My-PC"
```

---

### 方法 B: 手動実行

#### 1. 依存ライブラリのインストール
```bash
pip install aiohttp
```

#### 2. 実行
```bash
python volunteer_worker.py \
  --server-url wss://<あなたのTTSBotドメイン>/api/worker/ws \
  --token <あなたのトークン> \
  --name "My-PC"
```

### 主なオプション
| オプション | デフォルト値 | 説明 |
|---|---|---|
| `--server-url` | (必須) | サーバーの WebSocket エンドポイント URL |
| `--token` | `""` | 接続用のトークン |
| `--name` | ホスト名 | ダッシュボードに表示されるノード名 |
| `--capacity` | `2` | 同時に処理する最大タスク数 |
| `--priority` | `50` | 優先度 (数値が小さいほど優先) |
| `--runtime` | `native` | エンジンの実行方法（`native` または `docker`） |
| `--game-priority` | OFF | プロセスの優先度を下げ、ゲームなどへの影響を抑える |
| `--exclusive-guild-id` | なし | 指定した Discord サーバー専用のノードにする |
| `--idle-timeout` | `600` | Docker のエンジンを止めるまでの無通信時間（秒） |
| `--no-auto-exit` | OFF | ネイティブ版エンジンを閉じても終了しない |
| `--voicevox-url`| `http://127.0.0.1:50021` | VOICEVOX の URL |
| `--coeiroink-url`| `http://127.0.0.1:50031` | COEIROINK の URL |
| `--sharevox-url` | `http://127.0.0.1:50025` | SHAREVOX の URL |
