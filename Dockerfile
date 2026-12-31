# ==============================================================================
# TTSBot Multi-stage Dockerfile
# Stage 0: Mecari Artifact (プリビルド済み成果物イメージ参照、ENABLE_MECARI=0 で無効化可)
# Stage 1: Python Builder (Cコンパイラ・ヘッダー等を備えてwheelをビルド)
# Stage 2: Runtime (実行に必要な共有ライブラリとPython成果物のみの最小イメージ)
# ==============================================================================

ARG ENABLE_MECARI=1
ARG MECARI_IMAGE=madpiero/ttsbot-mecari:20261227
ARG MECARI_PLATFORM=linux/amd64

FROM --platform=${MECARI_PLATFORM} ${MECARI_IMAGE} AS mecari-mode-1

FROM python:3.15-slim AS mecari-mode-0
RUN mkdir -p /mecari

FROM mecari-mode-${ENABLE_MECARI} AS mecari-dist

# --- Stage 1: Builder ---
FROM python:3.15-slim AS builder

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# C拡張やビルドに必要な開発パッケージを導入
# (Python ヘッダーは python:*-slim イメージ同梱の /usr/local/include を使うため、Debian の python3-dev は不要)
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libopus-dev \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

COPY requirements.txt requirements-optional.txt ./
# --prefix=/install に一括インストール (コア依存 + オプショナル拡張)
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt -r requirements-optional.txt


# --- BGM・雑音除去プログラム DeepFilterNet (MIT / Apache-2.0、学習済みモデルを内蔵) ---
# カスタム音声とマイボイスの録音に使う (src/utils/denoise.py)
FROM python:3.15-slim AS denoise
ARG TARGETARCH
RUN case "${TARGETARCH:-amd64}" in \
      amd64) f=x86_64-unknown-linux-musl h=70775e251eee44c0f2451a1e833326cf8bcbbe304d3e7cd12851e6fce72ef7da ;; \
      arm64) f=aarch64-unknown-linux-gnu h=14e02a1c0028f3ca0bdf83b62b3336e56ba0556894ef295a95e8573f06557166 ;; \
      *) mkdir -p /out/bin; exit 0 ;; \
    esac; set -e; mkdir -p /out/bin /out/share/licenses/deep-filter; \
    python -c "import sys, urllib.request as u; [u.urlretrieve(a, b) for a, b in zip(sys.argv[1::2], sys.argv[2::2])]" \
      "https://github.com/Rikorose/DeepFilterNet/releases/download/v0.5.6/deep-filter-0.5.6-$f" /out/bin/deep-filter \
      https://raw.githubusercontent.com/Rikorose/DeepFilterNet/v0.5.6/LICENSE-MIT /out/share/licenses/deep-filter/LICENSE-MIT; \
    printf '%s  %s\n' "$h" /out/bin/deep-filter 24e6bb09c928af8d8e56268082f87413247ce36b39dd5d33add2f9893968065e /out/share/licenses/deep-filter/LICENSE-MIT | sha256sum -c -; \
    chmod 755 /out/bin/deep-filter


# --- Stage 2: Runtime ---
FROM python:3.15-slim AS runner
ARG TARGETARCH

# PYTHONDONTWRITEBYTECODE は指定しない: イメージ内で事前コンパイルした .pyc を使い、
# ./src をバインドマウントする構成でも初回起動時に書き出した .pyc を次回以降の起動で再利用する
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    TZ=Asia/Tokyo \
    MECARI_LIB_DIR=/usr/local/lib/mecari \
    MECARI_MODEL_PATH=/usr/local/lib/mecari/mecari_prons_pitch.bin

# ランタイムに必要なパッケージのみをインストール (gcc, python3-dev, libopus-dev等のビルドツールは排除)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libopus0 \
    libatomic1 \
    open-jtalk \
    open-jtalk-mecab-naist-jdic \
    ca-certificates \
    tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# BuilderステージでビルドしたPythonパッケージとMecariネイティブライブラリを転送
COPY --from=builder /install /usr/local
COPY --from=mecari-dist /mecari /usr/local/lib/mecari
COPY --from=denoise /out /usr/local
RUN if [ "${TARGETARCH:-amd64}" != "amd64" ]; then rm -rf /usr/local/lib/mecari/*; fi

WORKDIR /app

# ディレクトリ作成
RUN mkdir -p /app/cache /app/cache_voicevox /app/coeiroink_models /app/data /app/logs /app/src /app/openjtalk_voices /app/scripts /app/worker /app/tools

# アプリケーションコードおよび音声データのコピー (更新頻度の低い資産を先に置いてレイヤーキャッシュ効率を最大化)
COPY config.yaml .
COPY openjtalk_voices/ ./openjtalk_voices/
COPY scripts/ ./scripts/
COPY worker/ ./worker/
COPY tools/ ./tools/
COPY src/ ./src/

# 起動高速化: アプリケーションコードを事前にバイトコードへコンパイル (import 時のコンパイルを省略)
RUN python -m compileall -q -j 0 /app/src /app/scripts /app/worker /app/tools

# ランタイム指紋: Python 本体・ライブラリの構成 (Dockerfile + requirements*.txt) から計算。
# HA Standby Slave は Master と指紋が違うと最新イメージを取得して自分を作り直す (src/utils/runtime_image.py)
COPY Dockerfile requirements.txt requirements-optional.txt /tmp/runtime-fingerprint/
RUN cat /tmp/runtime-fingerprint/Dockerfile /tmp/runtime-fingerprint/requirements.txt /tmp/runtime-fingerprint/requirements-optional.txt | sha256sum | cut -c1-16 > /app/.runtime_fingerprint \
    && rm -rf /tmp/runtime-fingerprint

# ボットの起動
CMD ["python", "-m", "src.main"]
