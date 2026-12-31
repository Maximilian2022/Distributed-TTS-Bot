"""声の録音から BGM・雑音を取り除く。DeepFilterNet 3 (`deep-filter`) を別プロセスで動かす。

プログラムと学習済みモデルは Docker イメージに含まれる (Dockerfile)。無い環境では `available()` が False になる。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tempfile
import wave
from pathlib import Path

import numpy as np

from src.utils.process import run_limited

logger = logging.getLogger(__name__)

INPUT_SR = 48000  # モデルが扱う周波数
OUTPUT_SR = 24000
_PROGRAM = "deep-filter"
_TIMEOUT_SEC = 60.0
# 読み上げを圧迫しないよう、同時に 1 件だけ、低い優先度で動かす
_slot = asyncio.Semaphore(1)


class DenoiseError(RuntimeError):
    pass


def available() -> bool:
    return os.getenv("VOICE_DENOISE_ENABLED", "1").strip() != "0" and shutil.which(_PROGRAM) is not None


async def denoise(signal_48k: np.ndarray) -> np.ndarray:
    """mono 48kHz の float32 から声だけを残し、mono 24kHz の float32 で返す。"""
    async with _slot:
        with tempfile.TemporaryDirectory(prefix="denoise_") as tmp:
            source, cleaned = Path(tmp) / "voice.wav", Path(tmp) / "out" / "voice.wav"
            await asyncio.to_thread(_write_wav, source, signal_48k)
            try:
                code, _out, err = await run_limited(
                    ["nice", "-n", "10", _PROGRAM, "-D", "-o", str(cleaned.parent), str(source)], _TIMEOUT_SEC, cwd=tmp
                )
                if code == 0:
                    code, pcm, err = await run_limited(
                        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(cleaned),
                         "-ac", "1", "-ar", str(OUTPUT_SR), "-f", "s16le", "pipe:1"], _TIMEOUT_SEC,
                    )
            except (OSError, asyncio.TimeoutError) as e:
                raise DenoiseError(type(e).__name__) from None
    if code != 0 or len(pcm) < 2:
        raise DenoiseError(f"code={code}: {err[-200:]!r}")
    return np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0


def _write_wav(path: Path, signal: np.ndarray) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(INPUT_SR)
        wf.writeframes((np.clip(signal, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
