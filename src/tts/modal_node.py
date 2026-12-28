"""
Modal サーバーレス GPU ノードアダプタ (ModalServerlessNode)
- TTSNode を継承し、TTSNodePool と完全互換
- 1 往復統合エンドポイント (/tts) + wav_gzip (compresslevel=1) + Keep-Alive 接続再利用
- Mecari 事前計算クエリ (precomputed_query / prosodyDetail) 完全透過
- 安全係数 1.15x 付き推定 GPU 稼働秒数・月額予算オートブレーカー (既定 $28.0 / 月)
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
from src.tts.base import TTSConnectionError, TTSError
from src.tts.node_pool import TTSNode
from src.utils.alert_service import (
    CATEGORY_WORKER,
    SEVERITY_WARNING,
    alert_service,
)
from src.utils.async_task import safe_create_task

logger = logging.getLogger(__name__)

# Modal サーバーレス GPU 単価 ($/秒、us-east 基準)
MODAL_GPU_RATES_PER_SEC: Dict[str, float] = {
    "T4": 0.000164,
    "L4": 0.000222,
    "A10G": 0.000306,
}
MODAL_SAFETY_MULTIPLIER: float = 1.15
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
        # 1 コンテナあたり同時実行は 2 枠まで許容 (パッキング優先消費)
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

        raw_models = worker_record.get("synced_models")
        self.synced_models: List[str] = (
            [str(m).strip().lower() for m in raw_models if str(m).strip()]
            if isinstance(raw_models, list)
            else []
        )
        self.coeiroink_sync_mode: str = str(worker_record.get("coeiroink_sync_mode") or "all")
        self.gpu_type: str = gpu_type
        self.scaledown_seconds: int = max(20, min(300, int(worker_record.get("scaledown_seconds") or 90)))
        self.max_containers: int = max_containers
        routing_mode = str(worker_record.get("routing_mode") or "burst_only").strip().lower()
        self.routing_mode: str = routing_mode if routing_mode in ALLOWED_ROUTING_MODES else "burst_only"
        self.monthly_budget_usd: float = max(1.0, float(worker_record.get("monthly_budget_usd") or DEFAULT_MONTHLY_BUDGET_USD))
        self.auto_resume_monthly: bool = bool(worker_record.get("auto_resume_monthly", True))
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
        self._billed_until_monotonic: float = 0.0
        self._last_synth_monotonic: float = 0.0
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
    def is_available(self) -> bool:
        if not self.enabled or self.draining or not self.is_healthy:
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

    async def close(self) -> None:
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
        if "enabled" in worker_record:
            self.enabled = bool(worker_record["enabled"])
        if "engines" in worker_record and isinstance(worker_record["engines"], list):
            self.supported_engines = [
                str(e).strip().lower()
                for e in worker_record["engines"]
                if str(e).strip().lower() in ALLOWED_MODAL_ENGINES
            ]
        if "synced_models" in worker_record and isinstance(worker_record["synced_models"], list):
            self.synced_models = [str(m).strip().lower() for m in worker_record["synced_models"] if str(m).strip()]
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
            new_conc = max(1, min(4, self.max_containers * 2))
            if new_conc != self.max_concurrent:
                self.max_concurrent = new_conc
                self.semaphore = asyncio.Semaphore(new_conc)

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
            if sync_result.get("api_metered_cost_usd") is not None:
                self.api_metered_cost_usd = float(sync_result["api_metered_cost_usd"])
            if sync_result.get("api_billed_cost_usd") is not None:
                self.api_billed_cost_usd = float(sync_result["api_billed_cost_usd"])
            if sync_result.get("api_credits_usd") is not None:
                self.api_credits_usd = float(sync_result["api_credits_usd"])
            self.est_delta_since_sync_usd = float(sync_result.get("est_delta_since_sync_usd") or 0.0)
            self.api_synced_at = sync_result.get("api_synced_at") or self.api_synced_at
            self.usage_year_month = now_ym
            if (not self.budget_paused) and self.effective_cost_usd >= self.monthly_budget_usd:
                await self._trigger_budget_breaker(now_ym)
                return True
            return False

    async def _record_billing_window(self, req_start_mono: float, req_end_mono: float, synth_ms: float) -> None:
        """
        scaledown_window 込みの連続稼働課金窓を差分集計し、
        安全係数 1.15x 付きで DB へ永続記録。月額予算上限到達時は即座にオートブレーカーを発動する。
        """
        async with self._billing_lock:
            now_ym = current_utc_year_month()
            if now_ym != self.usage_year_month:
                self.usage_year_month = now_ym
                self.est_gpu_seconds = 0.0
                self.est_cost_usd = 0.0
                self.api_metered_cost_usd = None
                self.api_billed_cost_usd = None
                self.api_credits_usd = None
                self.est_delta_since_sync_usd = 0.0
                self.api_synced_at = None
                self.request_count = 0
                self._billed_until_monotonic = 0.0

            window_end = req_end_mono + float(self.scaledown_seconds)
            effective_start = max(req_start_mono, self._billed_until_monotonic)
            delta_sec = max(0.0, window_end - effective_start)
            self._billed_until_monotonic = max(self._billed_until_monotonic, window_end)
            self._warm_until_monotonic = req_end_mono + max(5.0, float(self.scaledown_seconds) - 5.0)
            self._last_synth_monotonic = req_end_mono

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
                    self.request_count = int(usage.get("request_count", self.request_count + 1))
                except Exception as e:
                    logger.warning(f"⚠️ [Modal] Failed to persist usage for {self.worker_id}: {e}")
                    self.est_gpu_seconds += delta_sec
                    self.est_cost_usd += delta_cost
                    self.est_delta_since_sync_usd += delta_cost
                    self.request_count += 1
            else:
                self.est_gpu_seconds += delta_sec
                self.est_cost_usd += delta_cost
                self.est_delta_since_sync_usd += delta_cost
                self.request_count += 1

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
        if self.is_warm:
            return True
        if not validate_modal_endpoint_url(self.endpoint_url):
            return False
        req_start = time.monotonic()
        try:
            session = await self._get_http_session()
            timeout = aiohttp.ClientTimeout(total=30.0, connect=5.0)
            async with session.get(f"{self.endpoint_url}/ping", headers=self._auth_headers(), timeout=timeout) as resp:
                if resp.status == 200:
                    req_end = time.monotonic()
                    self.last_heartbeat = time.time()
                    await self._record_billing_window(req_start, req_end, synth_ms=0.0)
                    logger.info(f"⚡ [Modal Warmup] '{self.label}' pre-warmed ({(req_end - req_start):.2f}s).")
                    return True
                logger.debug(f"[Modal Warmup] '{self.label}' returned HTTP {resp.status}.")
        except Exception as e:
            logger.debug(f"[Modal Warmup] '{self.label}' failed: {e}")
        return False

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

        eff_timeout = max(float(timeout_seconds), 10.0 if self.is_warm else 25.0)
        req_timeout = aiohttp.ClientTimeout(total=eff_timeout, connect=5.0)
        session = await self._get_http_session()
        target_url = f"{self.endpoint_url}/tts"

        req_start = time.monotonic()
        try:
            async with session.post(target_url, json=payload, headers=self._auth_headers(), timeout=req_timeout) as resp:
                if resp.status == 200:
                    body = await resp.read()
                    req_end = time.monotonic()
                    synth_ms = (req_end - req_start) * 1000.0
                    fmt = (resp.headers.get("X-Audio-Format") or "").lower()
                    if fmt == "wav_gzip" or (len(body) >= 2 and body[0] == 0x1F and body[1] == 0x8B):
                        wav_bytes = await asyncio.to_thread(gzip.decompress, body)
                    else:
                        wav_bytes = body
                    if len(wav_bytes) < 44:
                        raise TTSError(f"Modal worker '{self.label}' returned empty WAV ({len(wav_bytes)} bytes).")
                    self.last_heartbeat = time.time()
                    await self._record_billing_window(req_start, req_end, synth_ms=synth_ms)
                    return wav_bytes

                err_text = (await resp.text())[:300]
                if resp.status in (401, 403):
                    self.unhealthy_until = time.time() + 60.0
                    raise TTSConnectionError(f"Modal authentication failed (HTTP {resp.status}) on '{self.label}'.")
                if resp.status in (404, 422, 400):
                    raise TTSError(f"Modal synthesis error HTTP {resp.status} on '{self.label}': {err_text}")
                raise TTSConnectionError(f"Modal synthesis HTTP {resp.status} on '{self.label}': {err_text}")
        except asyncio.TimeoutError:
            raise TTSConnectionError(f"Modal synthesis timed out on '{self.label}' after {eff_timeout:.1f}s")
        except aiohttp.ClientError as e:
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
        d["exclusive_guild_id"] = self.exclusive_guild_id
        return d
