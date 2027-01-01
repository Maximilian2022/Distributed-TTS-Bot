import aiosqlite
import sqlite3
import asyncio
import logging
import hashlib
import random
import json
import time
import re
import secrets
import uuid
import os
from datetime import datetime
from typing import Optional, Dict, Any, List, Tuple
from pathlib import Path
from contextlib import asynccontextmanager
from src.utils.default_ng_words import DEFAULT_NG_WORDS
from src.utils.skip_words import DEFAULT_SKIP_WORDS, normalize_skip_words
from src.utils.security import encrypt_credential, decrypt_credential
from src.utils.voice_clone_crypto import (
    CLONE_SPEAKER_PREFIX,
    is_clone_owner,
    is_clone_speaker_id,
    is_custom_voice_id,
    parse_clone_owner_id,
)
from src.stt.hayamimi_client import normalize_hayamimi_lang

logger = logging.getLogger(__name__)

# ホットワード抽出用の事前コンパイル正規表現 (PERF: ループ内再コンパイル排除)
_RE_HAS_CONTENT = re.compile(r'[\w\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]')
_RE_STRIP_NON_CONTENT = re.compile(r'[^\w\u3040-\u309F\u30A0-\u30FF\u4E00-\u9FFF]')

# 初回自動選定用のクラウド話者プール (Azure & GCP)
CLOUD_INITIAL_SPEAKER_POOL = [
    "nanami", "keita", "aoi", "daichi", "mayu", "naoki", "shiori",
    "g_neural_b", "g_neural_c", "g_neural_d",
    "g_wavenet_a", "g_wavenet_c", "g_wavenet_d", "g_wavenet_b",
    "g_standard_a", "g_standard_b", "g_standard_c", "g_standard_d"
]


class SQLitePool:
    """
    SQLite WALモード用持続的コネクションプール
    ファイルオープンやPRAGMA設定のオーバーヘッドをゼロにし、DB遅延を30〜50%削減
    """
    def __init__(self, db_path: str, max_connections: int = 5):
        self.db_path = db_path
        self.max_connections = max_connections
        self._pool: asyncio.Queue = asyncio.Queue()
        self._size = 0
        self._lock = asyncio.Lock()
        self._is_closed = False

    async def _create_connection(self) -> aiosqlite.Connection:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self.db_path, timeout=30.0)
        await conn.execute("PRAGMA journal_mode=WAL;")
        await conn.execute("PRAGMA synchronous=NORMAL;")
        await conn.execute("PRAGMA busy_timeout=30000;")
        await conn.execute("PRAGMA mmap_size=268435456;")
        await conn.execute("PRAGMA temp_store=MEMORY;")
        conn._last_used_at = time.monotonic()
        return conn

    @asynccontextmanager
    async def acquire(self):
        if self._is_closed:
            raise RuntimeError("Connection pool is closed")

        conn: Optional[aiosqlite.Connection] = None
        try:
            conn = self._pool.get_nowait()
        except asyncio.QueueEmpty:
            async with self._lock:
                if self._size < self.max_connections:
                    conn = await self._create_connection()
                    self._size += 1

            if conn is None:
                try:
                    conn = await asyncio.wait_for(self._pool.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    raise TimeoutError("Database connection pool acquire timed out")

        # アイドルタイムアウト式死活チェック (PERF)
        # 直近30秒以内に使用された接続は健全とみなし、毎クエリ 0.3〜0.5ms の不要な SELECT 1 直列遅延を排除
        now = time.monotonic()
        last_used = getattr(conn, "_last_used_at", 0.0)
        is_healthy = True

        if (now - last_used) > 30.0:
            try:
                await conn.execute("SELECT 1")
            except Exception:
                is_healthy = False

        if not is_healthy:
            try:
                await conn.close()
            except Exception:
                pass
            async with self._lock:
                self._size -= 1
            conn = None
            try:
                new_conn = await self._create_connection()
                async with self._lock:
                    self._size += 1
                conn = new_conn
            except Exception:
                raise

        try:
            yield conn
        finally:
            if conn is not None:
                # 未コミットのトランザクションが残っている場合は必ずロールバック (排他ロック滞留による database is locked を完全防止)
                if getattr(conn, "in_transaction", False):
                    try:
                        await conn.rollback()
                    except Exception:
                        pass
                conn._last_used_at = time.monotonic()
                try:
                    conn.row_factory = None
                except Exception:
                    pass

            if not self._is_closed and conn is not None:
                try:
                    self._pool.put_nowait(conn)
                except Exception:
                    try:
                        await conn.close()
                    except Exception:
                        pass
                    async with self._lock:
                        self._size -= 1
            elif conn is not None:
                try:
                    await conn.close()
                except Exception:
                    pass
                async with self._lock:
                    self._size -= 1

    async def close(self):
        self._is_closed = True
        while not self._pool.empty():
            try:
                conn = self._pool.get_nowait()
                await conn.close()
            except Exception:
                pass
        self._size = 0



VOLUNTEER_TOKEN_PREFIX = "vt_"  # 個人トークンの接頭辞 (共有ワーカートークンと区別する)
CLUSTER_WORKER_TOKEN_PREFIX = "cwtok_"  # クラスタWorker登録用トークン (所有者紐づけ)
STANDBY_HA_TOKEN_PREFIX = "hatok_"      # Manager Standby (Slave) 登録用トークン (所有者紐づけ)
WEBHOOK_TOKEN_PREFIX = "whk_"           # 外部 Webhook (VC 読み上げ) 用トークン
MAX_SILENCE_MIN_SECONDS = 1.0
MAX_SILENCE_MAX_SECONDS = 2.5
MAX_SILENCE_DEFAULT_SECONDS = 1.5


def clamp_max_silence(value: Any) -> float:
    """最大許容沈黙を 1.0〜2.5 秒に正規化 (不正値は既定 1.5 秒)"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return MAX_SILENCE_DEFAULT_SECONDS
    if v != v:  # NaN
        return MAX_SILENCE_DEFAULT_SECONDS
    return round(max(MAX_SILENCE_MIN_SECONDS, min(MAX_SILENCE_MAX_SECONDS, v)), 2)


def normalize_auto_join_pairs(raw_pairs: Any, max_limit: int = 10) -> List[Dict[str, Any]]:
    """
    auto_join_pairs リストを正規化・サニタイズする (下位互換およびペア単位翻訳設定対応)。
    """
    valid_pairs: List[Dict[str, Any]] = []
    if not isinstance(raw_pairs, list):
        return valid_pairs
    for p in raw_pairs[:max(1, min(10, int(max_limit or 10)))]:
        if not isinstance(p, dict):
            continue
        try:
            vc_id = int(p.get("vc_id", 0))
            text_id = int(p.get("text_id", 0))
            if vc_id > 0 and text_id > 0:
                valid_pairs.append({
                    "vc_id": vc_id,
                    "text_id": text_id,
                    "translate_enabled": bool(p.get("translate_enabled", False)),
                    "translate_lang": normalize_hayamimi_lang(p.get("translate_lang"), default="en"),
                })
        except (ValueError, TypeError):
            pass
    return valid_pairs

class Database:
    def __init__(self, db_path: str, max_connections: int = 5):
        self.db_path = db_path
        self.pool = SQLitePool(db_path, max_connections=max_connections)
        self._guild_settings_cache: Dict[int, Tuple[float, Dict[str, Any]]] = {}
        self._dict_cache: Dict[int, Tuple[float, List[Tuple[str, str]]]] = {}
        self._user_dict_cache: Dict[int, Tuple[float, List[Tuple[str, str]]]] = {}
        self._ng_words_cache: Dict[int, Tuple[float, List[str]]] = {}
        self._sound_effects_cache: Dict[int, Tuple[float, Tuple[Dict[str, Any], ...]]] = {}
        self._user_settings_cache: Dict[Tuple[int, int], Tuple[float, Optional[Dict[str, Any]]]] = {}
        self._cache_ttl: float = 300.0  # 5分間キャッシュ
        self._metric_delete_counter: int = 0
        self._latency_delete_counter: int = 0
        # キャッシュヒット統計のライトビハインド集約バッファ (SQLite個別COMMIT乱発を95%削減)
        self._pending_meta_hits: Dict[str, int] = {}
        self._pending_savings_hits: Dict[Tuple[str, bool], List[int]] = {}
        self._last_hit_flush_ts: float = time.monotonic()
        self._hit_flush_lock = asyncio.Lock()

    def get_connection(self):
        """プールから持続的DBコネクションを取得する非同期コンテキストマネージャー"""
        return self.pool.acquire()

    @property
    def is_closed(self) -> bool:
        """接続プールが閉じられているかどうか"""
        return getattr(self.pool, "_is_closed", False)

    async def close(self):
        """プール内の全接続を安全に解放 (直前に未フラッシュ統計の書き出しと WAL チェックポイントを実行)"""
        try:
            await self.flush_cache_hit_buffers()
        except Exception:
            pass
        try:
            async with self.get_connection() as db:
                await db.execute("PRAGMA wal_checkpoint(PASSIVE);")
                await db.execute("PRAGMA optimize;")
        except Exception:
            pass
        await self.pool.close()


    def invalidate_guild_cache(self, guild_id: Optional[int] = None) -> None:
        """ギルド設定、辞書、NGワードキャッシュを無効化"""
        if guild_id is None:
            self._guild_settings_cache.clear()
            self._dict_cache.clear()
            self._ng_words_cache.clear()
            self._sound_effects_cache.clear()
        else:
            self._guild_settings_cache.pop(guild_id, None)
            self._dict_cache.pop(guild_id, None)
            self._ng_words_cache.pop(guild_id, None)
            self._sound_effects_cache.pop(guild_id, None)
            if guild_id == 0:
                self._dict_cache.clear()

    def invalidate_user_cache(self, user_id: Optional[int] = None, guild_id: Optional[int] = None) -> None:
        """ユーザー設定・個人辞書キャッシュを無効化"""
        if user_id is None:
            self._user_settings_cache.clear()
            self._user_dict_cache.clear()
        elif guild_id is None:
            keys = [k for k in self._user_settings_cache if k[1] == user_id]
            for k in keys:
                self._user_settings_cache.pop(k, None)
            self._user_dict_cache.pop(user_id, None)
        else:
            self._user_settings_cache.pop((guild_id, user_id), None)

    async def init_db(self) -> None:
        """データベースとテーブルの初期化およびマイグレーション"""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        async with self.get_connection() as db:
            # WALモード有効化 (マルチBot同時書き込み耐性 & ロック競合ゼロ)
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute("PRAGMA synchronous=NORMAL;")
            await db.execute("PRAGMA busy_timeout=30000;")

            # 1. ユーザー設定 (グローバル/ベース)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id INTEGER PRIMARY KEY,
                    speaker_id TEXT NOT NULL,
                    pitch TEXT NOT NULL DEFAULT '0%',
                    speed REAL NOT NULL DEFAULT 1.0,
                    volume REAL NOT NULL DEFAULT 0.8,
                    strip_name_brackets INTEGER NOT NULL DEFAULT 1,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 1-2. ギルド別ユーザー設定 (サーバーごとに個別の声質を設定可能 & 初期設定引き継ぎ)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS guild_user_settings (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    speaker_id TEXT NOT NULL,
                    pitch TEXT NOT NULL DEFAULT '0%',
                    speed REAL NOT NULL DEFAULT 1.0,
                    volume REAL NOT NULL DEFAULT 0.8,
                    strip_name_brackets INTEGER NOT NULL DEFAULT 1,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)

            # user_settings & guild_user_settings の strip_name_brackets / volume マイグレーション
            async with db.execute("PRAGMA table_info(user_settings)") as cur:
                cols = [row[1] for row in await cur.fetchall()]
                if "strip_name_brackets" not in cols:
                    await db.execute("ALTER TABLE user_settings ADD COLUMN strip_name_brackets INTEGER DEFAULT 1")
                    logger.info("Migrated user_settings: added strip_name_brackets column")
                if "volume" not in cols:
                    await db.execute("ALTER TABLE user_settings ADD COLUMN volume REAL DEFAULT 0.8")
                    logger.info("Migrated user_settings: added volume column")

            async with db.execute("PRAGMA table_info(guild_user_settings)") as cur:
                cols = [row[1] for row in await cur.fetchall()]
                if "strip_name_brackets" not in cols:
                    await db.execute("ALTER TABLE guild_user_settings ADD COLUMN strip_name_brackets INTEGER DEFAULT 1")
                    logger.info("Migrated guild_user_settings: added strip_name_brackets column")
                if "volume" not in cols:
                    await db.execute("ALTER TABLE guild_user_settings ADD COLUMN volume REAL DEFAULT 0.8")
                    logger.info("Migrated guild_user_settings: added volume column")

            # 1-3. ギルドメンバーキャッシュ (WebUI表示用・アバターAVIF・在室判定・最新表示名)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS guild_member_cache (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT NOT NULL DEFAULT '',
                    display_name TEXT NOT NULL DEFAULT '',
                    avatar_hash TEXT DEFAULT '',
                    is_in_guild INTEGER NOT NULL DEFAULT 1,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, user_id)
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_guild_member_cache_guild ON guild_member_cache(guild_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_guild_member_cache_user ON guild_member_cache(user_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_guild_member_cache_updated ON guild_member_cache(updated_at);")

            # 1-3-2. システム設定・メタ情報キーバリューストア (月2回バッチ最終実行日時等の永続化)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS system_kv (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 1-4. キャッシュメタデータ (発言内容・話者・ヒット数・パーツ判定管理用)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS cache_metadata (
                    cache_key TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    text TEXT NOT NULL,
                    speaker_id TEXT,
                    speaker_name TEXT,
                    is_chunk INTEGER DEFAULT 0,
                    duration REAL DEFAULT 0.0,
                    size_bytes INTEGER DEFAULT 0,
                    hit_count INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_hit_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_text ON cache_metadata(text);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_provider ON cache_metadata(provider);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_created ON cache_metadata(created_at);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_cache_hits ON cache_metadata(hit_count);")

            # 2. ギルド別単語辞書
            await db.execute("""
                CREATE TABLE IF NOT EXISTS guild_dictionary (
                    guild_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    reading TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, word)
                )
            """)

            # guild_dictionary の last_used_at マイグレーション (LRU管理用)
            async with db.execute("PRAGMA table_info(guild_dictionary)") as cur:
                cols = [row[1] for row in await cur.fetchall()]
                if "last_used_at" not in cols:
                    await db.execute("ALTER TABLE guild_dictionary ADD COLUMN last_used_at TIMESTAMP")
                    await db.execute("UPDATE guild_dictionary SET last_used_at = created_at WHERE last_used_at IS NULL")
                    logger.info("Migrated guild_dictionary: added last_used_at column for LRU management")

            # 2-2. AI提案単語テーブル (自己学習パイプライン & 辞書汚染防止)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS ai_suggested_words (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    suggested_reading TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    source TEXT DEFAULT 'unknown_word',
                    status TEXT DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(guild_id, word)
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_ai_suggested_status ON ai_suggested_words (guild_id, status);")

            # 2-3. ギルド別NGワードテーブル
            await db.execute("""
                CREATE TABLE IF NOT EXISTS guild_ng_words (
                    guild_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (guild_id, word)
                )
            """)

            # 2-4. ユーザー個人専用単語辞書テーブル (/userdict & WebUI マイ個人辞書)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS user_dictionary (
                    user_id INTEGER NOT NULL,
                    word TEXT NOT NULL,
                    reading TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, word)
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_user_dictionary_user ON user_dictionary(user_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_guild_dict_guild ON guild_dictionary(guild_id);")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_guild_ng_guild ON guild_ng_words(guild_id);")

            # 3. ギルド個別設定
            await db.execute("""
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id INTEGER PRIMARY KEY,
                    command_prefix TEXT DEFAULT '!',
                    max_text_length INTEGER DEFAULT 50,
                    dedup_window_seconds REAL DEFAULT 5.0,
                    dedup_max_length INTEGER DEFAULT 10,
                    auto_join_vc_id INTEGER DEFAULT 0,
                    auto_join_text_channel_id INTEGER DEFAULT 0,
                    admin_role_id INTEGER DEFAULT 0,
                    default_speaker TEXT DEFAULT 'nanami',
                    read_username INTEGER DEFAULT 0,
                    announce_vc_events INTEGER DEFAULT 0,
                    speculative_timeout_seconds REAL DEFAULT 1.5,
                    ignore_prefixes TEXT DEFAULT '[";", "；"]',
                    tts_translate_enabled INTEGER DEFAULT 0,
                    tts_translate_lang TEXT DEFAULT 'en',
                    local_tts_kanji_reading INTEGER DEFAULT 1,
                    require_vc_membership INTEGER DEFAULT 0,
                    voice_panning_enabled INTEGER DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 既存の guild_settings に read_username, auto_join_pairs, announce_vc_events 等がない場合のマイグレーション
            async with db.execute("PRAGMA table_info(guild_settings)") as cur:
                cols = [row[1] for row in await cur.fetchall()]
                if "read_username" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN read_username INTEGER DEFAULT 0")
                    logger.info("Migrated guild_settings table: added read_username column")
                if "announce_vc_events" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN announce_vc_events INTEGER DEFAULT 0")
                    logger.info("Migrated guild_settings table: added announce_vc_events column")
                if "auto_join_pairs" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN auto_join_pairs TEXT DEFAULT '[]'")
                    logger.info("Migrated guild_settings table: added auto_join_pairs column")
                if "disaster_alert_enabled" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN disaster_alert_enabled INTEGER DEFAULT 1")
                    logger.info("Migrated guild_settings table: added disaster_alert_enabled column")
                if "disaster_min_scale" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN disaster_min_scale INTEGER DEFAULT 30")
                    logger.info("Migrated guild_settings table: added disaster_min_scale column")
                if "disaster_pref_filter" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN disaster_pref_filter TEXT DEFAULT ''")
                    logger.info("Migrated guild_settings table: added disaster_pref_filter column")
                if "disaster_alert_weather" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN disaster_alert_weather INTEGER DEFAULT 1")
                    logger.info("Migrated guild_settings table: added disaster_alert_weather column")
                if "disaster_volume" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN disaster_volume REAL DEFAULT 1.0")
                    logger.info("Migrated guild_settings table: added disaster_volume column")
                if "ignore_prefixes" not in cols:
                    await db.execute('ALTER TABLE guild_settings ADD COLUMN ignore_prefixes TEXT DEFAULT \'[";", "；"]\'')
                    logger.info("Migrated guild_settings table: added ignore_prefixes column")
                if "skip_words" not in cols:
                    await db.execute('ALTER TABLE guild_settings ADD COLUMN skip_words TEXT')
                    logger.info("Migrated guild_settings table: added skip_words column")
                if "speculative_timeout_seconds" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN speculative_timeout_seconds REAL DEFAULT 1.5")
                    logger.info("Migrated guild_settings table: added speculative_timeout_seconds column")
                if "error_contact_user_id" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN error_contact_user_id INTEGER DEFAULT 0")
                    logger.info("Migrated guild_settings table: added error_contact_user_id column")
                if "max_silence_seconds" not in cols:
                    # 最大許容沈黙 (遅い・止まったと感じるまで)。旧 speculative_timeout_seconds とは意味が異なるため
                    # 値は引き継がず全ギルド既定 1.5s から開始 (旧列は段階導入フラグ off 時の従来経路で引き続き使用)
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN max_silence_seconds REAL DEFAULT 1.5")
                    logger.info("Migrated guild_settings table: added max_silence_seconds column")
                if "tts_translate_enabled" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN tts_translate_enabled INTEGER DEFAULT 0")
                    logger.info("Migrated guild_settings table: added tts_translate_enabled column")
                if "tts_translate_lang" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN tts_translate_lang TEXT DEFAULT 'en'")
                    logger.info("Migrated guild_settings table: added tts_translate_lang column")
                if "voice_clone_allowlist_enabled" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN voice_clone_allowlist_enabled INTEGER NOT NULL DEFAULT 1")
                    logger.info("Migrated guild_settings table: added voice_clone_allowlist_enabled column")
                if "voice_clone_guild_all_enabled" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN voice_clone_guild_all_enabled INTEGER NOT NULL DEFAULT 0")
                    logger.info("Migrated guild_settings table: added voice_clone_guild_all_enabled column")
                if "local_tts_kanji_reading" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN local_tts_kanji_reading INTEGER DEFAULT 1")
                    logger.info("Migrated guild_settings table: added local_tts_kanji_reading column")
                if "require_vc_membership" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN require_vc_membership INTEGER DEFAULT 0")
                    logger.info("Migrated guild_settings table: added require_vc_membership column")
                if "voice_panning_enabled" not in cols:
                    await db.execute("ALTER TABLE guild_settings ADD COLUMN voice_panning_enabled INTEGER DEFAULT 0")
                    logger.info("Migrated guild_settings table: added voice_panning_enabled column")

            # 4. 月別TTS利用量トラッキング (失敗数・フォールバック生成数も記録)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS tts_usage (
                    month TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    characters INTEGER DEFAULT 0,
                    requests INTEGER DEFAULT 0,
                    failed_requests INTEGER DEFAULT 0,
                    fallback_requests INTEGER DEFAULT 0,
                    PRIMARY KEY (month, provider)
                )
            """)
            async with db.execute("PRAGMA table_info(tts_usage)") as cur:
                u_cols = [row[1] for row in await cur.fetchall()]
                if "failed_requests" not in u_cols:
                    await db.execute("ALTER TABLE tts_usage ADD COLUMN failed_requests INTEGER DEFAULT 0")
                    logger.info("Migrated tts_usage table: added failed_requests column")
                if "fallback_requests" not in u_cols:
                    await db.execute("ALTER TABLE tts_usage ADD COLUMN fallback_requests INTEGER DEFAULT 0")
                    logger.info("Migrated tts_usage table: added fallback_requests column")

            # 5. 接続中VCセッション（再起動時の自動復旧用・マルチBot対応）
            async with db.execute("PRAGMA table_info(active_vc_sessions)") as cur:
                rows = await cur.fetchall()
                cols = [row[1] for row in rows]
                if not rows:
                    await db.execute("""
                        CREATE TABLE active_vc_sessions (
                            guild_id INTEGER NOT NULL,
                            bot_index INTEGER NOT NULL DEFAULT 1,
                            voice_channel_id INTEGER NOT NULL,
                            text_channel_id INTEGER NOT NULL,
                            connected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (guild_id, bot_index)
                        )
                    """)
                elif "bot_index" not in cols:
                    logger.info("Migrating active_vc_sessions table to multi-bot schema...")
                    await db.execute("""
                        CREATE TABLE active_vc_sessions_new (
                            guild_id INTEGER NOT NULL,
                            bot_index INTEGER NOT NULL DEFAULT 1,
                            voice_channel_id INTEGER NOT NULL,
                            text_channel_id INTEGER NOT NULL,
                            connected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                            PRIMARY KEY (guild_id, bot_index)
                        )
                    """)
                    await db.execute("""
                        INSERT OR IGNORE INTO active_vc_sessions_new (guild_id, bot_index, voice_channel_id, text_channel_id, connected_at)
                        SELECT guild_id, 1, voice_channel_id, text_channel_id, connected_at FROM active_vc_sessions
                    """)
                    await db.execute("DROP TABLE active_vc_sessions")
                    await db.execute("ALTER TABLE active_vc_sessions_new RENAME TO active_vc_sessions")
                    logger.info("Successfully migrated active_vc_sessions table to multi-bot schema.")

            # 6. 月別キャッシュ節約統計トラッキング (クラウド / ローカル分離)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS tts_cache_savings (
                    month TEXT PRIMARY KEY,
                    saved_characters INTEGER DEFAULT 0,
                    hits INTEGER DEFAULT 0,
                    saved_cloud_characters INTEGER DEFAULT 0,
                    hits_cloud INTEGER DEFAULT 0,
                    saved_local_characters INTEGER DEFAULT 0,
                    hits_local INTEGER DEFAULT 0
                )
            """)

            # 既存テーブルがある場合のカラム自動マイグレーション
            async with db.execute("PRAGMA table_info(tts_cache_savings)") as cursor:
                cols = [row[1] for row in await cursor.fetchall()]
                if "saved_cloud_characters" not in cols:
                    await db.execute("ALTER TABLE tts_cache_savings ADD COLUMN saved_cloud_characters INTEGER DEFAULT 0")
                if "hits_cloud" not in cols:
                    await db.execute("ALTER TABLE tts_cache_savings ADD COLUMN hits_cloud INTEGER DEFAULT 0")
                if "saved_local_characters" not in cols:
                    await db.execute("ALTER TABLE tts_cache_savings ADD COLUMN saved_local_characters INTEGER DEFAULT 0")
                if "hits_local" not in cols:
                    await db.execute("ALTER TABLE tts_cache_savings ADD COLUMN hits_local INTEGER DEFAULT 0")

                # 過去の未分類キャッシュ節約データをクラウドに初期割り当て
                await db.execute("""
                    UPDATE tts_cache_savings
                    SET saved_cloud_characters = saved_characters,
                        hits_cloud = hits
                    WHERE saved_cloud_characters = 0 AND hits_cloud = 0 AND (saved_characters > 0 OR hits > 0)
                """)

            # 既存の旧 dictionary テーブルが存在する場合は移行 (guild_id=0: グローバルとして移行)
            async with db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='dictionary'") as cursor:
                old_table = await cursor.fetchone()
                if old_table:
                    await db.execute("""
                        INSERT OR IGNORE INTO guild_dictionary (guild_id, word, reading, created_at)
                        SELECT 0, word, reading, created_at FROM dictionary
                    """)

            # 7. システムメトリクス履歴 (再起動後のWebUIグラフ復元・アラート用)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS metrics_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp INTEGER NOT NULL,
                    time_str TEXT NOT NULL,
                    cpu_percent REAL NOT NULL,
                    mem_percent REAL NOT NULL,
                    data_json TEXT NOT NULL
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_metrics_timestamp ON metrics_history(timestamp);")

            # 8. Graceful Shutdown 再生キュー保全 (再起動時の復元用)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS pending_playback_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    bot_index INTEGER NOT NULL DEFAULT 1,
                    item_order INTEGER NOT NULL,
                    item_json TEXT NOT NULL,
                    saved_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_pending_queue_guild ON pending_playback_queue(guild_id, bot_index);")

            # 9. 発話〜再生レイテンシ履歴 (再起動後のWebUI復元用)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS playback_latency_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    record_json TEXT NOT NULL
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_playback_latency_created ON playback_latency_history(created_at);")

            # 9-2. 遅延・アンダーラン等の状態悪化インシデント (原因調査用・最大1000件/30日保持)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS latency_incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    guild_id INTEGER,
                    incident_types TEXT,
                    root_causes TEXT,
                    incident_json TEXT NOT NULL
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_latency_incidents_created ON latency_incidents(created_at);")

            # ボランティアワーカーの個人トークン (本体は保存せず SHA-256 のみ) と端末 (所有者表示用)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS volunteer_tokens (
                    token_id TEXT PRIMARY KEY,
                    token_hash TEXT UNIQUE NOT NULL,
                    discord_user_id INTEGER NOT NULL,
                    owner_name TEXT DEFAULT '',
                    label TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP,
                    revoked_at TIMESTAMP
                )
            """)
            # ワーカー別設定 (エンジン自動停止、所有者表示など。Master からハートビート応答で配信)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS worker_settings (
                    node_key TEXT PRIMARY KEY,
                    idle_policy TEXT DEFAULT 'default',
                    idle_minutes INTEGER DEFAULT 15,
                    updated_by INTEGER DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    owner_name TEXT DEFAULT '',
                    owner_user_id INTEGER DEFAULT 0,
                    engine_states TEXT DEFAULT ''
                )
            """)
            async with db.execute("PRAGMA table_info(worker_settings)") as cur:
                w_cols = [row[1] for row in await cur.fetchall()]
                if "owner_name" not in w_cols:
                    await db.execute("ALTER TABLE worker_settings ADD COLUMN owner_name TEXT DEFAULT ''")
                    logger.info("Migrated worker_settings: added owner_name column")
                if "owner_user_id" not in w_cols:
                    await db.execute("ALTER TABLE worker_settings ADD COLUMN owner_user_id INTEGER DEFAULT 0")
                    logger.info("Migrated worker_settings: added owner_user_id column")
                if "engine_states" not in w_cols:
                    await db.execute("ALTER TABLE worker_settings ADD COLUMN engine_states TEXT DEFAULT ''")
                    logger.info("Migrated worker_settings: added engine_states column")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS volunteer_devices (
                    node_id TEXT PRIMARY KEY,
                    token_id TEXT NOT NULL,
                    discord_user_id INTEGER NOT NULL,
                    owner_name TEXT DEFAULT '',
                    device_name TEXT DEFAULT '',
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # ノードセットアップ用トークン (クラスタWorker / Standby Slave の所有者安全紐づけ)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS node_setup_tokens (
                    token_id TEXT PRIMARY KEY,
                    token_secret TEXT NOT NULL,
                    token_hash TEXT UNIQUE NOT NULL,
                    discord_user_id INTEGER NOT NULL,
                    owner_name TEXT DEFAULT '',
                    token_type TEXT NOT NULL DEFAULT 'worker',
                    label TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP,
                    revoked_at TIMESTAMP
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_node_setup_tokens_lookup ON node_setup_tokens(token_type, discord_user_id, revoked_at);")

            # 外部 Webhook (受け付けた文を指定 VC で読み上げ)。トークン本体は保存せず SHA-256 のみ
            await db.execute("""
                CREATE TABLE IF NOT EXISTS guild_webhooks (
                    webhook_id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    voice_channel_id INTEGER NOT NULL,
                    name TEXT DEFAULT '',
                    speaker_id TEXT DEFAULT '',
                    created_by INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_guild_webhooks_guild ON guild_webhooks(guild_id);")

            # Modal サーバーレス GPU ワーカー管理 (API/Proxyトークンは AES-256-GCM 暗号化保存)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS modal_workers (
                    worker_id TEXT PRIMARY KEY,
                    discord_user_id INTEGER NOT NULL,
                    owner_name TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    is_admin_worker INTEGER NOT NULL DEFAULT 0,
                    token_id_enc TEXT NOT NULL DEFAULT '',
                    token_secret_enc TEXT NOT NULL DEFAULT '',
                    token_id_masked TEXT NOT NULL DEFAULT '',
                    proxy_token_id TEXT NOT NULL DEFAULT '',
                    proxy_key_enc TEXT NOT NULL DEFAULT '',
                    proxy_secret_enc TEXT NOT NULL DEFAULT '',
                    workspace_name TEXT NOT NULL DEFAULT '',
                    app_name TEXT NOT NULL DEFAULT '',
                    volume_name TEXT NOT NULL DEFAULT '',
                    endpoint_url TEXT NOT NULL DEFAULT '',
                    engines_json TEXT NOT NULL DEFAULT '["voicevox","coeiroink"]',
                    coeiroink_sync_mode TEXT NOT NULL DEFAULT 'all',
                    synced_models_json TEXT NOT NULL DEFAULT '[]',
                    gpu_type TEXT NOT NULL DEFAULT 'T4',
                    scaledown_seconds INTEGER NOT NULL DEFAULT 90,
                    max_containers INTEGER NOT NULL DEFAULT 1,
                    routing_mode TEXT NOT NULL DEFAULT 'burst_only',
                    monthly_budget_usd REAL NOT NULL DEFAULT 28.0,
                    auto_resume_monthly INTEGER NOT NULL DEFAULT 1,
                    allow_background INTEGER NOT NULL DEFAULT 0,
                    exclusive_guild_id TEXT DEFAULT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'registered',
                    last_error TEXT NOT NULL DEFAULT '',
                    last_deploy_log TEXT NOT NULL DEFAULT '',
                    deployed_template_version TEXT NOT NULL DEFAULT '',
                    status_before_job TEXT NOT NULL DEFAULT '',
                    deployed_models_json TEXT DEFAULT NULL,
                    last_deployed_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            async with db.execute("PRAGMA table_info(modal_workers)") as cur:
                mw_cols = {row[1] for row in await cur.fetchall()}
            if "deployed_template_version" not in mw_cols:
                await db.execute("ALTER TABLE modal_workers ADD COLUMN deployed_template_version TEXT NOT NULL DEFAULT ''")
                logger.info("Migrated modal_workers: added deployed_template_version column")
            if "status_before_job" not in mw_cols:
                await db.execute("ALTER TABLE modal_workers ADD COLUMN status_before_job TEXT NOT NULL DEFAULT ''")
                logger.info("Migrated modal_workers: added status_before_job column")
            if "deployed_models_json" not in mw_cols:
                await db.execute("ALTER TABLE modal_workers ADD COLUMN deployed_models_json TEXT DEFAULT NULL")
                # この列の追加と同時に last_deployed_at を現地時刻からほかの列と同じ UTC へそろえる
                await db.execute(
                    "UPDATE modal_workers SET deployed_models_json = synced_models_json, "
                    "last_deployed_at = datetime(last_deployed_at, 'utc') WHERE last_deployed_at IS NOT NULL"
                )
                logger.info("Migrated modal_workers: added deployed_models_json column")
            if "allow_background" not in mw_cols:
                await db.execute("ALTER TABLE modal_workers ADD COLUMN allow_background INTEGER NOT NULL DEFAULT 0")
                logger.info("Migrated modal_workers: added allow_background column")
            if "app_kind" not in mw_cols:
                await db.execute("ALTER TABLE modal_workers ADD COLUMN app_kind TEXT NOT NULL DEFAULT 'tts'")
                logger.info("Migrated modal_workers: added app_kind column")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_modal_workers_owner ON modal_workers(discord_user_id);")

            # Modal 月間推定稼働秒数・消費コスト集計 (UTC YYYY-MM)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS modal_usage_monthly (
                    worker_id TEXT NOT NULL,
                    year_month TEXT NOT NULL,
                    est_gpu_seconds REAL NOT NULL DEFAULT 0.0,
                    est_cost_usd REAL NOT NULL DEFAULT 0.0,
                    request_count INTEGER NOT NULL DEFAULT 0,
                    synth_ms_total REAL NOT NULL DEFAULT 0.0,
                    budget_paused INTEGER NOT NULL DEFAULT 0,
                    budget_paused_at TIMESTAMP,
                    api_metered_cost_usd REAL DEFAULT NULL,
                    api_billed_cost_usd REAL DEFAULT NULL,
                    api_credits_usd REAL DEFAULT NULL,
                    api_synced_at TIMESTAMP DEFAULT NULL,
                    est_delta_since_sync_usd REAL NOT NULL DEFAULT 0.0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (worker_id, year_month)
                )
            """)
            # 既存 modal_usage_monthly テーブル向けマイグレーション
            async with db.execute("PRAGMA table_info(modal_usage_monthly)") as cur:
                mu_cols = {row[1] for row in await cur.fetchall()}
            for col_name, col_def in (
                ("api_metered_cost_usd", "REAL DEFAULT NULL"),
                ("api_billed_cost_usd", "REAL DEFAULT NULL"),
                ("api_credits_usd", "REAL DEFAULT NULL"),
                ("api_synced_at", "TIMESTAMP DEFAULT NULL"),
                ("est_delta_since_sync_usd", "REAL NOT NULL DEFAULT 0.0"),
            ):
                if col_name not in mu_cols:
                    await db.execute(f"ALTER TABLE modal_usage_monthly ADD COLUMN {col_name} {col_def}")
                    logger.info(f"Migrated modal_usage_monthly: added {col_name} column")

            # 10. スキーママイグレーション管理テーブル
            await db.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 11. システム認証情報・APIキー・設定 (WebUIで管理可能)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS system_credentials (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # デフォルトエラー連絡先ユーザーID (環境変数で指定されている場合に初期化)
            admin_contact = os.getenv("ADMIN_USER_ID", os.getenv("DISCORD_OWNER_USER_ID", "")).strip()
            if admin_contact:
                await db.execute("""
                    INSERT OR IGNORE INTO system_credentials (key, value, updated_at)
                    VALUES ('error_contact_user_id', ?, CURRENT_TIMESTAMP)
                """, (admin_contact,))

            # 12. Discord Botトークンプール (最大10台動的スケーリング)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS bot_tokens (
                    bot_index INTEGER PRIMARY KEY,
                    token TEXT NOT NULL,
                    label TEXT DEFAULT '',
                    is_enabled INTEGER DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # 13. 本人限定ボイスクローン (HA スナップショット除外対象 / 生体情報・DEK は暗号化保存)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS voice_clone_profiles (
                    user_id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'none',
                    consent_version TEXT NOT NULL DEFAULT '',
                    consented_at TIMESTAMP,
                    revoked_at TIMESTAMP,
                    auto_collect_enabled INTEGER NOT NULL DEFAULT 0,
                    wrapped_dek TEXT NOT NULL DEFAULT '',
                    reference_rel_path TEXT NOT NULL DEFAULT '',
                    reference_sha256 TEXT NOT NULL DEFAULT '',
                    embedding_enc TEXT NOT NULL DEFAULT '',
                    session_match_count INTEGER NOT NULL DEFAULT 0,
                    last_session_id TEXT NOT NULL DEFAULT '',
                    epoch INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS voice_clone_samples (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL DEFAULT 0,
                    session_id TEXT NOT NULL DEFAULT '',
                    source_type TEXT NOT NULL DEFAULT 'auto_vc',
                    rel_path TEXT NOT NULL,
                    duration_sec REAL NOT NULL DEFAULT 0.0,
                    ecapa_similarity REAL,
                    quality_score REAL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    transcript_enc TEXT NOT NULL DEFAULT '',
                    composite_source_ids TEXT NOT NULL DEFAULT '',
                    audio_sha256 TEXT NOT NULL DEFAULT '',
                    style TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_vc_samples_user_status
                ON voice_clone_samples(user_id, status)
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS voice_clone_reports (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    target_user_id INTEGER NOT NULL,
                    reporter_user_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    resolved_at TIMESTAMP
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_vc_reports_target_status
                ON voice_clone_reports(target_user_id, status)
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS voice_clone_collect_locks (
                    user_id INTEGER PRIMARY KEY,
                    bot_index INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    session_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
            """)
            # Phase 2 / 3b マイグレーション: 共有許可・クラウド処理同意
            async with db.execute("PRAGMA table_info(voice_clone_profiles)") as cur:
                vcp_cols = {row[1] for row in await cur.fetchall()}
            for col_name, col_ddl in (
                ("share_mode", "TEXT NOT NULL DEFAULT 'private'"),
                ("share_epoch", "INTEGER NOT NULL DEFAULT 1"),
                ("share_consent_version", "TEXT NOT NULL DEFAULT ''"),
                ("cloud_consent_version", "TEXT NOT NULL DEFAULT ''"),
                ("cloud_inference_allowed", "INTEGER NOT NULL DEFAULT 0"),
                ("laugh_enabled", "INTEGER NOT NULL DEFAULT 1"),
                ("tension", "TEXT NOT NULL DEFAULT 'auto'"),
            ):
                if col_name not in vcp_cols:
                    await db.execute(f"ALTER TABLE voice_clone_profiles ADD COLUMN {col_name} {col_ddl}")
                    logger.info(f"Migrated voice_clone_profiles: added {col_name} column")
            # v2.1 マイグレーション: Hayamimi 字幕暗号化・結合元ID・音声SHA256
            async with db.execute("PRAGMA table_info(voice_clone_samples)") as cur:
                vcs_cols = {row[1] for row in await cur.fetchall()}
            for col_name, col_ddl in (
                ("transcript_enc", "TEXT NOT NULL DEFAULT ''"),
                ("composite_source_ids", "TEXT NOT NULL DEFAULT ''"),
                ("audio_sha256", "TEXT NOT NULL DEFAULT ''"),
                ("style", "TEXT NOT NULL DEFAULT ''"),
            ):
                if col_name not in vcs_cols:
                    await db.execute(f"ALTER TABLE voice_clone_samples ADD COLUMN {col_name} {col_ddl}")
                    logger.info(f"Migrated voice_clone_samples: added {col_name} column")
            await db.execute("""
                CREATE TABLE IF NOT EXISTS voice_clone_shares (
                    owner_user_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    grantee_user_id INTEGER NOT NULL DEFAULT 0,
                    share_consent_version TEXT NOT NULL DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (owner_user_id, guild_id, grantee_user_id)
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_vc_shares_guild_grantee
                ON voice_clone_shares(guild_id, grantee_user_id)
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS voice_clone_usage_audit (
                    owner_user_id INTEGER NOT NULL,
                    grantee_user_id INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    day TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (owner_user_id, grantee_user_id, guild_id, day)
                )
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS custom_voices (
                    id INTEGER PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    listed INTEGER NOT NULL DEFAULT 0,
                    created_by INTEGER NOT NULL,
                    source_type TEXT NOT NULL DEFAULT 'upload',
                    source_ref TEXT NOT NULL DEFAULT '',
                    duration_sec REAL NOT NULL DEFAULT 0.0,
                    rights_version TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (guild_id, name)
                )
            """)

            # AUTOINCREMENT: 削除した効果音の ID を再利用しない (古いキャッシュ音声との取り違えを防ぐ)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS sound_effects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guild_id INTEGER NOT NULL,
                    words TEXT NOT NULL,
                    match_mode TEXT NOT NULL DEFAULT 'anywhere',
                    volume INTEGER NOT NULL DEFAULT 100,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    duration_ms INTEGER NOT NULL,
                    created_by INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_sound_effects_guild ON sound_effects(guild_id);")

            # マイグレーション: 全ユーザーの話者を Azure / GCP クラウドプールから再選定
            async with db.execute("SELECT 1 FROM schema_migrations WHERE version = '20261002_reassign_cloud_speakers'") as cur:
                if not await cur.fetchone():
                    logger.info("Applying migration: reassigning all users to Azure/GCP cloud speakers...")
                    pitch_choices = ["-15%", "-10%", "-5%", "0%", "+5%", "+10%", "+15%"]
                    speed_choices = [0.90, 0.95, 1.00, 1.05, 1.10, 1.15, 1.20]
                    async with db.execute("SELECT DISTINCT user_id FROM user_settings UNION SELECT DISTINCT user_id FROM guild_user_settings") as ucur:
                        u_rows = await ucur.fetchall()
                        for u_row in u_rows:
                            uid = u_row[0]
                            c_spk = random.choice(CLOUD_INITIAL_SPEAKER_POOL)
                            c_pitch = random.choice(pitch_choices)
                            c_speed = random.choice(speed_choices)
                            await db.execute(
                                "UPDATE user_settings SET speaker_id = ?, pitch = ?, speed = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                                (c_spk, c_pitch, c_speed, uid)
                            )
                            await db.execute(
                                "UPDATE guild_user_settings SET speaker_id = ?, pitch = ?, speed = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                                (c_spk, c_pitch, c_speed, uid)
                            )
                    await db.execute("INSERT INTO schema_migrations (version) VALUES ('20261002_reassign_cloud_speakers')")
                    logger.info(f"Migration completed: reassigned {len(u_rows)} users to Azure/GCP cloud speakers.")

            # マイグレーション: 実在しない ja-JP-Neural2-F (g_neural_f) を設定しているユーザーを実在するクラウド女声へ再選定
            async with db.execute("SELECT 1 FROM schema_migrations WHERE version = '20261003_fix_invalid_g_neural_f'") as cur:
                if not await cur.fetchone():
                    logger.info("Applying migration: replacing invalid 'g_neural_f' with valid cloud female voices...")
                    valid_pool = ["g_neural_b", "nanami", "mayu", "aoi", "g_wavenet_b", "shiori"]
                    async with db.execute("SELECT user_id FROM user_settings WHERE speaker_id = 'g_neural_f'") as ucur:
                        for row in await ucur.fetchall():
                            new_spk = random.choice(valid_pool)
                            await db.execute(
                                "UPDATE user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                                (new_spk, row[0])
                            )
                    async with db.execute("SELECT guild_id, user_id FROM guild_user_settings WHERE speaker_id = 'g_neural_f'") as gcur:
                        for row in await gcur.fetchall():
                            new_spk = random.choice(valid_pool)
                            await db.execute(
                                "UPDATE guild_user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE guild_id = ? AND user_id = ?",
                                (new_spk, row[0], row[1])
                            )
                    await db.execute("INSERT INTO schema_migrations (version) VALUES ('20261003_fix_invalid_g_neural_f')")
                    logger.info("Migration '20261003_fix_invalid_g_neural_f' completed successfully.")

            # マイグレーション: Edge-TTS話者を対応する高速Azure話者へ自動移行 (フォールバック専用化)
            async with db.execute("SELECT 1 FROM schema_migrations WHERE version = '20261028_migrate_edge_to_azure'") as cur:
                if not await cur.fetchone():
                    logger.info("Applying migration: remapping edge_nanami / edge_keita to Azure nanami / keita...")
                    edge_map = {"edge_nanami": "nanami", "edge_keita": "keita"}
                    for old_spk, new_spk in edge_map.items():
                        await db.execute(
                            "UPDATE user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE speaker_id = ?",
                            (new_spk, old_spk)
                        )
                        await db.execute(
                            "UPDATE guild_user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE speaker_id = ?",
                            (new_spk, old_spk)
                        )
                        await db.execute(
                            "UPDATE guild_settings SET default_speaker = ?, updated_at = CURRENT_TIMESTAMP WHERE default_speaker = ?",
                            (new_spk, old_spk)
                        )
                    await db.execute("INSERT INTO schema_migrations (version) VALUES ('20261028_migrate_edge_to_azure')")
                    logger.info("Migration '20261028_migrate_edge_to_azure' completed successfully.")

            await db.commit()
        logger.info(f"Database initialized with guild isolation & usage tracking at {self.db_path}")

    # --- ユーザー設定 (グローバル & ギルド個別 & 設定引き継ぎ・同期) ---

    async def get_user_settings(self, user_id: int) -> Optional[Dict[str, Any]]:
        """グローバル（ベース）のユーザー音声設定を取得"""
        now = time.time()
        ckey = (0, user_id)
        if ckey in self._user_settings_cache:
            ts, val = self._user_settings_cache[ckey]
            if now - ts < self._cache_ttl:
                return dict(val) if val is not None else None

        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT user_id, speaker_id, pitch, speed, volume, strip_name_brackets FROM user_settings WHERE user_id = ?",
                (user_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    cols = row.keys()
                    res = {
                        "user_id": row["user_id"],
                        "speaker_id": row["speaker_id"],
                        "pitch": row["pitch"],
                        "speed": row["speed"],
                        "volume": float(row["volume"]) if "volume" in cols and row["volume"] is not None else 0.8,
                        "strip_name_brackets": bool(row["strip_name_brackets"]) if "strip_name_brackets" in cols else True
                    }
                    self._user_settings_cache[ckey] = (now, dict(res))
                    return res
        self._user_settings_cache[ckey] = (now, None)
        return None

    async def get_guild_user_settings(self, guild_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """指定ギルドでのユーザー音声設定を取得"""
        now = time.time()
        ckey = (guild_id, user_id)
        if ckey in self._user_settings_cache:
            ts, val = self._user_settings_cache[ckey]
            if now - ts < self._cache_ttl:
                return dict(val) if val is not None else None

        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT guild_id, user_id, speaker_id, pitch, speed, volume, strip_name_brackets FROM guild_user_settings WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    cols = row.keys()
                    res = {
                        "guild_id": row["guild_id"],
                        "user_id": row["user_id"],
                        "speaker_id": row["speaker_id"],
                        "pitch": row["pitch"],
                        "speed": row["speed"],
                        "volume": float(row["volume"]) if "volume" in cols and row["volume"] is not None else 0.8,
                        "strip_name_brackets": bool(row["strip_name_brackets"]) if "strip_name_brackets" in cols else True
                    }
                    self._user_settings_cache[ckey] = (now, dict(res))
                    return res
        self._user_settings_cache[ckey] = (now, None)
        return None

    async def get_or_create_guild_user_settings(
        self,
        guild_id: int,
        user_id: int,
        available_speaker_ids: List[str],
        default_pitch: str = "0%",
        default_speed: float = 1.0,
        default_volume: float = 0.8,
        default_strip_brackets: bool = True
    ) -> Dict[str, Any]:
        """
        指定ギルドでのユーザー設定を取得。
        未設定の場合、以下の優先度で初期設定を引き継ぐ：
        1. 他のギルドでの最新の個人設定 (直近更新された guild_user_settings)
        2. グローバル設定 (user_settings)
        3. 上記のいずれもない場合はランダムに自動選定 (括弧除去はデフォルトON, 音量はデフォルト80%)
        """
        current = await self.get_guild_user_settings(guild_id, user_id)
        if current:
            return current

        # 1 & 2. 他ギルドまたはグローバル設定からの初期値引き継ぎ判定
        inherited_speaker: Optional[str] = None
        inherited_pitch: Optional[str] = None
        inherited_speed: Optional[float] = None
        inherited_volume: Optional[float] = None
        inherited_strip_brackets: Optional[bool] = None

        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            # 他サーバーの最新設定を検索
            async with db.execute(
                "SELECT speaker_id, pitch, speed, volume, strip_name_brackets FROM guild_user_settings WHERE user_id = ? AND guild_id != ? ORDER BY updated_at DESC LIMIT 1",
                (user_id, guild_id)
            ) as cur:
                other_row = await cur.fetchone()
                if other_row:
                    cols = other_row.keys()
                    inherited_speaker = other_row["speaker_id"]
                    inherited_pitch = other_row["pitch"]
                    inherited_speed = other_row["speed"]
                    if "volume" in cols and other_row["volume"] is not None:
                        inherited_volume = float(other_row["volume"])
                    if "strip_name_brackets" in cols and other_row["strip_name_brackets"] is not None:
                        inherited_strip_brackets = bool(other_row["strip_name_brackets"])

            # 他サーバーにない場合はグローバル設定を検索
            if not inherited_speaker:
                async with db.execute(
                    "SELECT speaker_id, pitch, speed, volume, strip_name_brackets FROM user_settings WHERE user_id = ?",
                    (user_id,)
                ) as cur:
                    global_row = await cur.fetchone()
                    if global_row:
                        cols = global_row.keys()
                        inherited_speaker = global_row["speaker_id"]
                        inherited_pitch = global_row["pitch"]
                        inherited_speed = global_row["speed"]
                        if "volume" in cols and global_row["volume"] is not None:
                            inherited_volume = float(global_row["volume"])
                        if "strip_name_brackets" in cols and global_row["strip_name_brackets"] is not None:
                            inherited_strip_brackets = bool(global_row["strip_name_brackets"])

        if inherited_speaker and (not available_speaker_ids or inherited_speaker in available_speaker_ids):
            # 継承した設定を採用
            chosen_speaker = inherited_speaker
            chosen_pitch = inherited_pitch if inherited_pitch is not None else default_pitch
            chosen_speed = inherited_speed if inherited_speed is not None else default_speed
            chosen_volume = inherited_volume if inherited_volume is not None else default_volume
            chosen_strip = inherited_strip_brackets if inherited_strip_brackets is not None else default_strip_brackets
            logger.info(f"Inherited voice settings for user {user_id} in guild {guild_id}: speaker={chosen_speaker}, pitch={chosen_pitch}, speed={chosen_speed}, volume={chosen_volume}, strip_brackets={chosen_strip}")
        else:
            # 初回テキスト発言時: 話者・ピッチ・速度をランダムに自動選定 (Azure & GCP クラウドプール限定)
            cloud_candidates = [
                s for s in available_speaker_ids
                if s in CLOUD_INITIAL_SPEAKER_POOL or s.startswith("g_") or s in ("nanami", "keita", "aoi", "daichi", "mayu", "naoki", "shiori")
            ]
            selection_pool = cloud_candidates if cloud_candidates else CLOUD_INITIAL_SPEAKER_POOL
            chosen_speaker = random.choice(selection_pool)

            pitch_choices = ["-15%", "-10%", "-5%", "0%", "+5%", "+10%", "+15%"]
            chosen_pitch = random.choice(pitch_choices)

            speed_choices = [0.90, 0.95, 1.00, 1.05, 1.10, 1.15, 1.20]
            chosen_speed = random.choice(speed_choices)
            chosen_volume = default_volume
            chosen_strip = default_strip_brackets
            logger.info(f"Auto-assigned random voice '{chosen_speaker}' to user {user_id} in guild {guild_id} (volume={chosen_volume}, strip_brackets={chosen_strip})")

        new_settings = {
            "guild_id": guild_id,
            "user_id": user_id,
            "speaker_id": chosen_speaker,
            "pitch": chosen_pitch,
            "speed": chosen_speed,
            "volume": chosen_volume,
            "strip_name_brackets": chosen_strip
        }

        strip_int = 1 if chosen_strip else 0
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO guild_user_settings (guild_id, user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (guild_id, user_id, chosen_speaker, chosen_pitch, chosen_speed, chosen_volume, strip_int)
            )
            # グローバル user_settings も最新値として同期
            await db.execute(
                """
                INSERT OR REPLACE INTO user_settings (user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (user_id, chosen_speaker, chosen_pitch, chosen_speed, chosen_volume, strip_int)
            )
            await db.commit()

        self._user_settings_cache[(guild_id, user_id)] = (time.time(), dict(new_settings))
        self._user_settings_cache[(0, user_id)] = (time.time(), dict(new_settings))

        return new_settings

    async def update_guild_user_settings(
        self,
        guild_id: int,
        user_id: int,
        speaker_id: str,
        pitch: Optional[str] = None,
        speed: Optional[float] = None,
        volume: Optional[float] = None,
        strip_name_brackets: Optional[bool] = None
    ) -> Dict[str, Any]:
        """指定ギルドでのユーザー個別音声設定を更新"""
        if is_clone_speaker_id(speaker_id) and not is_clone_owner(speaker_id, user_id):
            owner_id = parse_clone_owner_id(speaker_id)
            if not (owner_id and await self.check_voice_clone_share_grant(owner_id, guild_id, user_id)):
                raise ValueError("Cannot assign another user's voice clone speaker")
        current = await self.get_guild_user_settings(guild_id, user_id)
        if not current:
            base = await self.get_user_settings(user_id)
            current_pitch = base["pitch"] if base else "0%"
            current_speed = base["speed"] if base else 1.0
            current_volume = base["volume"] if base else 0.8
            current_strip = base["strip_name_brackets"] if base else True
        else:
            current_pitch = current["pitch"]
            current_speed = current["speed"]
            current_volume = current.get("volume", 0.8)
            current_strip = current.get("strip_name_brackets", True)

        new_pitch = pitch if pitch is not None else current_pitch
        new_speed = speed if speed is not None else current_speed
        new_volume = volume if volume is not None else current_volume
        new_strip = strip_name_brackets if strip_name_brackets is not None else current_strip
        strip_int = 1 if new_strip else 0

        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO guild_user_settings (guild_id, user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    speaker_id=excluded.speaker_id,
                    pitch=excluded.pitch,
                    speed=excluded.speed,
                    volume=excluded.volume,
                    strip_name_brackets=excluded.strip_name_brackets,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (guild_id, user_id, speaker_id, new_pitch, new_speed, new_volume, strip_int)
            )
            # グローバル user_settings も更新
            await db.execute(
                """
                INSERT INTO user_settings (user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    speaker_id=excluded.speaker_id,
                    pitch=excluded.pitch,
                    speed=excluded.speed,
                    volume=excluded.volume,
                    strip_name_brackets=excluded.strip_name_brackets,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (user_id, speaker_id, new_pitch, new_speed, new_volume, strip_int)
            )
            await db.commit()

        self.invalidate_user_cache(user_id=user_id)
        logger.info(f"Updated guild voice settings for user {user_id} in guild {guild_id}: speaker={speaker_id}, pitch={new_pitch}, speed={new_speed}, volume={new_volume}, strip_brackets={new_strip}")
        return {
            "guild_id": guild_id,
            "user_id": user_id,
            "speaker_id": speaker_id,
            "pitch": new_pitch,
            "speed": new_speed,
            "volume": new_volume,
            "strip_name_brackets": new_strip
        }

    async def get_all_guild_user_settings(self, user_id: int) -> List[Dict[str, Any]]:
        """ユーザーが設定を持つ全ギルドの設定一覧を取得"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT guild_id, user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at FROM guild_user_settings WHERE user_id = ? ORDER BY updated_at DESC",
                (user_id,)
            ) as cursor:
                rows = await cursor.fetchall()
                result = []
                for row in rows:
                    cols = row.keys()
                    result.append({
                        "guild_id": row["guild_id"],
                        "user_id": row["user_id"],
                        "speaker_id": row["speaker_id"],
                        "pitch": row["pitch"],
                        "speed": row["speed"],
                        "volume": float(row["volume"]) if "volume" in cols and row["volume"] is not None else 0.8,
                        "strip_name_brackets": bool(row["strip_name_brackets"]) if "strip_name_brackets" in cols else True,
                        "updated_at": row["updated_at"]
                    })
                return result

    async def get_all_guild_user_settings_for_guild(self, guild_id: int) -> List[Dict[str, Any]]:
        """指定ギルドで個人設定が保存されている全ユーザーの設定一覧を取得"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT guild_id, user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at "
                "FROM guild_user_settings WHERE guild_id = ? ORDER BY updated_at DESC",
                (guild_id,)
            ) as cursor:
                rows = await cursor.fetchall()
                result = []
                for row in rows:
                    cols = row.keys()
                    result.append({
                        "guild_id": row["guild_id"],
                        "user_id": row["user_id"],
                        "speaker_id": row["speaker_id"],
                        "pitch": row["pitch"],
                        "speed": row["speed"],
                        "volume": float(row["volume"]) if "volume" in cols and row["volume"] is not None else 0.8,
                        "strip_name_brackets": bool(row["strip_name_brackets"]) if "strip_name_brackets" in cols else True,
                        "updated_at": row["updated_at"]
                    })
                return result

    async def delete_guild_user_settings(self, guild_id: int, user_id: int) -> bool:
        """指定ギルドでのユーザー個人設定を削除（デフォルト/初期選定状態へリセット）"""
        async with self.get_connection() as db:
            cur = await db.execute(
                "DELETE FROM guild_user_settings WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id)
            )
            await db.commit()
            deleted = cur.rowcount > 0
            if deleted:
                self.invalidate_user_cache(user_id=user_id, guild_id=guild_id)
            return deleted

    # --- ギルドメンバーキャッシュ (WebUI・アバターAVIF・在室状況・表示名) ---

    async def upsert_guild_member_cache(
        self,
        guild_id: int,
        user_id: int,
        username: str,
        display_name: str,
        avatar_hash: Optional[str] = None,
        is_in_guild: bool = True
    ) -> None:
        """ギルドメンバーキャッシュを登録または更新"""
        async with self.get_connection() as db:
            await db.execute("""
                INSERT INTO guild_member_cache (guild_id, user_id, username, display_name, avatar_hash, is_in_guild, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, user_id) DO UPDATE SET
                    username = excluded.username,
                    display_name = excluded.display_name,
                    avatar_hash = excluded.avatar_hash,
                    is_in_guild = excluded.is_in_guild,
                    updated_at = CURRENT_TIMESTAMP
            """, (guild_id, user_id, username or "", display_name or "", avatar_hash or "", 1 if is_in_guild else 0))
            await db.commit()

    async def get_guild_member_cache(self, guild_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """指定ギルド・ユーザーのキャッシュを取得"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT guild_id, user_id, username, display_name, avatar_hash, is_in_guild, updated_at "
                "FROM guild_member_cache WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    return {
                        "guild_id": row["guild_id"],
                        "user_id": row["user_id"],
                        "username": row["username"],
                        "display_name": row["display_name"],
                        "avatar_hash": row["avatar_hash"],
                        "is_in_guild": bool(row["is_in_guild"]),
                        "updated_at": row["updated_at"]
                    }
                return None

    async def get_all_guild_member_caches_for_guild(self, guild_id: int) -> Dict[int, Dict[str, Any]]:
        """指定ギルドの全メンバーキャッシュを user_id をキーとする辞書で取得（WebUI高速表示用）"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT guild_id, user_id, username, display_name, avatar_hash, is_in_guild, updated_at "
                "FROM guild_member_cache WHERE guild_id = ?",
                (guild_id,)
            ) as cursor:
                rows = await cursor.fetchall()
                result = {}
                for row in rows:
                    uid = row["user_id"]
                    result[uid] = {
                        "guild_id": row["guild_id"],
                        "user_id": uid,
                        "username": row["username"],
                        "display_name": row["display_name"],
                        "avatar_hash": row["avatar_hash"],
                        "is_in_guild": bool(row["is_in_guild"]),
                        "updated_at": row["updated_at"]
                    }
                return result

    async def get_stale_or_uncached_guild_users(
        self,
        max_age_days: int = 30,
        limit: int = 50
    ) -> List[Dict[str, Any]]:
        """
        個人設定が存在するが、未キャッシュまたは max_age_days 日以上更新されていないギルド・ユーザーペアを取得
        スローバッチ更新用
        """
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            query = """
                SELECT gus.guild_id, gus.user_id, gmc.updated_at
                FROM guild_user_settings gus
                LEFT JOIN guild_member_cache gmc 
                    ON gus.guild_id = gmc.guild_id AND gus.user_id = gmc.user_id
                WHERE gmc.updated_at IS NULL 
                   OR datetime(gmc.updated_at) < datetime('now', ?)
                ORDER BY CASE WHEN gmc.updated_at IS NULL THEN 0 ELSE 1 END, gmc.updated_at ASC
                LIMIT ?
            """
            async with db.execute(query, (f"-{max_age_days} days", limit)) as cursor:
                rows = await cursor.fetchall()
                return [
                    {
                        "guild_id": row["guild_id"],
                        "user_id": row["user_id"],
                        "updated_at": row["updated_at"]
                    }
                    for row in rows
                ]

    # --- システム設定・メタ情報 KVS ---

    async def get_system_kv(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """システムKVSから値を取得"""
        async with self.get_connection() as db:
            async with db.execute("SELECT value FROM system_kv WHERE key = ?", (key,)) as cursor:
                row = await cursor.fetchone()
                if row:
                    return str(row[0])
                return default

    async def set_system_kv(self, key: str, value: str) -> None:
        """システムKVSに値を登録または更新"""
        async with self.get_connection() as db:
            await db.execute("""
                INSERT INTO system_kv (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = CURRENT_TIMESTAMP
            """, (key, str(value)))
            await db.commit()

    async def sync_guild_user_settings(
        self,
        user_id: int,
        from_guild_id: int,
        to_guild_id: int
    ) -> Optional[Dict[str, Any]]:
        """
        あるサーバー (from_guild_id) の個人音声設定を別のサーバー (to_guild_id) に同期・コピーする。
        """
        source = await self.get_guild_user_settings(from_guild_id, user_id)
        if not source:
            source = await self.get_user_settings(user_id)
            if not source:
                return None

        src_speaker = source["speaker_id"]
        if is_clone_speaker_id(src_speaker) and not is_clone_owner(src_speaker, user_id):
            raise ValueError("Cannot sync another user's voice clone speaker")

        updated = await self.update_guild_user_settings(
            guild_id=to_guild_id,
            user_id=user_id,
            speaker_id=source["speaker_id"],
            pitch=source["pitch"],
            speed=source["speed"],
            volume=source.get("volume", 0.8),
            strip_name_brackets=source.get("strip_name_brackets", True)
        )
        logger.info(f"Synced voice settings for user {user_id}: guild {from_guild_id} -> guild {to_guild_id}")
        return updated

    async def get_or_create_user_settings(
        self,
        user_id: int,
        available_speaker_ids: List[str],
        default_pitch: str = "0%",
        default_speed: float = 1.0,
        default_volume: float = 0.8,
        strip_name_brackets: bool = True,
        guild_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        ユーザー設定を取得または初期化。guild_id が指定されている場合はギルド個別設定（他ギルド引き継ぎ付き）を使用。
        """
        if guild_id:
            return await self.get_or_create_guild_user_settings(
                guild_id=guild_id,
                user_id=user_id,
                available_speaker_ids=available_speaker_ids,
                default_pitch=default_pitch,
                default_speed=default_speed,
                default_volume=default_volume,
                default_strip_brackets=strip_name_brackets
            )

        settings = await self.get_user_settings(user_id)
        if settings:
            return settings

        # 初回テキスト発言時: 話者・ピッチ・速度をランダムに自動選定 (Azure & GCP クラウドプール限定)
        cloud_candidates = [
            s for s in available_speaker_ids
            if s in CLOUD_INITIAL_SPEAKER_POOL or s.startswith("g_") or s in ("nanami", "keita", "aoi", "daichi", "mayu", "naoki", "shiori")
        ]
        selection_pool = cloud_candidates if cloud_candidates else CLOUD_INITIAL_SPEAKER_POOL
        chosen_speaker = random.choice(selection_pool)

        pitch_choices = ["-15%", "-10%", "-5%", "0%", "+5%", "+10%", "+15%"]
        chosen_pitch = random.choice(pitch_choices)

        speed_choices = [0.90, 0.95, 1.00, 1.05, 1.10, 1.15, 1.20]
        chosen_speed = random.choice(speed_choices)
        chosen_volume = default_volume

        new_settings = {
            "user_id": user_id,
            "speaker_id": chosen_speaker,
            "pitch": chosen_pitch,
            "speed": chosen_speed,
            "volume": chosen_volume,
            "strip_name_brackets": strip_name_brackets
        }

        strip_int = 1 if strip_name_brackets else 0
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO user_settings (user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (user_id, chosen_speaker, chosen_pitch, chosen_speed, chosen_volume, strip_int)
            )
            await db.commit()

        self._user_settings_cache[(0, user_id)] = (time.time(), dict(new_settings))
        logger.info(f"Auto-assigned random voice '{chosen_speaker}' (pitch: {chosen_pitch}, speed: {chosen_speed}x, volume: {chosen_volume}, strip_brackets={strip_name_brackets}) to user {user_id}")
        return new_settings

    async def update_user_settings(
        self,
        user_id: int,
        speaker_id: str,
        pitch: Optional[str] = None,
        speed: Optional[float] = None,
        volume: Optional[float] = None,
        strip_name_brackets: Optional[bool] = None,
        guild_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        ユーザー設定を更新。guild_id が指定されている場合はギルド個別設定を更新。
        """
        if is_clone_speaker_id(speaker_id) and not is_clone_owner(speaker_id, user_id):
            owner_id = parse_clone_owner_id(speaker_id)
            if not (guild_id and owner_id and await self.check_voice_clone_share_grant(owner_id, guild_id, user_id)):
                raise ValueError("Cannot assign another user's voice clone speaker")
        if guild_id:
            return await self.update_guild_user_settings(
                guild_id=guild_id,
                user_id=user_id,
                speaker_id=speaker_id,
                pitch=pitch,
                speed=speed,
                volume=volume,
                strip_name_brackets=strip_name_brackets
            )

        current = await self.get_user_settings(user_id)
        current_pitch = current["pitch"] if current else "0%"
        current_speed = current["speed"] if current else 1.0
        current_volume = current["volume"] if current else 0.8
        current_strip = current["strip_name_brackets"] if current else True

        new_pitch = pitch if pitch is not None else current_pitch
        new_speed = speed if speed is not None else current_speed
        new_volume = volume if volume is not None else current_volume
        new_strip = strip_name_brackets if strip_name_brackets is not None else current_strip
        strip_int = 1 if new_strip else 0

        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO user_settings (user_id, speaker_id, pitch, speed, volume, strip_name_brackets, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    speaker_id=excluded.speaker_id,
                    pitch=excluded.pitch,
                    speed=excluded.speed,
                    volume=excluded.volume,
                    strip_name_brackets=excluded.strip_name_brackets,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (user_id, speaker_id, new_pitch, new_speed, new_volume, strip_int)
            )
            await db.commit()

        self.invalidate_user_cache(user_id=user_id)
        logger.info(f"Updated voice settings for user {user_id}: speaker={speaker_id}, pitch={new_pitch}, speed={new_speed}, volume={new_volume}, strip_brackets={new_strip}")
        return {
            "user_id": user_id,
            "speaker_id": speaker_id,
            "pitch": new_pitch,
            "speed": new_speed,
            "volume": new_volume,
            "strip_name_brackets": new_strip
        }

    # --- ユーザー個人専用単語辞書 (/userdict) ---

    async def get_user_dictionary_words(self, user_id: int) -> List[Tuple[str, str]]:
        """指定ユーザーの個人専用辞書一覧を取得 (5分間オンメモリキャッシュ付き・単語長降順)"""
        uid = int(user_id or 0)
        if uid <= 0:
            return []
        now = time.time()
        cached = self._user_dict_cache.get(uid)
        if cached is not None and (now - cached[0]) < self._cache_ttl:
            return list(cached[1])
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT word, reading FROM user_dictionary WHERE user_id = ? ORDER BY length(word) DESC, created_at DESC",
                (uid,),
            ) as cur:
                rows = await cur.fetchall()
                words = [(str(r[0]), str(r[1])) for r in rows]
        self._user_dict_cache[uid] = (now, words)
        if len(self._user_dict_cache) > 1024:
            oldest_uid = next(iter(self._user_dict_cache))
            self._user_dict_cache.pop(oldest_uid, None)
        return list(words)

    async def add_user_dictionary_word(self, user_id: int, word: str, reading: str) -> None:
        """指定ユーザーの個人専用辞書に単語を追加・上書き"""
        uid = int(user_id)
        w = word.strip()
        r = reading.strip()
        if uid <= 0 or not w or not r:
            return
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO user_dictionary (user_id, word, reading, created_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id, word) DO UPDATE SET
                    reading = excluded.reading,
                    created_at = CURRENT_TIMESTAMP
                """,
                (uid, w, r),
            )
            await db.commit()
        self._user_dict_cache.pop(uid, None)

    async def delete_user_dictionary_word(self, user_id: int, word: str) -> bool:
        """指定ユーザーの個人専用辞書から単語を削除"""
        uid = int(user_id)
        w = word.strip()
        if uid <= 0 or not w:
            return False
        async with self.get_connection() as db:
            cur = await db.execute(
                "DELETE FROM user_dictionary WHERE user_id = ? AND word = ?",
                (uid, w),
            )
            await db.commit()
            deleted = cur.rowcount > 0
        if deleted:
            self._user_dict_cache.pop(uid, None)
        return deleted

    # --- ギルド別単語辞書 ---

    async def add_dictionary_word(self, guild_id: int, word: str, reading: str) -> None:
        """指定ギルドの単語辞書に追加 (guild_id=0はグローバル共通)"""
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO guild_dictionary (guild_id, word, reading, created_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, word) DO UPDATE SET
                    reading=excluded.reading,
                    created_at=CURRENT_TIMESTAMP
                """,
                (guild_id, word.strip(), reading.strip())
            )
            await db.commit()
        self.invalidate_guild_cache(guild_id)
        logger.info(f"Added dictionary word for guild {guild_id}: '{word}' -> '{reading}'")

    async def add_dictionary_words_batch(self, guild_id: int, items: List[Tuple[str, str]]) -> int:
        """指定ギルドの単語辞書に複数単語を一括追加・更新"""
        if not items:
            return 0
        imported_count = 0
        async with self.get_connection() as db:
            for word, reading in items:
                w = word.strip()
                r = reading.strip()
                if not w or not r:
                    continue
                await db.execute(
                    """
                    INSERT INTO guild_dictionary (guild_id, word, reading, created_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(guild_id, word) DO UPDATE SET
                        reading=excluded.reading,
                        created_at=CURRENT_TIMESTAMP
                    """,
                    (guild_id, w, r)
                )
                imported_count += 1
            await db.commit()
        if imported_count > 0:
            self.invalidate_guild_cache(guild_id)
        logger.info(f"Batch imported {imported_count} dictionary words for guild {guild_id}")
        return imported_count

    async def delete_dictionary_word(self, guild_id: int, word: str) -> bool:
        """指定ギルドの単語辞書から削除 (guild_id != 0 時は当該ギルド登録語のみ削除しグローバル辞書を保護)"""
        async with self.get_connection() as db:
            cursor = await db.execute(
                "DELETE FROM guild_dictionary WHERE guild_id = ? AND word = ?",
                (int(guild_id), word.strip())
            )
            await db.commit()
            deleted = cursor.rowcount > 0
        if deleted:
            self.invalidate_guild_cache(guild_id)
            logger.info(f"Deleted dictionary word '{word}' from guild {guild_id}")
        return deleted

    async def delete_dictionary_words_batch(self, guild_id: int, words: List[str]) -> int:
        """指定ギルドの単語辞書から複数単語を一括削除"""
        clean_words = [w.strip() for w in words if isinstance(w, str) and w.strip()]
        if not clean_words:
            return 0
        deleted_total = 0
        async with self.get_connection() as db:
            # SQLite parameter limit safety (chunk by 500)
            for i in range(0, len(clean_words), 500):
                chunk = clean_words[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"DELETE FROM guild_dictionary WHERE guild_id = ? AND word IN ({placeholders})",
                    [int(guild_id)] + chunk
                )
                deleted_total += max(0, cursor.rowcount)
            await db.commit()
        if deleted_total > 0:
            self.invalidate_guild_cache(guild_id)
            logger.info(f"Batch deleted {deleted_total} dictionary words from guild {guild_id}")
        return deleted_total

    async def update_dictionary_word(self, guild_id: int, old_word: str, new_word: str, new_reading: str) -> bool:
        """指定ギルドの単語辞書エントリを更新"""
        old_w = old_word.strip()
        new_w = new_word.strip()
        new_r = new_reading.strip()
        if not old_w or not new_w or not new_r:
            return False

        async with self.get_connection() as db:
            if old_w == new_w:
                cursor = await db.execute(
                    """
                    UPDATE guild_dictionary
                    SET reading = ?, created_at = CURRENT_TIMESTAMP
                    WHERE guild_id = ? AND word = ?
                    """,
                    (new_r, int(guild_id), old_w)
                )
                await db.commit()
                updated = cursor.rowcount > 0
                if not updated and int(guild_id) != 0:
                    # グローバル語(guild_id=0)を当該ギルド向けにオーバーライド登録
                    await db.execute(
                        """
                        INSERT INTO guild_dictionary (guild_id, word, reading, created_at)
                        VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(guild_id, word) DO UPDATE SET
                            reading = excluded.reading,
                            created_at = CURRENT_TIMESTAMP
                        """,
                        (int(guild_id), new_w, new_r)
                    )
                    await db.commit()
                    updated = True
            else:
                await db.execute(
                    "DELETE FROM guild_dictionary WHERE guild_id = ? AND word = ?",
                    (int(guild_id), old_w)
                )
                await db.execute(
                    """
                    INSERT INTO guild_dictionary (guild_id, word, reading, created_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(guild_id, word) DO UPDATE SET
                        reading = excluded.reading,
                        created_at = CURRENT_TIMESTAMP
                    """,
                    (guild_id, new_w, new_r)
                )
                await db.commit()
                updated = True

        if updated:
            self.invalidate_guild_cache(guild_id)
            logger.info(f"Updated dictionary word for guild {guild_id}: '{old_w}' -> '{new_w}': '{new_r}'")
        return updated

    async def get_dictionary_words(self, guild_id: int = 0) -> List[Tuple[str, str]]:
        """指定ギルド（およびグローバル0）の辞書一覧を取得（文字数降順）"""
        now = time.time()
        if guild_id in self._dict_cache:
            ts, cached = self._dict_cache[guild_id]
            if now - ts < self._cache_ttl:
                return list(cached)

        async with self.get_connection() as db:
            async with db.execute(
                """
                SELECT word, reading FROM guild_dictionary
                WHERE guild_id = ? OR guild_id = 0
                ORDER BY LENGTH(word) DESC, word ASC
                """,
                (guild_id,)
            ) as cursor:
                rows = await cursor.fetchall()
                # 重複した単語はギルド固有のものを優先
                seen = set()
                result = []
                for w, r in rows:
                    if w not in seen:
                        seen.add(w)
                        result.append((w, r))
                self._dict_cache[guild_id] = (now, list(result))
                return result

    async def import_user_names(self, guild_id: int, names: List[str]) -> int:
        """メンバー表示名を単語辞書に一括インポート"""
        imported_count = 0
        async with self.get_connection() as db:
            for name in names:
                clean_name = name.strip()
                if not clean_name:
                    continue
                # 既に登録されているか確認
                async with db.execute(
                    "SELECT 1 FROM guild_dictionary WHERE guild_id = ? AND word = ?",
                    (guild_id, clean_name)
                ) as cur:
                    if await cur.fetchone() is None:
                        await db.execute(
                            """
                            INSERT INTO guild_dictionary (guild_id, word, reading, created_at)
                            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                            """,
                            (guild_id, clean_name, clean_name)
                        )
                        imported_count += 1
            await db.commit()
        if imported_count > 0:
            self.invalidate_guild_cache(guild_id)
        logger.info(f"Imported {imported_count} member display names for guild {guild_id}")
        return imported_count

    async def touch_dictionary_words(self, guild_id: int, words: List[str]) -> None:
        """読み上げに使用された単語の last_used_at を非同期更新 (LRU管理用)"""
        if not words:
            return
        clean_words = [w.strip() for w in words if w.strip()]
        if not clean_words:
            return
        try:
            async with self.get_connection() as db:
                placeholders = ",".join("?" for _ in clean_words)
                query = f"""
                    UPDATE guild_dictionary
                    SET last_used_at = CURRENT_TIMESTAMP
                    WHERE (guild_id = ? OR guild_id = 0) AND word IN ({placeholders})
                """
                await db.execute(query, [guild_id] + clean_words)
                await db.commit()
        except Exception as e:
            logger.debug(f"[Database] touch_dictionary_words error: {e}")

    async def prune_dictionary_lru(self, guild_id: int, max_entries: int = 5000) -> int:
        """ギルド単語辞書の件数が上限を超えた場合、最も古く使われていない単語を自動パージ"""
        async with self.get_connection() as db:
            async with db.execute("SELECT COUNT(*) FROM guild_dictionary WHERE guild_id = ?", (guild_id,)) as cur:
                row = await cur.fetchone()
                count = row[0] if row else 0

            if count <= max_entries:
                return 0

            prune_count = count - max_entries
            cursor = await db.execute(
                """
                DELETE FROM guild_dictionary
                WHERE (guild_id, word) IN (
                    SELECT guild_id, word FROM guild_dictionary
                    WHERE guild_id = ?
                    ORDER BY COALESCE(last_used_at, created_at) ASC
                    LIMIT ?
                )
                """,
                (guild_id, prune_count)
            )
            await db.commit()
            deleted = cursor.rowcount
        if deleted > 0:
            self.invalidate_guild_cache(guild_id)
            logger.info(f"Pruned {deleted} LRU dictionary entries for guild {guild_id} (max: {max_entries})")
        return deleted

    # --- ギルド別 NGワード管理 ---

    async def get_ng_words(self, guild_id: int) -> List[str]:
        """指定ギルドのNGワード一覧を取得（文字数降順）"""
        now = time.time()
        if guild_id in self._ng_words_cache:
            ts, cached = self._ng_words_cache[guild_id]
            if now - ts < self._cache_ttl:
                return list(cached)

        async with self.get_connection() as db:
            async with db.execute(
                """
                SELECT word FROM guild_ng_words
                WHERE guild_id = ?
                ORDER BY LENGTH(word) DESC, word ASC
                """,
                (guild_id,)
            ) as cursor:
                rows = await cursor.fetchall()
                result = [row[0] for row in rows]
                self._ng_words_cache[guild_id] = (now, list(result))
                return result

    async def add_ng_word(self, guild_id: int, word: str) -> None:
        """ギルドにNGワードを追加"""
        w = word.strip()
        if not w:
            return
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO guild_ng_words (guild_id, word, created_at, last_used_at)
                VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, word) DO UPDATE SET last_used_at = CURRENT_TIMESTAMP
                """,
                (guild_id, w)
            )
            await db.commit()
        self.invalidate_guild_cache(guild_id)

    async def delete_ng_word(self, guild_id: int, word: str) -> bool:
        """ギルドからNGワードを削除"""
        w = word.strip()
        if not w:
            return False
        async with self.get_connection() as db:
            cursor = await db.execute(
                "DELETE FROM guild_ng_words WHERE guild_id = ? AND word = ?",
                (guild_id, w)
            )
            await db.commit()
            deleted = cursor.rowcount > 0
        if deleted:
            self.invalidate_guild_cache(guild_id)
        return deleted

    async def delete_ng_words_batch(self, guild_id: int, words: List[str]) -> int:
        """ギルドから複数のNGワードを一括削除"""
        clean_words = [w.strip() for w in words if isinstance(w, str) and w.strip()]
        if not clean_words:
            return 0
        deleted_total = 0
        async with self.get_connection() as db:
            for i in range(0, len(clean_words), 500):
                chunk = clean_words[i:i + 500]
                placeholders = ",".join("?" for _ in chunk)
                cursor = await db.execute(
                    f"DELETE FROM guild_ng_words WHERE guild_id = ? AND word IN ({placeholders})",
                    [guild_id] + chunk
                )
                deleted_total += max(0, cursor.rowcount)
            await db.commit()
        if deleted_total > 0:
            self.invalidate_guild_cache(guild_id)
            logger.info(f"Batch deleted {deleted_total} NG words from guild {guild_id}")
        return deleted_total

    async def touch_ng_words(self, guild_id: int, words: List[str]) -> None:
        """検知されたNGワードの last_used_at を非同期更新 (LRU管理用)"""
        if not words:
            return
        clean_words = [w.strip() for w in words if w.strip()]
        if not clean_words:
            return
        try:
            async with self.get_connection() as db:
                placeholders = ",".join("?" for _ in clean_words)
                query = f"""
                    UPDATE guild_ng_words
                    SET last_used_at = CURRENT_TIMESTAMP
                    WHERE guild_id = ? AND word IN ({placeholders})
                """
                await db.execute(query, [guild_id] + clean_words)
                await db.commit()
        except Exception as e:
            logger.debug(f"[Database] touch_ng_words error: {e}")

    async def import_default_ng_words(self, guild_id: int) -> int:
        """標準NGワードプリセットをギルドに一括インポート"""
        imported_count = 0
        async with self.get_connection() as db:
            for w in DEFAULT_NG_WORDS:
                clean_w = w.strip()
                if not clean_w:
                    continue
                async with db.execute(
                    "SELECT 1 FROM guild_ng_words WHERE guild_id = ? AND word = ?",
                    (guild_id, clean_w)
                ) as cur:
                    if await cur.fetchone() is None:
                        await db.execute(
                            """
                            INSERT INTO guild_ng_words (guild_id, word, created_at, last_used_at)
                            VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                            """,
                            (guild_id, clean_w)
                        )
                        imported_count += 1
            await db.commit()
        if imported_count > 0:
            self.invalidate_guild_cache(guild_id)
        logger.info(f"Imported {imported_count} default NG words for guild {guild_id}")
        return imported_count

    # --- AI学習提案辞書 (自己学習・辞書汚染防止) ---

    async def add_ai_suggestion(
        self,
        guild_id: int,
        word: str,
        suggested_reading: str,
        reason: str = "",
        source: str = "unknown_word"
    ) -> bool:
        """AIが学習した単語提案を登録 (すでに本辞書にある場合は除外)"""
        w = word.strip()
        r = suggested_reading.strip()
        if not w or not r:
            return False

        async with self.get_connection() as db:
            # すでに本辞書にあるか確認
            async with db.execute(
                "SELECT 1 FROM guild_dictionary WHERE (guild_id = ? OR guild_id = 0) AND word = ?",
                (guild_id, w)
            ) as cur:
                if await cur.fetchone() is not None:
                    return False

            cursor = await db.execute(
                """
                INSERT INTO ai_suggested_words (guild_id, word, suggested_reading, reason, source, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, word) DO UPDATE SET
                    suggested_reading = excluded.suggested_reading,
                    reason = excluded.reason,
                    source = excluded.source,
                    updated_at = CURRENT_TIMESTAMP
                WHERE status = 'pending'
                """,
                (guild_id, w, r, reason.strip(), source)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def get_ai_suggestions(self, guild_id: int, status: str = "pending", limit: int = 50) -> List[Dict[str, Any]]:
        """AI提案単語リストを取得"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT id, guild_id, word, suggested_reading, reason, source, status, created_at, updated_at
                FROM ai_suggested_words
                WHERE guild_id = ? AND status = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (guild_id, status, limit)
            ) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def get_ai_suggestion(self, suggestion_id: int) -> Optional[Dict[str, Any]]:
        """指定IDのAI提案単語を取得"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM ai_suggested_words WHERE id = ?",
                (suggestion_id,)
            ) as cur:
                item = await cur.fetchone()
                return dict(item) if item else None

    async def get_ai_suggestion_by_guild_word(self, guild_id: int, word: str) -> Optional[Dict[str, Any]]:
        """ギルドIDと単語からAI提案レコードを取得"""
        w = (word or "").strip()
        if not w:
            return None
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM ai_suggested_words WHERE guild_id = ? AND word = ?",
                (guild_id, w)
            ) as cur:
                item = await cur.fetchone()
                return dict(item) if item else None

    async def approve_ai_suggestion(self, suggestion_id: int, reading: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """AI提案を承認し、本辞書 (guild_dictionary) へ登録 (reading指定時は読みを上書き)"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM ai_suggested_words WHERE id = ?",
                (suggestion_id,)
            ) as cur:
                item = await cur.fetchone()
                if not item:
                    return None
                data = dict(item)

            guild_id = data["guild_id"]
            word = data["word"]
            effective_reading = (reading.strip() if isinstance(reading, str) and reading.strip() else data["suggested_reading"])
            data["suggested_reading"] = effective_reading
            data["status"] = "approved"

            # 本辞書に追加・更新
            await db.execute(
                """
                INSERT INTO guild_dictionary (guild_id, word, reading, created_at, last_used_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id, word) DO UPDATE SET
                    reading = excluded.reading,
                    last_used_at = CURRENT_TIMESTAMP
                """,
                (guild_id, word, effective_reading)
            )
            # ステータスを approved に更新 (編集後の読みも同期)
            await db.execute(
                "UPDATE ai_suggested_words SET suggested_reading = ?, status = 'approved', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (effective_reading, suggestion_id)
            )
            await db.commit()

        self.invalidate_guild_cache(guild_id)
        logger.info(f"Approved AI suggestion #{suggestion_id} for guild {guild_id}: '{word}' -> '{effective_reading}'")
        return data

    async def reject_ai_suggestion(self, suggestion_id: int) -> bool:
        """AI提案を却下 (ステータスを rejected に変更)"""
        async with self.get_connection() as db:
            cursor = await db.execute(
                "UPDATE ai_suggested_words SET status = 'rejected', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (suggestion_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    async def delete_ai_suggestion(self, suggestion_id: int) -> bool:
        """AI提案を物理削除"""
        async with self.get_connection() as db:
            cursor = await db.execute(
                "DELETE FROM ai_suggested_words WHERE id = ?",
                (suggestion_id,)
            )
            await db.commit()
            return cursor.rowcount > 0

    # --- ギルド個別設定 ---

    async def get_guild_settings(self, guild_id: int, default_cfg: Any = None) -> Dict[str, Any]:
        """ギルド設定を取得 (存在しなければデフォルト値で初期化)"""
        now = time.time()
        if guild_id in self._guild_settings_cache:
            ts, cached = self._guild_settings_cache[guild_id]
            if now - ts < self._cache_ttl:
                return dict(cached)

        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM guild_settings WHERE guild_id = ?",
                (guild_id,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    res = dict(row)
                    # auto_join_pairs のデコード
                    pairs_raw = res.get("auto_join_pairs")
                    pairs = []
                    if pairs_raw:
                        try:
                            pairs = json.loads(pairs_raw)
                            if not isinstance(pairs, list):
                                pairs = []
                        except Exception:
                            pairs = []
                    if not pairs:
                        avc = int(res.get("auto_join_vc_id", 0) or 0)
                        atxt = int(res.get("auto_join_text_channel_id", 0) or 0)
                        if avc > 0 and atxt > 0:
                            pairs = [{"vc_id": avc, "text_id": atxt}]
                    res["auto_join_pairs"] = normalize_auto_join_pairs(pairs)

                    # ignore_prefixes のデコード
                    prefixes_raw = res.get("ignore_prefixes")
                    prefixes = None
                    if prefixes_raw is not None:
                        try:
                            parsed = json.loads(prefixes_raw) if isinstance(prefixes_raw, str) else prefixes_raw
                            if isinstance(parsed, list):
                                prefixes = [str(p) for p in parsed if str(p)]
                        except Exception:
                            pass
                    if prefixes is None:
                        def_pref = getattr(default_cfg, "ignore_prefixes", [";", "；"]) if default_cfg else [";", "；"]
                        prefixes = list(def_pref)
                    res["ignore_prefixes"] = prefixes
                    res["skip_words"] = self._decode_skip_words(res.get("skip_words"))
                    res["announce_vc_events"] = int(res.get("announce_vc_events", 0) or 0)
                    res["speculative_timeout_seconds"] = float(res.get("speculative_timeout_seconds", 2.5) or 2.5)
                    res["max_silence_seconds"] = clamp_max_silence(res.get("max_silence_seconds"))
                    res["disaster_volume"] = float(res.get("disaster_volume", 1.0) if res.get("disaster_volume") is not None else 1.0)
                    res["error_contact_user_id"] = int(res.get("error_contact_user_id", 0) or 0)
                    res["tts_translate_enabled"] = int(res.get("tts_translate_enabled", 0) or 0)
                    res["tts_translate_lang"] = normalize_hayamimi_lang(res.get("tts_translate_lang"), default="en")
                    raw_lkr = res.get("local_tts_kanji_reading")
                    res["local_tts_kanji_reading"] = 1 if (raw_lkr is None or int(raw_lkr) != 0) else 0
                    raw_rvc = res.get("require_vc_membership")
                    res["require_vc_membership"] = 1 if (raw_rvc is not None and int(raw_rvc) != 0) else 0
                    res["voice_panning_enabled"] = 1 if res.get("voice_panning_enabled") else 0

                    self._guild_settings_cache[guild_id] = (now, dict(res))
                    return res

        # 未保存の場合はデフォルト設定を作成して返却
        prefix = getattr(default_cfg, "command_prefix", "!") if default_cfg else "!"
        max_len = getattr(default_cfg, "max_text_length", 50) if default_cfg else 50
        dedup_sec = getattr(default_cfg, "dedup_window_seconds", 5.0) if default_cfg else 5.0
        dedup_len = getattr(default_cfg, "dedup_max_length", 10) if default_cfg else 10
        auto_vc = getattr(default_cfg, "auto_join_vc_id", 0) if default_cfg else 0
        auto_text = getattr(default_cfg, "auto_join_text_channel_id", 0) if default_cfg else 0
        def_speaker = getattr(default_cfg, "default_speaker", "nanami") if default_cfg else "nanami"
        def_prefixes = getattr(default_cfg, "ignore_prefixes", [";", "；"]) if default_cfg else [";", "；"]
        def_spec_timeout = float(getattr(default_cfg, "speculative_timeout_seconds", 2.5)) if default_cfg else 2.5

        initial_pairs = (
            [{"vc_id": auto_vc, "text_id": auto_text, "translate_enabled": False, "translate_lang": "en"}]
            if auto_vc > 0 and auto_text > 0 else []
        )

        new_settings = {
            "guild_id": guild_id,
            "command_prefix": prefix,
            "max_text_length": max_len,
            "dedup_window_seconds": dedup_sec,
            "dedup_max_length": dedup_len,
            "auto_join_vc_id": auto_vc,
            "auto_join_text_channel_id": auto_text,
            "auto_join_pairs": initial_pairs,
            "admin_role_id": 0,
            "default_speaker": def_speaker,
            "read_username": 0,
            "announce_vc_events": 0,
            "speculative_timeout_seconds": def_spec_timeout,
            "max_silence_seconds": clamp_max_silence(getattr(default_cfg, "max_silence_default_seconds", None) if default_cfg else None),
            "ignore_prefixes": list(def_prefixes),
            "skip_words": list(DEFAULT_SKIP_WORDS),
            "disaster_alert_enabled": 1,
            "disaster_min_scale": 30,
            "disaster_pref_filter": "",
            "disaster_alert_weather": 1,
            "disaster_volume": 1.0,
            "error_contact_user_id": 0,
            "tts_translate_enabled": 0,
            "tts_translate_lang": "en",
            "local_tts_kanji_reading": 1,
            "require_vc_membership": 0,
            "voice_panning_enabled": 0,
        }

        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT OR IGNORE INTO guild_settings
                (guild_id, command_prefix, max_text_length, dedup_window_seconds, dedup_max_length, auto_join_vc_id, auto_join_text_channel_id, auto_join_pairs, admin_role_id, default_speaker, read_username, announce_vc_events, speculative_timeout_seconds, ignore_prefixes, disaster_alert_enabled, disaster_min_scale, disaster_pref_filter, disaster_alert_weather, disaster_volume, tts_translate_enabled, tts_translate_lang, local_tts_kanji_reading, require_vc_membership)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, 1, 30, '', 1, 1.0, 0, 'en', 1, 0)
                """,
                (guild_id, prefix, max_len, dedup_sec, dedup_len, auto_vc, auto_text, json.dumps(initial_pairs), 0, def_speaker, def_spec_timeout, json.dumps(list(def_prefixes)))
            )
            await db.commit()

        self._guild_settings_cache[guild_id] = (now, dict(new_settings))
        return new_settings

    @staticmethod
    def _decode_skip_words(raw: Any) -> List[str]:
        """未設定 (NULL) や壊れた値は既定値、空リストは「使わない」として扱う"""
        try:
            parsed = json.loads(raw) if raw is not None else None
        except (TypeError, ValueError):
            parsed = None
        return normalize_skip_words(parsed) if isinstance(parsed, list) else list(DEFAULT_SKIP_WORDS)

    async def update_guild_settings(self, guild_id: int, **kwargs) -> Dict[str, Any]:
        """ギルド設定を更新"""
        current = await self.get_guild_settings(guild_id)

        # auto_join_pairs が指定された場合のバリデーション & 下位互換処理
        if "auto_join_pairs" in kwargs:
            valid_pairs = normalize_auto_join_pairs(kwargs["auto_join_pairs"], max_limit=10)
            current["auto_join_pairs"] = valid_pairs
            if valid_pairs:
                current["auto_join_vc_id"] = valid_pairs[0]["vc_id"]
                current["auto_join_text_channel_id"] = valid_pairs[0]["text_id"]
            else:
                current["auto_join_vc_id"] = 0
                current["auto_join_text_channel_id"] = 0
            del kwargs["auto_join_pairs"]

        if "ignore_prefixes" in kwargs:
            raw_prefixes = kwargs["ignore_prefixes"]
            valid_prefixes = []
            if isinstance(raw_prefixes, list):
                for p in raw_prefixes:
                    p_str = str(p).strip()
                    if p_str and p_str not in valid_prefixes:
                        valid_prefixes.append(p_str[:20])
            elif isinstance(raw_prefixes, str):
                parts = [p.strip() for p in re.split(r'[,、\s\n]+', raw_prefixes) if p.strip()]
                for p in parts:
                    if p and p not in valid_prefixes:
                        valid_prefixes.append(p[:20])
            current["ignore_prefixes"] = valid_prefixes[:30]
            del kwargs["ignore_prefixes"]

        if "skip_words" in kwargs:
            current["skip_words"] = normalize_skip_words(kwargs.pop("skip_words"))

        if "max_silence_seconds" in kwargs:
            current["max_silence_seconds"] = clamp_max_silence(kwargs.pop("max_silence_seconds"))

        if "disaster_volume" in kwargs:
            try:
                current["disaster_volume"] = max(0.0, min(float(kwargs["disaster_volume"]), 2.0))
            except (ValueError, TypeError):
                current["disaster_volume"] = 1.0
            del kwargs["disaster_volume"]

        if "tts_translate_enabled" in kwargs:
            current["tts_translate_enabled"] = 1 if kwargs.pop("tts_translate_enabled") else 0

        if "tts_translate_lang" in kwargs:
            current["tts_translate_lang"] = normalize_hayamimi_lang(kwargs.pop("tts_translate_lang"), default="en")

        if "local_tts_kanji_reading" in kwargs:
            current["local_tts_kanji_reading"] = 1 if kwargs.pop("local_tts_kanji_reading") else 0

        if "require_vc_membership" in kwargs:
            current["require_vc_membership"] = 1 if kwargs.pop("require_vc_membership") else 0

        if "voice_panning_enabled" in kwargs:
            current["voice_panning_enabled"] = 1 if kwargs.pop("voice_panning_enabled") else 0

        current.update(kwargs)

        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO guild_settings (
                    guild_id, command_prefix, max_text_length, dedup_window_seconds,
                    dedup_max_length, auto_join_vc_id, auto_join_text_channel_id,
                    auto_join_pairs, admin_role_id, default_speaker, read_username,
                    announce_vc_events, speculative_timeout_seconds, ignore_prefixes,
                    disaster_alert_enabled, disaster_min_scale, disaster_pref_filter,
                    disaster_alert_weather, disaster_volume, error_contact_user_id, max_silence_seconds,
                    tts_translate_enabled, tts_translate_lang, local_tts_kanji_reading, require_vc_membership, skip_words,
                    voice_panning_enabled, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id) DO UPDATE SET
                    command_prefix=excluded.command_prefix,
                    max_text_length=excluded.max_text_length,
                    dedup_window_seconds=excluded.dedup_window_seconds,
                    dedup_max_length=excluded.dedup_max_length,
                    auto_join_vc_id=excluded.auto_join_vc_id,
                    auto_join_text_channel_id=excluded.auto_join_text_channel_id,
                    auto_join_pairs=excluded.auto_join_pairs,
                    admin_role_id=excluded.admin_role_id,
                    default_speaker=excluded.default_speaker,
                    read_username=excluded.read_username,
                    announce_vc_events=excluded.announce_vc_events,
                    speculative_timeout_seconds=excluded.speculative_timeout_seconds,
                    ignore_prefixes=excluded.ignore_prefixes,
                    disaster_alert_enabled=excluded.disaster_alert_enabled,
                    disaster_min_scale=excluded.disaster_min_scale,
                    disaster_pref_filter=excluded.disaster_pref_filter,
                    disaster_alert_weather=excluded.disaster_alert_weather,
                    disaster_volume=excluded.disaster_volume,
                    error_contact_user_id=excluded.error_contact_user_id,
                    max_silence_seconds=excluded.max_silence_seconds,
                    tts_translate_enabled=excluded.tts_translate_enabled,
                    tts_translate_lang=excluded.tts_translate_lang,
                    local_tts_kanji_reading=excluded.local_tts_kanji_reading,
                    require_vc_membership=excluded.require_vc_membership,
                    skip_words=excluded.skip_words,
                    voice_panning_enabled=excluded.voice_panning_enabled,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (
                    guild_id,
                    current.get("command_prefix", "!"),
                    current.get("max_text_length", 50),
                    current.get("dedup_window_seconds", 5.0),
                    current.get("dedup_max_length", 10),
                    current.get("auto_join_vc_id", 0),
                    current.get("auto_join_text_channel_id", 0),
                    json.dumps(current.get("auto_join_pairs", [])),
                    current.get("admin_role_id", 0),
                    current.get("default_speaker", "nanami"),
                    current.get("read_username", 0),
                    1 if current.get("announce_vc_events", 0) else 0,
                    float(current.get("speculative_timeout_seconds", 2.5) or 2.5),
                    json.dumps(current.get("ignore_prefixes", [";", "；"])),
                    1 if current.get("disaster_alert_enabled", 1) else 0,
                    int(current.get("disaster_min_scale", 30)),
                    str(current.get("disaster_pref_filter", "")),
                    1 if current.get("disaster_alert_weather", 1) else 0,
                    float(current.get("disaster_volume", 1.0) if current.get("disaster_volume") is not None else 1.0),
                    int(current.get("error_contact_user_id", 0) or 0),
                    clamp_max_silence(current.get("max_silence_seconds")),
                    1 if current.get("tts_translate_enabled", 0) else 0,
                    normalize_hayamimi_lang(current.get("tts_translate_lang"), default="en"),
                    1 if current.get("local_tts_kanji_reading", 1) else 0,
                    1 if current.get("require_vc_membership", 0) else 0,
                    json.dumps(current.get("skip_words", DEFAULT_SKIP_WORDS), ensure_ascii=False),
                    1 if current.get("voice_panning_enabled", 0) else 0,
                )
            )
            await db.commit()

        self._guild_settings_cache[guild_id] = (time.time(), dict(current))
        logger.info(f"Updated guild settings for guild {guild_id}: {kwargs}")
        return current

    # --- TTS 利用量 & キャッシュ節約トラッキング ---

    async def record_tts_usage(self, provider: str, char_count: int, is_fallback: bool = False) -> None:
        """今月のTTS利用文字数・成功リクエスト数（およびフォールバック救済数）を記録"""
        if self.is_closed:
            return
        month = datetime.now().strftime("%Y-%m")
        fb_inc = 1 if is_fallback else 0
        try:
            async with self.get_connection() as db:
                await db.execute(
                    """
                    INSERT INTO tts_usage (month, provider, characters, requests, failed_requests, fallback_requests)
                    VALUES (?, ?, ?, 1, 0, ?)
                    ON CONFLICT(month, provider) DO UPDATE SET
                        characters = characters + excluded.characters,
                        requests = requests + 1,
                        fallback_requests = COALESCE(fallback_requests, 0) + excluded.fallback_requests
                    """,
                    (month, provider.lower(), char_count, fb_inc)
                )
                await db.commit()
        except RuntimeError as e:
            if "Connection pool is closed" in str(e):
                return
            raise
        except Exception as e:
            if self.is_closed:
                return
            logger.warning(f"Failed to record TTS usage: {e}")

    async def record_tts_failure(self, provider: str) -> None:
        """TTS合成失敗時（フォールバック発生元のプロバイダー）の失敗回数を記録"""
        if self.is_closed or not provider:
            return
        month = datetime.now().strftime("%Y-%m")
        try:
            async with self.get_connection() as db:
                await db.execute(
                    """
                    INSERT INTO tts_usage (month, provider, characters, requests, failed_requests, fallback_requests)
                    VALUES (?, ?, 0, 0, 1, 0)
                    ON CONFLICT(month, provider) DO UPDATE SET
                        failed_requests = COALESCE(failed_requests, 0) + 1
                    """,
                    (month, provider.lower())
                )
                await db.commit()
        except RuntimeError as e:
            if "Connection pool is closed" in str(e):
                return
            raise
        except Exception as e:
            if self.is_closed:
                return
            logger.debug(f"Failed to record TTS failure for {provider}: {e}")

    async def flush_cache_hit_buffers(self) -> None:
        """オンメモリに蓄積されたキャッシュヒット回数・節約文字数を単一トランザクションでSQLiteへ一括反映"""
        if self.is_closed:
            return
        if not self._pending_meta_hits and not self._pending_savings_hits:
            return
        async with self._hit_flush_lock:
            if not self._pending_meta_hits and not self._pending_savings_hits:
                return
            meta_batch = dict(self._pending_meta_hits)
            savings_batch = dict(self._pending_savings_hits)
            self._pending_meta_hits.clear()
            self._pending_savings_hits.clear()
            self._last_hit_flush_ts = time.monotonic()

        for attempt in range(3):
            try:
                async with self.get_connection() as db:
                    if meta_batch:
                        await db.executemany(
                            """
                            UPDATE cache_metadata
                            SET hit_count = hit_count + ?, last_hit_at = CURRENT_TIMESTAMP
                            WHERE cache_key = ?
                            """,
                            [(cnt, ckey) for ckey, cnt in meta_batch.items()],
                        )
                    for (month, is_local), vals in savings_batch.items():
                        chars, hits = vals[0], vals[1]
                        if is_local:
                            await db.execute(
                                """
                                INSERT INTO tts_cache_savings (
                                    month, saved_characters, hits,
                                    saved_cloud_characters, hits_cloud,
                                    saved_local_characters, hits_local
                                )
                                VALUES (?, ?, ?, 0, 0, ?, ?)
                                ON CONFLICT(month) DO UPDATE SET
                                    saved_characters = saved_characters + excluded.saved_characters,
                                    hits = hits + excluded.hits,
                                    saved_local_characters = saved_local_characters + excluded.saved_local_characters,
                                    hits_local = hits_local + excluded.hits_local
                                """,
                                (month, chars, hits, chars, hits),
                            )
                        else:
                            await db.execute(
                                """
                                INSERT INTO tts_cache_savings (
                                    month, saved_characters, hits,
                                    saved_cloud_characters, hits_cloud,
                                    saved_local_characters, hits_local
                                )
                                VALUES (?, ?, ?, ?, ?, 0, 0)
                                ON CONFLICT(month) DO UPDATE SET
                                    saved_characters = saved_characters + excluded.saved_characters,
                                    hits = hits + excluded.hits,
                                    saved_cloud_characters = saved_cloud_characters + excluded.saved_cloud_characters,
                                    hits_cloud = hits_cloud + excluded.hits_cloud
                                """,
                                (month, chars, hits, chars, hits),
                            )
                    await db.commit()
                    return
            except (sqlite3.OperationalError, aiosqlite.OperationalError) as e:
                if "locked" in str(e).lower() and attempt < 2:
                    await asyncio.sleep(0.1 * (2 ** attempt))
                    continue
                logger.debug(f"Batch cache hit flush skipped: {e}")
                return
            except Exception as e:
                if not self.is_closed:
                    logger.debug(f"Batch cache hit flush error: {e}")
                return

    async def record_cache_hit(self, arg: Any, is_local: bool = False) -> None:
        """
        キャッシュヒット記録の統合エントリーポイント (ライトビハインド集約対応):
        - 第1引数が数値 (int): 節約文字数とヒット回数をバッファリング記録 (tts_cache_savings)
        - 第1引数が文字列 (str): キャッシュキーの hit_count をバッファリング記録 (cache_metadata)
        """
        if self.is_closed:
            return
        if isinstance(arg, (int, float)):
            char_count = int(arg)
            if char_count > 0:
                month = datetime.now().strftime("%Y-%m")
                key = (month, bool(is_local))
                cur = self._pending_savings_hits.get(key)
                if cur is None:
                    self._pending_savings_hits[key] = [char_count, 1]
                else:
                    cur[0] += char_count
                    cur[1] += 1
        elif isinstance(arg, str) and arg:
            self._pending_meta_hits[arg] = self._pending_meta_hits.get(arg, 0) + 1

        total_pending = len(self._pending_meta_hits) + sum(v[1] for v in self._pending_savings_hits.values())
        if total_pending >= 24 or (time.monotonic() - self._last_hit_flush_ts) >= 5.0:
            await self.flush_cache_hit_buffers()

    async def record_cache_savings(self, char_count: int, is_local: bool = False) -> None:
        """キャッシュヒット時に節約できた文字数とヒット回数を記録 (クラウド / ローカル分離)"""
        if char_count <= 0 or self.is_closed:
            return
        month = datetime.now().strftime("%Y-%m")
        try:
            async with self.get_connection() as db:
                if is_local:
                    await db.execute(
                        """
                        INSERT INTO tts_cache_savings (
                            month, saved_characters, hits,
                            saved_cloud_characters, hits_cloud,
                            saved_local_characters, hits_local
                        )
                        VALUES (?, ?, 1, 0, 0, ?, 1)
                        ON CONFLICT(month) DO UPDATE SET
                            saved_characters = saved_characters + excluded.saved_characters,
                            hits = hits + 1,
                            saved_local_characters = saved_local_characters + excluded.saved_local_characters,
                            hits_local = hits_local + 1
                        """,
                        (month, char_count, char_count)
                    )
                else:
                    await db.execute(
                        """
                        INSERT INTO tts_cache_savings (
                            month, saved_characters, hits,
                            saved_cloud_characters, hits_cloud,
                            saved_local_characters, hits_local
                        )
                        VALUES (?, ?, 1, ?, 1, 0, 0)
                        ON CONFLICT(month) DO UPDATE SET
                            saved_characters = saved_characters + excluded.saved_characters,
                            hits = hits + 1,
                            saved_cloud_characters = saved_cloud_characters + excluded.saved_cloud_characters,
                            hits_cloud = hits_cloud + 1
                        """,
                        (month, char_count, char_count)
                    )
                await db.commit()
        except RuntimeError as e:
            if "Connection pool is closed" in str(e):
                return
            raise
        except Exception as e:
            if self.is_closed:
                return
            logger.warning(f"Failed to record cache savings: {e}")

    async def get_monthly_tts_usage(self, month: Optional[str] = None) -> Dict[str, Any]:
        """指定月 (デフォルト当月) のプロバイダー別利用状況およびキャッシュ節約統計 (Cloud / Local) を取得"""
        if self._pending_meta_hits or self._pending_savings_hits:
            await self.flush_cache_hit_buffers()
        if not month:
            month = datetime.now().strftime("%Y-%m")

        usage = {
            "month": month,
            "azure": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 500000},
            "google": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 1000000},
            "edge": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 0},
            "voicevox": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 0},  # 完全無料・無制限
            "sharevox": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 0},
            "coeiroink": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 0},
            "openjtalk": {"characters": 0, "requests": 0, "failed_requests": 0, "fallback_requests": 0, "limit": 0},
            "savings": {
                "saved_characters": 0,
                "hits": 0,
                "hit_rate_percent": 0.0,
                "cloud": {
                    "saved_characters": 0,
                    "hits": 0,
                    "hit_rate_percent": 0.0
                },
                "local": {
                    "saved_characters": 0,
                    "hits": 0,
                    "hit_rate_percent": 0.0
                }
            }
        }

        async with self.get_connection() as db:
            async with db.execute(
                "SELECT provider, characters, requests, COALESCE(failed_requests, 0), COALESCE(fallback_requests, 0) FROM tts_usage WHERE month = ?",
                (month,)
            ) as cursor:
                rows = await cursor.fetchall()
                for prov, chars, reqs, fails, fallbacks in rows:
                    p = prov.lower()
                    if p in usage:
                        usage[p]["characters"] = chars or 0
                        usage[p]["requests"] = reqs or 0
                        usage[p]["failed_requests"] = fails or 0
                        usage[p]["fallback_requests"] = fallbacks or 0

            async with db.execute(
                """
                SELECT saved_characters, hits, saved_cloud_characters, hits_cloud, saved_local_characters, hits_local
                FROM tts_cache_savings WHERE month = ?
                """,
                (month,)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    saved_chars, hits, c_saved, c_hits, l_saved, l_hits = row
                    usage["savings"]["saved_characters"] = saved_chars or 0
                    usage["savings"]["hits"] = hits or 0
                    usage["savings"]["cloud"]["saved_characters"] = c_saved or 0
                    usage["savings"]["cloud"]["hits"] = c_hits or 0
                    usage["savings"]["local"]["saved_characters"] = l_saved or 0
                    usage["savings"]["local"]["hits"] = l_hits or 0

        # クラウド試行数 (Azure + Google + Edge + Cloud Hits)
        cloud_reqs = usage["azure"]["requests"] + usage["google"]["requests"] + usage["edge"]["requests"]
        cloud_hits = usage["savings"]["cloud"]["hits"]
        cloud_total = cloud_reqs + cloud_hits
        if cloud_total > 0:
            usage["savings"]["cloud"]["hit_rate_percent"] = round((cloud_hits / cloud_total) * 100, 1)

        # ローカル試行数 (VOICEVOX + SHAREVOX + COEIROINK + OpenJTalk + Local Hits)
        local_reqs = (
            usage["voicevox"]["requests"]
            + usage["sharevox"]["requests"]
            + usage["coeiroink"]["requests"]
            + usage["openjtalk"]["requests"]
        )
        local_hits = usage["savings"]["local"]["hits"]
        local_total = local_reqs + local_hits
        if local_total > 0:
            usage["savings"]["local"]["hit_rate_percent"] = round((local_hits / local_total) * 100, 1)

        # 全体試行数
        total_reqs = cloud_reqs + local_reqs
        total_hits = usage["savings"]["hits"]
        total_all = total_reqs + total_hits
        if total_all > 0:
            usage["savings"]["hit_rate_percent"] = round((total_hits / total_all) * 100, 1)

        return usage

    async def get_provider_monthly_characters(self, provider: str, month: Optional[str] = None) -> int:
        """指定プロバイダーの当月消費文字数を高速取得 (無料枠ガード用)"""
        if not month:
            month = datetime.now().strftime("%Y-%m")
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT characters FROM tts_usage WHERE month = ? AND provider = ?",
                (month, provider.lower())
            ) as cursor:
                row = await cursor.fetchone()
                return int(row[0]) if row else 0

    # --- 接続中VCセッション管理 (再起動時復旧用・マルチBot対応) ---

    async def save_active_vc(
        self,
        guild_id: int,
        voice_channel_id: int,
        text_channel_id: int,
        bot_index: int = 1
    ) -> None:
        """接続中のVCセッションを保存 (同一VCへの別号機レコードは自動パージして重複を完全防止)"""
        async with self.get_connection() as db:
            # 同一ギルド・同一VCに他号機のセッションが残っていれば即座に削除 (物理的二重化を遮断)
            await db.execute(
                "DELETE FROM active_vc_sessions WHERE guild_id = ? AND voice_channel_id = ? AND bot_index != ?",
                (guild_id, voice_channel_id, bot_index)
            )
            await db.execute(
                """
                INSERT OR REPLACE INTO active_vc_sessions (guild_id, bot_index, voice_channel_id, text_channel_id, connected_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                """,
                (guild_id, bot_index, voice_channel_id, text_channel_id)
            )
            await db.commit()
        logger.debug(f"Saved active VC session for guild {guild_id} (bot #{bot_index}): VC={voice_channel_id}, Text={text_channel_id}")

    async def remove_active_vc(self, guild_id: int, bot_index: Optional[int] = None) -> None:
        """VC切断時にセッション情報を削除 (bot_index指定時はその号機のみ、未指定時はギルド全体)"""
        async with self.get_connection() as db:
            if bot_index is not None:
                await db.execute("DELETE FROM active_vc_sessions WHERE guild_id = ? AND bot_index = ?", (guild_id, bot_index))
            else:
                await db.execute("DELETE FROM active_vc_sessions WHERE guild_id = ?", (guild_id,))
            await db.commit()
        logger.debug(f"Removed active VC session for guild {guild_id} (bot #{bot_index if bot_index else 'all'})")

    async def get_all_active_vcs(self) -> List[Dict[str, int]]:
        """再起動時に復旧すべき全接続中VCセッションを取得 (同一VCの重複を自動修復)"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT guild_id, bot_index, voice_channel_id, text_channel_id FROM active_vc_sessions") as cur:
                rows = await cur.fetchall()

            # 同一 (guild_id, voice_channel_id) に対する重複レコードを自己修復
            unique_sessions: Dict[Tuple[int, int], Dict[str, int]] = {}
            duplicates_to_delete: List[Tuple[int, int]] = []
            for r in rows:
                d = dict(r)
                key = (d["guild_id"], d["voice_channel_id"])
                if key not in unique_sessions:
                    unique_sessions[key] = d
                else:
                    # 最小の号機番号を優先して残す
                    if d["bot_index"] < unique_sessions[key]["bot_index"]:
                        duplicates_to_delete.append((unique_sessions[key]["guild_id"], unique_sessions[key]["bot_index"]))
                        unique_sessions[key] = d
                    else:
                        duplicates_to_delete.append((d["guild_id"], d["bot_index"]))

            if duplicates_to_delete:
                for g_id, b_idx in duplicates_to_delete:
                    await db.execute("DELETE FROM active_vc_sessions WHERE guild_id = ? AND bot_index = ?", (g_id, b_idx))
                await db.commit()
                logger.warning(f"Self-healed {len(duplicates_to_delete)} duplicate active VC session(s) from database.")

            return list(unique_sessions.values())

    # --- キャッシュメタデータ管理 (エクスプローラー & スマートパーツ可視化) ---

    async def record_cache_saved(
        self,
        cache_key: str,
        provider: str,
        text: str,
        speaker_id: Optional[str] = None,
        speaker_name: Optional[str] = None,
        is_chunk: bool = False,
        duration: float = 0.0,
        size_bytes: int = 0
    ) -> None:
        """新規作成または更新された音声キャッシュのメタデータを記録（ロック競合時は最大3回リトライ）"""
        if self.is_closed:
            return
        for attempt in range(3):
            try:
                async with self.get_connection() as db:
                    await db.execute(
                        """
                        INSERT INTO cache_metadata (
                            cache_key, provider, text, speaker_id, speaker_name, is_chunk, duration, size_bytes, hit_count, created_at, last_hit_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                        ON CONFLICT(cache_key) DO UPDATE SET
                            provider=excluded.provider,
                            text=excluded.text,
                            speaker_id=excluded.speaker_id,
                            speaker_name=excluded.speaker_name,
                            is_chunk=excluded.is_chunk,
                            duration=excluded.duration,
                            size_bytes=excluded.size_bytes,
                            last_hit_at=CURRENT_TIMESTAMP
                        """,
                        (
                            cache_key,
                            provider.lower(),
                            text.strip(),
                            speaker_id or "",
                            speaker_name or "",
                            1 if is_chunk else 0,
                            round(duration, 2),
                            size_bytes
                        )
                    )
                    await db.commit()
                    return
            except (sqlite3.OperationalError, aiosqlite.OperationalError) as e:
                if "locked" in str(e).lower() and attempt < 2:
                    await asyncio.sleep(0.1 * (2 ** attempt) + random.uniform(0.01, 0.05))
                    continue
                if self.is_closed or "Connection pool is closed" in str(e):
                    return
                logger.warning(f"Failed to record cache metadata for {cache_key} due to DB lock: {e}")
                return
            except Exception as e:
                if self.is_closed or "Connection pool is closed" in str(e):
                    return
                logger.warning(f"Failed to record cache metadata for {cache_key}: {e}")
                return

    async def record_cache_metadata_hit(self, cache_key: str) -> None:
        """キャッシュヒット時に再利用回数 (hit_count) と最終ヒット日時を集約バッファ経由で更新"""
        await self.record_cache_hit(cache_key)

    async def get_cache_metadata(self, cache_key: str) -> Optional[Dict[str, Any]]:
        """特定のキャッシュファイルのメタデータを取得"""
        if cache_key in self._pending_meta_hits:
            await self.flush_cache_hit_buffers()
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT cache_key, provider, text, speaker_id, speaker_name, is_chunk, duration, size_bytes, hit_count, created_at, last_hit_at FROM cache_metadata WHERE cache_key = ?",
                (cache_key,)
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_cache_metadata(
        self,
        target: str = "cloud",
        search: str = "",
        sort_by: str = "mtime",
        sort_order: str = "desc",
        page: int = 1,
        per_page: int = 30
    ) -> Dict[str, Any]:
        """
        キャッシュエクスプローラー用: 検索・ソート・ページネーション付きでメタデータ一覧を取得。
        target: 'cloud' (azure/google/edge等) または 'local' (voicevox/sharevox/coeiroink/openjtalk等)
        """
        # ターゲット条件
        if target == "local":
            target_filter = "provider IN ('voicevox', 'sharevox', 'coeiroink', 'openjtalk') OR provider LIKE 'vv_%'"
        else:
            target_filter = "provider NOT IN ('voicevox', 'sharevox', 'coeiroink', 'openjtalk') AND provider NOT LIKE 'vv_%'"

        # 検索条件
        where_clauses = [f"({target_filter})"]
        params = []

        if search:
            s = f"%{search.strip()}%"
            where_clauses.append("(text LIKE ? OR speaker_name LIKE ? OR cache_key LIKE ?)")
            params.extend([s, s, s])

        where_sql = " AND ".join(where_clauses)

        # ソート条件
        sort_order_sql = "ASC" if sort_order.lower() == "asc" else "DESC"
        if sort_by == "hits":
            order_sql = f"hit_count {sort_order_sql}, last_hit_at DESC"
        elif sort_by == "size":
            order_sql = f"size_bytes {sort_order_sql}"
        elif sort_by == "duration":
            order_sql = f"duration {sort_order_sql}"
        elif sort_by == "text":
            order_sql = f"text {sort_order_sql}"
        else:  # mtime / created_at
            order_sql = f"created_at {sort_order_sql}"

        offset = max(0, (page - 1) * per_page)
        if self._pending_meta_hits:
            await self.flush_cache_hit_buffers()

        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row

            # 1. 総件数取得
            count_query = f"SELECT COUNT(*) FROM cache_metadata WHERE {where_sql}"
            async with db.execute(count_query, params) as cur:
                total_count = (await cur.fetchone())[0]

            # 2. 一覧取得
            list_query = f"""
                SELECT cache_key, provider, text, speaker_id, speaker_name, is_chunk, duration, size_bytes, hit_count, created_at, last_hit_at
                FROM cache_metadata
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
            """
            async with db.execute(list_query, params + [per_page, offset]) as cur:
                rows = await cur.fetchall()

            total_pages = (total_count + per_page - 1) // per_page if total_count > 0 else 1

            return {
                "items": [dict(r) for r in rows],
                "total": total_count,
                "total_pages": total_pages,
                "page": page,
                "per_page": per_page,
                "target": target
            }

    async def delete_cache_metadata(self, cache_key: str) -> bool:
        """単一のキャッシュメタデータを削除"""
        async with self.get_connection() as db:
            cur = await db.execute("DELETE FROM cache_metadata WHERE cache_key = ?", (cache_key,))
            await db.commit()
            return cur.rowcount > 0

    async def delete_cache_metadata_batch(self, cache_keys: List[str]) -> int:
        """複数のキャッシュメタデータを一括削除"""
        if not cache_keys:
            return 0
        async with self.get_connection() as db:
            placeholders = ",".join(["?"] * len(cache_keys))
            cur = await db.execute(f"DELETE FROM cache_metadata WHERE cache_key IN ({placeholders})", cache_keys)
            await db.commit()
            return cur.rowcount

    async def purge_cache_metadata(self, target: str = "all") -> int:
        """キャッシュメタデータを一括パージ (all / cloud / local)"""
        async with self.get_connection() as db:
            if target == "local":
                cur = await db.execute("DELETE FROM cache_metadata WHERE provider IN ('voicevox', 'sharevox', 'coeiroink', 'openjtalk') OR provider LIKE 'vv_%'")
            elif target == "cloud":
                cur = await db.execute("DELETE FROM cache_metadata WHERE provider NOT IN ('voicevox', 'sharevox', 'coeiroink', 'openjtalk') AND provider NOT LIKE 'vv_%'")
            else:
                cur = await db.execute("DELETE FROM cache_metadata")
            await db.commit()
            return cur.rowcount

    async def find_cache_keys_by_word(self, word: str) -> List[Tuple[str, str]]:
        """特定の単語を含むキャッシュメタデータ (cache_key, provider) を検索"""
        if not word or not word.strip():
            return []
        pattern = f"%{word.strip()}%"
        async with self.get_connection() as db:
            cur = await db.execute(
                "SELECT cache_key, provider FROM cache_metadata WHERE text LIKE ?",
                (pattern,)
            )
            rows = await cur.fetchall()
            return [(r[0], r[1]) for r in rows]

    async def get_all_cache_keys_with_provider(self) -> List[Tuple[str, str]]:
        """全キャッシュメタデータの (cache_key, provider) 一覧を取得"""
        async with self.get_connection() as db:
            cur = await db.execute("SELECT cache_key, provider FROM cache_metadata")
            rows = await cur.fetchall()
            return [(r[0], r[1]) for r in rows]

    # --- システムメトリクス永続化 ---

    async def record_metric(self, entry: Dict[str, Any]) -> None:
        """メトリクススナップショットをDBに永続化 (24時間以上前は自動クリーンアップ)"""
        ts = int(entry.get("timestamp") or time.time())
        t_str = entry.get("time", "")
        cpu = float(entry.get("host", {}).get("cpu_percent", 0.0))
        mem = float(entry.get("host", {}).get("mem_percent", 0.0))
        data_json = json.dumps(entry, ensure_ascii=False)

        try:
            async with self.get_connection() as db:
                await db.execute(
                    """
                    INSERT INTO metrics_history (timestamp, time_str, cpu_percent, mem_percent, data_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (ts, t_str, cpu, mem, data_json)
                )
                # 30回に1回のみ古いメトリクスをクリーンアップ（高頻度走査を削減）
                self._metric_delete_counter += 1
                if self._metric_delete_counter >= 30:
                    cutoff = ts - 86400
                    await db.execute("DELETE FROM metrics_history WHERE timestamp < ?", (cutoff,))
                    self._metric_delete_counter = 0
                await db.commit()
        except (RuntimeError, Exception) as e:
            # シャットダウン時のプールクローズ等は無視
            if "pool is closed" in str(e).lower() or "closed" in str(e).lower():
                return
            logger.debug(f"Failed to record metric (shutting down?): {e}")

    async def get_recent_metrics(self, limit: int = 60) -> List[Dict[str, Any]]:
        """直近のメトリクス履歴を復元用として取得（時系列昇順）"""
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                SELECT data_json FROM metrics_history
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (limit,)
            )
            rows = await cur.fetchall()
            results = []
            for r in reversed(rows):
                try:
                    results.append(json.loads(r[0]))
                except Exception:
                    pass
            return results

    # --- Graceful Shutdown 再生キュー保全 ---

    async def save_pending_queue(self, guild_id: int, bot_index: int, items_json: List[str]) -> None:
        """シャットダウン時にギルドの残キューアイテムをDBに退避 (executemany で高速バッチ保存)"""
        if not items_json:
            return
        async with self.get_connection() as db:
            # 既存の残キューがあれば削除
            await db.execute(
                "DELETE FROM pending_playback_queue WHERE guild_id = ? AND bot_index = ?",
                (guild_id, bot_index)
            )
            params = [(guild_id, bot_index, idx, it_json) for idx, it_json in enumerate(items_json)]
            await db.executemany(
                """
                INSERT INTO pending_playback_queue (guild_id, bot_index, item_order, item_json)
                VALUES (?, ?, ?, ?)
                """,
                params
            )
            await db.commit()

    async def restore_and_clear_pending_queue(self, guild_id: int, bot_index: int = 1) -> List[str]:
        """ギルドの退避された残キューアイテムを復元し、DBから削除"""
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                SELECT item_json FROM pending_playback_queue
                WHERE guild_id = ? AND bot_index = ?
                ORDER BY item_order ASC
                """,
                (guild_id, bot_index)
            )
            rows = await cur.fetchall()
            if rows:
                await db.execute(
                    "DELETE FROM pending_playback_queue WHERE guild_id = ? AND bot_index = ?",
                    (guild_id, bot_index)
                )
                await db.commit()
            return [r[0] for r in rows]

    async def save_playback_latency(self, record_dict: Dict[str, Any]) -> None:
        """レイテンシ計測レコードをDBに保存 (直近200件保持)"""
        try:
            raw_json = json.dumps(record_dict, ensure_ascii=False)
            async with self.get_connection() as db:
                await db.execute(
                    "INSERT INTO playback_latency_history (record_json) VALUES (?)",
                    (raw_json,)
                )
                # 20回に1回のみ200件超過分をクリーンアップ（毎回サブクエリDELETEを削減）
                self._latency_delete_counter += 1
                if self._latency_delete_counter >= 20:
                    await db.execute("""
                        DELETE FROM playback_latency_history
                        WHERE id NOT IN (
                            SELECT id FROM playback_latency_history ORDER BY id DESC LIMIT 200
                        )
                    """)
                    self._latency_delete_counter = 0
                await db.commit()
        except Exception as e:
            logger.debug(f"Failed to save playback latency to DB: {e}")

    async def get_recent_playback_latencies(self, limit: int = 60) -> List[Dict[str, Any]]:
        """直近のレイテンシ計測レコードを取得 (Bot起動時の復元用)"""
        try:
            async with self.get_connection() as db:
                async with db.execute(
                    "SELECT record_json FROM playback_latency_history ORDER BY id DESC LIMIT ?",
                    (limit,)
                ) as cursor:
                    rows = await cursor.fetchall()
                    records = []
                    for row in reversed(rows):
                        try:
                            records.append(json.loads(row[0]))
                        except Exception:
                            continue
                    return records
        except Exception as e:
            logger.debug(f"Failed to load playback latencies from DB: {e}")
            return []

    async def save_latency_incident(self, incident: Dict[str, Any]) -> None:
        """状態悪化インシデントを保存 (最大1000件 / 30日保持)"""
        try:
            async with self.get_connection() as db:
                await db.execute(
                    "INSERT INTO latency_incidents (guild_id, incident_types, root_causes, incident_json) VALUES (?, ?, ?, ?)",
                    (
                        int(incident.get("guild_id") or 0),
                        ",".join(incident.get("incident_types", [])),
                        ",".join(incident.get("root_causes", [])),
                        json.dumps(incident, ensure_ascii=False, default=str),
                    )
                )
                self._incident_delete_counter = getattr(self, "_incident_delete_counter", 0) + 1
                if self._incident_delete_counter >= 50:
                    await db.execute("DELETE FROM latency_incidents WHERE created_at < datetime('now', '-30 days')")
                    await db.execute("""
                        DELETE FROM latency_incidents
                        WHERE id NOT IN (SELECT id FROM latency_incidents ORDER BY id DESC LIMIT 1000)
                    """)
                    self._incident_delete_counter = 0
                await db.commit()
        except Exception as e:
            logger.warning(f"Failed to save latency incident to DB: {e}")

    async def get_latency_incidents(self, limit: int = 50, exclude_queue_wait: bool = True) -> List[Dict[str, Any]]:
        """直近の状態悪化インシデントを新しい順で取得 (連投順番待ち F_QUEUE_WAIT はデフォルト除外)"""
        try:
            lim = max(1, min(int(limit), 500))
            fetch_limit = lim * 3 if exclude_queue_wait else lim
            async with self.get_connection() as db:
                if exclude_queue_wait:
                    query = """
                        SELECT id, incident_types, root_causes, incident_json
                        FROM latency_incidents
                        WHERE incident_types != 'F_QUEUE_WAIT'
                        ORDER BY id DESC LIMIT ?
                    """
                else:
                    query = """
                        SELECT id, incident_types, root_causes, incident_json
                        FROM latency_incidents
                        ORDER BY id DESC LIMIT ?
                    """
                async with db.execute(query, (fetch_limit,)) as cursor:
                    rows = await cursor.fetchall()
            result = []
            for row in rows:
                try:
                    item = json.loads(row[3])
                    item["id"] = row[0]
                    types = item.get("incident_types", [])
                    causes = item.get("root_causes", [])
                    if exclude_queue_wait:
                        # 純粋なキュー滞留（連投順番待ち・正常動作）は除外
                        if types == ["F_QUEUE_WAIT"] or (len(types) == 1 and types[0] == "F_QUEUE_WAIT" and "QUEUE_CONGESTION" in causes):
                            continue
                    result.append(item)
                    if len(result) >= lim:
                        break
                except Exception:
                    continue
            return result
        except Exception as e:
            logger.warning(f"Failed to load latency incidents from DB: {e}")
            return []

    # --- D-2: キャッシュ統計・TTS利用サマリー集計 ---

    async def get_cache_stats_summary(self) -> Dict[str, Any]:
        """キャッシュ統計（プロバイダー別ファイル数・サイズ・ヒット数、トップ単語、TTS利用量）を集計"""
        if self._pending_meta_hits or self._pending_savings_hits:
            await self.flush_cache_hit_buffers()
        async with self.get_connection() as db:
            # プロバイダー別キャッシュ集計
            cur = await db.execute("""
                SELECT provider, COUNT(*), SUM(size_bytes), SUM(hit_count)
                FROM cache_metadata
                GROUP BY provider
            """)
            provider_stats: Dict[str, Dict[str, Any]] = {}
            total_files = 0
            total_bytes = 0
            total_hits = 0
            for row in await cur.fetchall():
                p, count, size, hits = row[0], row[1] or 0, row[2] or 0, row[3] or 0
                provider_stats[p] = {
                    "files": count,
                    "bytes": size,
                    "hits": hits
                }
                total_files += count
                total_bytes += size
                total_hits += hits

            # トップヒット単語 TOP 10
            cur = await db.execute("""
                SELECT text, provider, hit_count, size_bytes
                FROM cache_metadata
                ORDER BY hit_count DESC
                LIMIT 10
            """)
            top_words = [
                {"text": r[0], "provider": r[1], "hits": r[2], "bytes": r[3]}
                for r in await cur.fetchall()
            ]

            # 今月のTTS利用量
            cur = await db.execute("""
                SELECT provider, characters, requests, COALESCE(failed_requests, 0), COALESCE(fallback_requests, 0)
                FROM tts_usage
                WHERE month = strftime('%Y-%m', 'now', 'localtime')
            """)
            monthly_usage = {
                r[0]: {
                    "characters": r[1] or 0,
                    "requests": r[2] or 0,
                    "failed_requests": r[3] or 0,
                    "fallback_requests": r[4] or 0,
                }
                for r in await cur.fetchall()
            }

            return {
                "total_files": total_files,
                "total_bytes": total_bytes,
                "total_hits": total_hits,
                "by_provider": provider_stats,
                "top_cached_phrases": top_words,
                "monthly_tts_usage": monthly_usage
            }

    async def get_frequent_phrases_for_prewarm(
        self,
        days: int = 3,
        min_hits: int = 3,
        max_length: int = 15,
        limit: int = 30
    ) -> Dict[str, Any]:
        """
        投機的キャッシュ事前生成（プレウォーム）向けの頻出フレーズ候補をハイブリッド抽出
        - alltime: 歴代定番TOP (直近 days 日以内に利用実績があり、全期間累計ヒット数TOP limit件)
        - recent: 直近トレンドTOP (直近 days 日間に作成・利用され、hit_count >= min_hits のホットワード TOP limit件)
        - combined: 上記2枠を重複なくマージした事前生成対象リスト (最大 limit*2 件)
        """
        async with self.get_connection() as db:
            # 1. 🏆 歴代定番枠: 直近 days 日以内に参照または作成され、全期間ヒット数が多い上位 limit 件
            query_alltime = """
                SELECT text, SUM(hit_count) as total_hits, MAX(last_hit_at) as latest_hit
                FROM cache_metadata
                WHERE (last_hit_at >= datetime('now', '-' || ? || ' days') OR created_at >= datetime('now', '-' || ? || ' days'))
                  AND hit_count >= ?
                  AND length(text) <= ?
                  AND length(text) >= 1
                  AND text NOT LIKE 'sample_%'
                  AND text NOT LIKE '%[ピー]%'
                  AND text NOT LIKE '%、'
                  AND text NOT LIKE '%,%'
                  AND trim(text) != ''
                GROUP BY text
                ORDER BY total_hits DESC
                LIMIT ?
            """
            cur_all = await db.execute(query_alltime, (days, days, min_hits, max_length, limit * 2))
            rows_all = await cur_all.fetchall()

            alltime_list: List[Dict[str, Any]] = []
            seen_texts = set()

            for r in rows_all:
                text = r[0]
                if not text or text in seen_texts:
                    continue
                sub_chars = _RE_STRIP_NON_CONTENT.sub('', text)
                if not sub_chars:
                    continue
                if _RE_HAS_CONTENT.search(text):
                    seen_texts.add(text)
                    alltime_list.append({
                        "text": text,
                        "total_hits": r[1] or 0,
                        "latest_hit": r[2] or "",
                        "category": "alltime"
                    })
                    if len(alltime_list) >= limit:
                        break

            # 2. 🔥 直近トレンド枠: 直近 days 日間に新規作成され、hit_count >= min_hits のホットワード上位 limit 件
            query_recent = """
                SELECT text, SUM(hit_count) as recent_hits, MAX(last_hit_at) as latest_hit, MAX(created_at) as recent_created
                FROM cache_metadata
                WHERE created_at >= datetime('now', '-' || ? || ' days')
                  AND hit_count >= ?
                  AND length(text) <= ?
                  AND length(text) >= 1
                  AND text NOT LIKE 'sample_%'
                  AND text NOT LIKE '%[ピー]%'
                  AND text NOT LIKE '%、'
                  AND text NOT LIKE '%,%'
                  AND trim(text) != ''
                GROUP BY text
                ORDER BY recent_hits DESC, recent_created DESC
                LIMIT ?
            """
            cur_rec = await db.execute(query_recent, (days, min_hits, max_length, limit * 2))
            rows_rec = await cur_rec.fetchall()

            recent_list: List[Dict[str, Any]] = []
            for r in rows_rec:
                text = r[0]
                if not text:
                    continue
                sub_chars = _RE_STRIP_NON_CONTENT.sub('', text)
                if not sub_chars:
                    continue
                if _RE_HAS_CONTENT.search(text):
                    recent_list.append({
                        "text": text,
                        "total_hits": r[1] or 0,
                        "latest_hit": r[2] or "",
                        "category": "recent"
                    })
                    if len(recent_list) >= limit:
                        break

            # 3. 🎯 結合リスト (combined): 歴代定番枠 + 直近トレンド枠 (重複排除、最大 limit*2 件)
            combined_list: List[Dict[str, Any]] = list(alltime_list)
            combined_texts = {item["text"] for item in alltime_list}

            for item in recent_list:
                if item["text"] not in combined_texts:
                    combined_texts.add(item["text"])
                    combined_list.append(item)

            return {
                "alltime": alltime_list,
                "recent": recent_list,
                "combined": combined_list
            }

    async def get_configured_speakers(self) -> List[str]:
        """
        現在ユーザー（グローバル設定）またはサーバー別設定（guild_user_settings）で
        実際に利用設定されている音声モデル（speaker_id）の一覧を取得。
        クラウド（Azure, Google）・ローカル（VOICEVOX, COEIROINK, SHAREVOX）を問わず集約。
        """
        async with self.get_connection() as db:
            query = """
                SELECT speaker_id, COUNT(*) as user_count
                FROM (
                    SELECT speaker_id FROM user_settings WHERE speaker_id IS NOT NULL AND trim(speaker_id) != '' AND lower(trim(speaker_id)) NOT LIKE 'clone:%'
                    UNION ALL
                    SELECT speaker_id FROM guild_user_settings WHERE speaker_id IS NOT NULL AND trim(speaker_id) != '' AND lower(trim(speaker_id)) NOT LIKE 'clone:%'
                )
                GROUP BY speaker_id
                ORDER BY user_count DESC, speaker_id ASC
            """
            cur = await db.execute(query)
            rows = await cur.fetchall()
            return [str(r[0]).strip() for r in rows if r[0] and str(r[0]).strip()]

    async def maintenance(self) -> Dict[str, Any]:
        """
        SQLite WAL ファイルの完全チェックポイント、古い失効レコードのパージ & クエリオプティマイザ統計更新
        """
        result: Dict[str, Any] = {"checkpoint": None, "optimized": False, "purged": {}}
        try:
            await self.flush_cache_hit_buffers()
            async with self.get_connection() as db:
                # 30日以上前に失効済みのセットアップトークン・個人トークンおよび1日以上前の孤児待機キューを掃除
                cur_st = await db.execute(
                    "DELETE FROM node_setup_tokens WHERE revoked_at IS NOT NULL AND revoked_at < datetime('now', '-30 days')"
                )
                cur_vt = await db.execute(
                    "DELETE FROM volunteer_tokens WHERE revoked_at IS NOT NULL AND revoked_at < datetime('now', '-30 days')"
                )
                cur_pq = await db.execute(
                    "DELETE FROM pending_playback_queue WHERE saved_at < datetime('now', '-1 day')"
                )
                await db.commit()
                result["purged"] = {
                    "revoked_setup_tokens": cur_st.rowcount,
                    "revoked_volunteer_tokens": cur_vt.rowcount,
                    "stale_pending_queue": cur_pq.rowcount,
                }
                cur = await db.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                row = await cur.fetchone()
                if row:
                    result["checkpoint"] = {"busy": row[0], "log": row[1], "checkpointed": row[2]}
                await db.execute("PRAGMA optimize;")
                result["optimized"] = True
                logger.info(f"SQLite maintenance completed: checkpoint={result['checkpoint']} purged={result['purged']}")
        except Exception as e:
            logger.warning(f"Error during SQLite maintenance: {e}")
        return result

    # --- システム認証情報 & 動的Botトークン管理 ---

    async def get_credential(self, key: str, default: str = "", decrypt: bool = True) -> str:
        """システム設定・認証情報値を取得 (is_secret の値は自動復号)"""
        async with self.get_connection() as db:
            async with db.execute("SELECT value FROM system_credentials WHERE key = ?", (key,)) as cur:
                row = await cur.fetchone()
                if not row:
                    return default
                val = str(row[0])
                return decrypt_credential(val) if decrypt else val

    # --- ワーカー別設定 ---

    async def get_all_worker_settings(self) -> Dict[str, Dict[str, Any]]:
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT node_key, idle_policy, idle_minutes, updated_by, updated_at, owner_name, owner_user_id, engine_states FROM worker_settings"
            ) as cur:
                result = {r["node_key"]: dict(r) for r in await cur.fetchall()}
        for st in result.values():
            try:
                states = json.loads(st["engine_states"] or "{}")
            except ValueError:
                states = {}
            st["engine_states"] = states if isinstance(states, dict) else {}
        return result

    async def set_worker_engine_state(self, node_key: str, engine: str, state: str, updated_by: int) -> Dict[str, str]:
        """ワーカーのエンジン 1 つの状態 (enabled / paused / removed) を保存し、保存後の全状態を返す"""
        path = f"$.{engine}"
        current = "CASE WHEN json_valid(engine_states) THEN engine_states ELSE '{}' END"
        change, args = (f"json_remove({current}, ?)", (path,)) if state == "enabled" else (f"json_set({current}, ?, ?)", (path, state))
        async with self.get_connection() as db:
            await db.execute("INSERT OR IGNORE INTO worker_settings (node_key) VALUES (?)", (node_key,))
            await db.execute(
                f"UPDATE worker_settings SET engine_states = {change}, updated_by = ?, updated_at = CURRENT_TIMESTAMP WHERE node_key = ?",
                (*args, int(updated_by), node_key),
            )
            await db.commit()
            async with db.execute("SELECT engine_states FROM worker_settings WHERE node_key = ?", (node_key,)) as cur:
                states = json.loads((await cur.fetchone())[0])
        return states

    async def upsert_worker_settings(
        self,
        node_key: str,
        idle_policy: str,
        idle_minutes: int,
        updated_by: int,
        owner_name: Optional[str] = None,
        owner_user_id: Optional[int] = None
    ) -> None:
        async with self.get_connection() as db:
            vals = [node_key, idle_policy, int(idle_minutes), int(updated_by)]
            cols = ["node_key", "idle_policy", "idle_minutes", "updated_by"]
            if owner_name is not None:
                cols.append("owner_name")
                vals.append(str(owner_name)[:100])
            if owner_user_id is not None:
                cols.append("owner_user_id")
                vals.append(int(owner_user_id))

            placeholders = ", ".join(["?"] * len(vals))
            col_names = ", ".join(cols)
            set_clauses = ["idle_policy=excluded.idle_policy", "idle_minutes=excluded.idle_minutes", "updated_by=excluded.updated_by", "updated_at=CURRENT_TIMESTAMP"]
            if owner_name is not None:
                set_clauses.append("owner_name=excluded.owner_name")
            if owner_user_id is not None:
                set_clauses.append("owner_user_id=excluded.owner_user_id")

            sql = f"""
                INSERT INTO worker_settings ({col_names})
                VALUES ({placeholders})
                ON CONFLICT(node_key) DO UPDATE SET {", ".join(set_clauses)}
            """
            await db.execute(sql, tuple(vals))
            await db.commit()

    async def update_worker_owner(self, node_key: str, owner_name: str, updated_by: int, owner_user_id: int = 0) -> None:
        """ワーカーの所有者名およびDiscordユーザーID (WebUI表示用) を更新"""
        async with self.get_connection() as db:
            await db.execute("""
                INSERT INTO worker_settings (node_key, updated_by, owner_name, owner_user_id)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(node_key) DO UPDATE SET owner_name=excluded.owner_name,
                    owner_user_id=excluded.owner_user_id,
                    updated_by=excluded.updated_by, updated_at=CURRENT_TIMESTAMP
            """, (node_key, int(updated_by), str(owner_name)[:100], int(owner_user_id)))
            await db.commit()

    async def get_volunteer_device_owner(self, node_id: str) -> Optional[int]:
        async with self.get_connection() as db:
            async with db.execute("SELECT discord_user_id FROM volunteer_devices WHERE node_id = ?", (node_id,)) as cur:
                row = await cur.fetchone()
                return int(row[0]) if row else None

    # --- ボランティアワーカーの個人トークン & 端末 ---

    @staticmethod
    def _hash_volunteer_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def create_volunteer_token(self, discord_user_id: int, owner_name: str, label: str = "") -> Tuple[str, str]:
        """個人トークンを発行 (戻り値: token_id, token)。トークン本体は返却時のみで DB には保存しない"""
        token = VOLUNTEER_TOKEN_PREFIX + secrets.token_hex(16)
        token_id = uuid.uuid4().hex[:12]
        async with self.get_connection() as db:
            await db.execute(
                "INSERT INTO volunteer_tokens (token_id, token_hash, discord_user_id, owner_name, label) VALUES (?, ?, ?, ?, ?)",
                (token_id, self._hash_volunteer_token(token), int(discord_user_id), str(owner_name)[:100], str(label)[:60])
            )
            await db.commit()
        return token_id, token

    async def resolve_volunteer_token(self, token: str) -> Optional[Dict[str, Any]]:
        """有効な個人トークンなら所有者情報を返す (最終利用日時を更新)。無効・失効は None"""
        if not token or not token.startswith(VOLUNTEER_TOKEN_PREFIX):
            return None
        token_hash = self._hash_volunteer_token(token)
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT token_id, discord_user_id, owner_name, label FROM volunteer_tokens WHERE token_hash = ? AND revoked_at IS NULL",
                (token_hash,)
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return None
            await db.execute("UPDATE volunteer_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE token_id = ?", (row["token_id"],))
            await db.commit()
            return dict(row)

    async def list_volunteer_tokens(self, discord_user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """個人トークン一覧 (discord_user_id 指定時は本人分のみ)。ハッシュは返さない"""
        sql = "SELECT token_id, discord_user_id, owner_name, label, created_at, last_used_at, revoked_at FROM volunteer_tokens"
        args: Tuple[Any, ...] = ()
        if discord_user_id is not None:
            sql += " WHERE discord_user_id = ?"
            args = (int(discord_user_id),)
        sql += " ORDER BY created_at DESC"
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, args) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def revoke_volunteer_token(self, token_id: str, discord_user_id: Optional[int] = None) -> bool:
        """個人トークンを失効 (discord_user_id 指定時は本人のトークンのみ)"""
        sql = "UPDATE volunteer_tokens SET revoked_at = CURRENT_TIMESTAMP WHERE token_id = ? AND revoked_at IS NULL"
        args: Tuple[Any, ...] = (token_id,)
        if discord_user_id is not None:
            sql += " AND discord_user_id = ?"
            args = (token_id, int(discord_user_id))
        async with self.get_connection() as db:
            cur = await db.execute(sql, args)
            await db.commit()
            return (cur.rowcount or 0) > 0

    async def upsert_volunteer_device(self, node_id: str, token_id: str, discord_user_id: int, owner_name: str, device_name: str) -> None:
        async with self.get_connection() as db:
            await db.execute("""
                INSERT INTO volunteer_devices (node_id, token_id, discord_user_id, owner_name, device_name)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET token_id=excluded.token_id, owner_name=excluded.owner_name,
                    device_name=excluded.device_name, last_seen=CURRENT_TIMESTAMP
            """, (node_id, token_id, int(discord_user_id), str(owner_name)[:100], str(device_name)[:100]))
            await db.commit()

    # --- 外部 Webhook (受け付けた文を指定 VC で読み上げ) ---

    _WEBHOOK_COLUMNS = "webhook_id, guild_id, voice_channel_id, name, speaker_id, created_by, created_at, last_used_at"

    @staticmethod
    def _new_webhook_token() -> Tuple[str, str]:
        token = WEBHOOK_TOKEN_PREFIX + secrets.token_urlsafe(32)
        return token, hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def create_guild_webhook(
        self, guild_id: int, voice_channel_id: int, name: str, speaker_id: str, created_by: int
    ) -> Tuple[Dict[str, Any], str]:
        """Webhook を発行 (戻り値: webhook 情報, トークン)。トークン本体は返却時のみで DB には保存しない"""
        webhook_id = secrets.token_hex(8)
        token, token_hash = self._new_webhook_token()
        async with self.get_connection() as db:
            await db.execute(
                "INSERT INTO guild_webhooks (webhook_id, token_hash, guild_id, voice_channel_id, name, speaker_id, created_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (webhook_id, token_hash, int(guild_id), int(voice_channel_id), str(name)[:50], str(speaker_id or "")[:100], int(created_by)),
            )
            await db.commit()
        hook = await self.get_guild_webhook(webhook_id)
        return hook or {"webhook_id": webhook_id}, token

    async def get_guild_webhook(self, webhook_id: str) -> Optional[Dict[str, Any]]:
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT {self._WEBHOOK_COLUMNS} FROM guild_webhooks WHERE webhook_id = ?", (str(webhook_id),)
            ) as cur:
                row = await cur.fetchone()
        return dict(row) if row else None

    async def list_guild_webhooks(self, guild_id: int) -> List[Dict[str, Any]]:
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT {self._WEBHOOK_COLUMNS} FROM guild_webhooks WHERE guild_id = ? ORDER BY created_at ASC",
                (int(guild_id),),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def update_guild_webhook(
        self, webhook_id: str, guild_id: int, voice_channel_id: int, name: str, speaker_id: str
    ) -> bool:
        async with self.get_connection() as db:
            cur = await db.execute(
                "UPDATE guild_webhooks SET voice_channel_id = ?, name = ?, speaker_id = ? WHERE webhook_id = ? AND guild_id = ?",
                (int(voice_channel_id), str(name)[:50], str(speaker_id or "")[:100], str(webhook_id), int(guild_id)),
            )
            await db.commit()
            return (cur.rowcount or 0) > 0

    async def delete_guild_webhook(self, webhook_id: str, guild_id: int) -> bool:
        async with self.get_connection() as db:
            cur = await db.execute(
                "DELETE FROM guild_webhooks WHERE webhook_id = ? AND guild_id = ?", (str(webhook_id), int(guild_id))
            )
            await db.commit()
            return (cur.rowcount or 0) > 0

    async def rotate_guild_webhook_token(self, webhook_id: str, guild_id: int) -> Optional[str]:
        """トークンを再発行 (旧トークンは即時無効)。対象が無ければ None"""
        token, token_hash = self._new_webhook_token()
        async with self.get_connection() as db:
            cur = await db.execute(
                "UPDATE guild_webhooks SET token_hash = ? WHERE webhook_id = ? AND guild_id = ?",
                (token_hash, str(webhook_id), int(guild_id)),
            )
            await db.commit()
            return token if (cur.rowcount or 0) > 0 else None

    async def verify_guild_webhook(self, webhook_id: str, token: str) -> Optional[Dict[str, Any]]:
        """webhook_id とトークンが一致すれば Webhook 情報を返す (最終利用日時を更新)。不一致は None"""
        if not webhook_id or not token or not token.startswith(WEBHOOK_TOKEN_PREFIX):
            return None
        presented = hashlib.sha256(token.encode("utf-8")).hexdigest()
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"SELECT token_hash, {self._WEBHOOK_COLUMNS} FROM guild_webhooks WHERE webhook_id = ?", (str(webhook_id),)
            ) as cur:
                row = await cur.fetchone()
            if not row or not secrets.compare_digest(row["token_hash"], presented):
                return None
            await db.execute("UPDATE guild_webhooks SET last_used_at = CURRENT_TIMESTAMP WHERE webhook_id = ?", (str(webhook_id),))
            await db.commit()
        hook = dict(row)
        hook.pop("token_hash", None)
        return hook

    # --- ノードセットアップ用トークン (クラスタWorker / Standby Slave 所有者安全紐づけ) ---

    @staticmethod
    def _hash_setup_token(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    async def create_node_setup_token(
        self,
        discord_user_id: int,
        owner_name: str,
        token_type: str = "worker",
        label: str = ""
    ) -> Tuple[str, str]:
        """ノードセットアップ用トークンを新規発行 (token_id, token)"""
        prefix = STANDBY_HA_TOKEN_PREFIX if token_type == "standby" else CLUSTER_WORKER_TOKEN_PREFIX
        token = prefix + secrets.token_urlsafe(24)
        token_id = uuid.uuid4().hex[:12]
        token_hash = self._hash_setup_token(token)

        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO node_setup_tokens
                (token_id, token_secret, token_hash, discord_user_id, owner_name, token_type, label)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (token_id, token, token_hash, int(discord_user_id), str(owner_name)[:100], str(token_type), str(label)[:60])
            )
            await db.commit()
        return token_id, token

    async def get_or_create_node_setup_token(
        self,
        discord_user_id: int,
        owner_name: str,
        token_type: str = "worker"
    ) -> str:
        """有効なノードセットアップ用トークンを取得、無ければ新規生成してトークン文字列を返す"""
        token_type = "standby" if token_type == "standby" else "worker"
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT token_secret FROM node_setup_tokens
                WHERE discord_user_id = ? AND token_type = ? AND revoked_at IS NULL
                ORDER BY created_at DESC LIMIT 1
                """,
                (int(discord_user_id), token_type)
            ) as cur:
                row = await cur.fetchone()
                if row and row["token_secret"]:
                    return str(row["token_secret"])

        _, new_token = await self.create_node_setup_token(discord_user_id, owner_name, token_type=token_type)
        return new_token

    async def resolve_node_setup_token(
        self,
        token: str,
        token_type: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """トークンを検証し、有効であれば発行者のDiscordユーザー情報・所有者情報を返す (最終利用日時を更新)"""
        if not token:
            return None
        token_hash = self._hash_setup_token(token)
        sql = "SELECT token_id, discord_user_id, owner_name, token_type, label FROM node_setup_tokens WHERE token_hash = ? AND revoked_at IS NULL"
        args: List[Any] = [token_hash]
        if token_type:
            sql += " AND token_type = ?"
            args.append(token_type)

        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, tuple(args)) as cur:
                row = await cur.fetchone()
            if not row:
                return None
            await db.execute("UPDATE node_setup_tokens SET last_used_at = CURRENT_TIMESTAMP WHERE token_id = ?", (row["token_id"],))
            await db.commit()
            return dict(row)

    async def revoke_node_setup_tokens(
        self,
        discord_user_id: int,
        token_type: Optional[str] = None
    ) -> int:
        """指定ユーザーのセットアップトークンを失効"""
        sql = "UPDATE node_setup_tokens SET revoked_at = CURRENT_TIMESTAMP WHERE discord_user_id = ? AND revoked_at IS NULL"
        args: List[Any] = [int(discord_user_id)]
        if token_type:
            sql += " AND token_type = ?"
            args.append(token_type)

        async with self.get_connection() as db:
            cur = await db.execute(sql, tuple(args))
            await db.commit()
            return cur.rowcount or 0

    async def list_volunteer_devices(self, discord_user_id: Optional[int] = None) -> List[Dict[str, Any]]:
        sql = "SELECT node_id, token_id, discord_user_id, owner_name, device_name, first_seen, last_seen FROM volunteer_devices"
        args: Tuple[Any, ...] = ()
        if discord_user_id is not None:
            sql += " WHERE discord_user_id = ?"
            args = (int(discord_user_id),)
        sql += " ORDER BY last_seen DESC"
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, args) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def set_credential(self, key: str, value: str, is_secret: bool = False) -> None:
        """システム設定・認証情報値を保存・更新 (is_secret=True の場合は AES-256-GCM で暗号化)"""
        val_to_store = encrypt_credential(str(value)) if (is_secret and value) else str(value)
        async with self.get_connection() as db:
            await db.execute("""
                INSERT INTO system_credentials (key, value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP
            """, (key, val_to_store))
            await db.commit()

    async def get_all_credentials(self, decrypt: bool = True) -> Dict[str, str]:
        """全システム認証情報・キー設定を取得"""
        async with self.get_connection() as db:
            async with db.execute("SELECT key, value FROM system_credentials") as cur:
                rows = await cur.fetchall()
                if not decrypt:
                    return {r[0]: r[1] for r in rows}
                return {r[0]: decrypt_credential(r[1]) for r in rows}

    async def get_bot_tokens(self) -> List[Dict[str, Any]]:
        """登録済みの全Botトークン一覧を取得 (1〜10号機昇順、トークンは自動復号)"""
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM bot_tokens ORDER BY bot_index ASC") as cur:
                rows = await cur.fetchall()
                results = []
                for r in rows:
                    item = dict(r)
                    if "token" in item:
                        item["token"] = decrypt_credential(str(item["token"]))
                    results.append(item)
                return results

    async def save_bot_token(self, bot_index: int, token: str, label: str = "", is_enabled: bool = True) -> None:
        """Botトークンを保存・更新 (1〜10号機、トークンは AES-256-GCM 暗号化して永続化)"""
        if not (1 <= bot_index <= 10):
            raise ValueError("bot_index must be between 1 and 10")
        enc_token = encrypt_credential(str(token).strip())
        async with self.get_connection() as db:
            await db.execute("""
                INSERT INTO bot_tokens (bot_index, token, label, is_enabled, updated_at)
                VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(bot_index) DO UPDATE SET
                    token=excluded.token,
                    label=excluded.label,
                    is_enabled=excluded.is_enabled,
                    updated_at=CURRENT_TIMESTAMP
            """, (bot_index, enc_token, label, 1 if is_enabled else 0))
            await db.commit()

    async def load_and_seed_system_credentials(self, config_obj: Any = None) -> Dict[str, str]:
        """
        システム設定・認証情報の双方向自動同期:
        1. 環境変数 (.env) に値があり、DB に未登録の場合は DB へ暗号化保存 (Master側の初回自動シード)
        2. 環境変数が空で、DB に登録済みの場合は DB から復号して config / os.environ へ自動反映 (Slave側のゼロ設定ロード)
        """
        mapping = {
            "discord_client_id": "DISCORD_CLIENT_ID",
            "discord_client_secret": "DISCORD_CLIENT_SECRET",
            "discord_redirect_uri": "DISCORD_REDIRECT_URI",
            "cloudflare_tunnel_token": "CLOUDFLARE_TUNNEL_TOKEN",
            "admin_password": "ADMIN_PASSWORD",
            "web_session_secret": "WEB_SESSION_SECRET",
            "gemini_api_key": "GEMINI_API_KEY",
            "gemini_model": "GEMINI_MODEL",
            "azure_speech_key": "AZURE_SPEECH_KEY",
            "azure_speech_region": "AZURE_SPEECH_REGION",
            "google_api_key": "GOOGLE_API_KEY",
            "worker_shared_secret": "WORKER_SHARED_SECRET",
            "error_contact_user_id": "DISCORD_OWNER_USER_ID",
            "hayamimi_ws_url": "HAYAMIMI_WS_URL",
            "hayamimi_model": "HAYAMIMI_MODEL",
            "hayamimi_trans_langs": "HAYAMIMI_TRANS_LANGS",
            "hayamimi_gemini_key": "HAYAMIMI_GEMINI_KEY",
            "hayamimi_token": "HAYAMIMI_TOKEN",
            "hayamimi_buffer_seconds": "HAYAMIMI_BUFFER_SECONDS",
            "hayamimi_max_speakers": "HAYAMIMI_MAX_SPEAKERS",
        }
        loaded = {}
        for db_key, env_var in mapping.items():
            env_val = os.getenv(env_var, "").strip()
            db_val = await self.get_credential(db_key, default="", decrypt=True)

            if env_val and not db_val:
                # Master側: .env から DB へ自動暗号化シード
                await self.set_credential(db_key, env_val, is_secret=True)
                loaded[db_key] = env_val
                logger.info(f"🔐 [Credentials] Automatically seeded '{db_key}' from .env into encrypted database.")
            elif db_val and not env_val:
                # Slave側: 暗号化DBから復号して os.environ および config に自動展開
                os.environ[env_var] = db_val
                if config_obj and hasattr(config_obj, db_key):
                    setattr(config_obj, db_key, db_val)
                loaded[db_key] = db_val
                logger.info(f"✨ [Zero-Config] Loaded '{db_key}' dynamically from encrypted database into memory.")
            elif db_val:
                loaded[db_key] = db_val
                if config_obj and hasattr(config_obj, db_key) and not getattr(config_obj, db_key, None):
                    setattr(config_obj, db_key, db_val)

        # 既存の平文 bot_tokens の暗号化マイグレーション (at-rest セキュリティ強化)
        try:
            async with self.get_connection() as db:
                async with db.execute("SELECT bot_index, token FROM bot_tokens") as cur:
                    b_rows = await cur.fetchall()
                for b_idx, tok in b_rows:
                    tok_str = str(tok).strip()
                    if tok_str and not tok_str.startswith("enc:v1:"):
                        enc_tok = encrypt_credential(tok_str)
                        await db.execute(
                            "UPDATE bot_tokens SET token = ?, updated_at = CURRENT_TIMESTAMP WHERE bot_index = ?",
                            (enc_tok, b_idx)
                        )
                        logger.info(f"🔐 [Credentials] Migrated legacy plaintext token for Bot #{b_idx} to encrypted.")
                await db.commit()
        except Exception as e:
            logger.debug(f"bot_tokens encryption migration exception: {e}")

        # 既存の平文機密 system_credentials (azure_speech_key 等) の暗号化マイグレーション
        secret_keys = {
            "azure_speech_key", "google_credentials_json", "google_api_key",
            "worker_shared_secret", "admin_password", "web_session_secret",
            "gemini_api_key", "cloudflare_tunnel_token", "discord_client_secret",
            "hayamimi_gemini_key", "hayamimi_token"
        }
        try:
            async with self.get_connection() as db:
                async with db.execute("SELECT key, value FROM system_credentials") as cur:
                    c_rows = await cur.fetchall()
                for k, v in c_rows:
                    k_str, v_str = str(k), str(v).strip()
                    if k_str in secret_keys and v_str and not v_str.startswith("enc:v1:"):
                        enc_v = encrypt_credential(v_str)
                        await db.execute(
                            "UPDATE system_credentials SET value = ?, updated_at = CURRENT_TIMESTAMP WHERE key = ?",
                            (enc_v, k_str)
                        )
                        logger.info(f"🔐 [Credentials] Migrated legacy plaintext credential '{k_str}' to encrypted.")
                await db.commit()
        except Exception as e:
            logger.debug(f"system_credentials encryption migration exception: {e}")

        return loaded

    async def delete_bot_token(self, bot_index: int) -> bool:
        """Botトークンを削除"""
        async with self.get_connection() as db:
            cur = await db.execute("DELETE FROM bot_tokens WHERE bot_index = ?", (bot_index,))
            await db.commit()
            return cur.rowcount > 0

    async def toggle_bot_token(self, bot_index: int, is_enabled: bool) -> bool:
        """Botトークンの有効/無効を切り替え"""
        async with self.get_connection() as db:
            cur = await db.execute("UPDATE bot_tokens SET is_enabled = ?, updated_at = CURRENT_TIMESTAMP WHERE bot_index = ?", (1 if is_enabled else 0, bot_index))
            await db.commit()
            return cur.rowcount > 0

    async def get_pinned_coeiroink_speaker_ids(self, limit: int = 4, active_days: int = 30) -> List[str]:
        """
        常駐・ピン留め対象とするCOEIROINK話者IDリストをアクティブユーザー順に取得 (案B: 最大4モデル)
        
        直近 active_days 日間にアクティブ（発言/キャッシュ更新/設定更新）なユーザー数を最優先し、
        設定者数、最終アクティブ日時の降順でソートして上位 limit 件を返す。
        """
        query = """
            WITH user_ci_speakers AS (
                SELECT u.user_id, u.speaker_id, COALESCE(gmc.updated_at, u.updated_at) AS last_active
                FROM (
                    SELECT user_id, speaker_id, updated_at FROM guild_user_settings WHERE speaker_id LIKE 'ci_%'
                    UNION
                    SELECT user_id, speaker_id, updated_at FROM user_settings WHERE speaker_id LIKE 'ci_%'
                ) u
                LEFT JOIN (
                    SELECT user_id, MAX(updated_at) AS updated_at FROM guild_member_cache GROUP BY user_id
                ) gmc ON u.user_id = gmc.user_id
            )
            SELECT speaker_id
            FROM user_ci_speakers
            GROUP BY speaker_id
            ORDER BY 
                COUNT(DISTINCT CASE WHEN last_active >= datetime('now', '-' || ? || ' days') THEN user_id END) DESC,
                COUNT(DISTINCT user_id) DESC,
                MAX(last_active) DESC
            LIMIT ?;
        """
        async with self.get_connection() as db:
            async with db.execute(query, (int(active_days), int(limit))) as cur:
                rows = await cur.fetchall()
                return [r[0] for r in rows if r[0]]

    # --- Modal サーバーレス GPU ワーカー管理 ---

    _MODAL_ALLOWED_UPDATE_FIELDS = frozenset({
        "label",
        "owner_name",
        "is_admin_worker",
        "token_id_enc",
        "token_secret_enc",
        "token_id_masked",
        "proxy_token_id",
        "proxy_key_enc",
        "proxy_secret_enc",
        "workspace_name",
        "app_name",
        "volume_name",
        "endpoint_url",
        "engines_json",
        "coeiroink_sync_mode",
        "synced_models_json",
        "gpu_type",
        "scaledown_seconds",
        "max_containers",
        "routing_mode",
        "monthly_budget_usd",
        "auto_resume_monthly",
        "allow_background",
        "exclusive_guild_id",
        "enabled",
        "status",
        "last_error",
        "last_deploy_log",
        "deployed_template_version",
        "status_before_job",
        "deployed_models_json",
        "last_deployed_at",
    })

    @staticmethod
    def mask_modal_token_id(token_id: str) -> str:
        """Modal Token ID をマスク表現へ変換 (例: ak-8o****G4iF)"""
        raw = str(token_id or "").strip()
        if len(raw) <= 8:
            return "****"
        return f"{raw[:5]}****{raw[-4:]}"

    @staticmethod
    def _current_modal_year_month() -> str:
        from datetime import timezone
        return datetime.now(timezone.utc).strftime("%Y-%m")

    @classmethod
    def _deserialize_modal_worker_row(cls, row_dict: Dict[str, Any], include_secrets: bool = False) -> Dict[str, Any]:
        """modal_workers の行辞書を整形 (include_secrets=False では平文・暗号文ともに一切含めない)"""
        try:
            engines = json.loads(row_dict.get("engines_json") or '["voicevox","coeiroink"]')
            if not isinstance(engines, list):
                engines = ["voicevox", "coeiroink"]
        except Exception:
            engines = ["voicevox", "coeiroink"]
        try:
            synced_models = json.loads(row_dict.get("synced_models_json") or "[]")
            if not isinstance(synced_models, list):
                synced_models = []
        except Exception:
            synced_models = []
        try:
            deployed_models = json.loads(row_dict.get("deployed_models_json") or "null")
        except Exception:
            deployed_models = None

        out: Dict[str, Any] = {
            "worker_id": str(row_dict.get("worker_id") or ""),
            "discord_user_id": int(row_dict.get("discord_user_id") or 0),
            "owner_name": str(row_dict.get("owner_name") or ""),
            "label": str(row_dict.get("label") or ""),
            "is_admin_worker": bool(row_dict.get("is_admin_worker")),
            "token_id_masked": str(row_dict.get("token_id_masked") or ""),
            "has_proxy_token": bool(row_dict.get("proxy_token_id") and row_dict.get("proxy_key_enc") and row_dict.get("proxy_secret_enc")),
            "workspace_name": str(row_dict.get("workspace_name") or ""),
            "app_name": str(row_dict.get("app_name") or ""),
            "volume_name": str(row_dict.get("volume_name") or ""),
            "endpoint_url": str(row_dict.get("endpoint_url") or ""),
            "engines": [str(e).lower() for e in engines],
            "coeiroink_sync_mode": str(row_dict.get("coeiroink_sync_mode") or "all"),
            "synced_models": [str(m) for m in synced_models],
            "deployed_models": [str(m) for m in deployed_models] if isinstance(deployed_models, list) else None,
            "gpu_type": str(row_dict.get("gpu_type") or "T4"),
            "scaledown_seconds": int(row_dict.get("scaledown_seconds") or 90),
            "max_containers": int(row_dict.get("max_containers") or 1),
            "routing_mode": str(row_dict.get("routing_mode") or "burst_only"),
            "monthly_budget_usd": float(row_dict.get("monthly_budget_usd") or 28.0),
            "auto_resume_monthly": bool(row_dict.get("auto_resume_monthly", 1)),
            "allow_background": bool(row_dict.get("allow_background") or 0),
            "app_kind": str(row_dict.get("app_kind") or "tts"),
            "exclusive_guild_id": str(row_dict["exclusive_guild_id"]) if row_dict.get("exclusive_guild_id") else None,
            "enabled": bool(row_dict.get("enabled", 1)),
            "status": str(row_dict.get("status") or "registered"),
            "status_before_job": str(row_dict.get("status_before_job") or ""),
            "last_error": str(row_dict.get("last_error") or ""),
            "last_deploy_log": str(row_dict.get("last_deploy_log") or ""),
            "deployed_template_version": str(row_dict.get("deployed_template_version") or ""),
            "last_deployed_at": row_dict.get("last_deployed_at"),
            "created_at": row_dict.get("created_at"),
            "updated_at": row_dict.get("updated_at"),
            "est_gpu_seconds": float(row_dict.get("est_gpu_seconds") or 0.0),
            "est_cost_usd": float(row_dict.get("est_cost_usd") or 0.0),
            "api_metered_cost_usd": float(row_dict["api_metered_cost_usd"]) if row_dict.get("api_metered_cost_usd") is not None else None,
            "api_billed_cost_usd": float(row_dict["api_billed_cost_usd"]) if row_dict.get("api_billed_cost_usd") is not None else None,
            "api_credits_usd": float(row_dict["api_credits_usd"]) if row_dict.get("api_credits_usd") is not None else None,
            "api_synced_at": row_dict.get("api_synced_at"),
            "est_delta_since_sync_usd": float(row_dict.get("est_delta_since_sync_usd") or 0.0),
            "effective_cost_usd": (
                float(row_dict["api_metered_cost_usd"]) + float(row_dict.get("est_delta_since_sync_usd") or 0.0)
                if row_dict.get("api_metered_cost_usd") is not None
                else float(row_dict.get("est_cost_usd") or 0.0)
            ),
            "billing_source": "api_hybrid" if row_dict.get("api_metered_cost_usd") is not None else "estimated",
            "request_count": int(row_dict.get("request_count") or 0),
            "synth_ms_total": float(row_dict.get("synth_ms_total") or 0.0),
            "usage_budget_paused": bool(row_dict.get("usage_budget_paused") or 0),
            "usage_year_month": str(row_dict.get("usage_year_month") or cls._current_modal_year_month()),
        }
        if include_secrets:
            out["proxy_token_id"] = str(row_dict.get("proxy_token_id") or "")
            out["token_id"] = decrypt_credential(str(row_dict.get("token_id_enc") or ""))
            out["token_secret"] = decrypt_credential(str(row_dict.get("token_secret_enc") or ""))
            out["proxy_key"] = decrypt_credential(str(row_dict.get("proxy_key_enc") or ""))
            out["proxy_secret"] = decrypt_credential(str(row_dict.get("proxy_secret_enc") or ""))
        return out

    async def create_modal_worker(
        self,
        discord_user_id: int,
        owner_name: str,
        label: str,
        token_id: str,
        token_secret: str,
        *,
        is_admin_worker: bool = False,
        workspace_name: str = "",
        engines: Optional[List[str]] = None,
        coeiroink_sync_mode: str = "all",
        gpu_type: str = "T4",
        scaledown_seconds: int = 90,
        max_containers: int = 1,
        routing_mode: str = "burst_only",
        monthly_budget_usd: float = 28.0,
        auto_resume_monthly: bool = True,
        allow_background: bool = False,
        exclusive_guild_id: Optional[str] = None,
        app_kind: str = "tts",
    ) -> Dict[str, Any]:
        """Modal ワーカーを新規登録 (API トークンは AES-256-GCM で暗号化保存)"""
        eff_app_kind = "voice_clone" if str(app_kind or "tts").strip().lower() == "voice_clone" else "tts"
        if eff_app_kind == "voice_clone" and not is_admin_worker:
            raise PermissionError("VoiceClone Modal worker requires admin privileges")
        short = secrets.token_hex(6)
        worker_id = f"mw_{short}"
        app_name = f"ttsbot-vc-modal-{short}" if eff_app_kind == "voice_clone" else f"ttsbot-modal-{short}"
        volume_name = "" if eff_app_kind == "voice_clone" else f"ttsbot-ci-{short}"
        eff_engines = [] if eff_app_kind == "voice_clone" else (list(engines) if engines else ["voicevox", "coeiroink"])
        ex_gid = str(exclusive_guild_id).strip() if exclusive_guild_id else None
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO modal_workers (
                    worker_id, discord_user_id, owner_name, label, is_admin_worker,
                    token_id_enc, token_secret_enc, token_id_masked,
                    workspace_name, app_name, volume_name,
                    engines_json, coeiroink_sync_mode, gpu_type,
                    scaledown_seconds, max_containers, routing_mode,
                    monthly_budget_usd, auto_resume_monthly, allow_background, exclusive_guild_id,
                    app_kind, enabled, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'registered')
                """,
                (
                    worker_id,
                    int(discord_user_id),
                    str(owner_name)[:100],
                    str(label or app_name)[:80],
                    1 if is_admin_worker else 0,
                    encrypt_credential(str(token_id).strip()),
                    encrypt_credential(str(token_secret).strip()),
                    self.mask_modal_token_id(token_id),
                    str(workspace_name)[:80],
                    app_name,
                    volume_name,
                    json.dumps(eff_engines),
                    str(coeiroink_sync_mode),
                    str(gpu_type).upper(),
                    max(20, min(300, int(scaledown_seconds))),
                    max(1, min(3, int(max_containers))),
                    str(routing_mode),
                    max(1.0, min(500.0, float(monthly_budget_usd))),
                    1 if auto_resume_monthly else 0,
                    1 if allow_background else 0,
                    ex_gid,
                    eff_app_kind,
                ),
            )
            await db.commit()
        created = await self.get_modal_worker(worker_id, include_secrets=False)
        return created or {"worker_id": worker_id, "app_name": app_name, "volume_name": volume_name}

    async def get_modal_worker(
        self,
        worker_id: str,
        include_secrets: bool = False,
        year_month: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """指定 worker_id の Modal ワーカー情報 (当月利用集計付き) を取得"""
        ym = year_month or self._current_modal_year_month()
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT w.*,
                       COALESCE(u.est_gpu_seconds, 0.0) AS est_gpu_seconds,
                       COALESCE(u.est_cost_usd, 0.0) AS est_cost_usd,
                       u.api_metered_cost_usd AS api_metered_cost_usd,
                       u.api_billed_cost_usd AS api_billed_cost_usd,
                       u.api_credits_usd AS api_credits_usd,
                       u.api_synced_at AS api_synced_at,
                       COALESCE(u.est_delta_since_sync_usd, 0.0) AS est_delta_since_sync_usd,
                       COALESCE(u.request_count, 0) AS request_count,
                       COALESCE(u.synth_ms_total, 0.0) AS synth_ms_total,
                       COALESCE(u.budget_paused, 0) AS usage_budget_paused,
                       ? AS usage_year_month
                FROM modal_workers w
                LEFT JOIN modal_usage_monthly u
                  ON u.worker_id = w.worker_id AND u.year_month = ?
                WHERE w.worker_id = ?
                """,
                (ym, ym, str(worker_id)),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return None
        return self._deserialize_modal_worker_row(dict(row), include_secrets=include_secrets)

    async def list_modal_workers(
        self,
        discord_user_id: Optional[int] = None,
        include_secrets: bool = False,
        year_month: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Modal ワーカー一覧 (discord_user_id 指定時は本人分のみ) を取得"""
        ym = year_month or self._current_modal_year_month()
        sql = """
            SELECT w.*,
                   COALESCE(u.est_gpu_seconds, 0.0) AS est_gpu_seconds,
                   COALESCE(u.est_cost_usd, 0.0) AS est_cost_usd,
                   u.api_metered_cost_usd AS api_metered_cost_usd,
                   u.api_billed_cost_usd AS api_billed_cost_usd,
                   u.api_credits_usd AS api_credits_usd,
                   u.api_synced_at AS api_synced_at,
                   COALESCE(u.est_delta_since_sync_usd, 0.0) AS est_delta_since_sync_usd,
                   COALESCE(u.request_count, 0) AS request_count,
                   COALESCE(u.synth_ms_total, 0.0) AS synth_ms_total,
                   COALESCE(u.budget_paused, 0) AS usage_budget_paused,
                   ? AS usage_year_month
            FROM modal_workers w
            LEFT JOIN modal_usage_monthly u
              ON u.worker_id = w.worker_id AND u.year_month = ?
        """
        args: List[Any] = [ym, ym]
        if discord_user_id is not None:
            sql += " WHERE w.discord_user_id = ?"
            args.append(int(discord_user_id))
        sql += " ORDER BY w.is_admin_worker DESC, w.created_at ASC"
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, tuple(args)) as cur:
                rows = await cur.fetchall()
        return [self._deserialize_modal_worker_row(dict(r), include_secrets=include_secrets) for r in rows]

    async def update_modal_worker(
        self,
        worker_id: str,
        updates: Dict[str, Any],
        discord_user_id: Optional[int] = None,
    ) -> bool:
        """Modal ワーカーの設定・状態をホワイトリスト制御で更新 (平文シークレットは自動暗号化)"""
        if not updates:
            return False
        prepared: Dict[str, Any] = {}
        for k, v in updates.items():
            if k == "token_id" and v is not None:
                raw_tid = str(v).strip()
                prepared["token_id_enc"] = encrypt_credential(raw_tid)
                prepared["token_id_masked"] = self.mask_modal_token_id(raw_tid)
            elif k == "token_secret" and v is not None:
                prepared["token_secret_enc"] = encrypt_credential(str(v).strip())
            elif k == "proxy_key" and v is not None:
                prepared["proxy_key_enc"] = encrypt_credential(str(v).strip()) if str(v).strip() else ""
            elif k == "proxy_secret" and v is not None:
                prepared["proxy_secret_enc"] = encrypt_credential(str(v).strip()) if str(v).strip() else ""
            elif k == "engines" and isinstance(v, list):
                prepared["engines_json"] = json.dumps([str(e).lower() for e in v])
            elif k == "synced_models" and isinstance(v, list):
                prepared["synced_models_json"] = json.dumps([str(m) for m in v])
            elif k == "deployed_models" and isinstance(v, list):
                prepared["deployed_models_json"] = json.dumps([str(m) for m in v])
            elif k == "enabled":
                prepared["enabled"] = 1 if v else 0
            elif k == "auto_resume_monthly":
                prepared["auto_resume_monthly"] = 1 if v else 0
            elif k == "is_admin_worker":
                prepared["is_admin_worker"] = 1 if v else 0
            elif k == "allow_background":
                prepared["allow_background"] = 1 if v else 0
            elif k in self._MODAL_ALLOWED_UPDATE_FIELDS:
                prepared[k] = v

        if not prepared:
            return False

        # カラム名は _MODAL_ALLOWED_UPDATE_FIELDS ホワイトリスト通過済みのみ (SQLi ゼロ)
        set_clauses = [f"{col} = ?" for col in prepared.keys()]
        set_clauses.append("updated_at = CURRENT_TIMESTAMP")
        args: List[Any] = list(prepared.values())
        sql = f"UPDATE modal_workers SET {', '.join(set_clauses)} WHERE worker_id = ?"
        args.append(str(worker_id))
        if discord_user_id is not None:
            sql += " AND discord_user_id = ?"
            args.append(int(discord_user_id))

        async with self.get_connection() as db:
            cur = await db.execute(sql, tuple(args))
            await db.commit()
            return (cur.rowcount or 0) > 0

    async def delete_modal_worker(
        self,
        worker_id: str,
        discord_user_id: Optional[int] = None,
    ) -> bool:
        """Modal ワーカーと関連する月間集計データを完全削除"""
        async with self.get_connection() as db:
            if discord_user_id is not None:
                cur = await db.execute(
                    "DELETE FROM modal_workers WHERE worker_id = ? AND discord_user_id = ?",
                    (str(worker_id), int(discord_user_id)),
                )
            else:
                cur = await db.execute(
                    "DELETE FROM modal_workers WHERE worker_id = ?",
                    (str(worker_id),),
                )
            deleted = (cur.rowcount or 0) > 0
            if deleted:
                await db.execute("DELETE FROM modal_usage_monthly WHERE worker_id = ?", (str(worker_id),))
            await db.commit()
            return deleted

    async def record_modal_usage(
        self,
        worker_id: str,
        year_month: str,
        delta_gpu_seconds: float,
        delta_cost_usd: float,
        synth_ms: float,
    ) -> Dict[str, Any]:
        """月間推定稼働秒数・ドル消費額 (および公式API同期後の増分) を原子的に加算し、最新値を返す"""
        d_sec = max(0.0, float(delta_gpu_seconds))
        d_cost = max(0.0, float(delta_cost_usd))
        d_ms = max(0.0, float(synth_ms))
        req_inc = 1 if d_ms > 0.0 else 0
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO modal_usage_monthly (
                    worker_id, year_month, est_gpu_seconds, est_cost_usd,
                    est_delta_since_sync_usd, request_count, synth_ms_total,
                    budget_paused, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP)
                ON CONFLICT(worker_id, year_month) DO UPDATE SET
                    est_gpu_seconds = est_gpu_seconds + excluded.est_gpu_seconds,
                    est_cost_usd = est_cost_usd + excluded.est_cost_usd,
                    est_delta_since_sync_usd = est_delta_since_sync_usd + excluded.est_delta_since_sync_usd,
                    request_count = request_count + excluded.request_count,
                    synth_ms_total = synth_ms_total + excluded.synth_ms_total,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (str(worker_id), str(year_month), d_sec, d_cost, d_cost, req_inc, d_ms),
            )
            await db.commit()
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT est_gpu_seconds, est_cost_usd, api_metered_cost_usd, "
                "est_delta_since_sync_usd, request_count, budget_paused "
                "FROM modal_usage_monthly WHERE worker_id = ? AND year_month = ?",
                (str(worker_id), str(year_month)),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return {
                "est_gpu_seconds": d_sec,
                "est_cost_usd": d_cost,
                "api_metered_cost_usd": None,
                "est_delta_since_sync_usd": d_cost,
                "effective_cost_usd": d_cost,
                "request_count": req_inc,
                "budget_paused": 0,
            }
        out = dict(row)
        if out.get("api_metered_cost_usd") is not None:
            out["effective_cost_usd"] = float(out["api_metered_cost_usd"]) + float(out.get("est_delta_since_sync_usd") or 0.0)
        else:
            out["effective_cost_usd"] = float(out.get("est_cost_usd") or 0.0)
        return out

    async def sync_modal_billing_summary(
        self,
        worker_id: str,
        year_month: str,
        metered_cost_usd: float,
        billed_cost_usd: float,
        credits_usd: float,
        *,
        idle_reset: bool = False,
    ) -> Dict[str, Any]:
        """Modal 公式 billing summary の実消費額を反映し、ラグ保護付きで同期後増分を補正する"""
        new_metered = max(0.0, float(metered_cost_usd))
        new_billed = max(0.0, float(billed_cost_usd))
        new_credits = max(0.0, float(credits_usd))
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT api_metered_cost_usd, est_delta_since_sync_usd FROM modal_usage_monthly "
                "WHERE worker_id = ? AND year_month = ?",
                (str(worker_id), str(year_month)),
            ) as cur:
                row = await cur.fetchone()
            old_metered = float(row[0]) if (row and row[0] is not None) else None
            old_delta = float(row[1]) if (row and row[1] is not None) else 0.0

            if old_metered is None or idle_reset:
                new_delta = 0.0
            else:
                metered_inc = max(0.0, new_metered - old_metered)
                new_delta = max(0.0, old_delta - metered_inc)

            await db.execute(
                """
                INSERT INTO modal_usage_monthly (
                    worker_id, year_month, api_metered_cost_usd, api_billed_cost_usd,
                    api_credits_usd, api_synced_at, est_delta_since_sync_usd,
                    budget_paused, updated_at
                ) VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP, ?, 0, CURRENT_TIMESTAMP)
                ON CONFLICT(worker_id, year_month) DO UPDATE SET
                    api_metered_cost_usd = excluded.api_metered_cost_usd,
                    api_billed_cost_usd = excluded.api_billed_cost_usd,
                    api_credits_usd = excluded.api_credits_usd,
                    api_synced_at = CURRENT_TIMESTAMP,
                    est_delta_since_sync_usd = excluded.est_delta_since_sync_usd,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (str(worker_id), str(year_month), new_metered, new_billed, new_credits, new_delta),
            )
            await db.commit()
            async with db.execute(
                "SELECT api_synced_at FROM modal_usage_monthly WHERE worker_id = ? AND year_month = ?",
                (str(worker_id), str(year_month)),
            ) as cur:
                ts_row = await cur.fetchone()
        return {
            "api_metered_cost_usd": new_metered,
            "api_billed_cost_usd": new_billed,
            "api_credits_usd": new_credits,
            "est_delta_since_sync_usd": new_delta,
            "effective_cost_usd": new_metered + new_delta,
            "api_synced_at": ts_row[0] if ts_row else None,
            "billing_source": "api_hybrid",
        }

    async def mark_modal_budget_paused(self, worker_id: str, year_month: str) -> None:
        """予算上限到達による一時停止を DB に記録"""
        async with self.get_connection() as db:
            await db.execute(
                "UPDATE modal_workers SET status = 'budget_paused', updated_at = CURRENT_TIMESTAMP WHERE worker_id = ?",
                (str(worker_id),),
            )
            await db.execute(
                """
                INSERT INTO modal_usage_monthly (worker_id, year_month, budget_paused, budget_paused_at, updated_at)
                VALUES (?, ?, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(worker_id, year_month) DO UPDATE SET
                    budget_paused = 1,
                    budget_paused_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (str(worker_id), str(year_month)),
            )
            await db.commit()

    async def clear_modal_budget_paused(self, worker_id: str, year_month: str) -> None:
        """予算停止の記録を解除する (再デプロイ完了時)"""
        async with self.get_connection() as db:
            await db.execute(
                "UPDATE modal_usage_monthly SET budget_paused = 0, budget_paused_at = NULL, updated_at = CURRENT_TIMESTAMP "
                "WHERE worker_id = ? AND year_month = ?",
                (str(worker_id), str(year_month)),
            )
            await db.commit()

    async def list_resumable_modal_workers(self, current_year_month: str) -> List[str]:
        """予算停止中で、当月の消費額が予算未満になった自動復帰対象ワーカーを返す

        停止時に Modal アプリを止めているため、状態の書き換えだけでは復帰しない。呼び出し側で再デプロイする。
        """
        ym = str(current_year_month)
        async with self.get_connection() as db:
            async with db.execute(
                """
                SELECT w.worker_id
                FROM modal_workers w
                LEFT JOIN modal_usage_monthly u
                  ON u.worker_id = w.worker_id AND u.year_month = ?
                WHERE w.status = 'budget_paused'
                  AND w.auto_resume_monthly = 1
                  AND w.enabled = 1
                  AND w.endpoint_url != ''
                  AND COALESCE(u.api_metered_cost_usd + u.est_delta_since_sync_usd, u.est_cost_usd, 0.0) < w.monthly_budget_usd
                """,
                (ym,),
            ) as cur:
                rows = await cur.fetchall()
            return [str(r[0]) for r in rows if r and r[0]]

    async def recover_interrupted_modal_deployments(self) -> int:
        """プロセス再起動時に中断した deploying / syncing_models レコードを作業前の状態 (初回デプロイ中なら error) へ戻す"""
        msg = "サーバー再起動により処理が中断されました。再度「デプロイ」または「モデル同期」を実行してください。"
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                UPDATE modal_workers
                SET status = CASE
                        WHEN status_before_job IN ('deployed', 'stopped', 'budget_paused') THEN status_before_job
                        ELSE 'error'
                    END,
                    status_before_job = '', last_error = ?, updated_at = CURRENT_TIMESTAMP
                WHERE status IN ('deploying', 'syncing_models')
                """,
                (msg,),
            )
            await db.commit()
            return cur.rowcount or 0

    # --- 本人限定ボイスクローン プロファイル・サンプル・通報 CRUD ---

    async def get_voice_clone_profile(self, user_id: int) -> Optional[Dict[str, Any]]:
        """指定ユーザーのボイスクローンプロファイルを取得"""
        uid = int(user_id)
        if uid <= 0:
            return None
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT user_id, status, consent_version, consented_at, revoked_at,
                       auto_collect_enabled, wrapped_dek, reference_rel_path,
                       reference_sha256, embedding_enc, session_match_count,
                       last_session_id, epoch,
                       share_mode, share_epoch, share_consent_version,
                       cloud_consent_version, cloud_inference_allowed,
                       laugh_enabled, tension, created_at, updated_at
                FROM voice_clone_profiles
                WHERE user_id = ?
                """,
                (uid,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def is_voice_clone_active_for_epoch(
        self,
        user_id: int,
        expected_epoch: Optional[int] = None,
    ) -> Tuple[bool, int]:
        """プロファイルが active かつ DEK 保有済みで、指定 epoch と一致するかを検証"""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return False, 0
        if uid <= 0:
            return False, 0
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT status, wrapped_dek, epoch FROM voice_clone_profiles WHERE user_id = ?",
                (uid,),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return False, 0
        status, wrapped_dek, epoch = row[0], row[1], int(row[2] or 0)
        is_active = (status == "active") and bool(wrapped_dek)
        if not is_active:
            return False, epoch
        if expected_epoch is not None and epoch != int(expected_epoch):
            return False, epoch
        return True, epoch

    async def get_voice_clone_auth_record(self, user_id: int) -> Optional[Dict[str, Any]]:
        """認可判定専用（キャッシュ非経由）でプロファイル最小限フィールドを取得。"""
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return None
        if uid <= 0:
            return None
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT user_id, status, wrapped_dek, epoch,
                       share_mode, share_epoch, share_consent_version,
                       cloud_inference_allowed
                FROM voice_clone_profiles
                WHERE user_id = ?
                """,
                (uid,),
            ) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def get_guild_voice_clone_share_policy(self, guild_id: int) -> Dict[str, bool]:
        """ギルドの共有ポリシーを取得（U2 折衷: allowlist 既定 ON / guild_all 既定 OFF、キャッシュ非経由）。"""
        gid = int(guild_id)
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT voice_clone_allowlist_enabled, voice_clone_guild_all_enabled FROM guild_settings WHERE guild_id = ?",
                (gid,),
            ) as cur:
                row = await cur.fetchone()
        if not row:
            return {"allowlist_enabled": True, "guild_all_enabled": False}
        return {
            "allowlist_enabled": bool(1 if row[0] is None else row[0]),
            "guild_all_enabled": bool(row[1] or 0),
        }

    async def set_guild_voice_clone_share_policy(
        self,
        guild_id: int,
        allowlist_enabled: Optional[bool] = None,
        guild_all_enabled: Optional[bool] = None,
    ) -> Dict[str, bool]:
        gid = int(guild_id)
        cur_pol = await self.get_guild_voice_clone_share_policy(gid)
        new_allow = cur_pol["allowlist_enabled"] if allowlist_enabled is None else bool(allowlist_enabled)
        new_all = cur_pol["guild_all_enabled"] if guild_all_enabled is None else bool(guild_all_enabled)
        async with self.get_connection() as db:
            await db.execute(
                """
                INSERT INTO guild_settings (guild_id, voice_clone_allowlist_enabled, voice_clone_guild_all_enabled, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(guild_id) DO UPDATE SET
                    voice_clone_allowlist_enabled = excluded.voice_clone_allowlist_enabled,
                    voice_clone_guild_all_enabled = excluded.voice_clone_guild_all_enabled,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (gid, 1 if new_allow else 0, 1 if new_all else 0),
            )
            await db.commit()
        return {"allowlist_enabled": new_allow, "guild_all_enabled": new_all}

    async def set_guild_voice_clone_share_all(
        self, guild_id: int, enabled: bool, fallback_speaker: str = "nanami"
    ) -> int:
        """「サーバー全員に許可」の可否を切り替える。OFF では全員共有の声を使用中の人を既定話者へ戻し、人数を返す。

        持ち主の共有設定は残すため、再び ON にすると元の共有が有効になる。
        """
        gid = int(guild_id)
        await self.set_guild_voice_clone_share_policy(gid, guild_all_enabled=enabled)
        if enabled:
            return 0
        affected: set[int] = set()
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT owner_user_id FROM voice_clone_shares WHERE guild_id = ? AND grantee_user_id = 0", (gid,)
            ) as cur:
                owners = [int(r[0]) for r in await cur.fetchall()]
            for owner in owners:
                affected.update(await self._reset_other_users_clone_speaker(db, owner, fallback_speaker, guild_id=gid))
            await db.commit()
        for uid in affected:
            self.invalidate_user_cache(user_id=uid)
        return len(affected)

    async def check_voice_clone_share_grant(self, owner_id: int, guild_id: int, requester_id: int) -> bool:
        """キャッシュ非経由で共有許可とギルドポリシー（U2 折衷）を厳密検証。"""
        oid, gid, rid = int(owner_id), int(guild_id), int(requester_id)
        if oid <= 0 or gid <= 0 or rid <= 0 or oid == rid:
            return False
        if is_custom_voice_id(oid):
            return await self.is_custom_voice_usable(oid, gid)
        pol = await self.get_guild_voice_clone_share_policy(gid)
        if not pol["allowlist_enabled"] and not pol["guild_all_enabled"]:
            return False
        async with self.get_connection() as db:
            async with db.execute(
                """
                SELECT grantee_user_id FROM voice_clone_shares
                WHERE owner_user_id = ? AND guild_id = ? AND grantee_user_id IN (?, 0)
                """,
                (oid, gid, rid),
            ) as cur:
                rows = await cur.fetchall()
        found = {int(r[0]) for r in rows}
        if rid in found and pol["allowlist_enabled"]:
            return True
        if 0 in found and pol["guild_all_enabled"]:
            return True
        return False

    async def _reset_other_users_clone_speaker(
        self,
        db: Any,
        owner_id: int,
        fallback_speaker: str = "nanami",
        guild_id: Optional[int] = None,
        only_grantee_id: Optional[int] = None,
    ) -> List[int]:
        """共有 OFF / 縮小 / 撤回時に他ユーザーの話者設定をリセットし、影響 user_id 一覧を返す。"""
        clone_spk = f"{CLONE_SPEAKER_PREFIX}{int(owner_id)}"
        affected: set[int] = set()
        gu_where = ["speaker_id = ?", "user_id != ?"]
        gu_params: List[Any] = [clone_spk, int(owner_id)]
        if guild_id is not None:
            gu_where.append("guild_id = ?")
            gu_params.append(int(guild_id))
        if only_grantee_id is not None:
            gu_where.append("user_id = ?")
            gu_params.append(int(only_grantee_id))
        async with db.execute(f"SELECT DISTINCT user_id FROM guild_user_settings WHERE {' AND '.join(gu_where)}", tuple(gu_params)) as cur:
            for r in await cur.fetchall():
                affected.add(int(r[0]))
        await db.execute(
            f"UPDATE guild_user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE {' AND '.join(gu_where)}",
            (fallback_speaker, *gu_params),
        )
        u_where = ["speaker_id = ?", "user_id != ?"]
        u_params: List[Any] = [clone_spk, int(owner_id)]
        if only_grantee_id is not None:
            u_where.append("user_id = ?")
            u_params.append(int(only_grantee_id))
        if guild_id is None or only_grantee_id is not None:
            async with db.execute(f"SELECT DISTINCT user_id FROM user_settings WHERE {' AND '.join(u_where)}", tuple(u_params)) as cur:
                for r in await cur.fetchall():
                    affected.add(int(r[0]))
            await db.execute(
                f"UPDATE user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE {' AND '.join(u_where)}",
                (fallback_speaker, *u_params),
            )
        return sorted(affected)

    async def set_voice_clone_share_config(
        self,
        owner_id: int,
        guild_id: int,
        mode: str,
        grantee_ids: Optional[List[int]] = None,
        share_consent_version: str = "2026-12-share-v1",
        fallback_speaker: str = "nanami",
    ) -> Dict[str, Any]:
        """owner のサーバー単位共有設定を更新し、縮小・OFF 時は share_epoch++ と影響キャッシュ無効化を実行。"""
        oid, gid = int(owner_id), int(guild_id)
        norm_mode = str(mode or "private").strip().lower()
        if norm_mode not in ("private", "guild_allowlist", "guild_all"):
            raise ValueError(f"Invalid share_mode: {mode!r}")
        if norm_mode != "private":
            pol = await self.get_guild_voice_clone_share_policy(gid)
            if norm_mode == "guild_allowlist" and not pol["allowlist_enabled"]:
                raise PermissionError("このサーバーでは管理者が個別共有を禁止しています。")
            if norm_mode == "guild_all" and not pol["guild_all_enabled"]:
                raise PermissionError("このサーバーでは全員共有がまだ許可されていません（管理者許可が必要）。")

        clean_grantees: List[int] = []
        if norm_mode == "guild_allowlist":
            for raw_id in (grantee_ids or []):
                try:
                    val = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if val > 0 and val != oid and val not in clean_grantees:
                    clean_grantees.append(val)

        affected_users: List[int] = []
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT grantee_user_id FROM voice_clone_shares WHERE owner_user_id = ? AND guild_id = ?",
                (oid, gid),
            ) as cur:
                prev_grantees = {int(r[0]) for r in await cur.fetchall()}

            await db.execute(
                "DELETE FROM voice_clone_shares WHERE owner_user_id = ? AND guild_id = ?",
                (oid, gid),
            )
            consent_ver = str(share_consent_version or "2026-12-share-v1") if norm_mode != "private" else ""
            new_grantees_set: set[int] = set()
            if norm_mode == "guild_allowlist":
                for g_uid in clean_grantees:
                    await db.execute(
                        """
                        INSERT OR REPLACE INTO voice_clone_shares (owner_user_id, guild_id, grantee_user_id, share_consent_version)
                        VALUES (?, ?, ?, ?)
                        """,
                        (oid, gid, g_uid, consent_ver),
                    )
                    new_grantees_set.add(g_uid)
            elif norm_mode == "guild_all":
                await db.execute(
                    """
                    INSERT OR REPLACE INTO voice_clone_shares (owner_user_id, guild_id, grantee_user_id, share_consent_version)
                    VALUES (?, ?, 0, ?)
                    """,
                    (oid, gid, consent_ver),
                )
                new_grantees_set.add(0)

            shrunk = bool(prev_grantees - new_grantees_set) or norm_mode == "private"
            if shrunk:
                await db.execute(
                    """
                    UPDATE voice_clone_profiles
                    SET share_mode = ?, share_epoch = share_epoch + 1,
                        share_consent_version = CASE WHEN ? != '' THEN ? ELSE share_consent_version END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ?
                    """,
                    (norm_mode, consent_ver, consent_ver, oid),
                )
                if norm_mode == "private" or (0 in prev_grantees and 0 not in new_grantees_set):
                    affected_users = await self._reset_other_users_clone_speaker(db, oid, fallback_speaker, guild_id=gid)
                else:
                    for rem_uid in (prev_grantees - new_grantees_set):
                        if rem_uid > 0:
                            affected_users.extend(
                                await self._reset_other_users_clone_speaker(db, oid, fallback_speaker, guild_id=gid, only_grantee_id=rem_uid)
                            )
            else:
                await db.execute(
                    """
                    UPDATE voice_clone_profiles
                    SET share_mode = ?,
                        share_consent_version = CASE WHEN ? != '' THEN ? ELSE share_consent_version END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ?
                    """,
                    (norm_mode, consent_ver, consent_ver, oid),
                )
            async with db.execute("SELECT share_epoch FROM voice_clone_profiles WHERE user_id = ?", (oid,)) as ecur:
                erow = await ecur.fetchone()
                new_share_epoch = int(erow[0]) if erow else 1
            await db.commit()

        for au in set(affected_users):
            self.invalidate_user_cache(user_id=au)
        return {
            "share_mode": norm_mode,
            "share_epoch": new_share_epoch,
            "grantees": sorted(new_grantees_set),
            "shrunk": shrunk,
            "reset_users": len(set(affected_users)),
        }

    async def remove_voice_clone_share_grantee(
        self,
        owner_id: int,
        guild_id: int,
        grantee_id: int,
        fallback_speaker: str = "nanami",
    ) -> Dict[str, Any]:
        """特定 grantee（または 0=全員）の共有を即時取消。"""
        oid, gid, g_uid = int(owner_id), int(guild_id), int(grantee_id)
        affected: List[int] = []
        async with self.get_connection() as db:
            cur = await db.execute(
                "DELETE FROM voice_clone_shares WHERE owner_user_id = ? AND guild_id = ? AND grantee_user_id = ?",
                (oid, gid, g_uid),
            )
            removed = cur.rowcount or 0
            await db.execute(
                "UPDATE voice_clone_profiles SET share_epoch = share_epoch + 1, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                (oid,),
            )
            affected = await self._reset_other_users_clone_speaker(
                db, oid, fallback_speaker, guild_id=gid, only_grantee_id=(None if g_uid == 0 else g_uid)
            )
            async with db.execute("SELECT share_epoch FROM voice_clone_profiles WHERE user_id = ?", (oid,)) as ecur:
                erow = await ecur.fetchone()
                new_sep = int(erow[0]) if erow else 1
            await db.commit()
        for au in set(affected):
            self.invalidate_user_cache(user_id=au)
        return {"removed": removed, "share_epoch": new_sep, "reset_users": len(set(affected))}

    async def remove_grantee_shares_on_guild_leave(
        self,
        grantee_id: int,
        guild_id: int,
        fallback_speaker: str = "nanami",
    ) -> int:
        rid, gid = int(grantee_id), int(guild_id)
        async with self.get_connection() as db:
            cur = await db.execute(
                "DELETE FROM voice_clone_shares WHERE grantee_user_id = ? AND guild_id = ?",
                (rid, gid),
            )
            removed = cur.rowcount or 0
            await db.execute(
                """
                UPDATE guild_user_settings
                SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ? AND guild_id = ? AND speaker_id LIKE ?
                """,
                (fallback_speaker, rid, gid, f"{CLONE_SPEAKER_PREFIX}%"),
            )
            await db.commit()
        if removed:
            self.invalidate_user_cache(user_id=rid)
        return removed

    async def list_voice_clone_shares_by_owner(self, owner_id: int, guild_id: Optional[int] = None) -> List[Dict[str, Any]]:
        oid = int(owner_id)
        sql = "SELECT owner_user_id, guild_id, grantee_user_id, share_consent_version, created_at FROM voice_clone_shares WHERE owner_user_id = ?"
        params: List[Any] = [oid]
        if guild_id is not None:
            sql += " AND guild_id = ?"
            params.append(int(guild_id))
        sql += " ORDER BY created_at DESC"
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(sql, tuple(params)) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def list_shared_voice_clones_for_user(self, requester_id: int, guild_id: int) -> List[Dict[str, Any]]:
        rid, gid = int(requester_id), int(guild_id)
        if rid <= 0 or gid <= 0:
            return []
        pol = await self.get_guild_voice_clone_share_policy(gid)
        if not pol["allowlist_enabled"] and not pol["guild_all_enabled"]:
            return []
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT DISTINCT s.owner_user_id, s.grantee_user_id, p.share_epoch
                FROM voice_clone_shares s
                JOIN voice_clone_profiles p ON p.user_id = s.owner_user_id
                WHERE s.guild_id = ?
                  AND s.owner_user_id != ?
                  AND s.grantee_user_id IN (?, 0)
                  AND p.status = 'active'
                  AND p.wrapped_dek != ''
                  AND p.share_consent_version != ''
                """,
                (gid, rid, rid),
            ) as cur:
                rows = await cur.fetchall()
        seen: set[int] = set()
        out: List[Dict[str, Any]] = []
        for r in rows:
            oid = int(r["owner_user_id"])
            gr = int(r["grantee_user_id"])
            if gr == rid and not pol["allowlist_enabled"]:
                continue
            if gr == 0 and not pol["guild_all_enabled"]:
                continue
            if oid not in seen:
                seen.add(oid)
                out.append({"owner_user_id": oid, "share_epoch": int(r["share_epoch"] or 1)})
        return out

    async def record_voice_clone_share_usage(
        self,
        owner_id: int,
        grantee_id: int,
        guild_id: int,
        daily_limit: int = 50,
    ) -> Tuple[bool, int]:
        """共有利用回数を日次監査テーブルへ加算し、上限以内なら (True, count) を返す（本文は保存しない）。"""
        from datetime import datetime, timezone
        oid, rid, gid = int(owner_id), int(grantee_id), int(guild_id)
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT count FROM voice_clone_usage_audit WHERE owner_user_id = ? AND grantee_user_id = ? AND guild_id = ? AND day = ?",
                (oid, rid, gid, day),
            ) as cur:
                row = await cur.fetchone()
            cur_cnt = int(row[0]) if row else 0
            if cur_cnt >= int(daily_limit):
                return False, cur_cnt
            await db.execute(
                """
                INSERT INTO voice_clone_usage_audit (owner_user_id, grantee_user_id, guild_id, day, count)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(owner_user_id, grantee_user_id, guild_id, day) DO UPDATE SET
                    count = voice_clone_usage_audit.count + 1
                """,
                (oid, rid, gid, day),
            )
            await db.commit()
        return True, cur_cnt + 1

    async def list_voice_clone_usage_audit(self, owner_id: int, limit: int = 100) -> List[Dict[str, Any]]:
        oid = int(owner_id)
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                """
                SELECT owner_user_id, grantee_user_id, guild_id, day, count
                FROM voice_clone_usage_audit
                WHERE owner_user_id = ?
                ORDER BY day DESC, count DESC
                LIMIT ?
                """,
                (oid, max(1, min(500, int(limit or 100)))),
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def is_voice_clone_cloud_enabled(self) -> bool:
        """Bot 全体でクラウド推論 (Modal) を使うか。未設定なら、同意済みの人がいる場合だけ従来どおり有効。"""
        value = await self.get_credential("voice_clone_cloud_enabled")
        if value:
            return value == "1"
        async with self.get_connection() as db:
            async with db.execute("SELECT 1 FROM voice_clone_profiles WHERE cloud_inference_allowed = 1 LIMIT 1") as cur:
                return await cur.fetchone() is not None

    async def set_voice_clone_cloud_consent(
        self,
        user_id: int,
        allowed: bool,
        consent_version: str = "2026-12-cloud-v1",
    ) -> Optional[Dict[str, Any]]:
        uid = int(user_id)
        async with self.get_connection() as db:
            await db.execute(
                """
                UPDATE voice_clone_profiles
                SET cloud_inference_allowed = ?,
                    cloud_consent_version = CASE WHEN ? THEN ? ELSE '' END,
                    updated_at = CURRENT_TIMESTAMP
                WHERE user_id = ?
                """,
                (1 if allowed else 0, 1 if allowed else 0, str(consent_version), uid),
            )
            await db.commit()
        return await self.get_voice_clone_profile(uid)

    async def emergency_disable_all_voice_clone_sharing(self, fallback_speaker: str = "nanami") -> Dict[str, Any]:
        """緊急ロールバック: 全共有を即時解除し、他人の clone:* 話者設定を一括リセット。"""
        affected: set[int] = set()
        async with self.get_connection() as db:
            cur_s = await db.execute("DELETE FROM voice_clone_shares")
            deleted_shares = cur_s.rowcount or 0
            await db.execute("UPDATE custom_voices SET listed = 0")
            await db.execute(
                "UPDATE voice_clone_profiles SET share_mode = 'private', share_epoch = share_epoch + 1, updated_at = CURRENT_TIMESTAMP"
            )
            async with db.execute("SELECT user_id, guild_id, speaker_id FROM guild_user_settings WHERE speaker_id LIKE ?", (f"{CLONE_SPEAKER_PREFIX}%",)) as cur:
                g_rows = await cur.fetchall()
            reset_gu = 0
            for uid_r, gid_r, spk_r in g_rows:
                if spk_r != f"{CLONE_SPEAKER_PREFIX}{uid_r}":
                    affected.add(int(uid_r))
                    await db.execute(
                        "UPDATE guild_user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE guild_id = ? AND user_id = ?",
                        (fallback_speaker, gid_r, uid_r),
                    )
                    reset_gu += 1
            async with db.execute("SELECT user_id, speaker_id FROM user_settings WHERE speaker_id LIKE ?", (f"{CLONE_SPEAKER_PREFIX}%",)) as cur:
                u_rows = await cur.fetchall()
            reset_u = 0
            for uid_r, spk_r in u_rows:
                if spk_r != f"{CLONE_SPEAKER_PREFIX}{uid_r}":
                    affected.add(int(uid_r))
                    await db.execute(
                        "UPDATE user_settings SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                        (fallback_speaker, uid_r),
                    )
                    reset_u += 1
            await db.commit()
        for au in affected:
            self.invalidate_user_cache(user_id=au)
        return {"deleted_shares": deleted_shares, "reset_settings": reset_gu + reset_u}

    # --- 効果音ワード ---

    async def list_sound_effects(self, guild_id: int) -> Tuple[Dict[str, Any], ...]:
        """サーバーの効果音。内容が変わるまで同じ tuple を返す。"""
        gid = int(guild_id)
        cached = self._sound_effects_cache.get(gid)
        if cached is not None and time.time() - cached[0] < self._cache_ttl:
            return cached[1]
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute("SELECT * FROM sound_effects WHERE guild_id = ? ORDER BY id", (gid,)) as cur:
                rows = tuple({**dict(r), "words": json.loads(r["words"])} for r in await cur.fetchall())
        self._sound_effects_cache[gid] = (time.time(), rows)
        return rows

    async def create_sound_effect(
        self, guild_id: int, words: List[str], match_mode: str, volume: int, duration_ms: int,
        created_by: int, max_per_guild: int,
    ) -> int:
        """登録して ID を返す。件数の上限に達しているときは 0。"""
        gid = int(guild_id)
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                INSERT INTO sound_effects (guild_id, words, match_mode, volume, duration_ms, created_by)
                SELECT ?, ?, ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM sound_effects WHERE guild_id = ?) < ?
                """,
                (gid, json.dumps(words, ensure_ascii=False), match_mode, int(volume), int(duration_ms),
                 int(created_by), gid, int(max_per_guild)),
            )
            await db.commit()
            effect_id = int(cur.lastrowid or 0) if cur.rowcount == 1 else 0
        self._sound_effects_cache.pop(gid, None)
        return effect_id

    async def update_sound_effect(
        self, effect_id: int, words: List[str], match_mode: str, volume: int, enabled: bool
    ) -> None:
        async with self.get_connection() as db:
            await db.execute(
                "UPDATE sound_effects SET words = ?, match_mode = ?, volume = ?, enabled = ? WHERE id = ?",
                (json.dumps(words, ensure_ascii=False), match_mode, int(volume), 1 if enabled else 0, int(effect_id)),
            )
            await db.commit()
        self._sound_effects_cache.clear()

    async def delete_sound_effect(self, effect_id: int) -> bool:
        async with self.get_connection() as db:
            cur = await db.execute("DELETE FROM sound_effects WHERE id = ?", (int(effect_id),))
            await db.commit()
        self._sound_effects_cache.clear()
        return (cur.rowcount or 0) > 0

    # --- カスタム音声 (サーバー管理者が登録した音声ファイルの声) ---

    _CUSTOM_VOICE_SELECT = """
        SELECT c.id, c.guild_id, c.name, c.listed, c.created_by, c.source_type, c.source_ref,
               c.duration_sec, c.rights_version, c.created_at, p.tension
        FROM custom_voices c
        JOIN voice_clone_profiles p ON p.user_id = c.id AND p.status = 'active' AND p.wrapped_dek != ''
    """

    async def create_custom_voice(
        self,
        *,
        voice_id: int,
        guild_id: int,
        name: str,
        created_by: int,
        source_type: str,
        source_ref: str,
        duration_sec: float,
        rights_version: str,
        wrapped_dek: str,
        reference_rel_path: str,
        reference_sha256: str,
        max_per_guild: int,
    ) -> Dict[str, Any]:
        """登録情報と合成用プロファイルを同じトランザクションで作る。件数超過・同名は ValueError。"""
        vid, gid = int(voice_id), int(guild_id)
        if not is_custom_voice_id(vid) or gid <= 0 or not wrapped_dek or not rights_version:
            raise ValueError("Invalid custom voice")
        async with self.get_connection() as db:
            # 件数と同名の確認を INSERT と同じ文で行い、同時登録でも上限を超えないようにする
            cur = await db.execute(
                """
                INSERT INTO custom_voices
                    (id, guild_id, name, listed, created_by, source_type, source_ref, duration_sec, rights_version)
                SELECT ?, ?, ?, 0, ?, ?, ?, ?, ?
                WHERE (SELECT COUNT(*) FROM custom_voices WHERE guild_id = ?) < ?
                  AND NOT EXISTS (SELECT 1 FROM custom_voices WHERE guild_id = ? AND name = ?)
                """,
                (vid, gid, name, int(created_by), source_type, source_ref, float(duration_sec), rights_version,
                 gid, int(max_per_guild), gid, name),
            )
            if (cur.rowcount or 0) != 1:
                raise ValueError("Custom voice limit reached or duplicate name")
            await db.execute(
                """
                INSERT INTO voice_clone_profiles (
                    user_id, status, consent_version, consented_at, auto_collect_enabled, wrapped_dek,
                    reference_rel_path, reference_sha256, share_mode, share_consent_version
                )
                VALUES (?, 'active', ?, CURRENT_TIMESTAMP, 0, ?, ?, ?, 'custom', ?)
                """,
                (vid, rights_version, wrapped_dek, reference_rel_path, reference_sha256, rights_version),
            )
            await db.commit()
        return await self.get_custom_voice(vid) or {}

    async def get_custom_voice(self, voice_id: int) -> Optional[Dict[str, Any]]:
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(f"{self._CUSTOM_VOICE_SELECT} WHERE c.id = ?", (int(voice_id),)) as cur:
                row = await cur.fetchone()
                return dict(row) if row else None

    async def list_custom_voices(self, guild_id: int, listed_only: bool = False) -> List[Dict[str, Any]]:
        where = "WHERE c.guild_id = ?" + (" AND c.listed = 1" if listed_only else "")
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                f"{self._CUSTOM_VOICE_SELECT} {where} ORDER BY c.created_at, c.id", (int(guild_id),)
            ) as cur:
                return [dict(r) for r in await cur.fetchall()]

    async def list_usable_custom_voices(self, guild_id: Optional[int]) -> List[Dict[str, Any]]:
        """いまこのサーバーで選べるカスタム音声。機能が OFF なら空。"""
        if not guild_id or (await self.get_credential("custom_voice_enabled")) != "1":
            return []
        return await self.list_custom_voices(int(guild_id), listed_only=True)

    async def is_custom_voice_usable(self, voice_id: int, guild_id: int) -> bool:
        """キャッシュ非経由で、機能 ON・公開中・登録サーバー内のすべてを確認する。"""
        if (await self.get_credential("custom_voice_enabled")) != "1":
            return False
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT 1 FROM custom_voices WHERE id = ? AND guild_id = ? AND listed = 1",
                (int(voice_id), int(guild_id)),
            ) as cur:
                return await cur.fetchone() is not None

    async def rename_custom_voice(self, voice_id: int, name: str) -> bool:
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                UPDATE custom_voices SET name = ?
                WHERE id = ? AND NOT EXISTS (
                    SELECT 1 FROM custom_voices o
                    WHERE o.guild_id = custom_voices.guild_id AND o.name = ? AND o.id != custom_voices.id
                )
                """,
                (name, int(voice_id), name),
            )
            await db.commit()
            return (cur.rowcount or 0) == 1

    async def set_custom_voice_listed(self, voice_id: int, listed: bool, fallback_speaker: str = "nanami") -> int:
        """話者リストへの掲載を切り替える。外すときは使用中の人を既定話者へ戻し、その人数を返す。"""
        vid = int(voice_id)
        affected: List[int] = []
        async with self.get_connection() as db:
            await db.execute("UPDATE custom_voices SET listed = ? WHERE id = ?", (1 if listed else 0, vid))
            if not listed:
                # share_epoch を進め、合成中・再生待ちの分も止める
                await db.execute(
                    "UPDATE voice_clone_profiles SET share_epoch = share_epoch + 1, updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = ?",
                    (vid,),
                )
                affected = await self._reset_other_users_clone_speaker(db, vid, fallback_speaker)
            await db.commit()
        for uid in affected:
            self.invalidate_user_cache(user_id=uid)
        return len(affected)

    async def delete_custom_voice_rows(self, voice_id: int) -> None:
        vid = int(voice_id)
        if not is_custom_voice_id(vid):
            raise ValueError("Not a custom voice")
        async with self.get_connection() as db:
            await db.execute("DELETE FROM custom_voices WHERE id = ?", (vid,))
            await db.execute("DELETE FROM voice_clone_profiles WHERE user_id = ?", (vid,))
            await db.commit()

    async def upsert_voice_clone_consent(
        self,
        user_id: int,
        consent_version: str,
        wrapped_dek: str,
        auto_collect_enabled: bool = True,
    ) -> Dict[str, Any]:
        """同意記録とラップ済み DEK を保存し、epoch をインクリメントして collecting へ遷移"""
        uid = int(user_id)
        if uid <= 0:
            raise ValueError("user_id must be a positive integer")
        if not consent_version or not wrapped_dek:
            raise ValueError("consent_version and wrapped_dek are required")
        auto_int = 1 if auto_collect_enabled else 0
        async with self.get_connection() as db:
            await db.execute(
                "DELETE FROM voice_clone_samples WHERE user_id = ?",
                (uid,),
            )
            await db.execute(
                """
                INSERT INTO voice_clone_profiles (
                    user_id, status, consent_version, consented_at, revoked_at,
                    auto_collect_enabled, wrapped_dek, reference_rel_path,
                    reference_sha256, embedding_enc, session_match_count,
                    last_session_id, epoch, created_at, updated_at
                )
                VALUES (?, 'collecting', ?, CURRENT_TIMESTAMP, NULL, ?, ?, '', '', '', 0, '', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = 'collecting',
                    consent_version = excluded.consent_version,
                    consented_at = CURRENT_TIMESTAMP,
                    revoked_at = NULL,
                    auto_collect_enabled = excluded.auto_collect_enabled,
                    wrapped_dek = excluded.wrapped_dek,
                    reference_rel_path = '',
                    reference_sha256 = '',
                    embedding_enc = '',
                    session_match_count = 0,
                    last_session_id = '',
                    epoch = voice_clone_profiles.epoch + 1,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (uid, str(consent_version), auto_int, str(wrapped_dek)),
            )
            await db.commit()
        return await self.get_voice_clone_profile(uid) or {}

    async def update_voice_clone_profile_state(
        self,
        user_id: int,
        *,
        status: Optional[str] = None,
        reference_rel_path: Optional[str] = None,
        reference_sha256: Optional[str] = None,
        embedding_enc: Optional[str] = None,
        session_match_count: Optional[int] = None,
        last_session_id: Optional[str] = None,
        auto_collect_enabled: Optional[bool] = None,
        laugh_enabled: Optional[bool] = None,
        tension: Optional[str] = None,
        bump_epoch: bool = False,
        expected_epoch: Optional[int] = None,
        allowed_current_statuses: Optional[Tuple[str, ...]] = None,
    ) -> Optional[Dict[str, Any]]:
        """ボイスクローンプロファイルの許可された状態列のみを更新 (任意で epoch / 現在 status 条件付き)。"""
        uid = int(user_id)
        if uid <= 0:
            return None
        allowed_statuses = {"none", "collecting", "pending_approval", "active", "revoked"}
        sets: List[str] = []
        params: List[Any] = []
        if status is not None:
            if status not in allowed_statuses:
                raise ValueError(f"Invalid voice clone status: {status}")
            sets.append("status = ?")
            params.append(status)
        if reference_rel_path is not None:
            sets.append("reference_rel_path = ?")
            params.append(str(reference_rel_path))
        if reference_sha256 is not None:
            sets.append("reference_sha256 = ?")
            params.append(str(reference_sha256))
        if embedding_enc is not None:
            sets.append("embedding_enc = ?")
            params.append(str(embedding_enc))
        if session_match_count is not None:
            sets.append("session_match_count = ?")
            params.append(int(session_match_count))
        if last_session_id is not None:
            sets.append("last_session_id = ?")
            params.append(str(last_session_id))
        if auto_collect_enabled is not None:
            sets.append("auto_collect_enabled = ?")
            params.append(1 if auto_collect_enabled else 0)
        if laugh_enabled is not None:
            sets.append("laugh_enabled = ?")
            params.append(1 if laugh_enabled else 0)
        if tension is not None:
            sets.append("tension = ?")
            params.append(str(tension))
        if bump_epoch:
            sets.append("epoch = epoch + 1")
        if not sets:
            return await self.get_voice_clone_profile(uid)
        sets.append("updated_at = CURRENT_TIMESTAMP")
        where_clauses = ["user_id = ?"]
        where_params: List[Any] = [uid]
        if expected_epoch is not None:
            where_clauses.append("epoch = ?")
            where_params.append(int(expected_epoch))
        if allowed_current_statuses:
            placeholders = ", ".join("?" for _ in allowed_current_statuses)
            where_clauses.append(f"status IN ({placeholders})")
            where_params.extend(str(s) for s in allowed_current_statuses)
        params.extend(where_params)
        async with self.get_connection() as db:
            cur = await db.execute(
                f"UPDATE voice_clone_profiles SET {', '.join(sets)} WHERE {' AND '.join(where_clauses)}",
                tuple(params),
            )
            await db.commit()
            if (cur.rowcount or 0) == 0:
                return None
        return await self.get_voice_clone_profile(uid)

    async def delete_voice_clone_sample(self, user_id: int, sample_id: int) -> bool:
        """競合ロールバック用に指定ユーザーの単一サンプル行を削除"""
        uid = int(user_id)
        sid = int(sample_id)
        if uid <= 0 or sid <= 0:
            return False
        async with self.get_connection() as db:
            cur = await db.execute(
                "DELETE FROM voice_clone_samples WHERE user_id = ? AND id = ?",
                (uid, sid),
            )
            await db.commit()
            return (cur.rowcount or 0) > 0

    async def add_voice_clone_sample(
        self,
        user_id: int,
        guild_id: int,
        session_id: str,
        rel_path: str,
        duration_sec: float = 0.0,
        source_type: str = "auto_vc",
        ecapa_similarity: Optional[float] = None,
        quality_score: Optional[float] = None,
        status: str = "queued",
        transcript_enc: str = "",
        composite_source_ids: str = "",
        audio_sha256: str = "",
        style: str = "",
    ) -> int:
        """ボイスクローン候補音声メタデータを登録"""
        uid = int(user_id)
        if uid <= 0:
            raise ValueError("user_id must be a positive integer")
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                INSERT INTO voice_clone_samples (
                    user_id, guild_id, session_id, source_type, rel_path,
                    duration_sec, ecapa_similarity, quality_score, status,
                    transcript_enc, composite_source_ids, audio_sha256, style
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    uid,
                    int(guild_id or 0),
                    str(session_id or ""),
                    str(source_type or "auto_vc"),
                    str(rel_path),
                    float(duration_sec or 0.0),
                    float(ecapa_similarity) if ecapa_similarity is not None else None,
                    float(quality_score) if quality_score is not None else None,
                    str(status or "queued"),
                    str(transcript_enc or ""),
                    str(composite_source_ids or ""),
                    str(audio_sha256 or ""),
                    str(style or ""),
                ),
            )
            await db.commit()
            return int(cur.lastrowid or 0)

    async def update_voice_clone_sample_transcript(
        self,
        user_id: int,
        sample_id: int,
        transcript_enc: str,
    ) -> bool:
        """遅延到着した Hayamimi 確定字幕を既存サンプルへ暗号化保存"""
        uid, sid = int(user_id), int(sample_id)
        if uid <= 0 or sid <= 0:
            return False
        async with self.get_connection() as db:
            cur = await db.execute(
                "UPDATE voice_clone_samples SET transcript_enc = ? WHERE user_id = ? AND id = ?",
                (str(transcript_enc or ""), uid, sid),
            )
            await db.commit()
            return (cur.rowcount or 0) > 0

    async def list_voice_clone_samples(
        self,
        user_id: int,
        status: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """指定ユーザーのボイスクローン候補サンプル一覧を取得"""
        uid = int(user_id)
        if uid <= 0:
            return []
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            if status:
                sql = (
                    "SELECT id, user_id, guild_id, session_id, source_type, rel_path, "
                    "duration_sec, ecapa_similarity, quality_score, status, "
                    "transcript_enc, composite_source_ids, audio_sha256, style, created_at "
                    "FROM voice_clone_samples WHERE user_id = ? AND status = ? ORDER BY id DESC"
                )
                params: Tuple[Any, ...] = (uid, str(status))
            else:
                sql = (
                    "SELECT id, user_id, guild_id, session_id, source_type, rel_path, "
                    "duration_sec, ecapa_similarity, quality_score, status, "
                    "transcript_enc, composite_source_ids, audio_sha256, style, created_at "
                    "FROM voice_clone_samples WHERE user_id = ? ORDER BY id DESC"
                )
                params = (uid,)
            async with db.execute(sql, params) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def reset_guild_user_clone_speaker(
        self,
        guild_id: int,
        user_id: int,
        fallback_speaker: str = "nanami",
    ) -> int:
        """指定ギルドのクローン話者設定を既定話者へリセット (他ギルドにクローン設定が無ければグローバルも解除)"""
        gid = int(guild_id)
        uid = int(user_id)
        prefix_like = f"{CLONE_SPEAKER_PREFIX}%"
        reset_count = 0
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                UPDATE guild_user_settings
                SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE guild_id = ? AND user_id = ? AND speaker_id LIKE ?
                """,
                (fallback_speaker, gid, uid, prefix_like),
            )
            reset_count += cur.rowcount or 0
            async with db.execute(
                "SELECT COUNT(*) FROM guild_user_settings WHERE user_id = ? AND speaker_id LIKE ?",
                (uid, prefix_like),
            ) as ccur:
                remaining_row = await ccur.fetchone()
                remaining = int(remaining_row[0]) if remaining_row else 0
            if remaining == 0:
                gcur = await db.execute(
                    """
                    UPDATE user_settings
                    SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ? AND speaker_id LIKE ?
                    """,
                    (fallback_speaker, uid, prefix_like),
                )
                reset_count += gcur.rowcount or 0
            await db.commit()
        if reset_count > 0:
            self.invalidate_user_cache(user_id=uid)
        return reset_count

    async def revoke_and_purge_voice_clone_db(
        self,
        user_id: int,
        fallback_speaker: str = "nanami",
    ) -> Dict[str, Any]:
        """同意撤回・削除時に DEK 破棄・epoch インクリメント・サンプル全削除・話者リセットを冪等に実行"""
        uid = int(user_id)
        if uid <= 0:
            return {"epoch": 0, "deleted_samples": 0, "reset_settings": 0}
        prefix_like = f"{CLONE_SPEAKER_PREFIX}%"
        owner_spk = f"{CLONE_SPEAKER_PREFIX}{uid}"
        affected_users: set[int] = {uid}
        async with self.get_connection() as db:
            cur_s = await db.execute("DELETE FROM voice_clone_samples WHERE user_id = ?", (uid,))
            deleted_samples = cur_s.rowcount or 0
            await db.execute("DELETE FROM voice_clone_shares WHERE owner_user_id = ? OR grantee_user_id = ?", (uid, uid))
            await db.execute("DELETE FROM voice_clone_usage_audit WHERE owner_user_id = ? OR grantee_user_id = ?", (uid, uid))
            await db.execute(
                """
                INSERT INTO voice_clone_profiles (
                    user_id, status, consent_version, consented_at, revoked_at,
                    auto_collect_enabled, wrapped_dek, reference_rel_path,
                    reference_sha256, embedding_enc, session_match_count,
                    last_session_id, epoch, share_mode, share_epoch,
                    share_consent_version, cloud_consent_version, cloud_inference_allowed,
                    created_at, updated_at
                )
                VALUES (?, 'revoked', '', NULL, CURRENT_TIMESTAMP, 0, '', '', '', '', 0, '', 1, 'private', 1, '', '', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    status = 'revoked',
                    revoked_at = CURRENT_TIMESTAMP,
                    auto_collect_enabled = 0,
                    wrapped_dek = '',
                    reference_rel_path = '',
                    reference_sha256 = '',
                    embedding_enc = '',
                    session_match_count = 0,
                    last_session_id = '',
                    share_mode = 'private',
                    share_epoch = voice_clone_profiles.share_epoch + 1,
                    share_consent_version = '',
                    cloud_consent_version = '',
                    cloud_inference_allowed = 0,
                    epoch = voice_clone_profiles.epoch + 1,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (uid,),
            )
            async with db.execute(
                "SELECT epoch FROM voice_clone_profiles WHERE user_id = ?",
                (uid,),
            ) as ecur:
                erow = await ecur.fetchone()
                new_epoch = int(erow[0]) if erow else 1
            async with db.execute(
                "SELECT DISTINCT user_id FROM guild_user_settings WHERE (user_id = ? AND speaker_id LIKE ?) OR speaker_id = ?",
                (uid, prefix_like, owner_spk),
            ) as ucur1:
                for r in await ucur1.fetchall():
                    affected_users.add(int(r[0]))
            async with db.execute(
                "SELECT DISTINCT user_id FROM user_settings WHERE (user_id = ? AND speaker_id LIKE ?) OR speaker_id = ?",
                (uid, prefix_like, owner_spk),
            ) as ucur2:
                for r in await ucur2.fetchall():
                    affected_users.add(int(r[0]))
            cur_gu = await db.execute(
                """
                UPDATE guild_user_settings
                SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE (user_id = ? AND speaker_id LIKE ?) OR speaker_id = ?
                """,
                (fallback_speaker, uid, prefix_like, owner_spk),
            )
            cur_u = await db.execute(
                """
                UPDATE user_settings
                SET speaker_id = ?, updated_at = CURRENT_TIMESTAMP
                WHERE (user_id = ? AND speaker_id LIKE ?) OR speaker_id = ?
                """,
                (fallback_speaker, uid, prefix_like, owner_spk),
            )
            reset_settings = (cur_gu.rowcount or 0) + (cur_u.rowcount or 0)
            await db.commit()
        for au in affected_users:
            self.invalidate_user_cache(user_id=au)
        return {
            "epoch": new_epoch,
            "deleted_samples": deleted_samples,
            "reset_settings": reset_settings,
        }

    async def list_active_or_collecting_voice_clone_user_ids(self) -> List[int]:
        """active / collecting / pending_approval のボイスクローンユーザー ID 一覧を返す"""
        async with self.get_connection() as db:
            async with db.execute(
                """
                SELECT user_id FROM voice_clone_profiles
                WHERE status IN ('collecting', 'pending_approval', 'active')
                """
            ) as cur:
                rows = await cur.fetchall()
                # カスタム音声は人ではないので、退出者の照合・削除の対象にしない
                return [int(r[0]) for r in rows if r and r[0] and not is_custom_voice_id(r[0])]

    async def create_voice_clone_report(
        self,
        target_user_id: int,
        reporter_user_id: int,
        guild_id: int,
        reason: str,
    ) -> int:
        """ボイスクローンに関する第三者通報を記録"""
        clean_reason = str(reason or "").strip()[:500]
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                INSERT INTO voice_clone_reports (target_user_id, reporter_user_id, guild_id, reason, status)
                VALUES (?, ?, ?, ?, 'open')
                """,
                (int(target_user_id), int(reporter_user_id), int(guild_id or 0), clean_reason),
            )
            await db.commit()
            return int(cur.lastrowid or 0)

    async def get_voice_clone_admin_stats(self) -> Dict[str, int]:
        """管理者向けボイスクローン利用状況・未処理通報サマリーを取得"""
        stats = {
            "total": 0,
            "active": 0,
            "pending_approval": 0,
            "collecting": 0,
            "revoked": 0,
            "open_reports": 0,
        }
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT status, COUNT(*) FROM voice_clone_profiles "
                "WHERE user_id NOT IN (SELECT id FROM custom_voices) GROUP BY status"
            ) as cur:
                rows = await cur.fetchall()
            for st, cnt in rows:
                c_int = int(cnt or 0)
                stats["total"] += c_int
                if st in ("active", "pending_approval", "collecting", "revoked"):
                    stats[st] = c_int
            async with db.execute(
                "SELECT COUNT(*) FROM voice_clone_reports WHERE status = 'open'"
            ) as rcur:
                rrow = await rcur.fetchone()
                stats["open_reports"] = int(rrow[0]) if rrow else 0
        return stats

    async def list_voice_clone_reports(
        self,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """ボイスクローン通報一覧を取得 (管理者 UI 用)"""
        lim = max(1, min(500, int(limit or 100)))
        async with self.get_connection() as db:
            db.row_factory = aiosqlite.Row
            if status:
                sql = (
                    "SELECT id, target_user_id, reporter_user_id, guild_id, reason, status, created_at, resolved_at "
                    "FROM voice_clone_reports WHERE status = ? ORDER BY id DESC LIMIT ?"
                )
                params: Tuple[Any, ...] = (str(status), lim)
            else:
                sql = (
                    "SELECT id, target_user_id, reporter_user_id, guild_id, reason, status, created_at, resolved_at "
                    "FROM voice_clone_reports ORDER BY id DESC LIMIT ?"
                )
                params = (lim,)
            async with db.execute(sql, params) as cur:
                rows = await cur.fetchall()
                return [dict(r) for r in rows]

    async def resolve_voice_clone_report(
        self,
        report_id: int,
        status: str = "resolved",
    ) -> Optional[Dict[str, Any]]:
        """ボイスクローン通報のステータスを解決/却下へ更新"""
        allowed = {"open", "resolved", "dismissed"}
        st = str(status or "resolved").strip().lower()
        if st not in allowed:
            raise ValueError(f"Invalid report status: {st}")
        rid = int(report_id)
        async with self.get_connection() as db:
            cur = await db.execute(
                """
                UPDATE voice_clone_reports
                SET status = ?, resolved_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (st, rid),
            )
            await db.commit()
            if (cur.rowcount or 0) == 0:
                return None
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT id, target_user_id, reporter_user_id, guild_id, reason, status, created_at, resolved_at "
                "FROM voice_clone_reports WHERE id = ?",
                (rid,),
            ) as rcur:
                row = await rcur.fetchone()
                return dict(row) if row else None

    async def acquire_voice_clone_collect_lock(
        self,
        user_id: int,
        bot_index: int,
        guild_id: int,
        session_id: str,
        ttl_sec: float = 120.0,
    ) -> bool:
        """マルチ Bot 環境での同一ユーザー重複収集を排他する DB ロックを取得・延長"""
        uid = int(user_id)
        bidx = int(bot_index)
        gid = int(guild_id)
        sid = str(session_id or "")
        now = time.time()
        expires = now + max(10.0, float(ttl_sec or 120.0))
        async with self.get_connection() as db:
            async with db.execute(
                "SELECT bot_index, session_id, expires_at FROM voice_clone_collect_locks WHERE user_id = ?",
                (uid,),
            ) as cur:
                row = await cur.fetchone()
            if row is not None:
                cur_bot, cur_sid, cur_exp = int(row[0]), str(row[1]), float(row[2] or 0.0)
                if cur_exp > now and not (cur_bot == bidx and cur_sid == sid):
                    return False
                await db.execute(
                    """
                    UPDATE voice_clone_collect_locks
                    SET bot_index = ?, guild_id = ?, session_id = ?, expires_at = ?
                    WHERE user_id = ?
                    """,
                    (bidx, gid, sid, expires, uid),
                )
            else:
                await db.execute(
                    """
                    INSERT OR IGNORE INTO voice_clone_collect_locks (user_id, bot_index, guild_id, session_id, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (uid, bidx, gid, sid, expires),
                )
                async with db.execute(
                    "SELECT bot_index, session_id FROM voice_clone_collect_locks WHERE user_id = ?",
                    (uid,),
                ) as ccur:
                    check = await ccur.fetchone()
                if not check or int(check[0]) != bidx or str(check[1]) != sid:
                    await db.commit()
                    return False
            await db.commit()
            return True

    async def release_voice_clone_collect_lock(
        self,
        user_id: int,
        bot_index: int,
        session_id: Optional[str] = None,
    ) -> None:
        """保持中の収集ロックを解放"""
        uid = int(user_id)
        bidx = int(bot_index)
        async with self.get_connection() as db:
            if session_id:
                await db.execute(
                    "DELETE FROM voice_clone_collect_locks WHERE user_id = ? AND bot_index = ? AND session_id = ?",
                    (uid, bidx, str(session_id)),
                )
            else:
                await db.execute(
                    "DELETE FROM voice_clone_collect_locks WHERE user_id = ? AND bot_index = ?",
                    (uid, bidx),
                )
            await db.commit()







