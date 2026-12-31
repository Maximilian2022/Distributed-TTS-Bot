"""Irodori-TTS v5 Small (MeanFlow 4 ステップ) ボイスクローンバックエンド。

- 日本語専用・漢字かな混じりの原文をそのまま読むため、かな変換前の `raw_text` を使用する (`prefers_raw_text`)。
- 高速化の要点:
  - 軽量デコーダー (24 kHz) を使用する。標準デコーダーは音声長 (1 フレーム単位) ごとに準備が走る。
  - `IRODORI_AUTOTUNE=off` (Dockerfile で設定)。未収録 GPU では新しい長さのたびに約 4 秒の計測が走るため。
  - 起動時に代表的な長さで `warmup()` し、CUDA Graph を事前に作成する。
- CUDA Graph を使えるのは RTX 30 世代以降だけで、それより古い GPU では本体側が自動で通常の推論に切り替える。
- `VOICE_CLONE_REQUIRE_CUDA=0` で GPU がなければ CPU (fp32) で動かす。スレッド数は `VOICE_CLONE_CPU_THREADS`。
- 参照音声は `/dev/shm` に一時展開して即時削除し、潜在表現のみをメモリ LRU に保持する。
- 全出力に SilentCipher 電子透かしを付与する。透かし器を読み込めない場合は合成を拒否する。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

logger = logging.getLogger("voice_clone_engine")

MODEL_REPO = "Aratako/Irodori-TTS-v5-Small-MF"
MODEL_REVISION = "c11b228953b63bd2d6eaaa214045988ed954c42e"
CODEC_REPO = "Aratako/Semantic-DACVAE-Japanese-32dim-Fast-Decoder"
CODEC_REVISION = "07a777cadedefe89c69a542abf3299b9f90e98c0"
MAX_REF_CACHE = 32
WARMUP_REF_SEC = 14.2
WARMUP_TEXTS = (
    "はい",
    "了解です",
    "ちょっと待ってね",
    "今日の夜、何時から始める？",
    "誰か手伝ってくれる人いませんか",
    "明日の会議は、十時からに変更になりました。",
    "その装備、強化するより新しく作り直した方が安いと思うよ",
    "昨日買ったばかりのイヤホン、もう片方なくしちゃったんだけど、どこかで見なかった？",
    "パソコンが急に再起動したんだけど、これって熱のせいなのかな。最近ずっとファンの音がうるさくて気になってたんだよね",
    "新しいモデルに変えたら、読み上げがかなり速くなるらしいよ。声もちゃんと似てるなら、このまま切り替えてもいいかなと思ってるんだけど、みんなはどう思う？",
)


class _MemoryReferenceCache:
    """参照音声の潜在表現 LRU。キーは内容の SHA-256 (ファイル名) なので、元ファイル削除後も有効。"""

    def __init__(self, encode: Callable[..., Any], max_entries: int = MAX_REF_CACHE) -> None:
        self._encode = encode
        self._max = max_entries
        self._entries: "OrderedDict[Tuple[Any, ...], Any]" = OrderedDict()
        self.last_hit = False

    def __len__(self) -> int:
        return len(self._entries)

    def encode(
        self,
        codec: Any,
        wav_paths: List[str],
        *,
        before_encode: Optional[Callable[[], None]] = None,
        **options: Any,
    ) -> Any:
        key = (tuple(os.path.basename(p) for p in wav_paths), json.dumps(options, sort_keys=True))
        self.last_hit = key in self._entries
        if self.last_hit:
            self._entries.move_to_end(key)
        else:
            if before_encode is not None:
                before_encode()
            self._entries[key] = self._encode(codec, wav_paths, **options)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)
        return self._entries[key]


def _patch_low_peak_load(inference_runtime: Any) -> None:
    """重みを CPU 上で fp16 に変換してから GPU へ載せる。

    本体は fp32 のまま載せてから変換するため、読み込み時だけ約 5 GB の VRAM を使い、空きの少ない GPU で失敗する。
    """
    original = inference_runtime.move_module
    if getattr(original, "_low_peak", False):
        return

    def move_module(module: Any, *, device: Any, dtype: Any) -> Any:
        import torch

        original(module, device=torch.device("cpu"), dtype=dtype)
        return original(module, device=device, dtype=dtype)

    move_module._low_peak = True  # type: ignore[attr-defined]
    inference_runtime.move_module = move_module


class IrodoriBackend:
    """`ChatterboxAudioSealBackend` と同じ呼び出し規約を持つ Irodori-TTS バックエンド。

    CPU 退避 (`offload_to_cpu`) は意図的に持たない。復帰時に CUDA Graph の再作成で約 12 秒止まるため、
    常駐させて応答速度を優先する。
    """

    prefers_raw_text = True

    def __init__(
        self,
        normalize_wav: Callable[[np.ndarray, int], bytes],
        vram_fraction: float = 0.33,
        require_cuda: bool = True,
    ) -> None:
        self._normalize_wav = normalize_wav
        self.vram_fraction = vram_fraction
        self.require_cuda = require_cuda
        self.cpu_threads = max(1, int(os.getenv("VOICE_CLONE_CPU_THREADS", "4") or 4))
        self.device = "cuda"
        self.precision = "fp16"
        self.runtime: Any = None
        self.model_loaded = False
        self.warmed_up = False
        self.load_error: Optional[str] = None
        self.last_timing: Dict[str, Any] = {}
        self.last_used_monotonic = 0.0
        self._ref_cache: Optional[_MemoryReferenceCache] = None

    # ------------------------------------------------------------------ 読み込み

    def ensure_loaded(self) -> None:
        if self.model_loaded:
            return
        try:
            import torch

            if torch.cuda.is_available():
                self.device, self.precision = "cuda", "fp16"
                torch.cuda.set_per_process_memory_fraction(max(0.1, min(0.9, float(self.vram_fraction))))
            elif self.require_cuda:
                raise RuntimeError("CUDA is required (VOICE_CLONE_REQUIRE_CUDA=1) but unavailable")
            else:
                self.device, self.precision = "cpu", "fp32"
                torch.set_num_threads(self.cpu_threads)

            from huggingface_hub import hf_hub_download, snapshot_download
            from irodori_tts import inference_runtime
            from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey
            from irodori_tts.reference import encode_reference_wavs

            def _fetch(fn: Callable[..., str], **kwargs: Any) -> str:
                try:
                    return fn(local_files_only=True, **kwargs)
                except Exception:
                    logger.info(f"Model cache miss for {kwargs['repo_id']}; downloading once...")
                    return fn(**kwargs)

            t0 = time.monotonic()
            model_dir = _fetch(
                snapshot_download,
                repo_id=MODEL_REPO,
                revision=MODEL_REVISION,
                allow_patterns=["model.safetensors", "tokenizer/*"],
            )
            codec_path = _fetch(
                hf_hub_download, repo_id=CODEC_REPO, revision=CODEC_REVISION, filename="weights.pth"
            )
            if self.device == "cuda":
                _patch_low_peak_load(inference_runtime)
            runtime = InferenceRuntime.from_key(
                RuntimeKey(
                    checkpoint=os.path.join(model_dir, "model.safetensors"),
                    codec_repo=codec_path,
                    model_device=self.device,
                    codec_device=self.device,
                    model_precision=self.precision,
                    codec_precision=self.precision,
                )
            )
            if not runtime.watermarker.ready:
                raise RuntimeError("SilentCipher watermarker is unavailable; refusing to synthesize")
            self._ref_cache = _MemoryReferenceCache(encode_reference_wavs)
            runtime._reference_wavs = self._ref_cache
            self.runtime = runtime
            self.model_loaded = True
            self.load_error = None
            logger.info(f"Loaded {MODEL_REPO} on {self.device} ({self.precision}) in {time.monotonic() - t0:.1f}s")
        except Exception as e:
            self.load_error = f"{type(e).__name__}: {e}"[:200]
            raise

    def warmup(self) -> None:
        """代表的な長さの文を合成し、初回だけ遅いカーネル準備と CUDA Graph 作成を済ませる。"""
        self.ensure_loaded()
        t0 = time.monotonic()
        t = np.arange(int(24000 * WARMUP_REF_SEC)) / 24000.0
        tone = 0.1 * np.sin(2 * np.pi * 150.0 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3.0 * t))
        ref = self._normalize_wav(tone.astype(np.float32), 24000)
        try:
            if self.device == "cpu":
                # CPU にはグラフの事前作成がないため、短い文だけで済ませる
                for text in WARMUP_TEXTS[:3]:
                    self.synthesize(text, ref)
            else:
                # 2 周目で初めて作成されるグラフがあるため 2 回流す
                for _ in range(2):
                    for text in WARMUP_TEXTS:
                        self.synthesize(text, ref)
        finally:
            if self._ref_cache is not None:
                self._ref_cache._entries.clear()
            self.last_timing = {}
        import torch

        # グラフ作成時の一時領域を返却し、同居する他エンジンの VRAM を圧迫しない
        if self.device == "cuda":
            torch.cuda.empty_cache()
        self.warmed_up = True
        logger.info(f"Irodori warmup finished in {time.monotonic() - t0:.1f}s")

    # ------------------------------------------------------------------ 合成

    def synthesize(
        self,
        text: str,
        ref_wav_bytes: bytes,
        language_id: str = "ja",
        exaggeration: float = 0.5,
        cfg_weight: float = 0.5,
        speed: float = 1.0,
    ) -> Tuple[bytes, str]:
        """参照音声の声で `text` を合成する。`exaggeration` / `cfg_weight` は互換のため受け取るが使用しない。"""
        self.ensure_loaded()
        self.last_used_monotonic = time.monotonic()
        from irodori_tts.inference_runtime import SamplingRequest

        t_start = time.monotonic()
        shm_dir = "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None
        with tempfile.TemporaryDirectory(prefix="vc_ref_", dir=shm_dir) as tmpdir:
            ref_path = os.path.join(tmpdir, hashlib.sha256(ref_wav_bytes).hexdigest() + ".wav")
            with open(ref_path, "wb") as f:
                f.write(ref_wav_bytes)
            result = self.runtime.synthesize(
                SamplingRequest(
                    text=text,
                    ref_wavs=[ref_path],
                    duration_scale=1.0 / max(0.75, min(1.5, float(speed or 1.0))),
                )
            )
        t_synth = time.monotonic()
        audio = result.audio.float().cpu().numpy().reshape(-1)
        wav_bytes = self._normalize_wav(audio, int(result.sample_rate))
        t_end = time.monotonic()

        stages = {name: seconds * 1000.0 for name, seconds in result.stage_timings}
        self.last_timing = {
            "backend": "irodori",
            "cond_hit": bool(self._ref_cache and self._ref_cache.last_hit),
            "cond_ms": int(stages.get("prepare_reference", 0)),
            "dur_ms": int(stages.get("predict_duration", 0)),
            "sample_ms": int(stages.get("sample_meanflow", 0)),
            "decode_ms": int(stages.get("decode_latent", 0)),
            "wm_ms": int(stages.get("silentcipher_watermark", 0)),
            "post_ms": int((t_end - t_synth) * 1000),
            "total_ms": int((t_end - t_start) * 1000),
            "audio_dur": round(audio.size / float(max(1, result.sample_rate)), 2),
        }
        logger.info(f"[Irodori] synth ok {format_timing(self.last_timing)}")
        return wav_bytes, "silentcipher-v1"

    # ------------------------------------------------------------------ 状態

    def status(self) -> Dict[str, Any]:
        cuda_avail, alloc_mb, resv_mb = False, 0.0, 0.0
        try:
            import torch

            cuda_avail = bool(torch.cuda.is_available())
            if cuda_avail:
                alloc_mb = round(torch.cuda.memory_allocated() / 1048576, 1)
                resv_mb = round(torch.cuda.memory_reserved() / 1048576, 1)
        except Exception:
            pass
        return {
            "engine_model": "irodori",
            "device": "cuda" if cuda_avail else "cpu",
            "cuda_required": self.require_cuda,
            "cuda_available": cuda_avail,
            "model_repo": MODEL_REPO,
            "model_revision": MODEL_REVISION,
            "model_loaded": self.model_loaded,
            "warmed_up": self.warmed_up,
            "watermarker_loaded": bool(self.runtime is not None and self.runtime.watermarker.ready),
            "watermarker_device": self.device if self.model_loaded else "",
            "precision": self.precision,
            "cond_cache_size": len(self._ref_cache) if self._ref_cache is not None else 0,
            "vram_allocated_mb": alloc_mb,
            "vram_reserved_mb": resv_mb,
            "offloaded_to_cpu": False,
            "image_tag": os.getenv("VOICE_CLONE_IMAGE_TAG", ""),
            "load_error": self.load_error,
        }


def format_timing(t: Dict[str, Any]) -> str:
    return (
        f"total={t['total_ms']}ms cond={t['cond_ms']}ms({'hit' if t['cond_hit'] else 'miss'}) "
        f"dur={t['dur_ms']}ms sample={t['sample_ms']}ms decode={t['decode_ms']}ms "
        f"wm={t['wm_ms']}ms post={t['post_ms']}ms audio={t['audio_dur']}s"
    )
