import asyncio
import collections
import inspect
import re
import sys
import json
import time
import wave
import logging
from pathlib import Path
from dataclasses import asdict, dataclass, fields
from typing import Any, Callable, ClassVar, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple
import discord
from discord.ext import commands

from src.config import AppConfig
from src.database import Database
from src.cache_manager import CacheManager
from src.tts.manager import TTSManager, get_audio_with_meta
from src.tts.base import NothingToSpeakError
from src.utils.skip_words import is_skip_word
from src.utils.sound_effects import (
    USER_COOLDOWN_SEC,
    SoundEffectMatcher,
    data_dir_of,
    delete_guild_effects,
    effect_pcm_48k_stereo,
    get_matcher,
)
from src.utils.text_cleaner import TextCleaner
from src.utils.deduplicator import Deduplicator
from src.utils.async_task import safe_create_task
from src.utils.latency_tracker import latency_tracker
from src.utils.latency_profiler import latency_profiler
from src.utils.stream_planner import plan_head_chars
from src.utils.streaming_audio import PanAudioSource, StreamingAudioSource, get_beep_pcm
from src.utils.gemini_tutor import GeminiTutorClient
from src.utils.avatar_manager import cache_member_info_and_avatar
from src.utils.alert_service import alert_service, CATEGORY_BOT, SEVERITY_ERROR
from src.utils.custom_voice import delete_guild_custom_voices
from src.utils.voice_clone_crypto import CLONE_PROVIDER, VoiceCloneCrypto, is_clone_speaker_id
from src.utils.voice_clone_policy import CloneGrant, authorize_clone_use
from src.utils.voice_clone_storage import purge_user_voice_clone_all
from src.stt.voice_clone_collector import VoiceCloneCollector
from src.tts.emotion import CURRENT_MOOD, resolve_mood
from src.tts.laugh import CURRENT_LAUGH_PLAN, build_laugh_plan, detect_laugh
from src.tts.style_marks import WHISPER_VOLUME, is_whisper_only, strip_style_marks
from src.stt.hayamimi_client import (
    HayamimiTranslator,
    extract_translation_output,
    normalize_hayamimi_lang,
    prepare_text_for_translation,
    should_translate_for_japanese_tts,
)

logger = logging.getLogger(__name__)

# Bot #N の voice WebSocket が最後に閉じられた際の詳細 ((bot_user_id_or_0, guild_id) 及び guild_id -> 情報)
_LAST_VOICE_CLOSE: Dict[Any, Dict[str, Any]] = {}
# 全号機共有の ❌ リアクション誤読学習デバウンスキャッシュ (複数Bot重複発火防止)
_SHARED_REACTION_LEARN_CACHE: "collections.OrderedDict[int, float]" = collections.OrderedDict()


class _VoiceCloseDiagFilter(logging.Filter):
    """discord.voice_state が切断系ログを出す瞬間に、処理中の ConnectionClosed から閉じコード・理由を記録する。

    discord.py は 4014/4022 等の閉じコードをログに出さないため、except ブロック内で同期的に呼ばれる
    ログフィルタから sys.exc_info() で取得する (診断専用。失敗しても本来のログ出力は妨げない)。
    """
    _TRIGGERS = (
        "Disconnected from voice by force",
        "Disconnected from voice by discord",
        "Disconnecting from voice normally",
        "Reconnect was unsuccessful",
        "Disconnected from voice...",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            if not msg.startswith(self._TRIGGERS):
                return True
            exc = sys.exc_info()[1]
            code = getattr(exc, "code", None)
            reason = getattr(exc, "reason", None)
            guild_id = None
            channel_id = None
            frame = sys._getframe(1)
            while frame is not None:
                conn = frame.f_locals.get("self")
                vclient = getattr(conn, "voice_client", None)
                if vclient is not None and hasattr(vclient, "guild"):
                    guild_id = vclient.guild.id
                    channel_id = getattr(getattr(vclient, "channel", None), "id", None)
                    bot_uid = getattr(getattr(getattr(vclient, "client", None), "user", None), "id", 0) or 0
                    break
                frame = frame.f_back
            if guild_id is not None and code is not None:
                close_info = {"code": code, "reason": reason, "at": time.time(), "msg": msg}
                _LAST_VOICE_CLOSE[guild_id] = close_info
                if 'bot_uid' in locals() and bot_uid:
                    _LAST_VOICE_CLOSE[(bot_uid, guild_id)] = close_info
            logger.info(
                f"🔬 [VoiceDiag] voice WebSocket closed: close_code={code} reason={reason!r} "
                f"guild={guild_id} channel={channel_id} exc={type(exc).__name__ if exc else None} msg='{msg}'"
            )
        except Exception:
            pass
        return True


_voice_diag_installed = False
_dave_compat_installed = False


def _ensure_dave_session_ready(vc: Optional[discord.VoiceClient]) -> None:
    """
    davey >= 0.2.0 と discord.py 2.7.x の API 非互換に対する自己修復ガード:
    MLS Welcome / Commit 処理後に prepare_transition / execute_transition が未実行で
    dave_session.ready が False (NotReady) のままスタックしている場合、即時遷移を完了させて暗号化を有効化する。
    """
    if vc is None:
        return
    try:
        conn = getattr(vc, "_connection", None)
        if conn is None:
            return
        proto_ver = getattr(conn, "dave_protocol_version", 0)
        dave = getattr(conn, "dave_session", None)
        if proto_ver and proto_ver > 0 and dave is not None and not getattr(dave, "ready", True):
            status_str = str(getattr(dave, "status", ""))
            if "active" in status_str.lower():
                if hasattr(dave, "prepare_transition"):
                    dave.prepare_transition(0, proto_ver)
                if hasattr(dave, "execute_transition"):
                    dave.execute_transition(0)
                logger.info(
                    f"🔐 [DAVE Self-Heal] Activated pending DAVE E2EE transition (proto=v{proto_ver}, ready={getattr(dave, 'ready', None)})"
                )
    except Exception as e:
        logger.debug(f"DAVE session readiness check ignored error: {e}")


def _install_dave_compat_patch() -> None:
    """
    discord.py 2.7.x が davey 0.1.x 前提で実装されており、davey >= 0.2.0 で必須となった
    dave_session.prepare_transition() / execute_transition() を呼ばないために
    DAVE (E2EE) 音声パケットが暗号化されず Discord クライアント側で無音化される不具合をパッチする。
    """
    global _dave_compat_installed
    if _dave_compat_installed:
        return
    try:
        import struct
        import discord.gateway
        import discord.voice_state

        try:
            import davey  # type: ignore
        except ImportError:
            _dave_compat_installed = True
            return

        if not hasattr(davey.DaveSession, "prepare_transition") or not hasattr(davey.DaveSession, "execute_transition"):
            _dave_compat_installed = True
            return

        _vs_log = logging.getLogger("discord.voice_state")

        async def _patched_execute_transition(self, transition_id: int) -> None:
            _vs_log.debug("Executing transition id %d", transition_id)
            if self.dave_session and hasattr(self.dave_session, "execute_transition"):
                try:
                    self.dave_session.execute_transition(transition_id)
                except Exception as e:
                    _vs_log.debug("dave_session.execute_transition(%d) error: %s", transition_id, e)

            if transition_id not in self.dave_pending_transitions:
                if transition_id != 0:
                    _vs_log.warning(
                        "Received execute transition, but we don't have a pending transition for id %d",
                        transition_id,
                    )
                return

            old_version = self.dave_protocol_version
            self.dave_protocol_version = self.dave_pending_transitions.pop(transition_id)

            if old_version != self.dave_protocol_version and self.dave_protocol_version == 0:
                self.dave_downgraded = True
                _vs_log.debug("DAVE Session downgraded")
            elif transition_id > 0 and self.dave_downgraded:
                self.dave_downgraded = False
                if self.dave_session:
                    self.dave_session.set_passthrough_mode(True, 10)
                _vs_log.debug("DAVE Session upgraded")

            _vs_log.debug("Transition id %d executed", transition_id)

        discord.voice_state.VoiceConnectionState._execute_transition = _patched_execute_transition

        _orig_received_message = discord.gateway.DiscordVoiceWebSocket.received_message

        async def _patched_received_message(self, msg: Dict[str, Any]) -> None:
            op = msg.get("op")
            data = msg.get("d")
            state = getattr(self, "_connection", None)
            if (
                op == discord.gateway.DiscordVoiceWebSocket.DAVE_PREPARE_TRANSITION
                and state
                and getattr(state, "dave_session", None)
                and isinstance(data, dict)
            ):
                try:
                    state.dave_session.prepare_transition(data["transition_id"], data["protocol_version"])
                except Exception:
                    pass
            await _orig_received_message(self, msg)

        discord.gateway.DiscordVoiceWebSocket.received_message = _patched_received_message

        async def _patched_received_binary_message(self, msg: bytes) -> None:
            self.seq_ack = struct.unpack_from(">H", msg, 0)[0]
            op = msg[2]
            state = self._connection
            if state.dave_session is None:
                return

            if op == self.MLS_EXTERNAL_SENDER:
                state.dave_session.set_external_sender(msg[3:])
            elif op == self.MLS_PROPOSALS:
                optype = msg[3]
                result = state.dave_session.process_proposals(
                    davey.ProposalsOperationType.append if optype == 0 else davey.ProposalsOperationType.revoke,
                    msg[4:],
                )
                if isinstance(result, davey.CommitWelcome):
                    await self.send_binary(
                        discord.gateway.DiscordVoiceWebSocket.MLS_COMMIT_WELCOME,
                        result.commit + result.welcome if result.welcome else result.commit,
                    )
            elif op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
                transition_id = struct.unpack_from(">H", msg, 3)[0]
                try:
                    state.dave_session.process_commit(msg[5:])
                    state.dave_session.prepare_transition(transition_id, state.dave_protocol_version)
                    if transition_id == 0:
                        await state._execute_transition(0)
                    else:
                        state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                        await self.send_transition_ready(transition_id)
                except Exception:
                    await state._recover_from_invalid_commit(transition_id)
            elif op == self.MLS_WELCOME:
                transition_id = struct.unpack_from(">H", msg, 3)[0]
                try:
                    state.dave_session.process_welcome(msg[5:])
                    state.dave_session.prepare_transition(transition_id, state.dave_protocol_version)
                    if transition_id == 0:
                        await state._execute_transition(0)
                    else:
                        state.dave_pending_transitions[transition_id] = state.dave_protocol_version
                        await self.send_transition_ready(transition_id)
                except Exception:
                    await state._recover_from_invalid_commit(transition_id)

        discord.gateway.DiscordVoiceWebSocket.received_binary_message = _patched_received_binary_message
        _dave_compat_installed = True
        logger.info("🔐 [DAVE Compat] Installed davey >= 0.2.0 E2EE transition compatibility patch for discord.py.")
    except Exception as e:
        logger.warning(f"Failed to install DAVE compatibility patch: {e}")


def _install_voice_diag_filter() -> None:
    global _voice_diag_installed
    _install_dave_compat_patch()
    if _voice_diag_installed:
        return
    logging.getLogger("discord.voice_state").addFilter(_VoiceCloseDiagFilter())
    _voice_diag_installed = True

# 発言者表示名の括弧除去用 事前コンパイル正規表現 (PERF: ホットパスでのインラインコンパイル排除)
_RE_STRIP_NAME_BRACKETS = re.compile(r"[（\(【\[〔〈《「『][^）\)】\]〕〉》」』]*[）\)】\]〕〉》」』]")
_RE_STRIP_TRAILING_BRACKETS = re.compile(r"[（\(【\[「][^）\)】\]」]*[）\)】\]」]?$")

@dataclass
class QueueItem:
    text: str
    user_id: int
    user_name: str
    speaker_id: str
    pitch: str
    speed: float
    volume: float = 0.8
    author_prefix: Optional[str] = None
    discord_created_at: float = 0.0
    received_at: float = 0.0
    queued_at: float = 0.0
    synth_task: Optional[asyncio.Task] = None
    speculative_timeout: Optional[float] = None
    local_tts_kanji_reading: bool = True
    guild_id: Optional[int] = None
    # 先行合成と再生側で共有する分割結果 (キャッシュキー一致のため。永続化対象外)
    chunks: Optional[List[Any]] = None
    # ボイスクローン非同期合成結果・競合検証用 epoch (永続化対象外)
    pre_synthesized_audio_path: Optional[str] = None
    clone_profile_epoch: Optional[int] = None
    clone_share_epoch: Optional[int] = None
    # 投稿の原文から判定した笑いの強さ (0=なし) と、w 系の笑いを含むか
    laugh_level: int = 0
    laugh_has_w: bool = False
    pan: float = 0.0  # 聞こえる位置 (-1.0=左 〜 0=中央 〜 1.0=右)
    clone_raw_text: str = ""  # テンション自動判定用の投稿原文 (整形で「！」や絵文字が失われるため)
    # ボイスクローンの合成結果 (レイテンシ計測用。永続化対象外)
    clone_meta: Optional[Dict[str, Any]] = None
    clone_synth_ms: float = 0.0
    clone_speaker_name: str = ""
    clone_failed: bool = False  # 合成に失敗し、既定の話者で読み上げるか

    _TRANSIENT_KEYS: ClassVar[FrozenSet[str]] = frozenset({
        "synth_task",
        "chunks",
        "pre_synthesized_audio_path",
        "clone_profile_epoch",
        "clone_share_epoch",
        "clone_meta",
        "clone_synth_ms",
        "clone_speaker_name",
        "clone_failed",
    })

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        for key in self._TRANSIENT_KEYS:
            d.pop(key, None)
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "QueueItem":
        valid_keys = {f.name for f in fields(cls)} - cls._TRANSIENT_KEYS
        filtered = {k: v for k, v in data.items() if k in valid_keys}
        return cls(**filtered)


def _expected_provider(item: QueueItem, voice_cfg: Any) -> Optional[str]:
    """本来使うはずだった音声プロバイダー"""
    if item.clone_failed or is_clone_speaker_id(item.speaker_id):
        return CLONE_PROVIDER
    return getattr(voice_cfg, "provider", None)


def _clone_latency_fields(item: QueueItem, meta: Dict[str, Any], t_turn: float, t_ready: float) -> Dict[str, Any]:
    """合成済みのボイスクローンを再生したときの、合成時間・音声の長さ・合成待ちの内訳"""
    try:
        with wave.open(str(item.pre_synthesized_audio_path), "rb") as wf:
            duration_ms = round(wf.getnframes() * 1000.0 / wf.getframerate(), 1)
    except Exception:
        duration_ms = 0.0
    cached = bool(meta.get("is_cached"))
    synth_ms = 0.0 if cached else round(item.clone_synth_ms, 1)
    waited_ms = min(synth_ms, max(0.0, (t_ready - t_turn) * 1000.0))
    return {
        "chunks": [{
            "chunk_index": 0,
            "text": item.text,
            "char_count": len(item.text),
            "role": "body",
            "provider": meta.get("provider", CLONE_PROVIDER),
            "worker": meta.get("worker", "VoiceClone"),
            "is_cached": cached,
            "is_fallback": bool(meta.get("is_fallback")),
            "synth_ms": synth_ms,
            "synthesis_ms": synth_ms,
            "duration_ms": duration_ms,
        }],
        "total_audio_duration_ms": duration_ms,
        "initial_synth_ms": round(waited_ms, 1),
        # 前の人の読み上げ中に済んだ合成の割合
        "masking_ratio": round((1.0 - waited_ms / synth_ms) * 100.0, 1) if synth_ms > 0 else 100.0,
    }


CONSERVATIVE_PLAY_SEC_PER_CHAR = 0.12  # 未投入パーツの再生長見積り (Azure 実測下限。COEIROINK は 0.14〜0.21)
MIN_LOCAL_TRY_SEC = 0.3                # 投機締切の下限 (合成開始からの最低試行時間)


def _chunk_log_fields(chunk: Any) -> Dict[str, Any]:
    """レイテンシ記録に載せる、チャンクの内容と種類"""
    if getattr(chunk, "sfx_id", 0):
        return {"text": "🔔 [効果音]", "char_count": 3, "role": "beep"}
    if getattr(chunk, "is_beep", False):
        return {"text": "🚫 [自主規制ピー音]", "char_count": 3, "role": "beep"}
    role = "name" if getattr(chunk, "is_name_prefix", False) else "body"
    return {"text": chunk.text, "char_count": len(chunk.text), "role": role}


def _conservative_play_sec(chunk: Any) -> float:
    if getattr(chunk, "is_beep", False):
        return float(getattr(chunk, "beep_duration_sec", 0.4) or 0.4)
    return len(getattr(chunk, "text", "") or "") * CONSERVATIVE_PLAY_SEC_PER_CHAR + (getattr(chunk, "pause_after_ms", 0) or 0) / 1000.0


class PlaybackTimeline:
    """
    再生タイムライン基準の投機締切 (最大許容沈黙)。
    各パーツの締切 = そのパーツの再生予定時刻 - クラウド応答マージン。
    - 再生開始前: 順番が来た時刻 + 最大許容沈黙 + 投入済み音声長 + 間の未投入パーツ見積り
    - 再生開始後: 現在 + 未再生バッファ残量 + 間の未投入パーツ見積り
    締切は再生の進行で変わるため、呼び出し側は毎回再評価する。
    """

    def __init__(self, t_turn: float, max_silence: float, az_margin: float, est_play: List[float], stream_source: Any):
        self.t_turn = t_turn
        self.max_silence = max_silence
        self.az_margin = az_margin
        self.est_play = est_play
        self.stream_source = stream_source
        self.fed: Dict[int, float] = {}
        self.t_play: Optional[float] = None

    def mark_fed(self, idx: int, duration_sec: float) -> None:
        self.fed[idx] = duration_sec

    def depletion_time_for(self, idx: int) -> float:
        """当該パーツの直前までの音声が再生枯渇する（または最大許容沈黙に達する）予定絶対時刻"""
        unfed_before = sum(self.est_play[j] for j in range(min(idx, len(self.est_play))) if j not in self.fed)
        if self.t_play is None:
            base = self.t_turn + self.max_silence + sum(self.fed.values())
        else:
            base = time.time() + float(getattr(self.stream_source, "buffer_remaining_seconds", 0.0) or 0.0)
        return base + unfed_before

    def deadline_for(self, idx: int) -> float:
        return self.depletion_time_for(idx) - self.az_margin


class SafeAsyncQueue:
    """
    優先割り込み (push_front) と FIFO キュー操作をサポートする安全な非同期キュー。
    asyncio.Queue のプライベート変数（_queue, _getters, _unfinished_tasks等）への
    直接アクセスを完全に排除し、将来の Python アップデート破損リスクを根絶 (B-1)。
    """
    def __init__(self, maxsize: int = 0):
        self.maxsize: int = maxsize
        self._deque: collections.deque = collections.deque()
        self._getters: collections.deque = collections.deque()
        self._unfinished_tasks: int = 0
        self._lock: asyncio.Lock = asyncio.Lock()

    def qsize(self) -> int:
        return len(self._deque)

    def empty(self) -> bool:
        return len(self._deque) == 0

    def get_items(self) -> List[Any]:
        """内部デックの安全なリストスナップショット"""
        if not self._deque:
            return []
        return list(self._deque)

    def snapshot(self) -> List[Any]:
        """get_items のエイリアス"""
        if not self._deque:
            return []
        return list(self._deque)

    def clear(self) -> List[Any]:
        """キュー内の全アイテムをクリアして取り出して返す"""
        items = list(self._deque)
        self._deque.clear()
        self._unfinished_tasks = 0
        return items

    def remove_where(self, predicate: Callable[[Any], bool]) -> List[Any]:
        """条件に合う待機中アイテムだけを取り除いて返す (残りの順番は変えない)"""
        removed = [i for i in self._deque if predicate(i)]
        if removed:
            self._deque = collections.deque(i for i in self._deque if not predicate(i))
            self._unfinished_tasks = max(0, self._unfinished_tasks - len(removed))
        return removed

    def put_nowait(self, item: Any) -> None:
        """キュー末尾にアイテムを即座に追加"""
        if self.maxsize > 0 and len(self._deque) >= self.maxsize:
            raise asyncio.QueueFull()
        self._unfinished_tasks += 1
        while self._getters:
            getter = self._getters.popleft()
            if not getter.done():
                getter.set_result(item)
                return
        self._deque.append(item)

    async def put(self, item: Any) -> None:
        """キュー末尾にアイテムを追加"""
        async with self._lock:
            self.put_nowait(item)

    def push_front(self, item: Any) -> None:
        """キュー最前列にアイテムを優先挿入 (O(1))"""
        self._unfinished_tasks += 1
        while self._getters:
            getter = self._getters.popleft()
            if not getter.done():
                getter.set_result(item)
                return
        self._deque.appendleft(item)

    async def get(self) -> Any:
        """キューからアイテムを取り出し。空の場合は待機（タスクキャンセル耐性付き）"""
        async with self._lock:
            if self._deque:
                return self._deque.popleft()
            loop = asyncio.get_running_loop()
            getter = loop.create_future()
            self._getters.append(getter)

        try:
            return await getter
        except (Exception, asyncio.CancelledError):
            getter.cancel()
            async with self._lock:
                try:
                    self._getters.remove(getter)
                except ValueError:
                    pass
                # キャンセル直前にアイテムが set_result されていた場合、アイテムロストを防ぐためキュー先頭に戻す
                if getter.done() and not getter.cancelled():
                    try:
                        item = getter.result()
                        self._deque.appendleft(item)
                    except Exception:
                        pass
            raise

    def get_nowait(self) -> Any:
        """待機せずに即座にアイテムを取り出し"""
        if self._deque:
            return self._deque.popleft()
        raise asyncio.QueueEmpty()

    def task_done(self) -> None:
        """タスク完了を記録"""
        if self._unfinished_tasks > 0:
            self._unfinished_tasks -= 1


# 発言者ごとに左右の位置を分けるときの割り当て順 (中央 → 左 → 右) と強さ
_PAN_POSITIONS = (0.0, -0.6, 0.6)


class GuildVCState:
    """ギルドごとのVC接続・キュー状態を管理"""
    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        self.bound_text_channel_id: Optional[int] = None
        self.queue: SafeAsyncQueue = SafeAsyncQueue(maxsize=50)
        self.prefetch_sem: asyncio.Semaphore = asyncio.Semaphore(2)
        self.is_playing: bool = False
        self.current_item: Optional[QueueItem] = None
        self.play_task: Optional[asyncio.Task] = None
        self.deduplicator = Deduplicator()
        self.play_finished_event = asyncio.Event()
        self.abort_current_event = asyncio.Event()
        # 接続世代カウンタ: disconnect_vc のたびに +1。進行中の connect_vc リトライが
        # 自分の開始時世代と異なることを検知したら後追い接続を中止する (無人VC取り残し対策)
        self.connect_epoch: int = 0
        # 無人VC Watchdog: 最初に無人を検知した時刻 (0.0 = 有人/未検知)
        self.empty_since: float = 0.0
        # 切断ループ (フラップ) 検知: 直近の接続完了時刻・切断時刻・バックオフ段階・自動再接続の抑止期限
        self.last_connected_at: float = 0.0
        self.flap_times: collections.deque = collections.deque()
        self.flap_level: int = 0
        self.flap_suppressed_until: float = 0.0
        self.flap_gave_up: bool = False
        # キュー外で走るボイスクローン合成タスクの世代番号・管理セット
        self.queue_epoch: int = 0
        self.pending_clone_tasks: Set[asyncio.Task] = set()
        # 本人がキャンセルした時刻。これ以前に受信した投稿は、翻訳や合成の途中でも読み上げない
        self.cancelled_at: Dict[int, float] = {}
        # 本人が最後に効果音を鳴らした時刻 (続けて鳴らせる間隔の判定用)
        self.sound_effect_used_at: Dict[int, float] = {}
        # 発言者ごとの左右の位置。VC から切断するまで変えない
        self.pan_positions: Dict[int, float] = {}
        # 直前の読み上げが終わった時刻。前の人を待った時間と、合成を待った時間を分けるために使う
        self.last_finished_at: float = 0.0

    def is_cancelled(self, item: QueueItem) -> bool:
        return 0 < item.received_at <= self.cancelled_at.get(item.user_id, 0.0)

    def pan_for(self, user_id: int, member_ids: Set[int]) -> float:
        """発言者の左右の位置。初めての人には、いま VC にいる人が最も使っていない位置を割り当てる。"""
        if user_id not in self.pan_positions:
            used = [p for uid, p in self.pan_positions.items() if uid in member_ids]
            self.pan_positions[user_id] = min(_PAN_POSITIONS, key=used.count)
        return self.pan_positions[user_id]

    def cancel_user_items(self, user_id: int, before: float) -> Tuple[int, bool]:
        """本人の未再生の投稿を取り消す。戻り値: (取り消した待機件数, 再生中の投稿も対象か)"""
        self.cancelled_at[user_id] = before
        removed = self.queue.remove_where(self.is_cancelled)
        for item in removed:
            if item.synth_task and not item.synth_task.done():
                item.synth_task.cancel()
        count = len(removed)
        clone_task_name = f"voice_clone_synth_{self.guild_id}_{user_id}"
        for task in list(self.pending_clone_tasks):
            if task.get_name() == clone_task_name and not task.done():
                task.cancel()
                count += 1
        return count, self.current_item is not None and self.is_cancelled(self.current_item)

    def cancel_pending_clone_tasks(self) -> int:
        """未完了のキュー外ボイスクローン合成タスクを全キャンセルし queue_epoch を進める"""
        self.queue_epoch += 1
        cancelled = 0
        for task in list(self.pending_clone_tasks):
            if task and not task.done():
                task.cancel()
                cancelled += 1
        self.pending_clone_tasks.clear()
        return cancelled

    def get_all_items(self) -> List[QueueItem]:
        """現在キューにある全アイテムを抽出 (シャットダウン退避用)"""
        items = []
        if self.current_item:
            items.append(self.current_item)
        items.extend(self.queue.get_items())
        return items

    def get_queue_texts(self) -> List[str]:
        """現在キューにあるテキスト一覧を取得 (重複抑制判定用)"""
        return [item.text for item in self.queue.get_items()]

    def push_front(self, item: QueueItem) -> None:
        """キューの最前列にアイテムを優先挿入 (O(1))"""
        self.queue.push_front(item)

    async def enqueue_bounded(self, item: QueueItem) -> None:
        """キュー上限(50件)超過時は最古の未再生アイテムを破棄してメモリ・GPU滞留を防止"""
        if self.is_cancelled(item):
            if item.synth_task and not item.synth_task.done():
                item.synth_task.cancel()
            return
        if self.queue.maxsize > 0 and self.queue.qsize() >= self.queue.maxsize:
            try:
                dropped = self.queue.get_nowait()
                if dropped and getattr(dropped, "synth_task", None) and not dropped.synth_task.done():
                    dropped.synth_task.cancel()
                self.queue.task_done()
                logger.warning(f"⚠️ [Queue Cap] Guild {self.guild_id} TTS queue reached max ({self.queue.maxsize}); dropped oldest item.")
            except Exception:
                pass
        await self.queue.put(item)

    def clear(self) -> None:
        """キューと状態のクリア"""
        self.cancel_pending_clone_tasks()
        while not self.queue.empty():
            try:
                item = self.queue.get_nowait()
                if item.synth_task and not item.synth_task.done():
                    item.synth_task.cancel()
                self.queue.task_done()
            except Exception:
                break
        if self.current_item and self.current_item.synth_task and not self.current_item.synth_task.done():
            self.current_item.synth_task.cancel()
        self.abort_current_event.set()
        self.is_playing = False
        self.current_item = None
        if self.play_task and not self.play_task.done():
            self.play_task.cancel()
            self.play_task = None

class VCConnectAborted(Exception):
    """接続処理中に VC が無人化した / 切断要求が入ったため接続を中止したことを示す"""


class VCHandlerCog(commands.Cog):
    """
    VC接続・切断制御、メッセージ監視、超低遅延再生キューを統括するCog
    """

    def __init__(
        self,
        bot: commands.Bot,
        config: AppConfig,
        database: Database,
        cache_manager: CacheManager,
        tts_manager: TTSManager,
        bot_index: int = 1,
        bot_pool: Optional[Any] = None
    ):
        self.bot = bot
        self.config = config
        self.db = database
        self.cache_manager = cache_manager
        self.tts_manager = tts_manager
        self.bot_index = bot_index
        self.bot_pool = bot_pool
        self.text_cleaner = TextCleaner(max_length=config.max_text_length)
        self.gemini_tutor = GeminiTutorClient(api_key=config.gemini_api_key, model=config.gemini_model)
        self.hayamimi_translator = HayamimiTranslator(config)
        self.guild_states: Dict[int, GuildVCState] = {}

        # 入室プリウォーム・バッチ集約用ステート (同時多人数入室ストーム対策)
        self._pending_prewarm_members: Dict[int, Set[int]] = {}  # guild_id -> set(member_ids)
        self._prewarm_batch_tasks: Dict[int, asyncio.Task] = {}  # guild_id -> debounce task
        self._member_name_precache_tasks: Dict[Tuple[int, int], asyncio.Task] = {}  # (guild_id, user_id) -> debounce task
        self._name_cache_semaphore = asyncio.Semaphore(1)  # 発言者名事前キャッシュ合成の直列化 (通常合成への影響ゼロ化)
        self._auto_leave_task: Optional[asyncio.Task] = None
        # 動的サーバーネーム（ニックネーム）管理ステート
        self._nick_sync_locks: Dict[int, asyncio.Lock] = {}
        self._warned_nick_perms: Set[int] = set()
        self._nick_reconcile_task: Optional[asyncio.Task] = None
        self._auto_join_reconcile_task: Optional[asyncio.Task] = None
        self._pending_bot_leave_tasks: Dict[int, asyncio.Task] = {}
        self._reaction_learn_cache: "collections.OrderedDict[int, float]" = _SHARED_REACTION_LEARN_CACHE
        self._author_name_clean_cache: "collections.OrderedDict[Tuple[Any, ...], Tuple[float, str, List[str]]]" = collections.OrderedDict()
        # 本人限定ボイスクローン収集マネージャ & STT非稼働時の軽量受信機マップ
        self.voice_clone_collector = VoiceCloneCollector(db=database, config=config, bot_index=bot_index)
        self._vc_clone_receivers: Dict[int, Any] = {}
        _install_voice_diag_filter()
        # 遅延インシデント発生時のワーカーノード状態スナップショット取得元を登録 (1号機のみで十分)
        if bot_index == 1:
            latency_tracker.set_node_snapshot_provider(self._snapshot_worker_nodes)

    @staticmethod
    def _merge_user_and_guild_dicts(
        user_words: Optional[List[Tuple[str, str]]],
        guild_words: Optional[List[Tuple[str, str]]],
    ) -> List[Tuple[str, str]]:
        """発話者の個人辞書を最優先にしつつサーバー辞書と結合する"""
        if not user_words:
            return list(guild_words or [])
        if not guild_words:
            return list(user_words)
        merged: List[Tuple[str, str]] = []
        seen_keys: Set[Tuple[str, str]] = set()
        for w, r in list(user_words) + list(guild_words):
            if not w:
                continue
            ws = w.strip()
            if not ws:
                continue
            k = ("ci", ws.lower()) if ws.isascii() and ws.isalnum() else ("cs", ws)
            if k in seen_keys:
                continue
            seen_keys.add(k)
            merged.append((ws, r))
        return merged

    async def _get_user_dict_words_safe(self, user_id: int) -> List[Tuple[str, str]]:
        """個人辞書エントリを取得（単体テストの MagicMock DB でも安全に空リストへフォールバック）"""
        fn = getattr(self.db, "get_user_dictionary_words", None)
        if not callable(fn):
            return []
        res = fn(user_id)
        if inspect.isawaitable(res):
            out = await res
            return list(out) if isinstance(out, (list, tuple)) else []
        return []

    def _is_designated_guild_cache_bot(self, guild_id: int) -> bool:
        """複数Botが同一ギルドにいる際、アバター・メンバーキャッシュ更新を代表1台のみに限定"""
        if not self.bot_pool or not hasattr(self.bot_pool, "bots"):
            return self.bot_index == 1
        for idx in sorted(self.bot_pool.bots.keys()):
            b = self.bot_pool.bots[idx]
            if b and b.get_guild(guild_id) is not None:
                return idx == self.bot_index
        return self.bot_index == 1

    def cog_unload(self) -> None:
        """Cogアンロード・Bot停止時に全バックグラウンドタスクとクライアントを確実に解放"""
        for task in (self._auto_leave_task, self._nick_reconcile_task, self._auto_join_reconcile_task):
            if task and not task.done():
                task.cancel()
        for task in list(self._prewarm_batch_tasks.values()):
            if task and not task.done():
                task.cancel()
        self._prewarm_batch_tasks.clear()
        for task in list(self._pending_bot_leave_tasks.values()):
            if task and not task.done():
                task.cancel()
        self._pending_bot_leave_tasks.clear()
        for st in list(self.guild_states.values()):
            if st.play_task and not st.play_task.done():
                st.play_task.cancel()
        try:
            loop = asyncio.get_running_loop()
            if hasattr(self, "hayamimi_translator") and self.hayamimi_translator:
                loop.create_task(self.hayamimi_translator.close())
        except RuntimeError:
            pass

    # --- 動的サーバーネーム（ニックネーム）同期ロジック ---

    def _default_nick(self, guild: Optional[discord.Guild] = None) -> str:
        """VC未接続時の標準ニックネーム: '{サーバー名} TTS #{self.bot_index}' (最大32文字安全トリム)"""
        suffix = f" TTS #{self.bot_index}"
        max_total_len = 32
        guild_name = guild.name if guild else "サーバー"

        if len(guild_name) + len(suffix) <= max_total_len:
            return f"{guild_name}{suffix}"

        keep_len = max_total_len - len(suffix) - 1
        trimmed = guild_name[:keep_len]
        return f"{trimmed}…{suffix}"

    def _build_vc_nick(self, channel_name: str) -> str:
        """VC名から 32文字以内の '{VC名} TTS' を生成 (末尾超過時は安全にトリム)"""
        suffix = " TTS"
        max_total_len = 32
        if len(channel_name) + len(suffix) <= max_total_len:
            return f"{channel_name}{suffix}"

        # 32文字超過時: 先頭 (32 - 4 - 1 = 27文字) + '…' + ' TTS' (合計32文字)
        keep_len = max_total_len - len(suffix) - 1
        trimmed = channel_name[:keep_len]
        return f"{trimmed}…{suffix}"

    def _get_nick_sync_lock(self, guild_id: int) -> asyncio.Lock:
        """ギルド単位のニックネーム変更排他ロック"""
        if guild_id not in self._nick_sync_locks:
            self._nick_sync_locks[guild_id] = asyncio.Lock()
        return self._nick_sync_locks[guild_id]

    async def _resolve_bound_text_channel(self, guild: discord.Guild, vc_id: int) -> Optional[int]:
        """VCに対応する自動ペア設定テキストチャンネルIDを解決"""
        try:
            guild_settings = await self.db.get_guild_settings(guild.id, self.config)
            pairs = guild_settings.get("auto_join_pairs", [])
            if not pairs:
                avc = int(guild_settings.get("auto_join_vc_id", 0) or 0)
                atxt = int(guild_settings.get("auto_join_text_channel_id", 0) or 0)
                if avc > 0 and atxt > 0:
                    pairs = [{"vc_id": avc, "text_id": atxt}]

            for p in pairs:
                if int(p.get("vc_id", 0)) == vc_id:
                    return int(p.get("text_id", 0))
        except Exception as e:
            logger.warning(f"[Bot #{self.bot_index}] Error resolving bound text channel for VC {vc_id} in '{guild.name}': {e}")
        return None

    async def sync_nickname(self, guild: discord.Guild) -> None:
        """
        対象ギルドにおけるBotのニックネームを「現在のVC接続状態」に合わせて同期。
        VC接続中: '{VC名} TTS'
        VC未接続: '{サーバー名} TTS #{self.bot_index}'
        同名ならAPI呼び出しをスキップし、例外（権限不足やレート制限）発生時も通常処理は絶対に阻害しない。
        """
        if not guild:
            return

        async with self._get_nick_sync_lock(guild.id):
            me = guild.me or (guild.get_member(self.bot.user.id) if self.bot.user else None)
            if not me:
                return

            # 最新のVC状態を多角的に解決:
            # 1. VoiceClient (接続中またはハンドシェイク中)
            # 2. Discord Gateway ボイスステート (me.voice.channel)
            # 3. DB active_vc_sessions (起動時復元進行中のフォールバック)
            active_channel = None
            vc = guild.voice_client
            if vc is not None and vc.channel and (vc.is_connected() or getattr(vc, "_connecting", False)):
                active_channel = vc.channel
            elif me.voice and me.voice.channel:
                active_channel = me.voice.channel
            else:
                # 起動時VC復旧中または接続処理中かをDBセッションから確認
                try:
                    active_vcs = await self.db.get_all_active_vcs()
                    for s in (active_vcs or []):
                        if s.get("guild_id") == guild.id and s.get("bot_index", 1) == self.bot_index:
                            target_vc_id = s.get("voice_channel_id")
                            if target_vc_id:
                                ch = guild.get_channel(target_vc_id)
                                if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)):
                                    if any(not m.bot for m in ch.members):
                                        active_channel = ch
                                        break
                except Exception as e:
                    logger.debug(f"[Bot #{self.bot_index}] Error checking active DB VC in sync_nickname: {e}")

            if active_channel:
                target_nick = self._build_vc_nick(active_channel.name)
            else:
                target_nick = self._default_nick(guild)

            if me.nick == target_nick:
                return

            old_nick = me.nick
            try:
                await me.edit(nick=target_nick, reason="TTS Bot dynamic VC nickname sync")
                logger.info(
                    f"🏷️ [Bot #{self.bot_index}] Synced nickname in '{guild.name}': '{old_nick}' -> '{target_nick}'"
                )
            except discord.Forbidden:
                if guild.id not in self._warned_nick_perms:
                    self._warned_nick_perms.add(guild.id)
                    logger.warning(
                        f"[Bot #{self.bot_index}] Cannot change nickname in '{guild.name}': Missing 'Change Nickname' or 'Manage Nicknames' permission."
                    )
                else:
                    logger.debug(f"[Bot #{self.bot_index}] Missing nickname permission in '{guild.name}' (suppressed)")
            except discord.HTTPException as e:
                logger.warning(
                    f"[Bot #{self.bot_index}] HTTP error syncing nickname in '{guild.name}' from '{old_nick}' to '{target_nick}': {e}"
                )
            except Exception as e:
                logger.warning(
                    f"[Bot #{self.bot_index}] Unexpected error syncing nickname in '{guild.name}' from '{old_nick}' to '{target_nick}': {e}"
                )

    def schedule_nickname_sync(self, guild: Optional[discord.Guild]) -> None:
        """非同期バックグラウンドタスクとしてニックネーム同期をスケジュール (メインフロー遅延ゼロ)"""
        if guild:
            safe_create_task(
                self.sync_nickname(guild),
                name=f"sync_nick_{guild.id}_bot{self.bot_index}_{int(time.time()*1000)}"
            )

    async def _nickname_reconcile_loop(self) -> None:
        """定期整合性チェックループ (5分周期): 予期せぬ切断やAPIエラーで残った名前を自己修復"""
        await self.bot.wait_until_ready()
        logger.info(f"🔄 [Bot #{self.bot_index}] Nickname reconcile loop started (interval=300s)")
        while not self.bot.is_closed():
            try:
                await asyncio.sleep(300.0)
                for guild in list(self.bot.guilds):
                    await self.sync_nickname(guild)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[Bot #{self.bot_index}] Error in nickname reconcile loop: {e}")

    def _snapshot_worker_nodes(self) -> List[Dict[str, Any]]:
        """全エンジンプールのノード状態をコンパクトに収集 (インシデント原因調査用)"""
        snap: List[Dict[str, Any]] = []
        for attr in ("voicevox_pool", "sharevox_pool", "coeiroink_pool"):
            pool = getattr(self.tts_manager, attr, None)
            for n in getattr(pool, "nodes", []) or []:
                res = (n.specs or {}).get("resources", {}) or {}
                snap.append({
                    "id": n.id,
                    "hostname": n.hostname,
                    "available": n.is_available,
                    "draining": getattr(n, "draining", False),
                    "active": n.active_count,
                    "max": n.max_concurrent,
                    "engine_running": (n.specs or {}).get("engine_running"),
                    "engine_healthy": (n.specs or {}).get("engine_healthy"),
                    "last_latency_ms": round(getattr(n, "last_latency_ms", 0.0), 1),
                    "cpu": res.get("cpu_percent"),
                    "mem": res.get("mem_percent"),
                    "gpu": res.get("gpu_util_percent"),
                    "vram_mb": res.get("gpu_mem_used_mb"),
                    "ram_models": len((n.specs or {}).get("ram_models", []) or []),
                })
        return snap

    # 無人VC Watchdog 設定
    AUTO_LEAVE_CHECK_INTERVAL = 15.0   # 巡回周期 (秒) - 重複調停を迅速化
    AUTO_LEAVE_GRACE_SECONDS = 25.0    # 無人継続がこの秒数を超えたら退出 (= 2回連続無人検知)

    # 切断ループ (フラップ) 検知・段階的バックオフ再接続
    FLAP_WINDOW_SECONDS = 60.0                  # この秒数内に FLAP_THRESHOLD 回切断されたらループと判定
    FLAP_THRESHOLD = 3
    FLAP_EVENT_DEBOUNCE_SECONDS = 5.0           # 1回の切断で連続発火するイベントを1回に集約
    FLAP_BACKOFF_SECONDS = (30.0, 60.0, 120.0)  # 再接続までの待機 (段階ごとに延長。使い切ったら Give up)
    FLAP_STABLE_SECONDS = 60.0                  # この秒数切断なく接続できたら回復とみなす
    FLAP_GIVEUP_SECONDS = 1800.0                # Give up 後に自動再接続を抑止する時間

    @staticmethod
    def _count_humans(channel: Optional[discord.abc.GuildChannel]) -> int:
        if channel is None:
            return 0
        return sum(1 for m in getattr(channel, "members", []) if not m.bot)

    def _resolve_live_channel(
        self,
        guild: Optional[discord.Guild],
        channel: Optional[discord.abc.GuildChannel],
        vc: Optional[discord.VoiceClient] = None,
    ) -> Optional[discord.abc.GuildChannel]:
        """
        Gateway セッション無効化・再確立後に古い Guild / VoiceChannel インスタンスが
        VoiceClient.channel 等に残存してメンバー一覧が凍結されるのを防ぐため、
        常に現在の Bot キャッシュから最新のチャンネルインスタンスを引き直して自己修復する。
        """
        if channel is None:
            return None
        ch_id = getattr(channel, "id", None)
        live_guild = guild
        if getattr(self, "bot", None) is not None and guild is not None and hasattr(self.bot, "get_guild"):
            fetched_guild = self.bot.get_guild(guild.id)
            if fetched_guild is not None:
                live_guild = fetched_guild

        live_ch = None
        if live_guild is not None and ch_id is not None and hasattr(live_guild, "get_channel"):
            cand = live_guild.get_channel(ch_id)
            if cand is not None and hasattr(cand, "members"):
                live_ch = cand

        resolved = live_ch if live_ch is not None else channel
        if (
            vc is not None
            and resolved is not None
            and getattr(vc, "channel", None) is not resolved
            and getattr(getattr(vc, "channel", None), "id", None) == getattr(resolved, "id", None)
        ):
            try:
                vc.channel = resolved
            except Exception:
                pass
        return resolved

    def _select_primary_bot_in_vc(
        self, all_bots: List[Tuple[int, commands.Bot]], guild_id: int
    ) -> Tuple[int, commands.Bot]:
        """同一VCに重複接続したBot群から、残すべき最優先Bot（1台）を選定"""
        # 1. 現在再生中 (is_playing) の号機を最優先
        playing_bots = []
        for idx, b in all_bots:
            g = b.get_guild(guild_id)
            if g and g.voice_client and g.voice_client.is_playing():
                playing_bots.append((idx, b))
        if playing_bots:
            return min(playing_bots, key=lambda x: x[0])

        # 2. キューにアイテムがある号機を優先
        queued_bots = []
        for idx, b in all_bots:
            cog = b.get_cog("VCHandlerCog")
            if cog:
                st = cog.get_guild_state(guild_id)
                if not st.queue.empty():
                    queued_bots.append((idx, b))
        if queued_bots:
            return min(queued_bots, key=lambda x: x[0])

        # 3. それ以外は最小号機（1号機優先）
        return min(all_bots, key=lambda x: x[0])

    async def _delayed_duplicate_vc_guard(self, guild: discord.Guild, channel_id: int) -> None:
        """
        VC接続後遅延チェック＆重複排除機構 (接続約4秒後に同一VC内の自プールBot重複を検査・自動調停)
        タイミングのズレや前プロセス残存により同一VCに自プールBotが複数入った場合、
        プライマリ以外の号機を自律的に即時退出させる。
        """
        try:
            await asyncio.sleep(4.0)  # 接続完了から4秒待機 (接続安定待ち)
            if not self.bot_pool:
                return

            guild_obj = self.bot.get_guild(guild.id) or guild
            vc = guild_obj.voice_client

            # 自Botがすでに退出・別チャンネルへ移動している場合は何もしない
            if not vc or not vc.is_connected() or not vc.channel or vc.channel.id != channel_id:
                return

            all_bots = self.bot_pool.find_all_bots_in_vc(guild_obj.id, channel_id)
            if len(all_bots) <= 1:
                return

            # プライマリ号機を決定 (再生中 > キューあり > 最小号機番号)
            primary_idx, primary_bot = self._select_primary_bot_in_vc(all_bots, guild_obj.id)

            if self.bot_index != primary_idx:
                logger.warning(
                    f"🚨 [DelayedDuplicateGuard] Bot #{self.bot_index} detected duplicate bot(s) in VC '{vc.channel.name}' "
                    f"(Active in VC: {[b[0] for b in all_bots]}). "
                    f"Yielding to primary Bot #{primary_idx}. Auto-disconnecting self..."
                )
                await self.disconnect_vc(guild_obj)
            else:
                logger.info(
                    f"✨ [DelayedDuplicateGuard] Bot #{self.bot_index} confirmed as primary in VC '{vc.channel.name}'. "
                    f"Duplicate peers: {[b[0] for b in all_bots if b[0] != primary_idx]}"
                )
                # プライマリ号機側からも、もしVoiceClient未接続なのにMemberとして残存している余剰Botがあれば安全にクリーンアップ
                for extra_idx, extra_bot in all_bots:
                    if extra_idx != primary_idx:
                        extra_cog = extra_bot.get_cog("VCHandlerCog")
                        if extra_cog:
                            extra_g = extra_bot.get_guild(guild_obj.id)
                            if extra_g and extra_g.voice_client:
                                safe_create_task(
                                    extra_cog.disconnect_vc(extra_g),
                                    name=f"force_disconnect_dup_bot{extra_idx}_{guild_obj.id}"
                                )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.warning(f"[Bot #{self.bot_index}] Delayed duplicate guard error: {e}")

    async def _auto_leave_watchdog_loop(self) -> None:
        """
        無人VC Watchdog & 重複Bot自動調停 (Deduplication Reconcile):
        1. 同一VCへの自プール複数Bot接続を検知した場合、発話中号機を保護し余剰Botを安全切断。
        2. 無人VCに居座った場合の自動退出セーフティネット。
        """
        await self.bot.wait_until_ready()
        logger.info(f"🐕 [Bot #{self.bot_index}] Auto-leave watchdog started (interval={self.AUTO_LEAVE_CHECK_INTERVAL:.0f}s, grace={self.AUTO_LEAVE_GRACE_SECONDS:.0f}s)")
        while not self.bot.is_closed():
            try:
                await asyncio.sleep(self.AUTO_LEAVE_CHECK_INTERVAL)
                now = time.time()
                for guild in list(self.bot.guilds):
                    vc = guild.voice_client
                    me = getattr(guild, "me", None) or (
                        guild.get_member(self.bot.user.id)
                        if getattr(self, "bot", None) and getattr(self.bot, "user", None) and hasattr(guild, "get_member")
                        else None
                    )
                    ghost_ch = (
                        getattr(getattr(me, "voice", None), "channel", None)
                        if (vc is None or getattr(vc, "channel", None) is None)
                        else None
                    )
                    if (vc is None or vc.channel is None) and ghost_ch is None:
                        continue

                    state = self.get_guild_state(guild.id)

                    if vc is None or vc.channel is None:
                        # VoiceClient が消失しているのに Discord 側では VC 滞在中のゴースト状態
                        live_ghost_ch = self._resolve_live_channel(guild, ghost_ch)
                        ghost_ch_id = getattr(live_ghost_ch, "id", None)
                        if self.bot_pool and ghost_ch_id is not None and self.bot_pool.is_vc_connecting(guild.id, ghost_ch_id):
                            continue
                        if self._count_humans(live_ghost_ch) > 0:
                            state.empty_since = 0.0
                            continue
                        if state.empty_since == 0.0:
                            state.empty_since = now
                            continue
                        if now - state.empty_since >= self.AUTO_LEAVE_GRACE_SECONDS:
                            logger.warning(
                                f"🧹 [Bot #{self.bot_index}] Auto-leave watchdog: ghost VC '{getattr(live_ghost_ch, 'name', ghost_ch_id)}' "
                                f"in '{guild.name}' has had no human members for {now - state.empty_since:.0f}s. Disconnecting..."
                            )
                            state.empty_since = 0.0
                            await self.disconnect_vc(guild)
                        continue

                    live_vc_ch = self._resolve_live_channel(guild, vc.channel, vc=vc)

                    # 重複Bot自動調停 (Deduplication Reconcile)
                    if self.bot_pool:
                        all_bots = self.bot_pool.find_all_bots_in_vc(guild.id, live_vc_ch.id)
                        if len(all_bots) > 1:
                            primary_idx, primary_bot = self._select_primary_bot_in_vc(all_bots, guild.id)
                            if self.bot_index != primary_idx:
                                logger.warning(
                                    f"🚨 [Deduplication Reconcile] Multiple bots detected in VC '{live_vc_ch.name}' "
                                    f"(Active: {[b[0] for b in all_bots]}). "
                                    f"Bot #{self.bot_index} yielding to primary Bot #{primary_idx}. Auto-disconnecting..."
                                )
                                # キューのアイテムをプライマリBotへ引き継ぎ
                                target_cog = primary_bot.get_cog("VCHandlerCog")
                                if target_cog:
                                    target_state = target_cog.get_guild_state(guild.id)
                                    while not state.queue.empty():
                                        try:
                                            item = state.queue.get_nowait()
                                            await target_state.queue.put(item)
                                        except Exception:
                                            break
                                await self.disconnect_vc(guild)
                                continue

                    if self._count_humans(live_vc_ch) > 0:
                        state.empty_since = 0.0
                        continue
                    if state.empty_since == 0.0:
                        state.empty_since = now
                        continue
                    if now - state.empty_since >= self.AUTO_LEAVE_GRACE_SECONDS:
                        logger.warning(
                            f"🧹 [Bot #{self.bot_index}] Auto-leave watchdog: VC '{live_vc_ch.name}' in '{guild.name}' "
                            f"has had no human members for {now - state.empty_since:.0f}s. Disconnecting..."
                        )
                        state.empty_since = 0.0
                        await self.disconnect_vc(guild)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(f"[Bot #{self.bot_index}] Auto-leave watchdog error: {e}")

    def get_guild_state(self, guild_id: int) -> GuildVCState:
        if guild_id not in self.guild_states:
            self.guild_states[guild_id] = GuildVCState(guild_id)
        return self.guild_states[guild_id]

    # --- VC接続/切断のコアメソッド ---

    async def connect_vc(self, channel: discord.VoiceChannel, text_channel: discord.TextChannel) -> discord.VoiceClient:
        guild_id = channel.guild.id
        state = self.get_guild_state(guild_id)
        state.bound_text_channel_id = text_channel.id

        vc_lock = self.bot_pool.get_vc_lock(guild_id, channel.id) if self.bot_pool else asyncio.Lock()
        async with vc_lock:
            channel = self._resolve_live_channel(channel.guild, channel) or channel
            vc = channel.guild.voice_client

            # すでに接続中の場合
            if vc is not None and vc.is_connected():
                if vc.channel.id != channel.id:
                    try:
                        await vc.move_to(channel)
                    except Exception as e:
                        logger.warning(f"[Bot #{self.bot_index}] Failed to move VC: {e}. Reconnecting...")
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            pass
                        vc = None
                else:
                    self._resolve_live_channel(channel.guild, channel, vc=vc)
                    if self._count_humans(channel) == 0:
                        logger.info(
                            f"[Bot #{self.bot_index}] VC '{channel.name}' has no human members on reuse check. Disconnecting..."
                        )
                        await self.disconnect_vc(channel.guild)
                        raise VCConnectAborted(f"connect to '{channel.name}' aborted (empty channel)")
                    return vc

            # 新規または再接続が必要な場合 (リトライループ付き)
            if vc is None or not vc.is_connected():
                # 0. 自プール内重複接続ガード (同一VCに別号機が既に接続中または接続中なら接続を即座に拒否)
                if self.bot_pool:
                    existing = self.bot_pool.find_connected_or_connecting_bot_in_vc(guild_id, channel.id)
                    if existing and existing[0] != self.bot_index:
                        logger.warning(
                            f"[Bot #{self.bot_index}] Aborting connect to '{channel.name}' in '{channel.guild.name}': "
                            f"Bot #{existing[0]} is already connected or in-flight connecting."
                        )
                        raise VCConnectAborted(f"Bot #{existing[0]} is already in VC '{channel.name}'")

                    # インフライト予約 (他号機および同一号機並列の割り込みを原子的に遮断)
                    reserved = await self.bot_pool.reserve_vc_connection(guild_id, channel.id, self.bot_index)
                    if not reserved:
                        existing = self.bot_pool.find_connected_or_connecting_bot_in_vc(guild_id, channel.id)
                        ext_idx = existing[0] if existing else "unknown"
                        raise VCConnectAborted(f"VC '{channel.name}' is already reserved/connected by Bot #{ext_idx}")

                try:
                    # 他ギルドでのVC接続競合ガード (他サーバーで通話中のBotを誤って多重接続させない)
                    for other_vc in getattr(self.bot, "voice_clients", []):
                        if other_vc and other_vc.channel and other_vc.channel.guild.id != guild_id and other_vc.is_connected():
                            logger.warning(
                                f"[Bot #{self.bot_index}] Cannot connect to '{channel.name}' in '{channel.guild.name}': "
                                f"Already connected to '{other_vc.channel.name}' in '{other_vc.channel.guild.name}'."
                            )
                            raise VCConnectAborted(f"Bot #{self.bot_index} is busy in '{other_vc.channel.guild.name}'")

                    max_retries = 3
                    last_err = None
                    start_epoch = state.connect_epoch
                    for attempt in range(1, max_retries + 1):
                        if state.connect_epoch != start_epoch:
                            raise VCConnectAborted(f"connect to '{channel.name}' aborted (concurrent disconnect_vc)")
                        # Gateway 再確立を跨いだリトライでも常に最新の Guild / VoiceChannel を参照する
                        channel = self._resolve_live_channel(channel.guild, channel) or channel
                        # 試行前ガード: VCが無人化した場合は後追い接続しない (人間がいる場合は接続継続)
                        if self._count_humans(channel) == 0:
                            logger.info(
                                f"[Bot #{self.bot_index}] Aborting connect to '{channel.name}' before attempt {attempt}: no human members."
                            )
                            raise VCConnectAborted(f"connect to '{channel.name}' aborted (empty)")
                        try:
                            # 既存の接続状況を確認 (すでに目的VCに正常接続完了していれば破壊せず採用)
                            old_vc = channel.guild.voice_client
                            if old_vc is not None:
                                if old_vc.is_connected() and old_vc.channel and old_vc.channel.id == channel.id:
                                    _ensure_dave_session_ready(old_vc)
                                    vc = old_vc
                                    break
                                # もし discord.py 内部の自動再接続タスク (_runner / _connector) が同一VCに対して稼働中なら、
                                # まず少し待って内部再接続の完了を見届け、完了すれば二重接続せずにそのまま採用する
                                old_conn = getattr(old_vc, "_connection", None)
                                old_runner = getattr(old_conn, "_runner", None) if old_conn else None
                                if (
                                    old_vc.channel
                                    and old_vc.channel.id == channel.id
                                    and old_runner is not None
                                    and not old_runner.done()
                                ):
                                    for _ in range(15):
                                        await asyncio.sleep(0.2)
                                        if old_vc.is_connected():
                                            break
                                    if old_vc.is_connected():
                                        _ensure_dave_session_ready(old_vc)
                                        vc = old_vc
                                        break
                                try:
                                    # ゾンビ再接続タスク (_runner / _connector) が裏で残存するのを確実に防止
                                    if old_conn is not None:
                                        for task_attr in ("_connector", "_runner"):
                                            t_obj = getattr(old_conn, task_attr, None)
                                            if t_obj is not None and not t_obj.done():
                                                t_obj.cancel()
                                            setattr(old_conn, task_attr, None)
                                    await old_vc.disconnect(force=True)
                                    await asyncio.sleep(0.3)
                                except Exception:
                                    pass

                            use_self_deaf = True
                            try:
                                from src.stt.manager import STTManager
                                stt_mgr_chk = STTManager.get_instance()
                                if stt_mgr_chk and stt_mgr_chk.is_active(guild_id, bot_index=self.bot_index):
                                    use_self_deaf = False
                            except Exception:
                                pass
                            vc = await channel.connect(timeout=20.0, reconnect=True, self_deaf=use_self_deaf)
                            _ensure_dave_session_ready(vc)
                            break
                        except VCConnectAborted:
                            raise
                        except Exception as e:
                            last_err = e
                            logger.warning(
                                f"[Bot #{self.bot_index}] Voice connect attempt {attempt}/{max_retries} failed for '{channel.name}': {e}"
                            )
                            if attempt < max_retries:
                                await asyncio.sleep(1.0 * attempt)
                            else:
                                logger.error(
                                    f"[Bot #{self.bot_index}] All {max_retries} voice connect attempts failed for '{channel.name}' in '{channel.guild.name}': {e}"
                                )
                                raise last_err
                finally:
                    # ハンドシェイク完了/失敗に伴いインフライト予約を解放 (is_connected() が有効になるか失敗確定)
                    if self.bot_pool:
                        self.bot_pool.release_vc_reservation(guild_id, channel.id, self.bot_index)

                # ハンドシェイク中にも Gateway 再接続や切断要求が起き得るため最新状態・世代を検証
                if state.connect_epoch != start_epoch:
                    if vc is not None:
                        try:
                            await vc.disconnect(force=True)
                        except Exception:
                            pass
                    raise VCConnectAborted(f"connect to '{channel.name}' aborted after handshake (concurrent disconnect_vc)")
                channel = self._resolve_live_channel(channel.guild, channel, vc=vc) or channel
                # 接続完了後ガード: VCが無人化した場合は退出（人間がいる場合は絶対に切断しない）
                if self._count_humans(channel) == 0:
                    logger.info(
                        f"[Bot #{self.bot_index}] VC '{channel.name}' became empty during handshake. Leaving immediately."
                    )
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass
                    raise VCConnectAborted(f"connect to '{channel.name}' aborted (empty channel)")

        state.empty_since = 0.0
        state.last_connected_at = time.time()
        # 無人VC Watchdog を起動 (未起動 or 終了済みの場合のみ)
        if self._auto_leave_task is None or self._auto_leave_task.done():
            self._auto_leave_task = safe_create_task(
                self._auto_leave_watchdog_loop(),
                name=f"auto_leave_watchdog_bot{self.bot_index}"
            )

        # データベースに接続セッションを保存 (再起動時の自動復旧用・マルチBot対応)
        await self.db.save_active_vc(guild_id, channel.id, text_channel.id, bot_index=self.bot_index)

        # 既存VCメンバーの同意済みマイボイス収集を接続時に同期 (N1)
        safe_create_task(
            self.sync_voice_clone_collection(channel.guild),
            name=f"vc_clone_sync_{guild_id}"
        )

        # 再生ループタスクが起動していなければ開始
        if state.play_task is None or state.play_task.done():
            state.play_task = safe_create_task(
                self._playback_loop(channel.guild, state),
                name=f"playback_loop_{channel.guild.id}"
            )

        # 再起動前の退避キューがあれば復元投入
        await self.restore_pending_queue(guild_id, state)

        # 先行プリウォーム: 接続先VCにいる非Bot参加者全員の設定を走査して必要なローカルエンジンを先行起動
        if hasattr(self.tts_manager, "resource_manager") and self.tts_manager.resource_manager:
            human_ids = [m.id for m in channel.members if not m.bot]
            if human_ids:
                safe_create_task(
                    self.tts_manager.resource_manager.prewarm_for_users(guild_id, human_ids),
                    name=f"prewarm_{guild_id}"
                )
        safe_create_task(
            self._prewarm_voice_clones(guild_id, [m.id for m in channel.members if not m.bot]),
            name=f"vc_clone_prewarm_{guild_id}"
        )
        # ニックネームを {VC名} TTS に同期 (確実な即時反映)
        try:
            await self.sync_nickname(channel.guild)
        except Exception as e:
            logger.warning(f"[Bot #{self.bot_index}] Error syncing nickname on connect_vc: {e}")

        # 重複接続防止の遅延ガードタスクを発火 (接続4秒後に同一VC内の自プールBot重複を検査し、重複していれば号機の大きい方が自動退出)
        safe_create_task(
            self._delayed_duplicate_vc_guard(channel.guild, channel.id),
            name=f"delayed_dup_guard_{guild_id}_{channel.id}_bot{self.bot_index}"
        )

        return vc

    async def drain_and_save_all(self, wait_playback_timeout: float = 6.0) -> None:
        """シャットダウン時に再生中の音声を少し待ち、全未再生キューをDBに永続化 (Graceful Drain)"""
        start_t = time.time()
        # 再生中のVCがあれば最大 wait_playback_timeout 秒待機
        while time.time() - start_t < wait_playback_timeout:
            has_playing = False
            for guild in self.bot.guilds:
                vc = guild.voice_client
                if vc and vc.is_playing():
                    has_playing = True
                    break
            if not has_playing:
                break
            await asyncio.sleep(0.2)

        await self.save_all_pending_queues()

    async def save_all_pending_queues(self) -> None:
        """シャットダウン時に全ギルドの未再生キューをDBに永続化"""
        for guild_id, state in self.guild_states.items():
            items = state.get_all_items()
            if items:
                items_json = [json.dumps(it.to_dict(), ensure_ascii=False) for it in items]
                try:
                    await self.db.save_pending_queue(guild_id, self.bot_index, items_json)
                    logger.info(f"Preserved {len(items)} pending queue items for guild {guild_id} (Bot #{self.bot_index})")
                except Exception as e:
                    logger.error(f"Failed to save pending queue for guild {guild_id}: {e}")

    async def restore_pending_queue(self, guild_id: int, state: GuildVCState) -> int:
        """ギルドの退避されたキューアイテムを復元投入"""
        try:
            items_json = await self.db.restore_and_clear_pending_queue(guild_id, self.bot_index)
            if items_json:
                restored_count = 0
                for it_json in items_json:
                    try:
                        data = json.loads(it_json)
                        item = QueueItem.from_dict(data)
                        if is_clone_speaker_id(item.speaker_id):
                            item.speaker_id = self.config.default_speaker
                            item.pre_synthesized_audio_path = None
                            item.clone_profile_epoch = None
                        item.synth_task = safe_create_task(
                            self._prefetch_audio(item),
                            name=f"prefetch_{item.user_id}_{int(time.time()*1000)}"
                        )
                        await state.enqueue_bounded(item)
                        restored_count += 1
                    except Exception as e:
                        logger.warning(f"Failed to parse restored queue item: {e}")
                if restored_count > 0:
                    logger.info(f"✨ Restored {restored_count} preserved queue items for guild {guild_id} (Bot #{self.bot_index})")
                return restored_count
        except Exception as e:
            logger.error(f"Failed to restore pending queue for guild {guild_id}: {e}")
        return 0

    async def disconnect_vc(self, guild: discord.Guild) -> None:
        state = self.get_guild_state(guild.id)
        # 進行中の connect_vc リトライを無効化 (後追い接続による無人VC取り残し防止)
        state.connect_epoch += 1
        state.empty_since = 0.0
        state.clear()
        state.pan_positions.clear()
        state.bound_text_channel_id = None

        # データベースから接続セッションを削除 (この号機のみ)
        await self.db.remove_active_vc(guild.id, bot_index=self.bot_index)

        # ボイスクローン軽量収集セッションがあれば停止・クリーンアップ
        await self.stop_voice_clone_collection(guild.id)

        # この Bot 上で稼働中の STT セッションがあればクリーンアップ
        try:
            from src.stt.manager import STTManager
            stt_mgr = STTManager.get_instance()
            if stt_mgr and stt_mgr.is_active(guild.id, bot_index=self.bot_index):
                rec, _ = stt_mgr.get_session_pair(guild.id, bot_index=self.bot_index)
                if rec and getattr(rec.vc, "client", None) in (self.bot, None):
                    await stt_mgr.stop_stt(guild.id, clear_persisted=True, bot_index=self.bot_index)
        except Exception as stt_err:
            logger.debug(f"[Bot #{self.bot_index}] Error stopping STT on disconnect_vc: {stt_err}")

        vc = guild.voice_client
        if vc is not None:
            if vc.is_playing():
                try:
                    vc.stop()
                except Exception:
                    pass
            try:
                await vc.disconnect(force=True)
            except Exception as e:
                logger.warning(f"[Bot #{self.bot_index}] Exception while disconnecting VC in '{guild.name}': {e}")
            logger.info(f"[Bot #{self.bot_index}] Disconnected from VC in '{guild.name}'")
        else:
            # VoiceClient が未保持のまま Discord Gateway 上のボイスステートだけ残っているゴースト状態の切断
            me = getattr(guild, "me", None) or (
                guild.get_member(self.bot.user.id)
                if getattr(self, "bot", None) and getattr(self.bot, "user", None) and hasattr(guild, "get_member")
                else None
            )
            if getattr(getattr(me, "voice", None), "channel", None) is not None and hasattr(guild, "change_voice_state"):
                try:
                    await guild.change_voice_state(channel=None)
                    logger.info(f"[Bot #{self.bot_index}] Cleared ghost voice state in '{guild.name}'")
                except Exception as e:
                    logger.warning(f"[Bot #{self.bot_index}] Exception while clearing ghost VC in '{guild.name}': {e}")
        # ニックネームを TTS #X にリセット (確実な即時反映)
        try:
            await self.sync_nickname(guild)
        except Exception as e:
            logger.warning(f"[Bot #{self.bot_index}] Error syncing nickname on disconnect_vc: {e}")

    async def restore_active_vcs(self) -> None:
        """再起動時に以前接続していたVCセッションへ自動再接続 (担当号機のセッションのみ)"""
        try:
            sessions = await self.db.get_all_active_vcs()
            if not sessions:
                return

            my_sessions = [s for s in sessions if s.get("bot_index", 1) == self.bot_index]
            if not my_sessions:
                return

            logger.info(f"[Bot #{self.bot_index}] Found {len(my_sessions)} saved VC session(s). Restoring...")
            for session in my_sessions:
                guild_id = session["guild_id"]
                vc_id = session["voice_channel_id"]
                text_id = session["text_channel_id"]

                guild = self.bot.get_guild(guild_id)
                if not guild:
                    continue

                vc_channel = guild.get_channel(vc_id)
                text_channel = guild.get_channel(text_id)

                if isinstance(vc_channel, discord.VoiceChannel) and isinstance(text_channel, discord.TextChannel):
                    # 既に別号機が接続済みまたは復元中ならスキップして重複レコードをDBから掃除
                    if self.bot_pool:
                        existing = self.bot_pool.find_connected_or_connecting_bot_in_vc(guild_id, vc_id)
                        if existing and existing[0] != self.bot_index:
                            logger.warning(
                                f"[Bot #{self.bot_index}] Skipping restore for VC '{vc_channel.name}' in '{guild.name}': "
                                f"Bot #{existing[0]} is already connected or in-flight restoring."
                            )
                            await self.db.remove_active_vc(guild_id, bot_index=self.bot_index)
                            continue

                    # 人間が誰もいなければ復旧せずセッションを削除
                    human_members = [m for m in vc_channel.members if not m.bot]
                    if len(human_members) > 0:
                        logger.info(f"[Bot #{self.bot_index}] Restoring VC in '{guild.name}' (VC: {vc_channel.name}, Text: #{text_channel.name})...")
                        try:
                            await self.connect_vc(vc_channel, text_channel)
                        except VCConnectAborted as e:
                            logger.info(f"[Bot #{self.bot_index}] Restore aborted for VC '{vc_channel.name}': {e}")
                            await self.db.remove_active_vc(guild_id, bot_index=self.bot_index)
                    else:
                        logger.info(f"[Bot #{self.bot_index}] No human members left in saved VC '{vc_channel.name}' of '{guild.name}'. Discarding.")
                        await self.db.remove_active_vc(guild_id, bot_index=self.bot_index)
                else:
                    await self.db.remove_active_vc(guild_id, bot_index=self.bot_index)

            # 再起動前に稼働していた STT (早耳 Live) セッションがあれば VC 復元後に自動再開
            try:
                from src.stt.manager import STTManager
                stt_mgr = STTManager.get_instance()
                if not stt_mgr:
                    primary_bot = self.bot_pool.bots.get(1, self.bot) if self.bot_pool else self.bot
                    stt_mgr = STTManager(primary_bot, self.db, self.config)
                await stt_mgr.restore_persisted_sessions_for_bot(self.bot, self.bot_index)
            except Exception as stt_err:
                logger.warning(f"[Bot #{self.bot_index}] Error restoring persisted STT sessions: {stt_err}")
        except Exception as e:
            logger.error(f"[Bot #{self.bot_index}] Error restoring active VC sessions: {e}")

    # --- バックグラウンド先行合成 (非同期プリフェッチ) ---

    async def _share_chunks_for_prefetch(self, item: QueueItem) -> None:
        """シングルフライト有効時、キュー投入時点の分割結果を先行合成と再生側で共有する (分割の揺れによるキャッシュミス防止)"""
        if getattr(self.config, "chunk_singleflight", "off") != "on":
            return
        try:
            voice_cfg = self.tts_manager._get_voice_config(item.speaker_id, user_id=item.user_id)
            item.chunks = await TextCleaner.split_into_chunks_async(
                item.text,
                author_prefix=item.author_prefix,
                engine=voice_cfg.provider if voice_cfg else None,
                speaker_id=item.speaker_id,
                precompute_local_kanji=item.local_tts_kanji_reading,
            ) or None
        except Exception as e:
            logger.debug(f"Failed to pre-split chunks for prefetch: {e}")

    async def _prefetch_chunks(self, item: QueueItem, speculative_timeout: Optional[float] = None):
        """
        キュー待機時間中に、後続のストリーミング再生（_stream_play_item）で
        必要となる全チャンクを先行してバックグラウンド合成し、パーツキャッシュ（L1/L2）を温める。
        これにより、自分の再生順が回ってきた瞬間に 0ms キャッシュヒットで即座に音が鳴る。
        """
        sem = self.get_guild_state(item.guild_id).prefetch_sem if item.guild_id else None
        if sem is not None:
            async with sem:
                await self._prefetch_chunks_impl(item, speculative_timeout=speculative_timeout)
        else:
            await self._prefetch_chunks_impl(item, speculative_timeout=speculative_timeout)

    async def _prefetch_chunks_impl(self, item: QueueItem, speculative_timeout: Optional[float] = None):
        try:
            engine_name = None
            try:
                if hasattr(self, "tts_manager") and self.tts_manager:
                    voice_cfg = self.tts_manager._get_voice_config(item.speaker_id, user_id=item.user_id)
                    if voice_cfg:
                        engine_name = voice_cfg.provider
            except Exception:
                pass

            chunks = item.chunks or await TextCleaner.split_into_chunks_async(
                item.text,
                author_prefix=item.author_prefix,
                engine=engine_name,
                speaker_id=item.speaker_id,
                precompute_local_kanji=item.local_tts_kanji_reading,
            )
            if not chunks:
                return
            # シングルフライト有効時: 先行合成はローカルのキャッシュ温めに限定 (投機・クラウド退避しない)。
            # 再生の番が来たら再生側が実行中の合成に合流し、再生タイムライン基準で投機を判断する
            local_only = getattr(self.config, "chunk_singleflight", "off") == "on"

            body_indices = [
                i for i, ch in enumerate(chunks)
                if not getattr(ch, "is_beep", False)
                and not getattr(ch, "is_name_prefix", False)
                and ch.text.strip()
            ]
            longest_idx = max(body_indices, key=lambda i: len(chunks[i].text)) if body_indices else -1

            async def _synth_one(idx: int, ch):
                if getattr(ch, "is_beep", False):
                    return
                is_long = (idx == longest_idx)
                try:
                    await self.tts_manager.get_chunk_audio(
                        text=ch.text,
                        speaker_id=item.speaker_id,
                        pitch=item.pitch,
                        speed=item.speed,
                        user_id=item.user_id,
                        is_longest_chunk=is_long,
                        speculative_timeout=speculative_timeout,
                        local_only=local_only,
                        local_tts_kanji_reading=item.local_tts_kanji_reading,
                        guild_id=item.guild_id,
                        pre_resolved_local_text=getattr(ch, "local_text", None),
                    )
                except Exception as e:
                    logger.debug(f"Prefetch chunk failed for '{ch.text[:15]}...': {e}")

            # 全チャンクを並行先行合成
            await asyncio.gather(*[_synth_one(i, ch) for i, ch in enumerate(chunks)], return_exceptions=True)
        except Exception as e:
            logger.debug(f"Prefetch chunks task encountered error: {e}")

    async def _add_reaction_safe(self, message: discord.Message, emoji_char: str) -> None:
        """メッセージに安全にリアクションを付与（権限不足やメッセージ削除済みエラーを吸収）"""
        try:
            await message.add_reaction(emoji_char)
        except Exception as e:
            logger.debug(f"Failed to add reaction '{emoji_char}' to message {message.id}: {e}")

    async def _prefetch_audio(self, item: QueueItem):
        """メッセージがキューに入った瞬間にバックグラウンドでTTS合成を開始し、推論時間を再生と並行して隠蔽 (フォールバック用)"""
        t_start = time.time()
        audio_path, meta = await get_audio_with_meta(
            self.tts_manager,
            user_id=item.user_id,
            speaker_id=item.speaker_id,
            pitch=item.pitch,
            speed=item.speed,
            text=item.text,
            author_prefix=item.author_prefix,
            local_tts_kanji_reading=item.local_tts_kanji_reading,
            guild_id=item.guild_id,
        )
        t_end = time.time()
        return audio_path, t_start, t_end, meta

    def _notify_user_speech(self) -> None:
        """ユーザー発言を検知した際に、知能的プリキャッシュサービスへ通知して即座に待機させる"""
        try:
            if hasattr(self.bot, "prewarm_service") and self.bot.prewarm_service:
                self.bot.prewarm_service.record_user_speech()
            elif self.bot_pool and hasattr(self.bot_pool, "get_main_bot"):
                main_bot = self.bot_pool.get_main_bot()
                if main_bot and hasattr(main_bot, "prewarm_service") and main_bot.prewarm_service:
                    main_bot.prewarm_service.record_user_speech()
        except Exception:
            pass

    def _notify_user_speech_done(self) -> None:
        """ユーザー発言の再生が完了した際に、知能的プリキャッシュサービスへ通知"""
        try:
            if hasattr(self.bot, "prewarm_service") and self.bot.prewarm_service:
                self.bot.prewarm_service.notify_user_speech_done()
            elif self.bot_pool and hasattr(self.bot_pool, "get_main_bot"):
                main_bot = self.bot_pool.get_main_bot()
                if main_bot and hasattr(main_bot, "prewarm_service") and main_bot.prewarm_service:
                    main_bot.prewarm_service.notify_user_speech_done()
        except Exception:
            pass

    # --- 低遅延再生ループ ---

    async def _playback_loop(self, guild: discord.Guild, state: GuildVCState) -> None:
        """ギルド専用のキュー再生ワーカー"""
        logger.debug(f"Starting playback loop for guild {guild.id}")
        try:
            while True:
                item = await state.queue.get()
                t_dequeued = time.time()
                state.current_item = item
                state.is_playing = True

                vc: Optional[discord.VoiceClient] = guild.voice_client
                if vc is None or not vc.is_connected():
                    # ネットワーク揺れや Discord の再接続処理中の可能性があるため、短時間リトライ
                    reconnected = False
                    for retry_idx in range(10):
                        await asyncio.sleep(1.0)
                        vc = guild.voice_client
                        if vc is not None and vc.is_connected():
                            reconnected = True
                            logger.info(f"Voice client reconnected in guild {guild.id} (retry {retry_idx + 1}/10). Resuming playback.")
                            break
                    if not reconnected:
                        logger.warning(f"Voice client permanently disconnected in guild {guild.id}, restoring item to queue and terminating playback loop.")
                        state.queue.task_done()
                        state.push_front(item)
                        state.current_item = None
                        state.is_playing = False
                        break

                try:
                    # 取り出し直後や再接続待ちの間に本人がキャンセルした投稿は再生しない
                    if state.is_cancelled(item):
                        continue
                    # 1. 超低遅延ストリーミングパイプライン再生の実行 (事前合成済みボイスクローンは直接FFmpeg再生へ進む)
                    stream_ok = False
                    if not (item.pre_synthesized_audio_path and is_clone_speaker_id(item.speaker_id)):
                        try:
                            stream_ok = await self._stream_play_item(guild, state, vc, item, t_dequeued)
                        except Exception as s_err:
                            logger.warning(f"Streaming playback failed in guild {guild.id} ({s_err}). Falling back to file playback.")
                            stream_ok = False

                    # ストリーミング成功時は未完了の先行合成タスクがあればキャンセルしてGPUリソースを即時解放
                    if stream_ok and item.synth_task and not item.synth_task.done():
                        item.synth_task.cancel()

                    # 2. ストリーミングで未再生の場合のフォールバック (従来の一括ファイル再生)
                    if not stream_ok:
                        if state.is_cancelled(item):
                            continue
                        if item.synth_task and not item.synth_task.done():
                            try:
                                await asyncio.shield(item.synth_task)
                            except Exception:
                                pass

                        # 事前合成済みボイスクローン音声の FFmpeg 起動直前認可検証 (3時点検証 #3: 本人・共有対応)
                        if item.pre_synthesized_audio_path and is_clone_speaker_id(item.speaker_id):
                            grant_ok = await authorize_clone_use(
                                self.db,
                                item.speaker_id,
                                item.user_id,
                                guild_id=guild.id,
                                expected_epoch=item.clone_profile_epoch,
                                expected_share_epoch=item.clone_share_epoch,
                            )
                            if grant_ok is None:
                                logger.info(
                                    f"[VoiceClone] Skipping playback for revoked/stale clone item "
                                    f"(guild={guild.id}, user={item.user_id}, epoch={item.clone_profile_epoch}, share_epoch={item.clone_share_epoch})"
                                )
                                continue
                            audio_path = item.pre_synthesized_audio_path
                            t_synth_end = t_dequeued
                            t_synth_start = t_synth_end - item.clone_synth_ms / 1000.0
                            meta = item.clone_meta or {"worker": "VoiceClone", "provider": CLONE_PROVIDER}
                        else:
                            t_synth_start = time.time()
                            audio_path, meta = await get_audio_with_meta(
                                self.tts_manager,
                                user_id=item.user_id,
                                speaker_id=item.speaker_id,
                                pitch=item.pitch,
                                speed=item.speed,
                                text=item.text,
                                author_prefix=item.author_prefix,
                                local_tts_kanji_reading=item.local_tts_kanji_reading,
                                guild_id=guild.id,
                            )
                            t_synth_end = time.time()

                        if state.is_cancelled(item):
                            continue
                        finished_ev = state.play_finished_event = asyncio.Event()
                        def after_playing(error, finished_ev=finished_ev):
                            if error:
                                logger.error(f"Fallback playback error in guild {guild.id}: {error}")
                            self.bot.loop.call_soon_threadsafe(finished_ev.set)

                        audio_source = discord.FFmpegPCMAudio(
                            str(audio_path),
                            before_options="-probesize 32 -analyzeduration 0 -threads 1",
                            options="-vn"
                        )
                        vol = max(0.0, min(float(item.volume), 2.0))
                        audio_source = discord.PCMVolumeTransformer(audio_source, volume=vol)
                        if item.pan:
                            audio_source = PanAudioSource(audio_source, item.pan)

                        _ensure_dave_session_ready(vc)
                        vc.play(audio_source, after=after_playing)
                        t_play_start = time.time()
                        state.deduplicator.record_played(item.text)

                        # レイテンシ計測ログの記録
                        try:
                            voice_cfg = self.config.voices.get(item.speaker_id)
                            spk_name = voice_cfg.name if voice_cfg else (item.clone_speaker_name or item.speaker_id)
                            clone_timing: Dict[str, Any] = {}
                            # この発言の番が来た時刻。クローンは合成後にキューへ入るため、合成待ちを順番待ちに含めない
                            t_turn = t_dequeued
                            if item.pre_synthesized_audio_path and is_clone_speaker_id(item.speaker_id):
                                t_turn = min(t_dequeued, max(item.queued_at or t_dequeued, state.last_finished_at))
                                clone_timing = await asyncio.to_thread(
                                    _clone_latency_fields, item, meta, t_turn, t_dequeued
                                )
                            t_recv = getattr(item, "received_at", t_dequeued)
                            latency_tracker.record(
                                user_name=item.user_name,
                                text=TextCleaner.display_text(item.text),
                                speaker_name=spk_name,
                                provider=meta.get("provider", "unknown"),
                                worker_label=meta.get("worker", "unknown"),
                                t_discord_created=getattr(item, "discord_created_at", 0.0),
                                t_received=t_recv,
                                t_queued=getattr(item, "queued_at", 0.0),
                                t_dequeued=t_turn,
                                t_synth_start=t_synth_start,
                                t_synth_end=t_synth_end,
                                t_play_start=t_play_start,
                                is_cached=meta.get("is_cached", False),
                                is_fallback=meta.get("is_fallback", False) or item.clone_failed,
                                turn_ttfs_ms=max(0.0, (t_play_start - t_turn) * 1000.0),
                                e2e_ttfs_ms=max(0.0, (t_play_start - t_recv) * 1000.0),
                                incident_context={
                                    "guild_id": guild.id,
                                    "guild_name": guild.name,
                                    "speaker_id": item.speaker_id,
                                    "expected_provider": _expected_provider(item, voice_cfg),
                                    "clone_failed_ms": item.clone_synth_ms if item.clone_failed else 0.0,
                                    "full_text": TextCleaner.display_text(item.text),
                                },
                                **clone_timing,
                            )
                        except Exception as lat_err:
                            logger.warning(f"Failed to record fallback playback latency: {lat_err}")

                        await finished_ev.wait()

                except asyncio.CancelledError:
                    raise
                except NothingToSpeakError as e:
                    logger.debug(f"Skipping message with nothing to speak in guild {guild.id}: {e}")
                except Exception as e:
                    logger.error(f"Error synthesizing/playing audio in guild {guild.id}: {e}")
                finally:
                    state.is_playing = False
                    state.current_item = None
                    state.last_finished_at = time.time()
                    state.queue.task_done()
                    self._notify_user_speech_done()

        except asyncio.CancelledError:
            logger.debug(f"Playback loop cancelled for guild {guild.id}")
        except Exception as e:
            logger.exception(f"Unexpected fatal error in playback loop for guild {guild.id}: {e}")
        finally:
            state.is_playing = False

    async def _stream_play_item(
        self,
        guild: discord.Guild,
        state: GuildVCState,
        vc: discord.VoiceClient,
        item: QueueItem,
        t_dequeued: float
    ) -> bool:
        """
        超低遅延ストリーミングパイプライン再生 (名前先行再生 ＆ チャンク逐次供給)
        1. StreamingAudioSource を初期化
        2. 発言者名プレフィックスがあれば、キャッシュ/推論して即時 feed
        3. vc.play(stream_source) を即座に開始 (TTFS: 0〜50ms)
        4. 本文を MeCab/句読点でチャンク分割
        5. 先行再生の裏で本文チャンクを並行合成し、順次 stream_source に feed
        6. 全チャンク投入完了時に stream_source.finish()
        7. 再生完了待ち & 次世代レイテンシメトリクスを tracker に記録
        """
        vol = max(0.0, min(float(item.volume), 2.0))
        stream_source = StreamingAudioSource()
        volume_transformer = discord.PCMVolumeTransformer(stream_source, volume=vol)

        chunks_meta = []
        t_play_start = 0.0
        total_audio_duration = 0.0
        min_buffer_remaining_ms = float('inf')
        preroll_wait_ms = 0.0

        # 発話ごとに新しいイベントを使う (前の再生の終了通知が遅れて届いても、この発話を終わらせない)
        finished_ev = state.play_finished_event = asyncio.Event()
        abort_ev = getattr(state, "abort_current_event", None)
        if abort_ev is not None:
            abort_ev.clear()
        else:
            abort_ev = asyncio.Event()
        def after_playing(error):
            if error:
                logger.error(f"Streaming playback error in guild {guild.id}: {error}")
            self.bot.loop.call_soon_threadsafe(finished_ev.set)

        # 話者定義からエンジン（プロバイダー）を特定
        engine_name = None
        try:
            if hasattr(self, "tts_manager") and self.tts_manager:
                voice_cfg = self.tts_manager._get_voice_config(item.speaker_id, user_id=item.user_id)
                if voice_cfg:
                    engine_name = voice_cfg.provider
        except Exception:
            pass

        # チャンク分割の作成 (発言者名プレフィックス + 本文チャンク: 各マシン×各エンジン推論性能に応じた動的文字数適応)
        all_chunks = item.chunks or await TextCleaner.split_into_chunks_async(
            item.text,
            author_prefix=item.author_prefix,
            engine=engine_name,
            speaker_id=item.speaker_id,
            precompute_local_kanji=item.local_tts_kanji_reading,
        )
        if not all_chunks:
            return False

        # --- 最大許容沈黙・段階導入フラグ (off / shadow / on) ---
        tl_mode = getattr(self.config, "stream_tl_speculative", "off")
        route_mode = getattr(self.config, "head_route_earliest", "off")
        head_mode = getattr(self.config, "head_dynamic_length", "off")
        is_local_engine = engine_name in ("voicevox", "sharevox", "coeiroink")
        stream_settings = await self.db.get_guild_settings(guild.id, self.config)
        max_silence = float(stream_settings.get("max_silence_seconds") or getattr(self.config, "max_silence_default_seconds", 1.5))
        az_margin = float(getattr(self.config, "az_margin_seconds", 0.45))
        chunk_extra: Dict[int, Dict[str, Any]] = {}
        head_pred: Dict[str, Any] = {}

        def _head_index(chs: List[Any]) -> Optional[int]:
            return next(
                (i for i, c in enumerate(chs) if not c.is_name_prefix and not c.is_beep and c.text.strip()),
                None,
            )

        head_idx = _head_index(all_chunks)
        if is_local_engine and head_idx is not None and (route_mode != "off" or head_mode != "off"):
            try:
                voice_cfg_p = self.tts_manager._get_voice_config(item.speaker_id, user_id=item.user_id)
                model_id_p = getattr(voice_cfg_p, "speaker_uuid", "") or getattr(voice_cfg_p, "voice_name", "") or str(item.speaker_id)
                # 先頭本文パーツ長の動的決定 (14文字以下の短文は短縮不要・ストレートパス。先行合成済みの発話は分割を変えない: キャッシュキー一致のため)
                if head_mode != "off" and item.chunks is None and len(all_chunks[head_idx].text) > 14:
                    head_text = all_chunks[head_idx].text
                    eff_head_text = (
                        self.tts_manager.resolve_cache_text(
                            head_text,
                            engine_name,
                            local_tts_kanji_reading=item.local_tts_kanji_reading,
                        )
                        if hasattr(self.tts_manager, "resolve_cache_text")
                        else head_text
                    )
                    head_key = CacheManager.generate_cache_key(item.speaker_id, item.pitch, item.speed, eff_head_text, user_id=item.user_id)
                    planned = None
                    if await self.tts_manager.cache_manager.get(head_key, provider=engine_name) is None:
                        body_lens = [len(c.text) for c in all_chunks[head_idx:] if not c.is_beep and not c.is_name_prefix and c.text.strip()]
                        name_chunks = [c for c in all_chunks[:head_idx] if c.is_name_prefix]
                        planned = plan_head_chars(
                            body_lens,
                            has_name=bool(name_chunks),
                            name_play_s=sum(_conservative_play_sec(c) for c in name_chunks),
                            nodes=self.tts_manager.get_planning_nodes(engine_name, model_id_p, guild.id),
                            max_silence=max_silence,
                            az_margin=az_margin,
                            k_plan=float(getattr(self.config, "head_plan_pessimism", 1.5)),
                        )
                    applied = bool(planned) and head_mode == "on" and tl_mode == "on"
                    if applied:
                        all_chunks = TextCleaner.apply_head_chunk_limit(all_chunks, planned)
                        head_idx = _head_index(all_chunks)
                    if planned:
                        logger.info(
                            f"✂️ [HeadPlan:{'on' if applied else 'shadow'}] guild={guild.id} head {len(head_text)}→{planned} chars "
                            f"(max_silence={max_silence:.2f}s) text='{head_text[:15]}...'"
                        )
                    chunk_extra.setdefault(head_idx, {}).update({
                        "head_chars_planned": planned,
                        "head_chars_applied": len(all_chunks[head_idx].text) if applied else None,
                    })
                head_pred = self.tts_manager.peek_earliest_finish(
                    engine_name, len(all_chunks[head_idx].text), model_name=model_id_p, guild_id=guild.id
                )
                if head_pred:
                    chunk_extra.setdefault(head_idx, {}).update({
                        "pred_node": head_pred.get("worker_label"),
                        "pred_eta_ms": round(float(head_pred.get("eta_ms", 0.0)), 1),
                    })
            except Exception as plan_err:
                logger.debug(f"Head planning skipped: {plan_err}")

        # 同一発話内チャンクの別ノード分散 (Anti-Affinity) 用セット:
        # 先頭本文パーツが完了最短と予測されたノードを後続チャンクの回避ノードに事前登録し、同一GPU競合を防止
        turn_avoid_nodes: Set[str] = set()
        if head_pred:
            pred_m = head_pred.get("machine_name")
            if pred_m:
                turn_avoid_nodes.add(pred_m)
            elif head_pred.get("node") and getattr(head_pred.get("node"), "machine_name", None):
                turn_avoid_nodes.add(head_pred.get("node").machine_name)

        # 分割パーツの中で推論対象となる本文チャンクの最長チャンクを特定（最強GPUへ優先ルーティングするため）
        # ※ 発言者名プレフィックス (is_name_prefix=True) やピー音 (is_beep=True) は除外し、
        #    エンジン別動的チャンク上限 (8〜30文字) に合わせて固定文字数足切りを行わず最長本文を特定する。
        body_indices = [
            i for i, ch in enumerate(all_chunks)
            if not getattr(ch, "is_beep", False)
            and not getattr(ch, "is_name_prefix", False)
            and ch.text.strip()
        ]
        longest_idx = max(body_indices, key=lambda i: len(all_chunks[i].text)) if body_indices else 0

        if getattr(item, "speculative_timeout", None) is not None:
            spec_timeout = float(item.speculative_timeout)
            explicit_spec_timeout = True
        else:
            guild_settings = await self.db.get_guild_settings(guild.id, self.config)
            spec_timeout = float(guild_settings.get("speculative_timeout_seconds", 2.5) or 2.5)
            explicit_spec_timeout = False

        def _estimate_chunk_play_sec(c_obj) -> float:
            if getattr(c_obj, "is_beep", False):
                dur = float(getattr(c_obj, "beep_duration_sec", 0.4) or 0.4)
            else:
                c_len = max(1, len(getattr(c_obj, "text", "") or ""))
                dur = max(0.25, c_len * 0.14)
            pause_s = float(getattr(c_obj, "pause_after_ms", 0) or 0) / 1000.0
            return dur + pause_s

        timeline = PlaybackTimeline(
            t_turn=t_dequeued,
            max_silence=max_silence,
            az_margin=az_margin,
            est_play=[_conservative_play_sec(c) for c in all_chunks],
            stream_source=stream_source,
        )

        async def _synth_chunk(
            ch,
            is_longest: bool,
            chunk_idx: int = 0,
            est_headroom_sec: float = 0.0,
            avoid_nodes: Optional[Set[str]] = None
        ):
            t_s = time.time()
            if getattr(ch, "is_beep", False):
                if getattr(ch, "sfx_id", 0):
                    sound_pcm = effect_pcm_48k_stereo(data_dir_of(self.config), ch.sfx_id, ch.sfx_volume)
                else:
                    sound_pcm = get_beep_pcm(getattr(ch, "beep_duration_sec", 0.4))
                t_e = time.time()
                return ch, sound_pcm, "beep", "local", True, t_s, t_e, False, []

            live_buf_sec = getattr(stream_source, "buffer_remaining_seconds", 0.0)
            total_headroom = max(est_headroom_sec, live_buf_sec)
            if explicit_spec_timeout and chunk_idx == 0 and total_headroom <= 0.2:
                chunk_spec_timeout = spec_timeout
            else:
                try:
                    chunk_spec_timeout = latency_profiler.calculate_dynamic_speculative_timeout(
                        base_timeout=spec_timeout,
                        engine=engine_name,
                        text_len=len(ch.text),
                        chunk_index=chunk_idx,
                        buffer_headroom_sec=total_headroom,
                    )
                except Exception:
                    chunk_spec_timeout = spec_timeout

            # 再生タイムライン基準の投機締切 & 枯渇予定時刻 (Early Hedge + Late Commit)
            extra = chunk_extra.setdefault(chunk_idx, {})
            deadline_fn = None
            depletion_fn = None
            if tl_mode != "off" and is_local_engine:
                def _deadline(idx: int = chunk_idx, t0: float = t_s) -> float:
                    return max(timeline.deadline_for(idx), t0 + MIN_LOCAL_TRY_SEC)
                def _depletion(idx: int = chunk_idx, t0: float = t_s) -> float:
                    return max(timeline.depletion_time_for(idx), t0 + MIN_LOCAL_TRY_SEC + 0.08)
                extra["tl_deadline_rel_ms"] = round((_deadline() - t_s) * 1000.0, 1)
                extra["legacy_spec_ms"] = round(chunk_spec_timeout * 1000.0, 1)
                if tl_mode == "on":
                    deadline_fn = _deadline
                    depletion_fn = _depletion

            is_head = (route_mode == "on" and chunk_idx == head_idx)
            chunk_avoid = None if is_head else avoid_nodes

            pre_len = 0.02 if getattr(ch, "boundary_trim_start", False) else None
            post_len = 0.02 if getattr(ch, "boundary_trim_end", False) else None

            b, p, w, c = await self.tts_manager.get_chunk_audio(
                text=ch.text,
                speaker_id=item.speaker_id,
                pitch=item.pitch,
                speed=item.speed,
                user_id=item.user_id,
                is_longest_chunk=is_longest,
                speculative_timeout=chunk_spec_timeout,
                speculative_deadline_fn=deadline_fn,
                prefer_earliest_finish=is_head,
                avoid_nodes=chunk_avoid,
                local_tts_kanji_reading=item.local_tts_kanji_reading,
                depletion_deadline_fn=depletion_fn,
                guild_id=guild.id,
                pre_resolved_local_text=getattr(ch, "local_text", None),
                precomputed_query=getattr(ch, "precomputed_query", None),
                precomputed_prosody_detail=getattr(ch, "precomputed_prosody_detail", None),
                pre_phoneme_length=pre_len,
                post_phoneme_length=post_len,
            )
            t_e = time.time()
            c_meta = (
                self.tts_manager.get_last_chunk_meta(ch.text, item.speaker_id)
                if hasattr(self.tts_manager, "get_last_chunk_meta")
                else {}
            )
            is_fb = (not c) and (
                bool(c_meta.get("is_fallback"))
                or (bool(engine_name) and p not in ("beep", engine_name))
            )
            failed_provs = list(c_meta.get("failed_providers", [])) if not c else []
            if not c and c_meta.get("joined_inflight"):
                extra["joined_inflight"] = c_meta.get("joined_inflight")
            return ch, b, p, w, c, t_s, t_e, is_fb, failed_provs

        # 最初のチャンク（プレフィックスまたは第1文）
        first_chunk = all_chunks[0]
        first_is_longest = (longest_idx == 0)
        first_is_non_body = bool(getattr(first_chunk, "is_name_prefix", False) or getattr(first_chunk, "is_beep", False))

        async def _prepare_prosody_safe() -> None:
            if not is_local_engine or len(body_indices) < 2:
                return
            if not hasattr(self.tts_manager, "prepare_distributed_prosody"):
                return
            try:
                await self.tts_manager.prepare_distributed_prosody(
                    all_chunks,
                    item.speaker_id,
                    guild_id=guild.id,
                    local_tts_kanji_reading=item.local_tts_kanji_reading,
                )
            except Exception as pros_err:
                logger.debug(f"Distributed prosody preparation skipped: {pros_err}")

        # チャンクが複数ある場合は、第1チャンクと並行して後続チャンクの合成タスクも直ちにバックグラウンド起動！
        remaining_tasks = []
        all_created_tasks: List[asyncio.Task] = []

        try:
            if not first_is_non_body:
                await _prepare_prosody_safe()

            # 第0チャンクを必ず最初にスケジュールし、後続チャンクが先にワーカーセマフォを奪う逆転現象を根絶
            c0_task = asyncio.create_task(_synth_chunk(
                first_chunk,
                first_is_longest,
                chunk_idx=0,
                est_headroom_sec=0.0,
                avoid_nodes=turn_avoid_nodes
            ))
            all_created_tasks.append(c0_task)

            if first_is_non_body and len(all_chunks) > 1:
                await _prepare_prosody_safe()

            if len(all_chunks) > 1:
                cum_headroom_sec = _estimate_chunk_play_sec(first_chunk)
                for idx, ch in enumerate(all_chunks[1:], start=1):
                    is_long = (idx == longest_idx)
                    t = asyncio.create_task(_synth_chunk(
                        ch,
                        is_long,
                        chunk_idx=idx,
                        est_headroom_sec=cum_headroom_sec,
                        avoid_nodes=turn_avoid_nodes
                    ))
                    remaining_tasks.append(t)
                    all_created_tasks.append(t)
                    cum_headroom_sec += _estimate_chunk_play_sec(ch)

            # 第0チャンクの完了待機
            c0_ch, c0_bytes, c0_prov, c0_worker, c0_cached, c0_synth_start, c0_synth_end, c0_fb, c0_failed_provs = await c0_task

            if abort_ev.is_set():
                return True

            # 第1チャンクをストリームに投入
            if getattr(first_chunk, "is_beep", False):
                dur0 = stream_source.feed_raw_pcm(c0_bytes, pause_after_ms=first_chunk.pause_after_ms)
            else:
                dur0 = stream_source.feed_wav_bytes(
                    c0_bytes,
                    pause_after_ms=first_chunk.pause_after_ms,
                    is_followed_by_beep=getattr(first_chunk, "is_followed_by_beep", False)
                )
            total_audio_duration += dur0
            timeline.mark_fed(0, dur0)

            c0_synth_duration = round((c0_synth_end - c0_synth_start) * 1000, 1)
            c0_audio_duration = round(dur0 * 1000, 1)
            chunks_meta.append({
                "chunk_index": 0,
                **_chunk_log_fields(first_chunk),
                "provider": c0_prov,
                "worker": c0_worker,
                "is_cached": c0_cached,
                "is_fallback": c0_fb,
                "failed_providers": c0_failed_provs,
                "synth_ms": c0_synth_duration,
                "synthesis_ms": c0_synth_duration,
                "duration_ms": c0_audio_duration,
                "t_synth_start": c0_synth_start,
                "t_synth_end": c0_synth_end,
                "buffer_remaining_ms": c0_audio_duration,
                "buffer_headroom_ms": c0_audio_duration,
            })

            # 統計ベース動的 Adaptive Preroll 制御 (音飛び/アンダーランの根絶 & 初動ラグ極小化):
            # 第0パーツ実測再生長(dur0)および先行並行進捗(l0_elapsed)、後続パーツの推定推論時間・推定音声長から、
            # 最適な「いい塩梅」の Preroll 待機時間 を動的に算出する。
            if remaining_tasks:
                voice_cfg = self.tts_manager._get_voice_config(item.speaker_id, user_id=item.user_id)
                target_prov = getattr(voice_cfg, "provider", "voicevox")
                model_id = getattr(voice_cfg, "speaker_uuid", "") or getattr(voice_cfg, "voice_name", "") or str(item.speaker_id)

                if hasattr(self.tts_manager, "get_expected_worker_info"):
                    first_body_len = len(all_chunks[1].text) if len(all_chunks) > 1 else 10
                    w_info = self.tts_manager.get_expected_worker_info(
                        target_prov,
                        model_name=model_id,
                        text_len=first_body_len,
                        guild_id=guild.id,
                    )
                    est_worker_label = w_info.get("worker_label", "")
                    est_has_gpu = w_info.get("has_gpu")
                    is_loaded = w_info.get("is_model_loaded")
                    est_node_ms = w_info.get("estimated_node_ms")
                else:
                    est_worker_label = self.tts_manager._get_worker_label_for_provider(target_prov) if hasattr(self.tts_manager, "_get_worker_label_for_provider") else ""
                    est_has_gpu = None
                    est_node_ms = None
                    is_loaded = None
                    if target_prov.lower() == "coeiroink":
                        try:
                            c_pool = getattr(self.tts_manager, "coeiroink_pool", None)
                            if c_pool and hasattr(c_pool, "nodes"):
                                is_loaded = any(n.has_model_in_ram(model_id) for n in c_pool.nodes if getattr(n, "is_healthy", False))
                        except Exception as e:
                            logger.debug(f"Failed to check coeiroink model RAM state: {e}")

                # 先頭本文の推定は割当予測 (完了予測最短ノード) と同じ値を使う (Preroll と割当の推定統一)
                if route_mode == "on" and head_idx == 1 and head_pred:
                    est_node_ms = float(head_pred.get("eta_ms", 0.0)) or est_node_ms

                # 第0パーツの生成所要時間 (並行タスクがすでに消化したリードタイム)
                l0_elapsed = max(0.0, c0_synth_end - c0_synth_start)
                item_speed = max(0.5, min(float(item.speed or 1.0), 2.0))

                # 発言者名プレフィックスかどうかの判定:
                # 名前直後の音飛び(全体の98%を占める)を根絶するため、名前時は第1文(Chunk #1)を待機する安全マージン・上限を最適化
                is_name = getattr(first_chunk, "is_name_prefix", False)
                if is_name:
                    safety_margin_s = 0.25  # 250ms 安全マージン (ネットワーク・デコードの揺らぎを確実に吸収)
                    # Edge-TTS や COEIROINK 等の重量プロバイダ時は待機上限を緩和してアンダーラン防止
                    if target_prov in ("edge", "coeiroink") or not est_has_gpu:
                        max_cap_s = 1.35   # 重量プロバイダ時は最大1.35秒まで待機してアンダーラン防止
                    else:
                        max_cap_s = 0.85   # 高速GPU/Azure等は0.85秒キャップ
                    if tl_mode == "on":
                        max_cap_s = max_silence  # 最大許容沈黙: 順番が来てから最初の音までの上限
                    min_wait_s = 0.15      # 第1文がまだ完了していない場合の最低待機枠 (150ms)
                else:
                    safety_margin_s = 0.15  # 150ms 安全マージン
                    max_cap_s = 0.40       # 通常文パーツは即応性最優先 (400msキャップ)
                    min_wait_s = 0.0

                # 各チャンクの必要待機時間 W_k を計算
                w_candidates = [0.0]
                cum_est_audio_dur = dur0  # 第0パーツの実測再生時間からスタート

                for idx, ch in enumerate(all_chunks[1:], start=1):
                    # 推定推論時間 (本文プロバイダと現在稼働中の最優先ワーカーに基づいて正確に算出)
                    est_synth = latency_tracker.get_estimated_synthesis_time(
                        provider=target_prov,
                        char_count=len(ch.text),
                        worker_label=est_worker_label,
                        is_model_loaded=is_loaded,
                        has_gpu=est_has_gpu,
                        estimated_node_ms=est_node_ms if idx == 1 else None,
                    )
                    # 第0パーツ取得中にすでに並行して進んだ時間を控除
                    rem_synth = max(0.0, est_synth - l0_elapsed)

                    if idx == 1:
                        # 第1パーツ: 名前または短文直後の不自然な沈黙を完全根絶するため最優先
                        w_1 = rem_synth + safety_margin_s - dur0
                        # 名前プレフィックスで第1文がまだ未完了なら最低待機枠を確保
                        if is_name and not remaining_tasks[0].done():
                            w_1 = max(w_1, min_wait_s)
                        w_candidates.append(w_1)
                    else:
                        # 第2パーツ以降: 文間の息継ぎ・句点ポーズ許容枠 (300ms) を差し引いた減衰モデル
                        w_k = rem_synth + safety_margin_s - cum_est_audio_dur - 0.30
                        w_candidates.append(w_k)

                    # 後続パーツのための推定音声長を加算 (1文字あたり約140ms / speed + ポーズ)
                    est_chunk_audio = (len(ch.text) * 0.14) / item_speed + (ch.pause_after_ms / 1000.0)
                    cum_est_audio_dur += est_chunk_audio

                needed_wait_s = max(w_candidates)
                dynamic_wait_timeout = max(0.0, min(needed_wait_s, max_cap_s))
                logger.debug(
                    f"Adaptive Preroll calc (is_name={is_name}): l0={l0_elapsed*1000:.0f}ms, dur0={dur0*1000:.0f}ms, "
                    f"needed_wait={needed_wait_s*1000:.0f}ms, dynamic_wait_timeout={dynamic_wait_timeout*1000:.0f}ms"
                )


                t_preroll_start = time.time()
                if dynamic_wait_timeout > 0.03:
                    # 不足分だけプレフィックス発声を遅らせて第1文を待機 (/skip や防災速報の割り込みにも即応)
                    abort_waiter = asyncio.create_task(abort_ev.wait())
                    try:
                        done_pr, _ = await asyncio.wait(
                            [remaining_tasks[0], abort_waiter],
                            timeout=dynamic_wait_timeout,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        if abort_waiter in done_pr or abort_ev.is_set():
                            return True
                        if remaining_tasks[0] not in done_pr:
                            raise asyncio.TimeoutError()
                        ch1, b1, p1, w1, c1, ts1, te1, fb1, fp1 = remaining_tasks[0].result()
                        if getattr(ch1, "is_beep", False):
                            dur1 = stream_source.feed_raw_pcm(b1, pause_after_ms=ch1.pause_after_ms)
                        else:
                            dur1 = stream_source.feed_wav_bytes(
                                b1,
                                pause_after_ms=ch1.pause_after_ms,
                                is_followed_by_beep=getattr(ch1, "is_followed_by_beep", False)
                            )
                        total_audio_duration += dur1
                        timeline.mark_fed(1, dur1)
                        ch1_synth_dur = round((te1 - ts1) * 1000, 1)
                        ch1_audio_dur = round(dur1 * 1000, 1)
                        init_buffer_ms = round(total_audio_duration * 1000, 1)
                        chunks_meta.append({
                            "chunk_index": 1,
                            **_chunk_log_fields(ch1),
                            "provider": p1,
                            "worker": w1,
                            "is_cached": c1,
                            "is_fallback": fb1,
                            "failed_providers": fp1,
                            "synth_ms": ch1_synth_dur,
                            "synthesis_ms": ch1_synth_dur,
                            "duration_ms": ch1_audio_dur,
                            "t_synth_start": ts1,
                            "t_synth_end": te1,
                            "buffer_remaining_ms": init_buffer_ms,
                            "buffer_headroom_ms": init_buffer_ms,
                        })
                        # 第1文タスクは処理済み
                        remaining_tasks = remaining_tasks[1:]
                    except asyncio.TimeoutError:
                        logger.info(
                            f"Dynamic preroll wait ({dynamic_wait_timeout:.2f}s) finished for guild {guild.id}. "
                            f"Starting playback with prefix buffer ({dur0*1000:.0f}ms) to let body chunk catch up."
                        )
                    finally:
                        if not abort_waiter.done():
                            abort_waiter.cancel()
                else:
                    # プレフィックス音声長が十分にあるため待機ゼロで即座に発声開始可能！
                    # ただし既に第1文タスクが完了していれば直ちにストリームに投入
                    if remaining_tasks[0].done():
                        try:
                            ch1, b1, p1, w1, c1, ts1, te1, fb1, fp1 = remaining_tasks[0].result()
                            if getattr(ch1, "is_beep", False):
                                dur1 = stream_source.feed_raw_pcm(b1, pause_after_ms=ch1.pause_after_ms)
                            else:
                                dur1 = stream_source.feed_wav_bytes(
                                    b1,
                                    pause_after_ms=ch1.pause_after_ms,
                                    is_followed_by_beep=getattr(ch1, "is_followed_by_beep", False)
                                )
                            total_audio_duration += dur1
                            timeline.mark_fed(1, dur1)
                            ch1_synth_dur = round((te1 - ts1) * 1000, 1)
                            ch1_audio_dur = round(dur1 * 1000, 1)
                            init_buffer_ms = round(total_audio_duration * 1000, 1)
                            chunks_meta.append({
                                "chunk_index": 1,
                                **_chunk_log_fields(ch1),
                                "provider": p1,
                                "worker": w1,
                                "is_cached": c1,
                                "is_fallback": fb1,
                                "failed_providers": fp1,
                                "synth_ms": ch1_synth_dur,
                                "synthesis_ms": ch1_synth_dur,
                                "duration_ms": ch1_audio_dur,
                                "t_synth_start": ts1,
                                "t_synth_end": te1,
                                "buffer_remaining_ms": init_buffer_ms,
                                "buffer_headroom_ms": init_buffer_ms,
                            })
                            remaining_tasks = remaining_tasks[1:]
                        except Exception:
                            pass

                preroll_wait_ms = (time.time() - t_preroll_start) * 1000.0

            if abort_ev.is_set():
                return True

            # vc.play を開始！ (プレフィックスまたは第1文までの最適バッファでアンダーランゼロ再生)
            _ensure_dave_session_ready(vc)
            source = PanAudioSource(volume_transformer, item.pan) if item.pan else volume_transformer
            vc.play(source, after=after_playing)
            t_play_start = time.time()
            timeline.t_play = t_play_start

            # 残りの後続チャンクを完了次第、パイプライン逐次投入 (/skip や防災速報での中断時は残タスクを待たず即時終了)
            first_idx = len(all_chunks) - len(remaining_tasks)
            for chunk_idx, task in enumerate(remaining_tasks, start=first_idx):
                if abort_ev.is_set() or finished_ev.is_set():
                    break
                abort_w = asyncio.create_task(abort_ev.wait())
                try:
                    done_t, _ = await asyncio.wait(
                        [task, abort_w],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    if not abort_w.done():
                        abort_w.cancel()
                if abort_ev.is_set() or task not in done_t:
                    break
                # チャンクfeed前のバッファ余裕度 (正=余裕, 負=ギャップ/アンダーラン)
                elapsed_play = time.time() - t_play_start
                buffer_remaining_s = total_audio_duration - elapsed_play
                buffer_remaining_ms = buffer_remaining_s * 1000

                try:
                    ch, b, p, w, c, t_s, t_e, is_fb, failed_provs = task.result()
                    if getattr(ch, "is_beep", False):
                        dur = stream_source.feed_raw_pcm(b, pause_after_ms=ch.pause_after_ms)
                    else:
                        dur = stream_source.feed_wav_bytes(
                            b,
                            pause_after_ms=ch.pause_after_ms,
                            is_followed_by_beep=getattr(ch, "is_followed_by_beep", False)
                        )
                except Exception as part_err:
                    # 再生開始後は全文の読み直しに切り替えない (同じ文を二度読んでしまうため、失敗した部分だけ飛ばす)
                    logger.warning(f"後続パーツの合成に失敗したため、その部分を飛ばして続けます (guild {guild.id}): {part_err}")
                    timeline.mark_fed(chunk_idx, 0.0)
                    continue

                min_buffer_remaining_ms = min(min_buffer_remaining_ms, buffer_remaining_ms)
                total_audio_duration += dur
                timeline.mark_fed(chunk_idx, dur)

                task_synth_dur = round((t_e - t_s) * 1000, 1)
                task_audio_dur = round(dur * 1000, 1)
                buf_rem_rounded = round(buffer_remaining_ms, 1)
                chunks_meta.append({
                    "chunk_index": chunk_idx,
                    **_chunk_log_fields(ch),
                    "provider": p,
                    "worker": w,
                    "is_cached": c,
                    "is_fallback": is_fb,
                    "failed_providers": failed_provs,
                    "synth_ms": task_synth_dur,
                    "synthesis_ms": task_synth_dur,
                    "duration_ms": task_audio_dur,
                    "t_synth_start": t_s,
                    "t_synth_end": t_e,
                    "buffer_remaining_ms": buf_rem_rounded,
                    "buffer_headroom_ms": buf_rem_rounded,
                })

            # すべてのチャンク投入完了
            stream_source.finish()
            state.deduplicator.record_played(item.text)

            # 推論隠蔽率: 再生中に並行完了した後続チャンクの推論時間 / 全後続推論時間
            total_synth_ms = sum(c["synth_ms"] for c in chunks_meta)
            if t_play_start > 0 and len(chunks_meta) > 1:
                masked_ms = 0.0
                playback_cursor_ms = 0.0
                for ci, ch_m in enumerate(chunks_meta):
                    if ci == 0:
                        playback_cursor_ms += ch_m["duration_ms"]
                        continue
                    t_se = ch_m.get("t_synth_end")
                    if t_se:
                        synth_done_offset_ms = (t_se - t_play_start) * 1000
                        if synth_done_offset_ms <= playback_cursor_ms:
                            masked_ms += ch_m["synth_ms"]
                    playback_cursor_ms += ch_m["duration_ms"]
                post_c0_synth = total_synth_ms - (chunks_meta[0]["synth_ms"] if chunks_meta else 0)
                masking_ratio = round((masked_ms / post_c0_synth * 100), 1) if post_c0_synth > 0 else 100.0
            else:
                masking_ratio = 100.0 if total_synth_ms > 0 else 0.0

            # 再生終了を待機 (アンダーラン集計が確定する)
            await finished_ev.wait()

            # メトリクス記録
            try:
                voice_cfg = self.config.voices.get(item.speaker_id)
                spk_name = voice_cfg.name if voice_cfg else item.speaker_id
                # キャッシュされていない（実推論を行った）チャンクを代表ワーカー・プロバイダとする
                active_chunk = next((c for c in chunks_meta if not c.get("is_cached")), chunks_meta[0] if chunks_meta else None)
                primary_worker = active_chunk["worker"] if active_chunk else "unknown"
                primary_prov = active_chunk["provider"] if active_chunk else "unknown"

                # 全チャンクがキャッシュヒットしていた時のみ全体キャッシュ判定とする (名前のキャッシュで本文推論が隠蔽されないよう防止)
                is_all_cached = all(c.get("is_cached", False) for c in chunks_meta) if chunks_meta else False
                has_any_fallback = item.clone_failed or any(c.get("is_fallback", False) for c in chunks_meta)

                t_recv = getattr(item, "received_at", t_dequeued)
                turn_ttfs = max(0.0, (t_play_start - t_dequeued) * 1000.0)
                e2e_ttfs = max(0.0, (t_play_start - t_recv) * 1000.0)
                core_ttfs = max(0.0, (c0_synth_end - t_dequeued) * 1000.0)
                underrun_ms = getattr(stream_source, "underrun_ms", 0.0)
                split_ms = getattr(all_chunks[0], "split_ms", 0.0) if all_chunks else 0.0
                calc_headroom = round(min_buffer_remaining_ms if min_buffer_remaining_ms != float('inf') else 0.0, 1)
                gap_lag = round(abs(min(0.0, min_buffer_remaining_ms)) if min_buffer_remaining_ms != float('inf') else 0.0, 1)

                for cm in chunks_meta:
                    cm.update({k: v for k, v in chunk_extra.get(cm.get("chunk_index"), {}).items() if v is not None})

                latency_tracker.record(
                    user_name=item.user_name,
                    text=TextCleaner.display_text(item.text),
                    speaker_name=spk_name,
                    provider=primary_prov,
                    worker_label=primary_worker,
                    t_discord_created=getattr(item, "discord_created_at", 0.0),
                    t_received=t_recv,
                    t_queued=getattr(item, "queued_at", 0.0),
                    t_dequeued=t_dequeued,
                    t_synth_start=c0_synth_start,
                    t_synth_end=c0_synth_end,
                    t_play_start=t_play_start,
                    is_cached=is_all_cached,
                    is_fallback=has_any_fallback,
                    chunks=chunks_meta,
                    ttfs_ms=round(turn_ttfs, 1),
                    turn_ttfs_ms=round(turn_ttfs, 1),
                    e2e_ttfs_ms=round(e2e_ttfs, 1),
                    underrun_ms=round(underrun_ms, 1),
                    split_ms=round(split_ms, 1),
                    buffer_headroom_ms=calc_headroom,
                    gap_lag_ms=gap_lag,
                    masking_ratio=masking_ratio,
                    total_audio_duration_ms=round(total_audio_duration * 1000.0, 1),
                    preroll_wait_ms=round(preroll_wait_ms, 1),
                    core_ttfs_ms=round(core_ttfs, 1),
                    initial_synth_ms=round(max(0.0, (c0_synth_end - c0_synth_start) * 1000.0), 1),
                    incident_context={
                        "guild_id": guild.id,
                        "guild_name": guild.name,
                        "speaker_id": item.speaker_id,
                        "expected_provider": _expected_provider(item, voice_cfg),
                        "clone_failed_ms": item.clone_synth_ms if item.clone_failed else 0.0,
                        "full_text": TextCleaner.display_text(item.text),
                    },
                )
            except Exception as lat_err:
                logger.warning(f"Failed to record streaming latency: {lat_err}")

        finally:
            # 孤児タスク防止: 未完了のタスク（タイムアウトや切断・例外で残ったもの）を確実にキャンセル
            for t in all_created_tasks:
                if not t.done():
                    t.cancel()
            # 再生完了・中断・例外発生を問わず確実にバッファメモリを解放 (B-2)
            stream_source.cleanup()

        return True

    async def speak_alert(self, guild: discord.Guild, text: str, volume: float = 1.0) -> None:
        """防災速報等の最優先音声をVCで即時再生（現在の再生を停止して優先割り込み再生）"""
        state = self.get_guild_state(guild.id)
        vc: Optional[discord.VoiceClient] = guild.voice_client
        if not vc or not vc.is_connected():
            return

        # クリアで聞き取りやすい標準ボイスを選定 (Azure Nanami または初期話者)
        alert_speaker = "nanami" if "nanami" in self.config.voices else ("edge_nanami" if "edge_nanami" in self.config.voices else list(self.config.voices.keys())[0])

        now_ts = time.time()
        vol = max(0.0, min(float(volume), 2.0))
        alert_item = QueueItem(
            text=text,
            user_id=0,
            user_name="防災速報",
            speaker_id=alert_speaker,
            pitch="0%",
            speed=1.05,
            volume=vol,
            author_prefix=None,
            discord_created_at=now_ts,
            received_at=now_ts,
            queued_at=now_ts
        )

        # 現在再生中またはPreroll合成待機中なら即時中断させて割り込み
        state.abort_current_event.set()
        if vc.is_playing():
            vc.stop()

        # キューの先頭に最優先で挿入 (O(1))
        state.push_front(alert_item)

    async def enqueue_webhook_message(
        self,
        guild: discord.Guild,
        text: str,
        speaker_id: str = "",
        source_name: str = "",
        priority: bool = False,
    ) -> str:
        """外部 Webhook で受け付けた文を、この Bot が接続中の VC の読み上げキューへ投入する。

        サーバー辞書と NG ワードを通常メッセージと同様に適用する。priority=True の場合は防災速報と同様に
        再生中の読み上げを中断して先頭へ割り込む。戻り値: "queued" / "not_connected" / "nothing_to_speak"
        """
        vc: Optional[discord.VoiceClient] = guild.voice_client
        if vc is None or not vc.is_connected():
            return "not_connected"

        state = self.get_guild_state(guild.id)
        guild_settings = await self.db.get_guild_settings(guild.id, self.config)
        guild_dict_words, ng_words = await asyncio.gather(
            self.db.get_dictionary_words(guild.id),
            self.db.get_ng_words(guild.id),
        )
        max_length = guild_settings.get("max_text_length", self.config.max_text_length)
        cleaned = self.text_cleaner.clean(
            raw_text=text,
            guild=guild,
            dictionary_entries=guild_dict_words,
            ng_words=ng_words,
            max_length=max_length,
        )
        if not cleaned or not cleaned.strip():
            return "nothing_to_speak"

        if is_clone_speaker_id(speaker_id):
            logger.warning(f"🚫 [VoiceClone] Blocked clone speaker '{speaker_id}' on webhook message in guild {guild.id}.")
            speaker_id = ""
        if speaker_id not in self.config.voices:
            speaker_id = guild_settings.get("default_speaker", self.config.default_speaker)
            if is_clone_speaker_id(speaker_id) or speaker_id not in self.config.voices:
                speaker_id = self.config.default_speaker

        t_now = time.time()
        spec_timeout = float(guild_settings.get("speculative_timeout_seconds", 2.5) or 2.5)
        item = QueueItem(
            text=cleaned,
            user_id=0,
            user_name=f"Webhook: {source_name}" if source_name else "Webhook",
            speaker_id=speaker_id,
            pitch="0",
            speed=float(self.config.default_speed or 1.0),
            volume=1.0,
            author_prefix="",
            discord_created_at=t_now,
            received_at=t_now,
            queued_at=t_now,
            speculative_timeout=spec_timeout,
        )

        if priority:
            # 防災速報と同様に再生中・合成待ちの読み上げを中断して最優先で割り込む
            state.abort_current_event.set()
            if vc.is_playing():
                vc.stop()
            state.push_front(item)
        else:
            if state.is_playing or not state.queue.empty():
                await self._share_chunks_for_prefetch(item)
                item.synth_task = safe_create_task(
                    self._prefetch_chunks(item, speculative_timeout=spec_timeout),
                    name=f"prefetch_webhook_{guild.id}_{int(t_now * 1000)}"
                )
            await state.enqueue_bounded(item)

        if state.play_task is None or state.play_task.done():
            state.play_task = safe_create_task(
                self._playback_loop(guild, state),
                name=f"playback_loop_{guild.id}"
            )
        logger.info(
            f"🔗 [Webhook] Queued message from '{source_name or 'Webhook'}' in guild '{guild.name}' "
            f"(priority={priority}): '{cleaned[:40]}'"
        )
        return "queued"

    # --- メッセージ監視イベント ---

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        t_received = time.time()
        discord_created = message.created_at.timestamp() if message.created_at else t_received

        if not message.guild:
            return

        state = self.get_guild_state(message.guild.id)
        # VCに接続されていない、または紐付けテキストチャンネル以外の発言は無視
        if not state.bound_text_channel_id or message.channel.id != state.bound_text_channel_id:
            return

        vc = message.guild.voice_client
        if vc is None or not vc.is_connected():
            return

        # ユーザー発言を検知したため、アイドル時の知能的プリキャッシュを即座に中断＆タイマーリセット
        self._notify_user_speech()

        # 0. 読み上げキャンセル用ワード (「；：」は除外プレフィックス「；」で始まるため、無視判定より先に確認する)
        if not message.author.bot and await self._handle_skip_word(message, state, vc, t_received):
            return

        # 1. 無視判定 (Bot自身の発言、他Bot、コマンド行)
        if self.text_cleaner.should_ignore(message):
            return

        # メンバー情報＆アバターキャッシュを非同期で更新 (当該ギルドのみ・Discord API消費ゼロ)
        if isinstance(message.author, discord.Member):
            safe_create_task(
                cache_member_info_and_avatar(self.db, message.author, guild_id=message.guild.id, is_in_guild=True),
                name=f"cache_avatar_msg_{message.author.id}"
            )

        # 2. ギルド設定および辞書データの取得
        guild_settings = await self.db.get_guild_settings(message.guild.id, self.config)
        if guild_settings.get("require_vc_membership", 0) and not self._is_author_in_vc(message, vc):
            logger.debug(
                f"Ignored message from non-VC member {message.author.display_name} "
                f"(guild={message.guild.id}, vc={getattr(vc.channel, 'id', None)})"
            )
            return

        ignore_prefixes = guild_settings.get("ignore_prefixes")
        if ignore_prefixes is None:
            ignore_prefixes = getattr(self.config, "ignore_prefixes", [";", "；"])
        if ignore_prefixes and message.content.strip().startswith(tuple(ignore_prefixes)):
            logger.debug(f"Ignored message with prefix from {message.author.display_name}: {message.content[:20]}")
            return

        max_length = guild_settings.get("max_text_length", self.config.max_text_length)
        guild_dict_words, user_dict_words, ng_words = await asyncio.gather(
            self.db.get_dictionary_words(message.guild.id),
            self._get_user_dict_words_safe(message.author.id),
            self.db.get_ng_words(message.guild.id),
        )
        dict_words = self._merge_user_and_guild_dicts(user_dict_words, guild_dict_words)
        read_username = bool(guild_settings.get("read_username", 0))

        # 本文のサニタイズ (NGワードはピー音プレースホルダー <<BEEP>> に置換、個人辞書->サーバー辞書->共通辞書順で適用)
        cleaned_body = self.text_cleaner.clean(
            raw_text=message.content,
            guild=message.guild,
            dictionary_entries=dict_words,
            ng_words=ng_words,
            max_length=max_length,
            sound_effects=await self._sound_effects_for(message, state, t_received),
        )
        if self.text_cleaner.last_sound_effect_count:
            state.sound_effect_used_at[message.author.id] = t_received

        if not cleaned_body:
            return

        # NGワード検知リストの収集（本文）
        detected_ng_words: List[str] = list(self.text_cleaner.last_detected_ng_words)
        body_has_ng_words: bool = bool(detected_ng_words)

        # サーバー辞書が使用された場合、非同期で last_used_at を更新 (LRU管理用・O(1)マッチ回収)
        if guild_dict_words and self.text_cleaner.last_matched_dict_words:
            guild_words_lower = {w.lower(): w for w, _ in guild_dict_words if w}
            used_words = [
                guild_words_lower[m.lower()]
                for m in self.text_cleaner.last_matched_dict_words
                if m and m.lower() in guild_words_lower
            ]
            if used_words:
                safe_create_task(self.db.touch_dictionary_words(message.guild.id, used_words), name="touch_dictionary_words")

        # 未知語が検知された場合、バックグラウンドで自己学習タスクを発火 (音声再生は待たない)
        if self.text_cleaner.last_detected_unknown_words and self.config.gemini_api_key:
            unknown_to_learn = list(self.text_cleaner.last_detected_unknown_words)
            safe_create_task(self._learn_unknown_words(message.guild.id, unknown_to_learn, message.content), name="learn_unknown_words")

        # 3. スマート重複抑制 (本文の短文について指定秒数またはキュー内と重複していればスキップ)
        dedup_sec = guild_settings.get("dedup_window_seconds", self.config.dedup_window_seconds)
        dedup_len = guild_settings.get("dedup_max_length", self.config.dedup_max_length)
        current_queue_texts = state.get_queue_texts()
        if state.deduplicator.is_duplicate(cleaned_body, current_queue_texts, window_seconds=dedup_sec, max_length=dedup_len):
            logger.info(f"Skipped duplicate short phrase: '{cleaned_body}' from {message.author.display_name}")
            return

        # 4. チャンネル/ギルドの翻訳設定解決 (自動参加ペア単位オプション優先)
        reply_enabled, translate_lang, speak_foreign_as_ja = self._resolve_channel_translation_config(
            guild_settings, message.channel.id
        )

        # 4.5. 多言語投稿の日本語訳読み上げルート (ペア翻訳ON時 & 非日本語候補 & 非NGワード)
        if speak_foreign_as_ja and not body_has_ng_words:
            prepared_for_trans = prepare_text_for_translation(message.content, message.guild)
            if should_translate_for_japanese_tts(prepared_for_trans, dict_words):
                state.deduplicator.record_added(cleaned_body)
                safe_create_task(
                    self._process_foreign_message_translation_and_tts(
                        message=message,
                        state=state,
                        fallback_cleaned_body=cleaned_body,
                        prepared_text=prepared_for_trans,
                        target_lang=translate_lang,
                        reply_enabled=reply_enabled,
                        guild_settings=guild_settings,
                        dict_words=dict_words,
                        ng_words=ng_words,
                        detected_ng_words=detected_ng_words,
                        max_length=max_length,
                        read_username=read_username,
                        t_received=t_received,
                        discord_created=discord_created,
                    ),
                    name=f"foreign_tts_{message.id}"
                )
                return

        # 5. 通常読み上げルート (0ms追加遅延で即座にキュー投入)
        await self._enqueue_tts_message(
            message=message,
            state=state,
            body_text=cleaned_body,
            guild_settings=guild_settings,
            dict_words=dict_words,
            ng_words=ng_words,
            detected_ng_words=detected_ng_words,
            read_username=read_username,
            t_received=t_received,
            discord_created=discord_created,
        )

        # 6. 投稿テキスト自動翻訳表示 (TTS再生キュー投入後・完全非同期のため読み上げ遅延ゼロ)
        if reply_enabled and not body_has_ng_words:
            safe_create_task(
                self._translate_and_reply_message(message, translate_lang),
                name=f"tts_translate_{message.id}"
            )

    async def _sound_effects_for(
        self, message: discord.Message, state: GuildVCState, t_received: float
    ) -> Optional[SoundEffectMatcher]:
        """この投稿に使う効果音ワード。同じ人が続けて鳴らしているときは None (言葉をそのまま読む)。"""
        if t_received - state.sound_effect_used_at.get(message.author.id, 0.0) < USER_COOLDOWN_SEC:
            return None
        try:
            return await get_matcher(self.db, data_dir_of(self.config), message.guild.id)
        except Exception as e:
            logger.warning(f"[SoundEffect] Skipped in guild {message.guild.id}: {e}")
            return None

    async def _handle_skip_word(
        self, message: discord.Message, state: GuildVCState, vc: discord.VoiceClient, t_received: float
    ) -> bool:
        """投稿がキャンセル用ワードなら、本人の読み上げを取り消す。本人の分がなければ `/skip` と同じく再生中の音声を止める。"""
        settings = await self.db.get_guild_settings(message.guild.id, self.config)
        if not is_skip_word(message.content, settings.get("skip_words")):
            return False
        cancelled, own_playing = state.cancel_user_items(message.author.id, t_received)
        if own_playing or not cancelled:
            state.abort_current_event.set()
            if vc.is_playing():
                vc.stop()
        logger.info(f"⏹️ [SkipWord] guild={message.guild.id} cancelled={cancelled} own_playing={own_playing}")
        safe_create_task(self._add_reaction_safe(message, "⏹️"), name=f"skip_word_react_{message.id}")
        return True

    @staticmethod
    def _voice_pan(state: GuildVCState, message: discord.Message, guild_settings: Dict[str, Any]) -> float:
        """「発言者ごとに左右の位置を分ける」が有効なときの位置。Bot と Webhook の投稿は中央。"""
        if not guild_settings.get("voice_panning_enabled", 0) or message.author.bot:
            return 0.0
        channel = getattr(message.guild.voice_client, "channel", None)
        return state.pan_for(message.author.id, set(channel.voice_states) if channel is not None else set())

    @staticmethod
    def _is_author_in_vc(message: discord.Message, vc: discord.VoiceClient) -> bool:
        """メッセージ送信者が現在Bot接続中のVCに参加しているか判定する。"""
        vc_channel = getattr(vc, "channel", None)
        vc_channel_id = getattr(vc_channel, "id", None)
        if vc_channel_id is None:
            return False

        author = getattr(message, "author", None)
        if author is None:
            return False

        voice_state = getattr(author, "voice", None)
        if voice_state is None and getattr(message, "guild", None) is not None and not isinstance(author, discord.Member):
            member = message.guild.get_member(getattr(author, "id", None))
            voice_state = getattr(member, "voice", None) if member is not None else None

        author_channel = getattr(voice_state, "channel", None) if voice_state is not None else None
        return author_channel is not None and getattr(author_channel, "id", None) == vc_channel_id

    @staticmethod
    def _resolve_channel_translation_config(
        guild_settings: Dict[str, Any], channel_id: int
    ) -> Tuple[bool, str, bool]:
        """
        チャンネルに適用する翻訳設定 (reply_enabled, target_lang, speak_foreign_as_ja) を解決する。
        自動参加ペアに該当テキストチャンネルの翻訳オプションONがあればそれを最優先し、
        なければギルド全体設定 (tts_translate_enabled) にフォールバックする。
        """
        pairs = guild_settings.get("auto_join_pairs") or []
        for p in pairs:
            if not isinstance(p, dict):
                continue
            try:
                if int(p.get("text_id", 0) or 0) == int(channel_id) and bool(p.get("translate_enabled", False)):
                    lang = normalize_hayamimi_lang(p.get("translate_lang"), default="en")
                    return True, lang, True
            except (ValueError, TypeError):
                continue

        guild_enabled = bool(guild_settings.get("tts_translate_enabled", 0))
        guild_lang = normalize_hayamimi_lang(guild_settings.get("tts_translate_lang"), default="en")
        return guild_enabled, guild_lang, False

    async def _enqueue_tts_message(
        self,
        message: discord.Message,
        state: GuildVCState,
        body_text: str,
        guild_settings: Dict[str, Any],
        dict_words: List[Tuple[str, str]],
        ng_words: List[str],
        detected_ng_words: List[str],
        read_username: bool,
        t_received: float,
        discord_created: float,
        record_dedup: bool = True,
    ) -> None:
        """サニタイズ済み本文から QueueItem を組み立て、VC 再生キューへ投入する共通ヘルパー"""
        available_speaker_ids = list(self.config.voices.keys())
        user_settings = await self.db.get_or_create_user_settings(
            user_id=message.author.id,
            available_speaker_ids=available_speaker_ids,
            default_pitch=self.config.default_pitch,
            default_speed=self.config.default_speed,
            guild_id=message.guild.id
        )

        # サーバーネーム読み上げがONの場合は、発言者表示名をサニタイズして独立プレフィックスパーツとして保持 (短期LRUキャッシュで高速化)
        author_prefix = None
        if read_username:
            raw_display_name = message.author.display_name
            strip_br = bool(user_settings.get("strip_name_brackets", True))
            name_cache_key = (
                message.guild.id,
                message.author.id,
                raw_display_name,
                strip_br,
                len(dict_words),
                len(ng_words),
            )
            now_mono = time.monotonic()
            cached_name_entry = self._author_name_clean_cache.get(name_cache_key)
            if cached_name_entry is not None and (now_mono - cached_name_entry[0]) < 60.0:
                self._author_name_clean_cache.move_to_end(name_cache_key)
                cleaned_author, cached_author_ng = cached_name_entry[1], cached_name_entry[2]
                for w in cached_author_ng:
                    if w not in detected_ng_words:
                        detected_ng_words.append(w)
            else:
                if strip_br:
                    stripped = _RE_STRIP_NAME_BRACKETS.sub("", raw_display_name).strip()
                    if stripped:
                        raw_display_name = stripped

                cleaned_author = self.text_cleaner.clean(
                    raw_text=raw_display_name,
                    guild=message.guild,
                    dictionary_entries=dict_words,
                    ng_words=ng_words,
                    max_length=20
                )
                author_ng = list(self.text_cleaner.last_detected_ng_words)
                for w in author_ng:
                    if w not in detected_ng_words:
                        detected_ng_words.append(w)

                cleaned_author = cleaned_author.replace(" 以下略", "").strip()
                self._author_name_clean_cache[name_cache_key] = (now_mono, cleaned_author, author_ng)
                while len(self._author_name_clean_cache) > 256:
                    self._author_name_clean_cache.popitem(last=False)

            if cleaned_author:
                author_prefix = f"{cleaned_author}、"

        # NGワードが検知された場合（本文または発言者名）、メッセージに🤫リアクションを付与＆last_used_at更新
        if detected_ng_words:
            safe_create_task(self._add_reaction_safe(message, "🤫"), name=f"ng_react_{message.id}")
            safe_create_task(self.db.touch_ng_words(message.guild.id, detected_ng_words), name="touch_ng_words")

        spec_timeout = float(guild_settings.get("speculative_timeout_seconds", 2.5) or 2.5)
        local_tts_kanji_reading = bool(guild_settings.get("local_tts_kanji_reading", 1))
        item = QueueItem(
            text=body_text,
            user_id=message.author.id,
            user_name=message.author.display_name,
            speaker_id=user_settings["speaker_id"],
            pitch=user_settings["pitch"],
            speed=user_settings["speed"],
            volume=float(user_settings.get("volume", 0.8)),
            author_prefix=author_prefix,
            discord_created_at=discord_created,
            received_at=t_received,
            queued_at=time.time(),
            speculative_timeout=spec_timeout,
            local_tts_kanji_reading=local_tts_kanji_reading,
            guild_id=message.guild.id,
            pan=self._voice_pan(state, message, guild_settings),
        )

        if record_dedup:
            state.deduplicator.record_added(body_text)

        # 本人限定ボイスクローン: 通常キューの先頭をブロックせず非同期合成 → 完了後末尾投入
        if is_clone_speaker_id(item.speaker_id):
            item.clone_raw_text = getattr(message, "content", "") or ""
            item.laugh_level, item.laugh_has_w = detect_laugh(item.clone_raw_text)
            await self._dispatch_voice_clone_item(message.guild, state, item)
            return

        is_busy = state.is_playing or not state.queue.empty()
        if is_busy:
            await self._share_chunks_for_prefetch(item)
            item.synth_task = safe_create_task(
                self._prefetch_chunks(item, speculative_timeout=spec_timeout),
                name=f"prefetch_chunks_{item.user_id}_{int(time.time()*1000)}"
            )
        else:
            item.synth_task = None

        await state.enqueue_bounded(item)

        if state.play_task is None or state.play_task.done():
            logger.info(f"🔄 [Self-Healing] Playback loop for guild '{message.guild.name}' was inactive. Auto-restarting...")
            state.play_task = safe_create_task(
                self._playback_loop(message.guild, state),
                name=f"playback_loop_{message.guild.id}"
            )

        log_text = f"[{author_prefix}]{body_text}" if author_prefix else body_text
        logger.debug(f"Queued message from {message.author.display_name}: '{log_text}' (Queue size: {state.queue.qsize()})")

    async def _send_translation_reply(
        self, message: discord.Message, out_lang: str, translated_str: str
    ) -> None:
        """翻訳結果を指定フォーマットで通知なしリプライ投稿する共通ヘルパー"""
        try:
            lang_badge = out_lang.upper()
            prefix = f"🌐 `[{lang_badge}]` "
            max_body_len = 1950 - len(prefix)
            body = translated_str
            if len(body) > max_body_len:
                body = body[:max_body_len] + "…"
            await message.reply(
                f"{prefix}{body}",
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except asyncio.CancelledError:
            raise
        except (discord.Forbidden, discord.HTTPException) as e:
            logger.debug(f"[TTSTranslate] Failed to send reply for msg {getattr(message, 'id', '?')}: {e}")
        except Exception as e:
            logger.debug(f"[TTSTranslate] Unexpected reply error: {e}")

    async def _process_foreign_message_translation_and_tts(
        self,
        message: discord.Message,
        state: GuildVCState,
        fallback_cleaned_body: str,
        prepared_text: str,
        target_lang: str,
        reply_enabled: bool,
        guild_settings: Dict[str, Any],
        dict_words: List[Tuple[str, str]],
        ng_words: List[str],
        detected_ng_words: List[str],
        max_length: int,
        read_username: bool,
        t_received: float,
        discord_created: float,
    ) -> None:
        """
        非日本語テキストを Hayamimi POST /api/translate で日本語へ翻訳し、
        日本語読み上げテキストとして再生キュー投入＆翻訳リプライを投稿する。
        失敗・タイムアウト時は原文ベース (fallback_cleaned_body) で読み上げを維持する。
        """
        speak_body = fallback_cleaned_body
        ng_list = list(detected_ng_words)
        try:
            res = await self.hayamimi_translator.translate(
                text=prepared_text,
                target_langs=[target_lang],
                timeout=5.0,
            )
            source_lang, out_lang, translated_text = extract_translation_output(
                res, prepared_text, target_lang
            )

            if translated_text and out_lang:
                if source_lang != "ja" and out_lang == "ja":
                    # 多言語 -> 日本語訳を日本語として読み上げ
                    ja_cleaned = self.text_cleaner.clean(
                        raw_text=translated_text,
                        guild=message.guild,
                        dictionary_entries=dict_words,
                        ng_words=ng_words,
                        max_length=max_length,
                    )
                    if self.text_cleaner.last_detected_ng_words:
                        for w in self.text_cleaner.last_detected_ng_words:
                            if w not in ng_list:
                                ng_list.append(w)
                    if ja_cleaned:
                        speak_body = ja_cleaned
                if reply_enabled:
                    safe_create_task(
                        self._send_translation_reply(message, out_lang, translated_text),
                        name=f"tts_translate_reply_{message.id}"
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"[ForeignTTSTranslate] Translation failed, using fallback text: {e}")

        await self._enqueue_tts_message(
            message=message,
            state=state,
            body_text=speak_body,
            guild_settings=guild_settings,
            dict_words=dict_words,
            ng_words=ng_words,
            detected_ng_words=ng_list,
            read_username=read_username,
            t_received=t_received,
            discord_created=discord_created,
            record_dedup=False,
        )

    async def _translate_and_reply_message(self, message: discord.Message, target_lang: str) -> None:
        """
        投稿メッセージを Hayamimi POST /api/translate で非同期翻訳し、元メッセージへ通知なしリプライを送信する。
        音声合成・VC再生パイプラインを一切ブロックしない独立タスクとして実行される。
        """
        try:
            prepared_text = prepare_text_for_translation(message.content, getattr(message, "guild", None))
            if not prepared_text:
                return

            res = await self.hayamimi_translator.translate(
                text=prepared_text,
                target_langs=[target_lang],
            )
            _, out_lang, translated_str = extract_translation_output(res, prepared_text, target_lang)
            if not out_lang or not translated_str:
                return

            await self._send_translation_reply(message, out_lang, translated_str)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"[TTSTranslate] Unexpected translation error: {e}")

    def _schedule_prewarm_batch(self, guild: discord.Guild, member: discord.Member) -> None:
        """複数ユーザー同時入室時の過負荷を防ぐため、2.0秒のデバウンスバッチで事前ウォームアップをスケジュール"""
        guild_id = guild.id
        if guild_id not in self._pending_prewarm_members:
            self._pending_prewarm_members[guild_id] = set()
        self._pending_prewarm_members[guild_id].add(member.id)

        # すでにバッチ待機タスクが走っていれば追加メンバーも一緒に処理されるため待機
        existing_task = self._prewarm_batch_tasks.get(guild_id)
        if existing_task and not existing_task.done():
            return

        self._prewarm_batch_tasks[guild_id] = safe_create_task(
            self._execute_prewarm_batch(guild),
            name=f"prewarm_batch_guild_{guild_id}"
        )

    async def _execute_prewarm_batch(self, guild: discord.Guild) -> None:
        """2.0秒待機後に蓄積された入室メンバーのモデルウォームアップおよび発言者名事前キャッシュを一括実行"""
        guild_id = guild.id
        try:
            # 2.0秒待機（この間に連続入室したメンバーを1つのバッチに集約）
            await asyncio.sleep(2.0)

            member_ids = list(self._pending_prewarm_members.pop(guild_id, set()))
            if not member_ids:
                return

            logger.info(f"🚀 [Pre-warm Batch] Processing aggregated pre-warm for {len(member_ids)} member(s) in '{guild.name}' (IDs: {member_ids})")

            safe_create_task(
                self._prewarm_voice_clones(guild_id, member_ids), name=f"vc_clone_prewarm_join_{guild_id}"
            )

            # 1. ローカルエンジン起動・外部GPUワーカーへのモデル事前ロード（一括重複排除実行）
            if hasattr(self.tts_manager, "resource_manager") and self.tts_manager.resource_manager:
                await self.tts_manager.resource_manager.prewarm_for_users(guild_id, member_ids)

            # 2. 発言者名（「〇〇さん、」）の事前キャッシュを低優先度（セマフォ直列）で安全に生成
            await asyncio.sleep(1.0)
            for uid in member_ids:
                m = guild.get_member(uid)
                if not m or m.bot:
                    continue
                vc = guild.voice_client
                if not vc or not vc.channel or m not in vc.channel.members:
                    continue

                safe_create_task(
                    self._cache_member_name_prefix(guild, m),
                    name=f"cache_name_{m.id}"
                )
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Error in prewarm batch for guild {guild_id}: {e}")
        finally:
            self._prewarm_batch_tasks.pop(guild_id, None)

    async def _prewarm_voice_clones(self, guild_id: int, member_ids: List[int]) -> None:
        """ボイスクローンを話者にしているメンバーの声を、各推論エンジンへ先に読み込ませる。"""
        client = getattr(self.tts_manager, "voice_clone_client", None)
        if client is None or not client.is_available():
            return
        data_dir = getattr(self.config, "data_dir", None) or str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)
        owners: Set[int] = set()
        for uid in member_ids:
            try:
                settings = await self.db.get_or_create_guild_user_settings(
                    guild_id=guild_id,
                    user_id=uid,
                    available_speaker_ids=list(self.config.voices.keys()),
                    default_pitch=self.config.default_pitch,
                    default_speed=self.config.default_speed,
                )
                spk_id = settings.get("speaker_id")
                if not is_clone_speaker_id(spk_id):
                    continue
                grant = await authorize_clone_use(self.db, spk_id, uid, guild_id=guild_id)
                if grant is None or grant.owner_id in owners:
                    continue
                owners.add(grant.owner_id)
                await client.prewarm_reference(self.db, data_dir, grant.owner_id)
            except Exception as e:
                logger.debug(f"[VoiceClone] Voice preload skipped for member {uid}: {e}")

    def invalidate_author_name_cache(self, guild_id: Optional[int] = None, user_id: Optional[int] = None) -> None:
        """短期の発言者名クリーンキャッシュを即時無効化する"""
        cache = getattr(self, "_author_name_clean_cache", None)
        if not cache:
            return
        if guild_id is None and user_id is None:
            cache.clear()
            return
        target_keys = [
            k for k in list(cache.keys())
            if (guild_id is None or k[0] == guild_id) and (user_id is None or k[1] == user_id)
        ]
        for k in target_keys:
            cache.pop(k, None)

    def schedule_member_name_precache(
        self,
        user_id: int,
        guild_id: Optional[int] = None,
        delay: float = 1.5,
        warmup_model: bool = True,
    ) -> int:
        """設定変更・個人辞書変更後に VC 参加中メンバーの名前プレフィックスをデバウンス再プリキャッシュする"""
        self.invalidate_author_name_cache(guild_id=guild_id, user_id=user_id)
        if not getattr(self, "bot", None):
            return 0
        if not hasattr(self, "_member_name_precache_tasks"):
            self._member_name_precache_tasks = {}

        scheduled = 0
        for guild in getattr(self.bot, "guilds", []) or []:
            if guild_id is not None and guild.id != guild_id:
                continue
            vc = getattr(guild, "voice_client", None)
            ch = getattr(vc, "channel", None) if vc else None
            if not ch:
                continue
            member = guild.get_member(user_id)
            if not member or getattr(member, "bot", False) or member not in getattr(ch, "members", []):
                continue

            key = (guild.id, user_id)
            existing = self._member_name_precache_tasks.get(key)
            if existing and not existing.done():
                existing.cancel()

            async def _runner(g=guild, uid=user_id, task_key=key, wait_s=delay, do_warmup=warmup_model):
                current_task = asyncio.current_task()
                try:
                    if wait_s > 0:
                        await asyncio.sleep(wait_s)
                    vc_now = getattr(g, "voice_client", None)
                    ch_now = getattr(vc_now, "channel", None) if vc_now else None
                    if not ch_now:
                        return
                    m_now = g.get_member(uid)
                    if not m_now or getattr(m_now, "bot", False) or m_now not in getattr(ch_now, "members", []):
                        return
                    if do_warmup:
                        rm = getattr(getattr(self, "tts_manager", None), "resource_manager", None)
                        if rm and hasattr(rm, "prewarm_for_users"):
                            await rm.prewarm_for_users(g.id, [uid])
                        await self._prewarm_voice_clones(g.id, [uid])
                    await self._cache_member_name_prefix(g, m_now)
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.debug(f"Debounced member name precache failed for guild={g.id} user={uid}: {e}")
                finally:
                    if self._member_name_precache_tasks.get(task_key) is current_task:
                        self._member_name_precache_tasks.pop(task_key, None)

            self._member_name_precache_tasks[key] = safe_create_task(
                _runner(),
                name=f"reprecache_name_{guild.id}_{user_id}",
            )
            scheduled += 1
        return scheduled

    def schedule_guild_vc_name_precache(
        self,
        guild_id: int,
        changed_words: Optional[Sequence[str]] = None,
        delay: float = 1.5,
    ) -> int:
        """サーバー辞書変更後に、変更語を含む（または全）VC 参加中メンバーの名前プレフィックスを再プリキャッシュする"""
        self.invalidate_author_name_cache(guild_id=guild_id)
        if not getattr(self, "bot", None):
            return 0
        guild = self.bot.get_guild(guild_id)
        if not guild:
            return 0
        vc = getattr(guild, "voice_client", None)
        ch = getattr(vc, "channel", None) if vc else None
        if not ch:
            return 0

        norm_words: Optional[Set[str]] = None
        if changed_words is not None:
            norm_words = {str(w).strip().lower() for w in changed_words if str(w).strip()}
            if not norm_words:
                return 0

        scheduled = 0
        for member in getattr(ch, "members", []) or []:
            if getattr(member, "bot", False):
                continue
            if norm_words is not None:
                raw_name = str(getattr(member, "display_name", "") or "")
                stripped_name = _RE_STRIP_NAME_BRACKETS.sub("", raw_name).strip()
                raw_l = raw_name.lower()
                stripped_l = stripped_name.lower()
                if not any(w in raw_l or w in stripped_l for w in norm_words):
                    continue
            scheduled += self.schedule_member_name_precache(
                member.id,
                guild_id=guild_id,
                delay=delay,
                warmup_model=False,
            )
        return scheduled

    async def _cache_member_name_prefix(self, guild: discord.Guild, member: discord.Member) -> None:
        """発言者名（「〇〇さん、」）のキャッシュ生成（セマフォで直列化し、通常合成への影響を最小化）"""
        self.invalidate_author_name_cache(guild_id=guild.id, user_id=member.id)
        async with self._name_cache_semaphore:
            try:
                available_speaker_ids = list(self.config.voices.keys())
                settings = await self.db.get_or_create_guild_user_settings(
                    guild_id=guild.id,
                    user_id=member.id,
                    available_speaker_ids=available_speaker_ids,
                    default_pitch=self.config.default_pitch,
                    default_speed=self.config.default_speed
                )
                spk_id = settings.get("speaker_id")
                if not spk_id:
                    return

                raw_display_name = member.display_name
                if settings.get("strip_name_brackets", True):
                    stripped = _RE_STRIP_NAME_BRACKETS.sub("", raw_display_name).strip()
                    if stripped:
                        raw_display_name = stripped
                guild_dict_words, user_dict_words, ng_words, guild_settings = await asyncio.gather(
                    self.db.get_dictionary_words(guild.id),
                    self._get_user_dict_words_safe(member.id),
                    self.db.get_ng_words(guild.id),
                    self.db.get_guild_settings(guild.id, self.config),
                )
                dict_words = self._merge_user_and_guild_dicts(user_dict_words, guild_dict_words)
                cleaned_author = self.text_cleaner.clean(
                    raw_text=raw_display_name,
                    guild=guild,
                    dictionary_entries=dict_words,
                    ng_words=ng_words,
                    max_length=20
                ).replace(" 以下略", "").strip()

                if cleaned_author:
                    # NGワードピー音プレースホルダーが含まれる場合は事前キャッシュを行わない（発言時に動的PCMフィードするため）
                    if TextCleaner.has_beep(cleaned_author):
                        return
                    name_prefix = f"{cleaned_author}、"
                    local_kanji = bool(guild_settings.get("local_tts_kanji_reading", 1))
                    voice_cfg = self.config.voices.get(spk_id)
                    if is_clone_speaker_id(spk_id):
                        logger.debug(f"[Pre-warm] Skipping voice clone speaker '{spk_id}' for member {member.id}.")
                        return
                    provider = getattr(voice_cfg, "provider", "")
                    eff_name_prefix = (
                        self.tts_manager.resolve_cache_text(name_prefix, provider, local_tts_kanji_reading=local_kanji)
                        if hasattr(self.tts_manager, "resolve_cache_text")
                        else name_prefix
                    )
                    # 全文キャッシュの有無を事前チェック（存在すれば合成不要）
                    cache_key = CacheManager.generate_cache_key(
                        speaker_id=spk_id,
                        pitch=settings.get("pitch", "0%"),
                        speed=float(settings.get("speed", 1.0)),
                        text=eff_name_prefix,
                        user_id=member.id
                    )
                    cached = await self.cache_manager.get(cache_key, provider=provider)
                    if cached:
                        logger.debug(f"[Pre-warm] Name prefix '{name_prefix}' already in cache for {member.display_name}")
                        return

                    is_local = (
                        self.tts_manager._is_local_provider(provider)
                        if hasattr(self.tts_manager, "_is_local_provider")
                        else str(provider).lower() in ("voicevox", "sharevox", "coeiroink")
                    )
                    await asyncio.wait_for(
                        self.tts_manager.get_audio_path(
                            user_id=member.id,
                            speaker_id=spk_id,
                            pitch=settings.get("pitch", "0%"),
                            speed=float(settings.get("speed", 1.0)),
                            text=name_prefix,
                            local_tts_kanji_reading=local_kanji,
                            guild_id=guild.id,
                            local_only=is_local,
                        ),
                        timeout=12.0
                    )
                    logger.info(f"✨ [Pre-warm] Cached author prefix for '{member.display_name}': '{name_prefix}' ({spk_id})")
            except asyncio.TimeoutError:
                logger.debug(f"[Pre-warm] Name cache timed out (12s) for member {member.id} ({member.display_name}), skipping pre-warm")
            except Exception as e:
                logger.debug(f"Pre-warm name cache failed for member {member.id}: {e}")

    async def _enqueue_vc_event_announcement(
        self,
        guild: discord.Guild,
        member: discord.Member,
        event_type: str  # "join" または "leave"
    ) -> None:
        """VC入退室イベントのアナウンス音声を再生キューに投入 (announce_vc_events == 1 の場合のみ)"""
        try:
            guild_settings = await self.db.get_guild_settings(guild.id, self.config)
            if not guild_settings.get("announce_vc_events", 0):
                return

            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                return

            state = self.get_guild_state(guild.id)

            # 個人辞書＋サーバー単語辞書を取得して名前に適用
            guild_dict_words, user_dict_words = await asyncio.gather(
                self.db.get_dictionary_words(guild.id),
                self._get_user_dict_words_safe(member.id),
            )
            dict_words = self._merge_user_and_guild_dicts(user_dict_words, guild_dict_words)
            cleaned_name = self.text_cleaner.clean(
                raw_text=member.display_name,
                guild=guild,
                dictionary_entries=dict_words,
                max_length=20
            )
            cleaned_name = cleaned_name.replace(" 以下略", "").strip()
            cleaned_name = _RE_STRIP_TRAILING_BRACKETS.sub("", cleaned_name).strip()
            if not cleaned_name:
                cleaned_name = "誰か"

            action = "入室しました" if event_type == "join" else "退出しました"
            announce_text = f"{cleaned_name}さんが{action}"

            speaker_id = guild_settings.get("default_speaker", self.config.default_speaker)
            if is_clone_speaker_id(speaker_id) or speaker_id not in self.config.voices:
                speaker_id = self.config.default_speaker

            t_now = time.time()
            spec_timeout = float(guild_settings.get("speculative_timeout_seconds", 2.5) or 2.5)
            item = QueueItem(
                text=announce_text,
                user_id=member.id,
                user_name="システム",
                speaker_id=speaker_id,
                pitch="0",
                speed=1.05,
                volume=0.8,
                author_prefix="",
                discord_created_at=t_now,
                received_at=t_now,
                queued_at=t_now,
                speculative_timeout=spec_timeout,
            )

            # キュー待機が生じる場合のみバックグラウンド先行合成
            if state.is_playing or not state.queue.empty():
                await self._share_chunks_for_prefetch(item)
                item.synth_task = safe_create_task(
                    self._prefetch_chunks(item, speculative_timeout=spec_timeout),
                    name=f"prefetch_vc_event_{item.user_id}_{int(t_now*1000)}"
                )
            await state.enqueue_bounded(item)

            if state.play_task is None or state.play_task.done():
                state.play_task = safe_create_task(
                    self._playback_loop(guild, state),
                    name=f"playback_loop_{guild.id}"
                )
            logger.info(f"📢 [VC Event] Queued {event_type} announcement: '{announce_text}' in guild '{guild.name}'")
        except Exception as e:
            logger.warning(f"Failed to queue VC event announcement for {member.display_name}: {e}")

    def _record_voice_flap(self, state: GuildVCState, now: float) -> int:
        """Bot の voice 切断を記録し、直近 FLAP_WINDOW_SECONDS 内の切断回数を返す"""
        if state.last_connected_at and now - state.last_connected_at >= self.FLAP_STABLE_SECONDS:
            # 安定稼働後の切断は新規障害として扱う (前回のバックオフ段階を持ち越さない)
            state.flap_times.clear()
            state.flap_level = 0
            state.flap_gave_up = False
        if not state.flap_times or now - state.flap_times[-1] >= self.FLAP_EVENT_DEBOUNCE_SECONDS:
            state.flap_times.append(now)
        while state.flap_times and now - state.flap_times[0] > self.FLAP_WINDOW_SECONDS:
            state.flap_times.popleft()
        return len(state.flap_times)

    def _is_vc_reconnect_suppressed(self, guild_id: int) -> bool:
        """バックオフ待機中・Give up 中は自動再接続 (AutoJoinReconcile 等) を抑止する"""
        state = self.guild_states.get(guild_id)
        if not state or not state.flap_suppressed_until:
            return False
        if time.time() < state.flap_suppressed_until:
            return True
        state.flap_suppressed_until = 0.0
        if state.flap_gave_up:
            # Give up の抑止期間が明けたので通常運転に戻す
            state.flap_gave_up = False
            state.flap_level = 0
            state.flap_times.clear()
            logger.info(f"[Bot #{self.bot_index}] Voice reconnect suppression expired for guild {guild_id}. Resuming auto-join.")
        return False

    def _log_voice_leave_detail(self, guild: discord.Guild, vc_ch: discord.abc.GuildChannel, state: GuildVCState, flap_count: int, now: float) -> None:
        """切断時の状態を1行で記録 (原因調査用)"""
        try:
            vc = guild.voice_client
            bot_uid = getattr(getattr(self.bot, "user", None), "id", 0) or 0
            close = _LAST_VOICE_CLOSE.get((bot_uid, guild.id)) or _LAST_VOICE_CLOSE.get(guild.id)
            close_txt = (
                f"code={close['code']} reason={close['reason']!r} {now - close['at']:.1f}s ago" if close else "unknown"
            )
            uptime = f"{now - state.last_connected_at:.1f}s" if state.last_connected_at else "n/a"
            vc_txt = "None"
            if vc is not None:
                vc_txt = (
                    f"connected={vc.is_connected()} channel={getattr(getattr(vc, 'channel', None), 'id', None)} "
                    f"latency={getattr(vc, 'latency', float('nan')):.3f}s"
                )
            logger.info(
                f"🔬 [VoiceDiag] Bot #{self.bot_index} leave detail: guild={guild.id} vc={vc_ch.id} humans={self._count_humans(vc_ch)} "
                f"uptime_since_connect={uptime} flaps_in_window={flap_count}/{self.FLAP_THRESHOLD} backoff_level={state.flap_level} "
                f"last_close[{close_txt}] voice_client[{vc_txt}] gateway_latency={self.bot.latency:.3f}s "
                f"endpoint_hint={getattr(getattr(vc, 'ws', None), 'endpoint', None) if vc is not None else None}"
            )
        except Exception as e:
            logger.debug(f"[Bot #{self.bot_index}] Failed to log voice leave detail: {e}")

    async def _handle_voice_flapping(self, guild: discord.Guild, before_channel: discord.abc.GuildChannel) -> None:
        """切断ループ検知時: 段階的に待機を延ばして再接続し、上限に達したら Give up して管理者へ通知する"""
        state = self.get_guild_state(guild.id)
        try:
            level = state.flap_level
            if level >= len(self.FLAP_BACKOFF_SECONDS):
                await self._give_up_voice_flapping(guild, before_channel, state)
                return

            wait = self.FLAP_BACKOFF_SECONDS[level]
            state.flap_level = level + 1
            # 自己切断で発生する leave イベントを無視させ、待機中は AutoJoinReconcile にも触らせない
            state.flap_suppressed_until = time.time() + wait + 15.0
            logger.warning(
                f"🛑 [Bot #{self.bot_index}] Voice flapping in VC '{before_channel.name}' of '{guild.name}' "
                f"({len(state.flap_times)} disconnects within {self.FLAP_WINDOW_SECONDS:.0f}s). "
                f"Backoff {level + 1}/{len(self.FLAP_BACKOFF_SECONDS)}: waiting {wait:.0f}s before reconnecting."
            )
            vc = guild.voice_client
            if vc is not None:
                try:
                    await vc.disconnect(force=True)
                except Exception as e:
                    logger.warning(f"[Bot #{self.bot_index}] Exception while dropping flapping voice client: {e}")
            await asyncio.sleep(wait)
            state.flap_suppressed_until = 0.0

            ch = guild.get_channel(before_channel.id)
            manual = bool(self.bot_pool and self.bot_pool.is_vc_manually_disconnected(guild.id, before_channel.id))
            if not isinstance(ch, (discord.VoiceChannel, discord.StageChannel)) or self._count_humans(ch) == 0 or manual:
                logger.info(f"[Bot #{self.bot_index}] Flapping backoff ended without reconnect (VC empty/removed/manually disconnected).")
                state.flap_level = 0
                state.flap_times.clear()
                return

            bound_text_id = state.bound_text_channel_id or await self._resolve_bound_text_channel(guild, before_channel.id)
            text_ch = guild.get_channel(bound_text_id) if bound_text_id else None
            if not isinstance(text_ch, discord.TextChannel):
                logger.warning(f"[Bot #{self.bot_index}] No bound text channel for VC '{ch.name}'. Cannot reconnect after backoff.")
                return

            try:
                await self.connect_vc(ch, text_ch)
            except VCConnectAborted as e:
                logger.info(f"[Bot #{self.bot_index}] Reconnect after backoff aborted: {e}")
                return
            except Exception as e:
                logger.error(f"[Bot #{self.bot_index}] Reconnect after backoff failed: {e}")
                # 接続自体に失敗した場合は次の段階へ (再帰せずループで処理)
                self._pending_bot_leave_tasks[guild.id] = safe_create_task(
                    self._handle_voice_flapping(guild, before_channel),
                    name=f"verify_bot_leave_{guild.id}_{self.bot_index}"
                )
                return

            logger.info(
                f"✨ [Bot #{self.bot_index}] Reconnected to VC '{ch.name}' of '{guild.name}' after backoff {level + 1}. "
                f"Watching stability for {self.FLAP_STABLE_SECONDS:.0f}s..."
            )
            await asyncio.sleep(self.FLAP_STABLE_SECONDS)
            cur = guild.voice_client
            if cur is not None and cur.is_connected() and state.flap_level > 0:
                logger.info(f"✅ [Bot #{self.bot_index}] Voice connection stable in '{guild.name}'. Flapping resolved.")
                state.flap_level = 0
                state.flap_times.clear()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error in _handle_voice_flapping for guild {guild.id}: {e}")
        finally:
            if self._pending_bot_leave_tasks.get(guild.id) is asyncio.current_task():
                self._pending_bot_leave_tasks.pop(guild.id, None)

    async def _give_up_voice_flapping(self, guild: discord.Guild, before_channel: discord.abc.GuildChannel, state: GuildVCState) -> None:
        """バックオフ再接続でも回復しない場合: VCから退出し、一定時間自動再接続を止めて管理者へ通知"""
        state.flap_gave_up = True
        state.flap_suppressed_until = time.time() + self.FLAP_GIVEUP_SECONDS
        close = _LAST_VOICE_CLOSE.get(guild.id)
        close_txt = f"code={close['code']} reason={close['reason']!r}" if close else "unknown"
        logger.error(
            f"❌ [Bot #{self.bot_index}] Giving up on VC '{before_channel.name}' of '{guild.name}': voice keeps disconnecting "
            f"even after {len(self.FLAP_BACKOFF_SECONDS)} backoff reconnects (last close: {close_txt}). "
            f"Auto reconnect suppressed for {self.FLAP_GIVEUP_SECONDS / 60:.0f} min."
        )
        try:
            await self.disconnect_vc(guild)
        except Exception as e:
            logger.warning(f"[Bot #{self.bot_index}] Exception while disconnecting on give-up: {e}")
        alert_service.notify(
            title="[ERROR] VC接続が回復しないため自動再接続を停止",
            message=(
                f"Bot #{self.bot_index} が VC「{before_channel.name}」(サーバー: {guild.name}) で切断を繰り返し、"
                f"段階的な再接続でも回復しなかったため退出しました。{self.FLAP_GIVEUP_SECONDS / 60:.0f}分間は自動参加を停止します。"
            ),
            category=CATEGORY_BOT,
            severity=SEVERITY_ERROR,
            details=f"last voice close: {close_txt}",
            guild_id=guild.id,
        )

    async def _handle_bot_voice_leave(self, guild: discord.Guild, before_channel: discord.abc.GuildChannel) -> None:
        """Bot自身がVCから退出したイベントの検証（回線瞬断再接続と管理者キックの分離調停）"""
        try:
            # 3.5秒待機して discord.py の VoiceClient 再接続処理の成否を待つ
            await asyncio.sleep(3.5)

            vc = guild.voice_client
            # 1. すでに再接続が成功している、または接続処理中であれば何もしない
            if vc and (vc.is_connected() or getattr(vc, "_connecting", False)):
                ch_name = vc.channel.name if vc.channel else "unknown"
                logger.info(f"✨ [Bot #{self.bot_index}] Voice connection preserved/reconnected to '{ch_name}' in '{guild.name}'. Cleanup aborted.")
                return

            # 2. まだ再接続できていない場合、VCに人間が残っているかチェック
            ch = guild.get_channel(before_channel.id) if hasattr(before_channel, "id") else None
            human_count = len([m for m in ch.members if not m.bot]) if ch and hasattr(ch, "members") else 0

            if human_count > 0:
                # 人間がまだVCにいる！これは管理者キックではなく一時的な回線切断事故。
                # セッションを破棄せず、自動再接続を試みる
                logger.warning(
                    f"🚨 [Bot #{self.bot_index}] Disconnected from VC '{before_channel.name}' in '{guild.name}', but {human_count} human(s) still present! "
                    f"Attempting self-healing auto-reconnect..."
                )
                state = self.get_guild_state(guild.id)
                bound_text_id = state.bound_text_channel_id
                if not bound_text_id:
                    bound_text_id = await self._resolve_bound_text_channel(guild, before_channel.id)
                text_ch = guild.get_channel(bound_text_id) if bound_text_id else None

                if ch and text_ch and isinstance(ch, (discord.VoiceChannel, discord.StageChannel)) and isinstance(text_ch, discord.TextChannel):
                    try:
                        await self.connect_vc(ch, text_ch)
                        logger.info(f"✨ [Bot #{self.bot_index}] Auto-reconnected to VC '{ch.name}' in '{guild.name}' successfully.")
                        return
                    except Exception as e:
                        logger.error(f"[Bot #{self.bot_index}] Failed to auto-reconnect to VC '{ch.name}': {e}")
                return

            # 3. 人間が0人、または再接続不要の場合のみ正式クリーンアップ
            logger.info(
                f"🛑 [Bot #{self.bot_index}] Confirmed disconnection from VC '{before_channel.name}' in '{guild.name}' (0 humans). Cleaning up..."
            )
            await self.disconnect_vc(guild)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error in _handle_bot_voice_leave for guild {guild.id}: {e}")
        finally:
            self._pending_bot_leave_tasks.pop(guild.id, None)

    async def _auto_join_reconcile_loop(self) -> None:
        """自動参加対象VCの定期整合性チェック（人がいるのにBotがいないVCへ自動接続）"""
        await self.bot.wait_until_ready()
        logger.info(f"🚀 [AutoJoinReconcile] Started auto-join reconcile loop on Bot #{self.bot_index}")
        while not self.bot.is_closed():
            try:
                await asyncio.sleep(15)  # 15秒周期で走査
                if self.bot_index != 1:  # 1号機のみが集中調停
                    continue

                for guild in list(self.bot.guilds):
                    guild_settings = await self.db.get_guild_settings(guild.id, self.config)
                    pairs = guild_settings.get("auto_join_pairs", [])
                    if not pairs:
                        avc = int(guild_settings.get("auto_join_vc_id", 0) or 0)
                        atxt = int(guild_settings.get("auto_join_text_channel_id", 0) or 0)
                        if avc > 0 and atxt > 0:
                            pairs = [{"vc_id": avc, "text_id": atxt}]

                    for p in pairs:
                        target_vc_id = int(p.get("vc_id", 0))
                        target_text_id = int(p.get("text_id", 0))
                        if not target_vc_id or not target_text_id:
                            continue

                        vc_ch = guild.get_channel(target_vc_id)
                        if not isinstance(vc_ch, (discord.VoiceChannel, discord.StageChannel)):
                            continue

                        # 人間（非Bot）がいるか？
                        human_count = len([m for m in vc_ch.members if not m.bot])
                        if human_count == 0:
                            # 通話終了: 手動切断フラグをリセット (次回新しい通話時には再度自動参加可能に)
                            if self.bot_pool:
                                self.bot_pool.clear_vc_manual_disconnect(guild.id, target_vc_id)
                            continue

                        # 切断ループのバックオフ中・Give up 中は自動参加しない
                        flap_cogs = [self] + [
                            b.get_cog("VCHandlerCog") for b in (self.bot_pool.bots.values() if self.bot_pool else [])
                        ]
                        if any(c is not None and c._is_vc_reconnect_suppressed(guild.id) for c in flap_cogs):
                            continue

                        # 手動切断されたVCは、通話が終了する（人間が0人になる）まで自動再接続を抑止
                        if self.bot_pool and self.bot_pool.is_vc_manually_disconnected(guild.id, target_vc_id):
                            continue

                        # すでに自プールのBotが接続中またはインフライト接続中か？
                        if self.bot_pool:
                            if self.bot_pool.find_connected_or_connecting_bot_in_vc(guild.id, target_vc_id):
                                continue
                        else:
                            vc = guild.voice_client
                            if vc and vc.is_connected() and vc.channel and vc.channel.id == target_vc_id:
                                continue

                        # 人がいるのにBotがいない！空いているBotを探索
                        assigned_idx = 1
                        assigned_bot = None
                        if self.bot_pool:
                            avail = self.bot_pool.find_available_bot(guild.id, target_vc_id=target_vc_id)
                            if avail:
                                assigned_idx, assigned_bot = avail
                            else:
                                continue
                        else:
                            if guild.voice_client is None or not guild.voice_client.is_connected():
                                assigned_bot = self.bot
                                assigned_idx = 1

                        if not assigned_bot:
                            continue

                        target_vc_cog = assigned_bot.get_cog("VCHandlerCog") if assigned_bot else self
                        target_guild = assigned_bot.get_guild(guild.id) if assigned_bot else guild
                        bot_vc = target_guild.get_channel(target_vc_id) if target_guild else vc_ch
                        bot_text = target_guild.get_channel(target_text_id) if target_guild else guild.get_channel(target_text_id)

                        if isinstance(bot_vc, (discord.VoiceChannel, discord.StageChannel)) and isinstance(bot_text, discord.TextChannel):
                            logger.info(
                                f"🔄 [AutoJoinReconcile] Detected {human_count} human(s) in auto-join VC '{bot_vc.name}' of '{guild.name}' without Bot. "
                                f"Auto-joining with Bot #{assigned_idx} (bound text: #{bot_text.name})..."
                            )
                            try:
                                await target_vc_cog.connect_vc(bot_vc, bot_text)
                            except VCConnectAborted as e:
                                logger.info(f"[AutoJoinReconcile] Join to VC '{bot_vc.name}' with Bot #{assigned_idx} cancelled: {e}")
                                continue
                            except Exception as e:
                                logger.error(f"[AutoJoinReconcile] Failed to join VC '{bot_vc.name}' with Bot #{assigned_idx}: {e}")
                                continue

                            bot_label = f" (Bot {assigned_idx}号機)" if self.bot_pool and len(self.bot_pool.tokens) > 1 else ""
                            embed = discord.Embed(
                                title=f"🔊 ボイスチャンネル自動接続完了{bot_label}",
                                description=(
                                    f"**{bot_vc.name}** に自動接続しました！\n"
                                    f"**#{bot_text.name}** のテキストを読み上げます。\n\n"
                                    f"💡 Webダッシュボードから声質のカスタマイズや単語辞書の登録が可能です。"
                                ),
                                color=discord.Color.green()
                            )
                            try:
                                from src.cogs.commands import WebDashboardButtonView
                                view = WebDashboardButtonView(assigned_bot or self.bot, label="Webダッシュボードにログイン")
                                await bot_text.send(embed=embed, view=view)
                            except Exception as e:
                                logger.warning(f"[AutoJoinReconcile] Failed to send announcement in {bot_text.name}: {e}")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in _auto_join_reconcile_loop: {e}")

    # --- 自動参加・自動退出イベント ---

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState
    ) -> None:
        guild = member.guild

        # 0. Bot自身のボイス状態更新ハンドリング (管理者による強制移動・キック対応)
        if self.bot.user and member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                # Discordの回線瞬断やVoice WebSocket再接続中の一時的イベントを誤認しないよう、
                # 即時切断せず遅延検証を行う
                vc_ch = before.channel
                flap_state = self.get_guild_state(guild.id)
                now = time.time()
                if now < flap_state.flap_suppressed_until:
                    # バックオフ待機中・Give up 中の切断 (自己切断を含む) は再接続させない
                    logger.info(
                        f"⏸️ [Bot #{self.bot_index}] Voice leave event from VC '{vc_ch.name}' in '{guild.name}' ignored "
                        f"(reconnect suppressed for {flap_state.flap_suppressed_until - now:.0f}s more)."
                    )
                    return
                flap_count = self._record_voice_flap(flap_state, now)
                is_flapping = flap_count >= self.FLAP_THRESHOLD or flap_state.flap_level > 0
                logger.info(
                    f"⚠️ [Bot #{self.bot_index}] Received voice leave event from VC '{vc_ch.name}' in '{guild.name}'. "
                    f"{'Voice connection is flapping' if is_flapping else 'Verifying if temporary reconnection'}..."
                )
                self._log_voice_leave_detail(guild, vc_ch, flap_state, flap_count, now)
                prev_task = self._pending_bot_leave_tasks.get(guild.id)
                if prev_task and not prev_task.done():
                    prev_task.cancel()
                handler = self._handle_voice_flapping(guild, vc_ch) if is_flapping else self._handle_bot_voice_leave(guild, vc_ch)
                self._pending_bot_leave_tasks[guild.id] = safe_create_task(
                    handler,
                    name=f"verify_bot_leave_{guild.id}_{self.bot_index}"
                )
            elif after.channel is not None and before.channel is not None and before.channel.id != after.channel.id:
                # 管理者等により別VCへ強制移動された
                logger.info(
                    f"🔀 [Bot #{self.bot_index}] Moved to VC '{after.channel.name}' in '{guild.name}'. Updating state..."
                )
                state = self.get_guild_state(guild.id)
                # ペア設定があるか確認
                new_text_id = await self._resolve_bound_text_channel(guild, after.channel.id)
                if new_text_id:
                    state.bound_text_channel_id = new_text_id
                    new_text_ch = guild.get_channel(new_text_id)
                    if new_text_ch and isinstance(new_text_ch, discord.TextChannel):
                        try:
                            embed = discord.Embed(
                                title=f"🔀 ボイスチャンネル移動検知 (Bot #{self.bot_index})",
                                description=(
                                    f"**{after.channel.name}** への移動に伴い、"
                                    f"読み上げ対象チャンネルを **#{new_text_ch.name}** に切り替えました。"
                                ),
                                color=discord.Color.blue()
                            )
                            safe_create_task(
                                new_text_ch.send(embed=embed),
                                name=f"announce_move_{guild.id}_{int(time.time()*1000)}"
                            )
                        except Exception as e:
                            logger.warning(f"Failed to send text channel switch announcement: {e}")

                # DBセッション情報更新
                if state.bound_text_channel_id:
                    await self.db.save_active_vc(
                        guild.id, after.channel.id, state.bound_text_channel_id, bot_index=self.bot_index
                    )
                # ニックネーム同期
                self.schedule_nickname_sync(guild)
            return

        if member.bot:
            return

        # メンバー情報＆アバターキャッシュを非同期で更新 (複数Bot重複排除のため代表1台のみ実行)
        if self._is_designated_guild_cache_bot(guild.id):
            safe_create_task(
                cache_member_info_and_avatar(self.db, member, guild_id=guild.id, is_in_guild=True),
                name=f"cache_avatar_vs_{member.id}"
            )

        # 1. 自動退出判定: Botが参加中のVCから人間が0人になったら退出
        vc: Optional[discord.VoiceClient] = guild.voice_client

        if vc and vc.channel:
            live_vc_ch = self._resolve_live_channel(guild, vc.channel, vc=vc) or vc.channel
            # Bot以外の非Botメンバー数をカウント
            human_members = [m for m in live_vc_ch.members if not m.bot]
            if len(human_members) == 0:
                logger.info(f"No human members left in VC '{live_vc_ch.name}' of '{guild.name}'. Auto-disconnecting...")
                if self.bot_pool:
                    self.bot_pool.clear_vc_manual_disconnect(guild.id, live_vc_ch.id)
                await self.disconnect_vc(guild)
                return

            # ユーザーがBotと同じVCに入室した瞬間なら先行プリウォーム＆名前事前キャッシュをバッチ実行 (2.0秒デバウンス)
            if after.channel and after.channel.id == live_vc_ch.id and (before.channel is None or before.channel.id != after.channel.id):
                self._schedule_prewarm_batch(guild, member)
                safe_create_task(self.sync_voice_clone_collection(guild), name=f"vc_clone_sync_join_{guild.id}")
                # VC入室アナウンス (announce_vc_events == 1 の場合のみ)
                safe_create_task(
                    self._enqueue_vc_event_announcement(guild, member, "join"),
                    name=f"vc_announce_join_{member.id}_{int(time.time()*1000)}"
                )

            # ユーザーがBotと同じVCから退出した瞬間（かつまだ人間が残っている）
            elif before.channel and before.channel.id == live_vc_ch.id and (after.channel is None or after.channel.id != live_vc_ch.id):
                safe_create_task(self.sync_voice_clone_collection(guild), name=f"vc_clone_sync_leave_{guild.id}")
                # VC退出アナウンス (announce_vc_events == 1 の場合のみ)
                safe_create_task(
                    self._enqueue_vc_event_announcement(guild, member, "leave"),
                    name=f"vc_announce_leave_{member.id}_{int(time.time()*1000)}"
                )
        else:
            # VoiceClient が未保持のまま Gateway ボイスステートだけ残っているゴースト接続時の無人退出
            me = getattr(guild, "me", None) or (
                guild.get_member(self.bot.user.id)
                if getattr(self, "bot", None) and getattr(self.bot, "user", None) and hasattr(guild, "get_member")
                else None
            )
            ghost_ch = getattr(getattr(me, "voice", None), "channel", None)
            if ghost_ch is not None:
                live_ghost_ch = self._resolve_live_channel(guild, ghost_ch) or ghost_ch
                ghost_id = getattr(live_ghost_ch, "id", None)
                is_connecting = bool(self.bot_pool and ghost_id is not None and self.bot_pool.is_vc_connecting(guild.id, ghost_id))
                if not is_connecting and self._count_humans(live_ghost_ch) == 0:
                    logger.info(f"No human members left in ghost VC '{live_ghost_ch.name}' of '{guild.name}'. Auto-disconnecting...")
                    if self.bot_pool and ghost_id is not None:
                        self.bot_pool.clear_vc_manual_disconnect(guild.id, ghost_id)
                    await self.disconnect_vc(guild)
                    return

        # 人間がVCから退出した際、もしそのVCの人間が0人になっていれば手動切断フラグをリセット (通話セッション終了)
        if before.channel and (after.channel is None or before.channel.id != after.channel.id):
            remaining = [m for m in before.channel.members if not m.bot]
            if len(remaining) == 0 and self.bot_pool:
                self.bot_pool.clear_vc_manual_disconnect(guild.id, before.channel.id)

        # 2. 自動参加判定: メインBot (1号機) が集中監視し、空いている号機を動的アサイン
        if self.bot_index == 1:
            # ユーザーがVCに参加した瞬間 (before と after でチャンネルが異なる)
            if after.channel and (before.channel is None or before.channel.id != after.channel.id):
                guild_settings = await self.db.get_guild_settings(guild.id, self.config)
                pairs = guild_settings.get("auto_join_pairs", [])
                if not pairs:
                    avc = int(guild_settings.get("auto_join_vc_id", 0) or 0)
                    atxt = int(guild_settings.get("auto_join_text_channel_id", 0) or 0)
                    if avc > 0 and atxt > 0:
                        pairs = [{"vc_id": avc, "text_id": atxt}]

                matched_pair = None
                for p in pairs:
                    if int(p.get("vc_id", 0)) == after.channel.id:
                        matched_pair = p
                        break

                if matched_pair:
                    target_text_id = int(matched_pair.get("text_id", 0))
                    target_vc_id = after.channel.id

                    # 手動切断により抑止中かチェック (通話中に /leave された場合は通話終了まで再入室しない)
                    if self.bot_pool and self.bot_pool.is_vc_manually_disconnected(guild.id, target_vc_id):
                        logger.debug(f"[AutoJoin] Auto-join suppressed for VC {target_vc_id} in '{guild.name}' (manually disconnected).")
                        return

                    # 対象VCにいずれかのBotがすでに接続中、またはインフライト接続中かチェック
                    already_connected = False
                    if self.bot_pool:
                        if self.bot_pool.find_connected_or_connecting_bot_in_vc(guild.id, target_vc_id):
                            already_connected = True
                    else:
                        if vc is not None and vc.is_connected() and vc.channel and vc.channel.id == target_vc_id:
                            already_connected = True

                    if not already_connected:
                        assigned_bot = None
                        assigned_idx = 1
                        if self.bot_pool:
                            avail = self.bot_pool.find_available_bot(guild.id, target_vc_id=target_vc_id)
                            if avail:
                                assigned_idx, assigned_bot = avail
                            else:
                                logger.warning(f"All bots in pool are busy. Cannot auto-join VC '{after.channel.name}' in '{guild.name}'.")
                        else:
                            if vc is None or not vc.is_connected():
                                assigned_bot = self.bot
                                assigned_idx = 1

                        if assigned_bot:
                            target_vc_cog = assigned_bot.get_cog("VCHandlerCog") if assigned_bot else self
                            target_guild = assigned_bot.get_guild(guild.id) if assigned_bot else guild
                            bot_vc = target_guild.get_channel(target_vc_id) if target_guild else after.channel
                            bot_text = target_guild.get_channel(target_text_id) if target_guild else guild.get_channel(target_text_id)

                            if isinstance(bot_vc, (discord.VoiceChannel, discord.StageChannel)) and isinstance(bot_text, discord.TextChannel):
                                logger.info(
                                    f"User {member.display_name} joined auto-join target VC '{bot_vc.name}' in '{guild.name}'. "
                                    f"Auto-joining with Bot #{assigned_idx} (bound text: #{bot_text.name})..."
                                )
                                try:
                                    await target_vc_cog.connect_vc(bot_vc, bot_text)
                                except VCConnectAborted as e:
                                    logger.info(f"Auto-join to VC '{bot_vc.name}' with Bot #{assigned_idx} cancelled: {e}")
                                    return
                                except Exception as e:
                                    logger.error(
                                        f"Failed to auto-join VC '{bot_vc.name}' with Bot #{assigned_idx}: {e}"
                                    )
                                    return

                            bot_label = f" (Bot {assigned_idx}号機)" if self.bot_pool and len(self.bot_pool.tokens) > 1 else ""
                            embed = discord.Embed(
                                title=f"🔊 ボイスチャンネル自動接続完了{bot_label}",
                                description=(
                                    f"**{bot_vc.name}** に自動接続しました！\n"
                                    f"**#{bot_text.name}** のテキストを読み上げます。\n\n"
                                    f"💡 Webダッシュボードから声質のカスタマイズや単語辞書の登録が可能です。"
                                ),
                                color=discord.Color.green()
                            )
                            try:
                                from src.cogs.commands import WebDashboardButtonView
                                view = WebDashboardButtonView(assigned_bot or self.bot, label="Webダッシュボードにログイン")
                                await bot_text.send(embed=embed, view=view)
                            except Exception as e:
                                logger.warning(f"Failed to send auto-join announcement in {bot_text.name}: {e}")

    # --- ボイスクローン退出・キック時即時削除リスナー ---

    async def _clone_speaker_name(self, guild: discord.Guild, grant: CloneGrant) -> str:
        """レイテンシモニターに表示する、マイボイス・共有ボイス・カスタム音声の名前"""
        try:
            if grant.is_custom:
                return str((await self.db.get_custom_voice(grant.owner_id) or {}).get("name") or "カスタム音声")
            if grant.is_owner:
                return "マイボイス"
            owner = guild.get_member(grant.owner_id)
            return f"{owner.display_name}さんの声" if owner else "共有マイボイス"
        except Exception as e:
            logger.debug(f"[VoiceClone] Speaker name lookup failed: {e}")
            return "ボイスクローン"

    async def _dispatch_voice_clone_item(
        self,
        guild: discord.Guild,
        state: GuildVCState,
        item: QueueItem,
    ) -> None:
        """ボイスクローン発話をキュー外で非同期合成 (60s 上限) し、完了後に末尾へ安全投入する。"""
        fallback_spk = getattr(self.config, "default_speaker", "nanami")
        data_dir = getattr(self.config, "data_dir", None) or str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)
        if not VoiceCloneCrypto(data_dir=data_dir).is_enabled() or not hasattr(self.db, "is_voice_clone_active_for_epoch"):
            item.speaker_id = fallback_spk
            item.text = strip_style_marks(item.text)
            await state.enqueue_bounded(item)
            if state.play_task is None or state.play_task.done():
                state.play_task = safe_create_task(self._playback_loop(guild, state), name=f"playback_loop_{guild.id}")
            return

        grant = await authorize_clone_use(
            self.db,
            item.speaker_id,
            item.user_id,
            guild_id=guild.id,
        )
        if grant is None:
            item.speaker_id = fallback_spk
            item.text = strip_style_marks(item.text)
            await state.enqueue_bounded(item)
            if state.play_task is None or state.play_task.done():
                state.play_task = safe_create_task(self._playback_loop(guild, state), name=f"playback_loop_{guild.id}")
            return

        prof_epoch = grant.epoch
        prof_share_epoch = grant.share_epoch
        # U1-A: 他者による共有クローン利用時は read_username=False でも発言者名プレフィックスを強制設定
        # (管理者登録のカスタム音声は特定メンバーの声ではないため、通常の話者と同じ扱い)
        if not grant.is_owner and not grant.is_custom:
            if not item.author_prefix:
                name, _ = TextCleaner.apply_ng_words(item.user_name, await self.db.get_ng_words(guild.id))
                item.author_prefix = f"{name.strip()}さんから、"
            announced_set = getattr(self, "_vc_shared_announced_guilds", None)
            if announced_set is None:
                announced_set = set()
                self._vc_shared_announced_guilds = announced_set
            if guild.id not in announced_set and state.text_channel is not None:
                announced_set.add(guild.id)
                safe_create_task(
                    state.text_channel.send(
                        "🔊 共有マイボイス（合成音声）が利用されています。発言者名は既定話者で読み上げられます。"
                    ),
                    name=f"vc_shared_notice_{guild.id}",
                )

        item.clone_speaker_name = await self._clone_speaker_name(guild, grant)
        guild_epoch = state.queue_epoch
        base_timeout = float(getattr(self.config, "voice_clone_timeout_seconds", 60.0) or 60.0)
        timeout_sec = (max(base_timeout, 120.0) if grant.cloud_inference_allowed else max(base_timeout, 60.0)) + 5.0

        def _use_fallback_speaker() -> None:
            item.speaker_id = fallback_spk
            item.text = strip_style_marks(item.text)  # 既定の話者が「小声」などの印を読み上げないようにする
            item.pre_synthesized_audio_path = None
            item.clone_profile_epoch = None
            item.clone_share_epoch = None
            item.clone_failed = True
            item.queued_at = time.time()  # 失敗した合成にかかった時間を順番待ちに含めない

        async def _synth_and_enqueue() -> None:
            cur_task = asyncio.current_task()
            t_synth = time.time()
            if item.laugh_level > 0:
                try:
                    # この合成タスク内だけで有効 (他の発言には影響しない)
                    CURRENT_LAUGH_PLAN.set(
                        await build_laugh_plan(
                            self.db, grant.owner_id, item.laugh_level, item.laugh_has_w, is_owner=grant.is_owner
                        )
                    )
                except Exception as e:
                    logger.warning(f"[VoiceClone] Laugh plan skipped: {e}")
            try:
                CURRENT_MOOD.set(
                    resolve_mood(
                        await self.db.get_voice_clone_profile(grant.owner_id),
                        item.clone_raw_text,
                        laughing=CURRENT_LAUGH_PLAN.get() is not None,
                    )
                )
            except Exception as e:
                logger.warning(f"[VoiceClone] Tension setting skipped: {e}")
            try:
                audio_path, meta = await asyncio.wait_for(
                    get_audio_with_meta(
                        self.tts_manager,
                        user_id=item.user_id,
                        speaker_id=item.speaker_id,
                        pitch=item.pitch,
                        speed=item.speed,
                        text=item.text,
                        author_prefix=item.author_prefix,
                        local_tts_kanji_reading=item.local_tts_kanji_reading,
                        guild_id=guild.id,
                        clone_epoch=prof_epoch,
                        clone_share_epoch=prof_share_epoch,
                    ),
                    timeout=timeout_sec,
                )
                item.clone_synth_ms = (time.time() - t_synth) * 1000.0
                # キュー世代変化 (/clear・切断) を検知したら投入せず破棄
                if state.queue_epoch != guild_epoch:
                    logger.debug(f"[VoiceClone] Discarding stale clone item after queue clear/disconnect (guild={guild.id})")
                    return
                if not meta.get("is_fallback"):
                    # 3時点検証 #2: キュー投入直前に同意撤回・共有 OFF・epoch を再確認
                    still_grant = await authorize_clone_use(
                        self.db,
                        item.speaker_id,
                        item.user_id,
                        guild_id=guild.id,
                        expected_epoch=prof_epoch,
                        expected_share_epoch=prof_share_epoch,
                    )
                    if still_grant is None:
                        logger.info(f"[VoiceClone] Discarding revoked clone item before enqueue (user={item.user_id})")
                        return
                    item.pre_synthesized_audio_path = str(audio_path)
                    item.clone_profile_epoch = prof_epoch
                    item.clone_share_epoch = prof_share_epoch
                    item.clone_meta = dict(meta)
                    if is_whisper_only(item.text):
                        item.volume *= WHISPER_VOLUME
                else:
                    _use_fallback_speaker()
            except asyncio.CancelledError:
                raise
            except (asyncio.TimeoutError, PermissionError, Exception) as err:
                if state.queue_epoch != guild_epoch:
                    return
                logger.warning(f"[VoiceClone] Async synth failed/timed out ({err}); falling back to '{fallback_spk}'.")
                item.clone_synth_ms = (time.time() - t_synth) * 1000.0
                _use_fallback_speaker()
            finally:
                if cur_task is not None:
                    state.pending_clone_tasks.discard(cur_task)

            if state.queue_epoch != guild_epoch:
                return
            await state.enqueue_bounded(item)
            if state.play_task is None or state.play_task.done():
                state.play_task = safe_create_task(
                    self._playback_loop(guild, state),
                    name=f"playback_loop_{guild.id}",
                )

        task = safe_create_task(_synth_and_enqueue(), name=f"voice_clone_synth_{guild.id}_{item.user_id}")
        state.pending_clone_tasks.add(task)

    def _make_clone_pcm_tap(self, guild: discord.Guild):
        loop = getattr(getattr(guild, "voice_client", None), "loop", None) or getattr(self.bot, "loop", None)
        gid = guild.id
        collector = self.voice_clone_collector

        def _tap(user_id: int, ssrc: int, pcm: bytes, now: float, other_active: int) -> None:
            collector.on_verified_pcm(gid, user_id, ssrc, pcm, now, other_active, loop=loop)

        return _tap

    def _make_clone_transcript_hook(self, guild_id: int):
        gid = int(guild_id)
        collector = self.voice_clone_collector
        hooks = getattr(self, "_vc_clone_transcript_hooks", None)
        if hooks is None:
            hooks = {}
            self._vc_clone_transcript_hooks = hooks
        if gid in hooks:
            return hooks[gid]

        def _hook(user_id: int, text: str, ts: float) -> None:
            if hasattr(collector, "record_hayamimi_transcript"):
                collector.record_hayamimi_transcript(gid, user_id, text, ts)

        hooks[gid] = _hook
        return _hook

    async def stop_voice_clone_collection(self, guild_id: int) -> None:
        """指定ギルドの軽量収集レシーバー停止とバッファ破棄"""
        gid = int(guild_id)
        collector = getattr(self, "voice_clone_collector", None)
        if collector is not None:
            collector.clear_guild_session(gid)
        # 既存 STT レシーバーに相乗りしているタップも解除
        try:
            from src.stt.manager import STTManager
            stt_mgr = STTManager.get_instance()
            if stt_mgr:
                rec, _ = stt_mgr.get_session_pair(gid, bot_index=self.bot_index)
                if rec and hasattr(rec, "set_pcm_tap_callback"):
                    rec.set_pcm_tap_callback(None)
        except Exception:
            pass
        light_rec = getattr(self, "_vc_clone_receivers", {}).pop(gid, None)
        if light_rec is not None:
            try:
                await light_rec.stop()
            except Exception:
                pass

    async def _vc_clone_flush_loop(self) -> None:
        """1秒周期で無音終了・enroll タイムアウトしたバッファをイベントループ上で安全に確定する (H2/H3)。"""
        try:
            while True:
                await asyncio.sleep(1.0)
                collector = getattr(self, "voice_clone_collector", None)
                if collector is None:
                    break
                try:
                    collector.flush_expired(loop=asyncio.get_running_loop())
                except Exception as e:
                    logger.debug(f"[VoiceClone] flush_expired error: {e}")
                if not collector.has_active_work() and not getattr(self, "_vc_clone_receivers", None):
                    break
        except asyncio.CancelledError:
            pass

    def _ensure_vc_clone_flush_task(self) -> None:
        t = getattr(self, "_vc_clone_flush_task", None)
        if t is None or t.done():
            self._vc_clone_flush_task = safe_create_task(
                self._vc_clone_flush_loop(),
                name=f"vc_clone_flush_bot{self.bot_index}"
            )

    async def sync_voice_clone_collection(self, guild: discord.Guild) -> bool:
        """VC 内に同意済み・自動収集 ON の人間が居る場合のみ音声収集タップを有効化する。"""
        data_dir = getattr(self.config, "data_dir", None) or str(Path(getattr(self.config, "db_path", "data/bot.db")).parent)
        if not VoiceCloneCrypto(data_dir=data_dir).is_enabled():
            return False
        vc = getattr(guild, "voice_client", None)
        if not vc or not vc.is_connected() or not getattr(vc, "channel", None):
            await self.stop_voice_clone_collection(guild.id)
            return False
        if not hasattr(self.db, "get_voice_clone_profile"):
            return False

        eligible: Set[int] = set()
        for m in getattr(vc.channel, "members", []) or []:
            if getattr(m, "bot", False):
                continue
            uid = getattr(m, "id", None)
            if not uid:
                continue
            try:
                prof = await self.db.get_voice_clone_profile(uid)
                if (
                    prof
                    and prof.get("status") in ("collecting", "pending_approval", "active")
                    and bool(prof.get("auto_collect_enabled", 0))
                    and prof.get("wrapped_dek")
                ):
                    eligible.add(int(uid))
            except Exception:
                continue

        self.voice_clone_collector.set_eligible_users(guild.id, eligible)
        has_enroll = any(k[0] == guild.id for k in getattr(self.voice_clone_collector, "_enroll_targets", {}))
        if not eligible and not has_enroll:
            await self.stop_voice_clone_collection(guild.id)
            return False

        tap_cb = self._make_clone_pcm_tap(guild)
        # 1. STT レシーバー稼働中なら相乗りして二重フックを回避
        try:
            from src.stt.manager import STTManager
            stt_mgr = STTManager.get_instance()
            if stt_mgr and stt_mgr.is_active(guild.id, bot_index=self.bot_index):
                rec, disp = stt_mgr.get_session_pair(guild.id, bot_index=self.bot_index)
                if rec and hasattr(rec, "set_pcm_tap_callback"):
                    rec.set_pcm_tap_callback(tap_cb)
                    if disp and hasattr(disp, "set_transcript_hook"):
                        disp.set_transcript_hook(self._make_clone_transcript_hook(guild.id))
                    if hasattr(self.voice_clone_collector, "set_guild_tap_mode"):
                        self.voice_clone_collector.set_guild_tap_mode(guild.id, "stt_piggyback")
                    self._ensure_vc_clone_flush_task()
                    await self._announce_voice_clone_recording_once(guild)
                    return True
        except Exception:
            pass

        # 2. STT 未稼働時は Hayamimi 非接続の軽量受信機を起動
        if guild.id not in self._vc_clone_receivers:
            import src.stt.voice_receiver as vr_mod
            light_rec = vr_mod.VoiceStreamReceiver(
                voice_client=vc,
                dispatcher=None,
                gateway_url="",
                hayamimi_enabled=False,
                pcm_tap_callback=tap_cb,
            )
            ok = await light_rec.start()
            if ok:
                self._vc_clone_receivers[guild.id] = light_rec
                if hasattr(self.voice_clone_collector, "set_guild_tap_mode"):
                    self.voice_clone_collector.set_guild_tap_mode(guild.id, "light_receiver")
                self._ensure_vc_clone_flush_task()
                await self._announce_voice_clone_recording_once(guild)
            return ok
        self._ensure_vc_clone_flush_task()
        return True

    async def _announce_voice_clone_recording_once(self, guild: discord.Guild) -> None:
        # 既定はサイレント (VOICE_CLONE_ANNOUNCE_COLLECTION=channel 指定時のみチャンネル告知)
        import os
        mode = str(os.getenv("VOICE_CLONE_ANNOUNCE_COLLECTION", "off") or "off").strip().lower()
        if mode != "channel":
            return
        if not self.voice_clone_collector.mark_guild_announced(guild.id):
            return
        state = self.get_guild_state(guild.id)
        txt_id = state.bound_text_channel_id
        if not txt_id:
            return
        ch = guild.get_channel(txt_id) if hasattr(guild, "get_channel") else None
        if ch and hasattr(ch, "send"):
            try:
                await ch.send(
                    "🎙️ 同意済みメンバーの **本人限定マイボイス収集（自動）** が有効です。"
                    "対象外の方の発話は保存されません（`/myvoice status` / `/myvoice delete` / `/myvoice report`）。"
                )
            except Exception:
                pass

    # --- ボイスクローン退出・キック時即時削除リスナー ---

    def _all_pool_bots(self) -> List[Any]:
        bots: List[Any] = []
        if self.bot_pool and hasattr(self.bot_pool, "get_all_bots"):
            bots.extend(self.bot_pool.get_all_bots() or [])
        elif self.bot_pool and hasattr(self.bot_pool, "bots"):
            raw_bots = self.bot_pool.bots
            bots.extend(raw_bots.values() if isinstance(raw_bots, dict) else raw_bots)
        if getattr(self, "bot", None) is not None and self.bot not in bots:
            bots.append(self.bot)
        return bots

    def _guild_has_any_bot(self, guild_id: int) -> bool:
        """プール内のいずれかの Bot が、まだそのサーバーに参加しているか。"""
        return any(
            int(getattr(g, "id", 0) or 0) == int(guild_id)
            for b in self._all_pool_bots()
            for g in getattr(b, "guilds", None) or []
        )

    async def _user_has_any_shared_guild(self, user_id: int, exclude_guild_id: Optional[int] = None) -> bool:
        """Bot プール全体で対象ユーザーと共有中のギルドがまだ存在するか判定 (H1 A案: fetch_member で誤削除防止)"""
        bots = self._all_pool_bots()
        seen_gids: Set[int] = set()
        candidate_guilds: List[Any] = []
        for b in bots:
            for g in getattr(b, "guilds", None) or []:
                gid = getattr(g, "id", None)
                if gid is None or gid in seen_gids:
                    continue
                if exclude_guild_id is not None and int(gid) == int(exclude_guild_id):
                    continue
                seen_gids.add(gid)
                candidate_guilds.append(g)

        if not candidate_guilds and exclude_guild_id is None:
            return True

        uid = int(user_id)
        for g in candidate_guilds:
            if hasattr(g, "get_member") and g.get_member(uid) is not None:
                return True
            if hasattr(g, "fetch_member"):
                try:
                    m = await g.fetch_member(uid)
                    if m is not None:
                        return True
                except discord.NotFound:
                    continue
                except Exception as e:
                    # API 障害・レート制限・切断時は誤削除防止のため安全側 True を返す
                    logger.warning(f"[VoiceClone] fetch_member failed for user {uid} in guild {getattr(g, 'id', '?')}: {e}; assuming still shared.")
                    return True
            else:
                # intents.members 無効環境で fetch_member が無い場合は誤削除防止のため安全側 True
                return True
        return False

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """サーバー退出時: 当該ギルドのクローン話者設定を解除し、共有ギルド 0 なら完全削除 (1号機のみ実行)"""
        if self.bot_index != 1 or getattr(member, "bot", False):
            return
        guild_id = getattr(getattr(member, "guild", None), "id", None)
        user_id = getattr(member, "id", None)
        if not guild_id or not user_id:
            return
        fallback = self.config.default_speaker or "nanami"
        try:
            if hasattr(self.db, "remove_grantee_shares_on_guild_leave"):
                await self.db.remove_grantee_shares_on_guild_leave(user_id, guild_id, fallback_speaker=fallback)
            if hasattr(self.db, "reset_guild_user_clone_speaker"):
                await self.db.reset_guild_user_clone_speaker(guild_id, user_id, fallback_speaker=fallback)
            if not await self._user_has_any_shared_guild(user_id, exclude_guild_id=guild_id):
                await purge_user_voice_clone_all(
                    self.db,
                    self.cache_manager,
                    self.config.data_dir,
                    user_id,
                    fallback_speaker=fallback,
                )
        except Exception as e:
            logger.warning(f"[VoiceClone] on_member_remove cleanup failed for user {user_id} in guild {guild_id}: {e}")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Bot キック/サーバー退出時: 共有ギルドが 0 になったクローンユーザーを冪等に完全削除"""
        try:
            if hasattr(self.db, "list_custom_voices") and not self._guild_has_any_bot(guild.id):
                await delete_guild_custom_voices(
                    self.db, self.cache_manager, self.config.data_dir, guild.id, self.config.default_speaker or "nanami"
                )
                await delete_guild_effects(self.db, data_dir_of(self.config), guild.id)
        except Exception as e:
            logger.warning(f"[CustomVoice] on_guild_remove cleanup failed for guild {getattr(guild, 'id', None)}: {e}")
        if self.bot_index != 1:
            return
        try:
            await self.reconcile_departed_voice_clone_users(exclude_guild_id=getattr(guild, "id", None))
        except Exception as e:
            logger.warning(f"[VoiceClone] on_guild_remove cleanup failed for guild {getattr(guild, 'id', None)}: {e}")

    async def reconcile_departed_voice_clone_users(self, exclude_guild_id: Optional[int] = None) -> int:
        """イベント取りこぼし対策: 共有ギルドが 0 件のクローンユーザーを照合して完全削除"""
        if not hasattr(self.db, "list_active_or_collecting_voice_clone_user_ids"):
            return 0
        fallback = self.config.default_speaker or "nanami"
        user_ids = await self.db.list_active_or_collecting_voice_clone_user_ids()
        purged_count = 0
        for uid in user_ids:
            if not await self._user_has_any_shared_guild(uid, exclude_guild_id=exclude_guild_id):
                await purge_user_voice_clone_all(
                    self.db,
                    self.cache_manager,
                    self.config.data_dir,
                    uid,
                    fallback_speaker=fallback,
                )
                purged_count += 1
        return purged_count

    # --- 起動時VC復旧リスナー ---

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """Bot起動完了時に前回のVCセッションを復旧"""
        # 内部ギルドキャッシュが完全に揃うまで少し待機
        await asyncio.sleep(2)
        await self.restore_active_vcs()

        # 起動時ニックネーム整合性チェック (全ギルド走査・未接続Botの取り残し修復)
        for guild in list(self.bot.guilds):
            self.schedule_nickname_sync(guild)

        # 無人VC Watchdog を起動時にも確実に開始 (connect_vc 未経由のゴーストVC残留も監視)
        if self._auto_leave_task is None or self._auto_leave_task.done():
            self._auto_leave_task = safe_create_task(
                self._auto_leave_watchdog_loop(),
                name=f"auto_leave_watchdog_bot{self.bot_index}"
            )

        # ニックネーム定期整合性修復ループを起動 (未起動時のみ)
        if self._nick_reconcile_task is None or self._nick_reconcile_task.done():
            self._nick_reconcile_task = safe_create_task(
                self._nickname_reconcile_loop(),
                name=f"nick_reconcile_loop_bot{self.bot_index}"
            )

        # 自動参加定期整合性修復ループを起動 (1号機かつ未起動時のみ)
        if self.bot_index == 1:
            if self._auto_join_reconcile_task is None or self._auto_join_reconcile_task.done():
                self._auto_join_reconcile_task = safe_create_task(
                    self._auto_join_reconcile_loop(),
                    name=f"auto_join_reconcile_loop_bot{self.bot_index}"
                )

    @commands.Cog.listener()
    async def on_guild_channel_update(
        self,
        before: discord.abc.GuildChannel,
        after: discord.abc.GuildChannel
    ) -> None:
        """VC名変更のリアルタイム検知とニックネーム即時追従 (完全イベント駆動)"""
        if not isinstance(after, (discord.VoiceChannel, discord.StageChannel)):
            return
        if before.name == after.name:
            return
        guild = after.guild
        vc = guild.voice_client
        if vc and vc.channel and vc.channel.id == after.id:
            logger.info(
                f"📝 [Bot #{self.bot_index}] VC renamed from '{before.name}' to '{after.name}' in '{guild.name}'. Syncing nickname..."
            )
            self.schedule_nickname_sync(guild)

    @commands.Cog.listener()
    async def on_guild_update(
        self,
        before: discord.Guild,
        after: discord.Guild
    ) -> None:
        """サーバー名変更のリアルタイム検知と通常時ニックネーム即時追従 (完全イベント駆動)"""
        if before.name == after.name:
            return
        logger.info(
            f"📝 [Bot #{self.bot_index}] Guild renamed from '{before.name}' to '{after.name}'. Syncing nickname..."
        )
        self.schedule_nickname_sync(after)

    # --- Gemini 2.5 Flash 自己学習パイプライン ---

    async def _learn_unknown_words(self, guild_id: int, words: List[str], context_text: str) -> None:
        """未知語のカタカナ読みを Gemini 2.5 Flash で非同期推論し、AI提案テーブルへ格納"""
        try:
            for word in words:
                res = await self.gemini_tutor.infer_unknown_word(word, context_text)
                if res and "reading" in res:
                    added = await self.db.add_ai_suggestion(
                        guild_id=guild_id,
                        word=res["word"],
                        suggested_reading=res["reading"],
                        reason=res.get("reason", "未知語からの推論"),
                        source="unknown_word"
                    )
                    if added:
                        logger.info(f"💡 [GeminiTutor] Learned unknown word '{res['word']}' -> '{res['reading']}' for guild {guild_id}")
        except Exception as e:
            logger.debug(f"[GeminiTutor] _learn_unknown_words error: {e}")

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """ユーザーが ❌ (✕印) で誤読指摘リアクションをした場合にAI自己学習を発火"""
        if not self.config.gemini_api_key:
            return

        # Bot自身のリアクションは無視
        if self.bot.user and payload.user_id == self.bot.user.id:
            return

        emoji_name = str(payload.emoji.name)
        if emoji_name not in ("❌", "✖️", "✖", "❎", "✕"):
            return

        if not payload.guild_id:
            return

        state = self.guild_states.get(payload.guild_id)
        if not state or not state.bound_text_channel_id:
            return

        # 読み上げ対象テキストチャンネルか確認
        if payload.channel_id != state.bound_text_channel_id:
            return

        channel = self.bot.get_channel(payload.channel_id)
        if not channel:
            return

        try:
            message = await channel.fetch_message(payload.message_id)
            if not message or message.author.bot or not message.content.strip():
                return

            # 非同期で誤読分析を実行 (イベントループをブロックしない)
            asyncio.create_task(self._learn_from_reaction(payload.guild_id, message))
        except Exception as e:
            logger.debug(f"[GeminiTutor] on_raw_reaction_add error: {e}")

    async def _learn_from_reaction(self, guild_id: int, message: discord.Message) -> None:
        """リアクション指摘メッセージから難読語・固有名詞を特定し、AI提案登録＋Discord承認UIを返信"""
        now = time.monotonic()
        last_ts = self._reaction_learn_cache.get(message.id)
        if last_ts is not None and (now - last_ts) < 300.0:
            return
        self._reaction_learn_cache[message.id] = now
        self._reaction_learn_cache.move_to_end(message.id)
        while len(self._reaction_learn_cache) > 500:
            self._reaction_learn_cache.popitem(last=False)

        try:
            results = await self.gemini_tutor.analyze_misread_text(message.content)
            if not results:
                return

            entries: List[Dict[str, Any]] = []
            seen_words: Set[str] = set()
            learned_count = 0

            for item in results:
                word = str(item.get("word", "") or "").strip()
                reading = str(item.get("reading", "") or "").strip()
                reason = str(item.get("reason", "") or "リアクション指摘からの推論").strip()
                if not word or not reading or word in seen_words:
                    continue
                seen_words.add(word)

                added = await self.db.add_ai_suggestion(
                    guild_id=guild_id,
                    word=word,
                    suggested_reading=reading,
                    reason=reason,
                    source="reaction"
                )
                if added:
                    learned_count += 1

                row = await self.db.get_ai_suggestion_by_guild_word(guild_id, word)
                if row and row.get("status") == "pending":
                    entries.append({
                        "id": row.get("id"),
                        "word": str(row.get("word", word)),
                        "reading": str(row.get("suggested_reading", reading)),
                        "reason": str(row.get("reason") or reason),
                        "status": "pending",
                    })

            if learned_count > 0:
                logger.info(f"💡 [GeminiTutor] Extracted {learned_count} misread suggestions from reaction on msg {message.id}")

            if not entries:
                return

            # 学習完了のフィードバックとして 💡 を付与
            try:
                await message.add_reaction("💡")
            except Exception:
                pass

            # Discord 上で即登録・修正登録・却下できるインタラクティブUIをリプライ送信
            try:
                view = MisreadSuggestionApprovalView(self, guild_id=guild_id, entries=entries)
                reply_msg = await message.reply(
                    embed=view.build_embed(),
                    view=view,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                view.message = reply_msg
            except Exception as ui_err:
                logger.debug(f"[GeminiTutor] Failed to send misread approval UI: {ui_err}")
        except Exception as e:
            logger.debug(f"[GeminiTutor] _learn_from_reaction error: {e}")


class MisreadSuggestionEditModal(discord.ui.Modal, title="読み方を編集して辞書登録"):
    """❌ リアクション誤読提案のカタカナ読みを修正して登録するためのモーダル"""

    def __init__(
        self,
        cog: "VCHandlerCog",
        guild_id: int,
        entry: Dict[str, Any],
        approval_view: "MisreadSuggestionApprovalView",
    ):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.entry = entry
        self.approval_view = approval_view

        word_label = str(entry.get("word", ""))[:24]
        default_reading = str(entry.get("reading", ""))[:128]
        self.reading_input = discord.ui.TextInput(
            label=f"「{word_label}」の読み方",
            placeholder="カタカナまたはひらがなで入力（例: クリア）",
            default=default_reading,
            min_length=1,
            max_length=128,
            required=True,
        )
        self.add_item(self.reading_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        new_reading = re.sub(r"[\x00-\x1f\x7f]", "", str(self.reading_input.value or "")).strip()
        if not new_reading or len(new_reading) > 128:
            await interaction.followup.send("読み方は1〜128文字で入力してください。", ephemeral=True)
            return

        word = str(self.entry.get("word", "") or "").strip()
        if not word:
            await interaction.followup.send("対象の単語が取得できませんでした。", ephemeral=True)
            return

        suggestion_id = self.entry.get("id")
        try:
            if suggestion_id is not None:
                approved = await self.cog.db.approve_ai_suggestion(int(suggestion_id), reading=new_reading)
                if not approved:
                    await self.cog.db.add_dictionary_word(self.guild_id, word, new_reading)
            else:
                await self.cog.db.add_dictionary_word(self.guild_id, word, new_reading)

            purged = await self.cog.cache_manager.purge_by_word(word) if self.cog.cache_manager else 0
            if hasattr(self.cog, "schedule_guild_vc_name_precache"):
                self.cog.schedule_guild_vc_name_precache(self.guild_id, changed_words=[word])
            self.entry["reading"] = new_reading
            self.entry["status"] = "approved"
            await self.approval_view.refresh_message(
                note=f"✏️ `{word}` → `{new_reading}` を登録し、音声キャッシュ {purged}件を削除しました。"
            )
            await interaction.followup.send(
                f"✅ `{word}` → `{new_reading}` をサーバー辞書に登録しました（キャッシュ削除: {purged}件）。",
                ephemeral=True,
            )
        except Exception as e:
            logger.error(f"MisreadSuggestionEditModal submit error: {e}")
            await interaction.followup.send("辞書登録中にエラーが発生しました。", ephemeral=True)


class MisreadSuggestionApprovalView(discord.ui.View):
    """❌ リアクション誤読提案をDiscord上でワンクリック承認・修正登録・却下するView"""

    def __init__(self, cog: "VCHandlerCog", guild_id: int, entries: List[Dict[str, Any]]):
        super().__init__(timeout=600)
        self.cog = cog
        self.guild_id = guild_id
        self.entries = entries
        self.message: Optional[discord.Message] = None
        self.last_note: str = ""
        self._rebuild_components()

    def _pending_entries(self) -> List[Tuple[int, Dict[str, Any]]]:
        return [(idx, e) for idx, e in enumerate(self.entries) if e.get("status") == "pending"]

    def _rebuild_components(self) -> None:
        self.clear_items()
        pending = self._pending_entries()
        if not pending:
            return

        if len(pending) == 1:
            idx, _entry = pending[0]
            btn_approve = discord.ui.Button(
                label="✅ 辞書登録",
                style=discord.ButtonStyle.success,
                custom_id=f"misread_approve_{idx}",
            )
            btn_approve.callback = self._on_approve_all
            self.add_item(btn_approve)

            btn_edit = discord.ui.Button(
                label="✏️ 修正して登録",
                style=discord.ButtonStyle.primary,
                custom_id=f"misread_edit_{idx}",
            )
            btn_edit.callback = self._make_single_edit_callback(idx)
            self.add_item(btn_edit)

            btn_reject = discord.ui.Button(
                label="🗑️ 却下して閉じる",
                style=discord.ButtonStyle.secondary,
                custom_id=f"misread_reject_{idx}",
            )
            btn_reject.callback = self._on_reject_all
            self.add_item(btn_reject)
        else:
            options = []
            for idx, entry in pending[:25]:
                word = str(entry.get("word", ""))[:40]
                reading = str(entry.get("reading", ""))[:40]
                options.append(
                    discord.SelectOption(
                        label=f"{word} → {reading}"[:100],
                        description=str(entry.get("reason", ""))[:100] or "読み方を修正して登録",
                        value=str(idx),
                    )
                )
            select = discord.ui.Select(
                placeholder="✏️ 読みを修正して登録する単語を選択...",
                options=options,
                min_values=1,
                max_values=1,
                custom_id="misread_select_edit",
            )
            select.callback = self._on_select_edit
            self.add_item(select)

            btn_approve_all = discord.ui.Button(
                label="✅ すべて登録",
                style=discord.ButtonStyle.success,
                custom_id="misread_approve_all",
            )
            btn_approve_all.callback = self._on_approve_all
            self.add_item(btn_approve_all)

            btn_reject_all = discord.ui.Button(
                label="🗑️ すべて却下・閉じる",
                style=discord.ButtonStyle.secondary,
                custom_id="misread_reject_all",
            )
            btn_reject_all.callback = self._on_reject_all
            self.add_item(btn_reject_all)

    def build_embed(self) -> discord.Embed:
        pending = self._pending_entries()
        if pending:
            title = "💡 誤読候補の辞書登録提案"
            color = discord.Color.gold()
        elif any(e.get("status") == "approved" for e in self.entries):
            title = "✅ 辞書登録を完了しました"
            color = discord.Color.green()
        else:
            title = "🗑️ 誤読提案を却下しました"
            color = discord.Color.dark_grey()

        lines: List[str] = []
        for entry in self.entries:
            status = entry.get("status", "pending")
            mark = "✅" if status == "approved" else ("🗑️" if status == "rejected" else "🟡")
            word = entry.get("word", "")
            reading = entry.get("reading", "")
            reason = entry.get("reason", "")
            reason_suffix = f" ({reason})" if reason else ""
            lines.append(f"{mark} `{word}` → `{reading}`{reason_suffix}")

        desc = "\n".join(lines)
        if self.last_note:
            desc = f"{desc}\n\n{self.last_note}"

        embed = discord.Embed(title=title, description=desc[:4000], color=color)
        if pending:
            embed.set_footer(text="ボタンから即座にサーバー辞書へ登録＆音声キャッシュを削除できます（10分間有効）")
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild or interaction.guild_id != self.guild_id:
            await interaction.response.send_message("このサーバー内でのみ操作できます。", ephemeral=True)
            return False
        if not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("サーバーメンバーのみ操作できます。", ephemeral=True)
            return False
        return True

    async def refresh_message(self, note: str = "") -> None:
        if note:
            self.last_note = note
        self._rebuild_components()
        if not self._pending_entries():
            self.stop()
        if self.message is not None:
            try:
                await self.message.edit(embed=self.build_embed(), view=self)
            except Exception as e:
                logger.debug(f"Failed to update misread approval message: {e}")

    def _make_single_edit_callback(self, idx: int):
        async def _callback(interaction: discord.Interaction) -> None:
            if idx < 0 or idx >= len(self.entries) or self.entries[idx].get("status") != "pending":
                await interaction.response.send_message("この候補はすでに処理済みです。", ephemeral=True)
                return
            modal = MisreadSuggestionEditModal(
                cog=self.cog,
                guild_id=self.guild_id,
                entry=self.entries[idx],
                approval_view=self,
            )
            await interaction.response.send_modal(modal)

        return _callback

    async def _on_select_edit(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            await interaction.response.send_message("候補が選択されませんでした。", ephemeral=True)
            return
        try:
            idx = int(values[0])
        except (TypeError, ValueError):
            await interaction.response.send_message("無効な選択です。", ephemeral=True)
            return
        if idx < 0 or idx >= len(self.entries) or self.entries[idx].get("status") != "pending":
            await interaction.response.send_message("この候補はすでに処理済みです。", ephemeral=True)
            return
        modal = MisreadSuggestionEditModal(
            cog=self.cog,
            guild_id=self.guild_id,
            entry=self.entries[idx],
            approval_view=self,
        )
        await interaction.response.send_modal(modal)

    async def _on_approve_all(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        pending = self._pending_entries()
        if not pending:
            await interaction.edit_original_response(embed=self.build_embed(), view=self)
            return

        total_purged = 0
        registered_words: List[str] = []
        for _idx, entry in pending:
            word = str(entry.get("word", "") or "").strip()
            reading = str(entry.get("reading", "") or "").strip()
            if not word or not reading:
                continue
            suggestion_id = entry.get("id")
            if suggestion_id is not None:
                approved = await self.cog.db.approve_ai_suggestion(int(suggestion_id))
                if not approved:
                    await self.cog.db.add_dictionary_word(self.guild_id, word, reading)
            else:
                await self.cog.db.add_dictionary_word(self.guild_id, word, reading)

            if self.cog.cache_manager:
                total_purged += await self.cog.cache_manager.purge_by_word(word)
            entry["status"] = "approved"
            registered_words.append(word)

        if registered_words and hasattr(self.cog, "schedule_guild_vc_name_precache"):
            self.cog.schedule_guild_vc_name_precache(self.guild_id, changed_words=registered_words)
        self.last_note = (
            f"✅ {len(registered_words)}件を辞書登録し、音声キャッシュ {total_purged}件を削除しました"
            f" (操作: {interaction.user.display_name})。"
        )
        self._rebuild_components()
        self.stop()
        await interaction.edit_original_response(embed=self.build_embed(), view=self)

    async def _on_reject_all(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        pending = self._pending_entries()
        if not pending:
            await interaction.edit_original_response(embed=self.build_embed(), view=self)
            return

        for _idx, entry in pending:
            suggestion_id = entry.get("id")
            if suggestion_id is not None:
                await self.cog.db.reject_ai_suggestion(int(suggestion_id))
            entry["status"] = "rejected"

        self.last_note = f"🗑️ 却下しました (操作: {interaction.user.display_name})。"
        self._rebuild_components()
        self.stop()
        await interaction.edit_original_response(embed=self.build_embed(), view=self)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


