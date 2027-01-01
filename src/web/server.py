import os
import re
import json
import time
import logging
import asyncio
import urllib.parse
from urllib.parse import urlparse
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple, Sequence, Callable, Awaitable
from collections import deque
from dataclasses import asdict
import aiosqlite
import sqlite3
import gzip
import zipfile
import hmac
import wave
import shutil
import base64
import secrets
from datetime import datetime, timezone
import socket
import io
import tarfile
import hashlib
import ipaddress
import uuid
import tempfile
import py_compile
import aiohttp
from src.utils.worker_auth import agent_auth_headers, configure_agent_auth
from src.utils import runtime_image

# Worker の VOICEVOX ENGINE イメージ (版を固定して、配布タグの更新停止に気付けない事態を防ぐ)。
# 版を上げるときはここを変更し TARGET_MANIFEST_VERSION も上げると、全 Worker が順に再構成される。
# setup-worker.sh / setup-worker.ps1 / agent.py の既定値も揃えること (tests/test_voicevox_engine_image.py で検査)
VOICEVOX_ENGINE_VERSION = "0.26.2"
VOICEVOX_ENGINE_IMAGE_GPU = f"voicevox/voicevox_engine:nvidia-{VOICEVOX_ENGINE_VERSION}"
VOICEVOX_ENGINE_IMAGE_CPU = f"voicevox/voicevox_engine:cpu-{VOICEVOX_ENGINE_VERSION}"
from aiohttp import web
import discord

from src.config import AppConfig, reload_config, TTSNodeConfig
from src.stt.hayamimi_client import normalize_hayamimi_lang
from src.stt.hayamimi_deployer import (
    HAYAMIMI_CONTAINER_NAME,
    HAYAMIMI_DEFAULT_IMAGE,
    HAYAMIMI_DEFAULT_PORT,
    HAYAMIMI_MIN_AGENT_VERSION,
    HayamimiLocalDeployer,
    validate_hayamimi_image_ref,
)
from src.database import (
    Database, clamp_max_silence, normalize_auto_join_pairs, VOLUNTEER_TOKEN_PREFIX,
    CLUSTER_WORKER_TOKEN_PREFIX, STANDBY_HA_TOKEN_PREFIX
)
from src.cache_manager import CacheManager
from src.tts.voice_clone_client import VOICE_CLONE_STARTING_MESSAGE
from src.tts.manager import TTSManager, get_audio_with_meta
from src.tts.coeiroink_models import CoeiroinkModelManager
from src.tts.mycoeiroink import MyCoeiroinkManager
from src.version import BUILD_VERSION, BUILD_DATE, AGENT_VERSION, sync_agent_py_version
from src.utils.async_task import safe_create_task
from src.utils.latency_tracker import latency_tracker
from src.utils.latency_profiler import latency_profiler
from src.utils.alert_service import alert_service, SEVERITY_INFO, CATEGORY_BOT
from src.utils.worker_log_collector import worker_log_collector
from src.utils.model_manifest import build_all_models_summary, build_model_manifest
from src.utils.voice_clone_policy import authorize_clone_use
from src.web.custom_voice_api import CustomVoiceApiMixin
from src.web.sound_effect_api import SoundEffectApiMixin
from src.utils.voice_clone_composite import (
    COMPOSITE_SOURCE_TYPES,
    SINGLE_SOURCE_TYPES,
    parse_composite_source_ids,
)
from src.utils.voice_clone_crypto import validate_user_relative_file
from src.utils.voice_clone_crypto import (
    derive_voice_clone_node_secret,
    CLONE_PROVIDER,
    VoiceCloneCrypto,
    is_clone_owner,
    is_clone_speaker_id,
    is_custom_voice_id,
    parse_clone_owner_id,
    make_clone_speaker_id,
    provision_local_kek,
    remove_local_kek,
)
from src.utils.voice_clone_storage import (
    load_encrypted_audio_blob,
    purge_user_voice_clone_all,
    save_encrypted_audio_blob,
    set_laugh_enabled,
)
from src.tts.emotion import CURRENT_MOOD, TENSION_LABELS, normalize_tension, resolve_mood
from src.tts.laugh import LAUGH_SOURCE_TYPE

_CLONE_PREVIEW_ALLOWLIST = frozenset({
    "こんにちは！これはテスト読み上げです。",
    "こんにちは！これはマイボイスのテスト読み上げです。",
    "こんにちは！超低遅延で自然な音声をお届けします。",
    "おはよう、今日もよろしくね。",
})
from src.utils.text_cleaner import TextCleaner
from src.cogs.vc_handler import QueueItem
import src.tts.node_pool as node_pool
from src.tts.node_pool import (
    background_synthesis,
    register_dynamic_coeiroink_models,
    DRAINING_HOSTS,
    get_all_tier_routing_orders,
    DEFAULT_TIER_ROUTING_ORDER,
    SUPPORTED_ROUTING_ENGINES,
    TIER_METADATA,
    save_tier_routing_to_disk,
)
from src.tts.ws_node_adapter import WSWorkerNode
from src.tts.modal_node import (
    ModalServerlessNode,
    current_utc_year_month,
    ALLOWED_MODAL_ENGINES,
    ALLOWED_MODAL_GPUS,
    ALLOWED_ROUTING_MODES,
    ALLOWED_SYNC_MODES,
    DEFAULT_MODAL_ENGINES,
    DEFAULT_MONTHLY_BUDGET_USD,
    validate_modal_endpoint_url,
)
from src.cloud.modal_app_template import MODAL_APP_TEMPLATE_VERSION
from src.cloud.modal_deployer import ModalDeployer, sanitize_modal_output
from src.tts.protocols.worker_protocol import unpack_binary_chunk, HeartbeatMessage
from src.utils.avatar_manager import get_avatar_path, has_avatar
from src.utils.security import validate_safe_worker_ip, sanitize_worker_ip, validate_safe_path, is_safe_model_name, sanitize_filename, is_private_or_local_ip
from src.utils.system_info import get_host_system_info
from .auth import DiscordAuth

logger = logging.getLogger(__name__)


# コンテナ内部 (update.sh の docker compose exec) から運用 API を呼ぶための内部トークン。
# バインドマウントされないコンテナ内の /tmp に 0600 で保存するため、読めるのはコンテナに入れる者 (= 既に全権限を持つ者) だけ
INTERNAL_TOKEN_FILE = os.getenv("TTSBOT_INTERNAL_TOKEN_FILE", "/tmp/ttsbot-internal-token")
INTERNAL_TOKEN_HEADER = "X-TTSBot-Internal-Token"


def _version_is_newer(remote: str, local: str) -> bool:
    """"3.12.0" 形式のバージョン比較 (remote > local)"""
    try:
        r_parts = [int(x) for x in str(remote).split(".")]
        l_parts = [int(x) for x in str(local).split(".")]
        return r_parts > l_parts
    except Exception:
        return False


class WebServer(CustomVoiceApiMixin, SoundEffectApiMixin):
    @property
    def bot(self):
        if getattr(self, "_bot", None):
            return self._bot
        if self.bot_pool:
            return self.bot_pool.get_main_bot()
        return None

    @bot.setter
    def bot(self, val):
        self._bot = val

    def __init__(
        self,
        bot,
        config: AppConfig,
        database: Database,
        cache_manager: CacheManager,
        tts_manager: TTSManager,
        bot_pool=None,
        disaster_service=None
    ):
        self._bot = bot
        self.config = config
        self.db = database
        self.cache_manager = cache_manager
        self.tts_manager = tts_manager
        self.bot_pool = bot_pool
        self.disaster_service = disaster_service
        self.worker_ws_connections: Dict[str, Any] = {}
        self.worker_ws_pending_requests: Dict[str, Any] = {}
        self.coeiroink_model_manager = CoeiroinkModelManager()
        self.mycoeiroink = MyCoeiroinkManager()
        self.auth = DiscordAuth(
            client_id=config.discord_client_id,
            client_secret=config.discord_client_secret,
            redirect_uri=config.discord_redirect_uri,
            session_secret=config.web_session_secret,
            bot=bot,
            bot_provider=lambda: self.bot
        )
        # Discord API レートリミット対策キャッシュ ((guild_id, user_id) -> (timestamp, Optional[discord.Member]))
        self._member_cache: Dict[Tuple[int, int], Tuple[float, Optional[discord.Member]]] = {}
        # ユーザーキャッシュ (user_id -> (timestamp, Optional[discord.User]))
        self._user_cache: Dict[int, Tuple[float, Optional[discord.User]]] = {}
        # WebUI API レート制限用スライディングバッファ
        self._rate_limits: Dict[str, deque] = {}
        self._webhook_rate: Dict[str, deque] = {}  # webhook_id -> 受付時刻 (Webhook 単位のレート制限)
        self._rate_limit_cleanup_counter = 0
        self._failed_password_attempts: Dict[str, List[float]] = {}
        self._cached_stats_data: Optional[Dict[str, Any]] = None
        self._cached_stats_time: float = 0.0
        # Worker ノード別時系列メトリクス履歴 (nodeKey -> deque[dict])
        self.workers_metrics_history: Dict[str, deque] = {}
        self.workers_latest_resources: Dict[str, Dict[str, Any]] = {}
        # Phase 4: ピギーバック自動更新 調停状態管理 (1台ずつドレイン・更新)
        self.TARGET_MANIFEST_VERSION = "2026.12.28.3"
        self.PIGGYBACK_UPDATE_TIMEOUT = 900.0  # 15分タイムアウト
        self.PIGGYBACK_MIN_AGENT_VERSION = "3.12.0"  # update_available に対応した最初の Agent バージョン
        # これより古い Agent は構成再適用 (エンジン削除→再ビルド) 中も Watchdog が止まらず、旧イメージから
        # エンジンを復元してしまう。古い Agent にはまず Agent のみを更新させ、新 Agent で構成を再適用させる
        # (3.15.10: VOICEVOX ENGINE の版上げ後に旧イメージを片付ける処理を、構成再適用より先に配る)
        # (3.15.11: トンネル / WAN 経由でもマニフェストを取得できるよう Worker トークンを付ける)
        self.FULL_RECONFIG_MIN_AGENT_VERSION = "3.15.14"
        self._piggyback_stage = None
        self._piggyback_cooldown_until: Dict[str, float] = {}  # ホストIP -> 再許可可能になる時刻
        self._piggyback_updating_host: Optional[str] = None
        self._piggyback_updating_at: float = 0.0
        # static/agent.py の定義バージョンを src.version.AGENT_VERSION と自動同期
        try:
            sync_agent_py_version()
        except Exception as _sync_err:
            logger.debug(f"[AgentSync] sync_agent_py_version notice: {_sync_err}")
        # チャンク分割アップロード (最大50MB/パート) を許容しつつ、単発巨大ボディによるOOM DoSを防止するため 64MB に制限
        self.app = web.Application(
            client_max_size=64 * 1024 * 1024,
            middlewares=[self._security_and_rate_limit_middleware]
        )
        self._start_time = time.time()
        self.master_instance_id = self._load_or_create_master_instance_id()
        self._previous_secret_warned: Dict[str, float] = {}
        self.volunteer_ws_by_token: Dict[str, set] = {}
        self.modal_deployer = ModalDeployer()
        self.hayamimi_deployer = HayamimiLocalDeployer()
        self._modal_deploy_tasks: Dict[str, asyncio.Task] = {}
        self._modal_jobs: set = set()  # デプロイ・同期・停止・撤去の実行中ワーカー (二重実行防止)
        self._modal_resume_attempts: Dict[str, float] = {}
        self._modal_auto_update_cooldown: Dict[str, float] = {}
        self._modal_auto_update_checked_marker: Dict[str, float] = {}
        if tts_manager is not None:
            tts_manager.modal_resume_handler = self.resume_budget_paused_modal_workers
            tts_manager.modal_idle_update_handler = self.check_and_auto_update_modal_workers
        self._worker_settings_cache: Optional[Dict[str, Dict[str, Any]]] = None
        # 使わないエンジン {node_key: {engine: "paused" | "removed"}} (同期処理から参照するための写し)
        self._engine_states: Dict[str, Dict[str, str]] = {}
        # Master → Agent 呼び出しに付与する共有トークン (入れ替えに追従するため設定から都度取得)
        configure_agent_auth(lambda: getattr(self.config, "worker_shared_secret", ""))
        self.ha_slaves: Dict[str, Dict[str, Any]] = {}
        self.ha_revoked_nodes: set = set()
        self.ha_nodes_file = Path(self.config.db_path).parent / "ha_manager_nodes.json"
        self._load_ha_nodes()
        self.cluster_workers_file = Path(self.config.db_path).parent / "cluster_workers.json"
        self.cluster_workers: Dict[str, Dict[str, Any]] = {}
        self._load_cluster_workers()
        self._restore_cluster_workers_to_pool()
        self.ha_force_update_time: float = 0.0
        self.ha_slave_force_update_nodes: Dict[str, float] = {}
        self.ha_force_cache_sync_time: float = 0.0
        self.ha_slave_force_cache_sync_nodes: Dict[str, float] = {}
        self.ha_slave_delivered_cache_sync_nodes: Dict[str, float] = {}
        self._code_hash_cache = None
        self._code_hash_cache_time = 0.0
        self._ha_snapshot_lock = asyncio.Lock()
        self._ha_snapshot_cache: Dict[str, Any] = {}
        self._syncing_models: set = set()
        self._model_sync_cooldowns: Dict[str, float] = {}
        # WAN (Cloudflare Tunnel 100MB 上限) 越しのモデル分割アップロード: upload_id -> 状態
        self._chunked_uploads: Dict[str, Dict[str, Any]] = {}
        self._worker_reachability_cache: Dict[Tuple[str, int, str], Tuple[float, bool]] = {}
        # 直接到達性プローブの連続失敗回数 (一過性のタイムアウトで WS トンネルへ切り替わるのを防ぐヒステリシス)
        self._worker_reachability_fail_streak: Dict[Tuple[str, int, str], int] = {}
        self.REACHABILITY_FAIL_THRESHOLD = 3
        self.runner: Optional[web.AppRunner] = None
        self.site: Optional[web.TCPSite] = None
        if getattr(self.config, "admin_password", ""):
            self.auth.set_admin_password_fingerprint(self.config.admin_password, require_match=False)
        self._setup_routes()

    def _load_ha_nodes(self):
        try:
            if self.ha_nodes_file.exists():
                data = json.loads(self.ha_nodes_file.read_text(encoding="utf-8"))
                self.ha_slaves = data.get("slaves", {})
                self.ha_revoked_nodes = set(data.get("revoked_node_ids", []))
        except Exception as e:
            logger.error(f"[HA] Failed to load ha_manager_nodes.json: {e}")

    def _save_ha_nodes(self, force: bool = False):
        now = time.time()
        if not force and (now - getattr(self, "_last_ha_nodes_save_time", 0.0)) < 60.0:
            return
        try:
            data = {
                "slaves": self.ha_slaves,
                "revoked_node_ids": list(self.ha_revoked_nodes)
            }
            self.ha_nodes_file.parent.mkdir(parents=True, exist_ok=True)
            self.ha_nodes_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            self._last_ha_nodes_save_time = now
        except Exception as e:
            logger.error(f"[HA] Failed to save ha_manager_nodes.json: {e}")

    def _load_cluster_workers(self):
        """ディスクから登録済みクラスタWorker情報を復元"""
        try:
            if self.cluster_workers_file.exists():
                data = json.loads(self.cluster_workers_file.read_text(encoding="utf-8"))
                self.cluster_workers = data.get("workers", {})
                logger.info(f"📂 [WorkerPersistence] Loaded {len(self.cluster_workers)} cluster worker(s) from disk.")
        except Exception as e:
            logger.error(f"[WorkerPersistence] Failed to load cluster_workers.json: {e}")

    def _save_cluster_workers(self, force: bool = False):
        """登録済みクラスタWorker情報をディスクへアトミック保存 (ハートビート時はスロットリング適用)"""
        now = time.time()
        if not force and (now - getattr(self, "_last_cluster_workers_save_time", 0.0)) < 30.0:
            return
        try:
            data = {"workers": self.cluster_workers}
            self.cluster_workers_file.parent.mkdir(parents=True, exist_ok=True)
            self.cluster_workers_file.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            self._last_cluster_workers_save_time = now
        except Exception as e:
            logger.error(f"[WorkerPersistence] Failed to save cluster_workers.json: {e}")

    def _restore_cluster_workers_to_pool(self):
        """Master起動時に永続化されたクラスタWorkerをTTSNodePoolへ先行投入 (再起動直後の消失・空表示を防止)"""
        if not self.cluster_workers or not self.tts_manager:
            return
        restored = 0
        for node_id, wdata in self.cluster_workers.items():
            try:
                ip = wdata.get("ip")
                engines = wdata.get("engines", {})
                specs = wdata.get("specs", {})
                if wdata.get("owner_name") and not specs.get("owner_name"):
                    specs["owner_name"] = wdata["owner_name"]
                if not ip or not engines:
                    continue
                self._register_worker_internal(
                    node_id=node_id,
                    ip=ip,
                    specs=specs,
                    engines_data=engines,
                    node_name=wdata.get("node_name"),
                    agent_port=wdata.get("agent_port", 50030),
                    rsync_port=wdata.get("rsync_port", 8730),
                    initial_standby=True
                )
                restored += 1
            except Exception as e:
                logger.warning(f"[WorkerPersistence] Failed to restore worker '{node_id}': {e}")
        if restored > 0:
            logger.info(f"✨ [WorkerPersistence] Pre-restored {restored} cluster worker(s) into TTS node pools.")

    def _get_next_available_priority(self, exclude_node_id: str = "") -> int:
        """未割り当ての最小 Priority (1, 2, 3...) を計算"""
        used_priorities = {
            s.get("priority") for nid, s in self.ha_slaves.items()
            if nid != exclude_node_id and isinstance(s.get("priority"), int) and s.get("priority") > 0
        }
        p = 1
        while p in used_priorities:
            p += 1
        return p

    def _record_ha_slave_heartbeat(
        self,
        node_id: str,
        hostname: str,
        ip: str,
        is_sync: bool = False,
        user_agent: str = "",
        cpu_cores: int = 1,
        memory_gb: float = 0.0,
        os_name: str = "",
        requested_priority: Optional[int] = None,
        local_ip: str = "",
        docker_version: str = "",
        is_direct_verified: bool = False,
        direct_url: str = "",
        container_hostname: str = "",
        owner_name: str = "",
        owner_user_id: int = 0
    ):
        if not node_id:
            return
        now = time.time()
        clean_owner = owner_name.strip()[:100]
        if node_id not in self.ha_slaves:
            # 参加順または指定値に基づいて空き Priority を自動採番
            priority = requested_priority if (requested_priority and requested_priority > 0) else self._get_next_available_priority(node_id)
            self.ha_slaves[node_id] = {
                "node_id": node_id,
                "hostname": hostname,
                "container_hostname": container_hostname,
                "ip": ip,
                "local_ip": local_ip,
                "is_direct_verified": is_direct_verified,
                "direct_url": direct_url,
                "first_seen": now,
                "last_seen": now,
                "last_sync": now if is_sync else 0.0,
                "status": "online",
                "user_agent": user_agent,
                "priority": priority,
                "cpu_cores": cpu_cores,
                "memory_gb": memory_gb,
                "os_name": os_name,
                "docker_version": docker_version,
                "owner_name": clean_owner,
                "owner_user_id": int(owner_user_id or 0)
            }
            if owner_user_id > 0:
                asyncio.create_task(self.db.update_worker_owner(node_id, clean_owner, owner_user_id, owner_user_id=owner_user_id))
            self._save_ha_nodes(force=True)
        else:
            entry = self.ha_slaves[node_id]
            entry["hostname"] = hostname or entry.get("hostname", "unknown")
            if container_hostname:
                entry["container_hostname"] = container_hostname
            entry["ip"] = ip or entry.get("ip", "unknown")
            if local_ip:
                entry["local_ip"] = local_ip
            entry["is_direct_verified"] = is_direct_verified
            if direct_url:
                entry["direct_url"] = direct_url
            entry["last_seen"] = now
            if clean_owner:
                entry["owner_name"] = clean_owner
            if owner_user_id > 0:
                entry["owner_user_id"] = owner_user_id
                asyncio.create_task(self.db.update_worker_owner(node_id, clean_owner or entry.get("owner_name", ""), owner_user_id, owner_user_id=owner_user_id))
            if is_sync:
                entry["last_sync"] = now
            if node_id in self.ha_revoked_nodes:
                entry["status"] = "revoked"
            else:
                entry["status"] = "online"
            if user_agent:
                entry["user_agent"] = user_agent
            # priority が未設定の場合は補正
            if "priority" not in entry or not isinstance(entry["priority"], int) or entry["priority"] <= 0:
                entry["priority"] = self._get_next_available_priority(node_id)
            if cpu_cores > 0:
                entry["cpu_cores"] = cpu_cores
            if memory_gb > 0:
                entry["memory_gb"] = memory_gb
            if os_name:
                entry["os_name"] = os_name
            if docker_version:
                entry["docker_version"] = docker_version
            self._save_ha_nodes(force=False)

    async def _get_or_fetch_member(self, guild: discord.Guild, user_id: int) -> Optional[discord.Member]:
        """
        ギルドメンバーを取得。Botのメモリキャッシュ ➔ 内部キャッシュ ➔ Discord REST API の順で探索。
        404 (退出済み) もキャッシュして無駄な API リクエストによるレートリミットを防止する。
        """
        m = guild.get_member(user_id)
        if m:
            return m

        cache_key = (guild.id, user_id)
        now = time.time()
        if cache_key in self._member_cache:
            ts, cached_m = self._member_cache[cache_key]
            ttl = 600.0 if cached_m is not None else 1800.0
            if now - ts < ttl:
                return cached_m

        try:
            member = await guild.fetch_member(user_id)
            self._member_cache[cache_key] = (now, member)
            return member
        except Exception:
            self._member_cache[cache_key] = (now, None)
            return None

    async def _get_or_fetch_user(self, user_id: int) -> Optional[discord.User]:
        """
        Discord ユーザーを取得。内部キャッシュ ➔ Botキャッシュ ➔ fetch_user の順で探索。
        """
        if not self.bot:
            return None
        u = self.bot.get_user(user_id)
        if u:
            return u

        now = time.time()
        if user_id in self._user_cache:
            ts, cached_u = self._user_cache[user_id]
            ttl = 600.0 if cached_u is not None else 1800.0
            if now - ts < ttl:
                return cached_u

        try:
            user = await self.bot.fetch_user(user_id)
            self._user_cache[user_id] = (now, user)
            return user
        except Exception:
            self._user_cache[user_id] = (now, None)
            return None

    async def _resolve_discord_username(self, user_id: int) -> str:
        """Discord ユーザー ID から表示名を取得 (member_cache ➔ get_or_fetch_member ➔ get_or_fetch_user)"""
        if not user_id:
            return ""
        try:
            # 1. guild_member_cache DB から探索
            async with self.db.get_connection() as db:
                db.row_factory = aiosqlite.Row
                async with db.execute("SELECT display_name, username FROM guild_member_cache WHERE user_id = ? LIMIT 1", (user_id,)) as cur:
                    row = await cur.fetchone()
                    if row:
                        name = row["display_name"] or row["username"] or ""
                        clean = re.sub(r"^[【\[].*?[】\]]\s*", "", name).strip()
                        return clean or name

            # 2. bot ギルドから探索
            if self.bot and getattr(self.bot, "guilds", None):
                for guild in self.bot.guilds:
                    m = await self._get_or_fetch_member(guild, user_id)
                    if m:
                        clean = re.sub(r"^[【\[].*?[】\]]\s*", "", m.display_name).strip()
                        return clean or m.display_name

            # 3. fetch_user から探索
            u = await self._get_or_fetch_user(user_id)
            if u:
                return getattr(u, "global_name", None) or u.name or f"User-{user_id}"
        except Exception:
            pass
        return f"DiscordUser-{user_id}"

    async def _auto_bind_host_nodes_owner(self, user_info: Dict[str, Any], is_admin: bool = False):
        """
        Master (主系) およびホスト同居 Worker の所有者を自動バインドする (アイデア A & B ハイブリッド)
        優先順位:
          1. .env の DISCORD_OWNER_USER_ID が指定されている場合はそちらを最優先
          2. 未指定かつ Master の所有者が未設定 (owner_user_id=0) の場合、
             WebUI に初回ログインした管理者 Discord ユーザーで自動バインド
        """
        try:
            target_user_id = 0
            target_owner_name = ""

            env_owner_id = int(getattr(self.config, "discord_owner_user_id", 0) or 0)
            login_uid = int(user_info.get("id", 0) or user_info.get("user_id", 0) or 0)

            if env_owner_id > 0:
                target_user_id = env_owner_id
                if login_uid == env_owner_id:
                    name = user_info.get("global_name") or user_info.get("username") or ""
                    target_owner_name = re.sub(r"^[【\[].*?[】\]]\s*", "", name).strip() or name
                else:
                    target_owner_name = await self._resolve_discord_username(env_owner_id)
            elif is_admin and login_uid > 0:
                target_user_id = login_uid
                name = user_info.get("global_name") or user_info.get("username") or ""
                target_owner_name = re.sub(r"^[【\[].*?[】\]]\s*", "", name).strip() or name

            if not target_user_id or not target_owner_name:
                return

            w_settings = await self._worker_settings()
            master_st = w_settings.get("master_primary", {})
            current_master_uid = master_st.get("owner_user_id", 0)

            # Master 所有者の自動バインド判定
            # 未設定(0) または .env 指定と異なる場合に同期
            needs_master_update = (current_master_uid == 0) or (env_owner_id > 0 and current_master_uid != env_owner_id)
            if needs_master_update:
                await self.db.update_worker_owner("master_primary", target_owner_name, target_user_id, owner_user_id=target_user_id)
                logger.info(f"👑 [OwnerBind] Master ノードの所有者を Discord ユーザー「{target_owner_name}」({target_user_id}) にバインドしました。")

            # ホスト同居 Worker / 未設定クラスタワーカーへのバインド
            # 所有者が完全に未設定 (0 かつ名前も空) の初期ノードのみをバインド対象とする。
            # すでに誰か(別アカウント)の所有者情報が入っている外部ノードは絶対に上書きせず保護する
            for node_key in list(self.cluster_workers.keys()):
                cw_st = w_settings.get(node_key, {})
                cw_uid = cw_st.get("owner_user_id", 0)
                cw_name = (cw_st.get("owner_name") or "").strip()
                if cw_uid == 0 and not cw_name:
                    await self.db.update_worker_owner(node_key, target_owner_name, target_user_id, owner_user_id=target_user_id)
                    if node_key in self.cluster_workers:
                        self.cluster_workers[node_key]["owner_name"] = target_owner_name
                        self.cluster_workers[node_key]["owner_user_id"] = target_user_id
                    logger.info(f"🏢 [OwnerBind] 未設定クラスタワーカー '{node_key}' の所有者を「{target_owner_name}」({target_user_id}) にバインドしました。")

            self._save_cluster_workers()
            self._worker_settings_cache = None
        except Exception as e:
            logger.warning(f"⚠️ [OwnerBind] 自動バインド処理中に軽微な例外 (スキップ): {e}")

    async def _resolve_setup_token_from_request(self, request: web.Request, token_type: str) -> Optional[Dict[str, Any]]:
        """
        リクエストヘッダーまたはクエリからノードセットアップ用トークン (cwtok_... または hatok_...) を抽出し、
        DB照合して発行者 (所有者) 情報を返す。無効・失効時は None を返す。
        """
        token = ""
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:].strip()
        if not token:
            token = (
                request.headers.get("X-Worker-Token", "") or
                request.headers.get("X-HA-Secret", "") or
                request.headers.get("X-HA-Token", "") or
                request.query.get("token", "") or
                request.headers.get("X-Setup-Token", "")
            ).strip()

        if not token:
            return None

        prefix = STANDBY_HA_TOKEN_PREFIX if token_type == "standby" else CLUSTER_WORKER_TOKEN_PREFIX
        if not token.startswith(prefix):
            return None

        try:
            return await self.db.resolve_node_setup_token(token, token_type)
        except Exception as e:
            logger.warning(f"⚠️ [SetupToken] トークン照合中に例外: {e}")
            return None

    def _setup_routes(self):
        # ページ & スクリプト配信
        self.app.router.add_get("/", self.handle_index)
        self.app.router.add_get("/login", self.handle_login)
        self.app.router.add_get("/callback", self.handle_callback)
        self.app.router.add_get("/magic", self.handle_magic_login)
        self.app.router.add_get("/api/auth/magic", self.handle_magic_login)
        self.app.router.add_get("/logout", self.handle_logout)
        self.app.router.add_get("/setup-worker.sh", self.handle_setup_worker_sh)
        self.app.router.add_get("/static/setup-worker.sh", self.handle_setup_worker_sh)
        self.app.router.add_get("/setup-worker.ps1", self.handle_setup_worker_ps1)
        self.app.router.add_get("/static/setup-worker.ps1", self.handle_setup_worker_ps1)
        self.app.router.add_get("/setup-standby.sh", self.handle_setup_standby_sh)
        self.app.router.add_get("/setup-standby.ps1", self.handle_setup_standby_ps1)
        self.app.router.add_get("/update.sh", self.handle_update_sh)
        self.app.router.add_get("/docker-compose.yml", self.handle_docker_compose_yml)
        self.app.router.add_get("/docker-compose.slave.yml", self.handle_docker_compose_slave_yml)
        self.app.router.add_get("/portainer-stack.yml", self.handle_portainer_stack_yml)
        self.app.router.add_get("/static/agent.py", self.handle_worker_agent_script)

        # ボランティアWorkerツール配信 (全ユーザー向け)
        self.app.router.add_get("/volunteer/run_volunteer.bat", self.handle_volunteer_file)
        self.app.router.add_get("/volunteer/run_volunteer_gui.ps1", self.handle_volunteer_file)
        self.app.router.add_get("/volunteer/run_volunteer.sh", self.handle_volunteer_file)
        self.app.router.add_get("/volunteer/volunteer_worker.py", self.handle_volunteer_file)
        self.app.router.add_get("/volunteer/ttsbot-volunteer-worker.zip", self.handle_volunteer_zip)

        # 早耳 Live (Hayamimi) STT ゲーム連携ツール配信 & WebSocket API
        self.app.router.add_get("/stt/run.bat", self.handle_stt_file)
        self.app.router.add_get("/stt/hayamimi_game_bridge.py", self.handle_stt_file)
        self.app.router.add_get("/api/stt/stream", self.api_stt_stream)

        # API (認証必要)
        self.app.router.add_get("/api/me", self.api_get_me)
        self.app.router.add_post("/api/me/voice", self.api_update_voice)
        self.app.router.add_get("/api/me/voices_by_guild", self.api_get_user_guild_voices)
        self.app.router.add_post("/api/me/sync_voice", self.api_sync_voice)
        self.app.router.add_get("/api/me/dict", self.api_get_my_dict)
        self.app.router.add_post("/api/me/dict", self.api_upsert_my_dict)
        self.app.router.add_delete("/api/me/dict", self.api_delete_my_dict)
        self.app.router.add_delete("/api/me/dict/{word}", self.api_delete_my_dict)
        # 本人限定ボイスクローン & 通報・管理 API
        self.app.router.add_get("/api/me/voice_clone", self.api_get_my_voice_clone)
        self.app.router.add_get("/api/me/voice_clone/progress", self.api_get_my_voice_clone_progress)
        self.app.router.add_get("/api/me/voice_clone/shares", self.api_get_my_voice_clone_shares)
        self.app.router.add_post("/api/me/voice_clone/shares", self.api_set_my_voice_clone_shares)
        self.app.router.add_get("/api/voice_clone/share_policy", self.api_get_voice_clone_share_policy)
        self.app.router.add_post("/api/voice_clone/share_policy", self.api_set_voice_clone_share_policy)
        self.app.router.add_delete("/api/me/voice_clone/shares/{guild_id}/{grantee_id}", self.api_delete_my_voice_clone_share)
        self.app.router.add_post("/api/me/voice_clone/cloud_consent", self.api_set_my_voice_clone_cloud_consent)
        self.app.router.add_post("/api/admin/voice_clone/emergency_stop_sharing", self.api_admin_voice_clone_emergency_stop_sharing)
        self.app.router.add_post("/api/me/voice_clone/consent", self.api_voice_clone_consent)
        self.app.router.add_post("/api/me/voice_clone/autocollect", self.api_voice_clone_autocollect)
        self.app.router.add_post("/api/me/voice_clone/laugh", self.api_voice_clone_laugh)
        self.app.router.add_get("/api/me/voice_clone/tension", self.api_voice_clone_get_tension)
        self.app.router.add_post("/api/me/voice_clone/tension", self.api_voice_clone_set_tension)
        self.app.router.add_get("/api/me/voice_clone/sample/{sample_id}/audio", self.api_voice_clone_sample_audio)
        self.app.router.add_post("/api/me/voice_clone/approve", self.api_voice_clone_approve)
        self.app.router.add_post("/api/me/voice_clone/composite/rebuild", self.api_voice_clone_composite_rebuild)
        self.app.router.add_delete("/api/me/voice_clone/sample/{sample_id}", self.api_voice_clone_sample_delete)
        self.app.router.add_delete("/api/me/voice_clone", self.api_voice_clone_delete)
        self.app.router.add_post("/api/me/voice_clone/report", self.api_voice_clone_report)
        self.app.router.add_get("/api/admin/voice_clone/reports", self.api_admin_voice_clone_reports)
        self.app.router.add_post("/api/admin/voice_clone/reports/{report_id}/resolve", self.api_admin_resolve_voice_clone_report)
        self.app.router.add_get("/api/admin/voice_clone/overview", self.api_admin_voice_clone_overview)
        self.app.router.add_post("/api/admin/voice_clone/setup_key", self.api_admin_voice_clone_setup_key)
        self.app.router.add_post("/api/admin/voice_clone/config", self.api_admin_voice_clone_config)
        self.app.router.add_get("/api/admin/voice_clone/cloud", self.api_admin_voice_clone_cloud)
        self.app.router.add_post("/api/admin/voice_clone/cloud", self.api_admin_voice_clone_cloud)
        self.app.router.add_post("/api/admin/voice_clone/deploy", self.api_admin_voice_clone_deploy)
        self.app.router.add_post("/api/admin/voice_clone/stop", self.api_admin_voice_clone_stop)
        self.app.router.add_get("/api/admin/voice_clone/worker_status", self.api_admin_voice_clone_worker_status)
        self.app.router.add_get("/api/worker/voice_clone/bundle", self.api_worker_voice_clone_bundle)
        self.app.router.add_get("/api/worker/hayamimi/bundle", self.api_worker_hayamimi_bundle)
        self.app.router.add_get("/api/admin/hayamimi/overview", self.api_admin_hayamimi_overview)
        self.app.router.add_get("/api/admin/hayamimi/status", self.api_admin_hayamimi_status)
        self.app.router.add_post("/api/admin/hayamimi/deploy", self.api_admin_hayamimi_deploy)
        self.app.router.add_post("/api/admin/hayamimi/stop", self.api_admin_hayamimi_stop)
        self._register_custom_voice_routes(self.app.router)
        self._register_sound_effect_routes(self.app.router)
        self.app.router.add_post("/api/preview", self.api_preview_audio)
        self.app.router.add_get("/api/voices", self.api_get_voices)
        self.app.router.add_get("/api/guilds", self.api_get_guilds)
        self.app.router.add_get("/api/guilds/{guild_id}/roles", self.api_get_guild_roles)
        self.app.router.add_get("/api/guilds/{guild_id}/channels", self.api_get_guild_channels)
        self.app.router.add_get("/api/dict", self.api_get_dict)
        self.app.router.add_post("/api/dict", self.api_add_dict)
        self.app.router.add_put("/api/dict", self.api_update_dict)
        self.app.router.add_post("/api/dict/delete_batch", self.api_delete_dict_batch)
        self.app.router.add_delete("/api/dict/{word}", self.api_delete_dict)
        self.app.router.add_get("/api/english_dict", self.api_get_english_dict)
        self.app.router.add_post("/api/english_dict", self.api_upsert_english_dict)
        self.app.router.add_post("/api/english_dict/import_batch", self.api_import_english_dict_batch)
        self.app.router.add_post("/api/english_dict/preview", self.api_preview_english_dict)
        self.app.router.add_delete("/api/english_dict/{word}", self.api_delete_english_dict)
        self.app.router.add_get("/api/common_dict", self.api_get_common_dict)
        self.app.router.add_post("/api/common_dict", self.api_upsert_common_dict)
        self.app.router.add_post("/api/common_dict/import_batch", self.api_import_common_dict_batch)
        self.app.router.add_post("/api/common_dict/preview", self.api_preview_common_dict)
        self.app.router.add_delete("/api/common_dict", self.api_delete_common_dict)
        self.app.router.add_delete("/api/common_dict/{word}", self.api_delete_common_dict)
        self.app.router.add_get("/api/ng", self.api_get_ng)
        self.app.router.add_post("/api/ng", self.api_add_ng)
        self.app.router.add_post("/api/ng/delete_batch", self.api_delete_ng_batch)
        self.app.router.add_delete("/api/ng/{word}", self.api_delete_ng)
        self.app.router.add_post("/api/ng/import_preset", self.api_import_ng_preset)
        self.app.router.add_post("/api/dict/import_users", self.api_import_users)
        self.app.router.add_post("/api/dict/import_batch", self.api_import_dict_batch)
        self.app.router.add_get("/api/dict/ai/suggestions", self.api_get_ai_suggestions)
        self.app.router.add_post("/api/dict/ai/suggestions/{id}/approve", self.api_approve_ai_suggestion)
        self.app.router.add_post("/api/dict/ai/suggestions/{id}/reject", self.api_reject_ai_suggestion)
        self.app.router.add_delete("/api/dict/ai/suggestions/{id}", self.api_delete_ai_suggestion)
        self.app.router.add_get("/api/config", self.api_get_config)
        self.app.router.add_post("/api/config", self.api_update_config)
        self.app.router.add_post("/api/config/reload", self.api_reload_config)
        self.app.router.add_get("/api/stats", self.api_get_stats)
        self.app.router.add_post("/api/cache/purge", self.api_purge_cache)
        self.app.router.add_post("/api/cache/scan", self.api_scan_cache)
        self.app.router.add_get("/api/cache/stats/summary", self.api_get_cache_stats_summary)
        self.app.router.add_get("/api/cache/files", self.api_list_cache_files)
        self.app.router.add_get("/api/cache/audio/{target}/{filename}", self.api_get_cache_audio)
        self.app.router.add_delete("/api/cache/file/{target}/{filename}", self.api_delete_cache_file)
        self.app.router.add_post("/api/cache/delete_batch", self.api_delete_cache_files_batch)
        self.app.router.add_get("/api/system/models/status", self.api_get_models_status)
        self.app.router.add_post("/api/system/models/update", self.api_trigger_model_update)
        self.app.router.add_get("/api/system/models/progress", self.api_get_model_progress)
        self.app.router.add_get("/api/system/metrics", self.api_get_system_metrics)
        self.app.router.add_get("/api/system/profiler/stats", self.api_get_profiler_stats)
        self.app.router.add_post("/api/system/latency/reset", self.api_reset_latency)
        self.app.router.add_get("/api/system/latency/incidents", self.api_get_latency_incidents)
        self.app.router.add_get("/api/mycoeiroink/list", self.api_get_mycoeiroink_list)
        self.app.router.add_post("/api/mycoeiroink/sync", self.api_sync_mycoeiroink)
        self.app.router.add_get("/api/mycoeiroink/character/{uuid}", self.api_get_mycoeiroink_character)
        self.app.router.add_post("/api/mycoeiroink/install_auto", self.api_install_auto_mycoeiroink)
        self.app.router.add_post("/api/mycoeiroink/upload", self.api_upload_mycoeiroink_zip)
        self.app.router.add_post("/api/mycoeiroink/upload/chunk", self.api_upload_mycoeiroink_chunk)
        self.app.router.add_get("/api/character_terms", self.api_get_character_terms)
        # 外部 Webhook: 受け付けた文を指定 VC で読み上げ (受付はトークン認証、管理は WebUI のサーバー管理権限)
        self.app.router.add_post("/api/webhook/{webhook_id}", self.api_webhook_receive)
        self.app.router.add_get("/api/webhooks", self.api_list_webhooks)
        self.app.router.add_post("/api/webhooks", self.api_create_webhook)
        self.app.router.add_put("/api/webhooks/{webhook_id}", self.api_update_webhook)
        self.app.router.add_delete("/api/webhooks/{webhook_id}", self.api_delete_webhook)
        self.app.router.add_post("/api/webhooks/{webhook_id}/rotate", self.api_rotate_webhook_token)
        self.app.router.add_post("/api/disaster/test", self.api_trigger_disaster_test)
        self.app.router.add_post("/api/disaster/config", self.api_update_disaster_config)
        self.app.router.add_get("/api/logs", self.api_get_logs)
        self.app.router.add_get("/api/admin/guild_users", self.api_admin_get_guild_users)
        self.app.router.add_put("/api/admin/guild_users/{user_id}", self.api_admin_update_guild_user)
        self.app.router.add_delete("/api/admin/guild_users/{user_id}", self.api_admin_delete_guild_user)
        self.app.router.add_get("/api/avatar/{user_id}", self.api_get_avatar)

        # Worker ノード管理 API (認証不要 - LAN内Workerからの自動登録用)
        self.app.router.add_post("/api/worker/register", self.api_worker_register)
        self.app.router.add_post("/api/worker/heartbeat", self.api_worker_heartbeat)
        self.app.router.add_get("/api/worker/nodes", self.api_worker_nodes)
        self.app.router.add_post("/api/worker/update", self.api_worker_trigger_update)
        self.app.router.add_post("/api/worker/rolling", self.api_worker_rolling_start)
        self.app.router.add_get("/api/worker/rolling/status", self.api_worker_rolling_status)
        self.app.router.add_post("/api/worker/restart", self.api_worker_restart)
        self.app.router.add_get("/api/worker/logs", self.api_worker_logs)
        self.app.router.add_get("/api/worker/manifest", self.api_worker_manifest)
        self.app.router.add_get("/api/worker/models/list", self.api_worker_models_list)
        self.app.router.add_get("/api/worker/models/manifest/{model_name}", self.api_worker_models_manifest)
        self.app.router.add_get("/api/worker/models/file/{model_name}/{file_path:.+}", self.api_worker_models_file)
        self.app.router.add_get("/api/worker/models/download/{model_name}", self.api_worker_models_download)
        self.app.router.add_post("/api/worker/models/upload/{model_name}", self.api_worker_models_upload)
        self.app.router.add_post("/api/worker/models/chunked/{model_name}/init", self.api_worker_models_chunked_init)
        self.app.router.add_put("/api/worker/models/chunked/{upload_id}/chunk/{index}", self.api_worker_models_chunked_put)
        self.app.router.add_get("/api/worker/models/chunked/{upload_id}/status", self.api_worker_models_chunked_status)
        self.app.router.add_post("/api/worker/models/chunked/{upload_id}/complete", self.api_worker_models_chunked_complete)

        # パスワード認証 & Bot管理 & クレデンシャル管理 API (OSS動的管理)
        self.app.router.add_post("/api/auth/login_password", self.api_auth_login_password)
        self.app.router.add_get("/api/auth/config", self.api_auth_config)
        self.app.router.add_post("/api/auth/discord_app_login/request", self.api_auth_discord_app_login_request)
        self.app.router.add_get("/api/auth/discord_app_login/status", self.api_auth_discord_app_login_status)
        self.app.router.add_get("/api/system/bots", self.api_system_get_bots)
        self.app.router.add_post("/api/system/bots", self.api_system_save_bot)
        self.app.router.add_delete("/api/system/bots/{idx}", self.api_system_delete_bot)
        self.app.router.add_post("/api/system/bots/{idx}/toggle", self.api_system_toggle_bot)
        self.app.router.add_get("/api/system/credentials", self.api_system_get_credentials)
        self.app.router.add_post("/api/system/credentials", self.api_system_save_credentials)
        self.app.router.add_post("/api/system/credentials/test", self.api_system_test_credentials)
        self.app.router.add_post("/api/system/tunnel/restart", self.api_system_tunnel_restart)
        self.app.router.add_post("/api/system/tunnel/stop", self.api_system_tunnel_stop)
        self.app.router.add_post("/api/system/alert/test", self.api_system_alert_test)
        self.app.router.add_get("/api/system/tier_routing", self.api_system_get_tier_routing)
        self.app.router.add_post("/api/system/tier_routing", self.api_system_save_tier_routing)
        self.app.router.add_get("/api/worker/ws", self.api_worker_ws)
        self.app.router.add_get("/api/volunteer/tokens", self.api_volunteer_tokens_list)
        self.app.router.add_get("/api/node_settings", self.api_node_settings_list)
        self.app.router.add_put("/api/node_settings/{node_key}", self.api_node_settings_update)
        self.app.router.add_put("/api/node_settings/{node_key}/engines/{engine}", self.api_node_engine_state_update)
        self.app.router.add_post("/api/volunteer/tokens", self.api_volunteer_tokens_create)
        self.app.router.add_delete("/api/volunteer/tokens/{token_id}", self.api_volunteer_tokens_revoke)

        # Modal サーバーレス GPU ワーカー管理 API (管理者 & ボランティア共通 RBAC)
        self.app.router.add_get("/api/modal/workers", self.api_modal_workers_list)
        self.app.router.add_post("/api/modal/workers/verify", self.api_modal_workers_verify)
        self.app.router.add_post("/api/modal/workers", self.api_modal_workers_create)
        self.app.router.add_patch("/api/modal/workers/{worker_id}", self.api_modal_workers_update)
        self.app.router.add_post("/api/modal/workers/{worker_id}/deploy", self.api_modal_workers_deploy)
        self.app.router.add_post("/api/modal/workers/{worker_id}/sync-models", self.api_modal_workers_sync_models)
        self.app.router.add_post("/api/modal/workers/{worker_id}/sync-billing", self.api_modal_workers_sync_billing)
        self.app.router.add_post("/api/modal/workers/{worker_id}/stop", self.api_modal_workers_stop)
        self.app.router.add_delete("/api/modal/workers/{worker_id}", self.api_modal_workers_delete)

        # ノードセットアップ用トークン (管理者用所有者安全紐づけ)
        self.app.router.add_get("/api/admin/setup_tokens", self.api_admin_setup_tokens)
        self.app.router.add_post("/api/admin/setup_tokens/rotate", self.api_admin_setup_tokens_rotate)

        # HA (High Availability) & Standby 同期 API
        self.app.router.add_get("/api/ha/db_snapshot", self.api_ha_db_snapshot)
        self.app.router.add_get("/api/ha/code_snapshot", self.api_ha_code_snapshot)
        self.app.router.add_get("/api/ha/state_files_snapshot", self.api_ha_state_files_snapshot)
        self.app.router.add_get("/api/ha/frequent_cache_snapshot", self.api_ha_frequent_cache_snapshot)
        self.app.router.add_get("/api/ha/status", self.api_ha_status)
        self.app.router.add_post("/api/ha/broadcast_update", self.api_ha_broadcast_update)
        self.app.router.add_get("/api/system/manager_nodes", self.api_system_get_manager_nodes)
        self.app.router.add_post("/api/system/manager_nodes/owner", self.api_system_set_manager_nodes_owner)
        self.app.router.add_post("/api/system/manager_nodes/priority", self.api_system_set_manager_nodes_priority)
        self.app.router.add_post("/api/system/manager_nodes/cache_sync", self.api_system_trigger_cache_sync)
        self.app.router.add_post("/api/system/manager_nodes/revoke", self.api_system_revoke_manager_node)
        self.app.router.add_delete("/api/system/manager_nodes/{node_id}", self.api_system_delete_manager_node)
        self.app.router.add_post("/api/worker/kick", self.api_worker_kick_node)
        self.app.router.add_post("/api/worker/broadcast_update", self.api_worker_broadcast_update)

        # 投機的キャッシュ事前生成 (ホットワードプレウォーム) API
        self.app.router.add_get("/api/system/cache/speculative_status", self.api_system_speculative_cache_status)
        self.app.router.add_post("/api/system/cache/speculative_trigger", self.api_system_speculative_cache_trigger)

        # テスト・シミュレーション API (ローカルまたは管理者用)
        self.app.router.add_post("/api/test/simulate", self.api_test_simulate)

        # ヘルスチェック (監視・死活確認・Docker HEALTHCHECK 用)
        self.app.router.add_get("/health", self.handle_health)

        # 静的ファイル
        static_dir = Path(__file__).resolve().parent / "static"
        static_dir.mkdir(parents=True, exist_ok=True)
        self.app.router.add_static("/static", path=str(static_dir), name="static")

    def _is_wan_request(self, request: web.Request) -> bool:
        """
        リクエストが Cloudflare Tunnel (WAN / インターネット) 経由で到達したかを厳密判定。
        - CF-Connecting-IP, CF-Ray, CF-Visitor がある場合は確実に Cloudflare 経由
        - X-Forwarded-For があり、かつプライベート/VPN/ローカルIP以外を含む場合
        - クライアントIPがプライベート/VPN/ローカルIP (RFC1918, Loopback, ULA, CGNAT/Tailscale 100.64.0.0/10) でない場合
        """
        headers = request.headers
        if "CF-Connecting-IP" in headers or "CF-Ray" in headers or "CF-Visitor" in headers:
            return True

        # X-Forwarded-For の発信元IPを判定 (Nginxプロキシ経由の通信に対応 & 偽装ヘッダー防御)
        if "X-Forwarded-For" in headers:
            forwarded_ips = [ip.strip() for ip in headers["X-Forwarded-For"].split(",") if ip.strip()]
            if not forwarded_ips:
                return True
            # クライアント付与の先頭IPとNginx追記の末尾IPの双方を検証
            orig_ip = forwarded_ips[0]
            last_ip = forwarded_ips[-1]
            for ip_chk in (orig_ip, last_ip):
                if not is_private_or_local_ip(ip_chk):
                    return True
            return False

        peername = request.transport.get_extra_info('peername') if request.transport else None
        client_ip = peername[0] if peername else (request.remote or "")

        if is_private_or_local_ip(client_ip):
            return False

        return True

    def _is_local_request(self, request: web.Request) -> bool:
        """ローカルホストまたはLAN内部からのリクエストかを判定"""
        return not self._is_wan_request(request)

    def _get_client_ip(self, request: web.Request) -> str:
        """Cloudflare Tunnel / リバースプロキシ配下でも実クライアントIPを安全に特定"""
        cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
        peername = request.transport.get_extra_info("peername") if request.transport else None
        peer_ip = peername[0] if peername else (request.remote or "")
        xff = (request.headers.get("X-Forwarded-For") or "").strip()
        if xff and is_private_or_local_ip(peer_ip):
            first_xff = xff.split(",")[0].strip()
            if first_xff:
                return first_xff
        return peer_ip or "unknown"

    def _is_https_request(self, request: web.Request) -> bool:
        """リクエストが HTTPS (または WAN トンネル経由) で到達したかを判定"""
        return (
            request.headers.get("X-Forwarded-Proto", "").lower() == "https"
            or "https" in request.headers.get("CF-Visitor", "").lower()
            or request.scheme == "https"
            or self._is_wan_request(request)
        )

    @web.middleware
    async def _security_and_rate_limit_middleware(self, request: web.Request, handler):
        """
        セキュリティ境界防御 & CSRF防御 & WebUI API レート制限 & セキュリティヘッダー付与ミドルウェア
        """
        resp = await self._execute_security_and_rate_limit(request, handler)
        if isinstance(resp, web.StreamResponse):
            resp.headers.setdefault("X-Content-Type-Options", "nosniff")
            resp.headers.setdefault("X-Frame-Options", "DENY")
            resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
            # NOTE(security): Existing SPA template uses inline bootstrap/event handlers; CSP blocks external script origins, framing, object-src, and base-uri hijacking.
            resp.headers.setdefault(
                "Content-Security-Policy",
                "frame-ancestors 'none'; base-uri 'self'; object-src 'none'; form-action 'self'; script-src 'self' 'unsafe-inline'; worker-src 'self' blob:"
            )
            if request.path in ("/static/agent.py", "/static/setup-worker.sh", "/static/setup-worker.ps1", "/static/update.sh"):
                resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                resp.headers["Pragma"] = "no-cache"
            elif request.path.startswith("/static/"):
                resp.headers.setdefault(
                    "Cache-Control",
                    "public, max-age=86400" if request.query.get("v") else "no-cache"
                )

            # スライディングセッション (アクセスするたびにセッションCookieを30日間自動延長)
            session_cookie = request.cookies.get("ttsbot_session")
            if session_cookie and "ttsbot_session" not in resp.cookies:
                try:
                    safe_cookie = re.sub(r"[^A-Za-z0-9_\-=.]", "", session_cookie)
                    if safe_cookie and "." in safe_cookie:
                        user_data = self.auth.verify_session_token(safe_cookie)
                        if user_data:
                            resp.set_cookie(
                                "ttsbot_session",
                                safe_cookie,
                                max_age=86400 * 30,
                                path="/",
                                httponly=True,
                                samesite="Lax",
                                secure=self._is_https_request(request)
                            )
                except Exception:
                    pass
        return resp

    async def _execute_security_and_rate_limit(self, request: web.Request, handler):
        """
        セキュリティ境界防御 & CSRF防御 & WebUI API レート制限の内部ハンドラ
        1. WAN境界セキュリティ防御: Worker API / セットアップファイルのインターネット直接アクセス遮断
        2. CSRF防御: 状態変更系APIに対する Origin / Referer 検証
        3. レート制限: スライディングウィンドウ制御
        """
        path = request.path
        is_wan = self._is_wan_request(request)
        worker_manage_paths = (
            "/api/worker/nodes", "/api/worker/logs", "/api/worker/update",
            "/api/worker/rolling", "/api/worker/rolling/status", "/api/worker/restart",
            "/api/worker/kick", "/api/worker/broadcast_update",
        )

        # 1. WAN境界セキュリティ防御: Worker 内部通信APIのインターネット直接アクセス遮断
        worker_sensitive_prefixes = (
            "/api/worker/",
        )
        if is_wan and any(path == p or path.startswith(p) for p in worker_sensitive_prefixes):
            # 例外1: WebUIダッシュボードの管理用APIは認証済みユーザーなら通過 (ハンドラ内で管理者/所有者認可を実施)
            if path in worker_manage_paths:
                user = self.auth.get_current_user(request)
                if not user:
                    return web.json_response({"error": "Forbidden: WAN access requires authentication"}, status=403)
            # 例外2: リモート Worker / クラスタ Worker 接続エンドポイント (/api/worker/ws, /api/worker/register, /api/worker/heartbeat, /api/worker/manifest, /api/worker/models/)
            elif path in ("/api/worker/ws", "/api/worker/register", "/api/worker/heartbeat", "/api/worker/manifest", "/api/worker/voice_clone/bundle") or path.startswith("/api/worker/models/"):
                raw_token = self._extract_worker_token(request)
                is_personal_ws = path == "/api/worker/ws" and raw_token.startswith(VOLUNTEER_TOKEN_PREFIX)
                valid_setup_token = False
                if raw_token.startswith(CLUSTER_WORKER_TOKEN_PREFIX):
                    resolved_tok = await self._resolve_setup_token_from_request(request, "worker")
                    valid_setup_token = resolved_tok is not None
                if not is_personal_ws and not valid_setup_token and not self._verify_worker_auth(request):
                    client_ip = self._get_client_ip(request)
                    logger.warning(f"🚫 [Security] Blocked WAN worker request (missing or invalid worker/setup token) to '{path}' from {client_ip}")
                    return web.json_response(
                        {"error": "Forbidden: Valid worker shared token or active setup token is required for WAN access."},
                        status=403
                    )
            else:
                client_ip = self._get_client_ip(request)
                logger.warning(f"🚫 [Security] Blocked WAN access to worker-internal endpoint '{path}' from {client_ip}")
                return web.json_response(
                    {"error": "Forbidden: This endpoint is restricted to local LAN access only."},
                    status=403
                )

        # 2. CSRF防御: Cookieベースの状態変更系API (POST, PUT, DELETE) に対する Origin / Referer 検証
        is_machine_worker_api = (
            path.startswith("/api/worker/")
            and path not in worker_manage_paths
            and bool(self._extract_worker_token(request))
        )
        is_ha_secret_call = path.startswith("/api/ha/") and bool(
            request.headers.get("X-HA-Secret") or request.headers.get("Authorization")
        )
        # 外部 Webhook 受付は Cookie ではなく Bearer トークンで認証するため CSRF の対象外 (スクリプトは Origin を送らない)
        is_webhook_token_call = path.startswith("/api/webhook/") and bool(request.headers.get("Authorization"))
        if (request.method in ("POST", "PUT", "PATCH", "DELETE") and path.startswith("/api/")
                and not is_machine_worker_api and not is_ha_secret_call and not is_webhook_token_call):
            origin = request.headers.get("Origin") or ""
            referer = request.headers.get("Referer") or ""
            if is_wan or origin or referer:
                allowed_hosts = set()
                req_host = (request.host.split(":")[0] if request.host else "").lower()
                if req_host:
                    allowed_hosts.add(req_host)
                dash_url = getattr(self.config, "web_dashboard_url", "")
                if dash_url:
                    try:
                        d_host = urlparse(dash_url).hostname
                        if d_host and d_host.lower() not in ("localhost", "127.0.0.1"):
                            allowed_hosts.add(d_host.lower())
                    except Exception:
                        pass

                valid_csrf = False
                for check_url in (origin, referer):
                    if check_url:
                        try:
                            p_host = urlparse(check_url).hostname
                            if p_host and p_host.lower() in allowed_hosts:
                                valid_csrf = True
                                break
                        except Exception:
                            pass

                if is_wan and not (origin or referer):
                    logger.warning(f"🚫 [CSRF] Blocked WAN request missing Origin and Referer headers to '{path}'")
                    return web.json_response({"error": "Missing Origin or Referer header for cross-site verification."}, status=403)
                elif (origin or referer) and not valid_csrf:
                    logger.warning(f"🚫 [CSRF] Blocked cross-origin request to '{path}' from Origin='{origin}', Referer='{referer}'")
                    return web.json_response({"error": "Cross-Origin request forbidden."}, status=403)

        # 3. レート制限ミドルウェア
        if not path.startswith("/api/") or (path.startswith("/api/worker/") and path not in worker_manage_paths) or path == "/health":
            return await handler(request)

        client_key = self._get_client_ip(request)
        user = self.auth.get_current_user(request)
        if user and "user_id" in user:
            client_key = f"user_{user['user_id']}"
        else:
            client_key = f"ip_{client_key}"

        now = time.time()
        window = 60.0

        is_heavy = (
            any(path.startswith(p) for p in (
                "/api/preview",
                "/api/cache/purge",
                "/api/cache/scan",
                "/api/dict/import",
            ))
            or (
                path.startswith("/api/me/voice_clone")
                and not (request.method == "GET" and path in ("/api/me/voice_clone", "/api/me/voice_clone/progress", "/api/me/voice_clone/shares"))
            )
            or (
                path.startswith("/api/admin/voice_clone")
                and not (request.method == "GET" and path in ("/api/admin/voice_clone/overview", "/api/admin/voice_clone/worker_status"))
            )
            or (
                path.startswith("/api/admin/hayamimi")
                and not (request.method == "GET" and path in ("/api/admin/hayamimi/overview", "/api/admin/hayamimi/status"))
            )
            or path.startswith("/api/modal/workers/verify")
            or (path.startswith("/api/modal/") and request.method in ("POST", "PUT", "PATCH", "DELETE"))
        )
        max_requests = 30 if is_heavy else 120
        bucket_key = f"{client_key}_{'heavy' if is_heavy else 'general'}"

        if bucket_key not in self._rate_limits:
            self._rate_limits[bucket_key] = deque()

        timestamps = self._rate_limits[bucket_key]
        while timestamps and timestamps[0] <= now - window:
            timestamps.popleft()

        if len(timestamps) >= max_requests:
            logger.warning(f"Rate limit exceeded for {bucket_key} on {path} ({len(timestamps)}/{max_requests} reqs/60s)")
            return web.json_response(
                {
                    "error": "Too Many Requests",
                    "message": "リクエスト頻度が高すぎます。しばらく待ってから再度お試しください。"
                },
                status=429,
                headers={"Retry-After": "60"}
            )

        timestamps.append(now)

        self._rate_limit_cleanup_counter += 1
        if self._rate_limit_cleanup_counter >= 100:
            self._rate_limit_cleanup_counter = 0
            to_del = [k for k, q in self._rate_limits.items() if not q or q[-1] <= now - window]
            for k in to_del:
                del self._rate_limits[k]

        resp = await handler(request)
        if path in ("/static/agent.py", "/static/setup-worker.sh", "/static/setup-worker.ps1", "/static/update.sh"):
            resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
            resp.headers["Pragma"] = "no-cache"
        elif path.startswith("/static/") and request.query.get("v"):
            resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    async def handle_health(self, request: web.Request) -> web.Response:
        """
        ヘルスチェックエンドポイント (Docker HEALTHCHECK / ロードバランサ / 死活監視用)
        Bot接続状態、レイテンシ、DB疎通、ノードプール状態、システムメモリを返却。
        """
        now = time.time()
        is_bot_ready = self.bot.is_ready() if self.bot else False
        latency_ms = round(self.bot.latency * 1000, 2) if (self.bot and self.bot.latency is not None) else None
        guilds_cnt = len(self.bot.guilds) if self.bot else 0

        # DB疎通チェック (持続コネクションプールを利用し毎回の新規スレッド起動オーバーヘッドを排除)
        db_ok = False
        db_err = None
        try:
            async with self.db.get_connection() as db:
                async with db.execute("SELECT 1") as cur:
                    await cur.fetchone()
            db_ok = True
        except Exception as e:
            db_err = str(e)

        # ノードプール状態 (全エンジンプールから集約)
        worker_nodes = []
        pools = [
            getattr(self.tts_manager, "voicevox_pool", None),
            getattr(self.tts_manager, "sharevox_pool", None),
            getattr(self.tts_manager, "coeiroink_pool", None),
        ]
        seen_nodes = set()
        for pool in pools:
            if not pool:
                continue
            for n in getattr(pool, "nodes", []):
                if n.id in seen_nodes:
                    continue
                seen_nodes.add(n.id)
                worker_nodes.append({
                    "id": n.id,
                    "machine_name": n.machine_name,
                    "engine_name": n.engine_name,
                    "url": n.url,
                    "is_healthy": bool(n.is_healthy),
                    "is_available": bool(n.is_available),
                    "is_external": bool(n.is_external),
                    "draining": bool(n.draining),
                })

        # メモリ情報
        mem_info = None
        if hasattr(self.tts_manager, "resource_manager") and self.tts_manager.resource_manager:
            mem_info = self.tts_manager.resource_manager.get_system_memory_info()

        has_configured_bots = bool(self.config.get_discord_tokens())
        if not has_configured_bots:
            # 初回起動・トークン0件待機状態: WebUIとDBが健全であればセットアップ待機(200 OK)
            is_healthy = db_ok
            overall_status = "waiting_setup" if db_ok else "unhealthy"
        else:
            is_healthy = is_bot_ready and db_ok
            overall_status = "ok" if is_healthy else ("degraded" if db_ok else "unhealthy")

        status_code = 200 if is_healthy else 503

        data = {
            "status": overall_status,
            "timestamp": now,
            "version": BUILD_VERSION,
            "build_date": BUILD_DATE,
            "bot": {
                "is_ready": is_bot_ready,
                "latency_ms": latency_ms,
                "guilds_count": guilds_cnt,
            },
            "database": {
                "status": "connected" if db_ok else "error",
                "error": db_err
            },
            "workers": {
                "count": len(worker_nodes),
                "nodes": worker_nodes
            },
            "memory": mem_info
        }
        return web.json_response(data, status=status_code)


    # --- 認証 & 権限ヘルパー ---

    def _require_auth(self, request: web.Request) -> Dict[str, Any]:
        user = self.auth.get_current_user(request)
        if not user:
            raise web.HTTPUnauthorized(
                text=json.dumps({"error": "Unauthorized. Please log in with Discord."}),
                content_type="application/json"
            )
        return user

    def _is_system_admin_uid(self, user_id: int) -> bool:
        """指定された Discord ユーザーIDがシステム最高管理者 (DISCORD_OWNER_USER_ID / ADMIN_USER_IDS) かを判定"""
        if not user_id or user_id <= 0:
            return False
        env_owner_id = int(getattr(self.config, "discord_owner_user_id", 0) or 0)
        if env_owner_id > 0 and user_id == env_owner_id:
            return True
        admin_user_ids = getattr(self.config, "admin_user_ids", None) or []
        if user_id in admin_user_ids:
            return True
        # 環境変数未指定環境でのロックアウト防止: 既に master_primary にバインド済みのオーナーIDと一致する場合のみ許可
        if env_owner_id == 0 and not admin_user_ids and self._worker_settings_cache:
            master_uid = int(self._worker_settings_cache.get("master_primary", {}).get("owner_user_id") or 0)
            if master_uid > 0 and user_id == master_uid:
                return True
        return False

    async def _is_admin_user(self, request: web.Request) -> bool:
        """
        ログインユーザーがシステム最高管理者権限を持つか判定。
        (パスワード認証の管理者 ID=0、または DISCORD_OWNER_USER_ID / ADMIN_USER_IDS のみ許可。
         単一Discordサーバーのサーバー管理者はギルド固有設定のみ許可しシステム特権は付与しない)
        """
        user = self.auth.get_current_user(request)
        if not user or "user_id" not in user:
            return False
        uid = int(user.get("user_id") or 0)
        if uid == 0 and user.get("is_admin"):
            return True
        if uid > 0:
            if self._is_system_admin_uid(uid):
                return True
            env_owner_id = int(getattr(self.config, "discord_owner_user_id", 0) or 0)
            admin_user_ids = getattr(self.config, "admin_user_ids", None) or []
            if env_owner_id == 0 and not admin_user_ids:
                w_st = await self._worker_settings()
                master_uid = int(w_st.get("master_primary", {}).get("owner_user_id") or 0)
                if master_uid > 0:
                    return uid == master_uid
                # オーナー環境変数も master_primary も未設定の初期セットアップ状態では署名済みセッションの is_admin をフォールバック許可
                return bool(user.get("is_admin"))
        return False

    async def _require_admin(self, request: web.Request) -> Dict[str, Any]:
        """管理者権限を必須とする認可ガード (一般ユーザーのアクセスを403でブロック)"""
        user = self._require_auth(request)
        if not await self._is_admin_user(request):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Forbidden: Administrator permission required."}),
                content_type="application/json"
            )
        return user

    async def _get_guild_and_perms(self, request: web.Request, guild_id_param: Optional[str] = None) -> Tuple[Any, Dict[str, bool]]:
        """指定ギルド（または所属ギルド）と、そのギルド内でのユーザー権限を取得・検証"""
        user = self._require_auth(request)
        user_id = user["user_id"]

        if not self.bot:
            raise web.HTTPServiceUnavailable(
                text=json.dumps({"error": "Bot is starting up. Please retry shortly."}),
                content_type="application/json"
            )

        target_guild_id: Optional[int] = None
        if guild_id_param:
            try:
                target_guild_id = int(guild_id_param)
            except (ValueError, TypeError):
                pass

        guild: Optional[discord.Guild] = None
        if target_guild_id:
            guild = self.bot.get_guild(target_guild_id)
        else:
            # 指定がない場合はユーザーが所属するBot参加ギルドの先頭を採用
            for g in self.bot.guilds:
                m = await self._get_or_fetch_member(g, user_id)
                if m:
                    guild = g
                    break

        if not guild:
            raise web.HTTPBadRequest(
                text=json.dumps({"error": "Guild not found or bot is not in the guild"}),
                content_type="application/json"
            )

        member = await self._get_or_fetch_member(guild, user_id)

        if not member:
            raise web.HTTPForbidden(
                text=json.dumps({"error": "User is not a member of this guild"}),
                content_type="application/json"
            )

        is_bot_admin = self._is_system_admin_uid(user_id) or (user_id == 0 and bool(user.get("is_admin")))
        is_admin = is_bot_admin or member.guild_permissions.administrator or (guild.owner_id == user_id)
        guild_settings = await self.db.get_guild_settings(guild.id, self.config)
        admin_role_id = guild_settings.get("admin_role_id", 0)

        has_role = is_admin
        if admin_role_id and admin_role_id > 0:
            if any(r.id == admin_role_id for r in member.roles):
                has_role = True

        perms = {
            "is_admin": is_admin,
            "has_role": has_role
        }
        return guild, perms

    # --- ページハンドラ ---

    async def handle_index(self, request: web.Request) -> web.Response:
        template_path = Path(__file__).resolve().parent / "templates" / "index.html"
        if not template_path.exists():
            return web.Response(text="index.html not found", status=500)

        html_doc = template_path.read_text(encoding="utf-8")
        user = self.auth.get_current_user(request)
        is_sys_admin = await self._is_admin_user(request) if user else False

        # 静的アセットキャッシュバスター (ファイルのmtimeを付与してCloudflare等のエッジキャッシュを強制バイパス)
        app_js_path = Path(__file__).resolve().parent / "static" / "app.js"
        style_css_path = Path(__file__).resolve().parent / "static" / "style.css"
        js_mtime = int(app_js_path.stat().st_mtime) if app_js_path.exists() else 0
        css_mtime = int(style_css_path.stat().st_mtime) if style_css_path.exists() else 0
        asset_v = f"{BUILD_VERSION}-{max(js_mtime, css_mtime)}"

        # 共有ワーカートークンはシステム最高管理者セッションにのみ埋め込む
        worker_token = getattr(self.config, "worker_shared_secret", "").strip() if is_sys_admin else ""
        server_payload = {
            "is_logged_in": bool(user),
            "client_configured": bool(self.auth.is_configured()),
            "user_data": {"is_admin": is_sys_admin} if user else None,
            "worker_token": worker_token,
            "agent_version": AGENT_VERSION,
        }
        server_data_json = json.dumps(server_payload, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")

        html_doc = html_doc.replace("{{SERVER_DATA_JSON}}", server_data_json)
        html_doc = html_doc.replace("{{BUILD_ID}}", BUILD_VERSION)
        html_doc = html_doc.replace("{{BUILD_DATE}}", BUILD_DATE)
        html_doc = html_doc.replace("{{ASSET_V}}", asset_v)
        html_doc = html_doc.replace("{{AGENT_VERSION}}", AGENT_VERSION)

        response = web.Response(text=html_doc, content_type="text/html")
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        response.headers["X-App-Build"] = BUILD_VERSION
        return response

    async def handle_setup_worker_sh(self, request: web.Request) -> web.Response:
        """Debian/Linux 用ワンライナー自動セットアップスクリプトを配信 (URL & トークン動的注入)"""
        script_path = Path(__file__).resolve().parent / "static" / "setup-worker.sh"
        if not script_path.exists():
            return web.Response(text="#!/bin/bash\necho 'Error: setup-worker.sh not found'\nexit 1\n", status=404, content_type="text/plain", charset="utf-8")
        content = script_path.read_text(encoding="utf-8").lstrip("\ufeff")
        master_url = self._get_master_base_url(request)
        # 共有トークンは公開配信に埋め込まない (管理画面のワンライナーが --secret で明示的に渡す)
        # MASTER_URL を動的置換 (http://localhost:8080 / http://localhost:8088 等あらゆるデフォルト値に対応)
        content = re.sub(r'MASTER_URL="\$\{TTSBOT_MASTER_URL:-[^}"]*\}"', f'MASTER_URL="${{TTSBOT_MASTER_URL:-{master_url}}}"', content)
        # 固定文字列置換も安全網として保持
        content = content.replace('MASTER_URL="${TTSBOT_MASTER_URL:-http://localhost:8080}"', f'MASTER_URL="${{TTSBOT_MASTER_URL:-{master_url}}}"')
        content = content.replace('MASTER_URL="${TTSBOT_MASTER_URL:-http://localhost:8088}"', f'MASTER_URL="${{TTSBOT_MASTER_URL:-{master_url}}}"')
        resp = web.Response(text=content, content_type="text/plain", charset="utf-8")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    async def handle_setup_worker_ps1(self, request: web.Request) -> web.Response:
        """Windows GPU 用ワンライナー自動セットアップスクリプトを配信 (URL & トークン動的注入)"""
        script_path = Path(__file__).resolve().parent / "static" / "setup-worker.ps1"
        if not script_path.exists():
            return web.Response(text="Write-Host 'Error: setup-worker.ps1 not found' -ForegroundColor Red\nexit 1\n", status=404, content_type="text/plain", charset="utf-8")
        content = script_path.read_text(encoding="utf-8").lstrip("\ufeff")
        master_url = self._get_master_base_url(request)
        # 共有トークンは公開配信に埋め込まない (管理画面のワンライナーが $env:TTSBOT_WORKER_SECRET で明示的に渡す)
        # $MasterUrl を動的置換 (8080 / 8088 等あらゆるデフォルト値に対応)
        content = re.sub(r'\$MasterUrl\s*=\s*if\s*\(\$env:TTSBOT_MASTER_URL\)\s*\{\s*\$env:TTSBOT_MASTER_URL\s*\}\s*else\s*\{\s*"[^"]*"\s*\}',
                         f'$MasterUrl  = if ($env:TTSBOT_MASTER_URL) {{ $env:TTSBOT_MASTER_URL }} else {{ "{master_url}" }}', content)
        # 固定文字列置換も安全網として保持
        content = content.replace('$MasterUrl  = if ($env:TTSBOT_MASTER_URL) { $env:TTSBOT_MASTER_URL } else { "http://localhost:8080" }',
                                  f'$MasterUrl  = if ($env:TTSBOT_MASTER_URL) {{ $env:TTSBOT_MASTER_URL }} else {{ "{master_url}" }}')
        content = content.replace('$MasterUrl  = if ($env:TTSBOT_MASTER_URL) { $env:TTSBOT_MASTER_URL } else { "http://localhost:8088" }',
                                  f'$MasterUrl  = if ($env:TTSBOT_MASTER_URL) {{ $env:TTSBOT_MASTER_URL }} else {{ "{master_url}" }}')
        resp = web.Response(text=content, content_type="text/plain", charset="utf-8")
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        return resp

    def _get_master_base_url(self, request: web.Request) -> str:
        """アクセス元リクエストおよび設定から Master サーバーのベースURLを自動特定 (WAN / LAN 自動判別)"""
        # LAN内・ローカルからの直接アクセスの場合、リクエストされたHost/IPを最優先 (LAN直接通信・超低遅延化)
        if not self._is_wan_request(request):
            proto = request.headers.get("X-Forwarded-Proto") or request.scheme or "http"
            host = request.headers.get("Host") or request.host or "localhost:8088"
            return f"{proto}://{host}".rstrip("/")

        # WAN経由 (Cloudflare / インターネット) の場合、設定された外部公開URL (web_dashboard_url) または X-Forwarded-Host を優先
        if self.config.web_dashboard_url and self.config.web_dashboard_url.startswith("http"):
            return self.config.web_dashboard_url.rstrip("/")

        proto = "https" if ("https" in (request.headers.get("X-Forwarded-Proto") or request.headers.get("CF-Visitor", ""))) else (request.scheme or "http")
        host = (
            request.headers.get("X-Forwarded-Host") or
            request.headers.get("Host") or
            request.host or
            "localhost:8088"
        )
        return f"{proto}://{host}".rstrip("/")

    def _get_master_lan_url(self, request: Optional[web.Request] = None) -> str:
        """Master サーバーの LAN / ローカル内部向けベース URL を取得 (Worker の直接低遅延通信用)"""
        # 1. リクエストが LAN / ローカルから来ている場合はその Host / IP を利用
        if request and not self._is_wan_request(request):
            proto = request.headers.get("X-Forwarded-Proto") or request.scheme or "http"
            host = request.headers.get("Host") or request.host or "localhost:8088"
            return f"{proto}://{host}".rstrip("/")

        # 2. WAN からのリクエストの場合、Master 自身のプライベート IPv4 アドレスを探索
        web_port = getattr(self.config, "web_port", 8088) or 8088
        try:
            from src.utils.system_info import get_local_ip_candidates
            candidates = get_local_ip_candidates()
            for cand in candidates:
                if is_private_or_local_ip(cand) and cand not in ("127.0.0.1", "localhost"):
                    return f"http://{cand}:{web_port}"
        except Exception:
            pass

        return f"http://127.0.0.1:{web_port}"

    async def _ensure_ha_secret(self) -> str:
        """HA共有認証シークレットの取得（未設定時は自動生成＆永続化）"""
        ha_secret = self.config.ha_secret
        if not ha_secret:
            ha_secret = await self.db.get_credential("ha_secret")
        if not ha_secret:
            ha_secret = secrets.token_urlsafe(24)
            await self.db.set_credential("ha_secret", ha_secret, is_secret=True)
            self.config.ha_secret = ha_secret
            logger.info("🔐 Generated and saved default TTSBOT_HA_SECRET for cluster HA.")
        else:
            self.config.ha_secret = ha_secret
        return ha_secret

    async def handle_setup_standby_sh(self, request: web.Request) -> web.Response:
        """Linux/macOS 用 Standby (Slave) ワンライナー自動セットアップスクリプトを配信 (Master URL/Secret動的埋め込み)"""
        script_path = Path(__file__).resolve().parent / "static" / "setup-standby.sh"
        if not script_path.exists():
            return web.Response(text="#!/bin/bash\necho 'Error: setup-standby.sh not found'\nexit 1\n", status=404, content_type="text/plain", charset="utf-8")

        master_url = self._get_master_base_url(request)
        # HA シークレットは公開配信に埋め込まない (DB スナップショット取得権限を持つため。管理画面のワンライナーが明示的に渡す)
        await self._ensure_ha_secret()

        content = script_path.read_text(encoding="utf-8")
        content = content.replace("__DEFAULT_MASTER_URL__", master_url)
        return web.Response(text=content, content_type="text/plain", charset="utf-8")

    async def handle_setup_standby_ps1(self, request: web.Request) -> web.Response:
        """Windows 用 Standby (Slave) ワンライナー自動セットアップスクリプトを配信 (Master URL/Secret動的埋め込み)"""
        script_path = Path(__file__).resolve().parent / "static" / "setup-standby.ps1"
        if not script_path.exists():
            return web.Response(text="Write-Host 'Error: setup-standby.ps1 not found' -ForegroundColor Red\nexit 1\n", status=404, content_type="text/plain", charset="utf-8")

        master_url = self._get_master_base_url(request)
        # HA シークレットは公開配信に埋め込まない (DB スナップショット取得権限を持つため。管理画面のワンライナーが明示的に渡す)
        await self._ensure_ha_secret()

        content = script_path.read_text(encoding="utf-8")
        content = content.replace("__DEFAULT_MASTER_URL__", master_url)
        return web.Response(text=content, content_type="text/plain", charset="utf-8")

    async def handle_update_sh(self, request: web.Request) -> web.Response:
        """ワンライナー自動アップデートスクリプト update.sh を配信"""
        candidates = [
            Path(__file__).resolve().parent / "static" / "update.sh",
            Path("/app/update.sh"),
            Path("update.sh"),
            Path(__file__).resolve().parent.parent.parent / "update.sh",
            Path("/root/ttsbot/update.sh"),
        ]
        for p in candidates:
            if p.exists() and p.is_file():
                return web.Response(text=p.read_text(encoding="utf-8"), content_type="text/x-shellscript", charset="utf-8")
        return web.Response(text="#!/bin/bash\necho 'Error: update.sh not found'\nexit 1\n", status=404, content_type="text/plain", charset="utf-8")

    async def handle_docker_compose_yml(self, request: web.Request) -> web.Response:
        """Standby/Worker 用 docker-compose.yml を配信"""
        candidates = [
            Path(__file__).resolve().parent / "static" / "docker-compose.yml",
            Path("/app/docker-compose.yml"),
            Path("docker-compose.yml"),
            Path(__file__).resolve().parent.parent.parent / "docker-compose.yml"
        ]
        for p in candidates:
            if p.exists():
                return web.Response(text=p.read_text(encoding="utf-8"), content_type="text/yaml", charset="utf-8")
        return web.Response(text="# docker-compose.yml not found\n", status=404, content_type="text/plain")

    async def handle_docker_compose_slave_yml(self, request: web.Request) -> web.Response:
        """Slave (Standby) 専用 docker-compose.slave.yml を配信"""
        candidates = [
            Path(__file__).resolve().parent / "static" / "docker-compose.slave.yml",
            Path("/app/docker-compose.slave.yml"),
            Path("docker-compose.slave.yml"),
            Path(__file__).resolve().parent.parent.parent / "docker-compose.slave.yml"
        ]
        for p in candidates:
            if p.exists():
                return web.Response(text=p.read_text(encoding="utf-8"), content_type="text/yaml", charset="utf-8")
        return web.Response(text="# docker-compose.slave.yml not found\n", status=404, content_type="text/plain")

    async def handle_portainer_stack_yml(self, request: web.Request) -> web.Response:
        """Portainer 用 portainer-stack.yml を配信"""
        candidates = [
            Path(__file__).resolve().parent / "static" / "portainer-stack.yml",
            Path("/app/portainer-stack.yml"),
            Path("portainer-stack.yml"),
            Path(__file__).resolve().parent.parent.parent / "portainer-stack.yml"
        ]
        for p in candidates:
            if p.exists():
                return web.Response(text=p.read_text(encoding="utf-8"), content_type="text/yaml", charset="utf-8")
        return web.Response(text="# portainer-stack.yml not found\n", status=404, content_type="text/plain")

    async def handle_volunteer_file(self, request: web.Request) -> web.Response:
        """ボランティアツールの個別スクリプトファイルを配信 (CWE-22 / CodeQL Path Injection 対策済み)"""
        VOLUNTEER_SAFE_FILES = {
            "run_volunteer.bat": "run_volunteer.bat",
            "run_volunteer_gui.ps1": "run_volunteer_gui.ps1",
            "run_volunteer.sh": "run_volunteer.sh",
            "volunteer_worker.py": "volunteer_worker.py",
            "README.md": "README.md",
        }
        raw_name = request.path.split("/")[-1]
        safe_filename = VOLUNTEER_SAFE_FILES.get(raw_name)
        if not safe_filename:
            return web.Response(text="File not found", status=404)

        candidate_dirs = [
            (Path(__file__).resolve().parent / "static" / "volunteer"),
            Path("/app/worker"),
            (Path(__file__).resolve().parent.parent.parent / "worker"),
        ]
        file_path = None
        for base_dir in candidate_dirs:
            safe_p = validate_safe_path(base_dir, safe_filename)
            if safe_p and safe_p.is_file():
                file_path = safe_p
                break

        if not file_path:
            return web.Response(text="File not found", status=404)

        if safe_filename.endswith((".sh", ".ps1", ".bat")):
            content = file_path.read_text(encoding="utf-8")
            master_base_url = self._get_master_base_url(request)
            ws_url = master_base_url.replace("http://", "ws://").replace("https://", "wss://").rstrip("/") + "/api/worker/ws"
            # 共有トークンは公開配信に埋め込まない (管理画面のワンライナーが引数・環境変数で明示的に渡す)
            content = content.replace("__DEFAULT_SERVER_WS_URL__", ws_url)
            content = content.lstrip("\ufeff")
            return web.Response(text=content, content_type="text/plain", charset="utf-8")

        ct = "text/plain" if safe_filename.endswith((".py", ".md")) else "application/octet-stream"
        body_bytes = file_path.read_bytes()
        headers = {"X-Script-SHA256": hashlib.sha256(body_bytes).hexdigest()}
        return web.Response(body=body_bytes, content_type=ct, charset="utf-8" if ct.startswith("text") else None, headers=headers)

    async def handle_volunteer_zip(self, request: web.Request) -> web.Response:
        """Windows向けボランティアツール一式 (zip) をオンザフライ生成して配信"""
        worker_dir = Path(__file__).resolve().parent / "static" / "volunteer"
        if not worker_dir.exists():
            worker_dir = Path("/app/worker")
        if not worker_dir.exists():
            worker_dir = Path(__file__).resolve().parent.parent.parent / "worker"

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for item in worker_dir.glob("*"):
                if item.is_file() and not item.name.startswith((".", "config.json")):
                    zf.write(item, arcname=item.name)
        buf.seek(0)
        headers = {
            "Content-Disposition": 'attachment; filename="ttsbot-volunteer-worker.zip"'
        }
        return web.Response(body=buf.read(), content_type="application/zip", headers=headers)

    async def handle_stt_file(self, request: web.Request) -> web.Response:
        """早耳 Live ゲーム連携スクリプトの配信 (CWE-22 Path Injection 対策済み)"""
        STT_SAFE_FILES = {
            "run.bat": ("run.bat", "application/x-bat"),
            "hayamimi_game_bridge.py": ("hayamimi_game_bridge.py", "text/x-python"),
        }
        raw_name = request.path.split("/")[-1]
        file_info = STT_SAFE_FILES.get(raw_name)
        if not file_info:
            return web.Response(text="File not found", status=404)

        filename, mime_type = file_info
        candidate_dirs = [
            (Path(__file__).resolve().parent.parent.parent / "tools" / "game_bridge"),
            Path("/app/tools/game_bridge"),
            (Path(__file__).resolve().parent / "static" / "stt"),
        ]
        target_path = None
        for b_dir in candidate_dirs:
            p = b_dir / filename
            if p.is_file():
                target_path = p
                break

        if not target_path:
            return web.Response(text="File not found on server", status=404)

        return web.Response(
            body=target_path.read_bytes(),
            content_type=mime_type,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'}
        )

    async def api_stt_stream(self, request: web.Request) -> web.WebSocketResponse:
        """早耳 Live ゲームPC連携用リアルタイム WebSocket ストリーム (出口B: 認証・スコープ検証付き)"""
        forced_user_id: Optional[int] = None
        user = self.auth.get_current_user(request)
        if user:
            if not await self._is_admin_user(request):
                forced_user_id = int(user.get("user_id") or 0)
        else:
            token = self._extract_worker_token(request)
            if token.startswith(VOLUNTEER_TOKEN_PREFIX):
                v_owner = await self.db.resolve_volunteer_token(token)
                if not v_owner:
                    raise web.HTTPUnauthorized(text="Invalid or revoked volunteer token")
                forced_user_id = int(v_owner["discord_user_id"])
            elif token.startswith(CLUSTER_WORKER_TOKEN_PREFIX):
                c_owner = await self.db.resolve_node_setup_token(token, "worker")
                if not c_owner:
                    raise web.HTTPUnauthorized(text="Invalid or revoked setup token")
                if not self._is_system_admin_uid(int(c_owner["discord_user_id"])):
                    forced_user_id = int(c_owner["discord_user_id"])
            elif token and self._verify_worker_auth(request):
                forced_user_id = None
            elif self._is_wan_request(request):
                raise web.HTTPUnauthorized(text="Authentication required for WAN STT stream")

        from src.stt.manager import STTManager
        stt_mgr = STTManager.get_instance()
        if not stt_mgr:
            stt_mgr = STTManager(self.bot, self.db, self.config)
        return await stt_mgr.handle_game_ws(request, forced_user_id=forced_user_id)

    def _load_or_create_master_instance_id(self) -> str:
        """
        HA 用の Master インスタンス ID。再起動で変わると、Slave が LAN 直通検証で別インスタンスと誤認するため
        data/ha_master_instance_id に永続化する (Slave 昇格時の app は自分の data/ で別 ID を持つ)。
        """
        id_file = Path(self.config.db_path).parent / "ha_master_instance_id"
        try:
            if id_file.exists():
                saved = id_file.read_text(encoding="utf-8").strip()
                if saved:
                    return saved
            new_id = f"master_{uuid.uuid4().hex[:12]}"
            id_file.parent.mkdir(parents=True, exist_ok=True)
            id_file.write_text(new_id, encoding="utf-8")
            return new_id
        except Exception as e:
            logger.warning(f"[HA] Failed to persist master instance id: {e}")
            return f"master_{uuid.uuid4().hex[:12]}"

    def _verify_ha_auth(self, request: web.Request) -> bool:
        """HA API 共有シークレット認証 (Master-Slave間)"""
        expected = (self.config.ha_secret or "").strip()
        if not expected:
            logger.warning("[HA] Auth rejected: TTSBOT_HA_SECRET is not configured on Master node.")
            return False

        auth_header = request.headers.get("Authorization", "")
        token = ""
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
        if not token:
            token = request.headers.get("X-HA-Secret", "").strip()

        if not token:
            return False
        return secrets.compare_digest(token, expected)

    async def _is_ha_authorized(self, request: web.Request) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """HA API 認証: 共有シークレット (TTSBOT_HA_SECRET) または Setup Token (hatok_...) を検証"""
        token_owner = await self._resolve_setup_token_from_request(request, "standby")
        if token_owner:
            return True, token_owner
        if self._verify_ha_auth(request):
            return True, None
        return False, None

    async def api_ha_status(self, request: web.Request) -> web.Response:
        """HA 状態確認 API (Slave からの死活 & メタデータ照会 & ハートビート記録)"""
        authed, token_owner = await self._is_ha_authorized(request)
        if not authed:
            return web.json_response({"error": "Unauthorized HA request. Invalid or unconfigured HA secret."}, status=403)

        node_id = request.headers.get("X-HA-Node-ID", "").strip()
        hostname = request.headers.get("X-HA-Hostname", "").strip() or "Slave Node"
        client_ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "unknown"
        user_agent = request.headers.get("User-Agent", "")

        local_ip = request.headers.get("X-HA-Local-IP", "").strip()
        docker_version = request.headers.get("X-HA-Docker-Version", "").strip()
        container_hostname = request.headers.get("X-HA-Container-Hostname", "").strip()
        is_direct_str = request.headers.get("X-HA-Direct-Verified", "").strip().lower()
        is_direct_verified = is_direct_str in ("true", "1", "yes")
        direct_url = request.headers.get("X-HA-Direct-Url", "").strip()

        p_raw = request.headers.get("X-HA-Priority", "").strip()
        req_p = int(p_raw) if (p_raw and p_raw.isdigit()) else None
        cores_raw = request.headers.get("X-HA-Cpu-Cores", "1").strip()
        cpu_cores = int(cores_raw) if (cores_raw and cores_raw.isdigit()) else 1
        mem_raw = request.headers.get("X-HA-Memory-Gb", "0.0").strip()
        try:
            mem_gb = float(mem_raw)
        except ValueError:
            mem_gb = 0.0
        os_name = request.headers.get("X-HA-Os", "").strip()

        if token_owner:
            owner_name = token_owner["owner_name"]
            owner_user_id = token_owner["discord_user_id"]
            if node_id:
                await self.db.update_worker_owner(node_id, owner_name, owner_user_id, owner_user_id=owner_user_id)
            logger.info(f"🔑 [HAStatus] Setup Token により Slave '{node_id}' を所有者「{owner_name}」({owner_user_id}) に紐づけました。")
        else:
            owner_name = request.headers.get("X-HA-Owner", "").strip()
            owner_user_id = 0

        if node_id and (node_id in self.ha_revoked_nodes or self.ha_slaves.get(node_id, {}).get("status") == "revoked"):
            logger.warning(f"🛑 [HA] Status check from REVOKED Slave '{node_id}' ({hostname} @ {client_ip}). Sending 410 Gone.")
            self._record_ha_slave_heartbeat(
                node_id, hostname, client_ip, is_sync=False, user_agent=user_agent,
                cpu_cores=cpu_cores, memory_gb=mem_gb, os_name=os_name, requested_priority=req_p,
                local_ip=local_ip, docker_version=docker_version, is_direct_verified=is_direct_verified,
                direct_url=direct_url, container_hostname=container_hostname, owner_name=owner_name,
                owner_user_id=owner_user_id
            )
            return web.json_response({
                "action": "terminate",
                "error": "This Manager Slave node has been revoked and decommissioned by Master.",
                "revoked": True,
                "node_id": node_id
            }, status=410)

        if node_id:
            self._record_ha_slave_heartbeat(
                node_id, hostname, client_ip, is_sync=False, user_agent=user_agent,
                cpu_cores=cpu_cores, memory_gb=mem_gb, os_name=os_name, requested_priority=req_p,
                local_ip=local_ip, docker_version=docker_version, is_direct_verified=is_direct_verified,
                direct_url=direct_url, container_hostname=container_hostname, owner_name=owner_name,
                owner_user_id=owner_user_id
            )
            # Slave のイメージ (Python ランタイム) 情報。旧 watchdog は送らないため、受け取った項目だけ更新する
            slave_rec = self.ha_slaves.get(node_id)
            if isinstance(slave_rec, dict):
                for header, key in (
                    ("X-HA-Python-Version", "python_version"),
                    ("X-HA-Runtime-Fingerprint", "runtime_fingerprint"),
                    ("X-HA-Image-Update-Status", "image_update_status"),
                ):
                    if header in request.headers:
                        slave_rec[key] = request.headers.get(header, "").strip()[:64]

        db_path = self.config.db_path
        db_size = os.path.getsize(db_path) if os.path.exists(db_path) else 0
        db_mtime = os.path.getmtime(db_path) if os.path.exists(db_path) else 0

        active_bots = 1
        if self.bot_pool and hasattr(self.bot_pool, "get_active_bot_count"):
            active_bots = self.bot_pool.get_active_bot_count()

        slave_entry = self.ha_slaves.get(node_id, {})
        assigned_p = slave_entry.get("priority", 1)
        online_standbys = len([s for s in self.ha_slaves.values() if s.get("status") == "online"])

        now_ts = time.time()
        cluster_nodes = []
        for nid, s in self.ha_slaves.items():
            if nid != node_id and (now_ts - s.get("last_seen", 0)) < 120.0 and nid not in self.ha_revoked_nodes and s.get("status") != "revoked":
                cluster_nodes.append({
                    "node_id": nid,
                    "hostname": s.get("hostname", "unknown"),
                    "ip": s.get("ip", "unknown"),
                    "port": 8088,
                    "priority": s.get("priority", 1)
                })

        # 更新中フラグ (.ha_updating) の確認 (HA 相手ノードの誤昇格を防止)
        data_dir = getattr(self.config, "data_dir", None) or Path(getattr(self.config, "db_path", "/app/data/bot.db")).parent
        updating_flag = Path(data_dir) / ".ha_updating"
        is_updating = updating_flag.exists()

        code_hash = self._get_code_hash()
        host_info = get_host_system_info()
        master_port = int(os.getenv("HOST_WEB_PORT", getattr(self.config, "web_port", 8088)) or 8088)

        if not hasattr(self, "ha_slave_delivered_update_nodes"):
            self.ha_slave_delivered_update_nodes = {}

        force_target = False
        if node_id and hasattr(self, "ha_slave_force_update_nodes"):
            req_time = self.ha_slave_force_update_nodes.get(node_id, 0.0)
            delivered_time = self.ha_slave_delivered_update_nodes.get(node_id, 0.0)
            if (now_ts - req_time) < 120.0 and delivered_time < req_time:
                force_target = True

        broadcast_force = False
        broadcast_time = getattr(self, "ha_force_update_time", 0.0)
        if (now_ts - broadcast_time) < 120.0:
            delivered_time = self.ha_slave_delivered_update_nodes.get(node_id, 0.0)
            if delivered_time < broadcast_time:
                broadcast_force = True

        # キャッシュ同期強制シグナル判定
        if not hasattr(self, "ha_slave_delivered_cache_sync_nodes"):
            self.ha_slave_delivered_cache_sync_nodes = {}

        force_cache_target = False
        if node_id and hasattr(self, "ha_slave_force_cache_sync_nodes"):
            c_req_time = self.ha_slave_force_cache_sync_nodes.get(node_id, 0.0)
            c_del_time = self.ha_slave_delivered_cache_sync_nodes.get(node_id, 0.0)
            if (now_ts - c_req_time) < 120.0 and c_del_time < c_req_time:
                force_cache_target = True

        broadcast_cache_force = False
        b_cache_time = getattr(self, "ha_force_cache_sync_time", 0.0)
        if (now_ts - b_cache_time) < 120.0:
            c_del_time = self.ha_slave_delivered_cache_sync_nodes.get(node_id, 0.0)
            if c_del_time < b_cache_time:
                broadcast_cache_force = True

        return web.json_response({
            "status": "ok",
            "role": "master",
            "is_active": True,
            "master_instance_id": getattr(self, "master_instance_id", "master_primary"),
            "master_hostname": host_info.get("hostname") or socket.gethostname(),
            "master_container_hostname": host_info.get("container_hostname") or socket.gethostname(),
            "master_os": host_info.get("os_name", "Linux"),
            "master_docker_version": host_info.get("docker_version", "N/A"),
            "master_local_ips": host_info.get("local_ips", []),
            "master_port": master_port,
            "is_updating": is_updating,
            "updating": is_updating,
            "active_bots": active_bots,
            "assigned_priority": assigned_p,
            "priority": assigned_p,
            "total_standbys": online_standbys,
            "recommended_standbys": 2,
            "cluster_nodes": cluster_nodes,
            "db_size_bytes": db_size,
            "db_mtime": db_mtime,
            "timestamp": time.time(),
            "version": AGENT_VERSION,
            "code_hash": code_hash,
            "runtime_fingerprint": runtime_image.current_runtime_fingerprint(),
            "python_version": runtime_image.python_version_str(),
            "state_files_hash": self._get_state_files_hash(),
            "force_update": force_target or broadcast_force,
            "force_cache_sync": force_cache_target or broadcast_cache_force
        })

    HA_SYNC_STATE_FILES = (
        "custom_common_reading.json",
        "custom_english_kana.json",
        "tier_routing.json",
        "cluster_workers.json",
        "voices_cache.json",
        "mycoeiroink_cache.json",
    )

    def _get_data_dir_path(self) -> Path:
        raw_dir = getattr(self.config, "data_dir", None)
        if raw_dir:
            return Path(raw_dir)
        return Path(getattr(self.config, "db_path", "/app/data/bot.db")).parent

    def _get_state_files_hash(self) -> str:
        """data/ 配下の HA 同期対象 JSON ファイル群の複合ハッシュを計算 (10秒キャッシュ)"""
        now = time.time()
        cached_h = getattr(self, "_state_files_hash_cache", None)
        cached_t = getattr(self, "_state_files_hash_time", 0.0)
        if cached_h and (now - cached_t) < 10.0:
            return cached_h
        data_dir = self._get_data_dir_path()
        hasher = hashlib.sha256()
        for fname in self.HA_SYNC_STATE_FILES:
            fp = data_dir / fname
            if fp.is_file():
                try:
                    st = fp.stat()
                    hasher.update(f"{fname}:{st.st_mtime_ns}:{st.st_size};".encode("utf-8"))
                except OSError:
                    pass
        digest = hasher.hexdigest()
        self._state_files_hash_cache = digest
        self._state_files_hash_time = now
        return digest

    async def api_ha_state_files_snapshot(self, request: web.Request) -> web.Response:
        """Slave 同期用 data/*.json 運用状態ファイルバンドル (gzip 圧縮 + ETag 304 対応)"""
        authed, _ = await self._is_ha_authorized(request)
        if not authed:
            return web.json_response({"error": "Unauthorized HA request. Invalid or unconfigured HA secret."}, status=403)

        def _build_bundle():
            data_dir = self._get_data_dir_path()
            files_map: Dict[str, str] = {}
            for fname in self.HA_SYNC_STATE_FILES:
                fp = validate_safe_path(data_dir, fname)
                if fp and fp.is_file():
                    try:
                        raw_txt = fp.read_text(encoding="utf-8")
                        # JSON として壊れていないファイルのみ配信
                        json.loads(raw_txt)
                        files_map[fname] = raw_txt
                    except Exception as e:
                        logger.warning(f"[HA StateFiles] Skipping invalid JSON {fname}: {e}")
            payload_bytes = json.dumps({"files": files_map}, ensure_ascii=False).encode("utf-8")
            sha256 = hashlib.sha256(payload_bytes).hexdigest()
            return gzip.compress(payload_bytes, compresslevel=6), sha256, len(files_map)

        compressed, sha256_hash, count = await asyncio.to_thread(_build_bundle)
        if request.headers.get("If-None-Match", "").strip('"') == sha256_hash:
            return web.Response(status=304, headers={"ETag": f'"{sha256_hash}"'})

        return web.Response(
            body=compressed,
            headers={
                "Content-Type": "application/gzip",
                "ETag": f'"{sha256_hash}"',
                "X-State-Files-Hash": sha256_hash,
                "X-State-Files-Count": str(count),
                "Cache-Control": "no-cache",
            },
        )

    def _get_code_hash(self) -> str:
        """src/ 配下の Python およびフロントエンド静的資産のハッシュ値を計算 (キャッシュ付き)"""
        now = time.time()
        if self._code_hash_cache and (now - self._code_hash_cache_time) < 10.0:
            return self._code_hash_cache

        try:
            src_dir = Path(__file__).resolve().parent.parent  # /app/src
            hasher = hashlib.sha256()
            candidates: List[Path] = []
            for p in src_dir.rglob("*"):
                if not p.is_file() or "__pycache__" in p.parts:
                    continue
                if p.suffix == ".py" or (
                    p.suffix in (".html", ".js", ".css")
                    and "web" in p.parts
                ):
                    candidates.append(p)
            for p in sorted(candidates, key=lambda x: x.relative_to(src_dir).as_posix()):
                try:
                    stat = p.stat()
                    rel = p.relative_to(src_dir).as_posix()
                    hasher.update(rel.encode("utf-8"))
                    hasher.update(str(stat.st_mtime_ns).encode("ascii"))
                    hasher.update(str(stat.st_size).encode("ascii"))
                except Exception:
                    pass
            self._code_hash_cache = hasher.hexdigest()
            self._code_hash_cache_time = now
            return self._code_hash_cache
        except Exception:
            return "unknown_code_hash"

    _HA_SNAPSHOT_EXCLUDED_TABLES = (
        "metrics_history",
        "cache_metadata",
        "latency_incidents",
        "playback_latency_history",
        "voice_clone_profiles",
        "voice_clone_samples",
        "voice_clone_reports",
        "voice_clone_collect_locks",
        "voice_clone_shares",
        "voice_clone_usage_audit",
        "custom_voices",
    )

    def reload_state_files_from_disk(self) -> None:
        """Standby から Active 昇格時に同期済みディスク設定・キャッシュを再読込"""
        try:
            self._load_cluster_workers()
        except Exception as e:
            logger.debug(f"reload cluster_workers failed: {e}")
        try:
            from src.tts.node_pool import load_tier_routing_from_disk
            load_tier_routing_from_disk()
        except Exception as e:
            logger.debug(f"reload tier_routing failed: {e}")
        try:
            if self.tts_manager and hasattr(self.tts_manager, "load_cached_voices"):
                self.tts_manager.load_cached_voices()
        except Exception as e:
            logger.debug(f"reload voices_cache failed: {e}")
        try:
            from src.utils.text_cleaner import (
                ensure_common_reading_dicts_loaded,
                ensure_english_kana_dicts_loaded,
            )
            ensure_common_reading_dicts_loaded(force=True)
            ensure_english_kana_dicts_loaded(force=True)
        except Exception as e:
            logger.debug(f"reload text_cleaner dicts failed: {e}")

    async def api_ha_db_snapshot(self, request: web.Request) -> web.Response:
        """Slave 同期用 SQLite 完全整合性バックアップ (除外4テーブル空・軽量キャッシュ付き gzip 配信)"""
        authed, _ = await self._is_ha_authorized(request)
        if not authed:
            return web.json_response({"error": "Unauthorized HA request. Invalid or unconfigured HA secret."}, status=403)

        node_id = request.headers.get("X-HA-Node-ID", "").strip()
        hostname = request.headers.get("X-HA-Hostname", "").strip() or "Slave Node"
        client_ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote or "unknown"
        user_agent = request.headers.get("User-Agent", "")

        cores_raw = request.headers.get("X-HA-Cpu-Cores", "1").strip()
        cpu_cores = int(cores_raw) if (cores_raw and cores_raw.isdigit()) else 1
        mem_raw = request.headers.get("X-HA-Memory-Gb", "0.0").strip()
        try:
            mem_gb = float(mem_raw)
        except ValueError:
            mem_gb = 0.0
        os_name = request.headers.get("X-HA-Os", "").strip()
        owner_name = request.headers.get("X-HA-Owner", "").strip()

        if node_id and (node_id in self.ha_revoked_nodes or self.ha_slaves.get(node_id, {}).get("status") == "revoked"):
            logger.warning(f"🛑 [HA] Snapshot sync from REVOKED Slave '{node_id}' ({hostname} @ {client_ip}). Sending 410 Gone.")
            self._record_ha_slave_heartbeat(
                node_id, hostname, client_ip, is_sync=False, user_agent=user_agent,
                cpu_cores=cpu_cores, memory_gb=mem_gb, os_name=os_name, owner_name=owner_name
            )
            return web.json_response({
                "action": "terminate",
                "error": "This Manager Slave node has been revoked and decommissioned by Master.",
                "revoked": True,
                "node_id": node_id
            }, status=410)

        if node_id:
            self._record_ha_slave_heartbeat(
                node_id, hostname, client_ip, is_sync=True, user_agent=user_agent,
                cpu_cores=cpu_cores, memory_gb=mem_gb, os_name=os_name, owner_name=owner_name
            )

        db_path = self.config.db_path
        if not os.path.exists(db_path):
            return web.json_response({"error": "Database file not found on Master node"}, status=404)

        loop = asyncio.get_running_loop()
        excluded_set = set(self._HA_SNAPSHOT_EXCLUDED_TABLES)

        def _compute_sync_state_key() -> str:
            """除外 4 テーブル以外の全テーブル内容から軽量フィンガープリントを算出 (ディスク書込 0 B)"""
            hasher = hashlib.sha256()
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                cur = conn.cursor()
                tables = [
                    r[0] for r in cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                    ).fetchall()
                    if r[0] not in excluded_set
                ]
                hasher.update(",".join(tables).encode("utf-8"))
                for tname in tables:
                    safe_t = tname.replace('"', '""')
                    hasher.update(f"|{tname}:".encode("utf-8"))
                    rows = cur.execute(f'SELECT * FROM "{safe_t}"').fetchall()
                    for row in rows:
                        hasher.update(repr(row).encode("utf-8", errors="replace"))
            finally:
                conn.close()
            return hasher.hexdigest()

        def _generate_slim_compressed_snapshot() -> Tuple[bytes, str, int]:
            with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_f:
                tmp_path = tmp_f.name
            try:
                src_conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                dst_conn = sqlite3.connect(tmp_path)
                try:
                    src_conn.backup(dst_conn)
                finally:
                    src_conn.close()
                try:
                    existing_tables = {
                        r[0] for r in dst_conn.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        ).fetchall()
                    }
                    for tbl in self._HA_SNAPSHOT_EXCLUDED_TABLES:
                        if tbl in existing_tables:
                            safe_t = tbl.replace('"', '""')
                            dst_conn.execute(f'DELETE FROM "{safe_t}"')
                    dst_conn.commit()
                    dst_conn.execute("VACUUM")
                finally:
                    dst_conn.close()

                with open(tmp_path, "rb") as f:
                    raw_data = f.read()

                sha256 = hashlib.sha256(raw_data).hexdigest()
                compressed = gzip.compress(raw_data, compresslevel=3)
                return compressed, sha256, len(raw_data)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

        try:
            async with self._ha_snapshot_lock:
                now_mono = time.monotonic()
                cache = self._ha_snapshot_cache
                if cache and (now_mono - cache.get("checked_at", 0.0)) < 15.0:
                    compressed_data = cache["gzip_bytes"]
                    sha256_hash = cache["etag"]
                    raw_size = cache["raw_size"]
                else:
                    state_key = await loop.run_in_executor(None, _compute_sync_state_key)
                    if cache and cache.get("state_key") == state_key:
                        cache["checked_at"] = now_mono
                        compressed_data = cache["gzip_bytes"]
                        sha256_hash = cache["etag"]
                        raw_size = cache["raw_size"]
                    else:
                        compressed_data, sha256_hash, raw_size = await loop.run_in_executor(None, _generate_slim_compressed_snapshot)
                        self._ha_snapshot_cache = {
                            "state_key": state_key,
                            "etag": sha256_hash,
                            "gzip_bytes": compressed_data,
                            "raw_size": raw_size,
                            "checked_at": now_mono,
                        }

            # If-None-Match による帯域節約 (変更なしなら 304)
            if_none_match = request.headers.get("If-None-Match", "").strip('"')
            if if_none_match == sha256_hash:
                return web.Response(status=304, headers={"ETag": f'"{sha256_hash}"'})

            headers = {
                "Content-Type": "application/x-sqlite3-gzip",
                "Content-Disposition": 'attachment; filename="bot.db.gz"',
                "ETag": f'"{sha256_hash}"',
                "X-DB-Hash": sha256_hash,
                "X-DB-Raw-Size": str(raw_size),
                "X-DB-Timestamp": str(int(time.time())),
                "Cache-Control": "no-cache"
            }
            return web.Response(body=compressed_data, headers=headers)
        except Exception as e:
            logger.error(f"[HA] Failed to generate DB snapshot: {e}", exc_info=True)
            return web.json_response({"error": f"Failed to generate DB snapshot: {str(e)}"}, status=500)

    async def api_ha_code_snapshot(self, request: web.Request) -> web.Response:
        """Slave 自動同期用 ソースコード完全アーカイブ (gzip tarball) 配信"""
        authed, _ = await self._is_ha_authorized(request)
        if not authed:
            return web.json_response({"error": "Unauthorized HA request. Invalid or unconfigured HA secret."}, status=403)

        now_ts = time.time()
        is_force = (now_ts - getattr(self, "ha_force_update_time", 0.0)) < 120.0
        node_id = request.headers.get("X-HA-Node-ID", "").strip()
        if node_id and hasattr(self, "ha_slave_force_update_nodes"):
            if (now_ts - self.ha_slave_force_update_nodes.get(node_id, 0.0)) < 120.0:
                is_force = True

        code_hash = self._get_code_hash()
        if not is_force and request.headers.get("If-None-Match", "").strip('"') == code_hash:
            return web.Response(status=304, headers={"ETag": f'"{code_hash}"'})

        loop = asyncio.get_running_loop()

        def _generate_code_tarball():
            src_dir = Path(__file__).resolve().parent.parent  # /app/src

            # 配信前に全Pythonファイルの構文正当性を検証 (構文エラーがあるコードの配信を完全遮断)
            for py_f in src_dir.rglob("*.py"):
                if "__pycache__" in str(py_f):
                    continue
                try:
                    py_compile.compile(str(py_f), doraise=True)
                except py_compile.PyCompileError as pe:
                    logger.error(f"[HA Code Snapshot] Syntax verification failed for {py_f}: {pe}")
                    raise ValueError(f"Syntax verification failed for {py_f.name}: {pe}")

            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                def _filter(tarinfo):
                    # __pycache__ や .pyc 等の一時・バイナリファイルを除外
                    if "__pycache__" in tarinfo.name or tarinfo.name.endswith(".pyc") or tarinfo.name.endswith(".pyo"):
                        return None
                    return tarinfo
                tar.add(str(src_dir), arcname="src", filter=_filter)
            return buf.getvalue()

        try:
            tar_data = await loop.run_in_executor(None, _generate_code_tarball)
            headers = {
                "Content-Type": "application/x-gzip",
                "Content-Disposition": 'attachment; filename="src_code.tar.gz"',
                "ETag": f'"{code_hash}"',
                "X-Code-Hash": code_hash,
                "Cache-Control": "no-cache"
            }
            if node_id:
                if not hasattr(self, "ha_slave_delivered_update_nodes"):
                    self.ha_slave_delivered_update_nodes = {}
                self.ha_slave_delivered_update_nodes[node_id] = now_ts
                logger.info(f"✓ [HA] Delivered code snapshot to node '{node_id}'. Force update flag consumed.")

            return web.Response(body=tar_data, headers=headers)
        except Exception as e:
            logger.error(f"[HA] Failed to generate code snapshot: {e}", exc_info=True)
            return web.json_response({"error": f"Failed to generate code snapshot: {str(e)}"}, status=500)

    async def api_ha_broadcast_update(self, request: web.Request) -> web.Response:
        """Standby Slave ノードへ即時自己アップデートを指示する (HA Secret / Standby Setup Token または システム最高管理者のみ)"""
        authed_ha, _ = await self._is_ha_authorized(request)
        if not authed_ha and not self._is_internal_request(request):
            await self._require_admin(request)

        target_node_id = None
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict):
                    target_node_id = body.get("node_id")
            except Exception:
                pass

        if target_node_id:
            if not hasattr(self, "ha_slave_force_update_nodes"):
                self.ha_slave_force_update_nodes = {}
            self.ha_slave_force_update_nodes[target_node_id] = time.time()
            logger.info(f"📢 [HA Update] Targeted auto-update signal to HA Standby node '{target_node_id}'.")
            return web.json_response({"status": "ok", "message": f"HA Standby update targeted to {target_node_id}."})
        else:
            self.ha_force_update_time = time.time()
            logger.info("📢 [HA Update] Broadcasted auto-update signal to all HA Standby Slave nodes.")
            return web.json_response({"status": "ok", "message": "HA Standby update broadcasted."})

    async def api_ha_frequent_cache_snapshot(self, request: web.Request) -> web.StreamResponse:
        """
        Masterノードから再利用実績のある音声キャッシュ (hit_count >= 2) を tar.gz 形式で配信。
        Slaveノードの早朝自動同期および手動即時同期用。
        メモリ枯渇 (OOM) を防止するため、一時ファイル経由のストリーミング配信と件数・サイズ上限を適用。
        """
        authed, _ = await self._is_ha_authorized(request)
        if not authed:
            return web.json_response({"error": "Unauthorized: Invalid or missing HA shared secret"}, status=403)

        node_id = request.headers.get("X-HA-Node-ID")
        # 配信完了時間を記録（手動強制シグナルのワンショット消費）
        if node_id and hasattr(self, "ha_slave_delivered_cache_sync_nodes"):
            self.ha_slave_delivered_cache_sync_nodes[node_id] = time.time()

        # クライアント(Slave)側から通知されたディスク空き容量（安全マージン考慮用）
        client_disk_free = 0
        raw_free = request.headers.get("X-HA-Disk-Free-Bytes", "").strip()
        if raw_free and raw_free.isdigit():
            client_disk_free = int(raw_free)

        # 安全上限: 最大500ファイル、非圧縮合計150MB、またはSlave空き容量の30%
        MAX_FILES = 500
        MAX_UNCOMPRESSED_BYTES = 150 * 1024 * 1024
        if client_disk_free > 0:
            MAX_UNCOMPRESSED_BYTES = min(MAX_UNCOMPRESSED_BYTES, max(10 * 1024 * 1024, int(client_disk_free * 0.30)))

        loop = asyncio.get_running_loop()

        def _generate_cache_archive_file() -> Tuple[Optional[str], int, int]:
            db_path = getattr(self.config, "db_path", "/app/data/bot.db")
            if not os.path.exists(db_path):
                return None, 0, 0

            # 1. hit_count >= 2 のキャッシュレコードを優先度順に取得 (上限500件)
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            cur = con.cursor()
            cur.execute(
                "SELECT cache_key, provider FROM cache_metadata "
                "WHERE hit_count >= 2 "
                "AND COALESCE(provider, '') != 'voice_clone' "
                "AND COALESCE(speaker_id, '') NOT LIKE 'clone:%' "
                "ORDER BY hit_count DESC, created_at DESC LIMIT ?;",
                (MAX_FILES,)
            )
            rows = cur.fetchall()
            con.close()

            if not rows:
                return None, 0, 0

            # 一時ファイルへストリーミング書き込み (メモリ消費ゼロ)
            tmp_f = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
            tmp_path = tmp_f.name
            tmp_f.close()

            file_count = 0
            uncompressed_bytes = 0

            try:
                with tarfile.open(tmp_path, mode="w:gz") as tar:
                    for cache_key, provider in rows:
                        if uncompressed_bytes >= MAX_UNCOMPRESSED_BYTES:
                            break
                        if str(provider or "").lower() == CLONE_PROVIDER or "/" in str(cache_key or "") or str(cache_key or "").startswith("u"):
                            continue

                        file_path = self.cache_manager.get_file_path(cache_key, provider)
                        if not file_path.exists():
                            alt_dir = self.cache_manager.cache_dir if self.cache_manager.get_cache_dir(provider) == self.cache_manager.voicevox_cache_dir else self.cache_manager.voicevox_cache_dir
                            alt_path = alt_dir / cache_key
                            if alt_path.exists():
                                file_path = alt_path
                            else:
                                continue

                        try:
                            stat = file_path.stat()
                            if stat.st_size <= 44:
                                continue
                            cat = "local" if (str(provider).lower() in self.cache_manager.LOCAL_PROVIDERS or str(provider).lower().startswith("vv_")) else "cloud"
                            tar.add(str(file_path), arcname=f"{cat}/{cache_key}")
                            file_count += 1
                            uncompressed_bytes += stat.st_size
                        except OSError:
                            pass

                archive_size = os.path.getsize(tmp_path)
                if file_count == 0 or archive_size == 0:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                    return None, 0, 0

                return tmp_path, file_count, archive_size
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
                raise

        tmp_path, file_count, archive_size = await loop.run_in_executor(None, _generate_cache_archive_file)
        if not tmp_path or file_count == 0:
            return web.json_response({"message": "No frequent cache files found to sync", "file_count": 0}, status=200)

        # FileResponse には on_finish が無いため、StreamResponse で逐次送信し finally で一時ファイルを確実に削除する
        response = web.StreamResponse(
            headers={
                "Content-Type": "application/gzip",
                "Content-Disposition": 'attachment; filename="frequent_cache.tar.gz"',
                "X-Cache-Count": str(file_count),
                "X-Archive-Size": str(archive_size)
            }
        )
        response.content_length = archive_size
        logger.info(f"✨ [HA] Streaming frequent cache archive: {file_count} files ({archive_size} bytes) for Slave '{node_id or 'unknown'}'")

        try:
            await response.prepare(request)
            with open(tmp_path, "rb") as f:
                while True:
                    chunk = await loop.run_in_executor(None, f.read, 1024 * 1024)
                    if not chunk:
                        break
                    await response.write(chunk)
            await response.write_eof()
        except (ConnectionResetError, asyncio.CancelledError) as e:
            logger.info(f"[HA] Cache snapshot stream interrupted by client: {type(e).__name__}")
        finally:
            try:
                if os.path.exists(tmp_path):
                    await asyncio.to_thread(os.unlink, tmp_path)
            except Exception:
                pass
        return response

    async def api_system_trigger_cache_sync(self, request: web.Request) -> web.Response:
        """WebUIからStandbyノードへのキャッシュ同期シグナルを発行"""
        await self._require_admin(request)

        target_node_id = None
        if request.can_read_body:
            try:
                body = await request.json()
                if isinstance(body, dict):
                    target_node_id = body.get("node_id")
            except Exception:
                pass

        now = time.time()
        if not hasattr(self, "ha_slave_force_cache_sync_nodes"):
            self.ha_slave_force_cache_sync_nodes = {}

        if target_node_id:
            self.ha_slave_force_cache_sync_nodes[target_node_id] = now
            msg = f"Standbyノード '{target_node_id}' へのキャッシュ同期シグナルを送信しました。"
            logger.info(f"📢 [HA Cache Sync] Targeted cache sync signal to HA Standby node '{target_node_id}'.")
            return web.json_response({"status": "ok", "message": msg, "target": target_node_id})
        else:
            self.ha_force_cache_sync_time = now
            msg = "全Standbyノードへの一括キャッシュ同期シグナルを送信しました。"
            logger.info("📢 [HA Cache Sync] Broadcasted cache sync signal to all HA Standby Slave nodes.")
            return web.json_response({"status": "ok", "message": msg, "target": "all"})

    async def api_system_speculative_cache_status(self, request: web.Request) -> web.Response:
        """投機的キャッシュ事前生成（ホットワードプレウォーム）の稼働状況と候補フレーズを取得"""
        await self._require_admin(request)
        prewarm = getattr(self.bot, "prewarm_service", None) if self.bot else None

        candidates_data = {"alltime": [], "recent": [], "combined": []}
        db_obj = self.db or getattr(self.bot, "db", None)
        if db_obj and hasattr(db_obj, "get_frequent_phrases_for_prewarm"):
            try:
                res = await db_obj.get_frequent_phrases_for_prewarm(days=3, min_hits=3, max_length=15, limit=30)
                if isinstance(res, dict):
                    candidates_data = res
                else:
                    candidates_data = {"alltime": res, "recent": [], "combined": res}
            except Exception as e:
                logger.warning(f"Error fetching speculative candidates: {e}")

        target_speakers = []
        if prewarm and hasattr(prewarm, "_get_speculative_target_speakers"):
            try:
                target_speakers = await prewarm._get_speculative_target_speakers(quiet=True)
            except TypeError:
                target_speakers = await prewarm._get_speculative_target_speakers()
            except Exception as e:
                logger.warning(f"Error fetching speculative target speakers: {e}")
        elif db_obj and hasattr(db_obj, "get_configured_speakers"):
            try:
                target_speakers = await db_obj.get_configured_speakers()
            except Exception:
                pass

        detailed_target_speakers = []
        for spk in target_speakers:
            prov = "azure"
            name = spk
            if prewarm and hasattr(prewarm, "_resolve_speaker_provider"):
                prov = prewarm._resolve_speaker_provider(spk)
            elif spk.startswith("vv_"):
                prov = "voicevox"
            elif spk.startswith("ci_"):
                prov = "coeiroink"
            elif spk.startswith("sv_"):
                prov = "sharevox"
            elif spk.startswith("g_"):
                prov = "google"

            if prewarm and hasattr(prewarm, "get_speaker_display_name"):
                name = prewarm.get_speaker_display_name(spk)
            elif self.config and hasattr(self.config, "voices") and spk in self.config.voices:
                name = self.config.voices[spk].name
            elif spk.startswith("g_"):
                parts = spk.split("_")
                if len(parts) >= 3:
                    name = f"Google {parts[1].capitalize()} {parts[2].upper()}"

            detailed_target_speakers.append({
                "id": spk,
                "name": name,
                "provider": prov
            })

        status = {
            "is_running": getattr(prewarm, "_speculative_running", False) if prewarm else False,
            "last_run_time": getattr(prewarm, "last_speculative_run_time", None) if prewarm else None,
            "last_stats": getattr(prewarm, "last_speculative_stats", {}) if prewarm else {},
            "candidates_hybrid": candidates_data,
            "candidates_top20": candidates_data.get("combined", []),
            "target_speakers": detailed_target_speakers,
            "daily_schedule": "04:30 JST (Early morning idle batch -> 05:00 Standby HA sync)"
        }
        return web.json_response(status)

    async def api_system_speculative_cache_trigger(self, request: web.Request) -> web.Response:
        """手動で投機的キャッシュ事前生成を即時実行（オプションで完了後Standby同期シグナルも連動）"""
        await self._require_admin(request)
        prewarm = getattr(self.bot, "prewarm_service", None) if self.bot else None
        if not prewarm:
            return web.json_response({"error": "IntelligentPrewarmService is not running on this node"}, status=400)

        data = {}
        try:
            if request.can_read_body:
                data = await request.json()
        except Exception:
            pass

        days = int(data.get("days", 3))
        min_hits = int(data.get("min_hits", 3))
        sync_standby = bool(data.get("sync_standby", True))

        if getattr(prewarm, "_speculative_running", False):
            return web.json_response({"status": "already_running", "message": "投機的キャッシュ生成は既に実行中です。"}, status=409)

        async def _run_and_sync():
            try:
                res = await prewarm.run_speculative_prewarm(days=days, min_hits=min_hits, max_candidates=30)
                generated = res.get("generated", 0) if isinstance(res, dict) else 0
                if sync_standby and generated > 0:
                    logger.info(f"📢 [Speculative Prewarm] Triggering follow-up HA cache sync to Standby nodes ({generated} new files)...")
                    self.ha_force_cache_sync_time = time.time()
                elif sync_standby:
                    logger.info("⏭️ [Speculative Prewarm] 0 new files generated (all cached); skipping redundant HA Standby cache sync.")
            except Exception as e:
                logger.error(f"Error in manual speculative prewarm: {e}", exc_info=True)

        asyncio.create_task(_run_and_sync(), name="manual_speculative_prewarm_task")
        return web.json_response({
            "status": "started",
            "message": f"投機的キャッシュ事前生成を開始しました (条件: 直近{days}日間で{min_hits}回以上使用)。完了後にStandbyへの同期シグナルを{'送信します' if sync_standby else 'スキップします'}。"
        })

    async def api_system_get_manager_nodes(self, request: web.Request) -> web.Response:
        """Master-Slave HA 構成のノード一覧と死活状況を取得 (管理者のみ)"""
        await self._require_admin(request)
        now = time.time()
        active_bots = self.bot_pool.get_active_bot_count() if (self.bot_pool and hasattr(self.bot_pool, "get_active_bot_count")) else 1

        host_info = get_host_system_info()
        local_ips = host_info.get("local_ips", [])
        primary_local_ip = next((ip for ip in local_ips if not ip.startswith("172.")), local_ips[0] if local_ips else "")
        master_port = int(os.getenv("HOST_WEB_PORT", getattr(self.config, "web_port", 8088)) or 8088)

        master_st = (await self._worker_settings()).get("master_primary", {})
        master_owner = master_st.get("owner_name") or ""
        master_owner_uid = master_st.get("owner_user_id") or 0

        master_fp = runtime_image.current_runtime_fingerprint()
        master_info = {
            "node_id": "master_primary",
            "instance_id": getattr(self, "master_instance_id", "master_primary"),
            "role": "master",
            "hostname": host_info.get("hostname") or socket.gethostname(),
            "container_hostname": host_info.get("container_hostname") or socket.gethostname(),
            "os_name": host_info.get("os_name", "Linux"),
            "kernel": host_info.get("kernel", ""),
            "docker_version": host_info.get("docker_version", "N/A"),
            "ip": request.host.split(":")[0] if request.host else "127.0.0.1",
            "local_ip": primary_local_ip,
            "local_ips": local_ips,
            "port": master_port,
            "status": "active",
            "status_display": "稼働中 (Active Master)",
            "active_bots": active_bots,
            "version": AGENT_VERSION,
            "python_version": runtime_image.python_version_str(),
            "runtime_fingerprint": master_fp,
            "is_current": True,
            "uptime_seconds": int(now - getattr(self, "_start_time", now)),
            "owner_name": master_owner,
            "owner_user_id": master_owner_uid
        }

        slaves_list = []
        w_settings_map = await self._worker_settings()
        for node_id, slave in list(self.ha_slaves.items()):
            last_seen = slave.get("last_seen", 0)
            is_revoked = node_id in self.ha_revoked_nodes or slave.get("status") == "revoked"
            # 60秒以上アクセスがなければ offline 判定
            is_online = (now - last_seen) < 60.0 and not is_revoked
            status = "revoked" if is_revoked else ("online" if is_online else "offline")
            status_display = "停止・除外済 (Revoked)" if is_revoked else ("待機中 (Standby)" if is_online else "切断 (Offline)")

            priority = slave.get("priority", 1)
            cpu_cores = slave.get("cpu_cores", 1)
            memory_gb = slave.get("memory_gb", 0.0)
            os_name = slave.get("os_name", "")
            docker_ver = slave.get("docker_version", "")
            local_ip = slave.get("local_ip", "")
            is_direct = bool(slave.get("is_direct_verified", False))
            direct_url = slave.get("direct_url", "")

            slave_st = w_settings_map.get(node_id, {})
            slave_owner = slave.get("owner_name") or slave_st.get("owner_name") or ""
            slave_owner_uid = slave.get("owner_user_id") or slave_st.get("owner_user_id") or 0

            slaves_list.append({
                "node_id": node_id,
                "hostname": slave.get("hostname", "unknown"),
                "container_hostname": slave.get("container_hostname", ""),
                "ip": slave.get("ip", "unknown"),
                "local_ip": local_ip,
                "is_direct_verified": is_direct,
                "direct_url": direct_url,
                "priority": priority,
                "priority_display": f"Priority {priority}" + (" (第1待機系・最速昇格)" if priority == 1 else f" (第{priority}待機系)"),
                "cpu_cores": cpu_cores,
                "memory_gb": memory_gb,
                "os_name": os_name,
                "docker_version": docker_ver,
                "spec_display": f"{cpu_cores} Cores / {memory_gb:.1f} GB RAM" if memory_gb > 0 else f"{cpu_cores} Cores",
                "last_seen": last_seen,
                "last_seen_ago": int(now - last_seen) if last_seen > 0 else -1,
                "last_sync": slave.get("last_sync", 0),
                "last_sync_ago": int(now - slave.get("last_sync", 0)) if slave.get("last_sync", 0) > 0 else -1,
                "status": status,
                "status_display": status_display,
                "user_agent": slave.get("user_agent", ""),
                "owner_name": slave_owner,
                "owner_user_id": slave_owner_uid,
                "python_version": slave.get("python_version", ""),
                "runtime_fingerprint": slave.get("runtime_fingerprint", ""),
                # 指紋が Master と違う (または指紋導入前の旧イメージ) = イメージ更新待ち
                "runtime_outdated": bool(master_fp) and slave.get("runtime_fingerprint", "") != master_fp,
                "image_update_status": slave.get("image_update_status", ""),
            })

        # オンライン優先、その中で Priority 昇順 (1, 2, 3...)
        slaves_list.sort(key=lambda s: (
            0 if s["status"] == "online" else (1 if s["status"] == "offline" else 2),
            s["priority"],
            -s["last_seen"]
        ))

        return web.json_response({
            "status": "ok",
            "master": master_info,
            "slaves": slaves_list,
            "ha_secret_configured": bool(self.config.ha_secret),
            "total_nodes": 1 + len(slaves_list),
            "recommended_standbys": 2
        })

    async def api_system_set_manager_nodes_priority(self, request: web.Request) -> web.Response:
        """Manager Slave ノードの Priority (昇格優先度) を更新・整列 (管理者のみ)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        action = data.get("action", "")
        if action == "auto_spec":
            # スペック順に自動整列 (RAM大 > CPUコア大 > 先着順)
            valid_slaves = [
                (nid, s) for nid, s in self.ha_slaves.items()
                if nid not in self.ha_revoked_nodes and s.get("status") != "revoked"
            ]
            valid_slaves.sort(key=lambda item: (
                -(item[1].get("memory_gb") or 0.0),
                -(item[1].get("cpu_cores") or 1),
                item[1].get("first_seen") or 0.0
            ))
            for idx, (nid, s) in enumerate(valid_slaves, start=1):
                s["priority"] = idx
            self._save_ha_nodes()
            return web.json_response({
                "status": "ok",
                "message": "スペック順 (RAM・CPU大) に優先度を自動整列しました。"
            })

        # 一括指定
        node_priorities = data.get("node_priorities")
        if node_priorities and isinstance(node_priorities, list):
            for item in node_priorities:
                nid = str(item.get("node_id", "")).strip()
                p = item.get("priority")
                if nid in self.ha_slaves and isinstance(p, int) and p > 0:
                    self.ha_slaves[nid]["priority"] = p
            self._save_ha_nodes()
            return web.json_response({"status": "ok", "message": "優先度を更新しました。"})

        # 単一指定
        node_id = str(data.get("node_id", "")).strip()
        priority = data.get("priority")
        if node_id and node_id in self.ha_slaves and isinstance(priority, int) and priority > 0:
            self.ha_slaves[node_id]["priority"] = priority
            self._save_ha_nodes()
            return web.json_response({
                "status": "ok",
                "message": f"ノード '{node_id}' の優先度を Priority {priority} に更新しました。"
            })

        return web.json_response({"error": "node_id and valid priority (positive integer) or action is required"}, status=400)

    async def api_system_set_manager_nodes_owner(self, request: web.Request) -> web.Response:
        """指定した Manager Node (Slave または Master) の所有者を更新 (管理者のみ)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        node_id = str(data.get("node_id", "")).strip()
        owner_name = str(data.get("owner_name", "")).strip()[:100]
        if not node_id:
            return web.json_response({"error": "node_id is required"}, status=400)

        user = self._require_login_user(request)
        if node_id == "master_primary":
            await self.db.update_worker_owner("master_primary", owner_name, int(user["user_id"]))
            self._worker_settings_cache = None
            return web.json_response({
                "status": "ok",
                "node_id": node_id,
                "owner_name": owner_name,
                "message": f"主系ノードの所有者を「{owner_name or '未設定'}」に更新しました。"
            })

        if node_id in self.ha_slaves:
            self.ha_slaves[node_id]["owner_name"] = owner_name
            self._save_ha_nodes(force=True)
            await self.db.update_worker_owner(node_id, owner_name, int(user["user_id"]))
            self._worker_settings_cache = None
            return web.json_response({
                "status": "ok",
                "node_id": node_id,
                "owner_name": owner_name,
                "message": f"待機ノード '{node_id}' の所有者を「{owner_name or '未設定'}」に更新しました。"
            })

        return web.json_response({"error": f"Manager Node '{node_id}' not found"}, status=404)

    async def api_system_revoke_manager_node(self, request: web.Request) -> web.Response:
        """指定した Slave Node を除外・自律停止対象に登録 (管理者のみ)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        node_id = str(data.get("node_id", "")).strip()
        if not node_id:
            return web.json_response({"error": "node_id is required"}, status=400)

        self.ha_revoked_nodes.add(node_id)
        if node_id in self.ha_slaves:
            self.ha_slaves[node_id]["status"] = "revoked"
            self.ha_slaves[node_id]["revoked_at"] = time.time()
        self._save_ha_nodes()

        logger.warning(f"🛑 [HA] Manager Slave '{node_id}' has been marked as REVOKED by admin. Next heartbeat will return HTTP 410 Gone.")
        return web.json_response({
            "status": "ok",
            "message": f"Slave '{node_id}' を除外・停止対象に登録しました。次回ハートビート時に自律停止指令 (410 Gone) が送出されます。",
            "node_id": node_id
        })

    async def api_system_delete_manager_node(self, request: web.Request) -> web.Response:
        """指定した Slave Node の登録履歴を完全に削除 (管理者のみ)"""
        await self._require_admin(request)
        node_id = request.match_info.get("node_id", "").strip()
        if not node_id:
            return web.json_response({"error": "node_id is required"}, status=400)

        removed = False
        if node_id in self.ha_slaves:
            del self.ha_slaves[node_id]
            removed = True
        if node_id in self.ha_revoked_nodes:
            self.ha_revoked_nodes.remove(node_id)
            removed = True

        self._save_ha_nodes()
        return web.json_response({
            "status": "ok",
            "message": f"Slave '{node_id}' の登録情報を削除しました。",
            "removed": removed
        })
    async def handle_worker_agent_script(self, request: web.Request) -> web.Response:
        """Worker Agent スクリプト (agent.py) を配信 - Worker 側がインストール時に取得 (src.version.AGENT_VERSION と完全同期)"""
        agent_paths = [
            Path(__file__).resolve().parent / "static" / "agent.py",
            Path(__file__).resolve().parent.parent.parent / "docker" / "worker" / "agent" / "agent.py",
        ]
        for p in agent_paths:
            if p.exists():
                content = p.read_text(encoding="utf-8")
                # AGENT_VERSION を src.version.AGENT_VERSION (単一管理元) と確実に同期して配信
                content = re.sub(r'AGENT_VERSION\s*=\s*["\'][^"\']*["\']', f'AGENT_VERSION = "{AGENT_VERSION}"', content)
                resp = web.Response(text=content, content_type="text/plain", charset="utf-8")
                resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                return resp
        return web.Response(text="# agent.py not found", status=404, content_type="text/plain", charset="utf-8")


    async def handle_login(self, request: web.Request) -> web.Response:
        if not self.auth.is_configured():
            return web.Response(
                text="<h2>Discord Client ID / Secret が未設定です。</h2>"
                     "<p>.env ファイルで <code>DISCORD_CLIENT_ID</code> および <code>DISCORD_CLIENT_SECRET</code> を設定してください。</p>",
                content_type="text/html",
                status=500
            )
        # prompt パラメータ: 通常は 'none' (承認済み環境なら0クリック自動通過)
        # 手動で承認画面を出したい場合 (?force_prompt=1 または ?prompt=consent) は 'consent'
        force_prompt = request.query.get("force_prompt") == "1" or request.query.get("prompt") == "consent"
        prompt = "consent" if force_prompt else "none"

        state = secrets.token_urlsafe(32)
        login_url = self.auth.get_login_url(state=state, prompt=prompt)
        is_https = self._is_https_request(request)
        response = web.HTTPFound(login_url)
        response.set_cookie(
            "oauth_state",
            state,
            max_age=600,
            httponly=True,
            samesite="Lax",
            secure=is_https
        )
        raise response

    async def handle_callback(self, request: web.Request) -> web.Response:
        code = request.query.get("code")
        error = request.query.get("error")
        error_description = request.query.get("error_description", "")
        received_state = request.query.get("state")
        expected_state = request.cookies.get("oauth_state")
        is_https = self._is_https_request(request)

        # prompt=none の場合、未承認ユーザーに対して Discord は interaction_required または consent_required を返す
        # この場合、エラー画面にせず自動的に prompt=consent で通常認可画面へ再リダイレクトする (0クリック自動通過と初回アクセスの両立)
        if error in ("interaction_required", "consent_required", "login_required"):
            logger.info(f"OAuth2 prompt=none resulted in {error}. Automatically falling back to prompt=consent.")
            state = secrets.token_urlsafe(32)
            login_url = self.auth.get_login_url(state=state, prompt="consent")
            resp = web.HTTPFound(login_url)
            resp.set_cookie(
                "oauth_state",
                state,
                max_age=600,
                httponly=True,
                samesite="Lax",
                secure=is_https
            )
            raise resp

        if error or not code:
            logger.warning(f"OAuth2 callback error or missing code: {error} ({error_description})")
            resp = web.HTTPFound("/?error=oauth_cancelled")
            resp.del_cookie("oauth_state")
            raise resp

        # CSRF state パラメータ検証
        if not expected_state or not received_state or not hmac.compare_digest(expected_state, received_state):
            logger.warning(
                f"OAuth2 CSRF state mismatch. Expected={bool(expected_state)}, Received={bool(received_state)}"
            )
            resp = web.HTTPFound("/?error=csrf_state_mismatch")
            resp.del_cookie("oauth_state")
            raise resp

        access_token = await self.auth.exchange_code(code)
        if not access_token:
            resp = web.Response(text="OAuth2トークンの取得に失敗しました。", status=400)
            resp.del_cookie("oauth_state")
            return resp

        user_info = await self.auth.fetch_user_info(access_token)
        if not user_info:
            resp = web.Response(text="ユーザー情報の取得に失敗しました。", status=400)
            resp.del_cookie("oauth_state")
            return resp

        user_id = int(user_info["id"])

        # サーバー参加判定 (Reflected XSS 防護および部外者への導入先サーバー名非開示)
        is_member = await self.auth.is_user_in_bot_guilds(user_id)
        if not is_member:
            import html as _html_mod
            safe_uname = _html_mod.escape(str(user_info.get("username") or "Unknown"))
            error_html = (
                "<!DOCTYPE html><html lang='ja'><head><meta charset='utf-8'>"
                "<title>アクセス制限 - Distributed TTS</title>"
                "<style>body{background:#121316;color:#e1e2e6;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}"
                ".card{background:#1e1f22;padding:40px;border-radius:12px;max-width:500px;text-align:center;box-shadow:0 8px 24px rgba(0,0,0,0.4);border:1px solid #ff4757;}"
                "h2{color:#ff4757;margin-top:0;}p{line-height:1.6;color:#a0a4ab;}.btn{display:inline-block;margin-top:20px;padding:10px 24px;background:#5865F2;color:white;text-decoration:none;border-radius:8px;font-weight:bold;}"
                "</style></head><body><div class='card'>"
                "<h2>⚠️ アクセスできません</h2>"
                f"<p>アカウント <strong>{safe_uname}</strong> は、このBotが導入されているDiscordサーバーに参加していません。</p>"
                "<a href='/' class='btn'>トップへ戻る</a>"
                "</div></body></html>"
            )
            resp = web.Response(text=error_html, content_type="text/html", status=403)
            resp.del_cookie("oauth_state")
            return resp

        # システム最高管理者判定 (DISCORD_OWNER_USER_ID / ADMIN_USER_IDS のみ。単一ギルド管理者はギルド権限APIで個別評価)
        is_admin = self._is_system_admin_uid(user_id)

        # Master (主系) / 同居 Worker の所有者自動バインド (アイデア A & B ハイブリッド)
        await self._auto_bind_host_nodes_owner(user_info, is_admin=is_admin)

        # 認証成功: セッションCookieを設定 (30日間有効)
        token = self.auth.create_session_token(user_info, max_age=86400 * 30, is_admin=is_admin)
        response = web.HTTPFound("/")
        response.del_cookie("oauth_state")
        response.set_cookie(
            "ttsbot_session",
            token,
            max_age=86400 * 30,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=is_https
        )
        return response

    async def handle_magic_login(self, request: web.Request) -> web.Response:
        """
        【A案】本人専用ワンタイム・マジックリンク (HMAC署名 + 単一消費) ハンドラ
        GET /magic?token=... または GET /api/auth/magic?token=...
        """
        token = request.query.get("token", "").strip()
        if not token:
            raise web.HTTPFound("/?error=missing_magic_token")

        login_info = self.auth.consume_magic_login(token)
        if not login_info:
            logger.warning("Invalid or expired magic login token consumed.")
            error_html = (
                "<!DOCTYPE html><html lang='ja'><head><meta charset='utf-8'>"
                "<title>マジックリンク期限切れ - Distributed TTS</title>"
                "<style>body{background:#121316;color:#e1e2e6;font-family:sans-serif;display:flex;align-items:center;justify-content:center;height:100vh;margin:0;}"
                ".card{background:#1e1f22;padding:40px;border-radius:12px;max-width:500px;text-align:center;box-shadow:0 8px 24px rgba(0,0,0,0.4);border:1px solid #ff4757;}"
                "h2{color:#ff4757;margin-top:0;}p{line-height:1.6;color:#a0a4ab;}.btn{display:inline-block;margin-top:20px;padding:10px 24px;background:#5865F2;color:white;text-decoration:none;border-radius:8px;font-weight:bold;}"
                "</style></head><body><div class='card'>"
                "<h2>⚠️ マジックリンクの有効期限切れ</h2>"
                "<p>このワンタイムログインURLはすでに使用されたか、有効期限（10分）が切れています。</p>"
                "<p style='font-size:13px;'>Discord のコマンド返答ボタンから再度リンクを発行するか、通常のログインを行ってください。</p>"
                "<a href='/' class='btn'>トップページへ</a>"
                "</div></body></html>"
            )
            return web.Response(text=error_html, content_type="text/html", status=403)

        # オープンリダイレクト完全防御 (CWE-601): CodeQL Taint Tracker 遮断のための定数ホワイトリストマッピング
        ALLOWED_REDIRECT_PATHS = {
            "/": "/",
            "/#voice": "/#voice",
            "/#words": "/#words",
            "/#volunteer": "/#volunteer",
            "/#server": "/#server",
            "/#infrastructure": "/#infrastructure",
            "/#help": "/#help",
        }
        raw_path = str(login_info.get("target_path", "/")).strip()
        target_path = ALLOWED_REDIRECT_PATHS.get(raw_path, "/")

        user_data = login_info.get("user_data", {})
        is_admin = bool(login_info.get("is_admin", False))

        # Master / 同居 Worker の所有者自動バインド
        await self._auto_bind_host_nodes_owner(user_data, is_admin=is_admin)

        session_token = login_info.get("session_token", "")
        # Cookie インジェクション完全防護 (CWE-20): 内部生成トークンの検証 & サニタイズ
        safe_session_token = re.sub(r"[^A-Za-z0-9_\-=.]", "", session_token)
        if not safe_session_token or "." not in safe_session_token or not re.match(r"^[A-Za-z0-9_\-=]+\.[a-f0-9]+$", safe_session_token):
            raise web.HTTPInternalServerError(text="Invalid session token generated.")

        resp = web.HTTPFound(target_path)
        resp.set_cookie(
            "ttsbot_session",
            safe_session_token,
            max_age=86400 * 30,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=self._is_https_request(request)
        )
        logger.info(f"✨ [MagicLogin] User {user_data.get('username', 'User')} ({user_data.get('id', 0)}) successfully logged in via one-time magic link.")
        raise resp

    async def api_auth_config(self, request: web.Request) -> web.Response:
        """フロントエンド用の認証構成情報 (動的 Redirect URI 等) を返却"""
        proto = "https" if ("https" in (request.headers.get("X-Forwarded-Proto") or request.headers.get("CF-Visitor", ""))) else (request.scheme or "http")
        host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or request.host or "localhost:8088"
        dynamic_redirect_uri = f"{proto}://{host}/callback"
        return web.json_response({
            "is_configured": self.auth.is_configured(),
            "client_id": self.auth.client_id,
            "dynamic_redirect_uri": dynamic_redirect_uri,
            "configured_redirect_uri": self.auth.redirect_uri
        })

    async def api_auth_discord_app_login_request(self, request: web.Request) -> web.Response:
        """
        【B案】Discordアプリ ワンタップ承認ログイン要求 (番号確認付き)
        """
        # IPレートリミット確認 (1分間に3回まで)
        client_ip = request.headers.get("CF-Connecting-IP") or request.headers.get("X-Forwarded-For") or request.remote or "unknown"
        if "," in client_ip:
            client_ip = client_ip.split(",")[0].strip()

        if not self.auth.check_ip_rate_limit(client_ip, max_requests=3, window_sec=60.0):
            return web.json_response({
                "success": False,
                "error": "リクエスト回数が多すぎます。少し時間をおいてから再試行してください（1分間に最大3回まで）。"
            }, status=429)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "無効なJSONリクエストです。"}, status=400)

        query = str(data.get("username_or_id", "")).strip()
        if not query:
            return web.json_response({"success": False, "error": "Discordのユーザー名またはユーザーIDを入力してください。"}, status=400)

        # 対象ユーザーの特定
        target_user = None

        # 1. ID指定の場合 (Bot参加サーバーに所属しているメンバーのみ受け付け: 部外者へのDM踏み台・在籍オラクル防止)
        if query.isdigit():
            uid = int(query)
            if self.bot and await self.auth.is_user_in_bot_guilds(uid):
                target_user = self.bot.get_user(uid)
                if not target_user:
                    try:
                        target_user = await self.bot.fetch_user(uid)
                    except Exception:
                        target_user = None

        # 2. ユーザー名 / グローバル名 / 表示名で検索
        if not target_user and self.bot and getattr(self.bot, "guilds", None):
            query_lower = query.lower().lstrip("@")
            for guild in self.bot.guilds:
                for member in guild.members:
                    if (
                        str(member.id) == query or
                        member.name.lower() == query_lower or
                        (member.global_name and member.global_name.lower() == query_lower) or
                        (member.nick and member.nick.lower() == query_lower)
                    ):
                        target_user = member
                        break
                if target_user:
                    break

        if not target_user:
            return web.json_response({
                "success": False,
                "error": f"ユーザー「{query}」が見つかりませんでした。Botが参加しているサーバーのメンバーであるか、正しいDiscord ID / ユーザー名を入力してください。"
            }, status=404)

        user_id = target_user.id
        username = getattr(target_user, "name", query)

        # ユーザー単位のクールダウン (60秒)
        if not self.auth.can_request_app_login_for_user(user_id, cooldown_sec=60.0):
            return web.json_response({
                "success": False,
                "error": f"ユーザー「{username}」宛ての承認リクエストは直前に送信されたばかりです。60秒以上あけてから再度お試しください。"
            }, status=429)

        # システム最高管理者判定 (DISCORD_OWNER_USER_ID / ADMIN_USER_IDS のみ)
        is_admin = self._is_system_admin_uid(user_id)

        user_agent = request.headers.get("User-Agent", "Unknown Browser")
        req_id, verify_code = self.auth.create_app_login_request(
            user_id=user_id,
            username=username,
            ip=client_ip,
            user_agent=user_agent,
            expires_in=120
        )

        user_data = {
            "id": user_id,
            "username": username,
            "global_name": getattr(target_user, "global_name", username) or username,
            "avatar": getattr(target_user, "avatar", None).key if getattr(target_user, "avatar", None) else ""
        }

        from src.cogs.commands import DiscordAppLoginView
        view = DiscordAppLoginView(
            req_id=req_id,
            auth=self.auth,
            user_id=user_id,
            user_data=user_data,
            verify_code=verify_code,
            is_admin=is_admin
        )

        ua_summary = user_agent[:60] + ("..." if len(user_agent) > 60 else "")
        embed = discord.Embed(
            title="📱 Webダッシュボード ログイン承認リクエスト",
            description=(
                f"ブラウザからあなたのDiscordアカウントでWebダッシュボードへのログインがリクエストされました。\n\n"
                f"ブラウザに表示されている確認番号が **【 {verify_code} 】** であることを確認し、\n"
                f"一致している場合のみ下の **[✅ 番号【 {verify_code} 】で承認する]** を押してください。"
            ),
            color=discord.Color.green()
        )
        embed.add_field(name="確認番号 (Number)", value=f"**{verify_code}**", inline=True)
        embed.add_field(name="接続元 IP", value=f"`{client_ip}`", inline=True)
        embed.add_field(name="端末 / ブラウザ", value=f"`{ua_summary}`", inline=False)
        embed.add_field(name="有効期限", value="**2分間 (120秒)**", inline=True)
        embed.set_footer(text="⚠️ 番号が一致しない場合や身に覚えがない場合は、絶対に承認せず [❌ 拒否する] を押すか無視してください。")

        try:
            await target_user.send(embed=embed, view=view)
        except discord.Forbidden:
            logger.warning(f"Could not send DM to user {user_id} (Forbidden).")
            return web.json_response({
                "success": False,
                "error": f"Botから「{username}」様へのDMを送信できませんでした（DMが拒否またはブロックされています）。Discordのプライバシー設定で「ダイレクトメッセージ」を許可するか、通常のOAuth2ログインをご利用ください。"
            }, status=403)
        except Exception as e:
            logger.error(f"Failed to send login approval DM: {e}")
            return web.json_response({
                "success": False,
                "error": f"承認メッセージの送信に失敗しました: {e}"
            }, status=500)

        return web.json_response({
            "success": True,
            "req_id": req_id,
            "verify_code": verify_code,
            "expires_in": 120,
            "username": username,
            "user_id": user_id
        })

    async def api_auth_discord_app_login_status(self, request: web.Request) -> web.Response:
        """
        【B案】Discordアプリ 承認状態ポーリング
        承認されたらレスポンスCookieに ttsbot_session を自動セットして返す
        """
        req_id = request.query.get("req_id", "").strip()
        if not req_id:
            return web.json_response({"status": "error", "error": "req_id is required"}, status=400)

        info = self.auth.get_app_login_status(req_id)
        resp = web.json_response(info)

        if info.get("status") == "approved" and info.get("session_token"):
            token = info["session_token"]
            # Cookie インジェクション完全防護 (CWE-20): トークン形式検証 & サニタイズ
            safe_token = re.sub(r"[^A-Za-z0-9_\-=.]", "", token)
            if safe_token and "." in safe_token and re.match(r"^[A-Za-z0-9_\-=]+\.[a-f0-9]+$", safe_token):
                resp.set_cookie(
                    "ttsbot_session",
                    safe_token,
                    max_age=86400 * 30,
                    path="/",
                    httponly=True,
                    samesite="Lax",
                    secure=self._is_https_request(request)
                )
                user_data = self.auth.verify_session_token(safe_token)
                if user_data:
                    safe_create_task(self._auto_bind_host_nodes_owner(user_data, is_admin=bool(user_data.get("is_admin", False))))

        return resp

    async def handle_logout(self, request: web.Request) -> web.Response:
        response = web.HTTPFound("/")
        response.del_cookie("ttsbot_session")
        return response

    # --- API ハンドラ ---

    async def api_get_me(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        user_id = user["user_id"]

        guild_id_str = request.query.get("guild_id")
        guild_id: Optional[int] = None
        if guild_id_str:
            try:
                guild_id = int(guild_id_str)
            except (ValueError, TypeError):
                guild_id = None

        available_speakers = list(self.config.voices.keys())
        settings = await self.db.get_or_create_user_settings(
            user_id=user_id,
            available_speaker_ids=available_speakers,
            default_pitch=self.config.default_pitch,
            default_speed=self.config.default_speed,
            strip_name_brackets=True,
            guild_id=guild_id
        )

        avatar_url = ""
        if user.get("avatar"):
            avatar_url = f"https://cdn.discordapp.com/avatars/{user_id}/{user['avatar']}.png"

        return web.json_response({
            "user": {
                "id": str(user_id),
                "username": user["username"],
                "global_name": user.get("global_name", user["username"]),
                "avatar_url": avatar_url
            },
            "voice": settings,
            "current_guild_id": str(guild_id) if guild_id else None
        })

    async def api_update_voice(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        data = await request.json()

        speaker_id = data.get("speaker_id")
        pitch = data.get("pitch")
        speed = data.get("speed")
        volume = data.get("volume")
        strip_name_brackets = data.get("strip_name_brackets")

        guild_id_raw = data.get("guild_id") or request.query.get("guild_id")
        guild_id: Optional[int] = None
        if guild_id_raw:
            try:
                guild_id = int(guild_id_raw)
            except (ValueError, TypeError):
                guild_id = None

        if not speaker_id:
            return web.json_response({"error": "Invalid speaker_id"}, status=400)

        if is_clone_speaker_id(speaker_id):
            uid = int(user.get("user_id") or 0)
            if not self._get_vc_crypto().is_enabled():
                return web.json_response({"error": "Voice clone feature is disabled"}, status=400)
            grant = await authorize_clone_use(self.db, speaker_id, uid, guild_id=guild_id)
            if grant is None or (grant.is_custom and not await self._is_member_of_guild(uid, guild_id)):
                return web.json_response({"error": "Forbidden: voice clone not authorized in this guild"}, status=403)
        elif speaker_id not in self.config.voices:
            return web.json_response({"error": "Invalid speaker_id"}, status=400)

        try:
            speed_val = float(speed) if speed is not None else 1.0
            if not (0.5 <= speed_val <= 2.0):
                return web.json_response({"error": "Speed must be between 0.5 and 2.0"}, status=400)
        except ValueError:
            return web.json_response({"error": "Invalid speed format"}, status=400)

        volume_val: Optional[float] = None
        if volume is not None:
            try:
                v = float(volume)
                if v > 2.0:
                    v = v / 100.0  # 80 -> 0.8
                volume_val = max(0.0, min(v, 2.0))
            except (ValueError, TypeError):
                volume_val = 0.8

        strip_brackets_val = bool(strip_name_brackets) if strip_name_brackets is not None else None

        try:
            updated = await self.db.update_user_settings(
                user_id=user["user_id"],
                speaker_id=speaker_id,
                pitch=str(pitch) if pitch is not None else "0%",
                speed=speed_val,
                volume=volume_val,
                strip_name_brackets=strip_brackets_val,
                guild_id=guild_id
            )
        except ValueError:
            return web.json_response({"error": "Forbidden speaker selection"}, status=403)

        # ローカル音声モデルの場合はバックグラウンドで先行ウォームアップ（モデルロード）を実行
        if hasattr(self, "resource_manager") and self.resource_manager:
            safe_create_task(
                self.resource_manager.warmup_voice_by_id(speaker_id),
                name=f"warmup_{speaker_id}"
            )

        self._trigger_member_name_precache(user["user_id"], guild_id=guild_id, warmup_model=True)
        return web.json_response({"success": True, "voice": updated})

    # --- ユーザー個人専用辞書 API (/api/me/dict) ---

    async def api_get_my_dict(self, request: web.Request) -> web.Response:
        """ログイン中ユーザー本人の個人専用辞書一覧を取得"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"user_id": "0", "dictionary": [], "requires_discord_login": True})
        entries = await self.db.get_user_dictionary_words(uid)
        return web.json_response({
            "user_id": str(uid),
            "dictionary": [{"word": w, "reading": r} for w, r in entries],
            "requires_discord_login": False,
        })

    async def api_upsert_my_dict(self, request: web.Request) -> web.Response:
        """ログイン中ユーザー本人の個人専用辞書に単語を登録・上書き"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "個人辞書を利用するにはDiscordアカウントでログインしてください。"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"error": "JSON object required"}, status=400)
        word = str(data.get("word") or "").strip()
        reading = str(data.get("reading") or "").strip()
        if not word or not reading:
            return web.json_response({"error": "単語と読み方の両方を入力してください。"}, status=400)
        if len(word) > 50 or len(reading) > 100:
            return web.json_response({"error": "単語は50文字以内、読み方は100文字以内で指定してください。"}, status=400)
        if any(ord(c) < 32 for c in word) or any(ord(c) < 32 for c in reading):
            return web.json_response({"error": "制御文字は使用できません。"}, status=400)
        existing = await self.db.get_user_dictionary_words(uid)
        if len(existing) >= 200 and not any(w == word for w, _ in existing):
            return web.json_response({"error": "個人辞書の登録上限（200件）に達しています。不要な単語を削除してください。"}, status=400)
        await self.db.add_user_dictionary_word(uid, word, reading)
        purged = await self.cache_manager.purge_by_word(word) if self.cache_manager else 0
        self._trigger_member_name_precache(uid, guild_id=None, warmup_model=False)
        return web.json_response({"success": True, "word": word, "reading": reading, "purged_cache_count": purged})

    async def api_delete_my_dict(self, request: web.Request) -> web.Response:
        """ログイン中ユーザー本人の個人専用辞書から単語を削除"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "個人辞書を利用するにはDiscordアカウントでログインしてください。"}, status=403)
        word = (request.match_info.get("word") or request.query.get("word") or "").strip()
        if not word:
            return web.json_response({"error": "Word is required"}, status=400)
        deleted = await self.db.delete_user_dictionary_word(uid, word)
        if not deleted:
            return web.json_response({"error": "Word not found"}, status=404)
        purged = await self.cache_manager.purge_by_word(word) if self.cache_manager else 0
        self._trigger_member_name_precache(uid, guild_id=None, warmup_model=False)
        return web.json_response({"success": True, "word": word, "purged_cache_count": purged})

    async def api_get_user_guild_voices(self, request: web.Request) -> web.Response:
        """ユーザーが所属する各サーバーでの設定一覧（同期元セレクター用）"""
        user = self._require_auth(request)
        user_id = user["user_id"]

        saved_list = await self.db.get_all_guild_user_settings(user_id)
        saved_map = {row["guild_id"]: row for row in saved_list}

        result = []
        for g in (self.bot.guilds if self.bot else []):
            # ユーザーが所属しているかチェック
            m = await self._get_or_fetch_member(g, user_id)
            if not m:
                continue

            voice_data = saved_map.get(g.id)
            speaker_id = voice_data["speaker_id"] if voice_data else ""
            v_cfg = self.config.voices.get(speaker_id) if speaker_id else None
            speaker_name = v_cfg.name if v_cfg else (speaker_id or "未設定 (初期値)")
            if is_custom_voice_id(parse_clone_owner_id(speaker_id)):
                speaker_name = "カスタム音声"
            elif is_clone_speaker_id(speaker_id):
                speaker_name = "マイボイス" if is_clone_owner(speaker_id, user_id) else "共有マイボイス"

            result.append({
                "guild_id": str(g.id),
                "guild_name": g.name,
                "guild_icon": g.icon.url if g.icon else None,
                "has_custom_setting": voice_data is not None,
                "speaker_id": speaker_id,
                "speaker_name": speaker_name,
                "pitch": voice_data["pitch"] if voice_data else "0%",
                "speed": voice_data["speed"] if voice_data else 1.0,
                "strip_name_brackets": voice_data.get("strip_name_brackets", True) if voice_data else True,
                "updated_at": voice_data["updated_at"] if voice_data else None
            })

        return web.json_response({"guilds": result})

    def _iter_vc_cogs(self) -> List[Any]:
        """マルチ Bot プール横断で VCHandlerCog を重複なく列挙する"""
        bots: List[Any] = []
        pool = getattr(self, "bot_pool", None)
        if pool and hasattr(pool, "get_all_bots"):
            bots.extend(pool.get_all_bots() or [])
        elif pool and hasattr(pool, "bots"):
            bots.extend(pool.bots.values())
        if getattr(self, "bot", None) is not None:
            bots.append(self.bot)
        cogs: List[Any] = []
        seen: set = set()
        for b in bots:
            if not b or not hasattr(b, "get_cog"):
                continue
            cog = b.get_cog("VCHandlerCog")
            if cog and id(cog) not in seen:
                seen.add(id(cog))
                cogs.append(cog)
        return cogs

    def _trigger_member_name_precache(
        self,
        user_id: int,
        guild_id: Optional[int] = None,
        warmup_model: bool = True,
    ) -> None:
        """VC 参加中メンバーの名前プレフィックス再プリキャッシュを全 Bot 横断で非同期予約する"""
        try:
            for cog in self._iter_vc_cogs():
                if hasattr(cog, "schedule_member_name_precache"):
                    cog.schedule_member_name_precache(
                        user_id=user_id,
                        guild_id=guild_id,
                        warmup_model=warmup_model,
                    )
        except Exception as e:
            logger.debug(f"Failed to trigger member name precache for user {user_id}: {e}")

    def _trigger_guild_vc_name_precache(
        self,
        guild_id: int,
        changed_words: Optional[Sequence[str]] = None,
    ) -> None:
        """サーバー辞書変更に伴う VC 参加中メンバーの名前プレフィックス再プリキャッシュを全 Bot 横断で予約する"""
        try:
            for cog in self._iter_vc_cogs():
                if hasattr(cog, "schedule_guild_vc_name_precache"):
                    cog.schedule_guild_vc_name_precache(
                        guild_id=guild_id,
                        changed_words=changed_words,
                    )
        except Exception as e:
            logger.debug(f"Failed to trigger guild VC name precache for guild {guild_id}: {e}")

    async def api_sync_voice(self, request: web.Request) -> web.Response:
        """指定サーバー (from_guild_id) の音声設定を現在のサーバー (to_guild_id) に同期"""
        user = self._require_auth(request)
        user_id = user["user_id"]
        data = await request.json()

        from_guild_id = data.get("from_guild_id")
        to_guild_id = data.get("to_guild_id")

        if not from_guild_id or not to_guild_id:
            return web.json_response({"error": "from_guild_id and to_guild_id are required"}, status=400)

        try:
            from_id = int(from_guild_id)
            to_id = int(to_guild_id)
        except (ValueError, TypeError):
            return web.json_response({"error": "Invalid guild IDs"}, status=400)

        src_settings = await self.db.get_guild_user_settings(from_id, user_id) or await self.db.get_user_settings(user_id)
        if src_settings and is_clone_speaker_id(src_settings.get("speaker_id")):
            src_spk = src_settings.get("speaker_id")
            if not is_clone_owner(src_spk, user_id):
                return web.json_response({"error": "Forbidden: cannot sync another user's voice clone"}, status=403)
            if not self._get_vc_crypto().is_enabled():
                return web.json_response({"error": "Voice clone feature is disabled"}, status=400)
            is_active, _ = await self.db.is_voice_clone_active_for_epoch(int(user_id))
            if not is_active:
                return web.json_response({"error": "Voice clone profile is not active"}, status=400)

        try:
            updated = await self.db.sync_guild_user_settings(
                user_id=user_id,
                from_guild_id=from_id,
                to_guild_id=to_id
            )
        except ValueError:
            return web.json_response({"error": "Forbidden speaker sync"}, status=403)

        if not updated:
            return web.json_response({"error": "Source guild voice settings not found"}, status=404)

        self._trigger_member_name_precache(user_id, guild_id=to_id, warmup_model=True)
        return web.json_response({"success": True, "voice": updated})

    async def api_preview_audio(self, request: web.Request) -> web.Response:
        """ブラウザ上で音声をテスト試聴するためのエンドポイント"""
        user = self._require_auth(request)
        data = await request.json()

        text = data.get("text", "こんにちは！これはテスト読み上げです。").strip()
        speaker_id = data.get("speaker_id", self.config.default_speaker)
        pitch = data.get("pitch", "0%")
        try:
            speed = float(data.get("speed", 1.0))
        except ValueError:
            speed = 1.0

        if not text:
            return web.json_response({"error": "Text is empty"}, status=400)

        preview_user_id = 0
        if is_clone_speaker_id(speaker_id):
            uid = int(user.get("user_id") or 0)
            voice_id = parse_clone_owner_id(speaker_id)
            if not is_clone_owner(speaker_id, uid):
                # 共有マイボイスとカスタム音声は、いまそのサーバーで使える人だけが試聴できる
                guild_id = data.get("guild_id")
                grant = await authorize_clone_use(self.db, speaker_id, uid, guild_id=guild_id)
                if grant is None or not await self._is_member_of_guild(uid, guild_id):
                    return web.json_response({"error": "この声は現在使えません。"}, status=403)
                # 読めるのは下の定型文だけなので、発言者名の前置きと利用回数の加算をせず、持ち主の試聴と同じ音声を使う
                uid = voice_id
            if not self._get_vc_crypto().is_enabled():
                return web.json_response({"error": "Voice clone feature is disabled"}, status=400)
            is_active, _ = await self.db.is_voice_clone_active_for_epoch(uid)
            if not is_active:
                return web.json_response({"error": "Voice clone profile is not active"}, status=400)
            if text not in _CLONE_PREVIEW_ALLOWLIST:
                return web.json_response({"error": "この声の試聴では、決まった文だけを再生できます。"}, status=400)
            preview_user_id = uid

        mood_token = None
        try:
            if preview_user_id:
                # 試聴にも保存済みのテンション設定を反映する
                mood_token = CURRENT_MOOD.set(resolve_mood(await self.db.get_voice_clone_profile(preview_user_id), text))
            # プレビュー用音声の取得 (通常は共有ID=0、クローンは本人IDで厳格分離)
            with background_synthesis():
                audio_path, meta = await get_audio_with_meta(
                    self.tts_manager,
                    user_id=preview_user_id,
                    speaker_id=speaker_id,
                    pitch=str(pitch),
                    speed=speed,
                    text=text
                )
            if preview_user_id and meta.get("is_fallback") and self._is_voice_clone_starting():
                return web.json_response({"error": VOICE_CLONE_STARTING_MESSAGE, "starting": True}, status=503)
            with open(audio_path, "rb") as f:
                content = f.read()

            return web.Response(
                body=content,
                content_type="audio/wav",
                headers={
                    "X-TTS-Provider": str(meta.get("provider") or ""),
                    "X-TTS-Fallback": "1" if meta.get("is_fallback") else "0",
                },
            )
        except Exception as e:
            logger.error(f"Error generating preview audio: {e}", exc_info=True)
            return web.json_response({"error": str(e)}, status=500)
        finally:
            if mood_token is not None:
                CURRENT_MOOD.reset(mood_token)

    def _is_voice_clone_starting(self) -> bool:
        """自動停止していたボイスクローンのエンジンを起動している途中か (試聴の案内に使う)"""
        client = getattr(self.tts_manager, "voice_clone_client", None)
        return client is not None and client.is_starting() is True

    async def api_get_voices(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        voices_list = []
        for v_id, v in self.config.voices.items():
            # フォールバック専用話者 (Edge-TTS や hidden 指定) はユーザー選択肢から除外
            if getattr(v, "hidden", False) or v.provider == "edge":
                continue
            voices_list.append({
                "id": v.id,
                "name": v.name,
                "gender": v.gender,
                "description": v.description,
                "provider": v.provider,
                "azure_voice": v.azure_voice,
                "google_voice": v.google_voice,
                "style_id": v.style_id
            })
        uid = int(user.get("user_id") or 0)
        if uid > 0 and self._get_vc_crypto().is_enabled() and self.db and hasattr(self.db, "is_voice_clone_active_for_epoch"):
            try:
                is_active, _ = await self.db.is_voice_clone_active_for_epoch(uid)
                if is_active:
                    voices_list.insert(0, {
                        "id": make_clone_speaker_id(uid),
                        "name": "マイボイス (合成音声)",
                        "gender": "custom",
                        "description": "本人限定ボイスクローン (合成音声)",
                        "provider": CLONE_PROVIDER,
                        "azure_voice": "",
                        "google_voice": "",
                        "style_id": None,
                        "is_clone": True,
                    })
            except Exception as e:
                logger.debug(f"Failed to check user voice clone status in api_get_voices: {e}")
        req_gid_raw = request.query.get("guild_id")
        if uid > 0 and self.db:
            try:
                custom = await self._custom_voice_choices(uid, req_gid_raw)
                own = 1 if voices_list and voices_list[0].get("is_clone") else 0
                voices_list[own:own] = custom
            except Exception as e:
                logger.warning(f"[CustomVoice] Failed to list custom voices: {e}")
        if uid > 0 and req_gid_raw and self._get_vc_crypto().is_enabled() and self.db and hasattr(self.db, "list_shared_voice_clones_for_user"):
            try:
                req_gid = int(req_gid_raw)
                guild = self.bot.get_guild(req_gid) if self.bot else None
                shared_list = (
                    await self.db.list_shared_voice_clones_for_user(uid, req_gid)
                    if await self._is_member_of_guild(uid, req_gid) else []
                )
                # 自分の声・カスタム音声の次に並べる
                pos = sum(1 for v in voices_list if v.get("is_clone"))
                for i, sh in enumerate(shared_list):
                    oid = int(sh["owner_user_id"])
                    owner = await self._get_or_fetch_member(guild, oid)
                    owner_name = f"{owner.display_name}さん" if owner else f"ID:{str(oid)[-4:]}"
                    voices_list.insert(pos + i, {
                        "id": make_clone_speaker_id(oid),
                        "name": f"{owner_name}の声 (共有・合成音声)",
                        "gender": "custom",
                        "description": "声の持ち主が、このサーバーで共有している合成音声です。読み上げでは、先に発言者の名前を既定の話者で読みます（1日50回まで）。",
                        "provider": CLONE_PROVIDER,
                        "azure_voice": "",
                        "google_voice": "",
                        "style_id": None,
                        "is_clone": True,
                        "is_shared_clone": True,
                    })
            except Exception as e:
                logger.warning(f"[VoiceClone] Failed to list shared voices: {e}")
        return web.json_response({"voices": voices_list})

    # --- 本人限定ボイスクローン API (/api/me/voice_clone/*) & 管理者通報 API ---

    async def api_get_my_voice_clone(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        enabled = self._get_vc_crypto().is_enabled()
        if uid <= 0 or not enabled:
            return web.json_response(
                {"enabled": enabled, "profile": None, "samples": [], "requires_discord_login": uid <= 0},
                headers={"Cache-Control": "no-store"},
            )
        prof = await self.db.get_voice_clone_profile(uid)
        safe_prof = None
        if prof:
            safe_prof = {
                "user_id": str(prof["user_id"]),
                "status": prof.get("status", "none"),
                "consent_version": prof.get("consent_version", ""),
                "consented_at": prof.get("consented_at"),
                "revoked_at": prof.get("revoked_at"),
                "auto_collect_enabled": bool(prof.get("auto_collect_enabled", 0)),
                "session_match_count": int(prof.get("session_match_count", 0) or 0),
                "has_reference": bool(prof.get("reference_rel_path")),
                "epoch": int(prof.get("epoch", 1) or 1),
                "share_mode": str(prof.get("share_mode") or "private"),
                "share_epoch": int(prof.get("share_epoch", 1) or 1),
                "cloud_inference_allowed": bool(prof.get("cloud_inference_allowed", 0)),
                "laugh_enabled": bool(prof.get("laugh_enabled", 1)),
            }
        raw_samples = await self.db.list_voice_clone_samples(uid)
        crypto = self._get_vc_crypto()
        dek: Optional[bytes] = None
        if prof and prof.get("wrapped_dek") and prof.get("status") != "revoked":
            try:
                dek = crypto.unwrap_dek(str(prof["wrapped_dek"]), uid)
            except Exception:
                dek = None
        prof_sha = str((prof or {}).get("reference_sha256") or "")
        samples = []
        active_ref_q = -1.0
        for s in raw_samples:
            src_type = str(s.get("source_type") or "")
            is_comp = src_type in COMPOSITE_SOURCE_TYPES
            audio_sha = str(s.get("audio_sha256") or "")
            is_active_ref = bool(prof_sha and audio_sha and audio_sha == prof_sha)
            if is_active_ref:
                active_ref_q = max(active_ref_q, float(s.get("quality_score") or 0.0))
            txt = ""
            if dek is not None and s.get("transcript_enc"):
                txt = crypto.decrypt_transcript(str(s.get("transcript_enc") or ""), dek, uid)[:80]
            samples.append({
                "id": s["id"],
                "source_type": src_type,
                "duration_sec": s.get("duration_sec", 0.0),
                "ecapa_similarity": s.get("ecapa_similarity"),
                "quality_score": s.get("quality_score"),
                "status": s.get("status", ""),
                "created_at": s.get("created_at"),
                "transcript": txt,
                "is_composite": is_comp,
                "is_laugh": src_type == LAUGH_SOURCE_TYPE,
                "style": str(s.get("style") or ""),
                "composite_source_ids": parse_composite_source_ids(s.get("composite_source_ids")),
                "is_active_reference": is_active_ref,
            })
        if safe_prof is not None:
            has_newer_comp = any(
                s["is_composite"]
                and not s["is_active_reference"]
                and (float(s.get("quality_score") or 0.0) >= active_ref_q or active_ref_q < 0.0)
                for s in samples
            )
            safe_prof["has_newer_composite_candidate"] = bool(has_newer_comp)
        return web.json_response(
            {"enabled": True, "profile": safe_prof, "samples": samples, "requires_discord_login": False},
            headers={"Cache-Control": "no-store"},
        )

    _VC_PROGRESS_EVENT_ALLOWED_KEYS = (
        "ts",
        "guild_id",
        "source_type",
        "accepted",
        "reason",
        "duration_sec",
        "quality_score",
        "similarity_bucket",
    )

    @classmethod
    def _sanitize_vc_progress_event(cls, ev: Dict[str, Any]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for k in cls._VC_PROGRESS_EVENT_ALLOWED_KEYS:
            if k in ev:
                v = ev[k]
                if k == "guild_id":
                    out[k] = str(v) if v is not None else "0"
                else:
                    out[k] = v
        return out

    def _purge_user_vc_collector_memory(self, uid: int) -> None:
        for cog in self._iter_vc_cogs():
            coll = getattr(cog, "voice_clone_collector", None)
            if coll and hasattr(coll, "purge_user_memory"):
                try:
                    coll.purge_user_memory(uid)
                except Exception:
                    pass

    def _aggregate_user_vc_progress(self, uid: int) -> Dict[str, Any]:
        started_candidates: List[float] = []
        listening_guilds: set = set()
        tap_modes: set = set()
        buffer_sec = 0.0
        last_packet_at = 0.0
        last_accept_at = 0.0
        last_reject_at = 0.0
        last_reject_reason = ""
        reason_counts: Dict[str, int] = {}
        events: List[Dict[str, Any]] = []
        in_same_vc = False

        for cog in self._iter_vc_cogs():
            coll = getattr(cog, "voice_clone_collector", None)
            if coll and hasattr(coll, "get_user_progress_snapshot"):
                snap = coll.get_user_progress_snapshot(uid)
                st_at = float(snap.get("started_at") or 0.0)
                if st_at > 0:
                    started_candidates.append(st_at)
                for gid in (snap.get("listening_guilds") or []):
                    listening_guilds.add(int(gid))
                for tm in (snap.get("tap_modes") or []):
                    if tm:
                        tap_modes.add(str(tm))
                buffer_sec = max(buffer_sec, float(snap.get("buffer_sec") or 0.0))
                lp = float(snap.get("last_packet_at") or 0.0)
                if lp > last_packet_at:
                    last_packet_at = lp
                la = float(snap.get("last_accept_at") or 0.0)
                if la > last_accept_at:
                    last_accept_at = la
                lr = float(snap.get("last_reject_at") or 0.0)
                if lr >= last_reject_at and snap.get("last_reject_reason"):
                    last_reject_at = lr
                    last_reject_reason = str(snap.get("last_reject_reason") or "")
                for rk, rv in (snap.get("reason_counts") or {}).items():
                    key = str(rk)[:64]
                    reason_counts[key] = reason_counts.get(key, 0) + int(rv or 0)
                for ev in (snap.get("recent_events") or []):
                    if isinstance(ev, dict):
                        events.append(self._sanitize_vc_progress_event(ev))

            bot_obj = getattr(cog, "bot", None)
            for g in (getattr(bot_obj, "guilds", None) or []):
                vc = getattr(g, "voice_client", None)
                if not vc or not getattr(vc, "is_connected", lambda: False)():
                    continue
                ch = getattr(vc, "channel", None)
                if not ch:
                    continue
                for m in (getattr(ch, "members", None) or []):
                    if getattr(m, "id", None) == uid and not getattr(m, "bot", False):
                        in_same_vc = True
                        break

        events.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)
        return {
            "started_at": min(started_candidates) if started_candidates else time.time(),
            "in_same_vc_with_bot": in_same_vc,
            "listening": bool(listening_guilds),
            "tap_modes": sorted(tap_modes),
            "buffer_sec": round(buffer_sec, 2),
            "last_packet_at": last_packet_at,
            "last_accept_at": last_accept_at,
            "last_reject_at": last_reject_at,
            "last_reject_reason": last_reject_reason,
            "reason_counts": reason_counts,
            "recent_events": events[:20],
        }

    def _aggregate_admin_vc_collectors(self) -> Dict[str, Any]:
        started_candidates: List[float] = []
        active_guilds = 0
        eligible_users = 0
        global_reasons: Dict[str, int] = {}
        bots: List[Dict[str, Any]] = []
        for cog in self._iter_vc_cogs():
            coll = getattr(cog, "voice_clone_collector", None)
            if not coll or not hasattr(coll, "get_admin_collector_summary"):
                continue
            s = coll.get_admin_collector_summary()
            st_at = float(s.get("started_at") or 0.0)
            if st_at > 0:
                started_candidates.append(st_at)
            active_guilds += int(s.get("active_guilds") or 0)
            eligible_users += int(s.get("eligible_users_count") or 0)
            for rk, rv in (s.get("global_reason_counts") or {}).items():
                key = str(rk)[:64]
                global_reasons[key] = global_reasons.get(key, 0) + int(rv or 0)
            bots.append({
                "bot_index": int(s.get("bot_index") or 1),
                "active_guilds": int(s.get("active_guilds") or 0),
                "eligible_users_count": int(s.get("eligible_users_count") or 0),
                "tap_modes": dict(s.get("tap_modes") or {}),
            })
        return {
            "started_at": min(started_candidates) if started_candidates else time.time(),
            "active_guilds": active_guilds,
            "eligible_users_count": eligible_users,
            "global_reason_counts": global_reasons,
            "bots": bots,
        }

    async def api_get_my_voice_clone_progress(self, request: web.Request) -> web.Response:
        from src.stt.voice_clone_collector import (
            MAX_SAMPLES_PER_USER,
            PROMOTION_MIN_BEST_QUALITY,
            PROMOTION_MIN_SAMPLES,
            PROMOTION_MIN_TOTAL_SEC,
        )
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        enabled = self._get_vc_crypto().is_enabled()
        agg = self._aggregate_user_vc_progress(uid) if uid > 0 else {
            "started_at": time.time(),
            "in_same_vc_with_bot": False,
            "listening": False,
            "tap_modes": [],
            "buffer_sec": 0.0,
            "last_packet_at": 0.0,
            "last_accept_at": 0.0,
            "last_reject_at": 0.0,
            "last_reject_reason": "",
            "reason_counts": {},
            "recent_events": [],
        }
        vc_client = getattr(getattr(self, "tts_manager", None), "voice_clone_client", None)
        engine_ok, engine_detail = vc_client.engine_summary() if vc_client is not None else (False, "稼働中のエンジンなし")
        engine_diag = {"key": "engine", "label": "推論エンジン", "ok": engine_ok, "detail": engine_detail}

        if uid <= 0 or not enabled:
            return web.json_response(
                {
                    "enabled": enabled,
                    "requires_discord_login": uid <= 0,
                    "started_at": agg["started_at"],
                    "stage": "disabled" if not enabled else "consent",
                    "stage_index": 0,
                    "lamp": "gray",
                    "lamp_text": "機能無効" if not enabled else "未ログイン",
                    "next_action": "管理者が暗号鍵を設定すると利用できます。" if not enabled else "Discordアカウントでログインしてください。",
                    "metrics": {
                        "sample_count": 0,
                        "max_samples": MAX_SAMPLES_PER_USER,
                        "total_duration_sec": 0.0,
                        "target_total_sec": PROMOTION_MIN_TOTAL_SEC,
                        "target_min_samples": PROMOTION_MIN_SAMPLES,
                        "best_quality_score": 0.0,
                        "target_min_quality": PROMOTION_MIN_BEST_QUALITY,
                        "session_match_count": 0,
                        "auto_collect_enabled": False,
                        "has_reference": False,
                        "status": "none",
                        "reason_counts": {},
                    },
                    "live": {
                        "in_same_vc_with_bot": False,
                        "listening": False,
                        "tap_modes": [],
                        "last_packet_at": 0.0,
                        "last_accept_at": 0.0,
                        "last_reject_at": 0.0,
                        "last_reject_reason": "",
                        "buffer_sec": 0.0,
                    },
                    "diagnostics": [
                        {"key": "crypto", "label": "サーバー暗号鍵", "ok": enabled, "detail": "有効" if enabled else "未設定"},
                        engine_diag,
                    ],
                    "recent_events": [],
                },
                headers={"Cache-Control": "no-store"},
            )

        prof = await self.db.get_voice_clone_profile(uid)
        samples = await self.db.list_voice_clone_samples(uid) if hasattr(self.db, "list_voice_clone_samples") else []
        status = str((prof or {}).get("status") or "none")
        auto_collect = bool((prof or {}).get("auto_collect_enabled", 0))
        has_ref = bool((prof or {}).get("reference_rel_path"))
        session_count = int((prof or {}).get("session_match_count") or 0)
        single_samples = [s for s in samples if str(s.get("source_type") or "") in SINGLE_SOURCE_TYPES]
        composite_samples = [s for s in samples if str(s.get("source_type") or "") in COMPOSITE_SOURCE_TYPES]
        sample_count = len(single_samples)
        composite_count = len(composite_samples)
        total_dur = round(sum(float(s.get("duration_sec") or 0.0) for s in single_samples), 2)
        best_q = round(max((float(s.get("quality_score") or 0.0) for s in single_samples), default=0.0), 4)
        now_ts = time.time()
        recent_pkt = agg["last_packet_at"] > 0 and (now_ts - agg["last_packet_at"]) <= 10.0

        if status in ("none", "revoked"):
            stage, stage_index = status if status == "revoked" else "consent", 0
            lamp, lamp_text = "gray", "未登録" if status == "none" else "削除・撤回済み"
            next_action = "上の「同意して開始」ボタンを押して音声収集を始めてください。"
        elif status == "collecting":
            has_enough_raw = sample_count >= PROMOTION_MIN_SAMPLES and total_dur >= PROMOTION_MIN_TOTAL_SEC
            stage = "collecting"
            stage_index = 2 if has_enough_raw else 1
            if not auto_collect:
                lamp, lamp_text = "yellow", "自動収集OFF"
                next_action = "「自動収集をON」にするか、Discordで `/myvoice enroll` を実行してください。"
            elif recent_pkt and agg["listening"]:
                lamp, lamp_text = "green", "音声受信・選別中"
                if has_enough_raw:
                    next_action = f"最良品質が {best_q:.2f}/{PROMOTION_MIN_BEST_QUALITY:.2f} です。ノイズの少ない環境で1〜2文話してください。"
                else:
                    next_action = f"あと {max(0, PROMOTION_MIN_SAMPLES - sample_count)}件 / {max(0.0, PROMOTION_MIN_TOTAL_SEC - total_dur):.1f}秒 ほどクリアに話すと承認待ちへ進みます。"
            elif agg["in_same_vc_with_bot"] and agg["listening"]:
                lamp, lamp_text = "green", "VC待機中（発話待ち）"
                next_action = "Bot と同じ VC で 2〜5 秒ほど話すと自動で採用判定が始まります。"
            elif agg["in_same_vc_with_bot"]:
                lamp, lamp_text = "yellow", "収集タップ未開始"
                next_action = "Bot が収集タップを同期中です。数秒待つか VC に入り直してください。"
            else:
                lamp, lamp_text = "yellow", "VC未接続"
                next_action = "Bot と同じボイスチャンネルに入室して少し話してください（または `/myvoice enroll`）。"
        elif status == "pending_approval":
            stage, stage_index = "pending_approval", 3
            lamp, lamp_text = "green", "承認待ち"
            next_action = "候補が揃いました。試聴して「マイボイスを有効化」を押すと利用できます。"
        elif status == "active":
            stage, stage_index = "active", 4
            if engine_count > 0:
                lamp, lamp_text = "green", "利用可能（継続収集中）" if auto_collect else "利用可能"
                if auto_collect:
                    next_action = "運用中も高品質な発話を裏で継続収集し、自動結合候補を保持します。試聴してワンクリックで入れ替えできます。"
                else:
                    next_action = "「★ このサーバーのデフォルト声に設定」から読み上げ声として使えます。"
            else:
                lamp, lamp_text = "red", "稼働中の推論エンジンなし"
                next_action = "推論エンジンが動いていないため、既定の話者で読み上げます。管理者がエンジンを起動すると使えるようになります。"
        else:
            stage, stage_index = status, 0
            lamp, lamp_text = "gray", status
            next_action = "状態を確認してください。"

        if status == "collecting" and sample_count >= MAX_SAMPLES_PER_USER:
            lamp, lamp_text = "yellow", "候補上限到達"
            next_action = f"候補が上限（{MAX_SAMPLES_PER_USER}件）に達しました。管理者に確認するか再同意してください。"

        diagnostics = [
            {"key": "crypto", "label": "サーバー暗号鍵", "ok": True, "detail": "有効"},
            {"key": "consent", "label": "利用同意", "ok": status in ("collecting", "pending_approval", "active"), "detail": status},
            {"key": "auto_collect", "label": "自動収集", "ok": auto_collect, "detail": "ON" if auto_collect else "OFF"},
            {"key": "in_vc", "label": "Botと同じVC", "ok": agg["in_same_vc_with_bot"], "detail": "同席中" if agg["in_same_vc_with_bot"] else "未入室"},
            {"key": "receiving", "label": "音声受信", "ok": recent_pkt, "detail": "受信中" if recent_pkt else ("待機中" if agg["listening"] else "停止中")},
            {"key": "promotion", "label": "昇格条件", "ok": (sample_count >= PROMOTION_MIN_SAMPLES and total_dur >= PROMOTION_MIN_TOTAL_SEC and best_q >= PROMOTION_MIN_BEST_QUALITY), "detail": f"{sample_count}/{PROMOTION_MIN_SAMPLES}件・{total_dur:.1f}/{PROMOTION_MIN_TOTAL_SEC:.1f}秒・品質{best_q:.2f}"},
            engine_diag,
        ]

        return web.json_response(
            {
                "enabled": True,
                "requires_discord_login": False,
                "started_at": agg["started_at"],
                "stage": stage,
                "stage_index": stage_index,
                "lamp": lamp,
                "lamp_text": lamp_text,
                "next_action": next_action,
                "metrics": {
                    "sample_count": sample_count,
                    "single_sample_count": sample_count,
                    "composite_count": composite_count,
                    "max_samples": MAX_SAMPLES_PER_USER,
                    "total_duration_sec": total_dur,
                    "target_total_sec": PROMOTION_MIN_TOTAL_SEC,
                    "target_min_samples": PROMOTION_MIN_SAMPLES,
                    "best_quality_score": best_q,
                    "target_min_quality": PROMOTION_MIN_BEST_QUALITY,
                    "session_match_count": session_count,
                    "auto_collect_enabled": auto_collect,
                    "has_reference": has_ref,
                    "status": status,
                    "reason_counts": agg["reason_counts"],
                },
                "live": {
                    "in_same_vc_with_bot": agg["in_same_vc_with_bot"],
                    "listening": agg["listening"],
                    "tap_modes": agg["tap_modes"],
                    "last_packet_at": agg["last_packet_at"],
                    "last_accept_at": agg["last_accept_at"],
                    "last_reject_at": agg["last_reject_at"],
                    "last_reject_reason": agg["last_reject_reason"],
                    "buffer_sec": agg["buffer_sec"],
                },
                "diagnostics": diagnostics,
                "recent_events": agg["recent_events"],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def api_voice_clone_consent(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        crypto = self._get_vc_crypto()
        if not crypto.is_enabled():
            return web.json_response({"error": "Voice clone feature is disabled"}, status=400)
        existing = await self.db.get_voice_clone_profile(uid) if self.db and hasattr(self.db, "get_voice_clone_profile") else None
        if existing and existing.get("status") in ("collecting", "pending_approval", "active") and existing.get("wrapped_dek"):
            return web.json_response(
                {"error": "既に同意済みです。最初から作り直す場合は先に全削除してください。", "status": existing.get("status")},
                status=409,
            )
        if existing and existing.get("status") == "revoked":
            await purge_user_voice_clone_all(
                self.db,
                self.cache_manager,
                self._get_vc_data_dir(),
                uid,
                fallback_speaker=self.config.default_speaker or "nanami",
            )
        try:
            data = await request.json()
        except Exception:
            data = {}
        auto_collect = bool(data.get("auto_collect_enabled", True))
        dek = crypto.generate_user_dek()
        wrapped_dek = crypto.wrap_dek(dek, uid)
        prof = await self.db.upsert_voice_clone_consent(uid, "2026-12-v1", wrapped_dek, auto_collect_enabled=auto_collect)
        return web.json_response({
            "success": True,
            "status": prof.get("status"),
            "consent_version": prof.get("consent_version"),
            "auto_collect_enabled": bool(prof.get("auto_collect_enabled", 0)),
            "epoch": int(prof.get("epoch", 1) or 1),
        })

    async def api_voice_clone_autocollect(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        enabled = bool(data.get("enabled", False))
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") == "revoked":
            return web.json_response({"error": "Consent is required first"}, status=400)
        await self.db.update_voice_clone_profile_state(uid, auto_collect_enabled=enabled)
        return web.json_response({"success": True, "auto_collect_enabled": enabled})

    async def api_voice_clone_laugh(self, request: web.Request) -> web.Response:
        """「笑」「w」を笑い声にする機能の ON/OFF。OFF にすると収集済みの笑い声も削除する。"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
            return web.json_response({"error": "enabled must be a boolean"}, status=400)
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") == "revoked":
            return web.json_response({"error": "Consent is required first"}, status=400)
        removed = await set_laugh_enabled(self.db, self._get_vc_data_dir(), uid, data["enabled"])
        return web.json_response({"success": True, "laugh_enabled": data["enabled"], "deleted_samples": removed})

    async def api_voice_clone_get_tension(self, request: web.Request) -> web.Response:
        """本人のテンション設定と、いま効くエンジン (Irodori) が動いているかを返す。"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        prof = await self.db.get_voice_clone_profile(uid) if uid > 0 else None
        if not prof or prof.get("status") != "active":
            return web.json_response({"error": "Voice clone profile is not active"}, status=404)
        client = getattr(self.tts_manager, "voice_clone_client", None)
        return web.json_response(
            {
                "tension": normalize_tension(prof.get("tension")),
                "supported": bool(client is not None and await client.has_irodori_engine()),
                "options": [{"id": k, "label": v} for k, v in TENSION_LABELS.items()],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def api_voice_clone_set_tension(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        tension = data.get("tension") if isinstance(data, dict) else None
        if not isinstance(tension, str) or tension not in TENSION_LABELS:
            return web.json_response({"error": "Unknown tension"}, status=400)
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") != "active":
            return web.json_response({"error": "Voice clone profile is not active"}, status=400)
        await self.db.update_voice_clone_profile_state(uid, tension=tension)
        return web.json_response({"success": True, "tension": tension})

    async def api_voice_clone_sample_audio(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        crypto = self._get_vc_crypto()
        if not crypto.is_enabled():
            return web.json_response({"error": "Voice clone feature is disabled"}, status=400)
        try:
            sample_id = int(request.match_info.get("sample_id", "0"))
        except ValueError:
            return web.json_response({"error": "Invalid sample_id"}, status=400)
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or not prof.get("wrapped_dek") or prof.get("status") == "revoked":
            return web.json_response({"error": "Not found"}, status=404)
        samples = await self.db.list_voice_clone_samples(uid)
        target = next((s for s in samples if int(s["id"]) == sample_id), None)
        if not target:
            return web.json_response({"error": "Forbidden or sample not found"}, status=403)
        try:
            dek = crypto.unwrap_dek(str(prof["wrapped_dek"]), uid)
            data_dir = getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))
            raw_wav = await asyncio.to_thread(
                load_encrypted_audio_blob,
                crypto,
                data_dir,
                uid,
                dek,
                "sample_audio",
                str(target["rel_path"]),
            )
            return web.Response(
                body=raw_wav,
                content_type="audio/wav",
                headers={
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                    "X-Synthetic-Voice": "false-candidate",
                },
            )
        except Exception:
            return web.json_response({"error": "Sample audio unavailable"}, status=404)

    async def api_voice_clone_approve(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        crypto = self._get_vc_crypto()
        if not crypto.is_enabled():
            return web.json_response({"error": "Voice clone feature is disabled"}, status=400)
        try:
            data = await request.json()
        except Exception:
            data = {}
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or not prof.get("wrapped_dek") or prof.get("status") == "revoked":
            return web.json_response({"error": "Voice clone profile not ready"}, status=400)

        sample_id = data.get("sample_id")
        ref_rel = prof.get("reference_rel_path") or ""
        ref_sha = prof.get("reference_sha256") or ""
        if sample_id is not None:
            try:
                sid_int = int(sample_id)
            except (TypeError, ValueError):
                return web.json_response({"error": "Invalid sample_id"}, status=400)
            samples = await self.db.list_voice_clone_samples(uid)
            target = next((s for s in samples if int(s["id"]) == sid_int), None)
            if not target:
                return web.json_response({"error": "Sample not found"}, status=404)
            if str(target.get("source_type") or "") == LAUGH_SOURCE_TYPE:
                return web.json_response({"error": "笑い声サンプルは参照音声に設定できません。"}, status=400)
            try:
                dek = crypto.unwrap_dek(str(prof["wrapped_dek"]), uid)
                data_dir = getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))
                raw_wav = await asyncio.to_thread(
                    load_encrypted_audio_blob, crypto, data_dir, uid, dek, "sample_audio", str(target["rel_path"])
                )
                ref_rel = await asyncio.to_thread(
                    save_encrypted_audio_blob, crypto, data_dir, uid, dek, "reference_audio", "ref.wav.enc", raw_wav
                )
                ref_sha = hashlib.sha256(raw_wav).hexdigest()
            except Exception:
                return web.json_response({"error": "Failed to promote sample"}, status=500)

        if not ref_rel:
            return web.json_response({"error": "No reference audio available"}, status=400)

        prev_sha = str(prof.get("reference_sha256") or "")
        updated = await self.db.update_voice_clone_profile_state(
            uid,
            status="active",
            reference_rel_path=ref_rel,
            reference_sha256=ref_sha,
        )
        if ref_sha and ref_sha != prev_sha and self.cache_manager:
            try:
                if hasattr(self.cache_manager, "purge_clone_user"):
                    await self.cache_manager.purge_clone_user(uid)
                if hasattr(self.cache_manager, "purge_user_voice_clone_shared_cache"):
                    await self.cache_manager.purge_user_voice_clone_shared_cache(uid)
            except Exception as pe:
                logger.warning(f"[VoiceClone] Failed to purge cache on reference switch for user {uid}: {pe}")
        updated_voice = None
        if data.get("use_now", False):
            guild_id_raw = data.get("guild_id")
            gid = int(guild_id_raw) if (guild_id_raw and str(guild_id_raw).isdigit()) else None
            updated_voice = await self.db.update_user_settings(uid, make_clone_speaker_id(uid), guild_id=gid)
        return web.json_response({
            "success": True,
            "status": (updated or {}).get("status", "active"),
            "speaker_id": make_clone_speaker_id(uid),
            "voice": updated_voice,
        })

    async def api_voice_clone_composite_rebuild(self, request: web.Request) -> web.Response:
        """自動結合（Hayamimi 語彙重複ガード付き）または指定 2〜4 件の手動結合候補を生成。"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        try:
            data = await request.json()
        except Exception:
            data = {}
        raw_ids = data.get("sample_ids")
        sample_ids: Optional[List[int]] = None
        if raw_ids is not None:
            if not isinstance(raw_ids, list):
                return web.json_response({"error": "sample_ids must be a list"}, status=400)
            try:
                sample_ids = [int(x) for x in raw_ids if not isinstance(x, bool)]
            except (TypeError, ValueError):
                return web.json_response({"error": "Invalid sample_ids"}, status=400)
        apply_now = bool(data.get("apply_now", False))
        try:
            from src.stt.voice_clone_collector import rebuild_composite_for_user
            res = await rebuild_composite_for_user(
                self.db,
                self.config,
                uid,
                sample_ids=sample_ids,
                apply_now=apply_now,
            )
            if apply_now and res.get("created") and self.cache_manager:
                try:
                    if hasattr(self.cache_manager, "purge_clone_user"):
                        await self.cache_manager.purge_clone_user(uid)
                    if hasattr(self.cache_manager, "purge_user_voice_clone_shared_cache"):
                        await self.cache_manager.purge_user_voice_clone_shared_cache(uid)
                except Exception:
                    pass
            return web.json_response({"success": True, **res}, headers={"Cache-Control": "no-store"})
        except PermissionError as e:
            return web.json_response({"error": str(e)}, status=400)
        except LookupError as e:
            return web.json_response({"error": str(e)}, status=404)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        except Exception as e:
            logger.warning(f"[VoiceClone] composite rebuild failed for user {uid}: {e}")
            return web.json_response({"error": "結合候補の生成に失敗しました。"}, status=500)

    async def api_voice_clone_sample_delete(self, request: web.Request) -> web.Response:
        """本人所有の不要サンプル／結合候補を削除（現在適用中の参照音声は 409 で保護）。"""
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        try:
            sample_id = int(request.match_info.get("sample_id", "0"))
        except ValueError:
            return web.json_response({"error": "Invalid sample_id"}, status=400)
        prof = await self.db.get_voice_clone_profile(uid)
        if not prof or prof.get("status") == "revoked":
            return web.json_response({"error": "Not found"}, status=404)
        samples = await self.db.list_voice_clone_samples(uid)
        target = next((s for s in samples if int(s["id"]) == sample_id), None)
        if not target:
            return web.json_response({"error": "Sample not found"}, status=404)
        prof_sha = str(prof.get("reference_sha256") or "")
        target_sha = str(target.get("audio_sha256") or "")
        if prof_sha and target_sha and prof_sha == target_sha:
            return web.json_response(
                {"error": "現在適用中の参照音声は削除できません。先に別の候補へ切り替えてください。"},
                status=409,
            )
        await self.db.delete_voice_clone_sample(uid, sample_id)
        rp = str(target.get("rel_path") or "")
        if rp:
            try:
                data_dir = self._get_vc_data_dir()
                p = validate_user_relative_file(data_dir, uid, rp)
                p.unlink(missing_ok=True)
            except Exception:
                pass
        return web.json_response({"success": True, "deleted_sample_id": sample_id}, headers={"Cache-Control": "no-store"})

    async def api_voice_clone_delete(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        data_dir = getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))
        res = await purge_user_voice_clone_all(
            self.db,
            self.cache_manager,
            data_dir,
            uid,
            fallback_speaker=self.config.default_speaker or "nanami",
        )
        self._purge_user_vc_collector_memory(uid)
        return web.json_response({"success": True, **res})

    async def api_voice_clone_report(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        reporter_uid = int(user.get("user_id") or 0)
        if reporter_uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            target_uid = int(data.get("target_user_id") or 0)
            guild_id = int(data.get("guild_id") or 0)
        except (TypeError, ValueError):
            return web.json_response({"error": "Invalid ID format"}, status=400)
        reason = str(data.get("reason") or "").strip()
        if target_uid <= 0 or not reason:
            return web.json_response({"error": "target_user_id and reason are required"}, status=400)
        report_id = await self.db.create_voice_clone_report(target_uid, reporter_uid, guild_id, reason)
        return web.json_response({"success": True, "report_id": report_id})


    async def api_get_my_voice_clone_shares(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        guild_id_raw = request.query.get("guild_id")
        gid: Optional[int] = None
        if guild_id_raw:
            try:
                gid = int(guild_id_raw)
            except (TypeError, ValueError):
                gid = None
        prof = await self.db.get_voice_clone_profile(uid)
        shares = await self.db.list_voice_clone_shares_by_owner(uid, guild_id=gid) if hasattr(self.db, "list_voice_clone_shares_by_owner") else []
        for s in shares:
            s["owner_user_id"] = str(s["owner_user_id"])
            s["guild_id"] = str(s["guild_id"])
            s["grantee_user_id"] = str(s["grantee_user_id"])
        audit = await self.db.list_voice_clone_usage_audit(uid, limit=50) if hasattr(self.db, "list_voice_clone_usage_audit") else []
        for a in audit:
            a["owner_user_id"] = str(a["owner_user_id"])
            a["grantee_user_id"] = str(a["grantee_user_id"])
            a["guild_id"] = str(a["guild_id"])
        guild_policy = (
            await self.db.get_guild_voice_clone_share_policy(gid)
            if (gid and hasattr(self.db, "get_guild_voice_clone_share_policy"))
            else {"allowlist_enabled": True, "guild_all_enabled": False}
        )
        # 共有はサーバーごとの設定なので、選択中のサーバーの許可内容から求める
        grantees = {s["grantee_user_id"] for s in shares}
        share_mode = "guild_all" if "0" in grantees else ("guild_allowlist" if grantees else "private")
        return web.json_response(
            {
                "usable": bool(prof and prof.get("status") == "active" and self._get_vc_crypto().is_enabled()),
                "share_mode": share_mode,
                "cloud_available": await self.db.is_voice_clone_cloud_enabled(),
                "share_epoch": int((prof or {}).get("share_epoch", 1) or 1),
                "cloud_inference_allowed": bool((prof or {}).get("cloud_inference_allowed", 0)),
                "guild_policy": guild_policy,
                "shares": shares,
                "audit": audit,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _require_guild_admin(self, request: web.Request) -> Any:
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        if not perms["is_admin"]:
            raise web.HTTPForbidden(
                text=json.dumps({"error": "変更できるのはサーバー管理者だけです。"}), content_type="application/json"
            )
        return guild

    async def api_get_voice_clone_share_policy(self, request: web.Request) -> web.Response:
        guild = await self._require_guild_admin(request)
        policy = await self.db.get_guild_voice_clone_share_policy(guild.id)
        return web.json_response(
            {"available": self._get_vc_crypto().is_enabled(), "guild_all_enabled": policy["guild_all_enabled"]},
            headers={"Cache-Control": "no-store"},
        )

    async def api_set_voice_clone_share_policy(self, request: web.Request) -> web.Response:
        """サーバー管理者が、マイボイスの「サーバー全員に許可」を選べるようにするかを切り替える。"""
        guild = await self._require_guild_admin(request)
        try:
            enabled = (await request.json()).get("guild_all_enabled")
        except Exception:
            enabled = None
        if not isinstance(enabled, bool):
            return web.json_response({"error": "guild_all_enabled must be true or false"}, status=400)
        reset_users = await self.db.set_guild_voice_clone_share_all(
            guild.id, enabled, fallback_speaker=self.config.default_speaker or "nanami"
        )
        logger.info(f"[VoiceClone] Share with whole guild {guild.id} set to {enabled} (reset_users={reset_users})")
        return web.json_response({"success": True, "guild_all_enabled": enabled, "reset_users": reset_users})

    async def api_set_my_voice_clone_shares(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Discordアカウントでログインしてください。"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        try:
            gid = int(data.get("guild_id") or 0)
        except (TypeError, ValueError):
            gid = 0
        if gid <= 0:
            return web.json_response({"error": "対象サーバー (guild_id) を選択してください。"}, status=400)
        mode = str(data.get("mode") or "private").strip().lower()
        if mode != "private" and not bool(data.get("share_consent_accepted", False)):
            return web.json_response({"error": "共有を有効にするには追加同意へのチェックが必要です。"}, status=400)
        raw_grantees = data.get("grantee_ids") or []
        if isinstance(raw_grantees, str):
            raw_grantees = [x.strip() for x in raw_grantees.replace("、", ",").split(",") if x.strip()]
        try:
            res = await self.db.set_voice_clone_share_config(
                owner_id=uid,
                guild_id=gid,
                mode=mode,
                grantee_ids=raw_grantees,
                share_consent_version="2026-12-share-v1",
                fallback_speaker=self.config.default_speaker or "nanami",
            )
            if res.get("shrunk") and self.cache_manager and hasattr(self.cache_manager, "purge_user_voice_clone_shared_cache"):
                await self.cache_manager.purge_user_voice_clone_shared_cache(uid)
            return web.json_response({"success": True, **res})
        except PermissionError as pe:
            return web.json_response({"error": str(pe)}, status=403)
        except ValueError as ve:
            return web.json_response({"error": str(ve)}, status=400)

    async def api_delete_my_voice_clone_share(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        try:
            gid = int(request.match_info.get("guild_id", "0"))
            grantee_id = int(request.match_info.get("grantee_id", "0"))
        except ValueError:
            return web.json_response({"error": "Invalid ID"}, status=400)
        res = await self.db.remove_voice_clone_share_grantee(
            owner_id=uid,
            guild_id=gid,
            grantee_id=grantee_id,
            fallback_speaker=self.config.default_speaker or "nanami",
        )
        if self.cache_manager and hasattr(self.cache_manager, "purge_user_voice_clone_shared_cache"):
            await self.cache_manager.purge_user_voice_clone_shared_cache(uid)
        return web.json_response({"success": True, **res})

    async def api_set_my_voice_clone_cloud_consent(self, request: web.Request) -> web.Response:
        user = self._require_auth(request)
        uid = int(user.get("user_id") or 0)
        if uid <= 0:
            return web.json_response({"error": "Forbidden"}, status=403)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        allowed = bool(data.get("allowed", False))
        if allowed and not await self.db.is_voice_clone_cloud_enabled():
            return web.json_response({"error": "クラウド推論は Bot 管理者が OFF にしています。"}, status=400)
        prof = await self.db.set_voice_clone_cloud_consent(uid, allowed=allowed)
        if not prof:
            return web.json_response({"error": "先にマイボイスクローンの利用同意を完了してください。"}, status=404)
        return web.json_response({
            "success": True,
            "cloud_inference_allowed": bool(prof.get("cloud_inference_allowed", 0)),
        })

    async def api_admin_voice_clone_emergency_stop_sharing(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        res = await self.db.emergency_disable_all_voice_clone_sharing(
            fallback_speaker=self.config.default_speaker or "nanami"
        )
        return web.json_response({"success": True, **res})

    async def api_admin_voice_clone_reports(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        status_filter = request.query.get("status")
        reports = await self.db.list_voice_clone_reports(status=status_filter or None, limit=100)
        for r in reports:
            r["target_user_id"] = str(r["target_user_id"])
            r["reporter_user_id"] = str(r["reporter_user_id"])
            r["guild_id"] = str(r["guild_id"])
        return web.json_response({"reports": reports}, headers={"Cache-Control": "no-store"})

    async def api_admin_resolve_voice_clone_report(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            report_id = int(request.match_info.get("report_id", "0"))
        except ValueError:
            return web.json_response({"error": "Invalid report_id"}, status=400)
        try:
            data = await request.json()
        except Exception:
            data = {}
        new_status = str(data.get("status") or "resolved").strip().lower()
        purge_target = bool(data.get("purge_target", False))
        try:
            updated = await self.db.resolve_voice_clone_report(report_id, status=new_status)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if not updated:
            return web.json_response({"error": "Report not found"}, status=404)
        purged = None
        if purge_target and int(updated.get("target_user_id") or 0) > 0:
            data_dir = getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))
            purged = await purge_user_voice_clone_all(
                self.db,
                self.cache_manager,
                data_dir,
                int(updated["target_user_id"]),
                fallback_speaker=self.config.default_speaker or "nanami",
            )
            self._purge_user_vc_collector_memory(int(updated["target_user_id"]))
        return web.json_response({"success": True, "report": updated, "purged": purged})

    # --- ボイスクローン 推論エンジン自動配布・ワンクリック管理 API ---

    _VC_BUNDLE_FILES = ("Dockerfile", "requirements.txt", "server.py", "docker-compose.yml")
    _VC_MIN_AGENT_VERSION = "3.15.18"
    _VC_ENGINE_PORT = 50041

    # Irodori エンジン (cu128): Ampere (RTX 30) 以降。CUDA Graph による高速化が効く
    _VC_IRODORI_GPU_RE = re.compile(
        r"\bRTX\s*(?:[345]0[5-9]0|PRO\s*[2-6]\d{3}|[2-6]\d{3}(?:\s+SFF)?\s+ADA|A[2-6]\d{3})\b"
        r"|\b(?:A10G?|A30|A40|A100|L4|L40S?|H100|H200)\b",
        re.IGNORECASE,
    )
    # Irodori エンジン (cu126): GTX 10 (Pascal)・Volta・RTX 20 (Turing) 世代。
    # GTX 16 シリーズは fp16 の畳み込みで音が壊れる恐れがあるため含めない
    _VC_IRODORI_LEGACY_GPU_RE = re.compile(
        r"\bGTX\s*10[5-8]0\b|\bRTX\s*20[5-8]0\b|\bTITAN\s*(?:XP|V|RTX)\b"
        r"|\bQuadro\s*(?:P[2-6]\d{3}|GV100|RTX\s*[3-8]\d{3})\b|\b(?:P4|P40|P100|V100|T4)\b",
        re.IGNORECASE,
    )
    # 実測の最大確保量は約 4.4 GB。6 GB の GPU に既定の上限 85% (約 5.1 GB) を適用しても収まる
    _VC_IRODORI_MIN_VRAM_GB = 5.5

    @classmethod
    def _select_voice_clone_image(cls, gpu_name: str, vram_gb: float, compute_mode: str) -> Optional[str]:
        """Worker に合う Irodori イメージを返す。None は Chatterbox (バンドル既定) を使う意味。"""
        if compute_mode == "cpu":
            variant = "cpu"
        elif float(vram_gb or 0.0) < cls._VC_IRODORI_MIN_VRAM_GB:
            return None
        elif cls._VC_IRODORI_GPU_RE.search(str(gpu_name or "")):
            variant = "cu128"
        elif cls._VC_IRODORI_LEGACY_GPU_RE.search(str(gpu_name or "")):
            variant = "cu126"
        else:
            return None
        ver_file = Path(__file__).resolve().parent.parent.parent / "worker" / "voice_clone_engine" / "VERSION_IRODORI"
        if not ver_file.is_file():
            return None
        return f"madpiero/ttsbot-voice-clone:irodori-{variant}-v{ver_file.read_text(encoding='utf-8').strip()}"

    @staticmethod
    def _resolve_voice_clone_compute_mode(requested: Any, has_gpu: bool) -> str:
        """実行モードを Worker へ渡す "gpu" / "cpu" に確定する。mixed (CPU混在) は GPU があれば GPU、なければ CPU。"""
        mode = str(requested or "gpu").strip().lower()
        if mode == "mixed":
            return "gpu" if has_gpu else "cpu"
        return "cpu" if mode == "cpu" else "gpu"

    @staticmethod
    def _resolve_voice_clone_vram_fraction(vram_gb: float, requested: Any = None) -> float:
        """GPU 総 VRAM 容量に応じて Chatterbox 推論枠を自動算出し、明示指定があれば [0.1, 0.9] で採用する。"""
        if requested is not None and str(requested).strip().lower() not in ("", "auto"):
            try:
                return round(max(0.1, min(0.9, float(requested))), 2)
            except (TypeError, ValueError):
                pass
        v = float(vram_gb or 0.0)
        if v <= 0:
            return 0.33
        if v >= 20.0:
            return 0.33
        if v >= 14.0:
            return 0.50
        if v >= 10.0:
            return 0.72
        return 0.85

    def _get_vc_data_dir(self) -> str:
        return getattr(self.config, "data_dir", str(Path(self.config.db_path).parent))

    def _get_vc_crypto(self) -> VoiceCloneCrypto:
        return VoiceCloneCrypto(data_dir=self._get_vc_data_dir())

    async def _ensure_voice_clone_engine_secret(self) -> str:
        """推論エンジン専用シークレットを取得し、未設定ならランダム発行して DB へ秘密保存する (#1+B-2)。"""
        cur = str(getattr(self.config, "voice_clone_engine_secret", "") or "").strip()
        if cur:
            return cur
        sec = secrets.token_hex(32)
        if self.db and hasattr(self.db, "set_credential"):
            await self.db.set_credential("voice_clone_engine_secret", sec, is_secret=True)
        self.config.voice_clone_engine_secret = sec
        return sec

    def _resolve_vc_target_worker(self, node_id: str = "", ip: str = "") -> Optional[Dict[str, Any]]:
        cw_map = getattr(self, "cluster_workers", None) or {}
        if node_id and node_id in cw_map:
            return dict(cw_map[node_id])
        if ip:
            for w in cw_map.values():
                if str(w.get("ip") or "") == ip:
                    return dict(w)
        # プール内ノードからのフォールバック解決
        tts = getattr(self, "tts_manager", None)
        if tts:
            for pool in (
                getattr(tts, "voicevox_pool", None),
                getattr(tts, "coeiroink_pool", None),
                getattr(tts, "sharevox_pool", None),
            ):
                if not pool:
                    continue
                for n in getattr(pool, "nodes", None) or []:
                    nhost = str(getattr(n, "_host", "") or "")
                    nid = str(getattr(n, "id", "") or "")
                    if (node_id and (nid == node_id or nid.startswith(node_id))) or (ip and nhost == ip):
                        if nhost and nhost not in ("localhost", "127.0.0.1"):
                            return {
                                "node_id": nid,
                                "node_name": getattr(n, "hostname", None) or nid,
                                "ip": nhost,
                                "agent_port": int(getattr(n, "agent_port", 50030) or 50030),
                                "specs": getattr(n, "specs", {}) or {},
                            }
        return None

    async def api_worker_voice_clone_bundle(self, request: web.Request) -> web.Response:
        """Worker Agent へボイスクローン推論エンジン定義 4 ファイルを配布する。"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        bundle_root = Path(__file__).resolve().parent.parent.parent / "worker" / "voice_clone_engine"
        if not bundle_root.is_dir():
            return web.json_response({"error": "Voice clone engine bundle directory not found"}, status=404)
        files: Dict[str, Dict[str, Any]] = {}
        for fname in self._VC_BUNDLE_FILES:
            fpath = (bundle_root / fname).resolve()
            if not str(fpath).startswith(str(bundle_root.resolve()) + os.sep) or not fpath.is_file():
                return web.json_response({"error": f"Bundle file missing: {fname}"}, status=404)
            raw = fpath.read_text(encoding="utf-8")
            files[fname] = {
                "content": raw,
                "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
                "size": len(raw.encode("utf-8")),
            }
        extra_files: Dict[str, Dict[str, Any]] = {}
        for efname in ("VERSION", "docker-compose.build.yml", "docker-compose.cpu.yml", ".dockerignore"):
            efpath = (bundle_root / efname).resolve()
            if str(efpath).startswith(str(bundle_root.resolve()) + os.sep) and efpath.is_file():
                eraw = efpath.read_text(encoding="utf-8")
                extra_files[efname] = {
                    "content": eraw,
                    "sha256": hashlib.sha256(eraw.encode("utf-8")).hexdigest(),
                    "size": len(eraw.encode("utf-8")),
                }
        vc_ver_file = bundle_root / "VERSION"
        vc_ver = vc_ver_file.read_text(encoding="utf-8").strip() if vc_ver_file.is_file() else "1.0.0"
        vc_image = f"madpiero/ttsbot-voice-clone:cu124-v{vc_ver}"
        return web.json_response({
            "bundle_version": AGENT_VERSION,
            "engine_version": vc_ver,
            "image": vc_image,
            "port": self._VC_ENGINE_PORT,
            "files": files,
            "extra_files": extra_files,
        })

    async def _fetch_worker_vc_status(self, w: Dict[str, Any]) -> Dict[str, Any]:
        ip = str(w.get("ip") or "").strip()
        port = int(w.get("agent_port", 50030) or 50030)
        specs = w.get("specs") or {}
        has_gpu = bool(specs.get("gpu", False))
        vram_mb = int(specs.get("gpu_vram_mb") or 0)
        if vram_mb > 0:
            vram_gb = round(vram_mb / 1024.0, 1)
        elif specs.get("vram_gb"):
            vram_gb = float(specs["vram_gb"])
        else:
            vram_gb = 0.0
        agent_ver = str(w.get("agent_version") or specs.get("agent_version") or "")
        info: Dict[str, Any] = {
            "node_id": str(w.get("node_id") or ip),
            "node_name": str(w.get("node_name") or w.get("node_id") or ip),
            "ip": ip,
            "agent_port": port,
            "has_gpu": has_gpu,
            "gpu_name": str(specs.get("gpu_name") or ""),
            "vram_gb": vram_gb,
            "agent_version": agent_ver,
            "online": False,
            "supports_voice_clone_deploy": bool(
                agent_ver and not _version_is_newer(self._VC_MIN_AGENT_VERSION, agent_ver)
            ),
            "voice_clone": {"running": False, "deploy": {"state": "unknown"}},
        }
        if not ip or not validate_safe_worker_ip(ip):
            return info
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=7.0)) as sess:
                async with sess.get(f"http://{ip}:{port}/voice_clone/status", headers=agent_auth_headers()) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        info["online"] = True
                        info["voice_clone"] = data
                        if data.get("agent_version"):
                            info["agent_version"] = str(data["agent_version"])
                        w_specs = data.get("specs") or {}
                        if w_specs.get("gpu_name"):
                            info["gpu_name"] = w_specs["gpu_name"]
                        if w_specs.get("gpu_vram_mb"):
                            info["vram_gb"] = round(int(w_specs["gpu_vram_mb"]) / 1024.0, 1)
                        elif w_specs.get("vram_gb"):
                            info["vram_gb"] = float(w_specs["vram_gb"])
                        if "has_gpu" in w_specs:
                            info["has_gpu"] = bool(w_specs["has_gpu"])
                    elif resp.status == 404:
                        info["online"] = True
                        info["supports_voice_clone_deploy"] = False
                        info["voice_clone"] = {"running": False, "deploy": {"state": "needs_agent_update"}}
                if info["online"] and not info["agent_version"]:
                    try:
                        async with sess.get(f"http://{ip}:{port}/health", headers=agent_auth_headers()) as hresp:
                            if hresp.status == 200:
                                hdata = await hresp.json()
                                if isinstance(hdata, dict) and hdata.get("agent_version"):
                                    info["agent_version"] = str(hdata["agent_version"])
                    except Exception:
                        pass
                if info["online"]:
                    info["supports_voice_clone_deploy"] = bool(
                        info["agent_version"]
                        and not _version_is_newer(self._VC_MIN_AGENT_VERSION, info["agent_version"])
                    )
        except Exception:
            pass
        info["recommended_vram_fraction"] = self._resolve_voice_clone_vram_fraction(float(info.get("vram_gb") or 0))
        if info["online"]:
            cw_map = getattr(self, "cluster_workers", None) or {}
            cw_key = info["node_id"]
            if cw_key in cw_map and isinstance(cw_map[cw_key], dict):
                cw_specs = dict(cw_map[cw_key].get("specs") or {})
                cw_specs["gpu"] = info["has_gpu"]
                if info["gpu_name"]:
                    cw_specs["gpu_name"] = info["gpu_name"]
                if info["vram_gb"]:
                    cw_specs["vram_gb"] = info["vram_gb"]
                if info["agent_version"]:
                    cw_specs["agent_version"] = info["agent_version"]
                    cw_map[cw_key]["agent_version"] = info["agent_version"]
                cw_map[cw_key]["specs"] = cw_specs
        return info

    async def api_admin_voice_clone_overview(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        data_dir = self._get_vc_data_dir()
        crypto = VoiceCloneCrypto(data_dir=data_dir)
        engine_url = str(getattr(self.config, "voice_clone_engine_url", "") or "").strip()
        selector_url = str(getattr(self.config, "voice_clone_selector_url", "") or "").strip()
        timeout_sec = float(getattr(self.config, "voice_clone_timeout_seconds", 60.0) or 60.0)
        secret_configured = bool(str(getattr(self.config, "voice_clone_engine_secret", "") or "").strip())

        vc_client = getattr(getattr(self, "tts_manager", None), "voice_clone_client", None)
        pool = vc_client.get_pool_status() if vc_client is not None else []

        async def _check_engine_health(eng: Dict[str, Any]) -> Dict[str, Any]:
            if not eng["running"]:
                return {"available": False, "status": "sleeping" if eng["sleeping"] else "stopped"}
            if eng["kind"] == "modal":
                return {"available": None, "status": "on_demand"}  # 確認するだけでも起動して料金がかかるため、問い合わせない
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3.0)) as sess:
                    async with sess.get(f"{eng['url']}/health", allow_redirects=False) as hresp:
                        if hresp.status == 200:
                            body = await hresp.json()
                            return {
                                "available": True,
                                "status": "ok",
                                **{k: body.get(k) for k in ("device", "model_loaded", "engine_model")},
                            }
                        return {"available": False, "status": f"http_{hresp.status}"}
            except Exception:
                return {"available": False, "status": "unreachable"}

        async def _check_all_engines() -> None:
            for eng, health in zip(pool, await asyncio.gather(*(_check_engine_health(e) for e in pool))):
                eng["health"] = health

        async def _fetch_all_workers() -> List[Dict[str, Any]]:
            seen_ips: set = set()
            raw_workers: List[Dict[str, Any]] = []
            for w in (getattr(self, "cluster_workers", None) or {}).values():
                wip = str(w.get("ip") or "").strip()
                if wip and wip not in seen_ips:
                    seen_ips.add(wip)
                    raw_workers.append(dict(w))
            if not raw_workers:
                return []
            res_w = await asyncio.gather(*[self._fetch_worker_vc_status(w) for w in raw_workers])
            return sorted(
                res_w,
                key=lambda x: (not x["has_gpu"], -float(x.get("vram_gb") or 0), not x["online"], x["node_name"]),
            )

        async def _fetch_stats() -> Dict[str, Any]:
            if self.db and hasattr(self.db, "get_voice_clone_admin_stats"):
                return await self.db.get_voice_clone_admin_stats()
            return {"total": 0, "active": 0, "pending_approval": 0, "collecting": 0, "revoked": 0, "open_reports": 0}

        async def _fetch_reports() -> List[Dict[str, Any]]:
            if self.db and hasattr(self.db, "list_voice_clone_reports"):
                return await self.db.list_voice_clone_reports(limit=50)
            return []

        _, workers, stats, reports = await asyncio.gather(
            _check_all_engines(),
            _fetch_all_workers(),
            _fetch_stats(),
            _fetch_reports(),
        )
        for r in reports:
            r["target_user_id"] = str(r["target_user_id"])
            r["reporter_user_id"] = str(r["reporter_user_id"])
            r["guild_id"] = str(r["guild_id"])

        return web.json_response({
            "crypto": {"enabled": crypto.is_enabled(), "key_source": crypto.key_source},
            "engine": {
                "url": engine_url,
                "selector_url": selector_url,
                "timeout_seconds": timeout_sec,
                "secret_configured": secret_configured,
                "url_unused": vc_client.is_manual_url_unused() if vc_client is not None else False,
            },
            "workers": workers,
            "stats": stats,
            "collector": self._aggregate_admin_vc_collectors(),
            "pool": pool,
            "reports": reports,
            "min_agent_version": self._VC_MIN_AGENT_VERSION,
        }, headers={"Cache-Control": "no-store"})

    async def api_admin_voice_clone_setup_key(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}
        action = str(data.get("action") or "generate").strip().lower()
        data_dir = self._get_vc_data_dir()
        if action == "generate":
            cur = VoiceCloneCrypto(data_dir=data_dir)
            if cur.key_source == "env":
                return web.json_response({"success": True, "enabled": True, "key_source": "env", "already_env": True})
            await asyncio.to_thread(provision_local_kek, data_dir, False)
            after = VoiceCloneCrypto(data_dir=data_dir)
            return web.json_response({"success": True, "enabled": after.is_enabled(), "key_source": after.key_source})
        if action == "disable":
            cur = VoiceCloneCrypto(data_dir=data_dir)
            removed = await asyncio.to_thread(remove_local_kek, data_dir)
            after = VoiceCloneCrypto(data_dir=data_dir)
            return web.json_response({
                "success": True,
                "removed_local_key": removed,
                "enabled": after.is_enabled(),
                "key_source": after.key_source,
                "env_still_active": cur.key_source == "env",
            })
        return web.json_response({"error": "Invalid action"}, status=400)

    async def api_admin_voice_clone_config(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        # 送られてこなかった項目は、いまの値のままにする
        def _current(key: str) -> Any:
            return getattr(self.config, f"voice_clone_{key}", "")

        engine_url = str(data.get("engine_url", _current("engine_url")) or "").strip().rstrip("/")
        selector_url = str(data.get("selector_url", _current("selector_url")) or "").strip().rstrip("/")
        for label, url_val in (("engine_url", engine_url), ("selector_url", selector_url)):
            if url_val:
                parsed = urlparse(url_val)
                if parsed.scheme not in ("http", "https") or not parsed.hostname:
                    return web.json_response({"error": f"Invalid {label}"}, status=400)
                if not validate_safe_worker_ip(parsed.hostname):
                    return web.json_response({"error": f"Disallowed host in {label} (SSRF guard)"}, status=400)

        try:
            timeout_sec = max(10.0, min(180.0, float(data.get("timeout_seconds", _current("timeout_seconds") or 60.0))))
        except (TypeError, ValueError):
            return web.json_response({"error": "Invalid timeout_seconds"}, status=400)

        await self.db.set_credential("voice_clone_engine_url", engine_url, is_secret=False)
        await self.db.set_credential("voice_clone_selector_url", selector_url, is_secret=False)
        await self.db.set_credential("voice_clone_timeout_seconds", str(timeout_sec), is_secret=False)

        self.config.voice_clone_engine_url = engine_url
        self.config.voice_clone_selector_url = selector_url
        self.config.voice_clone_timeout_seconds = timeout_sec
        return web.json_response({
            "success": True,
            "engine_url": engine_url,
            "selector_url": selector_url,
            "timeout_seconds": timeout_sec,
        })

    async def api_admin_voice_clone_cloud(self, request: web.Request) -> web.Response:
        """クラウド推論の全体設定。変更した管理者自身の声には同じ選択を適用し、ほかの人の声は本人の同意に従う。"""
        await self._require_admin(request)
        if request.method == "POST":
            try:
                enabled = (await request.json()).get("enabled")
            except Exception:
                enabled = None
            if not isinstance(enabled, bool):
                return web.json_response({"error": "enabled must be true or false"}, status=400)
            await self.db.set_credential("voice_clone_cloud_enabled", "1" if enabled else "0")
            uid = int(self._require_auth(request).get("user_id") or 0)
            if uid > 0:
                await self.db.set_voice_clone_cloud_consent(uid, allowed=enabled)
        return web.json_response(
            {"enabled": await self.db.is_voice_clone_cloud_enabled()}, headers={"Cache-Control": "no-store"}
        )

    async def api_admin_voice_clone_deploy(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        node_id = str(data.get("node_id") or "").strip()
        req_ip = str(data.get("ip") or "").strip()
        worker = self._resolve_vc_target_worker(node_id=node_id, ip=req_ip)
        if not worker:
            return web.json_response({"error": "Target worker not found"}, status=404)
        ip = str(worker.get("ip") or "").strip()
        port = int(worker.get("agent_port", 50030) or 50030)
        if not ip or not validate_safe_worker_ip(ip):
            return web.json_response({"error": "Disallowed worker IP (SSRF guard)"}, status=400)

        worker_specs = worker.get("specs") or {}
        known_ver = str(worker.get("agent_version") or worker_specs.get("agent_version") or "").strip()
        if known_ver and _version_is_newer(self._VC_MIN_AGENT_VERSION, known_ver):
            return web.json_response({
                "success": False,
                "needs_agent_update": True,
                "min_agent_version": self._VC_MIN_AGENT_VERSION,
                "error": f"このWorkerのAgent (v{known_ver}) は旧バージョンのため自動デプロイ未対応です。先に v{self._VC_MIN_AGENT_VERSION} 以上へ更新してください。",
            }, status=409)

        data_dir = self._get_vc_data_dir()
        key_generated = False
        if data.get("auto_setup_key", True) and not VoiceCloneCrypto(data_dir=data_dir).is_enabled():
            await asyncio.to_thread(provision_local_kek, data_dir, False)
            key_generated = True

        target_vram_mb = int(worker_specs.get("gpu_vram_mb") or 0)
        if target_vram_mb > 0:
            target_vram_gb = round(target_vram_mb / 1024.0, 1)
        elif worker_specs.get("vram_gb"):
            target_vram_gb = float(worker_specs["vram_gb"])
        else:
            target_vram_gb = 0.0
        target_gpu_name = str(worker_specs.get("gpu_name") or "")
        target_has_gpu = bool(worker_specs.get("gpu", False))
        req_vram = data.get("vram_fraction")
        if (
            target_vram_gb <= 0 and (req_vram is None or str(req_vram).strip().lower() in ("", "auto"))
        ) or not target_gpu_name:
            live_info = await self._fetch_worker_vc_status(worker)
            target_vram_gb = target_vram_gb or float(live_info.get("vram_gb") or 0.0)
            target_gpu_name = target_gpu_name or str(live_info.get("gpu_name") or "")
            target_has_gpu = target_has_gpu or bool(live_info.get("has_gpu", False))
        vram_fraction = self._resolve_voice_clone_vram_fraction(target_vram_gb, req_vram)
        master_secret = await self._ensure_voice_clone_engine_secret()
        target_nid = str(worker.get("node_id") or ip)
        node_secret = derive_voice_clone_node_secret(master_secret, target_nid) or master_secret
        deploy_mode = "build" if str(data.get("deploy_mode") or "pull").strip().lower() == "build" else "pull"
        compute_mode = self._resolve_voice_clone_compute_mode(data.get("compute_mode"), target_has_gpu)
        image_ref = str(data.get("image_ref") or "").strip() or None
        if image_ref is None and deploy_mode == "pull":
            image_ref = self._select_voice_clone_image(target_gpu_name, target_vram_gb, compute_mode)

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0)) as sess:
                async with sess.post(
                    f"http://{ip}:{port}/voice_clone/deploy",
                    json={
                        "engine_secret": node_secret,
                        "vram_fraction": vram_fraction,
                        "deploy_mode": deploy_mode,
                        "compute_mode": compute_mode,
                        "image_ref": image_ref,
                    },
                    headers=agent_auth_headers(),
                ) as resp:
                    if resp.status == 404:
                        return web.json_response({
                            "success": False,
                            "needs_agent_update": True,
                            "min_agent_version": self._VC_MIN_AGENT_VERSION,
                            "error": f"このWorkerのAgentが旧バージョンのため自動デプロイ未対応です。先に v{self._VC_MIN_AGENT_VERSION} 以上へ更新してください。",
                        }, status=409)
                    body = await resp.json()
                    if resp.status not in (200, 202):
                        return web.json_response({"success": False, **body}, status=resp.status)
        except Exception as e:
            return web.json_response({"success": False, "error": f"Worker通信失敗: {e}"}, status=502)

        # 起動したエンジンは Worker の定期連絡で自動的に登録されるため、接続先 URL の設定は不要
        return web.json_response({
            "success": True,
            "node_id": worker.get("node_id"),
            "ip": ip,
            "key_generated": key_generated,
            "vram_fraction": vram_fraction,
            "compute_mode": compute_mode,
            "worker_response": body,
        }, status=202)

    async def api_admin_voice_clone_stop(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        worker = self._resolve_vc_target_worker(
            node_id=str(data.get("node_id") or "").strip(),
            ip=str(data.get("ip") or "").strip(),
        )
        if not worker:
            return web.json_response({"error": "Target worker not found"}, status=404)
        ip = str(worker.get("ip") or "").strip()
        port = int(worker.get("agent_port", 50030) or 50030)
        if not ip or not validate_safe_worker_ip(ip):
            return web.json_response({"error": "Disallowed worker IP (SSRF guard)"}, status=400)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=65.0)) as sess:
                async with sess.post(
                    f"http://{ip}:{port}/voice_clone/stop",
                    json={},
                    headers=agent_auth_headers(),
                ) as resp:
                    body = await resp.json()
                    return web.json_response(body, status=resp.status)
        except Exception as e:
            return web.json_response({"success": False, "error": f"Worker通信失敗: {e}"}, status=502)

    async def api_admin_voice_clone_worker_status(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        worker = self._resolve_vc_target_worker(
            node_id=str(request.query.get("node_id") or "").strip(),
            ip=str(request.query.get("ip") or "").strip(),
        )
        if not worker:
            return web.json_response({"error": "Target worker not found"}, status=404)
        info = await self._fetch_worker_vc_status(worker)
        return web.json_response(info, headers={"Cache-Control": "no-store"})

    # --- Hayamimi Live (madpiero/hayamimi-cloud) 自動セットアップ API ---

    def _collect_hayamimi_workers(self) -> List[Dict[str, Any]]:
        cw_map = getattr(self, "cluster_workers", None) or {}
        seen = set()
        out: List[Dict[str, Any]] = []
        for nid, w in cw_map.items():
            ip = str(w.get("ip") or "").strip()
            if not ip or not validate_safe_worker_ip(ip):
                continue
            key = str(w.get("node_id") or nid)
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "node_id": key,
                "ip": ip,
                "agent_port": int(w.get("agent_port", 50030) or 50030),
                "agent_version": str(w.get("agent_version") or (w.get("specs") or {}).get("agent_version") or "").strip(),
                "specs": dict(w.get("specs") or {}),
            })
        return out

    async def _fetch_worker_hayamimi_status(self, worker: Dict[str, Any], include_logs: bool = False) -> Dict[str, Any]:
        ip = str(worker.get("ip") or "").strip()
        port = int(worker.get("agent_port", 50030) or 50030)
        nid = str(worker.get("node_id") or ip)
        ver = str(worker.get("agent_version") or "").strip()
        specs = worker.get("specs") or {}
        base = {
            "node_id": nid,
            "is_master": False,
            "ip": ip,
            "agent_version": ver,
            "needs_agent_update": bool(ver and _version_is_newer(HAYAMIMI_MIN_AGENT_VERSION, ver)),
            "min_agent_version": HAYAMIMI_MIN_AGENT_VERSION,
            "running": False,
            "port": HAYAMIMI_DEFAULT_PORT,
            "suggested_ws_url": f"ws://{ip}:{HAYAMIMI_DEFAULT_PORT}/ws/stream",
            "health": {"ready": False, "status": "unknown"},
            "deploy": {"state": "idle", "message": "", "error": "", "logs": []},
            "container_logs": [],
            "specs": {
                "has_gpu": bool(specs.get("gpu", False)),
                "gpu_name": str(specs.get("gpu_name") or ""),
                "total_ram_gb": specs.get("total_ram_gb"),
                "cpu_count": specs.get("cpu_count"),
            },
        }
        if not ip or not validate_safe_worker_ip(ip):
            base["health"] = {"ready": False, "status": "blocked_ip"}
            return base
        try:
            q = "?include_logs=1" if include_logs else ""
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4.0)) as sess:
                async with sess.get(f"http://{ip}:{port}/hayamimi/status{q}", headers=agent_auth_headers()) as resp:
                    if resp.status == 404:
                        base["needs_agent_update"] = True
                        base["health"] = {"ready": False, "status": "agent_outdated"}
                        return base
                    if resp.status == 200:
                        data = await resp.json()
                        rv = str(data.get("agent_version") or ver).strip()
                        p_num = int(data.get("port") or HAYAMIMI_DEFAULT_PORT)
                        base.update({
                            "agent_version": rv,
                            "needs_agent_update": bool(rv and _version_is_newer(HAYAMIMI_MIN_AGENT_VERSION, rv)),
                            "running": bool(data.get("running", False)),
                            "port": p_num,
                            "suggested_ws_url": f"ws://{ip}:{p_num}/ws/stream",
                            "health": data.get("health") or base["health"],
                            "deploy": data.get("deploy") or base["deploy"],
                            "container_logs": data.get("container_logs") or [],
                        })
                    else:
                        base["health"] = {"ready": False, "status": f"agent_http_{resp.status}"}
        except Exception as e:
            base["health"] = {"ready": False, "status": "unreachable", "error": str(e)[:100]}
        return base

    async def api_worker_hayamimi_bundle(self, request: web.Request) -> web.Response:
        """Worker Agent へ Hayamimi Live 単体起動用 docker-compose.yml を配布する。"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        compose_path = Path(__file__).resolve().parent.parent.parent / "worker" / "hayamimi_engine" / "docker-compose.yml"
        if not compose_path.is_file():
            return web.json_response({"error": "Hayamimi bundle not found"}, status=404)
        return web.json_response({
            "image": HAYAMIMI_DEFAULT_IMAGE,
            "files": {
                "docker-compose.yml": compose_path.read_text(encoding="utf-8"),
            },
        })

    async def api_admin_hayamimi_overview(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        deployer = getattr(self, "hayamimi_deployer", None)
        if deployer is None:
            deployer = HayamimiLocalDeployer()
            self.hayamimi_deployer = deployer
        master_status = await deployer.get_status(include_logs=False)
        master_entry = {
            **master_status,
            "is_master": True,
            "ip": str(os.getenv("LOCAL_HOST_IP") or "127.0.0.1"),
            "needs_agent_update": False,
            "min_agent_version": HAYAMIMI_MIN_AGENT_VERSION,
        }
        workers = self._collect_hayamimi_workers()
        worker_entries = []
        if workers:
            worker_entries = list(await asyncio.gather(*[self._fetch_worker_hayamimi_status(w, include_logs=False) for w in workers]))
        return web.json_response({
            "default_image": HAYAMIMI_DEFAULT_IMAGE,
            "default_port": HAYAMIMI_DEFAULT_PORT,
            "min_agent_version": HAYAMIMI_MIN_AGENT_VERSION,
            "hayamimi_ws_url": str(getattr(self.config, "hayamimi_ws_url", "") or ""),
            "hayamimi_model": str(getattr(self.config, "hayamimi_model", "reazon") or "reazon"),
            "targets": [master_entry, *worker_entries],
        }, headers={"Cache-Control": "no-store"})

    async def api_admin_hayamimi_status(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        node_id = str(request.query.get("node_id") or "").strip()
        ip = str(request.query.get("ip") or "").strip()
        include_logs = request.query.get("include_logs", "").lower() in ("1", "true")
        if node_id == "master_local":
            info = await self.hayamimi_deployer.get_status(include_logs=include_logs)
            info["is_master"] = True
            return web.json_response(info, headers={"Cache-Control": "no-store"})
        worker = next((w for w in self._collect_hayamimi_workers() if (node_id and w["node_id"] == node_id) or (ip and w["ip"] == ip)), None)
        if not worker:
            return web.json_response({"error": "Target worker not found"}, status=404)
        info = await self._fetch_worker_hayamimi_status(worker, include_logs=include_logs)
        return web.json_response(info, headers={"Cache-Control": "no-store"})

    async def api_admin_hayamimi_deploy(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)

        node_id = str(data.get("node_id") or "").strip()
        req_ip = str(data.get("ip") or "").strip()
        try:
            image_ref = validate_hayamimi_image_ref(data.get("image_ref"))
        except ValueError as ve:
            return web.json_response({"success": False, "error": str(ve)}, status=400)
        try:
            hm_port = max(1024, min(65535, int(data.get("port") or HAYAMIMI_DEFAULT_PORT)))
        except (TypeError, ValueError):
            return web.json_response({"success": False, "error": "Invalid port"}, status=400)

        auto_cfg = bool(data.get("auto_configure_url", True))
        overwrite_url = bool(data.get("overwrite_url", False))
        cur_url = str(getattr(self.config, "hayamimi_ws_url", "") or "").strip()

        async def _maybe_save_ws_url(target_url: str) -> Tuple[bool, bool]:
            if not auto_cfg:
                return False, False
            if not cur_url or overwrite_url or cur_url == target_url or HAYAMIMI_CONTAINER_NAME in cur_url:
                await self.db.set_credential("hayamimi_ws_url", target_url, is_secret=False)
                self.config.hayamimi_ws_url = target_url
                return True, False
            return False, True

        if node_id == "master_local":
            res = await self.hayamimi_deployer.start_deploy(
                image_ref=image_ref,
                port=hm_port,
                on_ready_callback=_maybe_save_ws_url,
            )
            if not res.get("success"):
                return web.json_response(res, status=int(res.pop("status_code", 500)))
            ws_url = self.hayamimi_deployer.resolve_master_ws_url(port=hm_port, same_network=True)
            url_configured, url_switch_pending = await _maybe_save_ws_url(ws_url)
            return web.json_response({
                **res,
                "node_id": "master_local",
                "target_ws_url": ws_url,
                "url_configured": url_configured,
                "url_switch_pending": url_switch_pending,
            }, status=202)

        worker = next((w for w in self._collect_hayamimi_workers() if (node_id and w["node_id"] == node_id) or (req_ip and w["ip"] == req_ip)), None)
        if not worker:
            return web.json_response({"success": False, "error": "Target worker not found"}, status=404)
        ip = str(worker["ip"])
        agent_port = int(worker["agent_port"])
        if not validate_safe_worker_ip(ip):
            return web.json_response({"success": False, "error": "Disallowed worker IP (SSRF guard)"}, status=400)
        ver = str(worker.get("agent_version") or "").strip()
        if ver and _version_is_newer(HAYAMIMI_MIN_AGENT_VERSION, ver):
            return web.json_response({
                "success": False,
                "needs_agent_update": True,
                "min_agent_version": HAYAMIMI_MIN_AGENT_VERSION,
                "error": f"このWorkerのAgent (v{ver}) は旧バージョンのため自動デプロイ未対応です。先に v{HAYAMIMI_MIN_AGENT_VERSION} 以上へ更新してください。",
            }, status=409)

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0)) as sess:
                async with sess.post(
                    f"http://{ip}:{agent_port}/hayamimi/deploy",
                    json={"image_ref": image_ref, "port": hm_port},
                    headers=agent_auth_headers(),
                ) as resp:
                    if resp.status == 404:
                        return web.json_response({
                            "success": False,
                            "needs_agent_update": True,
                            "min_agent_version": HAYAMIMI_MIN_AGENT_VERSION,
                            "error": f"このWorkerのAgentが旧バージョンのため自動デプロイ未対応です。先に v{HAYAMIMI_MIN_AGENT_VERSION} 以上へ更新してください。",
                        }, status=409)
                    body = await resp.json()
                    if resp.status not in (200, 202):
                        return web.json_response({"success": False, **body}, status=resp.status)
        except Exception as e:
            return web.json_response({"success": False, "error": f"Worker通信失敗: {e}"}, status=502)

        target_ws_url = f"ws://{ip}:{hm_port}/ws/stream"
        url_configured, url_switch_pending = await _maybe_save_ws_url(target_ws_url)
        return web.json_response({
            "success": True,
            "node_id": worker["node_id"],
            "ip": ip,
            "image_ref": image_ref,
            "target_ws_url": target_ws_url,
            "url_configured": url_configured,
            "url_switch_pending": url_switch_pending,
            "worker_response": body,
        }, status=202)

    async def api_admin_hayamimi_stop(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        node_id = str(data.get("node_id") or "").strip()
        req_ip = str(data.get("ip") or "").strip()
        if node_id == "master_local":
            res = await self.hayamimi_deployer.stop()
            return web.json_response(res, status=200 if res.get("success") else 409)
        worker = next((w for w in self._collect_hayamimi_workers() if (node_id and w["node_id"] == node_id) or (req_ip and w["ip"] == req_ip)), None)
        if not worker:
            return web.json_response({"success": False, "error": "Target worker not found"}, status=404)
        ip = str(worker["ip"])
        agent_port = int(worker["agent_port"])
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=65.0)) as sess:
                async with sess.post(f"http://{ip}:{agent_port}/hayamimi/stop", headers=agent_auth_headers()) as resp:
                    body = await resp.json()
                    return web.json_response(body, status=resp.status)
        except Exception as e:
            return web.json_response({"success": False, "error": f"Worker通信失敗: {e}"}, status=502)

    # --- ギルド切り替え & ロール関連 API ---

    async def api_get_guilds(self, request: web.Request) -> web.Response:
        """ログインユーザーが所属し、Botも参加しているギルド一覧と権限を返却"""
        user = self._require_auth(request)
        user_id = user["user_id"]

        result = []
        for guild in (self.bot.guilds if self.bot else []):
            member = await self._get_or_fetch_member(guild, user_id)
            if not member:
                continue

            is_admin = member.guild_permissions.administrator or (guild.owner_id == user_id)
            guild_settings = await self.db.get_guild_settings(guild.id, self.config)
            admin_role_id = guild_settings.get("admin_role_id", 0)

            has_role = is_admin
            if admin_role_id and admin_role_id > 0:
                if any(r.id == admin_role_id for r in member.roles):
                    has_role = True

            icon_url = str(guild.icon.url) if guild.icon else None
            vc = guild.voice_client

            result.append({
                "id": str(guild.id),
                "name": guild.name,
                "icon_url": icon_url,
                "is_admin": is_admin,
                "has_role": has_role,
                "member_count": guild.member_count,
                "connected_vc": vc.channel.name if (vc and vc.is_connected() and vc.channel) else None
            })

        return web.json_response({"guilds": result})

    async def api_get_guild_roles(self, request: web.Request) -> web.Response:
        """指定ギルドのロール一覧を返却（管理者ロール設定用）"""
        guild_id_str = request.match_info.get("guild_id")
        guild, perms = await self._get_guild_and_perms(request, guild_id_str)

        roles_list = []
        for r in sorted(guild.roles, key=lambda x: x.position, reverse=True):
            if r.name == "@everyone":
                continue
            color_hex = f"#{r.color.value:06x}" if r.color.value else "#99aab5"
            roles_list.append({
                "id": str(r.id),
                "name": r.name,
                "color": color_hex,
                "position": r.position
            })

        return web.json_response({"roles": roles_list, "guild_id": str(guild.id)})

    # --- 外部 Webhook (受け付けた文を指定 VC で読み上げ) ---

    WEBHOOK_MAX_TEXT = 200
    WEBHOOK_MAX_BODY_BYTES = 4096
    WEBHOOK_RATE_PER_MINUTE = 10
    WEBHOOK_MAX_PER_GUILD = 20

    def _webhook_public_url(self, request: web.Request, webhook_id: str) -> str:
        dash = getattr(self.config, "web_dashboard_url", "") or ""
        base = dash.rstrip("/") if dash.startswith("http") else self._get_master_base_url(request)
        return f"{base}/api/webhook/{webhook_id}"

    def _webhook_to_json(self, request: web.Request, hook: Dict[str, Any], guild: Any = None) -> Dict[str, Any]:
        vc_id = int(hook.get("voice_channel_id") or 0)
        vc = guild.get_channel(vc_id) if guild else None
        speaker_id = hook.get("speaker_id") or ""
        voice_cfg = self.config.voices.get(speaker_id) if speaker_id else None
        return {
            "webhook_id": hook["webhook_id"],
            "name": hook.get("name") or "",
            "voice_channel_id": str(vc_id),
            "voice_channel_name": vc.name if vc else "(削除されたチャンネル)",
            "speaker_id": speaker_id,
            "speaker_name": voice_cfg.name if voice_cfg else "",
            "created_at": hook.get("created_at"),
            "last_used_at": hook.get("last_used_at"),
            "url": self._webhook_public_url(request, hook["webhook_id"]),
        }

    def _validate_webhook_fields(self, guild: Any, data: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        name = str(data.get("name") or "").strip()[:50]
        try:
            vc_id = int(data.get("voice_channel_id") or 0)
        except (TypeError, ValueError):
            vc_id = 0
        channel = guild.get_channel(vc_id) if vc_id else None
        if not isinstance(channel, discord.VoiceChannel):
            return None, "読み上げ先のボイスチャンネルを選択してください。"
        speaker_id = str(data.get("speaker_id") or "").strip()
        if speaker_id and speaker_id not in self.config.voices:
            return None, "指定された話者が見つかりません。"
        return {"name": name, "voice_channel_id": vc_id, "speaker_id": speaker_id}, None

    async def _require_webhook_admin(self, request: web.Request, guild_id_param: Any) -> Tuple[Any, Optional[web.Response]]:
        guild, perms = await self._get_guild_and_perms(request, guild_id_param)
        if not (perms["is_admin"] or perms["has_role"]):
            return guild, web.json_response(
                {"error": "Access denied. Administrator or assigned role required to manage webhooks."}, status=403
            )
        return guild, None

    @staticmethod
    async def _read_webhook_json(request: web.Request) -> Optional[Dict[str, Any]]:
        try:
            data = await request.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def api_list_webhooks(self, request: web.Request) -> web.Response:
        guild, denied = await self._require_webhook_admin(request, request.query.get("guild_id"))
        if denied:
            return denied
        hooks = await self.db.list_guild_webhooks(guild.id)
        return web.json_response({
            "guild_id": str(guild.id),
            "webhooks": [self._webhook_to_json(request, h, guild) for h in hooks],
            "limits": {"max_text": self.WEBHOOK_MAX_TEXT, "rate_per_minute": self.WEBHOOK_RATE_PER_MINUTE},
        })

    async def api_create_webhook(self, request: web.Request) -> web.Response:
        data = await self._read_webhook_json(request)
        if data is None:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        guild, denied = await self._require_webhook_admin(request, data.get("guild_id"))
        if denied:
            return denied
        fields, err = self._validate_webhook_fields(guild, data)
        if err:
            return web.json_response({"error": err}, status=400)
        if len(await self.db.list_guild_webhooks(guild.id)) >= self.WEBHOOK_MAX_PER_GUILD:
            return web.json_response({"error": f"Webhook は 1 サーバーあたり {self.WEBHOOK_MAX_PER_GUILD} 個までです。"}, status=400)
        user = self._require_auth(request)
        hook, token = await self.db.create_guild_webhook(
            guild.id, fields["voice_channel_id"], fields["name"], fields["speaker_id"], int(user.get("user_id") or 0)
        )
        logger.info(f"🔗 [Webhook] Created webhook {hook['webhook_id']} for guild {guild.id} by user {user.get('user_id')}")
        return web.json_response({"success": True, "webhook": self._webhook_to_json(request, hook, guild), "token": token})

    async def api_update_webhook(self, request: web.Request) -> web.Response:
        data = await self._read_webhook_json(request)
        if data is None:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        guild, denied = await self._require_webhook_admin(request, data.get("guild_id"))
        if denied:
            return denied
        fields, err = self._validate_webhook_fields(guild, data)
        if err:
            return web.json_response({"error": err}, status=400)
        webhook_id = request.match_info.get("webhook_id", "")
        ok = await self.db.update_guild_webhook(
            webhook_id, guild.id, fields["voice_channel_id"], fields["name"], fields["speaker_id"]
        )
        if not ok:
            return web.json_response({"error": "Webhook not found"}, status=404)
        hook = await self.db.get_guild_webhook(webhook_id)
        return web.json_response({"success": True, "webhook": self._webhook_to_json(request, hook, guild)})

    async def api_delete_webhook(self, request: web.Request) -> web.Response:
        guild, denied = await self._require_webhook_admin(request, request.query.get("guild_id"))
        if denied:
            return denied
        webhook_id = request.match_info.get("webhook_id", "")
        if not await self.db.delete_guild_webhook(webhook_id, guild.id):
            return web.json_response({"error": "Webhook not found"}, status=404)
        self._webhook_rate.pop(webhook_id, None)
        logger.info(f"🔗 [Webhook] Deleted webhook {webhook_id} for guild {guild.id}")
        return web.json_response({"success": True})

    async def api_rotate_webhook_token(self, request: web.Request) -> web.Response:
        data = (await self._read_webhook_json(request) if request.can_read_body else None) or {}
        guild, denied = await self._require_webhook_admin(request, data.get("guild_id") or request.query.get("guild_id"))
        if denied:
            return denied
        webhook_id = request.match_info.get("webhook_id", "")
        token = await self.db.rotate_guild_webhook_token(webhook_id, guild.id)
        if not token:
            return web.json_response({"error": "Webhook not found"}, status=404)
        logger.info(f"🔗 [Webhook] Rotated token of webhook {webhook_id} for guild {guild.id}")
        return web.json_response({"success": True, "token": token})

    def _webhook_rate_limited(self, webhook_id: str) -> bool:
        now = time.time()
        q = self._webhook_rate.setdefault(webhook_id, deque())
        while q and q[0] <= now - 60.0:
            q.popleft()
        if len(q) >= self.WEBHOOK_RATE_PER_MINUTE:
            return True
        q.append(now)
        return False

    def _find_bot_in_voice_channel(self, guild_id: int, voice_channel_id: int) -> Optional[Tuple[Any, Any, Any]]:
        """指定 VC に接続中の Bot を探す (Bot は複数台。同じサーバーでも VC ごとに担当 Bot が異なる)"""
        bots = self.bot_pool.get_all_bots() if self.bot_pool and hasattr(self.bot_pool, "get_all_bots") else [self.bot]
        for bot in bots:
            if bot is None:
                continue
            guild = bot.get_guild(guild_id)
            vc = guild.voice_client if guild else None
            if vc and vc.is_connected() and vc.channel and vc.channel.id == voice_channel_id:
                return bot, guild, vc
        return None

    async def api_webhook_receive(self, request: web.Request) -> web.Response:
        """外部スクリプトからの文を受け付け、指定 VC に Bot が居て人がいれば読み上げる (Bearer トークン認証)"""
        webhook_id = request.match_info.get("webhook_id", "")
        auth_header = request.headers.get("Authorization", "")
        token = auth_header[7:].strip() if auth_header[:7].lower() == "bearer " else ""
        hook = await self.db.verify_guild_webhook(webhook_id, token) if token else None
        if not hook:
            # 存在しない ID と誤ったトークンを区別しない (ID の総当たり探索を防ぐ)
            return web.json_response({"error": "Unauthorized"}, status=401)

        if request.content_length is not None and request.content_length > self.WEBHOOK_MAX_BODY_BYTES:
            return web.json_response({"error": "Payload too large"}, status=413)
        try:
            raw = await request.content.read(self.WEBHOOK_MAX_BODY_BYTES + 1)
            if len(raw) > self.WEBHOOK_MAX_BODY_BYTES:
                return web.json_response({"error": "Payload too large"}, status=413)
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError):
            return web.json_response({"error": "Body must be JSON like {\"text\": \"...\"}"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"error": "Body must be a JSON object"}, status=400)
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            return web.json_response({"error": "\"text\" is required"}, status=400)
        text = text.strip()
        if len(text) > self.WEBHOOK_MAX_TEXT:
            return web.json_response({"error": f"\"text\" must be {self.WEBHOOK_MAX_TEXT} characters or less"}, status=400)
        priority = data.get("priority", False) is True

        if self._webhook_rate_limited(webhook_id):
            return web.json_response(
                {"error": "Too Many Requests", "limit_per_minute": self.WEBHOOK_RATE_PER_MINUTE},
                status=429, headers={"Retry-After": "60"}
            )

        found = self._find_bot_in_voice_channel(int(hook["guild_id"]), int(hook["voice_channel_id"]))
        if not found:
            return web.json_response({"delivered": False, "reason": "no_bot_in_vc"})
        bot, guild, vc = found
        if not any(not m.bot for m in vc.channel.members):
            return web.json_response({"delivered": False, "reason": "no_humans"})
        cog = bot.get_cog("VCHandlerCog")
        if cog is None or not hasattr(cog, "enqueue_webhook_message"):
            return web.json_response({"delivered": False, "reason": "unavailable"}, status=503)

        result = await cog.enqueue_webhook_message(
            guild, text, speaker_id=hook.get("speaker_id") or "", source_name=hook.get("name") or "", priority=priority
        )
        if result != "queued":
            return web.json_response({"delivered": False, "reason": result})
        return web.json_response({"delivered": True, "priority": priority})

    async def api_get_guild_channels(self, request: web.Request) -> web.Response:
        """指定ギルドのボイスチャンネル・テキストチャンネル一覧を返却"""
        guild_id_str = request.match_info.get("guild_id")
        guild, perms = await self._get_guild_and_perms(request, guild_id_str)

        voice_channels = []
        text_channels = []

        for ch in sorted(guild.channels, key=lambda x: x.position):
            if isinstance(ch, discord.VoiceChannel):
                voice_channels.append({
                    "id": str(ch.id),
                    "name": ch.name,
                    "position": ch.position
                })
            elif isinstance(ch, discord.TextChannel):
                text_channels.append({
                    "id": str(ch.id),
                    "name": ch.name,
                    "position": ch.position
                })

        return web.json_response({
            "guild_id": str(guild.id),
            "voice_channels": voice_channels,
            "text_channels": text_channels
        })

    # --- 単語辞書 API ---

    async def api_get_dict(self, request: web.Request) -> web.Response:
        guild, _ = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        words = await self.db.get_dictionary_words(guild.id)
        return web.json_response({
            "guild_id": str(guild.id),
            "dictionary": [{"word": w, "reading": r} for w, r in words]
        })

    async def api_add_dict(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))

        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to add dictionary words."
            }, status=403)

        word = data.get("word", "").strip()
        reading = data.get("reading", "").strip()

        if not word or not reading:
            return web.json_response({"error": "Word and reading are required"}, status=400)

        await self.db.add_dictionary_word(guild.id, word, reading)
        purged = await self.cache_manager.purge_by_word(word)
        self._trigger_guild_vc_name_precache(guild.id, changed_words=[word])
        return web.json_response({"success": True, "purged_cache_count": purged})

    async def api_delete_dict(self, request: web.Request) -> web.Response:
        word = request.match_info.get("word", "").strip()
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))

        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to delete dictionary words."
            }, status=403)

        if not word:
            return web.json_response({"error": "Word is required"}, status=400)

        deleted = await self.db.delete_dictionary_word(guild.id, word)
        if deleted:
            purged = await self.cache_manager.purge_by_word(word)
            self._trigger_guild_vc_name_precache(guild.id, changed_words=[word])
            return web.json_response({"success": True, "purged_cache_count": purged})
        return web.json_response({"error": "Word not found"}, status=404)

    async def api_delete_dict_batch(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))

        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to delete dictionary words."
            }, status=403)

        words = data.get("words") or []
        if not isinstance(words, list) or not words:
            return web.json_response({"error": "words list is required"}, status=400)

        clean_words = [w.strip() for w in words if isinstance(w, str) and w.strip()]
        if not clean_words:
            return web.json_response({"error": "Valid words are required"}, status=400)

        deleted_count = await self.db.delete_dictionary_words_batch(guild.id, clean_words)
        purged = await self.cache_manager.purge_by_words(clean_words) if deleted_count > 0 else 0
        if deleted_count > 0:
            self._trigger_guild_vc_name_precache(guild.id, changed_words=clean_words)
        return web.json_response({
            "success": True,
            "deleted_count": deleted_count,
            "purged_cache_count": purged
        })

    async def api_update_dict(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))

        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to update dictionary words."
            }, status=403)

        old_word = data.get("old_word", "").strip()
        new_word = data.get("new_word", "").strip()
        reading = data.get("reading", "").strip()

        if not old_word or not new_word or not reading:
            return web.json_response({"error": "old_word, new_word, and reading are required"}, status=400)

        updated = await self.db.update_dictionary_word(guild.id, old_word, new_word, reading)
        if updated:
            purged = await self.cache_manager.purge_by_words([old_word, new_word])
            self._trigger_guild_vc_name_precache(guild.id, changed_words=[old_word, new_word])
            return web.json_response({"success": True, "purged_cache_count": purged})
        return web.json_response({"error": "Word not found"}, status=404)

    # --- 共通 O(1) 英語カタカナ辞書 API ---

    async def api_get_english_dict(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        query = request.query.get("q", "").strip()
        try:
            limit = max(1, min(200, int(request.query.get("limit", "100"))))
        except ValueError:
            limit = 100
        stats = TextCleaner.get_english_kana_stats()
        custom_map = TextCleaner.get_custom_english_kana_dict()
        search_results = TextCleaner.search_system_english_kana(query=query, limit=limit) if query else []
        return web.json_response({
            "stats": stats,
            "custom_entries": [{"word": k, "reading": v} for k, v in custom_map.items()],
            "search_results": search_results,
        })

    async def api_upsert_english_dict(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        word = str(data.get("word", "") or "")
        reading = str(data.get("reading", "") or "")
        try:
            norm_word, norm_reading = TextCleaner.upsert_custom_english_kana(word, reading)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        purged = await self.cache_manager.purge_by_word(norm_word) if self.cache_manager else 0
        return web.json_response({
            "success": True,
            "word": norm_word,
            "reading": norm_reading,
            "purged_cache_count": purged,
            "stats": TextCleaner.get_english_kana_stats(),
        })

    async def api_import_english_dict_batch(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        raw_items = data.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            return web.json_response({"error": "items list is required"}, status=400)
        if len(raw_items) > 5000:
            return web.json_response({"error": "Too many items (max 5000)"}, status=400)

        pairs: List[Tuple[str, str]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                return web.json_response({"error": "Each item must be an object"}, status=400)
            pairs.append((str(item.get("word", "") or ""), str(item.get("reading", "") or "")))

        try:
            count = TextCleaner.import_custom_english_kana_batch(pairs)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

        words = [w.strip().lower() for w, _ in pairs if w.strip()]
        purged = await self.cache_manager.purge_by_words(words) if (self.cache_manager and words) else 0
        return web.json_response({
            "success": True,
            "imported_count": count,
            "purged_cache_count": purged,
            "stats": TextCleaner.get_english_kana_stats(),
        })

    async def api_delete_english_dict(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        word = request.match_info.get("word", "").strip().lower()
        if not word:
            return web.json_response({"error": "Word is required"}, status=400)
        deleted = TextCleaner.delete_custom_english_kana(word)
        if not deleted:
            return web.json_response({"error": "Word not found"}, status=404)
        purged = await self.cache_manager.purge_by_word(word) if self.cache_manager else 0
        return web.json_response({
            "success": True,
            "word": word,
            "purged_cache_count": purged,
            "stats": TextCleaner.get_english_kana_stats(),
        })

    async def api_preview_english_dict(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        text = str(data.get("text", "") or "")
        if len(text) > 500:
            return web.json_response({"error": "Text is too long (max 500 chars)"}, status=400)
        preview = TextCleaner.preview_english_kana(text)
        return web.json_response(preview)

    # --- 全サーバー共通 日本語・ゲーム用語読み辞書 API ---

    async def api_get_common_dict(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        query = request.query.get("q", "").strip()
        try:
            limit = max(1, min(200, int(request.query.get("limit", "100"))))
        except ValueError:
            limit = 100
        stats = TextCleaner.get_common_reading_stats()
        custom_map = TextCleaner.get_custom_common_reading_dict()
        search_results = TextCleaner.search_common_reading_dict(query=query, limit=limit) if query else []
        return web.json_response({
            "stats": stats,
            "custom_entries": [{"word": k, "reading": v} for k, v in custom_map.items()],
            "search_results": search_results,
        })

    async def api_upsert_common_dict(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"error": "JSON object required"}, status=400)
        word = str(data.get("word", "") or "")
        reading = str(data.get("reading", "") or "")
        try:
            norm_word, norm_reading = TextCleaner.upsert_custom_common_reading(word, reading)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        purged = await self.cache_manager.purge_by_word(norm_word) if self.cache_manager else 0
        return web.json_response({
            "success": True,
            "word": norm_word,
            "reading": norm_reading,
            "purged_cache_count": purged,
            "stats": TextCleaner.get_common_reading_stats(),
        })

    async def api_import_common_dict_batch(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"error": "JSON object required"}, status=400)
        raw_items = data.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            return web.json_response({"error": "items list is required"}, status=400)
        if len(raw_items) > 5000:
            return web.json_response({"error": "Too many items (max 5000)"}, status=400)

        pairs: List[Tuple[str, str]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                return web.json_response({"error": "Each item must be an object"}, status=400)
            pairs.append((str(item.get("word", "") or ""), str(item.get("reading", "") or "")))

        try:
            count = TextCleaner.import_custom_common_reading_batch(pairs)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)

        words = [w.strip() for w, _ in pairs if w.strip()]
        purged = await self.cache_manager.purge_by_words(words) if (self.cache_manager and words) else 0
        return web.json_response({
            "success": True,
            "imported_count": count,
            "purged_cache_count": purged,
            "stats": TextCleaner.get_common_reading_stats(),
        })

    async def api_delete_common_dict(self, request: web.Request) -> web.Response:
        await self._require_admin(request)
        word = (request.match_info.get("word") or request.query.get("word", "")).strip()
        if not word:
            return web.json_response({"error": "Word is required"}, status=400)
        deleted = TextCleaner.delete_custom_common_reading(word)
        if not deleted:
            return web.json_response({"error": "Word not found"}, status=404)
        purged = await self.cache_manager.purge_by_word(word) if self.cache_manager else 0
        return web.json_response({
            "success": True,
            "word": word,
            "purged_cache_count": purged,
            "stats": TextCleaner.get_common_reading_stats(),
        })

    async def api_preview_common_dict(self, request: web.Request) -> web.Response:
        self._require_auth(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON body"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"error": "JSON object required"}, status=400)
        text = str(data.get("text", "") or "")
        if len(text) > 500:
            return web.json_response({"error": "Text is too long (max 500 chars)"}, status=400)
        preview = TextCleaner.preview_common_and_local_tts(text)
        return web.json_response(preview)

    # --- NGワード API ---

    async def api_get_ng(self, request: web.Request) -> web.Response:
        guild, _ = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        words = await self.db.get_ng_words(guild.id)
        return web.json_response({
            "guild_id": str(guild.id),
            "ng_words": words
        })

    async def api_add_ng(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to add NG words."
            }, status=403)

        word = data.get("word", "").strip()
        if not word:
            return web.json_response({"error": "Word is required"}, status=400)

        await self.db.add_ng_word(guild.id, word)
        purged = await self.cache_manager.purge_by_word(word)
        return web.json_response({"success": True, "purged_cache_count": purged})

    async def api_delete_ng(self, request: web.Request) -> web.Response:
        word = request.match_info.get("word", "").strip()
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to delete NG words."
            }, status=403)

        if not word:
            return web.json_response({"error": "Word is required"}, status=400)

        deleted = await self.db.delete_ng_word(guild.id, word)
        if deleted:
            purged = await self.cache_manager.purge_by_word(word)
            return web.json_response({"success": True, "purged_cache_count": purged})
        return web.json_response({"error": "Word not found"}, status=404)

    async def api_delete_ng_batch(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to delete NG words."
            }, status=403)

        words = data.get("words") or []
        if not isinstance(words, list) or not words:
            return web.json_response({"error": "words list is required"}, status=400)

        clean_words = [w.strip() for w in words if isinstance(w, str) and w.strip()]
        if not clean_words:
            return web.json_response({"error": "Valid words are required"}, status=400)

        deleted_count = await self.db.delete_ng_words_batch(guild.id, clean_words)
        purged = await self.cache_manager.purge_by_words(clean_words) if deleted_count > 0 else 0
        return web.json_response({
            "success": True,
            "deleted_count": deleted_count,
            "purged_cache_count": purged
        })

    async def api_import_ng_preset(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to import NG word presets."
            }, status=403)

        count = await self.db.import_default_ng_words(guild.id)
        return web.json_response({"success": True, "imported_count": count})

    async def api_get_ai_suggestions(self, request: web.Request) -> web.Response:
        """AI提案単語リストを取得 (認証必須)"""
        self._require_auth(request)
        guild, _ = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        status = request.query.get("status", "pending")
        suggestions = await self.db.get_ai_suggestions(guild.id, status=status)
        return web.json_response({
            "guild_id": str(guild.id),
            "suggestions": suggestions
        })

    async def api_approve_ai_suggestion(self, request: web.Request) -> web.Response:
        """AI提案を承認して本辞書へ登録 (管理者または担当ロールのみ)"""
        self._require_auth(request)
        try:
            s_id = int(request.match_info.get("id", 0))
        except ValueError:
            return web.json_response({"error": "Invalid suggestion ID"}, status=400)

        item = await self.db.get_ai_suggestion(s_id)
        if not item:
            return web.json_response({"error": "Suggestion not found"}, status=404)

        guild, perms = await self._get_guild_and_perms(request, str(item["guild_id"]))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to approve AI suggestions."
            }, status=403)

        approved = await self.db.approve_ai_suggestion(s_id)
        if approved:
            await self.cache_manager.purge_by_word(approved["word"])
            return web.json_response({"success": True, "approved": approved})
        return web.json_response({"error": "Suggestion not found"}, status=404)

    async def api_reject_ai_suggestion(self, request: web.Request) -> web.Response:
        """AI提案を却下 (管理者または担当ロールのみ)"""
        self._require_auth(request)
        try:
            s_id = int(request.match_info.get("id", 0))
        except ValueError:
            return web.json_response({"error": "Invalid suggestion ID"}, status=400)

        item = await self.db.get_ai_suggestion(s_id)
        if not item:
            return web.json_response({"error": "Suggestion not found"}, status=404)

        guild, perms = await self._get_guild_and_perms(request, str(item["guild_id"]))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to reject AI suggestions."
            }, status=403)

        rejected = await self.db.reject_ai_suggestion(s_id)
        return web.json_response({"success": rejected})

    async def api_delete_ai_suggestion(self, request: web.Request) -> web.Response:
        """AI提案を物理削除 (管理者または担当ロールのみ)"""
        self._require_auth(request)
        try:
            s_id = int(request.match_info.get("id", 0))
        except ValueError:
            return web.json_response({"error": "Invalid suggestion ID"}, status=400)

        item = await self.db.get_ai_suggestion(s_id)
        if not item:
            return web.json_response({"error": "Suggestion not found"}, status=404)

        guild, perms = await self._get_guild_and_perms(request, str(item["guild_id"]))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to delete AI suggestions."
            }, status=403)

        deleted = await self.db.delete_ai_suggestion(s_id)
        return web.json_response({"success": deleted})

    async def api_import_users(self, request: web.Request) -> web.Response:
        """ユーザー名（サーバー表示名）を単語辞書にインポート"""
        user = self._require_auth(request)
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))

        scope = data.get("scope", "me")  # "me" または "all"
        if scope == "all" and not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to import all users."
            }, status=403)

        names_to_import: List[str] = []

        if scope == "me":
            member = await self._get_or_fetch_member(guild, user["user_id"])
            display_name = member.display_name if member else user["username"]
            names_to_import.append(display_name)
        elif scope == "all":
            # ギルド内のBot以外のメンバー全員の表示名
            for m in guild.members:
                if not m.bot:
                    names_to_import.append(m.display_name)
        else:
            return web.json_response({"error": "Invalid scope. Use 'me' or 'all'."}, status=400)

        imported_count = await self.db.import_user_names(guild.id, names_to_import)
        purged = await self.cache_manager.purge_by_words(names_to_import)

        return web.json_response({
            "success": True,
            "scope": scope,
            "imported_count": imported_count,
            "purged_cache_count": purged
        })

    async def api_import_dict_batch(self, request: web.Request) -> web.Response:
        """単語辞書テキスト一括インポート (単語:読み方リスト)"""
        self._require_auth(request)
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))

        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({
                "error": "Access denied. Administrator or assigned role required to batch import dictionary words."
            }, status=403)

        items = data.get("items", [])
        if not isinstance(items, list):
            return web.json_response({"error": "Items must be a list"}, status=400)

        if len(items) > 1000:
            return web.json_response({"error": "一度にインポートできる単語は最大1,000件です"}, status=400)

        cleaned_items = []
        for item in items:
            if not isinstance(item, dict):
                continue
            w = str(item.get("word", "")).strip()
            r = str(item.get("reading", "")).strip()
            if w and r:
                cleaned_items.append((w, r))

        if not cleaned_items:
            return web.json_response({"error": "登録可能な単語が見つかりませんでした"}, status=400)

        imported_count = await self.db.add_dictionary_words_batch(guild.id, cleaned_items)
        purged = await self.cache_manager.purge_by_words([w for w, _ in cleaned_items])
        if imported_count > 0:
            self._trigger_guild_vc_name_precache(guild.id, changed_words=[w for w, _ in cleaned_items])

        return web.json_response({
            "success": True,
            "imported_count": imported_count,
            "purged_cache_count": purged
        })

    # --- ボット設定 API (ギルド個別設定 & 権限制御) ---

    async def api_get_config(self, request: web.Request) -> web.Response:
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))

        # 設定されたロール + 管理者のみ閲覧可能
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response(
                {"error": "Access denied. Only administrators and assigned roles can view bot settings."},
                status=403
            )

        settings = await self.db.get_guild_settings(guild.id, self.config)
        raw_pairs = settings.get("auto_join_pairs", [])
        str_pairs = [
            {
                "vc_id": str(p["vc_id"]),
                "text_id": str(p["text_id"]),
                "translate_enabled": bool(p.get("translate_enabled", False)),
                "translate_lang": normalize_hayamimi_lang(p.get("translate_lang"), default="en"),
            }
            for p in raw_pairs
        ]

        # 稼働中のBot数を動的に取得 (最低1台、最大10台)
        active_bots = 1
        if self.bot_pool and hasattr(self.bot_pool, "get_active_bot_count"):
            active_bots = self.bot_pool.get_active_bot_count()
        elif self.bot_pool and hasattr(self.bot_pool, "bots"):
            ready_c = sum(1 for b in self.bot_pool.bots.values() if b.is_ready())
            active_bots = max(1, min(10, ready_c if ready_c > 0 else len(self.bot_pool.bots)))

        return web.json_response({
            "guild_id": str(guild.id),
            "command_prefix": settings.get("command_prefix", "!"),
            "max_text_length": settings.get("max_text_length", 50),
            "dedup_window_seconds": settings.get("dedup_window_seconds", 5.0),
            "dedup_max_length": settings.get("dedup_max_length", 10),
            "auto_join_vc_id": str(settings.get("auto_join_vc_id", 0)),
            "auto_join_text_channel_id": str(settings.get("auto_join_text_channel_id", 0)),
            "auto_join_pairs": str_pairs,
            "max_auto_join_pairs": active_bots,
            "active_bot_count": active_bots,
            "admin_role_id": str(settings.get("admin_role_id", 0)),
            "default_speaker": settings.get("default_speaker", self.config.default_speaker),
            "read_username": bool(settings.get("read_username", 0)),
            "announce_vc_events": bool(settings.get("announce_vc_events", 0)),
            "speculative_timeout_seconds": float(settings.get("speculative_timeout_seconds", 2.5) or 2.5),
            "max_silence_seconds": clamp_max_silence(settings.get("max_silence_seconds")),
            "ignore_prefixes": settings.get("ignore_prefixes", [";", "；"]),
            "skip_words": settings.get("skip_words", []),
            "disaster_alert_enabled": bool(settings.get("disaster_alert_enabled", 1)),
            "disaster_min_scale": int(settings.get("disaster_min_scale", 30)),
            "disaster_pref_filter": str(settings.get("disaster_pref_filter", "")),
            "disaster_alert_weather": bool(settings.get("disaster_alert_weather", 1)),
            "disaster_volume": float(settings.get("disaster_volume", 1.0) if settings.get("disaster_volume") is not None else 1.0),
            "error_contact_user_id": str(settings.get("error_contact_user_id", "") or ""),
            "tts_translate_enabled": bool(settings.get("tts_translate_enabled", 0)),
            "tts_translate_lang": normalize_hayamimi_lang(settings.get("tts_translate_lang"), default="en"),
            "local_tts_kanji_reading": bool(settings.get("local_tts_kanji_reading", 1)),
            "require_vc_membership": bool(settings.get("require_vc_membership", 0)),
            "voice_panning_enabled": bool(settings.get("voice_panning_enabled", 0)),
            "is_admin": perms["is_admin"],
            "has_role": perms["has_role"]
        })

    async def api_update_config(self, request: web.Request) -> web.Response:
        data = await request.json()
        guild, perms = await self._get_guild_and_perms(request, data.get("guild_id"))

        # 設定されたロール + 管理者のみ保存可能
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response(
                {"error": "Access denied. Only administrators and assigned roles can update bot settings."},
                status=403
            )

        update_fields = {}
        if "command_prefix" in data:
            update_fields["command_prefix"] = str(data["command_prefix"])
        if "max_text_length" in data:
            update_fields["max_text_length"] = int(data["max_text_length"])
        if "dedup_window_seconds" in data:
            update_fields["dedup_window_seconds"] = float(data["dedup_window_seconds"])
        if "dedup_max_length" in data:
            update_fields["dedup_max_length"] = int(data["dedup_max_length"])
        if "auto_join_vc_id" in data:
            update_fields["auto_join_vc_id"] = int(data["auto_join_vc_id"] or 0)
        if "auto_join_text_channel_id" in data:
            update_fields["auto_join_text_channel_id"] = int(data["auto_join_text_channel_id"] or 0)
        if "auto_join_pairs" in data:
            raw_pairs = data["auto_join_pairs"]
            max_limit = 10
            if self.bot_pool and hasattr(self.bot_pool, "get_active_bot_count"):
                max_limit = self.bot_pool.get_active_bot_count()
            slice_limit = max(1, min(10, max_limit))
            update_fields["auto_join_pairs"] = normalize_auto_join_pairs(raw_pairs, max_limit=slice_limit)
        if "default_speaker" in data and data["default_speaker"] in self.config.voices:
            update_fields["default_speaker"] = str(data["default_speaker"])
        if "read_username" in data:
            update_fields["read_username"] = 1 if data["read_username"] else 0
        if "announce_vc_events" in data:
            update_fields["announce_vc_events"] = 1 if data["announce_vc_events"] else 0
        if "speculative_timeout_seconds" in data:
            try:
                val = float(data["speculative_timeout_seconds"])
                update_fields["speculative_timeout_seconds"] = max(0.8, min(6.0, val))
                self.config.speculative_timeout_seconds = update_fields["speculative_timeout_seconds"]
            except (ValueError, TypeError):
                pass
        if "max_silence_seconds" in data:
            update_fields["max_silence_seconds"] = clamp_max_silence(data["max_silence_seconds"])
        if "ignore_prefixes" in data:
            update_fields["ignore_prefixes"] = data["ignore_prefixes"]
        if isinstance(data.get("skip_words"), list):
            update_fields["skip_words"] = data["skip_words"]
        if "disaster_alert_enabled" in data:
            update_fields["disaster_alert_enabled"] = 1 if data["disaster_alert_enabled"] else 0
        if "disaster_min_scale" in data:
            try:
                update_fields["disaster_min_scale"] = int(data["disaster_min_scale"])
            except (ValueError, TypeError):
                pass
        if "disaster_pref_filter" in data:
            update_fields["disaster_pref_filter"] = str(data["disaster_pref_filter"] or "")
        if "disaster_alert_weather" in data:
            update_fields["disaster_alert_weather"] = 1 if data["disaster_alert_weather"] else 0
        if "disaster_volume" in data:
            try:
                v = float(data["disaster_volume"])
                update_fields["disaster_volume"] = max(0.0, min(v, 2.0))
            except (ValueError, TypeError):
                pass
        if "error_contact_user_id" in data:
            try:
                raw_cid = str(data["error_contact_user_id"]).strip()
                update_fields["error_contact_user_id"] = int(raw_cid) if raw_cid.isdigit() else 0
            except (ValueError, TypeError):
                pass
        if "tts_translate_enabled" in data:
            update_fields["tts_translate_enabled"] = 1 if data["tts_translate_enabled"] else 0
        if "tts_translate_lang" in data:
            update_fields["tts_translate_lang"] = normalize_hayamimi_lang(data["tts_translate_lang"], default="en")
        if "local_tts_kanji_reading" in data:
            update_fields["local_tts_kanji_reading"] = 1 if data["local_tts_kanji_reading"] else 0
        if "require_vc_membership" in data:
            update_fields["require_vc_membership"] = 1 if data["require_vc_membership"] else 0
        if "voice_panning_enabled" in data:
            update_fields["voice_panning_enabled"] = 1 if data["voice_panning_enabled"] else 0

        # ロール設定は管理者のみ可能
        if "admin_role_id" in data:
            if not perms["is_admin"]:
                return web.json_response(
                    {"error": "Access denied. Only guild administrators can configure the admin role."},
                    status=403
                )
            update_fields["admin_role_id"] = int(data["admin_role_id"] or 0)

        updated = await self.db.update_guild_settings(guild.id, **update_fields)
        return web.json_response({"success": True, "settings": updated})

    async def reload_runtime_config(self) -> None:
        """動的ローカル話者・セッション鍵・DB保存クレデンシャルを失わずに config.yaml / .env を再読込"""
        reload_config(self.config)
        if self.db:
            try:
                creds = await self.db.get_all_credentials()
                bots = await self.db.get_bot_tokens()
                self.config.apply_db_credentials(creds, bots)
            except Exception as e:
                logger.warning(f"Could not reapply DB credentials during config reload: {e}")
            if hasattr(self.db, "invalidate_guild_cache"):
                self.db.invalidate_guild_cache()
            if hasattr(self.db, "invalidate_user_cache"):
                self.db.invalidate_user_cache()
        if self.tts_manager:
            if hasattr(self.tts_manager, "load_cached_voices"):
                try:
                    self.tts_manager.load_cached_voices()
                except Exception as e:
                    logger.debug(f"load_cached_voices notice on reload: {e}")
            if hasattr(self.tts_manager, "reload_cloud_credentials"):
                self.tts_manager.reload_cloud_credentials(
                    azure_key=self.config.azure_speech_key,
                    azure_region=self.config.azure_speech_region,
                    google_json=self.config.google_credentials_json,
                    google_api_key=self.config.google_api_key,
                )
            if hasattr(self.tts_manager, "reload_nodes"):
                self.tts_manager.reload_nodes()

    async def api_reload_config(self, request: web.Request) -> web.Response:
        """設定ファイル (config.yaml) および環境変数 (.env) をホットリロード"""
        await self._require_admin(request)

        try:
            await self.reload_runtime_config()

            logger.info("Configuration reloaded safely via Web API (DB credentials & local voices preserved).")
            return web.json_response({
                "success": True,
                "message": "Configuration (config.yaml and .env) reloaded successfully."
            })
        except Exception as e:
            logger.error(f"Failed to reload config: {e}")
            return web.json_response({"error": f"Failed to reload configuration: {e}"}, status=500)

    # --- システム & キャッシュ状況 API (権限制御 & TTS利用量グラフ) ---

    async def api_get_stats(self, request: web.Request) -> web.Response:
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))

        # 設定されたロール + 管理者のみ閲覧可能
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response(
                {"error": "Access denied. Only administrators and assigned roles can view system stats."},
                status=403
            )

        # 直近2秒以内のキャッシュがあれば返却（高頻度ポーリングによる負荷軽減）
        now = time.time()
        if self._cached_stats_data and (now - self._cached_stats_time) < 2.0:
            cached_resp = dict(self._cached_stats_data)
            cached_resp["permissions"] = perms
            return web.json_response(cached_resp, headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0"
            })

        # 1. 音声キャッシュ状況 (Cloud 10GB と VOICEVOX 20GB を分離取得)
        stats = self.cache_manager.get_stats()
        cloud_s = stats["cloud"]
        vv_s = stats["voicevox"]

        # 2. サーバー接続状況
        guilds_data = []
        for g in (self.bot.guilds if self.bot else []):
            vc = g.voice_client
            guilds_data.append({
                "id": str(g.id),
                "name": g.name,
                "member_count": g.member_count,
                "connected_vc": vc.channel.name if (vc and vc.is_connected() and vc.channel) else None
            })

        # 3. TTS利用状況 (Azure 50万文字/月, Google 100万文字/月, VOICEVOX)
        tts_usage = await self.db.get_monthly_tts_usage()

        data_to_cache = {
            "cache": {
                "used_bytes": cloud_s["size_bytes"],
                "used_mb": round(cloud_s["size_bytes"] / (1024 * 1024), 2),
                "used_gb": round(cloud_s["size_bytes"] / (1024 * 1024 * 1024), 3),
                "max_bytes": cloud_s["max_bytes"],
                "max_gb": round(cloud_s["max_bytes"] / (1024 * 1024 * 1024), 1),
                "target_bytes": self.config.cache_target_size_bytes,
                "file_count": cloud_s["count"]
            },
            "cache_voicevox": {
                "used_bytes": vv_s["size_bytes"],
                "used_mb": round(vv_s["size_bytes"] / (1024 * 1024), 2),
                "used_gb": round(vv_s["size_bytes"] / (1024 * 1024 * 1024), 3),
                "max_bytes": vv_s["max_bytes"],
                "max_gb": round(vv_s["max_bytes"] / (1024 * 1024 * 1024), 1),
                "target_bytes": self.config.voicevox_cache_target_size_bytes,
                "file_count": vv_s["count"]
            },
            "bot": {
                "guilds": guilds_data,
                "total_guilds": len(self.bot.guilds) if self.bot else 0
            },
            "bot_pool": self.bot_pool.get_pool_status() if self.bot_pool else [],
            "nodes": await self._worker_node_lists(),
            "tts_usage": tts_usage,
            "latest_agent_version": AGENT_VERSION
        }
        self._cached_stats_data = data_to_cache
        self._cached_stats_time = now

        resp_with_perms = dict(data_to_cache)
        resp_with_perms["permissions"] = perms
        return web.json_response(resp_with_perms, headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0"
        })

    async def api_get_system_metrics(self, request: web.Request) -> web.Response:
        """ホストおよび各コンテナのCPU/メモリメトリクス推移（30秒間隔）と並列制御ステータスを取得"""
        guild_id_param = request.query.get("guild_id")
        if guild_id_param:
            try:
                guild, perms = await self._get_guild_and_perms(request, guild_id_param)
                if not (perms["is_admin"] or perms["has_role"]):
                    return web.json_response(
                        {"error": "Access denied. Only administrators and assigned roles can view system metrics."},
                        status=403
                    )
            except Exception:
                await self._require_admin(request)
        else:
            await self._require_admin(request)

        rm = getattr(self.tts_manager, "resource_manager", None)
        if rm:
            metrics_data = rm.get_metrics_data()
        else:
            metrics_data = {
                "history": [],
                "status": {
                    "mode": "standalone",
                    "host_cpu": 0.0,
                    "active_synthesis": 0,
                    "engine_active": {},
                    "history_points": 0,
                }
            }
        try:
            metrics_data["latency"] = latency_tracker.get_summary()
        except Exception as e:
            logger.debug(f"Failed to get latency summary: {e}")
            metrics_data["latency"] = {}

        try:
            metrics_data["profiler"] = latency_profiler.get_all_stats()
        except Exception as e:
            logger.debug(f"Failed to get profiler stats: {e}")
            metrics_data["profiler"] = {}

        # Workerノード別時系列メトリクス・最新リソース
        metrics_data["workers_history"] = {
            k: list(v) for k, v in self.workers_metrics_history.items()
        }
        metrics_data["workers_current"] = self.workers_latest_resources

        return web.json_response(metrics_data)

    async def api_get_profiler_stats(self, request: web.Request) -> web.Response:
        """ローカルエンジン推論速度統計プロファイラ情報（ms/文字、最強GPU判定等）を取得"""
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({"error": "Access denied."}, status=403)
        try:
            stats = latency_profiler.get_all_stats()
            return web.json_response({
                "success": True,
                "profiler": stats
            })
        except Exception as e:
            logger.error(f"Failed to get profiler stats: {e}")
            return web.json_response({"success": False, "error": str(e)}, status=500)

    async def api_test_simulate(self, request: web.Request) -> web.Response:
        """10名30発言の連続会話シミュレーションテストを実行（Discord検知フルパイプライン、管理者のみ）"""
        await self._require_admin(request)

        try:
            body = await request.json()
        except Exception:
            body = {}

        if not self.bot:
            return web.json_response({"error": "Bot is starting up"}, status=503)
        guild_id = body.get("guild_id")
        if not guild_id and self.bot.guilds:
            guild_id = self.bot.guilds[0].id

        vc_cog = self.bot.get_cog("VCHandlerCog")
        if not vc_cog:
            return web.json_response({"error": "VCHandlerCog not loaded"}, status=500)

        guild = self.bot.get_guild(guild_id) if guild_id else None
        messages = body.get("messages", [])
        if not messages:
            return web.json_response({"error": "No messages provided"}, status=400)

        mode = body.get("mode", "streaming")
        test_queue = asyncio.Queue()
        results = []

        async def _test_player_worker():
            while True:
                item = await test_queue.get()
                if item is None:
                    test_queue.task_done()
                    break

                t_dequeued = time.time()
                try:
                    voice_cfg = self.config.voices.get(item.speaker_id)
                    spk_name = voice_cfg.name if voice_cfg else item.speaker_id

                    if mode == "streaming":
                        # 超低遅延ストリーミング・パイプライン方式 (各マシン×各エンジン推論性能に適応)
                        all_chunks = TextCleaner.split_into_chunks(
                            item.text,
                            author_prefix=item.author_prefix,
                            engine=voice_cfg.provider if voice_cfg else None,
                            speaker_id=item.speaker_id
                        )
                        if not all_chunks:
                            test_queue.task_done()
                            continue

                        chunks_meta = []
                        total_audio_dur = 0.0
                        min_buffer_remaining_ms = float('inf')

                        # 第1チャンク（名前プレフィックスまたは第1文）
                        first_chunk = all_chunks[0]
                        c0_s = time.time()
                        c0_bytes, c0_prov, c0_worker, c0_cached = await self.tts_manager.get_chunk_audio(
                            text=first_chunk.text,
                            speaker_id=item.speaker_id,
                            pitch=item.pitch,
                            speed=item.speed,
                            user_id=item.user_id
                        )
                        c0_e = time.time()
                        dur0 = len(c0_bytes) / 48000.0 if c0_bytes else 1.0
                        if c0_bytes and len(c0_bytes) > 44:
                            try:
                                with wave.open(io.BytesIO(c0_bytes), "rb") as wf:
                                    dur0 = wf.getnframes() / float(wf.getframerate())
                            except Exception:
                                pass
                        total_audio_dur += dur0

                        # 第1チャンク完了で即座に再生開始！ (TTFS計測)
                        t_play_start = time.time()
                        c0_synth_dur = round((c0_e - c0_s) * 1000, 1)
                        c0_audio_dur = round(dur0 * 1000, 1)
                        chunks_meta.append({
                            "chunk_index": 0,
                            "text": first_chunk.text if not getattr(first_chunk, "is_beep", False) else "🚫 [自主規制ピー音]",
                            "char_count": len(first_chunk.text) if not getattr(first_chunk, "is_beep", False) else 3,
                            "role": "name" if getattr(first_chunk, "is_name_prefix", False) else ("beep" if getattr(first_chunk, "is_beep", False) else "body"),
                            "provider": c0_prov,
                            "worker": c0_worker,
                            "is_cached": c0_cached,
                            "is_fallback": False,
                            "synth_ms": c0_synth_dur,
                            "synthesis_ms": c0_synth_dur,
                            "duration_ms": c0_audio_dur,
                            "t_synth_start": c0_s,
                            "t_synth_end": c0_e,
                            "buffer_remaining_ms": c0_audio_dur,
                            "buffer_headroom_ms": c0_audio_dur,
                        })

                        # 残りチャンクの並行合成
                        if len(all_chunks) > 1:
                            rem = all_chunks[1:]
                            async def _synth_c(ch):
                                ts = time.time()
                                b, p, w, c = await self.tts_manager.get_chunk_audio(
                                    text=ch.text,
                                    speaker_id=item.speaker_id,
                                    pitch=item.pitch,
                                    speed=item.speed,
                                    user_id=item.user_id
                                )
                                te = time.time()
                                return ch, b, p, w, c, ts, te

                            rem_res = await asyncio.gather(*[_synth_c(ch) for ch in rem])
                            for ch, b, p, w, c, ts, te in rem_res:
                                elapsed = time.time() - t_play_start
                                buffer_remaining_s = total_audio_dur - elapsed
                                buffer_remaining_ms = buffer_remaining_s * 1000
                                min_buffer_remaining_ms = min(min_buffer_remaining_ms, buffer_remaining_ms)
                                dur_c = 1.0
                                if b and len(b) > 44:
                                    try:
                                        with wave.open(io.BytesIO(b), "rb") as wf:
                                            dur_c = wf.getnframes() / float(wf.getframerate())
                                    except Exception:
                                        pass
                                total_audio_dur += dur_c
                                rem_synth_dur = round((te - ts) * 1000, 1)
                                rem_audio_dur = round(dur_c * 1000, 1)
                                buf_rem_rounded = round(buffer_remaining_ms, 1)
                                chunks_meta.append({
                                    "chunk_index": len(chunks_meta),
                                    "text": ch.text if not getattr(ch, "is_beep", False) else "🚫 [自主規制ピー音]",
                                    "char_count": len(ch.text) if not getattr(ch, "is_beep", False) else 3,
                                    "role": "beep" if getattr(ch, "is_beep", False) else "body",
                                    "provider": p,
                                    "worker": w,
                                    "is_cached": c,
                                    "is_fallback": False,
                                    "synth_ms": rem_synth_dur,
                                    "synthesis_ms": rem_synth_dur,
                                    "duration_ms": rem_audio_dur,
                                    "t_synth_start": ts,
                                    "t_synth_end": te,
                                    "buffer_remaining_ms": buf_rem_rounded,
                                    "buffer_headroom_ms": buf_rem_rounded,
                                })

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

                        t_recv = getattr(item, "received_at", t_dequeued)
                        turn_ttfs = max(0.0, (t_play_start - t_dequeued) * 1000.0)
                        e2e_ttfs = max(0.0, (t_play_start - t_recv) * 1000.0)
                        core_ttfs = max(0.0, (c0_e - t_dequeued) * 1000.0)
                        split_ms = getattr(all_chunks[0], "split_ms", 0.0) if all_chunks else 0.0
                        calc_headroom = round(min_buffer_remaining_ms if min_buffer_remaining_ms != float('inf') else 0.0, 1)
                        gap_lag = round(abs(min(0.0, min_buffer_remaining_ms)) if min_buffer_remaining_ms != float('inf') else 0.0, 1)

                        rec = latency_tracker.record(
                            user_name=item.user_name,
                            text=item.text,
                            speaker_name=spk_name,
                            provider=chunks_meta[0]["provider"],
                            worker_label=chunks_meta[0]["worker"],
                            t_discord_created=getattr(item, "discord_created_at", 0.0),
                            t_received=t_recv,
                            t_queued=getattr(item, "queued_at", 0.0),
                            t_dequeued=t_dequeued,
                            t_synth_start=c0_s,
                            t_synth_end=c0_e,
                            t_play_start=t_play_start,
                            is_cached=chunks_meta[0]["is_cached"],
                            is_fallback=False,
                            chunks=chunks_meta,
                            ttfs_ms=round(turn_ttfs, 1),
                            turn_ttfs_ms=round(turn_ttfs, 1),
                            e2e_ttfs_ms=round(e2e_ttfs, 1),
                            underrun_ms=0.0,
                            split_ms=round(split_ms, 1),
                            buffer_headroom_ms=calc_headroom,
                            gap_lag_ms=gap_lag,
                            masking_ratio=masking_ratio,
                            total_audio_duration_ms=round(total_audio_dur * 1000.0, 1),
                            preroll_wait_ms=0.0,
                            core_ttfs_ms=round(core_ttfs, 1),
                        )
                        results.append(asdict(rec))
                        play_wait = min(total_audio_dur, 2.0)
                        await asyncio.sleep(play_wait)

                    else:
                        # 従来のバッチ一括方式
                        if item.synth_task:
                            audio_path, t_synth_start, t_synth_end, meta = await item.synth_task
                        else:
                            t_synth_start = time.time()
                            audio_path, meta = await get_audio_with_meta(
                                self.tts_manager,
                                user_id=item.user_id,
                                speaker_id=item.speaker_id,
                                pitch=item.pitch,
                                speed=item.speed,
                                text=item.text,
                                author_prefix=item.author_prefix
                            )
                            t_synth_end = time.time()

                        duration = 1.8
                        if audio_path and os.path.exists(audio_path):
                            try:
                                with wave.open(str(audio_path), "rb") as wf:
                                    duration = wf.getnframes() / float(wf.getframerate())
                            except Exception:
                                duration = 1.8

                        t_play_start = time.time()
                        t_recv = getattr(item, "received_at", t_dequeued)
                        turn_ttfs = max(0.0, (t_play_start - t_dequeued) * 1000.0)
                        e2e_ttfs = max(0.0, (t_play_start - t_recv) * 1000.0)

                        rec = latency_tracker.record(
                            user_name=item.user_name,
                            text=item.text,
                            speaker_name=spk_name,
                            provider=meta.get("provider", "unknown"),
                            worker_label=meta.get("worker", "unknown"),
                            t_discord_created=getattr(item, "discord_created_at", 0.0),
                            t_received=t_recv,
                            t_queued=getattr(item, "queued_at", 0.0),
                            t_dequeued=t_dequeued,
                            t_synth_start=t_synth_start,
                            t_synth_end=t_synth_end,
                            t_play_start=t_play_start,
                            is_cached=meta.get("is_cached", False),
                            is_fallback=meta.get("is_fallback", False),
                            turn_ttfs_ms=round(turn_ttfs, 1),
                            e2e_ttfs_ms=round(e2e_ttfs, 1),
                            total_audio_duration_ms=round(duration * 1000.0, 1),
                        )
                        results.append(asdict(rec))
                        play_wait = min(duration, 2.0)
                        await asyncio.sleep(play_wait)

                except Exception as e:
                    logger.error(f"Error in test playback: {e}")
                finally:
                    test_queue.task_done()

        player_task = safe_create_task(_test_player_worker(), name="test_playback_worker")

        # メッセージ投入ループ (Discord検知を模倣)
        for msg in messages:
            t_now = time.time()
            t_created = t_now - 0.04  # 40ms前のDiscord Gateway配信を模倣
            t_received = t_now

            raw_text = msg.get("text", "")
            cleaned = vc_cog.text_cleaner.clean(
                raw_text=raw_text,
                guild=guild,
                dictionary_entries={},
                max_length=150
            )

            author_prefix = msg.get("author_prefix")

            item = QueueItem(
                text=cleaned,
                user_id=msg.get("user_id", 1000),
                user_name=msg.get("user_name", "User"),
                speaker_id=msg.get("speaker_id", "vv_2"),
                pitch=msg.get("pitch", "0%"),
                speed=msg.get("speed", 1.0),
                volume=0.8,
                author_prefix=author_prefix,
                discord_created_at=t_created,
                received_at=t_received,
                queued_at=time.time()
            )
            if mode != "streaming":
                item.synth_task = safe_create_task(
                    vc_cog._prefetch_audio(item),
                    name=f"test_prefetch_{item.user_id}_{int(time.time()*1000)}"
                )
            await test_queue.put(item)

            interval = msg.get("interval_seconds", 0.8)
            if interval > 0:
                await asyncio.sleep(interval)

        # 終了シグナル
        await test_queue.put(None)
        await player_task

        summary = latency_tracker.get_summary()
        return web.json_response({
            "success": True,
            "total_processed": len(results),
            "results": results,
            "latency_summary": summary
        })

    async def api_reset_latency(self, request: web.Request) -> web.Response:
        """レイテンシモニターの集計メトリクスを手動リセット (システム最高管理者のみ)"""
        await self._require_admin(request)
        clear_hist = request.query.get("clear_history", "0") in ("1", "true")
        res = latency_tracker.reset(clear_history=clear_hist)
        return web.json_response(res)

    async def api_get_latency_incidents(self, request: web.Request) -> web.Response:
        """遅延・アンダーラン等の状態悪化インシデント履歴 (他ギルド発言情報を含むためシステム最高管理者のみ)"""
        await self._require_admin(request)
        try:
            limit = int(request.query.get("limit", "50"))
        except ValueError:
            limit = 50
        exclude_queue_wait = request.query.get("include_queue_wait", "false").lower() != "true"
        incidents = []
        if self.db and hasattr(self.db, "get_latency_incidents"):
            incidents = await self.db.get_latency_incidents(limit, exclude_queue_wait=exclude_queue_wait)
        if not incidents:
            raw_incidents = latency_tracker.get_recent_incidents()
            if exclude_queue_wait:
                raw_incidents = [inc for inc in raw_incidents if inc.get("incident_types") != ["F_QUEUE_WAIT"]]
            incidents = raw_incidents[:limit]
        return web.json_response({"incidents": incidents, "count": len(incidents)})

    async def api_purge_cache(self, request: web.Request) -> web.Response:
        """システム全体のキャッシュ消去（管理者のみ）"""
        await self._require_admin(request)

        target = request.query.get("target", "all")
        count = await self.cache_manager.purge_all(target=target)
        return web.json_response({"success": True, "purged_files": count, "target": target})

    async def api_scan_cache(self, request: web.Request) -> web.Response:
        """キャッシュファイルの整合性スキャン（破損・無音ファイルの検出・自己修復: システム最高管理者のみ）"""
        await self._require_admin(request)

        result = await self.cache_manager.scan_and_cleanup_corrupted()
        return web.json_response({"success": True, "result": result})

    async def api_get_cache_stats_summary(self, request: web.Request) -> web.Response:
        """キャッシュ統計ダッシュボードサマリー集計 (D-2)"""
        user = self._require_auth(request)
        if not user:
            return web.json_response({"error": "Unauthorized"}, status=401)

        db_summary = {}
        if self.db:
            try:
                db_summary = await self.db.get_cache_stats_summary()
            except Exception as e:
                logger.warning(f"Error fetching cache stats summary from DB: {e}")

        # L1メモリキャッシュ情報
        l1_cache = getattr(self.cache_manager, "_l1_cache", None) or getattr(self.cache_manager, "l1_cache", {})
        l1_info = {
            "l1_items": len(l1_cache),
            "l1_max": getattr(self.cache_manager, "l1_max_items", 100),
            "l1_bytes": getattr(self.cache_manager, "_l1_current_bytes", getattr(self.cache_manager, "l1_current_bytes", 0)),
        }

        # クラウド・ローカルのディスク使用量
        if hasattr(self.cache_manager, "get_stats"):
            stats = self.cache_manager.get_stats()
            cloud_bytes = stats.get("cloud", {}).get("size_bytes", 0)
            local_bytes = stats.get("voicevox", {}).get("size_bytes", 0)
        else:
            cloud_dir = getattr(self.cache_manager, "cloud_dir", getattr(self.cache_manager, "cache_dir", None))
            local_dir = getattr(self.cache_manager, "local_dir", getattr(self.cache_manager, "voicevox_cache_dir", None))
            cloud_bytes = self.cache_manager.get_total_cache_size(cloud_dir) if hasattr(self.cache_manager, "get_total_cache_size") else 0
            local_bytes = self.cache_manager.get_total_cache_size(local_dir) if hasattr(self.cache_manager, "get_total_cache_size") else 0

        max_disk_bytes = getattr(self.cache_manager, "max_size_bytes", 0) + getattr(self.cache_manager, "voicevox_max_size_bytes", 0)

        return web.json_response({
            "success": True,
            "db_summary": db_summary,
            "l1_info": l1_info,
            "disk_info": {
                "cloud_bytes": cloud_bytes,
                "local_bytes": local_bytes,
                "total_disk_bytes": cloud_bytes + local_bytes,
                "max_disk_bytes": max_disk_bytes
            }
        })

    async def api_list_cache_files(self, request: web.Request) -> web.Response:
        """キャッシュファイル一覧取得（他ギルド発言テキストを含むためシステム最高管理者のみ）"""
        await self._require_admin(request)

        target = request.query.get("target", "cloud")
        search = request.query.get("search", "").strip()
        sort_by = request.query.get("sort_by", "mtime")
        sort_order = request.query.get("sort_order", "desc")
        try:
            page = int(request.query.get("page", 1))
        except ValueError:
            page = 1
        try:
            per_page = int(request.query.get("per_page", 30))
        except ValueError:
            per_page = 30

        result = await self.cache_manager.list_files(
            target=target,
            page=page,
            per_page=per_page,
            search=search,
            sort_by=sort_by,
            sort_order=sort_order
        )
        return web.json_response(result)

    async def api_get_cache_audio(self, request: web.Request) -> web.Response:
        """キャッシュされたWAV音声をインライン再生またはダウンロード用に配信 (他ギルド音声保護のためシステム最高管理者のみ)"""
        await self._require_admin(request)
        target = request.match_info.get("target", "cloud")
        filename = request.match_info.get("filename", "")
        
        clean_name = sanitize_filename(filename)
        if not clean_name or not clean_name.endswith(".wav"):
            return web.Response(text="Invalid filename", status=400)

        base_cache_dir = self.cache_manager.voicevox_cache_dir if target in ("voicevox", "local") else self.cache_manager.cache_dir
        file_path = validate_safe_path(base_cache_dir, clean_name)
        if not file_path or not file_path.exists() or not file_path.is_file():
            return web.Response(text="Cache file not found", status=404)

        download = request.query.get("download", "0") == "1"
        disposition = f'attachment; filename="{clean_name}"' if download else f'inline; filename="{clean_name}"'

        headers = {
            "Content-Type": "audio/wav",
            "Content-Disposition": disposition,
            "Cache-Control": "private, no-store"
        }
        return web.FileResponse(file_path, headers=headers)

    async def api_delete_cache_file(self, request: web.Request) -> web.Response:
        """キャッシュファイルの個別削除 (システム最高管理者のみ)"""
        await self._require_admin(request)

        target = request.match_info.get("target", "cloud")
        filename = request.match_info.get("filename", "")
        clean_name = sanitize_filename(filename)
        if not clean_name or not clean_name.endswith(".wav"):
            return web.json_response({"error": "Invalid filename"}, status=400)

        success = self.cache_manager.delete_file(target, clean_name)
        if not success:
            return web.json_response({"error": "File not found or failed to delete"}, status=400)
        return web.json_response({"success": True, "filename": clean_name, "target": target})

    async def api_delete_cache_files_batch(self, request: web.Request) -> web.Response:
        """キャッシュファイルの一括削除 (システム最高管理者のみ)"""
        await self._require_admin(request)
        data = await request.json()

        target = data.get("target", "cloud")
        filenames = data.get("filenames", [])
        if not isinstance(filenames, list) or not filenames:
            return web.json_response({"error": "No filenames specified"}, status=400)

        deleted_count = await self.cache_manager.delete_files_batch(target, filenames)
        return web.json_response({"success": True, "deleted_count": deleted_count, "target": target})

    async def api_get_models_status(self, request: web.Request) -> web.Response:
        """各種エンジン状態とCOEIROINK公認モデルの導入状況"""
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({"error": "Access denied."}, status=403)

        engines = {
            "voicevox": {"available": self.tts_manager.voicevox_client is not None, "url": self.config.voicevox_base_url},
            "sharevox": {"available": self.tts_manager.sharevox_client is not None, "url": self.config.sharevox_base_url},
            "coeiroink": {"available": self.tts_manager.coeiroink_client is not None, "url": self.config.coeiroink_base_url},
            "openjtalk": {"available": bool(getattr(self.tts_manager, "openjtalk_client", None) is not None and self.tts_manager.openjtalk_client.is_available())},
            "edge": {"available": self.tts_manager.edge_client is not None},
            "azure": {"available": bool(self.config.azure_speech_key)},
            "google": {"available": bool(self.config.google_credentials_json or os.path.exists("gcp-key.json"))}
        }

        coeiroink_status = await asyncio.to_thread(self.coeiroink_model_manager.get_status)

        voice_counts = {
            "total": len(self.config.voices),
            "azure": sum(1 for v in self.config.voices.values() if v.provider == "azure"),
            "google": sum(1 for v in self.config.voices.values() if v.provider == "google"),
            "edge": sum(1 for v in self.config.voices.values() if v.provider == "edge"),
            "voicevox": sum(1 for v in self.config.voices.values() if v.provider == "voicevox"),
            "sharevox": sum(1 for v in self.config.voices.values() if v.provider == "sharevox"),
            "coeiroink": sum(1 for v in self.config.voices.values() if v.provider == "coeiroink"),
            "openjtalk": sum(1 for v in self.config.voices.values() if v.provider == "openjtalk"),
        }

        return web.json_response({
            "engines": engines,
            "coeiroink": coeiroink_status,
            "voice_counts": voice_counts
        })

    async def api_trigger_model_update(self, request: web.Request) -> web.Response:
        """モデルのダウンロード・更新を開始 (ホストストレージ変更のためシステム最高管理者のみ)"""
        await self._require_admin(request)

        if self.coeiroink_model_manager.is_downloading:
            return web.json_response({"error": "Download is already in progress."}, status=400)

        data = await request.json() if request.can_read_body else {}
        action = data.get("action", "all")
        prefix = data.get("prefix")

        async def _run_download():
            if action == "speaker" and prefix:
                await self.coeiroink_model_manager.download_speaker(prefix)
            else:
                await self.coeiroink_model_manager.download_all()

            try:
                await self.tts_manager.initialize_coeiroink()
            except Exception as e:
                logger.error(f"Failed to re-initialize COEIROINK voices: {e}")

        safe_create_task(_run_download(), name="download_model")
        return web.json_response({"success": True, "message": "Download task started."})

    async def api_get_model_progress(self, request: web.Request) -> web.Response:
        """モデルダウンロードの進捗状況を取得"""
        guild, perms = await self._get_guild_and_perms(request, request.query.get("guild_id"))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({"error": "Access denied."}, status=403)

        return web.json_response(self.coeiroink_model_manager.progress)

    async def api_get_mycoeiroink_list(self, request: web.Request) -> web.Response:
        """MYCOEIROINK配布者リストの取得 (検索・ページネーション・導入状況判定)"""
        self._require_auth(request)
        q = request.query.get("q", "")
        try:
            page = int(request.query.get("page", 1))
        except (ValueError, TypeError):
            page = 1
        try:
            limit = int(request.query.get("limit", 30))
        except (ValueError, TypeError):
            limit = 30

        data = await self.mycoeiroink.get_list(query=q, page=page, limit=limit)

        # 現在ローカルCOEIROINKに導入済みのUUIDを抽出 (ディスク上の全 metas.json を直接走査 + config.voices)
        installed_uuids = set(self.mycoeiroink.get_installed_speaker_uuids())
        for v in self.config.voices.values():
            if getattr(v, "provider", "") == "coeiroink" and getattr(v, "voice_name", ""):
                parts = v.voice_name.split("_")
                if len(parts) >= 2:
                    u_norm = self.mycoeiroink.normalize_uuid(parts[0])
                    if u_norm:
                        installed_uuids.add(u_norm)
        data["installed_uuids"] = sorted(list(installed_uuids))

        return web.json_response(data)

    async def api_sync_mycoeiroink(self, request: web.Request) -> web.Response:
        """COEIROINK公式サイトから最新のMYCOEIROINK配布情報を一括同期 (システム最高管理者のみ)"""
        await self._require_admin(request)

        try:
            res = await self.mycoeiroink.sync_all_from_official()
            return web.json_response(res)
        except Exception as e:
            logger.error(f"Error during MYCOEIROINK sync: {e}")
            return web.json_response({"error": str(e)}, status=500)

    async def api_get_mycoeiroink_character(self, request: web.Request) -> web.Response:
        """指定UUIDのMYCOEIROINK配布キャラクター詳細（任意取得）"""
        self._require_auth(request)
        uuid = request.match_info.get("uuid", "")
        char = await self.mycoeiroink.get_speaker_by_uuid(uuid)
        if not char:
            return web.json_response({"error": "Character not found"}, status=404)

        # 導入済みかどうかも判定 (ディスク走査 + config.voices)
        installed_uuids = set(self.mycoeiroink.get_installed_speaker_uuids())
        for v in self.config.voices.values():
            if getattr(v, "provider", "") == "coeiroink" and getattr(v, "voice_name", ""):
                parts = v.voice_name.split("_")
                if len(parts) >= 2:
                    u_norm = self.mycoeiroink.normalize_uuid(parts[0])
                    if u_norm:
                        installed_uuids.add(u_norm)

        target_u = self.mycoeiroink.normalize_uuid(char.get("speaker_uuid", ""))
        char["is_installed"] = target_u in installed_uuids

        return web.json_response({"character": char})

    async def api_install_auto_mycoeiroink(self, request: web.Request) -> web.Response:
        """MYCOEIROINK 配布音声の自動導入を試行（管理者のみ）"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        speaker_uuid = data.get("speaker_uuid", "").strip()
        if not speaker_uuid:
            return web.json_response({"error": "speaker_uuid is required"}, status=400)

        res = await self.mycoeiroink.try_auto_install(speaker_uuid)
        if res.get("success"):
            # COEIROINK の初期化を再実行して config.voices に最新モデルを登録
            if hasattr(self, "tts_manager") and self.tts_manager:
                safe_create_task(self.tts_manager.initialize_coeiroink(), name="init_coeiroink_auto")
        return web.json_response(res)

    async def api_upload_mycoeiroink_zip(self, request: web.Request) -> web.Response:
        """ユーザーが手動ダウンロードしたZIPファイルをWebUI経由で安全にアップロード・配置（管理者のみ・OOM防止ストリーミング保存）"""
        await self._require_admin(request)
        tmp_zip_path: Optional[Path] = None
        try:
            reader = await request.multipart()
            field = await reader.next()
            if not field or field.name != "file":
                logger.warning("[MYCOEIROINK Upload Rejected] アップロードするZIPファイルが指定されていません。")
                return web.json_response({"error": "アップロードするZIPファイルが指定されていません。"}, status=400)

            filename = getattr(field, "filename", "unknown.zip")
            speaker_uuid_hint = request.query.get("speaker_uuid")
            logger.info(f"[MYCOEIROINK Upload] アップロード受信開始: {filename} (target_uuid: {speaker_uuid_hint or '自動判定'})")

            with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tf:
                tmp_zip_path = Path(tf.name)

            size = 0
            max_size = 2048 * 1024 * 1024  # 2GB
            with open(tmp_zip_path, "wb") as out_f:
                while True:
                    chunk = await field.read_chunk()
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_size:
                        logger.warning(f"[MYCOEIROINK Upload Rejected] ファイルサイズ上限超過 ({filename}): {size / 1024 / 1024:.1f}MB > 2048MB")
                        return web.json_response({"error": "ファイルサイズが上限 (2GB) を超過しています。"}, status=400)
                    await asyncio.to_thread(out_f.write, chunk)

            logger.info(f"[MYCOEIROINK Upload] 受信完了 ({size / 1024 / 1024:.2f} MB)。セキュリティ検証およびZIP展開を開始します...")

            res = await asyncio.to_thread(self.mycoeiroink.safe_extract_zip, tmp_zip_path, speaker_uuid_hint)
            logger.info(f"[MYCOEIROINK Upload Success] モデル展開完了: {res.get('speaker_name', '不明')} (UUID: {res.get('speaker_uuid')}, スタイル数: {len(res.get('styles', []))})")

            # COEIROINK の初期化を再実行して config.voices に最新モデルを登録
            if hasattr(self, "tts_manager") and self.tts_manager:
                safe_create_task(self.tts_manager.initialize_coeiroink(), name="init_coeiroink_zip")

            return web.json_response(res)
        except ValueError as ve:
            logger.warning(f"[MYCOEIROINK Upload Rejected] バリデーション失敗: {ve}")
            return web.json_response({"error": str(ve)}, status=400)
        except Exception as e:
            logger.error(f"[MYCOEIROINK Upload Error] 展開処理中の予期せぬ例外: {e}", exc_info=True)
            return web.json_response({"error": f"展開処理中にエラーが発生しました: {e}"}, status=500)
        finally:
            if tmp_zip_path and tmp_zip_path.exists():
                try:
                    tmp_zip_path.unlink()
                except Exception:
                    pass

    async def api_upload_mycoeiroink_chunk(self, request: web.Request) -> web.Response:
        """
        Cloudflare の 100MB 制限を突破するためのチャンク分割アップロードAPI（管理者のみ）。
        ブラウザから 20MB 単位で分割送信されたバイナリを一時保存し、最終チャンクで結合・安全展開を実行。
        """
        await self._require_admin(request)
        chunk_dir = None
        try:
            reader = await request.multipart()
            upload_id = None
            chunk_index = -1
            total_chunks = -1
            filename = "unknown.zip"
            speaker_uuid = None
            chunk_data = None

            while True:
                part = await reader.next()
                if part is None:
                    break
                name = part.name
                if name == "upload_id":
                    upload_id = (await part.text()).strip()
                elif name == "chunk_index":
                    chunk_index = int((await part.text()).strip())
                elif name == "total_chunks":
                    total_chunks = int((await part.text()).strip())
                elif name == "filename":
                    filename = (await part.text()).strip()
                elif name == "speaker_uuid":
                    speaker_uuid = (await part.text()).strip() or None
                elif name == "chunk":
                    chunk_data = await part.read()

            if not upload_id or chunk_index < 0 or total_chunks <= 0 or chunk_data is None:
                logger.warning(f"[MYCOEIROINK Chunk Upload Rejected] パラメータ不足 (id={upload_id}, index={chunk_index}, total={total_chunks})")
                return web.json_response({"error": "チャンクアップロードのパラメータが不足しています。"}, status=400)

            # パストラバーサル防止のため upload_id を検証
            if not re.match(r"^[a-zA-Z0-9_\-]+$", upload_id):
                return web.json_response({"error": "無効な upload_id です。"}, status=400)

            chunk_dir = Path("/app/cache/upload_chunks") / upload_id
            chunk_dir.mkdir(parents=True, exist_ok=True)
            chunk_file = chunk_dir / f"chunk_{chunk_index:05d}"
            chunk_file.write_bytes(chunk_data)

            logger.info(
                f"[MYCOEIROINK Chunk Upload] 受信完了: パート {chunk_index + 1}/{total_chunks} "
                f"({len(chunk_data) / 1024 / 1024:.1f} MB, file: {filename})"
            )

            # 最終チャンクか判定
            if chunk_index + 1 == total_chunks:
                logger.info(f"[MYCOEIROINK Chunk Upload] 全 {total_chunks} パート受信完了。ストリーミング結合を開始します ({filename})...")
                assembled_zip = chunk_dir / "assembled.zip"

                def _assemble_and_extract() -> Dict[str, Any]:
                    total_size = 0
                    with open(assembled_zip, "wb") as out_f:
                        for i in range(total_chunks):
                            cf = chunk_dir / f"chunk_{i:05d}"
                            if not cf.exists():
                                raise ValueError(f"チャンク欠落を検知しました (chunk_{i:05d} が見つかりません)")
                            with open(cf, "rb") as in_f:
                                while True:
                                    buf = in_f.read(1024 * 1024)
                                    if not buf:
                                        break
                                    total_size += len(buf)
                                    if total_size > 2048 * 1024 * 1024:
                                        raise ValueError(f"結合後のファイルサイズが上限 (2GB) を超過しています: {total_size / 1024 / 1024:.1f}MB")
                                    out_f.write(buf)
                            cf.unlink(missing_ok=True)
                    logger.info(f"[MYCOEIROINK Chunk Upload] 結合完了 ({total_size / 1024 / 1024:.2f} MB)。安全展開を実施します...")
                    return self.mycoeiroink.safe_extract_zip(assembled_zip, speaker_uuid_hint=speaker_uuid)

                try:
                    res = await asyncio.to_thread(_assemble_and_extract)
                finally:
                    shutil.rmtree(chunk_dir, ignore_errors=True)
                    chunk_dir = None

                logger.info(
                    f"[MYCOEIROINK Upload Success] モデル展開完了: {res.get('speaker_name', '不明')} "
                    f"(UUID: {res.get('speaker_uuid')}, スタイル数: {len(res.get('styles', []))})"
                )

                # COEIROINK 再初期化タスク
                if hasattr(self, "tts_manager") and self.tts_manager:
                    safe_create_task(self.tts_manager.initialize_coeiroink(), name="init_coeiroink_chunk")

                return web.json_response(res)

            return web.json_response({
                "success": True,
                "chunk_index": chunk_index,
                "total_chunks": total_chunks,
                "status": "chunk_received"
            })
        except ValueError as ve:
            logger.warning(f"[MYCOEIROINK Chunk Upload Rejected] バリデーション失敗: {ve}")
            if chunk_dir and chunk_dir.exists():
                shutil.rmtree(chunk_dir, ignore_errors=True)
            return web.json_response({"error": str(ve)}, status=400)
        except Exception as e:
            logger.error(f"[MYCOEIROINK Chunk Upload Error] チャンク処理例外: {e}", exc_info=True)
            if chunk_dir and chunk_dir.exists():
                shutil.rmtree(chunk_dir, ignore_errors=True)
            return web.json_response({"error": f"アップロード処理中にエラーが発生しました: {e}"}, status=500)

    async def api_trigger_disaster_test(self, request: web.Request) -> web.Response:
        """防災速報のテスト発信"""
        self._require_auth(request)
        try:
            data = await request.json()
        except Exception:
            data = {}

        guild_id_str = data.get("guild_id") or request.query.get("guild_id")
        guild, perms = await self._get_guild_and_perms(request, guild_id_str)
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({"error": "Access denied."}, status=403)

        alert_type = data.get("type", "earthquake")
        if not self.disaster_service:
            return web.json_response({"error": "防災サービスが初期化されていません。"}, status=503)

        sent_count = await self.disaster_service.trigger_test_alert(guild.id, alert_type=alert_type)
        return web.json_response({
            "status": "ok",
            "message": f"防災速報テスト（{alert_type}）を発信しました。送信先VC数: {sent_count}",
            "sent_count": sent_count
        })

    async def api_update_disaster_config(self, request: web.Request) -> web.Response:
        """ギルドの防災速報設定の更新"""
        self._require_auth(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        guild_id = data.get("guild_id")
        if not guild_id:
            return web.json_response({"error": "guild_id is required"}, status=400)

        guild, perms = await self._get_guild_and_perms(request, str(guild_id))
        if not (perms["is_admin"] or perms["has_role"]):
            return web.json_response({"error": "Access denied."}, status=403)

        updates = {}
        if "disaster_alert_enabled" in data:
            updates["disaster_alert_enabled"] = bool(data["disaster_alert_enabled"])
        if "disaster_min_scale" in data:
            try:
                updates["disaster_min_scale"] = int(data["disaster_min_scale"])
            except ValueError:
                pass
        if "disaster_pref_filter" in data:
            updates["disaster_pref_filter"] = str(data["disaster_pref_filter"] or "")
        if "disaster_alert_weather" in data:
            updates["disaster_alert_weather"] = bool(data["disaster_alert_weather"])
        if "disaster_volume" in data:
            try:
                updates["disaster_volume"] = max(0.0, min(float(data["disaster_volume"]), 2.0))
            except (ValueError, TypeError):
                pass

        if updates:
            await self.db.update_guild_settings(int(guild_id), **updates)

        updated_settings = await self.db.get_guild_settings(int(guild_id))
        return web.json_response({
            "status": "ok",
            "settings": {
                "disaster_alert_enabled": bool(updated_settings.get("disaster_alert_enabled", 1)),
                "disaster_min_scale": updated_settings.get("disaster_min_scale", 30),
                "disaster_pref_filter": updated_settings.get("disaster_pref_filter", ""),
                "disaster_alert_weather": bool(updated_settings.get("disaster_alert_weather", 1)),
                "disaster_volume": float(updated_settings.get("disaster_volume", 1.0) if updated_settings.get("disaster_volume") is not None else 1.0),
            }
        })


    async def api_get_logs(self, request: web.Request) -> web.Response:
        """システム全体のログ取得（管理者のみ）"""
        await self._require_admin(request)

        log_type = request.query.get("type", "bot")
        if log_type == "web":
            log_path = Path(self.config.web_log_file)
        elif log_type == "engine":
            log_path = Path(getattr(self.config, "engine_log_file", "/app/logs/engine.log"))
        else:
            log_path = Path(self.config.log_file)
        lines = []
        if log_path.exists():
            try:
                with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                    all_lines = f.readlines()
                    lines = all_lines[-50:]  # 最新50行
            except Exception as e:
                lines = [f"Error reading logs: {e}"]
        else:
            lines = [f"ログファイル ({log_path.name}) はまだ作成されていません。"]
        return web.json_response({"logs": lines, "type": log_type})

    async def api_get_character_terms(self, request: web.Request) -> web.Response:
        """
        全音声キャラクターの推奨クレジット表記および個別利用規約リンク一覧を取得。
        静的ベースリストに加え、ローカルに導入されたMYCOEIROINKモデルを自動走査・統合して返却。
        """
        # 利用規約情報は公開情報のため未認証でもアクセス可能

        base_terms: List[Dict[str, str]] = [
            # --- VOICEVOX ---
            {"name": "四国めたん (VOICEVOX)", "credit": "VOICEVOX:四国めたん", "creator": "SSS合同会社", "url": "https://zunko.jp/guideline.html"},
            {"name": "ずんだもん (VOICEVOX)", "credit": "VOICEVOX:ずんだもん", "creator": "SSS合同会社", "url": "https://zunko.jp/guideline.html"},
            {"name": "春日部つむぎ (VOICEVOX)", "credit": "VOICEVOX:春日部つむぎ", "creator": "春日部つむぎ公式", "url": "https://tsumugi-official.studio.site/rule"},
            {"name": "雨晴はう (VOICEVOX)", "credit": "VOICEVOX:雨晴はう", "creator": "雨晴はう公式", "url": "https://ameharehau.wixsite.com/website/guideline"},
            {"name": "波音リツ (VOICEVOX)", "credit": "VOICEVOX:波音リツ", "creator": "Canon", "url": "http://canon-voice.sakura.ne.jp/kiyaku.html"},
            {"name": "玄野武宏 (VOICEVOX)", "credit": "VOICEVOX:玄野武宏", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "白上虎太郎 (VOICEVOX)", "credit": "VOICEVOX:白上虎太郎", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "青山龍星 (VOICEVOX)", "credit": "VOICEVOX:青山龍星", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "冥鳴ひまり (VOICEVOX)", "credit": "VOICEVOX:冥鳴ひまり", "creator": "冥鳴ひまり公式", "url": "https://meimeihimari.wixsite.com/himari"},
            {"name": "九州そら (VOICEVOX)", "credit": "VOICEVOX:九州そら", "creator": "SSS合同会社", "url": "https://zunko.jp/guideline.html"},
            {"name": "もち子さん (VOICEVOX)", "credit": "VOICEVOX:もち子さん", "creator": "明日葉友恵", "url": "https://vturing.fanbox.cc/posts/2622748"},
            {"name": "剣崎雌雄 (VOICEVOX)", "credit": "VOICEVOX:剣崎雌雄", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "WhiteCUL (VOICEVOX)", "credit": "VOICEVOX:WhiteCUL", "creator": "CUL PROJECT", "url": "https://www.jcm-cul.jp/whitecul/"},
            {"name": "後鬼 (VOICEVOX)", "credit": "VOICEVOX:後鬼", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "No.7 (VOICEVOX)", "credit": "VOICEVOX:No.7", "creator": "SEVEN", "url": "https://suzushiro-no7.tumblr.com/terms"},
            {"name": "ちび式じい (VOICEVOX)", "credit": "VOICEVOX:ちび式じい", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "櫻歌ミコ (VOICEVOX)", "credit": "VOICEVOX:櫻歌ミコ", "creator": "櫻歌ミコ公式", "url": "https://miko35.info/terms/"},
            {"name": "小夜/SAYO (VOICEVOX)", "credit": "VOICEVOX:小夜/SAYO", "creator": "小夜公式", "url": "https://315sayo.fanbox.cc/posts/3424103"},
            {"name": "ナースロボ＿タイプＴ (VOICEVOX)", "credit": "VOICEVOX:ナースロボ＿タイプＴ", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "†聖騎士 紅桜† (VOICEVOX)", "credit": "VOICEVOX:†聖騎士 紅桜†", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "雀松朱司 (VOICEVOX)", "credit": "VOICEVOX:雀松朱司", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "麒ヶ島宗麟 (VOICEVOX)", "credit": "VOICEVOX:麒ヶ島宗麟", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "春歌ナナ (VOICEVOX)", "credit": "VOICEVOX:春歌ナナ", "creator": "ななひら", "url": "http://haruka-nana.sakura.ne.jp/"},
            {"name": "猫使アル (VOICEVOX)", "credit": "VOICEVOX:猫使アル", "creator": "猫使公式", "url": "https://necousa-official.jimdofree.com/"},
            {"name": "猫使ビィ (VOICEVOX)", "credit": "VOICEVOX:猫使ビィ", "creator": "猫使公式", "url": "https://necousa-official.jimdofree.com/"},
            {"name": "中国うさぎ (VOICEVOX)", "credit": "VOICEVOX:中国うさぎ", "creator": "SSS合同会社", "url": "https://zunko.jp/guideline.html"},
            {"name": "栗田まろん (VOICEVOX)", "credit": "VOICEVOX:栗田まろん", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "あいえるたん (VOICEVOX)", "credit": "VOICEVOX:あいえるたん", "creator": "株式会社インフィニットループ", "url": "https://www.infiniteloop.co.jp/special/iltan/"},
            {"name": "満別花丸 (VOICEVOX)", "credit": "VOICEVOX:満別花丸", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},
            {"name": "琴詠ニア (VOICEVOX)", "credit": "VOICEVOX:琴詠ニア", "creator": "VIRVOX PROJECT", "url": "https://virvoxproject.wixsite.com/official/terms"},

            # --- SHAREVOX ---
            {"name": "小春音アミ (SHAREVOX)", "credit": "SHAREVOX:小春音アミ", "creator": "小春音アミ公式", "url": "https://sharevox.app/characters/ami"},
            {"name": "つくよみちゃん (SHAREVOX)", "credit": "SHAREVOX:つくよみちゃん", "creator": "夢前黎", "url": "https://tyc.rei-yumesaki.net/material/rules/"},
            {"name": "らごぱすブラック (SHAREVOX)", "credit": "SHAREVOX:らごぱすブラック", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},
            {"name": "らごぱすホワイト (SHAREVOX)", "credit": "SHAREVOX:らごぱすホワイト", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},
            {"name": "白痴ー/黒聡鵜月 (SHAREVOX)", "credit": "SHAREVOX:白痴ー/黒聡鵜月", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},
            {"name": "Yくん/開発者 (SHAREVOX)", "credit": "SHAREVOX:Yくん/開発者", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},
            {"name": "風花ゆき (SHAREVOX)", "credit": "SHAREVOX:風花ゆき", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},
            {"name": "安倍広葉 (SHAREVOX)", "credit": "SHAREVOX:安倍広葉", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},
            {"name": "鈴乃 (SHAREVOX)", "credit": "SHAREVOX:鈴乃", "creator": "SHAREVOX Project", "url": "https://sharevox.app/terms"},

            # --- COEIROINK 公式 ---
            {"name": "つくよみちゃん (COEIROINK)", "credit": "COEIROINK:つくよみちゃん", "creator": "夢前黎", "url": "https://tyc.rei-yumesaki.net/material/rules/"},
            {"name": "MANA (COEIROINK)", "credit": "COEIROINK:MANA", "creator": "鹿仲茉菜", "url": "https://coeiroink.com/character/official/mana"},
            {"name": "KANA (COEIROINK)", "credit": "COEIROINK:KANA", "creator": "眞中佳奈", "url": "https://coeiroink.com/character/official/kana"},
            {"name": "おふとんP (COEIROINK)", "credit": "COEIROINK:おふとんP", "creator": "おふとんP", "url": "https://coeiroink.com/character/official/ofuton-p"},
            {"name": "アメノちゃん (COEIROINK)", "credit": "COEIROINK:アメノちゃん", "creator": "アメノちゃん公式", "url": "https://coeiroink.com/character/official/ameno"},
            {"name": "ディアちゃん (COEIROINK)", "credit": "COEIROINK:ディアちゃん", "creator": "ディアちゃん公式", "url": "https://coeiroink.com/character/official/dia"},
            {"name": "アルマちゃん (COEIROINK)", "credit": "COEIROINK:アルマちゃん", "creator": "アルマちゃん公式", "url": "https://coeiroink.com/character/official/arma"},
            {"name": "リリンちゃん (COEIROINK)", "credit": "COEIROINK:リリンちゃん", "creator": "リリンちゃん公式", "url": "https://coeiroink.com/character/official/lilin"},
            {"name": "クロワちゃん (COEIROINK)", "credit": "COEIROINK:クロワちゃん", "creator": "クロワちゃん公式", "url": "https://coeiroink.com/character/official/croix"},
            {"name": "アンジーさん (COEIROINK)", "credit": "COEIROINK:アンジーさん", "creator": "アンジーさん公式", "url": "https://coeiroink.com/character/official/andzie"},
            {"name": "AI声優-朱花 (COEIROINK)", "credit": "COEIROINK:AI声優-朱花", "creator": "AI声優公式", "url": "https://coeiroink.com/character/official/ayaka"},
            {"name": "AI声優-青葉 (COEIROINK)", "credit": "COEIROINK:AI声優-青葉", "creator": "AI声優公式", "url": "https://coeiroink.com/character/official/aoba"},
            {"name": "AI声優-銀芽 (COEIROINK)", "credit": "COEIROINK:AI声優-銀芽", "creator": "AI声優公式", "url": "https://coeiroink.com/character/official/ginga"},
            {"name": "AI声優-金苗 (COEIROINK)", "credit": "COEIROINK:AI声優-金苗", "creator": "AI声優公式", "url": "https://coeiroink.com/character/official/kanae"},

            # --- OpenJTalk ---
            {"name": "メイ (OpenJTalk)", "credit": "Open JTalk:メイ", "creator": "名古屋工業大学 MMDAgent", "url": "https://www.mmdagent.jp/"},
            {"name": "たくみ (OpenJTalk)", "credit": "Open JTalk:たくみ", "creator": "名古屋工業大学 MMDAgent", "url": "https://www.mmdagent.jp/"},
            {"name": "名工大 男声 (OpenJTalk)", "credit": "Open JTalk:nitech_jp_atr503_m001", "creator": "名古屋工業大学 / ATR", "url": "http://open-jtalk.sourceforge.net/"},
            {"name": "ゆっくり風 (OpenJTalk)", "credit": "Open JTalk (機械調)", "creator": "名古屋工業大学 MMDAgent", "url": "http://open-jtalk.sourceforge.net/"}
        ]

        existing_names = {t["name"].split(" (")[0] for t in base_terms}

        # MYCOEIROINK キャッシュデータ（公式配布リスト）のインデックス
        items_by_uuid: Dict[str, Any] = {}
        if hasattr(self.mycoeiroink, "_cache_data") and self.mycoeiroink._cache_data:
            for it in self.mycoeiroink._cache_data.get("items", []):
                u = self.mycoeiroink.normalize_uuid(it.get("speaker_uuid", ""))
                if u:
                    items_by_uuid[u] = it

        # ローカル導入済みモデルフォルダの走査
        installed_mycoe_terms: List[Dict[str, str]] = []
        if self.mycoeiroink.model_dir.exists():
            for entry in self.mycoeiroink.model_dir.iterdir():
                if entry.is_dir():
                    mf = entry / "metas.json"
                    if mf.exists():
                        try:
                            with open(mf, "r", encoding="utf-8") as f:
                                meta = json.load(f)
                                name = meta.get("speakerName", "").strip()
                                uuid = self.mycoeiroink.normalize_uuid(str(meta.get("speakerUuid", "")).strip())
                                if not name or name in existing_names:
                                    continue

                                matched = items_by_uuid.get(uuid)
                                creator = "MYCOEIROINK配布ライブラリ"
                                url = "https://coeiroink.com/my-coeiroink"
                                if matched:
                                    if matched.get("url"):
                                        url = matched["url"]
                                        try:
                                            parsed = urllib.parse.urlparse(url)
                                            if "booth.pm" in parsed.netloc:
                                                creator = f"BOOTH ({parsed.netloc.split('.')[0]})"
                                        except Exception:
                                            pass

                                existing_names.add(name)
                                installed_mycoe_terms.append({
                                    "name": f"{name} (MYCOEIROINK)",
                                    "credit": f"COEIROINK:{name}",
                                    "creator": creator,
                                    "url": url
                                })
                        except Exception as e:
                            logger.debug(f"Failed to parse metas.json in {entry}: {e}")

        # 名前順でソートして結合
        all_terms = base_terms + sorted(installed_mycoe_terms, key=lambda x: x["name"])
        return web.json_response({"terms": all_terms})

    # --- 管理者向け メンバー個人音声設定 API ---

    async def api_get_avatar(self, request: web.Request) -> web.Response:
        """
        ユーザーのAVIFアバター画像をローカルキャッシュから配信。
        未キャッシュの場合は 404 を返し、フロントエンド側でCSSフォールバックする。
        """
        uid_str = request.match_info.get("user_id", "")
        try:
            uid = int(uid_str)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid user ID")

        if not has_avatar(uid):
            raise web.HTTPNotFound(text="Avatar not cached")

        path = get_avatar_path(uid)
        try:
            with open(path, "rb") as f:
                data = f.read()
            return web.Response(
                body=data,
                content_type="image/avif",
                headers={
                    "Cache-Control": "public, max-age=86400",
                }
            )
        except Exception as e:
            logger.error(f"Failed to read avatar file {path}: {e}")
            raise web.HTTPInternalServerError()

    async def api_admin_get_guild_users(self, request: web.Request) -> web.Response:
        """
        管理者専用: 該当サーバーで個人音声設定が保存されているユーザー一覧を取得。
        """
        guild_id_str = request.query.get("guild_id")
        guild, perms = await self._get_guild_and_perms(request, guild_id_str)
        if not (perms["is_admin"] or perms["has_role"]):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Access denied. Only administrators and assigned roles can access this page."}),
                content_type="application/json"
            )

        settings_list = await self.db.get_all_guild_user_settings_for_guild(guild.id)
        cached_members = await self.db.get_all_guild_member_caches_for_guild(guild.id)

        custom_names = {
            make_clone_speaker_id(int(v["id"])): f"{v['name']} (カスタム)" for v in await self.db.list_custom_voices(guild.id)
        }

        # 外部API (Discord REST/Gateway) 通信を一切行わず、ローカルメモリキャッシュおよびDBキャッシュから即座に解決
        # これによりGatewayチャンクリクエスト・429レートリミットを100%根絶しつつ、最新情報とAVIFアバターを提供
        def resolve_user_info(st: Dict[str, Any]) -> Dict[str, Any]:
            uid = st["user_id"]
            member = guild.get_member(uid)
            cached = cached_members.get(uid)

            username = f"ユーザー ({uid})"
            display_name = f"ユーザー ({uid})"
            is_in_guild = False

            if member:
                # 直近アクティブ（Botメモリ上に実在）
                display_name = member.display_name
                username = member.name
                is_in_guild = True
            elif cached:
                # 当該サーバーのDBキャッシュから復元（在室フラグ、サーバーニックネーム）
                display_name = cached.get("display_name") or cached.get("username") or f"ユーザー ({uid})"
                username = cached.get("username") or f"ユーザー ({uid})"
                is_in_guild = cached.get("is_in_guild", False)
            else:
                user = self.bot.get_user(uid) if self.bot else None
                if user:
                    display_name = getattr(user, "global_name", None) or user.name
                    username = user.name

            speaker_id = st.get("speaker_id", "")
            voice_info = self.config.voices.get(speaker_id)
            speaker_name = getattr(voice_info, "name", speaker_id) if voice_info else custom_names.get(speaker_id, speaker_id)
            if is_clone_owner(speaker_id, uid):
                speaker_name = "マイボイス"
            elif is_clone_speaker_id(speaker_id) and speaker_id not in custom_names:
                owner = guild.get_member(parse_clone_owner_id(speaker_id) or 0)
                speaker_name = f"{owner.display_name}さんの声 (共有)" if owner else "共有マイボイス"
            provider = getattr(voice_info, "provider", "UNKNOWN").upper() if voice_info else "UNKNOWN"

            avatar_url = f"/api/avatar/{uid}" if has_avatar(uid) else ""

            return {
                "user_id": str(uid),
                "username": username,
                "display_name": display_name,
                "avatar_url": avatar_url,
                "is_in_guild": is_in_guild,
                "voice": {
                    "speaker_id": speaker_id,
                    "speaker_name": speaker_name,
                    "provider": provider,
                    "pitch": st.get("pitch", "0%"),
                    "speed": st.get("speed", 1.0),
                    "volume": st.get("volume", 0.8),
                    "strip_name_brackets": st.get("strip_name_brackets", True),
                    "updated_at": str(st.get("updated_at", ""))
                }
            }

        users_data = [resolve_user_info(st) for st in settings_list]
        return web.json_response({
            "guild_id": str(guild.id),
            "guild_name": guild.name,
            "users": users_data,
            "count": len(users_data)
        })

    async def api_admin_update_guild_user(self, request: web.Request) -> web.Response:
        """
        管理者専用: 指定ユーザーのサーバー別個人設定を更新。
        """
        guild_id_str = request.query.get("guild_id")
        guild, perms = await self._get_guild_and_perms(request, guild_id_str)
        if not (perms["is_admin"] or perms["has_role"]):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Access denied. Only administrators and assigned roles can update user settings."}),
                content_type="application/json"
            )

        user_id_str = request.match_info.get("user_id")
        try:
            target_user_id = int(user_id_str)
        except (ValueError, TypeError):
            return web.json_response({"error": "Invalid user_id"}, status=400)

        data = await request.json()
        speaker_id = data.get("speaker_id")
        pitch = data.get("pitch")
        speed = data.get("speed")
        volume = data.get("volume")
        strip_name_brackets = data.get("strip_name_brackets")

        if not speaker_id:
            return web.json_response({"error": "Invalid speaker_id"}, status=400)

        if is_clone_speaker_id(speaker_id):
            return web.json_response(
                {"error": "Forbidden: voice clone speaker is strictly self-only"},
                status=403,
            )
        if speaker_id not in self.config.voices:
            return web.json_response({"error": "Invalid speaker_id"}, status=400)

        try:
            speed_val = float(speed) if speed is not None else 1.0
            if not (0.5 <= speed_val <= 2.0):
                return web.json_response({"error": "Speed must be between 0.5 and 2.0"}, status=400)
        except ValueError:
            return web.json_response({"error": "Invalid speed format"}, status=400)

        volume_val: Optional[float] = None
        if volume is not None:
            try:
                v = float(volume)
                if v > 2.0:
                    v = v / 100.0
                volume_val = max(0.0, min(v, 2.0))
            except (ValueError, TypeError):
                volume_val = 0.8

        strip_brackets_val = bool(strip_name_brackets) if strip_name_brackets is not None else None

        updated = await self.db.update_user_settings(
            user_id=target_user_id,
            speaker_id=speaker_id,
            pitch=str(pitch) if pitch is not None else "0%",
            speed=speed_val,
            volume=volume_val,
            strip_name_brackets=strip_brackets_val,
            guild_id=guild.id
        )

        logger.info(f"Admin updated voice settings for user {target_user_id} in guild {guild.id}: {updated}")
        self._trigger_member_name_precache(target_user_id, guild_id=guild.id, warmup_model=True)
        return web.json_response({
            "success": True,
            "user_id": str(target_user_id),
            "voice": updated
        })

    async def api_admin_delete_guild_user(self, request: web.Request) -> web.Response:
        """
        管理者専用: 指定ユーザーのサーバー別個人設定をリセット（削除）。
        """
        guild_id_str = request.query.get("guild_id")
        guild, perms = await self._get_guild_and_perms(request, guild_id_str)
        if not (perms["is_admin"] or perms["has_role"]):
            raise web.HTTPForbidden(
                text=json.dumps({"error": "Access denied. Only administrators and assigned roles can reset user settings."}),
                content_type="application/json"
            )

        user_id_str = request.match_info.get("user_id")
        try:
            target_user_id = int(user_id_str)
        except (ValueError, TypeError):
            return web.json_response({"error": "Invalid user_id"}, status=400)

        deleted = await self.db.delete_guild_user_settings(guild.id, target_user_id)
        logger.info(f"Admin reset voice settings for user {target_user_id} in guild {guild.id} (deleted={deleted})")
        return web.json_response({
            "success": True,
            "user_id": str(target_user_id),
            "deleted": deleted,
            "message": "User settings reset to default"
        })

    @staticmethod
    def _extract_worker_token(request: web.Request) -> str:
        """Bearer / X-Worker-Token / クエリ token の順にワーカートークンを取り出す"""
        auth_header = request.headers.get("Authorization", "")
        bearer_token = auth_header[7:].strip() if auth_header.startswith("Bearer ") else ""
        return bearer_token or request.headers.get("X-Worker-Token") or request.query.get("token") or ""

    def _verify_worker_auth(self, request: web.Request) -> bool:
        """
        Worker 認証検証:
        1. WORKER_SHARED_SECRET 設定時は Bearer / X-Worker-Token / クエリトークンを最優先で照合 (WAN/インターネット経由でも正当なWorkerとして許可)
        2. トークンが有効であれば、WAN/LANにかかわらず承認
        3. トークン未設定、またはリクエストに含まれない場合のみ、ローカルプライベートIPからの直接通信を許可
        """
        secret = getattr(self.config, "worker_shared_secret", "").strip()
        token = self._extract_worker_token(request)
        if secret and token:
            if hmac.compare_digest(token, secret):
                return True
            # トークン入れ替えの猶予: 旧トークンは LAN 内からの接続に限り受け付ける (WAN 経由は新トークンのみ)
            previous = getattr(self.config, "worker_shared_secret_previous", "").strip()
            if previous and hmac.compare_digest(token, previous) and not self._is_wan_request(request):
                peername = request.transport.get_extra_info('peername') if request.transport else None
                client_ip = peername[0] if peername else (request.remote or "")
                now = time.time()
                if now - self._previous_secret_warned.get(client_ip, 0.0) > 3600.0:
                    self._previous_secret_warned[client_ip] = now
                    logger.warning(f"🔑 [Security] Worker at {client_ip} is still using the PREVIOUS shared secret (accepted on LAN during rotation grace). Please update it.")
                return True
            return False

        # トークンなし、または未一致の場合: WAN経由は拒否
        if self._is_wan_request(request):
            return False

        # ローカルプライベートIP / VPN (RFC1918, Loopback, ULA, CGNAT/Tailscale 100.64.0.0/10) は互換性のために許可
        peername = request.transport.get_extra_info('peername') if request.transport else None
        client_ip = peername[0] if peername else (request.remote or "")
        if is_private_or_local_ip(client_ip):
            return True

        return False

    async def _verify_worker_direct_reachability(
        self,
        candidate_ip: str,
        agent_port: int,
        expected_node_id: str,
        is_wan: bool = False,
        timeout: float = 1.5,
        force_refresh: bool = False
    ) -> bool:
        """
        Active Handshake による Worker 直接到達性およびノード同一性の検証 (項目⑱):
        - 同一サブネット (例: 192.168.1.x) を名乗っていても、物理的に異なる拠点や
          ファイアウォール・VLAN分離により Master から直接 HTTP 到達できないケース、
          あるいは Master 側のローカル LAN にたまたま同じ IP の別マシンが存在するケースを厳密に判別する。
        - Master から http://{candidate_ip}:{agent_port}/health へ照会し、
          HTTP 200 かつ node_id が一致した場合のみ直接 HTTP ルーティングを許可する。
        """
        if not candidate_ip or not expected_node_id:
            return False
        ip_clean = str(candidate_ip).strip()
        if ip_clean in ("127.0.0.1", "::1", "localhost"):
            return not is_wan

        safe_ip = sanitize_worker_ip(ip_clean)
        if not safe_ip:
            return False

        safe_port = int(agent_port or 50030)
        if not (1 <= safe_port <= 65535):
            return False

        cache_key = (safe_ip, safe_port, str(expected_node_id).strip())
        now = time.time()
        if not force_refresh and cache_key in self._worker_reachability_cache:
            ts, cached_ok = self._worker_reachability_cache[cache_key]
            ttl = 60.0 if cached_ok else 25.0
            if now - ts < ttl:
                return cached_ok

        health_url = f"http://{safe_ip}:{safe_port}/health"
        reachable = False
        transient_failure = False  # 通信例外 (タイムアウト等) による失敗のみヒステリシス対象 (node_id 不一致は即時判定)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout, connect=timeout)) as session:
                async with session.get(health_url) as resp:
                    if resp.status == 200:
                        h_data = await resp.json()
                        if isinstance(h_data, dict):
                            resp_node_id = str(h_data.get("node_id") or "").strip()
                            if resp_node_id:
                                # node_id が返却された場合は expected_node_id との完全一致を必須とする (別拠点の同IP誤爆防止)
                                reachable = (resp_node_id == str(expected_node_id).strip())
                                if not reachable:
                                    logger.warning(
                                        f"⚠️ [ActiveHandshake] IP {ip_clean}:{safe_port} responded with node_id='{resp_node_id}', "
                                        f"which does NOT match expected '{expected_node_id}' (subnet collision across sites). "
                                        f"Disabling direct HTTP and requiring WS tunnel."
                                    )
                            else:
                                # 旧バージョンの Agent (node_id 未返却) の場合、WAN経由でなければ status=='ok' で許可
                                reachable = (not is_wan) and (h_data.get("status") == "ok" or "agent_version" in h_data)
        except Exception as e:
            logger.debug(f"[ActiveHandshake] Worker {expected_node_id} at {health_url} is not directly reachable: {e}")
            reachable = False
            transient_failure = True

        if reachable:
            if self._worker_reachability_fail_streak.pop(cache_key, 0) >= self.REACHABILITY_FAIL_THRESHOLD:
                logger.info(f"✨ [ActiveHandshake] Worker {expected_node_id} ({ip_clean}:{safe_port}) への直接到達が回復しました。")
        else:
            streak = self._worker_reachability_fail_streak.get(cache_key, 0) + 1
            self._worker_reachability_fail_streak[cache_key] = streak
            prev = self._worker_reachability_cache.get(cache_key)
            if transient_failure and prev and prev[1] and streak < self.REACHABILITY_FAIL_THRESHOLD:
                # 直前まで到達可能だったノードの単発失敗は一過性とみなし、到達可能の判定を維持する。
                # キャッシュは更新しない (期限切れのため次回ハートビートで再プローブされる)
                logger.info(
                    f"⏳ [ActiveHandshake] Worker {expected_node_id} ({ip_clean}:{safe_port}) の到達確認に失敗 "
                    f"({streak}/{self.REACHABILITY_FAIL_THRESHOLD})。一過性とみなし直接 HTTP を維持します。"
                )
                return True
            if streak == self.REACHABILITY_FAIL_THRESHOLD:
                logger.warning(
                    f"⚠️ [ActiveHandshake] Worker {expected_node_id} ({ip_clean}:{safe_port}) へ "
                    f"{streak} 回連続で直接到達できません。WS トンネル経由へ切り替えます。"
                )

        self._worker_reachability_cache[cache_key] = (now, reachable)
        return reachable

    def _retire_redundant_ws_tunnel_node(self, node_id: str) -> bool:
        """直接 HTTP 到達可能なクラスタ Worker の WS トンネルノードをプールから外す (ボランティアノードは対象外)"""
        ws_node = self.tts_manager.ws_worker_nodes.get(node_id) if self.tts_manager else None
        if ws_node is None or getattr(ws_node, "is_volunteer", True):
            return False
        logger.info(
            f"🔁 [WorkerWS] Worker '{node_id}' は直接 HTTP 到達可能なため、冗長な WS トンネルノードをプールから退役させます。"
        )
        self.tts_manager.unregister_ws_worker_node(node_id)
        return True

    @staticmethod
    def _agent_needs_update(agent_version: str, data: Dict[str, Any]) -> bool:
        """Agent 段階の更新要否: 新しい Agent がある、または Agent が旧 Python ランタイムで動作中 (コンテナ再作成待ち)。
        Agent 側は再作成に失敗すると一定時間 python_upgrade_pending を下げるため、再作成できないノードへ許可が出続けることはない"""
        if agent_version and _version_is_newer(AGENT_VERSION, agent_version):
            return True
        return bool(data.get("python_upgrade_pending"))

    @staticmethod
    def _resolve_piggyback_host(node_id: Any, peer_ip: str, pool_map: Dict[str, Any]) -> str:
        """ピギーバック更新でノードを識別するホスト。

        ノードプールに登録されたホスト (Worker の LAN IP) を優先する。ドレイン判定 (node._host in DRAINING_HOSTS) も
        このホストで行うため一致させる必要がある。接続元 IP は Cloudflare Tunnel / リバースプロキシ経由だとプロキシの
        IP になり、Agent 再起動で LAN 直結 ↔ トンネル経由が切り替わると同じノードを別ホストと誤認して段階更新が途切れる。
        """
        loopback = ("127.0.0.1", "localhost", "::1")
        for p in pool_map.values():
            for n in getattr(p, "nodes", []):
                host = getattr(n, "_host", "")
                if host and host not in loopback and str(getattr(n, "id", "")).startswith(f"{node_id}_"):
                    return host
        return peer_ip or ""

    def _is_agent_only_update_stage(self, agent_version: str, need_agent: bool, need_full: bool) -> bool:
        """段階更新の判定: 構成再適用を安全に行えない旧 Agent には、まず Agent のみを更新させる"""
        return bool(
            need_agent and need_full and agent_version
            and _version_is_newer(self.FULL_RECONFIG_MIN_AGENT_VERSION, agent_version)
        )

    def _should_grant_full_stage(self, need_agent: bool, need_full: bool) -> bool:
        """Agent のみの段階が完了し構成再適用が残っていれば、続けて構成再適用を許可する (段階を進める)"""
        if self._piggyback_stage == "agent" and not need_agent and need_full:
            self._piggyback_stage = "full"
            return True
        return False

    def _filter_models_for_worker_push(self, models_to_upload: List[str], master_pulls_directly: bool) -> List[str]:
        """Worker に Push アップロードを指示するモデルを絞り込む。

        - Master が既に取得中 (_syncing_models) のモデルは指示しない (全 Worker が同じ大容量モデルを重複送信するのを防ぐ)
        - Master が直接 HTTP で Pull できる Worker には、Pull 失敗のクールダウン中を除き Push を指示しない
        """
        now = time.time()
        result = []
        for m in models_to_upload or []:
            if m in self._syncing_models:
                continue
            if master_pulls_directly and now >= self._model_sync_cooldowns.get(m, 0):
                continue
            result.append(m)
        return result

    def _compute_coeiroink_model_diff(
        self,
        worker_models_raw: Any,
        worker_models_map_raw: Any = None
    ) -> Tuple[List[str], List[str]]:
        """
        Master 保有モデルと Worker 保有モデルの双方向差分を計算する (項目⑲):
        - models_to_pull: Master にあり Worker に無いモデル名リスト (Worker が Master から Pull)
        - models_to_upload: Worker にあり Master に無いモデル名リスト (Worker が Master へ Push / Master が Pull)
        """
        master_map = node_pool.scan_local_coeiroink_models()
        master_models = {str(k).strip() for k in master_map.keys() if k and is_safe_model_name(str(k).strip())}

        if isinstance(worker_models_map_raw, dict) and worker_models_map_raw:
            register_dynamic_coeiroink_models(worker_models_map_raw)

        if worker_models_raw is None and worker_models_map_raw is None:
            return [], []

        worker_models = set()
        if isinstance(worker_models_raw, dict):
            register_dynamic_coeiroink_models(worker_models_raw)
            for k in worker_models_raw.keys():
                k_str = str(k).strip()
                if k_str and is_safe_model_name(k_str):
                    worker_models.add(k_str)
        elif isinstance(worker_models_raw, (list, tuple, set)):
            for x in worker_models_raw:
                x_str = str(x).strip()
                if x_str and is_safe_model_name(x_str):
                    worker_models.add(x_str)

        if isinstance(worker_models_map_raw, dict):
            for k in worker_models_map_raw.keys():
                k_str = str(k).strip()
                if k_str and is_safe_model_name(k_str):
                    worker_models.add(k_str)

        models_to_pull = sorted(m for m in master_models if m not in worker_models)
        models_to_upload = sorted(m for m in worker_models if m not in master_models)
        return models_to_pull, models_to_upload

    def _register_worker_internal(
        self,
        node_id: str,
        ip: str,
        specs: Dict[str, Any],
        engines_data: Dict[str, Any],
        node_name: Optional[str] = None,
        agent_port: int = 50030,
        rsync_port: int = 8730,
        initial_standby: bool = False
    ) -> List[str]:
        """Worker登録の共通処理（TTSNodePool登録 ＆ cluster_workers.json 永続化）"""
        if not node_id or not ip or not self.tts_manager:
            return []

        node_name = node_name or node_id
        hostname = specs.get("host_hostname") or specs.get("hostname", node_id)
        # コンテナID (12文字Hex) の露出を防止し、物理ホスト名またはスペックベースへ解決
        clean_host = hostname
        for prefix in ("worker_", "worker-"):
            if clean_host.lower().startswith(prefix):
                clean_host = clean_host[len(prefix):]
        if re.match(r"^[0-9a-fA-F]{12}$", clean_host):
            gpu_name = str(specs.get("gpu_name", "")).strip()
            os_name = str(specs.get("os", "")).strip()
            if gpu_name:
                clean_gpu = gpu_name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
                hostname = f"Worker ({clean_gpu})"
            elif os_name:
                hostname = f"Worker ({os_name})"
            else:
                hostname = f"Worker ({clean_host[:6]})"
        specs["hostname"] = hostname

        mac = specs.get("recommended_max_concurrent", 1)
        pri = specs.get("recommended_priority", 2)

        registered_engines = []
        pool_map = {
            "voicevox": self.tts_manager.voicevox_pool,
            "sharevox": self.tts_manager.sharevox_pool,
            "coeiroink": self.tts_manager.coeiroink_pool,
        }

        for engine_name, engine_info in engines_data.items():
            pool = pool_map.get(engine_name)
            if pool is None:
                continue
            port = engine_info.get("port")
            if not port:
                continue

            node_config = TTSNodeConfig(
                id=f"{node_id}_{engine_name}",
                url=f"http://{ip}:{port}",
                priority=engine_info.get("priority", pri),
                max_concurrent=engine_info.get("max_concurrent", mac),
                enabled=engine_name not in self._engine_states.get(node_id, {}),
            )
            if not node_config.enabled:
                pool.has_turned_off_nodes = True
            eng_running = False if initial_standby else engine_info.get("running", True)
            node_specs = dict(specs)
            node_specs["engine_running"] = eng_running
            target_node = pool.register_or_update(node_config, specs=node_specs, hostname=hostname)
            target_node.engine_running = eng_running
            if initial_standby:
                target_node.is_healthy = False
                target_node.last_heartbeat = time.time() - 100.0  # 待機中状態 (ハートビート受信で即座にオンライン化)
            elif not eng_running:
                target_node.is_healthy = False
            else:
                target_node.is_healthy = True
            registered_engines.append(engine_name)

        try:
            worker_log_collector.register_worker(node_id, ip)
        except Exception:
            pass

        # 永続化情報に保存 (所有者情報の引き継ぎ)
        existing_wdata = self.cluster_workers.get(node_id, {})
        owner_name = str(specs.get("owner_name") or specs.get("owner") or existing_wdata.get("owner_name") or "").strip()
        owner_user_id = int(specs.get("owner_user_id") or specs.get("owner_id") or existing_wdata.get("owner_user_id") or 0)
        self.cluster_workers[node_id] = {
            "node_id": node_id,
            "node_name": node_name,
            "ip": ip,
            "agent_port": agent_port,
            "rsync_port": rsync_port,
            "specs": specs,
            "engines": engines_data,
            "owner_name": owner_name,
            "owner_user_id": owner_user_id,
            "last_seen": time.time(),
            "updated_at": time.time()
        }
        if owner_user_id > 0:
            asyncio.create_task(self.db.update_worker_owner(node_id, owner_name, owner_user_id, owner_user_id=owner_user_id))
        self._save_cluster_workers()
        return registered_engines

    async def api_worker_register(self, request: web.Request) -> web.Response:
        """
        Worker からの自動登録リクエストを受け付け、TTSNodePool に動的追加する。
        スペック（GPU/CPU/RAM）に基づいて max_concurrent / priority を自動設定。
        """
        token_owner = await self._resolve_setup_token_from_request(request, "worker")
        if not token_owner and not self._verify_worker_auth(request):
            return web.json_response({"error": "Unauthorized worker request"}, status=401)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        node_id = data.get("node_id")
        node_name = data.get("node_name", node_id)
        ip = data.get("ip")
        agent_port = data.get("agent_port", 50030)
        rsync_port = data.get("rsync_port", 8730)
        specs = data.get("specs", {})
        engines_data = data.get("engines", {})

        if token_owner:
            specs["owner_user_id"] = token_owner["discord_user_id"]
            specs["owner_name"] = token_owner["owner_name"]
            await self.db.update_worker_owner(
                node_id, token_owner["owner_name"], token_owner["discord_user_id"], owner_user_id=token_owner["discord_user_id"]
            )
            logger.info(f"🔑 [WorkerRegister] Setup Token により Worker '{node_id}' を所有者「{token_owner['owner_name']}」({token_owner['discord_user_id']}) に紐づけました。")

        if not node_id or not ip:
            return web.json_response({"error": "node_id and ip are required"}, status=400)
        engine_states = await self._engine_states_payload(str(node_id))

        installed_models = data.get("installed_models") if "installed_models" in data else specs.get("installed_models")
        installed_models_map = data.get("installed_models_map") if "installed_models_map" in data else specs.get("installed_models_map")
        if installed_models is not None:
            specs["installed_models"] = installed_models
        if installed_models_map is not None:
            specs["installed_models_map"] = installed_models_map

        is_wan = self._is_wan_request(request)
        is_direct_reachable = await self._verify_worker_direct_reachability(
            candidate_ip=str(ip),
            agent_port=int(agent_port or 50030),
            expected_node_id=str(node_id),
            is_wan=is_wan,
            force_refresh=True
        )
        specs["is_direct_reachable"] = is_direct_reachable

        registered_engines = self._register_worker_internal(
            node_id=node_id,
            ip=ip,
            specs=specs,
            engines_data=engines_data,
            node_name=node_name,
            agent_port=agent_port,
            rsync_port=rsync_port,
            initial_standby=False
        )

        worker_agent_ver = str(data.get("agent_version") or specs.get("agent_version") or "").strip()
        target_agent_ver = AGENT_VERSION
        needs_agent_update = self._agent_needs_update(worker_agent_ver, data)

        models_to_pull, models_to_upload = self._compute_coeiroink_model_diff(
            installed_models, installed_models_map
        )
        if needs_agent_update:
            # Worker Agent の更新が最優先。古い Agent で大容量モデルを Sync しないよう保留する
            logger.info(
                f"🔄 [WorkerAPI] Worker '{node_id}' は更新が必要 (Agent: {worker_agent_ver} → {target_agent_ver}, "
                f"Python: {data.get('python_version') or '?'}{' → 更新待ち' if data.get('python_upgrade_pending') else ''}) "
                f"のため、モデル同期を保留して先にバージョンアップを指示します。"
            )
            models_to_pull = []
            models_to_upload = []
        if "coeiroink" in (engine_states or {}):
            models_to_pull = []

        if models_to_upload and is_direct_reachable:
            safe_create_task(
                self._pull_missing_models_from_worker(str(ip), int(agent_port or 50030), models_to_upload),
                name=f"pull_worker_models_{node_id}"
            )
        models_to_upload = self._filter_models_for_worker_push(models_to_upload, bool(is_direct_reachable))

        mac = specs.get("recommended_max_concurrent", 1)
        pri = specs.get("recommended_priority", 2)

        logger.info(
            f"✨ [WorkerAPI] Worker '{node_id}' ({ip}) 登録完了: engines={registered_engines}, "
            f"GPU={'あり' if specs.get('gpu') else 'なし'}, RAM={specs.get('total_ram_gb', '?')}GB, "
            f"concurrent={mac}, priority={pri}, direct_reachable={is_direct_reachable}"
        )

        # Worker 再接続時: 古いウォームアップキャッシュを無効化し、現在必要なモデルを即時同期
        rm = getattr(self, "resource_manager", None) or (getattr(self.tts_manager, "resource_manager", None) if self.tts_manager else None)
        if rm and is_direct_reachable:
            if hasattr(rm, "invalidate_worker_warmed_models"):
                rm.invalidate_worker_warmed_models(ip)
            if "coeiroink" in registered_engines and "coeiroink" not in (engine_states or {}) and hasattr(rm, "sync_desired_ram_models_to_worker"):
                safe_create_task(
                    rm.sync_desired_ram_models_to_worker(ip),
                    name=f"sync_worker_ram_{node_id}"
                )
            if hasattr(rm, "sync_active_vc_models_to_worker"):
                safe_create_task(
                    rm.sync_active_vc_models_to_worker(ip),
                    name=f"sync_worker_active_{node_id}"
                )

        idle_policy = await self._idle_policy_payload(str(node_id))
        return web.json_response({
            **({"idle_policy": idle_policy} if idle_policy is not None else {}),
            **({"engine_states": engine_states} if engine_states is not None else {}),
            "success": True,
            "node_id": node_id,
            "registered_engines": registered_engines,
            "applied": {"max_concurrent": mac, "priority": pri},
            "is_direct_reachable": is_direct_reachable,
            "ws_tunnel_required": not is_direct_reachable,
            "models_to_pull": models_to_pull,
            "models_to_upload": models_to_upload,
            "update_available": needs_agent_update,
            "target_agent_version": target_agent_ver,
            "master_lan_url": self._get_master_lan_url(request),
        })

    async def _verify_worker_or_setup_token(self, request: web.Request) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Worker共有シークレット、有効なクラスタセットアップトークン(cwtok_)、または管理者セッションかを検証"""
        token_owner = await self._resolve_setup_token_from_request(request, "worker")
        if token_owner:
            return True, token_owner
        if self._verify_worker_auth(request):
            return True, None
        if await self._is_admin_user(request):
            return True, None
        return False, None

    async def api_worker_heartbeat(self, request: web.Request) -> web.Response:
        """Worker からのハートビートを受け付け、ノード生存状態を更新する (未登録時は即座に自動復元)"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        node_id = data.get("node_id")
        if not node_id:
            return web.json_response({"error": "node_id required"}, status=400)

        pool_map = {
            "voicevox": self.tts_manager.voicevox_pool,
            "sharevox": self.tts_manager.sharevox_pool,
            "coeiroink": self.tts_manager.coeiroink_pool,
        }

        found_any = False
        engine_states = await self._engine_states_payload(str(node_id))
        engines_status = data.get("engines", {})
        resources = data.get("resources", {})
        agent_version = data.get("agent_version", "")
        hb_specs = data.get("specs") if isinstance(data.get("specs"), dict) else {}
        installed_models = data.get("installed_models") if "installed_models" in data else hb_specs.get("installed_models")
        installed_models_map = data.get("installed_models_map") if "installed_models_map" in data else hb_specs.get("installed_models_map")

        cand_ip = str(data.get("ip") or "").strip()
        cand_port = int(data.get("agent_port") or 50030)
        is_wan = self._is_wan_request(request)
        is_direct_reachable = True
        if cand_ip:
            is_direct_reachable = await self._verify_worker_direct_reachability(
                candidate_ip=cand_ip,
                agent_port=cand_port,
                expected_node_id=str(node_id),
                is_wan=is_wan,
                force_refresh=False
            )

        for engine_name, pool in pool_map.items():
            full_node_id = f"{node_id}_{engine_name}"
            if pool.update_heartbeat(full_node_id):
                found_any = True
                eng_info = engines_status.get(engine_name, {})
                for node in pool.nodes:
                    if node.id == full_node_id:
                        # エンジン稼働状態 & Watchdogヘルス状態
                        eng_running = eng_info.get("running", False)
                        node.engine_running = eng_running
                        node.specs["engine_running"] = eng_running
                        is_eng_healthy = eng_info.get("healthy", True)
                        node.specs["engine_healthy"] = is_eng_healthy
                        if cand_ip:
                            node.is_direct_reachable = is_direct_reachable
                            node.specs["is_direct_reachable"] = is_direct_reachable
                        # エンジン停止中 (スリープ等) は健全フラグも明示的にFalseにしてリクエスト誤送信を防止
                        if not eng_running:
                            node.is_healthy = False
                        # ワーカー側でハング検知中 (Auto-Heal中) の場合は即座に一時隔離 (スリープ停止中は除外)
                        elif not is_eng_healthy:
                            node.is_healthy = False
                            node.unhealthy_until = time.time() + 20.0
                        else:
                            node.is_healthy = True
                        # リソース情報 (CPU/メモリ/GPU) を更新
                        if resources:
                            node.specs["resources"] = resources
                            node.specs["resources_updated_at"] = time.time()
                        # Agent バージョン
                        if agent_version:
                            node.specs["agent_version"] = agent_version
                        # RAMDisk 常駐モデル一覧 & インストール済みモデル一覧
                        if "ram_models" in data:
                            node.specs["ram_models"] = data["ram_models"]
                        if installed_models is not None:
                            node.specs["installed_models"] = installed_models
                        if installed_models_map is not None:
                            node.specs["installed_models_map"] = installed_models_map
                        # Agent からの最新スペック (OS詳細名, Dockerバージョン, ホスト名等) をマージ
                        if hb_specs:
                            for sk, sv in hb_specs.items():
                                if sv not in (None, "", "N/A") or sk not in node.specs:
                                    node.specs[sk] = sv
                        clean_h = node.hostname or ""
                        for prefix in ("worker_", "worker-"):
                            if clean_h.lower().startswith(prefix):
                                clean_h = clean_h[len(prefix):]
                        if re.match(r"^[0-9a-fA-F]{12}$", clean_h):
                            gpu_name = str(node.specs.get("gpu_name", "")).strip()
                            os_name = str(node.specs.get("os", "")).strip()
                            if gpu_name:
                                clean_gpu = gpu_name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
                                node.hostname = f"Worker ({clean_gpu})"
                            elif os_name:
                                node.hostname = f"Worker ({os_name})"
                            else:
                                node.hostname = f"Worker ({clean_h[:6]})"
                            node.specs["hostname"] = node.hostname

        # 💡 ハートビート相乗りオートレジスター (Master再起動直後の404往復遅延を解消)
        if not found_any and data.get("ip") and engines_status:
            logger.info(f"⚡ [WorkerAPI] Auto-recovering unregistered worker '{node_id}' ({data.get('ip')}) directly from heartbeat...")
            auto_specs = dict(data.get("specs", {}) or {})
            auto_specs["is_direct_reachable"] = is_direct_reachable
            if installed_models is not None:
                auto_specs["installed_models"] = installed_models
            if installed_models_map is not None:
                auto_specs["installed_models_map"] = installed_models_map
            auto_engines = self._register_worker_internal(
                node_id=node_id,
                ip=data.get("ip"),
                specs=auto_specs,
                engines_data=engines_status,
                agent_port=data.get("agent_port", 50030),
                initial_standby=False
            )
            if auto_engines:
                found_any = True
                for engine_name in auto_engines:
                    full_node_id = f"{node_id}_{engine_name}"
                    p = pool_map.get(engine_name)
                    if p:
                        p.update_heartbeat(full_node_id)
                        for n in p.nodes:
                            if n.id == full_node_id:
                                n.is_healthy = True
                                n.is_direct_reachable = is_direct_reachable
                                n.specs["is_direct_reachable"] = is_direct_reachable
                                n.engine_running = engines_status.get(engine_name, {}).get("running", True)
                                if resources:
                                    n.specs["resources"] = resources
                                    n.specs["resources_updated_at"] = time.time()

        if not found_any:
            return web.json_response({"registered": False, "message": "Node not found. Please re-register."}, status=404)

        # 直接 HTTP 到達が確認できたクラスタ Worker に WS トンネル経由ノードが残っていれば退役させる
        # (一過性の到達不能で張られたトンネルが HTTP ノードと並走し続け、誤ったエンジン接続先で失敗し続けるのを防ぐ)
        if cand_ip and is_direct_reachable:
            self._retire_redundant_ws_tunnel_node(str(node_id))

        # Workerノード別時系列メトリクス履歴を蓄積
        if resources:
            target_node = None
            for p in pool_map.values():
                for n in p.nodes:
                    if n.id.startswith(f"{node_id}_"):
                        target_node = n
                        break
                if target_node:
                    break

            host_k = ""
            if target_node:
                h_name = (target_node.hostname or "").lower()
                host_k = re.sub(r"[^a-zA-Z0-9_-]", "_", h_name).strip("_")
                if not host_k:
                    clean_nid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(node_id)).strip("_")
                    host_k = f"node_{clean_nid}"

            if host_k:
                if host_k not in self.workers_metrics_history:
                    self.workers_metrics_history[host_k] = deque(maxlen=60)
                now_str = datetime.now().strftime("%H:%M:%S")
                point = {
                    "time": now_str,
                    "timestamp": time.time(),
                    "cpu_percent": resources.get("cpu_percent", 0.0),
                    "gpu_util_percent": resources.get("gpu_util_percent", 0.0),
                    "mem_used_gb": resources.get("mem_used_gb", 0.0),
                    "mem_total_gb": resources.get("mem_total_gb", 0.0),
                    "mem_percent": resources.get("mem_percent", 0.0),
                    "gpu_mem_used_mb": resources.get("gpu_mem_used_mb", 0),
                    "gpu_mem_total_mb": resources.get("gpu_mem_total_mb", 0),
                    "gpu_mem_used_gb": round((resources.get("gpu_mem_used_mb") or 0) / 1024, 2),
                    "gpu_mem_total_gb": round((resources.get("gpu_mem_total_mb") or 0) / 1024, 2),
                    "gpu_temp_celsius": resources.get("gpu_temp_celsius", None),
                }
                history_deque = self.workers_metrics_history[host_k]
                if not history_deque or (point["timestamp"] - history_deque[-1].get("timestamp", 0) >= 5):
                    history_deque.append(point)
                self.workers_latest_resources[host_k] = point

        # Phase 3a: heartbeat の voice_clone 状態から分散プールへ自動登録・更新
        hb_vc = data.get("voice_clone")
        vc_cli = getattr(getattr(self, "tts_manager", None), "voice_clone_client", None)
        if isinstance(hb_vc, dict) and vc_cli is not None and cand_ip and validate_safe_worker_ip(cand_ip):
            try:
                master_vc_sec = str(getattr(self.config, "voice_clone_engine_secret", "") or "").strip()
                node_vc_sec = derive_voice_clone_node_secret(master_vc_sec, str(node_id)) if master_vc_sec else ""
                vc_port = int(hb_vc.get("port") or 50041)
                vc_compute_mode = str(hb_vc.get("compute_mode") or "gpu")
                # Agent は再起動すると実行モードの記録を失い既定の "gpu" を送るため、GPU のない Worker は CPU として扱う
                hb_worker = (getattr(self, "cluster_workers", None) or {}).get(str(node_id)) or {}
                if (
                    str(hb_vc.get("deploy_state") or "idle") == "idle"
                    and (hb_worker.get("specs") or {}).get("gpu") is False
                ):
                    vc_compute_mode = "cpu"
                if node_vc_sec and hasattr(vc_cli, "sync_lan_engine"):
                    vc_cli.sync_lan_engine(
                        node_id=str(node_id),
                        url=f"http://{cand_ip}:{vc_port}",
                        secret=node_vc_sec,
                        running=bool(hb_vc.get("running", False)),
                        healthy=bool(hb_vc.get("healthy", hb_vc.get("running", False))),
                        sleeping=bool(hb_vc.get("sleeping", False)),
                        compute_mode=vc_compute_mode,
                        active=int(hb_vc.get("active") or 0),
                        waiting=int(hb_vc.get("waiting") or 0),
                        label=node_pool.format_machine_name(
                            str(hb_worker.get("node_name") or node_id), hb_worker.get("specs") or {}
                        ),
                        image_tag=str(hb_vc.get("image_tag") or ""),
                        image_digest=str(hb_vc.get("image_digest") or ""),
                    )
            except Exception as vc_hb_err:
                logger.debug(f"[VoiceClone] heartbeat pool sync failed for {node_id}: {vc_hb_err}")

        any_human = False
        rm = getattr(self.tts_manager, "resource_manager", None)
        if rm and hasattr(rm, "is_any_human_in_vc"):
            any_human = rm.is_any_human_in_vc()

        # Phase 4: Master主導ピギーバック自動更新 (1台ずつドレイン・更新)
        peername = request.transport.get_extra_info('peername') if request.transport else None
        peer_ip = peername[0] if peername and isinstance(peername, tuple) else ""
        worker_ip = self._resolve_piggyback_host(node_id, peer_ip, pool_map)

        update_available = False
        target_agent_ver = AGENT_VERSION
        target_manifest_ver = getattr(self, "TARGET_MANIFEST_VERSION", "2026.12.28.3")
        client_manifest = str(data.get("manifest_version") or "").strip()
        runtime_pending = bool(data.get("python_upgrade_pending"))
        need_agent = self._agent_needs_update(agent_version, data)
        need_full = bool(client_manifest) and client_manifest != target_manifest_ver
        needs_update = need_agent or need_full
        agent_only_stage = self._is_agent_only_update_stage(agent_version, need_agent, need_full)
        advertised_manifest_ver = client_manifest if agent_only_stage else target_manifest_ver
        # ハートビート相乗り更新に対応した Agent (v3.12.0 以降) のみが対象。
        # 旧 Agent は update_available を無視するため、許可しても更新されずドレインだけが続いてしまう (従来の毎時チェックに任せる)
        piggyback_capable = bool(agent_version) and not _version_is_newer(self.PIGGYBACK_MIN_AGENT_VERSION, agent_version)

        now = time.time()
        active_piggyback = getattr(self, "_piggyback_updating_host", None)
        piggyback_at = getattr(self, "_piggyback_updating_at", 0.0)
        cooldowns = self._piggyback_cooldown_until

        # タイムアウト超過（15分）の更新ホストがいれば自動解除し、同ホストは15分間再許可しない (Flapping防止)
        if active_piggyback and (now - piggyback_at >= self.PIGGYBACK_UPDATE_TIMEOUT):
            logger.warning(f"⚠️ [Piggyback AutoUpdate] {active_piggyback} の自動更新が15分タイムアウトしたため調停ロックを解除します (15分間は再許可しません)。")
            DRAINING_HOSTS.discard(active_piggyback)
            cooldowns[active_piggyback] = now + self.PIGGYBACK_UPDATE_TIMEOUT
            self._piggyback_updating_host = None
            active_piggyback = None

        if worker_ip and worker_ip not in ("127.0.0.1", "localhost"):
            if not needs_update:
                # このノードが更新完了した（新バージョンで報告してきた）場合、ドレイン解除して次へ
                if active_piggyback == worker_ip:
                    DRAINING_HOSTS.discard(worker_ip)
                    self._piggyback_updating_host = None
                    logger.info(f"✨ [Piggyback AutoUpdate] {worker_ip} の自動更新完了を確認しました (Agent: v{agent_version})。ドレインを解除します。")
            elif active_piggyback == worker_ip:
                if self._should_grant_full_stage(need_agent, need_full):
                    # Agent のみの段階が完了した。ドレインを維持したまま、新 Agent に構成再適用の許可を続けて発行する
                    self._piggyback_updating_at = now
                    update_available = True
                    logger.info(
                        f"🚀 [Piggyback AutoUpdate] {worker_ip} の Agent 更新 (v{agent_version}) を確認。続けて構成再適用を許可します "
                        f"(Manifest: {client_manifest or '-'} → {target_manifest_ver})。"
                    )
                # それ以外は許可は単発発行 (再発行するとタイムアウトが延長され続けるため何もしない)。完了 or タイムアウトまで待つ
            elif not piggyback_capable:
                logger.debug(f"[Piggyback AutoUpdate] {worker_ip} は旧Agent(v{agent_version or '?'})のため従来の定期チェックで更新されます。")
            elif now < cooldowns.get(worker_ip, 0.0):
                logger.debug(f"[Piggyback AutoUpdate] {worker_ip} は直近の更新失敗によるクールダウン中です。")
            else:
                # 更新が必要な場合、安全条件をチェック
                rolling_running = bool(getattr(self, "_rolling_state", None) and self._rolling_state.get("running"))
                other_draining = any(h != worker_ip for h in DRAINING_HOSTS)
                other_piggybacking = bool(active_piggyback and active_piggyback != worker_ip)

                if any_human:
                    logger.debug(f"[Piggyback AutoUpdate] {worker_ip} は更新が必要ですが、VC通話中のため保留します。")
                elif rolling_running:
                    logger.debug(f"[Piggyback AutoUpdate] {worker_ip}: WebUIローリング処理実行中のため自動更新を保留します。")
                elif other_draining or other_piggybacking:
                    logger.debug(f"[Piggyback AutoUpdate] {worker_ip}: 別ノードが更新/ドレイン中のため待機させます。")
                else:
                    # このノードに更新許可を発行し、ドレインを開始
                    DRAINING_HOSTS.add(worker_ip)
                    self._piggyback_updating_host = worker_ip
                    self._piggyback_updating_at = now
                    self._piggyback_stage = "agent" if agent_only_stage else "full"
                    update_available = True
                    runtime_note = f", Python: {data.get('python_version') or '?'} → 更新" if runtime_pending else ""
                    logger.info(
                        f"🚀 [Piggyback AutoUpdate] {worker_ip} に更新許可を発行 (Agent: {agent_version} → {target_agent_ver}, "
                        f"Manifest: {client_manifest or '-'} → {target_manifest_ver}{runtime_note})。ノードをドレインします。"
                    )

        models_to_pull, models_to_upload = self._compute_coeiroink_model_diff(
            installed_models, installed_models_map
        )
        if "coeiroink" in (engine_states or {}):
            models_to_pull = []
        pull_target_ip = cand_ip or worker_ip
        master_pulls_directly = bool(is_direct_reachable and pull_target_ip and pull_target_ip not in ("127.0.0.1", "localhost"))
        if models_to_upload and master_pulls_directly:
            now_ts = time.time()
            has_unsynced = any(
                m not in self._syncing_models and (now_ts >= self._model_sync_cooldowns.get(m, 0))
                for m in models_to_upload
            )
            if has_unsynced:
                safe_create_task(
                    self._pull_missing_models_from_worker(pull_target_ip, cand_port, models_to_upload),
                    name=f"pull_worker_models_hb_{node_id}"
                )

        models_to_upload = self._filter_models_for_worker_push(models_to_upload, master_pulls_directly)

        hb_response = {
            "registered": True,
            "node_id": node_id,
            "any_human_in_vc": any_human,
            "update_available": update_available,
            "target_agent_version": target_agent_ver,
            "target_manifest_version": advertised_manifest_ver,
            "require_full": need_full and not agent_only_stage,
            "is_direct_reachable": is_direct_reachable,
            "ws_tunnel_required": not is_direct_reachable,
            "models_to_pull": models_to_pull,
            "models_to_upload": models_to_upload,
            "master_lan_url": self._get_master_lan_url(request),
        }
        idle_policy = await self._idle_policy_payload(str(node_id))
        if idle_policy is not None:
            hb_response["idle_policy"] = idle_policy
        if engine_states is not None:
            hb_response["engine_states"] = engine_states
        return web.json_response(hb_response)

    async def api_worker_nodes(self, request: web.Request) -> web.Response:
        """全 Worker ノードの状態一覧を返す（WebUI / 管理用）"""
        user = self.auth.get_current_user(request)
        if not user:
            return web.json_response({"error": "Unauthorized"}, status=401)

        return web.json_response({"pools": await self._worker_node_lists()})

    async def _worker_node_lists(self) -> Dict[str, List[Dict[str, Any]]]:
        """エンジンごとのノード一覧に、所有者とエンジンの状態を加えたもの (Worker の画面とダッシュボードで使う)"""
        pool_map = {
            "voicevox": self.tts_manager.voicevox_pool,
            "sharevox": self.tts_manager.sharevox_pool,
            "coeiroink": self.tts_manager.coeiroink_pool,
        }
        w_settings = await self._worker_settings()
        result = {}
        for engine_name, pool in pool_map.items():
            # Modal サーバーレスノードは専用管理画面で扱うため既存分散ノード一覧から除外
            status_list = [n for n in pool.get_status() if not n.get("is_modal")]
            # 止めたエンジンのプールに入っていないトンネル接続のノードも、画面から戻せるように一覧へ載せる
            for ws_node in getattr(self.tts_manager, "ws_worker_nodes", {}).values():
                if engine_name in ws_node.supported_engines and engine_name in ws_node.turned_off_engines:
                    status_list.append({**ws_node.to_dict(), "enabled": False, "is_available": False, "is_healthy": False})
            for node_dict in status_list:
                node_id = str(node_dict.get("id", ""))
                base_id = re.sub(r"_(voicevox|sharevox|coeiroink)$", "", node_id)
                st = w_settings.get(base_id) or w_settings.get(node_id)
                owner = (st.get("owner_name") if st else "") or ""
                owner_uid = (st.get("owner_user_id") if st else 0) or 0
                if not owner:
                    cw = self.cluster_workers.get(base_id) or self.cluster_workers.get(node_id)
                    owner = (cw.get("owner_name") if cw else "") or ""
                    owner_uid = (cw.get("owner_user_id") if cw else 0) or owner_uid
                if not owner:
                    specs = node_dict.get("specs", {}) or {}
                    owner = specs.get("owner_name") or specs.get("owner") or ""
                if not owner:
                    owner = node_dict.get("owner_name") or ""

                node_dict["engine_state"] = ((st or {}).get("engine_states") or {}).get(engine_name, "enabled")
                node_dict["owner_name"] = owner
                node_dict["owner_user_id"] = owner_uid
            result[engine_name] = status_list
        return result

    async def api_worker_kick_node(self, request: web.Request) -> web.Response:
        """指定した Worker ノードの切断・キック・除外 (管理者のみ)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}

        node_id = str(data.get("node_id", "")).strip()
        ip = str(data.get("ip", "")).strip()
        if not node_id and not ip:
            return web.json_response({"error": "node_id or ip is required"}, status=400)
        if node_id.startswith("modal_"):
            return web.json_response(
                {"error": "Modal サーバーレスノードは Modal 管理画面から停止・撤去してください。"},
                status=400,
            )

        kicked = False
        target_name = node_id or ip

        # 1. ボランティア Worker (WebSocket) の切断
        for cid, conn in list(self.worker_ws_connections.items()):
            conn_node_id = getattr(conn, "node_id", None) or cid
            conn_ip = getattr(conn, "remote_ip", None) or ""
            if (node_id and (conn_node_id == node_id or cid == node_id)) or (ip and conn_ip == ip):
                try:
                    ws = getattr(conn, "ws", conn)
                    if hasattr(ws, "close") and not ws.closed:
                        await ws.close(code=4000, message=b"Kicked by administrator")
                    kicked = True
                    logger.info(f"🔌 [Worker Kick] Volunteer Worker {cid} (node: {conn_node_id}) was kicked by admin.")
                except Exception as e:
                    logger.warning(f"Error kicking WS connection {cid}: {e}")

        # 2. 常設 Worker Pool からの無効化 / 除外
        pool_map = {
            "voicevox": self.tts_manager.voicevox_pool,
            "sharevox": self.tts_manager.sharevox_pool,
            "coeiroink": self.tts_manager.coeiroink_pool,
        }
        for engine_name, pool in pool_map.items():
            if hasattr(pool, "nodes"):
                for n in list(pool.nodes):
                    nid = getattr(n, "id", "")
                    nurl = getattr(n, "url", "")
                    if (node_id and (nid == node_id or nurl == node_id)) or (ip and (ip in nurl or getattr(n, "host", "") == ip)):
                        if hasattr(n, "is_active"):
                            n.is_active = False
                        if hasattr(pool, "remove_node"):
                            pool.remove_node(n.id)
                        kicked = True
                        logger.info(f"🚫 [Worker Kick] 常設 Worker {nid} ({nurl}) in {engine_name} was removed/deactivated.")

        # 3. 永続化データ cluster_workers.json からも削除
        removed_persisted = False
        for k in list(self.cluster_workers.keys()):
            wdata = self.cluster_workers[k]
            if (node_id and k == node_id) or (ip and wdata.get("ip") == ip):
                del self.cluster_workers[k]
                removed_persisted = True
                logger.info(f"🗑️ [WorkerPersistence] Removed kicked worker '{k}' from cluster_workers.json")
        if removed_persisted:
            self._save_cluster_workers()

        return web.json_response({
            "status": "ok",
            "kicked": kicked or removed_persisted,
            "target": target_name,
            "message": f"Worker ノード '{target_name}' を切断・除外しました。"
        })

    async def api_worker_broadcast_update(self, request: web.Request) -> web.Response:
        """接続中の全 Volunteer Worker ノードへ自己アップデート命令を一斉ブロードキャスト (管理者 / update.sh 内部呼び出し専用・SHA256署名付き)"""
        if not self._is_internal_request(request):
            await self._require_admin(request)
        expected_sha = ""
        for cand in [
            Path(__file__).resolve().parent / "static" / "volunteer" / "volunteer_worker.py",
            Path("/app/worker/volunteer_worker.py"),
            Path(__file__).resolve().parent.parent.parent / "worker" / "volunteer_worker.py",
        ]:
            if cand.is_file():
                expected_sha = hashlib.sha256(cand.read_bytes()).hexdigest()
                break
        count = 0
        failed = 0
        for node_id, ws in list(self.worker_ws_connections.items()):
            try:
                if hasattr(ws, "send_json") and not ws.closed:
                    await ws.send_json({
                        "type": "update",
                        "action": "update",
                        "sha256": expected_sha,
                        "timestamp": time.time(),
                        "message": "Update triggered by administrator"
                    })
                    count += 1
            except Exception as e:
                logger.warning(f"Failed to send update signal to volunteer worker {node_id}: {e}")
                failed += 1
        logger.info(f"📢 [Worker Update] Broadcasted update signal to {count} volunteer worker(s) (failed: {failed})")
        return web.json_response({"status": "ok", "broadcast_count": count, "failed_count": failed, "sha256": expected_sha})

    async def api_worker_trigger_update(self, request: web.Request) -> web.Response:
        """指定ノードまたは全ノードの Worker Agent に自己アップデート・完全再構成を指示する (管理者権限必須)"""
        await self._require_admin(request)

        try:
            data = await request.json()
        except Exception:
            data = {}

        target_all = bool(data.get("target_all", False))
        full = bool(data.get("full", True))
        update_agent = bool(data.get("update_agent", True))
        update_engines = bool(data.get("update_engines", True))

        # 全ノード一括更新は全台同時ダウンを避けるためローリング更新 (1台ずつ) に振り替える
        if target_all:
            return self._start_rolling_job("update", full=full)

        payload = {
            "full": full,
            "update_agent": update_agent,
            "update_engines": update_engines
        }

        # ターゲットノード一覧の解決
        targets = []
        if target_all:
            seen_ips = set()
            for pool in [self.tts_manager.voicevox_pool, self.tts_manager.sharevox_pool, self.tts_manager.coeiroink_pool]:
                for node in pool.nodes:
                    parsed = urlparse(node.url)
                    ip = parsed.hostname
                    port = getattr(node, "agent_port", 50030) or 50030
                    key = (ip, port)
                    if ip and key not in seen_ips and ip != "localhost" and ip != "127.0.0.1":
                        seen_ips.add(key)
                        targets.append({"ip": ip, "agent_port": port, "node_id": node.id})
        else:
            req_ip = str(data.get("ip") or "").strip()
            if not req_ip:
                return web.json_response({"error": "ip is required when target_all is false"}, status=400)

            # サーバー側で管理している既知のワーカーから一致するものをルックアップ (CodeQL SSRF 防護 / 外部入力Taint切断)
            matched_worker = None
            for host_info in self._collect_worker_hosts():
                if host_info.get("ip") == req_ip:
                    matched_worker = host_info
                    break

            if not matched_worker and hasattr(self, "worker_log_collector"):
                for k_id, k_ip in list(self.worker_log_collector._known_workers.items()):
                    if k_ip == req_ip or k_id == req_ip:
                        matched_worker = {"ip": k_ip, "agent_port": 50030, "node_id": k_id}
                        break

            if not matched_worker:
                if not validate_safe_worker_ip(req_ip):
                    return web.json_response({"error": "Invalid or disallowed worker IP address (SSRF guard)"}, status=400)
                return web.json_response({"error": "Worker not registered or recognized"}, status=404)

            safe_ip = matched_worker["ip"]
            safe_port = int(matched_worker.get("agent_port", 50030))
            targets.append({"ip": safe_ip, "agent_port": safe_port, "node_id": matched_worker.get("node_id", "single")})

        if not targets:
            return web.json_response({"success": False, "error": "更新対象のワーカーノードが見つかりません。"}, status=404)

        async def _notify_worker(t: Dict[str, Any]) -> Dict[str, Any]:
            ip = t["ip"]
            if not validate_safe_worker_ip(ip):
                return {"ip": ip, "success": False, "error": "Disallowed or invalid worker IP address"}
            port = int(t.get("agent_port", 50030))
            if not (1 <= port <= 65535):
                return {"ip": ip, "success": False, "error": "Invalid port number"}
            update_url = f"http://{ip}:{port}/update"
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(update_url, json=payload, headers=agent_auth_headers(), timeout=aiohttp.ClientTimeout(total=8.0)) as resp:
                        body = await resp.json()
                        return {"ip": ip, "success": True, "worker_response": body}
            except Exception as e:
                return {"ip": ip, "success": False, "error": str(e)}

        results = await asyncio.gather(*[_notify_worker(t) for t in targets])
        all_ok = any(r["success"] for r in results)
        return web.json_response({
            "success": all_ok,
            "target_count": len(targets),
            "results": results,
            "payload": payload
        })

    # ===== ローリング更新 / 再起動 (1台ずつ・ドレイン付き) =====
    ROLLING_UPDATE_NODE_TIMEOUT = 900.0   # full 再構成は Worker 側ビルドが最大600秒かかるため余裕を持たせる
    ROLLING_RESTART_NODE_TIMEOUT = 180.0
    ROLLING_ENGINE_RECOVER_TIMEOUT = 180.0

    def _worker_pools(self) -> List[Any]:
        return [self.tts_manager.voicevox_pool, self.tts_manager.sharevox_pool, self.tts_manager.coeiroink_pool]

    def _nodes_for_host(self, ip: str) -> List[Any]:
        """ホストIPに属する全エンジンノード (再登録でオブジェクトが作り直されても毎回引き直す)"""
        return [n for p in self._worker_pools() for n in p.nodes if getattr(n, "_host", "") == ip]

    def _collect_worker_hosts(self, only_ip: Optional[str] = None) -> List[Dict[str, Any]]:
        hosts: Dict[str, Dict[str, Any]] = {}
        for pool in self._worker_pools():
            for node in pool.nodes:
                ip = getattr(node, "_host", "")
                if not ip or ip in ("localhost", "127.0.0.1") or (only_ip and ip != only_ip):
                    continue
                h = hosts.setdefault(ip, {
                    "ip": ip,
                    "agent_port": getattr(node, "agent_port", 50030) or 50030,
                    "label": node.hostname or ip,
                    "has_gpu": False,
                })
                h["has_gpu"] = h["has_gpu"] or bool(getattr(node, "has_gpu", False))
        # CPUノードを先に (カナリア)、GPUノードを後に更新する
        return sorted(hosts.values(), key=lambda h: (h["has_gpu"], h["label"]))

    @staticmethod
    async def _agent_health(session, base: str) -> Optional[Dict[str, Any]]:
        try:
            async with session.get(f"{base}/health", timeout=aiohttp.ClientTimeout(total=4.0)) as r:
                if r.status == 200:
                    return await r.json()
        except Exception:
            pass
        return None

    async def _wait_agent_settled(self, session, base: str, before: Optional[Dict[str, Any]],
                                  timeout: float, action: str, state: Dict[str, Any]) -> Tuple[bool, str]:
        """
        Agent の処理完了を待つ。
        - 新Agent (/health に updating あり): 「処理中 or ダウン or プロセス入替」を観測後、updating=False が一定時間安定したら完了
        - 旧Agent (updating なし): ダウンを観測するか 90秒経過で完了と推定
        """
        start = time.time()
        saw_busy = False
        last_busy = start
        stable_needed = 20.0 if action == "update" else 10.0
        await asyncio.sleep(5)
        while time.time() - start < timeout:
            h = await self._agent_health(session, base)
            now = time.time()
            elapsed = int(now - start)
            if h is None:
                saw_busy, last_busy = True, now
                state["current_detail"] = f"Agent 再起動待ち ({elapsed}s)"
            elif "updating" in h:
                restarted = bool(before and h.get("started_at") and h.get("started_at") != before.get("started_at"))
                if h.get("updating"):
                    saw_busy, last_busy = True, now
                    state["current_detail"] = f"{'更新' if action == 'update' else '再起動'}処理中 ({elapsed}s)"
                elif (saw_busy or restarted) and now - last_busy >= stable_needed:
                    ver = h.get("agent_version", "?")
                    note = "" if action != "update" or ver == AGENT_VERSION else f" ※最新 v{AGENT_VERSION} と不一致"
                    return True, f"完了 (Agent v{ver}){note}"
                elif action == "update" and not saw_busy and now - start >= 30:
                    return True, f"更新対象なしで終了 (Agent v{h.get('agent_version', '?')})"
                else:
                    state["current_detail"] = f"安定待ち ({elapsed}s)"
            else:
                if saw_busy or now - start >= 90:
                    return True, "完了 (旧Agentのため完了を推定)"
                state["current_detail"] = f"旧Agent 完了推定待ち ({elapsed}s)"
            await asyncio.sleep(5)
        return False, f"{int(timeout)}秒以内に Agent の処理完了を確認できませんでした"

    async def _wait_engines_healthy(self, ip: str, timeout: float) -> bool:
        """更新前に稼働していたエンジンが、ハートビート上で稼働かつ健全に戻るまで待つ"""
        start = time.time()
        while time.time() - start < timeout:
            nodes = self._nodes_for_host(ip)
            running = [n for n in nodes if n.specs.get("engine_running")]
            fresh = all(time.time() - n.last_heartbeat < 40 for n in nodes) if nodes else False
            if running and fresh and all(n.specs.get("engine_healthy", True) for n in running):
                return True
            await asyncio.sleep(5)
        return False

    async def _rolling_process_host(self, host: Dict[str, Any], action: str, full: bool,
                                    state: Dict[str, Any]) -> Tuple[bool, str]:
        ip, base = host["ip"], f"http://{host['ip']}:{host['agent_port']}"
        DRAINING_HOSTS.add(ip)
        logger.info(f"🔁 [Rolling {action}] {host['label']} ({ip}) をドレインして処理を開始します。")
        try:
            # 1. 実行中の推論が捌けるまで待機 (最大30秒)
            state["current_detail"] = "実行中の推論の完了待ち"
            t0 = time.time()
            while time.time() - t0 < 30 and any(n.active_count > 0 for n in self._nodes_for_host(ip)):
                await asyncio.sleep(1)
            engines_were_running = any(n.specs.get("engine_running") for n in self._nodes_for_host(ip))

            async with aiohttp.ClientSession() as session:
                before = await self._agent_health(session, base)
                if before is None:
                    return False, "Agent に接続できません"
                if action == "restart":
                    async with session.post(f"{base}/restart", headers=agent_auth_headers(), timeout=aiohttp.ClientTimeout(total=8.0)) as r:
                        if r.status == 404:
                            return False, "Agent が旧バージョンのため再起動APIに未対応です (v3.12.0 以降で利用可能)"
                        if r.status not in (200, 409):
                            return False, f"再起動指示に失敗しました (HTTP {r.status})"
                    timeout = self.ROLLING_RESTART_NODE_TIMEOUT
                else:
                    payload = {"full": full, "update_agent": True, "update_engines": True}
                    async with session.post(f"{base}/update", json=payload, headers=agent_auth_headers(), timeout=aiohttp.ClientTimeout(total=8.0)) as r:
                        if r.status not in (200, 409):  # 409 = 既に更新中 → 完了待ちへ
                            return False, f"更新指示に失敗しました (HTTP {r.status})"
                    timeout = self.ROLLING_UPDATE_NODE_TIMEOUT
                ok, msg = await self._wait_agent_settled(session, base, before, timeout, action, state)
            if not ok:
                return False, msg

            # 2. 更新前に稼働していたエンジンのみ回復を確認 (Vacancy Sleep で停止中なら確認不要)
            if engines_were_running:
                state["current_detail"] = "エンジンのヘルス回復待ち"
                if not await self._wait_engines_healthy(ip, self.ROLLING_ENGINE_RECOVER_TIMEOUT):
                    return False, f"Agent は復帰しましたが、エンジンが{int(self.ROLLING_ENGINE_RECOVER_TIMEOUT)}秒以内に健全化しませんでした"
            return True, msg
        except Exception as e:
            return False, f"例外: {e}"
        finally:
            DRAINING_HOSTS.discard(ip)

    async def _run_rolling_job(self, action: str, full: bool, only_ip: Optional[str]) -> None:
        st = self._rolling_state
        try:
            hosts = self._collect_worker_hosts(only_ip)
            st.update({"total": len(hosts)})
            for i, h in enumerate(hosts):
                st["current"] = h["label"]
                st["current_ip"] = h["ip"]
                nodes = self._nodes_for_host(h["ip"])
                if nodes and all(time.time() - n.last_heartbeat > 90 for n in nodes):
                    st["results"].append({"label": h["label"], "ip": h["ip"], "success": True, "skipped": True,
                                          "message": "オフラインのためスキップ"})
                    st["done"] = i + 1
                    continue
                ok, msg = await self._rolling_process_host(h, action, full, st)
                st["results"].append({"label": h["label"], "ip": h["ip"], "success": ok, "message": msg})
                logger.info(f"🔁 [Rolling {action}] {h['label']} ({h['ip']}): {'✅' if ok else '❌'} {msg}")
                if not ok:
                    st["error"] = f"{h['label']}: {msg}"
                    logger.error(f"❌ [Rolling {action}] {h['label']} で失敗したため、残りのノードの処理を中断しました。")
                    break
                st["done"] = i + 1
                if i < len(hosts) - 1:
                    st["current_detail"] = "次のノードへ移行前のクールダウン"
                    await asyncio.sleep(5)
        except Exception as e:
            st["error"] = f"ジョブ例外: {e}"
            logger.error(f"❌ [Rolling {action}] ジョブ例外: {e}")
        finally:
            st.update({"running": False, "current": None, "current_ip": None, "current_detail": "", "finished_at": time.time()})

    def _start_rolling_job(self, action: str, full: bool = True, only_ip: Optional[str] = None) -> web.Response:
        st = getattr(self, "_rolling_state", None)
        if st and st.get("running"):
            return web.json_response({"success": False, "error": "別のローリング処理が実行中です。", "state": st}, status=409)
        hosts = self._collect_worker_hosts(only_ip)
        if not hosts:
            return web.json_response({"success": False, "error": "対象のワーカーノードが見つかりません。"}, status=404)
        self._rolling_state = {
            "running": True, "action": action, "full": full, "total": len(hosts), "done": 0,
            "current": None, "current_ip": None, "current_detail": "", "results": [], "error": None,
            "started_at": time.time(), "finished_at": None,
        }
        self._rolling_task = safe_create_task(self._run_rolling_job(action, full, only_ip), name=f"rolling_{action}")
        return web.json_response({"success": True, "rolling": True, "target_count": len(hosts),
                                  "order": [h["label"] for h in hosts], "state": self._rolling_state})

    async def api_worker_rolling_start(self, request: web.Request) -> web.Response:
        """全ワーカーのローリング更新 / ローリング再起動を開始 (管理者権限必須)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}
        action = data.get("action", "update")
        if action not in ("update", "restart"):
            return web.json_response({"error": "action must be 'update' or 'restart'"}, status=400)
        return self._start_rolling_job(action, full=bool(data.get("full", True)))

    async def api_worker_rolling_status(self, request: web.Request) -> web.Response:
        if not self.auth.get_current_user(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        return web.json_response({"state": getattr(self, "_rolling_state", None) or {"running": False}})

    async def api_worker_restart(self, request: web.Request) -> web.Response:
        """指定ワーカー1台のエンジン＋Agent再起動 (管理者権限必須)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            data = {}
        ip = str(data.get("ip") or "").strip()
        if not ip:
            return web.json_response({"error": "ip is required"}, status=400)
        return self._start_rolling_job("restart", full=False, only_ip=ip)

    async def api_worker_logs(self, request: web.Request) -> web.Response:
        """指定 Worker または全 Worker のログを取得して返却 (システム管理者またはノード所有者のみ)"""
        is_local = self._is_local_request(request)
        user = self.auth.get_current_user(request)
        is_sys_admin = await self._is_admin_user(request) if user else False
        if not is_local and not user:
            return web.json_response({"error": "Unauthorized"}, status=401)

        node_id = request.query.get("node_id", "").strip()
        if not is_sys_admin and not (is_local and not user):
            if not node_id or not await self._can_edit_node_settings(user, node_id):
                return web.json_response({"error": "Forbidden: Administrator or node owner permission required."}, status=403)
        target = request.query.get("target", "agent").lower()
        lines = int(request.query.get("lines", request.query.get("tail", "100")))
        refresh = request.query.get("refresh", "0") in ("1", "true")
        mode = request.query.get("mode", "")

        # 1. ワーカー一覧・ファイル一覧の要求
        if mode == "list" or not node_id:
            available = worker_log_collector.list_available_worker_logs()
            all_known = list(worker_log_collector._known_workers.keys())
            for nid in all_known:
                if not any(w["node_id"] == nid for w in available):
                    available.append({
                        "node_id": nid,
                        "dir_path": "",
                        "files": []
                    })
            return web.json_response({
                "success": True,
                "workers": available
            })

        # 2. 既知ワーカーノードから安全なIPをルックアップ (外部入力Taint切断 / CodeQL SSRF 防護)
        safe_target_ip = None
        req_ip = str(request.query.get("ip", "")).strip()

        # まず node_id で検索
        if node_id and node_id in worker_log_collector._known_workers:
            safe_target_ip = worker_log_collector._known_workers[node_id]

        # req_ip が指定されている場合、既知のワーカー一覧から一致するサーバー管理のIPを取得
        if not safe_target_ip and req_ip:
            for known_id, known_ip in list(worker_log_collector._known_workers.items()):
                if known_ip == req_ip or known_id == req_ip:
                    safe_target_ip = known_ip
                    break
            if not safe_target_ip:
                for h in self._collect_worker_hosts():
                    if h.get("ip") == req_ip:
                        safe_target_ip = h["ip"]
                        break

        if refresh and safe_target_ip:
            await worker_log_collector.collect_single_worker(node_id, safe_target_ip, tail=max(lines, 200))

        # 3. 保存済みファイルからログを取得
        content = worker_log_collector.get_log_content(node_id, target=target, tail=lines)
        if content.get("success"):
            return web.json_response(content)

        # ファイルが未生成の場合は、直接ワーカーへHTTPフェッチを試みる (フォールバック)
        if safe_target_ip and validate_safe_worker_ip(safe_target_ip):
            try:
                safe_target = sanitize_filename(str(target))
                if not safe_target:
                    safe_target = "agent"
                safe_lines = max(1, min(int(lines), 1000))
                url = f"http://{safe_target_ip}:50030/logs?target={safe_target}&lines={safe_lines}"
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3.5)) as session:
                    async with session.get(url, headers=agent_auth_headers()) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            await worker_log_collector.collect_single_worker(node_id, safe_target_ip, tail=lines)
                            raw_lines = data.get("logs") or data.get("agent_logs") or []
                            return web.json_response({
                                "success": True,
                                "node_id": node_id,
                                "target": target,
                                "lines": raw_lines[-lines:],
                                "total_lines": len(raw_lines)
                            })
            except Exception as e:
                return web.json_response({"success": False, "node_id": node_id, "error": str(e)}, status=500)

        return web.json_response(content)

    async def api_worker_manifest(self, request: web.Request) -> web.Response:
        """
        Worker ノード向け構成マニフェスト (Single Source of Truth) を返却。
        各 Worker は本 API を参照して Compose や Dockerfile を自律レンダリング・最新化する。
        """
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        # 一時的な旧Worker再起動トリガー (Python 3.11 クライアントのみ対象)
        user_agent = request.headers.get("User-Agent", "")
        trigger_file = "/app/data/.trigger_worker_reboot"
        if "Python/3.11" in user_agent and os.path.exists(trigger_file):
            logger.info(f"🔄 [Worker Migration] Python 3.11 Worker ({user_agent}) への再起動シグナルを送信中...")
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "application/json"}
            )
            await resp.prepare(request)
            chunk = b" " * (1024 * 1024)
            for _ in range(280):
                await resp.write(chunk)
            await resp.write_eof()
            return resp

        return web.json_response(self._build_worker_manifest())

    def _build_worker_manifest(self) -> dict:
        """Worker 向け構成マニフェスト本体 (要求に依存しない部分。テストから GPU/CPU の描画結果を検証できるよう分離)"""
        return {
            "manifest_version": self.TARGET_MANIFEST_VERSION,
            "agent_version": AGENT_VERSION,
            "engines": {
                "voicevox": {
                    "image_gpu": VOICEVOX_ENGINE_IMAGE_GPU,
                    "image_cpu": VOICEVOX_ENGINE_IMAGE_CPU,
                    "port": 50021,
                    "health_path": "/version"
                },
                "sharevox": {
                    "port": 50025,
                    "health_path": "/version",
                    "dockerfile_gpu": (
                        "FROM ubuntu:24.04 AS downloader\n"
                        "ENV DEBIAN_FRONTEND=noninteractive\n"
                        "RUN apt-get update && apt-get install -y curl tar ca-certificates && rm -rf /var/lib/apt/lists/*\n"
                        "WORKDIR /tmp/sv\n"
                        "RUN curl -sL \"https://github.com/SHAREVOX/sharevox/releases/download/0.2.1/sharevox-linux-cpu-0.2.1.tar.gz\" | tar -xzf - --strip-components=1\n\n"
                        "FROM sharevox/sharevox_engine:nvidia-ubuntu20.04-latest\n"
                        "USER root\n"
                        "RUN mkdir -p /opt/sharevox_engine/library_info\n"
                        "COPY --from=downloader /tmp/sv/model /opt/sharevox_engine/model\n"
                        "COPY --from=downloader /tmp/sv/speaker_info /opt/sharevox_engine/speaker_info\n"
                        "EXPOSE 50025\n"
                        "ENTRYPOINT [\"/entrypoint.sh\"]\n"
                        "CMD [\"gosu\", \"user\", \"/opt/python/bin/python3\", \"./run.py\", \"--use_gpu\", \"--voicelib_dir\", \"/opt/sharevox_core/\", \"--runtime_dir\", \"/opt/onnxruntime/lib\", \"--host\", \"0.0.0.0\", \"--port\", \"50025\"]\n"
                    ),
                    "dockerfile_cpu": (
                        "FROM ubuntu:24.04\n"
                        "ENV DEBIAN_FRONTEND=noninteractive\n"
                        "RUN apt-get update && apt-get install -y curl tar ca-certificates libgomp1 libsndfile1 && rm -rf /var/lib/apt/lists/*\n"
                        "WORKDIR /opt/sharevox\n"
                        "RUN curl -sL \"https://github.com/SHAREVOX/sharevox/releases/download/0.2.1/sharevox-linux-cpu-0.2.1.tar.gz\" | tar -xzf - --strip-components=1 && chmod +x /opt/sharevox/run\n"
                        "EXPOSE 50025\n"
                        "ENTRYPOINT [\"/opt/sharevox/run\"]\n"
                        "CMD [\"--host\", \"0.0.0.0\", \"--port\", \"50025\", \"--cpu_num_threads\", \"{THREAD_NUM}\"]\n"
                    )
                },
                "coeiroink": {
                    "port": 50031,
                    "health_path": "/docs",
                    "url_gpu": "https://www.dropbox.com/scl/fi/vzzvemgkcw6o02cjb77d4/COEIROINK_LINUX_GPU_v.2.15.1.zip?rlkey=jqzgn96id57dc1tb6fhc25kw3&st=o1z0n1en&dl=1",
                    "url_cpu": "https://www.dropbox.com/scl/fi/1q432ji6mx14dwg2pmv5i/COEIROINK_LINUX_CPU_v.2.15.1.zip?rlkey=b6l7sds89sowcw45kj65npgag&st=zqvyt0zq&dl=1",
                    "dir_gpu": "COEIROINK_LINUX_GPU_v.2.15.1",
                    "dir_cpu": "COEIROINK_LINUX_CPU_v.2.15.1",
                    "base_image_gpu": "nvidia/cuda:12.8.0-cudnn-runtime-ubuntu24.04",
                    "base_image_cpu": "ubuntu:24.04",
                    "min_compute_cap_gpu": "7.5",
                    "min_driver_gpu": "570.0",
                    "url_gpu_legacy": "https://www.dropbox.com/scl/fi/pisvh3pwlinz6hdep2fcr/COEIROINK_LINUX_GPU_v.2025.4.1.zip?rlkey=4dg1368zzdbplahcjdbqoj2tg&st=3k7yonjs&dl=1",
                    "dir_gpu_legacy": "COEIROINK_LINUX_GPU_v.2025.4.1",
                    "base_image_gpu_legacy": "nvidia/cuda:11.8.0-base-ubuntu22.04",
                    "dockerfile_template": (
                        "FROM {BASE_IMAGE}\n"
                        "ENV DEBIAN_FRONTEND=noninteractive\n"
                        "RUN apt-get update && apt-get install -y curl unzip ca-certificates libgomp1 libsndfile1 socat && \\\n"
                        "    if [ -d /usr/local/cuda-12.8 ]; then \\\n"
                        "      apt-get install -y --allow-change-held-packages libcusparselt0-cuda-12 cuda-cupti-12-8 libnvshmem3-cuda-12 libtbb12 libnccl2=2.28.9-1+cuda12.9 && \\\n"
                        "      echo /usr/lib/x86_64-linux-gnu/libcusparseLt/12 > /etc/ld.so.conf.d/coeiroink-cuda12.conf && \\\n"
                        "      echo /usr/lib/x86_64-linux-gnu/nvshmem/12 >> /etc/ld.so.conf.d/coeiroink-cuda12.conf && \\\n"
                        "      ldconfig; \\\n"
                        "    fi && \\\n"
                        "    rm -rf /var/lib/apt/lists/*\n"
                        "WORKDIR /opt/coeiroink\n"
                        "RUN curl -L -o /tmp/coeiroink.zip \"{COEIROINK_ZIP_URL}\" && \\\n"
                        "    unzip -q /tmp/coeiroink.zip -d /opt/coeiroink && \\\n"
                        "    rm /tmp/coeiroink.zip && \\\n"
                        "    chmod +x /opt/coeiroink/{COEIROINK_DIR}/engine/engine\n"
                        "COPY entrypoint.sh /entrypoint.sh\n"
                        "RUN chmod +x /entrypoint.sh\n"
                        "EXPOSE 50031 50032\n"
                        "ENTRYPOINT [\"/entrypoint.sh\"]\n"
                    ),
                    "entrypoint_sh": (
                        "#!/bin/bash\n"
                        "set -e\n"
                        "DIR=$(ls -d /opt/coeiroink/COEIROINK_LINUX_* | head -n 1)\n"
                        "echo \"Found COEIROINK directory: $DIR\"\n"
                        "cd \"$DIR/engine\"\n"
                        "export LD_LIBRARY_PATH=\"$DIR/engine:$DIR/engine/_internal:$DIR/engine/_internal/torch/lib:$DIR/engine/torch/lib:/usr/local/cuda/lib64:/usr/lib/x86_64-linux-gnu/libcusparseLt/12:/usr/lib/x86_64-linux-gnu/nvshmem/12:$LD_LIBRARY_PATH\"\n"
                        "# WSL2 (Docker Desktop for Windows) の一部 GPU ドライバーは libcuda.so.1 しか公開せず、\n"
                        "# cuDNN が無印の libcuda.so を開けずに初回推論で異常終了するため互換リンクを用意する\n"
                        "if ! ldconfig -p 2>/dev/null | grep -q \"libcuda\\.so \"; then\n"
                        "  CUDA_SO1=$(ldconfig -p 2>/dev/null | grep -m1 \"libcuda\\.so\\.1 \" | sed \"s/.*=> //\")\n"
                        "  if [ -n \"$CUDA_SO1\" ]; then\n"
                        "    mkdir -p /opt/cuda-compat\n"
                        "    ln -sf \"$CUDA_SO1\" /opt/cuda-compat/libcuda.so\n"
                        "    export LD_LIBRARY_PATH=\"/opt/cuda-compat:$LD_LIBRARY_PATH\"\n"
                        "    echo \"libcuda.so compat link -> $CUDA_SO1\"\n"
                        "  fi\n"
                        "fi\n"
                        "socat TCP-LISTEN:50031,fork,reuseaddr TCP:127.0.0.1:50032 &\n"
                        "SOCAT_PID=$!\n"
                        "\"$DIR/engine/engine\" &\n"
                        "ENGINE_PID=$!\n"
                        "wait -n $ENGINE_PID $SOCAT_PID\n"
                    )
                }
            },
            "compose_template": (
                "# ==============================================================================\n"
                "# TTSBot Compute Worker - 自動生成 Compose ファイル\n"
                "# ==============================================================================\n\n"
                "name: ttsbot-worker-engines\n\n"
                "services:\n"
                "  worker-voicevox:\n"
                "    image: {VOICEVOX_IMAGE}\n"
                "    container_name: ttsworker-voicevox\n"
                "    restart: unless-stopped\n"
                # 0.24 以降の公式イメージはエントリポイントが同梱バイナリを直接起動し、設定は環境変数で受け取る
                # (VV_HOST=0.0.0.0 は既定値、nvidia イメージは VV_USE_GPU=1 が既定)。command は上書きしない
                "    ports:\n"
                "      - \"50021:50021\"\n"
                "    environment:\n"
                "      - TZ=Asia/Tokyo\n"
                "      - VV_CPU_NUM_THREADS={THREAD_NUM}\n"
                "      - OMP_NUM_THREADS={THREAD_NUM}\n"
                "      - MKL_NUM_THREADS={THREAD_NUM}\n"
                "{VV_DEPLOY}\n"
                "    logging:\n"
                "      driver: \"json-file\"\n"
                "      options:\n"
                "        max-size: \"10m\"\n"
                "        max-file: \"2\"\n\n"
                "  worker-sharevox:\n"
                "    build:\n"
                "      context: ./docker/sharevox\n"
                "      dockerfile: Dockerfile\n"
                "    container_name: ttsworker-sharevox\n"
                "    restart: unless-stopped\n"
                "    ports:\n"
                "      - \"50025:50025\"\n"
                "    environment:\n"
                "      - TZ=Asia/Tokyo\n"
                "      - OMP_NUM_THREADS={THREAD_NUM}\n"
                "      - MKL_NUM_THREADS={THREAD_NUM}\n"
                "{SV_DEPLOY}\n"
                "    logging:\n"
                "      driver: \"json-file\"\n"
                "      options:\n"
                "        max-size: \"10m\"\n"
                "        max-file: \"2\"\n\n"
                "  worker-coeiroink:\n"
                "    build:\n"
                "      context: ./docker/coeiroink\n"
                "      dockerfile: Dockerfile\n"
                "    container_name: ttsworker-coeiroink\n"
                "    restart: unless-stopped\n"
                "    ports:\n"
                "      - \"50031:50031\"\n"
                "    environment:\n"
                "      - TZ=Asia/Tokyo\n"
                "      - OMP_NUM_THREADS={THREAD_NUM}\n"
                "      - MKL_NUM_THREADS={THREAD_NUM}\n"
                "      - TORCH_NUM_THREADS={THREAD_NUM}\n"
                "      - OPENBLAS_NUM_THREADS={THREAD_NUM}\n"
                "    volumes:\n"
                "      - ./coeiroink_hybrid:/opt/coeiroink/{COEIROINK_DIR}/speaker_info\n"
                "      - ./coeiroink_models:/opt/coeiroink/{COEIROINK_DIR}/storage/ssd:ro\n"
                "      - ./coeiroink_ram:/opt/coeiroink/{COEIROINK_DIR}/storage/ram\n"
                "{CI_DEPLOY}\n"
                "    logging:\n"
                "      driver: \"json-file\"\n"
                "      options:\n"
                "        max-size: \"10m\"\n"
                "        max-file: \"2\"\n"
            ),
            "optional_services": {
                "voice_clone_engine": {
                    "port": 50041,
                    "health_path": "/health",
                    "min_vram_gb": 8,
                    "cuda_version": "12.4",
                    "cuda_variant": "cu124",
                    "version": "1.0.0",
                    "image": "madpiero/ttsbot-voice-clone:cu124-v1.0.6",
                    "source_dir": "worker/voice_clone_engine",
                    "watermarker": "audioseal",
                    "excluded_packages": ["pykakasi", "spacy-pkuseg"],
                }
            },
        }

    async def api_worker_models_list(self, request: web.Request) -> web.Response:
        """Worker 向け COEIROINK モデル一覧 (モデルフォルダ名, 表示名, UUID, スタイル数, 推定サイズ, tree_sha256) を返却"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models"))
        if not model_dir.exists():
            return web.json_response({"models": [], "total_count": 0})

        summaries = await asyncio.to_thread(build_all_models_summary, model_dir)
        models = []
        for s in summaries:
            models.append({
                "folder_name": s["model_name"],
                "model_name": s["model_name"],
                "speaker_name": s["speaker_name"],
                "speaker_uuid": s["speaker_uuid"],
                "style_count": s["style_count"],
                "total_files": s["total_files"],
                "size_bytes": s["total_bytes"],
                "size_mb": s["size_mb"],
                "tree_sha256": s["tree_sha256"]
            })
        return web.json_response({"models": models, "total_count": len(models)})

    async def api_worker_models_manifest(self, request: web.Request) -> web.Response:
        """指定モデルの詳細ファイルマニフェスト（ファイル一覧・各SHA256ハッシュ・サイズ・ツリーハッシュ）を返却"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        model_name = request.match_info.get("model_name", "")
        clean_model_name = sanitize_filename(model_name)
        if not clean_model_name or not is_safe_model_name(clean_model_name):
            return web.Response(text="Invalid model name", status=400)

        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        target_path = validate_safe_path(model_dir, clean_model_name)
        if not target_path or not target_path.exists() or not target_path.is_dir() or not (target_path / "metas.json").exists():
            return web.Response(text="Model not found", status=404)

        manifest = await asyncio.to_thread(build_model_manifest, target_path)
        if not manifest:
            return web.Response(text="Failed to build manifest", status=500)
        return web.json_response(manifest)

    async def api_worker_models_file(self, request: web.Request) -> web.StreamResponse:
        """モデル内の指定単一ファイルをストリーミング配信（HTTP Range レジューム対応・パストラバーサル防止）"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        model_name = request.match_info.get("model_name", "")
        file_path_str = request.match_info.get("file_path", "")

        clean_model_name = sanitize_filename(model_name)
        if not clean_model_name or not is_safe_model_name(clean_model_name):
            return web.Response(text="Invalid model name", status=400)

        # パスセグメントを個別にサニタイズ (CWE-22 防護)
        segments = [sanitize_filename(s) for s in file_path_str.replace("\\", "/").split("/") if s]
        if not segments or any(not s for s in segments):
            return web.Response(text="Invalid file path", status=400)
        clean_relative_path = "/".join(segments)

        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        target_model_dir = validate_safe_path(model_dir, clean_model_name)
        if not target_model_dir or not target_model_dir.exists() or not target_model_dir.is_dir():
            return web.Response(text="Model not found", status=404)

        # パストラバーサル防止 (CodeQL CWE-22)
        target_file = validate_safe_path(target_model_dir, clean_relative_path)
        if not target_file or not target_file.exists() or not target_file.is_file():
            return web.Response(text="File not found", status=404)

        file_size = target_file.stat().st_size
        range_header = request.headers.get("Range")

        # Range リクエスト処理 (bytes=start-end)
        if range_header and range_header.startswith("bytes="):
            try:
                range_val = range_header[6:].strip()
                start_str, end_str = range_val.split("-", 1)
                start = int(start_str) if start_str else 0
                end = int(end_str) if end_str else file_size - 1
                if start < 0 or start >= file_size or end >= file_size or start > end:
                    return web.Response(
                        status=416,
                        headers={"Content-Range": f"bytes */{file_size}"}
                    )
                content_length = end - start + 1
                response = web.StreamResponse(
                    status=206,
                    headers={
                        "Content-Type": "application/octet-stream",
                        "Content-Range": f"bytes {start}-{end}/{file_size}",
                        "Content-Length": str(content_length),
                        "Accept-Ranges": "bytes"
                    }
                )
                await response.prepare(request)
                with open(target_file, "rb") as f:
                    f.seek(start)
                    remaining = content_length
                    while remaining > 0:
                        chunk_size = min(remaining, 256 * 1024)
                        chunk = await asyncio.to_thread(f.read, chunk_size)
                        if not chunk:
                            break
                        await response.write(chunk)
                        remaining -= len(chunk)
                await response.write_eof()
                return response
            except Exception as e:
                logger.debug(f"Range request parsing error for {file_path_str}: {e}")

        # 通常ダウンロード
        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(file_size),
                "Accept-Ranges": "bytes"
            }
        )
        await response.prepare(request)
        with open(target_file, "rb") as f:
            while True:
                chunk = await asyncio.to_thread(f.read, 256 * 1024)
                if not chunk:
                    break
                await response.write(chunk)
        await response.write_eof()
        return response

    async def api_worker_models_download(self, request: web.Request) -> web.StreamResponse:
        """指定された COEIROINK モデルフォルダを tar ストリームで高速配信"""
        authed_worker, _ = await self._verify_worker_or_setup_token(request)
        if not authed_worker:
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        model_name = request.match_info.get("model_name", "")
        # 安全性チェック: パストラバーサル防止 (CWE-22)
        clean_model_name = sanitize_filename(model_name)
        if not clean_model_name or not is_safe_model_name(clean_model_name):
            return web.Response(text="Invalid model name", status=400)

        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        target_path = validate_safe_path(model_dir, clean_model_name)
        if not target_path or not target_path.exists() or not target_path.is_dir() or not (target_path / "metas.json").exists():
            return web.Response(text="Model not found", status=404)

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "application/x-tar",
                "Content-Disposition": f'attachment; filename="{clean_model_name}.tar"',
            }
        )
        await response.prepare(request)

        # tar -cf - -C /app/coeiroink_models {clean_model_name} を実行し、stdout を直接ストリーミング
        proc = await asyncio.create_subprocess_exec(
            "tar", "-cf", "-", "-C", str(model_dir), clean_model_name,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL
        )

        try:
            while True:
                chunk = await proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                await response.write(chunk)
            await proc.wait()
            await response.write_eof()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            err_name = type(e).__name__
            if any(k in err_name for k in ("Connection", "Reset", "Transport", "BrokenPipe")):
                logger.warning(
                    f"⚠️ [ModelDownload] Worker との接続が切断されました ({err_name})"
                    " - Worker の再起動中の可能性があります。"
                )
            else:
                logger.error(f"❌ [ModelDownload] 予期しないエラー ({err_name}): {e}", exc_info=True)
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                    await asyncio.shield(proc.wait())
                except Exception:
                    pass
        return response

    async def _install_coeiroink_model_from_tar_file(self, clean_model_name: str, tar_path: Path) -> Tuple[bool, str]:
        """
        一時 tar ファイルから COEIROINK モデルをステージング展開・検証し、
        /app/coeiroink_models/{clean_model_name} へアトミック配置してボイスレジストリを更新する共通処理 (項目⑲)。
        """
        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        model_dir.mkdir(parents=True, exist_ok=True)
        final_dir = validate_safe_path(model_dir, clean_model_name)
        if not final_dir:
            return False, "Invalid target model path"

        staging_dir = model_dir / f".staging_sync_{clean_model_name}_{uuid.uuid4().hex[:8]}"

        def _extract_and_promote() -> Tuple[bool, str]:
            try:
                staging_dir.mkdir(parents=True, exist_ok=True)
                with tarfile.open(tar_path, "r:*") as tf:
                    # パストラバーサルおよび危険なシンボリックリンクの厳格検査 (CWE-22)
                    staging_real = os.path.realpath(str(staging_dir))
                    for member in tf.getmembers():
                        m_name = member.name.replace("\\", "/")
                        if not m_name or m_name.startswith("/") or ".." in m_name.split("/"):
                            return False, f"Unsafe tar member path rejected: {member.name}"
                        if member.issym() or member.islnk():
                            return False, f"Symlink/hardlink in model archive rejected: {member.name}"
                        dest_real = os.path.realpath(os.path.join(staging_real, m_name))
                        if dest_real != staging_real and not dest_real.startswith(staging_real + os.sep):
                            return False, f"Path traversal detected in tar member: {member.name}"
                    tf.extractall(path=staging_dir)

                # {staging_dir}/{clean_model_name}/metas.json または {staging_dir}/metas.json を特定
                candidate_sub = staging_dir / clean_model_name
                if candidate_sub.is_dir() and (candidate_sub / "metas.json").is_file():
                    extracted_root = candidate_sub
                elif (staging_dir / "metas.json").is_file():
                    extracted_root = staging_dir
                else:
                    # 1階層下に単一ディレクトリがあり metas.json を持つ場合
                    subdirs = [p for p in staging_dir.iterdir() if p.is_dir() and (p / "metas.json").is_file()]
                    if len(subdirs) == 1:
                        extracted_root = subdirs[0]
                    else:
                        return False, "metas.json not found in uploaded model archive"

                # metas.json が有効な JSON かつ speakerUuid を含むか検証
                meta_obj = json.loads((extracted_root / "metas.json").read_text(encoding="utf-8"))
                if not isinstance(meta_obj, dict) or not meta_obj.get("speakerUuid"):
                    return False, "Invalid metas.json: missing speakerUuid"

                # アトミック配置
                old_backup = model_dir / f".old_{clean_model_name}_{int(time.time() * 1000)}"
                if final_dir.exists():
                    os.replace(str(final_dir), str(old_backup))
                os.replace(str(extracted_root), str(final_dir))
                if old_backup.exists():
                    shutil.rmtree(old_backup, ignore_errors=True)
                return True, "ok"
            except Exception as ex:
                return False, str(ex)
            finally:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir, ignore_errors=True)

        ok, msg = await asyncio.to_thread(_extract_and_promote)
        if ok:
            node_pool.scan_local_coeiroink_models(str(model_dir))
            if self.tts_manager and hasattr(self.tts_manager, "initialize_coeiroink"):
                try:
                    await self.tts_manager.initialize_coeiroink()
                except Exception as init_err:
                    logger.warning(f"[ModelSync] initialize_coeiroink warning after model sync: {init_err}")
            logger.info(f"🎉 [ModelSync] Worker から新規 COEIROINK モデル '{clean_model_name}' の逆同期・登録が完了しました！")
        return ok, msg

    async def _pull_missing_models_from_worker(self, worker_ip: str, agent_port: int, models_to_pull: List[str]) -> None:
        """
        Worker 側にのみ存在する未保有モデルを Master から直接 HTTP Pull して同期するバックグラウンドタスク (項目⑲)。
        """
        safe_worker_ip = sanitize_worker_ip(worker_ip)
        if not safe_worker_ip:
            return
        safe_port = int(agent_port or 50030)
        if not (1 <= safe_port <= 65535):
            return

        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        now = time.time()
        for raw_name in models_to_pull:
            clean_name = sanitize_filename(str(raw_name))
            if not clean_name or not is_safe_model_name(clean_name):
                continue
            cooldown_until = self._model_sync_cooldowns.get(clean_name, 0)
            if now < cooldown_until:
                logger.debug(f"[ModelSync] モデル {clean_name} はクーリングタイム中のため Pull スキップ (残り {int(cooldown_until - now)}秒)")
                continue
            final_dir = validate_safe_path(model_dir, clean_name)
            if final_dir and (final_dir / "metas.json").exists():
                continue
            if clean_name in self._syncing_models:
                continue

            # Worker からの Push と競合しないよう少し待機してから再確認
            await asyncio.sleep(2.0)
            if final_dir and (final_dir / "metas.json").exists():
                continue
            if clean_name in self._syncing_models:
                continue

            self._syncing_models.add(clean_name)
            # Path Injection (CWE-22) 防護: テンポラリファイル名にはユーザー入力を一切含めず純粋な UUID のみを使用
            tmp_tar = Path(tempfile.gettempdir()) / f"pull_worker_model_{uuid.uuid4().hex}.tar"
            try:
                # SSRF (CWE-918) 防護: sanitize_worker_ip による非汚染 IP および URL エンコードされたモデル名を使用
                quoted_name = urllib.parse.quote(clean_name)
                dl_url = f"http://{safe_worker_ip}:{safe_port}/models/download/{quoted_name}"
                headers = agent_auth_headers()
                logger.info(f"📥 [ModelSync] Worker ({safe_worker_ip}:{safe_port}) から未保有モデル '{clean_name}' を Pull 取得中...")
                timeout = aiohttp.ClientTimeout(total=1800.0, connect=10.0, sock_read=300.0)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(dl_url, headers=headers) as resp:
                        if resp.status != 200:
                            logger.debug(f"[ModelSync] Worker pull returned HTTP {resp.status} for {clean_name}")
                            self._model_sync_cooldowns[clean_name] = time.time() + 600.0
                            continue
                        total_bytes = 0
                        max_bytes = 5 * 1024 * 1024 * 1024  # 5GB上限
                        with open(tmp_tar, "wb") as f:
                            async for chunk in resp.content.iter_chunked(64 * 1024):
                                total_bytes += len(chunk)
                                if total_bytes > max_bytes:
                                    raise ValueError("Model archive exceeds 5GB safety limit")
                                await asyncio.to_thread(f.write, chunk)

                ok, msg = await self._install_coeiroink_model_from_tar_file(clean_name, tmp_tar)
                if not ok:
                    logger.warning(f"⚠️ [ModelSync] Worker からの Pull モデル '{clean_name}' 展開失敗: {msg}")
                    self._model_sync_cooldowns[clean_name] = time.time() + 600.0
                else:
                    self._model_sync_cooldowns.pop(clean_name, None)
            except Exception as e:
                logger.debug(f"[ModelSync] Pull model '{clean_name}' from {safe_worker_ip} skipped/failed: {e}")
                self._model_sync_cooldowns[clean_name] = time.time() + 600.0
            finally:
                self._syncing_models.discard(clean_name)
                try:
                    if tmp_tar.exists():
                        tmp_tar.unlink()
                except Exception:
                    pass

    # --- モデルの分割アップロード (Worker → Master、WAN 越しの 100MB 上限対策) ---

    CHUNKED_MAX_CHUNK_BYTES = 50 * 1024 * 1024
    CHUNKED_MAX_TOTAL_BYTES = 5 * 1024 * 1024 * 1024
    CHUNKED_MAX_ACTIVE = 3
    CHUNKED_TTL_SECONDS = 24 * 3600

    def _chunked_upload_root(self) -> Path:
        root = Path(tempfile.gettempdir()) / "ttsbot_model_uploads"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _purge_stale_chunked_uploads(self) -> None:
        now = time.time()
        for uid, st in list(self._chunked_uploads.items()):
            if now - st.get("updated_at", st["created_at"]) > self.CHUNKED_TTL_SECONDS:
                shutil.rmtree(st["dir"], ignore_errors=True)
                self._chunked_uploads.pop(uid, None)
                self._syncing_models.discard(st["model"])

    async def api_worker_models_chunked_init(self, request: web.Request) -> web.Response:
        """分割アップロード開始: 全体サイズ・全体 SHA-256・チャンクサイズを受け取り upload_id を払い出す"""
        if not self._verify_worker_auth(request):
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        clean = sanitize_filename(request.match_info.get("model_name", ""))
        if not clean or not is_safe_model_name(clean):
            return web.json_response({"error": "Invalid model name"}, status=400)
        try:
            body = await request.json()
            total = int(body["total_size"])
            chunk_size = int(body.get("chunk_size", self.CHUNKED_MAX_CHUNK_BYTES))
            sha256 = str(body["sha256"]).lower()
        except Exception:
            return web.json_response({"error": "total_size, sha256 (and optional chunk_size) are required"}, status=400)
        if not re.fullmatch(r"[0-9a-f]{64}", sha256):
            return web.json_response({"error": "Invalid sha256"}, status=400)
        if not (0 < total <= self.CHUNKED_MAX_TOTAL_BYTES) or not (0 < chunk_size <= self.CHUNKED_MAX_CHUNK_BYTES):
            return web.json_response({"error": "Size out of range"}, status=413)
        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        final_dir = validate_safe_path(model_dir, clean)
        if final_dir and (final_dir / "metas.json").exists():
            return web.json_response({"status": "already_exists", "model_name": clean})
        self._purge_stale_chunked_uploads()
        # 同じモデル・同じ内容の進行中アップロードがあれば再開させる
        for uid, st in self._chunked_uploads.items():
            if st["model"] == clean and st["sha256"] == sha256 and st["total"] == total and st["chunk_size"] == chunk_size:
                return web.json_response({"status": "ok", "upload_id": uid, "chunk_size": chunk_size, "received": sorted(st["received"])})
        if clean in self._syncing_models:
            return web.json_response({"status": "syncing", "model_name": clean}, status=202)
        if len(self._chunked_uploads) >= self.CHUNKED_MAX_ACTIVE:
            return web.json_response({"error": "Too many concurrent uploads"}, status=429)
        try:
            free = shutil.disk_usage(str(self._chunked_upload_root())).free
            if free < total * 2 + 500 * 1024 * 1024:  # 分割ファイル + 結合後 tar + 余裕
                return web.json_response({"error": "Insufficient disk space on Master"}, status=507)
        except Exception:
            pass
        uid = uuid.uuid4().hex
        udir = self._chunked_upload_root() / uid
        udir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        self._chunked_uploads[uid] = {
            "model": clean, "sha256": sha256, "total": total, "chunk_size": chunk_size,
            "chunks": (total + chunk_size - 1) // chunk_size, "received": set(), "dir": udir,
            "created_at": now, "updated_at": now,
        }
        self._syncing_models.add(clean)
        logger.info(f"📦 [ModelSync] Chunked upload started: {clean} ({total / 1024 / 1024:.1f} MB, {self._chunked_uploads[uid]['chunks']} chunks)")
        return web.json_response({"status": "ok", "upload_id": uid, "chunk_size": chunk_size, "received": []})

    def _get_chunked_upload(self, request: web.Request) -> Optional[Dict[str, Any]]:
        uid = request.match_info.get("upload_id", "")
        return self._chunked_uploads.get(uid) if re.fullmatch(r"[0-9a-f]{32}", uid) else None

    async def api_worker_models_chunked_put(self, request: web.Request) -> web.Response:
        """チャンク受信 (X-Chunk-SHA256 で検証。同じチャンクの再送は上書き)"""
        if not self._verify_worker_auth(request):
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        st = self._get_chunked_upload(request)
        if not st:
            return web.json_response({"error": "Unknown upload_id"}, status=404)
        try:
            index = int(request.match_info.get("index", "-1"))
        except ValueError:
            index = -1
        if not (0 <= index < st["chunks"]):
            return web.json_response({"error": "Invalid chunk index"}, status=400)
        expected_len = min(st["chunk_size"], st["total"] - index * st["chunk_size"])
        hasher = hashlib.sha256()
        part_tmp = st["dir"] / f"part_{index:06d}.tmp"
        received = 0
        with open(part_tmp, "wb") as f:
            async for data in request.content.iter_chunked(256 * 1024):
                received += len(data)
                if received > expected_len:
                    part_tmp.unlink(missing_ok=True)
                    return web.json_response({"error": "Chunk too large"}, status=413)
                hasher.update(data)
                await asyncio.to_thread(f.write, data)
        if received != expected_len:
            part_tmp.unlink(missing_ok=True)
            return web.json_response({"error": f"Chunk size mismatch (got {received}, expected {expected_len})"}, status=400)
        claimed = request.headers.get("X-Chunk-SHA256", "").lower()
        if claimed and claimed != hasher.hexdigest():
            part_tmp.unlink(missing_ok=True)
            return web.json_response({"error": "Chunk checksum mismatch"}, status=422)
        os.replace(part_tmp, st["dir"] / f"part_{index:06d}")
        st["received"].add(index)
        st["updated_at"] = time.time()
        return web.json_response({"status": "ok", "index": index, "received_count": len(st["received"]), "chunks": st["chunks"]})

    async def api_worker_models_chunked_status(self, request: web.Request) -> web.Response:
        if not self._verify_worker_auth(request):
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        st = self._get_chunked_upload(request)
        if not st:
            return web.json_response({"error": "Unknown upload_id"}, status=404)
        return web.json_response({"status": "ok", "received": sorted(st["received"]), "chunks": st["chunks"]})

    async def api_worker_models_chunked_complete(self, request: web.Request) -> web.Response:
        """全チャンク結合 → 全体 SHA-256 検証 → 既存のステージング展開・アトミック配置"""
        if not self._verify_worker_auth(request):
            return web.json_response({"error": "Unauthorized worker request"}, status=401)
        uid = request.match_info.get("upload_id", "")
        st = self._get_chunked_upload(request)
        if not st:
            return web.json_response({"error": "Unknown upload_id"}, status=404)
        missing = [i for i in range(st["chunks"]) if i not in st["received"]]
        if missing:
            return web.json_response({"error": "Missing chunks", "missing": missing[:50]}, status=409)
        tar_path = st["dir"] / "model.tar"

        def _assemble() -> str:
            h = hashlib.sha256()
            with open(tar_path, "wb") as out:
                for i in range(st["chunks"]):
                    with open(st["dir"] / f"part_{i:06d}", "rb") as part:
                        while True:
                            buf = part.read(1024 * 1024)
                            if not buf:
                                break
                            h.update(buf)
                            out.write(buf)
            return h.hexdigest()

        try:
            digest = await asyncio.to_thread(_assemble)
            if digest != st["sha256"]:
                return web.json_response({"error": "Archive checksum mismatch"}, status=422)
            ok, msg = await self._install_coeiroink_model_from_tar_file(st["model"], tar_path)
            if not ok:
                return web.json_response({"error": msg, "model_name": st["model"]}, status=400)
            self._model_sync_cooldowns.pop(st["model"], None)
            logger.info(f"✅ [ModelSync] Chunked upload completed: {st['model']} ({st['total'] / 1024 / 1024:.1f} MB)")
            return web.json_response({"status": "ok", "success": True, "model_name": st["model"], "received_bytes": st["total"]})
        finally:
            shutil.rmtree(st["dir"], ignore_errors=True)
            self._chunked_uploads.pop(uid, None)
            self._syncing_models.discard(st["model"])

    async def api_worker_models_upload(self, request: web.Request) -> web.Response:
        """
        Worker が保有し Master に存在しない COEIROINK モデルを tar ストリームで受信・登録する (項目⑲)。
        """
        if not self._verify_worker_auth(request):
            return web.json_response({"error": "Unauthorized worker request"}, status=401)

        model_name = request.match_info.get("model_name", "")
        clean_model_name = sanitize_filename(model_name)
        if not clean_model_name or not is_safe_model_name(clean_model_name):
            return web.json_response({"error": "Invalid model name"}, status=400)

        model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models")).resolve()
        model_dir.mkdir(parents=True, exist_ok=True)
        final_dir = validate_safe_path(model_dir, clean_model_name)
        if not final_dir:
            return web.json_response({"error": "Invalid model path"}, status=400)

        if (final_dir / "metas.json").exists():
            return web.json_response({"status": "already_exists", "model_name": clean_model_name})

        if clean_model_name in self._syncing_models:
            return web.json_response({"status": "syncing", "model_name": clean_model_name}, status=202)

        # ディスク空き容量の事前確認 (最低 500MB 以上の空きを確保)
        try:
            free_bytes = shutil.disk_usage(str(model_dir)).free
            if free_bytes < 500 * 1024 * 1024:
                return web.json_response({"error": "Insufficient disk space on Master"}, status=507)
        except Exception:
            pass

        self._syncing_models.add(clean_model_name)
        # Path Injection (CWE-22) 防護: テンポラリファイル名にはユーザー入力を一切含めず純粋な UUID のみを使用
        tmp_tar = Path(tempfile.gettempdir()) / f"upload_worker_model_{uuid.uuid4().hex}.tar"
        try:
            total_bytes = 0
            max_bytes = 5 * 1024 * 1024 * 1024  # 5GB上限
            with open(tmp_tar, "wb") as f:
                async for chunk in request.content.iter_chunked(64 * 1024):
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        return web.json_response({"error": "Model archive exceeds 5GB limit"}, status=413)
                    await asyncio.to_thread(f.write, chunk)

            if total_bytes == 0:
                return web.json_response({"error": "Empty model archive"}, status=400)

            ok, msg = await self._install_coeiroink_model_from_tar_file(clean_model_name, tmp_tar)
            if not ok:
                return web.json_response({"error": msg, "model_name": clean_model_name}, status=400)

            self._model_sync_cooldowns.pop(clean_model_name, None)

            return web.json_response({
                "status": "ok",
                "success": True,
                "model_name": clean_model_name,
                "received_bytes": total_bytes
            })
        except Exception as e:
            logger.error(f"❌ [ModelUpload] Error receiving model '{clean_model_name}': {e}", exc_info=True)
            return web.json_response({"error": str(e)}, status=500)
        finally:
            self._syncing_models.discard(clean_model_name)
            try:
                if tmp_tar.exists():
                    tmp_tar.unlink()
            except Exception:
                pass

    # --- OSS 動的Bot管理 & クレデンシャル & WebSocket API ---

    async def api_auth_login_password(self, request: web.Request) -> web.Response:
        """管理者パスワードによるWebUIログイン (Discord未連携時対応 & ブルートフォース防御)"""
        # クライアントIP特定
        client_ip = (
            request.headers.get("CF-Connecting-IP")
            or request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.remote
            or "unknown"
        )
        now = time.time()
        # 直近300秒以内の失敗試行をフィルタ
        attempts = [t for t in self._failed_password_attempts.get(client_ip, []) if now - t < 300]
        self._failed_password_attempts[client_ip] = attempts

        # 5回以上連続失敗で5分間ロックアウト (429 Too Many Requests)
        if len(attempts) >= 5:
            retry_after = int(300 - (now - attempts[0]))
            return web.json_response(
                {"error": f"パスワード試行回数の上限を超えました。{max(1, retry_after)}秒後に再試行してください。"},
                status=429,
                headers={"Retry-After": str(max(1, retry_after))}
            )

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"error": "Invalid JSON"}, status=400)

        password = str(data.get("password", "")).strip()
        expected = self.config.admin_password.strip()

        if not expected:
            return web.json_response({
                "error": "管理者パスワードが未設定です。.env の ADMIN_PASSWORD を設定してください。"
            }, status=403)

        if not hmac.compare_digest(password, expected):
            attempts.append(now)
            self._failed_password_attempts[client_ip] = attempts
            # ブルートフォース総当たり対策のバックオフ遅延 (1.0秒)
            await asyncio.sleep(1.0)
            return web.json_response({"error": "パスワードが正しくありません。"}, status=401)

        # ログイン成功時は失敗履歴クリア
        self._failed_password_attempts.pop(client_ip, None)

        user_data = {
            "id": 0,
            "username": "Administrator",
            "global_name": "管理者",
            "avatar": ""
        }
        token = self.auth.create_session_token(user_data, is_admin=True)

        is_https = (
            request.headers.get("X-Forwarded-Proto", "").lower() == "https"
            or "https" in request.headers.get("CF-Visitor", "").lower()
            or request.scheme == "https"
            or self._is_wan_request(request)
        )
        resp = web.json_response({"success": True, "status": "ok", "message": "管理者としてログインしました。"})
        resp.set_cookie(
            "ttsbot_session",
            token,
            max_age=86400 * 7,
            path="/",
            httponly=True,
            samesite="Lax",
            secure=is_https
        )
        return resp

    async def api_system_get_bots(self, request: web.Request) -> web.Response:
        """1〜10号機の全スロット状態を取得 (管理者のみ)"""
        await self._require_admin(request)
        if not self.bot_pool:
            return web.json_response({
                "status": "ok",
                "slots": [],
                "bots": [],
                "total_slots": 10,
                "max_slots": 10,
                "running_count": 0,
                "enabled_count": 0,
                "client_id": self.config.discord_client_id
            })
        status_list = await self.bot_pool.get_full_pool_status()
        running_count = sum(1 for s in status_list if s.get("is_running") or s.get("is_ready"))
        enabled_count = sum(1 for s in status_list if s.get("is_enabled"))
        return web.json_response({
            "status": "ok",
            "slots": status_list,
            "bots": status_list,
            "total_slots": len(status_list),
            "max_slots": 10,
            "running_count": running_count,
            "enabled_count": enabled_count,
            "client_id": self.config.discord_client_id
        })

    async def api_system_save_bot(self, request: web.Request) -> web.Response:
        """Botトークンの追加・更新・即時接続 (管理者のみ)"""
        await self._require_admin(request)
        try:
            try:
                data = await request.json()
            except Exception:
                return web.json_response({"status": "error", "error": "リクエストJSONの形式が不正です"}, status=400)

            bot_index = int(data.get("bot_index", 1))
            token = str(data.get("token", "")).strip()
            label = str(data.get("label", "")).strip()
            is_enabled = bool(data.get("is_enabled", True))

            if not (1 <= bot_index <= 10):
                return web.json_response({"status": "error", "error": "bot_index は 1〜10 の範囲で指定してください。"}, status=400)
            if not token:
                return web.json_response({"status": "error", "error": "Botトークンは必須です。"}, status=400)

            if not self.bot_pool:
                return web.json_response({"status": "error", "error": "BotPool is not initialized."}, status=500)

            success = await self.bot_pool.add_or_update_token(bot_index, token, label=label, is_enabled=is_enabled)
            return web.json_response({
                "status": "ok",
                "success": success,
                "bot_index": bot_index,
                "message": f"Bot #{bot_index} のトークンを保存・接続開始しました。"
            })
        except Exception as e:
            logger.exception("Failed to save bot token")
            return web.json_response({
                "status": "error",
                "error": f"Botトークン保存中にエラーが発生しました: {e}"
            }, status=500)

    async def api_system_delete_bot(self, request: web.Request) -> web.Response:
        """Botトークンの削除および停止 (管理者のみ)"""
        await self._require_admin(request)
        idx_str = request.match_info.get("idx")
        try:
            bot_index = int(idx_str)
        except (ValueError, TypeError):
            return web.json_response({"status": "error", "error": "無効なBotインデックスです"}, status=400)

        if not self.bot_pool:
            return web.json_response({"status": "error", "error": "BotPool is not initialized."}, status=500)

        try:
            await self.bot_pool.delete_token(bot_index)
            return web.json_response({
                "status": "ok",
                "success": True,
                "bot_index": bot_index,
                "message": f"Bot #{bot_index} を切断・削除しました。"
            })
        except Exception as e:
            logger.exception(f"Failed to delete bot #{bot_index}")
            return web.json_response({
                "status": "error",
                "error": f"Bot削除中にエラーが発生しました: {e}"
            }, status=500)

    async def api_system_toggle_bot(self, request: web.Request) -> web.Response:
        """Botの有効/無効切替 (管理者のみ)"""
        await self._require_admin(request)
        idx_str = request.match_info.get("idx")
        try:
            bot_index = int(idx_str)
        except (ValueError, TypeError):
            return web.json_response({"status": "error", "error": "無効なBotインデックスです"}, status=400)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({"status": "error", "error": "リクエストJSONの形式が不正です"}, status=400)

        is_enabled = bool(data.get("is_enabled", True))
        if not self.bot_pool:
            return web.json_response({"status": "error", "error": "BotPool is not initialized."}, status=500)

        try:
            success = await self.bot_pool.toggle_token(bot_index, is_enabled)
            return web.json_response({
                "status": "ok",
                "success": success,
                "bot_index": bot_index,
                "is_enabled": is_enabled
            })
        except Exception as e:
            logger.exception(f"Failed to toggle bot #{bot_index}")
            return web.json_response({
                "status": "error",
                "error": f"Bot状態変更中にエラーが発生しました: {e}"
            }, status=500)

    async def api_system_get_credentials(self, request: web.Request) -> web.Response:
        """APIキー・設定情報の取得 (伏字表示, 管理者のみ)"""
        await self._require_admin(request)

        def _mask(val: str, keep_tail: int = 4) -> str:
            if not val:
                return ""
            if len(val) <= keep_tail:
                return "••••••••"
            return f"{'•' * (len(val) - keep_tail)}{val[-keep_tail:]}"

        has_gcp_json = bool(
            self.config.google_credentials_json or
            (self.config.google_application_credentials and os.path.exists(self.config.google_application_credentials)) or
            os.path.exists("gcp-key.json") or
            os.path.exists("/app/gcp-key.json")
        )
        is_google_configured = bool(
            has_gcp_json or
            self.config.google_api_key or
            os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        )

        tunnel_info = await self._get_docker_tunnel_status()
        cf_token = self.config.cloudflare_tunnel_token or (tunnel_info.get("token_in_container") if tunnel_info.get("has_token") else "")

        # システム共通エラー通知先DiscordユーザーID
        system_contact_id = await self.db.get_credential("error_contact_user_id")
        if not system_contact_id:
            default_cid = getattr(alert_service, "INITIAL_DEFAULT_CONTACT_ID", None) or getattr(self.config, "discord_owner_user_id", 0) or ""
            system_contact_id = str(default_cid) if default_cid else ""

        # HA共有認証シークレット (Master-Slave間)
        ha_secret = self.config.ha_secret
        if not ha_secret:
            ha_secret = await self.db.get_credential("ha_secret")
        if not ha_secret:
            ha_secret = secrets.token_urlsafe(24)
            await self.db.set_credential("ha_secret", ha_secret, is_secret=True)
            self.config.ha_secret = ha_secret
            logger.info("🔐 Generated and saved default TTSBOT_HA_SECRET for cluster HA.")
        else:
            self.config.ha_secret = ha_secret

        return web.json_response({
            "status": "ok",
            "azure_speech_key": _mask(self.config.azure_speech_key),
            "azure_speech_key_configured": bool(self.config.azure_speech_key),
            "azure_speech_configured": bool(self.config.azure_speech_key),
            "azure_speech_region": self.config.azure_speech_region or "japaneast",
            "google_configured": is_google_configured,
            "google_tts_configured": is_google_configured,
            "has_google_json": has_gcp_json,
            "google_api_key": _mask(self.config.google_api_key),
            "worker_shared_secret": self.config.worker_shared_secret,
            "web_base_url": self.config.web_dashboard_url,
            "admin_password_configured": bool(self.config.admin_password),
            # Cloudflare Tunnel 状態
            "cloudflare_tunnel_configured": bool(cf_token),
            "cloudflare_tunnel_token": _mask(cf_token),
            "cloudflare_tunnel_status": tunnel_info.get("status", "not_created"),
            "cloudflare_tunnel_running": bool(tunnel_info.get("running", False)),
            "cloudflare_tunnel_container_id": tunnel_info.get("container_id", ""),
            # システム共通エラー通知先
            "error_contact_user_id": str(system_contact_id),
            # HA共有認証シークレット
            "ha_secret": self.config.ha_secret,
            # Discord OAuth2
            "discord_client_id": self.config.discord_client_id,
            "discord_client_id_configured": bool(self.config.discord_client_id),
            "discord_client_secret": _mask(self.config.discord_client_secret),
            "discord_client_secret_configured": bool(self.config.discord_client_secret),
            "discord_redirect_uri": self.config.discord_redirect_uri,
            # Gemini AI
            "gemini_api_key": _mask(self.config.gemini_api_key),
            "gemini_api_key_configured": bool(self.config.gemini_api_key),
            "gemini_model": self.config.gemini_model,
            # 早耳 Live (Hayamimi) STT
            "hayamimi_ws_url": self.config.hayamimi_ws_url,
            "hayamimi_model": self.config.hayamimi_model or "reazon",
            "hayamimi_trans_langs": self.config.hayamimi_trans_langs,
            "hayamimi_gemini_key": _mask(self.config.hayamimi_gemini_key),
            "hayamimi_gemini_key_configured": bool(self.config.hayamimi_gemini_key),
            "hayamimi_token": _mask(self.config.hayamimi_token),
            "hayamimi_token_configured": bool(self.config.hayamimi_token),
            "hayamimi_buffer_seconds": getattr(self.config, "hayamimi_buffer_seconds", 1.0),
            "hayamimi_max_speakers": getattr(self.config, "hayamimi_max_speakers", 8),
            "hayamimi_configured": bool(self.config.hayamimi_ws_url)
        })

    async def api_system_save_credentials(self, request: web.Request) -> web.Response:
        """APIキー・設定の保存＆ホットリロード (管理者のみ)"""
        await self._require_admin(request)
        try:
            try:
                data = await request.json()
            except Exception:
                return web.json_response({"status": "error", "error": "リクエストJSONの形式が不正です"}, status=400)

            # 1. Azure Speech Key
            if "azure_speech_key" in data and not str(data["azure_speech_key"]).startswith("•"):
                k = str(data["azure_speech_key"]).strip()
                await self.db.set_credential("azure_speech_key", k, is_secret=True)
                self.config.azure_speech_key = k

            # 2. Azure Speech Region
            if "azure_speech_region" in data:
                reg = str(data["azure_speech_region"]).strip() or "japaneast"
                await self.db.set_credential("azure_speech_region", reg)
                self.config.azure_speech_region = reg

            # 3. Google Service Account JSON (google_credentials_json or google_service_account_json)
            raw_g_json = None
            if "google_credentials_json" in data:
                raw_g_json = data["google_credentials_json"]
            elif "google_service_account_json" in data:
                raw_g_json = data["google_service_account_json"]

            if raw_g_json is not None and not str(raw_g_json).startswith("•"):
                g_json = str(raw_g_json).strip()
                if g_json:
                    # JSON構文および必須フィールドのバリデーション
                    try:
                        parsed_sa = json.loads(g_json)
                    except Exception as e:
                        return web.json_response({
                            "status": "error",
                            "error": f"サービスアカウントJSONの形式が不正です (JSON構文エラー: {e})"
                        }, status=400)

                    if not isinstance(parsed_sa, dict):
                        return web.json_response({
                            "status": "error",
                            "error": "サービスアカウントJSONはオブジェクト形式である必要があります"
                        }, status=400)

                    required_fields = ["project_id", "private_key", "client_email"]
                    missing = [f for f in required_fields if not parsed_sa.get(f)]
                    if missing:
                        return web.json_response({
                            "status": "error",
                            "error": f"サービスアカウントJSONに必要な項目が不足しています: {', '.join(missing)}"
                        }, status=400)

                    # 正規化されたJSON文字列として保存
                    normalized_json = json.dumps(parsed_sa, indent=2, ensure_ascii=False)
                    await self.db.set_credential("google_credentials_json", normalized_json, is_secret=True)
                    self.config.google_credentials_json = normalized_json

                    # ホスト/コンテナ内の gcp-key.json ファイルにも同期保存
                    for path in ["gcp-key.json", "/app/gcp-key.json"]:
                        try:
                            with open(path, "w", encoding="utf-8") as f:
                                f.write(normalized_json)
                            logger.info(f"💾 Synchronized GCP service account JSON to {path}")
                            break
                        except Exception as e:
                            logger.debug(f"Could not write to {path}: {e}")

            # 4. Google API Key
            if "google_api_key" in data and not str(data["google_api_key"]).startswith("•"):
                g_key = str(data["google_api_key"]).strip()
                if g_key:
                    await self.db.set_credential("google_api_key", g_key, is_secret=True)
                    self.config.google_api_key = g_key

            # 5. Worker Shared Secret
            if "worker_shared_secret" in data:
                w_sec = str(data["worker_shared_secret"]).strip()
                if w_sec:
                    await self.db.set_credential("worker_shared_secret", w_sec, is_secret=True)
                    self.config.worker_shared_secret = w_sec

            # 6. Web Base URL
            if "web_base_url" in data:
                b_url = str(data["web_base_url"]).strip().rstrip("/")
                if b_url:
                    await self.db.set_credential("web_base_url", b_url)
                    self.config.web_dashboard_url = b_url
                    self.config.discord_redirect_uri = f"{b_url}/callback"

            # 7. Admin Password
            rotated_admin_cookie: Optional[str] = None
            if "admin_password" in data:
                new_pwd = str(data["admin_password"]).strip()
                if new_pwd:
                    cur_user = self.auth.get_current_user(request)
                    await self.db.set_credential("admin_password", new_pwd, is_secret=True)
                    self.config.admin_password = new_pwd
                    self.auth.set_admin_password_fingerprint(new_pwd, require_match=True)
                    if cur_user and int(cur_user.get("user_id", -1)) == 0:
                        rotated_admin_cookie = self.auth.create_session_token(
                            {"id": 0, "username": "Administrator", "global_name": "管理者", "avatar": ""},
                            is_admin=True,
                        )

            # 8. Cloudflare Tunnel Token & 自動起動連動
            tunnel_message = ""
            if "cloudflare_tunnel_token" in data:
                raw_cf_token = str(data["cloudflare_tunnel_token"]).strip()
                if not raw_cf_token.startswith("•"):
                    old_token = (self.config.cloudflare_tunnel_token or "").strip()
                    if raw_cf_token:
                        # トークン保存
                        await self.db.set_credential("cloudflare_tunnel_token", raw_cf_token, is_secret=True)
                        self.config.cloudflare_tunnel_token = raw_cf_token
                        self._sync_cloudflare_token_to_env(raw_cf_token)

                        # 「Tokenが無いところから投入されたら起動する」
                        # またはTokenが変更された場合、あるいは現在停止中なら再作成・起動
                        tunnel_stat = await self._get_docker_tunnel_status()
                        if not old_token or old_token != raw_cf_token or not tunnel_stat.get("running"):
                            succ, t_msg = await self._start_or_update_docker_tunnel(raw_cf_token)
                            tunnel_message = f" ({t_msg})"
                    else:
                        # 空文字が明示的に送信された場合はクリア＆停止
                        if old_token:
                            await self.db.set_credential("cloudflare_tunnel_token", "", is_secret=False)
                            self.config.cloudflare_tunnel_token = ""
                            self._sync_cloudflare_token_to_env("")
                            succ, t_msg = await self._stop_docker_tunnel()
                            tunnel_message = f" ({t_msg})"

            # 9. システム共通エラー連絡先 (Discord ユーザーID)
            if "error_contact_user_id" in data:
                raw_ec_id = str(data["error_contact_user_id"]).strip()
                if raw_ec_id.isdigit():
                    await self.db.set_credential("error_contact_user_id", raw_ec_id)
                elif not raw_ec_id:
                    default_ec_id = getattr(alert_service, "DEFAULT_ADMIN_USER_ID", 0) or getattr(self.config, "discord_owner_user_id", 0) or ""
                    await self.db.set_credential("error_contact_user_id", str(default_ec_id))

            # 10. Discord OAuth2 クレデンシャル
            if "discord_client_id" in data:
                d_cid = str(data["discord_client_id"]).strip()
                await self.db.set_credential("discord_client_id", d_cid, is_secret=False)
                self.config.discord_client_id = d_cid
                os.environ["DISCORD_CLIENT_ID"] = d_cid

            if "discord_client_secret" in data and not str(data["discord_client_secret"]).startswith("•"):
                d_sec = str(data["discord_client_secret"]).strip()
                if d_sec:
                    await self.db.set_credential("discord_client_secret", d_sec, is_secret=True)
                    self.config.discord_client_secret = d_sec
                    os.environ["DISCORD_CLIENT_SECRET"] = d_sec

            if "discord_redirect_uri" in data:
                d_uri = str(data["discord_redirect_uri"]).strip()
                if d_uri:
                    await self.db.set_credential("discord_redirect_uri", d_uri, is_secret=False)
                    self.config.discord_redirect_uri = d_uri
                    os.environ["DISCORD_REDIRECT_URI"] = d_uri

            # 11. Gemini AI 設定
            if "gemini_api_key" in data and not str(data["gemini_api_key"]).startswith("•"):
                g_key = str(data["gemini_api_key"]).strip()
                if g_key:
                    await self.db.set_credential("gemini_api_key", g_key, is_secret=True)
                    self.config.gemini_api_key = g_key
                    os.environ["GEMINI_API_KEY"] = g_key

            if "gemini_model" in data:
                g_mod = str(data["gemini_model"]).strip()
                if g_mod:
                    await self.db.set_credential("gemini_model", g_mod, is_secret=False)
                    self.config.gemini_model = g_mod
                    os.environ["GEMINI_MODEL"] = g_mod

            # 12. 早耳 Live (Hayamimi) STT 設定
            if "hayamimi_ws_url" in data:
                h_url = str(data["hayamimi_ws_url"]).strip()
                await self.db.set_credential("hayamimi_ws_url", h_url, is_secret=False)
                self.config.hayamimi_ws_url = h_url
                os.environ["HAYAMIMI_WS_URL"] = h_url

            if "hayamimi_model" in data:
                h_mod = str(data["hayamimi_model"]).strip() or "reazon"
                await self.db.set_credential("hayamimi_model", h_mod, is_secret=False)
                self.config.hayamimi_model = h_mod
                os.environ["HAYAMIMI_MODEL"] = h_mod

            if "hayamimi_trans_langs" in data:
                h_trans = str(data["hayamimi_trans_langs"]).strip()
                await self.db.set_credential("hayamimi_trans_langs", h_trans, is_secret=False)
                self.config.hayamimi_trans_langs = h_trans
                os.environ["HAYAMIMI_TRANS_LANGS"] = h_trans

            if "hayamimi_gemini_key" in data and not str(data["hayamimi_gemini_key"]).startswith("•"):
                h_gkey = str(data["hayamimi_gemini_key"]).strip()
                await self.db.set_credential("hayamimi_gemini_key", h_gkey, is_secret=True)
                self.config.hayamimi_gemini_key = h_gkey
                os.environ["HAYAMIMI_GEMINI_KEY"] = h_gkey

            if "hayamimi_token" in data and not str(data["hayamimi_token"]).startswith("•"):
                h_tok = str(data["hayamimi_token"]).strip()
                await self.db.set_credential("hayamimi_token", h_tok, is_secret=True)
                self.config.hayamimi_token = h_tok
                os.environ["HAYAMIMI_TOKEN"] = h_tok

            if "hayamimi_buffer_seconds" in data:
                try:
                    h_buf = float(data["hayamimi_buffer_seconds"])
                    h_buf = max(0.2, min(5.0, h_buf))
                    await self.db.set_credential("hayamimi_buffer_seconds", str(h_buf), is_secret=False)
                    self.config.hayamimi_buffer_seconds = h_buf
                except (ValueError, TypeError):
                    pass

            if "hayamimi_max_speakers" in data:
                try:
                    h_spk = int(data["hayamimi_max_speakers"])
                    h_spk = max(1, min(16, h_spk))
                    await self.db.set_credential("hayamimi_max_speakers", str(h_spk), is_secret=False)
                    self.config.hayamimi_max_speakers = h_spk
                except (ValueError, TypeError):
                    pass

            # ホットリロード
            if self.tts_manager:
                self.tts_manager.reload_cloud_credentials(
                    azure_key=self.config.azure_speech_key,
                    azure_region=self.config.azure_speech_region,
                    google_json=self.config.google_credentials_json,
                    google_api_key=self.config.google_api_key
                )

            resp_save = web.json_response({
                "status": "ok",
                "success": True,
                "message": f"設定を保存し、ホットリロードしました。{tunnel_message}"
            })
            if rotated_admin_cookie:
                resp_save.set_cookie(
                    "ttsbot_session",
                    rotated_admin_cookie,
                    max_age=86400 * 7,
                    path="/",
                    httponly=True,
                    samesite="Lax",
                    secure=self._is_https_request(request),
                )
            return resp_save
        except Exception as e:
            logger.exception("api_system_save_credentials failed")
            return web.json_response({"status": "error", "error": f"保存中にエラーが発生しました: {e}"}, status=500)

    async def api_system_alert_test(self, request: web.Request) -> web.Response:
        """エラー連絡先へのテストDM送信"""
        try:
            try:
                data = await request.json()
            except Exception:
                data = {}

            guild_id_raw = data.get("guild_id")
            guild_id = int(guild_id_raw) if guild_id_raw and str(guild_id_raw).isdigit() else None

            # 権限チェック: ギルドIDがある場合はギルドの管理者/設定ロール、ない場合はシステム管理者
            if guild_id:
                try:
                    guild, perms = await self._get_guild_and_perms(request, guild_id)
                    if not (perms["is_admin"] or perms["has_role"]):
                        return web.json_response({"status": "error", "error": "権限がありません (管理者または設定ロールが必要)"}, status=403)
                except Exception:
                    await self._require_admin(request)
            else:
                await self._require_admin(request)

            target_user_id_raw = data.get("target_user_id")
            explicit_target_id = int(target_user_id_raw) if target_user_id_raw and str(target_user_id_raw).isdigit() else None

            resolved_id = await alert_service.resolve_target_user_id(guild_id=guild_id, explicit_target_id=explicit_target_id)
            if not resolved_id or resolved_id <= 0:
                return web.json_response({
                    "status": "error",
                    "error": "通知先のDiscordユーザーIDが未指定または無効です"
                }, status=400)

            if not alert_service.bot or not alert_service.bot.is_ready():
                return web.json_response({
                    "status": "error",
                    "error": "Discord Bot が準備中または未接続のため、DMを送信できません。しばらく待ってから再試行してください。"
                }, status=503)

            # ユーザー確認
            try:
                user = alert_service.bot.get_user(resolved_id)
                if not user:
                    user = await alert_service.bot.fetch_user(resolved_id)
            except Exception as e:
                return web.json_response({
                    "status": "error",
                    "error": f"Discord ユーザー (ID: {resolved_id}) が見つかりませんでした: {e}"
                }, status=400)

            now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            test_title = "🔔 エラー連絡先 DM 通知テスト"
            test_msg = (
                f"TTSBot のエラー・障害通知先テストメッセージです。\n"
                f"このDMを受信できている場合、通知先設定 (ID: `{resolved_id}`) は正常に機能しています。\n"
                f"送信日時: {now_str}"
            )
            test_details = f"送信元: {'サーバー設定 (Guild: ' + str(guild_id) + ')' if guild_id else 'システム共通設定'}"

            success = await alert_service.send_alert(
                title=test_title,
                message=test_msg,
                category=CATEGORY_BOT,
                severity=SEVERITY_INFO,
                details=test_details,
                cooldown_seconds=0,
                guild_id=guild_id,
                target_user_id=resolved_id
            )

            if success:
                return web.json_response({
                    "status": "ok",
                    "success": True,
                    "target_user_id": str(resolved_id),
                    "target_user_name": str(user),
                    "message": f"Discord ユーザー「{user}」(ID: {resolved_id}) 宛てにテストDMを送信しました！"
                })
            else:
                return web.json_response({
                    "status": "error",
                    "error": f"テストDM送信に失敗しました。ユーザー「{user}」がBotからのDM受信を拒否しているか、共通サーバーに存在しない可能性があります。"
                }, status=500)
        except Exception as e:
            logger.exception("api_system_alert_test failed")
            return web.json_response({"status": "error", "error": f"テスト送信中にエラーが発生しました: {e}"}, status=500)

    # --------------------------------------------------------------------------
    # Docker Engine API (/var/run/docker.sock) 連携 & Cloudflare Tunnel 制御
    # --------------------------------------------------------------------------
    async def _docker_request(self, method: str, path: str, json_data: Any = None) -> Tuple[int, Any]:
        """Docker Engine API (/var/run/docker.sock) への非同期リクエスト"""
        socket_path = "/var/run/docker.sock"
        if not os.path.exists(socket_path):
            return 503, {"error": "docker.sock not found"}
        try:
            connector = aiohttp.UnixConnector(path=socket_path)
            async with aiohttp.ClientSession(connector=connector) as session:
                url = f"http://localhost{path}"
                async with session.request(method, url, json=json_data) as resp:
                    try:
                        data = await resp.json()
                    except Exception:
                        data = await resp.text()
                    return resp.status, data
        except Exception as e:
            logger.warning(f"Docker API error ({method} {path}): {e}")
            return 500, {"error": str(e)}

    async def _get_docker_tunnel_status(self) -> Dict[str, Any]:
        """Cloudflare Tunnel (ttsbot-tunnel-1) コンテナの稼働ステータスを取得"""
        status_code, data = await self._docker_request("GET", "/containers/ttsbot-tunnel-1/json")
        if status_code == 200 and isinstance(data, dict):
            state = data.get("State", {})
            config = data.get("Config", {})
            env_list = config.get("Env", [])
            token_in_container = ""
            for item in env_list:
                if item.startswith("TUNNEL_TOKEN="):
                    token_in_container = item[len("TUNNEL_TOKEN="):]
                    break
            return {
                "exists": True,
                "running": bool(state.get("Running", False)),
                "status": state.get("Status", "unknown"),
                "started_at": state.get("StartedAt"),
                "container_id": data.get("Id", "")[:12],
                "has_token": bool(token_in_container.strip()),
                "token_in_container": token_in_container.strip(),
                "image": config.get("Image")
            }
        elif status_code == 404:
            return {
                "exists": False,
                "running": False,
                "status": "not_created",
                "has_token": False
            }
        else:
            return {
                "exists": False,
                "running": False,
                "status": "error",
                "error": str(data),
                "has_token": False
            }

    async def _start_or_update_docker_tunnel(self, token: str) -> Tuple[bool, str]:
        """Cloudflare Tunnel (ttsbot-tunnel-1) を指定トークンで起動・再作成"""
        if not token or not token.strip():
            return False, "有効な Cloudflare Tunnel Token を指定してください"
        token = token.strip()

        # 既存コンテナの存在確認
        info = await self._get_docker_tunnel_status()
        if info.get("exists"):
            # すでに同一トークンで起動中であれば何もしない
            if info.get("running") and info.get("token_in_container") == token:
                logger.info("Cloudflare Tunnel is already running with the same token.")
                return True, "Cloudflare Tunnel は既に同一トークンで稼働中です"

            logger.info("Stopping and removing existing ttsbot-tunnel-1 container...")
            await self._docker_request("POST", "/containers/ttsbot-tunnel-1/stop?t=5")
            await self._docker_request("DELETE", "/containers/ttsbot-tunnel-1?force=true")

        # 新規コンテナ作成 (docker-compose.yml の定義と完全互換)
        create_payload = {
            "Image": "cloudflare/cloudflared:latest",
            "Cmd": ["tunnel", "--no-autoupdate", "run"],
            "Env": [
                f"TUNNEL_TOKEN={token}",
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt"
            ],
            "HostConfig": {
                "RestartPolicy": {"Name": "unless-stopped"},
                "NetworkMode": "ttsbot_default",
                "NanoCpus": 500000000,
                "Memory": 268435456
            },
            "Labels": {
                "com.docker.compose.project": "ttsbot",
                "com.docker.compose.service": "tunnel"
            }
        }
        status_code, resp_data = await self._docker_request("POST", "/containers/create?name=ttsbot-tunnel-1", create_payload)
        if status_code not in (200, 201):
            err_msg = f"Tunnelコンテナ作成に失敗しました (Status {status_code}): {resp_data}"
            logger.error(err_msg)
            return False, err_msg

        container_id = resp_data.get("Id", "ttsbot-tunnel-1")
        start_code, start_resp = await self._docker_request("POST", f"/containers/{container_id}/start")
        if start_code not in (200, 204, 304):
            err_msg = f"Tunnelコンテナ起動に失敗しました (Status {start_code}): {start_resp}"
            logger.error(err_msg)
            return False, err_msg

        logger.info(f"🚀 Cloudflare Tunnel container started successfully (ID: {container_id[:12]})")
        return True, "Cloudflare Tunnel を起動しました"

    async def _stop_docker_tunnel(self) -> Tuple[bool, str]:
        """Cloudflare Tunnel コンテナを停止"""
        info = await self._get_docker_tunnel_status()
        if not info.get("exists"):
            return True, "Cloudflare Tunnel は起動していません"

        await self._docker_request("POST", "/containers/ttsbot-tunnel-1/stop?t=5")
        return True, "Cloudflare Tunnel を停止しました"

    def _sync_cloudflare_token_to_env(self, token: str) -> None:
        """ホスト/コンテナ内の .env ファイルの CLOUDFLARE_TUNNEL_TOKEN を同期更新"""
        for env_file in [Path(".env"), Path("/app/.env")]:
            if env_file.exists():
                try:
                    content = env_file.read_text(encoding="utf-8")
                    if "CLOUDFLARE_TUNNEL_TOKEN=" in content:
                        new_content = re.sub(r'CLOUDFLARE_TUNNEL_TOKEN=.*', f'CLOUDFLARE_TUNNEL_TOKEN={token}', content)
                    else:
                        new_content = content.rstrip() + f"\nCLOUDFLARE_TUNNEL_TOKEN={token}\n"
                    env_file.write_text(new_content, encoding="utf-8")
                    logger.info(f"💾 Synced CLOUDFLARE_TUNNEL_TOKEN to {env_file}")
                    break
                except Exception as e:
                    logger.warning(f"Could not update {env_file}: {e}")

    async def api_system_tunnel_restart(self, request: web.Request) -> web.Response:
        """Cloudflare Tunnel 手動再起動 (管理者のみ)"""
        await self._require_admin(request)
        token = (self.config.cloudflare_tunnel_token or "").strip()
        if not token:
            t_stat = await self._get_docker_tunnel_status()
            token = (t_stat.get("token_in_container") or "").strip()
        if not token:
            return web.json_response({
                "status": "error",
                "error": "Cloudflare Tunnel Token が設定されていません"
            }, status=400)

        success, msg = await self._start_or_update_docker_tunnel(token)
        return web.json_response({
            "status": "ok" if success else "error",
            "success": success,
            "message": msg
        })

    async def api_system_tunnel_stop(self, request: web.Request) -> web.Response:
        """Cloudflare Tunnel 手動停止 (管理者のみ)"""
        await self._require_admin(request)
        success, msg = await self._stop_docker_tunnel()
        return web.json_response({
            "status": "ok" if success else "error",
            "success": success,
            "message": msg
        })

    async def api_system_test_credentials(self, request: web.Request) -> web.Response:
        """指定TTSプロバイダまたは早耳Liveの即時疎通テスト (管理者のみ)"""
        await self._require_admin(request)
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"status": "error", "error": "Invalid JSON"}, status=400)

        provider = str(data.get("provider", "azure")).strip()
        voice_name = str(data.get("voice_name", "")).strip()

        # 早耳 Live (Hayamimi) WebSocket 疎通テスト
        if provider.lower() == "hayamimi":
            ws_url = str(data.get("ws_url") or data.get("hayamimi_ws_url") or self.config.hayamimi_ws_url).strip()
            if not ws_url:
                return web.json_response({
                    "status": "error",
                    "success": False,
                    "provider": "hayamimi",
                    "error": "早耳 Live Gateway URL (HAYAMIMI_WS_URL) が未設定です。"
                }, status=400)
            p_ws = urlparse(ws_url)
            if (p_ws.scheme or "").lower() not in ("ws", "wss") or not p_ws.hostname:
                return web.json_response({
                    "status": "error",
                    "success": False,
                    "provider": "hayamimi",
                    "error": "ws:// または wss:// で始まる有効な URL を指定してください。"
                }, status=400)
            # SSRF防護: ループバック・リンクローカル・クラウドメタデータIP・DNSリバインディングを遮断
            if ws_url != (self.config.hayamimi_ws_url or "").strip():
                host_low = p_ws.hostname.lower()
                if host_low == "localhost" or host_low.endswith(".localhost"):
                    return web.json_response({"status": "error", "success": False, "provider": "hayamimi", "error": "localhost への疎通テストは許可されていません。"}, status=400)
                is_wan_req = self._is_wan_request(request)
                try:
                    resolved_infos = await asyncio.to_thread(socket.getaddrinfo, p_ws.hostname, p_ws.port or 80, proto=socket.IPPROTO_TCP)
                except Exception:
                    resolved_infos = []
                check_ips = [info[4][0] for info in resolved_infos if info and len(info) >= 5 and info[4]]
                if not check_ips:
                    check_ips = [p_ws.hostname]
                for ip_str in check_ips:
                    try:
                        addr = ipaddress.ip_address(ip_str)
                        if (
                            addr.is_loopback
                            or addr.is_link_local
                            or addr.is_multicast
                            or addr.is_unspecified
                            or (is_wan_req and addr.is_private)
                        ):
                            return web.json_response({"status": "error", "success": False, "provider": "hayamimi", "error": "指定されたアドレスへの疎通テストは許可されていません。"}, status=400)
                    except ValueError:
                        return web.json_response({"status": "error", "success": False, "provider": "hayamimi", "error": "ホスト名を解決できませんでした。"}, status=400)

            t_start = time.perf_counter()
            try:
                model = str(data.get("model") or self.config.hayamimi_model or "reazon").strip()
                trans_langs = str(data.get("trans_langs") or self.config.hayamimi_trans_langs or "").strip()
                gemini_key = str(data.get("gemini_key") or self.config.hayamimi_gemini_key or "").strip()
                token = str(data.get("token") or self.config.hayamimi_token or "").strip()

                params = {
                    "sample_rate": 48000,
                    "channels": 2,
                    "format": "s16le",
                    "model": model,
                }
                if trans_langs:
                    params["trans_langs"] = trans_langs
                if gemini_key:
                    params["gemini_key"] = gemini_key
                if token:
                    params["token"] = token

                query_str = urllib.parse.urlencode(params)
                delimiter = "&" if "?" in ws_url else "?"
                target_url = f"{ws_url}{delimiter}{query_str}"

                timeout = aiohttp.ClientTimeout(total=5.0)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.ws_connect(target_url) as ws:
                        ready_msg = await ws.receive_json(timeout=4.0)
                        elapsed_ms = round((time.perf_counter() - t_start) * 1000, 1)
                        if isinstance(ready_msg, dict) and ready_msg.get("type") == "ready":
                            sess_id = ready_msg.get("session_id", "unknown")
                            r_model = ready_msg.get("model", model)
                            r_trans = ready_msg.get("trans_langs", [])
                            trans_str = f", 翻訳: {','.join(r_trans)}" if r_trans else ""
                            return web.json_response({
                                "status": "ok",
                                "success": True,
                                "provider": "hayamimi",
                                "message": f"早耳 Live 正常接続 (Session: {sess_id}, Model: {r_model}{trans_str})",
                                "latency_ms": elapsed_ms,
                                "format": "ws",
                                "ready_data": ready_msg
                            })
                        else:
                            return web.json_response({
                                "status": "error",
                                "success": False,
                                "provider": "hayamimi",
                                "error": f"予期しないレスポンス: {ready_msg}",
                                "latency_ms": elapsed_ms
                            })
            except Exception as e:
                elapsed_ms = round((time.perf_counter() - t_start) * 1000, 1)
                return web.json_response({
                    "status": "error",
                    "success": False,
                    "provider": "hayamimi",
                    "error": f"早耳 Live 接続失敗: {e}",
                    "latency_ms": elapsed_ms
                })

        if not self.tts_manager:
            return web.json_response({
                "status": "error",
                "success": False,
                "error": "TTSManager is not initialized."
            }, status=500)

        success, message, elapsed_ms, wav_bytes = await self.tts_manager.test_synthesis(provider, voice_name)
        audio_b64 = None
        if success and wav_bytes:
            audio_b64 = base64.b64encode(wav_bytes).decode("ascii")

        return web.json_response({
            "status": "ok" if success else "error",
            "success": success,
            "provider": provider,
            "message": message,
            "latency_ms": elapsed_ms,
            "format": "wav",
            "audio_base64": audio_b64,
            "error": message if not success else None
        })

    async def api_system_get_tier_routing(self, request: web.Request) -> web.Response:
        """エンジン毎の動的 Tier ルーティング設定を取得 (管理者のみ)"""
        await self._require_admin(request)
        return web.json_response({
            "status": "ok",
            "engines": get_all_tier_routing_orders(),
            "default_order": list(DEFAULT_TIER_ROUTING_ORDER),
            "supported_engines": SUPPORTED_ROUTING_ENGINES,
            "metadata": TIER_METADATA
        })

    async def api_system_save_tier_routing(self, request: web.Request) -> web.Response:
        """エンジン毎の動的 Tier ルーティング設定を保存 (管理者のみ)"""
        await self._require_admin(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "message": "Invalid JSON body"}, status=400)

        engine_orders: Dict[str, List[str]] = {}
        valid_tier_keys = {"gpu_ram", "cpu_ram", "gpu_ssd", "cpu_ssd"}

        if "engines" in body and isinstance(body["engines"], dict):
            for eng, ord_list in body["engines"].items():
                if isinstance(ord_list, list) and set(ord_list) == valid_tier_keys and len(ord_list) == 4:
                    engine_orders[str(eng).lower()] = ord_list
        elif "engine" in body and "tier_order" in body:
            eng = str(body["engine"]).strip().lower()
            ord_list = body["tier_order"]
            if isinstance(ord_list, list) and set(ord_list) == valid_tier_keys and len(ord_list) == 4:
                engine_orders[eng] = ord_list
            else:
                return web.json_response({
                    "status": "error",
                    "message": "tier_order must contain exactly 4 unique keys: gpu_ram, cpu_ram, gpu_ssd, cpu_ssd"
                }, status=400)
        else:
            return web.json_response({"status": "error", "message": "Missing 'engine'/'tier_order' or 'engines' in request"}, status=400)

        if not engine_orders:
            return web.json_response({"status": "error", "message": "No valid engine routing configuration provided"}, status=400)

        success = save_tier_routing_to_disk(engine_orders)
        if success:
            return web.json_response({
                "status": "ok",
                "message": "Tier routing order successfully saved",
                "engines": get_all_tier_routing_orders()
            })
        else:
            return web.json_response({"status": "error", "message": "Failed to persist tier routing configuration"}, status=500)

    # --- ワーカー別設定 (エンジン自動停止) ---

    IDLE_POLICIES = ("default", "never", "minutes")
    IDLE_MINUTES_RANGE = (5, 240)

    async def _worker_settings(self) -> Dict[str, Dict[str, Any]]:
        if self._worker_settings_cache is None:
            try:
                self._worker_settings_cache = await self.db.get_all_worker_settings()
                self._engine_states = {
                    k: {e: s for e, s in (v.get("engine_states") or {}).items() if e in self.WORKER_ENGINES}
                    for k, v in self._worker_settings_cache.items() if v.get("engine_states")
                }
            except Exception as e:
                logger.warning(f"[WorkerSettings] Failed to load worker settings: {e}")
                return {}
        return self._worker_settings_cache

    WORKER_ENGINES = ("voicevox", "sharevox", "coeiroink")
    ENGINE_STATES = ("enabled", "paused", "removed")

    async def _engine_states_payload(self, node_key: str) -> Optional[Dict[str, str]]:
        """配信用のエンジンの状態。設定を読めないときは None を返し、ワーカー側の状態を変えない"""
        await self._worker_settings()
        if self._worker_settings_cache is None:
            return None
        return dict(self._engine_states.get(node_key, {}))

    async def _apply_engine_states(self) -> None:
        """エンジンの状態の設定を、割り振りの候補へ反映する"""
        await self._worker_settings()
        if not self.tts_manager:
            return
        for engine in self.WORKER_ENGINES:
            pool = getattr(self.tts_manager, f"{engine}_pool", None)
            if pool is None:
                continue
            for n in list(pool.nodes):
                if getattr(n, "is_modal", False) or getattr(n, "is_ws", False):
                    continue
                n.enabled = engine not in self._engine_states.get(n.id.removesuffix(f"_{engine}"), {})
            turned_off_ws = False
            for ws_node in list(getattr(self.tts_manager, "ws_worker_nodes", {}).values()):
                if engine not in ws_node.supported_engines:
                    continue
                if engine in self._engine_states.get(ws_node.id, {}):
                    ws_node.turned_off_engines.add(engine)
                    pool.remove_node(ws_node.id)
                    turned_off_ws = True
                elif engine in ws_node.turned_off_engines:
                    ws_node.turned_off_engines.discard(engine)
                    pool.add_node(ws_node)
            pool.has_turned_off_nodes = turned_off_ws or any(not n.enabled for n in pool.nodes)

    async def api_node_engine_state_update(self, request: web.Request) -> web.Response:
        """ワーカーのエンジンを 1 つずつ、使う / 一時停止 / 削除 に切り替える (管理者またはそのノードの所有者)"""
        user = self._require_login_user(request)
        node_key = request.match_info.get("node_key", "")
        engine = request.match_info.get("engine", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", node_key) or engine not in self.WORKER_ENGINES:
            return web.json_response({"status": "error", "message": "Invalid node key or engine"}, status=400)
        if not await self._can_edit_node_settings(user, node_key):
            return web.json_response({"status": "error", "message": "この Worker の設定を変更する権限がありません"}, status=403)
        try:
            state = str((await request.json()).get("state", ""))
        except Exception:
            return web.json_response({"status": "error", "message": "Invalid JSON"}, status=400)
        if state not in self.ENGINE_STATES:
            return web.json_response({"status": "error", "message": "state must be enabled / paused / removed"}, status=400)
        if state == "removed" and (node_key == "local_master" or node_key.startswith("volunteer_")):
            # Worker Agent が管理していないエンジンのイメージは、Master からは消せない
            return web.json_response({"status": "error", "message": "このマシンのエンジンは、一時停止だけを選べます"}, status=400)

        states = await self.db.set_worker_engine_state(node_key, engine, state, int(user["user_id"]))
        self._worker_settings_cache = None
        self._cached_stats_data = None
        await self._apply_engine_states()
        pool = getattr(self.tts_manager, f"{engine}_pool", None)
        local = next((n for n in getattr(pool, "nodes", []) if n.id == node_key and not n.is_external), None)
        rm = getattr(self.tts_manager, "resource_manager", None)
        if local is not None and state != "enabled" and rm:
            safe_create_task(rm.stop_engine(engine), name=f"stop_turned_off_{engine}")
        logger.info(f"⚙️ [WorkerSettings] {node_key}: {engine}={state} (by user {user['user_id']})")
        return web.json_response({"status": "ok", "node_key": node_key, "engine_states": states})

    async def _idle_policy_payload(self, node_key: str) -> Optional[Dict[str, Any]]:
        """配信用のエンジン自動停止ポリシー。未設定 (既定) は None を返し、ワーカー側の従来値で動かす"""
        st = (await self._worker_settings()).get(node_key)
        if not st or st.get("idle_policy") == "default":
            return None
        if st.get("idle_policy") == "never":
            return {"enabled": False}
        return {"enabled": True, "timeout_sec": int(st.get("idle_minutes") or 15) * 60}

    async def _can_edit_node_settings(self, user: Dict[str, Any], node_key: str) -> bool:
        uid = int(user.get("user_id") or user.get("id") or 0)
        if (uid == 0 and user.get("is_admin")) or self._is_system_admin_uid(uid):
            return True
        w_settings = await self._worker_settings()
        if uid > 0:
            env_owner_id = int(getattr(self.config, "discord_owner_user_id", 0) or 0)
            admin_user_ids = getattr(self.config, "admin_user_ids", None) or []
            if env_owner_id == 0 and not admin_user_ids:
                master_uid = int(w_settings.get("master_primary", {}).get("owner_user_id") or 0)
                if master_uid > 0:
                    if uid == master_uid:
                        return True
                elif user.get("is_admin"):
                    return True
        # クラスタワーカー / Managerノードの所有者チェック
        node_st = w_settings.get(node_key, {})
        if uid > 0 and node_st.get("owner_user_id") and node_st["owner_user_id"] == uid:
            return True
        owner = await self.db.get_volunteer_device_owner(node_key)
        return owner is not None and owner == uid

    async def api_node_settings_list(self, request: web.Request) -> web.Response:
        """設定一覧 (システム管理者は全ノード、一般ログインユーザーは自分の所有ノード・端末のみ、未ログインは401拒否)"""
        user = self._require_auth(request)
        is_sys_admin = await self._is_admin_user(request)
        settings = await self._worker_settings()
        if not is_sys_admin:
            uid = int(user.get("user_id") or user.get("id") or 0)
            own = {d["node_id"] for d in await self.db.list_volunteer_devices(uid)}
            for k, v in settings.items():
                if v.get("owner_user_id") and v["owner_user_id"] == uid:
                    own.add(k)
            settings = {k: v for k, v in settings.items() if k in own}
        return web.json_response({"status": "ok", "settings": settings})

    async def api_node_settings_update(self, request: web.Request) -> web.Response:
        """エンジン自動停止および所有者の設定 (クラスタは管理者・所有者、ボランティア端末は所有者または管理者)"""
        user = self._require_login_user(request)
        node_key = request.match_info.get("node_key", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", node_key):
            return web.json_response({"status": "error", "message": "Invalid node key"}, status=400)
        if not await self._can_edit_node_settings(user, node_key):
            return web.json_response({"status": "error", "message": "Forbidden"}, status=403)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "message": "Invalid JSON"}, status=400)

        existing_st = (await self._worker_settings()).get(node_key, {})
        policy = str(body.get("idle_policy", existing_st.get("idle_policy", "default")))
        if policy not in self.IDLE_POLICIES:
            return web.json_response({"status": "error", "message": "idle_policy must be default / never / minutes"}, status=400)
        try:
            minutes = int(body.get("idle_minutes", existing_st.get("idle_minutes", 15)))
        except (TypeError, ValueError):
            return web.json_response({"status": "error", "message": "idle_minutes must be an integer"}, status=400)
        lo, hi = self.IDLE_MINUTES_RANGE
        if policy == "minutes" and not (lo <= minutes <= hi):
            return web.json_response({"status": "error", "message": f"idle_minutes must be {lo}-{hi}"}, status=400)

        owner_name = None
        if "owner_name" in body:
            owner_name = str(body.get("owner_name", "")).strip()[:100]

        await self.db.upsert_worker_settings(node_key, policy, minutes, int(user["user_id"]), owner_name=owner_name)
        if owner_name is not None and node_key in self.cluster_workers:
            self.cluster_workers[node_key]["owner_name"] = owner_name
            self._save_cluster_workers()

        self._worker_settings_cache = None
        logger.info(f"⚙️ [WorkerSettings] {node_key}: idle_policy={policy} idle_minutes={minutes} owner_name={owner_name} (by user {user['user_id']})")
        return web.json_response({
            "status": "ok",
            "node_key": node_key,
            "idle_policy": policy,
            "idle_minutes": minutes,
            "owner_name": owner_name if owner_name is not None else existing_st.get("owner_name", "")
        })

    # --- ボランティアワーカーの個人トークン (WebUI ログインユーザー) ---

    def _require_login_user(self, request: web.Request) -> Dict[str, Any]:
        user = self.auth.get_current_user(request)
        if not user or user.get("user_id") is None:
            raise web.HTTPUnauthorized(text="Login required")
        return user

    async def api_volunteer_tokens_create(self, request: web.Request) -> web.Response:
        """個人トークンを発行 (本体はこの応答でのみ返す)"""
        user = self._require_login_user(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        label = str((body or {}).get("label", "")).strip()[:60]
        owner_name = str(user.get("global_name") or user.get("username") or user["user_id"])
        token_id, token = await self.db.create_volunteer_token(int(user["user_id"]), owner_name, label)
        logger.info(f"🔑 [Volunteer] Issued personal worker token {token_id} for user {user['user_id']} ({owner_name})")
        return web.json_response({"status": "ok", "token_id": token_id, "token": token, "owner_name": owner_name})

    async def api_volunteer_tokens_list(self, request: web.Request) -> web.Response:
        """自分のトークンと端末の一覧 (システム管理者は ?all=1 で全員分)"""
        user = self._require_login_user(request)
        is_sys_admin = await self._is_admin_user(request)
        scope_user = None if (is_sys_admin and request.query.get("all") == "1") else int(user["user_id"])
        tokens = await self.db.list_volunteer_tokens(scope_user)
        devices = await self.db.list_volunteer_devices(scope_user)
        online = set(getattr(self.tts_manager, "ws_worker_nodes", {}).keys()) if self.tts_manager else set()
        for d in devices:
            d["online"] = d["node_id"] in online
        return web.json_response({"status": "ok", "tokens": tokens, "devices": devices})

    async def api_volunteer_tokens_revoke(self, request: web.Request) -> web.Response:
        """トークンを失効し、そのトークンで接続中の端末を切断 (本人、またはシステム管理者)"""
        user = self._require_login_user(request)
        is_sys_admin = await self._is_admin_user(request)
        token_id = request.match_info.get("token_id", "")
        ok = await self.db.revoke_volunteer_token(token_id, None if is_sys_admin else int(user["user_id"]))
        if not ok:
            return web.json_response({"status": "error", "message": "Token not found"}, status=404)
        for ws in list(self.volunteer_ws_by_token.pop(token_id, set())):
            try:
                await ws.close(code=4001, message=b"token revoked")
            except Exception:
                pass
        logger.info(f"🔑 [Volunteer] Revoked personal worker token {token_id} (by user {user['user_id']})")
        return web.json_response({"status": "ok"})

    # --- Modal サーバーレス GPU ワーカー管理 & 自動デプロイ API ---

    @staticmethod
    def _validate_modal_worker_payload(body: Dict[str, Any], is_create: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Modal ワーカー登録/更新ペイロードをホワイトリスト検証"""
        out: Dict[str, Any] = {}
        if "label" in body or is_create:
            label = str(body.get("label") or "").strip()[:80]
            if is_create and not label:
                return None, "ラベルを入力してください。"
            if label:
                out["label"] = label

        if "token_id" in body or is_create:
            tid = str(body.get("token_id") or "").strip()
            if is_create and not tid:
                return None, "Modal Token ID (ak-...) を入力してください。"
            if tid:
                if not re.match(r"^[A-Za-z0-9_\-\.]{8,160}$", tid):
                    return None, "Modal Token ID の形式が不正です。"
                out["token_id"] = tid

        if "token_secret" in body or is_create:
            tsec = str(body.get("token_secret") or "").strip()
            if is_create and not tsec:
                return None, "Modal Token Secret (as-...) を入力してください。"
            if tsec:
                if not re.match(r"^[A-Za-z0-9_\-\.]{8,160}$", tsec):
                    return None, "Modal Token Secret の形式が不正です。"
                out["token_secret"] = tsec

        if "engines" in body or is_create:
            raw_eng = body.get("engines")
            if raw_eng is None and is_create:
                out["engines"] = list(DEFAULT_MODAL_ENGINES)
            elif isinstance(raw_eng, list):
                cleaned: List[str] = []
                for e in raw_eng:
                    es = str(e or "").strip().lower()
                    if es not in ALLOWED_MODAL_ENGINES:
                        return None, f"非対応エンジンです: {es}"
                    if es not in cleaned:
                        cleaned.append(es)
                if not cleaned:
                    return None, "少なくとも 1 つのエンジンを選択してください。"
                out["engines"] = cleaned
            else:
                return None, "engines は配列で指定してください。"

        if "coeiroink_sync_mode" in body or is_create:
            sm = str(body.get("coeiroink_sync_mode") or "all").strip().lower()
            if sm not in ALLOWED_SYNC_MODES:
                return None, "coeiroink_sync_mode は 'all' または 'pinned' のみ指定できます。"
            out["coeiroink_sync_mode"] = sm

        if "gpu_type" in body or is_create:
            gt = str(body.get("gpu_type") or "T4").strip().upper()
            if gt not in ALLOWED_MODAL_GPUS:
                return None, "gpu_type は T4 / L4 / A10G のみ指定できます。"
            out["gpu_type"] = gt

        if "scaledown_seconds" in body or is_create:
            try:
                sd = int(body.get("scaledown_seconds") if body.get("scaledown_seconds") is not None else 90)
            except (ValueError, TypeError):
                return None, "scaledown_seconds は整数で指定してください。"
            if not (20 <= sd <= 300):
                return None, "scaledown_seconds は 20〜300 秒の範囲で指定してください。"
            out["scaledown_seconds"] = sd

        if "max_containers" in body or is_create:
            try:
                mc = int(body.get("max_containers") if body.get("max_containers") is not None else 1)
            except (ValueError, TypeError):
                return None, "max_containers は整数で指定してください。"
            if not (1 <= mc <= 3):
                return None, "max_containers は 1〜3 の範囲で指定してください。"
            out["max_containers"] = mc

        if "routing_mode" in body or is_create:
            rm = str(body.get("routing_mode") or "burst_only").strip().lower()
            if rm not in ALLOWED_ROUTING_MODES:
                return None, "routing_mode は 'burst_only' または 'primary_gpu' のみ指定できます。"
            out["routing_mode"] = rm

        if "monthly_budget_usd" in body or is_create:
            try:
                mb = float(body.get("monthly_budget_usd") if body.get("monthly_budget_usd") is not None else DEFAULT_MONTHLY_BUDGET_USD)
            except (ValueError, TypeError):
                return None, "monthly_budget_usd は数値で指定してください。"
            if not (1.0 <= mb <= 500.0):
                return None, "monthly_budget_usd は 1.0〜500.0 の範囲で指定してください。"
            out["monthly_budget_usd"] = round(mb, 2)

        if "auto_resume_monthly" in body or is_create:
            out["auto_resume_monthly"] = bool(body.get("auto_resume_monthly", True))

        if "allow_background" in body or is_create:
            out["allow_background"] = bool(body.get("allow_background", False))

        if "enabled" in body:
            out["enabled"] = bool(body.get("enabled", True))

        if "exclusive_guild_id" in body:
            raw_gid = body.get("exclusive_guild_id")
            if raw_gid is None or str(raw_gid).strip() == "":
                out["exclusive_guild_id"] = None
            else:
                gid_s = str(raw_gid).strip()
                if not re.match(r"^[0-9]{15,22}$", gid_s):
                    return None, "特定サーバー専用ギルド ID は 15〜22 桁の数字で指定してください。"
                out["exclusive_guild_id"] = gid_s

        return out, None

    async def _handle_modal_budget_exceeded(self, modal_node: ModalServerlessNode) -> None:
        """予算オートブレーカー発動時のバックグラウンドアプリ停止処理"""
        worker_id = modal_node.worker_id
        try:
            rec = await self.db.get_modal_worker(worker_id, include_secrets=True)
            if not rec:
                return
            tid = rec.get("token_id") or ""
            tsec = rec.get("token_secret") or ""
            app_name = rec.get("app_name") or ""
            if tid and tsec and app_name:
                async with self.modal_deployer.get_worker_lock(worker_id):
                    # デプロイの完了を待つ間に復帰していたら止めない
                    latest = await self.db.get_modal_worker(worker_id)
                    if not latest or latest.get("status") != "budget_paused":
                        return
                    ok, msg = await self.modal_deployer.stop_worker(tid, tsec, app_name)
                if ok:
                    logger.info(f"🛑 [Modal Budget Breaker] Stopped Modal app '{app_name}' ({worker_id}).")
                else:
                    logger.warning(f"⚠️ [Modal Budget Breaker] Stop failed for '{app_name}': {msg}")
            if self.tts_manager and hasattr(self.tts_manager, "unregister_modal_worker_node"):
                self.tts_manager.unregister_modal_worker_node(worker_id)
        except Exception as e:
            logger.warning(f"⚠️ [Modal Budget Breaker] Exception stopping {worker_id}: {e}")

    _MODAL_STABLE_STATUSES = ("deployed", "stopped", "budget_paused", "registered", "error")
    _MODAL_BUSY_MESSAGE = "現在デプロイ・モデル同期・停止のいずれかが実行中です。完了後にもう一度お試しください。"

    def _reserve_modal_job(self, worker_id: str) -> bool:
        """このワーカーへの操作を 1 つに限定する (await を挟まず判定と予約を行う)"""
        if worker_id in self._modal_jobs or self.modal_deployer.get_worker_lock(worker_id).locked():
            return False
        self._modal_jobs.add(worker_id)
        return True

    @classmethod
    def _modal_status_before_job(cls, rec: Dict[str, Any]) -> str:
        """処理中の表示に書き換わる前の状態"""
        for key in ("status", "status_before_job"):
            if rec.get(key) in cls._MODAL_STABLE_STATUSES:
                return str(rec[key])
        return "error"

    async def _start_modal_job(self, worker_id: str, rec: Dict[str, Any], status: str, run: Callable[[str], Awaitable[None]]) -> None:
        """予約済みワーカーの作業前状態を保存し、バックグラウンド処理を始める"""
        async def runner() -> None:
            try:
                await run(worker_id)
            finally:
                self._modal_jobs.discard(worker_id)

        try:
            await self.db.update_modal_worker(
                worker_id,
                {"status": status, "status_before_job": self._modal_status_before_job(rec), "last_error": ""},
            )
            self._modal_deploy_tasks[worker_id] = safe_create_task(runner(), name=f"modal_{status}_{worker_id}")
        except BaseException:
            self._modal_jobs.discard(worker_id)
            raise

    async def resume_budget_paused_modal_workers(self, year_month: str) -> List[str]:
        """月替わりや予算増額で使えるようになったワーカーを再デプロイして復帰させる (失敗時は 1 時間後に再試行)"""
        started: List[str] = []
        for worker_id in await self.db.list_resumable_modal_workers(year_month):
            now = time.monotonic()
            if now - self._modal_resume_attempts.get(worker_id, float("-inf")) < 3600.0:
                continue
            if not self._reserve_modal_job(worker_id):
                continue
            self._modal_resume_attempts[worker_id] = now
            rec = await self.db.get_modal_worker(worker_id)
            if not rec:
                self._modal_jobs.discard(worker_id)
                continue
            logger.info(f"🌅 [Modal] Redeploying budget-paused worker '{worker_id}' for {year_month}.")
            await self._start_modal_job(worker_id, rec, "deploying", self._run_modal_deploy_task)
            started.append(worker_id)
        return started

    def _register_modal_worker_record(self, rec: Dict[str, Any]) -> Optional[ModalServerlessNode]:
        """DB レコード (include_secrets=True) から ModalServerlessNode を構築・プール登録"""
        if not self.tts_manager:
            return None
        if str(rec.get("app_kind") or "tts").strip().lower() == "voice_clone":
            vc_cli = getattr(self.tts_manager, "voice_clone_client", None)
            if vc_cli and hasattr(vc_cli, "register_modal_engine") and bool(rec.get("is_admin_worker", False)):
                vc_cli.register_modal_engine(rec)
            return None
        endpoint = str(rec.get("endpoint_url") or "")
        if not validate_modal_endpoint_url(endpoint):
            return None
        if not rec.get("proxy_key") or not rec.get("proxy_secret"):
            return None
        node = ModalServerlessNode(
            worker_record=rec,
            db=self.db,
            on_budget_exceeded=self._handle_modal_budget_exceeded,
            priority=40,
        )
        self.tts_manager.register_modal_worker_node(node)
        return node

    async def restore_modal_workers_to_pool(self) -> int:
        """起動時に DB 上の deployed 状態 Modal ワーカーを TTSNodePool へ復元登録

        中断した作業の復旧も行うため、稼働系になってから呼ぶ (待機系から呼ぶと稼働系の作業中の状態を壊す)
        """
        if not self.db or not self.tts_manager:
            return 0
        try:
            await self.db.recover_interrupted_modal_deployments()
        except Exception as e:
            logger.warning(f"[Modal] Failed to recover interrupted deployments: {e}")

        restored = 0
        try:
            records = await self.db.list_modal_workers(discord_user_id=None, include_secrets=True)
            for rec in records:
                if rec.get("status") == "deployed" and rec.get("enabled") and rec.get("endpoint_url"):
                    if self._register_modal_worker_record(rec) is not None:
                        restored += 1
            if restored:
                logger.info(f"☁️ [Modal] Restored {restored} deployed Modal serverless worker(s) into node pool.")
        except Exception as e:
            logger.warning(f"[Modal] Failed to restore deployed workers: {e}")
        return restored

    async def _get_modal_worker_with_auth(self, request: web.Request, worker_id: str, include_secrets: bool = False) -> Tuple[Optional[Dict[str, Any]], Optional[web.Response], Dict[str, Any]]:
        """Modal ワーカー取得 + 所有者またはシステム管理者の RBAC 認可"""
        user = self._require_login_user(request)
        if not re.match(r"^mw_[0-9a-f]{12}$", str(worker_id or "")):
            return None, web.json_response({"status": "error", "message": "不正なワーカーIDです。"}, status=400), user
        rec = await self.db.get_modal_worker(worker_id, include_secrets=include_secrets)
        if not rec:
            return None, web.json_response({"status": "error", "message": "Modal ワーカーが見つかりません。"}, status=404), user
        is_sys_admin = await self._is_admin_user(request)
        if (not is_sys_admin) and int(rec.get("discord_user_id") or 0) != int(user["user_id"]):
            return None, web.json_response({"status": "error", "message": "このワーカーを操作する権限がありません。"}, status=403), user
        return rec, None, user

    async def _get_pinned_coeiroink_dirs(self) -> List[str]:
        """ピン留め軽量同期用の頻用 COEIROINK 話者 UUID / ID 一覧を取得"""
        pins: List[str] = []
        try:
            speaker_ids = await self.db.get_pinned_coeiroink_speaker_ids(limit=5, active_days=30)
            for spk_id in speaker_ids:
                if is_clone_speaker_id(spk_id):
                    continue
                v_info = self.config.voices.get(spk_id)
                if not v_info and self.tts_manager:
                    v_info = getattr(self.tts_manager, "_get_voice_config", lambda _: None)(spk_id)
                if v_info and getattr(v_info, "voice_name", None):
                    pins.append(str(v_info.voice_name).split("_")[0])
                elif spk_id:
                    pins.append(str(spk_id))
        except Exception:
            pass
        return pins

    async def _inspect_modal_worker_updates(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        """Modal ワーカーのテンプレート更新・未デプロイモデル・ローカル新規 COEIROINK モデルを判定"""
        reasons: List[str] = []
        needs_model_sync = False
        missing_models: List[str] = []

        cur_tpl = str(rec.get("deployed_template_version") or "")
        if cur_tpl != MODAL_APP_TEMPLATE_VERSION:
            reasons.append(f"template {cur_tpl or 'legacy'} -> {MODAL_APP_TEMPLATE_VERSION}")

        if "coeiroink" in (rec.get("engines") or []):
            pending_cnt = self._modal_models_pending(rec)
            if pending_cnt > 0:
                reasons.append(f"pending_models={pending_cnt}")
            model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models"))
            sync_mode = str(rec.get("coeiroink_sync_mode") or "all")
            pins = await self._get_pinned_coeiroink_dirs() if sync_mode == "pinned" else None

            def _scan_ready_models() -> List[str]:
                targets = self.modal_deployer.select_coeiroink_models_to_sync(model_dir, sync_mode, pins)
                return [name for name, path in targets if (path / "metas.json").is_file()]

            ready_target_names = await asyncio.to_thread(_scan_ready_models)
            deployed_raw = rec.get("deployed_models") if isinstance(rec.get("deployed_models"), list) else (rec.get("synced_models") or [])
            deployed_set = {str(m).strip().lower() for m in deployed_raw if str(m).strip()}
            missing_models = [name for name in ready_target_names if name.lower() not in deployed_set]
            if missing_models:
                needs_model_sync = True
                reasons.append(f"new_coeiroink_models={len(missing_models)}")

        return {
            "needs_update": bool(reasons),
            "needs_model_sync": needs_model_sync,
            "reasons": reasons,
            "missing_models": missing_models,
        }

    async def check_and_auto_update_modal_workers(self) -> List[str]:
        """仕事終了・スリープ後の Modal ワーカーを検出し、追加 GPU 課金ゼロで裏更新を実行"""
        if not self.db or not self.tts_manager:
            return []
        live_nodes = list(getattr(self.tts_manager, "modal_worker_nodes", {}).values())
        now_mono = time.monotonic()
        started: List[str] = []

        for node in live_nodes:
            wid = str(getattr(node, "worker_id", "") or "")
            if not wid or node.status != "deployed" or not node.enabled or node.budget_paused:
                continue
            if float(getattr(node, "effective_cost_usd", 0.0)) >= float(getattr(node, "monthly_budget_usd", 28.0)):
                continue
            if not hasattr(node, "is_idle_after_work") or not node.is_idle_after_work(now_mono=now_mono):
                continue
            marker = node.work_activity_marker()
            if self._modal_auto_update_checked_marker.get(wid, -1.0) == marker:
                continue
            if now_mono < self._modal_auto_update_cooldown.get(wid, 0.0):
                continue
            if wid in self._modal_jobs or self.modal_deployer.get_worker_lock(wid).locked():
                continue

            rec = await self.db.get_modal_worker(wid, include_secrets=False)
            if not rec or rec.get("status") != "deployed" or not rec.get("enabled"):
                continue

            info = await self._inspect_modal_worker_updates(rec)
            if not info["needs_update"]:
                self._modal_auto_update_checked_marker[wid] = marker
                continue

            if not self._reserve_modal_job(wid):
                continue
            skip_sync = not info["needs_model_sync"]
            initial_status = "syncing_models" if info["needs_model_sync"] else "deploying"
            reason_text = ", ".join(info["reasons"])
            logger.info(f"🔄 [Modal Auto-Update] Scheduled post-work update for '{wid}' ({node.label}): {reason_text}")
            await self._start_modal_job(
                wid,
                rec,
                initial_status,
                lambda w, _skip=skip_sync, _r=reason_text: self._run_modal_deploy_task(
                    w,
                    skip_model_sync=_skip,
                    trigger_reason=f"auto_post_work: {_r}",
                ),
            )
            started.append(wid)
        return started

    async def _run_modal_deploy_task(
        self,
        worker_id: str,
        *,
        skip_model_sync: bool = False,
        trigger_reason: str = "manual",
    ) -> None:
        """バックグラウンド非同期タスク: Proxy Token 発行 -> モデル差分同期 -> Modal deploy -> プール登録"""
        lock = self.modal_deployer.get_worker_lock(worker_id)
        if lock.locked():
            return
        async with lock:
            log_lines: List[str] = []
            prev_status = "error"

            async def append_log(msg: str) -> None:
                ts = datetime.now().strftime("%H:%M:%S")
                log_lines.append(f"[{ts}] {msg}")
                safe_text = sanitize_modal_output("\n".join(log_lines))
                await self.db.update_modal_worker(worker_id, {"last_deploy_log": safe_text})

            try:
                rec = await self.db.get_modal_worker(worker_id, include_secrets=True)
                if not rec:
                    return
                prev_status = self._modal_status_before_job(rec)
                tid = rec.get("token_id") or ""
                tsec = rec.get("token_secret") or ""
                if not tid or not tsec:
                    raise RuntimeError("保存済みの Modal API トークンを復号できませんでした。トークンを再登録してください。")

                if trigger_reason != "manual":
                    await append_log(f"仕事完了後の自動更新を開始します ({trigger_reason})...")

                await append_log("Proxy Auth トークンを確認・準備中...")
                proxy_info = await self.modal_deployer.ensure_proxy_token(
                    tid,
                    tsec,
                    worker_id,
                    existing_proxy_token_id=rec.get("proxy_token_id") or "",
                    existing_proxy_key=rec.get("proxy_key") or "",
                    existing_proxy_secret=rec.get("proxy_secret") or "",
                )
                await self.db.update_modal_worker(
                    worker_id,
                    {
                        "proxy_token_id": proxy_info["proxy_token_id"],
                        "proxy_key": proxy_info["proxy_key"],
                        "proxy_secret": proxy_info["proxy_secret"],
                    },
                )

                synced_models = list(rec.get("synced_models") or [])
                if "coeiroink" in (rec.get("engines") or []) and not skip_model_sync:
                    await self.db.update_modal_worker(worker_id, {"status": "syncing_models"})
                    await append_log("COEIROINK モデルの Modal Volume 差分同期を開始します...")
                    model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models"))
                    pins = await self._get_pinned_coeiroink_dirs() if rec.get("coeiroink_sync_mode") == "pinned" else None
                    async def on_model_synced(latest_list: List[str]) -> None:
                        await self.db.update_modal_worker(worker_id, {"synced_models": latest_list})

                    sync_res = await self.modal_deployer.sync_coeiroink_models(
                        tid,
                        tsec,
                        rec["volume_name"],
                        rec.get("coeiroink_sync_mode") or "all",
                        model_dir,
                        pinned_models=pins,
                        known_synced_models=rec.get("synced_models") or [],
                        progress_cb=append_log,
                        on_model_synced=on_model_synced,
                    )
                    synced_models = sync_res["synced_models"]
                    await self.db.update_modal_worker(worker_id, {"synced_models": synced_models})

                await self.db.update_modal_worker(worker_id, {"status": "deploying"})
                rec_latest = await self.db.get_modal_worker(worker_id, include_secrets=True) or rec
                nvme_pins = await self._get_pinned_coeiroink_dirs() if "coeiroink" in (rec_latest.get("engines") or []) else None
                deploy_res = await self.modal_deployer.deploy_worker(rec_latest, pinned_models=nvme_pins, log_cb=append_log)
                endpoint_url = deploy_res["endpoint_url"]
                full_log = sanitize_modal_output(
                    "\n".join(log_lines) + "\n\n--- Modal Deploy Output ---\n" + str(deploy_res.get("log") or ""),
                    secrets_to_mask=(tid, tsec, proxy_info["proxy_key"], proxy_info["proxy_secret"]),
                )
                over_budget = float(rec_latest.get("effective_cost_usd") or 0.0) >= float(rec_latest.get("monthly_budget_usd") or 28.0)
                await self.db.update_modal_worker(
                    worker_id,
                    {
                        "endpoint_url": endpoint_url,
                        "status": "budget_paused" if over_budget else "deployed",
                        "status_before_job": "",
                        "deployed_models": synced_models,
                        "last_error": "",
                        "last_deploy_log": full_log,
                        "deployed_template_version": str(deploy_res.get("template_version") or MODAL_APP_TEMPLATE_VERSION),
                        "last_deployed_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                    },
                )
                if over_budget:
                    # デプロイ中に上限へ達した場合は、使える状態にせず止める
                    await self.modal_deployer.stop_worker(tid, tsec, rec_latest.get("app_name") or "")
                    logger.warning(f"🛑 [Modal] Worker '{worker_id}' reached its budget during deploy. Stopped.")
                    return
                await self.db.clear_modal_budget_paused(worker_id, current_utc_year_month())
                self._modal_resume_attempts.pop(worker_id, None)
                self._modal_auto_update_cooldown.pop(worker_id, None)
                self._modal_auto_update_checked_marker.pop(worker_id, None)
                final_rec = await self.db.get_modal_worker(worker_id, include_secrets=True)
                if final_rec and final_rec.get("enabled"):
                    self._register_modal_worker_record(final_rec)
                logger.info(
                    f"☁️ [Modal] Deployed worker '{worker_id}' (template=v{deploy_res.get('template_version') or MODAL_APP_TEMPLATE_VERSION}) -> {endpoint_url}"
                )
            except Exception as e:
                if trigger_reason != "manual":
                    self._modal_auto_update_cooldown[worker_id] = time.monotonic() + 21600.0
                err_msg = sanitize_modal_output(str(e))
                await append_log(f"ERROR: {err_msg}")
                await self.db.update_modal_worker(
                    worker_id,
                    {
                        # 失敗しても以前のアプリは残っているため、作業前の状態へ戻す
                        "status": prev_status if prev_status in ("deployed", "stopped", "budget_paused") else "error",
                        "status_before_job": "",
                        "last_error": err_msg[:500],
                    },
                )
                logger.warning(f"⚠️ [Modal] Deploy failed for worker '{worker_id}': {err_msg[:300]}")
            finally:
                self._modal_deploy_tasks.pop(worker_id, None)

    async def _run_modal_sync_task(self, worker_id: str) -> None:
        """バックグラウンド非同期タスク: COEIROINK モデル差分同期のみ実施"""
        lock = self.modal_deployer.get_worker_lock(worker_id)
        if lock.locked():
            return
        async with lock:
            log_lines: List[str] = []
            prev_status = "error"

            async def append_log(msg: str) -> None:
                ts = datetime.now().strftime("%H:%M:%S")
                log_lines.append(f"[{ts}] {msg}")
                await self.db.update_modal_worker(worker_id, {"last_deploy_log": sanitize_modal_output("\n".join(log_lines))})

            try:
                rec = await self.db.get_modal_worker(worker_id, include_secrets=True)
                if not rec:
                    return
                prev_status = self._modal_status_before_job(rec)
                tid = rec.get("token_id") or ""
                tsec = rec.get("token_secret") or ""
                model_dir = Path(os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models"))
                pins = await self._get_pinned_coeiroink_dirs() if rec.get("coeiroink_sync_mode") == "pinned" else None
                async def on_model_synced(latest_list: List[str]) -> None:
                    await self.db.update_modal_worker(worker_id, {"synced_models": latest_list})

                sync_res = await self.modal_deployer.sync_coeiroink_models(
                    tid,
                    tsec,
                    rec["volume_name"],
                    rec.get("coeiroink_sync_mode") or "all",
                    model_dir,
                    pinned_models=pins,
                    known_synced_models=rec.get("synced_models") or [],
                    progress_cb=append_log,
                    on_model_synced=on_model_synced,
                )
                # 追加したモデルは再デプロイで初めてコンテナから使えるため、稼働中ノードの対応モデルは変えない
                await self.db.update_modal_worker(
                    worker_id,
                    {
                        "synced_models": sync_res["synced_models"],
                        "status": prev_status,
                        "status_before_job": "",
                        "last_error": "",
                    },
                )
                if prev_status == "deployed" and self._modal_models_pending(await self.db.get_modal_worker(worker_id) or {}):
                    await append_log("追加したモデルは「再デプロイ」後に使えるようになります。")
            except Exception as e:
                err_msg = sanitize_modal_output(str(e))
                await append_log(f"ERROR: {err_msg}")
                await self.db.update_modal_worker(worker_id, {"status": prev_status, "status_before_job": "", "last_error": err_msg[:500]})
            finally:
                self._modal_deploy_tasks.pop(worker_id, None)

    @staticmethod
    def _modal_models_pending(rec: Dict[str, Any]) -> int:
        """同期済みだが、再デプロイするまで使えないモデルの数"""
        deployed = rec.get("deployed_models")
        if not isinstance(deployed, list) or "coeiroink" not in (rec.get("engines") or []):
            return 0
        return len(set(rec.get("synced_models") or []) - set(deployed))

    async def api_modal_workers_list(self, request: web.Request) -> web.Response:
        """Modal ワーカー一覧 (管理者は ?all=1 で全件、一般ユーザーは自分のみ)"""
        user = self._require_login_user(request)
        is_sys_admin = await self._is_admin_user(request)
        scope_user = None if (is_sys_admin and request.query.get("all") == "1") else int(user["user_id"])
        workers = await self.db.list_modal_workers(discord_user_id=scope_user, include_secrets=False)
        live_nodes = getattr(self.tts_manager, "modal_worker_nodes", {}) if self.tts_manager else {}
        for w in workers:
            node = live_nodes.get(w["worker_id"])
            w["in_pool"] = node is not None
            w["is_warm"] = bool(getattr(node, "is_warm", False)) if node else False
            w["active_count"] = int(getattr(node, "active_count", 0)) if node else 0
            w["last_latency_ms"] = round(float(getattr(node, "last_latency_ms", 0.0)), 1) if node else 0.0
            if node is not None:
                w["effective_cost_usd"] = round(float(getattr(node, "effective_cost_usd", w.get("effective_cost_usd", 0.0))), 4)
                if getattr(node, "api_metered_cost_usd", None) is not None:
                    w["api_metered_cost_usd"] = round(float(node.api_metered_cost_usd), 4)
                    w["api_billed_cost_usd"] = round(float(getattr(node, "api_billed_cost_usd", 0.0) or 0.0), 4)
                    w["api_synced_at"] = getattr(node, "api_synced_at", w.get("api_synced_at"))
                    w["billing_source"] = "api_hybrid"
            w["synced_models_count"] = len(w.get("synced_models") or [])
            w["models_pending_redeploy"] = self._modal_models_pending(w) if w.get("status") == "deployed" else 0
            w["latest_template_version"] = MODAL_APP_TEMPLATE_VERSION
            w["template_update_available"] = bool(
                w.get("status") == "deployed"
                and (w.get("deployed_template_version") or "") != MODAL_APP_TEMPLATE_VERSION
            )
            w["is_owner"] = int(w.get("discord_user_id") or 0) == int(user["user_id"])
        return web.json_response({"status": "ok", "workers": workers, "is_admin": is_sys_admin})

    async def api_modal_workers_verify(self, request: web.Request) -> web.Response:
        """Modal API トークンの接続テスト (保存なし)"""
        self._require_login_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "message": "不正な JSON です。"}, status=400)
        token_id = str((body or {}).get("token_id") or "").strip()
        token_secret = str((body or {}).get("token_secret") or "").strip()
        res = await self.modal_deployer.verify_credentials(token_id, token_secret)
        return web.json_response({"status": "ok" if res.get("ok") else "error", **res}, status=200 if res.get("ok") else 400)

    async def api_modal_workers_create(self, request: web.Request) -> web.Response:
        """新規 Modal ワーカーを登録 (トークンは暗号化保存、レスポンスには返さない)"""
        user = self._require_login_user(request)
        is_sys_admin = await self._is_admin_user(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "message": "不正な JSON です。"}, status=400)
        validated, err = self._validate_modal_worker_payload(body or {}, is_create=True)
        if err or not validated:
            return web.json_response({"status": "error", "message": err or "入力エラー"}, status=400)

        owner_name = str(user.get("global_name") or user.get("username") or user["user_id"])
        raw_admin_flag = body.get("is_admin_worker")
        is_admin_flag = (True if raw_admin_flag is None else bool(raw_admin_flag)) and is_sys_admin
        app_kind = "voice_clone" if str(body.get("app_kind") or "tts").strip().lower() == "voice_clone" else "tts"
        if app_kind == "voice_clone" and not (is_sys_admin and is_admin_flag):
            return web.json_response(
                {"status": "error", "message": "VoiceClone 用 Modal ワーカーは管理者専用アカウントでのみ登録できます。"},
                status=403,
            )
        created = await self.db.create_modal_worker(
            discord_user_id=int(user["user_id"]),
            owner_name=owner_name,
            label=validated["label"],
            token_id=validated["token_id"],
            token_secret=validated["token_secret"],
            is_admin_worker=is_admin_flag,
            engines=validated["engines"],
            coeiroink_sync_mode=validated["coeiroink_sync_mode"],
            gpu_type=validated["gpu_type"],
            scaledown_seconds=validated["scaledown_seconds"],
            max_containers=validated["max_containers"],
            routing_mode=validated["routing_mode"],
            monthly_budget_usd=validated["monthly_budget_usd"],
            auto_resume_monthly=validated["auto_resume_monthly"],
            allow_background=validated["allow_background"],
            exclusive_guild_id=validated.get("exclusive_guild_id"),
            app_kind=app_kind,
        )
        logger.info(f"☁️ [Modal] Registered worker '{created.get('worker_id')}' ({validated['label']}) by user {user['user_id']}")
        return web.json_response({"status": "ok", "worker": created}, status=201)

    async def api_modal_workers_update(self, request: web.Request) -> web.Response:
        """Modal ワーカー設定を更新"""
        worker_id = request.match_info.get("worker_id", "")
        rec, err_resp, _user = await self._get_modal_worker_with_auth(request, worker_id, include_secrets=False)
        if err_resp or not rec:
            return err_resp or web.json_response({"status": "error"}, status=404)
        is_sys_admin = await self._is_admin_user(request)
        if worker_id in self._modal_jobs or self.modal_deployer.get_worker_lock(worker_id).locked():
            return web.json_response({"status": "error", "message": self._MODAL_BUSY_MESSAGE}, status=409)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"status": "error", "message": "不正な JSON です。"}, status=400)
        validated, err = self._validate_modal_worker_payload(body or {}, is_create=False)
        if err or not validated:
            return web.json_response({"status": "error", "message": err or "更新項目がありません。"}, status=400)
        if is_sys_admin and "is_admin_worker" in (body or {}):
            validated["is_admin_worker"] = bool(body.get("is_admin_worker"))

        async with self.modal_deployer.get_worker_lock(worker_id):
            if worker_id in self._modal_jobs:
                return web.json_response({"status": "error", "message": self._MODAL_BUSY_MESSAGE}, status=409)
            prev_engines = set(rec.get("engines") or [])
            prev_gpu = str(rec.get("gpu_type") or "T4").upper()
            prev_scaledown = int(rec.get("scaledown_seconds") or 90)
            prev_max_c = int(rec.get("max_containers") or 1)

            await self.db.update_modal_worker(worker_id, validated)
            updated = await self.db.get_modal_worker(worker_id, include_secrets=False)

            new_engines = set((updated or {}).get("engines") or [])
            needs_redeploy = bool(
                (updated and updated.get("status") == "deployed")
                and (
                    new_engines != prev_engines
                    or str(updated.get("gpu_type") or "T4").upper() != prev_gpu
                    or int(updated.get("scaledown_seconds") or 90) != prev_scaledown
                    or int(updated.get("max_containers") or 1) != prev_max_c
                    or "token_id" in validated
                    or "token_secret" in validated
                )
            )

            in_pool = bool(self.tts_manager and worker_id in self.tts_manager.modal_worker_nodes)
            if validated.get("enabled") and updated and updated.get("status") == "deployed" and not in_pool:
                # 無効のまま起動した場合など、プールに居ないワーカーを有効化した
                full_rec = await self.db.get_modal_worker(worker_id, include_secrets=True)
                if full_rec:
                    self._register_modal_worker_record(full_rec)
                    in_pool = True

            if in_pool and worker_id in self.tts_manager.modal_worker_nodes and updated:
                live_node = self.tts_manager.modal_worker_nodes[worker_id]
                safe_live_patch = dict(updated)
                # 外されたエンジンは該当プールから即座に除外して幽霊ノードを残さない
                removed_engines = set(getattr(live_node, "supported_engines", [])) - new_engines
                for rem_eng in removed_engines:
                    rem_pool = getattr(self.tts_manager, f"{rem_eng}_pool", None)
                    if rem_pool and hasattr(rem_pool, "remove_node"):
                        rem_pool.remove_node(live_node.id)
                live_deployed_engines = set(getattr(live_node, "supported_engines", []))
                safe_live_patch["engines"] = [
                    e for e in (updated.get("engines") or [])
                    if e in live_deployed_engines
                ]
                # - gpu_type / scaledown_seconds / max_containers は課金計算・コンテナ設定に直結するため現状維持
                safe_live_patch.pop("gpu_type", None)
                safe_live_patch.pop("scaledown_seconds", None)
                safe_live_patch.pop("max_containers", None)
                # - status 等は DB 側の作業状態 (同期中など)。稼働中のコンテナは動き続けているので反映しない
                for key in ("status", "endpoint_url"):
                    safe_live_patch.pop(key, None)
                live_node.update_from_record(safe_live_patch)

        if "monthly_budget_usd" in validated and updated and updated.get("status") == "budget_paused":
            # 予算を上げた場合は、前回の失敗による待ち時間を挟まず復帰を試みる
            self._modal_resume_attempts.pop(worker_id, None)
            await self.resume_budget_paused_modal_workers(current_utc_year_month())
            updated = await self.db.get_modal_worker(worker_id, include_secrets=False)

        return web.json_response({"status": "ok", "worker": updated, "needs_redeploy": needs_redeploy})

    async def api_modal_workers_deploy(self, request: web.Request) -> web.Response:
        """非同期自動デプロイを開始 (202 Accepted)"""
        worker_id = request.match_info.get("worker_id", "")
        rec, err_resp, _ = await self._get_modal_worker_with_auth(request, worker_id, include_secrets=False)
        if err_resp or not rec:
            return err_resp or web.json_response({"status": "error"}, status=404)
        budget = float(rec.get("monthly_budget_usd") or 28.0)
        if float(rec.get("effective_cost_usd") or 0.0) >= budget:
            return web.json_response(
                {"status": "error", "message": f"今月の消費額が予算上限 (${budget:.2f}) に達しています。上限を上げてからデプロイしてください。"},
                status=409,
            )
        if not self._reserve_modal_job(worker_id):
            return web.json_response({"status": "error", "message": self._MODAL_BUSY_MESSAGE}, status=409)
        await self._start_modal_job(worker_id, rec, "deploying", self._run_modal_deploy_task)
        return web.json_response({"status": "accepted", "worker_id": worker_id, "message": "Modal デプロイを開始しました。"}, status=202)

    async def api_modal_workers_sync_models(self, request: web.Request) -> web.Response:
        """COEIROINK モデル差分同期を非同期開始 (202 Accepted)"""
        worker_id = request.match_info.get("worker_id", "")
        rec, err_resp, _ = await self._get_modal_worker_with_auth(request, worker_id, include_secrets=False)
        if err_resp or not rec:
            return err_resp or web.json_response({"status": "error"}, status=404)
        if "coeiroink" not in (rec.get("engines") or []):
            return web.json_response({"status": "error", "message": "このワーカーでは COEIROINK が有効化されていません。"}, status=400)
        if not self._reserve_modal_job(worker_id):
            return web.json_response({"status": "error", "message": self._MODAL_BUSY_MESSAGE}, status=409)
        await self._start_modal_job(worker_id, rec, "syncing_models", self._run_modal_sync_task)
        return web.json_response({"status": "accepted", "worker_id": worker_id, "message": "COEIROINK モデル差分同期を開始しました。"}, status=202)

    @staticmethod
    def _modal_workspace_key(rec: Dict[str, Any]) -> str:
        """請求がまとめられる単位 (トークン ID 優先で未デプロイ/デプロイ済の重複 CLI 起動を防止)"""
        tid = str(rec.get("token_id") or "").strip()
        if tid:
            return f"token:{tid}"
        host = str(rec.get("endpoint_url") or "").partition("://")[2]
        workspace, sep, _ = host.partition("--")
        return f"ws:{workspace.lower()}" if sep and workspace else f"wid:{rec.get('worker_id')}"

    async def _modal_billing_share(
        self,
        rec: Dict[str, Any],
        all_workers_cache: Optional[List[Dict[str, Any]]] = None,
    ) -> float:
        """公式の請求額はワークスペース合計なので、同居するワーカー間で推定利用額に応じて分ける"""
        key = self._modal_workspace_key(rec)
        all_workers = (
            all_workers_cache
            if all_workers_cache is not None
            else await self.db.list_modal_workers(discord_user_id=None, include_secrets=True)
        )
        siblings = [
            w for w in all_workers
            if self._modal_workspace_key(w) == key or (rec.get("token_id") and w.get("token_id") == rec.get("token_id"))
        ]
        if len(siblings) <= 1:
            return 1.0
        total = sum(float(w.get("est_cost_usd") or 0.0) for w in siblings)
        if total <= 0.0:
            return 1.0 / len(siblings)
        return float(rec.get("est_cost_usd") or 0.0) / total

    async def sync_modal_worker_billing(
        self,
        worker_id: str,
        summary_cache: Optional[Dict[str, Dict[str, Any]]] = None,
        worker_rec: Optional[Dict[str, Any]] = None,
        all_workers_cache: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Modal 公式 billing summary を取得して DB・稼働中ノードへハイブリッド反映する"""
        rec = worker_rec if worker_rec is not None else await self.db.get_modal_worker(worker_id, include_secrets=True)
        if not rec:
            raise RuntimeError("Modal ワーカーが見つかりません。")
        tid = rec.get("token_id") or ""
        tsec = rec.get("token_secret") or ""
        if not tid or not tsec:
            raise RuntimeError("保存済みの Modal API トークンを復号できませんでした。")

        ym = current_utc_year_month()
        cache_key = self._modal_workspace_key(rec)
        summary = (summary_cache or {}).get(cache_key)
        if summary is None:
            summary = await self.modal_deployer.fetch_billing_summary(tid, tsec, year_month=ym)
            if summary_cache is not None:
                summary_cache[cache_key] = summary
        share = await self._modal_billing_share(rec, all_workers_cache=all_workers_cache)

        node = getattr(self.tts_manager, "modal_worker_nodes", {}).get(worker_id) if self.tts_manager else None
        last_synth = float(getattr(node, "_last_synth_monotonic", 0.0)) if node else 0.0
        idle_reset = (last_synth <= 0.0) or ((time.monotonic() - last_synth) >= 1200.0)

        synced = await self.db.sync_modal_billing_summary(
            worker_id=worker_id,
            year_month=ym,
            metered_cost_usd=summary["metered_cost_usd"] * share,
            billed_cost_usd=summary["billed_cost_usd"] * share,
            credits_usd=summary["credits_usd"] * share,
            idle_reset=idle_reset,
        )
        breaker_triggered = False
        if node is not None:
            breaker_triggered = await node.apply_billing_sync(synced)
        elif rec.get("status") == "deployed" and synced["effective_cost_usd"] >= float(rec.get("monthly_budget_usd") or 28.0):
            async with self.modal_deployer.get_worker_lock(worker_id):
                latest = await self.db.get_modal_worker(worker_id)
                if latest and latest.get("status") == "deployed":
                    await self.db.mark_modal_budget_paused(worker_id, ym)
                    app_name = rec.get("app_name") or ""
                    if app_name:
                        await self.modal_deployer.stop_worker(tid, tsec, app_name)
                    if self.tts_manager and hasattr(self.tts_manager, "unregister_modal_worker_node"):
                        self.tts_manager.unregister_modal_worker_node(worker_id)
                    breaker_triggered = True
        synced["breaker_triggered"] = breaker_triggered
        return synced

    async def sync_all_modal_workers_billing(self) -> int:
        """登録済み全有効 (デプロイ済/予算停止中) Modal ワーカーの公式請求サマリーを 1 クエリで集約同期"""
        if not self.db:
            return 0
        try:
            all_workers = await self.db.list_modal_workers(discord_user_id=None, include_secrets=True)
        except Exception as e:
            logger.debug(f"[Modal Billing Sync] list error: {e}")
            return 0
        synced_count = 0
        summary_cache: Dict[str, Dict[str, Any]] = {}
        for w in all_workers:
            if not w.get("enabled"):
                continue
            if w.get("status") not in ("deployed", "budget_paused"):
                continue
            wid = str(w.get("worker_id") or "")
            if not wid:
                continue
            try:
                await self.sync_modal_worker_billing(
                    wid,
                    summary_cache,
                    worker_rec=w,
                    all_workers_cache=all_workers,
                )
                synced_count += 1
            except Exception as e:
                logger.warning(f"⚠️ [Modal Billing Sync] Failed for worker '{wid}': {sanitize_modal_output(str(e))[:200]}")
        if synced_count:
            logger.info(f"💳 [Modal Billing Sync] Synced official billing summary for {synced_count} worker(s).")
        return synced_count

    async def start_modal_billing_sync_loop(self, interval_seconds: float = 1800.0) -> None:
        """30 分間隔で全 Modal ワーカーの公式 billing summary を定期同期するバックグラウンドループ"""
        logger.info(f"💳 [Modal Billing Sync] Loop started (interval={interval_seconds:.0f}s).")
        try:
            await asyncio.sleep(30.0)
            await self.sync_all_modal_workers_billing()
            while True:
                await asyncio.sleep(interval_seconds)
                await self.sync_all_modal_workers_billing()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[Modal Billing Sync] Loop error: {e}", exc_info=True)

    async def api_modal_workers_sync_billing(self, request: web.Request) -> web.Response:
        """Modal 公式 billing summary を手動同期する API (所有者または管理者のみ)"""
        worker_id = request.match_info.get("worker_id", "")
        rec, err_resp, _ = await self._get_modal_worker_with_auth(request, worker_id, include_secrets=False)
        if err_resp or not rec:
            return err_resp or web.json_response({"status": "error"}, status=404)
        try:
            synced = await self.sync_modal_worker_billing(worker_id)
            updated = await self.db.get_modal_worker(worker_id, include_secrets=False)
            msg = (
                f"Modal 公式請求と同期しました (消費: ${synced['effective_cost_usd']:.4f} / 実請求: ${synced['api_billed_cost_usd']:.2f})"
            )
            if synced.get("breaker_triggered"):
                msg += " ※上限到達のため自動停止しました"
            return web.json_response({"status": "ok", "billing": synced, "worker": updated, "message": msg})
        except Exception as e:
            safe_err = sanitize_modal_output(str(e))
            return web.json_response({"status": "error", "message": safe_err[:300]}, status=500)

    async def api_modal_workers_stop(self, request: web.Request) -> web.Response:
        """Modal アプリを停止しプールから切り離す"""
        worker_id = request.match_info.get("worker_id", "")
        rec, err_resp, user = await self._get_modal_worker_with_auth(request, worker_id, include_secrets=True)
        if err_resp or not rec:
            return err_resp or web.json_response({"status": "error"}, status=404)
        if not self._reserve_modal_job(worker_id):
            return web.json_response({"status": "error", "message": self._MODAL_BUSY_MESSAGE}, status=409)
        try:
            async with self.modal_deployer.get_worker_lock(worker_id):
                if self.tts_manager:
                    self.tts_manager.unregister_modal_worker_node(worker_id)
                    vc_cli = getattr(self.tts_manager, "voice_clone_client", None)
                    if vc_cli and hasattr(vc_cli, "unregister_modal_engine"):
                        vc_cli.unregister_modal_engine(worker_id)
                ok, msg = await self.modal_deployer.stop_worker(rec.get("token_id") or "", rec.get("token_secret") or "", rec.get("app_name") or "")
                await self.db.update_modal_worker(
                    worker_id,
                    {"status": "stopped", "status_before_job": "", "last_error": "" if ok else sanitize_modal_output(msg)[:300]},
                )
        finally:
            self._modal_jobs.discard(worker_id)
        logger.info(f"🛑 [Modal] Stopped worker '{worker_id}' (by user {user['user_id']}, ok={ok})")
        return web.json_response({"status": "ok" if ok else "error", "message": "Modal アプリを停止しました。" if ok else msg}, status=200 if ok else 500)

    async def api_modal_workers_delete(self, request: web.Request) -> web.Response:
        """完全撤去: プール除外 + アプリ停止 + Proxy Token 削除 + DB/暗号化トークン削除

        Modal 側の後始末に失敗したら、やり直せるよう登録を残す (?force=1 なら登録だけでも削除する)
        """
        worker_id = request.match_info.get("worker_id", "")
        rec, err_resp, user = await self._get_modal_worker_with_auth(request, worker_id, include_secrets=True)
        if err_resp or not rec:
            return err_resp or web.json_response({"status": "error"}, status=404)
        force = request.query.get("force") == "1"
        if not self._reserve_modal_job(worker_id):
            return web.json_response({"status": "error", "message": self._MODAL_BUSY_MESSAGE}, status=409)
        try:
            async with self.modal_deployer.get_worker_lock(worker_id):
                if self.tts_manager:
                    self.tts_manager.unregister_modal_worker_node(worker_id)
                    vc_cli = getattr(self.tts_manager, "voice_clone_client", None)
                    if vc_cli and hasattr(vc_cli, "unregister_modal_engine"):
                        vc_cli.unregister_modal_engine(worker_id)
                teardown = await self.modal_deployer.teardown_worker(rec)
                if teardown.get("warnings") and not force:
                    detail = sanitize_modal_output(" / ".join(str(m) for m in teardown["warnings"]))[:400]
                    await self.db.update_modal_worker(
                        worker_id, {"status": "error", "status_before_job": "", "last_error": f"撤去失敗: {detail}"}
                    )
                    return web.json_response(
                        {
                            "status": "error",
                            "can_force": True,
                            "teardown": teardown,
                            "message": f"Modal 側の撤去に失敗したため、登録を残しました: {detail}",
                        },
                        status=502,
                    )
                await self.db.delete_modal_worker(worker_id)
        finally:
            self._modal_jobs.discard(worker_id)
        logger.info(f"🗑️ [Modal] Removed worker '{worker_id}' (by user {user['user_id']}, teardown={teardown})")
        return web.json_response({"status": "ok", "teardown": teardown})

    async def api_admin_setup_tokens(self, request: web.Request) -> web.Response:
        """ログイン中のシステム最高管理者向けにノードセットアップ用トークン (Worker / Standby) を取得"""
        user = self._require_login_user(request)
        if not await self._is_admin_user(request):
            raise web.HTTPForbidden(text="Admin permission required")

        user_id = int(user.get("user_id") or user.get("id") or 0)
        owner_name = str(user.get("global_name") or user.get("username") or f"Admin-{user_id}")
        clean_owner = re.sub(r"^[【\[].*?[】\]]\s*", "", owner_name).strip() or owner_name

        worker_token = await self.db.get_or_create_node_setup_token(user_id, clean_owner, "worker")
        standby_token = await self.db.get_or_create_node_setup_token(user_id, clean_owner, "standby")
        return web.json_response({
            "status": "ok",
            "worker_token": worker_token,
            "standby_token": standby_token,
            "owner_name": clean_owner,
            "owner_user_id": user_id
        })

    async def api_admin_setup_tokens_rotate(self, request: web.Request) -> web.Response:
        """ログイン中システム最高管理者のセットアップ用トークンを失効・再生成"""
        user = self._require_login_user(request)
        if not await self._is_admin_user(request):
            raise web.HTTPForbidden(text="Admin permission required")

        user_id = int(user.get("user_id") or user.get("id") or 0)
        owner_name = str(user.get("global_name") or user.get("username") or f"Admin-{user_id}")
        clean_owner = re.sub(r"^[【\[].*?[】\]]\s*", "", owner_name).strip() or owner_name

        await self.db.revoke_node_setup_tokens(user_id)
        _, new_worker = await self.db.create_node_setup_token(user_id, clean_owner, "worker")
        _, new_standby = await self.db.create_node_setup_token(user_id, clean_owner, "standby")
        logger.info(f"🔑 [SetupToken] Rotated setup tokens for user {user_id} ({clean_owner})")
        return web.json_response({
            "status": "ok",
            "worker_token": new_worker,
            "standby_token": new_standby,
            "owner_name": clean_owner,
            "owner_user_id": user_id
        })

    async def api_worker_ws(self, request: web.Request) -> web.WebSocketResponse:
        """
        リモートボランティアWorkerノード用 WebSocket ゲートウェイ
        Worker (外部PC/GPUノード等) が外向きにMasterへ常時接続し、Masterからの音声合成要求を双方向中継する
        """
        # 個人トークン = ボランティア (所有者あり)、Setup Token = クラスタ (所有者あり)、共有トークン = クラスタ (または管理者自身のボランティア)
        token = self._extract_worker_token(request)
        volunteer_owner: Optional[Dict[str, Any]] = None
        cluster_token_owner: Optional[Dict[str, Any]] = None
        if token.startswith(VOLUNTEER_TOKEN_PREFIX):
            volunteer_owner = await self.db.resolve_volunteer_token(token)
            if not volunteer_owner:
                raise web.HTTPUnauthorized(text="Invalid or revoked volunteer token")
        elif token.startswith(CLUSTER_WORKER_TOKEN_PREFIX):
            cluster_token_owner = await self.db.resolve_node_setup_token(token, "worker")
            if not cluster_token_owner:
                raise web.HTTPUnauthorized(text="Invalid or revoked cluster worker token")
        elif not self._verify_worker_auth(request):
            raise web.HTTPUnauthorized(text="Unauthorized worker token")

        ws = web.WebSocketResponse(heartbeat=20.0, max_msg_size=32 * 1024 * 1024)
        await ws.prepare(request)

        ws_node: Optional[Any] = None
        worker_node_id: Optional[str] = None
        logger.info(f"🔌 [WorkerWS] New WebSocket connection from {request.remote}")

        try:
            async for msg in ws:
                if msg.type == web.WSMsgType.BINARY:
                    if ws_node is not None:
                        try:
                            req_id, chunk_index, is_final, payload = unpack_binary_chunk(msg.data)
                            ws_node.on_binary_chunk(req_id, chunk_index, is_final, payload)
                        except Exception as e:
                            logger.warning(f"⚠️ [WorkerWS] Error handling binary chunk from {worker_node_id}: {e}")

                elif msg.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except Exception:
                        continue

                    msg_type = data.get("type")
                    if msg_type == "register":
                        worker_node_id = data.get("node_id", f"ws_worker_{int(time.time())}")
                        node_name = data.get("node_name", worker_node_id)
                        supported_engines = data.get("supported_engines") or data.get("engines") or ["voicevox"]
                        supported_models = data.get("supported_models", {})
                        capacity = int(data.get("capacity", 2))
                        specs = data.get("specs", {})
                        priority = int(data.get("priority", 50))
                        exclusive_guild_id = data.get("exclusive_guild_id")
                        if volunteer_owner:
                            # 端末 ID からノード ID を安定化 (同じ PC は再接続しても同じノード)
                            device_id = re.sub(r"[^0-9a-fA-F]", "", str(data.get("device_id") or ""))[:8].lower()
                            if not device_id:
                                device_id = hashlib.sha256(str(node_name).encode("utf-8")).hexdigest()[:8]
                            worker_node_id = f"volunteer_{str(volunteer_owner['discord_user_id'])[-6:]}_{device_id}"
                            is_cluster_worker = False
                        else:
                            is_cluster_worker = bool(data.get("is_cluster_worker") or str(worker_node_id).startswith("worker_"))

                        # 既に常設 HTTP クラスタノードとして「直接HTTP到達可能な状態で」プール内に登録されているかチェック
                        has_active_http_node = False
                        for p in (self.tts_manager.voicevox_pool, self.tts_manager.sharevox_pool, self.tts_manager.coeiroink_pool):
                            if hasattr(p, "nodes"):
                                for n in p.nodes:
                                    nid = getattr(n, "id", "")
                                    if (
                                        (nid == worker_node_id or nid.startswith(f"{worker_node_id}_"))
                                        and not getattr(n, "is_ws", False)
                                        and getattr(n, "is_direct_reachable", True)
                                    ):
                                        has_active_http_node = True
                                        break
                            if has_active_http_node:
                                break

                        # WS 接続の保持
                        self.worker_ws_connections[worker_node_id] = ws

                        if has_active_http_node:
                            # 既に HTTP クラスタノードとして健全稼働中のため、重複するボランティアノードとしてのプール追加を抑止
                            logger.info(f"ℹ️ [WorkerWS] Node '{worker_node_id}' already has active HTTP cluster engines. Skipping duplicate volunteer pool registration.")
                        else:
                            # WSWorkerNode を生成して TTSManager のプール群へ登録
                            ws_node = WSWorkerNode(
                                node_id=worker_node_id,
                                node_name=node_name,
                                ws=ws,
                                supported_engines=supported_engines,
                                capacity=capacity,
                                specs=specs,
                                priority=priority,
                                exclusive_guild_id=exclusive_guild_id,
                                supported_models=supported_models
                            )
                            # クラスタノードとして接続された場合は is_volunteer を False に設定
                            if is_cluster_worker:
                                ws_node.is_volunteer = False
                            if cluster_token_owner:
                                ws_node.owner_user_id = int(cluster_token_owner["discord_user_id"])
                                ws_node.owner_name = cluster_token_owner.get("owner_name") or ""
                                try:
                                    await self.db.update_worker_owner(
                                        worker_node_id, ws_node.owner_name, ws_node.owner_user_id, owner_user_id=ws_node.owner_user_id
                                    )
                                    if worker_node_id in self.cluster_workers:
                                        self.cluster_workers[worker_node_id]["owner_name"] = ws_node.owner_name
                                        self.cluster_workers[worker_node_id]["owner_user_id"] = ws_node.owner_user_id
                                        self._save_cluster_workers()
                                    logger.info(f"🔑 [WorkerWS] Setup Token により Cluster Worker '{worker_node_id}' を「{ws_node.owner_name}」({ws_node.owner_user_id}) にバインドしました。")
                                except Exception as c_err:
                                    logger.warning(f"[WorkerWS] Failed to update cluster worker owner: {c_err}")
                            if volunteer_owner:
                                ws_node.owner_user_id = int(volunteer_owner["discord_user_id"])
                                ws_node.owner_name = volunteer_owner.get("owner_name") or ""
                                ws_node.token_id = volunteer_owner["token_id"]
                                self.volunteer_ws_by_token.setdefault(ws_node.token_id, set()).add(ws)
                                try:
                                    await self.db.upsert_volunteer_device(
                                        worker_node_id, ws_node.token_id, ws_node.owner_user_id, ws_node.owner_name, str(node_name)
                                    )
                                except Exception as dev_err:
                                    logger.warning(f"[WorkerWS] Failed to record volunteer device: {dev_err}")
                            await self._worker_settings()
                            ws_node.turned_off_engines = set(self._engine_states.get(str(worker_node_id), {}))
                            self.tts_manager.register_ws_worker_node(ws_node)

                        ack = {
                            "type": "register_ack",
                            "status": "ok",
                            "node_id": worker_node_id,
                            "exclusive_guild_id": exclusive_guild_id,
                            "heartbeat_interval_sec": 10.0
                        }
                        idle_policy = await self._idle_policy_payload(str(worker_node_id))
                        if idle_policy is not None:
                            ack["idle_policy"] = idle_policy
                        await ws.send_json(ack)
                        scope_desc = f" (Dedicated to Guild {exclusive_guild_id})" if exclusive_guild_id else " (Global Shared)"
                        models_desc = f" - Models: {list(supported_models.keys())}" if supported_models else ""
                        node_type_desc = "Cluster Worker Tunnel" if is_cluster_worker else "Volunteer Worker"
                        logger.info(f"✅ [WorkerWS] {node_type_desc} connected: {worker_node_id} ({node_name}){scope_desc} - Engines: {supported_engines}{models_desc}")

                    elif msg_type == "heartbeat":
                        if ws_node is not None:
                            hb = HeartbeatMessage(
                                node_id=worker_node_id or "",
                                active_tasks=int(data.get("active_tasks", 0)),
                                cpu_percent=float(data.get("cpu_percent", 0.0)),
                                memory_percent=float(data.get("memory_percent", 0.0)),
                                engine_status=data.get("engine_status", {}),
                                uptime_sec=float(data.get("uptime_sec", 0.0)),
                                supported_models=data.get("supported_models", {})
                            )
                            ws_node.update_from_heartbeat(hb)
                        hb_ack = {"type": "heartbeat_ack", "server_time": time.time()}
                        idle_policy = await self._idle_policy_payload(str(worker_node_id or ""))
                        if idle_policy is not None:
                            hb_ack["idle_policy"] = idle_policy
                        await ws.send_json(hb_ack)

                    elif msg_type == "synthesize_error":
                        if ws_node is not None:
                            req_id = data.get("req_id", "")
                            err_msg = data.get("error_message", "Unknown worker error")
                            ws_node.on_error(req_id, err_msg)

                    elif msg_type == "synthesize_response":
                        # 後方互換性: Base64フォールバック
                        req_id = data.get("req_id")
                        if ws_node is not None and req_id:
                            if data.get("error"):
                                ws_node.on_error(req_id, data["error"])
                            else:
                                audio_bytes = base64.b64decode(data.get("audio_b64", ""))
                                ws_node.on_binary_chunk(req_id, 0, True, audio_bytes)

                elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.ERROR):
                    break
        finally:
            if volunteer_owner:
                self.volunteer_ws_by_token.get(volunteer_owner["token_id"], set()).discard(ws)
            if ws_node is not None:
                await ws_node.close()
                self.tts_manager.unregister_ws_worker_node(ws_node.id)
            if worker_node_id:
                self.worker_ws_connections.pop(worker_node_id, None)
                logger.info(f"🔌 [WorkerWS] Volunteer Worker disconnected: {worker_node_id}")

        return ws

    # --- ライフサイクル ---

    def _init_internal_token(self) -> None:
        """update.sh など、コンテナ内部からの運用 API 呼び出し用トークンを起動ごとに発行してファイルへ保存"""
        token = secrets.token_urlsafe(32)
        tmp_path = INTERNAL_TOKEN_FILE + ".tmp"
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(token)
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, INTERNAL_TOKEN_FILE)
            self._internal_token = token
        except Exception as e:
            self._internal_token = ""
            logger.warning(f"⚠️ 内部運用トークンを保存できませんでした (update.sh からの更新通知は無効): {e}")

    def _is_internal_request(self, request: web.Request) -> bool:
        """コンテナ内部 (ループバック直結) から内部トークン付きで呼ばれた運用 API リクエストか。
        プロキシ / Cloudflare 経由のリクエストは、トークンが一致しても受け付けない"""
        token = getattr(self, "_internal_token", "")
        provided = request.headers.get(INTERNAL_TOKEN_HEADER, "")
        if not token or not provided or not hmac.compare_digest(provided.encode(), token.encode()):
            return False
        if self._is_wan_request(request) or "X-Forwarded-For" in request.headers:
            return False
        peer = request.transport.get_extra_info("peername") if request.transport else None
        host = peer[0] if isinstance(peer, (tuple, list)) and peer else ""
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    async def start(self):
        """Webサーバーを非同期起動"""
        self._init_internal_token()
        await self._apply_engine_states()
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, self.config.web_host, self.config.web_port)
        await self.site.start()
        logger.info(f"WebUI server started on http://{self.config.web_host}:{self.config.web_port}")

        # .env の DISCORD_OWNER_USER_ID による起動時初期バインド (非同期実行)
        if getattr(self.config, "discord_owner_user_id", 0):
            asyncio.create_task(self._auto_bind_host_nodes_owner(
                {"id": self.config.discord_owner_user_id},
                is_admin=True
            ))

    async def stop(self):
        """Webサーバーおよび進行中デプロイ・WS接続を安全に停止"""
        pending_tasks = [t for t in list(self._modal_deploy_tasks.values()) if t and not t.done()]
        for t in pending_tasks:
            t.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        self._modal_deploy_tasks.clear()

        for cid, conn in list(self.worker_ws_connections.items()):
            try:
                ws = getattr(conn, "ws", conn)
                if hasattr(ws, "close") and not ws.closed:
                    await ws.close(code=1001, message=b"Server shutting down")
            except Exception:
                pass
        self.worker_ws_connections.clear()

        if self.site:
            await self.site.stop()
        if self.runner:
            await self.runner.cleanup()
        logger.info("WebUI server stopped.")
