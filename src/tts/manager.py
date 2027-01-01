import os
import time
import io
import json
import math
import hashlib
import wave
import asyncio
import contextvars
import logging
import re
from collections import OrderedDict
import aiohttp
from pathlib import Path
from typing import Dict, Any, Optional, List, Tuple, Callable, Awaitable, Set

from src.cache_manager import CacheManager
from src.config import AppConfig, VoiceConfig
from src.utils.text_cleaner import TextCleaner, TextChunk, get_sudachi_tokenizer, register_fine_split_config
from src.utils.mecari_bridge import (
    analyze_hybrid,
    count_kana_moras,
    build_voicevox_kana_from_chunks,
    build_coeiroink_prosody_from_chunks,
)
from src.utils.async_task import safe_create_task
from src.utils.latency_profiler import latency_profiler
from src.tts.style_marks import carry_styles
from src.utils.sound_effects import data_dir_of, effect_wav_24k_mono
from src.utils.alert_service import alert_service, CATEGORY_MASTER_ENGINE, SEVERITY_WARNING, SEVERITY_CRITICAL
from src.utils.voice_clone_crypto import (
    CLONE_PROVIDER,
    is_clone_owner,
    is_clone_speaker_id,
    VoiceCloneCrypto,
)
from src.utils.voice_clone_policy import CloneGrant, authorize_clone_use
from .base import NothingToSpeakError, RateLimitError, TTSConnectionError, TTSError
from .azure_tts import AzureTTSClient
from .google_tts import GoogleTTSClient
from .voicevox_tts import VoicevoxTTSClient
from .sharevox_tts import SharevoxTTSClient
from .coeiroink_tts import CoeiroinkTTSClient, build_coeiroink_warmup_payload
from .edge_tts import EdgeTTSClient
from .openjtalk_tts import OpenJTalkTTSClient
from .laugh import CURRENT_LAUGH_PLAN
from .voice_clone_client import CURRENT_CLONE_ENGINE, VoiceCloneClient, VoiceCloneStartingError
from .node_pool import (
    TTSNodePool,
    background_synthesis,
    is_cold_node,
    is_node_allowed_now,
    is_engine_turned_off,
    pool_has_ready_node,
    scan_local_coeiroink_models,
)
from src.resource_manager import HighLoadFallbackException, SynthesisTimeoutException

logger = logging.getLogger(__name__)

_PROSODY_STATS_LOG_EVERY = 50
_PROSODY_SUCCESS_REASONS = frozenset({"ok", "ok_kana", "ok_kana_fallback"})
_RE_SENTENCE_PUNCT_END = re.compile(r"[、。！？…,.\!\?]$")

# 並列チャンク合成時のタスク間ワーカーラベル競合を防ぐタスクローカル辞書
_CTX_WORKER_LABELS: contextvars.ContextVar[Optional[Dict[str, str]]] = contextvars.ContextVar(
    "tts_worker_labels", default=None
)

# 発言ごとの合成結果の受け取り口。同時に進むほかの合成の結果と混ざらないよう、呼び出し側が用意した辞書へ書き込む
_CTX_SYNTHESIS_META: contextvars.ContextVar[Optional[Dict[str, Any]]] = contextvars.ContextVar(
    "tts_synthesis_meta", default=None
)


async def get_audio_with_meta(tts_manager: Any, **kwargs: Any) -> Tuple[Any, Dict[str, Any]]:
    """`get_audio_path` を呼び、(音声ファイル, この呼び出し自身の合成結果) を返す。"""
    meta: Dict[str, Any] = {}
    token = _CTX_SYNTHESIS_META.set(meta)
    try:
        path = await tts_manager.get_audio_path(**kwargs)
    finally:
        _CTX_SYNTHESIS_META.reset(token)
    return path, meta or getattr(tts_manager, "last_synthesis_meta", None) or {}


class _InflightLocal:
    """共有中のローカル合成タスクと待ち手数"""
    __slots__ = ("task", "waiters")

    def __init__(self, task: asyncio.Task):
        self.task = task
        self.waiters = 1

class TTSManager:
    """
    TTS統合マネージャー
    - スマートパーツ分割・並列合成・ゼロ遅延WAV連結 (無音ギャップ自動挿入)
    - マルチノード / 分散コンピュートワーカー管理 (TTSNodePool)
    - ユーザーID分離＆量子化ピッチ・速度による全体共有キャッシュ (LRU mtime touch)
    - Azure AI Speech / Google Cloud TTS / Edge-TTS / VOICEVOX / SHAREVOX / COEIROINK / OpenJTalk 7系統統合
    - ローカルエンジン (VOICEVOX, SHAREVOX, COEIROINK) のCPU競合を防ぐ直列化排他制御 (asyncio.Lock)
    - Google Cloud TTS 無料枠95% (950,000文字) 到達時の自動課金防止迂回ガード
    - 多層フォールバック: Edge/Azure ➔ Google ➔ ローカル系 (完全ローカル・セーフティネット)
    - クラウド用 (10GB) と ローカル専用 (20GB) の完全分離キャッシュ管理
    """

    VOICES_CACHE_FILE = os.getenv("VOICES_CACHE_FILE", "/app/data/voices_cache.json" if os.path.exists("/app/data") else "data/voices_cache.json")

    def __init__(self, config: AppConfig, cache_manager: CacheManager, database=None, resource_manager=None):
        self.config = config
        # Mecari 細粒度分割フラグ (mecari_fine_split) を分割処理全体から参照できるよう登録 (/reload にも追従)
        register_fine_split_config(config)
        self.cache_manager = cache_manager
        self.db = database
        self.resource_manager = resource_manager
        if self.db and hasattr(self.cache_manager, "set_database"):
            self.cache_manager.set_database(self.db)

        # 各エンジンのマルチノードプール初期化 (共用マシン配慮のリソース上限付き)
        self.voicevox_pool = TTSNodePool("voicevox", getattr(config, "voicevox_nodes", []))
        self.sharevox_pool = TTSNodePool("sharevox", getattr(config, "sharevox_nodes", []))
        self.coeiroink_pool = TTSNodePool("coeiroink", getattr(config, "coeiroink_nodes", []))
        self.ws_worker_nodes: Dict[str, Any] = {}
        self.modal_worker_nodes: Dict[str, Any] = {}
        # 予算停止中の Modal ワーカーを再デプロイする処理 (WebServer が設定する)
        self.modal_resume_handler: Optional[Callable[[str], Awaitable[List[str]]]] = None
        # 仕事終了・スリープ後の Modal ワーカーを自動更新する処理 (WebServer が設定する)
        self.modal_idle_update_handler: Optional[Callable[[], Awaitable[List[str]]]] = None

        # 各TTSクライアントの初期化
        self.azure_client = AzureTTSClient(
            key=config.azure_speech_key,
            region=config.azure_speech_region,
            timeout_seconds=config.azure_timeout_seconds
        )
        self.google_client = GoogleTTSClient(
            credentials_path=config.google_application_credentials,
            api_key=config.google_api_key,
            credentials_json=config.google_credentials_json,
            endpoint=config.google_endpoint,
            timeout_seconds=config.google_timeout_seconds
        )
        self.voicevox_client = VoicevoxTTSClient(
            base_url=config.voicevox_base_url,
            timeout_seconds=config.voicevox_timeout_seconds,
            node_pool=self.voicevox_pool
        )
        self.sharevox_client = SharevoxTTSClient(
            base_url=config.sharevox_base_url,
            timeout_seconds=config.sharevox_timeout_seconds,
            node_pool=self.sharevox_pool
        )
        self.coeiroink_client = CoeiroinkTTSClient(
            base_url=config.coeiroink_base_url,
            timeout_seconds=config.coeiroink_timeout_seconds,
            node_pool=self.coeiroink_pool
        )
        self.edge_client = EdgeTTSClient(
            timeout_seconds=8.0
        )
        self.openjtalk_client = OpenJTalkTTSClient(
            voices_dir=config.openjtalk_voices_dir,
            dic_dir=config.openjtalk_dic_dir,
            timeout_seconds=config.openjtalk_timeout_seconds
        )
        self.voice_clone_client = VoiceCloneClient(config=config)

        # ローカルニューラルエンジン専用の直列化排他ロック (CPU競合・遅延急増の完全防止)
        self._local_synthesis_lock = asyncio.Lock()

        # 直近の合成メタ情報 (レイテンシ計測・WebUI表示用)
        self.last_synthesis_meta: Dict[str, Any] = {}
        self.last_chunk_meta: Dict[str, Any] = {}
        self._recent_chunk_meta: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # 同一パーツのローカル合成の共有 (シングルフライト): key=(provider, voice, text, pitch, speed, prosody_sig, guild_id)
        self._inflight_local: Dict[Tuple[Any, ...], "_InflightLocal"] = {}
        self._inflight_join_info: "OrderedDict[Tuple[str, str], Any]" = OrderedDict()
        self.singleflight_shadow_hits = 0

        # Google Cloud TTS 月間文字数キャッシュ (TTL: 60秒) (PERF-4)
        self._google_monthly_chars_cache: Tuple[float, int] = (0.0, 0)

        # 永続キャッシュからローカルエンジン話者を即座に復元 (停止時・再起動時でも一覧を保持)
        self.load_cached_voices()

    def reload_cloud_credentials(
        self,
        azure_key: Optional[str] = None,
        azure_region: Optional[str] = None,
        google_json: Optional[str] = None,
        google_api_key: Optional[str] = None
    ) -> None:
        """WebUI等からクラウドAPIキーが更新された際にクライアントを動的再初期化"""
        if azure_key is not None:
            self.config.azure_speech_key = azure_key.strip()
        if azure_region is not None:
            self.config.azure_speech_region = azure_region.strip()
        if google_json is not None:
            self.config.google_credentials_json = google_json.strip()
        if google_api_key is not None:
            self.config.google_api_key = google_api_key.strip()

        # Azure クライアントの再初期化
        old_azure = self.azure_client
        self.azure_client = AzureTTSClient(
            key=self.config.azure_speech_key,
            region=self.config.azure_speech_region or "japaneast",
            timeout_seconds=self.config.azure_timeout_seconds
        )
        if old_azure:
            safe_create_task(old_azure.close(), name="close_old_azure_client")

        # Google クライアントの再初期化
        old_google = self.google_client
        self.google_client = GoogleTTSClient(
            credentials_path=self.config.google_application_credentials,
            api_key=self.config.google_api_key,
            credentials_json=self.config.google_credentials_json,
            endpoint=self.config.google_endpoint,
            timeout_seconds=self.config.google_timeout_seconds
        )
        if old_google:
            safe_create_task(old_google.close(), name="close_old_google_client")

        logger.info(
            f"🔄 [TTSManager] Cloud credentials reloaded: "
            f"Azure={'Available' if self.azure_client.is_available() else 'Disabled'}, "
            f"Google={'Available' if self.google_client.is_available() else 'Disabled'}"
        )

    async def test_synthesis(self, provider: str, voice_name: str = "") -> Tuple[bool, str, float, Optional[bytes]]:
        """指定プロバイダの疎通・音声合成テストを実施 (成否, メッセージ, 所要ミリ秒, WAVバイト列)"""
        start_ts = time.time()
        test_text = "こんにちは、テスト音声です。"
        prov = provider.lower().strip()

        try:
            if prov == "azure":
                if not self.azure_client.is_available():
                    return False, "Azure Speech API key is not configured.", 0.0, None
                v = voice_name or "ja-JP-NanamiNeural"
                wav = await self.azure_client.synthesize(test_text, v)
            elif prov == "google":
                if not self.google_client.is_available():
                    return False, "Google Cloud credentials are not configured.", 0.0, None
                v = voice_name or "ja-JP-Neural2-B"
                wav = await self.google_client.synthesize(test_text, v)
            elif prov == "edge":
                v = voice_name or "ja-JP-NanamiNeural"
                wav = await self.edge_client.synthesize(test_text, v)
            elif prov == "openjtalk":
                v = voice_name or "ojt_mei_normal"
                wav = await self.openjtalk_client.synthesize(test_text, v)
            else:
                return False, f"Unsupported provider for testing: {prov}", 0.0, None

            elapsed_ms = round((time.time() - start_ts) * 1000, 1)
            if wav and len(wav) > 44:
                return True, f"Success ({len(wav)} bytes generated)", elapsed_ms, wav
            else:
                return False, "Empty or invalid WAV returned", elapsed_ms, None
        except Exception as e:
            elapsed_ms = round((time.time() - start_ts) * 1000, 1)
            logger.warning(f"Test synthesis failed for {prov}: {e}")
            return False, str(e), elapsed_ms, None

    def load_cached_voices(self) -> int:
        """保存された voices_cache.json からローカルエンジンモデルを config.voices に復元"""
        if not os.path.exists(self.VOICES_CACHE_FILE):
            return 0
        try:
            with open(self.VOICES_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            loaded_cnt = 0
            for item in data.get("voices", []):
                v_id = item.get("id")
                if v_id and v_id not in self.config.voices:
                    self.config.voices[v_id] = VoiceConfig(
                        id=v_id,
                        name=item.get("name", v_id),
                        gender=item.get("gender", "neutral"),
                        description=item.get("description", ""),
                        provider=item.get("provider", "edge"),
                        voice_name=item.get("voice_name", ""),
                        style_id=item.get("style_id"),
                        fallback_provider=item.get("fallback_provider", "azure"),
                        fallback_voice=item.get("fallback_voice", "ja-JP-NanamiNeural")
                    )
                    loaded_cnt += 1
            if loaded_cnt > 0:
                logger.info(f"Loaded {loaded_cnt} local engine voice models from disk cache ({self.VOICES_CACHE_FILE}).")
            return loaded_cnt
        except Exception as e:
            logger.warning(f"Failed to load voices cache: {e}")
            return 0

    def save_voices_cache(self) -> None:
        """ローカルエンジン (VOICEVOX / SHAREVOX / COEIROINK) の話者定義を永続保存"""
        local_providers = {"voicevox", "sharevox", "coeiroink"}
        records = []
        for v in self.config.voices.values():
            if v.provider in local_providers:
                records.append({
                    "id": v.id,
                    "name": v.name,
                    "gender": v.gender,
                    "description": v.description,
                    "provider": v.provider,
                    "voice_name": v.voice_name,
                    "style_id": v.style_id,
                    "fallback_provider": v.fallback_provider,
                    "fallback_voice": v.fallback_voice
                })
        try:
            os.makedirs(os.path.dirname(self.VOICES_CACHE_FILE), exist_ok=True)
            with open(self.VOICES_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump({"voices": records, "updated_at": int(time.time())}, f, ensure_ascii=False, indent=2)
            logger.info(f"Saved {len(records)} local voice models to persistent cache at {self.VOICES_CACHE_FILE}")
        except Exception as e:
            logger.error(f"Failed to save voices cache: {e}")

    def _is_local_provider(self, provider: str) -> bool:
        """プロバイダーがローカル推論エンジン系（VOICEVOX等）かどうか判定"""
        p = str(provider).lower()
        local_set = getattr(self.cache_manager, "LOCAL_PROVIDERS", None)
        if not isinstance(local_set, (set, frozenset, list, tuple)):
            local_set = ("voicevox", "sharevox", "coeiroink", "openjtalk")
        return p in local_set or p.startswith("vv_")

    def resolve_cache_text(self, text: str, provider: str, local_tts_kanji_reading: bool = True) -> str:
        """
        キャッシュキー用の実効テキストを解決する。
        ローカルTTSかつ漢字かな補完有効時は、安全かな補完後の文字列をキー計算に用いることで、
        設定ON/OFFのキャッシュ分離と従来の誤読キャッシュからの自動切り替えを実現する。
        """
        p_lower = str(provider or "").lower()
        if p_lower == "voice_clone":
            from src.tts.voice_clone_client import has_laugh_tag, prepare_raw_text_ja
            # "vc2": 旧エンジン (Chatterbox) で作成済みのキャッシュ音声と分離する
            prepared = prepare_raw_text_ja(text) or text
            plan = CURRENT_LAUGH_PLAN.get()
            # 笑い声つきの音声は、参照に使うサンプルごとに分ける
            suffix = f"|laugh:{plan.signature}" if plan is not None and has_laugh_tag(prepared) else ""
            if TextCleaner.has_beep(text):
                # 目印の文字をそのまま読み上げていた頃のキャッシュ音声を使わない
                suffix += "|beep"
            return f"vc2|{prepared}{suffix}"
        if local_tts_kanji_reading and self._is_local_provider(provider):
            return TextCleaner.convert_kanji_for_local_tts(text)
        return text

    async def initialize_voicevox(self) -> int:
        """
        VOICEVOX Engine から全キャラクター・全スタイル情報を動的取得し、レジストリに登録
        """
        try:
            speakers = await self.voicevox_client.get_speakers()
            if not speakers:
                logger.info("VOICEVOX Engine is idle or stopped; loaded from cache.")
                return 0

            count = 0
            for spk in speakers:
                char_name = spk.get("name", "")
                styles = spk.get("styles", [])
                for style in styles:
                    style_id = style.get("id")
                    style_name = style.get("name", "")
                    voice_id = f"vv_{style_id}"

                    # 性別の推定
                    female_keywords = ["めたん", "ずんだ", "つむぎ", "はう", "リツ", "ひまり", "そら", "WhiteCUL", "ミコ", "小夜", "ナナ", "アル", "ビィ", "うさぎ", "ニア", "花丸", "もち子", "後鬼", "No.7", "ナースロボ", "あいえるたん", "ぞん子", "つるぎ"]
                    gender = "female" if any(k in char_name for k in female_keywords) else "male"

                    self.config.voices[voice_id] = VoiceConfig(
                        id=voice_id,
                        name=f"{char_name} ({style_name})",
                        gender=gender,
                        description=f"VOICEVOX: {char_name} - {style_name}",
                        provider="voicevox",
                        voice_name=str(style_id),
                        style_id=style_id,
                        fallback_provider="azure",
                        fallback_voice="ja-JP-NanamiNeural"
                    )
                    count += 1

            if count > 0:
                self.save_voices_cache()
            logger.info(f"Registered {count} VOICEVOX voice models dynamically into registry.")
            return count
        except Exception as e:
            logger.error(f"Error during VOICEVOX dynamic voice initialization: {e}")
            return 0

    async def initialize_sharevox(self) -> int:
        """
        SHAREVOX Engine から全キャラクター・全スタイル情報を動的取得し、レジストリに登録
        """
        try:
            speakers = await self.sharevox_client.get_speakers()
            if not speakers:
                logger.info("SHAREVOX Engine is idle or stopped; loaded from cache.")
                return 0

            count = 0
            male_keywords = ["Yくん", "開発者"]
            for spk in speakers:
                char_name = spk.get("name", "")
                styles = spk.get("styles", [])
                gender = "male" if any(k in char_name for k in male_keywords) else "female"

                for style in styles:
                    style_id = style.get("id")
                    style_name = style.get("name", "")
                    voice_id = f"sv_{style_id}"

                    self.config.voices[voice_id] = VoiceConfig(
                        id=voice_id,
                        name=f"{char_name} ({style_name})",
                        gender=gender,
                        description=f"SHAREVOX: {char_name} - {style_name}",
                        provider="sharevox",
                        voice_name=str(style_id),
                        style_id=style_id,
                        fallback_provider="azure",
                        fallback_voice="ja-JP-NanamiNeural"
                    )
                    count += 1

            if count > 0:
                self.save_voices_cache()
            logger.info(f"Registered {count} SHAREVOX voice models dynamically into registry.")
            return count
        except Exception as e:
            logger.error(f"Error during SHAREVOX dynamic voice initialization: {e}")
            return 0

    async def initialize_coeiroink(self) -> int:
        """
        COEIROINK Engine (API) およびディスク上のローカルモデルディレクトリ (/app/coeiroink_models) から
        実在するキャラクター・スタイル情報のみを厳密に取得し、レジストリに登録。
        未実在スタイル（実機に物理モデルが存在しないもの）はキャッシュからも完全パージする。
        """
        try:
            scan_local_coeiroink_models()

            speakers_map: Dict[str, Dict[str, Any]] = {}
            api_reachable = False

            # 1. 稼働中の COEIROINK Engine API からスピーカー一覧を取得 (これが唯一の真実)
            try:
                speakers = await self.coeiroink_client.get_speakers()
                if speakers:
                    api_reachable = True
                    for spk in speakers:
                        u = str(spk.get("speakerUuid", "")).strip().lower()
                        if u:
                            speakers_map[u] = spk
            except Exception as e:
                logger.debug(f"COEIROINK engine API not reachable (container may be idle): {e}")

            # 2. Engine API が取得できなかった場合のみ、ディスク上のモデルフォルダから物理モデル実在スタイルのみ補完
            if not api_reachable:
                model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models"))
                if model_dir.exists():
                    for entry in model_dir.iterdir():
                        if entry.is_dir():
                            meta_file = entry / "metas.json"
                            if meta_file.exists():
                                try:
                                    with open(meta_file, "r", encoding="utf-8") as f:
                                        meta = json.load(f)
                                        u = str(meta.get("speakerUuid", "")).strip().lower()
                                        model_sub_dir = entry / "model"
                                        raw_styles = meta.get("styles", [])
                                        valid_styles = []
                                        # model/{styleId} ディレクトリが実際に存在するもののみ (C-2: 事前set走査でO(1)化)
                                        if model_sub_dir.exists():
                                            existing_style_dirs = {p.name for p in model_sub_dir.iterdir() if p.is_dir()}
                                            for st in raw_styles:
                                                sid = str(st.get("styleId", ""))
                                                if sid and sid in existing_style_dirs:
                                                    valid_styles.append(st)
                                        meta["styles"] = valid_styles
                                        if u and valid_styles:
                                            speakers_map[u] = meta
                                except Exception as e:
                                    logger.debug(f"Error reading metas.json from {entry}: {e}")

            if not speakers_map:
                logger.warning("No speakers found from COEIROINK Engine or local disk.")
                return 0

            # 実在スタイルをレジストリに登録
            registered_voice_ids = set()
            count = 0
            for speaker_uuid, spk in speakers_map.items():
                char_name = spk.get("speakerName", "")
                styles = spk.get("styles", [])

                for style in styles:
                    style_id = style.get("styleId")
                    style_name = style.get("styleName", "")
                    voice_id = f"ci_{style_id}"
                    # 同一style_id重複回避のため、既に存在する場合はuuidを含める
                    if voice_id in self.config.voices and getattr(self.config.voices[voice_id], "voice_name", "") != f"{speaker_uuid}_{style_id}":
                        voice_id = f"ci_{speaker_uuid[:8]}_{style_id}"

                    # 性別の推定
                    male_keywords = ["男", "少年", "青年", "おじ", "男性"]
                    gender = "male" if any(k in char_name for k in male_keywords) else "female"

                    self.config.voices[voice_id] = VoiceConfig(
                        id=voice_id,
                        name=f"{char_name} ({style_name})",
                        gender=gender,
                        description=f"COEIROINK: {char_name} - {style_name}",
                        provider="coeiroink",
                        voice_name=f"{speaker_uuid}_{style_id}",
                        style_id=style_id,
                        fallback_provider="azure",
                        fallback_voice="ja-JP-NanamiNeural"
                    )
                    registered_voice_ids.add(voice_id)
                    count += 1

            # 3. 過去のキャッシュ等から読み込まれた「実機に存在しない未実在スタイル」を完全パージ
            purged_ids = []
            for vid, v in list(self.config.voices.items()):
                if v.provider == "coeiroink":
                    if vid not in registered_voice_ids:
                        self.config.voices.pop(vid, None)
                        purged_ids.append(vid)

            if purged_ids:
                logger.warning(f"Purged {len(purged_ids)} non-existent COEIROINK styles from voice registry: {purged_ids[:10]}...")

            if count > 0 or purged_ids:
                self.save_voices_cache()

            logger.info(f"Registered {count} COEIROINK voice models dynamically into registry (purged {len(purged_ids)} invalid styles).")
            return count
        except Exception as e:
            logger.error(f"Error during COEIROINK dynamic voice initialization: {e}", exc_info=True)
            return 0

    async def close(self) -> None:
        """リソースの解放"""
        await self.azure_client.close()
        await self.google_client.close()
        await self.voicevox_client.close()
        await self.sharevox_client.close()
        await self.coeiroink_client.close()
        await self.edge_client.close()
        await self.openjtalk_client.close()
        if getattr(self, "voice_clone_client", None) is not None:
            try:
                await self.voice_clone_client.close()
            except Exception:
                pass
        for ws_node in list(self.ws_worker_nodes.values()):
            try:
                await ws_node.close()
            except Exception:
                pass
        self.ws_worker_nodes.clear()
        for m_node in list(self.modal_worker_nodes.values()):
            try:
                await m_node.close()
            except Exception:
                pass
        self.modal_worker_nodes.clear()
        for pool in (self.voicevox_pool, self.sharevox_pool, self.coeiroink_pool):
            if pool and hasattr(pool, "close"):
                try:
                    await pool.close()
                except Exception:
                    pass

    def register_ws_worker_node(self, ws_node: Any):
        """ボランティア型 WebSocket ワーカーノードを対応プールに動的配備"""
        self.ws_worker_nodes[ws_node.id] = ws_node
        for eng in ws_node.supported_engines:
            if eng in ws_node.turned_off_engines:
                continue
            if eng == "voicevox":
                self.voicevox_pool.add_node(ws_node)
            elif eng == "coeiroink":
                self.coeiroink_pool.add_node(ws_node)
            elif eng == "sharevox":
                self.sharevox_pool.add_node(ws_node)
        logger.info(f"✨ [TTSManager] WS Worker '{ws_node.id}' registered for engines: {ws_node.supported_engines}")

    def unregister_ws_worker_node(self, node_id: str):
        """切断された WebSocket ワーカーノードを全プールから安全に離脱"""
        ws_node = self.ws_worker_nodes.pop(node_id, None)
        if ws_node:
            for eng in ws_node.supported_engines:
                if eng == "voicevox":
                    self.voicevox_pool.remove_node(node_id)
                elif eng == "coeiroink":
                    self.coeiroink_pool.remove_node(node_id)
                elif eng == "sharevox":
                    self.sharevox_pool.remove_node(node_id)
            try:
                safe_create_task(ws_node.close(), name=f"close_ws_worker_{node_id}")
            except Exception:
                pass
            logger.info(f"🔌 [TTSManager] WS Worker '{node_id}' unregistered from pools.")

    def register_modal_worker_node(self, modal_node: Any):
        """Modal サーバーレス GPU ワーカーノードを対応プールへ動的配備"""
        worker_id = str(getattr(modal_node, "worker_id", modal_node.id))
        old = self.modal_worker_nodes.get(worker_id)
        if old is not None and old is not modal_node:
            self.unregister_modal_worker_node(worker_id)
        self.modal_worker_nodes[worker_id] = modal_node
        pool_map = {
            "voicevox": self.voicevox_pool,
            "coeiroink": self.coeiroink_pool,
            "sharevox": self.sharevox_pool,
        }
        for eng in getattr(modal_node, "supported_engines", []):
            pool = pool_map.get(str(eng).lower())
            if pool:
                pool.add_node(modal_node)
        logger.info(
            f"☁️ [TTSManager] Modal Worker '{worker_id}' ({modal_node.label}) registered for engines: "
            f"{modal_node.supported_engines}"
        )

    def unregister_modal_worker_node(self, worker_id: str):
        """Modal サーバーレス GPU ワーカーノードを全プールから安全に離脱"""
        modal_node = self.modal_worker_nodes.pop(str(worker_id), None)
        if modal_node:
            for pool in (self.voicevox_pool, self.coeiroink_pool, self.sharevox_pool):
                pool.remove_node(modal_node.id)
            try:
                safe_create_task(modal_node.drain_and_close(), name=f"close_modal_worker_{worker_id}")
            except Exception:
                pass
            logger.info(f"🔌 [TTSManager] Modal Worker '{worker_id}' unregistered from pools.")

    async def start_heartbeat_monitor(self, interval_sec: float = 30.0):
        """全TTSノードプールおよびボランティアノードの定期ハートビート監視ループ"""
        logger.info("🩺 [TTSManager] Node heartbeat monitor loop started.")
        from src.tts.modal_node import current_utc_year_month
        while True:
            try:
                await asyncio.sleep(interval_sec)
                # 1. 各プールの定期タイムアウトチェック
                self.voicevox_pool.check_heartbeat_timeout(timeout_seconds=60.0)
                self.sharevox_pool.check_heartbeat_timeout(timeout_seconds=60.0)
                self.coeiroink_pool.check_heartbeat_timeout(timeout_seconds=60.0)

                # 2. WebSocket ボランティアノードのゾンビ接続・切断チェック
                now = time.time()
                dead_nodes = []
                for n_id, ws_node in list(self.ws_worker_nodes.items()):
                    if getattr(ws_node.ws, "closed", True) or (now - ws_node.last_heartbeat > 60.0):
                        dead_nodes.append(n_id)

                for dead_id in dead_nodes:
                    logger.warning(f"⚠️ [TTSManager] WS Worker '{dead_id}' heartbeat timed out or WS closed. Auto-unregistering.")
                    self.unregister_ws_worker_node(dead_id)

                # 3. Modal: 月替わりの集計リセットと、予算停止中ワーカーの復帰
                cur_ym = current_utc_year_month()
                for m_node in list(self.modal_worker_nodes.values()):
                    if hasattr(m_node, "roll_month_locked"):
                        await m_node.roll_month_locked(cur_ym)
                    else:
                        m_node.roll_month(cur_ym)
                if self.modal_resume_handler is not None:
                    await self.modal_resume_handler(cur_ym)
                if self.modal_idle_update_handler is not None:
                    await self.modal_idle_update_handler()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in TTSManager heartbeat monitor: {e}", exc_info=True)

    def _get_voice_config(
        self,
        speaker_id: str,
        user_id: Optional[int] = None,
        clone_grant: Optional[CloneGrant] = None,
    ) -> VoiceConfig:
        """話者IDからボイス定義を取得 (clone_grant 認可済みまたは本人一致時のみ許可、不一致時は既定話者へフォールバック)"""
        if is_clone_speaker_id(speaker_id):
            grant_ok = (
                clone_grant is not None
                and f"clone:{clone_grant.owner_id}" == str(speaker_id).strip()
            )
            if grant_ok or is_clone_owner(speaker_id, user_id):
                fallback_voice_id = self.config.default_speaker
                fallback_cfg = self.config.voices.get(fallback_voice_id)
                fb_provider = fallback_cfg.provider if fallback_cfg else self.config.tts_primary
                if clone_grant is not None and clone_grant.is_custom:
                    clone_name, desc = "カスタム音声 (合成音声)", "管理者登録のカスタム音声 (合成音声)"
                elif clone_grant is not None and not clone_grant.is_owner:
                    clone_name, desc = "共有ボイス (合成音声)", "共有ボイスクローン (合成音声)"
                else:
                    clone_name, desc = "マイボイス (合成音声)", "本人限定ボイスクローン (合成音声)"
                return VoiceConfig(
                    id=speaker_id,
                    name=clone_name,
                    gender="custom",
                    description=desc,
                    provider=CLONE_PROVIDER,
                    voice_name=speaker_id,
                    fallback_provider=fb_provider,
                    fallback_voice=fallback_voice_id,
                    hidden=True,
                )
            logger.warning(
                f"🚫 [VoiceClone] Blocked unauthorized or unauthenticated access to '{speaker_id}' "
                f"(requester user_id={user_id}). Falling back to default speaker."
            )
            if self.config.default_speaker in self.config.voices:
                return self.config.voices[self.config.default_speaker]
            return VoiceConfig(
                id=self.config.default_speaker or "nanami",
                name="Nanami",
                gender="female",
                description="デフォルト話者",
                azure_voice="ja-JP-NanamiNeural",
                google_voice="ja-JP-Neural2-B",
                provider="azure",
            )
        if speaker_id in self.config.voices:
            return self.config.voices[speaker_id]
        if self.config.default_speaker in self.config.voices:
            return self.config.voices[self.config.default_speaker]
        # 設定が空の場合のフォールバック
        return VoiceConfig(
            id=speaker_id,
            name="Nanami",
            gender="female",
            description="デフォルト話者",
            azure_voice="ja-JP-NanamiNeural",
            google_voice="ja-JP-Neural2-B",
            provider="azure"
        )

    @property
    def last_synthesis_meta(self) -> Dict[str, Any]:
        """直近の合成結果。同時に合成が進む場面では `get_audio_with_meta` を使うこと。"""
        return self.__dict__.get("_last_synthesis_meta", {})

    @last_synthesis_meta.setter
    def last_synthesis_meta(self, value: Dict[str, Any]) -> None:
        self.__dict__["_last_synthesis_meta"] = value
        own = _CTX_SYNTHESIS_META.get()
        if own is not None:
            own.clear()
            own.update(value)

    def _clone_worker_label(self) -> str:
        """この発言のボイスクローンを合成したマシン名"""
        own = CURRENT_CLONE_ENGINE.get()
        if own and own.get("label"):
            return own["label"]
        return getattr(getattr(self, "voice_clone_client", None), "last_worker_label", "VoiceClone")

    def _get_worker_label_for_provider(self, provider: str) -> str:
        """プロバイダーごとの直近処理ワーカー名を取得 (並列タスクローカル値を最優先)"""
        if provider == CLONE_PROVIDER:
            return self._clone_worker_label()
        ctx_map = _CTX_WORKER_LABELS.get()
        if ctx_map and provider in ctx_map and ctx_map[provider]:
            return ctx_map[provider]
        client_map = {
            "voicevox": self.voicevox_client,
            "sharevox": self.sharevox_client,
            "coeiroink": self.coeiroink_client,
            "edge": self.edge_client,
            "azure": self.azure_client,
            "google": self.google_client,
            "openjtalk": self.openjtalk_client,
        }
        client = client_map.get(provider)
        if client:
            return getattr(client, "last_worker_label", provider)
        return provider

    def _local_pool_for(self, provider: str) -> Any:
        return {
            "voicevox": self.voicevox_pool,
            "sharevox": self.sharevox_pool,
            "coeiroink": self.coeiroink_pool,
        }.get((provider or "").lower())

    def peek_earliest_finish(
        self,
        provider: str,
        text_len: int,
        model_name: Optional[str] = None,
        guild_id: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """完了予測が最短のローカルノード (先頭パーツの割当先予測)。ローカル以外・ノード無しは空 dict"""
        pool = self._local_pool_for(provider)
        if not pool or not hasattr(pool, "peek_earliest_finish"):
            return {}
        node, eta_ms = pool.peek_earliest_finish(text_len, model_name=model_name, guild_id=guild_id)
        if node is None:
            return {}
        return {
            "node": node,
            "worker_label": node.short_label,
            "machine_name": getattr(node, "machine_name", ""),
            "has_gpu": bool(node.has_gpu),
            "eta_ms": eta_ms
        }

    def get_planning_nodes(
        self,
        provider: str,
        model_name: Optional[str] = None,
        guild_id: Optional[Any] = None,
    ) -> List[Dict[str, Any]]:
        """先頭パーツ長の計画用ノードスナップショット: [{label, pending_ms, est_ms(L)}]"""
        pool = self._local_pool_for(provider)
        if not pool or not hasattr(pool, "_filter_available_nodes"):
            return []
        available = pool._filter_available_nodes(model_name, guild_id)
        cands = pool._earliest_finish_candidates(available, model_name)
        return [
            {
                "label": n.short_label,
                "pending_ms": float(n.pending_est_ms),
                "est_ms": (lambda L, _n=n: pool.estimate_node_ms(_n, L)),
            }
            for n in cands
        ]

    def get_expected_worker_info(
        self,
        provider: str,
        model_name: Optional[str] = None,
        text_len: int = 10,
        guild_id: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        指定プロバイダーでこれから推論を行う際に選択される最優先稼働ノードの情報を取得 (Adaptive Preroll 推定用)。
        過去の last_worker_label ではなく、現在オンラインな NodePool の最優先ノードをリアルタイム参照する。
        """
        prov = (provider or "").lower()
        pool_map = {
            "voicevox": self.voicevox_pool,
            "sharevox": self.sharevox_pool,
            "coeiroink": self.coeiroink_pool,
        }
        pool = pool_map.get(prov)
        if pool and hasattr(pool, "peek_best_node"):
            best_node = pool.peek_best_node(is_longest_chunk=True, model_name=model_name, guild_id=guild_id)
            if best_node is not None:
                is_loaded = None
                if prov == "coeiroink":
                    is_loaded = best_node.has_model_in_ram(model_name) if model_name else bool(best_node.specs.get("ram_models"))
                est_ms = None
                try:
                    prof = latency_profiler.get_or_create(best_node, engine_name=prov)
                    if prof.sample_count >= 2:
                        est_ms = prof.estimate(text_len)
                except Exception:
                    pass
                return {
                    "worker_label": best_node.short_label,
                    "has_gpu": bool(best_node.has_gpu),
                    "is_model_loaded": is_loaded,
                    "estimated_node_ms": est_ms,
                }

        # クラウドまたは稼働ノード未検出時のフォールバック
        lbl = self._get_worker_label_for_provider(prov)
        is_loaded = False if prov == "coeiroink" else None
        return {
            "worker_label": lbl,
            "has_gpu": False,
            "is_model_loaded": is_loaded,
            "estimated_node_ms": None,
        }

    def _acquire_local_task(
        self,
        key: Tuple[Any, ...],
        factory: Callable[[], Awaitable[Optional[bytes]]],
    ) -> Tuple[asyncio.Task, "_InflightLocal", Any]:
        """
        ローカル合成タスクを取得。chunk_singleflight=on なら同一 key の実行中タスクに合流する。
        戻り値: (task, entry, joined) — joined は True (合流) / "shadow" (shadow で合流可能だった) / False
        """
        mode = getattr(self.config, "chunk_singleflight", "off")
        existing = self._inflight_local.get(key)
        if existing is not None and existing.task.done():
            existing = None
        if mode == "on" and existing is not None:
            existing.waiters += 1
            return existing.task, existing, True

        joined: Any = False
        if mode == "shadow" and existing is not None:
            self.singleflight_shadow_hits += 1
            joined = "shadow"
            logger.info(f"🔁 [Singleflight:shadow] Duplicate local synthesis would have been joined: '{key[2][:15]}...' (hits={self.singleflight_shadow_hits})")

        entry = _InflightLocal(asyncio.create_task(factory()))
        if mode in ("on", "shadow") and existing is None:
            self._inflight_local[key] = entry

            def _cleanup(_t: asyncio.Task, k=key, e=entry) -> None:
                if self._inflight_local.get(k) is e:
                    del self._inflight_local[k]
            entry.task.add_done_callback(_cleanup)
        return entry.task, entry, joined

    @staticmethod
    def _release_local_task(entry: "_InflightLocal", cancel_if_last: bool) -> None:
        """待ち手を1つ減らし、最後の待ち手かつ指定時のみローカル合成を取り消す"""
        entry.waiters -= 1
        if entry.waiters <= 0 and cancel_if_last and not entry.task.done():
            entry.task.cancel()

    def _store_chunk_meta(
        self,
        text: str,
        speaker_id: str,
        original_provider: str,
        used_provider: str,
        failed_providers: List[str],
        pure_synth_ms: float,
        worker_label: str = "",
        is_cached: bool = False,
    ) -> Dict[str, Any]:
        meta = {
            "text": text,
            "speaker_id": speaker_id,
            "original_provider": original_provider,
            "provider": used_provider,
            "is_fallback": (used_provider != original_provider) or bool(failed_providers),
            "failed_providers": list(failed_providers),
            "pure_synth_ms": round(pure_synth_ms, 1),
            "worker": worker_label or self._get_worker_label_for_provider(used_provider),
            "is_cached": is_cached,
            "joined_inflight": self._inflight_join_info.pop((str(speaker_id), text), None),
        }
        self.last_chunk_meta = meta
        if len(self._recent_chunk_meta) > 128:
            self._recent_chunk_meta.clear()
        self._recent_chunk_meta[(str(speaker_id), text)] = meta
        return meta

    def get_last_chunk_meta(self, text: str, speaker_id: str) -> Dict[str, Any]:
        """直近に get_chunk_audio で処理されたチャンクの合成メタデータ（フォールバック有無・純粋推論時間等）を取得"""
        return self._recent_chunk_meta.get((str(speaker_id), text)) or self.last_chunk_meta or {}

    async def _record_usage_safe(self, provider: str, char_count: int, is_fallback: bool = False) -> None:
        if not self.db or not provider:
            return
        try:
            if is_fallback:
                await self.db.record_tts_usage(provider, char_count, is_fallback=True)
            else:
                await self.db.record_tts_usage(provider, char_count)
        except TypeError:
            await self.db.record_tts_usage(provider, char_count)

    def _record_failure_bg(self, failed_provider: str) -> None:
        if self.db and failed_provider and hasattr(self.db, "record_tts_failure"):
            safe_create_task(
                self.db.record_tts_failure(failed_provider),
                name=f"record_tts_fail_{failed_provider}"
            )

    @staticmethod
    def concatenate_wavs(wav_bytes_list: List[bytes], pause_durations_ms: Optional[List[int]] = None) -> bytes:
        """
        複数の 24kHz/16bit/Mono PCM WAV バイナリをインメモリで超低遅延（0.05ms）連結。
        パーツ間に自然な無音PCMギャップをミリ秒単位で直接挿入する。
        """
        if not wav_bytes_list:
            return b""
        if len(wav_bytes_list) == 1:
            return wav_bytes_list[0]

        pcm_frames = []
        params = None

        for idx, wav_bytes in enumerate(wav_bytes_list):
            if not wav_bytes:
                continue
            try:
                with wave.open(io.BytesIO(wav_bytes), 'rb') as r:
                    if params is None:
                        params = r.getparams()
                    frames = r.readframes(r.getnframes())
                    pcm_frames.append(frames)

                    # パーツ間の無音ギャップ挿入 (末尾パーツの後には挿入しない)
                    if pause_durations_ms and idx < len(pause_durations_ms) and idx < len(wav_bytes_list) - 1:
                        ms = pause_durations_ms[idx]
                        if ms > 0 and params:
                            bytes_per_ms = int(params.framerate * params.sampwidth * params.nchannels / 1000)
                            pcm_frames.append(b'\x00' * (bytes_per_ms * ms))
            except Exception as e:
                logger.error(f"Error reading WAV frames during concatenation: {e}")
                continue

        if not pcm_frames or params is None:
            return wav_bytes_list[0] if wav_bytes_list else b""

        out_io = io.BytesIO()
        with wave.open(out_io, 'wb') as w:
            # 連結後のフレーム数を 0 から安全に開始 (writeframes/close時に実フレーム数でヘッダーが確定される)
            # 入力WAVの巨大フレーム数 (0x7FFFFFFF等) によるヘッダーオーバーフロー ('L' format error) を完全防止
            w.setparams((
                params.nchannels,
                params.sampwidth,
                params.framerate,
                0,
                params.comptype,
                params.compname
            ))
            w.writeframes(b"".join(pcm_frames))
        return out_io.getvalue()

    @staticmethod
    def _build_beep_wav_24k_mono(duration_sec: float = 0.4) -> bytes:
        """ファイル結合フォールバック (get_audio_path) 用に 24kHz 16-bit Mono WAV 形式の自主規制ピー音を生成"""
        from src.utils.streaming_audio import generate_beep_pcm
        stereo_pcm = generate_beep_pcm(duration_sec=max(0.15, float(duration_sec or 0.4)), sample_rate=24000)
        # stereo (L, R 同一) から L チャンネルのみを抽出して 24kHz Mono 16-bit PCM 化
        n_frames = len(stereo_pcm) // 4
        mono_pcm = bytearray(n_frames * 2)
        mono_pcm[0::2] = stereo_pcm[0 : n_frames * 4 : 4]
        mono_pcm[1::2] = stereo_pcm[1 : n_frames * 4 : 4]
        out_io = io.BytesIO()
        with wave.open(out_io, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(24000)
            w.writeframes(bytes(mono_pcm))
        return out_io.getvalue()

    def _build_sound_wav(self, chunk: TextChunk) -> bytes:
        """ピー音または効果音のチャンクを、合成音声とつなげられる WAV にする。"""
        if chunk.sfx_id:
            return effect_wav_24k_mono(data_dir_of(self.config), chunk.sfx_id, chunk.sfx_volume)
        return self._build_beep_wav_24k_mono(chunk.beep_duration_sec)

    async def _synthesize_with_beeps(
        self, text: str, speaker_id: str, pitch: str, speed: float, **kwargs: Any
    ) -> Tuple[bytes, str]:
        """NGワードの位置にピー音、効果音ワードの位置に効果音を挟んで合成し、(WAV, プロバイダー) を返す。一部でも代替音声なら代替側を返す。"""
        chunks = TextCleaner.split_at_beeps(text) if TextCleaner.has_beep(text) else [TextChunk(text=text)]
        if is_clone_speaker_id(speaker_id):
            chunks = carry_styles(chunks)
        spoken = [c for c in chunks if not c.is_beep]
        results = await asyncio.gather(
            *(self._synthesize_single_chunk(c.text, speaker_id, pitch, speed, **kwargs) for c in spoken)
        )
        expected = self._get_voice_config(speaker_id).provider if not is_clone_speaker_id(speaker_id) else CLONE_PROVIDER
        used = next((r[1] for r in results if r[1] != expected), expected)
        wavs = iter(r[0] for r in results)
        parts = [self._build_sound_wav(c) if c.is_beep else next(wavs) for c in chunks]
        return self.concatenate_wavs(parts, [c.pause_after_ms for c in chunks]), used

    async def _try_local_engine(
        self,
        engine_name: str,
        client: Any,
        pool: Any,
        text: str,
        style_val: str,
        pitch: str,
        speed: float,
        is_longest_chunk: bool = False,
        prefer_earliest_finish: bool = False,
        avoid_nodes: Optional[Set[str]] = None,
        guild_id: Optional[Any] = None,
        precomputed_query: Optional[Dict[str, Any]] = None,
        precomputed_prosody_detail: Optional[List[Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> Optional[bytes]:
        """
        ローカルTTSエンジン（VOICEVOX, SHAREVOX, COEIROINK）の共通合成処理 (A-5, E-4)。
        外部GPUワーカーの先行実行、コンテナ自動起動、スロット排他ロック、障害ハンドリングを一元化。
        """
        if not client.is_available() or is_engine_turned_off(pool):
            return None
        route_kwargs: Dict[str, Any] = {}
        if prefer_earliest_finish:
            route_kwargs["prefer_earliest_finish"] = True
        if avoid_nodes:
            route_kwargs["avoid_nodes"] = avoid_nodes
        if guild_id is not None:
            route_kwargs["guild_id"] = guild_id
        if precomputed_query is not None and engine_name in ("voicevox", "sharevox"):
            route_kwargs["precomputed_query"] = precomputed_query
        if precomputed_prosody_detail is not None and engine_name == "coeiroink":
            route_kwargs["precomputed_prosody_detail"] = precomputed_prosody_detail
        if pre_phoneme_length is not None:
            route_kwargs["pre_phoneme_length"] = pre_phoneme_length
        if post_phoneme_length is not None:
            route_kwargs["post_phoneme_length"] = post_phoneme_length

        # 外部GPUノードが稼働している場合は、Master自機コンテナ起動とホスト排他ロックをバイパスして即時並行実行
        model_name = str(style_val) if engine_name == "coeiroink" and style_val else None
        style_id_int: Optional[int] = None
        if engine_name in ("voicevox", "sharevox"):
            try:
                raw_s = str(style_val or "")
                for pfx in ("vv_", "sv_"):
                    if raw_s.startswith(pfx):
                        raw_s = raw_s[len(pfx):]
                style_id_int = int(raw_s)
            except (ValueError, TypeError):
                style_id_int = None

        has_ready_gpu = pool.has_active_external_gpu_node(guild_id, model_name)
        has_local_gpu = (
            pool.has_active_non_modal_gpu_node(guild_id, model_name)
            if hasattr(pool, "has_active_non_modal_gpu_node")
            else has_ready_gpu
        )
        if not has_ready_gpu and not has_local_gpu:
            # 使える GPU (Master ローカル含む) が無いので、未起動の Modal があれば裏で起動を始めておく
            pool.kick_cold_nodes(guild_id, model_name, style_id=style_id_int)
        if has_ready_gpu:
            try:
                return await client.synthesize(
                    text=text,
                    voice_name=style_val,
                    pitch=pitch,
                    speed=speed,
                    is_longest_chunk=is_longest_chunk,
                    **route_kwargs
                )
            except Exception as e:
                logger.warning(f"{engine_name.upper()} external GPU chunk synthesis failed: {e}")

        # 外部ノードプールに利用可能なノード (engine/model 対応済み) が1台もいない場合、Master自機コンテナの起動を試行
        has_ready_any = pool_has_ready_node(pool, guild_id, engine=engine_name, model_name=model_name)
        if self.resource_manager and not has_ready_any:
            ready = await self.resource_manager.start_engine(engine_name, wait_healthy=True, timeout=25.0)
            if not ready and not pool_has_ready_node(pool, guild_id, engine=engine_name, model_name=model_name, include_cold=True):
                return None

        # 外部ノード (外部 CPU ワーカーや起動済み Modal) へ委譲できる場合は Master CPU 保護スロットを占有しない
        has_ready_external = any(
            getattr(n, "is_external", False)
            and n.is_available
            and is_node_allowed_now(n)
            and not is_cold_node(n)
            and n.supports_model(engine_name, model_name)
            and (style_id_int is None or not hasattr(n, "supports_style") or n.supports_style(style_id_int))
            and (not getattr(n, "exclusive_guild_id", None) or (guild_id is not None and str(n.exclusive_guild_id) == str(guild_id)))
            for n in getattr(pool, "nodes", [])
        )
        if has_ready_external:
            try:
                res = await client.synthesize(
                    text=text,
                    voice_name=style_val,
                    pitch=pitch,
                    speed=speed,
                    is_longest_chunk=is_longest_chunk,
                    **route_kwargs
                )
                if res and self.resource_manager:
                    self.resource_manager.mark_engine_used(engine_name)
                return res
            except Exception as e:
                logger.warning(f"{engine_name.upper()} external chunk synthesis failed: {e}")
                return None

        slot_ctx = self.resource_manager.acquire_synthesis_slot(engine_name) if self.resource_manager else self._local_synthesis_lock
        try:
            async with slot_ctx:
                res = await client.synthesize(
                    text=text,
                    voice_name=style_val,
                    pitch=pitch,
                    speed=speed,
                    is_longest_chunk=is_longest_chunk,
                    **route_kwargs
                )
                if res and self.resource_manager:
                    self.resource_manager.mark_engine_used(engine_name)
                return res
        except (HighLoadFallbackException, SynthesisTimeoutException) as e:
            logger.info(f"{engine_name.upper()} deferred/bypassed by adaptive load controller: {e}")
            return None
        except Exception as e:
            logger.warning(f"{engine_name.upper()} chunk synthesis failed: {e}")
        return None

    async def _synthesize_single_chunk(
        self,
        text: str,
        speaker_id: str,
        pitch: str,
        speed: float,
        is_longest_chunk: bool = False,
        speculative_timeout: Optional[float] = None,
        speculative_deadline_fn: Optional[Callable[[], float]] = None,
        prefer_earliest_finish: bool = False,
        local_only: bool = False,
        avoid_nodes: Optional[Set[str]] = None,
        local_tts_kanji_reading: bool = True,
        depletion_deadline_fn: Optional[Callable[[], float]] = None,
        pre_resolved_local_text: Optional[str] = None,
        guild_id: Optional[Any] = None,
        precomputed_query: Optional[Dict[str, Any]] = None,
        precomputed_prosody_detail: Optional[List[Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
        user_id: int = 0,
        clone_epoch: Optional[int] = None,
        clone_grant: Optional[CloneGrant] = None,
    ) -> Tuple[bytes, str, str]:
        """
        単一のテキストパーツを合成。
        - speculative_deadline_fn: 投機発火の絶対時刻 (time.time() 基準) を返す関数。指定時は毎回再評価しながら待つ
          (再生タイムライン基準)。未指定時は従来の speculative_timeout (相対秒)
        - depletion_deadline_fn: 再生バッファが実際に枯渇する絶対時刻を返す関数 (Early Hedge + Late Commit 用)。
          クラウド音声が先に到着しても、枯渇直前まではローカルGPUの完了を優先待機して声変わりを防ぐ。
        - local_only: ローカルエンジンのみで合成し、投機・フォールバックしない (先行合成のキャッシュ温め用)
        - avoid_nodes: 同一発話内で別チャンクが割り当て済みのノード (分散ロードバランシング)
        - local_tts_kanji_reading: ローカルTTS送信時のみ SudachiPy 漢字かな補完を適用するか
        - プライマリプロバイダーを最優先
        - Google 95% (950,000文字) 到達時は課金防止のため自動バイパス
        - 障害時は Azure ➔ Google ➔ VOICEVOX の多層セーフティネットで自動フォールバック
        """
        voice_cfg = (
            self._get_voice_config(speaker_id, user_id=user_id, clone_grant=clone_grant)
            if is_clone_speaker_id(speaker_id)
            else self._get_voice_config(speaker_id)
        )
        if is_clone_speaker_id(speaker_id) and voice_cfg.provider != CLONE_PROVIDER:
            speaker_id = voice_cfg.id
        primary_provider = voice_cfg.provider

        # ローカルTTS専用: 事前解決済みテキストがあれば再利用して二重Sudachi解析を排除
        _local_text_cache: Optional[str] = pre_resolved_local_text
        _extra_local_kw: Dict[str, Any] = {"guild_id": guild_id} if guild_id is not None else {}
        if pre_phoneme_length is not None:
            _extra_local_kw["pre_phoneme_length"] = pre_phoneme_length
        if post_phoneme_length is not None:
            _extra_local_kw["post_phoneme_length"] = post_phoneme_length

        def _get_local_text() -> str:
            nonlocal _local_text_cache
            if _local_text_cache is None:
                _local_text_cache = (
                    TextCleaner.convert_kanji_for_local_tts(text)
                    if local_tts_kanji_reading
                    else text
                )
            return _local_text_cache

        async def _try_voicevox(style_val: str) -> Optional[bytes]:
            vv_kw = dict(_extra_local_kw)
            if precomputed_query is not None and primary_provider == "voicevox":
                vv_kw["precomputed_query"] = precomputed_query
            return await self._try_local_engine("voicevox", self.voicevox_client, self.voicevox_pool, _get_local_text(), style_val, pitch, speed, is_longest_chunk, prefer_earliest_finish, avoid_nodes, **vv_kw)

        async def _try_sharevox(style_val: str) -> Optional[bytes]:
            sv_kw = dict(_extra_local_kw)
            if precomputed_query is not None and primary_provider == "sharevox":
                sv_kw["precomputed_query"] = precomputed_query
            return await self._try_local_engine("sharevox", self.sharevox_client, self.sharevox_pool, _get_local_text(), style_val, pitch, speed, is_longest_chunk, prefer_earliest_finish, avoid_nodes, **sv_kw)

        async def _try_coeiroink(voice_val: str) -> Optional[bytes]:
            ci_kw = dict(_extra_local_kw)
            if precomputed_prosody_detail is not None and primary_provider == "coeiroink":
                ci_kw["precomputed_prosody_detail"] = precomputed_prosody_detail
            return await self._try_local_engine("coeiroink", self.coeiroink_client, self.coeiroink_pool, _get_local_text(), voice_val, pitch, speed, is_longest_chunk, prefer_earliest_finish, avoid_nodes, **ci_kw)

        preview_text = text[:30] + ("..." if len(text) > 30 else "")

        async def _try_edge(voice_name: str) -> Optional[bytes]:
            if not self.edge_client.is_available():
                return None
            try:
                t0 = time.time()
                res = await self.edge_client.synthesize(
                    text=text,
                    voice_name=voice_name,
                    pitch=pitch,
                    speed=speed
                )
                if res:
                    dur_ms = (time.time() - t0) * 1000.0
                    try:
                        latency_profiler.record_synth_direct("edge", len(text), dur_ms)
                    except Exception:
                        pass
                    logger.info(f"☁️ [EDGE-TTS] 音声合成完了 ({dur_ms:.0f}ms): クラウドAPI | text='{preview_text}'")
                return res
            except Exception as e:
                logger.warning(f"Edge-TTS chunk synthesis failed: {e}")
            return None

        async def _try_azure(voice_name: str) -> Optional[bytes]:
            if not self.azure_client.is_available():
                return None
            try:
                t0 = time.time()
                res = await self.azure_client.synthesize(
                    text=text,
                    voice_name=voice_name,
                    pitch=pitch,
                    speed=speed
                )
                if res:
                    dur_ms = (time.time() - t0) * 1000.0
                    try:
                        latency_profiler.record_synth_direct("azure", len(text), dur_ms)
                    except Exception:
                        pass
                    logger.info(f"☁️ [AZURE] 音声合成完了 ({dur_ms:.0f}ms): クラウドAPI | text='{preview_text}'")
                return res
            except (RateLimitError, TTSConnectionError) as e:
                logger.warning(f"Azure Speech chunk synthesis failed: {e}")
            except Exception as e:
                logger.error(f"Unexpected error in Azure Speech chunk synthesis: {e}")
            return None

        async def _try_google(voice_name: str) -> Optional[bytes]:
            if not self.google_client.is_available():
                return None
            # Google Cloud TTS 無料枠95% (950,000文字) 上限ガード (PERF-4: インメモリキャッシュ化 TTL 60s)
            if self.db:
                now_ts = time.time()
                last_t, cached_used = self._google_monthly_chars_cache
                if now_ts - last_t > 60.0:
                    try:
                        used = await self.db.get_provider_monthly_characters("google")
                        self._google_monthly_chars_cache = (now_ts, used)
                    except Exception as e:
                        logger.warning(f"Error checking Google TTS usage limit: {e}")
                        used = cached_used
                else:
                    used = cached_used

                limit = getattr(self.config, "google_monthly_limit_chars", 950000)
                if used >= limit:
                    logger.warning(
                        f"Google Cloud TTS 95% limit reached ({used}/{limit} chars). "
                        f"Bypassing Google to protect from billing."
                    )
                    return None

            try:
                t0 = time.time()
                res = await self.google_client.synthesize(
                    text=text,
                    voice_name=voice_name,
                    pitch=pitch,
                    speed=speed
                )
                if res:
                    dur_ms = (time.time() - t0) * 1000.0
                    try:
                        latency_profiler.record_synth_direct("google", len(text), dur_ms)
                    except Exception:
                        pass
                    logger.info(f"☁️ [GOOGLE] 音声合成完了 ({dur_ms:.0f}ms): クラウドAPI | text='{preview_text}'")
                    # キャッシュ文字数をインクリメント
                    t_c, u_c = self._google_monthly_chars_cache
                    self._google_monthly_chars_cache = (t_c, u_c + len(text))
                return res
            except Exception as e:
                logger.warning(f"Google Cloud TTS chunk synthesis failed: {e}")
            return None

        async def _try_openjtalk(voice_name: str) -> Optional[bytes]:
            if not self.openjtalk_client.is_available():
                return None
            try:
                t0 = time.time()
                res = await self.openjtalk_client.synthesize(
                    text=_get_local_text(),
                    voice_name=voice_name,
                    pitch=pitch,
                    speed=speed
                )
                if res:
                    dur_ms = (time.time() - t0) * 1000.0
                    try:
                        latency_profiler.record_synth_direct("openjtalk", len(text), dur_ms)
                    except Exception:
                        pass
                    logger.info(f"📢 [OPENJTALK] 音声合成完了 ({dur_ms:.0f}ms): ローカルエンジン | text='{preview_text}'")
                return res
            except Exception as e:
                logger.warning(f"OpenJTalk chunk synthesis failed: {e}")
            return None

        default_vv_style = str(getattr(self.config, "voicevox_default_fallback_style_id", 3))

        def _notify_fallback(orig_prov: str, fb_prov: str):
            try:
                alert_service.notify(
                    title=f"TTSエンジン障害・{fb_prov.upper()}退避",
                    message=f"エンジン `{orig_prov.upper()}` が応答不能となったため、`{fb_prov.upper()}` へフォールバック退避しました。\n対象テキスト: `{text[:30]}`",
                    category=CATEGORY_MASTER_ENGINE,
                    severity=SEVERITY_WARNING,
                    engine_name=orig_prov.upper()
                )
            except Exception:
                pass

        def _is_valid_wav(data: Optional[bytes]) -> bool:
            if not data or len(data) <= 44:
                return False
            if not data.startswith(b"RIFF"):
                return False
            return True

        # プロバイダーごとの合成呼び出しディスパッチャ (C-1) + 純粋推論時間計測
        provider_synth_ms_map: Dict[str, float] = {}
        failed_providers: List[str] = []

        async def _call_provider(prov: str, voice_val: str) -> Optional[bytes]:
            t_p_start = time.time()
            res: Optional[bytes] = None
            if prov == "voicevox":
                res = await _try_voicevox(voice_val)
            elif prov == "sharevox":
                res = await _try_sharevox(voice_val)
            elif prov == "coeiroink":
                res = await _try_coeiroink(voice_val)
            elif prov == "edge":
                res = await _try_edge(voice_val)
            elif prov == "azure":
                res = await _try_azure(voice_val)
            elif prov == "google":
                res = await _try_google(voice_val)
            elif prov == "openjtalk":
                res = await _try_openjtalk(voice_val)

            elapsed_p_ms = (time.time() - t_p_start) * 1000.0
            if res is not None and not _is_valid_wav(res):
                logger.warning(f"⚠️ Provider '{prov}' returned empty or invalid WAV ({len(res)} bytes). Treating as failure.")
                res = None
            if res is not None:
                provider_synth_ms_map[prov] = elapsed_p_ms
                client_obj = getattr(self, f"{prov}_client", None)
                if client_obj is not None:
                    cur_ctx = dict(_CTX_WORKER_LABELS.get() or {})
                    cur_ctx[prov] = getattr(client_obj, "last_worker_label", prov)
                    _CTX_WORKER_LABELS.set(cur_ctx)
            return res

        def _mark_prov_failed(prov: str) -> None:
            if prov and prov not in failed_providers:
                failed_providers.append(prov)
                self._record_failure_bg(prov)

        is_male = getattr(voice_cfg, "gender", "female") == "male"
        edge_fallback_voice = "ja-JP-KeitaNeural" if is_male else "ja-JP-NanamiNeural"
        google_fallback_voice = "ja-JP-Neural2-C" if is_male else "ja-JP-Neural2-B"

        # プライマリプロバイダーに応じたフォールバック計画テーブル (Azure -> Google -> Edge -> OpenJTalk)
        fallback_chains: Dict[str, List[Tuple[str, str]]] = {
            "voicevox": [
                ("voicevox", voice_cfg.get_primary_voice()),
                ("azure", voice_cfg.get_fallback_voice()),
                ("google", google_fallback_voice),
                ("edge", edge_fallback_voice),
                ("openjtalk", "ojt_mei_normal"),
            ],
            "sharevox": [
                ("sharevox", voice_cfg.get_primary_voice()),
                ("azure", voice_cfg.get_fallback_voice()),
                ("google", google_fallback_voice),
                ("edge", edge_fallback_voice),
                ("openjtalk", "ojt_mei_normal"),
            ],
            "coeiroink": [
                ("coeiroink", voice_cfg.get_primary_voice()),
                ("azure", voice_cfg.get_fallback_voice()),
                ("google", google_fallback_voice),
                ("edge", edge_fallback_voice),
                ("openjtalk", "ojt_mei_normal"),
            ],
            "openjtalk": [
                ("openjtalk", voice_cfg.get_primary_voice()),
                ("azure", voice_cfg.get_fallback_voice()),
                ("google", google_fallback_voice),
                ("edge", edge_fallback_voice),
            ],
            "edge": [
                ("edge", voice_cfg.get_primary_voice()),
                ("azure", voice_cfg.get_fallback_voice()),
                ("google", google_fallback_voice),
                ("voicevox", default_vv_style),
                ("openjtalk", "ojt_mei_normal"),
            ],
            "google": [
                ("google", voice_cfg.get_primary_voice()),
                ("azure", voice_cfg.get_fallback_voice()),
                ("edge", edge_fallback_voice),
                ("voicevox", default_vv_style),
                ("openjtalk", "ojt_mei_normal"),
            ],
            "azure": [
                ("azure", voice_cfg.get_primary_voice()),
                ("google", voice_cfg.get_fallback_voice()),
                ("edge", edge_fallback_voice),
                ("voicevox", default_vv_style),
                ("openjtalk", "ojt_mei_normal"),
            ],
        }

        if primary_provider == CLONE_PROVIDER:
            vc_client = getattr(self, "voice_clone_client", None)
            if vc_client is not None and vc_client.is_available() and self.db is not None:
                t_vc_start = time.time()
                if CURRENT_CLONE_ENGINE.get() is None:
                    CURRENT_CLONE_ENGINE.set({})
                try:
                    data_dir = getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))
                    effective_owner = clone_grant.owner_id if clone_grant is not None else user_id
                    allow_cloud = bool(clone_grant.cloud_inference_allowed) if clone_grant is not None else False
                    wav_bytes, _ep = await vc_client.synthesize_for_user(
                        db=self.db,
                        data_dir=data_dir,
                        user_id=user_id,
                        text=text,
                        speed=speed,
                        expected_epoch=clone_epoch,
                        owner_id=effective_owner,
                        allow_cloud=allow_cloud,
                    )
                    if wav_bytes and _is_valid_wav(wav_bytes):
                        dur_ms = (time.time() - t_vc_start) * 1000.0
                        cur_ctx = dict(_CTX_WORKER_LABELS.get() or {})
                        cur_ctx[CLONE_PROVIDER] = self._clone_worker_label()
                        _CTX_WORKER_LABELS.set(cur_ctx)
                        self._store_chunk_meta(
                            text=text,
                            speaker_id=speaker_id,
                            original_provider=primary_provider,
                            used_provider=CLONE_PROVIDER,
                            failed_providers=[],
                            pure_synth_ms=dur_ms,
                            worker_label=cur_ctx[CLONE_PROVIDER],
                        )
                        return wav_bytes, CLONE_PROVIDER, speaker_id
                except PermissionError:
                    # 同意撤回・epoch 不一致・無効時はフォールバックして安全に継続または呼び出し側で破棄
                    logger.info(f"[VoiceClone] Access denied/revoked for user {user_id}; falling back to default speaker.")
                    _mark_prov_failed(CLONE_PROVIDER)
                except FileNotFoundError:
                    logger.info(f"[VoiceClone] Reference audio missing on this node for user {user_id}; falling back.")
                    _mark_prov_failed(CLONE_PROVIDER)
                except VoiceCloneStartingError:
                    # 故障ではないため、失敗の統計には入れない
                    logger.info(f"[VoiceClone] Engine is starting; using default speaker for user {user_id} until ready.")
                    failed_providers.append(CLONE_PROVIDER)
                except Exception as vc_err:
                    logger.warning(f"[VoiceClone] Synthesis failed for user {user_id} ({vc_err}); falling back.")
                    _mark_prov_failed(CLONE_PROVIDER)
            else:
                vc_reason = "vc_client_missing"
                if vc_client is not None:
                    reasons = []
                    if not VoiceCloneCrypto(data_dir=getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))).is_enabled():
                        reasons.append("kek_disabled")
                    if not str(getattr(self.config, "voice_clone_engine_secret", "") or "").strip():
                        reasons.append("engine_secret_missing")
                    if not vc_client.get_pool_status():
                        reasons.append("pool_empty")
                    if self.db is None:
                        reasons.append("db_missing")
                    vc_reason = ",".join(reasons) if reasons else "unavailable"
                logger.warning(f"[VoiceClone] Engine unavailable for user {user_id} (reason={vc_reason}); falling back to default speaker.")
                _mark_prov_failed(CLONE_PROVIDER)

            voices_map = getattr(self.config, "voices", None) or {}
            default_spk = getattr(self.config, "default_speaker", "nanami")
            clone_fallback_cfg = voices_map.get(default_spk)
            clone_fb_provider = clone_fallback_cfg.provider if clone_fallback_cfg else "azure"
            clone_fb_voice = clone_fallback_cfg.get_primary_voice() if clone_fallback_cfg else "ja-JP-NanamiNeural"
            chain = [
                (clone_fb_provider, clone_fb_voice),
                ("azure", "ja-JP-NanamiNeural"),
                ("google", google_fallback_voice),
                ("edge", edge_fallback_voice),
                ("openjtalk", "ojt_mei_normal"),
            ]
        else:
            chain = fallback_chains.get(primary_provider) or fallback_chains["azure"]

        # 投機的デュアルストリーミング (Speculative Dual-Streaming) (IDEA-2):
        # プライマリがローカルエンジンの場合、締切までにローカルが完了しなければクラウド (Azure) に並行投機リクエストを発行
        if primary_provider in ("voicevox", "sharevox", "coeiroink") and len(chain) > 1:
            prim_prov, prim_param = chain[0]
            cloud_prov, cloud_param = chain[1]

            # 同一パーツのローカル合成を共有 (先行合成と再生側の二重発注防止)
            local_task_text = _get_local_text()
            # キャッシュキーと同じプロソディ署名 (読み・アクセント・F0・境界無音長) で合流可否を判定し、
            # 同一テキストでも抑揚や無音長が異なるチャンク同士が誤って同じ音声を共有しないようにする
            prosody_sig = self._build_prosody_cache_signature(
                precomputed_query=precomputed_query,
                precomputed_prosody_detail=precomputed_prosody_detail,
                pre_phoneme_length=pre_phoneme_length,
                post_phoneme_length=post_phoneme_length,
            )
            prim_task, inflight_entry, joined = self._acquire_local_task(
                (prim_prov, prim_param, local_task_text, str(pitch), float(speed), prosody_sig or "", str(guild_id or "")),
                lambda: _call_provider(prim_prov, prim_param),
            )
            join_key = (str(speaker_id), text)
            self._inflight_join_info.pop(join_key, None)
            self._inflight_join_info[join_key] = joined
            while len(self._inflight_join_info) > 512:
                self._inflight_join_info.pop(next(iter(self._inflight_join_info)), None)
            t_prim_start = time.time()
            cloud_task: Optional[asyncio.Task] = None

            def _prim_result() -> Optional[bytes]:
                try:
                    audio = prim_task.result()
                except BaseException:
                    return None
                if audio is not None and _is_valid_wav(audio) and prim_prov not in provider_synth_ms_map:
                    # 合流した側は自分の待ち時間を純粋推論時間として記録
                    provider_synth_ms_map[prim_prov] = (time.time() - t_prim_start) * 1000.0
                return audio if (audio is not None and _is_valid_wav(audio)) else None

            try:
                if local_only:
                    # 先行合成: 投機もフォールバックもせず、ローカルの完了 (キャッシュ温め) のみを待つ
                    await asyncio.wait([prim_task])
                    audio = _prim_result()
                    if audio is None:
                        raise TTSError(f"Local-only synthesis failed for chunk '{text[:15]}...'")
                    self._store_chunk_meta(
                        text=text,
                        speaker_id=speaker_id,
                        original_provider=primary_provider,
                        used_provider=prim_prov,
                        failed_providers=failed_providers,
                        pure_synth_ms=provider_synth_ms_map.get(prim_prov, 0.0),
                    )
                    return audio, prim_prov, prim_param

                if speculative_deadline_fn is None and speculative_timeout is None:
                    base_spec_timeout = float(os.getenv("SPECULATIVE_TIMEOUT_SECONDS", getattr(self.config, "speculative_timeout_seconds", 2.5)))
                    try:
                        pool = self._local_pool_for(prim_prov) if hasattr(self, "_local_pool_for") else None
                        cand_nodes = pool.nodes if pool and hasattr(pool, "nodes") else None
                        speculative_timeout = latency_profiler.calculate_dynamic_speculative_timeout(
                            base_timeout=base_spec_timeout,
                            engine=prim_prov,
                            text_len=len(text),
                            chunk_index=0,
                            buffer_headroom_sec=0.0,
                            candidate_nodes=cand_nodes,
                        )
                    except Exception:
                        speculative_timeout = base_spec_timeout

                try:
                    if speculative_deadline_fn is not None:
                        # 再生タイムライン基準: 締切は再生の進行で延びたり縮んだりするため、100ms ごとに再評価
                        while not prim_task.done():
                            remaining = speculative_deadline_fn() - time.time()
                            if remaining <= 0:
                                break
                            await asyncio.wait([prim_task], timeout=min(remaining, 0.1))
                    else:
                        await asyncio.wait([prim_task], timeout=speculative_timeout)
                    if prim_task.done():
                        audio = _prim_result()
                        if audio is not None:
                            self._store_chunk_meta(
                                text=text,
                                speaker_id=speaker_id,
                                original_provider=primary_provider,
                                used_provider=prim_prov,
                                failed_providers=failed_providers,
                                pure_synth_ms=provider_synth_ms_map.get(prim_prov, 0.0),
                            )
                            return audio, prim_prov, prim_param
                except Exception:
                    pass

                # 締切超過かつプライマリ未完了: クラウド投機並行リクエストを発動！
                if not prim_task.done():
                    waited_ms = (time.time() - t_prim_start) * 1000.0
                    logger.info(
                        f"⚡ [Speculative TTS] {prim_prov.upper()} synthesis took >{waited_ms:.0f}ms for '{preview_text}'. "
                        f"Launching speculative {cloud_prov.upper()} request concurrently."
                    )
                    cloud_task = asyncio.create_task(_call_provider(cloud_prov, cloud_param))

                    # Early Hedge + Late Commit:
                    # ローカルが先に完了すれば即採用。クラウドが先に完了した場合でも、depletion_deadline_fn 指定時は
                    # 再生バッファ枯渇直前 (80ms前) まではローカル完了を待ち、間に合えばローカル声質を維持、
                    # 枯渇直前になっても未完了なら手元に到着済みのクラウド音声を 0ms で即時採用する。
                    pending = {prim_task, cloud_task}
                    while pending:
                        done_set, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                        if prim_task in done_set:
                            prim_audio = _prim_result()
                            if prim_audio is not None:
                                if not cloud_task.done():
                                    cloud_task.cancel()
                                else:
                                    try:
                                        cloud_task.exception()
                                    except BaseException:
                                        pass
                                self._store_chunk_meta(
                                    text=text,
                                    speaker_id=speaker_id,
                                    original_provider=primary_provider,
                                    used_provider=prim_prov,
                                    failed_providers=failed_providers,
                                    pure_synth_ms=provider_synth_ms_map.get(prim_prov, 0.0),
                                )
                                return prim_audio, prim_prov, prim_param

                        if cloud_task in done_set:
                            try:
                                cloud_audio = cloud_task.result()
                            except Exception:
                                cloud_audio = None
                            if cloud_audio is not None and not _is_valid_wav(cloud_audio):
                                cloud_audio = None

                            if cloud_audio is not None:
                                # Late Commit グレース待機: 再生枯渇までにまだ余裕があればローカルGPU完了を待つ
                                if depletion_deadline_fn is not None and not prim_task.done():
                                    while not prim_task.done():
                                        grace_rem = (depletion_deadline_fn() - 0.08) - time.time()
                                        if grace_rem <= 0.01:
                                            break
                                        await asyncio.wait([prim_task], timeout=min(grace_rem, 0.05))
                                    if prim_task.done():
                                        late_prim_audio = _prim_result()
                                        if late_prim_audio is not None:
                                            logger.info(
                                                f"✨ [Speculative TTS] {prim_prov.upper()} finished within playback grace window! "
                                                f"Preserving local voice over pre-fetched {cloud_prov.upper()}."
                                            )
                                            self._store_chunk_meta(
                                                text=text,
                                                speaker_id=speaker_id,
                                                original_provider=primary_provider,
                                                used_provider=prim_prov,
                                                failed_providers=failed_providers,
                                                pure_synth_ms=provider_synth_ms_map.get(prim_prov, 0.0),
                                            )
                                            return late_prim_audio, prim_prov, prim_param

                                logger.info(f"🚀 [Speculative TTS] Cloud fallback ({cloud_prov.upper()}) adopted at commit deadline to eliminate conversation stall.")
                                _mark_prov_failed(prim_prov)
                                # 共有中のローカル合成は他の待ち手のために残す (最後の待ち手なら従来どおり取り消し)
                                self._release_local_task(inflight_entry, cancel_if_last=True)
                                inflight_entry = None
                                self._store_chunk_meta(
                                    text=text,
                                    speaker_id=speaker_id,
                                    original_provider=primary_provider,
                                    used_provider=cloud_prov,
                                    failed_providers=failed_providers,
                                    pure_synth_ms=provider_synth_ms_map.get(cloud_prov, 0.0),
                                )
                                return cloud_audio, cloud_prov, cloud_param

                    # 両方並行実行して両方失敗した場合は、上位2プロバイダを消費して次へ
                    _mark_prov_failed(prim_prov)
                    _mark_prov_failed(cloud_prov)
                    chain = chain[2:]
                else:
                    # プライマリが即座に失敗（None/例外/無効WAV）した場合:
                    # プライマリのみを消費し、cloud_prov（Edge-TTS）を含む以降のチェーンへ進む（スキップ防止）
                    _mark_prov_failed(prim_prov)
                    chain = chain[1:]
            finally:
                if cloud_task is not None and not cloud_task.done():
                    cloud_task.cancel()
                if inflight_entry is not None:
                    # 呼び出し元の取り消し (再生中断等) では最後の待ち手のみローカル合成を取り消す
                    cur_t = asyncio.current_task()
                    is_cancelling = bool(cur_t and hasattr(cur_t, "cancelling") and cur_t.cancelling() > 0)
                    self._release_local_task(inflight_entry, cancel_if_last=not prim_task.done() and is_cancelling)

        for step_idx, (prov, voice_param) in enumerate(chain):
            if step_idx > 0:
                prev_prov = chain[step_idx - 1][0]
                logger.info(f"{prev_prov.upper()} failed/bypassed for '{text[:15]}...', falling back to {prov.upper()}.")
                if step_idx == 1 and primary_provider in ("voicevox", "sharevox", "coeiroink"):
                    _notify_fallback(primary_provider, prov)

            audio = await _call_provider(prov, voice_param)
            if audio is not None:
                self._store_chunk_meta(
                    text=text,
                    speaker_id=speaker_id,
                    original_provider=primary_provider,
                    used_provider=prov,
                    failed_providers=failed_providers,
                    pure_synth_ms=provider_synth_ms_map.get(prov, 0.0),
                )
                return audio, prov, voice_param
            _mark_prov_failed(prov)

        err_summary = f"All TTS providers (VOICEVOX, Edge-TTS, Azure, Google, OpenJTalk) failed for chunk '{text[:15]}...'"
        try:
            alert_service.notify(
                title="全TTSエンジン完全停止・合成不能",
                message=f"すべてのTTSエンジン（ローカルVOICEVOX/SHAREVOX/COEIROINK、Edge-TTS、Azure、Google、OpenJTalk）での音声生成に失敗しました。\n対象テキスト: `{text[:50]}`",
                category=CATEGORY_MASTER_ENGINE,
                severity=SEVERITY_CRITICAL,
                engine_name=primary_provider.upper()
            )
        except Exception:
            pass
        raise TTSError(err_summary)
    @staticmethod
    def _count_kana_moras(kana_text: str) -> int:
        return count_kana_moras(kana_text)

    @classmethod
    def _estimate_chunk_moras(cls, text: str) -> Optional[int]:
        """Mecari (優先) または SudachiPy からチャンクの期待モーラ数を算出する。"""
        if not text or not text.strip():
            return 0
        h_res = analyze_hybrid(text, get_sudachi_tokenizer, apply_reading_assist=False)
        if h_res is not None and h_res.phrases:
            total = sum(cls._count_kana_moras(p.get("pron_hira", "")) for p in h_res.phrases)
            if total > 0:
                return total
        tok_fn, mode = get_sudachi_tokenizer()
        if tok_fn is not None and mode is not None:
            try:
                total = 0
                for tok in tok_fn.tokenize(text, mode):
                    pos = tok.part_of_speech()
                    if pos and pos[0] in ("記号", "補助記号", "空白"):
                        continue
                    r = tok.reading_form()
                    m = cls._count_kana_moras(r) if r else cls._count_kana_moras(tok.surface())
                    total += m
                return total if total > 0 else None
            except Exception:
                return None
        return None

    async def prepare_distributed_prosody(
        self,
        chunks: List[TextChunk],
        speaker_id: str,
        guild_id: Optional[Any] = None,
        local_tts_kanji_reading: bool = True,
    ) -> int:
        """
        複数チャンクの本文に対して全文一括の韻律解析 (VOICEVOX/SHAREVOX: /audio_query,
        COEIROINK: /v1/estimate_prosody) を 1 回だけ実行し、厳密なモーラ照合で各チャンクへスライス注入する。
        照合不一致や未対応時は 0 を返し、安全に通常のチャンク別テキスト合成へフォールバックする。
        照合結果は INFO ログで集計する (不一致は都度、成功率は _PROSODY_STATS_LOG_EVERY 回ごと)。
        """
        provider, applied, reason, info = await self._prepare_distributed_prosody_impl(
            chunks, speaker_id, guild_id=guild_id, local_tts_kanji_reading=local_tts_kanji_reading
        )
        if reason not in ("not_local", "single_chunk"):
            self._record_prosody_slice_outcome(provider, reason, info)
        return applied

    def _record_prosody_slice_outcome(self, provider: str, reason: str, info: Dict[str, Any]) -> None:
        stats: Dict[str, Dict[str, int]] = self.__dict__.setdefault("_prosody_slice_stats", {})
        prov_stats = stats.setdefault(provider, {})
        prov_stats[reason] = prov_stats.get(reason, 0) + 1
        total = sum(prov_stats.values())

        if reason not in _PROSODY_SUCCESS_REASONS:
            logger.info(
                f"🧩 [ProsodySlice] {provider.upper()} 全体プロソディ照合失敗 → チャンク別合成へフォールバック "
                f"(reason={reason}, expected={info.get('expected')}, engine={info.get('engine')}, "
                f"chunks={info.get('chunks')})"
            )
        elif reason == "ok_kana_fallback":
            logger.debug(
                f"🧩 [ProsodySlice] {provider.upper()} Mecari カナ/音素プロソディで救済成功 "
                f"(expected={info.get('expected')}, engine={info.get('engine')})"
            )
        if total % _PROSODY_STATS_LOG_EVERY == 0:
            ok = sum(prov_stats.get(r, 0) for r in _PROSODY_SUCCESS_REASONS)
            logger.info(
                f"📊 [ProsodySlice] {provider.upper()} 累計照合成功率 {ok}/{total} ({ok * 100.0 / total:.1f}%) "
                f"内訳={dict(sorted(prov_stats.items()))}"
            )

    @staticmethod
    def _inject_vv_prosody_slices(
        chunks: List[TextChunk],
        body_indices: List[int],
        full_query: Dict[str, Any],
        aps: List[Dict[str, Any]],
        slices_idx: List[Tuple[int, int]],
    ) -> int:
        applied = 0
        for k, (sb, se) in enumerate(slices_idx):
            ch = chunks[body_indices[k]]
            sub_aps = [dict(ap) for ap in aps[sb:se]]
            sub_q = dict(full_query)
            sub_q["accent_phrases"] = sub_aps
            has_pause = bool(sub_aps and sub_aps[-1].get("pause_mora")) or bool(_RE_SENTENCE_PUNCT_END.search(ch.text.strip()))
            if k < len(slices_idx) - 1 and not has_pause:
                ch.boundary_trim_end = True
                ch.pause_after_ms = min(int(getattr(ch, "pause_after_ms", 0) or 0), 15)
                chunks[body_indices[k + 1]].boundary_trim_start = True
            ch.precomputed_query = sub_q
            applied += 1
        return applied

    @staticmethod
    def _inject_coeiroink_prosody_chunks(
        chunks: List[TextChunk],
        body_indices: List[int],
        details_per_chunk: List[List[Any]],
    ) -> int:
        applied = 0
        for k, chunk_detail in enumerate(details_per_chunk):
            ch = chunks[body_indices[k]]
            has_pause = bool(_RE_SENTENCE_PUNCT_END.search(ch.text.strip()))
            if k < len(details_per_chunk) - 1 and not has_pause:
                ch.boundary_trim_end = True
                ch.pause_after_ms = min(int(getattr(ch, "pause_after_ms", 0) or 0), 15)
                chunks[body_indices[k + 1]].boundary_trim_start = True
            ch.precomputed_prosody_detail = [list(p) for p in chunk_detail]
            applied += 1
        return applied

    async def _apply_vv_kana_prosody(
        self,
        client: Any,
        chunks: List[TextChunk],
        body_indices: List[int],
        body_local_texts: List[str],
        voice_param: str,
        guild_id: Optional[Any],
    ) -> Optional[int]:
        if not hasattr(client, "fetch_audio_query_from_kana"):
            return None
        # HTTP クエリ送信先が存在しない (Modal / WS 専用構成など) 場合は SudachiPy + Mecari 計算をスキップ
        if hasattr(client, "_resolve_query_target_url") and getattr(getattr(client, "node_pool", None), "nodes", None):
            style_id_opt = client._extract_style_id(voice_param) if hasattr(client, "_extract_style_id") else None
            if not client._resolve_query_target_url(guild_id=guild_id, style_id=style_id_opt):
                return None
        kana_res = build_voicevox_kana_from_chunks(body_local_texts, get_sudachi_tokenizer)
        if kana_res is None:
            return None
        kana_str, chunk_phrase_counts = kana_res
        full_query = await client.fetch_audio_query_from_kana(kana_str, voice_param, guild_id=guild_id)
        if not isinstance(full_query, dict):
            return None
        aps = full_query.get("accent_phrases")
        if not isinstance(aps, list) or len(aps) != sum(chunk_phrase_counts):
            return None
        slices_idx: List[Tuple[int, int]] = []
        cursor = 0
        for cnt in chunk_phrase_counts:
            slices_idx.append((cursor, cursor + cnt))
            cursor += cnt
        return self._inject_vv_prosody_slices(chunks, body_indices, full_query, aps, slices_idx)

    async def _apply_coeiroink_mecari_prosody(
        self,
        chunks: List[TextChunk],
        body_indices: List[int],
        body_local_texts: List[str],
    ) -> Optional[int]:
        chunk_details = build_coeiroink_prosody_from_chunks(body_local_texts, get_sudachi_tokenizer)
        if not chunk_details or len(chunk_details) != len(body_indices):
            return None
        return self._inject_coeiroink_prosody_chunks(chunks, body_indices, chunk_details)

    async def _prepare_distributed_prosody_impl(
        self,
        chunks: List[TextChunk],
        speaker_id: str,
        guild_id: Optional[Any] = None,
        local_tts_kanji_reading: bool = True,
    ) -> Tuple[str, int, str, Dict[str, Any]]:
        """戻り値: (provider, 適用チャンク数, 理由コード, ログ用詳細)。"""
        if is_clone_speaker_id(speaker_id):
            return CLONE_PROVIDER, 0, "not_local", {}
        voice_cfg = self._get_voice_config(speaker_id)
        provider = (voice_cfg.provider or "").lower()
        info: Dict[str, Any] = {}
        if provider not in ("voicevox", "sharevox", "coeiroink"):
            return provider, 0, "not_local", info

        body_indices = [
            i for i, ch in enumerate(chunks)
            if not getattr(ch, "is_beep", False)
            and not getattr(ch, "is_name_prefix", False)
            and (ch.text or "").strip()
        ]
        if len(body_indices) < 2:
            return provider, 0, "single_chunk", info

        info["chunks"] = [chunks[i].text[:20] for i in body_indices]
        body_local_texts: List[str] = []
        expected_moras: List[int] = []
        for idx in body_indices:
            ch = chunks[idx]
            loc_t = (
                getattr(ch, "local_text", None)
                or self.resolve_cache_text(ch.text, provider, local_tts_kanji_reading=local_tts_kanji_reading)
            )
            body_local_texts.append(loc_t)
            m_cnt = self._estimate_chunk_moras(loc_t)
            if m_cnt is None or m_cnt <= 0:
                expected_moras = []
                break
            expected_moras.append(m_cnt)
        if expected_moras:
            info["expected"] = expected_moras

        # 前半チャンク末尾に句読点が無い場合は半角スペースを入れず直接連結し、自然なアクセント結合を優先
        full_parts: List[str] = []
        for i, lt in enumerate(body_local_texts):
            s = lt.strip()
            if i > 0 and full_parts and _RE_SENTENCE_PUNCT_END.search(full_parts[-1]):
                full_parts.append(" " + s)
            else:
                full_parts.append(s)
        full_body_text = "".join(full_parts)
        if not full_body_text.strip():
            return provider, 0, "empty_text", info

        voice_param = voice_cfg.get_primary_voice()
        kana_mode = str(getattr(self.config, "prosody_kana_mode", "fallback") or "fallback").strip().lower()
        if kana_mode not in ("off", "fallback", "always"):
            kana_mode = "fallback"

        if provider in ("voicevox", "sharevox"):
            client = self.voicevox_client if provider == "voicevox" else self.sharevox_client

            async def _try_standard_vv() -> Tuple[int, str]:
                if not expected_moras:
                    return 0, "mora_estimate_failed"
                if not hasattr(client, "fetch_audio_query"):
                    return 0, "unsupported_client"
                full_query = await client.fetch_audio_query(full_body_text, voice_param, guild_id=guild_id)
                if not isinstance(full_query, dict):
                    return 0, "query_failed"
                aps = full_query.get("accent_phrases")
                if not isinstance(aps, list) or not aps:
                    return 0, "query_empty"
                ap_moras = [len(ap.get("moras") or []) for ap in aps]
                info["engine"] = [
                    "".join(str(m.get("text", "")) for m in (ap.get("moras") or [])) for ap in aps
                ]
                slices_idx = self._match_mora_slices(ap_moras, expected_moras)
                if isinstance(slices_idx, str):
                    return 0, slices_idx
                applied = self._inject_vv_prosody_slices(chunks, body_indices, full_query, aps, slices_idx)
                return applied, "ok"

            async def _try_kana_vv() -> Optional[int]:
                return await self._apply_vv_kana_prosody(
                    client, chunks, body_indices, body_local_texts, voice_param, guild_id
                )

            if kana_mode == "always":
                k_app = await _try_kana_vv()
                if k_app:
                    return provider, k_app, "ok_kana", info
                s_app, s_reason = await _try_standard_vv()
                return provider, s_app, ("ok" if s_app else s_reason), info

            s_app, s_reason = await _try_standard_vv()
            if s_app:
                return provider, s_app, "ok", info
            if kana_mode == "fallback":
                k_app = await _try_kana_vv()
                if k_app:
                    return provider, k_app, "ok_kana_fallback", info
            return provider, 0, s_reason, info

        elif provider == "coeiroink":

            async def _try_standard_ci() -> Tuple[int, str]:
                if not expected_moras:
                    return 0, "mora_estimate_failed"
                if not hasattr(self.coeiroink_client, "fetch_estimate_prosody"):
                    return 0, "unsupported_client"
                detail = await self.coeiroink_client.fetch_estimate_prosody(full_body_text, voice_param, guild_id=guild_id)
                if not isinstance(detail, list) or not detail:
                    return 0, "query_failed"
                phrase_moras = [len(p) for p in detail if isinstance(p, list)]
                if len(phrase_moras) != len(detail):
                    return 0, "query_malformed"
                info["engine"] = phrase_moras
                slices_idx = self._match_mora_slices(phrase_moras, expected_moras)
                if isinstance(slices_idx, str):
                    return 0, slices_idx
                details_per_chunk = [detail[sb:se] for sb, se in slices_idx]
                applied = self._inject_coeiroink_prosody_chunks(chunks, body_indices, details_per_chunk)
                return applied, "ok"

            async def _try_mecari_ci() -> Optional[int]:
                return await self._apply_coeiroink_mecari_prosody(chunks, body_indices, body_local_texts)

            if kana_mode == "always":
                k_app = await _try_mecari_ci()
                if k_app:
                    return provider, k_app, "ok_kana", info
                s_app, s_reason = await _try_standard_ci()
                return provider, s_app, ("ok" if s_app else s_reason), info

            s_app, s_reason = await _try_standard_ci()
            if s_app:
                return provider, s_app, "ok", info
            if kana_mode == "fallback":
                k_app = await _try_mecari_ci()
                if k_app:
                    return provider, k_app, "ok_kana_fallback", info
            return provider, 0, s_reason, info

        return provider, 0, "not_local", info

    @staticmethod
    def _match_mora_slices(phrase_moras: List[int], expected_moras: List[int]):
        """
        エンジン側アクセント句のモーラ数列を、チャンクごとの期待モーラ数で過不足なく区切る。
        成功時は [(開始句, 終了句), ...]、失敗時は理由コード文字列を返す。
        """
        if sum(phrase_moras) != sum(expected_moras):
            return "total_mismatch"
        slices_idx: List[Tuple[int, int]] = []
        cursor = 0
        for target_m in expected_moras:
            start = cursor
            acc = 0
            while cursor < len(phrase_moras) and acc < target_m:
                acc += phrase_moras[cursor]
                cursor += 1
            if acc != target_m:
                return "boundary_mismatch"
            slices_idx.append((start, cursor))
        if cursor != len(phrase_moras):
            return "tail_mismatch"
        return slices_idx

    @staticmethod
    def _build_prosody_cache_signature(
        precomputed_query: Optional[Dict[str, Any]] = None,
        precomputed_prosody_detail: Optional[List[Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> Optional[str]:
        """事前計算プロソディ（読み・アクセント・F0軌跡）および境界無音長から短いキャッシュ署名を生成する。"""
        has_vv = isinstance(precomputed_query, dict) and bool(precomputed_query.get("accent_phrases"))
        has_ci = isinstance(precomputed_prosody_detail, list) and bool(precomputed_prosody_detail)
        has_trim = (pre_phoneme_length is not None) or (post_phoneme_length is not None)
        if not (has_vv or has_ci or has_trim):
            return None

        parts: List[str] = []
        if has_vv:
            ap_sigs: List[str] = []
            for ap in precomputed_query["accent_phrases"]:
                moras = ap.get("moras") or []
                kana = "".join(str(m.get("text", "")) for m in moras)
                pitches: List[str] = []
                for m in moras:
                    try:
                        p = float(m.get("pitch", 0.0) or 0.0)
                    except (TypeError, ValueError):
                        p = 0.0
                    if p > 0.0:
                        pitches.append(str(int(round(math.log2(p) * 16))))
                    else:
                        pitches.append("0")
                accent = ap.get("accent", 0)
                interrog = int(bool(ap.get("is_interrogative")))
                pause_m = int(bool(ap.get("pause_mora")))
                ap_sigs.append(f"{kana}/{accent}/{interrog}/{pause_m}/{','.join(pitches)}")
            parts.append("vv:" + "|".join(ap_sigs))

        if has_ci:
            ci_sigs: List[str] = []
            for phrase in precomputed_prosody_detail:
                if isinstance(phrase, list):
                    ci_sigs.append(
                        ",".join(
                            f"{m.get('hira') or m.get('phoneme') or ''}:{m.get('accent', '')}"
                            for m in phrase
                            if isinstance(m, dict)
                        )
                    )
            parts.append("ci:" + "|".join(ci_sigs))

        pre_s = f"{pre_phoneme_length:.3f}" if pre_phoneme_length is not None else "d"
        post_s = f"{post_phoneme_length:.3f}" if post_phoneme_length is not None else "d"
        parts.append(f"pre={pre_s};post={post_s}")

        raw = ";".join(parts)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    async def get_chunk_audio(
        self,
        text: str,
        speaker_id: str,
        pitch: str,
        speed: float,
        user_id: int = 0,
        is_longest_chunk: bool = False,
        speculative_timeout: Optional[float] = None,
        speculative_deadline_fn: Optional[Callable[[], float]] = None,
        prefer_earliest_finish: bool = False,
        local_only: bool = False,
        avoid_nodes: Optional[Set[str]] = None,
        local_tts_kanji_reading: bool = True,
        depletion_deadline_fn: Optional[Callable[[], float]] = None,
        guild_id: Optional[Any] = None,
        pre_resolved_local_text: Optional[str] = None,
        precomputed_query: Optional[Dict[str, Any]] = None,
        precomputed_prosody_detail: Optional[List[Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> Tuple[bytes, str, str, bool]:
        """
        単一チャンク（文パーツや発言者名プレフィックス等）の音声バイト列を取得。
        1. L1/L2キャッシュ確認 (ヒット時は0ms即答)
        2. ミス時は最優先GPU/クラウドワーカーで合成
        3. キャッシュ保存 & DB記録
        戻り値: (audio_bytes, provider, worker_label, is_cached)
        """
        _CTX_WORKER_LABELS.set({})
        voice_cfg = (
            self._get_voice_config(speaker_id, user_id=user_id)
            if is_clone_speaker_id(speaker_id)
            else self._get_voice_config(speaker_id)
        )
        if is_clone_speaker_id(speaker_id) and voice_cfg.provider != CLONE_PROVIDER:
            speaker_id = voice_cfg.id
        provider = voice_cfg.provider
        is_clone = (provider == CLONE_PROVIDER)
        active_clone_epoch: Optional[int] = None
        if is_clone and self.db and hasattr(self.db, "is_voice_clone_active_for_epoch"):
            active_ok, active_ep = await self.db.is_voice_clone_active_for_epoch(user_id)
            if not active_ok:
                fallback_spk = getattr(self.config, "default_speaker", "nanami")
                speaker_id = fallback_spk
                voice_cfg = self._get_voice_config(speaker_id)
                provider = voice_cfg.provider
                is_clone = False
            else:
                active_clone_epoch = active_ep
        is_local = self._is_local_provider(provider)
        if pre_resolved_local_text and is_local and local_tts_kanji_reading:
            cache_text = pre_resolved_local_text
        else:
            cache_text = self.resolve_cache_text(text, provider, local_tts_kanji_reading=local_tts_kanji_reading)
        prosody_sig = (
            self._build_prosody_cache_signature(
                precomputed_query=precomputed_query,
                precomputed_prosody_detail=precomputed_prosody_detail,
                pre_phoneme_length=pre_phoneme_length,
                post_phoneme_length=post_phoneme_length,
            )
            if is_local
            else None
        )
        cache_key_text = f"{cache_text}\x1f#ps:{prosody_sig}" if prosody_sig else cache_text
        cache_key = CacheManager.generate_cache_key(
            speaker_id, pitch, speed, cache_key_text, user_id=user_id, clone_epoch=active_clone_epoch
        )

        # 1. キャッシュ確認
        cached_bytes = await self.cache_manager.get_bytes(cache_key, provider=provider)
        if cached_bytes is not None:
            self._store_chunk_meta(
                text=text,
                speaker_id=speaker_id,
                original_provider=provider,
                used_provider=provider,
                failed_providers=[],
                pure_synth_ms=0.0,
                worker_label="L1/L2 キャッシュ",
                is_cached=True,
            )
            if self.db and not is_clone:
                safe_create_task(
                    self.db.record_cache_hit(len(text), is_local=is_local),
                    name="record_cache_hit_chunk"
                )
            return cached_bytes, provider, "L1/L2 キャッシュ", True

        # 2. 合成実行 (resolve_cache_text 済みのローカルテキストを渡して二重Sudachi解析を排除)
        audio_bytes, used_provider, used_param = await self._synthesize_single_chunk(
            text, speaker_id, pitch, speed, is_longest_chunk=is_longest_chunk, speculative_timeout=speculative_timeout,
            speculative_deadline_fn=speculative_deadline_fn, prefer_earliest_finish=prefer_earliest_finish, local_only=local_only,
            avoid_nodes=avoid_nodes, local_tts_kanji_reading=local_tts_kanji_reading,
            depletion_deadline_fn=depletion_deadline_fn,
            pre_resolved_local_text=cache_text if is_local else None,
            guild_id=guild_id,
            precomputed_query=precomputed_query if is_local else None,
            precomputed_prosody_detail=precomputed_prosody_detail if is_local else None,
            pre_phoneme_length=pre_phoneme_length if is_local else None,
            post_phoneme_length=post_phoneme_length if is_local else None,
            user_id=user_id,
            clone_epoch=active_clone_epoch,
        )
        worker_lbl = self._get_worker_label_for_provider(used_provider)
        is_fb = (used_provider != provider)

        # 3. キャッシュ保存 & 利用量記録
        # Speculative TTSまたはフォールバックで別プロバイダーが採用された場合 (used_provider != provider):
        # 元のモデル (provider) のキャッシュキー・ローカルキャッシュには絶対に保存しない。
        if is_fb:
            fb_cache_key = CacheManager.generate_cache_key(used_param, pitch, speed, text, user_id=user_id)
            safe_create_task(
                self.cache_manager.save(
                    fb_cache_key,
                    audio_bytes,
                    provider=used_provider,
                    text=text,
                    speaker_id=used_param,
                    speaker_name=f"{used_provider.upper()} ({used_param})",
                    is_chunk=True
                ),
                name="save_chunk_cache_fallback"
            )
        else:
            if is_clone and self.db and hasattr(self.db, "is_voice_clone_active_for_epoch"):
                active_ok, _ = await self.db.is_voice_clone_active_for_epoch(user_id, expected_epoch=active_clone_epoch)
                if not active_ok:
                    raise PermissionError("Voice clone revoked during chunk synthesis")
            speaker_name = voice_cfg.name if voice_cfg else speaker_id
            safe_create_task(
                self.cache_manager.save(
                    cache_key,
                    audio_bytes,
                    provider=provider,
                    text=text,
                    speaker_id=speaker_id,
                    speaker_name=speaker_name,
                    is_chunk=True
                ),
                name="save_chunk_cache"
            )
        if self.db and used_provider:
            safe_create_task(
                self._record_usage_safe(used_provider, len(text), is_fallback=is_fb),
                name="record_tts_usage_chunk"
            )

        return audio_bytes, used_provider, worker_lbl, False

    async def get_audio_path(
        self,
        user_id: int,
        speaker_id: str,
        pitch: str,
        speed: float,
        text: str,
        author_prefix: Optional[str] = None,
        chunks: Optional[List[TextChunk]] = None,
        speculative_timeout: Optional[float] = None,
        local_tts_kanji_reading: bool = True,
        guild_id: Optional[Any] = None,
        local_only: bool = False,
        clone_epoch: Optional[int] = None,
        clone_share_epoch: Optional[int] = None,
    ) -> Path:
        """
        スマートパーツ分割・並列合成・ゼロ遅延WAV結合による音声ファイル取得。
        1. 全文キャッシュの超高速確認 (ヒット時は分割・結合すらスキップ)
        2. チャンク分割 (発言者名プレフィックス + 句読点文境界)
        3. 各チャンクのキャッシュ確認 (ヒット時は節約文字数を記録)
        4. ミスしたチャンクの並列TTS合成 (asyncio.gather) & パーツキャッシュ保存
        5. インメモリWAV連結 (自然な無音ギャップ自動挿入)
        6. 全文キャッシュ保存 & 返却
        """
        clone_grant: Optional[CloneGrant] = None
        if is_clone_speaker_id(speaker_id):
            CURRENT_CLONE_ENGINE.set({})
            if self.db is not None:
                clone_grant = await authorize_clone_use(
                    self.db,
                    speaker_id,
                    user_id,
                    guild_id=guild_id,
                    expected_epoch=clone_epoch,
                    expected_share_epoch=clone_share_epoch,
                )
            if clone_grant is None and not (self.db is None and is_clone_owner(speaker_id, user_id)):
                fallback_spk = getattr(self.config, "default_speaker", "nanami")
                speaker_id = fallback_spk
                voice_cfg = self._get_voice_config(speaker_id)
                clone_epoch = None
                clone_share_epoch = None
            else:
                voice_cfg = self._get_voice_config(speaker_id, user_id=user_id, clone_grant=clone_grant)
                if clone_grant is not None:
                    clone_epoch = clone_grant.epoch
                    clone_share_epoch = clone_grant.share_epoch
                    if clone_grant.is_custom:
                        # カスタム音声の生成結果はサーバー内で共通なので、声の ID を所有者としてキャッシュを共用する
                        user_id = clone_grant.owner_id
        else:
            voice_cfg = self._get_voice_config(speaker_id)

        provider = voice_cfg.provider
        is_clone = (provider == CLONE_PROVIDER)
        is_shared_clone = bool(is_clone and clone_grant is not None and not clone_grant.is_owner and not clone_grant.is_custom)

        # U1-A: 共有クローン再生は発言者名プレフィックスを既定話者で別合成し、本文のクローン音声と連結
        if is_shared_clone and clone_grant is not None:
            fallback_spk = getattr(self.config, "default_speaker", "nanami")
            prefix_text = (author_prefix or "共有発言、").strip()
            shared_key = CacheManager.generate_cache_key(
                speaker_id,
                pitch,
                speed,
                f"{prefix_text}|{self.resolve_cache_text(text, provider)}",
                user_id=user_id,
                clone_epoch=clone_grant.epoch,
                clone_share_epoch=clone_grant.share_epoch,
                is_shared_clone=True,
            )
            if self.db and hasattr(self.db, "record_voice_clone_share_usage") and clone_grant.guild_id:
                within_limit, _cnt = await self.db.record_voice_clone_share_usage(
                    clone_grant.owner_id,
                    user_id,
                    clone_grant.guild_id,
                    daily_limit=50,
                )
                if not within_limit:
                    logger.warning(f"[VoiceClone] Daily share limit exceeded for grantee={user_id} owner={clone_grant.owner_id}")
                    return await self.get_audio_path(
                        user_id=user_id,
                        speaker_id=fallback_spk,
                        pitch=pitch,
                        speed=speed,
                        text=text,
                        author_prefix=author_prefix,
                        local_tts_kanji_reading=local_tts_kanji_reading,
                        guild_id=guild_id,
                        local_only=local_only,
                    )
            cached_shared = await self.cache_manager.get(shared_key, provider=provider)
            if cached_shared is not None:
                self.last_synthesis_meta = {
                    "worker": "L1/L2 キャッシュ (共有合成)",
                    "is_cached": True,
                    "is_fallback": False,
                    "provider": provider,
                }
                return cached_shared

            prefix_wav, _p_prov = await self._synthesize_with_beeps(
                prefix_text,
                fallback_spk,
                pitch,
                speed,
                local_tts_kanji_reading=local_tts_kanji_reading,
                guild_id=guild_id,
                user_id=user_id,
            )
            body_wav, used_prov = await self._synthesize_with_beeps(
                text,
                speaker_id,
                pitch,
                speed,
                is_longest_chunk=True,
                local_tts_kanji_reading=local_tts_kanji_reading,
                guild_id=guild_id,
                user_id=user_id,
                clone_epoch=clone_grant.epoch,
                clone_grant=clone_grant,
            )
            still_ok = await authorize_clone_use(
                self.db,
                speaker_id,
                user_id,
                guild_id=guild_id,
                expected_epoch=clone_grant.epoch,
                expected_share_epoch=clone_grant.share_epoch,
            )
            if still_ok is None:
                raise PermissionError("Shared voice clone was revoked during synthesis")
            combined_wav = self.concatenate_wavs([prefix_wav, body_wav], pause_durations_ms=[120])
            used_fb = (used_prov != CLONE_PROVIDER)
            self.last_synthesis_meta = {
                "worker": self._get_worker_label_for_provider(used_prov),
                "is_cached": False,
                "is_fallback": used_fb,
                "provider": used_prov,
            }
            if not used_fb:
                return await self.cache_manager.save(shared_key, combined_wav, provider=provider)
            fb_key = CacheManager.generate_cache_key(fallback_spk, pitch, speed, f"{prefix_text}{text}")
            return await self.cache_manager.save(fb_key, combined_wav, provider=used_prov)

        full_text = f"{author_prefix}{text}" if author_prefix else text
        full_cache_text = self.resolve_cache_text(full_text, provider, local_tts_kanji_reading=local_tts_kanji_reading)
        full_cache_key = CacheManager.generate_cache_key(
            speaker_id, pitch, speed, full_cache_text, user_id=user_id, clone_epoch=clone_epoch
        )

        # 1. 全文キャッシュ確認 (超高速パス)
        cached_file = await self.cache_manager.get(full_cache_key, provider=provider)
        if cached_file is not None:
            logger.debug(f"Full cache hit ({provider}): {full_cache_key}")
            self.last_synthesis_meta = {
                "worker": "L1/L2 キャッシュ",
                "is_cached": True,
                "is_fallback": False,
                "provider": provider
            }
            if self.db and not is_clone:
                safe_create_task(self.db.record_cache_hit(len(full_text), is_local=self._is_local_provider(provider)), name="record_cache_hit_full")
            return cached_file

        # 2. チャンクの取得 (未指定なら split_into_chunks で自動分割: 各マシン×各エンジン推論性能に適応)
        if chunks is None:
            if is_clone:
                # A-5: ボイスクローンは全文合成後再生のため、正規化後200文字以内なら1チャンク一括合成
                from src.tts.voice_clone_client import normalize_for_chatterbox_ja
                norm_full = normalize_for_chatterbox_ja(full_text)
                if norm_full and len(norm_full) <= 200:
                    # NGワードがあるときだけ、ピー音の前後で分ける
                    chunks = (
                        TextCleaner.split_at_beeps(full_text)
                        if TextCleaner.has_beep(full_text)
                        else [TextChunk(text=full_text)]
                    )
                else:
                    chunks = await TextCleaner.split_into_chunks_async(
                        text,
                        author_prefix=author_prefix,
                        engine=provider,
                        speaker_id=speaker_id
                    )
                chunks = carry_styles(chunks)
            else:
                chunks = await TextCleaner.split_into_chunks_async(
                    text,
                    author_prefix=author_prefix,
                    engine=provider,
                    speaker_id=speaker_id
                )

        if not chunks:
            # 記号・絵文字・空白のみ等で読み上げる文字が無い (空 WAV を作って保存エラーにしない)
            raise NothingToSpeakError(f"No speakable text: {text[:30]!r}")

        speaker_name = voice_cfg.name if voice_cfg else speaker_id

        # 単一チャンクかつプレフィックス無し・非ピー音の場合はシンプル処理 (クローン1チャンク一括合成もここを通過)
        is_local = self._is_local_provider(provider)
        if len(chunks) == 1 and not getattr(chunks[0], "is_beep", False) and (
            (not author_prefix and chunks[0].text == text) or (is_clone and chunks[0].text == full_text)
        ):
            single_chunk = chunks[0]
            chunk_cache_key = full_cache_key
            cached_bytes = await self.cache_manager.get_bytes(chunk_cache_key, provider=provider)
            if cached_bytes is not None:
                self.last_synthesis_meta = {
                    "worker": "L1/L2 キャッシュ",
                    "is_cached": True,
                    "is_fallback": False,
                    "provider": provider
                }
                if self.db and not is_clone:
                    safe_create_task(self.db.record_cache_hit(len(single_chunk.text), is_local=is_local), name="record_cache_hit_single")
                return self.cache_manager.get_file_path(chunk_cache_key, provider=provider)

            audio_bytes, used_provider, used_param = await self._synthesize_single_chunk(
                single_chunk.text, speaker_id, pitch, speed, is_longest_chunk=True, speculative_timeout=speculative_timeout,
                local_tts_kanji_reading=local_tts_kanji_reading,
                pre_resolved_local_text=full_cache_text if is_local else None,
                guild_id=guild_id,
                local_only=local_only,
                user_id=user_id,
                clone_epoch=clone_epoch,
                clone_grant=clone_grant,
            )
            worker_lbl = self._get_worker_label_for_provider(used_provider)
            is_fb_single = (used_provider != provider)
            self.last_synthesis_meta = {
                "worker": worker_lbl,
                "is_cached": False,
                "is_fallback": is_fb_single,
                "provider": used_provider
            }
            if self.db and used_provider:
                safe_create_task(
                    self._record_usage_safe(used_provider, len(single_chunk.text), is_fallback=is_fb_single),
                    name="record_tts_usage_single"
                )

            # 投機またはフォールバックで別プロバイダーが採用された場合は、その話者のキーで通常キャッシュへ保存
            if used_provider != provider:
                fb_key = CacheManager.generate_cache_key(used_param, pitch, speed, single_chunk.text, user_id=user_id)
                return await self.cache_manager.save(
                    fb_key,
                    audio_bytes,
                    provider=used_provider,
                    text=single_chunk.text,
                    speaker_id=used_param,
                    speaker_name=f"{used_provider.upper()} ({used_param})",
                    is_chunk=False
                )
            else:
                if is_clone and self.db and hasattr(self.db, "is_voice_clone_active_for_epoch"):
                    active_ok, _ = await self.db.is_voice_clone_active_for_epoch(user_id, expected_epoch=clone_epoch)
                    if not active_ok:
                        raise PermissionError("Voice clone revoked or epoch mismatch before cache write")
                return await self.cache_manager.save(
                    chunk_cache_key,
                    audio_bytes,
                    provider=provider,
                    text=single_chunk.text,
                    speaker_id=speaker_id,
                    speaker_name=speaker_name,
                    is_chunk=False
                )

        # 3. 複数チャンクのキャッシュ確認 (並列 I/O 走査 + 自主規制ピー音チャンクのインメモリWAV生成)
        chunk_results: List[Optional[bytes]] = [None] * len(chunks)
        resolved_chunk_texts: List[str] = [""] * len(chunks)
        missed_indices: List[int] = []

        async def _check_chunk(i: int, ch: TextChunk):
            if getattr(ch, "is_beep", False):
                return i, ch, self._build_sound_wav(ch), True
            pre_loc = getattr(ch, "local_text", None) if (is_local and local_tts_kanji_reading) else None
            ch_cache_text = pre_loc or self.resolve_cache_text(ch.text, provider, local_tts_kanji_reading=local_tts_kanji_reading)
            resolved_chunk_texts[i] = ch_cache_text
            k = CacheManager.generate_cache_key(
                speaker_id, pitch, speed, ch_cache_text, user_id=user_id, clone_epoch=clone_epoch
            )
            b = await self.cache_manager.get_bytes(k, provider=provider)
            return i, ch, b, False

        check_results = await asyncio.gather(*[_check_chunk(i, c) for i, c in enumerate(chunks)])
        for idx, chunk, c_bytes, is_beep_ch in check_results:
            if is_beep_ch:
                chunk_results[idx] = c_bytes
            elif c_bytes is not None:
                chunk_results[idx] = c_bytes
                logger.debug(f"Chunk cache hit ({provider}): '{chunk.text[:10]}...' ({len(chunk.text)} chars)")
                if self.db and not is_clone:
                    safe_create_task(self.db.record_cache_hit(len(chunk.text), is_local=is_local), name="record_cache_hit_chunk")
            else:
                missed_indices.append(idx)

        # 4. キャッシュミスしたチャンクの並列合成 (asyncio.gather)
        last_used_provider = provider
        has_fallback_chunk = False
        if missed_indices:
            logger.info(
                f"Synthesizing {len(missed_indices)} missed chunk(s) in parallel (total chunks: {len(chunks)})..."
            )
            body_missed = [
                idx for idx in missed_indices
                if not getattr(chunks[idx], "is_beep", False)
                and not getattr(chunks[idx], "is_name_prefix", False)
                and chunks[idx].text.strip()
            ]
            longest_idx = max(body_missed or missed_indices, key=lambda idx: len(chunks[idx].text))
            synth_tasks = [
                self._synthesize_single_chunk(
                    chunks[i].text,
                    speaker_id,
                    pitch,
                    speed,
                    is_longest_chunk=(i == longest_idx),
                    speculative_timeout=speculative_timeout,
                    local_tts_kanji_reading=local_tts_kanji_reading,
                    pre_resolved_local_text=resolved_chunk_texts[i] if is_local else None,
                    guild_id=guild_id,
                    local_only=local_only,
                    user_id=user_id,
                    clone_epoch=clone_epoch,
                )
                for i in missed_indices
            ]
            synth_results = await asyncio.gather(*synth_tasks)

            for i, (audio_bytes, used_provider, used_param) in zip(missed_indices, synth_results):
                chunk_results[i] = audio_bytes
                last_used_provider = used_provider
                is_fb_chunk = (used_provider != provider)
                # 個別チャンクをキャッシュに保存 (将来のヒット用、メタデータ付き)
                # 投機またはフォールバックでクラウドが採用された場合は、クラウド話者のキーでクラウドキャッシュへ保存
                if is_fb_chunk:
                    has_fallback_chunk = True
                    fb_key = CacheManager.generate_cache_key(used_param, pitch, speed, chunks[i].text, user_id=user_id)
                    safe_create_task(self.cache_manager.save(
                        fb_key,
                        audio_bytes,
                        provider=used_provider,
                        text=chunks[i].text,
                        speaker_id=used_param,
                        speaker_name=f"{used_provider.upper()} ({used_param})",
                        is_chunk=True
                    ), name=f"save_chunk_cache_{i}")
                else:
                    if is_clone and self.db and hasattr(self.db, "is_voice_clone_active_for_epoch"):
                        active_ok, _ = await self.db.is_voice_clone_active_for_epoch(user_id, expected_epoch=clone_epoch)
                        if not active_ok:
                            raise PermissionError("Voice clone revoked or epoch mismatch before chunk cache write")
                    ch_cache_text = resolved_chunk_texts[i] or self.resolve_cache_text(chunks[i].text, provider, local_tts_kanji_reading=local_tts_kanji_reading)
                    c_key = CacheManager.generate_cache_key(
                        speaker_id, pitch, speed, ch_cache_text, user_id=user_id, clone_epoch=clone_epoch
                    )
                    safe_create_task(self.cache_manager.save(
                        c_key,
                        audio_bytes,
                        provider=provider,
                        text=chunks[i].text,
                        speaker_id=speaker_id,
                        speaker_name=speaker_name,
                        is_chunk=True
                    ), name=f"save_chunk_cache_{i}")
                if self.db and used_provider:
                    safe_create_task(
                        self._record_usage_safe(used_provider, len(chunks[i].text), is_fallback=is_fb_chunk),
                        name=f"record_tts_usage_chunk_{i}"
                    )
        worker_lbl = self._get_worker_label_for_provider(last_used_provider) if missed_indices else "L1/L2 キャッシュ"
        self.last_synthesis_meta = {
            "worker": worker_lbl,
            "is_cached": (len(missed_indices) == 0),
            "is_fallback": (last_used_provider != provider or has_fallback_chunk),
            "provider": last_used_provider
        }

        # 5. インメモリWAV連結 (無音ギャップ自動挿入)
        valid_parts = [(w, chunk.pause_after_ms) for w, chunk in zip(chunk_results, chunks) if w]
        valid_wavs = [w for w, _ in valid_parts]
        if not valid_wavs:
            # チャンク合成は有効音声か例外のどちらかを返すため、ここに来るのは空キャッシュ等の異常のみ
            raise TTSError(f"No valid audio for any chunk (corrupted chunk cache?): {text[:30]!r}")
        pause_durations = [pause for _, pause in valid_parts]
        final_wav_bytes = self.concatenate_wavs(valid_wavs, pause_durations)

        # 6. 全文キャッシュとして保存して返却 (メタデータ付き)
        # フォールバック音声が含まれていた場合、本来のモデルキーに汚染が混入するのを防ぐ
        if has_fallback_chunk or last_used_provider != provider:
            logger.debug(f"Bypassing full-text cache for '{speaker_id}' due to fallback provider usage ({last_used_provider})")
            fallback_voice = getattr(voice_cfg, "fallback_voice", "ja-JP-NanamiNeural")
            fb_full_key = CacheManager.generate_cache_key(fallback_voice, pitch, speed, full_text, user_id=user_id)
            saved_path = await self.cache_manager.save(
                fb_full_key,
                final_wav_bytes,
                provider=last_used_provider,
                text=full_text,
                speaker_id=fallback_voice,
                speaker_name=f"{last_used_provider.upper()} Fallback",
                is_chunk=False
            )
        else:
            if is_clone and self.db and hasattr(self.db, "is_voice_clone_active_for_epoch"):
                active_ok, _ = await self.db.is_voice_clone_active_for_epoch(user_id, expected_epoch=clone_epoch)
                if not active_ok:
                    raise PermissionError("Voice clone revoked or epoch mismatch before full cache write")
            saved_path = await self.cache_manager.save(
                full_cache_key,
                final_wav_bytes,
                provider=provider,
                text=full_text,
                speaker_id=speaker_id,
                speaker_name=speaker_name,
                is_chunk=False
            )
        return saved_path

    async def warmup_speaker(self, speaker_id: str) -> None:
        """
        指定話者のモデルを、登録されているすべての利用可能ノード（GPU/CPUワーカー）に事前初期化リクエストを並行送信。
        重複送信防止キャッシュおよびGPUノード存在時のCPUノードダミー推論スキップを適用。
        """
        if is_clone_speaker_id(speaker_id):
            return
        voice_cfg = self._get_voice_config(speaker_id)
        if not voice_cfg:
            return
        provider = voice_cfg.provider
        if not self._is_local_provider(provider):
            return

        pool_map = {
            "voicevox": self.voicevox_pool,
            "sharevox": self.sharevox_pool,
            "coeiroink": self.coeiroink_pool,
        }
        pool = pool_map.get(provider)
        if not pool:
            return

        nodes = [
            n for n in pool.get_nodes()
            if n.is_available and not getattr(n, "is_ws", False) and not getattr(n, "is_modal", False)
        ]
        if not nodes:
            return

        has_gpu_node = any(n.has_gpu for n in nodes)
        rm = getattr(self, "resource_manager", None)

        timeout = aiohttp.ClientTimeout(total=8.0)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            tasks = []
            for node in nodes:
                node_key = str(node.url)
                if rm and rm.is_model_warmed(node_key, speaker_id):
                    logger.debug(f"[Warmup] Model '{speaker_id}' already warmed on {node.summary_label}. Skipping.")
                    continue

                if provider in ("voicevox", "sharevox"):
                    style_id = voice_cfg.style_id or (3 if provider == "voicevox" else 14)
                    url = f"{node.url}/initialize_speaker?speaker={style_id}"
                    tasks.append(self._send_warmup_req(session, url, node.summary_label, voice_cfg.name, speaker_id=speaker_id, node_url=node_key))
                elif provider == "coeiroink":
                    # CPUノードかつ他にGPUノードがある場合はCPUノードへの重いダミー推論をスキップ
                    if not node.has_gpu and has_gpu_node:
                        logger.debug(f"[Warmup] Skipped COEIROINK dummy inference on CPU node {node.summary_label} (GPU available)")
                        if rm:
                            rm.mark_model_warmed(node_key, speaker_id)
                        continue

                    voice_name = getattr(voice_cfg, "voice_name", "")
                    payload = build_coeiroink_warmup_payload(voice_name)
                    if payload:
                        url = f"{node.url}/v1/synthesis"
                        tasks.append(self._send_warmup_req(session, url, node.summary_label, voice_cfg.name, json_data=payload, speaker_id=speaker_id, node_url=node_key))
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _send_warmup_req(
        self,
        session: aiohttp.ClientSession,
        url: str,
        worker_label: str,
        spk_name: str,
        json_data: Optional[Dict[str, Any]] = None,
        speaker_id: Optional[str] = None,
        node_url: Optional[str] = None
    ) -> None:
        try:
            rm = getattr(self, "resource_manager", None)
            if json_data:
                async with session.post(url, json=json_data) as resp:
                    if resp.status == 200:
                        logger.info(f"✨ [Pre-warm] Model pre-loaded on {worker_label}: {spk_name}")
                        if rm and speaker_id and node_url:
                            rm.mark_model_warmed(node_url, speaker_id)
            else:
                async with session.post(url) as resp:
                    if resp.status in (200, 204):
                        logger.info(f"✨ [Pre-warm] Model pre-loaded on {worker_label}: {spk_name}")
                        if rm and speaker_id and node_url:
                            rm.mark_model_warmed(node_url, speaker_id)
        except Exception as e:
            logger.debug(f"Pre-warm failed on {worker_label}: {e}")

    PREVIEW_SAMPLE_TEXT = "こんにちは！超低遅延で自然な音声をお届けします。"
    PREVIEW_PITCH = "+0%"
    PREVIEW_SPEED = 1.0
    PREVIEW_USER_ID = 0

    async def ensure_preview_cached(self, speaker_id: str) -> Optional[Path]:
        """指定された話者の試聴用サンプル音声がキャッシュになければ事前生成 (投機的Edge-TTS誤爆防止のため speculative_timeout=999.0)"""
        if is_clone_speaker_id(speaker_id):
            return None
        voice_cfg = self._get_voice_config(speaker_id)
        if not voice_cfg:
            return None
        eff_sample_text = self.resolve_cache_text(self.PREVIEW_SAMPLE_TEXT, voice_cfg.provider)
        cache_key = CacheManager.generate_cache_key(
            speaker_id, self.PREVIEW_PITCH, self.PREVIEW_SPEED, eff_sample_text, user_id=self.PREVIEW_USER_ID
        )
        cached_file = await self.cache_manager.get(cache_key, provider=voice_cfg.provider)
        if cached_file is not None and os.path.exists(cached_file):
            return cached_file
        try:
            with background_synthesis():
                res_path, meta = await get_audio_with_meta(
                    self,
                    user_id=self.PREVIEW_USER_ID,
                    speaker_id=speaker_id,
                    pitch=self.PREVIEW_PITCH,
                    speed=self.PREVIEW_SPEED,
                    text=self.PREVIEW_SAMPLE_TEXT,
                    speculative_timeout=999.0
                )
            req_prov = getattr(voice_cfg, "provider", "")
            if meta.get("is_fallback") or (req_prov and meta.get("provider") and meta.get("provider") != req_prov):
                logger.warning(
                    f"⚠️ [Preview Cache] Fallback detected while generating preview for '{speaker_id}' "
                    f"(expected={req_prov}, actual={meta.get('provider')}). Rejecting fallback audio."
                )
                return None
            return res_path
        except Exception as e:
            logger.debug(f"Failed to pre-cache preview for {speaker_id}: {e}")
            return None

    async def precache_all_previews(self, interval_delay: float = 0.1) -> Dict[str, int]:
        """
        全登録モデルの試聴用サンプル音声を一括事前生成（バックグラウンド実行可）
        Returns: {"total": int, "generated": int, "skipped": int, "failed": int}
        """
        with background_synthesis():
            return await self._precache_all_previews(interval_delay)

    async def _precache_all_previews(self, interval_delay: float) -> Dict[str, int]:
        voices = list(self.config.voices.items())
        total = len(voices)
        gen_cnt = 0
        skip_cnt = 0
        fail_cnt = 0
        unhealthy_providers = set()

        logger.info(f"Starting preview cache pre-generation for {total} models...")
        for spk_id, voice_cfg in voices:
            prov = getattr(voice_cfg, "provider", "")
            if prov in unhealthy_providers:
                fail_cnt += 1
                continue

            eff_sample_text = self.resolve_cache_text(self.PREVIEW_SAMPLE_TEXT, prov)
            cache_key = CacheManager.generate_cache_key(
                spk_id, self.PREVIEW_PITCH, self.PREVIEW_SPEED, eff_sample_text, user_id=self.PREVIEW_USER_ID
            )
            cached_file = await self.cache_manager.get(cache_key, provider=prov)
            if cached_file is not None and os.path.exists(cached_file):
                skip_cnt += 1
                continue

            try:
                # ローカルエンジンの場合、外部ノードプールおよびローカルコンテナの起動確認
                if prov in ("voicevox", "sharevox", "coeiroink"):
                    pool = getattr(self, f"{prov}_pool", None)
                    node_ready = pool_has_ready_node(pool)
                    if not node_ready and pool and hasattr(pool, "wake_up_nodes"):
                        node_ready = await pool.wake_up_nodes(wait_healthy=True, timeout=25.0)
                    if not node_ready and self.resource_manager and prov in self.resource_manager.LOCAL_ENGINES:
                        is_running = await self.resource_manager.is_engine_running(prov)
                        if not is_running:
                            started = await self.resource_manager.start_engine(prov, wait_healthy=True, timeout=25.0)
                            if not started:
                                unhealthy_providers.add(prov)
                                logger.warning(f"Engine '{prov}' failed to start. Skipping remaining models for this provider.")
                                fail_cnt += 1
                                continue

                    # エンジン更新の途中で、稼働中のどのノードもまだ持っていない声は作らない (次回の起動時か試聴時に生成される)
                    if pool and prov in ("voicevox", "sharevox"):
                        prov_client = self.voicevox_client if prov == "voicevox" else self.sharevox_client
                        style_id = prov_client._extract_style_id(voice_cfg.voice_name)
                        ready_nodes = [
                            n for n in pool.nodes
                            if n.is_available and is_node_allowed_now(n) and not is_cold_node(n)
                        ]
                        if ready_nodes and not any(n.supports_style(style_id) for n in ready_nodes):
                            logger.info(f"Preview for {spk_id} skipped: no running {prov} node has style {style_id} yet.")
                            fail_cnt += 1
                            continue

                _path, meta = await get_audio_with_meta(
                    self,
                    user_id=self.PREVIEW_USER_ID,
                    speaker_id=spk_id,
                    pitch=self.PREVIEW_PITCH,
                    speed=self.PREVIEW_SPEED,
                    text=self.PREVIEW_SAMPLE_TEXT,
                    speculative_timeout=999.0
                )
                if meta.get("is_fallback") or (meta.get("provider") and meta.get("provider") != prov):
                    logger.warning(f"Preview generation for {spk_id} ({prov}) fell back to {meta.get('provider')}. Counting as failed.")
                    fail_cnt += 1
                else:
                    gen_cnt += 1
            except Exception as e:
                fail_cnt += 1
                logger.debug(f"Pre-cache preview failed for {spk_id}: {e}")

            if interval_delay > 0:
                await asyncio.sleep(interval_delay)

        logger.info(f"Preview cache pre-generation finished: Total={total}, Generated={gen_cnt}, Skipped={skip_cnt}, Failed={fail_cnt}")
        return {"total": total, "generated": gen_cnt, "skipped": skip_cnt, "failed": fail_cnt}

    def get_node_status(self) -> Dict[str, List[Dict[str, Any]]]:
        """全エンジンのマルチノード稼働ステータス (ヘルス、アクティブ数、レイテンシ) を取得"""
        return {
            "voicevox": self.voicevox_pool.get_status() if hasattr(self, "voicevox_pool") else [],
            "sharevox": self.sharevox_pool.get_status() if hasattr(self, "sharevox_pool") else [],
            "coeiroink": self.coeiroink_pool.get_status() if hasattr(self, "coeiroink_pool") else [],
        }
