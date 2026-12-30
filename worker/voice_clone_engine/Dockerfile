FROM python:3.11-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    VOICE_CLONE_REQUIRE_CUDA=1 \
    HF_HOME=/var/cache/huggingface

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg libsndfile1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

# 非 root 実行ユーザー
RUN useradd -m -u 10001 -s /bin/bash vcengine \
    && mkdir -p /app /var/cache/huggingface \
    && chown -R vcengine:vcengine /app /var/cache/huggingface

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN python3 -m pip install --upgrade pip \
    && python3 -m pip install --index-url https://download.pytorch.org/whl/cu124 \
        torch==2.6.0 torchaudio==2.6.0 \
    && python3 -m pip install -r /app/requirements.txt \
    # Apache-2.0 純度保護: GPL-3.0 の pykakasi と不要な中国語分割 spacy-pkuseg を完全排除
    && (python3 -m pip uninstall -y pykakasi spacy-pkuseg || true) \
    && python3 -c "import importlib.util; assert importlib.util.find_spec('pykakasi') is None and importlib.util.find_spec('spacy_pkuseg') is None, 'Forbidden GPL/unwanted package detected'; import torch, torchaudio, soundfile, chatterbox, audioseal; from chatterbox.mtl_tts import ChatterboxMultilingualTTS; print('Chatterbox & AudioSeal import smoke test OK')"

COPY server.py /app/server.py
RUN chown -R vcengine:vcengine /app

ARG VOICE_CLONE_IMAGE_TAG=cu124-v1.0.6
ENV VOICE_CLONE_IMAGE_TAG=${VOICE_CLONE_IMAGE_TAG}

USER vcengine
EXPOSE 50041

HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:50041/health', timeout=4).status == 200 else 1)"

CMD ["python3", "/app/server.py"]
