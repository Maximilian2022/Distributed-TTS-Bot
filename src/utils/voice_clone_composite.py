"""ボイスクローン参照音声の Hayamimi 語彙重複ガード付き自動結合モジュール (v2.1)。

- Hayamimi 確定字幕（復号済みテキスト）が似ているサンプル同士を除外し、
  音素・語彙バリエーション豊かな高品質リファレンス（8〜15秒 / 最大4本）を生成する。
- Hayamimi 未稼働時（字幕なし）はセッション・尺の分散でフォールバック選定する。
- 各チャンクは 24kHz mono / 無音トリム / RMS 正規化 (-23dBFS) / 15ms フェード / 200ms ギャップで連結。
"""

from __future__ import annotations

import io
import json
import logging
import re
import unicodedata
import wave
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from src.utils.text_cleaner import get_sudachi_tokenizer

logger = logging.getLogger(__name__)

COMPOSITE_MIN_TOTAL_SEC = 8.0
COMPOSITE_TARGET_MIN_SEC = 10.0
COMPOSITE_TARGET_MAX_SEC = 15.0
COMPOSITE_MAX_SOURCES = 4
COMPOSITE_TEXT_SIM_THRESHOLD = 0.45
COMPOSITE_GAP_MS = 200
MAX_COMPOSITE_CANDIDATES = 3
TARGET_SR = 24000
TARGET_RMS = 10 ** (-23.0 / 20.0)  # -23 dBFS

SINGLE_SOURCE_TYPES = frozenset({"auto_vc", "enroll"})
COMPOSITE_SOURCE_TYPES = frozenset({"auto_composite", "manual_composite"})

# 記号・句読点・空白を除去してひらがな・カタカナ・漢字・英数字のみ残す
_RE_KEEP_TEXT = re.compile(r"[^\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF\u3400-\u4DBF々ーa-z0-9]")


def normalize_transcript_for_similarity(text: str) -> str:
    """語彙重複判定向けにテキストを NFKC 正規化・小文字化・記号除去する。"""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", str(text)).lower().strip()
    return _RE_KEEP_TEXT.sub("", norm)


def _char_bigrams(norm_text: str) -> set[str]:
    if len(norm_text) < 2:
        return {norm_text} if norm_text else set()
    return {norm_text[i:i + 2] for i in range(len(norm_text) - 1)}


def _sudachi_tokens(text: str) -> Optional[set[str]]:
    tokenizer = get_sudachi_tokenizer()
    if tokenizer is None:
        return None
    try:
        from sudachipy import SplitMode

        tokens: set[str] = set()
        for m in tokenizer.tokenize(text, SplitMode.C):
            surf = normalize_transcript_for_similarity(m.surface() or "")
            if surf:
                tokens.add(surf)
            reading = normalize_transcript_for_similarity(m.reading_form() or "")
            if reading and reading != "*":
                tokens.add(reading)
        return tokens if tokens else None
    except Exception:
        return None


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return float(len(a & b)) / float(union) if union > 0 else 0.0


def compute_transcript_similarity(text_a: str, text_b: str) -> float:
    """2 つの発話テキストの語彙類似度 (0.0〜1.0) を算出する。"""
    na = normalize_transcript_for_similarity(text_a)
    nb = normalize_transcript_for_similarity(text_b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    short_s, long_s = (na, nb) if len(na) <= len(nb) else (nb, na)
    if (len(short_s) >= 3 or (len(short_s) == 2 and len(long_s) <= 8)) and short_s in long_s:
        return 1.0

    bigram_sim = _jaccard(_char_bigrams(na), _char_bigrams(nb))
    tok_a = _sudachi_tokens(text_a)
    tok_b = _sudachi_tokens(text_b)
    if tok_a and tok_b:
        return round(max(bigram_sim, _jaccard(tok_a, tok_b)), 4)
    return round(bigram_sim, 4)


def is_transcript_too_similar(
    text_a: str,
    text_b: str,
    threshold: float = COMPOSITE_TEXT_SIM_THRESHOLD,
) -> bool:
    """結合時に語彙被りとみなす類似度か判定する。"""
    if not text_a or not text_b:
        return False
    return compute_transcript_similarity(text_a, text_b) >= float(threshold)


def parse_composite_source_ids(raw: Any) -> List[int]:
    """DB カラムの結合元 ID JSON 文字列（またはリスト）を正の整数リストへ安全変換。"""
    if raw is None or raw == "":
        return []
    val = raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            val = json.loads(s)
        except Exception:
            return []
    if not isinstance(val, (list, tuple)):
        return []
    out: List[int] = []
    seen: set[int] = set()
    for item in val:
        if isinstance(item, bool):
            continue
        try:
            sid = int(item)
        except (TypeError, ValueError):
            continue
        if sid > 0 and sid not in seen:
            seen.add(sid)
            out.append(sid)
    return out


def _candidate_rank_key(s: Dict[str, Any]) -> Tuple[float, int, int]:
    q = float(s.get("quality_score") or 0.0)
    dur = float(s.get("duration_sec") or 0.0)
    # 3〜8秒の自然な単文を同点時に優先
    ideal_dur_bonus = 1 if (3.0 <= dur <= 8.0) else 0
    sid = int(s.get("id") or 0)
    return (q, ideal_dur_bonus, sid)


def select_diverse_composite_sources(
    samples: Sequence[Dict[str, Any]],
    max_sources: int = COMPOSITE_MAX_SOURCES,
    min_total_sec: float = COMPOSITE_MIN_TOTAL_SEC,
    target_min_sec: float = COMPOSITE_TARGET_MIN_SEC,
    target_max_sec: float = COMPOSITE_TARGET_MAX_SEC,
    sim_threshold: float = COMPOSITE_TEXT_SIM_THRESHOLD,
) -> List[Dict[str, Any]]:
    """高品質かつ Hayamimi 語彙被りを避けた 2〜4 本（8〜15 秒）の結合元を選定する。"""
    eligible: List[Dict[str, Any]] = []
    for s in samples:
        if str(s.get("source_type") or "") not in SINGLE_SOURCE_TYPES:
            continue
        dur = float(s.get("duration_sec") or 0.0)
        if dur < 1.5 or dur > target_max_sec:
            continue
        eligible.append(dict(s))

    if len(eligible) < 2:
        return []

    eligible.sort(key=_candidate_rank_key, reverse=True)
    gap_sec = COMPOSITE_GAP_MS / 1000.0
    picked: List[Dict[str, Any]] = []
    deferred_same_session: List[Dict[str, Any]] = []
    total_sec = 0.0

    def _try_add(cand: Dict[str, Any], allow_similar_untranscribed: bool = False) -> bool:
        nonlocal total_sec
        dur = float(cand.get("duration_sec") or 0.0)
        extra_gap = gap_sec if picked else 0.0
        if total_sec + extra_gap + dur > target_max_sec + 0.5:
            return False

        cand_txt = str(cand.get("transcript") or "").strip()
        cand_sess = str(cand.get("session_id") or "")
        for p in picked:
            p_txt = str(p.get("transcript") or "").strip()
            if cand_txt and p_txt:
                if is_transcript_too_similar(cand_txt, p_txt, threshold=sim_threshold):
                    return False
            elif not allow_similar_untranscribed and cand_sess and cand_sess == str(p.get("session_id") or ""):
                if abs(dur - float(p.get("duration_sec") or 0.0)) < 0.3:
                    return False

        picked.append(cand)
        total_sec += extra_gap + dur
        return True

    for cand in eligible:
        if len(picked) >= max_sources:
            break
        if len(picked) >= 2 and total_sec >= target_min_sec:
            break
        if not _try_add(cand, allow_similar_untranscribed=False):
            cand_txt = str(cand.get("transcript") or "").strip()
            if not cand_txt and picked:
                deferred_same_session.append(cand)

    # 他セッション候補が尽きて尺不足の場合のみ、未文字起こしの同一セッション候補を許容
    for cand in deferred_same_session:
        if len(picked) >= max_sources:
            break
        if len(picked) >= 2 and total_sec >= target_min_sec:
            break
        _try_add(cand, allow_similar_untranscribed=True)

    if len(picked) < 2 or total_sec < min_total_sec:
        return []
    return picked


def _wav_bytes_to_float24_mono(wav_bytes: bytes) -> np.ndarray:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())

    if not raw or sr <= 0:
        return np.zeros(0, dtype=np.float32)

    if sw == 2:
        arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        arr = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    elif sw == 1:
        arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sw}")

    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)

    if sr != TARGET_SR and arr.size > 1:
        ratio = TARGET_SR / float(sr)
        new_len = max(1, int(round(arr.size * ratio)))
        x_old = np.linspace(0.0, 1.0, num=arr.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
        arr = np.interp(x_new, x_old, arr).astype(np.float32)
    return arr


def _trim_silence(sig: np.ndarray, threshold: float = 0.01, margin_ms: int = 120) -> np.ndarray:
    if sig.size == 0:
        return sig
    idx = np.flatnonzero(np.abs(sig) >= threshold)
    if idx.size == 0:
        return np.zeros(0, dtype=np.float32)
    margin = int(TARGET_SR * margin_ms / 1000)
    start = max(0, int(idx[0]) - margin)
    end = min(sig.size, int(idx[-1]) + 1 + margin)
    return sig[start:end]


def _normalize_and_fade(sig: np.ndarray, fade_ms: int = 15) -> np.ndarray:
    if sig.size == 0:
        return sig
    out = sig.astype(np.float32, copy=True)
    rms = float(np.sqrt(np.mean(np.square(out)) + 1e-12))
    if rms > 1e-5:
        gain = min(TARGET_RMS / rms, 8.0)
        out *= gain
    peak = float(np.max(np.abs(out)))
    if peak > 0.98:
        out *= (0.98 / peak)
    fade_len = min(int(TARGET_SR * fade_ms / 1000), out.size // 2)
    if fade_len > 1:
        ramp = np.linspace(0.0, 1.0, num=fade_len, dtype=np.float32)
        out[:fade_len] *= ramp
        out[-fade_len:] *= ramp[::-1]
    return out


def build_composite_wav(
    wav_chunks: Sequence[bytes],
    gap_ms: int = COMPOSITE_GAP_MS,
    max_total_sec: float = COMPOSITE_TARGET_MAX_SEC,
) -> Tuple[bytes, float]:
    """複数 WAV を 24kHz mono / 無音トリム / RMS 正規化 / フェード / 200ms ギャップで結合する。"""
    processed: List[np.ndarray] = []
    for chunk in wav_chunks:
        if not chunk or len(chunk) <= 44:
            continue
        sig = _wav_bytes_to_float24_mono(chunk)
        sig = _trim_silence(sig)
        if sig.size < int(TARGET_SR * 0.2):
            continue
        processed.append(_normalize_and_fade(sig, fade_ms=15))

    if not processed:
        raise ValueError("No valid audio chunks to concatenate")

    gap = np.zeros(max(0, int(TARGET_SR * gap_ms / 1000)), dtype=np.float32)
    parts: List[np.ndarray] = []
    for i, seg in enumerate(processed):
        if i > 0 and gap.size > 0:
            parts.append(gap)
        parts.append(seg)
    combined = np.concatenate(parts)

    max_samples = int(TARGET_SR * float(max_total_sec))
    if combined.size > max_samples:
        combined = combined[:max_samples].copy()
        fade_out = min(int(TARGET_SR * 0.02), combined.size)
        if fade_out > 1:
            combined[-fade_out:] *= np.linspace(1.0, 0.0, num=fade_out, dtype=np.float32)

    pcm16 = np.clip(combined * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SR)
        wf.writeframes(pcm16.tobytes())
    dur_sec = round(combined.size / float(TARGET_SR), 2)
    return buf.getvalue(), dur_sec


def append_laugh_clips(ref_wav: bytes, laugh_wavs: Sequence[bytes]) -> bytes:
    """参照音声の後ろに笑い声をつなぐ。参照音声側は加工せず、笑い声の音量だけをそろえる。"""
    ref = _wav_bytes_to_float24_mono(ref_wav)
    ref_rms = float(np.sqrt(np.mean(ref * ref) + 1e-12))
    gap = np.zeros(int(TARGET_SR * COMPOSITE_GAP_MS / 1000), dtype=np.float32)
    parts: List[np.ndarray] = [ref]
    for raw in laugh_wavs:
        clip = _normalize_and_fade(_trim_silence(_wav_bytes_to_float24_mono(raw)), fade_ms=15)
        rms = float(np.sqrt(np.mean(clip * clip) + 1e-12))
        parts += [gap, clip * (ref_rms / rms)]
    pcm16 = np.clip(np.concatenate(parts) * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SR)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()
