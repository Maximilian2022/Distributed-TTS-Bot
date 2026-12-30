"""TTSBot 本人限定ボイスクローン推論エンジン (RTX 3090 隔離 aiohttp HTTP サービス)。

設計原則:
- 推論専用 (`/health`, `/v1/synthesize`)。生音声の収集・選別は Master CPU 側で完結。
- `pykakasi` (GPL-3.0) / `spacy-pkuseg` を一切使用しない。
- 全出力へ AudioSeal 電子透かしを強制付与 (GPU 優先 / CPU フォールバック)。
- 参照音声はメモリまたは `/dev/shm` 一時ファイルのみで処理し、終了時に必ず削除する。
- 参照話者特徴 (`conds`) を SHA-256 キーでメモリ LRU キャッシュし、`offload_to_cpu` 時に完全クリアする。
- 自前 30 層 Llama デコーダ (`_CustomLlamaT3Runner`) + 3 ヘッド軽量アライメント監視 (`_LightweightAlignmentGuard`) + 手動 `torch.cuda.CUDAGraph()` (512 / 1024 の 2 段階固定長キャッシュ) に対応。
- 既定は安全な `legacy` (`AlignmentStreamAnalyzer` 有効・forward hook リーク毎推論除去) + S3Gen `n_cfm_timesteps=6`。
- 全 GPU 操作 (`synthesize`, `set_tuning`, `bench_step`, `offload_to_cpu`) を専用単一スレッド executor へ集約。
- 認証付き `GET /v1/diagnostics` と `POST /v1/bench_step` (teacher forcing + CUDA Event + parity 検証) を提供。
- Bearer 共有シークレット未設定時はフェイルクローズ (503)。
- `Semaphore(1)` + 待機上限超過時の即時 HTTP 429 で HA 両ノード競合を防御。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
import concurrent.futures
import contextlib
import hashlib
import hmac
import inspect
import io
import logging
import math
import os
import re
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
ALLOWED_T3_BACKENDS = ("auto", "cudagraph", "cudagraphs", "fast_eager", "sdpa", "legacy")
DEFAULT_S3GEN_STEPS = 6
MIN_S3GEN_STEPS = 2
MAX_S3GEN_STEPS = 20
T3_STATIC_CACHE_MAX_LEN = 1280
T3_FAST_MAX_LEN = 512
T3_FAST_LONG_MAX_LEN = 1024
T3_FAST_BUCKETS = (T3_FAST_MAX_LEN, T3_FAST_LONG_MAX_LEN)
LLAMA_ALIGNED_HEADS = ((12, 15), (13, 11), (9, 2))


class T3SequenceTooLongError(ValueError):
    """高速経路の固定長キャッシュに収まらない入力 (異常ではないため高速経路は無効化しない)。"""


def _plan_t3_fast_length(prefill_len: int, text_tok: int, max_new_tokens: int) -> Tuple[int, int]:
    """固定長キャッシュの段階と生成上限を決め `(max_len, max_new_tokens)` を返す。

    `max_new_tokens` は暴走防止用の緩い上限で、実際の生成量 (実測で最大 12 tok/text_tok 程度、
    長い文ほど小さい) より大幅に大きい。現実的な必要量が収まる最小の段階を選び、上限はその残量へ切り詰める。
    """
    needed = min(int(max_new_tokens), int(text_tok) * 9 + 60)
    for max_len in T3_FAST_BUCKETS:
        budget = max_len - int(prefill_len)
        if budget >= needed:
            return max_len, min(int(max_new_tokens), budget)
    raise T3SequenceTooLongError(
        f"Sequence {prefill_len}+{needed} exceeds fast T3 limit {T3_FAST_BUCKETS[-1]}"
    )


def _rotate_half(x: Any, torch_mod: Any) -> Any:
    x1 = x[..., : x.shape[-1] // 2]
    x2 = x[..., x.shape[-1] // 2 :]
    return torch_mod.cat((-x2, x1), dim=-1)


def _apply_rope(q: Any, k: Any, cos: Any, sin: Any, torch_mod: Any) -> Tuple[Any, Any]:
    q_embed = (q * cos) + (_rotate_half(q, torch_mod) * sin)
    k_embed = (k * cos) + (_rotate_half(k, torch_mod) * sin)
    return q_embed, k_embed


class _LightweightAlignmentGuard:
    """本家 `AlignmentStreamAnalyzer` と同一ロジックの軽量 CPU アライメント監視 (SDPA / CUDAGraph 共用)。"""

    def __init__(self, text_tokens_slice: Tuple[int, int], eos_idx: int, torch_mod: Any):
        i, j = int(text_tokens_slice[0]), int(text_tokens_slice[1])
        self.text_tokens_slice = (i, j)
        self.text_len = max(0, j - i)
        self.eos_idx = int(eos_idx)
        self._torch = torch_mod
        self.alignment = torch_mod.zeros((0, self.text_len), dtype=torch_mod.float32)
        self.curr_frame_pos = 0
        self.text_position = 0
        self.started = False
        self.started_at: Optional[int] = None
        self.complete = False
        self.completed_at: Optional[int] = None
        self.generated_tokens = []
        self.last_reason: str = ""

    def step(self, logits: Any, align_chunk_cpu: Any, next_token: Optional[int] = None) -> Any:
        torch_mod = self._torch
        if self.text_len <= 0:
            return logits
        if logits.dim() == 1:
            logits = logits.unsqueeze(0)

        a_chunk = align_chunk_cpu.detach().to(device="cpu", dtype=torch_mod.float32).clone()
        if a_chunk.ndim == 1:
            a_chunk = a_chunk.unsqueeze(0)
        # 単調マスク
        if self.curr_frame_pos + 1 < a_chunk.shape[1]:
            a_chunk[:, self.curr_frame_pos + 1 :] = 0.0

        self.alignment = torch_mod.cat((self.alignment, a_chunk), dim=0)
        A = self.alignment
        T, S = int(A.shape[0]), int(A.shape[1])

        cur_text_posn = int(a_chunk[-1].argmax().item())
        discontinuity = not (-4 < cur_text_posn - self.text_position < 7)
        if not discontinuity:
            self.text_position = cur_text_posn

        # false_start 判定 (本家同一)
        try:
            a_tail = A[-2:, -2:].max().item() if (T >= 1 and S >= 1) else 0.0
            a_head = A[:, : min(4, S)].max().item() if (T >= 1 and S >= 1) else 1.0
            false_start = (not self.started) and (a_tail > 0.1 or a_head < 0.5)
        except Exception:
            false_start = False
        self.started = not false_start
        if self.started and self.started_at is None:
            self.started_at = T

        self.complete = self.complete or (self.text_position >= S - 3)
        if self.complete and self.completed_at is None:
            self.completed_at = T

        long_tail = False
        alignment_repetition = False
        if self.complete and self.completed_at is not None and self.completed_at < T:
            long_tail = bool((A[self.completed_at :, -3:].sum(dim=0).max().item() >= 5.0))
            if S > 5:
                alignment_repetition = bool((A[self.completed_at :, :-5].max(dim=1).values.sum().item() > 5.0))

        if next_token is not None:
            tok_id = int(next_token)
            self.generated_tokens.append(tok_id)
            if len(self.generated_tokens) > 8:
                self.generated_tokens = self.generated_tokens[-8:]

        # 本家同一の 2x 連続リピート検出
        token_repetition = len(self.generated_tokens) >= 3 and len(set(self.generated_tokens[-2:])) == 1

        # 早切れ抑制
        if cur_text_posn < S - 3 and S > 5:
            logits[..., self.eos_idx] = -32768.0

        # 暴走・反復時の強制 EOS
        if long_tail or alignment_repetition or token_repetition:
            self.last_reason = (
                f"long_tail={long_tail},align_rep={alignment_repetition},tok_rep={token_repetition}"
            )
            logger.warning(f"[VoiceCloneEngine] LightAlign forcing EOS ({self.last_reason}) at frame {self.curr_frame_pos}")
            logits = logits.new_full(logits.shape, -32768.0)
            logits[..., self.eos_idx] = 32768.0

        self.curr_frame_pos += 1
        return logits


class _CustomLlamaT3Runner:
    """`transformers` オーバーヘッド・`torch.compile` を完全回避する自前 30 層 Llama デコーダ + 手動 CUDAGraph。"""

    def __init__(self, t3: Any, max_len: int, device: str, dtype: Any, torch_mod: Any):
        self.t3 = t3
        self.tfmr = t3.tfmr
        self.cfg = self.tfmr.config
        self.max_len = int(max_len)
        self.device = str(device)
        self.dtype = dtype
        self._torch = torch_mod
        self.hidden_size = int(self.cfg.hidden_size)
        self.num_heads = int(self.cfg.num_attention_heads)
        self.num_kv_heads = int(getattr(self.cfg, "num_key_value_heads", self.num_heads))
        self.head_dim = int(getattr(self.cfg, "head_dim", self.hidden_size // self.num_heads))
        self.num_kv_groups = max(1, self.num_heads // max(1, self.num_kv_heads))
        self.inv_sqrt_d = 1.0 / math.sqrt(float(self.head_dim))
        self.layers = list(self.tfmr.layers)
        self.num_layers = len(self.layers)
        self.vocab_size = int(t3.speech_head.out_features)
        self.is_cuda = self.device.startswith("cuda")

        # 対象 (layer_idx, head_idx) マップ: layer_idx -> [(buf_idx, head_idx), ...]
        self.aligned_by_layer: Dict[int, list] = {}
        for buf_idx, (li, hi) in enumerate(LLAMA_ALIGNED_HEADS):
            if 0 <= li < self.num_layers and 0 <= hi < self.num_heads:
                self.aligned_by_layer.setdefault(li, []).append((buf_idx, hi))
        self.num_aligned = len(LLAMA_ALIGNED_HEADS)

        # RoPE cos/sin テーブル事前計算
        with torch_mod.no_grad():
            dummy_x = torch_mod.zeros((1, self.max_len, self.hidden_size), device=self.device, dtype=self.dtype)
            pos_ids = torch_mod.arange(self.max_len, device=self.device, dtype=torch_mod.long).unsqueeze(0)
            cos, sin = self.tfmr.rotary_emb(dummy_x, pos_ids)
            if cos.ndim == 3:
                cos = cos.squeeze(0)
            if sin.ndim == 3:
                sin = sin.squeeze(0)
            self.cos_table = cos.to(device=self.device, dtype=self.dtype).contiguous()
            self.sin_table = sin.to(device=self.device, dtype=self.dtype).contiguous()

            # 固定 KV キャッシュ (長さ max_len) と I/O バッファ
            self.k_caches = [
                torch_mod.zeros((2, self.num_kv_heads, self.max_len, self.head_dim), device=self.device, dtype=self.dtype)
                for _ in range(self.num_layers)
            ]
            self.v_caches = [
                torch_mod.zeros((2, self.num_kv_heads, self.max_len, self.head_dim), device=self.device, dtype=self.dtype)
                for _ in range(self.num_layers)
            ]
            self.step_embed_buf = torch_mod.zeros((2, 1, self.hidden_size), device=self.device, dtype=self.dtype)
            self.step_pos_buf = torch_mod.zeros((1,), device=self.device, dtype=torch_mod.long)
            self.step_logits_buf = torch_mod.zeros((2, self.vocab_size), device=self.device, dtype=self.dtype)
            self.step_align_buf = torch_mod.zeros((self.num_aligned, self.max_len), device=self.device, dtype=torch_mod.float32)
            self.pos_arange = torch_mod.arange(self.max_len, device=self.device, dtype=torch_mod.long)
            self._neg_attn = torch_mod.tensor(-1e4, device=self.device, dtype=self.dtype)
            self._zero_attn = torch_mod.tensor(0.0, device=self.device, dtype=self.dtype)
            self._neg_align = torch_mod.tensor(-1e9, device=self.device, dtype=torch_mod.float32)
            self._zero_align = torch_mod.tensor(0.0, device=self.device, dtype=torch_mod.float32)

        self._graph: Any = None
        self.capture_ms: float = 0.0

    def _repeat_kv(self, x: Any) -> Any:
        if self.num_kv_groups == 1:
            return x
        return x.repeat_interleave(self.num_kv_groups, dim=1)

    def prefill(self, inputs_embeds: Any, text_tokens_slice: Optional[Tuple[int, int]] = None) -> Tuple[Any, Optional[Any]]:
        torch_mod = self._torch
        import torch.nn.functional as F

        S_pre = int(inputs_embeds.size(1))
        if S_pre > self.max_len:
            raise ValueError(f"prefill_len ({S_pre}) exceeds runner max_len ({self.max_len})")

        h = inputs_embeds.to(device=self.device, dtype=self.dtype)
        cos = self.cos_table[:S_pre].view(1, 1, S_pre, self.head_dim)
        sin = self.sin_table[:S_pre].view(1, 1, S_pre, self.head_dim)

        collect_align = text_tokens_slice is not None and int(text_tokens_slice[1]) > int(text_tokens_slice[0])
        if collect_align:
            t_i, t_j = int(text_tokens_slice[0]), int(text_tokens_slice[1])
            n_rows = max(0, S_pre - t_j)
            aligned_chunks: list = [None] * self.num_aligned
            if n_rows > 0:
                r_idx = torch_mod.arange(t_j, S_pre, device=self.device).unsqueeze(1)
                c_idx = torch_mod.arange(0, S_pre, device=self.device).unsqueeze(0)
                causal_mask = c_idx > r_idx  # True = mask out
            else:
                causal_mask = None
        else:
            t_i = t_j = n_rows = 0
            aligned_chunks = []
            causal_mask = None

        with torch_mod.no_grad():
            for li, layer in enumerate(self.layers):
                residual = h
                normed = layer.input_layernorm(h)
                attn = layer.self_attn

                q = attn.q_proj(normed).view(2, S_pre, self.num_heads, self.head_dim).transpose(1, 2)
                k = attn.k_proj(normed).view(2, S_pre, self.num_kv_heads, self.head_dim).transpose(1, 2)
                v = attn.v_proj(normed).view(2, S_pre, self.num_kv_heads, self.head_dim).transpose(1, 2)
                q, k = _apply_rope(q, k, cos, sin, torch_mod)

                self.k_caches[li][:, :, :S_pre, :].copy_(k)
                self.v_caches[li][:, :, :S_pre, :].copy_(v)

                k_full = self._repeat_kv(k)
                v_full = self._repeat_kv(v)

                if collect_align and n_rows > 0 and li in self.aligned_by_layer:
                    for buf_idx, hi in self.aligned_by_layer[li]:
                        q_h = q[0, hi, t_j:S_pre, :].float()  # (n_rows, d)
                        k_h = k_full[0, hi, :S_pre, :].float()  # (S_pre, d)
                        scores = torch_mod.matmul(q_h, k_h.transpose(0, 1)) * self.inv_sqrt_d
                        if causal_mask is not None:
                            scores = scores.masked_fill(causal_mask, float("-inf"))
                        probs = torch_mod.softmax(scores, dim=-1)
                        aligned_chunks[buf_idx] = probs[:, t_i:t_j].detach().cpu()

                attn_out = F.scaled_dot_product_attention(q, k_full, v_full, is_causal=True)
                attn_out = attn_out.transpose(1, 2).contiguous().view(2, S_pre, self.hidden_size)
                h = residual + attn.o_proj(attn_out)

                residual = h
                h = residual + layer.mlp(layer.post_attention_layernorm(h))

            h_last = self.tfmr.norm(h)[:, -1, :]
            logits = self.t3.speech_head(h_last)

        align_cpu = None
        if collect_align and n_rows > 0 and all(c is not None for c in aligned_chunks):
            align_cpu = torch_mod.stack(aligned_chunks, dim=0).mean(dim=0)
        return logits, align_cpu

    def _decode_step_impl(self) -> None:
        torch_mod = self._torch
        import torch.nn.functional as F

        cur_pos = self.step_pos_buf  # (1,) long
        cos = self.cos_table.index_select(0, cur_pos).view(1, 1, 1, self.head_dim)
        sin = self.sin_table.index_select(0, cur_pos).view(1, 1, 1, self.head_dim)

        valid_mask = self.pos_arange <= cur_pos  # (max_len,) bool
        sdpa_mask = torch_mod.where(valid_mask, self._zero_attn, self._neg_attn).view(1, 1, 1, self.max_len)
        align_mask = torch_mod.where(valid_mask, self._zero_align, self._neg_align).view(1, self.max_len)

        h = self.step_embed_buf
        for li, layer in enumerate(self.layers):
            residual = h
            normed = layer.input_layernorm(h)
            attn = layer.self_attn

            q = attn.q_proj(normed).view(2, 1, self.num_heads, self.head_dim).transpose(1, 2)
            k = attn.k_proj(normed).view(2, 1, self.num_kv_heads, self.head_dim).transpose(1, 2)
            v = attn.v_proj(normed).view(2, 1, self.num_kv_heads, self.head_dim).transpose(1, 2)
            q, k = _apply_rope(q, k, cos, sin, torch_mod)

            k_cache = self.k_caches[li]
            v_cache = self.v_caches[li]
            k_cache.index_copy_(2, cur_pos, k)
            v_cache.index_copy_(2, cur_pos, v)

            k_full = self._repeat_kv(k_cache)
            v_full = self._repeat_kv(v_cache)

            if li in self.aligned_by_layer:
                for buf_idx, hi in self.aligned_by_layer[li]:
                    q_h = q[0, hi]  # (1, d)
                    k_h = k_full[0, hi]  # (max_len, d)
                    scores = torch_mod.matmul(q_h, k_h.transpose(0, 1)) * self.inv_sqrt_d
                    scores = scores.float() + align_mask
                    probs = torch_mod.softmax(scores, dim=-1).squeeze(0)
                    self.step_align_buf[buf_idx].copy_(probs)

            attn_out = F.scaled_dot_product_attention(q, k_full, v_full, attn_mask=sdpa_mask)
            attn_out = attn_out.transpose(1, 2).contiguous().view(2, 1, self.hidden_size)
            h = residual + attn.o_proj(attn_out)

            residual = h
            h = residual + layer.mlp(layer.post_attention_layernorm(h))

        h_last = self.tfmr.norm(h)[:, -1, :]
        self.step_logits_buf.copy_(self.t3.speech_head(h_last))

    def capture_graph(self) -> float:
        torch_mod = self._torch
        if not self.is_cuda:
            return 0.0
        t0 = time.perf_counter()
        self.step_pos_buf.fill_(0)
        self.step_embed_buf.zero_()

        s = torch_mod.cuda.Stream()
        s.wait_stream(torch_mod.cuda.current_stream())
        with torch_mod.cuda.stream(s):
            with torch_mod.no_grad():
                for _ in range(3):
                    self._decode_step_impl()
        torch_mod.cuda.current_stream().wait_stream(s)
        torch_mod.cuda.synchronize()

        g = torch_mod.cuda.CUDAGraph()
        with torch_mod.no_grad():
            with torch_mod.cuda.graph(g, stream=s):
                self._decode_step_impl()
        torch_mod.cuda.synchronize()
        self._graph = g
        self.capture_ms = (time.perf_counter() - t0) * 1000.0
        logger.info(
            f"[VoiceCloneEngine] Captured custom Llama T3 CUDAGraph "
            f"(max_len={self.max_len}, dtype={self.dtype}, capture={self.capture_ms:.1f}ms)"
        )
        return self.capture_ms

    def decode_step(self, next_embed: Any, pos_int: int, use_graph: bool = True) -> Tuple[Any, Any]:
        self.step_embed_buf.copy_(next_embed)
        self.step_pos_buf.fill_(int(pos_int))
        if use_graph and self._graph is not None:
            self._graph.replay()
        else:
            with self._torch.no_grad():
                self._decode_step_impl()
        return self.step_logits_buf, self.step_align_buf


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


_RE_ABS_PATH = re.compile(r"(?:/[A-Za-z0-9._-]+){2,}")


def _sanitize_error_msg(err: Any, max_len: int = 200) -> str:
    """例外文字列から改行・絶対パスを簡易除去し、先頭 max_len 文字に切り詰める。"""
    s = str(err or "").replace("\r", " ").replace("\n", " ").strip()
    s = _RE_ABS_PATH.sub("<path>", s)
    if len(s) > max_len:
        s = s[:max_len] + "..."
    return s


def _format_timing_header(timing: Dict[str, Any]) -> str:
    if not timing:
        return ""
    if timing.get("backend") == "irodori":
        from irodori_backend import format_timing

        return format_timing(timing)
    cond_flag = "hit" if timing.get("cond_hit") else "miss"
    extra = ""
    if timing.get("text_tok") is not None:
        extra += f" text_tok={timing.get('text_tok')}"
    if timing.get("audio_dur") is not None:
        extra += f" dur={timing.get('audio_dur'):.2f}s"
    return (
        f"cond={timing.get('cond_ms', 0)}ms({cond_flag}) "
        f"t3={timing.get('t3_ms', 0)}ms({timing.get('tokens', 0)}tok,{timing.get('it_s', 0.0):.1f}it/s) "
        f"s3gen={timing.get('s3gen_ms', 0)}ms "
        f"wm={timing.get('wm_ms', 0)}ms({timing.get('wm_dev', 'cpu')}) "
        f"post={timing.get('post_ms', 0)}ms "
        f"prec={timing.get('prec', 'fp32')} "
        f"t3_be={timing.get('t3_be', 'legacy')} "
        f"s3_steps={timing.get('s3_steps', DEFAULT_S3GEN_STEPS)}"
        f"{extra}"
    )


def _clamp_s3gen_steps(value: Any) -> int:
    try:
        steps = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid s3gen_steps: {value!r}")
    if steps < MIN_S3GEN_STEPS or steps > MAX_S3GEN_STEPS:
        raise ValueError(f"s3gen_steps must be between {MIN_S3GEN_STEPS} and {MAX_S3GEN_STEPS}")
    return steps


def _resolve_initial_s3gen_steps() -> int:
    raw = os.getenv("VOICE_CLONE_S3GEN_STEPS", str(DEFAULT_S3GEN_STEPS))
    try:
        val = int(raw or DEFAULT_S3GEN_STEPS)
    except (TypeError, ValueError):
        val = DEFAULT_S3GEN_STEPS
    return max(MIN_S3GEN_STEPS, min(MAX_S3GEN_STEPS, val))


def _ensure_t3_sdpa(t3: Any) -> None:
    """`legacy` モードが `eager` + `output_attentions=True` に書き換えた T3 attention 設定を SDPA へ戻す。"""
    tfmr = getattr(t3, "tfmr", None)
    if tfmr is None:
        return
    cfg = getattr(tfmr, "config", None)
    if cfg is not None:
        if hasattr(cfg, "output_attentions"):
            cfg.output_attentions = False
        if hasattr(cfg, "_attn_implementation"):
            cfg._attn_implementation = "sdpa"
        if hasattr(cfg, "attn_implementation"):
            try:
                cfg.attn_implementation = "sdpa"
            except Exception:
                pass
    if hasattr(tfmr, "set_attn_implementation"):
        try:
            tfmr.set_attn_implementation("sdpa")
        except Exception:
            pass


def _build_static_cache(tfmr_cfg: Any, batch_size: int, max_cache_len: int, device: str, dtype: Any) -> Any:
    """transformers 4.x / 5.x 両対応で `StaticCache` を構築する。"""
    try:
        from transformers.cache_utils import StaticCache
    except Exception:
        from transformers import StaticCache

    sig = inspect.signature(StaticCache.__init__)
    params = sig.parameters
    kwargs: Dict[str, Any] = {"config": tfmr_cfg}
    if "max_cache_len" in params:
        kwargs["max_cache_len"] = max_cache_len
    if "max_batch_size" in params:
        kwargs["max_batch_size"] = batch_size
    elif "batch_size" in params:
        kwargs["batch_size"] = batch_size
    if "device" in params:
        kwargs["device"] = device
    if "dtype" in params:
        kwargs["dtype"] = dtype
    return StaticCache(**kwargs)


def _clear_static_cache(cache: Any) -> None:
    """ポインタを維持したまま `StaticCache` 内容をゼロクリアする (CUDA Graph 再キャプチャ防止)。"""
    if cache is None:
        return
    if hasattr(cache, "reset"):
        try:
            cache.reset()
        except Exception:
            pass
    for attr in ("key_cache", "value_cache"):
        items = getattr(cache, attr, None)
        if isinstance(items, (list, tuple)):
            for t in items:
                if t is not None and hasattr(t, "zero_"):
                    try:
                        t.zero_()
                    except Exception:
                        pass
    layers = getattr(cache, "layers", None)
    if isinstance(layers, (list, tuple)):
        for layer in layers:
            for attr in ("keys", "values"):
                t = getattr(layer, attr, None)
                if t is not None and hasattr(t, "zero_"):
                    try:
                        t.zero_()
                    except Exception:
                        pass


def _s3gen_accepts_n_cfm_timesteps(s3gen: Any) -> bool:
    try:
        sig = inspect.signature(s3gen.inference)
        return "n_cfm_timesteps" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError, AttributeError):
        return False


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
        self.t3_backend_mode: str = str(os.getenv("VOICE_CLONE_T3_BACKEND", "legacy") or "legacy").strip().lower()
        if self.t3_backend_mode not in ALLOWED_T3_BACKENDS:
            self.t3_backend_mode = "legacy"
        self.active_t3_backend: str = "legacy"
        self.last_t3_fallback: Optional[Dict[str, Any]] = None
        self.s3gen_steps: int = _resolve_initial_s3gen_steps()
        self._cond_cache: "OrderedDict[Tuple[str, float], Any]" = OrderedDict()
        self.last_timing: Dict[str, Any] = {}
        self._s3gen_bf16_disabled: bool = False
        self._t3_static_cache: Any = None
        self._t3_compiled_step: Any = None
        self._t3_cg_cache_dtype: Any = None
        self._t3_cg_embed_buf: Any = None
        self._t3_cg_cache_pos_buf: Any = None
        self._t3_cg_pos_ids_buf: Any = None
        self._t3_runners: Dict[int, Any] = {}
        self._t3_runner_dtype: Any = None
        self._cudagraphs_failed: bool = False
        self._wm_disabled_compile_fn: Any = None

    def _reset_t3_cudagraph_state(self) -> None:
        self._t3_static_cache = None
        self._t3_compiled_step = None
        self._t3_cg_cache_dtype = None
        self._t3_cg_embed_buf = None
        self._t3_cg_cache_pos_buf = None
        self._t3_cg_pos_ids_buf = None
        self._t3_runners = {}
        self._t3_runner_dtype = None

    def _ensure_t3_runner(
        self,
        dtype: Any,
        torch_mod: Any,
        capture_graph: bool,
        max_len: int = T3_FAST_MAX_LEN,
    ) -> _CustomLlamaT3Runner:
        """固定長 (`max_len`) ごとのランナーを遅延生成する。dtype 変更時は全段階を破棄する。"""
        if self._t3_runner_dtype != dtype:
            self._t3_runners = {}
            self._t3_runner_dtype = dtype
        runner = self._t3_runners.get(max_len)
        if runner is None:
            runner = _CustomLlamaT3Runner(
                t3=self.model.t3,
                max_len=max_len,
                device=self.device,
                dtype=dtype,
                torch_mod=torch_mod,
            )
            self._t3_runners[max_len] = runner
        if capture_graph and runner._graph is None and self.device == "cuda":
            runner.capture_graph()
        return runner

    def _resolve_t3_backend(self, cuda_ok: bool, torch_mod: Any, mode_override: Optional[str] = None) -> str:
        mode = str(mode_override if mode_override is not None else self.t3_backend_mode).strip().lower()
        # P0 安全化: auto は暫定的に legacy を返す (v1.0.5 実機検証完了後に昇格検討)
        if mode in ("auto", "legacy"):
            return "legacy"
        if mode in ("fast_eager", "sdpa"):
            return "fast_eager"
        if mode in ("cudagraph", "cudagraphs"):
            if not cuda_ok or self._cudagraphs_failed:
                return "fast_eager"
            return "cudagraph"
        return "legacy"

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

    def set_tuning(
        self,
        precision: Optional[str] = None,
        t3_backend: Optional[str] = None,
        s3gen_steps: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """推論精度・T3 デコードバックエンド・S3Gen ステップ数を実行時に安全切替する。"""
        if precision is not None:
            clean_prec = str(precision).strip().lower()
            if clean_prec not in ALLOWED_PRECISION_MODES:
                raise ValueError(f"Unsupported precision mode: {clean_prec}")
        else:
            clean_prec = None

        if t3_backend is not None:
            clean_t3 = str(t3_backend).strip().lower()
            if clean_t3 not in ALLOWED_T3_BACKENDS:
                raise ValueError(f"Unsupported t3_backend: {clean_t3}")
        else:
            clean_t3 = None

        clean_steps = _clamp_s3gen_steps(s3gen_steps) if s3gen_steps is not None else None

        self.ensure_loaded()
        self._restore_to_cuda_if_offloaded()
        import torch

        cuda_ok = (self.device == "cuda")
        reset_needed = False

        if clean_prec is not None:
            self.precision_mode = clean_prec
            target_prec = self._resolve_precision(cuda_ok, torch, mode_override=clean_prec)
            self.active_precision = self._apply_t3_weight_precision(target_prec, torch)
            self._s3gen_bf16_disabled = False
            self._cond_cache.clear()
            reset_needed = True

        if clean_t3 is not None:
            self.t3_backend_mode = clean_t3
            if clean_t3 in ("auto", "cudagraph", "cudagraphs"):
                self._cudagraphs_failed = False
            self.active_t3_backend = self._resolve_t3_backend(cuda_ok, torch, mode_override=clean_t3)
            reset_needed = True

        if clean_steps is not None:
            self.s3gen_steps = clean_steps

        if reset_needed:
            self._reset_t3_cudagraph_state()
            if cuda_ok:
                try:
                    torch.cuda.empty_cache()
                except Exception:
                    pass
        logger.info(
            f"[VoiceCloneEngine] Updated tuning: prec={self.active_precision}, "
            f"t3_backend={self.active_t3_backend} (mode={self.t3_backend_mode}), "
            f"s3gen_steps={self.s3gen_steps}"
        )
        return self.status()

    def set_precision(self, mode: str) -> Dict[str, Any]:
        """後方互換ラッパー: 推論精度モードを実行時に安全切替する。"""
        return self.set_tuning(precision=mode)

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
            self._reset_t3_cudagraph_state()
            self.offloaded_to_cpu = True
            torch.cuda.empty_cache()
            logger.info("[VoiceCloneEngine] Offloaded model/watermarker to CPU and cleared cond/cudagraph cache.")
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
        # model.to("cuda") 後に t3 の重み dtype を確実に復元し、古いグラフは破棄
        self._reset_t3_cudagraph_state()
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
        self.active_t3_backend = self._resolve_t3_backend(cuda_ok, torch)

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
                f"(rev={MODEL_REVISION}, precision={self.active_precision}, "
                f"t3_backend={self.active_t3_backend}, s3gen_steps={self.s3gen_steps})"
            )

        if not self.watermarker_loaded:
            # AudioSeal は torch.compile 干渉を避けるためコンパイラ無効下でロード・実行
            load_wm = AudioSeal.load_generator
            compiler_mod = getattr(torch, "compiler", None)
            if compiler_mod is not None and hasattr(compiler_mod, "disable"):
                load_wm = compiler_mod.disable(load_wm)
            wm = load_wm("audioseal_wm_16bits").eval()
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
                f"Loaded AudioSeal generator on {self.watermarker_device.upper()} (compile disabled for AudioSeal)"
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

        compiler_mod = getattr(torch_mod, "compiler", None)
        if self._wm_disabled_compile_fn is None and compiler_mod is not None and hasattr(compiler_mod, "disable"):
            @compiler_mod.disable
            def _safe_wm_call(wm_mod: Any, wb: Any, sample_rate: int) -> Any:
                return wm_mod.get_watermark(wb, sample_rate)

            self._wm_disabled_compile_fn = _safe_wm_call

        wm_fn = self._wm_disabled_compile_fn

        try:
            wb = wav_batch.to(target_dev)
            with torch_mod.inference_mode():
                wm = wm_fn(self.watermarker, wb, sr) if wm_fn is not None else self.watermarker.get_watermark(wb, sr)
                marked = (wb + wm).squeeze().detach().to("cpu", dtype=torch_mod.float32).numpy()
            return marked
        except Exception as e:
            if target_dev == "cuda":
                logger.warning(f"[VoiceCloneEngine] AudioSeal CUDA error ({e}); falling back to CPU.")
                self.watermarker = self.watermarker.to("cpu").eval()
                self.watermarker_device = "cpu"
                wb_cpu = wav_batch.to("cpu")
                with torch_mod.inference_mode():
                    wm = (
                        wm_fn(self.watermarker, wb_cpu, sr)
                        if wm_fn is not None
                        else self.watermarker.get_watermark(wb_cpu, sr)
                    )
                    return (wb_cpu + wm).squeeze().detach().to("cpu", dtype=torch_mod.float32).numpy()
            raise

    def _ensure_t3_cg_resources(self, t3: Any, dim: int, device: str, dtype: Any, torch_mod: Any) -> Tuple[Any, Any]:
        """`StaticCache` とコンパイル済み 1-token デコードステップ関数を遅延構築・再利用する。"""
        if (
            self._t3_compiled_step is not None
            and self._t3_static_cache is not None
            and self._t3_cg_cache_dtype == dtype
        ):
            return self._t3_static_cache, self._t3_compiled_step

        self._reset_t3_cudagraph_state()
        static_cache = _build_static_cache(
            t3.cfg,
            batch_size=2,
            max_cache_len=T3_STATIC_CACHE_MAX_LEN,
            device=device,
            dtype=dtype,
        )
        embed_buf = torch_mod.zeros((2, 1, dim), dtype=dtype, device=device)
        cache_pos_buf = torch_mod.zeros((1,), dtype=torch_mod.long, device=device)
        pos_ids_buf = torch_mod.zeros((1, 1), dtype=torch_mod.long, device=device)

        def _cg_step(e_buf: Any, c_pos: Any, p_ids: Any) -> Any:
            out = t3.tfmr(
                inputs_embeds=e_buf,
                past_key_values=static_cache,
                cache_position=c_pos,
                position_ids=p_ids,
                use_cache=True,
                output_attentions=False,
                output_hidden_states=False,
                return_dict=True,
            )
            return t3.speech_head(out.last_hidden_state[:, -1, :])

        compiled_step = torch_mod.compile(_cg_step, backend="cudagraphs", fullgraph=False)
        self._t3_static_cache = static_cache
        self._t3_compiled_step = compiled_step
        self._t3_cg_cache_dtype = dtype
        self._t3_cg_embed_buf = embed_buf
        self._t3_cg_cache_pos_buf = cache_pos_buf
        self._t3_cg_pos_ids_buf = pos_ids_buf
        logger.info(
            f"[VoiceCloneEngine] Initialized T3 StaticCache + cudagraphs step (max_len={T3_STATIC_CACHE_MAX_LEN}, dtype={dtype})"
        )
        return static_cache, compiled_step

    def _run_t3_custom(
        self,
        t3: Any,
        t3_cond_in: Any,
        text_tokens: Any,
        max_new_tokens: int,
        cfg_weight: float,
        temperature: float = 0.8,
        repetition_penalty: float = 2.0,
        min_p: float = 0.05,
        top_p: float = 1.0,
        use_graph: bool = True,
    ) -> Tuple[Any, str]:
        """自前 30 層 Llama + 3 ヘッド軽量アライメント監視 + 手動 CUDAGraph デコードループ。"""
        import torch
        from transformers.generation.logits_process import (
            MinPLogitsWarper,
            RepetitionPenaltyLogitsProcessor,
            TopPLogitsWarper,
        )

        text_tokens = torch.atleast_2d(text_tokens).to(dtype=torch.long, device=self.device)
        initial_speech_tokens = t3.hp.start_speech_token * torch.ones_like(text_tokens[:, :1])
        embeds, len_cond = t3.prepare_input_embeds(
            t3_cond=t3_cond_in,
            text_tokens=text_tokens,
            speech_tokens=initial_speech_tokens,
            cfg_weight=float(cfg_weight),
        )

        device = embeds.device
        bos_token = torch.tensor([[t3.hp.start_speech_token]], dtype=torch.long, device=device)
        bos_embed = t3.speech_emb(bos_token) + t3.speech_pos_emb.get_fixed_embedding(0)
        bos_embed = torch.cat([bos_embed, bos_embed], dim=0)
        inputs_embeds = torch.cat([embeds, bos_embed], dim=1)

        prefill_len = int(inputs_embeds.size(1))
        fast_max_len, max_new_tokens = _plan_t3_fast_length(
            prefill_len, int(text_tokens.size(-1)), max_new_tokens
        )

        dtype = inputs_embeds.dtype
        runner = self._ensure_t3_runner(
            dtype=dtype,
            torch_mod=torch,
            capture_graph=(use_graph and self.device == "cuda"),
            max_len=fast_max_len,
        )
        actual_be = "cudagraph" if (use_graph and runner._graph is not None) else "fast_eager"

        t_i = int(len_cond)
        t_j = int(len_cond + text_tokens.size(-1))
        eos_id = int(t3.hp.stop_speech_token)
        guard = _LightweightAlignmentGuard((t_i, t_j), eos_idx=eos_id, torch_mod=torch)

        rep_proc = RepetitionPenaltyLogitsProcessor(penalty=float(repetition_penalty))
        min_p_warper = MinPLogitsWarper(min_p=float(min_p))
        top_p_warper = TopPLogitsWarper(top_p=float(top_p)) if float(top_p) < 1.0 else None

        gen_ids_buf = torch.empty((1, max_new_tokens + 1), dtype=torch.long, device=device)
        gen_ids_buf[0, 0] = t3.hp.start_speech_token
        predicted = []
        last_tok_val: Optional[int] = int(t3.hp.start_speech_token)
        cfg_tensor = None

        with torch.no_grad():
            logits_step, align_chunk_cpu = runner.prefill(inputs_embeds, text_tokens_slice=(t_i, t_j))
            for i in range(max_new_tokens):
                cond = logits_step[0:1, :]
                uncond = logits_step[1:2, :]
                if cfg_tensor is None or cfg_tensor.dtype != cond.dtype or cfg_tensor.device != cond.device:
                    cfg_tensor = torch.as_tensor(float(cfg_weight), device=cond.device, dtype=cond.dtype)
                logits = cond + cfg_tensor * (cond - uncond)

                if align_chunk_cpu is not None:
                    logits = guard.step(logits, align_chunk_cpu, next_token=last_tok_val)

                ids_for_proc = gen_ids_buf[:, : i + 1]
                logits = rep_proc(ids_for_proc, logits)
                if temperature != 1.0:
                    logits = logits / float(temperature)
                logits = min_p_warper(ids_for_proc, logits)
                if top_p_warper is not None:
                    logits = top_p_warper(ids_for_proc, logits)

                probs = torch.softmax(logits.float(), dim=-1)
                next_token = torch.multinomial(probs, num_samples=1)  # (1, 1)
                predicted.append(next_token)
                gen_ids_buf[0, i + 1] = next_token[0, 0]
                tok_val = int(next_token.item())
                last_tok_val = tok_val

                if tok_val == eos_id or i + 1 >= max_new_tokens:
                    break

                next_token_embed = t3.speech_emb(next_token) + t3.speech_pos_emb.get_fixed_embedding(i + 1)
                next_token_embed = torch.cat([next_token_embed, next_token_embed], dim=0)
                logits_step, align_buf = runner.decode_step(
                    next_token_embed,
                    pos_int=prefill_len + i,
                    use_graph=(actual_be == "cudagraph"),
                )
                align_chunk_cpu = align_buf[:, t_i:t_j].mean(dim=0, keepdim=True).cpu()

        return (
            torch.cat(predicted, dim=1) if predicted else torch.empty((1, 0), dtype=torch.long, device=device)
        ), actual_be

    def _run_t3_fast(
        self,
        t3: Any,
        t3_cond_in: Any,
        text_tokens: Any,
        max_new_tokens: int,
        cfg_weight: float,
        temperature: float = 0.8,
        repetition_penalty: float = 2.0,
        min_p: float = 0.05,
        top_p: float = 1.0,
        use_cudagraphs: bool = False,
        norm_text_len: int = 10,
    ) -> Any:
        """`AlignmentStreamAnalyzer` の eager/output_attentions/CPU 同期を排除した高速 T3 デコードループ。"""
        import torch
        from transformers.generation.logits_process import (
            MinPLogitsWarper,
            RepetitionPenaltyLogitsProcessor,
            TopPLogitsWarper,
        )

        _ensure_t3_sdpa(t3)

        text_tokens = torch.atleast_2d(text_tokens).to(dtype=torch.long, device=self.device)
        initial_speech_tokens = t3.hp.start_speech_token * torch.ones_like(text_tokens[:, :1])
        embeds, _len_cond = t3.prepare_input_embeds(
            t3_cond=t3_cond_in,
            text_tokens=text_tokens,
            speech_tokens=initial_speech_tokens,
            cfg_weight=float(cfg_weight),
        )

        device = embeds.device
        bos_token = torch.tensor([[t3.hp.start_speech_token]], dtype=torch.long, device=device)
        bos_embed = t3.speech_emb(bos_token) + t3.speech_pos_emb.get_fixed_embedding(0)
        bos_embed = torch.cat([bos_embed, bos_embed], dim=0)
        inputs_embeds = torch.cat([embeds, bos_embed], dim=1)

        prefill_len = int(inputs_embeds.size(1))
        active_cg = bool(use_cudagraphs and (prefill_len + max_new_tokens <= T3_STATIC_CACHE_MAX_LEN))
        dim = int(inputs_embeds.size(-1))
        cache_dtype = inputs_embeds.dtype

        compiler_mod = getattr(torch, "compiler", None)
        mark_step_fn = getattr(compiler_mod, "cudagraph_mark_step_begin", None) if compiler_mod is not None else None

        rep_proc = RepetitionPenaltyLogitsProcessor(penalty=float(repetition_penalty))
        min_p_warper = MinPLogitsWarper(min_p=float(min_p))
        top_p_warper = TopPLogitsWarper(top_p=float(top_p)) if float(top_p) < 1.0 else None

        gen_ids_buf = torch.empty((1, max_new_tokens + 1), dtype=torch.long, device=device)
        gen_ids_buf[0, 0] = t3.hp.start_speech_token
        predicted = []
        eos_id = int(t3.hp.stop_speech_token)
        min_speech_tokens = min(10, max(2, int(norm_text_len)))
        prev1: Optional[int] = None
        prev2: Optional[int] = None
        cfg_tensor = None

        with torch.inference_mode():
            if active_cg:
                static_cache, compiled_step = self._ensure_t3_cg_resources(
                    t3, dim=dim, device=str(device), dtype=cache_dtype, torch_mod=torch
                )
                _clear_static_cache(static_cache)
                cache_pos = torch.arange(0, prefill_len, device=device, dtype=torch.long)
                pos_ids = cache_pos.unsqueeze(0)
                out = t3.tfmr(
                    inputs_embeds=inputs_embeds,
                    past_key_values=static_cache,
                    cache_position=cache_pos,
                    position_ids=pos_ids,
                    use_cache=True,
                    output_attentions=False,
                    output_hidden_states=False,
                    return_dict=True,
                )
                logits_step = t3.speech_head(out.last_hidden_state[:, -1, :])
                past = static_cache
            else:
                out = t3.tfmr(
                    inputs_embeds=inputs_embeds,
                    past_key_values=None,
                    use_cache=True,
                    output_attentions=False,
                    output_hidden_states=False,
                    return_dict=True,
                )
                past = out.past_key_values
                logits_step = t3.speech_head(out.last_hidden_state[:, -1, :])

            for i in range(max_new_tokens):
                cond = logits_step[0:1, :]
                uncond = logits_step[1:2, :]
                if cfg_tensor is None or cfg_tensor.dtype != cond.dtype or cfg_tensor.device != cond.device:
                    cfg_tensor = torch.as_tensor(float(cfg_weight), device=cond.device, dtype=cond.dtype)
                logits = cond + cfg_tensor * (cond - uncond)

                # 早切れ抑制 (Attention 不要の軽量ガード)
                if i < min_speech_tokens:
                    logits[..., eos_id] = -32768.0

                ids_for_proc = gen_ids_buf[:, : i + 1]
                logits = rep_proc(ids_for_proc, logits)
                if temperature != 1.0:
                    logits = logits / float(temperature)
                logits = min_p_warper(ids_for_proc, logits)
                if top_p_warper is not None:
                    logits = top_p_warper(ids_for_proc, logits)

                probs = torch.softmax(logits.float(), dim=-1)
                next_token = torch.multinomial(probs, num_samples=1)  # (1, 1)
                predicted.append(next_token)
                gen_ids_buf[0, i + 1] = next_token[0, 0]

                tok_val = int(next_token.item())
                if tok_val == eos_id:
                    break
                if prev1 is not None and prev2 is not None and tok_val == prev1 == prev2:
                    logger.warning(f"[VoiceCloneEngine] T3 fast loop stopping on 3x repeated token {tok_val} at step {i + 1}")
                    break
                prev2, prev1 = prev1, tok_val

                if i + 1 >= max_new_tokens:
                    break

                next_token_embed = t3.speech_emb(next_token) + t3.speech_pos_emb.get_fixed_embedding(i + 1)
                next_token_embed = torch.cat([next_token_embed, next_token_embed], dim=0)

                if active_cg:
                    cur_pos = prefill_len + i
                    self._t3_cg_embed_buf.copy_(next_token_embed)
                    self._t3_cg_cache_pos_buf.fill_(cur_pos)
                    self._t3_cg_pos_ids_buf.fill_(cur_pos)
                    if mark_step_fn is not None:
                        mark_step_fn()
                    logits_step = compiled_step(
                        self._t3_cg_embed_buf,
                        self._t3_cg_cache_pos_buf,
                        self._t3_cg_pos_ids_buf,
                    ).clone()
                else:
                    out = t3.tfmr(
                        inputs_embeds=next_token_embed,
                        past_key_values=past,
                        use_cache=True,
                        output_attentions=False,
                        output_hidden_states=False,
                        return_dict=True,
                    )
                    past = out.past_key_values
                    logits_step = t3.speech_head(out.last_hidden_state[:, -1, :])

        return (
            torch.cat(predicted, dim=1) if predicted else torch.empty((1, 0), dtype=torch.long, device=device)
        ), ("cudagraphs" if active_cg else "sdpa")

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

                def _execute_t3(backend_name: str, cond_in: Any) -> Tuple[Any, str]:
                    if backend_name in ("cudagraph", "cudagraphs"):
                        try:
                            toks, actual_be = self._run_t3_custom(
                                t3=self.model.t3,
                                t3_cond_in=cond_in,
                                text_tokens=text_tokens,
                                max_new_tokens=max_new_tokens,
                                cfg_weight=float(cfg_weight),
                                temperature=0.8,
                                repetition_penalty=2.0,
                                min_p=0.05,
                                top_p=1.0,
                                use_graph=True,
                            )
                            return toks, actual_be
                        except T3SequenceTooLongError as long_err:
                            logger.info(f"[VoiceCloneEngine] {long_err}; using legacy for this request only.")
                            backend_name = "legacy"
                        except Exception as cg_err:
                            logger.exception(
                                "[VoiceCloneEngine] T3 custom cudagraph error; disabling cudagraph and falling back to fast_eager."
                            )
                            self.last_t3_fallback = {
                                "from": "cudagraph",
                                "to": "fast_eager",
                                "err_type": type(cg_err).__name__,
                                "msg": _sanitize_error_msg(cg_err),
                                "ts": round(time.time(), 1),
                            }
                            self._cudagraphs_failed = True
                            self._reset_t3_cudagraph_state()
                            self.active_t3_backend = "fast_eager"
                            backend_name = "fast_eager"

                    if backend_name in ("fast_eager", "sdpa"):
                        try:
                            toks, actual_be = self._run_t3_custom(
                                t3=self.model.t3,
                                t3_cond_in=cond_in,
                                text_tokens=text_tokens,
                                max_new_tokens=max_new_tokens,
                                cfg_weight=float(cfg_weight),
                                temperature=0.8,
                                repetition_penalty=2.0,
                                min_p=0.05,
                                top_p=1.0,
                                use_graph=False,
                            )
                            return toks, actual_be
                        except T3SequenceTooLongError as long_err:
                            logger.info(f"[VoiceCloneEngine] {long_err}; using legacy for this request only.")
                            backend_name = "legacy"
                        except Exception as fe_err:
                            logger.exception(
                                "[VoiceCloneEngine] T3 fast_eager error; falling back to legacy t3.inference."
                            )
                            self.last_t3_fallback = {
                                "from": "fast_eager",
                                "to": "legacy",
                                "err_type": type(fe_err).__name__,
                                "msg": _sanitize_error_msg(fe_err),
                                "ts": round(time.time(), 1),
                            }
                            backend_name = "legacy"

                    h_snap = _snapshot_t3_hooks(self.model)
                    try:
                        toks = self.model.t3.inference(
                            t3_cond=cond_in,
                            text_tokens=text_tokens,
                            max_new_tokens=max_new_tokens,
                            temperature=0.8,
                            cfg_weight=float(cfg_weight),
                            repetition_penalty=2.0,
                            min_p=0.05,
                            top_p=1.0,
                        )
                    finally:
                        _cleanup_t3_hooks(h_snap)
                    return toks, "legacy"

                target_t3_backend = self._resolve_t3_backend(self.device == "cuda", torch)
                used_t3_backend = target_t3_backend
                t_t3_0 = time.monotonic()
                with torch.no_grad():
                    if use_bf16_weights:
                        try:
                            speech_tokens, used_t3_backend = _execute_t3(target_t3_backend, t3_cond_in)
                        except Exception as t3_err:
                            logger.warning(
                                f"[VoiceCloneEngine] t3 bf16_weights error ({t3_err}); falling back to fp32."
                            )
                            self._reset_t3_cudagraph_state()
                            self.model.t3.to(dtype=torch.float32)
                            self.active_precision = "fp32"
                            use_bf16_weights = False
                            t3_cond_fp32 = _cast_t3_cond_for_dtype(conds.t3, self.device, torch.float32, torch)
                            speech_tokens, used_t3_backend = _execute_t3(target_t3_backend, t3_cond_fp32)
                    else:
                        with amp_ctx:
                            speech_tokens, used_t3_backend = _execute_t3(target_t3_backend, t3_cond_in)
                t_t3_1 = time.monotonic()

                num_tokens = int(speech_tokens.shape[-1]) if hasattr(speech_tokens, "shape") else 0
                speech_tokens = drop_invalid_tokens(speech_tokens[0]).to(self.device)

                s3_kwargs: Dict[str, Any] = {
                    "speech_tokens": speech_tokens,
                    "ref_dict": conds.gen,
                }
                if _s3gen_accepts_n_cfm_timesteps(self.model.s3gen):
                    s3_kwargs["n_cfm_timesteps"] = self.s3gen_steps

                t_s3_0 = time.monotonic()
                with torch.no_grad():
                    if use_bf16_autocast and not self._s3gen_bf16_disabled:
                        try:
                            with torch.amp.autocast("cuda", dtype=torch.bfloat16):
                                wav_tensor, _ = self.model.s3gen.inference(**s3_kwargs)
                        except Exception as s3_err:
                            logger.warning(
                                f"[VoiceCloneEngine] s3gen bf16_autocast error ({s3_err}); disabling bf16 for s3gen and retrying in FP32."
                            )
                            self._s3gen_bf16_disabled = True
                            wav_tensor, _ = self.model.s3gen.inference(**s3_kwargs)
                    else:
                        wav_tensor, _ = self.model.s3gen.inference(**s3_kwargs)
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
                audio_dur = round(float(np.asarray(marked).size) / float(max(1, sr)), 2)
                text_tok_len = int(text_tokens.shape[-1]) if hasattr(text_tokens, "shape") else 0
                self.last_timing = {
                    "cond_ms": int((t_cond - t_start) * 1000),
                    "cond_hit": cond_hit,
                    "t3_ms": t3_ms,
                    "s3gen_ms": int((t_s3_1 - t_s3_0) * 1000),
                    "wm_ms": int((t_wm_1 - t_wm_0) * 1000),
                    "post_ms": int((t_end - t_wm_1) * 1000),
                    "total_ms": int((t_end - t_start) * 1000),
                    "tokens": num_tokens,
                    "text_tok": text_tok_len,
                    "audio_dur": audio_dur,
                    "it_s": round(it_s, 2),
                    "prec": self.active_precision,
                    "t3_be": used_t3_backend,
                    "s3_steps": self.s3gen_steps,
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
                logger.warning("[VoiceCloneEngine] CUDA OOM detected; clearing cond/cudagraph cache and calling empty_cache().")
                self._cond_cache.clear()
                self._reset_t3_cudagraph_state()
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
            "t3_backend": self.active_t3_backend,
            "t3_backend_mode": self.t3_backend_mode,
            "s3gen_steps": self.s3gen_steps,
            "cudagraphs_compiled": bool(
                any(r._graph is not None for r in self._t3_runners.values())
                or self._t3_compiled_step is not None
            ),
            "has_t3_fallback": self.last_t3_fallback is not None,
            "cond_cache_size": len(self._cond_cache),
            "vram_allocated_mb": vram_alloc_mb,
            "vram_reserved_mb": vram_resv_mb,
            "offloaded_to_cpu": self.offloaded_to_cpu,
            "image_tag": self.image_tag,
            "load_error": self._load_error,
        }

    def diagnostics(self) -> dict:
        """認証付き診断情報 (last_t3_fallback / last_timing / transformers・AttentionInterface 仕様)。"""
        tf_info: Dict[str, Any] = {}
        try:
            import transformers

            tf_info["transformers_version"] = getattr(transformers, "__version__", "")
        except Exception as e:
            tf_info["transformers_version"] = f"error:{type(e).__name__}"
        try:
            import torch

            tf_info["torch_version"] = getattr(torch, "__version__", "")
        except Exception as e:
            tf_info["torch_version"] = f"error:{type(e).__name__}"
        try:
            from transformers.modeling_utils import ALL_ATTENTION_FUNCTIONS

            tf_info["has_attention_interface"] = True
            tf_info["attention_interface_keys"] = sorted(list(ALL_ATTENTION_FUNCTIONS.keys()))
        except Exception as e:
            tf_info["has_attention_interface"] = False
            tf_info["attention_interface_error"] = type(e).__name__
        if self.model is not None:
            t3 = getattr(self.model, "t3", None)
            tfmr = getattr(t3, "tfmr", None) if t3 is not None else None
            layers = getattr(tfmr, "layers", None) if tfmr is not None else None
            if layers:
                attn = getattr(layers[0], "self_attn", None)
                if attn is not None:
                    tf_info["llama_attn_class"] = type(attn).__name__
                    try:
                        tf_info["llama_attn_forward_args"] = list(inspect.signature(attn.forward).parameters.keys())
                    except Exception:
                        tf_info["llama_attn_forward_args"] = []
            cfg = getattr(tfmr, "config", None) if tfmr is not None else None
            if cfg is not None:
                tf_info["tfmr_attn_impl"] = getattr(cfg, "_attn_implementation", None)
                tf_info["tfmr_output_attentions"] = getattr(cfg, "output_attentions", None)
        return {
            **self.status(),
            "last_t3_fallback": self.last_t3_fallback,
            "last_timing": self.last_timing,
            "transformers_info": tf_info,
        }

    def bench_step(
        self,
        steps: int = 30,
        prefill_len: int = 180,
        t3_backend: str = "sdpa",
        use_static_cache: bool = False,
        verify_parity: bool = True,
    ) -> dict:
        """teacher forcing + CUDA Event による 1 ステップ速度計測 & 自前ランナー数値一致検証。"""
        clean_steps = max(5, min(100, int(steps or 30)))
        clean_prefill = max(32, min(400, int(prefill_len or 180)))
        clean_be = str(t3_backend or "sdpa").strip().lower()
        if clean_be not in ("sdpa", "legacy", "fast_eager", "cudagraph", "cudagraphs"):
            raise ValueError(f"Unsupported bench t3_backend: {clean_be}")
        if clean_be == "cudagraphs":
            clean_be = "cudagraph"

        self.ensure_loaded()
        self._restore_to_cuda_if_offloaded()
        import torch

        t3 = self.model.t3
        tfmr = t3.tfmr
        cfg = tfmr.config
        orig_out_attn = getattr(cfg, "output_attentions", False)
        orig_attn_impl = getattr(cfg, "_attn_implementation", "sdpa")
        dim = int(getattr(t3, "dim", getattr(cfg, "hidden_size", 1024)))
        dtype = torch.bfloat16 if (self.device == "cuda" and self.active_precision == "bf16_weights") else torch.float32
        cuda_ok = self.device == "cuda"
        warmup_steps = 3

        # 自前ランナー (fast_eager / cudagraph) 専用ベンチ & parity 検証
        if clean_be in ("fast_eager", "cudagraph"):
            use_graph = (clean_be == "cudagraph" and cuda_ok)
            dummy_prefill = torch.randn((2, clean_prefill, dim), device=self.device, dtype=dtype)
            dummy_tok = torch.randn((2, 1, dim), device=self.device, dtype=dtype)
            runner = self._ensure_t3_runner(dtype=dtype, torch_mod=torch, capture_graph=use_graph)
            capture_ms = round(float(runner.capture_ms), 2) if use_graph else 0.0

            prefill_diff = None
            step1_diff = None
            if verify_parity:
                try:
                    if hasattr(cfg, "output_attentions"):
                        cfg.output_attentions = False
                    if hasattr(cfg, "_attn_implementation"):
                        cfg._attn_implementation = "eager"
                    if hasattr(tfmr, "set_attn_implementation"):
                        try:
                            tfmr.set_attn_implementation("eager")
                        except Exception:
                            pass
                    with torch.no_grad():
                        ref_p = tfmr(
                            inputs_embeds=dummy_prefill,
                            past_key_values=None,
                            use_cache=True,
                            output_attentions=False,
                            output_hidden_states=False,
                            return_dict=True,
                        )
                        ref_logits_p = t3.speech_head(ref_p.last_hidden_state[:, -1, :])
                        ref_s1 = tfmr(
                            inputs_embeds=dummy_tok,
                            past_key_values=ref_p.past_key_values,
                            use_cache=True,
                            output_attentions=False,
                            output_hidden_states=False,
                            return_dict=True,
                        )
                        ref_logits_s1 = t3.speech_head(ref_s1.last_hidden_state[:, -1, :])

                        got_logits_p, _ = runner.prefill(dummy_prefill, text_tokens_slice=None)
                        got_logits_s1, _ = runner.decode_step(dummy_tok, pos_int=clean_prefill, use_graph=use_graph)
                        prefill_diff = round(float((ref_logits_p.float() - got_logits_p.float()).abs().max().item()), 5)
                        step1_diff = round(float((ref_logits_s1.float() - got_logits_s1.float()).abs().max().item()), 5)
                finally:
                    if hasattr(cfg, "output_attentions"):
                        cfg.output_attentions = orig_out_attn
                    if hasattr(cfg, "_attn_implementation"):
                        cfg._attn_implementation = orig_attn_impl
                    if hasattr(tfmr, "set_attn_implementation"):
                        try:
                            tfmr.set_attn_implementation(orig_attn_impl)
                        except Exception:
                            pass

            with torch.no_grad():
                if cuda_ok:
                    torch.cuda.synchronize()
                t_p0 = time.perf_counter()
                _, _ = runner.prefill(dummy_prefill, text_tokens_slice=None)
                if cuda_ok:
                    torch.cuda.synchronize()
                prefill_ms = (time.perf_counter() - t_p0) * 1000.0

                for wi in range(warmup_steps):
                    runner.decode_step(dummy_tok, pos_int=clean_prefill + wi, use_graph=use_graph)
                if cuda_ok:
                    torch.cuda.synchronize()

                if cuda_ok:
                    ev_start = torch.cuda.Event(enable_timing=True)
                    ev_end = torch.cuda.Event(enable_timing=True)
                    ev_start.record()
                t_w0 = time.perf_counter()
                for si in range(clean_steps):
                    runner.decode_step(dummy_tok, pos_int=clean_prefill + warmup_steps + si, use_graph=use_graph)
                if cuda_ok:
                    ev_end.record()
                    torch.cuda.synchronize()
                    cuda_total_ms = float(ev_start.elapsed_time(ev_end))
                else:
                    cuda_total_ms = 0.0
                wall_total_ms = (time.perf_counter() - t_w0) * 1000.0

            wall_per = wall_total_ms / clean_steps
            cuda_per = (cuda_total_ms / clean_steps) if cuda_ok else wall_per
            return {
                "t3_backend": clean_be,
                "use_graph": use_graph and (runner._graph is not None),
                "capture_ms": capture_ms,
                "precision": self.active_precision,
                "steps": clean_steps,
                "prefill_len": clean_prefill,
                "prefill_ms": round(prefill_ms, 2),
                "wall_ms_per_step": round(wall_per, 3),
                "cuda_ms_per_step": round(cuda_per, 3),
                "est_it_s": round(1000.0 / max(1e-3, wall_per), 2),
                "prefill_max_abs_diff": prefill_diff,
                "step1_max_abs_diff": step1_diff,
                "vram_allocated_mb": round(torch.cuda.memory_allocated() / (1024 * 1024), 1) if cuda_ok else 0.0,
                "vram_reserved_mb": round(torch.cuda.memory_reserved() / (1024 * 1024), 1) if cuda_ok else 0.0,
            }

        use_static = bool(use_static_cache and clean_be == "sdpa")
        temp_cache = None

        try:
            if clean_be == "sdpa":
                # transformers 5.x: set_attn_implementation("sdpa") より前に全 output_attentions を False にする
                if hasattr(cfg, "output_attentions"):
                    cfg.output_attentions = False
                for lyr in getattr(tfmr, "layers", []) or []:
                    sa_cfg = getattr(getattr(lyr, "self_attn", None), "config", None)
                    if sa_cfg is not None and hasattr(sa_cfg, "output_attentions"):
                        sa_cfg.output_attentions = False
                _ensure_t3_sdpa(t3)
                out_attns = False
            else:
                if hasattr(cfg, "_attn_implementation"):
                    cfg._attn_implementation = "eager"
                if hasattr(tfmr, "set_attn_implementation"):
                    try:
                        tfmr.set_attn_implementation("eager")
                    except Exception:
                        pass
                if hasattr(cfg, "output_attentions"):
                    cfg.output_attentions = True
                out_attns = True

            dummy_prefill = torch.randn((2, clean_prefill, dim), device=self.device, dtype=dtype)
            dummy_tok = torch.randn((2, 1, dim), device=self.device, dtype=dtype)

            with torch.no_grad():
                if use_static:
                    temp_cache = _build_static_cache(
                        cfg,
                        batch_size=2,
                        max_cache_len=clean_prefill + clean_steps + warmup_steps + 16,
                        device=self.device,
                        dtype=dtype,
                    )
                    cache_pos = torch.arange(0, clean_prefill, device=self.device, dtype=torch.long)
                    pos_ids = cache_pos.unsqueeze(0)
                    if cuda_ok:
                        torch.cuda.synchronize()
                    t_p0 = time.perf_counter()
                    _ = tfmr(
                        inputs_embeds=dummy_prefill,
                        past_key_values=temp_cache,
                        cache_position=cache_pos,
                        position_ids=pos_ids,
                        use_cache=True,
                        output_attentions=out_attns,
                        output_hidden_states=False,
                        return_dict=True,
                    )
                    if cuda_ok:
                        torch.cuda.synchronize()
                    prefill_ms = (time.perf_counter() - t_p0) * 1000.0
                    past = temp_cache
                else:
                    if cuda_ok:
                        torch.cuda.synchronize()
                    t_p0 = time.perf_counter()
                    out = tfmr(
                        inputs_embeds=dummy_prefill,
                        past_key_values=None,
                        use_cache=True,
                        output_attentions=out_attns,
                        output_hidden_states=False,
                        return_dict=True,
                    )
                    if cuda_ok:
                        torch.cuda.synchronize()
                    prefill_ms = (time.perf_counter() - t_p0) * 1000.0
                    past = out.past_key_values

                # ウォームアップ
                for wi in range(warmup_steps):
                    if use_static:
                        cp = torch.tensor([clean_prefill + wi], device=self.device, dtype=torch.long)
                        _ = tfmr(
                            inputs_embeds=dummy_tok,
                            past_key_values=past,
                            cache_position=cp,
                            position_ids=cp.unsqueeze(0),
                            use_cache=True,
                            output_attentions=out_attns,
                            output_hidden_states=False,
                            return_dict=True,
                        )
                    else:
                        out = tfmr(
                            inputs_embeds=dummy_tok,
                            past_key_values=past,
                            use_cache=True,
                            output_attentions=out_attns,
                            output_hidden_states=False,
                            return_dict=True,
                        )
                        past = out.past_key_values
                if cuda_ok:
                    torch.cuda.synchronize()

                # 本計測
                wall_total_ms = 0.0
                cuda_total_ms = 0.0
                if cuda_ok:
                    ev_start = torch.cuda.Event(enable_timing=True)
                    ev_end = torch.cuda.Event(enable_timing=True)
                    ev_start.record()
                t_w0 = time.perf_counter()
                for si in range(clean_steps):
                    if use_static:
                        cp = torch.tensor([clean_prefill + warmup_steps + si], device=self.device, dtype=torch.long)
                        out = tfmr(
                            inputs_embeds=dummy_tok,
                            past_key_values=past,
                            cache_position=cp,
                            position_ids=cp.unsqueeze(0),
                            use_cache=True,
                            output_attentions=out_attns,
                            output_hidden_states=False,
                            return_dict=True,
                        )
                    else:
                        out = tfmr(
                            inputs_embeds=dummy_tok,
                            past_key_values=past,
                            use_cache=True,
                            output_attentions=out_attns,
                            output_hidden_states=False,
                            return_dict=True,
                        )
                        past = out.past_key_values
                    _ = t3.speech_head(out.last_hidden_state[:, -1, :])
                if cuda_ok:
                    ev_end.record()
                    torch.cuda.synchronize()
                    cuda_total_ms = float(ev_start.elapsed_time(ev_end))
                wall_total_ms = (time.perf_counter() - t_w0) * 1000.0
        finally:
            if hasattr(cfg, "output_attentions"):
                cfg.output_attentions = orig_out_attn
            if hasattr(cfg, "_attn_implementation"):
                cfg._attn_implementation = orig_attn_impl
            if hasattr(tfmr, "set_attn_implementation"):
                try:
                    tfmr.set_attn_implementation(orig_attn_impl)
                except Exception:
                    pass
            temp_cache = None

        wall_per = wall_total_ms / clean_steps
        cuda_per = (cuda_total_ms / clean_steps) if cuda_ok else wall_per
        vram_alloc = round(torch.cuda.memory_allocated() / (1024 * 1024), 1) if cuda_ok else 0.0
        vram_resv = round(torch.cuda.memory_reserved() / (1024 * 1024), 1) if cuda_ok else 0.0
        gpu_util = None
        if cuda_ok and hasattr(torch.cuda, "utilization"):
            try:
                gpu_util = torch.cuda.utilization()
            except Exception:
                gpu_util = None

        return {
            "t3_backend": clean_be,
            "use_static_cache": use_static,
            "precision": self.active_precision,
            "steps": clean_steps,
            "prefill_len": clean_prefill,
            "prefill_ms": round(prefill_ms, 2),
            "wall_ms_per_step": round(wall_per, 3),
            "cuda_ms_per_step": round(cuda_per, 3),
            "overhead_ms_per_step": round(max(0.0, wall_per - cuda_per), 3),
            "est_it_s": round(1000.0 / max(1e-3, wall_per), 2),
            "vram_allocated_mb": vram_alloc,
            "vram_reserved_mb": vram_resv,
            "gpu_util_pct": gpu_util,
        }


def _extract_bearer_token(request: web.Request) -> str:
    auth = request.headers.get("Authorization", "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _create_backend(vram_fraction: float, require_cuda: bool) -> Any:
    """`VOICE_CLONE_MODEL` (chatterbox / irodori) に応じた推論バックエンドを生成する。"""
    model = str(os.getenv("VOICE_CLONE_MODEL", "chatterbox") or "chatterbox").strip().lower()
    if model == "irodori":
        from irodori_backend import IrodoriBackend

        return IrodoriBackend(_normalize_wav_24k_mono, vram_fraction=vram_fraction, require_cuda=require_cuda)
    if model != "chatterbox":
        raise ValueError(f"Unsupported VOICE_CLONE_MODEL: {model}")
    return ChatterboxAudioSealBackend(vram_fraction=vram_fraction, require_cuda=require_cuda)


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
        else _create_backend(vram_fraction=resolved_vram_frac, require_cuda=require_cuda)
    )

    try:
        sig = inspect.signature(engine.synthesize)
        accepts_speed = "speed" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError, AttributeError):
        accepts_speed = False

    sem = asyncio.Semaphore(1)
    gpu_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="vc_gpu")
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
        if getattr(engine, "prefers_raw_text", False) is True:
            # 漢字かな混じり文を直接読むエンジンは、かな変換前の原文を優先する
            text = str(payload.get("raw_text") or "").strip() or text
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
                        gpu_executor,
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
        has_tuning = hasattr(engine, "set_tuning")
        if not has_tuning and not hasattr(engine, "set_precision"):
            return web.json_response({"error": "Precision switching not supported"}, status=501)
        try:
            payload = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(payload, dict):
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        raw_prec = payload.get("precision")
        raw_t3 = payload.get("t3_backend")
        raw_steps = payload.get("s3gen_steps")

        prec_val: Optional[str] = None
        if raw_prec is not None:
            prec_val = str(raw_prec).strip().lower()
            if prec_val not in ALLOWED_PRECISION_MODES:
                return web.json_response({"error": f"Invalid precision: {prec_val}"}, status=400)

        t3_val: Optional[str] = None
        if raw_t3 is not None:
            t3_val = str(raw_t3).strip().lower()
            if t3_val not in ALLOWED_T3_BACKENDS:
                return web.json_response({"error": f"Invalid t3_backend: {t3_val}"}, status=400)

        steps_val: Optional[int] = None
        if raw_steps is not None:
            try:
                steps_val = _clamp_s3gen_steps(raw_steps)
            except ValueError as e:
                return web.json_response({"error": str(e)}, status=400)

        if prec_val is None and t3_val is None and steps_val is None:
            return web.json_response(
                {"error": "Specify at least one of precision, t3_backend, s3gen_steps"},
                status=400,
            )

        async with sem:
            try:
                if has_tuning:
                    st = await asyncio.get_running_loop().run_in_executor(
                        gpu_executor,
                        lambda: engine.set_tuning(
                            precision=prec_val,
                            t3_backend=t3_val,
                            s3gen_steps=steps_val,
                        ),
                    )
                else:
                    if prec_val is None:
                        return web.json_response({"error": "Tuning options not supported"}, status=501)
                    st = await asyncio.get_running_loop().run_in_executor(gpu_executor, engine.set_precision, prec_val)
            except ValueError as e:
                return web.json_response({"error": str(e)}, status=400)
            except Exception as e:
                logger.exception(f"Precision/tuning switch failed: {e}")
                return web.json_response({"error": "Precision switch failed"}, status=500)
        return web.json_response({"success": True, **st})

    async def handle_diagnostics(request: web.Request) -> web.Response:
        if not resolved_secret:
            return web.json_response({"error": "Engine shared secret is not configured"}, status=503)
        presented = _extract_bearer_token(request)
        if not presented or not hmac.compare_digest(presented, resolved_secret):
            return web.json_response({"error": "Unauthorized"}, status=401)
        if hasattr(engine, "diagnostics"):
            return web.json_response(engine.diagnostics())
        st = engine.status() if hasattr(engine, "status") else {}
        return web.json_response({
            **st,
            "last_t3_fallback": getattr(engine, "last_t3_fallback", None),
            "last_timing": getattr(engine, "last_timing", {}),
        })

    async def handle_bench_step(request: web.Request) -> web.Response:
        if not resolved_secret:
            return web.json_response({"error": "Engine shared secret is not configured"}, status=503)
        presented = _extract_bearer_token(request)
        if not presented or not hmac.compare_digest(presented, resolved_secret):
            return web.json_response({"error": "Unauthorized"}, status=401)
        if not hasattr(engine, "bench_step"):
            return web.json_response({"error": "bench_step not supported"}, status=501)
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            steps = int(payload.get("steps", 30))
            prefill_len = int(payload.get("prefill_len", 180))
            t3_be = str(payload.get("t3_backend", "sdpa") or "sdpa").strip().lower()
            use_static = bool(payload.get("use_static_cache", False))
            verify_parity = bool(payload.get("verify_parity", True))
        except (TypeError, ValueError):
            return web.json_response({"error": "Invalid bench_step parameter"}, status=400)
        if t3_be not in ("sdpa", "legacy", "fast_eager", "cudagraph", "cudagraphs"):
            return web.json_response({"error": f"Invalid t3_backend: {t3_be}"}, status=400)

        async with sem:
            try:
                res = await asyncio.get_running_loop().run_in_executor(
                    gpu_executor,
                    lambda: engine.bench_step(
                        steps=steps,
                        prefill_len=prefill_len,
                        t3_backend=t3_be,
                        use_static_cache=use_static,
                        verify_parity=verify_parity,
                    ),
                )
            except ValueError as e:
                return web.json_response({"error": str(e)}, status=400)
            except Exception as e:
                logger.exception(f"bench_step failed: {e}")
                return web.json_response({"error": f"bench_step failed: {_sanitize_error_msg(e)}"}, status=500)
        return web.json_response({"success": True, **res})

    app = web.Application(client_max_size=24 * 1024 * 1024)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/v1/diagnostics", handle_diagnostics)
    app.router.add_post("/v1/bench_step", handle_bench_step)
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
                            await asyncio.get_running_loop().run_in_executor(gpu_executor, engine.offload_to_cpu)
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

    if hasattr(engine, "warmup"):
        async def _run_warmup() -> None:
            async with sem:
                try:
                    await asyncio.get_running_loop().run_in_executor(gpu_executor, engine.warmup)
                except Exception as e:
                    logger.exception(f"Engine warmup failed: {e}")

        async def _start_warmup(app_ref: web.Application) -> None:
            app_ref["_vc_warmup_task"] = asyncio.create_task(_run_warmup())

        async def _stop_warmup(app_ref: web.Application) -> None:
            app_ref["_vc_warmup_task"].cancel()

        app.on_startup.append(_start_warmup)
        app.on_cleanup.append(_stop_warmup)

    async def _shutdown_gpu_exec(app_ref: web.Application) -> None:
        gpu_executor.shutdown(wait=False)

    app.on_cleanup.append(_shutdown_gpu_exec)
    return app


app = create_app()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "50041"))
    web.run_app(app, host=host, port=port, access_log=None)
