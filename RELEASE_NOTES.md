## 🚀 アップデート内容 (Master / Worker Agent v3.15.14 / Manifest 2026.12.28.3)

### 🔊 Worker エンジンの刷新（SHAREVOX `ubuntu:24.04` 化 / COEIROINK `v.2.15.1` GPU 世代・ドライバ自動分岐）
- **SHAREVOX の `ubuntu:24.04` 移行:** CPU ランタイムおよび GPU ビルダーステージを `ubuntu:24.04` へ更新しました（GPU 最終ランタイムは公式 CUDA イメージを維持しています）。
- **COEIROINK `v.2.15.1` への更新と GPU 世代・ドライバ自動分岐:** GPU の Compute Capability (`>= 7.5`) および NVIDIA ドライバ (`>= 570.0`) を自動判定します。
  - **対応 GPU (`modern`):** `v.2.15.1`（PyTorch 2.10 + CUDA 12.8 + cuDNN 9 ランタイム / `ubuntu:24.04`）を使用します。不足共有ライブラリ（`libcusparseLt.so.0` / `libcupti.so.12` / `libnvshmem_host.so.3` / `libtbb.so.12`）と `libnccl2` (`2.28.9-1+cuda12.9`) も自動で導入・登録します。
  - **旧世代 GPU・旧ドライバ (`legacy`):** Pascal 世代などの非対応 GPU やドライバ未満の環境では `v.2025.4.1`（CUDA 11.8 / `ubuntu:22.04`）を安全に維持します。
  - **CPU 環境 (`cpu`):** `v.2.15.1`（`ubuntu:24.04`）へ更新します。
- **PyInstaller 6 両対応と安全な後片付け:** 新旧ディレクトリ構造（`_internal/torch/lib`）のどちらでもライブラリを解決できるようにし、再構成時のビルドタイムアウトを延長（600秒 → 1200秒）しました。新しいエンジンの起動を確認できた後、置き換え前の旧 SHAREVOX / COEIROINK イメージだけを安全に削除します（強制削除や prune は行いません）。
- **既存 Worker の 2 段階自動更新:** 各 Worker は `Agent v3.15.14` へ更新された後、`Manifest 2026.12.28.3` の構成再適用へ自動で進みます。手動セットアップスクリプト（`setup-worker.sh` / `setup-worker.ps1`）も同じ仕様に揃えました。

### 🧠 Mecari 読み解析エンジンの最新化 (`20261227`)
- `google/mecari`（`b5e9c94`）および最新モデル（`models-20261226`）へ更新しました（`madpiero/ttsbot-mecari:20261227`）。
- ロード時の最大 RSS を約 37% 削減しました（94.5MB → 59.2MB）。

### 📦 依存パッケージ最新化と Deprecation / ビルド警告の解消
- **依存パッケージ更新:** `janome>=0.6.0`、`edge-tts>=7.4.3`、`azure-cognitiveservices-speech>=1.53.2`、`PyYAML>=6.0.5`、`cryptography>=51.0.1` へ更新しました（`PyNaCl` は `discord.py 2.7.1` の制約のため `1.5.0` を維持）。
- **非推奨 API / 警告の解消:**
  - `src/web/static/agent.py` に `aiohttp.web.AppKey` を導入しました。
  - テストコードの非推奨デコレータ `@unittest_run_loop` を 49 箇所削除しました。
  - `Dockerfile` の `FromPlatformFlagConstDisallowed` 警告を解消しました。
  - `.github/workflows/build-mecari.yml` の `docker/login-action` を `v4` へ更新しました。
