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

import hashlib
import json
import re
from typing import Dict, List, Optional, Sequence

MODAL_APP_TEMPLATE_VERSION = "2026.12.29.1"
MODAL_APP_TEMPLATE_SUMMARY = "GPU-Snap / wav_gzip / /tmp-NVMe-Cache / RAM-Guard / Parallel-Boot / Style-Check"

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
            f'RUN curl -fsSL -o /tmp/sharevox.tar.gz "{SHAREVOX_RELEASE_URL}" '
            "&& tar -xzf /tmp/sharevox.tar.gz --strip-components=1 && rm -f /tmp/sharevox.tar.gz\n"
            f"FROM {SHAREVOX_IMAGE_GPU} AS sv_src\n"
            # SHAREVOX は Ubuntu 20.04 + CUDA 11.8 用。共通ランタイム (24.04 + CUDA 12) に無いライブラリを専用フォルダへ集める
            "RUN mkdir -p /opt/sharevox_libs \\\n"
            "    && cd /usr/local/cuda-11.8/targets/x86_64-linux/lib \\\n"
            "    && cp -L libcublas.so.11 libcublasLt.so.11 libcudart.so.11.0 libcufft.so.10 libcurand.so.10 /opt/sharevox_libs/ \\\n"
            "    && cd /usr/lib/x86_64-linux-gnu \\\n"
            "    && cp -L libcudnn.so.8 libcudnn_adv_infer.so.8 libcudnn_cnn_infer.so.8 libcudnn_ops_infer.so.8 libffi.so.7 libssl.so.1.1 libcrypto.so.1.1 /opt/sharevox_libs/"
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
            f'RUN curl -fL -o /tmp/coeiroink.zip "{COEIROINK_URL_GPU}" \\',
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
            # 依存パッケージは公式イメージの一般ユーザー側にだけ入っている
            "COPY --from=sv_src /home/user/.local/lib/python3.11/site-packages /opt/sharevox_pkgs",
            "COPY --from=sv_src /opt/sharevox_libs /opt/sharevox_libs",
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
    pinned_coeiroink_models: Optional[Sequence[str]] = None,
    synced_models: Optional[Sequence[str]] = None,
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
    safe_pins: List[str] = []
    for raw_pin in (pinned_coeiroink_models or []):
        p = str(raw_pin or "").strip()
        if not p or len(p) > 128 or ".." in p:
            continue
        if re.match(r"^[a-zA-Z0-9_\-\.]+$", p):
            p_low = p.lower()
            if p_low not in safe_pins:
                safe_pins.append(p_low)
        if len(safe_pins) >= 6:
            break

    use_dockerfile = ("coeiroink" in safe_engines) or ("sharevox" in safe_engines)
    has_ci = "coeiroink" in safe_engines
    memory_spec = (4096, 12288) if (has_ci or len(safe_engines) >= 2) else (2048, 8192)
    memory_spec_literal = f"({memory_spec[0]}, {memory_spec[1]})"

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
    pins_literal = json.dumps(safe_pins)
    # Volume の変更だけではスナップショットが更新されないため、モデル構成が変わったらコードも変わるようにする
    model_set = "\n".join(sorted(str(m) for m in (synced_models or []))) if has_ci else ""
    model_set_digest = hashlib.sha256(model_set.encode("utf-8")).hexdigest()[:16]
    app_py = f'''"""Auto-generated by TTSBot ModalDeployer. Do not edit manually."""
import asyncio
import gzip
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import modal

APP_NAME = {safe_app!r}
TEMPLATE_VERSION = {MODAL_APP_TEMPLATE_VERSION!r}
ENABLED_ENGINES = {engines_literal}
GPU_TYPE = {safe_gpu!r}
SCALEDOWN_SECONDS = {safe_scaledown}
MAX_CONTAINERS = {safe_max_c}
MEMORY_SPEC = {memory_spec_literal}
CI_MEMORY_GUARD_MB = int(MEMORY_SPEC[1] * 0.85)
CI_MEMORY_RESTART_COOLDOWN_SEC = 180.0

VV_BASE = "http://127.0.0.1:50021"
SV_BASE = "http://127.0.0.1:50025"
CI_BASE = "http://127.0.0.1:50032"
CI_DIR = "/opt/coeiroink/{COEIROINK_DIR}"
CI_VOLUME_MOUNT = "/mnt/coeiroink_models"
CI_NVME_CACHE_DIR = "/tmp/coeiroink_nvme_cache"
CI_NVME_MAX_BYTES = 8 * 1024 * 1024 * 1024
PINNED_COEIROINK_MODELS = {pins_literal}
MODEL_SET_DIGEST = {model_set_digest!r}
ENGINE_BOOT_TIMEOUT_SEC = 240.0

_nvme_lock = threading.Lock()
_nvme_lru: dict[str, float] = {{}}
_nvme_cached: set[str] = set()
_nvme_in_progress: set[str] = set()
_nvme_pinned_dirs: set[str] = set()

app = modal.App(APP_NAME)
image = (
    {image_expr}
)
{volume_decl}

def _link_coeiroink_volume_models() -> tuple[list[str], dict[str, str]]:
    linked: list[str] = []
    uuid_to_dir: dict[str, str] = {{}}
    if "coeiroink" not in ENABLED_ENGINES:
        return linked, uuid_to_dir
    mount_dir = Path(CI_VOLUME_MOUNT)
    target_root = Path(CI_DIR) / "speaker_info"
    if not mount_dir.exists() or not target_root.exists():
        return linked, uuid_to_dir
    for entry in sorted(mount_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        dst = target_root / entry.name
        if not (dst.exists() or dst.is_symlink()):
            try:
                dst.symlink_to(entry)
            except Exception as e:
                print(f"[COEIROINK] Failed to symlink {{entry.name}}: {{e}}")
                continue
        linked.append(entry.name)
        meta_file = entry / "metas.json"
        if meta_file.exists():
            try:
                sp_uuid = str(json.loads(meta_file.read_text(encoding="utf-8")).get("speakerUuid", "")).strip().lower()
                if sp_uuid:
                    uuid_to_dir[sp_uuid] = entry.name
            except Exception:
                pass
        uuid_to_dir[entry.name.lower()] = entry.name
    return linked, uuid_to_dir


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        for root, _, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _atomic_symlink(target: Path, link_path: Path) -> None:
    tmp_link = link_path.parent / f".link_{{link_path.name}}_{{os.getpid()}}_{{threading.get_ident()}}"
    try:
        if tmp_link.exists() or tmp_link.is_symlink():
            tmp_link.unlink()
        tmp_link.symlink_to(target)
        os.replace(tmp_link, link_path)
    finally:
        if tmp_link.exists() or tmp_link.is_symlink():
            try:
                tmp_link.unlink()
            except OSError:
                pass


def _promote_coeiroink_model_to_nvme(model_dir_name: str) -> bool:
    """Modal Volume 上の COEIROINK モデルを無料ローカル NVMe (/tmp) へアトミック昇格"""
    if "coeiroink" not in ENABLED_ENGINES:
        return False
    safe_name = os.path.basename(str(model_dir_name or "").strip())
    if not safe_name or safe_name.startswith(".") or ".." in safe_name:
        return False
    vol_src = Path(CI_VOLUME_MOUNT) / safe_name
    target_root = Path(CI_DIR) / "speaker_info"
    link_path = target_root / safe_name
    if not vol_src.is_dir() or not target_root.exists():
        return False
    if link_path.is_dir() and not link_path.is_symlink():
        # エンジン同梱の標準モデルは元からローカルにあり、リンクへの置き換えもできないので対象外
        _nvme_cached.add(safe_name)
        return True

    cache_root = Path(CI_NVME_CACHE_DIR)
    dst_dir = cache_root / safe_name
    with _nvme_lock:
        if safe_name in _nvme_in_progress:
            return False
        _nvme_in_progress.add(safe_name)
        try:
            cache_root.mkdir(parents=True, exist_ok=True)
            if dst_dir.is_dir() and link_path.is_symlink() and os.readlink(link_path) == str(dst_dir):
                _nvme_lru[safe_name] = time.time()
                _nvme_cached.add(safe_name)
                return True

            need_bytes = _dir_size_bytes(vol_src)
            cur_bytes = _dir_size_bytes(cache_root)
            if cur_bytes + need_bytes > CI_NVME_MAX_BYTES:
                evict_cands = sorted(
                    ((ts, name) for name, ts in _nvme_lru.items() if name != safe_name and name not in _nvme_pinned_dirs),
                    key=lambda x: x[0],
                )
                for _, old_name in evict_cands:
                    if cur_bytes + need_bytes <= CI_NVME_MAX_BYTES:
                        break
                    old_vol = Path(CI_VOLUME_MOUNT) / old_name
                    old_link = target_root / old_name
                    old_dst = cache_root / old_name
                    if old_vol.is_dir():
                        _atomic_symlink(old_vol, old_link)
                    old_sz = _dir_size_bytes(old_dst)
                    shutil.rmtree(old_dst, ignore_errors=True)
                    _nvme_lru.pop(old_name, None)
                    _nvme_cached.discard(old_name)
                    cur_bytes = max(0, cur_bytes - old_sz)

            staging_dir = cache_root / f".staging_{{safe_name}}"
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            t0 = time.perf_counter()
            shutil.copytree(vol_src, staging_dir, symlinks=True)
            if dst_dir.exists():
                shutil.rmtree(dst_dir, ignore_errors=True)
            os.replace(staging_dir, dst_dir)
            _atomic_symlink(dst_dir, link_path)
            _nvme_lru[safe_name] = time.time()
            _nvme_cached.add(safe_name)
            print(f"[COEIROINK NVMe] Promoted {{safe_name}} to /tmp ({{need_bytes / (1024*1024):.1f}}MB in {{time.perf_counter()-t0:.2f}}s)")
            return True
        except Exception as e:
            print(f"[COEIROINK NVMe] Failed to promote {{safe_name}}: {{e}}")
            return False
        finally:
            _nvme_in_progress.discard(safe_name)


def _resolve_pinned_coeiroink_dirs(linked_models: list[str], uuid_to_dir: dict[str, str]) -> list[str]:
    selected: list[str] = []
    for pin in PINNED_COEIROINK_MODELS:
        p = str(pin or "").strip().lower()
        if p.startswith("ci_"):
            p = p[3:]
        p_base = p.split("_", 1)[0]
        matched = uuid_to_dir.get(p) or uuid_to_dir.get(p_base)
        if not matched:
            for m in linked_models:
                ml = m.lower()
                if ml == p or ml.startswith(p_base):
                    matched = m
                    break
        if matched and matched not in selected:
            selected.append(matched)
        if len(selected) >= 4:
            break
    if not selected and linked_models:
        selected = list(linked_models[:2])
    return selected


def _start_voicevox() -> subprocess.Popen:
    env = dict(os.environ)
    env.setdefault("LANG", "C.UTF-8")
    env.setdefault("LC_ALL", "C.UTF-8")
    with open("/tmp/voicevox.log", "w", encoding="utf-8") as log_f:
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
    # ほかのエンジンや Modal 側の Python・CUDA 12 と混ざらないよう、このプロセスだけに設定する
    env["PYTHONPATH"] = "/opt/sharevox_pkgs"
    prev_ld = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"/opt/sharevox_libs:{{prev_ld}}" if prev_ld else "/opt/sharevox_libs"
    with open("/tmp/sharevox.log", "w", encoding="utf-8") as log_f:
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
    with open("/tmp/coeiroink.log", "w", encoding="utf-8") as log_f:
        return subprocess.Popen(
            [f"{{eng_dir}}/engine"],
            cwd=eng_dir,
            env=env,
            stdout=log_f,
            stderr=subprocess.STDOUT,
        )


def _wait_http(url: str, timeout_s: float = 180.0, proc: subprocess.Popen | None = None) -> float:
    t0 = time.perf_counter()
    while time.perf_counter() - t0 < timeout_s:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"Engine process exited (code={{proc.returncode}}): {{url}}")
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


def _print_engine_log(name: str, max_lines: int = 60) -> None:
    """エンジンのログはファイルにしか出ないため、失敗時に末尾を Modal のログへ出す"""
    try:
        lines = Path(f"/tmp/{{name}}.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        print(f"[{{name}}] log unavailable: {{e}}")
        return
    lines = [line for line in lines if line.strip() and "% |" not in line]  # 進捗表示は除く
    print(f"[{{name}}] --- last {{min(len(lines), max_lines)}} log lines ---")
    for line in lines[-max_lines:]:
        print(f"[{{name}}] {{line}}")


def _start_engine(name: str) -> subprocess.Popen:
    return {{"voicevox": _start_voicevox, "sharevox": _start_sharevox, "coeiroink": _start_coeiroink}}[name]()


def _health_url(name: str) -> str:
    return {{"voicevox": f"{{VV_BASE}}/version", "sharevox": f"{{SV_BASE}}/version", "coeiroink": f"{{CI_BASE}}/docs"}}[name]


def _kill_engine(proc: subprocess.Popen) -> None:
    try:
        proc.kill()
        proc.wait(10)
    except Exception:
        pass


def _warmup_coeiroink() -> None:
    """COEIROINK の PyTorch/CUDA カーネル初期化をスナップショット前に済ませる"""
    try:
        with urllib.request.urlopen(f"{{CI_BASE}}/v1/speakers", timeout=30.0) as resp:
            speakers = json.loads(resp.read().decode("utf-8"))
        if not isinstance(speakers, list) or not speakers:
            return
        target = None
        for spk in speakers:
            styles = spk.get("styles") or []
            if styles and spk.get("speakerUuid"):
                target = (str(spk["speakerUuid"]), int(styles[0].get("styleId", 0)))
                break
        if not target:
            return
        payload = json.dumps({{
            "speakerUuid": target[0],
            "styleId": target[1],
            "text": "あ",
            "speedScale": 1.0,
            "pitchScale": 0.0,
            "volumeScale": 1.0,
            "intonationScale": 1.0,
            "prePhonemeLength": 0.05,
            "postPhonemeLength": 0.05,
            "outputSamplingRate": 24000,
        }}).encode("utf-8")
        req = urllib.request.Request(
            f"{{CI_BASE}}/v1/synthesis",
            data=payload,
            headers={{"Content-Type": "application/json"}},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=60.0) as resp:
            wav = resp.read()
        print(f"[coeiroink] warmup completed ({{len(wav)}} bytes, uuid={{target[0]}})")
    except Exception as e:
        print(f"[coeiroink] warmup skipped: {{e}}")


def _boot_engine(name: str) -> subprocess.Popen:
    """1 エンジンを起動して応答を確認する。失敗時はログを出して後始末する"""
    proc = _start_engine(name)
    try:
        took = _wait_http(_health_url(name), ENGINE_BOOT_TIMEOUT_SEC, proc)
        print(f"[{{name}}] ready in {{took:.1f}}s")
        if name != "coeiroink":
            _warmup_vv_like(VV_BASE if name == "voicevox" else SV_BASE, 3 if name == "voicevox" else 14)
        else:
            _warmup_coeiroink()
        return proc
    except Exception:
        _print_engine_log(name)
        _kill_engine(proc)
        raise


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


def _read_cgroup_memory_mb() -> float:
    """ページキャッシュ (inactive_file) を控除した実質メモリ使用量 (MB) を返す"""
    for p, stat_p in (
        ("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.stat"),
        ("/sys/fs/cgroup/memory/memory.usage_in_bytes", "/sys/fs/cgroup/memory/memory.stat"),
    ):
        try:
            with open(p, "r", encoding="utf-8") as f:
                raw = f.read().strip()
            if not raw.isdigit():
                continue
            usage = int(raw)
            inactive_file = 0
            try:
                with open(stat_p, "r", encoding="utf-8") as sf:
                    for line in sf:
                        parts = line.split()
                        if len(parts) == 2 and parts[0] in ("inactive_file", "total_inactive_file") and parts[1].isdigit():
                            inactive_file = max(inactive_file, int(parts[1]))
            except OSError:
                pass
            return max(0, usage - inactive_file) / (1024.0 * 1024.0)
        except OSError:
            continue
    return 0.0


@app.cls(
    image=image,
    gpu=GPU_TYPE,
    memory=MEMORY_SPEC,
    min_containers=0,
    max_containers=MAX_CONTAINERS,
    scaledown_window=SCALEDOWN_SECONDS,
    timeout=300,
    startup_timeout=600,
    volumes=VOLUMES,
    enable_memory_snapshot=True,
    experimental_options={{"enable_gpu_snapshot": True}},
)
class TTSBotModalNode:
    @modal.enter(snap=True)
    def boot_and_warmup(self):
        self.procs = {{}}
        self.failed_engines = {{}}
        self.coeiroink_models, self.coeiroink_uuid_to_dir = _link_coeiroink_volume_models()
        # 並列に起動し、1 エンジンの失敗でほかのエンジンまで使えなくなるのを防ぐ
        with ThreadPoolExecutor(max_workers=len(ENABLED_ENGINES)) as pool:
            futures = {{name: pool.submit(_boot_engine, name) for name in ENABLED_ENGINES}}
            for name, future in futures.items():
                try:
                    self.procs[name] = future.result()
                except Exception as e:
                    self.failed_engines[name] = str(e)[:200]
                    print(f"[Modal] ENGINE FAILED: {{name}}: {{e}}")
        if not self.procs:
            raise RuntimeError(f"All engines failed to start: {{self.failed_engines}}")
        print(
            f"[Modal] Boot complete: template=v{{TEMPLATE_VERSION}}, engines={{sorted(self.procs)}}, "
            f"failed={{sorted(self.failed_engines)}}, ci_models={{len(self.coeiroink_models)}}"
        )

    @modal.enter(snap=False)
    def after_restore(self):
        for name in list(self.procs):
            try:
                _wait_http(_health_url(name), 45.0, self.procs[name])
            except Exception as e:
                # 復元に失敗したエンジンだけ起動し直す
                print(f"[Modal] {{name}} did not survive snapshot restore, restarting: {{e}}")
                _print_engine_log(name)
                _kill_engine(self.procs.pop(name))
                try:
                    self.procs[name] = _boot_engine(name)
                except Exception as e2:
                    self.failed_engines[name] = str(e2)[:200]
                    print(f"[Modal] ENGINE FAILED: {{name}}: {{e2}}")
        if not self.procs:
            raise RuntimeError(f"All engines failed after restore: {{self.failed_engines}}")
        if "coeiroink" in self.procs:
            # スナップショット復元後に無料ローカル NVMe (/tmp) へ頻用モデルをバックグラウンド先行コピー
            def _bg_prewarm_nvme():
                targets = _resolve_pinned_coeiroink_dirs(
                    getattr(self, "coeiroink_models", []),
                    getattr(self, "coeiroink_uuid_to_dir", {{}}),
                )
                _nvme_pinned_dirs.update(targets)
                for m_name in targets:
                    _promote_coeiroink_model_to_nvme(m_name)
            threading.Thread(target=_bg_prewarm_nvme, daemon=True, name="ci_nvme_prewarm").start()

    @modal.asgi_app(requires_proxy_auth=True)
    def api(self):
        from contextlib import asynccontextmanager
        import httpx
        from fastapi import FastAPI, HTTPException, Response
        from pydantic import BaseModel

        client = httpx.AsyncClient(timeout=60.0)
        ci_restart_lock = asyncio.Lock()
        ci_last_restart = {{"ts": 0.0}}
        ci_inflight = {{"count": 0}}
        ci_idle_event = asyncio.Event()
        ci_idle_event.set()
        bg_tasks: set[asyncio.Task] = set()

        def _spawn_bg(coro) -> None:
            task = asyncio.create_task(coro)
            bg_tasks.add(task)
            task.add_done_callback(bg_tasks.discard)

        @asynccontextmanager
        async def _lifespan(_app):
            yield
            await client.aclose()

        web_app = FastAPI(lifespan=_lifespan)

        async def _maybe_refresh_coeiroink_memory():
            if "coeiroink" not in ENABLED_ENGINES:
                return
            mem_mb = _read_cgroup_memory_mb()
            if mem_mb < CI_MEMORY_GUARD_MB:
                return
            now = time.monotonic()
            if (now - ci_last_restart["ts"]) < CI_MEMORY_RESTART_COOLDOWN_SEC:
                return
            if ci_restart_lock.locked():
                return
            async with ci_restart_lock:
                if (time.monotonic() - ci_last_restart["ts"]) < CI_MEMORY_RESTART_COOLDOWN_SEC:
                    return
                # 進行中の並列 COEIROINK リクエストを最大 15 秒待ってから安全に再起動
                if ci_inflight["count"] > 0:
                    try:
                        await asyncio.wait_for(ci_idle_event.wait(), timeout=15.0)
                    except asyncio.TimeoutError:
                        print("[COEIROINK RAM-Guard] Deferred refresh: inflight request still active.")
                        return
                ci_last_restart["ts"] = time.monotonic()
                print(f"[COEIROINK RAM-Guard] Memory {{mem_mb:.0f}}MB >= {{CI_MEMORY_GUARD_MB}}MB. Refreshing engine process.")
                old_proc = getattr(self, "procs", {{}}).get("coeiroink")
                if old_proc is not None:
                    try:
                        old_proc.terminate()
                        await asyncio.to_thread(old_proc.wait, 10)
                    except Exception:
                        _kill_engine(old_proc)
                new_proc = _start_coeiroink()
                self.procs["coeiroink"] = new_proc
                try:
                    await asyncio.to_thread(_wait_http, f"{{CI_BASE}}/docs", 90.0, new_proc)
                    self.failed_engines.pop("coeiroink", None)
                    print("[COEIROINK RAM-Guard] Engine process refreshed and healthy.")
                except Exception as e:
                    _print_engine_log("coeiroink")
                    _kill_engine(new_proc)
                    self.failed_engines["coeiroink"] = str(e)[:200]
                    print(f"[COEIROINK RAM-Guard] Engine refresh wait failed: {{e}}")

        async def _has_vv_style(base: str, style_id: int) -> bool | None:
            try:
                rs = await client.get(f"{{base}}/speakers", timeout=5.0)
                if rs.status_code != 200:
                    return None
                speakers = rs.json()
                for spk in speakers:
                    for st in (spk.get("styles") or []):
                        if st.get("id") == style_id:
                            return True
                return False
            except Exception:
                return None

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
            with _nvme_lock:
                nvme_list = sorted(_nvme_cached)
            return {{
                "ok": True,
                "template_version": TEMPLATE_VERSION,
                "engines": [e for e in ENABLED_ENGINES if e not in self.failed_engines],
                "failed_engines": self.failed_engines,
                "memory_spec": list(MEMORY_SPEC),
                "memory_mb": round(_read_cgroup_memory_mb(), 1),
                "coeiroink_models": self.coeiroink_models,
                "coeiroink_nvme_cached": nvme_list,
            }}

        @web_app.post("/tts")
        async def tts(req: TTSRequest):
            eng = str(req.engine or "").strip().lower()
            if eng not in ENABLED_ENGINES:
                raise HTTPException(status_code=404, detail=f"Engine not enabled: {{eng}}")
            if eng in self.failed_engines:
                raise HTTPException(status_code=503, detail=f"Engine failed to start: {{eng}}")
            if req.format not in ("wav", "wav_gzip"):
                raise HTTPException(status_code=400, detail="format must be wav or wav_gzip")

            t0 = time.perf_counter()
            if eng in ("voicevox", "sharevox"):
                base = VV_BASE if eng == "voicevox" else SV_BASE
                style_id = _extract_style_id(req.voice_name, "vv_" if eng == "voicevox" else "sv_", 3 if eng == "voicevox" else 14)
                try:
                    if isinstance(req.precomputed_query, dict) and req.precomputed_query.get("accent_phrases"):
                        qdata = dict(req.precomputed_query)
                    else:
                        rq = await client.post(f"{{base}}/audio_query", params={{"text": req.text, "speaker": style_id}})
                        if rq.status_code != 200:
                            if rq.status_code in (422, 500) and await _has_vv_style(base, style_id) is False:
                                raise HTTPException(
                                    status_code=404,
                                    detail=f"unsupported_style: {{eng}} style {{style_id}}",
                                    headers={{"X-Unsupported-Style": "1"}},
                                )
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
                        if rs.status_code in (422, 500) and await _has_vv_style(base, style_id) is False:
                            raise HTTPException(
                                status_code=404,
                                detail=f"unsupported_style: {{eng}} style {{style_id}}",
                                headers={{"X-Unsupported-Style": "1"}},
                            )
                        raise HTTPException(status_code=502, detail=f"{{eng}} synthesis {{rs.status_code}}")
                    wav_bytes = rs.content
                except HTTPException:
                    raise
                except httpx.HTTPError as e:
                    raise HTTPException(status_code=502, detail=f"{{eng}} connection error: {{type(e).__name__}}")
            else:
                if ci_restart_lock.locked():
                    async with ci_restart_lock:
                        pass
                if "coeiroink" in self.failed_engines:
                    raise HTTPException(status_code=503, detail="Engine failed to start: coeiroink")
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
                ci_inflight["count"] += 1
                ci_idle_event.clear()
                try:
                    rs = await client.post(f"{{CI_BASE}}/v1/synthesis", json=payload)
                except httpx.HTTPError as e:
                    raise HTTPException(status_code=502, detail=f"coeiroink connection error: {{type(e).__name__}}")
                finally:
                    ci_inflight["count"] = max(0, ci_inflight["count"] - 1)
                    if ci_inflight["count"] == 0:
                        ci_idle_event.set()
                if rs.status_code != 200:
                    raise HTTPException(status_code=502, detail=f"coeiroink synthesis {{rs.status_code}}")
                wav_bytes = rs.content
                # 使用済みモデルをバックグラウンドで無料ローカル NVMe (/tmp) へオンデマンド昇格
                ci_dir_name = getattr(self, "coeiroink_uuid_to_dir", {{}}).get(str(spk_uuid).strip().lower())
                if ci_dir_name:
                    need_promote = False
                    with _nvme_lock:
                        if ci_dir_name in _nvme_cached:
                            _nvme_lru[ci_dir_name] = time.time()
                        elif ci_dir_name not in _nvme_in_progress:
                            need_promote = True
                    if need_promote:
                        _spawn_bg(asyncio.to_thread(_promote_coeiroink_model_to_nvme, ci_dir_name))
                if _read_cgroup_memory_mb() >= CI_MEMORY_GUARD_MB:
                    _spawn_bg(_maybe_refresh_coeiroink_memory())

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
                    "X-Modal-Template-Version": TEMPLATE_VERSION,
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
