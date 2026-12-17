## 🚀 アップデート内容 (Master / Worker Agent v3.15.11)

### 🔊 Worker の VOICEVOX ENGINE を 0.23.0 → 0.26.2 に更新
Worker が使う VOICEVOX ENGINE の Docker タグ (`cpu/nvidia-ubuntu20.04-latest`) は、公式側で 2025 年 5 月 (0.23.0) を最後に更新が止まっており、それ以降の新キャラクターや修正が入っていませんでした。

- **版の固定:** イメージを `voicevox/voicevox_engine:cpu-0.26.2` / `nvidia-0.26.2` に固定しました。今後は `src/web/server.py` の `VOICEVOX_ENGINE_VERSION` を変更し、マニフェストの版を上げるだけで、全 Worker が 1 台ずつ自動で再構成されます。
- **新キャラクター:** 11 キャラクター・29 スタイルが追加されます。既存の 99 スタイルは ID・名前とも変わりません。
- **GPU Worker の高速化:** これまでの Compose 設定は起動コマンドを上書きしており、GPU を割り当てた Worker でも VOICEVOX が CPU で合成していました。新しい設定ではイメージ既定の GPU 利用が有効になり、GPU Worker での合成時間が 5〜10 倍短くなります (計測例: 約 1.5 秒 → 約 0.17 秒)。VRAM の追加使用量は約 0.7GB です。CPU Worker の速度は従来と同等です。
- **旧イメージの片付け:** 再構成後に新しい VOICEVOX の起動を確認できたら、更新前の VOICEVOX イメージだけを削除します (GPU 版は 10GB 超)。強制削除や prune は行わず、利用者が差し替えたイメージには触れません。
- **段階更新:** 片付け処理を持つ Agent v3.15.11 を先に配り、その Agent で構成を再適用します。各 Worker は「Agent 更新 → 構成再適用」の順に自動で進みます。
- **手動セットアップ:** `setup-worker.sh` / `setup-worker.ps1` も同じイメージと起動設定に揃えました。
- **SHAREVOX / COEIROINK:** SHAREVOX は 2023 年の 0.2.1 が最新のため据え置き、COEIROINK も現行版のままです。

### 🛠️ Worker 自動更新の修正
- **トンネル経由の Worker でも構成更新できるように:** Agent がマニフェスト (`/api/worker/manifest`) を取得するとき Worker トークンを付けていなかったため、Cloudflare Tunnel など WAN 経由で接続している Worker では 403 となり、構成の更新に失敗していました。
- **接続経路が変わっても更新が途切れないように:** Master は自動更新中の Worker を接続元 IP で識別していたため、Agent の再起動で LAN 直結 ↔ トンネル経由が切り替わると、更新中のノードを見失って次の段階へ進めず、タイムアウトまで待っていました。ノードに登録されたホストで識別するようにしました (ドレインの判定とも一致します)。
