## 🚀 アップデート内容 (Master / Worker Agent v3.15.7)

### 🐍 ベースランタイムを Python 3.15 へ刷新（セキュリティ・脆弱性対策）
Master コンテナおよび分散 Worker Agent の実行環境を、最新の **`python:3.15-slim`**（Python 3.15.3 / Debian 13 trixie）へ一括アップデートしました。

- **Master 本体コンテナ (`Dockerfile`):** ベースイメージおよび全依存ライブラリ（`discord.py`, `davey`, `aiohttp`, `cryptography`, `sudachipy`, `zstandard`, `google/mecari` ブリッジ `libmecari_bridge.so` 等）を Python 3.15 系へ移行し、最新セキュリティパッチを取り込みました。
- **Worker Agent 自動追従 (`v3.15.7`):** ハートビート相乗り自動更新により、既存の各クラスタ Worker Agent コンテナも待機中（VC 無人時）に順次 `python:3.15-slim` へ自動再作成されます。新規セットアップスクリプト (`setup-worker.sh` / `setup-worker.ps1`) も Python 3.15 イメージを既定参照します。

### 🔄 互換性と適用方法
- **後方互換・無停止更新:** Master を更新すると、旧 Python 3.14 環境の Worker Agent も自己更新時に自動で `docker-compose.agent.yml` を `python:3.15-slim` へ書き換えてコンテナを再作成します（音声合成エンジンコンテナ自体の再ビルドは不要）。
