"""
Modal サーバーレス GPU ノードアダプタ (ModalServerlessNode)
- TTSNode を継承し、TTSNodePool と完全互換
- 1 往復統合エンドポイント (/tts) + wav_gzip (compresslevel=1) + Keep-Alive 接続再利用
- Mecari 事前計算クエリ (precomputed_query / prosodyDetail) 完全透過
- 安全係数付き推定 GPU 稼働秒数・月額予算オートブレーカー (既定 $28.0 / 月)
- scale_to_zero = True (定期ヘルスチェック・ハートビートタイムアウト・通常プリウォーム対象外)
"""

import asyncio
import gzip
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse

import aiohttp

from src.config import TTSNodeConfig
from src.tts.base import EngineScopedTTSError, TTSConnectionError, TTSError, UnsupportedStyleError
from src.tts.node_pool import TTSNode
from src.utils.alert_service import (
    CATEGORY_WORKER,
    SEVERITY_WARNING,
    alert_service,
)
from src.utils.async_task import safe_create_task

logger = logging.getLogger(__name__)

# Modal サーバーレス GPU 単価 ($/秒、2026-12 時点の公式価格)
MODAL_GPU_RATES_PER_SEC: Dict[str, float] = {
    "T4": 0.000150,
    "L4": 0.000206,
    "A10G": 0.000275,
}
# GPU とは別に課金される CPU・メモリの分を含めて多めに見積もる係数
MODAL_SAFETY_MULTIPLIER: float = 1.25

# 未起動コンテナの起動待ち。初回はモデル読み込みとスナップショット作成で数分かかることがある
MODAL_BOOT_TIMEOUT_SECONDS: float = 180.0
DEFAULT_COLD_START_MS: float = 30000.0
# 連続失敗時の隔離時間 (起動し続けるだけで課金されるため段階的に延ばす)
FAILURE_BACKOFF_SECONDS = (25.0, 60.0, 180.0, 600.0, 1800.0)
BOOT_FAILURE_COOLDOWN_SECONDS: float = 600.0
ENGINE_MISSING_COOLDOWN_SECONDS: float = 1800.0
DRAIN_TIMEOUT_SECONDS: float = 60.0
ALLOWED_MODAL_GPUS = frozenset(MODAL_GPU_RATES_PER_SEC.keys())
ALLOWED_MODAL_ENGINES = ("voicevox", "coeiroink", "sharevox")
DEFAULT_MODAL_ENGINES = ["voicevox", "coeiroink"]
DEFAULT_MONTHLY_BUDGET_USD: float = 28.0
ALLOWED_ROUTING_MODES = frozenset({"burst_only", "primary_gpu"})
ALLOWED_SYNC_MODES = frozenset({"all", "pinned"})

# https://<subdomain>.modal.run のみ許可 (userinfo・ポート・パス・SSRF 完全遮断)
_MODAL_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9\-]*[a-z0-9])?)*\.modal\.run$")


def current_utc_year_month() -> str:
    """UTC 基準の YYYY-MM 文字列を返却 (Modal 無料枠リセット基準と一致)"""
    return datetime.now(timezone.utc).strftime("%Y-%m")


def validate_modal_endpoint_url(url: str) -> bool:
    """Modal エンドポイント URL を厳格検証 (SSRF / CWE-918 防護)"""
    if not url or not isinstance(url, str):
        return False
    raw = url.strip()
    if len(raw) > 256 or any(ch.isspace() for ch in raw):
        return False
    try:
        parsed = urlparse(raw)
    except Exception:
        return False
    if parsed.scheme.lower() != "https":
        return False
    if parsed.username or parsed.password or parsed.port is not None:
        return False
    if parsed.query or parsed.fragment:
        return False
    host = (parsed.hostname or "").lower()
    if not host or ".." in host or not _MODAL_HOST_RE.match(host):
        return False
    # パスは空または / のみ
    if parsed.path not in ("", "/"):
        return False
    return True


def _parse_pitch_scale(pitch: str) -> float:
    """Azure 互換パーセント表記 ('+10%', '-5%') を pitchScale (-0.15 〜 0.15) に変換"""
    try:
        cleaned = str(pitch).replace("%", "").replace("+", "").strip()
        val = float(cleaned)
        return max(-0.15, min(0.15, val / 100.0))
    except (ValueError, TypeError):
        return 0.0


class ModalServerlessNode(TTSNode):
    """Modal サーバーレス GPU 上の相乗り推論コンテナを表すノード"""

    def __init__(
        self,
        worker_record: Dict[str, Any],
        db: Optional[Any] = None,
        on_budget_exceeded: Optional[Callable[["ModalServerlessNode"], Awaitable[None]]] = None,
        priority: int = 40,
    ):
        worker_id = str(worker_record["worker_id"]).strip()
        endpoint_url = str(worker_record.get("endpoint_url") or "").strip().rstrip("/")
        max_containers = max(1, min(3, int(worker_record.get("max_containers") or 1)))
        # 1 コンテナあたり同時実行は 2 枠まで許容 (パッキング優先消費)。コンテナ側は 1 件ずつ処理するが、
        # 往復の半分以上は通信のため、2 件目を先に送っておくほうが速い (実測: 2 件同時でも中央値の増加は約 50〜80ms。
        # コンテナ側で 2 件同時処理を許可しても増加は約 40ms でほぼ変わらない)
        max_concurrent = max(1, min(4, max_containers * 2))
        enabled = bool(worker_record.get("enabled", True))
        gpu_type = str(worker_record.get("gpu_type") or "T4").upper()
        if gpu_type not in ALLOWED_MODAL_GPUS:
            gpu_type = "T4"

        config = TTSNodeConfig(
            id=f"modal_{worker_id}",
            url=endpoint_url or f"https://{worker_id}.invalid.modal.run",
            priority=priority,
            max_concurrent=max_concurrent,
            enabled=enabled,
        )
        specs = {
            "gpu": True,
            "gpu_name": f"Modal {gpu_type}",
            "engine_running": True,
            "engine_healthy": True,
            "is_direct_reachable": True,
            "ram_models": [],
            "is_ramdisk": False,
        }
        label = str(worker_record.get("label") or worker_record.get("app_name") or worker_id).strip()
        super().__init__(config, specs=specs, hostname=label)

        self.is_modal: bool = True
        self.is_ws: bool = False
        self.scale_to_zero: bool = True

        self.worker_id: str = worker_id
        self.discord_user_id: int = int(worker_record.get("discord_user_id") or 0)
        self.owner_name: str = str(worker_record.get("owner_name") or "")
        self.label: str = label
        self.is_admin_worker: bool = bool(worker_record.get("is_admin_worker", False))
        self.app_name: str = str(worker_record.get("app_name") or "")
        self.endpoint_url: str = endpoint_url
        # シークレット類はメモリ内のみ保持し to_dict() / repr() には一切出力しない
        self._proxy_key: str = str(worker_record.get("proxy_key") or "")
        self._proxy_secret: str = str(worker_record.get("proxy_secret") or "")

        raw_engines = worker_record.get("engines")
        if isinstance(raw_engines, list):
            self.supported_engines: List[str] = [
                str(e).strip().lower()
                for e in raw_engines
                if str(e).strip().lower() in ALLOWED_MODAL_ENGINES
            ]
        else:
            self.supported_engines = list(DEFAULT_MODAL_ENGINES)

        self.synced_models: List[str] = self._usable_models(worker_record) or []
        self.coeiroink_sync_mode: str = str(worker_record.get("coeiroink_sync_mode") or "all")
        self.gpu_type: str = gpu_type
        self.scaledown_seconds: int = max(20, min(300, int(worker_record.get("scaledown_seconds") or 90)))
        self.max_containers: int = max_containers
        routing_mode = str(worker_record.get("routing_mode") or "burst_only").strip().lower()
        self.routing_mode: str = routing_mode if routing_mode in ALLOWED_ROUTING_MODES else "burst_only"
        self.monthly_budget_usd: float = max(1.0, float(worker_record.get("monthly_budget_usd") or DEFAULT_MONTHLY_BUDGET_USD))
        self.auto_resume_monthly: bool = bool(worker_record.get("auto_resume_monthly", True))
        # 試聴や事前生成にも使うか (課金が増えるため既定では使わない)
        self.allow_background: bool = bool(worker_record.get("allow_background", False))
        ex_gid = worker_record.get("exclusive_guild_id")
        self.exclusive_guild_id: Optional[str] = str(ex_gid).strip() if ex_gid else None

        self.status: str = str(worker_record.get("status") or "registered")
        self.budget_paused: bool = bool(worker_record.get("usage_budget_paused", False)) or self.status == "budget_paused"
        self.est_gpu_seconds: float = float(worker_record.get("est_gpu_seconds") or 0.0)
        self.est_cost_usd: float = float(worker_record.get("est_cost_usd") or 0.0)
        raw_api_metered = worker_record.get("api_metered_cost_usd")
        self.api_metered_cost_usd: Optional[float] = float(raw_api_metered) if raw_api_metered is not None else None
        raw_api_billed = worker_record.get("api_billed_cost_usd")
        self.api_billed_cost_usd: Optional[float] = float(raw_api_billed) if raw_api_billed is not None else None
        raw_api_credits = worker_record.get("api_credits_usd")
        self.api_credits_usd: Optional[float] = float(raw_api_credits) if raw_api_credits is not None else None
        self.est_delta_since_sync_usd: float = float(worker_record.get("est_delta_since_sync_usd") or 0.0)
        self.api_synced_at: Optional[str] = worker_record.get("api_synced_at")
        self.request_count: int = int(worker_record.get("request_count") or 0)
        self.usage_year_month: str = str(worker_record.get("usage_year_month") or current_utc_year_month())

        self._warm_until_monotonic: float = 0.0
        # コンテナごとの [最後の要求の終了時刻, 課金済み時刻] (同時に動いた台数分を計上する)
        self._billing_slots: List[List[float]] = []
        self._last_synth_monotonic: float = 0.0
        self._pending_model_demand_monotonic: float = 0.0
        self._cold_start_ms: float = DEFAULT_COLD_START_MS
        self._consecutive_failures: int = 0
        self._engine_failures: Dict[str, int] = {}
        self._engine_unhealthy_until: Dict[str, float] = {}
        self._warmup_task: Optional[asyncio.Task] = None
        self._billing_lock = asyncio.Lock()
        self._db = db
        self._on_budget_exceeded = on_budget_exceeded
        self._http_session: Optional[aiohttp.ClientSession] = None
        self.last_heartbeat = time.time()
        self.is_healthy = True

    def __repr__(self) -> str:
        return (
            f"ModalServerlessNode(id={self.id!r}, worker_id={self.worker_id!r}, "
            f"gpu={self.gpu_type!r}, mode={self.routing_mode!r}, status={self.status!r})"
        )

    @property
    def has_gpu(self) -> bool:
        return True

    @property
    def is_external(self) -> bool:
        return True

    @property
    def is_agent_reachable(self) -> bool:
        return False

    @property
    def supports_precomputed_query(self) -> bool:
        return True

    @property
    def is_warm(self) -> bool:
        return time.monotonic() < self._warm_until_monotonic

    @property
    def cold_start_penalty_ms(self) -> float:  # type: ignore[override]
        return 0.0 if self.is_warm else self._cold_start_ms

    def mark_model_demand(self) -> None:
        """自宅 GPU 空き無し時に未保有 COEIROINK モデルの需要が発生したことを記録"""
        self._pending_model_demand_monotonic = time.monotonic()

    def work_activity_marker(self) -> float:
        """自動更新の重複検査に用いる直近の仕事/需要マーカー"""
        return max(self._last_synth_monotonic, self._pending_model_demand_monotonic)

    def is_idle_after_work(self, now_mono: Optional[float] = None, grace_seconds: float = 20.0) -> bool:
        """仕事で起こされた後（またはモデル需要発生後）にスリープへ戻り落ち着いているか"""
        now = time.monotonic() if now_mono is None else float(now_mono)
        if self.active_count > 0 or (self._warmup_task is not None and not self._warmup_task.done()):
            return False
        if self._last_synth_monotonic > 0.0:
            return (now - self._last_synth_monotonic) >= (float(self.scaledown_seconds) + float(grace_seconds))
        if self._pending_model_demand_monotonic > 0.0:
            return (now - self._pending_model_demand_monotonic) >= 5.0
        return False

    @staticmethod
    def _usable_models(worker_record: Dict[str, Any]) -> Optional[List[str]]:
        """稼働中コンテナで使える COEIROINK モデル (同期済みでも再デプロイ前のものは含めない)"""
        raw = worker_record.get("deployed_models")
        if not isinstance(raw, list):
            raw = worker_record.get("synced_models")
        if not isinstance(raw, list):
            return None
        return [str(m).strip().lower() for m in raw if str(m).strip()]

    @property
    def is_available(self) -> bool:
        # ハートビートを送らないノードなので is_healthy では判定せず、隔離時間が過ぎたら再試行を許す
        if not self.enabled or self.draining:
            return False
        if self.budget_paused or self.status != "deployed":
            return False
        if not validate_modal_endpoint_url(self.endpoint_url):
            return False
        if not self._proxy_key or not self._proxy_secret:
            return False
        if time.time() < self.unhealthy_until:
            return False
        return True

    @property
    def machine_name(self) -> str:
        scope = f" [専用: {self.exclusive_guild_id}]" if self.exclusive_guild_id else ""
        prefix = "Volunteer-" if not self.is_admin_worker else ""
        return f"{prefix}Modal-{self.gpu_type} ({self.label}){scope}"

    @property
    def short_label(self) -> str:
        engines_str = ",".join(self.supported_engines).upper()
        scope = " [専用]" if self.exclusive_guild_id else ""
        return f"{self.machine_name} [Serverless/{engines_str}]{scope}"

    @property
    def summary_label(self) -> str:
        scope = " [専用]" if self.exclusive_guild_id else ""
        return f"{self.machine_name} [Modal]{scope}"

    def supports_model(self, engine: str, model_name: Optional[str]) -> bool:
        eng = str(engine or "").strip().lower()
        if eng not in self.supported_engines:
            return False
        if time.time() < self._engine_unhealthy_until.get(eng, 0.0):
            return False
        if eng != "coeiroink" or not model_name:
            return True
        if not self.synced_models:
            # 同期済みリストが空の場合はビルトイン話者のみ or 未同期として安全側に False
            return False
        return self._match_coeiroink_model_identifier(model_name, self.synced_models)

    async def _get_http_session(self) -> aiohttp.ClientSession:
        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None

        if (
            self._http_session is None
            or self._http_session.closed
            or (curr_loop is not None and getattr(self._http_session, "_loop", None) is not curr_loop)
        ):
            if self._http_session and not self._http_session.closed:
                try:
                    await self._http_session.close()
                except Exception:
                    pass
            connector = aiohttp.TCPConnector(limit=8, keepalive_timeout=120.0)
            self._http_session = aiohttp.ClientSession(connector=connector)
        return self._http_session

    @staticmethod
    def _backoff_seconds(failures: int) -> float:
        return FAILURE_BACKOFF_SECONDS[min(max(1, failures), len(FAILURE_BACKOFF_SECONDS)) - 1]

    def mark_success(self, latency_ms: float = 0.0) -> None:
        self._consecutive_failures = 0
        super().mark_success(latency_ms)

    def mark_failed(
        self,
        cooldown_seconds: float = 25.0,
        reason: str = "",
        details: Optional[str] = None,
        engine_name: Optional[str] = None,
    ) -> None:
        """ノード全体の失敗。連続するほど隔離を延ばし、時間が過ぎれば自動で再試行する"""
        if time.time() >= self.unhealthy_until:
            self._consecutive_failures += 1
        super().mark_failed(
            cooldown_seconds=max(cooldown_seconds, self._backoff_seconds(self._consecutive_failures)),
            reason=reason,
            details=details,
            engine_name=engine_name,
        )

    def mark_engine_failed(self, engine_name: str, reason: str = "", cooldown_seconds: Optional[float] = None) -> None:
        """1 エンジンだけを一時的に外す (相乗りしているほかのエンジンは使い続ける)"""
        eng = str(engine_name or "").strip().lower()
        now = time.time()
        if now >= self._engine_unhealthy_until.get(eng, 0.0):
            self._engine_failures[eng] = self._engine_failures.get(eng, 0) + 1
        self.failed_requests += 1
        cooldown = cooldown_seconds if cooldown_seconds else self._backoff_seconds(self._engine_failures.get(eng, 1))
        self._engine_unhealthy_until[eng] = max(self._engine_unhealthy_until.get(eng, 0.0), now + cooldown)
        logger.warning(f"⚠️ [Modal] '{self.label}' の {eng.upper()} を {cooldown:.0f} 秒外します: {reason[:300]}")

    async def drain_and_close(self, timeout: float = DRAIN_TIMEOUT_SECONDS) -> None:
        """プールから外した後、処理中の要求が終わるのを待って閉じる"""
        deadline = time.monotonic() + timeout
        while self.active_count > 0 and time.monotonic() < deadline:
            await asyncio.sleep(0.2)
        await self.close()

    async def close(self) -> None:
        if self._warmup_task is not None and not self._warmup_task.done():
            self._warmup_task.cancel()
        if self._http_session and not self._http_session.closed:
            try:
                await self._http_session.close()
            except Exception:
                pass
            self._http_session = None
        await super().close()

    def _auth_headers(self) -> Dict[str, str]:
        return {
            "Modal-Key": self._proxy_key,
            "Modal-Secret": self._proxy_secret,
            "Content-Type": "application/json",
        }

    def update_from_record(self, worker_record: Dict[str, Any]) -> None:
        """WebUI での設定更新をメモリ上のノードへ即時反映"""
        if "label" in worker_record and worker_record["label"]:
            self.label = str(worker_record["label"]).strip()
            self.hostname = self.label
        if "is_admin_worker" in worker_record:
            self.is_admin_worker = bool(worker_record["is_admin_worker"])
        if "enabled" in worker_record:
            self.enabled = bool(worker_record["enabled"])
        if "engines" in worker_record and isinstance(worker_record["engines"], list):
            self.supported_engines = [
                str(e).strip().lower()
                for e in worker_record["engines"]
                if str(e).strip().lower() in ALLOWED_MODAL_ENGINES
            ]
        usable_models = self._usable_models(worker_record)
        if usable_models is not None:
            self.synced_models = usable_models
        if "gpu_type" in worker_record:
            gt = str(worker_record["gpu_type"]).upper()
            if gt in ALLOWED_MODAL_GPUS:
                self.gpu_type = gt
                self.specs["gpu_name"] = f"Modal {gt}"
        if "scaledown_seconds" in worker_record:
            self.scaledown_seconds = max(20, min(300, int(worker_record["scaledown_seconds"])))
        if "routing_mode" in worker_record:
            rm = str(worker_record["routing_mode"]).strip().lower()
            if rm in ALLOWED_ROUTING_MODES:
                self.routing_mode = rm
        if "monthly_budget_usd" in worker_record:
            self.monthly_budget_usd = max(1.0, float(worker_record["monthly_budget_usd"]))
        if "auto_resume_monthly" in worker_record:
            self.auto_resume_monthly = bool(worker_record["auto_resume_monthly"])
        if "allow_background" in worker_record:
            self.allow_background = bool(worker_record["allow_background"])
        if "exclusive_guild_id" in worker_record:
            ex_gid = worker_record["exclusive_guild_id"]
            self.exclusive_guild_id = str(ex_gid).strip() if ex_gid else None
        if "status" in worker_record and worker_record["status"]:
            self.status = str(worker_record["status"])
            self.budget_paused = self.status == "budget_paused"
        if "endpoint_url" in worker_record and worker_record["endpoint_url"]:
            self.endpoint_url = str(worker_record["endpoint_url"]).strip().rstrip("/")
            self.url = self.endpoint_url
        if "proxy_key" in worker_record and worker_record["proxy_key"]:
            self._proxy_key = str(worker_record["proxy_key"])
        if "proxy_secret" in worker_record and worker_record["proxy_secret"]:
            self._proxy_secret = str(worker_record["proxy_secret"])
        if "max_containers" in worker_record:
            self.max_containers = max(1, min(3, int(worker_record["max_containers"])))
            self.set_max_concurrent(min(4, self.max_containers * 2))
            if len(self._billing_slots) > self.max_containers:
                # 縮小時は課金済み終了時刻の遅いスロットを優先保持
                self._billing_slots.sort(key=lambda s: s[1], reverse=True)
                self._billing_slots = self._billing_slots[: self.max_containers]

    @property
    def effective_cost_usd(self) -> float:
        """公式 Billing API 実額同期済なら (実額 + 同期後の推定増分)、未同期なら推定累計額を返す"""
        if self.api_metered_cost_usd is not None:
            return self.api_metered_cost_usd + self.est_delta_since_sync_usd
        return self.est_cost_usd

    @property
    def billing_source(self) -> str:
        return "api_hybrid" if self.api_metered_cost_usd is not None else "estimated"

    async def apply_billing_sync(self, sync_result: Dict[str, Any]) -> bool:
        """公式 billing summary の同期結果をメモリへ反映し、上限到達時は即座にブレーカーを発動する"""
        async with self._billing_lock:
            now_ym = current_utc_year_month()
            self.roll_month(now_ym)
            if sync_result.get("api_metered_cost_usd") is not None:
                self.api_metered_cost_usd = float(sync_result["api_metered_cost_usd"])
            if sync_result.get("api_billed_cost_usd") is not None:
                self.api_billed_cost_usd = float(sync_result["api_billed_cost_usd"])
            if sync_result.get("api_credits_usd") is not None:
                self.api_credits_usd = float(sync_result["api_credits_usd"])
            self.est_delta_since_sync_usd = float(sync_result.get("est_delta_since_sync_usd") or 0.0)
            self.api_synced_at = sync_result.get("api_synced_at") or self.api_synced_at
            if (not self.budget_paused) and self.effective_cost_usd >= self.monthly_budget_usd:
                await self._trigger_budget_breaker(now_ym)
                return True
            return False

    def roll_month(self, year_month: str) -> bool:
        """月が替わっていたら当月の利用額を 0 から数え直す"""
        if year_month == self.usage_year_month:
            return False
        self.usage_year_month = year_month
        self.est_gpu_seconds = 0.0
        self.est_cost_usd = 0.0
        self.api_metered_cost_usd = None
        self.api_billed_cost_usd = None
        self.api_credits_usd = None
        self.est_delta_since_sync_usd = 0.0
        self.api_synced_at = None
        self.request_count = 0
        self._billing_slots.clear()
        return True

    async def roll_month_locked(self, year_month: str) -> bool:
        """_billing_lock を取得して安全に月替わりリセットを実行"""
        async with self._billing_lock:
            return self.roll_month(year_month)

    def _consume_billing_window(self, start: float, end: float) -> float:
        """要求 [start, end] で新たに課金される秒数。重なった要求は別コンテナとして数える"""
        window_end = end + float(self.scaledown_seconds)
        free = [s for s in self._billing_slots if s[0] <= start]
        if free:
            slot = max(free, key=lambda s: s[1])
        elif len(self._billing_slots) < self.max_containers:
            slot = [0.0, 0.0]
            self._billing_slots.append(slot)
        else:
            slot = min(self._billing_slots, key=lambda s: s[0])
        delta = max(0.0, window_end - max(start, slot[1]))
        slot[0] = max(slot[0], end)
        slot[1] = max(slot[1], window_end)
        return delta

    def _bill_aborted(self, req_start_mono: float, was_warm: bool) -> None:
        """取り消した要求もコンテナは動くため、費用だけ計上する (呼び出し側の取り消しを妨げない)"""
        safe_create_task(
            self._record_billing_window(req_start_mono, time.monotonic(), synth_ms=0.0, mark_warm=was_warm),
            name=f"modal_bill_aborted_{self.worker_id}",
        )

    async def _record_billing_window(
        self,
        req_start_mono: float,
        req_end_mono: float,
        synth_ms: float,
        mark_warm: bool = True,
    ) -> None:
        """
        scaledown_window 込みの連続稼働課金窓を差分集計し、
        安全係数付きで DB へ永続記録。月額予算上限到達時は即座にオートブレーカーを発動する。
        """
        async with self._billing_lock:
            now_ym = current_utc_year_month()
            self.roll_month(now_ym)
            delta_sec = self._consume_billing_window(req_start_mono, req_end_mono)
            req_inc = 1 if synth_ms > 0.0 else 0
            if mark_warm:
                self._warm_until_monotonic = max(
                    self._warm_until_monotonic,
                    req_end_mono + max(5.0, float(self.scaledown_seconds) - 5.0),
                )
            self._last_synth_monotonic = max(self._last_synth_monotonic, req_end_mono)

            rate = MODAL_GPU_RATES_PER_SEC.get(self.gpu_type, MODAL_GPU_RATES_PER_SEC["T4"])
            delta_cost = delta_sec * rate * MODAL_SAFETY_MULTIPLIER

            if self._db is not None and hasattr(self._db, "record_modal_usage"):
                try:
                    usage = await self._db.record_modal_usage(
                        worker_id=self.worker_id,
                        year_month=now_ym,
                        delta_gpu_seconds=delta_sec,
                        delta_cost_usd=delta_cost,
                        synth_ms=synth_ms,
                    )
                    self.est_gpu_seconds = float(usage.get("est_gpu_seconds", self.est_gpu_seconds + delta_sec))
                    self.est_cost_usd = float(usage.get("est_cost_usd", self.est_cost_usd + delta_cost))
                    if usage.get("api_metered_cost_usd") is not None:
                        self.api_metered_cost_usd = float(usage["api_metered_cost_usd"])
                    self.est_delta_since_sync_usd = float(usage.get("est_delta_since_sync_usd", self.est_delta_since_sync_usd + delta_cost))
                    self.request_count = int(usage.get("request_count", self.request_count + req_inc))
                except Exception as e:
                    logger.warning(f"⚠️ [Modal] Failed to persist usage for {self.worker_id}: {e}")
                    self.est_gpu_seconds += delta_sec
                    self.est_cost_usd += delta_cost
                    self.est_delta_since_sync_usd += delta_cost
                    self.request_count += req_inc
            else:
                self.est_gpu_seconds += delta_sec
                self.est_cost_usd += delta_cost
                self.est_delta_since_sync_usd += delta_cost
                self.request_count += req_inc

            if (not self.budget_paused) and self.effective_cost_usd >= self.monthly_budget_usd:
                await self._trigger_budget_breaker(now_ym)

    async def _trigger_budget_breaker(self, year_month: str) -> None:
        """予算上限到達時の即時停止 (プール切り離し + DB 記録 + アプリ停止 + 通知)"""
        self.budget_paused = True
        self.status = "budget_paused"
        eff_cost = self.effective_cost_usd
        logger.warning(
            f"🛑 [Modal Budget Breaker] Worker '{self.worker_id}' ({self.label}) reached "
            f"${eff_cost:.4f} >= ${self.monthly_budget_usd:.2f} in {year_month} ({self.billing_source}). Auto-pausing."
        )
        if self._db is not None and hasattr(self._db, "mark_modal_budget_paused"):
            try:
                await self._db.mark_modal_budget_paused(self.worker_id, year_month)
            except Exception as e:
                logger.warning(f"Failed to mark modal budget paused in DB: {e}")
        try:
            alert_service.notify(
                title="Modal 月額予算上限に到達（自動停止）",
                message=(
                    f"Modal ワーカー `{self.label}` の消費額が `${eff_cost:.2f}` に達し、"
                    f"上限 `${self.monthly_budget_usd:.2f}` を超えたため自動停止しました。"
                    + ("\n翌月1日 UTC 0:00 に自動復帰します。" if self.auto_resume_monthly else "")
                ),
                category=CATEGORY_WORKER,
                severity=SEVERITY_WARNING,
                node_name=self.machine_name,
                engine_name=",".join(self.supported_engines).upper(),
            )
        except Exception:
            pass
        if self._on_budget_exceeded is not None:
            try:
                safe_create_task(self._on_budget_exceeded(self), name=f"modal_budget_stop_{self.worker_id}")
            except Exception as e:
                logger.warning(f"Failed to schedule budget stop callback for {self.worker_id}: {e}")

    async def warmup_ping(self) -> bool:
        """VC 入室時等の事前ウォームアップ (primary_gpu モードのみ許可し burst_only は起こさない)"""
        if self.routing_mode != "primary_gpu" or not self.is_available:
            return False
        return await self._ensure_warm("VC 参加")

    def kick_cold_start(self, reason: str) -> bool:
        """未起動なら裏で起動を始める (ルーティングのあふれ時用。待たない)"""
        if self.is_warm or not self.is_available:
            return False
        if self._warmup_task is not None and not self._warmup_task.done():
            return False
        self._warmup_task = safe_create_task(self._boot(reason), name=f"modal_boot_{self.worker_id}")
        return True

    async def _ensure_warm(self, reason: str) -> bool:
        if self.is_warm:
            return True
        if self._warmup_task is None or self._warmup_task.done():
            self._warmup_task = safe_create_task(self._boot(reason), name=f"modal_boot_{self.worker_id}")
        return bool(await asyncio.shield(self._warmup_task))

    async def _boot(self, reason: str) -> bool:
        """/ping でコンテナを起動し、使えるエンジンを確認する。結果は必ずログに残す"""
        if not validate_modal_endpoint_url(self.endpoint_url):
            return False
        logger.info(f"⏳ [Modal Warmup] '{self.label}' の起動を開始しました ({reason})。")
        req_start = time.monotonic()
        failure = ""
        app_responded = False
        try:
            session = await self._get_http_session()
            timeout = aiohttp.ClientTimeout(total=MODAL_BOOT_TIMEOUT_SECONDS, connect=5.0)
            async with session.get(f"{self.endpoint_url}/ping", headers=self._auth_headers(), timeout=timeout) as resp:
                if resp.status == 200:
                    app_responded = True
                    try:
                        self._apply_ping_result(await resp.json())
                    except (ValueError, aiohttp.ClientError):
                        pass
                else:
                    failure = f"HTTP {resp.status}: {(await resp.text())[:200]}"
        except asyncio.CancelledError:
            self._bill_aborted(req_start, False)
            raise
        except asyncio.TimeoutError:
            failure = f"{MODAL_BOOT_TIMEOUT_SECONDS:.0f} 秒以内に起動しませんでした"
        except Exception as e:
            failure = f"{type(e).__name__}: {e}"

        req_end = time.monotonic()
        elapsed = req_end - req_start
        if elapsed >= 3.0 or app_responded:
            # 接続拒否など即時の失敗はコンテナが動いていないので計上しない
            await self._record_billing_window(req_start, req_end, synth_ms=0.0, mark_warm=app_responded)
        if app_responded:
            if elapsed >= 3.0:
                self._cold_start_ms = min(MODAL_BOOT_TIMEOUT_SECONDS, elapsed) * 1000.0
            self.mark_success()
            logger.info(f"⚡ [Modal Warmup] '{self.label}' pre-warmed ({elapsed:.2f}s, {reason}).")
            return True
        logger.warning(f"⚠️ [Modal Warmup] '{self.label}' の起動に失敗しました ({elapsed:.1f}s, {reason}): {failure}")
        self.mark_failed(cooldown_seconds=BOOT_FAILURE_COOLDOWN_SECONDS, reason=f"Modal 起動失敗: {failure}")
        return False

    def _apply_ping_result(self, data: Any) -> None:
        """/ping が報告した正常エンジンを回復させ、起動失敗エンジンを外す"""
        if not isinstance(data, dict):
            return
        healthy_engines = data.get("engines")
        if isinstance(healthy_engines, list):
            for eng in healthy_engines:
                ek = str(eng or "").strip().lower()
                self._engine_failures.pop(ek, None)
                self._engine_unhealthy_until.pop(ek, None)
        failed = data.get("failed_engines")
        if isinstance(failed, dict):
            for eng, msg in failed.items():
                self.mark_engine_failed(str(eng), f"コンテナ内で起動していません: {msg}", ENGINE_MISSING_COOLDOWN_SECONDS)

    async def synthesize(
        self,
        engine: str,
        text: str,
        voice_name: str,
        pitch: str = "0%",
        speed: float = 1.0,
        timeout_seconds: float = 15.0,
        query_data: Optional[Dict[str, Any]] = None,
        prosody_detail: Optional[List[Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> bytes:
        """1 往復統合 /tts エンドポイントを呼び出し、wav_gzip を展開して WAV バイト列を返却"""
        if self.budget_paused or self.status != "deployed":
            raise TTSConnectionError(f"Modal worker '{self.label}' is paused (budget limit or stopped).")
        if not validate_modal_endpoint_url(self.endpoint_url):
            raise TTSConnectionError(f"Modal worker '{self.label}' has an invalid endpoint URL.")

        eng = str(engine).strip().lower()
        if eng not in self.supported_engines:
            raise TTSError(f"Modal worker '{self.label}' does not support engine '{eng}'.")

        payload: Dict[str, Any] = {
            "engine": eng,
            "text": text,
            "voice_name": str(voice_name),
            "pitch": _parse_pitch_scale(pitch),
            "speed": max(0.5, min(2.0, float(speed))),
            "format": "wav_gzip",
        }
        if query_data is not None and eng in ("voicevox", "sharevox"):
            payload["precomputed_query"] = query_data
        if prosody_detail is not None and eng == "coeiroink":
            payload["prosody_detail"] = prosody_detail
        if pre_phoneme_length is not None:
            payload["pre_phoneme_length"] = float(pre_phoneme_length)
        if post_phoneme_length is not None:
            payload["post_phoneme_length"] = float(post_phoneme_length)

        eff_timeout = max(float(timeout_seconds), 10.0 if self.is_warm else 60.0)
        req_timeout = aiohttp.ClientTimeout(total=eff_timeout, connect=5.0)
        session = await self._get_http_session()
        target_url = f"{self.endpoint_url}/tts"

        req_start = time.monotonic()
        was_warm = self.is_warm
        try:
            async with session.post(target_url, json=payload, headers=self._auth_headers(), timeout=req_timeout) as resp:
                if resp.status == 200:
                    body = await resp.read()
                    req_end = time.monotonic()
                    fmt = (resp.headers.get("X-Audio-Format") or "").lower()
                    if fmt == "wav_gzip" or (len(body) >= 2 and body[0] == 0x1F and body[1] == 0x8B):
                        wav_bytes = await asyncio.to_thread(gzip.decompress, body)
                    else:
                        wav_bytes = body
                    if len(wav_bytes) < 44:
                        # 空 WAV は失敗扱い (成功リクエスト数 +1 しない)
                        safe_create_task(
                            self._record_billing_window(req_start, req_end, synth_ms=0.0),
                            name=f"modal_bill_empty_{self.worker_id}",
                        )
                        raise EngineScopedTTSError(f"Modal worker '{self.label}' returned empty WAV ({len(wav_bytes)} bytes).")
                    # TTFS 短縮: warm 状態とインメモリ予算を即時更新し、DB 永続化は非同期で実行
                    self._warm_until_monotonic = max(
                        self._warm_until_monotonic,
                        req_end + max(5.0, float(self.scaledown_seconds) - 5.0),
                    )
                    self._last_synth_monotonic = max(self._last_synth_monotonic, req_end)
                    safe_create_task(
                        self._record_billing_window(req_start, req_end, synth_ms=(req_end - req_start) * 1000.0),
                        name=f"modal_bill_{self.worker_id}",
                    )
                    self.last_heartbeat = time.time()
                    self._engine_failures.pop(eng, None)
                    self._engine_unhealthy_until.pop(eng, None)
                    return wav_bytes

                err_text = (await resp.text())[:300]
                if resp.status in (401, 403):
                    raise TTSConnectionError(f"Modal authentication failed (HTTP {resp.status}) on '{self.label}'.")
                if "modal-http" in err_text.lower():
                    # アプリ停止中など、コンテナに届く前に Modal 側が返したエラー
                    raise TTSConnectionError(f"Modal endpoint HTTP {resp.status} on '{self.label}': {err_text}")
                # ここから先はコンテナが応答している: 費用を計上し、未保有スタイル/失敗エンジンを適切に切り分け
                safe_create_task(
                    self._record_billing_window(req_start, time.monotonic(), synth_ms=0.0),
                    name=f"modal_bill_err_{self.worker_id}",
                )
                if resp.status == 404 and (
                    resp.headers.get("X-Unsupported-Style") == "1"
                    or "unsupported_style" in err_text.lower()
                ):
                    raise UnsupportedStyleError(f"Modal worker '{self.label}' does not have style '{voice_name}' for {eng}.")
                if resp.status in (400, 404, 422, 502, 503):
                    raise EngineScopedTTSError(
                        f"Modal synthesis error HTTP {resp.status} on '{self.label}': {err_text}",
                        cooldown_seconds=ENGINE_MISSING_COOLDOWN_SECONDS if resp.status == 503 else None,
                    )
                raise TTSConnectionError(f"Modal synthesis HTTP {resp.status} on '{self.label}': {err_text}")
        except asyncio.CancelledError:
            self._bill_aborted(req_start, was_warm)
            raise
        except asyncio.TimeoutError:
            self._bill_aborted(req_start, was_warm)
            raise TTSConnectionError(f"Modal synthesis timed out on '{self.label}' after {eff_timeout:.1f}s")
        except aiohttp.ClientConnectorError as e:
            raise TTSConnectionError(f"Modal network error on '{self.label}': {type(e).__name__}: {e}")
        except aiohttp.ClientError as e:
            self._bill_aborted(req_start, was_warm)
            raise TTSConnectionError(f"Modal network error on '{self.label}': {type(e).__name__}: {e}")

    def to_dict(self) -> Dict[str, Any]:
        """WebUI 向け安全なステータス辞書 (トークン・シークレットは絶対に返さない)"""
        d = super().to_dict()
        d["connection_type"] = "modal"
        d["is_modal"] = True
        d["scale_to_zero"] = True
        d["is_volunteer"] = not self.is_admin_worker
        d["worker_id"] = self.worker_id
        d["owner_name"] = self.owner_name
        d["label"] = self.label
        d["gpu_type"] = self.gpu_type
        d["scaledown_seconds"] = self.scaledown_seconds
        d["routing_mode"] = self.routing_mode
        d["supported_engines"] = list(self.supported_engines)
        d["synced_models_count"] = len(self.synced_models)
        d["is_warm"] = self.is_warm
        d["status"] = self.status
        d["budget_paused"] = self.budget_paused
        d["monthly_budget_usd"] = round(self.monthly_budget_usd, 2)
        d["est_cost_usd"] = round(self.est_cost_usd, 4)
        d["effective_cost_usd"] = round(self.effective_cost_usd, 4)
        d["api_metered_cost_usd"] = round(self.api_metered_cost_usd, 4) if self.api_metered_cost_usd is not None else None
        d["api_billed_cost_usd"] = round(self.api_billed_cost_usd, 4) if self.api_billed_cost_usd is not None else None
        d["api_synced_at"] = self.api_synced_at
        d["billing_source"] = self.billing_source
        d["est_gpu_seconds"] = round(self.est_gpu_seconds, 1)
        d["auto_resume_monthly"] = self.auto_resume_monthly
        d["allow_background"] = self.allow_background
        d["exclusive_guild_id"] = self.exclusive_guild_id
        return d
