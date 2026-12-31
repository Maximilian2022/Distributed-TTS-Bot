"""Master CPU 上で動作するボイスクローン音声収集・品質選別・複数セッション一致判定モジュール。

設計原則:
- PyTorch や RTX 3090 を一切使わず、Master 側 CPU (`numpy` + 標準ライブラリ) で完結させ、
  生音声を LAN 越しに推論ノードへ流さない。
- 任意で `voice_clone_selector_url` が設定されている場合はローカル CPU の Silero VAD + ECAPA
  HTTP セレクターへ委譲可能 (未設定・失敗時は内蔵軽量選別器で動作)。
- UDP スレッドから呼ばれる `on_verified_pcm` は非ブロッキングなメモリ蓄積のみ行い、
  同時発話 (`other_active_ssrcs > 0`) を検知したセグメントは即座に破棄する。
- マルチ Bot 重複収集を DB ロック (`acquire_voice_clone_collect_lock`) で排他する。
- 採用音声・特徴ベクトルはすべてユーザー別 DEK で AES-256-GCM 暗号化して保存する。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import math
import threading
import time
import uuid
import wave
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp
import numpy as np

from src.stt.laugh_detector import LAUGH_MAX_SEC, LAUGH_MIN_SEC, LaughAnalysis, analyze_laugh, is_laugh_transcript
from src.tts.laugh import LAUGH_SOURCE_TYPE
from src.utils import denoise
from src.utils.async_task import safe_create_task
from src.utils.voice_clone_composite import (
    COMPOSITE_SOURCE_TYPES,
    MAX_COMPOSITE_CANDIDATES,
    SINGLE_SOURCE_TYPES,
    build_composite_wav,
    parse_composite_source_ids,
    select_diverse_composite_sources,
)
from src.utils.voice_clone_crypto import VoiceCloneCrypto, validate_user_relative_file
from src.utils.voice_clone_storage import load_encrypted_audio_blob, save_encrypted_audio_blob

logger = logging.getLogger(__name__)

# Discord VC 標準 PCM: 48kHz / Stereo / 16-bit signed LE (20ms = 3840 bytes)
DISCORD_SR = 48000
DISCORD_CHANNELS = 2
TARGET_SR = 24000

MIN_SEGMENT_SEC = 1.5
MAX_SEGMENT_SEC = 15.0
SILENCE_FLUSH_SEC = 0.40
MAX_SAMPLES_PER_USER = 12
MIN_REPLACE_QUALITY_DELTA = 0.03
TRANSCRIPT_RETENTION_SEC = 60.0
TRANSCRIPT_BACKFILL_WINDOW_SEC = 6.0
ECAPA_SIMILARITY_THRESHOLD = 0.65
REQUIRED_AUTO_SESSIONS = 2
MAX_LAUGH_SAMPLES_PER_USER = 6
# 笑い声の候補を確定する前に、Hayamimi の字幕が届くのを待つ時間
LAUGH_TRANSCRIPT_WAIT_SEC = 3.5
# U4-B: 採用済みサンプルの合計秒数・件数・最良品質スコアによる承認待ち昇格基準
PROMOTION_MIN_SAMPLES = 2
PROMOTION_MIN_TOTAL_SEC = 5.0
PROMOTION_MIN_BEST_QUALITY = 0.50

_EVENT_RING_MAXLEN = 50
_NOISY_REASONS = frozenset({"too_short", "contaminated"})
_NOISY_EVENT_COOLDOWN_SEC = 10.0


def _similarity_bucket(sim: Optional[float]) -> Optional[str]:
    if sim is None:
        return None
    try:
        val = float(sim)
    except (TypeError, ValueError):
        return None
    if val >= 0.80:
        return "high"
    if val >= ECAPA_SIMILARITY_THRESHOLD:
        return "medium"
    return "low"


def _pcm48_stereo_to_float48_mono(pcm: bytes) -> np.ndarray:
    aligned = len(pcm) & ~3
    if aligned < 4:
        return np.zeros(0, dtype=np.float32)
    arr = np.frombuffer(memoryview(pcm)[:aligned], dtype=np.int16).reshape(-1, 2)
    return arr.astype(np.float32).mean(axis=1) / 32768.0


def _pcm48_stereo_to_float24_mono(pcm: bytes) -> np.ndarray:
    """48kHz Stereo 16-bit PCM を 24kHz Mono float32 [-1.0, 1.0] へ高速ダウンサンプリング。"""
    mono48 = _pcm48_stereo_to_float48_mono(pcm)
    # 2 サンプル平均による簡易アンチエイリアシング 2:1 間引き (48kHz -> 24kHz)
    even = mono48.size & ~1
    if even < 2:
        return np.zeros(0, dtype=np.float32)
    return mono48[:even].reshape(-1, 2).mean(axis=1).astype(np.float32)


def _float24_to_wav_bytes(sig: np.ndarray) -> bytes:
    pcm16 = np.clip(sig * 32767.0, -32768.0, 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(TARGET_SR)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _extract_speaker_fingerprint(sig: np.ndarray, sr: int = TARGET_SR) -> List[float]:
    """軽量話者特徴ベクトル (24 次元・L2 正規化・対数バンドエネルギー統計) を算出。"""
    frame_len = 512
    hop = 256
    if sig.size < frame_len:
        return [0.0] * 24
    # 有声フレームのみ抽出
    rms_all = []
    frames = []
    for start in range(0, sig.size - frame_len + 1, hop):
        fr = sig[start:start + frame_len]
        r = float(np.sqrt(np.mean(fr * fr) + 1e-12))
        rms_all.append(r)
        frames.append(fr)
    if not frames:
        return [0.0] * 24
    thr = max(0.012, float(np.percentile(rms_all, 45)))
    voiced = [fr for fr, r in zip(frames, rms_all) if r >= thr]
    if len(voiced) < 3:
        voiced = frames
    win = np.hanning(frame_len).astype(np.float32)
    mat = np.stack([np.abs(np.fft.rfft(fr * win)) ** 2 for fr in voiced], axis=0)
    log_spec = np.log(mat + 1e-9)
    # 12 バンドへ集約 → 平均 + 標準偏差 = 24 次元
    edges = np.linspace(1, log_spec.shape[1], 13, dtype=int)
    bands = []
    for i in range(12):
        lo, hi = int(edges[i]), max(int(edges[i]) + 1, int(edges[i + 1]))
        bands.append(log_spec[:, lo:hi].mean(axis=1))
    bmat = np.stack(bands, axis=1)
    means = bmat.mean(axis=0)
    means = means - means.mean()  # 音量依存除去
    stds = bmat.std(axis=0)
    vec = np.concatenate([means, stds]).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    if norm > 1e-8:
        vec = vec / norm
    return [float(x) for x in vec]


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    a = np.asarray(vec_a, dtype=np.float32)
    b = np.asarray(vec_b, dtype=np.float32)
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom <= 1e-8:
        return 0.0
    return float(np.clip(np.dot(a, b) / denom, -1.0, 1.0))


@dataclass
class ScreeningResult:
    accepted: bool
    reason: str
    duration_sec: float
    quality_score: float
    voiced_ratio: float
    snr_db: float
    wav_bytes: bytes = b""
    embedding: List[float] = field(default_factory=list)


class VoiceCloneSegmentScreener:
    """Master CPU 上で動作する音声品質選別・簡易 VAD・特徴抽出器。"""

    def __init__(self, selector_url: str = "", shared_secret: str = ""):
        self.selector_url = str(selector_url or "").strip().rstrip("/")
        self.shared_secret = str(shared_secret or "").strip()

    def screen_pcm_sync(self, pcm_48k_stereo: bytes) -> ScreeningResult:
        return self.screen_signal(_pcm48_stereo_to_float24_mono(pcm_48k_stereo))

    @staticmethod
    def screen_signal(sig: np.ndarray) -> ScreeningResult:
        """24kHz mono の音声が、声の見本として使えるかを調べる。"""
        dur = sig.size / float(TARGET_SR) if TARGET_SR > 0 else 0.0
        if dur < MIN_SEGMENT_SEC:
            return ScreeningResult(False, "too_short", dur, 0.0, 0.0, 0.0)
        if dur > MAX_SEGMENT_SEC:
            sig = sig[: int(MAX_SEGMENT_SEC * TARGET_SR)]
            dur = MAX_SEGMENT_SEC

        # 20ms フレームエネルギー統計
        frame_len = int(TARGET_SR * 0.02)
        n_frames = sig.size // frame_len
        if n_frames < 10:
            return ScreeningResult(False, "too_short", dur, 0.0, 0.0, 0.0)
        frames = sig[: n_frames * frame_len].reshape(n_frames, frame_len)
        rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
        noise_floor = float(np.percentile(rms, 15))
        speech_level = float(np.percentile(rms, 85))
        snr_db = 20.0 * math.log10((speech_level + 1e-6) / (noise_floor + 1e-6))

        voiced_thr = max(0.015, noise_floor * 2.2)
        voiced_mask = rms >= voiced_thr
        voiced_ratio = float(np.mean(voiced_mask))
        clip_ratio = float(np.mean(np.abs(sig) >= 0.985))

        # 極端なホワイトノイズ / SE 排除 (有声部のゼロ交差率)
        voiced_frames = frames[voiced_mask]
        if voiced_frames.size > 0:
            zcr = float(np.mean(np.abs(np.diff(np.signbit(voiced_frames), axis=1))))
        else:
            zcr = 1.0

        if speech_level < 0.02:
            return ScreeningResult(False, "too_quiet", dur, 0.0, voiced_ratio, snr_db)
        if clip_ratio >= 0.02:
            return ScreeningResult(False, "clipped", dur, 0.0, voiced_ratio, snr_db)
        if voiced_ratio < 0.45:
            return ScreeningResult(False, "low_voiced_ratio", dur, 0.0, voiced_ratio, snr_db)
        if snr_db < 8.0:
            return ScreeningResult(False, "low_snr", dur, 0.0, voiced_ratio, snr_db)
        if zcr > 0.35:
            return ScreeningResult(False, "noise_or_se", dur, 0.0, voiced_ratio, snr_db)

        # 品質スコア (0.0〜1.0)
        snr_score = min(1.0, max(0.0, (snr_db - 8.0) / 22.0))
        dur_score = min(1.0, dur / 6.0)
        quality = round(0.45 * voiced_ratio + 0.35 * snr_score + 0.20 * dur_score, 4)

        wav_bytes = _float24_to_wav_bytes(sig)
        emb = _extract_speaker_fingerprint(sig, TARGET_SR)
        return ScreeningResult(
            accepted=True,
            reason="ok",
            duration_sec=round(dur, 2),
            quality_score=quality,
            voiced_ratio=round(voiced_ratio, 3),
            snr_db=round(snr_db, 2),
            wav_bytes=wav_bytes,
            embedding=emb,
        )

    async def screen_pcm(self, pcm_48k_stereo: bytes) -> ScreeningResult:
        """任意の外部 CPU Silero+ECAPA サービスがあれば委譲し、未設定・失敗時は内蔵選別器を使用。"""
        base = await asyncio.to_thread(self.screen_pcm_sync, pcm_48k_stereo)
        if not base.accepted or not self.selector_url:
            return base
        try:
            headers = {"Content-Type": "application/json"}
            if self.shared_secret:
                headers["Authorization"] = f"Bearer {self.shared_secret}"
            payload = {"wav_b64": base64.b64encode(base.wav_bytes).decode("ascii")}
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15.0)) as sess:
                async with sess.post(f"{self.selector_url}/v1/select", json=payload, headers=headers) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if not data.get("accepted", True):
                            return ScreeningResult(False, str(data.get("reason") or "selector_rejected"), base.duration_sec, 0.0, base.voiced_ratio, base.snr_db)
                        if isinstance(data.get("embedding"), list) and data["embedding"]:
                            base.embedding = [float(x) for x in data["embedding"]]
                        if data.get("quality_score") is not None:
                            base.quality_score = float(data["quality_score"])
        except Exception as e:
            logger.debug(f"[VoiceClone] External selector unavailable, using local CPU screener: {e}")
        return base


@dataclass
class _ActiveBuffer:
    guild_id: int
    user_id: int
    session_id: str
    source_type: str = "auto_vc"
    started_at: float = 0.0
    last_ts: float = 0.0
    contaminated: bool = False
    chunks: List[bytes] = field(default_factory=list)
    total_bytes: int = 0


class VoiceCloneCollector:
    """同意済みユーザーの確定 SSRC 音声を安全に収集・選別・暗号化保存するマネージャ。"""

    def __init__(
        self,
        db: Any,
        config: Any,
        bot_index: int = 1,
        screener: Optional[VoiceCloneSegmentScreener] = None,
        similarity_threshold: float = ECAPA_SIMILARITY_THRESHOLD,
    ):
        self.db = db
        self.config = config
        self.bot_index = int(bot_index or 1)
        self.screener = screener or VoiceCloneSegmentScreener(
            selector_url=getattr(config, "voice_clone_selector_url", ""),
            shared_secret=getattr(config, "worker_shared_secret", ""),
        )
        self.similarity_threshold = float(similarity_threshold)
        self._lock = threading.Lock()
        self._buffers: Dict[Tuple[int, int], _ActiveBuffer] = {}
        self._enroll_targets: Dict[Tuple[int, int], Tuple[float, asyncio.Future, str]] = {}
        self._guild_session_ids: Dict[int, str] = {}
        self._announced_guilds: set[int] = set()
        self._eligible_users_cache: Dict[int, set[int]] = {}
        self._max_buf_bytes = int(DISCORD_SR * DISCORD_CHANNELS * 2 * MAX_SEGMENT_SEC)
        self._min_buf_bytes = int(DISCORD_SR * DISCORD_CHANNELS * 2 * MIN_SEGMENT_SEC)
        # 進捗可視化用メモリ構造 (本文・生音声・SSRC・同席者 ID は一切保持しない)
        self.started_at: float = time.time()
        self._user_events: Dict[int, deque] = {}
        self._user_reason_counts: Dict[int, Dict[str, int]] = {}
        self._user_live: Dict[int, Dict[str, Any]] = {}
        self._guild_tap_modes: Dict[int, str] = {}
        self._global_reason_counts: Dict[str, int] = {}
        # Hayamimi 確定字幕リングバッファ (user_id 単位で purge_user_memory で即時消去)
        self._recent_transcripts: Dict[Tuple[int, int], deque] = {}
        self._recent_saved_samples: Dict[Tuple[int, int], Tuple[int, float, float]] = {}

    def _ensure_user_live(self, uid: int) -> Dict[str, Any]:
        st = self._user_live.get(uid)
        if st is None:
            st = {
                "last_packet_at": 0.0,
                "last_accept_at": 0.0,
                "last_reject_at": 0.0,
                "last_reject_reason": "",
                "last_event_by_reason": {},
            }
            self._user_live[uid] = st
        return st

    def _record_outcome(
        self,
        user_id: int,
        guild_id: int,
        source_type: str,
        accepted: bool,
        reason: str,
        duration_sec: float = 0.0,
        quality_score: Optional[float] = None,
        similarity: Optional[float] = None,
    ) -> None:
        uid = int(user_id)
        gid = int(guild_id or 0)
        now_ts = time.time()
        clean_reason = str(reason or ("accepted" if accepted else "unknown"))[:64]
        count_key = "accepted" if accepted else clean_reason
        with self._lock:
            ucounts = self._user_reason_counts.setdefault(uid, {})
            ucounts[count_key] = ucounts.get(count_key, 0) + 1
            self._global_reason_counts[count_key] = self._global_reason_counts.get(count_key, 0) + 1

            live = self._ensure_user_live(uid)
            if accepted:
                live["last_accept_at"] = now_ts
            else:
                live["last_reject_at"] = now_ts
                live["last_reject_reason"] = clean_reason

            should_append = True
            if (not accepted) and clean_reason in _NOISY_REASONS:
                last_by = live["last_event_by_reason"]
                prev_ts = float(last_by.get(clean_reason) or 0.0)
                if (now_ts - prev_ts) < _NOISY_EVENT_COOLDOWN_SEC:
                    should_append = False
                else:
                    last_by[clean_reason] = now_ts

            if should_append:
                ring = self._user_events.get(uid)
                if ring is None:
                    ring = deque(maxlen=_EVENT_RING_MAXLEN)
                    self._user_events[uid] = ring
                ring.append({
                    "ts": round(now_ts, 3),
                    "guild_id": gid,
                    "source_type": str(source_type or "auto_vc"),
                    "accepted": bool(accepted),
                    "reason": clean_reason,
                    "duration_sec": round(float(duration_sec or 0.0), 2),
                    "quality_score": round(float(quality_score), 4) if quality_score is not None else None,
                    "similarity_bucket": _similarity_bucket(similarity),
                })

    def set_guild_tap_mode(self, guild_id: int, mode: str) -> None:
        gid = int(guild_id)
        clean = str(mode or "").strip()
        with self._lock:
            if clean:
                self._guild_tap_modes[gid] = clean
            else:
                self._guild_tap_modes.pop(gid, None)

    def purge_user_memory(self, user_id: int) -> None:
        uid = int(user_id)
        with self._lock:
            self._user_events.pop(uid, None)
            self._user_reason_counts.pop(uid, None)
            self._user_live.pop(uid, None)
            for key in [k for k in list(self._buffers.keys()) if k[1] == uid]:
                self._buffers.pop(key, None)
            for key in [k for k in list(self._recent_transcripts.keys()) if k[1] == uid]:
                self._recent_transcripts.pop(key, None)
            for key in [k for k in list(self._recent_saved_samples.keys()) if k[1] == uid]:
                self._recent_saved_samples.pop(key, None)
            for gid, users in list(self._eligible_users_cache.items()):
                users.discard(uid)
                if not users:
                    self._eligible_users_cache.pop(gid, None)

    def get_user_progress_snapshot(self, user_id: int) -> Dict[str, Any]:
        uid = int(user_id)
        bytes_per_sec = float(DISCORD_SR * DISCORD_CHANNELS * 2)
        with self._lock:
            listening_guilds = [gid for gid, users in self._eligible_users_cache.items() if uid in users]
            for (gid, buid) in self._enroll_targets.keys():
                if buid == uid and gid not in listening_guilds:
                    listening_guilds.append(gid)
            tap_modes = sorted({self._guild_tap_modes[g] for g in listening_guilds if g in self._guild_tap_modes})
            buf_sec = 0.0
            for (gid, buid), buf in self._buffers.items():
                if buid == uid and not buf.contaminated:
                    buf_sec = max(buf_sec, buf.total_bytes / bytes_per_sec)
            live = self._user_live.get(uid) or {}
            reason_counts = dict(self._user_reason_counts.get(uid) or {})
            events = list(self._user_events.get(uid) or [])
        return {
            "started_at": self.started_at,
            "listening_guilds": listening_guilds,
            "tap_modes": tap_modes,
            "buffer_sec": round(buf_sec, 2),
            "last_packet_at": float(live.get("last_packet_at") or 0.0),
            "last_accept_at": float(live.get("last_accept_at") or 0.0),
            "last_reject_at": float(live.get("last_reject_at") or 0.0),
            "last_reject_reason": str(live.get("last_reject_reason") or ""),
            "reason_counts": reason_counts,
            "recent_events": events,
        }

    def get_admin_collector_summary(self) -> Dict[str, Any]:
        with self._lock:
            active_guilds = sorted(set(self._eligible_users_cache.keys()) | {k[0] for k in self._enroll_targets.keys()})
            eligible_uids = set()
            for users in self._eligible_users_cache.values():
                eligible_uids.update(users)
            tap_modes = {str(g): m for g, m in self._guild_tap_modes.items() if g in active_guilds}
            return {
                "bot_index": self.bot_index,
                "started_at": self.started_at,
                "active_guilds": len(active_guilds),
                "eligible_users_count": len(eligible_uids),
                "tap_modes": tap_modes,
                "global_reason_counts": dict(self._global_reason_counts),
            }

    @staticmethod
    def _resolve_future_safe(
        fut: Optional[asyncio.Future],
        result: Dict[str, Any],
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        if fut is None or fut.done():
            return
        target_loop = loop
        if target_loop is None and hasattr(fut, "get_loop"):
            try:
                target_loop = fut.get_loop()
            except Exception:
                target_loop = None
        if target_loop is not None and target_loop.is_running():
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is target_loop:
                if not fut.done():
                    fut.set_result(result)
            else:
                def _apply() -> None:
                    if not fut.done():
                        fut.set_result(result)
                target_loop.call_soon_threadsafe(_apply)
        else:
            if not fut.done():
                fut.set_result(result)

    def has_active_work(self) -> bool:
        with self._lock:
            return bool(self._eligible_users_cache or self._enroll_targets or self._buffers)

    def cancel_enroll_capture(self, guild_id: int, user_id: int, reason: str = "timeout") -> None:
        key = (int(guild_id), int(user_id))
        with self._lock:
            target = self._enroll_targets.pop(key, None)
            self._buffers.pop(key, None)
        if target is not None:
            self._resolve_future_safe(target[1], {"accepted": False, "reason": reason})

    def get_or_create_session_id(self, guild_id: int) -> str:
        gid = int(guild_id)
        sid = self._guild_session_ids.get(gid)
        if not sid:
            sid = f"g{gid}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
            self._guild_session_ids[gid] = sid
        return sid

    def clear_guild_session(self, guild_id: int) -> None:
        gid = int(guild_id)
        removed_futs: List[asyncio.Future] = []
        with self._lock:
            self._guild_session_ids.pop(gid, None)
            self._announced_guilds.discard(gid)
            self._eligible_users_cache.pop(gid, None)
            self._guild_tap_modes.pop(gid, None)
            for key in [k for k in list(self._buffers.keys()) if k[0] == gid]:
                self._buffers.pop(key, None)
            for key in [k for k in list(self._enroll_targets.keys()) if k[0] == gid]:
                _dl, fut, _sid = self._enroll_targets.pop(key)
                removed_futs.append(fut)
        for fut in removed_futs:
            self._resolve_future_safe(fut, {"accepted": False, "reason": "vc_disconnected"})

    def mark_guild_announced(self, guild_id: int) -> bool:
        """セッション初回のみ True を返す (録音中告知の重複送信防止)。"""
        gid = int(guild_id)
        if gid in self._announced_guilds:
            return False
        self._announced_guilds.add(gid)
        return True

    def set_eligible_users(self, guild_id: int, user_ids: set[int]) -> None:
        gid = int(guild_id)
        with self._lock:
            if user_ids:
                self._eligible_users_cache[gid] = {int(u) for u in user_ids}
            else:
                self._eligible_users_cache.pop(gid, None)

    def start_enroll_capture(self, guild_id: int, user_id: int, seconds: int = 20) -> asyncio.Future:
        """明示的な `/myvoice enroll` 録音を予約し、完了結果 Future を返す。"""
        loop = asyncio.get_running_loop()
        gid, uid = int(guild_id), int(user_id)
        dur = max(10, min(30, int(seconds or 20)))
        enroll_sid = f"enroll-{gid}-{uid}-{int(time.time())}-{uuid.uuid4().hex[:6]}"
        fut: asyncio.Future = loop.create_future()
        with self._lock:
            prev = self._enroll_targets.pop((gid, uid), None)
            self._enroll_targets[(gid, uid)] = (time.time() + dur, fut, enroll_sid)
            # 既存バッファはリセットしてクリーン録音
            self._buffers.pop((gid, uid), None)
        if prev is not None:
            self._resolve_future_safe(prev[1], {"accepted": False, "reason": "replaced_by_new_enroll"}, loop=loop)
        return fut

    def on_verified_pcm(
        self,
        guild_id: int,
        user_id: int,
        ssrc: int,
        pcm_48k_stereo: bytes,
        now: float,
        other_active_ssrcs: int,
        loop: Optional[asyncio.AbstractEventLoop] = None,
    ) -> None:
        """UDP スレッドから呼ばれる軽量非ブロッキングタップ。同時発話時は即破棄。"""
        if not pcm_48k_stereo:
            return
        gid, uid = int(guild_id), int(user_id)
        key = (gid, uid)

        to_schedule: List[Tuple[_ActiveBuffer, Optional[asyncio.Future]]] = []
        with self._lock:
            enroll = self._enroll_targets.get(key)
            # enroll 締切後でも未確定バッファが残っていれば確実に enroll として確定させる
            if enroll is not None and now > enroll[0]:
                self._enroll_targets.pop(key, None)
                finished_late = self._buffers.pop(key, None)
                if finished_late is not None and finished_late.source_type == "enroll":
                    to_schedule.append((finished_late, enroll[1]))
                else:
                    self._resolve_future_safe(enroll[1], {"accepted": False, "reason": "no_audio_captured"}, loop=loop)
                enroll = None

            is_enroll = enroll is not None and now <= enroll[0]
            if not is_enroll:
                eligible = self._eligible_users_cache.get(gid)
                if not eligible or uid not in eligible:
                    if not to_schedule:
                        return
                else:
                    self._ensure_user_live(uid)["last_packet_at"] = now
                    buf = self._buffers.get(key)
                    if buf is None:
                        buf = _ActiveBuffer(
                            guild_id=gid,
                            user_id=uid,
                            session_id=self.get_or_create_session_id(gid),
                            source_type="auto_vc",
                            started_at=now,
                            last_ts=now,
                        )
                        self._buffers[key] = buf

                    if other_active_ssrcs > 0:
                        buf.contaminated = True
                    else:
                        if buf.chunks and (now - buf.last_ts) >= SILENCE_FLUSH_SEC:
                            finished_gap = self._buffers.pop(key)
                            to_schedule.append((finished_gap, None))
                            buf = _ActiveBuffer(
                                guild_id=gid,
                                user_id=uid,
                                session_id=self.get_or_create_session_id(gid),
                                source_type="auto_vc",
                                started_at=now,
                                last_ts=now,
                            )
                            self._buffers[key] = buf

                        buf.last_ts = now
                        buf.chunks.append(bytes(pcm_48k_stereo))
                        buf.total_bytes += len(pcm_48k_stereo)

                        max_limit = int(DISCORD_SR * DISCORD_CHANNELS * 2 * MAX_SEGMENT_SEC)
                        if buf.total_bytes >= max_limit:
                            finished_full = self._buffers.pop(key)
                            to_schedule.append((finished_full, None))
            else:
                self._ensure_user_live(uid)["last_packet_at"] = now
                buf = self._buffers.get(key)
                if buf is None:
                    buf = _ActiveBuffer(
                        guild_id=gid,
                        user_id=uid,
                        session_id=enroll[2],
                        source_type="enroll",
                        started_at=now,
                        last_ts=now,
                    )
                    self._buffers[key] = buf

                buf.last_ts = now
                buf.chunks.append(bytes(pcm_48k_stereo))
                buf.total_bytes += len(pcm_48k_stereo)

                max_limit = int(DISCORD_SR * DISCORD_CHANNELS * 2 * 30)
                if buf.total_bytes >= max_limit or now >= enroll[0]:
                    finished_enr = self._buffers.pop(key)
                    self._enroll_targets.pop(key, None)
                    to_schedule.append((finished_enr, enroll[1]))

        for finished_buf, enroll_fut in to_schedule:
            self._schedule_process(finished_buf, loop, enroll_fut=enroll_fut)

    def flush_expired(self, now: Optional[float] = None, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        """無音終了または enroll タイムアウトしたバッファを確定処理へ送出。"""
        ts = time.time() if now is None else now
        to_schedule: List[Tuple[_ActiveBuffer, Optional[asyncio.Future]]] = []
        expired_no_audio: List[asyncio.Future] = []
        with self._lock:
            for key, buf in list(self._buffers.items()):
                enroll = self._enroll_targets.get(key)
                if buf.source_type == "enroll" and enroll is not None:
                    if ts >= enroll[0]:
                        finished = self._buffers.pop(key)
                        self._enroll_targets.pop(key, None)
                        to_schedule.append((finished, enroll[1]))
                    continue
                if (ts - buf.last_ts) >= SILENCE_FLUSH_SEC:
                    finished = self._buffers.pop(key)
                    to_schedule.append((finished, None))

            for key, (dl, fut, _sid) in list(self._enroll_targets.items()):
                if ts >= dl and key not in self._buffers:
                    self._enroll_targets.pop(key, None)
                    expired_no_audio.append(fut)

        for finished_buf, enroll_fut in to_schedule:
            self._schedule_process(finished_buf, loop, enroll_fut=enroll_fut)
        for fut in expired_no_audio:
            self._resolve_future_safe(fut, {"accepted": False, "reason": "no_audio_captured"}, loop=loop)

    def record_hayamimi_transcript(
        self,
        guild_id: int,
        user_id: int,
        text: str,
        ts: Optional[float] = None,
    ) -> None:
        """Hayamimi の確定字幕を一時保持し、直前保存サンプルへの遅延補完＆自動結合再評価を行う。"""
        cleaned = str(text or "").strip()[:300]
        if not cleaned:
            return
        gid, uid = int(guild_id or 0), int(user_id or 0)
        if gid <= 0 or uid <= 0:
            return
        now_ts = time.time() if ts is None else float(ts)
        key = (gid, uid)
        backfill_target: Optional[Tuple[int, float, float]] = None
        with self._lock:
            dq = self._recent_transcripts.get(key)
            if dq is None:
                dq = deque(maxlen=24)
                self._recent_transcripts[key] = dq
            while dq and (now_ts - dq[0][0]) > TRANSCRIPT_RETENTION_SEC:
                dq.popleft()
            dq.append((now_ts, cleaned))
            saved = self._recent_saved_samples.get(key)
            if saved is not None:
                sid, s_start, s_end = saved
                if (s_start - 1.5) <= now_ts <= (s_end + TRANSCRIPT_BACKFILL_WINDOW_SEC):
                    backfill_target = saved

        if backfill_target is not None:
            sid, s_start, s_end = backfill_target
            matched_text = self._collect_transcript_window(gid, uid, s_start - 1.5, s_end + TRANSCRIPT_BACKFILL_WINDOW_SEC)
            if matched_text:
                try:
                    asyncio.get_running_loop()
                    safe_create_task(
                        self._backfill_sample_transcript_and_composite(uid, gid, sid, matched_text),
                        name=f"vc_clone_txt_backfill_{uid}_{sid}",
                    )
                except RuntimeError:
                    pass

    def _collect_transcript_window(
        self,
        guild_id: int,
        user_id: int,
        win_start: float,
        win_end: float,
    ) -> str:
        key = (int(guild_id or 0), int(user_id or 0))
        with self._lock:
            dq = self._recent_transcripts.get(key)
            if not dq:
                return ""
            parts = [txt for (ts, txt) in dq if win_start <= ts <= win_end and txt]
        return " ".join(parts).strip()[:300]

    async def _backfill_sample_transcript_and_composite(
        self,
        user_id: int,
        guild_id: int,
        sample_id: int,
        transcript_text: str,
    ) -> None:
        try:
            data_dir = getattr(self.config, "data_dir", None) or str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)
            crypto = VoiceCloneCrypto(data_dir=data_dir)
            if not crypto.is_enabled():
                return
            profile = await self.db.get_voice_clone_profile(int(user_id))
            if not profile or not profile.get("wrapped_dek") or profile.get("status") == "revoked":
                return
            dek = crypto.unwrap_dek(str(profile["wrapped_dek"]), int(user_id))
            enc = crypto.encrypt_transcript(transcript_text, dek, int(user_id))
            if enc and hasattr(self.db, "update_voice_clone_sample_transcript"):
                await self.db.update_voice_clone_sample_transcript(int(user_id), int(sample_id), enc)
                await self._maybe_build_auto_composite(
                    uid=int(user_id),
                    guild_id=int(guild_id),
                    session_id=str(profile.get("last_session_id") or ""),
                    dek=dek,
                    crypto=crypto,
                    data_dir=data_dir,
                    profile=profile,
                    update_reference=(str(profile.get("status") or "") in ("collecting", "pending_approval")),
                )
        except Exception as e:
            logger.debug(f"[VoiceClone] Transcript backfill skipped for user {user_id}: {e}")

    def _schedule_process(
        self,
        buf: _ActiveBuffer,
        loop: Optional[asyncio.AbstractEventLoop],
        enroll_fut: Optional[asyncio.Future] = None,
    ) -> None:
        bytes_per_sec = float(DISCORD_SR * DISCORD_CHANNELS * 2)
        dur_est = round(buf.total_bytes / bytes_per_sec, 2) if bytes_per_sec > 0 else 0.0
        if buf.contaminated:
            self._record_outcome(buf.user_id, buf.guild_id, buf.source_type, False, "contaminated", duration_sec=dur_est)
            self._resolve_future_safe(enroll_fut, {"accepted": False, "reason": "contaminated"}, loop=loop)
            return
        too_short = buf.total_bytes < self._min_buf_bytes
        maybe_laugh = buf.source_type == "auto_vc" and LAUGH_MIN_SEC <= dur_est <= LAUGH_MAX_SEC + 1.0
        if too_short and not (maybe_laugh and self._has_event_loop(loop)):
            self._record_outcome(buf.user_id, buf.guild_id, buf.source_type, False, "too_short", duration_sec=dur_est)
            self._resolve_future_safe(enroll_fut, {"accepted": False, "reason": "too_short"}, loop=loop)
            return
        pcm_bytes = b"".join(buf.chunks)

        async def _process() -> Dict[str, Any]:
            if maybe_laugh:
                try:
                    laugh = await self._process_laugh_candidate(buf, pcm_bytes, too_short=too_short)
                except Exception as e:
                    logger.warning(f"[VoiceClone] Laugh sample processing failed for user {buf.user_id}: {e}")
                    laugh = None
                if laugh is not None:
                    return laugh
                if too_short:
                    self._record_outcome(
                        buf.user_id, buf.guild_id, buf.source_type, False, "too_short", duration_sec=dur_est
                    )
                    return {"accepted": False, "reason": "too_short"}
            return await self.process_captured_segment(
                guild_id=buf.guild_id,
                user_id=buf.user_id,
                session_id=buf.session_id,
                pcm_bytes=pcm_bytes,
                source_type=buf.source_type,
                started_at=buf.started_at,
                ended_at=buf.last_ts,
            )

        async def _run_and_resolve() -> None:
            try:
                res = await _process()
            except Exception as e:
                logger.warning(f"[VoiceClone] Segment processing error for user {buf.user_id}: {e}")
                res = {"accepted": False, "reason": f"error:{type(e).__name__}"}
            self._resolve_future_safe(enroll_fut, res, loop=loop)

        if loop and loop.is_running():
            loop.call_soon_threadsafe(lambda: safe_create_task(_run_and_resolve(), name=f"vc_clone_proc_{buf.user_id}"))
        else:
            try:
                asyncio.get_running_loop()
                safe_create_task(_run_and_resolve(), name=f"vc_clone_proc_{buf.user_id}")
            except RuntimeError:
                self._resolve_future_safe(enroll_fut, {"accepted": False, "reason": "no_event_loop"}, loop=loop)

    @staticmethod
    def _has_event_loop(loop: Optional[asyncio.AbstractEventLoop]) -> bool:
        if loop is not None and loop.is_running():
            return True
        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def _transcripts_between(self, guild_id: int, user_id: int, start: float, end: float) -> List[str]:
        with self._lock:
            dq = self._recent_transcripts.get((int(guild_id or 0), int(user_id or 0)))
            return [txt for (ts, txt) in (dq or ()) if start <= ts <= end and txt]

    async def _process_laugh_candidate(
        self, buf: _ActiveBuffer, pcm_bytes: bytes, too_short: bool
    ) -> Optional[Dict[str, Any]]:
        """笑い声なら専用サンプルとして保存する。笑い声でなければ None (通常の処理へ進む)。"""
        sig = await asyncio.to_thread(_pcm48_stereo_to_float24_mono, pcm_bytes)
        analysis = await asyncio.to_thread(analyze_laugh, sig, TARGET_SR)
        # 1.5 秒未満は声のサンプルにならないため、音だけで断定できなくても字幕を確かめる価値がある
        if not (analysis.is_laugh or (too_short and analysis.is_candidate)):
            return None
        with self._lock:
            has_transcripts = bool(self._recent_transcripts.get((buf.guild_id, buf.user_id)))
        if has_transcripts:
            await asyncio.sleep(LAUGH_TRANSCRIPT_WAIT_SEC)
        # 字幕は発話の終了後に届くため、直前の発話の分を拾わないよう開始後から見る
        texts = self._transcripts_between(
            buf.guild_id, buf.user_id, buf.started_at + 0.3, buf.last_ts + LAUGH_TRANSCRIPT_WAIT_SEC + 0.5
        )
        if any(is_laugh_transcript(t) for t in texts):
            pass
        elif texts or not analysis.is_laugh:
            return None
        return await self._save_laugh_sample(buf, sig, analysis)

    async def _save_laugh_sample(
        self, buf: _ActiveBuffer, sig: np.ndarray, analysis: LaughAnalysis
    ) -> Optional[Dict[str, Any]]:
        """笑い声を暗号化保存する。上限を超える場合は最も品質の低いものと入れ替える。"""
        uid, gid = int(buf.user_id), int(buf.guild_id)
        data_dir = getattr(self.config, "data_dir", None) or str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)
        crypto = VoiceCloneCrypto(data_dir=data_dir)
        if not crypto.is_enabled():
            return None

        def _may_collect(prof: Optional[Dict[str, Any]]) -> bool:
            return bool(
                prof
                and str(prof.get("status") or "") in ("collecting", "pending_approval", "active")
                and prof.get("wrapped_dek")
                and prof.get("auto_collect_enabled")
                and int(prof.get("laugh_enabled", 1) or 0)
            )

        profile = await self.db.get_voice_clone_profile(uid)
        if not _may_collect(profile):
            return None
        epoch = int(profile.get("epoch") or 0)
        if hasattr(self.db, "acquire_voice_clone_collect_lock") and not await self.db.acquire_voice_clone_collect_lock(
            uid, self.bot_index, gid, buf.session_id, ttl_sec=120.0
        ):
            return None
        try:
            dek = crypto.unwrap_dek(str(profile["wrapped_dek"]), uid)
            similarity: Optional[float] = None
            emb_enc = str(profile.get("embedding_enc") or "")
            if emb_enc:
                base_emb = crypto.decrypt_embedding(emb_enc, dek, uid)
                similarity = round(cosine_similarity(base_emb, _extract_speaker_fingerprint(sig, TARGET_SR)), 4)
                if similarity < self.similarity_threshold:
                    return None

            existing = [
                s for s in await self.db.list_voice_clone_samples(uid)
                if str(s.get("source_type") or "") == LAUGH_SOURCE_TYPE
            ]
            worst: Optional[Dict[str, Any]] = None
            if len(existing) >= MAX_LAUGH_SAMPLES_PER_USER:
                worst = min(existing, key=lambda s: (float(s.get("quality_score") or 0.0), int(s.get("id") or 0)))
                if analysis.quality < float(worst.get("quality_score") or 0.0) + MIN_REPLACE_QUALITY_DELTA:
                    return None

            wav_bytes = await asyncio.to_thread(_float24_to_wav_bytes, sig)
            rel_path = await asyncio.to_thread(
                save_encrypted_audio_blob,
                crypto,
                data_dir,
                uid,
                dek,
                "sample_audio",
                f"laugh_{int(time.time())}_{uuid.uuid4().hex[:6]}.wav.enc",
                wav_bytes,
            )
            sample_id = await self.db.add_voice_clone_sample(
                user_id=uid,
                guild_id=gid,
                session_id=buf.session_id,
                rel_path=rel_path,
                duration_sec=analysis.duration_sec,
                source_type=LAUGH_SOURCE_TYPE,
                ecapa_similarity=similarity,
                quality_score=analysis.quality,
                status="candidate",
                audio_sha256=hashlib.sha256(wav_bytes).hexdigest(),
                style=analysis.style,
            )
            # 保存中に撤回・再同意・OFF への変更があれば取り消す
            latest = await self.db.get_voice_clone_profile(uid)
            if not _may_collect(latest) or int(latest.get("epoch") or 0) != epoch:
                await self._delete_sample_row_and_file(uid, {"id": sample_id, "rel_path": rel_path}, data_dir)
                return {"accepted": False, "reason": "revoked_during_processing"}
            if worst is not None:
                await self._delete_sample_row_and_file(uid, worst, data_dir)
        finally:
            if hasattr(self.db, "release_voice_clone_collect_lock"):
                try:
                    await self.db.release_voice_clone_collect_lock(uid, self.bot_index, buf.session_id)
                except Exception:
                    pass
        self._record_outcome(
            uid, gid, LAUGH_SOURCE_TYPE, True, "laugh_saved",
            duration_sec=analysis.duration_sec, quality_score=analysis.quality, similarity=similarity,
        )
        return {
            "accepted": True,
            "reason": "laugh_saved",
            "sample_id": sample_id,
            "style": analysis.style,
            "duration_sec": analysis.duration_sec,
        }

    async def process_captured_segment(
        self,
        guild_id: int,
        user_id: int,
        session_id: str,
        pcm_bytes: bytes,
        source_type: str = "auto_vc",
        started_at: Optional[float] = None,
        ended_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        """確定セグメントを処理し、成否・却下理由を必ずメモリ進捗へ記録する (P0-4)。"""
        res = await self._process_captured_segment_inner(
            guild_id=guild_id,
            user_id=user_id,
            session_id=session_id,
            pcm_bytes=pcm_bytes,
            source_type=source_type,
            started_at=started_at,
            ended_at=ended_at,
        )
        self._record_outcome(
            user_id=user_id,
            guild_id=guild_id,
            source_type=source_type,
            accepted=bool(res.get("accepted")),
            reason=str(res.get("reason") or ("accepted" if res.get("accepted") else "unknown")),
            duration_sec=float(res.get("duration_sec") or 0.0),
            quality_score=res.get("quality_score"),
            similarity=res.get("similarity"),
        )
        return res

    async def _maybe_build_auto_composite(
        self,
        uid: int,
        guild_id: int,
        session_id: str,
        dek: bytes,
        crypto: VoiceCloneCrypto,
        data_dir: str,
        profile: Dict[str, Any],
        update_reference: bool = False,
        force_manual_ids: Optional[List[int]] = None,
    ) -> Dict[str, Any]:
        """Hayamimi 語彙重複ガード付きで単体サンプル 2〜4 本を自動（または手動）結合する。"""
        all_rows = await self.db.list_voice_clone_samples(uid)
        prof_sha = str(profile.get("reference_sha256") or "")

        def _is_protected_row(row: Dict[str, Any]) -> bool:
            return bool(prof_sha and row.get("audio_sha256") and str(row["audio_sha256"]) == prof_sha)

        if force_manual_ids is not None:
            id_set = []
            seen: set[int] = set()
            for x in force_manual_ids:
                xi = int(x)
                if xi > 0 and xi not in seen:
                    seen.add(xi)
                    id_set.append(xi)
            if not (2 <= len(id_set) <= 4):
                raise ValueError("結合するサンプルは 2〜4 件選択してください。")
            by_id = {int(r["id"]): r for r in all_rows}
            picked = []
            for xi in id_set:
                row = by_id.get(xi)
                if not row:
                    raise LookupError(f"サンプル #{xi} が見つかりません。")
                if str(row.get("source_type") or "") not in SINGLE_SOURCE_TYPES:
                    raise ValueError(f"サンプル #{xi} は結合に使えない種類です（結合済み候補・笑い声）。")
                picked.append({**row, "transcript": crypto.decrypt_transcript(str(row.get("transcript_enc") or ""), dek, uid)})
            comp_source_type = "manual_composite"
        else:
            singles = [
                {**r, "transcript": crypto.decrypt_transcript(str(r.get("transcript_enc") or ""), dek, uid)}
                for r in all_rows
                if str(r.get("source_type") or "") in SINGLE_SOURCE_TYPES
            ]
            picked = select_diverse_composite_sources(singles)
            if not picked:
                return {"created": False, "reason": "insufficient_diverse_samples"}
            comp_source_type = "auto_composite"

        src_ids = sorted(int(p["id"]) for p in picked)
        if comp_source_type == "auto_composite":
            for existing in all_rows:
                if str(existing.get("source_type") or "") == "auto_composite":
                    if sorted(parse_composite_source_ids(existing.get("composite_source_ids"))) == src_ids:
                        return {
                            "created": False,
                            "already_latest": True,
                            "sample_id": int(existing["id"]),
                            "composite_source_ids": src_ids,
                        }

        # 各単体サンプルをメモリ復号して結合
        wav_chunks: List[bytes] = []
        transcripts: List[str] = []
        for p in picked:
            raw_w = await asyncio.to_thread(
                load_encrypted_audio_blob,
                crypto,
                data_dir,
                uid,
                dek,
                "sample_audio",
                str(p["rel_path"]),
            )
            wav_chunks.append(raw_w)
            t = str(p.get("transcript") or "").strip()
            if t:
                transcripts.append(t)

        comp_wav, comp_dur = await asyncio.to_thread(build_composite_wav, wav_chunks)
        comp_sha = hashlib.sha256(comp_wav).hexdigest()
        avg_q = sum(float(p.get("quality_score") or 0.0) for p in picked) / len(picked)
        # 10〜15 秒で多様な音素が揃った結合リファレンスに軽微なボーナス
        diversity_bonus = 0.05 if transcripts and len(transcripts) >= 2 else 0.03
        comp_q = round(min(1.0, avg_q + diversity_bonus), 4)
        sim_vals = [float(p["ecapa_similarity"]) for p in picked if p.get("ecapa_similarity") is not None]
        comp_sim = round(sum(sim_vals) / len(sim_vals), 4) if sim_vals else None
        merged_txt = " / ".join(transcripts)[:300]
        comp_txt_enc = crypto.encrypt_transcript(merged_txt, dek, uid) if merged_txt else ""

        fname = f"comp_{int(time.time())}_{uuid.uuid4().hex[:6]}.wav.enc"
        comp_rel = await asyncio.to_thread(
            save_encrypted_audio_blob,
            crypto,
            data_dir,
            uid,
            dek,
            "sample_audio",
            fname,
            comp_wav,
        )
        comp_id = await self.db.add_voice_clone_sample(
            user_id=uid,
            guild_id=int(guild_id or 0),
            session_id=session_id,
            rel_path=comp_rel,
            duration_sec=comp_dur,
            source_type=comp_source_type,
            ecapa_similarity=comp_sim,
            quality_score=comp_q,
            status="candidate",
            transcript_enc=comp_txt_enc,
            composite_source_ids=json.dumps(src_ids),
            audio_sha256=comp_sha,
        )

        # 自動結合候補は最大 MAX_COMPOSITE_CANDIDATES 世代保持 (現在適用中は保護)
        if comp_source_type == "auto_composite":
            refreshed = await self.db.list_voice_clone_samples(uid)
            autos = [r for r in refreshed if str(r.get("source_type") or "") == "auto_composite"]
            if len(autos) > MAX_COMPOSITE_CANDIDATES:
                prunable = [r for r in autos if int(r["id"]) != comp_id and not _is_protected_row(r)]
                # 品質低・ID古の順で整理
                prunable.sort(key=lambda r: (float(r.get("quality_score") or 0.0), int(r.get("id") or 0)))
                excess = len(autos) - MAX_COMPOSITE_CANDIDATES
                for old_row in prunable[:excess]:
                    await self._delete_sample_row_and_file(uid, old_row, data_dir)

        ref_rel = None
        ref_sha = None
        if update_reference:
            ref_rel = await asyncio.to_thread(
                save_encrypted_audio_blob,
                crypto,
                data_dir,
                uid,
                dek,
                "reference_audio",
                "ref.wav.enc",
                comp_wav,
            )
            ref_sha = comp_sha

        return {
            "created": True,
            "sample_id": comp_id,
            "source_type": comp_source_type,
            "composite_source_ids": src_ids,
            "duration_sec": comp_dur,
            "quality_score": comp_q,
            "transcript": merged_txt[:80],
            "reference_rel_path": ref_rel,
            "reference_sha256": ref_sha,
            "wav_bytes": comp_wav if update_reference else None,
        }

    async def _delete_sample_row_and_file(self, uid: int, row: Dict[str, Any], data_dir: str) -> None:
        try:
            if hasattr(self.db, "delete_voice_clone_sample"):
                await self.db.delete_voice_clone_sample(uid, int(row["id"]))
        except Exception:
            pass
        rp = str(row.get("rel_path") or "")
        if rp:
            try:
                p = validate_user_relative_file(data_dir, uid, rp)
                p.unlink(missing_ok=True)
            except Exception:
                pass

    async def _remove_noise(self, pcm_bytes: bytes, screen: ScreeningResult) -> ScreeningResult:
        """雑音を消した音声で選別し直す。声が残らなければ不採用。部品が無いときと失敗したときは元の録音を使う。"""
        if not denoise.available():
            return screen
        try:
            source = _pcm48_stereo_to_float48_mono(pcm_bytes)[: int(MAX_SEGMENT_SEC * DISCORD_SR)]
            cleaned = await asyncio.to_thread(VoiceCloneSegmentScreener.screen_signal, await denoise.denoise(source))
        except denoise.DenoiseError as e:
            logger.warning(f"[VoiceClone] Denoise failed, using the original recording: {e}")
            return screen
        # 雑音の少ない録音が選ばれ続けるよう、品質は消す前の値で比べる
        if not cleaned.accepted:
            return cleaned
        # 外部の選別サービスが返した特徴量は、内蔵の特徴量と比べられないためそのまま使う
        embedding = screen.embedding if getattr(self.screener, "selector_url", "") else cleaned.embedding
        return replace(cleaned, quality_score=screen.quality_score, snr_db=screen.snr_db, embedding=embedding)

    async def _process_captured_segment_inner(
        self,
        guild_id: int,
        user_id: int,
        session_id: str,
        pcm_bytes: bytes,
        source_type: str = "auto_vc",
        started_at: Optional[float] = None,
        ended_at: Optional[float] = None,
    ) -> Dict[str, Any]:
        """確定セグメントに対し DB ロック・選別・話者一致・暗号化保存・自動結合・状態昇格を実行。"""
        data_dir = getattr(self.config, "data_dir", None) or str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)
        crypto = VoiceCloneCrypto(data_dir=data_dir)
        if not crypto.is_enabled():
            return {"accepted": False, "reason": "crypto_disabled"}

        uid = int(user_id)
        profile = await self.db.get_voice_clone_profile(uid)
        if not profile:
            return {"accepted": False, "reason": "no_profile"}
        status = str(profile.get("status") or "")
        start_epoch = int(profile.get("epoch") or 0)
        allowed_statuses = ("collecting", "pending_approval", "active")
        if status not in allowed_statuses:
            return {"accepted": False, "reason": f"status_{status}"}
        if source_type == "auto_vc" and not bool(profile.get("auto_collect_enabled", 0)):
            return {"accepted": False, "reason": "auto_collect_disabled"}
        wrapped_dek = str(profile.get("wrapped_dek") or "")
        if not wrapped_dek:
            return {"accepted": False, "reason": "missing_dek"}

        # マルチ Bot 重複収集防止ロック
        got_lock = True
        if hasattr(self.db, "acquire_voice_clone_collect_lock"):
            got_lock = await self.db.acquire_voice_clone_collect_lock(
                uid, self.bot_index, int(guild_id), session_id, ttl_sec=120.0
            )
        if not got_lock:
            return {"accepted": False, "reason": "locked_by_other_bot"}

        try:
            screen = await self.screener.screen_pcm(pcm_bytes)
            if not screen.accepted:
                return {"accepted": False, "reason": screen.reason, "duration_sec": screen.duration_sec}

            dek = crypto.unwrap_dek(wrapped_dek, uid)
            all_existing = await self.db.list_voice_clone_samples(uid)
            existing_samples = [s for s in all_existing if str(s.get("source_type") or "") in SINGLE_SOURCE_TYPES]
            prof_sha = str(profile.get("reference_sha256") or "")

            # 単体上限 (12件) 到達時は保護対象以外の最低品質より +0.03 以上高品質なら自動入れ替え
            replaced_sample_id: Optional[int] = None
            worst: Optional[Dict[str, Any]] = None
            if source_type == "auto_vc" and len(existing_samples) >= MAX_SAMPLES_PER_USER:
                protected_ids: set[int] = set()
                for row in all_existing:
                    if str(row.get("source_type") or "") in COMPOSITE_SOURCE_TYPES:
                        protected_ids.update(parse_composite_source_ids(row.get("composite_source_ids")))
                    elif prof_sha and row.get("audio_sha256") and str(row["audio_sha256"]) == prof_sha:
                        protected_ids.add(int(row["id"]))
                replaceable = [s for s in existing_samples if int(s["id"]) not in protected_ids]
                if not replaceable:
                    return {"accepted": False, "reason": "sample_limit_reached"}
                worst = min(replaceable, key=lambda s: (float(s.get("quality_score") or 0.0), int(s.get("id") or 0)))
                worst_q = float(worst.get("quality_score") or 0.0)
                if float(screen.quality_score) < worst_q + MIN_REPLACE_QUALITY_DELTA:
                    return {"accepted": False, "reason": "sample_limit_reached"}

            original_embedding = screen.embedding
            screen = await self._remove_noise(pcm_bytes, screen)
            if not screen.accepted:
                return {"accepted": False, "reason": screen.reason, "duration_sec": screen.duration_sec}

            if worst is not None:
                await self._delete_sample_row_and_file(uid, worst, data_dir)
                replaced_sample_id = int(worst["id"])
                existing_samples = [s for s in existing_samples if int(s["id"]) != replaced_sample_id]

            # 話者一致判定 (ベースライン埋め込みが既に存在する場合は閾値検証・失敗時はフェイルクローズ)
            emb_enc = str(profile.get("embedding_enc") or "")
            similarity = 1.0
            if emb_enc and screen.embedding:
                try:
                    base_emb = crypto.decrypt_embedding(emb_enc, dek, uid)
                    # 登録済みの声が雑音を消す前の録音のこともあるため、消す前後の近いほうで判定する
                    similarity = max(cosine_similarity(base_emb, e) for e in (original_embedding, screen.embedding) if e)
                    if source_type == "auto_vc" and similarity < self.similarity_threshold:
                        return {
                            "accepted": False,
                            "reason": "speaker_mismatch",
                            "similarity": round(similarity, 4),
                        }
                except Exception as e:
                    logger.warning(f"[VoiceClone] Failed to compare embedding for user {uid}: {e}")
                    if source_type == "auto_vc":
                        return {"accepted": False, "reason": "embedding_compare_error"}

            now_ts = time.time()
            seg_start = float(started_at) if started_at else (now_ts - float(screen.duration_sec or 0.0))
            seg_end = float(ended_at) if ended_at else now_ts
            matched_txt = self._collect_transcript_window(int(guild_id), uid, seg_start - 1.5, seg_end + 2.5)
            transcript_enc = crypto.encrypt_transcript(matched_txt, dek, uid) if matched_txt else ""
            audio_sha = hashlib.sha256(screen.wav_bytes).hexdigest()

            fname = f"sample_{int(time.time())}_{uuid.uuid4().hex[:6]}.wav.enc"
            rel_path = await asyncio.to_thread(
                save_encrypted_audio_blob,
                crypto,
                data_dir,
                uid,
                dek,
                "sample_audio",
                fname,
                screen.wav_bytes,
            )
            sample_id = await self.db.add_voice_clone_sample(
                user_id=uid,
                guild_id=int(guild_id),
                session_id=session_id,
                rel_path=rel_path,
                duration_sec=screen.duration_sec,
                source_type=source_type,
                ecapa_similarity=round(similarity, 4),
                quality_score=screen.quality_score,
                status="candidate",
                transcript_enc=transcript_enc,
                audio_sha256=audio_sha,
            )
            with self._lock:
                self._recent_saved_samples[(int(guild_id), uid)] = (sample_id, seg_start, seg_end)

            async def _rollback_written(ref_written_path: Optional[str] = None) -> None:
                try:
                    if hasattr(self.db, "delete_voice_clone_sample"):
                        await self.db.delete_voice_clone_sample(uid, sample_id)
                except Exception:
                    pass
                for rp in (rel_path, ref_written_path):
                    if not rp:
                        continue
                    try:
                        p = validate_user_relative_file(data_dir, uid, rp)
                        p.unlink(missing_ok=True)
                    except Exception:
                        pass

            # M7 A案: active 状態での収集（自動・再 enroll）は本番参照音声を勝手に上書きしない
            is_active = (status == "active")
            is_re_enroll = (source_type == "enroll" and is_active)
            new_emb_enc = None
            if not emb_enc and screen.embedding and not is_active:
                new_emb_enc = crypto.encrypt_embedding(screen.embedding, dek, uid)

            prev_session = str(profile.get("last_session_id") or "")
            prev_count = int(profile.get("session_match_count") or 0)
            new_count = prev_count + 1 if (not prev_session or prev_session != session_id) else max(1, prev_count)

            # U4-B: 単体サンプルの合計秒数・件数・最良品質スコアで承認待ち昇格を判定
            all_samples = list(existing_samples) + [
                {
                    "id": sample_id,
                    "rel_path": rel_path,
                    "duration_sec": screen.duration_sec,
                    "quality_score": screen.quality_score,
                    "_is_new": True,
                }
            ]
            sample_count = len(all_samples)
            total_duration_sec = round(sum(float(s.get("duration_sec") or 0.0) for s in all_samples), 2)
            best_sample = max(
                all_samples,
                key=lambda s: (float(s.get("quality_score") or 0.0), float(s.get("duration_sec") or 0.0)),
            )
            best_quality = round(float(best_sample.get("quality_score") or 0.0), 4)
            prev_best_quality = (
                max((float(s.get("quality_score") or 0.0) for s in existing_samples), default=-1.0)
                if existing_samples
                else -1.0
            )
            new_is_best = bool(best_sample.get("_is_new"))

            # v2.1: 語彙重複ガード付き自動結合候補の生成（active 中は本番 ref.wav.enc を上書きせず候補のみ保持）
            comp_res: Dict[str, Any] = {}
            try:
                comp_res = await self._maybe_build_auto_composite(
                    uid=uid,
                    guild_id=int(guild_id),
                    session_id=session_id,
                    dek=dek,
                    crypto=crypto,
                    data_dir=data_dir,
                    profile=profile,
                    update_reference=(not is_active),
                )
            except Exception as ce:
                logger.warning(f"[VoiceClone] Auto-composite build failed for user {uid}: {ce}")

            meets_auto_promotion = (
                sample_count >= PROMOTION_MIN_SAMPLES
                and total_duration_sec >= PROMOTION_MIN_TOTAL_SEC
                and best_quality >= PROMOTION_MIN_BEST_QUALITY
            )
            should_promote = (not is_active) and (
                (source_type == "enroll") or (status == "collecting" and meets_auto_promotion)
            )
            should_refresh_best_ref = (
                (not is_active)
                and (status == "pending_approval")
                and new_is_best
                and float(screen.quality_score) > prev_best_quality
            )
            ref_rel = None
            ref_sha = None
            new_status = None
            if comp_res.get("created") and not is_active and comp_res.get("reference_rel_path"):
                ref_rel = comp_res["reference_rel_path"]
                ref_sha = comp_res["reference_sha256"]
                if should_promote:
                    new_status = "pending_approval"
            elif should_promote or should_refresh_best_ref:
                ref_bytes = screen.wav_bytes
                if should_promote and not new_is_best and best_sample.get("rel_path"):
                    try:
                        ref_bytes = await asyncio.to_thread(
                            load_encrypted_audio_blob,
                            crypto,
                            data_dir,
                            uid,
                            dek,
                            "sample_audio",
                            str(best_sample["rel_path"]),
                        )
                    except Exception as e:
                        logger.warning(f"[VoiceClone] Failed to load best sample for ref; using latest: {e}")
                        ref_bytes = screen.wav_bytes
                ref_name = "ref.wav.enc"
                ref_rel = await asyncio.to_thread(
                    save_encrypted_audio_blob,
                    crypto,
                    data_dir,
                    uid,
                    dek,
                    "reference_audio",
                    ref_name,
                    ref_bytes,
                )
                ref_sha = hashlib.sha256(ref_bytes).hexdigest()
                if should_promote:
                    new_status = "pending_approval"

            # epoch / status 条件付き更新で revoke・再同意競合を完全防御
            updated = await self.db.update_voice_clone_profile_state(
                uid,
                status=new_status,
                reference_rel_path=ref_rel,
                reference_sha256=ref_sha,
                embedding_enc=new_emb_enc,
                session_match_count=new_count,
                last_session_id=session_id,
                expected_epoch=start_epoch,
                allowed_current_statuses=allowed_statuses,
            )
            if updated is None:
                await _rollback_written(ref_rel)
                return {"accepted": False, "reason": "revoked_during_processing"}

            return {
                "accepted": True,
                "sample_id": sample_id,
                "replaced_sample_id": replaced_sample_id,
                "composite_sample_id": comp_res.get("sample_id") if comp_res.get("created") else None,
                "status": updated.get("status") or new_status or status,
                "duration_sec": screen.duration_sec,
                "quality_score": screen.quality_score,
                "similarity": round(similarity, 4),
                "session_match_count": new_count,
                "sample_count": sample_count,
                "total_duration_sec": total_duration_sec,
                "best_quality_score": best_quality,
                "promoted": should_promote,
                "re_enroll": is_re_enroll,
            }
        finally:
            if hasattr(self.db, "release_voice_clone_collect_lock"):
                try:
                    await self.db.release_voice_clone_collect_lock(uid, self.bot_index, session_id)
                except Exception:
                    pass


async def rebuild_composite_for_user(
    db: Any,
    config: Any,
    user_id: int,
    sample_ids: Optional[List[int]] = None,
    apply_now: bool = False,
) -> Dict[str, Any]:
    """Web API 向け共通ヘルパー: 自動または手動で結合リファレンス候補を生成（任意で即時適用）。"""
    uid = int(user_id)
    data_dir = getattr(config, "data_dir", None) or str(Path(getattr(config, "db_path", "data/bot.db")).parent)
    crypto = VoiceCloneCrypto(data_dir=data_dir)
    if not crypto.is_enabled():
        raise PermissionError("Voice clone feature is disabled")
    profile = await db.get_voice_clone_profile(uid)
    if not profile or not profile.get("wrapped_dek") or profile.get("status") == "revoked":
        raise LookupError("Voice clone profile not ready")
    dek = crypto.unwrap_dek(str(profile["wrapped_dek"]), uid)
    collector = VoiceCloneCollector(db=db, config=config)
    res = await collector._maybe_build_auto_composite(
        uid=uid,
        guild_id=0,
        session_id=str(profile.get("last_session_id") or "manual-rebuild"),
        dek=dek,
        crypto=crypto,
        data_dir=data_dir,
        profile=profile,
        update_reference=bool(apply_now),
        force_manual_ids=sample_ids,
    )
    if apply_now and res.get("created") and res.get("reference_rel_path"):
        await db.update_voice_clone_profile_state(
            uid,
            status="active" if profile.get("status") == "active" else None,
            reference_rel_path=res["reference_rel_path"],
            reference_sha256=res["reference_sha256"],
        )
    res.pop("wav_bytes", None)
    return res
