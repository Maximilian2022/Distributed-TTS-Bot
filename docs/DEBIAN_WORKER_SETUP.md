# Debian / Linux Worker セットアップ手順

Debian / Ubuntu などの Linux マシンを、音声合成用の Worker として Master に接続する手順です。設定ファイルの作成と話者モデルの同期は、セットアップスクリプトが行います。

個人の PC をポート開放なしで接続する場合は、[ボランティア Worker](../worker/README.md) を使ってください。

---

## 必要なもの
- Debian / Ubuntu など、`apt` を使うディストリビューション
- Master の WebUI に入れる管理者権限（接続用トークンの取得に使います）
- GPU を使う場合は、NVIDIA ドライバーと NVIDIA Container Toolkit

Docker と必要なパッケージ（`curl`・`git`・`rsync`・`tar`）がない場合は、セットアップスクリプトがインストールします。

---

## 手順

### 1. セットアップコマンドを取得する
Master の WebUI で「システム統制 → Bot & ノード管理」を開き、Linux 用のコマンドをコピーします。コマンドには接続用のトークンが含まれます。

```bash
# 形式の例（実際は WebUI に表示されたものを使ってください）
curl -sSL "https://<YOUR_DOMAIN>/setup-worker.sh" | sudo bash -s -- --secret "<YOUR_TOKEN>"
```

LAN 内で直接つなぐ場合の URL は `http://<MASTER_IP>:8088` です。

### 2. Worker にするマシンで実行する
スクリプトは次の処理を行います。

1. 作業フォルダ `~/ttsbot-worker` の作成（`sudo` で実行した場合は root のホーム）
2. CPU・メモリ・GPU の検出と、それに合わせた設定ファイルの作成
3. Worker Agent（`ttsworker-agent`）の起動と、Master への登録
4. 話者モデルの同期（同期済みのモデルは省略）
5. VOICEVOX・SHAREVOX・COEIROINK のコンテナの準備と起動

初回はイメージとモデルの取得があるため、回線の速度に応じて時間がかかります。

### 3. 接続を確認する
```bash
docker ps
docker logs --tail 50 -f ttsworker-agent
```

`ttsworker-agent`・`ttsworker-voicevox`・`ttsworker-sharevox`・`ttsworker-coeiroink` が表示され、WebUI の「Bot & ノード管理」にノードが現れれば完了です。

エンジンのコンテナは、15 分間使われないと停止し、次のリクエストで起動します。停止していても異常ではありません。待機時間は WebUI のノード設定で変更できます。

---

## リソースの割り当て
ほかの用途と共用することを想定し、マシンの性能に応じて上限を設定します。

| 項目 | 割り当て |
| :--- | :--- |
| CPU（GPU なしの場合） | 全コアの半分まで |
| メモリ | 全体の半分を 3 つのエンジンで分ける（VOICEVOX 35%・SHAREVOX 30%・COEIROINK 35%） |
| 推論スレッド | 割り当てたコア数と同じ |
| Worker Agent | CPU 0.5 コアまで |

GPU がある場合は、GPU 版のエンジンを使います。COEIROINK は、GPU の世代とドライバーに応じて 2.15.1（CUDA 12.8）または 2025.4.1（CUDA 11.8）を選びます。

---

## ポート
Master と同じ LAN にある場合、Master から次のポートへ接続します。ファイアウォールで制限しているときは、LAN 内からの接続を許可してください。

| ポート | 用途 |
| :--- | :--- |
| 50030 | Worker Agent |
| 50021 / 50025 / 50031 | VOICEVOX / SHAREVOX / COEIROINK |
| 50041 | ボイスクローンエンジン（追加した場合） |
| 8833 | Hayamimi Live（追加した場合） |

---

## 更新とログ
- Worker Agent は Master の更新に合わせて自動で更新されます。
- 各 Worker のログは、WebUI の「システム監視 & ログ」で確認できます。
- Master 上のコマンドで確認する場合は、対象を `IP:ポート:名前` の形式で指定します。

  ```bash
  ./scripts/check_workers.sh "192.168.1.50:50030:Debian Worker"
  ```
