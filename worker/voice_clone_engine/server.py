"""TTSBot 本人限定ボイスクローン推論エンジン (RTX 3090 隔離 aiohttp HTTP サービス)。

設計原則:
- 推論専用 (`/health`, `/v1/synthesize`)。生音声の収集・選別は Master CPU 側で完結。
- `pykakasi` (GPL-3.0) / `spacy-pkuseg` を一切使用しない。
- 全出力へ AudioSeal 電子透かしを強制付与 (CPU, `TORCH_COMPILE_DISABLE=1`)。
- 参照音声はメモリまたは `/dev/shm` 一時ファイルのみで処理し、終了時に必ず削除する。
- Bearer 共有シークレット未設定時はフェイルクローズ (503)。
- `Semaphore(1)` + 待機上限超過時の即時 HTTP 429 で HA 両ノード競合を防御。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hmac
import inspect
import io
import logging
import os
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

import numpy as np
from aiohttp import web

logger = logging.getLogger("voice_clone_engine")

MODEL_REPO = "ResembleAI/chatterbox"
MODEL_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
TARGET_SR = 24000
TARGET_RMS = 10 ** (-23.0 / 20.0)  # -23 LUFS 相当
MAX_TEXT_LEN = 300
MAX_REF_BYTES = 15 * 1024 * 1024  # 15 MB


def _normalize_wav_24k_mono(audio: np.ndarray, sr: int) -> bytes:
    """任意サンプルレート float 波形を 24kHz / 16-bit mono / -23dBFS 相当 RMS 正規化 WAV バイト列へ変換。"""
    arr = np.asarray(audio, dtype=np.float32).squeeze()
    if arr.ndim > 1:
        arr = arr.mean(axis=0)
    if arr.size == 0:
        raise ValueError("Synthesized waveform is empty")

    if sr != TARGET_SR and sr > 0:
        try:
            from scipy.signal import resample_poly
            import math

            g = math.gcd(TARGET_SR, sr)
            arr = resample_poly(arr, TARGET_SR // g, sr // g).astype(np.float32)
        except Exception:
            ratio = TARGET_SR / float(sr)
            new_len = max(1, int(round(arr.size * ratio)))
            x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
            x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
            arr = np.interp(x_new, x_old, arr).astype(np.float32)

    rms = float(np.sqrt(np.mean(np.square(arr)) + 1e-12))
    if rms > 1e-5:
        gain = min(TARGET_RMS / rms, 8.0)
        arr = arr * gain

    peak = float(np.max(np.abs(arr)))
    if peak > 0.98:
        arr = arr * (0.98 / peak)

    pcm16 = np.clip(arr * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SR)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


class ChatterboxAudioSealBackend:
    """Chatterbox Multilingual (GPU) + AudioSeal (CPU) の実推論バックエンド。"""

    def __init__(self, vram_fraction: float = 0.33, require_cuda: bool = True):
        self.vram_fraction = max(0.1, min(0.9, float(vram_fraction)))
        self.require_cuda = bool(require_cuda)
        self.model: Any = None
        self.watermarker: Any = None
        self.device: str = "cpu"
        self.model_loaded: bool = False
        self.watermarker_loaded: bool = False
        self._load_error: Optional[str] = None
        self._cuda_available_cache: Optional[bool] = None
        self.offloaded_to_cpu: bool = False
        self.last_used_monotonic: float = time.monotonic()
        self.image_tag: str = str(os.getenv("VOICE_CLONE_IMAGE_TAG", "") or "")
        self.cpu_threads: int = max(1, int(os.getenv("VOICE_CLONE_CPU_THREADS", "4") or 4))

    def offload_to_cpu(self) -> bool:
        """無通信時の VRAM 解放: モデルを CPU へ退避して empty_cache() する。"""
        if not self.model_loaded or self.device != "cuda" or self.offloaded_to_cpu or self.model is None:
            return False
        try:
            import torch
            if hasattr(self.model, "to"):
                self.model.to("cpu")
            else:
                for attr in ("t3", "s3gen", "ve"):
                    sub = getattr(self.model, attr, None)
                    if sub is not None and hasattr(sub, "to"):
                        sub.to("cpu")
            self.offloaded_to_cpu = True
            torch.cuda.empty_cache()
            logger.info("[VoiceCloneEngine] Offloaded model to CPU to free VRAM.")
            return True
        except Exception as e:
            logger.warning(f"[VoiceCloneEngine] Failed to offload model to CPU: {e}")
            return False

    def _restore_to_cuda_if_offloaded(self) -> None:
        if not self.offloaded_to_cpu or self.device != "cuda" or self.model is None:
            return
        if hasattr(self.model, "to"):
            self.model.to("cuda")
        else:
            for attr in ("t3", "s3gen", "ve"):
                sub = getattr(self.model, attr, None)
                if sub is not None and hasattr(sub, "to"):
                    sub.to("cuda")
        if hasattr(self.model, "device"):
            try:
                self.model.device = "cuda"
            except Exception:
                pass
        self.offloaded_to_cpu = False
        logger.info("[VoiceCloneEngine] Restored model from CPU to CUDA.")

    def _probe_cuda_available(self) -> bool:
        if self._cuda_available_cache is not None:
            return self._cuda_available_cache
        try:
            import torch
            avail = bool(torch.cuda.is_available())
        except Exception:
            avail = False
        self._cuda_available_cache = avail
        return avail

    def _resolve_model_local_dir(self) -> Optional[str]:
        try:
            from huggingface_hub import snapshot_download
        except Exception as e:
            logger.warning(f"huggingface_hub unavailable, falling back to from_pretrained: {e}")
            return None
        try:
            return snapshot_download(
                repo_id=MODEL_REPO,
                revision=MODEL_REVISION,
                local_files_only=True,
            )
        except Exception:
            logger.info(f"Model cache miss for {MODEL_REPO}@{MODEL_REVISION}; downloading once...")
            return snapshot_download(
                repo_id=MODEL_REPO,
                revision=MODEL_REVISION,
                local_files_only=False,
            )

    @staticmethod
    def _apply_speed_atempo(wav_bytes: bytes, speed: float) -> bytes:
        sp = max(0.75, min(1.5, float(speed or 1.0)))
        if abs(sp - 1.0) < 0.02:
            return wav_bytes
        try:
            proc = subprocess.run(
                [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    "pipe:0",
                    "-filter:a",
                    f"atempo={sp:.3f}",
                    "-ar",
                    str(TARGET_SR),
                    "-ac",
                    "1",
                    "-f",
                    "wav",
                    "pipe:1",
                ],
                input=wav_bytes,
                capture_output=True,
                timeout=10.0,
                check=False,
            )
            if proc.returncode == 0 and len(proc.stdout) > 44:
                return proc.stdout
            logger.warning(f"ffmpeg atempo failed (rc={proc.returncode}); returning original speed WAV")
        except Exception as e:
            logger.warning(f"ffmpeg atempo error ({e}); returning original speed WAV")
        return wav_bytes

    def ensure_loaded(self) -> None:
        if self.model_loaded and self.watermarker_loaded:
            return
        os.environ.setdefault("TORCH_COMPILE_DISABLE", "1")
        import torch
        from audioseal import AudioSeal
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS

        cuda_ok = bool(torch.cuda.is_available())
        self._cuda_available_cache = cuda_ok
        if self.require_cuda and not cuda_ok:
            self.device = "cpu"
            self._load_error = "CUDA is required (VOICE_CLONE_REQUIRE_CUDA=1) but unavailable"
            raise RuntimeError(self._load_error)

        if cuda_ok:
            self.device = "cuda"
            try:
                torch.cuda.set_per_process_memory_fraction(self.vram_fraction)
            except Exception as e:
                logger.warning(f"Failed to set CUDA memory fraction: {e}")
        else:
            self.device = "cpu"
            try:
                torch.set_num_threads(self.cpu_threads)
            except Exception:
                pass

        if not self.model_loaded:
            local_dir = self._resolve_model_local_dir()
            if local_dir and hasattr(ChatterboxMultilingualTTS, "from_local"):
                self.model = ChatterboxMultilingualTTS.from_local(local_dir, device=self.device)
            else:
                if local_dir:
                    logger.warning(
                        "ChatterboxMultilingualTTS.from_local not found; falling back to from_pretrained "
                        f"(requested rev={MODEL_REVISION})"
                    )
                try:
                    self.model = ChatterboxMultilingualTTS.from_pretrained(
                        device=self.device,
                    )
                except TypeError:
                    self.model = ChatterboxMultilingualTTS.from_pretrained(self.device)
            self.model_loaded = True
            self._load_error = None
            logger.info(f"Loaded Chatterbox Multilingual on {self.device} (rev={MODEL_REVISION})")

        if not self.watermarker_loaded:
            self.watermarker = AudioSeal.load_generator("audioseal_wm_16bits").to("cpu").eval()
            self.watermarker_loaded = True
            logger.info("Loaded AudioSeal generator on CPU (TORCH_COMPILE_DISABLE=1)")

    def synthesize(
        self,
        text: str,
        ref_wav_bytes: bytes,
        language_id: str = "ja",
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
        speed: float = 1.0,
    ) -> Tuple[bytes, str]:
        """参照音声は `/dev/shm` 一時ファイルでのみ扱い、`finally` で確実に削除する。"""
        self.ensure_loaded()
        self._restore_to_cuda_if_offloaded()
        self.last_used_monotonic = time.monotonic()
        import torch

        shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
        with tempfile.TemporaryDirectory(prefix="vc_ref_", dir=shm_dir) as tmpdir:
            ref_path = Path(tmpdir) / "ref.wav"
            ref_path.write_bytes(ref_wav_bytes)
            try:
                with torch.inference_mode():
                    wav_tensor = self.model.generate(
                        text,
                        audio_prompt_path=str(ref_path),
                        language_id=language_id,
                        exaggeration=float(exaggeration),
                        cfg_weight=float(cfg_weight),
                    )
                sr = int(getattr(self.model, "sr", TARGET_SR))
                wav_cpu = wav_tensor.detach().to("cpu", dtype=torch.float32)
                if wav_cpu.ndim == 1:
                    wav_batch = wav_cpu.unsqueeze(0).unsqueeze(0)
                elif wav_cpu.ndim == 2:
                    wav_batch = wav_cpu[:1].unsqueeze(0)
                else:
                    wav_batch = wav_cpu[:1, :1]

                with torch.inference_mode():
                    watermark = self.watermarker.get_watermark(wav_batch, sr)
                    marked = (wav_batch + watermark).squeeze().numpy()

                wav_bytes = _normalize_wav_24k_mono(marked, sr)
                wav_bytes = self._apply_speed_atempo(wav_bytes, speed)
                return wav_bytes, "audioseal-v1"
            finally:
                try:
                    ref_path.unlink(missing_ok=True)
                except OSError:
                    pass
                if self.device == "cuda":
                    try:
                        torch.cuda.empty_cache()
                    except Exception:
                        pass

    def status(self) -> dict:
        cuda_avail = self._probe_cuda_available()
        return {
            "device": "cuda" if cuda_avail else "cpu",
            "cuda_required": self.require_cuda,
            "cuda_available": cuda_avail,
            "model_repo": MODEL_REPO,
            "model_revision": MODEL_REVISION,
            "model_loaded": self.model_loaded,
            "watermarker_loaded": self.watermarker_loaded,
            "offloaded_to_cpu": self.offloaded_to_cpu,
            "image_tag": self.image_tag,
            "load_error": self._load_error,
        }


def _extract_bearer_token(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def create_app(
    backend: Optional[Any] = None,
    secret: Optional[str] = None,
    max_queue_depth: Optional[int] = None,
) -> web.Application:
    # クラスタ全権鍵 WORKER_SHARED_SECRET へのフォールバックを禁止 (専用シークレット必須)
    resolved_secret = (
        secret
        if secret is not None
        else (os.getenv("VOICE_CLONE_ENGINE_SECRET") or "")
    ).strip()
    resolved_max_queue = int(
        max_queue_depth
        if max_queue_depth is not None
        else os.getenv("VOICE_CLONE_MAX_QUEUE_DEPTH", "3")
    )
    resolved_vram_frac = float(os.getenv("VOICE_CLONE_VRAM_FRACTION", "0.33"))
    raw_req_cuda = str(os.getenv("VOICE_CLONE_REQUIRE_CUDA", "1") or "1").strip().lower()
    require_cuda = raw_req_cuda not in ("0", "false", "no", "off")
    engine = (
        backend
        if backend is not None
        else ChatterboxAudioSealBackend(vram_fraction=resolved_vram_frac, require_cuda=require_cuda)
    )

    try:
        sig = inspect.signature(engine.synthesize)
        accepts_speed = "speed" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError, AttributeError):
        accepts_speed = False

    sem = asyncio.Semaphore(1)
    queue_state = {"active": 0, "waiting": 0}
    queue_lock = asyncio.Lock()

    async def handle_health(request: web.Request) -> web.Response:
        st = engine.status() if hasattr(engine, "status") else {"model_loaded": False, "watermarker_loaded": False}
        cuda_fail = st.get("cuda_required") is True and st.get("cuda_available") is False
        return web.json_response(
            {
                "status": "cuda_unavailable" if cuda_fail else "ok",
                "auth_configured": bool(resolved_secret),
                "active": queue_state["active"],
                "waiting": queue_state["waiting"],
                "max_queue_depth": resolved_max_queue,
                **st,
            },
            status=503 if cuda_fail else 200,
        )

    async def handle_synthesize(request: web.Request) -> web.Response:
        if not resolved_secret:
            return web.json_response({"error": "Engine shared secret is not configured"}, status=503)

        presented = _extract_bearer_token(request)
        if not presented or not hmac.compare_digest(presented, resolved_secret):
            return web.json_response({"error": "Unauthorized"}, status=401)

        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        text = str(payload.get("text") or "").strip()
        ref_b64 = str(payload.get("reference_wav_b64") or "").strip()
        language_id = str(payload.get("language_id") or "ja").strip() or "ja"
        if not text:
            return web.json_response({"error": "text is required"}, status=400)
        if len(text) > MAX_TEXT_LEN:
            return web.json_response({"error": f"text too long (max {MAX_TEXT_LEN})"}, status=400)
        if not ref_b64:
            return web.json_response({"error": "reference_wav_b64 is required"}, status=400)

        try:
            ref_wav = base64.b64decode(ref_b64, validate=True)
        except (binascii.Error, ValueError):
            return web.json_response({"error": "Invalid base64 reference audio"}, status=400)
        if len(ref_wav) <= 44 or len(ref_wav) > MAX_REF_BYTES:
            return web.json_response({"error": "Invalid reference audio size"}, status=400)

        try:
            exaggeration = max(0.0, min(2.0, float(payload.get("exaggeration", 0.5))))
            cfg_weight = max(0.0, min(2.0, float(payload.get("cfg_weight", 0.5))))
            speed = max(0.75, min(1.5, float(payload.get("speed", 1.0))))
        except (TypeError, ValueError):
            return web.json_response({"error": "Invalid synthesis parameter"}, status=400)

        waiting_counted = False
        async with queue_lock:
            if queue_state["active"] + queue_state["waiting"] >= resolved_max_queue + 1:
                return web.json_response(
                    {"error": "Engine busy; queue limit reached"},
                    status=429,
                    headers={"Retry-After": "5"},
                )
            queue_state["waiting"] += 1
            waiting_counted = True

        t0 = time.monotonic()
        try:
            async with sem:
                async with queue_lock:
                    if waiting_counted:
                        queue_state["waiting"] = max(0, queue_state["waiting"] - 1)
                        waiting_counted = False
                    queue_state["active"] += 1
                try:
                    loop = asyncio.get_running_loop()
                    synth_args = (text, ref_wav, language_id, exaggeration, cfg_weight)
                    if accepts_speed:
                        synth_args = (*synth_args, speed)
                    wav_bytes, watermark_tag = await loop.run_in_executor(
                        None,
                        engine.synthesize,
                        *synth_args,
                    )
                finally:
                    async with queue_lock:
                        queue_state["active"] = max(0, queue_state["active"] - 1)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        except Exception as e:
            logger.exception(f"Synthesis failed: {e}")
            return web.json_response({"error": "Synthesis failed"}, status=500)
        finally:
            if waiting_counted:
                async with queue_lock:
                    queue_state["waiting"] = max(0, queue_state["waiting"] - 1)

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return web.Response(
            body=wav_bytes,
            status=200,
            content_type="audio/wav",
            headers={
                "X-VoiceClone-Watermarked": watermark_tag,
                "X-Synthetic-Voice": "true",
                "X-Synth-Elapsed-Ms": str(elapsed_ms),
                "Cache-Control": "no-store",
            },
        )

    app = web.Application(client_max_size=24 * 1024 * 1024)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/v1/synthesize", handle_synthesize)

    idle_offload_sec = max(0, int(os.getenv("VOICE_CLONE_IDLE_OFFLOAD_SEC", "900") or 0))
    if idle_offload_sec > 0 and hasattr(engine, "offload_to_cpu"):
        async def _idle_offload_loop(app_ref: web.Application) -> None:
            try:
                while True:
                    await asyncio.sleep(60.0)
                    async with queue_lock:
                        busy = queue_state["active"] > 0 or queue_state["waiting"] > 0
                    if busy:
                        continue
                    last_u = float(getattr(engine, "last_used_monotonic", 0.0) or 0.0)
                    if last_u > 0 and (time.monotonic() - last_u) >= idle_offload_sec:
                        async with sem:
                            await asyncio.get_running_loop().run_in_executor(None, engine.offload_to_cpu)
            except asyncio.CancelledError:
                pass

        async def _start_bg(app_ref: web.Application) -> None:
            app_ref["_vc_idle_task"] = asyncio.create_task(_idle_offload_loop(app_ref))

        async def _stop_bg(app_ref: web.Application) -> None:
            t = app_ref.pop("_vc_idle_task", None)
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):
                    pass

        app.on_startup.append(_start_bg)
        app.on_cleanup.append(_stop_bg)

    return app


app = create_app()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "50041"))
    web.run_app(app, host=host, port=port, access_log=None)
