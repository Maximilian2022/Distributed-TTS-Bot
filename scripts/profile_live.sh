#!/usr/bin/env bash
# ==============================================================================
# 稼働中の Bot (Master) を Python 3.15 標準のサンプリングプロファイラ
# (profiling.sampling / Tachyon) で外部から計測する。
#
# - 対象コンテナには SYS_PTRACE を付与しない。PID 名前空間を共有する一時サイドカー
#   コンテナ (計測終了で自動削除) だけに SYS_PTRACE を与えて attach する
# - 対象プロセスのコード変更・再起動は不要。外部からメモリを読むだけなので低オーバーヘッド
# - プロファイラと対象は同じ Python バージョンである必要があるため、既定で対象と同じイメージを使う
#
# 使い方:
#   scripts/profile_live.sh dump               現在の全スレッド・全 asyncio タスクのスタックを表示 (ハング調査)
#   scripts/profile_live.sh top [秒]           指定秒数 (既定 30) サンプリングし、関数別の集計を表示
#   scripts/profile_live.sh cpu [秒]           CPU を実際に使っている箇所のみを集計 (--mode cpu)
#   scripts/profile_live.sh flamegraph [秒]    フレームグラフ HTML を logs/profile/ に出力
#   scripts/profile_live.sh live               top 風のインタラクティブ表示 (q で終了)
#
# 環境変数:
#   PROFILE_CONTAINER  対象コンテナ名 (既定: ttsbot-app-1)
#   PROFILE_MATCH      対象プロセスのコマンドライン部分一致 (既定: src.main)
#   PROFILE_IMAGE      サイドカーのイメージ (既定: 対象コンテナと同じイメージ)
#   PROFILE_OUT_DIR    flamegraph の出力先 (既定: <repo>/logs/profile)
# ==============================================================================
set -euo pipefail

MODE="${1:-top}"
DURATION="${2:-30}"
CONTAINER="${PROFILE_CONTAINER:-ttsbot-app-1}"
MATCH="${PROFILE_MATCH:-src.main}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
OUT_DIR="${PROFILE_OUT_DIR:-${REPO_DIR}/logs/profile}"

if ! [[ "$DURATION" =~ ^[0-9]+$ ]]; then
  echo "❌ 秒数は整数で指定してください: ${DURATION}" >&2
  exit 1
fi

if ! docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null | grep -q true; then
  echo "❌ コンテナ ${CONTAINER} が稼働していません。" >&2
  exit 1
fi
IMAGE="${PROFILE_IMAGE:-$(docker inspect -f '{{.Config.Image}}' "$CONTAINER")}"

# 対象コンテナの PID 名前空間内での Python プロセス ID を特定 (pgrep の無い slim イメージでも動くよう /proc を走査)
PID="$(docker exec -e MATCH="$MATCH" "$CONTAINER" sh -c '
  for d in /proc/[0-9]*; do
    c=$(tr "\0" " " < "$d/cmdline" 2>/dev/null) || continue
    case "$c" in
      python*"$MATCH"*) echo "${d#/proc/}"; exit 0 ;;
    esac
  done' || true)"
if [ -z "$PID" ]; then
  echo "❌ ${CONTAINER} 内に '${MATCH}' を含む Python プロセスが見つかりません。" >&2
  exit 1
fi

SIDECAR=(docker run --rm --pid="container:${CONTAINER}" --cap-add SYS_PTRACE --network none)
PROFILER=(python -m profiling.sampling)

echo "🔬 ${CONTAINER} (PID ${PID}) を計測します [mode=${MODE}]"
case "$MODE" in
  dump)
    echo "── スレッド ──"
    "${SIDECAR[@]}" "$IMAGE" "${PROFILER[@]}" dump -a "$PID"
    echo "── asyncio タスク ──"
    "${SIDECAR[@]}" "$IMAGE" "${PROFILER[@]}" dump --async-aware --async-mode all "$PID"
    ;;
  top)
    "${SIDECAR[@]}" "$IMAGE" "${PROFILER[@]}" attach -a -d "$DURATION" --sort tottime -l 40 "$PID"
    ;;
  cpu)
    "${SIDECAR[@]}" "$IMAGE" "${PROFILER[@]}" attach -a --mode cpu -d "$DURATION" --sort tottime -l 40 "$PID"
    ;;
  flamegraph)
    mkdir -p "$OUT_DIR"
    OUT_NAME="flamegraph-$(date +%Y%m%d_%H%M%S).html"
    "${SIDECAR[@]}" -v "${OUT_DIR}:/out" "$IMAGE" \
      "${PROFILER[@]}" attach -a -d "$DURATION" --flamegraph -o "/out/${OUT_NAME}" "$PID"
    echo "✅ 出力: ${OUT_DIR}/${OUT_NAME}"
    ;;
  live)
    docker run --rm -it --pid="container:${CONTAINER}" --cap-add SYS_PTRACE --network none \
      "$IMAGE" "${PROFILER[@]}" attach --live -a "$PID"
    ;;
  *)
    sed -n '2,25p' "$0"
    exit 1
    ;;
esac
