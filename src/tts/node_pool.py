"""
マルチノード / 分散コンピュートワーカー管理プール (TTSNodePool)
- 共用マシンへの配慮: 各ノードごとに max_concurrent (同時実行数上限) を厳格に制限
- 動的スペック適応: WorkerのGPU/CPU/RAMスペックに応じた優先度・並列数の動的調整
- 動的自動登録 & ハートビート監視: Workerからの自動接続と死活監視 (オフライン時自動切り離し)
"""

import os
import re
import contextvars
import functools
import json
import asyncio
import time
import logging
from urllib.parse import urlparse
from pathlib import Path
from contextlib import contextmanager
from typing import List, Optional, Dict, Any, Tuple, Set, Iterator
import aiohttp
from src.config import TTSNodeConfig
from src.tts.base import TTSConnectionError, TTSError, UnsupportedStyleError
from src.utils.latency_profiler import latency_profiler
from src.utils.alert_service import (
    alert_service,
    CATEGORY_WORKER_ENGINE,
    CATEGORY_MASTER_ENGINE,
    CATEGORY_WORKER,
    SEVERITY_ERROR,
    SEVERITY_WARNING
)
from src.utils.system_info import get_host_system_info
from src.utils.worker_auth import agent_auth_headers

logger = logging.getLogger(__name__)

# ボイスクローン推論実行中ホストの参照カウンタ (同一ホスト上の通常 GPU ノードへ軽量ペナルティ +300ms)
_VOICE_CLONE_BUSY_HOSTS: Dict[str, int] = {}
VOICE_CLONE_COEXIST_PENALTY_MS: float = 300.0


def _extract_host_key(url_or_host: str) -> str:
    s = str(url_or_host or "").strip()
    if not s:
        return ""
    if "://" in s:
        try:
            return (urlparse(s).hostname or "").strip().lower()
        except Exception:
            return ""
    if ":" in s and not s.startswith("["):
        return s.split(":", 1)[0].strip().lower()
    return s.lower()


def mark_voice_clone_host_busy(url_or_host: str) -> str:
    host = _extract_host_key(url_or_host)
    if host:
        _VOICE_CLONE_BUSY_HOSTS[host] = _VOICE_CLONE_BUSY_HOSTS.get(host, 0) + 1
    return host


def unmark_voice_clone_host_busy(url_or_host: str) -> None:
    host = _extract_host_key(url_or_host)
    if not host:
        return
    cur = _VOICE_CLONE_BUSY_HOSTS.get(host, 0) - 1
    if cur <= 0:
        _VOICE_CLONE_BUSY_HOSTS.pop(host, None)
    else:
        _VOICE_CLONE_BUSY_HOSTS[host] = cur


def is_voice_clone_host_busy(url_or_host: str) -> bool:
    host = _extract_host_key(url_or_host)
    return bool(host and _VOICE_CLONE_BUSY_HOSTS.get(host, 0) > 0)


@contextmanager
def voice_clone_host_busy_context(url_or_host: str) -> Iterator[None]:
    host = mark_voice_clone_host_busy(url_or_host)
    try:
        yield
    finally:
        if host:
            unmark_voice_clone_host_busy(host)

_RE_STRIP_STYLE_SUFFIX = re.compile(r'[_\:]\d+$')

# 動的Tierルーティング設定 (デフォルト: GPU+RAMDisk, CPU+RAMDisk, GPU+SSD, CPU+SSD)
DEFAULT_TIER_ROUTING_ORDER: List[str] = ["gpu_ram", "cpu_ram", "gpu_ssd", "cpu_ssd"]

# エンジン別設定 (未設定時は default を参照)
_tier_routing_by_engine: Dict[str, List[str]] = {
    "default": list(DEFAULT_TIER_ROUTING_ORDER),
    "coeiroink": list(DEFAULT_TIER_ROUTING_ORDER),
    "voicevox": list(DEFAULT_TIER_ROUTING_ORDER),
    "sharevox": list(DEFAULT_TIER_ROUTING_ORDER),
}

TIER_METADATA: Dict[str, Dict[str, str]] = {
    "gpu_ram": {
        "name": "GPU + RAMDisk",
        "description": "GPU高速推論 & メモリ常駐 (最速・即時応答)",
        "badge": "最速",
        "badge_color": "#00ffcc"
    },
    "cpu_ram": {
        "name": "CPU + RAMDisk",
        "description": "CPU高速推論 & メモリ常駐 (GPU温存・即時応答)",
        "badge": "高速",
        "badge_color": "#5865f2"
    },
    "gpu_ssd": {
        "name": "GPU + SSD",
        "description": "GPU高速推論 & SSDモデル (中速・大容量モデル)",
        "badge": "中速",
        "badge_color": "#f39c12"
    },
    "cpu_ssd": {
        "name": "CPU + SSD",
        "description": "汎用CPU & SSDモデル (低速フォールバック)",
        "badge": "最小",
        "badge_color": "#95a5a6"
    }
}

SUPPORTED_ROUTING_ENGINES = [
    {"id": "default", "name": "共通デフォルト", "icon": "🌐"},
    {"id": "coeiroink", "name": "COEIROINK", "icon": "🎨"},
    {"id": "voicevox", "name": "VOICEVOX", "icon": "🔊"},
    {"id": "sharevox", "name": "SHAREVOX", "icon": "📢"},
]

TIER_ROUTING_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent / "data" / "tier_routing.json"

def get_tier_routing_order(engine: Optional[str] = None) -> List[str]:
    """指定エンジン（またはデフォルト）のTierルーティング優先順位を取得"""
    global _tier_routing_by_engine
    if engine:
        eng_clean = str(engine).strip().lower()
        if eng_clean in _tier_routing_by_engine:
            return list(_tier_routing_by_engine[eng_clean])
    return list(_tier_routing_by_engine.get("default", DEFAULT_TIER_ROUTING_ORDER))

def get_all_tier_routing_orders() -> Dict[str, List[str]]:
    """全エンジンのTierルーティング優先順位を取得"""
    global _tier_routing_by_engine
    return {k: list(v) for k, v in _tier_routing_by_engine.items()}

def set_tier_routing_order(engine: str, order: List[str]) -> bool:
    """指定エンジンのTierルーティング優先順位を検証して設定"""
    global _tier_routing_by_engine
    valid_keys = {"gpu_ram", "cpu_ram", "gpu_ssd", "cpu_ssd"}
    if isinstance(order, list) and len(order) == 4 and set(order) == valid_keys:
        eng_clean = str(engine).strip().lower()
        _tier_routing_by_engine[eng_clean] = list(order)
        return True
    return False

def load_tier_routing_from_disk() -> None:
    """ディスクからTierルーティング設定をロード"""
    global _tier_routing_by_engine
    try:
        if TIER_ROUTING_CONFIG_PATH.exists():
            data = json.loads(TIER_ROUTING_CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                engines = data.get("engines")
                if isinstance(engines, dict):
                    for eng, ord_list in engines.items():
                        set_tier_routing_order(eng, ord_list)
                single_order = data.get("tier_order")
                if single_order and isinstance(single_order, list):
                    set_tier_routing_order("default", single_order)
            logger.info(f"Loaded dynamic tier routing orders from disk: {_tier_routing_by_engine}")
    except Exception as e:
        logger.warning(f"Failed to load tier routing order from disk: {e}")

def save_tier_routing_to_disk(engine_orders: Optional[Dict[str, List[str]]] = None) -> bool:
    """Tierルーティング設定をディスクに永続化保存"""
    global _tier_routing_by_engine
    if engine_orders:
        for eng, ord_list in engine_orders.items():
            set_tier_routing_order(eng, ord_list)
    try:
        TIER_ROUTING_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "engines": get_all_tier_routing_orders(),
            "tier_order": get_tier_routing_order("default")
        }
        TIER_ROUTING_CONFIG_PATH.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8"
        )
        logger.info(f"Saved dynamic tier routing orders to disk: {payload}")
        return True
    except Exception as e:
        logger.error(f"Failed to save tier routing order: {e}")
        return False

# モジュールインポート時にディスクから最新設定を読み込み
load_tier_routing_from_disk()

_HEX12_RE = re.compile(r"^[0-9a-fA-F]{12}$")

# COEIROINK キャラクターUUID <-> モデルディレクトリ名（小文字）相互マッピング辞書
COEIROINK_MODEL_MAPPING: Dict[str, str] = {
    "b28bb401-bc43-c9c7-77e4-77a2bbb4b283": "dia-2.1.0",
    "dia-2.1.0": "b28bb401-bc43-c9c7-77e4-77a2bbb4b283",
    "a60ebf6c-626a-7ce6-5d69-c92bf2a1a1d0": "ofutonp-2.1.1",
    "ofutonp-2.1.1": "a60ebf6c-626a-7ce6-5d69-c92bf2a1a1d0",
    "f8be6104-aa0e-11f1-b3bf-0242ac1c000c": "f8be6104-aa0e-11f1-b3bf-0242ac1c000c",
    "297a5b91-f88a-6951-5841-f1e648b2e594": "kana-2.0.0",
    "kana-2.0.0": "297a5b91-f88a-6951-5841-f1e648b2e594",
    "d41bcbd9-f4a9-4e10-b000-7a431568dd01": "kanae-2.1.0",
    "kanae-2.1.0": "d41bcbd9-f4a9-4e10-b000-7a431568dd01",
    "d312d0fb-d38d-434e-825d-cbcbfd105ad0": "ginga-2.2.0",
    "ginga-2.2.0": "d312d0fb-d38d-434e-825d-cbcbfd105ad0",
    "292ea286-3d5f-f1cc-157c-66462a6a9d08": "mana-2.1.0",
    "mana-2.1.0": "292ea286-3d5f-f1cc-157c-66462a6a9d08",
    "d31b5442-dddb-11ec-82ba-0242ac1c0002": "d31b5442-dddb-11ec-82ba-0242ac1c0002",
    "d219f5ab-a50b-4d99-a26a-a9fc213e9100": "aoba-2.0.1",
    "aoba-2.0.1": "d219f5ab-a50b-4d99-a26a-a9fc213e9100",
    "cc1153b4-d20c-46dd-a308-73ca38c0e85a": "croix-2.1.0",
    "croix-2.1.0": "cc1153b4-d20c-46dd-a308-73ca38c0e85a",
    "cc213e6d-d847-45b5-a1df-415744c890f2": "andzie-2.0.0",
    "andzie-2.0.0": "cc213e6d-d847-45b5-a1df-415744c890f2",
    "c97966b1-d80c-04f5-aba5-d30a92843b59": "arma-2.0.0",
    "arma-2.0.0": "c97966b1-d80c-04f5-aba5-d30a92843b59",
    "cb11bdbd-78fc-4f16-b528-a400bae1782d": "lilin-2.1.0",
    "lilin-2.1.0": "cb11bdbd-78fc-4f16-b528-a400bae1782d",
    "d1143ac1-c486-4273-92ef-a30938d01b91": "ayaka-2.0.2",
    "ayaka-2.0.2": "d1143ac1-c486-4273-92ef-a30938d01b91",
    "3c37646f-3881-5374-2a83-149267990abc": "tsukuyomichan-2.0.0",
    "tsukuyomichan-2.0.0": "3c37646f-3881-5374-2a83-149267990abc",
    "d93140ec-d365-11ec-8f1d-0242ac1c0002": "amitaro-10.0",
    "amitaro-10.0": "d93140ec-d365-11ec-8f1d-0242ac1c0002",
    "cc31327e-6617-446f-ba41-eb88f89b8fce": "ameno-2.0.0",
    "ameno-2.0.0": "cc31327e-6617-446f-ba41-eb88f89b8fce"
}


def register_dynamic_coeiroink_models(mapping: Dict[str, str]) -> int:
    """
    Workerのハートビートやローカルの metas.json スキャンから得られた
    COEIROINK キャラクターUUID <-> モデルディレクトリ名 のマッピングを動的に双方向登録する。
    """
    if not mapping or not isinstance(mapping, dict):
        return 0
    added = 0
    for k, v in mapping.items():
        k_clean = str(k).strip().lower()
        v_clean = str(v).strip().lower()
        if not k_clean or not v_clean:
            continue
        if COEIROINK_MODEL_MAPPING.get(k_clean) != v_clean:
            COEIROINK_MODEL_MAPPING[k_clean] = v_clean
            added += 1
        if COEIROINK_MODEL_MAPPING.get(v_clean) != k_clean:
            COEIROINK_MODEL_MAPPING[v_clean] = k_clean
            added += 1
    return added


def scan_local_coeiroink_models(model_dir: Optional[str] = None) -> Dict[str, str]:
    """
    ローカルの COEIROINK モデルディレクトリ配下の metas.json を走査し、
    {dir_name: speaker_uuid} の辞書を返すと同時に COEIROINK_MODEL_MAPPING を動的更新する。
    """
    target_dir = Path(model_dir or os.getenv("COEIROINK_MODEL_DIR", "/app/coeiroink_models"))
    if not target_dir.exists():
        alt_dir = Path(__file__).resolve().parent.parent.parent / "coeiroink_models"
        if alt_dir.exists():
            target_dir = alt_dir
    discovered: Dict[str, str] = {}
    if not target_dir.exists() or not target_dir.is_dir():
        return discovered
    try:
        for entry in target_dir.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            dir_name = entry.name.strip()
            meta_file = entry / "metas.json"
            speaker_uuid = ""
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    speaker_uuid = str(meta.get("speakerUuid", "")).strip().lower()
                except Exception:
                    pass
            discovered[dir_name] = speaker_uuid or dir_name.lower()
        if discovered:
            register_dynamic_coeiroink_models(discovered)
    except Exception as e:
        logger.debug(f"Failed to scan local coeiroink models: {e}")
    return discovered


# 起動時にローカルモデルディレクトリを一度スキャンしてマッピングを自動補完
scan_local_coeiroink_models()



# 更新/再起動のため新規割り当てを止めているワーカーホスト(IP)集合 (ローリング更新・自動更新用)
DRAINING_HOSTS: set = set()


# Agent へエンジン起動を依頼してから応答を待つ上限 (秒)。COEIROINK はモデル・PyTorch の読み込みで 1 分を超えることがある
DEFAULT_ENGINE_START_TIMEOUT = 35.0
ENGINE_START_TIMEOUTS = {"coeiroink": 130.0}
STYLE_IDS_TTL_SECONDS = 300.0


def engine_start_timeout(engine: str) -> float:
    return ENGINE_START_TIMEOUTS.get(str(engine).lower(), DEFAULT_ENGINE_START_TIMEOUT)


class ResizableSemaphore(asyncio.Semaphore):
    """貸出中でも上限を変更できるセマフォ (減らした分は返却時に回収し、上限超過を防ぐ)"""

    def __init__(self, value: int = 1):
        super().__init__(value)
        self._debt = 0

    def resize(self, delta: int) -> None:
        if delta < 0:
            shrink = -delta
            take = min(self._value, shrink)
            self._value -= take
            self._debt += shrink - take
            return
        for _ in range(delta):
            self.release()

    def release(self) -> None:
        if self._debt > 0:
            self._debt -= 1
            return
        super().release()


# 試聴や事前生成など、急がない合成の途中か (費用のかかるノードを既定で使わないため)
_background_synthesis: contextvars.ContextVar[bool] = contextvars.ContextVar("background_synthesis", default=False)


@contextmanager
def background_synthesis() -> Iterator[None]:
    """この中で始めた合成を「急がない合成」として扱う (途中で作ったタスクにも引き継がれる)"""
    token = _background_synthesis.set(True)
    try:
        yield
    finally:
        _background_synthesis.reset(token)


def is_node_allowed_now(node: Any) -> bool:
    """今の合成でこのノードを使ってよいか (試聴・事前生成では、許可していない Modal を使わない)"""
    if not _background_synthesis.get() or not getattr(node, "is_modal", False):
        return True
    return getattr(node, "allow_background", False) is True


def is_cold_node(node: Any) -> bool:
    """起動していないサーバーレスノードか (最初の 1 件が起動待ちになる)"""
    return bool(getattr(node, "is_modal", False)) and not bool(getattr(node, "is_warm", False))


def is_node_accessible(node: Any, guild_id: Optional[Any] = None) -> bool:
    """このギルドから利用できるノードか (guild_id 省略時は全体共有ノードのみ)"""
    if not node.is_available or not is_node_allowed_now(node):
        return False
    ex_gid = getattr(node, "exclusive_guild_id", None)
    # テスト用モック等の文字列以外は専用設定なしとみなす
    if not isinstance(ex_gid, (str, int)) or not ex_gid:
        return True
    return guild_id is not None and str(guild_id).strip() == str(ex_gid)


def pool_has_ready_node(
    pool: Any,
    guild_id: Optional[Any] = None,
    engine: Optional[str] = None,
    model_name: Optional[str] = None,
    include_cold: bool = False,
) -> bool:
    """すぐ合成できるノードがプールにあるか (他ギルド専用と、既定では未起動のサーバーレスを除く)"""
    for n in getattr(pool, "nodes", None) or []:
        if not is_node_accessible(n, guild_id):
            continue
        if not include_cold and is_cold_node(n):
            continue
        if engine and hasattr(n, "supports_model") and not n.supports_model(engine, model_name):
            continue
        return True
    return False


def is_engine_turned_off(pool: Any) -> bool:
    """WebUI の設定で、どのノードでもこのエンジンを使わないことになっているか"""
    nodes = getattr(pool, "nodes", None) or []
    return getattr(pool, "has_turned_off_nodes", False) is True and not any(n.enabled for n in nodes)


def format_machine_name(host: str, specs: Dict[str, Any]) -> str:
    """画面表示用のマシン名（簡潔なホスト名とGPU/CPU情報）"""
    clean = host
    for prefix in ("worker_", "worker-"):
        if clean.lower().startswith(prefix):
            clean = clean[len(prefix):]
    for suffix in ("_voicevox", "_sharevox", "_coeiroink"):
        if clean.lower().endswith(suffix):
            clean = clean[:-len(suffix)]
    # specs にホスト名が明示されている場合は最優先 (HOST_HOSTNAME 連携)
    explicit_host = specs.get("host_hostname") or specs.get("hostname") or specs.get("machine_name")
    if explicit_host:
        clean = str(explicit_host).strip()

    if clean == "local_master":
        return "Master (CPU)"

    # コンテナID (12文字Hex) の場合は specs または GPU / OS 名から動的解決
    if _HEX12_RE.match(clean):
        if explicit_host:
            clean = explicit_host
        else:
            gpu_name = str(specs.get("gpu_name", "")).strip()
            os_name = str(specs.get("os", "")).strip()
            if gpu_name:
                clean_gpu = gpu_name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
                clean = f"Worker ({clean_gpu})"
            elif os_name:
                clean = f"Worker ({os_name})"
            else:
                clean = f"Worker ({clean[:6]})"

    if specs.get("gpu"):
        gpu_name = specs.get("gpu_name", "GPU")
        gpu_name = gpu_name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
        return f"{clean} ({gpu_name})"
    return f"{clean} (CPU)"


class TTSNode:
    """単一の TTS エンジンノード（コンピュートワーカー）を管理"""

    # 投入時に上乗せする起動待ち (サーバーレスの未起動時のみ正の値になる)
    cold_start_penalty_ms: float = 0.0

    def __init__(self, config: TTSNodeConfig, specs: Optional[Dict[str, Any]] = None, hostname: str = ""):
        self.config = config
        self.id = config.id
        self.url = config.url.rstrip("/")
        self.priority = config.priority
        self.max_concurrent = max(1, config.max_concurrent)
        self.enabled = config.enabled
        self.specs = specs or {}
        self.hostname = hostname
        self.engine_running = bool(self.specs.get("engine_running", True)) if "engine_running" in self.specs else True
        self.is_direct_reachable: bool = bool(self.specs.get("is_direct_reachable", True))
        if isinstance(self.specs.get("installed_models_map"), dict):
            register_dynamic_coeiroink_models(self.specs["installed_models_map"])
        elif isinstance(self.specs.get("installed_models"), dict):
            register_dynamic_coeiroink_models(self.specs["installed_models"])

        self.semaphore = ResizableSemaphore(self.max_concurrent)
        self.active_count = 0
        self.pending_est_ms = 0.0  # 処理中リクエストの推定合成時間の合計 (完了予測用)
        self.is_healthy = True
        self.unhealthy_until = 0.0
        self.last_heartbeat = time.time()
        self.total_requests = 0
        self.failed_requests = 0
        self.last_latency_ms = 0.0
        self.last_start_attempt = 0.0
        # エンジンが読み込んでいる (読み込み中の) 声 (COEIROINK は 1 つしか保持せず、切り替えのたびに数秒〜十数秒かかる)
        self.loaded_voice = ""
        self._style_ids: Optional[frozenset] = None  # 保有スタイル ID (未保有が判明したときだけ記録)
        self._style_ids_until = 0.0
        self._session: Optional[aiohttp.ClientSession] = None
        try:
            self._host = urlparse(self.url).hostname or ""
        except Exception:
            self._host = ""

    async def _get_agent_session(self) -> aiohttp.ClientSession:
        """永続セッションを取得 (Keep-Aliveコネクション再利用でTCPハンドシェイク遅延を排除)"""
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=8.0, connect=3.0)
            connector = aiohttp.TCPConnector(limit=5, keepalive_timeout=60.0)
            self._session = aiohttp.ClientSession(timeout=timeout, connector=connector)
        return self._session

    async def close(self) -> None:
        """ノードに紐づくHTTPセッション等のリソースを安全に解放"""
        if self._session and not self._session.closed:
            try:
                await self._session.close()
            except Exception:
                pass
            self._session = None

    @property
    def draining(self) -> bool:
        """このノードのホストが更新/再起動のため割り当て停止(ドレイン)中か"""
        return bool(self._host) and self._host in DRAINING_HOSTS

    async def try_remote_start(self, timeout: float = DEFAULT_ENGINE_START_TIMEOUT, voice: Optional[str] = None) -> bool:
        """
        ワーカーのAgentに対してエンジンのオンデマンド遠隔起動を試みる (GPU・CPU・自ホスト問わず自律復帰)
        voice: これから使う声。Agent が起動直後のウォームアップで読み込む (COEIROINK のみ)
        """
        if not self.url or getattr(self, "is_ws", False) or str(self.url).startswith("ws://"):
            return False
        self.last_start_attempt = time.time()
        try:
            p = urlparse(self.url)
            ip = p.hostname
            if not ip:
                return False
            # localhost/127.0.0.1 の場合もローカルAgentポート50030へ接続
            target_ip = "127.0.0.1" if ip in ("localhost", "127.0.0.1") else ip
            engine = self.engine_name.lower()
            timeout = max(timeout, engine_start_timeout(engine))
            agent_url = f"http://{target_ip}:50030/engine/start"
            logger.info(f"⚡ [On-Demand Start] Sending remote start for '{engine}' to worker ({target_ip}:50030) (waiting up to {timeout:.0f}s)...")
            
            # コンテナ起動＋ヘルスチェック完了 (実測: VOICEVOX 8〜15秒、COEIROINK 34〜70秒) を待機できる専用タイムアウトで送出
            temp_session = await self._get_agent_session()
            client_to = aiohttp.ClientTimeout(total=timeout, connect=5.0)
            payload = {"engine": engine}
            if engine == "coeiroink":
                self.loaded_voice = ""
                if voice:
                    payload["voice"] = voice
            async with temp_session.post(agent_url, json=payload, headers=agent_auth_headers(), timeout=client_to) as resp:
                if resp.status == 200:
                    body_ok = True
                    try:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict) and data.get("success") is False:
                            body_ok = False
                            logger.warning(
                                f"⚠️ [On-Demand Start] Worker ({target_ip}) reported failure for '{engine}': "
                                f"{data.get('error') or data}"
                            )
                    except Exception:
                        pass
                    if not body_ok:
                        return False
                    logger.info(f"✨ [On-Demand Start] Successfully woke engine '{engine}' on worker ({target_ip})")
                    self.is_healthy = True
                    self.engine_running = True
                    self.specs["engine_running"] = True
                    self.specs["engine_healthy"] = True
                    self.unhealthy_until = 0.0
                    return True
                else:
                    err_text = await resp.text()
                    logger.warning(f"⚠️ [On-Demand Start] Worker ({target_ip}) returned HTTP {resp.status} for '{engine}': {err_text}")
        except Exception as e:
            logger.warning(f"Could not remote-start engine on worker {self.id} ({self.url}): {type(e).__name__}: {e}")
        return False

    @property
    def machine_name(self) -> str:
        """マシン名（簡潔なホスト名とGPU/CPU情報）"""
        return format_machine_name(self.hostname or self.id, self.specs)

    @property
    def engine_name(self) -> str:
        """担当エンジン名（ポートやURLから判定）"""
        if ":50021" in self.url:
            return "VOICEVOX"
        elif ":50025" in self.url:
            return "SHAREVOX"
        elif ":50031" in self.url:
            return "COEIROINK"
        return "LocalEngine"

    @property
    def short_label(self) -> str:
        """UI表示用のスマートバッジ文字列 (例: 'GPU-Worker (RTX 3090) / VOICEVOX')"""
        return f"{self.machine_name} / {self.engine_name}"

    @property
    def summary_label(self) -> str:
        """ログ・追跡用ノード識別文字列 (スマート表示)"""
        return f"{self.machine_name} / {self.engine_name}"

    @property
    def has_gpu(self) -> bool:
        """ノードがGPUを搭載しているか判定"""
        return bool(self.specs.get("gpu", False))

    @property
    def is_external(self) -> bool:
        """外部Workerノードか判定 (local_master以外)"""
        return self.id != "local_master" and not self.url.startswith("http://localhost") and not self.url.startswith("http://127.0.0.1")

    @property
    def is_agent_reachable(self) -> bool:
        """
        Worker Agent (:50030) がオンラインで遠隔起動・制御リクエストを受信可能か判定。
        - 自機マスター (not is_external) は常時 True
        - 永続ファイルから初期復元されただけの未接続状態 (initial_standby=True) や
          直近90秒以上ハートビートが途絶えている外部PC (電源OFF/Agent停止) は False
        """
        if not self.is_external:
            return True
        if self.specs.get("initial_standby"):
            return False
        return (time.time() - self.last_heartbeat) <= 90.0

    @property
    def is_available(self) -> bool:
        """ノードが現在リクエスト受付可能か判定"""
        if not self.enabled:
            return False
        if self.draining:
            return False
        if not self.is_healthy:
            return False
        if time.time() < self.unhealthy_until:
            return False
        # エンジンが明示的に停止中 (False) と報告されている場合はリクエスト不可
        if self.engine_running is False or self.specs.get("engine_running") is False:
            return False
        # ワーカー側でヘルスチェック異常 (False) の場合も除外
        if self.specs.get("engine_healthy") is False:
            return False
        # Active Handshake により直接HTTP到達不可と判定されたノードは除外 (WSトンネル側を利用)
        if getattr(self, "is_direct_reachable", True) is False or self.specs.get("is_direct_reachable") is False:
            return False
        return True


    @staticmethod
    def _match_coeiroink_model_identifier(model_name: str, target_collection: Any) -> bool:
        """
        指定された model_name (UUID, uuid_styleId, ディレクトリ名等) が
        target_collection (リストまたは {dir_name: uuid} 辞書) に含まれるか照合する共通ヘルパー。
        """
        if not model_name or not target_collection:
            return False

        raw = str(model_name).strip().lower()
        # スタイルIDサフィックス (_0, _10 等) やポート等の除去
        # 単純な split('_')[0] は 'model_a' などの名前を 'model' に破壊するため正規表現で末尾の数値のみ除去
        uuid_or_key = _RE_STRIP_STYLE_SUFFIX.sub('', raw).strip()

        candidates = {raw, uuid_or_key}
        mapped = COEIROINK_MODEL_MAPPING.get(uuid_or_key) or COEIROINK_MODEL_MAPPING.get(raw)
        if mapped:
            candidates.add(mapped.lower())
            mapped_short = mapped.split("-")[0].lower()
            if len(mapped_short) >= 3:
                candidates.add(mapped_short)

        if "-" in uuid_or_key:
            prefix_uuid = uuid_or_key.split("-")[0]
            if len(prefix_uuid) >= 6:
                candidates.add(prefix_uuid)

        items_to_check = []
        if isinstance(target_collection, dict):
            for k, v in target_collection.items():
                if k:
                    items_to_check.append(str(k))
                if v:
                    items_to_check.append(str(v))
        elif isinstance(target_collection, (list, tuple, set)):
            items_to_check.extend(str(x) for x in target_collection if x)

        for item in items_to_check:
            item_lower = item.strip().lower()
            item_stripped = _RE_STRIP_STYLE_SUFFIX.sub('', item_lower).strip()
            item_mapped = COEIROINK_MODEL_MAPPING.get(item_lower, "") or COEIROINK_MODEL_MAPPING.get(item_stripped, "")
            item_mapped = item_mapped.lower() if item_mapped else ""

            for cand in candidates:
                if (
                    cand == item_lower
                    or cand == item_stripped
                    or (item_mapped and (cand == item_mapped or cand == item_mapped.split("-")[0]))
                ):
                    return True
                # UUIDなどのプレフィックスマッチ (ハイフン区切りの第1セグメント同士の一致)
                if "-" in cand and "-" in item_lower:
                    if cand.split("-")[0] == item_lower.split("-")[0]:
                        return True
        return False

    def has_model_in_ram(self, model_name: Optional[str]) -> bool:
        """指定モデル（UUIDやディレクトリ名）がノードのRAMDiskに常駐しているか判定"""
        if not model_name:
            return False
        ram_models = self.specs.get("ram_models", [])
        if not ram_models:
            return False
        return self._match_coeiroink_model_identifier(model_name, ram_models)

    def supports_model(self, engine: str, model_name: Optional[str]) -> bool:
        """指定されたモデル（話者UUID等）をこのノードが保有・サポートしているか判定"""
        if not model_name:
            return True
        eng_clean = str(engine or self.engine_name).strip().lower()
        if eng_clean != "coeiroink":
            return True

        # specs に installed_models / installed_models_map が明示されている場合は保有チェックを実施
        installed_map = self.specs.get("installed_models_map")
        installed_list = self.specs.get("installed_models")

        if installed_map is None and installed_list is None:
            # 未報告の旧バージョンWorkerまたはlocal_masterは後方互換のためTrue
            return True

        if installed_map:
            if self._match_coeiroink_model_identifier(model_name, installed_map):
                return True
        if installed_list:
            if self._match_coeiroink_model_identifier(model_name, installed_list):
                return True

        return False

    def learn_style_ids(self, style_ids: frozenset) -> None:
        """保有スタイルを記録する。エンジン更新で増えるため、期限が切れたら再び全スタイルを候補に含める"""
        self._style_ids = style_ids
        self._style_ids_until = time.time() + STYLE_IDS_TTL_SECONDS

    def supports_style(self, style_id: Optional[int]) -> bool:
        """指定スタイルを合成できる見込みがあるか (未保有と分かっている場合だけ False)"""
        if style_id is None or self._style_ids is None or time.time() >= self._style_ids_until:
            return True
        return style_id in self._style_ids

    def set_max_concurrent(self, value: int) -> None:
        """同時実行数を変更する (処理中の貸出を保ったまま枠だけ増減)"""
        new_value = max(1, int(value))
        if new_value != self.max_concurrent:
            self.semaphore.resize(new_value - self.max_concurrent)
            self.max_concurrent = new_value

    def mark_success(self, latency_ms: float = 0.0):
        """リクエスト成功時の状態更新"""
        self.is_healthy = True
        self.unhealthy_until = 0.0
        self.last_heartbeat = time.time()
        if latency_ms > 0:
            self.last_latency_ms = latency_ms

    def mark_failed(
        self,
        cooldown_seconds: float = 25.0,
        reason: str = "",
        details: Optional[str] = None,
        engine_name: Optional[str] = None,
    ):
        """リクエスト失敗・タイムアウト時の自動隔離（クールダウン）と管理者DM通知

        engine_name: 失敗した要求のエンジン名。複数エンジンを兼ねる WS ノードは URL から判定できないため呼び出し元が渡す。
        """
        now = time.time()
        was_healthy = self.is_healthy and (now >= self.unhealthy_until)
        self.failed_requests += 1
        self.is_healthy = False
        self.loaded_voice = ""
        self.unhealthy_until = max(self.unhealthy_until, now + cooldown_seconds)
        logger.warning(
            f"⚠️ [NodePool] Node '{self.id}' ({self.url}) failed ({reason}). "
            f"Marked unhealthy for {cooldown_seconds:.0f}s."
        )
        if not was_healthy:
            # 既に隔離中のノードに対する連続エラー時は、多重通知を抑止
            return

        # スリープ中・コールドスタート起動中（接続拒否・切断）の判定
        is_sleeping_or_starting = (
            self.engine_running is False
            or self.specs.get("engine_running") is False
            or (now - getattr(self, "last_start_attempt", 0.0) < 60.0)
        )
        is_conn_error = any(kw in str(reason).lower() for kw in [
            "server disconnected", "connection refused", "connect call failed",
            "cannot connect to host", "clientconnectorerror", "connectionreseterror"
        ])

        if is_sleeping_or_starting and is_conn_error:
            logger.info(
                f"ℹ️ [NodePool] Node '{self.id}' ({self.url}) is offline or starting up from sleep ({reason}). "
                f"Suppressing error alert DM as this is normal cold-start fallback."
            )
            return

        try:
            cat = CATEGORY_WORKER_ENGINE if self.is_external else CATEGORY_MASTER_ENGINE
            eng_label = str(engine_name).upper() if engine_name else self.engine_name
            if getattr(self, "is_ws", False):
                eng_label = f"{eng_label} (WSトンネル)"
            alert_service.notify(
                title=f"{eng_label} 推論失敗・一時隔離",
                message=f"ノード `{self.machine_name}` 上の `{eng_label}` が応答に失敗したため、一時隔離されました ({cooldown_seconds:.0f}秒)。\n**原因**: {reason}",
                category=cat,
                severity=SEVERITY_ERROR,
                node_name=self.machine_name,
                engine_name=eng_label,
                details=details
            )
        except Exception as e:
            logger.debug(f"Alert notify error in mark_failed: {e}")

    def update_heartbeat(self):
        """ハートビート受信時の生存更新"""
        self.last_heartbeat = time.time()
        if isinstance(self.specs, dict) and self.specs.get("initial_standby"):
            self.specs.pop("initial_standby", None)
        # エンジンが停止中 (False) の場合は、ハートビートを受信しても勝手に is_healthy = True に復帰させない
        is_eng_running = (self.engine_running is not False) and (self.specs.get("engine_running", True) is not False)
        if not self.is_healthy and self.unhealthy_until <= time.time():
            if is_eng_running:
                self.is_healthy = True
                logger.info(f"💚 [NodePool] Node '{self.id}' ({self.url}) recovered via heartbeat.")

    def to_dict(self) -> Dict[str, Any]:
        """WebUI / ログ用ステータス辞書"""
        total = self.total_requests
        failed = self.failed_requests
        success = max(0, total - failed)
        success_rate = round((success / total) * 100.0, 1) if total > 0 else 100.0

        now_ts = time.time()
        hb_ago = round(now_ts - self.last_heartbeat, 1)
        # Agentの死活判定: 直近60秒以内にハートビート受信があるか (ローカルマスターは常時True)
        agent_online = True if not self.is_external else (hb_ago < 60.0)
        # エンジンコンテナの稼働状況
        engine_running = (self.engine_running is not False) and (self.specs.get("engine_running", True) is not False)
        engine_healthy = self.specs.get("engine_healthy", True) is not False

        # 自機マスターノード、または specs にホスト詳細が不足している場合の初回自動補完 (specsへキャッシュ保存しDocker Socket再照会を防止)
        if not self.specs.get("_host_info_enriched"):
            if not self.is_external:
                try:
                    sys_info = get_host_system_info()
                    if not self.specs.get("hostname") or self.specs.get("hostname") == "local_master":
                        self.specs["hostname"] = sys_info.get("hostname", "PrimaryNode")
                        self.specs["host_hostname"] = sys_info.get("hostname", "PrimaryNode")
                    if not self.specs.get("os_name") or self.specs.get("os_name") == "Linux":
                        self.specs["os_name"] = sys_info.get("os_name", "Linux")
                        self.specs["os"] = sys_info.get("os_name", "Linux")
                    if not self.specs.get("docker_version") or self.specs.get("docker_version") == "N/A":
                        self.specs["docker_version"] = sys_info.get("docker_version", "N/A")
                except Exception:
                    pass
            else:
                if not self.specs.get("os_name") and self.specs.get("os"):
                    self.specs["os_name"] = self.specs["os"]
            self.specs["_host_info_enriched"] = True

        merged_specs = {k: v for k, v in self.specs.items() if k != "_host_info_enriched"}

        resolved_host = merged_specs.get("host_hostname") or merged_specs.get("hostname") or self.hostname

        return {
            "id": self.id,
            "url": self.url,
            "priority": self.priority,
            "max_concurrent": self.max_concurrent,
            "active_count": self.active_count,
            "enabled": self.enabled,
            "draining": self.draining,
            "agent_online": agent_online,
            "engine_running": engine_running,
            "engine_healthy": engine_healthy,
            "is_available": self.is_available,
            "is_healthy": self.is_available,  # 後方互換用
            "hostname": resolved_host,
            "specs": merged_specs,
            "last_heartbeat_ago": hb_ago,
            "total_requests": total,
            "failed_requests": failed,
            "success_requests": success,
            "success_rate": success_rate,
            "last_latency_ms": round(self.last_latency_ms, 1),
            "machine_name": self.machine_name,
            "engine_name": self.engine_name,
            "short_label": self.short_label,
        }


async def fetch_unsupported_style_ids(session: aiohttp.ClientSession, base_url: str, style_id: int) -> Optional[frozenset]:
    """合成に失敗したエンジンが指定スタイルを持っていない場合だけ、保有スタイル ID の集合を返す (持っている・確認不能なら None)"""
    try:
        async with session.get(f"{base_url}/speakers", timeout=aiohttp.ClientTimeout(total=3.0)) as resp:
            if resp.status != 200:
                return None
            speakers = await resp.json()
        ids = frozenset(int(st["id"]) for sp in speakers for st in sp.get("styles", []))
    except Exception:
        return None
    return ids if ids and style_id not in ids else None


def retry_on_unsupported_style(synthesize):
    """指定スタイルを持たないノードに当たったら、そのノードを候補から外して別のノードで合成し直す"""
    @functools.wraps(synthesize)
    async def wrapper(self, *args, **kwargs):
        # 未保有と判明したノードは次の acquire_node で候補から外れるため、多くてもノード数で終わる
        for _ in range(len(self.node_pool.nodes) if self.node_pool else 0):
            try:
                return await synthesize(self, *args, **kwargs)
            except UnsupportedStyleError as e:
                logger.info(f"ℹ️ [NodePool] {e} 別のノードで合成します。")
        return await synthesize(self, *args, **kwargs)
    return wrapper


class NodeLease:
    """ノード貸出スコープ管理（非同期コンテキストマネージャー）"""

    def __init__(self, pool: 'TTSNodePool', node: TTSNode, text_len: int = 0, model_name: Optional[str] = None):
        self.pool = pool
        self.node = node
        # 同じ文の続きが同時に割り振られるため、合成の完了を待たず、割り振った時点で「読み込み中」とみなす
        if model_name and pool.engine_name.lower() == "coeiroink":
            node.loaded_voice = model_name
        self.text_len = text_len
        self.start_time = 0.0
        # 取得時点で処理中見込みに加算 (完了予測最短ノード選択の backlog として使用)
        self.est_ms = pool.estimate_node_ms(node, text_len) if text_len > 0 else 0.0
        node.pending_est_ms += self.est_ms

    async def __aenter__(self) -> TTSNode:
        self.start_time = time.time()
        return self.node

    def _release_pending(self) -> None:
        self.node.pending_est_ms = max(0.0, self.node.pending_est_ms - self.est_ms)

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        latency_ms = (time.time() - self.start_time) * 1000.0
        # 投機負け等でキャンセルされても、エンジン側は計算を続ける前提 (未実証のため保守側) で、
        # 推定完了時刻までは処理中見込みを残す
        remain_s = (self.start_time + self.est_ms / 1000.0) - time.time()
        if exc_type is asyncio.CancelledError and remain_s > 0:
            try:
                asyncio.get_running_loop().call_later(remain_s, self._release_pending)
            except RuntimeError:
                self._release_pending()
        else:
            self._release_pending()
        try:
            if exc_type is None:
                self.node.mark_success(latency_ms)
                if self.text_len > 0:
                    latency_profiler.record_synth(self.node, self.text_len, latency_ms, engine_name=self.pool.engine_name)
            elif exc_type is asyncio.CancelledError:
                logger.info(
                    f"↩️ [NodePool] {self.pool.engine_name.upper()} の合成を取り消し: "
                    f"worker={self.node.summary_label} | 経過 {latency_ms:.0f}ms"
                )
                # 投機負け等でキャンセルされても、隔離はせず経過時間を下限観測として控えめに学習する
                if self.text_len > 0:
                    updated = latency_profiler.record_synth_lower_bound(
                        self.node, self.text_len, latency_ms, engine_name=self.pool.engine_name
                    )
                    if updated or (self.node.last_latency_ms <= 0.0 and latency_ms > 0.0):
                        self.node.last_latency_ms = max(self.node.last_latency_ms, latency_ms)
            elif isinstance(exc_val, UnsupportedStyleError):
                # エンジン自体は正常に応答しているため隔離・障害通知はしない
                self.node.learn_style_ids(exc_val.style_ids)
            elif getattr(exc_val, "engine_scoped", False) and hasattr(self.node, "mark_engine_failed"):
                # 複数エンジン相乗りノードで 1 エンジンだけが失敗: ほかのエンジンは使い続ける
                self.node.mark_engine_failed(
                    self.pool.engine_name,
                    reason=str(exc_val),
                    cooldown_seconds=getattr(exc_val, "cooldown_seconds", None),
                )
            else:
                if isinstance(exc_val, (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError, TTSConnectionError, TTSError, OSError)):
                    self.node.mark_failed(
                        cooldown_seconds=25.0,
                        reason=str(exc_val) or type(exc_val).__name__,
                        details=str(exc_val),
                        engine_name=self.pool.engine_name,
                    )
        finally:
            self.node.active_count = max(0, self.node.active_count - 1)
            self.node.semaphore.release()


class TTSNodePool:
    """同一エンジン種別の複数ノードを統括するプールマネージャー"""

    def __init__(self, engine_name: str, node_configs: List[TTSNodeConfig]):
        self.engine_name = engine_name
        self.nodes: List[TTSNode] = [TTSNode(c) for c in node_configs if c.enabled]
        self.has_turned_off_nodes = False  # WebUI でこのエンジンを止めたノードがあるか
        self.nodes.sort(key=lambda n: (n.priority, n.id))
        for n in self.nodes:
            try:
                latency_profiler.get_or_create(n, engine_name=self.engine_name)
            except Exception:
                pass

    def get_nodes(self) -> List[TTSNode]:
        """全有効ノード一覧を取得"""
        return [n for n in self.nodes if n.enabled]

    def register_or_update(self, config: TTSNodeConfig, specs: Optional[Dict[str, Any]] = None, hostname: str = "") -> TTSNode:
        """Workerノードを動的に登録または更新"""
        existing = next((n for n in self.nodes if n.id == config.id), None)
        if existing:
            existing.url = config.url.rstrip("/")
            existing.priority = config.priority
            existing.enabled = config.enabled
            if specs:
                existing.specs = dict(specs)
                if "engine_running" in specs:
                    existing.engine_running = bool(specs["engine_running"])
                if "is_direct_reachable" in specs:
                    existing.is_direct_reachable = bool(specs["is_direct_reachable"])
                if isinstance(specs.get("installed_models_map"), dict):
                    register_dynamic_coeiroink_models(specs["installed_models_map"])
                elif isinstance(specs.get("installed_models"), dict):
                    register_dynamic_coeiroink_models(specs["installed_models"])
            if hostname:
                existing.hostname = hostname
            existing.update_heartbeat()
            existing.set_max_concurrent(config.max_concurrent)
            logger.info(f"🔄 [NodePool] Node '{config.id}' updated in pool '{self.engine_name}'.")
            target = existing
        else:
            new_node = TTSNode(config, specs=dict(specs) if specs else None, hostname=hostname)
            self.nodes.append(new_node)
            logger.info(f"✨ [NodePool] New node '{config.id}' ({config.url}) registered into pool '{self.engine_name}'.")
            target = new_node

        self.nodes.sort(key=lambda n: (n.priority, n.id))
        try:
            latency_profiler.get_or_create(target, engine_name=self.engine_name)
        except Exception:
            pass
        return target

    def add_node(self, node: TTSNode) -> None:
        """ノードインスタンス（WSWorkerNode等）を直接プールに追加または既存置換"""
        existing = next((n for n in self.nodes if n.id == node.id), None)
        if existing:
            self.nodes.remove(existing)
            # Modal は複数プールで共有するため、処理中の要求を待って閉じる役目は TTSManager が持つ
            if existing is not node and not getattr(existing, "is_ws", False) and not getattr(existing, "is_modal", False):
                try:
                    asyncio.get_running_loop().create_task(existing.close())
                except RuntimeError:
                    pass
            logger.info(f"🔄 [NodePool] Replaced existing node '{node.id}' in pool '{self.engine_name}'.")
        self.nodes.append(node)
        self.nodes.sort(key=lambda n: (n.priority, n.id))
        try:
            latency_profiler.get_or_create(node, engine_name=self.engine_name)
        except Exception:
            pass
        logger.info(f"✨ [NodePool] Node '{node.id}' ({node.summary_label}) added to pool '{self.engine_name}'.")

    def remove_node(self, node_id: str) -> Optional[TTSNode]:
        """指定IDのノードをプールから安全に除外"""
        target = next((n for n in self.nodes if n.id == node_id), None)
        if target:
            self.nodes.remove(target)
            if not getattr(target, "is_ws", False) and not getattr(target, "is_modal", False):
                try:
                    asyncio.get_running_loop().create_task(target.close())
                except RuntimeError:
                    pass
            logger.info(f"🔌 [NodePool] Node '{node_id}' removed from pool '{self.engine_name}'.")
            return target
        return None

    def update_heartbeat(self, node_id: str) -> bool:
        """指定ノードのハートビートを更新"""
        for n in self.nodes:
            if n.id == node_id:
                n.update_heartbeat()
                return True
        return False

    def check_heartbeat_timeout(self, timeout_seconds: float = 90.0):
        """ハートビートが途絶えた外部ノードを自動隔離 (ローカル自機・scale_to_zero の Modal は除外)"""
        now = time.time()
        for n in self.nodes:
            if getattr(n, "scale_to_zero", False):
                continue
            if n.id != "local_master" and n.enabled and n.is_healthy:
                elapsed = now - n.last_heartbeat
                if elapsed > timeout_seconds:
                    n.is_healthy = False
                    n.unhealthy_until = now + 15.0
                    logger.warning(f"⚠️ [NodePool] Node '{n.id}' heartbeat timed out ({elapsed:.0f}s > {timeout_seconds}s). Marked offline.")
                    try:
                        alert_service.notify(
                            title=f"Workerハートビート途絶 (オフライン隔離)",
                            message=f"ワーカーノード `{n.machine_name}` からの定期ハートビートが途絶えました ({elapsed:.0f}秒未達)。\n安全のため新規リクエスト割り当てから自動除外しました。",
                            category=CATEGORY_WORKER,
                            severity=SEVERITY_WARNING,
                            node_name=n.machine_name,
                            engine_name=n.engine_name
                        )
                    except Exception as e:
                        logger.debug(f"Alert notify error in check_heartbeat_timeout: {e}")

    def has_active_external_gpu_node(self, guild_id: Optional[Any] = None, model_name: Optional[str] = None) -> bool:
        """このギルドがすぐ使える外部 GPU ノードが存在するか判定"""
        return any(
            is_node_accessible(n, guild_id)
            and not is_cold_node(n)
            and n.is_external
            and n.has_gpu
            and n.supports_model(self.engine_name, model_name)
            for n in self.nodes
        )

    def has_active_non_modal_gpu_node(self, guild_id: Optional[Any] = None, model_name: Optional[str] = None) -> bool:
        """Master ローカル GPU を含む、このギルドがすぐ使える非 Modal GPU ノードが存在するか判定"""
        return any(
            is_node_accessible(n, guild_id)
            and not is_cold_node(n)
            and not getattr(n, "is_modal", False)
            and n.has_gpu
            and n.supports_model(self.engine_name, model_name)
            for n in self.nodes
        )

    def kick_cold_nodes(
        self,
        guild_id: Optional[Any] = None,
        model_name: Optional[str] = None,
        style_id: Optional[int] = None,
    ) -> bool:
        """すぐ使える GPU が埋まっているとき、未起動のサーバーレスを 1 台だけ裏で起動し始める"""
        target_gid_str = str(guild_id).strip() if guild_id is not None else None
        cold_cands = [
            n for n in self.nodes
            if is_cold_node(n)
            and is_node_accessible(n, guild_id)
            and n.supports_model(self.engine_name, model_name)
            and n.supports_style(style_id)
        ]
        if not cold_cands:
            return False
        # 専用ノード -> primary_gpu -> burst_only の順で優先起動
        cold_cands.sort(
            key=lambda n: (
                0 if (target_gid_str and str(getattr(n, "exclusive_guild_id", "") or "") == target_gid_str) else 1,
                0 if getattr(n, "routing_mode", "burst_only") == "primary_gpu" else 1,
                int(getattr(n, "priority", 50)),
                str(getattr(n, "id", "")),
            )
        )
        for n in cold_cands:
            if n.kick_cold_start(f"{self.engine_name} の空き GPU なし"):
                return True
        return False

    @staticmethod
    def _exclude_cold_nodes(available: List[TTSNode]) -> List[TTSNode]:
        """未起動のサーバーレスは数十秒かかるため、ほかに候補がある間は割り当てない"""
        ready = [n for n in available if not is_cold_node(n)]
        return ready or available

    def get_primary_url(self) -> str:
        """最も優先度が高く利用可能なHTTPノードのURLを取得 (WS仮想URL・Modal統合APIは除外)"""
        for node in self.nodes:
            if (
                node.is_available
                and not getattr(node, "is_ws", False)
                and not getattr(node, "is_modal", False)
                and str(node.url).startswith("http")
            ):
                return node.url
        for node in self.nodes:
            if (
                not getattr(node, "is_ws", False)
                and not getattr(node, "is_modal", False)
                and str(node.url).startswith("http")
            ):
                return node.url
        return ""

    async def wake_up_nodes(self, wait_healthy: bool = True, timeout: float = 35.0, voice: Optional[str] = None) -> bool:
        """
        スリープ中の外部Workerノード（GPU最優先）に対してオンデマンド遠隔起動を送出し、
        いずれか1台のノードがヘルスチェックOK（is_available）になった瞬間に即座に復帰する。
        GPU候補が存在する場合は下位CPUノードを同時起動せず、GPUが一定時間内に起動しない場合のみCPUへ段階展開する。
        """
        if pool_has_ready_node(self):
            return True

        candidates = [
            n for n in self.nodes
            if n.enabled
            and not n.draining
            and not getattr(n, "is_ws", False)
            and str(n.url).startswith("http")
            and n.is_agent_reachable
        ]
        if not candidates:
            return False

        candidates.sort(key=lambda n: (0 if n.has_gpu else 1, n.priority))
        gpu_candidates = [n for n in candidates if n.has_gpu][:2]
        cpu_candidates = [n for n in candidates if not n.has_gpu][:2]

        primary_batch = gpu_candidates if gpu_candidates else cpu_candidates
        secondary_batch = cpu_candidates if gpu_candidates else []

        now_ts = time.time()
        launched_tasks: List[asyncio.Task] = []
        for n in primary_batch:
            if now_ts - getattr(n, "last_start_attempt", 0.0) > 8.0:
                n.last_start_attempt = now_ts
                launched_tasks.append(asyncio.create_task(n.try_remote_start(timeout=timeout, voice=voice)))

        if not wait_healthy:
            return pool_has_ready_node(self)

        start_t = time.time()
        secondary_launched = False
        while time.time() - start_t < timeout:
            if pool_has_ready_node(self):
                logger.info(f"✨ [NodePool] At least one node for '{self.engine_name}' is ready (took {time.time() - start_t:.2f}s)")
                return True
            # GPU候補のみで12秒経過または全失敗した場合、予備CPU候補も追加起動
            elapsed = time.time() - start_t
            if secondary_batch and not secondary_launched and (
                elapsed >= min(12.0, timeout * 0.5)
                or (launched_tasks and all(t.done() for t in launched_tasks))
            ):
                secondary_launched = True
                cur_ts = time.time()
                for n in secondary_batch:
                    if cur_ts - getattr(n, "last_start_attempt", 0.0) > 8.0:
                        n.last_start_attempt = cur_ts
                        launched_tasks.append(asyncio.create_task(n.try_remote_start(timeout=max(10.0, timeout - elapsed), voice=voice)))
            if launched_tasks and all(t.done() for t in launched_tasks) and (not secondary_batch or secondary_launched):
                break
            await asyncio.sleep(0.25)

        ready = pool_has_ready_node(self, engine=self.engine_name)
        if not ready:
            logger.warning(f"⚠️ [NodePool] Wake-up for '{self.engine_name}' did not bring any node online within {timeout:.1f}s.")
        return ready

    LOADED_VOICE_MAX_BACKLOG_MS = 5000.0

    def _prefer_loaded_voice(self, available: List[TTSNode], model_name: Optional[str]) -> List[TTSNode]:
        """
        COEIROINK で、その声を読み込み済み・読み込み中の GPU ノードがあれば候補をそれに絞る。
        読み込みには数秒〜十数秒かかり、別のノードへ分散するより順番を待つほうが早く終わる。
        処理待ちがたまっているときは絞らず、ほかのノードにも分散する。
        """
        if self.engine_name.lower() != "coeiroink" or not model_name:
            return available
        loaded = [
            n for n in available
            if n.has_gpu and getattr(n, "loaded_voice", "") == model_name and not getattr(n, "is_modal", False)
        ]
        if loaded and min(n.pending_est_ms for n in loaded) <= self.LOADED_VOICE_MAX_BACKLOG_MS:
            return loaded
        return available

    def _order_available_nodes(
        self,
        available: List[TTSNode],
        text_len: int = 0,
        is_longest_chunk: bool = False,
        model_name: Optional[str] = None,
        avoid_nodes: Optional[Set[str]] = None
    ) -> List[TTSNode]:
        """利用可能ノード一覧を Tier 設定およびエンジン別動的チャンク長・GPUパワースコアに従って整列 (avoid_nodes による同一発話分散をサポート)"""
        eng_key = self.engine_name.lower()
        current_order = get_tier_routing_order(eng_key)

        def is_node_in_ram(node: TTSNode) -> bool:
            return self._is_node_in_ram(node, model_name)

        def is_avoided(node: TTSNode) -> int:
            """同一発話内の別チャンクが割り当て済みのノードを検知 (0: 未割当優先, 1: 割当済み後回し)"""
            if not avoid_nodes:
                return 0
            node_identifiers = {
                getattr(node, "machine_name", None),
                getattr(node, "hostname", None),
                getattr(node, "id", None),
                getattr(node, "url", None),
                getattr(node, "short_label", None),
                getattr(node, "summary_label", None),
            }
            explicit_host = node.specs.get("host_hostname") or node.specs.get("hostname") or node.specs.get("machine_name")
            if explicit_host:
                node_identifiers.add(str(explicit_host).strip())

            for target in node_identifiers:
                if target and (target in avoid_nodes or any(a and (target in a or a in target) for a in avoid_nodes)):
                    return 1
            return 0

        buckets = {
            "gpu_ram": [n for n in available if n.has_gpu and is_node_in_ram(n)],
            "cpu_ram": [n for n in available if not n.has_gpu and is_node_in_ram(n)],
            "gpu_ssd": [n for n in available if n.has_gpu and not is_node_in_ram(n)],
            "cpu_ssd": [n for n in available if not n.has_gpu and not is_node_in_ram(n)],
        }

        # エンジン・稼働ノードに応じた動的最大チャンク長 (8〜30文字) の60%を長文閾値として連動
        dyn_max = latency_profiler.get_dynamic_max_chars(self.engine_name, candidate_nodes=available)
        long_threshold = max(8, int(dyn_max * 0.6))

        def is_modal_burst(node: TTSNode) -> int:
            """自宅GPU保護: burst_only の Modal は非 Modal GPU / primary_gpu Modal より必ず後ろに置く"""
            if getattr(node, "is_modal", False) and getattr(node, "routing_mode", "burst_only") == "burst_only":
                return 1
            return 0

        # 使える GPU すべてに同じ長さの文の実測がそろっていれば、性能スコアより実際の速さを優先する
        measured_ranks = latency_profiler.measured_speed_ranks(
            [n for n in available if n.has_gpu and not getattr(n, "is_modal", False)],
            text_len,
            engine_name=self.engine_name,
        ) or {}

        def modal_pack_key(node: TTSNode) -> Tuple[int, int, int, int, int, int, str]:
            """
            GPU バケット整列キー (全ノードで 7 要素・同型タプルに統一し TypeError と優先順位逆転を根絶):
            1. burst_only Modal は自宅GPU / primary_gpu Modal の空きを使い切ってから
            2. 非 Modal GPU は avoid_nodes・負荷・実測の速さ (実測がそろわないか差が小さければパワースコア) の順
            3. 複数 Modal 間はパッキング割り当て (ウォーム中優先 -> 空き枠あり -> 少ない方へ詰める)
            """
            if getattr(node, "is_modal", False):
                burst_rank = is_modal_burst(node)
                warm_rank = 0 if getattr(node, "is_warm", False) else 1
                has_free_slot = 0 if node.active_count < node.max_concurrent else 1
                return (
                    int(burst_rank),
                    1,
                    int(warm_rank),
                    int(has_free_slot),
                    int(node.active_count),
                    int(node.priority),
                    str(node.id),
                )
            score = latency_profiler.get_or_create(node, engine_name=self.engine_name).gpu_power_score
            score_key = int(-score * 100) if (is_longest_chunk or text_len >= long_threshold) else int(score * 100)
            return (
                0,
                0,
                int(is_avoided(node)),
                int(node.active_count),
                int(measured_ranks.get(str(node.id), 0)),
                int(score_key),
                f"{int(node.priority):06d}_{node.last_latency_ms:012.2f}_{node.id}",
            )

        gpu_sort_key = modal_pack_key

        cpu_sort_key = lambda n: (is_avoided(n), n.active_count, n.priority, n.last_latency_ms)

        buckets["gpu_ram"].sort(key=gpu_sort_key)
        buckets["gpu_ssd"].sort(key=gpu_sort_key)
        buckets["cpu_ram"].sort(key=cpu_sort_key)
        buckets["cpu_ssd"].sort(key=cpu_sort_key)

        has_non_modal_idle_gpu = any(
            n.has_gpu and not getattr(n, "is_modal", False) and n.active_count < n.max_concurrent
            for n in available
        )
        has_modal_burst = any(
            getattr(n, "is_modal", False) and getattr(n, "routing_mode", "burst_only") == "burst_only"
            for n in available
        )

        ordered_nodes: List[TTSNode] = []
        for tier_key in current_order:
            ordered_nodes.extend(buckets.get(tier_key, []))

        # primary_gpu モードの Modal GPU (gpu_ssd) がデフォルト Tier 順で cpu_ram より後ろに沈まないよう繰り上げ
        if (
            buckets.get("cpu_ram")
            and "cpu_ram" in current_order
            and "gpu_ssd" in current_order
            and current_order.index("cpu_ram") < current_order.index("gpu_ssd")
        ):
            primary_modals = [
                n for n in buckets.get("gpu_ssd", [])
                if getattr(n, "is_modal", False) and getattr(n, "routing_mode", "burst_only") == "primary_gpu"
            ]
            if primary_modals:
                primary_set = set(id(n) for n in primary_modals)
                rebuilt: List[TTSNode] = []
                inserted = False
                cpu_ram_set = set(id(n) for n in buckets["cpu_ram"])
                for n in ordered_nodes:
                    if id(n) in primary_set:
                        continue
                    if not inserted and id(n) in cpu_ram_set:
                        rebuilt.extend(primary_modals)
                        inserted = True
                    rebuilt.append(n)
                ordered_nodes = rebuilt

        # 自宅 GPU が全ビジー/停止中で burst_only Modal が利用可能なら、
        # 満杯ビジーな自宅 GPU や自宅 CPU より空いている Modal を優先する
        # (ただし自宅 GPU に空きがある間は burst_only Modal は自宅 GPU の後ろのまま $0 維持)
        if has_modal_burst and not has_non_modal_idle_gpu:
            modal_gpu = [n for n in ordered_nodes if getattr(n, "is_modal", False)]
            non_modal_busy_gpu = [n for n in ordered_nodes if n.has_gpu and not getattr(n, "is_modal", False)]
            non_modal_cpu = [n for n in ordered_nodes if not n.has_gpu and not getattr(n, "is_modal", False)]
            modal_gpu.sort(key=modal_pack_key)
            ordered_nodes = modal_gpu + non_modal_busy_gpu + non_modal_cpu
        return ordered_nodes

    def estimate_node_ms(self, node: TTSNode, text_len: int) -> float:
        """ノード×エンジンの単発合成時間 (ms) を推定 (同じ長さの文の実測があればその中央値、なければ推定式)"""
        try:
            profile = latency_profiler.get_or_create(node, engine_name=self.engine_name)
            chars = max(1, int(text_len))
            measured = profile.measured_ms(chars)
            return float(measured if measured is not None else profile.estimate(chars))
        except Exception:
            return 0.0

    def _clone_penalty_ms_for(self, node: TTSNode, available: Optional[List[TTSNode]] = None) -> float:
        """クローン実行中ホストへ +300ms ペナルティ (別ホストに代替非 Modal GPU がある場合のみ適用)"""
        if not is_voice_clone_host_busy(getattr(node, "url", "")):
            return 0.0
        pool_nodes = available if available is not None else self.nodes
        has_alt_gpu = any(
            n is not node
            and n.has_gpu
            and not getattr(n, "is_modal", False)
            and n.is_available
            and not is_voice_clone_host_busy(getattr(n, "url", ""))
            for n in pool_nodes
        )
        return VOICE_CLONE_COEXIST_PENALTY_MS if has_alt_gpu else 0.0

    def predict_eta_ms(self, node: TTSNode, text_len: int) -> float:
        """今このノードに投入した場合の完了予測 (ms)。エンジンは実質直列 (CPU 実測) とみなし、処理中見込みを前に積む"""
        return (
            node.pending_est_ms
            + float(getattr(node, "cold_start_penalty_ms", 0.0))
            + self.estimate_node_ms(node, text_len)
        )

    def _earliest_finish_candidates(self, available: List[TTSNode], model_name: Optional[str]) -> List[TTSNode]:
        """モデルをRAMに保持するノードがあればそれに限定 (SSDロードの見積り外れを避ける)"""
        if model_name:
            in_ram = [n for n in available if n.has_model_in_ram(model_name)]
            if in_ram:
                if all(n.semaphore.locked() for n in in_ram):
                    # RAM 保持ノードが満杯のときは、非 Modal GPU(SSD) および起動済みサーバーレスへのあふれも候補に含める
                    return in_ram + [
                        n for n in available
                        if n not in in_ram
                        and (
                            (n.has_gpu and not getattr(n, "is_modal", False))
                            or (getattr(n, "is_modal", False) and not is_cold_node(n))
                        )
                    ]
                return in_ram
        return available

    def _select_earliest_finish_node(
        self,
        available: List[TTSNode],
        text_len: int,
        model_name: Optional[str] = None,
    ) -> Optional[TTSNode]:
        """完了予測最短ノードを選定する (空き自宅GPU優先ガード & burst_only Modal 保護 + パッキング)"""
        cands = self._earliest_finish_candidates(available, model_name)
        if not cands:
            return None

        def _is_burst_modal(node: TTSNode) -> bool:
            return bool(getattr(node, "is_modal", False) and getattr(node, "routing_mode", "burst_only") == "burst_only")

        # 1. 空きの非 Modal GPU（または primary_gpu Modal）が 1 台以上存在するなら最優先 (burst_only Modal は起こさない)
        idle_preferred_gpus = [
            n for n in cands
            if n.has_gpu
            and not _is_burst_modal(n)
            and n.active_count == 0
            and n.pending_est_ms <= 0.0
            and not n.semaphore.locked()
        ]
        if idle_preferred_gpus:
            return min(idle_preferred_gpus, key=lambda n: (self.predict_eta_ms(n, text_len) + self._clone_penalty_ms_for(n, available=cands), n.priority))

        # 2. 空き自宅 GPU が無いとき、利用可能な Modal 群があるなら自宅 CPU より Modal をパッキング優先消費
        available_modals = [
            n for n in cands
            if getattr(n, "is_modal", False) and not n.semaphore.locked()
        ]
        # もし自宅 GPU がビジーだが非 Modal GPU の枠がまだ残っている場合はそちらを先に評価
        other_free_gpus = [
            n for n in cands
            if n.has_gpu and not _is_burst_modal(n) and not n.semaphore.locked()
        ]
        if other_free_gpus:
            return min(other_free_gpus, key=lambda n: (self.predict_eta_ms(n, text_len) + self._clone_penalty_ms_for(n, available=cands), n.priority))
        if available_modals:
            # コールド起動待ちが ETA を大きく悪化させる場合は自宅 CPU の方も候補に残す
            warm_modals = [n for n in available_modals if not is_cold_node(n)]
            if warm_modals:
                return min(
                    warm_modals,
                    key=lambda n: (
                        0 if getattr(n, "routing_mode", "burst_only") == "primary_gpu" else 1,
                        n.active_count,
                        n.priority,
                        n.id,
                    ),
                )

        # 3. 従来の全候補 ETA 比較 (burst_only Modal しかない/全ビジー時は自宅 GPU 群を優先)
        idle_gpus = [
            n for n in cands
            if n.has_gpu and n.active_count == 0 and n.pending_est_ms <= 0.0 and not n.semaphore.locked()
        ]
        pool_cands = [n for n in cands if n.has_gpu] if idle_gpus else cands
        return min(pool_cands, key=lambda n: (self.predict_eta_ms(n, text_len) + self._clone_penalty_ms_for(n, available=cands), n.priority))

    def peek_earliest_finish(
        self,
        text_len: int,
        model_name: Optional[str] = None,
        guild_id: Optional[Any] = None
    ) -> Tuple[Optional[TTSNode], float]:
        """完了予測が最短のノードと予測時間 (ms) をロック取得なしで参照 (先頭パーツ計画・Preroll 推定用)"""
        available = self._filter_available_nodes(model_name, guild_id)
        best = self._select_earliest_finish_node(available, text_len, model_name=model_name)
        if not best:
            return None, 0.0
        return best, self.predict_eta_ms(best, text_len)

    def _filter_available_nodes(self, model_name: Optional[str], guild_id: Optional[Any]) -> List[TTSNode]:
        target_gid_str = str(guild_id).strip() if guild_id is not None else None
        available: List[TTSNode] = []
        for n in self.nodes:
            if not n.is_available or not is_node_allowed_now(n):
                continue
            if not n.supports_model(self.engine_name, model_name):
                continue
            ex_gid = getattr(n, "exclusive_guild_id", None)
            if ex_gid:
                if target_gid_str and target_gid_str == str(ex_gid):
                    available.append(n)
            else:
                available.append(n)
        return self._prefer_loaded_voice(self._exclude_cold_nodes(available), model_name)

    def peek_best_node(
        self,
        is_longest_chunk: bool = True,
        model_name: Optional[str] = None,
        guild_id: Optional[Any] = None
    ) -> Optional[TTSNode]:
        """現在オンラインで利用可能な最優先候補ノードをロック取得なしで参照 (Adaptive Preroll 推定用)"""
        target_gid_str = str(guild_id).strip() if guild_id is not None else None
        available: List[TTSNode] = []
        for n in self.nodes:
            if not n.is_available or not is_node_allowed_now(n):
                continue
            if not n.supports_model(self.engine_name, model_name):
                continue
            ex_gid = getattr(n, "exclusive_guild_id", None)
            if ex_gid:
                if target_gid_str and target_gid_str == str(ex_gid):
                    available.append(n)
            else:
                available.append(n)
        if not available:
            return None
        ordered = self._order_available_nodes(
            self._prefer_loaded_voice(self._exclude_cold_nodes(available), model_name),
            is_longest_chunk=is_longest_chunk, model_name=model_name,
        )
        return ordered[0] if ordered else None

    async def acquire_node(
        self,
        timeout: float = 6.0,
        text_len: int = 0,
        is_longest_chunk: bool = False,
        model_name: Optional[str] = None,
        guild_id: Optional[Any] = None,
        prefer_earliest_finish: bool = False,
        avoid_nodes: Optional[Set[str]] = None,
        style_id: Optional[int] = None
    ) -> Optional[NodeLease]:
        """
        エンジン毎の動的 4段階 Tier ルーティング (WebUIでエンジン毎に優先順位を設定可能)
        - デフォルト: GPU+RAMDisk -> CPU+RAMDisk -> GPU+SSD -> CPU+SSD
        - avoid_nodes: 同一発話内で別チャンクが割り当て済みのノード (分散ロードバランシング)
        - style_id: 指定時、そのスタイルを持たないと分かっているノードを除外 (VOICEVOX / SHAREVOX)
        - 全ノードがビジーの場合は空くまで最大 timeout 秒待機
        """
        now_ts = time.time()
        eng_key = self.engine_name.lower()
        current_order = get_tier_routing_order(eng_key)

        # 1. オンデマンド遠隔起動のトリガー判定
        # 既に上位GPUノードが稼働中で空きスロットがある場合は、停止中の下位CPUノードへ無駄な遠隔起動を送らない
        target_gid_check = str(guild_id).strip() if guild_id is not None else None
        has_idle_gpu_node = any(
            n.is_available
            and is_node_allowed_now(n)
            and not is_cold_node(n)
            and n.has_gpu
            and not n.semaphore.locked()
            and n.supports_model(self.engine_name, model_name)
            and n.supports_style(style_id)
            and (not getattr(n, "exclusive_guild_id", None) or (target_gid_check and target_gid_check == str(n.exclusive_guild_id)))
            for n in self.nodes
        )
        has_any_available_node = any(
            n.is_available
            and is_node_accessible(n, guild_id)
            and not is_cold_node(n)
            and n.supports_model(self.engine_name, model_name)
            and n.supports_style(style_id)
            for n in self.nodes
        )

        candidates_to_start = []
        for n in self.nodes:
            ex_gid = getattr(n, "exclusive_guild_id", None)
            if ex_gid and (not target_gid_check or target_gid_check != str(ex_gid)):
                continue
            if (
                n.enabled
                and not getattr(n, "is_ws", False)
                and str(n.url).startswith("http")
                and not n.is_available
                and not n.draining
                and n.is_agent_reachable
                and n.supports_model(self.engine_name, model_name)
                and n.supports_style(style_id)
            ):
                # 既に稼働中ノード（特に空きGPU）がある場合、下位CPUノードは起こさない
                if not n.has_gpu and (has_idle_gpu_node or has_any_available_node):
                    continue
                candidates_to_start.append(n)

        if candidates_to_start:
            def get_node_tier_rank(node: TTSNode) -> int:
                in_ram = node.has_model_in_ram(model_name) if model_name else bool(node.specs.get("ram_models") or node.specs.get("is_ramdisk"))
                tier_key = ("gpu" if node.has_gpu else "cpu") + "_" + ("ram" if in_ram else "ssd")
                try:
                    return current_order.index(tier_key)
                except ValueError:
                    return 99

            candidates_to_start.sort(key=lambda n: (get_node_tier_rank(n), n.priority))
            # GPU候補が起動待ちにいる場合はまずGPU候補のみ起動する
            gpu_start_cands = [n for n in candidates_to_start if n.has_gpu]
            effective_start_cands = gpu_start_cands if gpu_start_cands else candidates_to_start[:1]
            for n in effective_start_cands:
                if now_ts - getattr(n, "last_start_attempt", 0.0) > 15.0:
                    n.last_start_attempt = now_ts
                    asyncio.create_task(n.try_remote_start(voice=model_name))

        start = time.time()
        marked_demand_ids: Set[str] = set()
        while time.time() - start < timeout:
            # ギルド専用ノード (exclusive_guild_id) および保有モデルのフィルタリング
            filtered_nodes = []
            target_gid_str = str(guild_id).strip() if guild_id is not None else None
            for n in self.nodes:
                if not n.is_available or not is_node_allowed_now(n):
                    continue
                ex_gid = getattr(n, "exclusive_guild_id", None)
                # モデル保有判定（ボランティア機等の未保有モデルへのリクエスト送出を完全防止）
                if not (n.supports_model(self.engine_name, model_name) and n.supports_style(style_id)):
                    if (
                        self.engine_name.lower() == "coeiroink"
                        and model_name
                        and not has_idle_gpu_node
                        and getattr(n, "is_modal", False)
                        and not getattr(n, "budget_paused", False)
                        and not n.supports_model(self.engine_name, model_name)
                        and n.id not in marked_demand_ids
                        and (not ex_gid or (target_gid_str and target_gid_str == str(ex_gid)))
                    ):
                        if hasattr(n, "mark_model_demand"):
                            n.mark_model_demand()
                        marked_demand_ids.add(n.id)
                    continue
                if ex_gid:
                    # 特定ギルド専用ノード: リクエストのギルドIDと一致する場合のみ許可
                    if target_gid_str and target_gid_str == str(ex_gid):
                        filtered_nodes.append(n)
                else:
                    # 全体共有ノード: 全リクエストに提供可能
                    filtered_nodes.append(n)

            available = self._exclude_cold_nodes(filtered_nodes)
            if len(available) < len(filtered_nodes) and not any(
                n.has_gpu and not is_cold_node(n) and not n.semaphore.locked() for n in available
            ):
                # あふれ始めたときは裏で /ping 起動 (180s 待機) を開始
                self.kick_cold_nodes(guild_id, model_name, style_id=style_id)
            if not available:
                # 起動試行中またはタイムアウト内にクールダウン復帰する条件一致ノードが1台も無ければ無駄に待たず即座にフォールバック
                deadline_ts = start + timeout
                can_recover = False
                for n in self.nodes:
                    if not n.enabled or n.draining or not is_node_allowed_now(n):
                        continue
                    if not (n.supports_model(self.engine_name, model_name) and n.supports_style(style_id)):
                        continue
                    ex_gid = getattr(n, "exclusive_guild_id", None)
                    if ex_gid and (not target_gid_str or target_gid_str != str(ex_gid)):
                        continue
                    if n in candidates_to_start:
                        can_recover = True
                        break
                    if 0 < getattr(n, "unhealthy_until", 0.0) <= deadline_ts:
                        can_recover = True
                        break
                if not can_recover:
                    break
                await asyncio.sleep(0.1)
                continue

            available = self._prefer_loaded_voice(available, model_name)

            # 先頭パーツ: 空き枠優先ではなく完了予測最短ノードへ (空き GPU 優先ガード付き)
            if prefer_earliest_finish:
                best = self._select_earliest_finish_node(available, text_len, model_name=model_name)
                if not best:
                    await asyncio.sleep(0.03)
                    continue
                try:
                    await asyncio.wait_for(best.semaphore.acquire(), timeout=0.05)
                    best.active_count += 1
                    best.total_requests += 1
                    if avoid_nodes is not None and getattr(best, "machine_name", None):
                        avoid_nodes.add(best.machine_name)
                    return NodeLease(self, best, text_len=text_len, model_name=model_name)
                except asyncio.TimeoutError:
                    continue  # 50ms ごとに再評価 (他ノードの予測が下回れば乗り換え)

            ordered_nodes = self._order_available_nodes(
                available,
                text_len=text_len,
                is_longest_chunk=is_longest_chunk,
                model_name=model_name,
                avoid_nodes=avoid_nodes
            )
            if avoid_nodes and ordered_nodes:
                logger.debug(
                    f"🔀 [{self.engine_name} Anti-Affinity] Avoiding={avoid_nodes} | "
                    f"Candidate => {ordered_nodes[0].machine_name}"
                )
            else:
                logger.debug(
                    f"🎯 [{self.engine_name} Dynamic Routing] model={model_name or 'any'} | "
                    f"Candidate => {ordered_nodes[0].machine_name if ordered_nodes else 'None'}"
                )

            # 1. 即座に空いているノードを最優先で確保
            for node in ordered_nodes:
                if not node.semaphore.locked():
                    try:
                        await asyncio.wait_for(node.semaphore.acquire(), timeout=0.01)
                        node.active_count += 1
                        node.total_requests += 1
                        if avoid_nodes is not None and getattr(node, "machine_name", None):
                            avoid_nodes.add(node.machine_name)
                        return NodeLease(self, node, text_len=text_len, model_name=model_name)
                    except asyncio.TimeoutError:
                        continue

            # 2. 全ノードがビジーの場合:
            # タイムアウトの残り時間に余裕がある場合 (残り > 0.4s) は、最優先Tierノードのセマフォ解放を待つ
            elapsed = time.time() - start
            remaining = timeout - elapsed
            if ordered_nodes and remaining > 0.4:
                best_cand = ordered_nodes[0]
                wait_time = min(0.2, max(0.01, remaining - 0.3))
                try:
                    await asyncio.wait_for(best_cand.semaphore.acquire(), timeout=wait_time)
                    best_cand.active_count += 1
                    best_cand.total_requests += 1
                    if avoid_nodes is not None and getattr(best_cand, "machine_name", None):
                        avoid_nodes.add(best_cand.machine_name)
                    return NodeLease(self, best_cand, text_len=text_len, model_name=model_name)
                except asyncio.TimeoutError:
                    pass
            elif ordered_nodes:
                best_cand = ordered_nodes[0]
                wait_time = min(0.1, max(0.01, timeout - (time.time() - start)))
                try:
                    await asyncio.wait_for(best_cand.semaphore.acquire(), timeout=wait_time)
                    best_cand.active_count += 1
                    best_cand.total_requests += 1
                    if avoid_nodes is not None and getattr(best_cand, "machine_name", None):
                        avoid_nodes.add(best_cand.machine_name)
                    return NodeLease(self, best_cand, text_len=text_len, model_name=model_name)
                except asyncio.TimeoutError:
                    pass

            await asyncio.sleep(0.03)

        logger.warning(f"⚠️ [NodePool] All nodes for '{self.engine_name}' are busy or unavailable (timeout={timeout}s).")
        return None

    @staticmethod
    def _is_node_in_ram(node: TTSNode, model_name: Optional[str] = None) -> bool:
        """Tier 判定用の RAM 常駐判定 (モデル指定時はそのモデル、未指定時はノードに常駐モデルがあるか)"""
        if model_name:
            return node.has_model_in_ram(model_name)
        return bool(node.specs.get("ram_models") or node.specs.get("is_ramdisk") or node.specs.get("in_ramdisk"))

    def node_tier(self, node: TTSNode) -> Tuple[str, int]:
        """このエンジンの現在の Tier 順における (tier_key, 順位 1〜4)。ルーティングと同じ判定を使う"""
        tier_key = ("gpu" if node.has_gpu else "cpu") + "_" + ("ram" if self._is_node_in_ram(node) else "ssd")
        order = get_tier_routing_order(self.engine_name.lower())
        rank = order.index(tier_key) + 1 if tier_key in order else 0
        return tier_key, rank

    def get_status(self) -> List[Dict[str, Any]]:
        """全ノードの健全性と統計情報を取得 (エンジン別の Tier を付与)"""
        result = []
        for n in self.nodes:
            d = n.to_dict()
            d["tier_key"], d["tier_rank"] = self.node_tier(n)
            result.append(d)
        return result

    async def close(self) -> None:
        """プール内の全ノードのHTTPセッション・接続リソースを安全に解放"""
        for node in self.nodes:
            await node.close()
