"""
Modal サーバーレス GPU 相乗りアプリテンプレート生成モジュール
- 選択済みエンジン (既定: VOICEVOX + COEIROINK, 任意: SHAREVOX) を 1 つの GPU コンテナへ相乗り
- PoC 実機確認済みの必須ノウハウを厳密反映:
  1. .entrypoint([]) でベースイメージの ENTRYPOINT を必ず解除
  2. GPU Memory Snapshot (snap=True) 互換のため gosu による UID 切替を行わない
  3. COEIROINK v.2.15.1 CUDA 12.8 必須 5 パッケージ (--allow-change-held-packages) + ldconfig
  4. 1 往復統合 /tts + wav_gzip (compresslevel=1, application/octet-stream)
  5. VOICEVOX/SHAREVOX の precomputed_query および COEIROINK の prosodyDetail 完全透過
"""

import json
import re
from typing import Dict, List, Optional, Sequence

VOICEVOX_IMAGE_GPU = "voicevox/voicevox_engine:nvidia-0.26.2"
SHAREVOX_RELEASE_URL = "https://github.com/SHAREVOX/sharevox/releases/download/0.2.1/sharevox-linux-cpu-0.2.1.tar.gz"
SHAREVOX_IMAGE_GPU = "sharevox/sharevox_engine:nvidia-ubuntu20.04-latest"
COEIROINK_BASE_IMAGE = "nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04"
COEIROINK_DIR = "COEIROINK_LINUX_GPU_v.2.15.1"
COEIROINK_URL_GPU = (
    "https://www.dropbox.com/scl/fi/vzzvemgkcw6o02cjb77d4/"
    "COEIROINK_LINUX_GPU_v.2.15.1.zip?rlkey=jqzgn96id57dc1tb6fhc25kw3&st=o1z0n1en&dl=1"
)

_SAFE_MODAL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{2,48}$")
_ALLOWED_ENGINES = ("voicevox", "coeiroink", "sharevox")
_ALLOWED_GPUS = frozenset({"T4", "L4", "A10G"})


def normalize_modal_engines(engines: Optional[Sequence[str]]) -> List[str]:
    """エンジン一覧をホワイトリスト検証・重複排除して返却"""
    if not engines:
        return ["voicevox", "coeiroink"]
    out: List[str] = []
    for raw in engines:
        eng = str(raw or "").strip().lower()
        if eng in _ALLOWED_ENGINES and eng not in out:
            out.append(eng)
    if not out:
        raise ValueError("少なくとも 1 つの有効なエンジン (voicevox / coeiroink / sharevox) を選択してください。")
    return out


def validate_modal_name(name: str, field_label: str = "app_name") -> str:
    """Modal アプリ名・Volume 名を厳格検証"""
    cleaned = str(name or "").strip().lower()
    if not _SAFE_MODAL_NAME_RE.match(cleaned):
        raise ValueError(f"不正な {field_label}: {name!r} (小文字英数字とハイフン 3〜49 文字のみ許可)")
    return cleaned


def _build_dockerfile(engines: List[str]) -> str:
    """選択エンジンを単一 CUDA 12.8 ランタイムに統合するマルチステージ Dockerfile を生成"""
    has_vv = "voicevox" in engines
    has_ci = "coeiroink" in engines
    has_sv = "sharevox" in engines

    stages: List[str] = []
    if has_vv:
        stages.append(f"FROM {VOICEVOX_IMAGE_GPU} AS vv_src")
    if has_sv:
        stages.append(
            "FROM ubuntu:24.04 AS sv_dl\n"
            "ENV DEBIAN_FRONTEND=noninteractive\n"
            "RUN apt-get update && apt-get install -y --no-install-recommends curl tar ca-certificates && rm -rf /var/lib/apt/lists/*\n"
            "WORKDIR /tmp/sv\n"
            f'RUN curl -sL "{SHAREVOX_RELEASE_URL}" | tar -xzf - --strip-components=1\n'
            f"FROM {SHAREVOX_IMAGE_GPU} AS sv_src"
        )

    runtime_lines: List[str] = [
        f"FROM {COEIROINK_BASE_IMAGE}",
        "ENV DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8 LC_ALL=C.UTF-8",
        "RUN apt-get update && apt-get install -y --no-install-recommends \\",
        "    curl unzip ca-certificates libgomp1 libsndfile1 \\",
        "    && rm -rf /var/lib/apt/lists/*",
    ]

    if has_ci:
        runtime_lines.extend([
            "RUN apt-get update && apt-get install -y --no-install-recommends --allow-change-held-packages \\",
            "    libcusparselt0-cuda-12 cuda-cupti-12-8 libnvshmem3-cuda-12 libtbb12 libnccl2=2.28.9-1+cuda12.9 \\",
            "    && echo /usr/lib/x86_64-linux-gnu/libcusparseLt/12 > /etc/ld.so.conf.d/coeiroink-cuda12.conf \\",
            "    && echo /usr/lib/x86_64-linux-gnu/nvshmem/12 >> /etc/ld.so.conf.d/coeiroink-cuda12.conf \\",
            "    && ldconfig \\",
            "    && rm -rf /var/lib/apt/lists/*",
            "WORKDIR /opt/coeiroink",
            f'RUN curl -L -o /tmp/coeiroink.zip "{COEIROINK_URL_GPU}" \\',
            "    && unzip -q /tmp/coeiroink.zip -d /opt/coeiroink \\",
            "    && rm -f /tmp/coeiroink.zip \\",
            f"    && chmod +x /opt/coeiroink/{COEIROINK_DIR}/engine/engine",
        ])

    if has_vv:
        runtime_lines.append("COPY --from=vv_src /opt/voicevox_engine /opt/voicevox_engine")

    if has_sv:
        runtime_lines.extend([
            "COPY --from=sv_src /opt/sharevox_engine /opt/sharevox_engine",
            "COPY --from=sv_src /opt/sharevox_core /opt/sharevox_core",
            "COPY --from=sv_src /opt/onnxruntime /opt/onnxruntime",
            "COPY --from=sv_src /opt/python /opt/python",
            "COPY --from=sv_dl /tmp/sv/model /opt/sharevox_engine/model",
            "COPY --from=sv_dl /tmp/sv/speaker_info /opt/sharevox_engine/speaker_info",
            "RUN mkdir -p /opt/sharevox_engine/library_info",
        ])

    runtime_lines.append("WORKDIR /app")
    return "\n\n".join(stages + ["\n".join(runtime_lines)]) + "\n"


def build_modal_deploy_bundle(
    app_name: str,
    volume_name: str,
    engines: Optional[Sequence[str]] = None,
    gpu_type: str = "T4",
    scaledown_seconds: int = 90,
    max_containers: int = 1,
) -> Dict[str, str]:
    """
    Modal デプロイ用バンドル ({'modal_app.py': ..., 'Dockerfile': ...}) を生成する。
    VOICEVOX 単体構成では高速な from_registry を用い、COEIROINK/SHAREVOX 含む場合は Dockerfile を生成する。
    """
    safe_app = validate_modal_name(app_name, "app_name")
    safe_vol = validate_modal_name(volume_name, "volume_name")
    safe_engines = normalize_modal_engines(engines)
    safe_gpu = str(gpu_type or "T4").upper()
    if safe_gpu not in _ALLOWED_GPUS:
        raise ValueError(f"不正な GPU 種別: {gpu_type!r} (T4 / L4 / A10G のみ許可)")
    safe_scaledown = max(20, min(300, int(scaledown_seconds)))
    safe_max_c = max(1, min(3, int(max_containers)))

    use_dockerfile = ("coeiroink" in safe_engines) or ("sharevox" in safe_engines)
    has_ci = "coeiroink" in safe_engines

    if use_dockerfile:
        image_expr = (
            'modal.Image.from_dockerfile("Dockerfile", add_python="3.12")\n'
            "    .entrypoint([])\n"
            '    .pip_install("fastapi[standard]", "httpx")\n'
            '    .env({"OMP_NUM_THREADS": "2", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})'
        )
    else:
        image_expr = (
            f'modal.Image.from_registry("{VOICEVOX_IMAGE_GPU}", add_python="3.12")\n'
            "    .entrypoint([])\n"
            '    .pip_install("fastapi[standard]", "httpx")\n'
            '    .env({"VV_HOST": "127.0.0.1", "VV_PORT": "50021", "VV_USE_GPU": "1", "OMP_NUM_THREADS": "2"})'
        )

    volume_decl = (
        f'ci_volume = modal.Volume.from_name("{safe_vol}", create_if_missing=True)\n'
        'VOLUMES = {"/mnt/coeiroink_models": ci_volume}\n'
        if has_ci
        else "VOLUMES = {}\n"
    )

    engines_literal = json.dumps(safe_engines)
    app_py = f'''"""Auto-generated by TTSBot ModalDeployer. Do not edit manually."""
import asyncio
import gzip
import os
import subprocess
import time
import urllib.parse
import urllib.request
from pathlib import Path

import modal

APP_NAME = {safe_app!r}
ENABLED_ENGINES = {engines_literal}
GPU_TYPE = {safe_gpu!r}
SCALEDOWN_SECONDS = {safe_scaledown}
MAX_CONTAINERS = {safe_max_c}

VV_BASE = "http://127.0.0.1:50021"
SV_BASE = "http://127.0.0.1:50025"
CI_BASE = "http://127.0.0.1:50032"
CI_DIR = "/opt/coeiroink/{COEIROINK_DIR}"
CI_VOLUME_MOUNT = "/mnt/coeiroink_models"

app = modal.App(APP_NAME)
image = (
    {image_expr}
)
{volume_decl}

def _link_coeiroink_volume_models() -> list[str]:
    linked: list[str] = []
    if "coeiroink" not in ENABLED_ENGINES:
        return linked
    mount_dir = Path(CI_VOLUME_MOUNT)
    target_root = Path(CI_DIR) / "speaker_info"
    if not mount_dir.exists() or not target_root.exists():
        return linked
    for entry in sorted(mount_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        dst = target_root / entry.name
        if dst.exists() or dst.is_symlink():
            linked.append(entry.name)
            continue
        try:
            dst.symlink_to(entry)
            linked.append(entry.name)
        except Exception as e:
            print(f"[COEIROINK] Failed to symlink {{entry.name}}: {{e}}")
    return linked


def _start_voicevox() -> subprocess.Popen:
    env = dict(os.environ)
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", "C.UTF-8")
    log_f = open("/tmp/voicevox.log", "w", encoding="utf-8")
    return subprocess.Popen(
        ["/opt/voicevox_engine/run", "--host", "127.0.0.1", "--port", "50021", "--use_gpu"],
        cwd="/opt/voicevox_engine",
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )


def _start_sharevox() -> subprocess.Popen:
    env = dict(os.environ)
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", "C.UTF-8")
    log_f = open("/tmp/sharevox.log", "w", encoding="utf-8")
    return subprocess.Popen(
        [
            "/opt/python/bin/python3", "./run.py",
            "--use_gpu",
            "--voicelib_dir", "/opt/sharevox_core/",
            "--runtime_dir", "/opt/onnxruntime/lib",
            "--host", "127.0.0.1",
            "--port", "50025",
        ],
        cwd="/opt/sharevox_engine",
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )


def _start_coeiroink() -> subprocess.Popen:
    env = dict(os.environ)
    eng_dir = f"{{CI_DIR}}/engine"
    ld_extra = (
        f"{{eng_dir}}:{{eng_dir}}/_internal:{{eng_dir}}/_internal/torch/lib:"
        f"{{eng_dir}}/torch/lib:/usr/local/cuda/lib64:"
        "/usr/lib/x86_64-linux-gnu/libcusparseLt/12:/usr/lib/x86_64-linux-gnu/nvshmem/12"
    )
    prev_ld = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{{ld_extra}}:{{prev_ld}}" if prev_ld else ld_extra
    log_f = open("/tmp/coeiroink.log", "w", encoding="utf-8")
    return subprocess.Popen(
        [f"{{eng_dir}}/engine"],
        cwd=eng_dir,
        env=env,
        stdout=log_f,
        stderr=subprocess.STDOUT,
    )


def _wait_http(url: str, timeout_s: float = 180.0) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        try:
            with urllib.request.urlopen(url, timeout=2.0) as resp:
                if resp.status == 200:
                    return time.perf_counter() - t0
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Engine health timeout: {{url}} ({{timeout_s}}s)")


def _warmup_vv_like(base_url: str, speaker: int) -> None:
    q = urllib.parse.urlencode({{"text": "テスト", "speaker": speaker}})
    req = urllib.request.Request(f"{{base_url}}/audio_query?{{q}}", method="POST")
    with urllib.request.urlopen(req, timeout=60.0) as resp:
        query_json = resp.read()
    req2 = urllib.request.Request(
        f"{{base_url}}/synthesis?speaker={{speaker}}",
        data=query_json,
        headers={{"Content-Type": "application/json"}},
        method="POST",
    )
    with urllib.request.urlopen(req2, timeout=60.0) as resp:
        wav = resp.read()
    if len(wav) < 100:
        raise RuntimeError(f"Warmup returned empty WAV from {{base_url}}")


def _extract_style_id(voice_name: str, prefix: str, default_id: int) -> int:
    raw = str(voice_name or "")
    if raw.startswith(prefix):
        raw = raw[len(prefix):]
    try:
        return int(raw)
    except (ValueError, TypeError):
        return default_id


def _parse_ci_voice(voice_name: str) -> tuple[str, int]:
    default_uuid = "3c37646f-3881-5374-2a83-149267990abc"
    raw = str(voice_name or "")
    if raw.startswith("ci_"):
        raw = raw[3:]
    if "_" in raw:
        parts = raw.split("_", 1)
        try:
            return parts[0], int(parts[1])
        except ValueError:
            return parts[0], 0
    try:
        return default_uuid, int(raw)
    except ValueError:
        return default_uuid, 0


@app.cls(
    image=image,
    gpu=GPU_TYPE,
    min_containers=0,
    max_containers=MAX_CONTAINERS,
    scaledown_window=SCALEDOWN_SECONDS,
    timeout=300,
    volumes=VOLUMES,
    enable_memory_snapshot=True,
    experimental_options={{"enable_gpu_snapshot": True}},
)
class TTSBotModalNode:
    @modal.enter(snap=True)
    def boot_and_warmup(self):
        self.procs = {{}}
        self.coeiroink_models = _link_coeiroink_volume_models()
        if "voicevox" in ENABLED_ENGINES:
            self.procs["voicevox"] = _start_voicevox()
            _wait_http(f"{{VV_BASE}}/version", 150.0)
            _warmup_vv_like(VV_BASE, 3)
        if "sharevox" in ENABLED_ENGINES:
            self.procs["sharevox"] = _start_sharevox()
            _wait_http(f"{{SV_BASE}}/version", 150.0)
            try:
                _warmup_vv_like(SV_BASE, 14)
            except Exception as e:
                print(f"[SHAREVOX] Warmup skipped: {{e}}")
        if "coeiroink" in ENABLED_ENGINES:
            self.procs["coeiroink"] = _start_coeiroink()
            _wait_http(f"{{CI_BASE}}/docs", 180.0)
        print(f"[Modal] Boot & warmup complete: engines={{ENABLED_ENGINES}}, ci_models={{len(self.coeiroink_models)}}")

    @modal.enter(snap=False)
    def after_restore(self):
        if "voicevox" in ENABLED_ENGINES:
            _wait_http(f"{{VV_BASE}}/version", 30.0)
        if "sharevox" in ENABLED_ENGINES:
            _wait_http(f"{{SV_BASE}}/version", 30.0)
        if "coeiroink" in ENABLED_ENGINES:
            _wait_http(f"{{CI_BASE}}/docs", 45.0)

    @modal.asgi_app(requires_proxy_auth=True)
    def api(self):
        import httpx
        from fastapi import FastAPI, HTTPException, Response
        from pydantic import BaseModel

        web_app = FastAPI()
        client = httpx.AsyncClient(timeout=60.0)

        class TTSRequest(BaseModel):
            engine: str = "voicevox"
            text: str
            voice_name: str = "3"
            pitch: float = 0.0
            speed: float = 1.0
            format: str = "wav_gzip"
            precomputed_query: dict | None = None
            prosody_detail: list | None = None
            pre_phoneme_length: float | None = None
            post_phoneme_length: float | None = None

        @web_app.get("/ping")
        async def ping():
            return {{"ok": True, "engines": ENABLED_ENGINES, "coeiroink_models": self.coeiroink_models}}

        @web_app.post("/tts")
        async def tts(req: TTSRequest):
            eng = str(req.engine or "").strip().lower()
            if eng not in ENABLED_ENGINES:
                raise HTTPException(status_code=404, detail=f"Engine not enabled: {{eng}}")
            if req.format not in ("wav", "wav_gzip"):
                raise HTTPException(status_code=400, detail="format must be wav or wav_gzip")

            t0 = time.perf_counter()
            if eng in ("voicevox", "sharevox"):
                base = VV_BASE if eng == "voicevox" else SV_BASE
                style_id = _extract_style_id(req.voice_name, "vv_" if eng == "voicevox" else "sv_", 3 if eng == "voicevox" else 14)
                if isinstance(req.precomputed_query, dict) and req.precomputed_query.get("accent_phrases"):
                    qdata = dict(req.precomputed_query)
                else:
                    rq = await client.post(f"{{base}}/audio_query", params={{"text": req.text, "speaker": style_id}})
                    if rq.status_code != 200:
                        raise HTTPException(status_code=502, detail=f"{{eng}} audio_query {{rq.status_code}}")
                    qdata = rq.json()
                qdata["speedScale"] = max(0.5, min(2.0, float(req.speed)))
                qdata["pitchScale"] = max(-0.15, min(0.15, float(req.pitch)))
                qdata["outputSamplingRate"] = 24000
                if req.pre_phoneme_length is not None:
                    qdata["prePhonemeLength"] = float(req.pre_phoneme_length)
                if req.post_phoneme_length is not None:
                    qdata["postPhonemeLength"] = float(req.post_phoneme_length)
                rs = await client.post(f"{{base}}/synthesis", params={{"speaker": style_id}}, json=qdata)
                if rs.status_code != 200:
                    raise HTTPException(status_code=502, detail=f"{{eng}} synthesis {{rs.status_code}}")
                wav_bytes = rs.content
            else:
                spk_uuid, style_id = _parse_ci_voice(req.voice_name)
                payload = {{
                    "speakerUuid": spk_uuid,
                    "styleId": style_id,
                    "text": req.text,
                    "speedScale": max(0.5, min(2.0, float(req.speed))),
                    "pitchScale": max(-0.15, min(0.15, float(req.pitch))),
                    "volumeScale": 1.0,
                    "intonationScale": 1.0,
                    "prePhonemeLength": float(req.pre_phoneme_length) if req.pre_phoneme_length is not None else 0.1,
                    "postPhonemeLength": float(req.post_phoneme_length) if req.post_phoneme_length is not None else 0.1,
                    "outputSamplingRate": 24000,
                }}
                if isinstance(req.prosody_detail, list) and req.prosody_detail:
                    payload["prosodyDetail"] = req.prosody_detail
                rs = await client.post(f"{{CI_BASE}}/v1/synthesis", json=payload)
                if rs.status_code != 200:
                    raise HTTPException(status_code=502, detail=f"coeiroink synthesis {{rs.status_code}}")
                wav_bytes = rs.content

            synth_ms = (time.perf_counter() - t0) * 1000.0
            if req.format == "wav_gzip":
                out_bytes = await asyncio.to_thread(gzip.compress, wav_bytes, 1)
                media_type = "application/octet-stream"
                fmt_hdr = "wav_gzip"
            else:
                out_bytes = wav_bytes
                media_type = "audio/wav"
                fmt_hdr = "wav"
            return Response(
                content=out_bytes,
                media_type=media_type,
                headers={{
                    "X-Audio-Format": fmt_hdr,
                    "X-Synth-Ms": f"{{synth_ms:.1f}}",
                    "X-Raw-Bytes": str(len(wav_bytes)),
                    "X-Out-Bytes": str(len(out_bytes)),
                }},
            )

        return web_app
'''
    bundle: Dict[str, str] = {"modal_app.py": app_py}
    if use_dockerfile:
        bundle["Dockerfile"] = _build_dockerfile(safe_engines)
    return bundle
