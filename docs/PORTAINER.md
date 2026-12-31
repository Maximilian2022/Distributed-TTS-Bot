# Portainer によるデプロイ・運用ガイド

Docker 管理ツール [Portainer](https://www.portainer.io/) を使って、Distributed-TTS-Bot の Master を起動・更新する手順です。Docker Hub の公開イメージ（`madpiero/ttsbot:latest`）を使うため、`git clone` やビルドは必要ありません。

---

## 1. Master のデプロイ

### ステップ 1: Stack を作成する
1. Portainer の左メニューから **Stacks** を開き、**+ Add stack** をクリックします。
2. **Name** に `ttsbot` と入力します。
3. **Web editor** に、リポジトリの [portainer-stack.yml](../portainer-stack.yml) の内容を貼り付けます。

### ステップ 2: 環境変数を設定する
**Environment variables** で、次の項目を追加します。

| 名前 | 内容 | 必要性 |
| :--- | :--- | :--- |
| `ADMIN_PASSWORD` | WebUI の管理者パスワード | 必須（未設定では管理者パスワードでログインできません） |
| `DISCORD_TOKEN` | Discord Bot のトークン | 任意（WebUI から後で登録できます） |
| `WEB_BASE_URL` | 外部公開 URL（例: `https://ttsbot.example.com`） | LAN 外から使う場合 |
| `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET` / `DISCORD_REDIRECT_URI` | Discord ログインの設定 | メンバーに WebUI を使ってもらう場合（`DISCORD_REDIRECT_URI` を省略すると、`WEB_BASE_URL` に `/callback` を付けた URL になります） |
| `CLOUDFLARE_TUNNEL_TOKEN` | Cloudflare Tunnel のトークン | 外部公開に使う場合 |
| `TTSBOT_HA_SECRET` | HA の共有鍵（推測されにくい文字列） | 冗長化する場合 |
| `HOST_WEB_PORT` | ホスト側のポート（既定 `8088`） | 任意 |

> 以前のテンプレートでは Bot トークンの変数名が `DISCORD_BOT_TOKEN` で、設定しても Bot に反映されませんでした。現在のテンプレートでは `DISCORD_TOKEN` を使います。すでに `DISCORD_BOT_TOKEN` を設定している場合は、そのままでも反映されます。

Cloudflare Tunnel を使わない場合は、Stack 定義から `tunnel` サービスを削除してください。トークンがないと起動に失敗し、再起動を繰り返します。

### ステップ 3: 起動する
**Deploy the stack** をクリックします。イメージの取得が終わるとコンテナが起動します。ブラウザで `http://<サーバーの IP アドレス>:8088` を開き、`ADMIN_PASSWORD` でログインしてください。

---

## 2. Slave（待機系）について
Slave は、WebUI の「システム統制 → Bot & ノード管理」に表示されるコマンドで追加してください。Portainer の Stack だけで Slave を作る方法は、次の理由で推奨していません。

- Master に障害が起きたときに起動する本体のコンテナを、あらかじめ停止状態で作成しておく必要があります。セットアップスクリプトはこの準備も行います。
- 同期したコードとイメージの自動更新は、作業フォルダに Compose ファイルがある構成を前提としています。

作成後のコンテナは、Portainer の **Containers** で状態やログを確認できます。`ttsbot-slave-watchdog` が稼働し、`ttsbot-app` が停止しているのが、待機中の正常な状態です。

昇格までの時間は Priority で変わります。目安は、1 番目が約 90 秒、2 番目が約 3 分、3 番目が約 5 分です。詳しくは [MANUAL.md の 3.6](../MANUAL.md#36-高可用性-ha-冗長化仕様) を参照してください。

---

## 3. 更新
1. **Stacks** から `ttsbot` を開き、**Editor** タブを選びます。
2. **Update the stack** をクリックします。
3. **Re-pull image and redeploy** を ON にして、**Update** をクリックします。

コンテナを作り直すため、Bot の再接続が終わるまで読み上げが止まります。`update.sh` と異なり、更新前の自動バックアップと Slave への更新中の通知は行われません。Slave がある構成では、更新による停止が長引くと Slave が昇格することがあります。

テンプレートの内容が変わることもあります。更新のときは、[portainer-stack.yml](../portainer-stack.yml) との差も確認してください。

---

## 4. データの保存とバックアップ

| ボリューム | 内容 | バックアップ |
| :--- | :--- | :--- |
| `ttsbot_data` | データベース・設定・ボイスクローンの音声と鍵 | 必要 |
| `ttsbot_logs` | ログ | 任意 |
| `tts_cache` / `voicevox_cache` | 生成済み音声のキャッシュ | 不要 |
| `coeiroink_models` | COEIROINK の話者モデル | 再取得できない場合は必要 |

実際のボリューム名には、`ttsbot_ttsbot_data` のように Stack 名が付きます。コンテナを作り直しても、ボリュームのデータは残ります。Stack を削除するときに、ボリュームの削除を選ばないよう注意してください。
