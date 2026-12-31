"""効果音ワード: サーバーごとに登録した言葉を、読み上げの途中で効果音に置き換える。

- 音声は 48kHz mono の WAV に変換し、`data/sound_effects/<id>.wav` に置く。ID は再利用しない。
- 音の長さと音量は読み上げテキストの目印 (`<<__SFX:id:ms:vol__>>`) に含める。合成済み音声のキャッシュは
  この文字列で区別するため、音量を変えても古い音声は使われない。
- ファイルがない場合 (冗長構成の副系など) は置き換えず、言葉をそのまま読む。
"""

from __future__ import annotations

import functools
import io
import logging
import os
import re
import unicodedata
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import emoji
import numpy as np

from src.utils.custom_voice import CustomVoiceError, decode_audio_file
from src.utils.text_cleaner import _RE_ALNUM_ONLY, _RE_DEMOJI_COLON, _RE_KANJI_ONLY

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48000
MAX_EFFECTS_PER_GUILD = 50
MAX_WORDS_PER_EFFECT = 10
MAX_WORD_LEN = 20
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_SEC = 5.0
MIN_VOLUME, MAX_VOLUME = 10, 200  # %
MATCH_ANYWHERE = "anywhere"
MATCH_ALONE = "alone"
MATCH_MODES = (MATCH_ANYWHERE, MATCH_ALONE)  # 文の中でも鳴らす / その言葉だけの投稿で鳴らす
MAX_PER_MESSAGE = 2
USER_COOLDOWN_SEC = 5.0  # 同じ人が続けて鳴らせる間隔。間隔が短いときは言葉をそのまま読む

_TRIM = " \t\r\n\u3000。、.,!！?？~〜ー…"


class SoundEffectError(ValueError):
    """利用者にそのまま見せてよい入力エラー。"""


@dataclass(frozen=True)
class SoundEffect:
    id: int
    duration_ms: int
    volume: int

    @property
    def tag(self) -> str:
        return f"<<__SFX:{self.id}:{self.duration_ms}:{self.volume}__>>"


def _spoken_form(word: str) -> str:
    """絵文字を、前処理後の本文と同じ形 (日本語の名前) にそろえる。"""
    return re.sub(r"\s+", " ", _RE_DEMOJI_COLON.sub(r" \1 ", emoji.demojize(word, language="ja"))).strip()


def _alone_key(text: str) -> str:
    whole = re.sub(r"\s+", " ", text).strip().lower()
    return whole.strip(_TRIM) or whole


def normalize_words(raw: Any, match_mode: str) -> List[str]:
    """登録する言葉を整える。どの投稿でも鳴ってしまう短すぎる言葉は断る。"""
    parts = re.split(r"[,、\n]+", raw) if isinstance(raw, str) else raw
    out: Dict[str, str] = {}
    for part in parts if isinstance(parts, (list, tuple)) else []:
        text = "".join(c for c in str(part) if unicodedata.category(c) not in ("Cc", "Cs", "Co", "Zl", "Zp"))
        word = re.sub(r"\s+", " ", text).strip()
        if not word:
            continue
        if len(word) > MAX_WORD_LEN:
            raise SoundEffectError(f"言葉は{MAX_WORD_LEN}文字以内にしてください。")
        spoken = _spoken_form(word)
        if match_mode == MATCH_ANYWHERE and len(spoken) < 2 and not _RE_KANJI_ONLY.match(spoken):
            raise SoundEffectError(f"「{word}」は短いため、多くの投稿で鳴ってしまいます。2文字以上にするか、鳴らす条件を変えてください。")
        out.setdefault(spoken.lower(), word)
    if not out:
        raise SoundEffectError("言葉を入力してください。")
    if len(out) > MAX_WORDS_PER_EFFECT:
        raise SoundEffectError(f"言葉は1つの効果音につき{MAX_WORDS_PER_EFFECT}個までです。")
    return list(out.values())


def find_word_conflict(words: Sequence[str], others: Sequence[Dict[str, Any]]) -> Optional[str]:
    """ほかの効果音に登録済みの言葉があれば返す。"""
    used = {_spoken_form(w).lower() for e in others for w in e["words"]}
    return next((w for w in words if _spoken_form(w).lower() in used), None)


class SoundEffectMatcher:
    """1 サーバー分の言葉と効果音の対応。"""

    def __init__(self, effects: Sequence[Dict[str, Any]]) -> None:
        self._anywhere: Dict[str, SoundEffect] = {}
        self._alone: Dict[str, SoundEffect] = {}
        for e in effects:
            effect = SoundEffect(int(e["id"]), int(e["duration_ms"]), int(e["volume"]))
            for word in e["words"]:
                spoken = _spoken_form(word)
                self._alone.setdefault(_alone_key(spoken), effect)
                if e["match_mode"] == MATCH_ANYWHERE:
                    self._anywhere.setdefault(spoken.lower(), effect)
        # 長い言葉を優先し、漢字だけ・英数字だけの言葉は、別の単語の一部なら鳴らさない
        patterns = [self._pattern(w) for w in sorted(self._anywhere, key=len, reverse=True)]
        self._regex = re.compile("|".join(patterns), re.IGNORECASE) if patterns else None

    @staticmethod
    def _pattern(word: str) -> str:
        body = re.escape(word)
        if _RE_KANJI_ONLY.match(word):
            return rf"(?<![\u4e00-\u9faf]){body}(?![\u4e00-\u9faf])"
        if _RE_ALNUM_ONLY.match(word):
            return rf"(?<![a-zA-Z0-9]){body}(?![a-zA-Z0-9])"
        return body

    def replace(self, text: str, used: List[SoundEffect], placeholder_base: int) -> str:
        """言葉を 1 文字の目印に置き換え、鳴らす効果音を `used` に加える。上限を超えた分はそのまま残す。"""
        def _mark(effect: SoundEffect) -> str:
            used.append(effect)
            return f" {chr(placeholder_base + len(used) - 1)} "

        def _sub(m: "re.Match[str]") -> str:
            effect = self._anywhere.get(m.group(0).lower())
            return _mark(effect) if effect is not None and len(used) < MAX_PER_MESSAGE else m.group(0)

        alone = self._alone.get(_alone_key(text)) if text.strip() else None
        if alone is not None and len(used) < MAX_PER_MESSAGE:
            return _mark(alone)
        return self._regex.sub(_sub, text) if self._regex is not None else text


_matchers: Dict[int, Tuple[Any, Optional[SoundEffectMatcher]]] = {}


async def get_matcher(db: Any, data_dir: Union[str, Path], guild_id: int) -> Optional[SoundEffectMatcher]:
    """サーバーの効果音ワード。登録がなければ None。DB 側のキャッシュが替わるまで同じものを使う。"""
    effects = await db.list_sound_effects(guild_id)
    if not isinstance(effects, tuple) or not effects:
        return None
    cached = _matchers.get(guild_id)
    if cached is None or cached[0] is not effects:
        usable = [e for e in effects if e["enabled"] and effect_path(data_dir, e["id"]).is_file()]
        cached = _matchers[guild_id] = (effects, SoundEffectMatcher(usable) if usable else None)
    return cached[1]


def data_dir_of(config: Any) -> str:
    return getattr(config, "data_dir", None) or str(Path(getattr(config, "db_path", "data/bot.db")).parent)


def effect_path(data_dir: Union[str, Path], effect_id: int) -> Path:
    return Path(data_dir) / "sound_effects" / f"{int(effect_id)}.wav"


def _to_wav(samples: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.clip(samples, -32768, 32767).astype("<i2").tobytes())
    return buf.getvalue()


def build_effect_wav(samples: np.ndarray) -> Tuple[bytes, int]:
    """前後の無音を除き、読み上げと同じくらいの音量にそろえる。(WAV, 長さ ms) を返す。"""
    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    if peak < 0.002:
        raise SoundEffectError("音がほとんど入っていません。")
    loud = np.flatnonzero(np.abs(samples) > max(0.001, peak * 0.01))
    pad = SAMPLE_RATE // 100
    out = samples[max(0, int(loud[0]) - pad): int(loud[-1]) + pad].copy()
    sec = out.size / SAMPLE_RATE
    if sec > MAX_SEC:
        raise SoundEffectError(f"効果音は{MAX_SEC:.0f}秒以内にしてください（無音を除いて{sec:.1f}秒あります）。")
    rms = float(np.sqrt(np.mean(np.square(out)) + 1e-12))
    out *= min(0.1 / rms, 0.7 / peak)
    fade = min(SAMPLE_RATE // 200, out.size // 2)
    if fade:
        ramp = np.linspace(0.0, 1.0, num=fade, dtype=np.float32)
        out[:fade] *= ramp
        out[-fade:] *= ramp[::-1]
    return _to_wav(out * 32767.0, SAMPLE_RATE), max(1, round(out.size * 1000 / SAMPLE_RATE))


async def effect_from_file(path: Union[str, Path]) -> Tuple[bytes, int]:
    try:
        samples = await decode_audio_file(path, sample_rate=SAMPLE_RATE, max_sec=60)
    except CustomVoiceError as e:
        raise SoundEffectError(str(e)) from None
    return build_effect_wav(samples)


@functools.lru_cache(maxsize=64)
def _load_scaled(path: str, volume: float) -> np.ndarray:
    with wave.open(path, "rb") as w:
        samples = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32)
    return np.clip(samples * volume, -32768, 32767)


def _load(data_dir: Union[str, Path], effect_id: int, volume: float) -> np.ndarray:
    try:
        return _load_scaled(str(effect_path(data_dir, effect_id)), max(0.0, min(volume, MAX_VOLUME / 100)))
    except (OSError, EOFError, wave.Error) as e:
        # 順番待ちの間に削除された場合など。読み上げは続ける
        logger.warning(f"[SoundEffect] Effect {effect_id} could not be loaded: {e}")
        return np.zeros(SAMPLE_RATE // 20, dtype=np.float32)


def effect_pcm_48k_stereo(data_dir: Union[str, Path], effect_id: int, volume: float) -> bytes:
    mono = _load(data_dir, effect_id, volume).astype("<i2")
    return np.repeat(mono, 2).tobytes()


def effect_wav_24k_mono(data_dir: Union[str, Path], effect_id: int, volume: float) -> bytes:
    """合成音声とつなげるための WAV。"""
    samples = _load(data_dir, effect_id, volume)
    return _to_wav(samples[: samples.size // 2 * 2].reshape(-1, 2).mean(axis=1), SAMPLE_RATE // 2)


async def store_effect(
    db: Any, data_dir: Union[str, Path], guild_id: int, settings: Dict[str, Any], wav: bytes, duration_ms: int,
    created_by: int,
) -> int:
    """検証済みの設定と変換済みの音声を保存し、ID を返す。"""
    effect_id = await db.create_sound_effect(
        guild_id, settings["words"], settings["match_mode"], settings["volume"], duration_ms, created_by,
        MAX_EFFECTS_PER_GUILD,
    )
    if not effect_id:
        raise SoundEffectError(f"登録できるのは1サーバー{MAX_EFFECTS_PER_GUILD}件までです。")
    target = effect_path(data_dir, effect_id)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(wav)
        os.replace(tmp, target)
    except OSError:
        await db.delete_sound_effect(effect_id)
        raise
    # 書き込みの前に読まれた「ファイルなし」の判定を残さない
    db.invalidate_guild_cache(guild_id)
    return effect_id


async def delete_effect(db: Any, data_dir: Union[str, Path], effect_id: int) -> bool:
    deleted = await db.delete_sound_effect(effect_id)
    effect_path(data_dir, effect_id).unlink(missing_ok=True)
    return deleted


async def delete_guild_effects(db: Any, data_dir: Union[str, Path], guild_id: int) -> None:
    for e in await db.list_sound_effects(guild_id):
        await delete_effect(db, data_dir, int(e["id"]))
    _matchers.pop(guild_id, None)
