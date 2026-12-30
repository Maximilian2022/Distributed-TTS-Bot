"""笑い声の検出と種類分け (numpy のみ・Master の CPU で完結)。

「ははは」のような笑いは、似た音色の短い音が一定間隔で繰り返される。話し声は音色が次々に変わるため、
(1) 音量の山の間隔の規則性 (2) 隣り合う山の音色の近さ の 2 つで区別する。
確実なものだけを採用し、迷う場合は笑いとして扱わない。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

from src.utils.voice_clone_composite import normalize_transcript_for_similarity

LAUGH_MIN_SEC = 0.5
LAUGH_MAX_SEC = 6.0
# 笑いは 1 秒に 4〜6 回ほど繰り返す。「そうそうそう」のような相づちはこれより遅い
_MAX_LAUGH_GAP_SEC = 0.27

_HOP_SEC = 0.01
_WIN_SEC = 0.025
_RE_LAUGH_ONLY = re.compile(r"^(?:[あいうえわ]?[はひふへほ][はひふへほっー]+|[wｗ]+|笑+|爆笑|くすくす|くくく+|けらけら|げらげら)+$")


@dataclass(frozen=True)
class LaughAnalysis:
    is_laugh: bool          # 音だけで笑い声と判断できる
    is_candidate: bool      # 字幕が笑い声なら採用してよい
    style: str = ""
    quality: float = 0.0
    duration_sec: float = 0.0
    pulses: int = 0
    regularity: float = 0.0
    timbre_similarity: float = 0.0
    voiced_ratio: float = 0.0
    f0_hz: float = 0.0


_NOT_LAUGH = LaughAnalysis(False, False)


def is_laugh_transcript(text: str) -> bool:
    """字幕が笑い声だけ (「あははは」「ふふふ」など) で構成されているか。"""
    norm = normalize_transcript_for_similarity(text)
    hira = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in norm)
    return bool(hira and _RE_LAUGH_ONLY.match(hira))


def _frames(sig: np.ndarray, sr: int) -> np.ndarray:
    win, hop = int(sr * _WIN_SEC), int(sr * _HOP_SEC)
    n = 1 + (sig.size - win) // hop
    return np.lib.stride_tricks.sliding_window_view(sig, win)[::hop][:n]


def _pitch(seg: np.ndarray, sr: int) -> tuple[float, float]:
    """自己相関による (周期性 0〜1, 基本周波数)。"""
    x = seg - seg.mean()
    energy = float(np.dot(x, x))
    if energy < 1e-9:
        return 0.0, 0.0
    size = 1 << int(np.ceil(np.log2(2 * x.size)))
    ac = np.fft.irfft(np.abs(np.fft.rfft(x, size)) ** 2)[: x.size]
    lo, hi = int(sr / 600), min(int(sr / 80), x.size - 1)
    lag = lo + int(np.argmax(ac[lo:hi]))
    # 窓の端で値が小さくなる分を補正する
    strength = float(ac[lag] / ac[0] * x.size / max(1, x.size - lag))
    return min(1.0, max(0.0, strength)), sr / float(lag)


def analyze_laugh(sig: np.ndarray, sr: int = 24000) -> LaughAnalysis:
    """モノラル波形が笑い声かを判定する。"""
    if sig.size < int(sr * LAUGH_MIN_SEC):
        return _NOT_LAUGH
    frames = _frames(np.asarray(sig, dtype=np.float32), sr)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-12)
    top = float(np.percentile(rms, 95))
    active = np.flatnonzero(rms >= top * 0.12)
    if top < 0.012 or active.size == 0:
        return _NOT_LAUGH
    first, last = int(active[0]), int(active[-1]) + 1
    duration = (last - first) * _HOP_SEC
    if not (LAUGH_MIN_SEC <= duration <= LAUGH_MAX_SEC):
        return _NOT_LAUGH
    clip_ratio = float(np.mean(np.abs(sig) >= 0.985))
    if clip_ratio >= 0.02:
        return _NOT_LAUGH

    frames, rms = frames[first:last], rms[first:last]
    env = np.convolve(rms, np.hanning(7) / np.hanning(7).sum(), mode="same")

    # 音量の山: 前後 60ms で最大、かつ次の山との間に十分な谷があるもの
    peaks: list[int] = []
    for i in range(env.size):
        lo, hi = max(0, i - 6), min(env.size, i + 7)
        if env[i] < top * 0.2 or env[i] < env[lo:hi].max():
            continue
        if peaks:
            valley = float(env[peaks[-1]:i + 1].min())
            if valley > 0.6 * min(env[peaks[-1]], env[i]):
                if env[i] > env[peaks[-1]]:
                    peaks[-1] = i
                continue
        peaks.append(i)
    if len(peaks) < 2:
        return _NOT_LAUGH

    gaps = np.diff(peaks) * _HOP_SEC
    in_range = gaps[(gaps >= 0.1) & (gaps <= 0.4)]
    if in_range.size == 0:
        return _NOT_LAUGH
    regularity = float(in_range.size / gaps.size) * max(0.0, 1.0 - float(in_range.std() / in_range.mean()) * 1.5)

    # 山ごとの音色 (24 バンドの対数エネルギー) と声の高さ
    win = np.hanning(frames.shape[1]).astype(np.float32)
    freqs = np.fft.rfftfreq(frames.shape[1], 1.0 / sr)
    edges = np.geomspace(120.0, 8000.0, 25)
    spectra, strengths, pitches = [], [], []
    for p in peaks:
        seg = frames[max(0, p - 2): p + 3]
        power = (np.abs(np.fft.rfft(seg * win, axis=1)) ** 2).mean(axis=0)
        bands = np.array([
            power[(freqs >= a) & (freqs < b)].mean() if np.any((freqs >= a) & (freqs < b)) else np.nan
            for a, b in zip(edges[:-1], edges[1:])
        ])
        bands = np.log(bands[~np.isnan(bands)] + 1e-10)
        spectra.append((bands - bands.mean()) / (bands.std() + 1e-6))
        strength, f0 = _pitch(frames[p], sr)
        strengths.append(strength)
        pitches.append(f0)
    timbre = float(np.median([np.mean(a * b) for a, b in zip(spectra[:-1], spectra[1:])]))
    voiced = np.array(strengths) >= 0.5
    voiced_ratio = float(voiced.mean())
    f0 = float(np.median(np.array(pitches)[voiced])) if voiced.any() else 0.0

    is_candidate = timbre >= 0.5
    is_laugh = (
        len(peaks) >= 4
        and regularity >= 0.65
        and timbre >= 0.95
        and voiced_ratio >= 0.2
        and float(in_range.mean()) <= _MAX_LAUGH_GAP_SEC
    )

    if voiced_ratio < 0.35:
        style = "breathy"
    elif f0 >= 300.0:
        style = "giggle"
    elif duration >= 1.2 and len(peaks) >= 5:
        style = "hearty"
    else:
        style = "chuckle"
    quality = 0.35 * regularity + 0.35 * max(0.0, timbre) + 0.3 * min(1.0, duration / 1.5)
    return LaughAnalysis(
        is_laugh=is_laugh,
        is_candidate=is_candidate,
        style=style,
        quality=round(min(1.0, quality), 4),
        duration_sec=round(duration, 2),
        pulses=len(peaks),
        regularity=round(regularity, 3),
        timbre_similarity=round(timbre, 3),
        voiced_ratio=round(voiced_ratio, 3),
        f0_hz=round(f0, 1),
    )
