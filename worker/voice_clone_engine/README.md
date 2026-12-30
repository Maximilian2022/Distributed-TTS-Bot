# TTSBot Voice Clone Engine

| イメージ | モデル | 対象 | 定義 |
| --- | --- | --- | --- |
| `irodori-cu128-v*` | Irodori-TTS v5 Small MF (MIT) + SilentCipher | RTX 30 世代以降・VRAM 8 GB 以上 | `Dockerfile.irodori` / `irodori_backend.py` / `VERSION_IRODORI` |
| `cu124-v*` | Chatterbox Multilingual (MIT) + AudioSeal | 上記以外の GPU・CPU 実験モード・Modal | `Dockerfile` / `server.py` / `VERSION` |

`server.py` は両イメージ共通の HTTP サーバーで、`VOICE_CLONE_MODEL` でモデルを切り替えます。変更した場合は両方の VERSION を上げてください。
Irodori では `IRODORI_AUTOTUNE=off` と軽量デコーダーが必須です。外すと、新しい長さの文のたびに数秒止まります。

以下は Chatterbox イメージの説明です。

- **採用モデル**: Chatterbox Multilingual (`chatterbox-tts==0.1.7`, MIT / 重みリビジョン `5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18`)
- **ライセンス純度**: `pykakasi` (GPL-3.0) および `spacy-pkuseg` はインストール後アンインストール＆ビルド時検証で完全排除。テキスト前処理は Master 側（`TextCleaner` + `SudachiPy` + `NFKD`）で実施。
- **電子透かし**: 全出力へ **AudioSeal (CPU, `TORCH_COMPILE_DISABLE=1`)** を強制付与し、24kHz / 16-bit mono / -23 LUFS 相当正規化 WAV を返却。
- **プライバシー**: 参照音声は Base64 受信後 `/dev/shm` 一時ファイルでのみ処理し、`finally` で即時破棄（ディスク永続化ゼロ）。

## 起動手順 (RTX 3090 ホスト)
```bash
# docker-compose ではなく docker compose を使用
cd worker/voice_clone_engine
VOICE_CLONE_ENGINE_SECRET="<shared-secret>" docker compose up -d --build
```

## Master 側 `.env` 設定
```env
VOICE_CLONE_DATA_KEY="<64桁hex または 32文字以上のランダム鍵>"
VOICE_CLONE_ENGINE_URL="http://192.168.11.200:50041"
VOICE_CLONE_ENGINE_SECRET="<shared-secret>"
VOICE_CLONE_TIMEOUT_SECONDS=60
```
- `VOICE_CLONE_DATA_KEY` は **DB に保存せず `.env` のみで管理**してください。未設定の場合は安全のため機能全体が無効になります。
