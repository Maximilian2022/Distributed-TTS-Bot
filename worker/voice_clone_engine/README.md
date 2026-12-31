# TTSBot Voice Clone Engine

マイボイスクローンとカスタム音声の推論エンジンです。通常は、WebUI の「システム統制 → ボイスクローン」からデプロイします。GPU に合うイメージの選択、共有鍵の設定、Master への登録は自動で行われます。機能の仕様は [MANUAL.md の 3.8](../../MANUAL.md#38-マイボイスクローン) を参照してください。

| イメージ | モデル | 対象 | 定義 |
| --- | --- | --- | --- |
| `irodori-cu128-v*` / `irodori-cu126-v*` / `irodori-cpu-v*` | Irodori-TTS v5 Small MF (MIT) + SilentCipher | RTX 30 世代以降 / GTX 10・RTX 20 世代（いずれも VRAM 6 GB 以上） / GPU のない Worker（実験） | `Dockerfile.irodori` / `irodori_backend.py` / `VERSION_IRODORI` |
| `cu124-v*` | Chatterbox Multilingual (MIT) + AudioSeal | 上記以外の GPU・Modal | `Dockerfile` / `server.py` / `VERSION` |

`server.py` は両イメージ共通の HTTP サーバーで、`VOICE_CLONE_MODEL` でモデルを切り替えます。変更した場合は両方の VERSION を上げてください。
Irodori の 3 種類のイメージは、`Dockerfile.irodori` のビルド引数 `IRODORI_VARIANT`（`cu128` / `cu126` / `cpu`）で作り分けます。CUDA 12.8 版の PyTorch は GTX 10 世代に対応しないため、`cu126` を分けています。
Irodori では `IRODORI_AUTOTUNE=off` と軽量デコーダーが必須です。外すと、新しい長さの文のたびに数秒止まります。

以下は Chatterbox イメージの説明です。

- **採用モデル**: Chatterbox Multilingual (`chatterbox-tts==0.1.7`, MIT / 重みリビジョン `5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18`)
- **ライセンス**: `pykakasi` (GPL-3.0) と `spacy-pkuseg` はイメージに含めません（ビルド時に、含まれていないことを検証します）。テキスト前処理は Master 側（`TextCleaner` + `SudachiPy` + `NFKD`）で実施。
- **電子透かし**: 全出力へ **AudioSeal (CPU, `TORCH_COMPILE_DISABLE=1`)** を強制付与し、24kHz / 16-bit mono / -23 LUFS 相当正規化 WAV を返却。
- **プライバシー**: 参照音声はメモリ上の一時ファイル（`/dev/shm`）で処理し、合成後に削除します。ディスクには保存しません。

## 手動で起動する場合
WebUI を使わずに、GPU のあるホストで直接起動する手順です。

```bash
cd worker/voice_clone_engine
VOICE_CLONE_ENGINE_SECRET="<shared-secret>" docker compose up -d --build
```

## Master 側 `.env` 設定
```env
VOICE_CLONE_DATA_KEY="<64桁hex または 32文字以上のランダム鍵>"
VOICE_CLONE_ENGINE_URL="http://<ENGINE_HOST>:50041"
VOICE_CLONE_ENGINE_SECRET="<shared-secret>"
VOICE_CLONE_TIMEOUT_SECONDS=60
```
- `VOICE_CLONE_DATA_KEY` は DB に保存されません。`.env` で管理するか、WebUI の初期設定で `data/voice_clone/.master.kek` に作成します。どちらもない場合、機能は無効になります。
- 鍵を失うと、登録済みの声は復元できません。別の場所にも保管してください。
