## 🚀 アップデート内容 (Master / HA Standby Slave)

### 🐳 HA Standby Slave が Docker イメージ (Python 本体・ライブラリ) にも自動で追従
これまで Slave はソースコードだけを Master から同期しており、Python 本体やライブラリを含む Docker イメージはセットアップ時のまま更新されませんでした。そのため Master を Python 3.15 に更新しても、Slave は古い Python のまま残っていました。

- **イメージの自動更新:** Master と Slave のイメージ構成 (Dockerfile と requirements.txt から計算した「ランタイム指紋」) を比べ、異なる場合は Slave が待機中に最新イメージを取得し、待機用のアプリコンテナと自分自身を新しいイメージで作り直します。
- **安全策:**
  - 更新は Slave が待機中で、Master が正常に稼働しており、計画アップデート中でないときだけ行います。フェイルオーバーで稼働中のアプリには触れません。
  - 取得したイメージの指紋が Master と一致しない場合 (Docker Hub への反映待ちなど) は何も変更せず、30 分後に再試行します。
  - 全 Slave が同時に作り直されないよう、Priority 順に 10 分ずつずらして実施します (Priority 1 は約 5 分後、Priority 2 は約 15 分後)。
  - Windows 版 Docker Desktop など、Compose のパスを特定できない環境では自動更新を行わず、ログで手動更新を案内します。
  - 更新後は、更新前に使っていたイメージだけを削除します (同じホストの他のイメージには触れません)。
- **ダッシュボード:** Master と各 Slave の Python バージョンを表示し、イメージ更新待ちの Slave には「⏳ イメージ更新待ち」を表示します。
- **設定:** Slave の環境変数 `TTSBOT_AUTO_IMAGE_UPDATE=0` で自動更新を無効にできます。新しい `docker-compose.slave.yml` にはこの設定とコード同期の待ち時間 (`TTSBOT_CODE_SYNC_SETTLE_SECONDS`) を追加しました。
