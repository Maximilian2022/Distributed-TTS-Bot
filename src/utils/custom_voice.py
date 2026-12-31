"""カスタム音声: サーバー管理者が登録した音声ファイルの声を、そのサーバーの話者として使う機能。

設計原則:
- 1 件ごとに「仮想の所有者 ID」を割り当て、マイボイスクローンの暗号化・失効・キャッシュ削除をそのまま使う。
  ID 帯は実在の Discord ユーザー ID と重ならない (`voice_clone_crypto.is_custom_voice_id`)。
- 利用できるのは登録したサーバーの中だけ。機能の ON/OFF と公開状態は毎回 DB で確認する。
- 入力ファイルと外部サイトの応答は信頼しない。ffmpeg / yt-dlp は時間・容量・形式を制限した別プロセスで動かす。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import sys
import tempfile
import unicodedata
import wave
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import parse_qs, urlparse

import numpy as np

from src.utils import denoise
from src.utils.process import run_limited as _run
from src.utils.voice_clone_crypto import VoiceCloneCrypto, new_custom_voice_id
from src.utils.voice_clone_storage import (
    load_encrypted_audio_blob,
    purge_user_voice_clone_all,
    save_encrypted_audio_blob,
)

logger = logging.getLogger(__name__)

RIGHTS_VERSION = "2026-12-custom-voice-v1"
CRED_ENABLED = "custom_voice_enabled"
CRED_YOUTUBE_ENABLED = "custom_voice_youtube_enabled"

MAX_VOICES_PER_GUILD = 20
MAX_NAME_LEN = 30
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MIN_SPEECH_SEC = 5.0
RECOMMENDED_SPEECH_SEC = 20.0
MAX_REFERENCE_SEC = 30.0  # 合成エンジンが参照に使う長さの上限
YOUTUBE_MIN_SEC = 20.0
YOUTUBE_MAX_SEC = 180.0

_TARGET_SR = 24000
_MAX_DECODE_SEC = 600
_DECODE_TIMEOUT_SEC = 60.0
_DOWNLOAD_TIMEOUT_SEC = 60.0
_DOWNLOAD_ATTEMPTS = 3  # YouTube の配信サーバーは、正しい要求にも時々 403 を返す
_REFERENCE_FILENAME = "custom_reference.wav.enc"
_PROGRESS_FILE = "progress.txt"
_PROGRESS_INTERVAL_SEC = 0.5
# BGM・雑音の除去は時間がかかるため、少しずつ処理し、参照に足りる声が取れた時点でやめる
_DENOISE_CHUNK_SEC = 45
_DENOISE_MAX_SEC = 180
# ローカルファイルや URL を参照できる形式 (m3u8, concat など) は受け付けない
_FORMAT_WHITELIST = "mp3,wav,w64,flac,ogg,aac,aiff,asf,caf,amr,mov,mp4,m4a,matroska,webm"
_RE_YOUTUBE_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"})

# 変換と取り込みが読み上げの処理を圧迫しないよう、同時に 1 件だけ動かす
_import_lock = asyncio.Lock()


class CustomVoiceError(ValueError):
    """利用者にそのまま見せてよい入力エラー。"""


@dataclass(frozen=True)
class YouTubeClip:
    video_id: str
    start_sec: float
    end_sec: float

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"

    @property
    def source_ref(self) -> str:
        return f"{self.url} ({format_time(self.start_sec)}-{format_time(self.end_sec)})"


def normalize_voice_name(raw: Any) -> str:
    """表示名を整える。空・長すぎ・不可視文字だけの名前は拒否する。"""
    text = "".join(c for c in str(raw or "") if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Zl", "Zp"))
    name = re.sub(r"\s+", " ", text).strip()
    if not name:
        raise CustomVoiceError("名前を入力してください。")
    if len(name) > MAX_NAME_LEN:
        raise CustomVoiceError(f"名前は{MAX_NAME_LEN}文字以内にしてください。")
    return name


def format_time(sec: float) -> str:
    whole = int(sec)
    frac = f"{sec - whole:.1f}"[1:] if sec != whole else ""
    minutes, seconds = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}") + frac


def parse_time(raw: Any) -> float:
    """`83`、`1:23`、`1:02:03` を秒にする。"""
    text = unicodedata.normalize("NFKC", str(raw if raw is not None else "")).strip()
    if not re.fullmatch(r"(?:\d{1,2}:){0,2}\d{1,5}(?:\.\d{1,3})?", text):
        raise CustomVoiceError("時間は「83」または「1:23」の形で入力してください。")
    total = 0.0
    for part in text.split(":"):
        total = total * 60 + float(part)
    return total


def parse_youtube_clip(url: Any, start: Any, end: Any) -> YouTubeClip:
    """URL から動画 ID だけを取り出し、区間を検証する。入力 URL をそのまま外部へ渡さない。"""
    raw = str(url or "").strip()
    try:
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        host = (parsed.hostname or "").lower()
    except ValueError:
        raise CustomVoiceError("YouTube の動画 URL を入力してください。") from None
    video_id = ""
    if parsed.scheme in ("http", "https"):
        parts = [p for p in parsed.path.split("/") if p]
        if host == "youtu.be" and parts:
            video_id = parts[0]
        elif host in _YOUTUBE_HOSTS:
            if parts == ["watch"]:
                video_id = (parse_qs(parsed.query).get("v") or [""])[0]
            elif len(parts) >= 2 and parts[0] in ("shorts", "live", "embed"):
                video_id = parts[1]
    if not _RE_YOUTUBE_ID.match(video_id):
        raise CustomVoiceError("YouTube の動画 URL を入力してください。")

    start_sec, end_sec = parse_time(start), parse_time(end)
    length = end_sec - start_sec
    if length < YOUTUBE_MIN_SEC:
        raise CustomVoiceError(f"区間は{YOUTUBE_MIN_SEC:.0f}秒以上にしてください。")
    if length > YOUTUBE_MAX_SEC:
        raise CustomVoiceError(f"区間は{YOUTUBE_MAX_SEC:.0f}秒以内にしてください。")
    return YouTubeClip(video_id, start_sec, end_sec)


def youtube_import_available() -> bool:
    return find_spec("yt_dlp") is not None


async def decode_audio_file(
    path: Union[str, Path], sample_rate: int = _TARGET_SR, max_sec: int = _MAX_DECODE_SEC
) -> np.ndarray:
    """音声・動画ファイルの最初の音声トラックを mono の float32 (既定 24kHz) にする。"""
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-threads", "1",
        "-protocol_whitelist", "file", "-format_whitelist", _FORMAT_WHITELIST,
        "-i", f"file:{path}",
        "-map", "0:a:0", "-vn", "-sn", "-dn", "-t", str(max_sec),
        "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "pipe:1",
    ]
    try:
        code, out, err = await _run(cmd, _DECODE_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        raise CustomVoiceError("音声の変換に時間がかかりすぎました。短いファイルで試してください。") from None
    if code != 0 or len(out) < 2:
        logger.info(f"[CustomVoice] ffmpeg could not decode the input (code={code}): {err[-200:]!r}")
        raise CustomVoiceError("音声を読み取れませんでした。mp3、wav、m4a、ogg、flac などのファイルを使ってください。")
    return np.frombuffer(out[: len(out) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0


def _find_speech(signal_f32: np.ndarray) -> Tuple[np.ndarray, np.ndarray, float]:
    """20ms ごとに分けた音声、残す部分、声が入っている秒数を返す。"""
    frame = _TARGET_SR // 50  # 20ms
    n = signal_f32.size // frame
    if n == 0:
        raise CustomVoiceError("音声が短すぎます。")
    frames = signal_f32[: n * frame].reshape(n, frame)
    rms = np.sqrt(np.mean(np.square(frames), axis=1) + 1e-12)
    loud = float(np.percentile(rms, 95))
    if loud < 0.002:
        raise CustomVoiceError("音がほとんど入っていません。")
    voiced = rms > max(0.001, loud * 0.05)

    # 声の前後 200ms は残し、それより長い無音だけを取り除く
    pad = 10
    keep = np.convolve(voiced.astype(np.int32), np.ones(pad * 2 + 1, dtype=np.int32), mode="same") > 0
    return frames, keep, float(np.count_nonzero(voiced)) * 0.02


def build_reference_wav(signal_f32: np.ndarray) -> Tuple[bytes, float]:
    """長い無音を詰め、音量を整え、先頭から最大 30 秒の参照 WAV を作る。(WAV, 秒数) を返す。"""
    frames, keep, voiced_sec = _find_speech(signal_f32)
    if voiced_sec < MIN_SPEECH_SEC:
        raise CustomVoiceError(
            f"声が入っている部分が短すぎます（{voiced_sec:.0f}秒）。{MIN_SPEECH_SEC:.0f}秒以上、できれば30秒ほど入れてください。"
        )
    out = frames[keep].reshape(-1)[: int(_TARGET_SR * MAX_REFERENCE_SEC)].copy()

    level = float(np.sqrt(np.mean(np.square(out)) + 1e-12))
    gain = min(0.1 / level, 0.95 / max(1e-6, float(np.max(np.abs(out)))))
    out *= gain
    fade = int(_TARGET_SR * 0.015)
    ramp = np.linspace(0.0, 1.0, num=fade, dtype=np.float32)
    out[:fade] *= ramp
    out[-fade:] *= ramp[::-1]

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(_TARGET_SR)
        wf.writeframes((np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
    return buf.getvalue(), round(out.size / _TARGET_SR, 1)


def _has_enough_speech(signal: np.ndarray) -> bool:
    try:
        _frames, keep, _sec = _find_speech(signal)
    except CustomVoiceError:
        return False
    return np.count_nonzero(keep) * 0.02 >= MAX_REFERENCE_SEC


async def _load_voice(path: Union[str, Path], remove_noise: bool) -> np.ndarray:
    """音声を 24kHz で読む。remove_noise なら BGM・雑音を消す。"""
    if not remove_noise:
        return await decode_audio_file(path)
    if not denoise.available():
        raise CustomVoiceError("この環境には BGM・雑音を消す部品が入っていません。チェックを外して登録してください。")
    source = await decode_audio_file(path, denoise.INPUT_SR, _DENOISE_MAX_SEC)
    step = denoise.INPUT_SR * _DENOISE_CHUNK_SEC
    voice = np.zeros(0, dtype=np.float32)
    try:
        for start in range(0, source.size, step):
            voice = np.concatenate([voice, await denoise.denoise(source[start: start + step])])
            if await asyncio.to_thread(_has_enough_speech, voice):
                break
    except denoise.DenoiseError as e:
        logger.error(f"[CustomVoice] Denoise failed: {e}")
        raise CustomVoiceError("BGM・雑音を消せませんでした。チェックを外して登録してください。") from None
    return voice


async def reference_from_file(path: Union[str, Path], remove_noise: bool = False) -> Tuple[bytes, float]:
    async with _import_lock:
        samples = await _load_voice(path, remove_noise)
        return await asyncio.to_thread(build_reference_wav, samples)


_TRANSIENT_ERROR = "YouTube から音声を取得できませんでした。時間をおいて試すか、音声ファイルをアップロードしてください。"


def _youtube_error_message(stderr: str) -> str:
    low = stderr.lower()
    if "private video" in low or "members-only" in low or "sign in" in low or "age" in low and "confirm" in low:
        return "この動画は公開範囲や年齢の制限により取り込めません。"
    if "unavailable" in low or "removed" in low or "not available" in low:
        return "この動画は見つからないか、利用できません。"
    if "does not pass filter" in low:
        return "配信中の動画は取り込めません。"
    return _TRANSIENT_ERROR


# (段階, ダウンロードの割合 0-100, 何回目の取得か)
ProgressCallback = Callable[[str, Optional[int], int], None]


def _download_percent(path: Path, length_sec: float) -> Optional[int]:
    """ffmpeg の -progress 出力から、区間のうち取得できた割合を読む。まだ始まっていなければ None。"""
    try:
        times = re.findall(r"^out_time_us=(\d+)", path.read_text(encoding="utf-8", errors="replace"), re.MULTILINE)
    except OSError:
        return None
    return min(100, int(int(times[-1]) / 1e4 / length_sec)) if times else 0


async def _watch_download(path: Path, length_sec: float, attempt: int, report: ProgressCallback) -> None:
    while True:
        await asyncio.sleep(_PROGRESS_INTERVAL_SEC)
        percent = _download_percent(path, length_sec)
        if percent is not None:
            report("download", percent, attempt)


async def reference_from_youtube(
    clip: YouTubeClip, report: ProgressCallback = lambda *_: None, remove_noise: bool = False
) -> Tuple[bytes, float]:
    """指定した区間の音声だけを取得して参照 WAV を作る。取得したファイルは処理後に消える。"""
    if not youtube_import_available():
        raise CustomVoiceError("この環境には YouTube 取り込み用の部品 (yt-dlp) が入っていません。")
    report("waiting", None, 1)
    async with _import_lock:
        with tempfile.TemporaryDirectory(prefix="custom_voice_") as tmp:
            cmd: List[str] = [
                sys.executable, "-P", "-m", "yt_dlp",
                "--ignore-config", "--no-playlist", "--no-cache-dir", "--no-progress", "--no-warnings",
                "--match-filters", "!is_live",
                "--socket-timeout", "15", "--retries", "2",
                "-f", "ba/b",
                "--download-sections", f"*{clip.start_sec:.3f}-{clip.end_sec:.3f}",
                "--downloader-args", f"ffmpeg:-progress {_PROGRESS_FILE}",
                "--no-simulate", "--print", "%(.{duration})j",
                "-o", "clip.%(ext)s", "--", clip.url,
            ]
            progress_path = Path(tmp) / _PROGRESS_FILE
            for attempt in range(1, _DOWNLOAD_ATTEMPTS + 1):
                progress_path.unlink(missing_ok=True)
                report("info", None, attempt)
                watcher = asyncio.create_task(
                    _watch_download(progress_path, clip.end_sec - clip.start_sec, attempt, report)
                )
                try:
                    code, out, err = await _run(cmd, _DOWNLOAD_TIMEOUT_SEC, cwd=tmp)
                except asyncio.TimeoutError:
                    raise CustomVoiceError(
                        "YouTube からの取得に時間がかかりすぎました。時間をおいて試してください。"
                    ) from None
                finally:
                    watcher.cancel()
                duration = _parse_duration(out)
                if duration is not None and duration + 1.0 < clip.end_sec:
                    raise CustomVoiceError(f"終了時間が動画の長さ（{format_time(int(duration))}）を超えています。")
                files = [p for p in Path(tmp).glob("clip.*") if p.is_file() and p.suffix != ".part"]
                if code == 0 and files:
                    break
                err_text = err.decode("utf-8", "replace")
                message = _youtube_error_message(err_text)
                logger.warning(
                    f"[CustomVoice] yt-dlp failed (code={code}, attempt={attempt}): {_redact_urls(err_text).strip()[-300:]}"
                )
                if message != _TRANSIENT_ERROR or attempt == _DOWNLOAD_ATTEMPTS:
                    raise CustomVoiceError(message)
                await asyncio.sleep(1.0)
            report("denoise" if remove_noise else "convert", None, attempt)
            samples = await _load_voice(files[0], remove_noise)
        return await asyncio.to_thread(build_reference_wav, samples)


def _parse_duration(out: bytes) -> Optional[float]:
    for line in out.decode("utf-8", "replace").splitlines():
        try:
            value = json.loads(line).get("duration")
            return float(value) if value is not None else None
        except (ValueError, AttributeError, TypeError):
            continue
    return None


def _redact_urls(text: str) -> str:
    """署名付きの配信 URL をログに残さない。"""
    return re.sub(r"https?://\S+", "<url>", text)


async def is_enabled(db: Any) -> bool:
    return (await db.get_credential(CRED_ENABLED)) == "1"


async def is_youtube_enabled(db: Any) -> bool:
    return youtube_import_available() and (await db.get_credential(CRED_YOUTUBE_ENABLED)) == "1"


async def register_custom_voice(
    db: Any,
    crypto: VoiceCloneCrypto,
    data_dir: Union[str, Path],
    *,
    guild_id: int,
    name: str,
    reference_wav: bytes,
    duration_sec: float,
    created_by: int,
    source_type: str,
    source_ref: str,
) -> Dict[str, Any]:
    """参照音声を暗号化保存して登録する。初期状態は非公開 (話者リストに載らない)。"""
    voice_id = new_custom_voice_id()
    dek = crypto.generate_user_dek()
    rel_path = await asyncio.to_thread(
        save_encrypted_audio_blob,
        crypto, data_dir, voice_id, dek, "reference_audio", _REFERENCE_FILENAME, reference_wav,
    )
    try:
        return await db.create_custom_voice(
            voice_id=voice_id,
            guild_id=guild_id,
            name=name,
            created_by=created_by,
            source_type=source_type,
            source_ref=source_ref,
            duration_sec=duration_sec,
            rights_version=RIGHTS_VERSION,
            wrapped_dek=crypto.wrap_dek(dek, voice_id),
            reference_rel_path=rel_path,
            reference_sha256=hashlib.sha256(reference_wav).hexdigest(),
            max_per_guild=MAX_VOICES_PER_GUILD,
        )
    except BaseException:
        await purge_user_voice_clone_all(None, None, data_dir, voice_id)
        raise


async def copy_custom_voice(
    db: Any,
    crypto: VoiceCloneCrypto,
    data_dir: Union[str, Path],
    voice: Dict[str, Any],
    *,
    guild_id: int,
    name: str,
    created_by: int,
) -> Dict[str, Any]:
    """別のサーバーへ、独立した 1 件として登録する。ID と暗号鍵は新しく作り、テンションと掲載の状態は引き継ぐ。"""
    source_id = int(voice["id"])
    profile = await db.get_voice_clone_profile(source_id)
    if not profile or not profile.get("wrapped_dek") or not profile.get("reference_rel_path"):
        raise CustomVoiceError("コピー元のカスタム音声が見つかりません。")
    try:
        reference_wav = await asyncio.to_thread(
            load_encrypted_audio_blob,
            crypto, data_dir, source_id, crypto.unwrap_dek(str(profile["wrapped_dek"]), source_id),
            "reference_audio", str(profile["reference_rel_path"]),
        )
    except Exception as e:
        logger.error(f"[CustomVoice] Reference of voice {source_id} could not be read: {type(e).__name__}: {e}")
        raise CustomVoiceError("コピー元の音声を読み込めませんでした。") from None
    copied = await register_custom_voice(
        db, crypto, data_dir,
        guild_id=guild_id, name=name, reference_wav=reference_wav, duration_sec=voice["duration_sec"],
        created_by=created_by, source_type=voice["source_type"], source_ref=voice["source_ref"],
    )
    vid = int(copied["id"])
    if voice.get("tension"):
        await db.update_voice_clone_profile_state(vid, tension=voice["tension"])
    if voice["listed"]:
        await db.set_custom_voice_listed(vid, True)
    return await db.get_custom_voice(vid) or copied


async def delete_custom_voice(
    db: Any, cache_manager: Any, data_dir: Union[str, Path], voice_id: int, fallback_speaker: str
) -> None:
    """元音声・生成済み音声・登録情報を消し、使っていた人を既定話者に戻す。"""
    await purge_user_voice_clone_all(db, cache_manager, data_dir, voice_id, fallback_speaker=fallback_speaker)
    await db.delete_custom_voice_rows(voice_id)


async def delete_guild_custom_voices(
    db: Any, cache_manager: Any, data_dir: Union[str, Path], guild_id: int, fallback_speaker: str
) -> int:
    voices = await db.list_custom_voices(guild_id)
    for v in voices:
        await delete_custom_voice(db, cache_manager, data_dir, int(v["id"]), fallback_speaker)
    return len(voices)
