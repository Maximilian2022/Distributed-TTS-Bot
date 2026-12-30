"""TTSBot 本人限定ボイスクローン推論エンジン (RTX 3090 隔離 aiohttp HTTP サービス)。

設計原則:
- 推論専用 (`/health`, `/v1/synthesize`)。生音声の収集・選別は Master CPU 側で完結。
- `pykakasi` (GPL-3.0) / `spacy-pkuseg` を一切使用しない。
- 全出力へ AudioSeal 電子透かしを強制付与 (GPU 優先 / CPU フォールバック, `TORCH_COMPILE_DISABLE=1`)。
- 参照音声はメモリまたは `/dev/shm` 一時ファイルのみで処理し、終了時に必ず削除する。
- 参照話者特徴 (`conds`) を SHA-256 キーでメモリ LRU キャッシュし、`offload_to_cpu` 時に完全クリアする。
- `AlignmentStreamAnalyzer` の forward hook 無限蓄積リークを推論ごとに除去する。
- Ampere 以降 GPU では TF32 + `bfloat16` autocast を自動有効化 (Pascal 等 / CPU は FP32)。
- Bearer 共有シークレット未設定時はフェイルクローズ (503)。
- `Semaphore(1)` + 待機上限超過時の即時 HTTP 429 で HA 両ノード競合を防御。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
import contextlib
import hashlib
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
from typing import Any, Dict, Optional, Set, Tuple

import numpy as np
from aiohttp import web

logger = logging.getLogger("voice_clone_engine")

MODEL_REPO = "ResembleAI/chatterbox"
MODEL_REVISION = "5bb1f6ee58e50c3b8d408bc82a6d3740c2db6e18"
TARGET_SR = 24000
TARGET_RMS = 10 ** (-23.0 / 20.0)  # -23 LUFS 相当
MAX_TEXT_LEN = 300
MAX_REF_BYTES = 15 * 1024 * 1024  # 15 MB
MAX_COND_CACHE = 32
ALLOWED_PRECISION_MODES = ("auto", "fp32", "bf16_autocast", "bf16_weights", "bf16")


def _cast_t3_cond_for_dtype(t3_cond: Any, device: str, dtype: Any, torch_mod: Any) -> Any:
    """`T3Cond` の浮動小数点テンソルのみを指定 dtype/device へコピー変換する (整数テンソルは維持)。"""
    try:
        from copy import copy as _shallow_copy

        cloned = _shallow_copy(t3_cond)
        for attr in ("speaker_emb", "clap_emb", "emotion_adv", "cond_prompt_speech_emb"):
            val = getattr(cloned, attr, None)
            if val is not None and torch_mod.is_tensor(val):
                setattr(cloned, attr, val.to(device=device, dtype=dtype))
        toks = getattr(cloned, "cond_prompt_speech_tokens", None)
        if toks is not None and torch_mod.is_tensor(toks):
            setattr(cloned, "cond_prompt_speech_tokens", toks.to(device=device))
        # cond_prompt_speech_emb は prepare_conditioning で再生成できるよう None にして不整合防止
        if getattr(cloned, "cond_prompt_speech_tokens", None) is not None and hasattr(cloned, "cond_prompt_speech_emb"):
            cloned.cond_prompt_speech_emb = None
        return cloned
    except Exception:
        return t3_cond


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


def _snapshot_t3_hooks(model: Any) -> Dict[int, Tuple[Any, Set[Any]]]:
    """`t3.tfmr.layers[i].self_attn._forward_hooks` の既存キーを記録する。"""
    snap: Dict[int, Tuple[Any, Set[Any]]] = {}
    t3 = getattr(model, "t3", None)
    tfmr = getattr(t3, "tfmr", None) if t3 is not None else None
    layers = getattr(tfmr, "layers", None) if tfmr is not None else None
    if not layers:
        return snap
    for idx, layer in enumerate(layers):
        attn = getattr(layer, "self_attn", None)
        hooks = getattr(attn, "_forward_hooks", None) if attn is not None else None
        if isinstance(hooks, dict):
            snap[idx] = (hooks, set(hooks.keys()))
    return snap


def _cleanup_t3_hooks(snap: Dict[int, Tuple[Any, Set[Any]]]) -> int:
    """推論中に追加された `AlignmentStreamAnalyzer` forward hook を除去する。"""
    removed = 0
    for hooks, baseline_keys in snap.values():
        for k in list(hooks.keys()):
            if k not in baseline_keys:
                hooks.pop(k, None)
                removed += 1
    return removed


def _compute_max_new_tokens(text: str) -> int:
    """文字数に応じた適応的な最大トークン数 (短文の long_tail 暴走を抑制)。"""
    n = max(1, len(str(text or "")))
    return min(1000, max(160, n * 22 + 80))


def _format_timing_header(timing: Dict[str, Any]) -> str:
    if not timing:
        return ""
    cond_flag = "hit" if timing.get("cond_hit") else "miss"
    return (
        f"cond={timing.get('cond_ms', 0)}ms({cond_flag}) "
        f"t3={timing.get('t3_ms', 0)}ms({timing.get('tokens', 0)}tok,{timing.get('it_s', 0.0):.1f}it/s) "
        f"s3gen={timing.get('s3gen_ms', 0)}ms "
        f"wm={timing.get('wm_ms', 0)}ms({timing.get('wm_dev', 'cpu')}) "
        f"post={timing.get('post_ms', 0)}ms "
        f"prec={timing.get('prec', 'fp32')}"
    )


class ChatterboxAudioSealBackend:
    """Chatterbox Multilingual (GPU/CPU) + AudioSeal (GPU 優先 / CPU フォールバック) バックエンド。"""

    def __init__(self, vram_fraction: float = 0.33, require_cuda: bool = True):
        self.vram_fraction = max(0.1, min(0.9, float(vram_fraction)))
        self.require_cuda = bool(require_cuda)
        self.model: Any = None
        self.watermarker: Any = None
        self.device: str = "cpu"
        self.model_loaded: bool = False
        self.watermarker_loaded: bool = False
        self.watermarker_device: str = "cpu"
        self._load_error: Optional[str] = None
        self._cuda_available_cache: Optional[bool] = None
        self.offloaded_to_cpu: bool = False
        self.last_used_monotonic: float = time.monotonic()
        self.image_tag: str = str(os.getenv("VOICE_CLONE_IMAGE_TAG", "") or "")
        self.cpu_threads: int = max(1, int(os.getenv("VOICE_CLONE_CPU_THREADS", "4") or 4))
        self.precision_mode: str = str(os.getenv("VOICE_CLONE_PRECISION", "auto") or "auto").strip().lower()
        self.active_precision: str = "fp32"
        self._cond_cache: "OrderedDict[Tuple[str, float], Any]" = OrderedDict()
        self.last_timing: Dict[str, Any] = {}
        self._s3gen_bf16_disabled: bool = False

    def _resolve_precision(self, cuda_ok: bool, torch_mod: Any, mode_override: Optional[str] = None) -> str:
        mode = str(mode_override if mode_override is not None else self.precision_mode).strip().lower()
        if not cuda_ok or mode == "fp32":
            return "fp32"
        try:
            major, _minor = torch_mod.cuda.get_device_capability()
            bf16_ok = bool(getattr(torch_mod.cuda, "is_bf16_supported", lambda: False)())
        except Exception as e:
            logger.debug(f"[VoiceCloneEngine] bf16 capability probe fallback to fp32: {e}")
            return "fp32"
        if major < 8 or not bf16_ok:
            return "fp32"
        if mode == "bf16_autocast":
            return "bf16_autocast"
        if mode in ("auto", "bf16_weights", "bf16"):
            return "bf16_weights"
        return "fp32"

    def _apply_t3_weight_precision(self, precision: str, torch_mod: Any) -> str:
        t3 = getattr(self.model, "t3", None)
        if t3 is None or not hasattr(t3, "to"):
            return "fp32" if precision == "bf16_weights" else precision
        if precision == "bf16_weights":
            t3.to(dtype=torch_mod.bfloat16)
            return "bf16_weights"
        t3.to(dtype=torch_mod.float32)
        return precision

    def set_precision(self, mode: str) -> Dict[str, Any]:
        """推論精度モードを実行時に安全切替する (ベンチマーク・検証用)。"""
        clean = str(mode or "").strip().lower()
        if clean not in ALLOWED_PRECISION_MODES:
            raise ValueError(f"Unsupported precision mode: {clean}")
        self.ensure_loaded()
        self._restore_to_cuda_if_offloaded()
        import torch

        self.precision_mode = clean
        cuda_ok = (self.device == "cuda")
        target_prec = self._resolve_precision(cuda_ok, torch, mode_override=clean)
        self.active_precision = self._apply_t3_weight_precision(target_prec, torch)
        self._s3gen_bf16_disabled = False
        self._cond_cache.clear()
        if cuda_ok:
            try:
                torch.cuda.empty_cache()
            except Exception:
                pass
        logger.info(f"[VoiceCloneEngine] Switched precision mode={clean} -> active={self.active_precision}")
        return self.status()

    def offload_to_cpu(self) -> bool:
        """無通信時の VRAM 解放: モデル・透かし器を CPU へ退避し cond キャッシュを破棄して empty_cache() する。"""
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
            if self.watermarker is not None and self.watermarker_device == "cuda":
                try:
                    self.watermarker.to("cpu")
                except Exception:
                    pass
            self._cond_cache.clear()
            self.offloaded_to_cpu = True
            torch.cuda.empty_cache()
            logger.info("[VoiceCloneEngine] Offloaded model/watermarker to CPU and cleared cond cache.")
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
        # model.to("cuda") 後に t3 の重み dtype を確実に復元
        try:
            import torch
            self.active_precision = self._apply_t3_weight_precision(self.active_precision, torch)
        except Exception:
            pass
        if self.watermarker is not None and self.watermarker_device == "cuda":
            try:
                self.watermarker.to("cuda")
            except Exception as e:
                logger.warning(f"[VoiceCloneEngine] Failed to restore watermarker to CUDA; staying on CPU: {e}")
                self.watermarker_device = "cpu"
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
            try:
                torch.backends.cuda.matmul.allow_tf32 = True
                torch.backends.cudnn.allow_tf32 = True
                if hasattr(torch, "set_float32_matmul_precision"):
                    torch.set_float32_matmul_precision("high")
            except Exception as e:
                logger.debug(f"Failed to enable TF32: {e}")
        else:
            self.device = "cpu"
            try:
                torch.set_num_threads(self.cpu_threads)
            except Exception:
                pass

        self.active_precision = self._resolve_precision(cuda_ok, torch)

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
            self.active_precision = self._apply_t3_weight_precision(self.active_precision, torch)
            logger.info(
                f"Loaded Chatterbox Multilingual on {self.device} "
                f"(rev={MODEL_REVISION}, precision={self.active_precision})"
            )

        if not self.watermarker_loaded:
            wm = AudioSeal.load_generator("audioseal_wm_16bits").eval()
            if cuda_ok:
                try:
                    self.watermarker = wm.to("cuda").eval()
                    self.watermarker_device = "cuda"
                except Exception as e:
                    logger.warning(f"Failed to move AudioSeal to CUDA ({e}); falling back to CPU")
                    self.watermarker = wm.to("cpu").eval()
                    self.watermarker_device = "cpu"
            else:
                self.watermarker = wm.to("cpu").eval()
                self.watermarker_device = "cpu"
            self.watermarker_loaded = True
            logger.info(
                f"Loaded AudioSeal generator on {self.watermarker_device.upper()} (TORCH_COMPILE_DISABLE=1)"
            )

    def _get_or_prepare_conditionals(self, ref_wav_bytes: bytes, exaggeration: float) -> Tuple[Any, bool]:
        """参照音声 SHA-256 + exaggeration キーで Conditionals を LRU キャッシュする。"""
        ref_hash = hashlib.sha256(ref_wav_bytes).hexdigest()
        cache_key = (ref_hash, round(float(exaggeration), 3))
        cached = self._cond_cache.get(cache_key)
        if cached is not None:
            self._cond_cache.move_to_end(cache_key)
            self.model.conds = cached
            return cached, True

        shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
        with tempfile.TemporaryDirectory(prefix="vc_ref_", dir=shm_dir) as tmpdir:
            ref_path = Path(tmpdir) / "ref.wav"
            ref_path.write_bytes(ref_wav_bytes)
            try:
                self.model.prepare_conditionals(str(ref_path), exaggeration=float(exaggeration))
            finally:
                try:
                    ref_path.unlink(missing_ok=True)
                except OSError:
                    pass
        conds = getattr(self.model, "conds", None)
        if conds is not None:
            self._cond_cache[cache_key] = conds
            self._cond_cache.move_to_end(cache_key)
            while len(self._cond_cache) > MAX_COND_CACHE:
                self._cond_cache.popitem(last=False)
        return conds, False

    def _apply_audioseal(self, wav_tensor: Any, sr: int, torch_mod: Any) -> np.ndarray:
        """GPU 優先で AudioSeal 電子透かしを付与し、失敗時のみ CPU へ自動フォールバックする。"""
        wav_f32 = wav_tensor.detach().to(dtype=torch_mod.float32)
        if wav_f32.ndim == 1:
            wav_batch = wav_f32.unsqueeze(0).unsqueeze(0)
        elif wav_f32.ndim == 2:
            wav_batch = wav_f32[:1].unsqueeze(0)
        else:
            wav_batch = wav_f32[:1, :1]

        target_dev = self.watermarker_device if self.watermarker_device in ("cuda", "cpu") else "cpu"
        try:
            wb = wav_batch.to(target_dev)
            with torch_mod.inference_mode():
                wm = self.watermarker.get_watermark(wb, sr)
                marked = (wb + wm).squeeze().detach().to("cpu", dtype=torch_mod.float32).numpy()
            return marked
        except Exception as e:
            if target_dev == "cuda":
                logger.warning(f"[VoiceCloneEngine] AudioSeal CUDA error ({e}); falling back to CPU.")
                self.watermarker = self.watermarker.to("cpu").eval()
                self.watermarker_device = "cpu"
                wb_cpu = wav_batch.to("cpu")
                with torch_mod.inference_mode():
                    wm = self.watermarker.get_watermark(wb_cpu, sr)
                    return (wb_cpu + wm).squeeze().detach().to("cpu", dtype=torch_mod.float32).numpy()
            raise

    def synthesize(
        self,
        text: str,
        ref_wav_bytes: bytes,
        language_id: str = "ja",
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
        speed: float = 1.0,
    ) -> Tuple[bytes, str]:
        """参照音声を `/dev/shm` 一時ファイル or LRU キャッシュで扱い、高速推論 + AudioSeal 付与で WAV を返す。"""
        self.ensure_loaded()
        self._restore_to_cuda_if_offloaded()
        self.last_used_monotonic = time.monotonic()
        import torch
        import torch.nn.functional as F

        use_fast_path = (
            hasattr(self.model, "prepare_conditionals")
            and hasattr(self.model, "t3")
            and hasattr(self.model, "s3gen")
            and hasattr(self.model, "tokenizer")
        )

        try:
            if use_fast_path:
                from chatterbox.mtl_tts import punc_norm
                try:
                    from chatterbox.models.s3tokenizer import drop_invalid_tokens
                except Exception:
                    def drop_invalid_tokens(x: Any) -> Any:
                        return x[x < 6561]

                t_start = time.monotonic()
                conds, cond_hit = self._get_or_prepare_conditionals(ref_wav_bytes, exaggeration)
                t_cond = time.monotonic()

                norm_text = punc_norm(text)
                lang = language_id.lower() if language_id else None
                text_tokens = self.model.tokenizer.text_to_tokens(norm_text, language_id=lang).to(self.device)
                text_tokens = torch.cat([text_tokens, text_tokens], dim=0)
                sot = self.model.t3.hp.start_text_token
                eot = self.model.t3.hp.stop_text_token
                text_tokens = F.pad(text_tokens, (1, 0), value=sot)
                text_tokens = F.pad(text_tokens, (0, 1), value=eot)

                use_bf16_autocast = (self.device == "cuda" and self.active_precision == "bf16_autocast")
                use_bf16_weights = (self.device == "cuda" and self.active_precision == "bf16_weights")
                amp_ctx = (
                    torch.amp.autocast("cuda", dtype=torch.bfloat16)
                    if use_bf16_autocast
                    else contextlib.nullcontext()
                )
                max_new_tokens = _compute_max_new_tokens(text)

                t3_cond_in = (
                    _cast_t3_cond_for_dtype(conds.t3, self.device, torch.bfloat16, torch)
                    if use_bf16_weights
                    else _cast_t3_cond_for_dtype(conds.t3, self.device, torch.float32, torch)
                )

                hook_snap = _snapshot_t3_hooks(self.model)
                t_t3_0 = time.monotonic()
                try:
                    with torch.inference_mode():
                        if use_bf16_weights:
                            try:
                                speech_tokens = self.model.t3.inference(
                                    t3_cond=t3_cond_in,
                                    text_tokens=text_tokens,
                                    max_new_tokens=max_new_tokens,
                                    temperature=0.8,
                                    cfg_weight=float(cfg_weight),
                                    repetition_penalty=2.0,
                                    min_p=0.05,
                                    top_p=1.0,
                                )
                            except Exception as t3_err:
                                logger.warning(
                                    f"[VoiceCloneEngine] t3 bf16_weights error ({t3_err}); falling back to fp32."
                                )
                                _cleanup_t3_hooks(hook_snap)
                                self.model.t3.to(dtype=torch.float32)
                                self.active_precision = "fp32"
                                use_bf16_weights = False
                                t3_cond_fp32 = _cast_t3_cond_for_dtype(conds.t3, self.device, torch.float32, torch)
                                hook_snap = _snapshot_t3_hooks(self.model)
                                speech_tokens = self.model.t3.inference(
                                    t3_cond=t3_cond_fp32,
                                    text_tokens=text_tokens,
                                    max_new_tokens=max_new_tokens,
                                    temperature=0.8,
                                    cfg_weight=float(cfg_weight),
                                    repetition_penalty=2.0,
                                    min_p=0.05,
                                    top_p=1.0,
                                )
                        else:
                            with amp_ctx:
                                speech_tokens = self.model.t3.inference(
                                    t3_cond=t3_cond_in,
                                    text_tokens=text_tokens,
                                    max_new_tokens=max_new_tokens,
                                    temperature=0.8,
                                    cfg_weight=float(cfg_weight),
                                    repetition_penalty=2.0,
                                    min_p=0.05,
                                    top_p=1.0,
                                )
                finally:
                    _cleanup_t3_hooks(hook_snap)
                t_t3_1 = time.monotonic()

                num_tokens = int(speech_tokens.shape[-1]) if hasattr(speech_tokens, "shape") else 0
                speech_tokens = drop_invalid_tokens(speech_tokens[0]).to(self.device)

                t_s3_0 = time.monotonic()
                with torch.inference_mode():
                    if use_bf16_autocast and not self._s3gen_bf16_disabled:
                        try:
                            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                                wav_tensor, _ = self.model.s3gen.inference(
                                    speech_tokens=speech_tokens,
                                    ref_dict=conds.gen,
                                )
                        except Exception as s3_err:
                            logger.warning(
                                f"[VoiceCloneEngine] s3gen bf16_autocast error ({s3_err}); disabling bf16 for s3gen and retrying in FP32."
                            )
                            self._s3gen_bf16_disabled = True
                            wav_tensor, _ = self.model.s3gen.inference(
                                speech_tokens=speech_tokens,
                                ref_dict=conds.gen,
                            )
                    else:
                        wav_tensor, _ = self.model.s3gen.inference(
                            speech_tokens=speech_tokens,
                            ref_dict=conds.gen,
                        )
                t_s3_1 = time.monotonic()

                sr = int(getattr(self.model, "sr", TARGET_SR))
                t_wm_0 = time.monotonic()
                marked = self._apply_audioseal(wav_tensor, sr, torch)
                t_wm_1 = time.monotonic()

                wav_bytes = _normalize_wav_24k_mono(marked, sr)
                wav_bytes = self._apply_speed_atempo(wav_bytes, speed)
                t_end = time.monotonic()

                t3_ms = int((t_t3_1 - t_t3_0) * 1000)
                it_s = (num_tokens / max(1e-4, (t_t3_1 - t_t3_0))) if num_tokens > 0 else 0.0
                self.last_timing = {
                    "cond_ms": int((t_cond - t_start) * 1000),
                    "cond_hit": cond_hit,
                    "t3_ms": t3_ms,
                    "s3gen_ms": int((t_s3_1 - t_s3_0) * 1000),
                    "wm_ms": int((t_wm_1 - t_wm_0) * 1000),
                    "post_ms": int((t_end - t_wm_1) * 1000),
                    "total_ms": int((t_end - t_start) * 1000),
                    "tokens": num_tokens,
                    "it_s": round(it_s, 2),
                    "prec": self.active_precision,
                    "wm_dev": self.watermarker_device,
                }
                logger.info(
                    f"[VoiceCloneEngine] synth ok total={self.last_timing['total_ms']}ms "
                    f"{_format_timing_header(self.last_timing)}"
                )
                return wav_bytes, "audioseal-v1"

            # モック・非標準モデル用フォールバック
            shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
            with tempfile.TemporaryDirectory(prefix="vc_ref_", dir=shm_dir) as tmpdir:
                ref_path = Path(tmpdir) / "ref.wav"
                ref_path.write_bytes(ref_wav_bytes)
                try:
                    t_start = time.monotonic()
                    with torch.inference_mode():
                        wav_tensor = self.model.generate(
                            text,
                            audio_prompt_path=str(ref_path),
                            language_id=language_id,
                            exaggeration=float(exaggeration),
                            cfg_weight=float(cfg_weight),
                        )
                    sr = int(getattr(self.model, "sr", TARGET_SR))
                    marked = self._apply_audioseal(wav_tensor, sr, torch)
                    wav_bytes = _normalize_wav_24k_mono(marked, sr)
                    wav_bytes = self._apply_speed_atempo(wav_bytes, speed)
                    self.last_timing = {
                        "cond_ms": 0,
                        "cond_hit": False,
                        "t3_ms": 0,
                        "s3gen_ms": 0,
                        "wm_ms": 0,
                        "post_ms": 0,
                        "total_ms": int((time.monotonic() - t_start) * 1000),
                        "tokens": 0,
                        "it_s": 0.0,
                        "prec": self.active_precision,
                        "wm_dev": self.watermarker_device,
                    }
                    return wav_bytes, "audioseal-v1"
                finally:
                    try:
                        ref_path.unlink(missing_ok=True)
                    except OSError:
                        pass
        except Exception as e:
            oom_cls = getattr(torch.cuda, "OutOfMemoryError", None)
            if self.device == "cuda" and oom_cls is not None and isinstance(e, oom_cls):
                logger.warning("[VoiceCloneEngine] CUDA OOM detected; clearing cond cache and calling empty_cache().")
                self._cond_cache.clear()
                try:
                    torch.cuda.empty_cache()
                except Exception:
                    pass
            raise

    def status(self) -> dict:
        cuda_avail = self._probe_cuda_available()
        vram_alloc_mb = 0.0
        vram_resv_mb = 0.0
        if cuda_avail:
            try:
                import torch

                vram_alloc_mb = round(torch.cuda.memory_allocated() / (1024 * 1024), 1)
                vram_resv_mb = round(torch.cuda.memory_reserved() / (1024 * 1024), 1)
            except Exception:
                pass
        return {
            "device": "cuda" if cuda_avail else "cpu",
            "cuda_required": self.require_cuda,
            "cuda_available": cuda_avail,
            "model_repo": MODEL_REPO,
            "model_revision": MODEL_REVISION,
            "model_loaded": self.model_loaded,
            "watermarker_loaded": self.watermarker_loaded,
            "watermarker_device": self.watermarker_device,
            "precision": self.active_precision,
            "cond_cache_size": len(self._cond_cache),
            "vram_allocated_mb": vram_alloc_mb,
            "vram_reserved_mb": vram_resv_mb,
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
        headers = {
            "X-VoiceClone-Watermarked": watermark_tag,
            "X-Synthetic-Voice": "true",
            "X-Synth-Elapsed-Ms": str(elapsed_ms),
            "Cache-Control": "no-store",
        }
        timing_hdr = _format_timing_header(getattr(engine, "last_timing", {}) or {})
        if timing_hdr:
            headers["X-VoiceClone-Timing"] = timing_hdr
        return web.Response(
            body=wav_bytes,
            status=200,
            content_type="audio/wav",
            headers=headers,
        )

    async def handle_precision(request: web.Request) -> web.Response:
        if not resolved_secret:
            return web.json_response({"error": "Engine shared secret is not configured"}, status=503)
        presented = _extract_bearer_token(request)
        if not presented or not hmac.compare_digest(presented, resolved_secret):
            return web.json_response({"error": "Unauthorized"}, status=401)
        if not hasattr(engine, "set_precision"):
            return web.json_response({"error": "Precision switching not supported"}, status=501)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        mode = str(payload.get("precision") or "").strip().lower()
        if mode not in ALLOWED_PRECISION_MODES:
            return web.json_response({"error": f"Invalid precision: {mode}"}, status=400)
        async with sem:
            try:
                st = await asyncio.get_running_loop().run_in_executor(None, engine.set_precision, mode)
            except ValueError as e:
                return web.json_response({"error": str(e)}, status=400)
            except Exception as e:
                logger.exception(f"Precision switch failed: {e}")
                return web.json_response({"error": "Precision switch failed"}, status=500)
        return web.json_response({"success": True, **st})

    app = web.Application(client_max_size=24 * 1024 * 1024)
    app.router.add_get("/health", handle_health)
    app.router.add_post("/v1/synthesize", handle_synthesize)
    app.router.add_post("/v1/precision", handle_precision)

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
