"""
ボランティア型分散ワーカー用 WebSocket ノードアダプタ (WSWorkerNode)
- TTSNode を継承し、TTSNodePool と完全互換
- 常時接続 WebSocket (WSS) 経由での音声合成リクエスト/レスポンス制御
- ゼロコピー・バイナリフレームによる超低遅延音声ストリーミング
"""

import asyncio
import time
import logging
import uuid
from dataclasses import asdict
from typing import Dict, Any, Optional, List, Set
from aiohttp import web

from src.config import TTSNodeConfig
from src.tts.base import TTSError, TTSConnectionError
from src.tts.node_pool import TTSNode
from src.tts.protocols.worker_protocol import (
    SynthesizeRequest,
    HeartbeatMessage
)

logger = logging.getLogger(__name__)

class WSWorkerNode(TTSNode):
    """
    WebSocket 双方向通信で接続されたボランティア Worker ノード
    ポート開放不要 (NAT/ルーター内からのアウトバウンド接続) でプールに参加
    """

    def __init__(
        self,
        node_id: str,
        node_name: str,
        ws: web.WebSocketResponse,
        supported_engines: List[str],
        capacity: int = 2,
        specs: Optional[Dict[str, Any]] = None,
        priority: int = 50,
        exclusive_guild_id: Optional[str] = None,
        supported_models: Optional[Dict[str, List[str]]] = None
    ):
        config = TTSNodeConfig(
            id=node_id,
            url=f"ws://{node_id}",  # 仮想URL
            priority=priority,
            max_concurrent=max(1, capacity),
            enabled=True
        )
        super().__init__(config, specs=specs, hostname=node_name)
        self.is_ws: bool = True
        self.ws: web.WebSocketResponse = ws
        self.supported_engines: List[str] = [e.lower() for e in supported_engines]
        self.turned_off_engines: Set[str] = set()  # WebUI の設定で使わないエンジン (該当のプールには入れない)
        self.exclusive_guild_id: Optional[str] = str(exclusive_guild_id).strip() if exclusive_guild_id else None
        self.supported_models: Dict[str, List[str]] = {
            str(k).lower(): [str(m).lower().strip() for m in v]
            for k, v in (supported_models or {}).items()
        }
        self.pending_requests: Dict[str, asyncio.Future] = {}
        self._chunk_buffers: Dict[str, bytearray] = {}
        # 接続時のトークン種別で確定 (個人トークン = ボランティア / 共有トークン + Agent トンネル = クラスタ)
        self.is_volunteer: bool = True
        self.owner_user_id: Optional[int] = None
        self.owner_name: str = ""
        self.token_id: Optional[str] = None
        self.last_heartbeat = time.time()
        self.is_healthy = True
        self.engine_running = True

    @property
    def machine_name(self) -> str:
        """UI/ログ用マシン表示"""
        gpu = self.specs.get("gpu_name") or ("GPU" if self.specs.get("gpu") else "CPU")
        gpu_clean = str(gpu).replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
        scope = f" [専用: {self.exclusive_guild_id}]" if self.exclusive_guild_id else ""
        prefix = "Volunteer-" if self.is_volunteer else ""
        return f"{prefix}{self.hostname} ({gpu_clean}){scope}"

    @property
    def short_label(self) -> str:
        engines_str = ",".join(self.supported_engines).upper()
        scope = f" [専用]" if self.exclusive_guild_id else ""
        return f"{self.machine_name} [WS/{engines_str}]{scope}"

    @property
    def summary_label(self) -> str:
        scope = f" [専用]" if self.exclusive_guild_id else ""
        return f"{self.machine_name} [WS]{scope}"

    @property
    def is_external(self) -> bool:
        return True

    @property
    def supports_precomputed_query(self) -> bool:
        return bool((self.specs or {}).get("supports_precomputed_query", False))

    @property
    def is_available(self) -> bool:
        """WebSocket 接続中かつ生存しているか"""
        if self.ws.closed:
            return False
        if not self.enabled or self.draining:
            return False
        if not self.is_healthy:
            return False
        if time.time() < self.unhealthy_until:
            return False
        # 直近45秒以内にハートビート受信があるか
        if time.time() - self.last_heartbeat > 45.0:
            return False
        eng_st = self.specs.get("engine_status")
        if isinstance(eng_st, dict) and self.supported_engines:
            if not any(eng_st.get(e, True) is not False for e in self.supported_engines):
                return False
        return True

    def update_from_heartbeat(self, msg: HeartbeatMessage):
        """ハートビート情報からスペック・負荷・死活・保有モデルを更新 (クールダウン隔離期間を遵守)"""
        now = time.time()
        self.last_heartbeat = now
        if msg.engine_status:
            self.specs["engine_status"] = msg.engine_status
        eng_st = self.specs.get("engine_status")
        any_engine_ok = True
        if isinstance(eng_st, dict) and self.supported_engines:
            any_engine_ok = any(eng_st.get(e, True) is not False for e in self.supported_engines)
        if not self.is_healthy and now >= self.unhealthy_until and any_engine_ok:
            self.is_healthy = True
            self.unhealthy_until = 0.0
        self.specs["cpu_percent"] = msg.cpu_percent
        self.specs["memory_percent"] = msg.memory_percent
        self.specs["active_tasks"] = msg.active_tasks
        self.specs["uptime_sec"] = msg.uptime_sec
        if msg.supported_models:
            self.update_supported_models(msg.supported_models)

    def update_supported_models(self, models: Optional[Dict[str, List[str]]]) -> None:
        """保有モデル・話者UUID一覧を更新"""
        if models is not None:
            self.supported_models = {
                str(k).lower(): [str(m).lower().strip() for m in v]
                for k, v in models.items()
            }

    def supports_model(self, engine: str, model_name: Optional[str]) -> bool:
        """
        指定されたエンジンおよびモデル（話者UUID等）をこのノードが保有しているか判定
        - エンジン自体が非対応なら False
        - model_name が指定されていない場合は、エンジンが対応していれば True
        - COEIROINK 等でモデル一覧が申告されている場合は、UUIDが一致するか厳密判定
        """
        eng = engine.lower()
        if eng not in self.supported_engines:
            return False
        eng_st = self.specs.get("engine_status")
        if isinstance(eng_st, dict) and eng_st.get(eng) is False:
            return False

        if not model_name:
            return True

        models = self.supported_models.get(eng)
        if models is None:
            # モデル申告がない場合 (古いワーカーや未検出時): 後方互換のため True
            return True

        # 空リストが明示的に申告されている場合はモデルなしのため False
        if len(models) == 0:
            return False

        req = str(model_name).lower().strip()
        # UUID_StyleId (例: d312d0fb-d38d-434e-825d-cbcbfd105ad0_0) の場合は UUID 部分を抽出
        uuid_part = req.split("_")[0]

        for m in models:
            if m == req or m == uuid_part:
                return True

        # COEIROINK ディレクトリ名 <-> UUID 相互マッピング照合もサポート
        if eng == "coeiroink" and self._match_coeiroink_model_identifier(model_name, models):
            return True

        return False

    def to_dict(self) -> Dict[str, Any]:
        """WebUIステータス用辞書"""
        d = super().to_dict()
        d["is_volunteer"] = self.is_volunteer
        d["owner_name"] = self.owner_name if self.is_volunteer else ""
        d["connection_type"] = "websocket"
        d["supported_engines"] = self.supported_engines
        d["supported_models"] = self.supported_models
        return d

    async def synthesize(
        self,
        engine: str,
        text: str,
        voice_name: str,
        pitch: str = "0%",
        speed: float = 1.0,
        timeout_seconds: float = 8.0,
        chunk_index: int = 0,
        record_metrics: bool = False,
        query_data: Optional[Dict[str, Any]] = None,
        prosody_detail: Optional[List[Any]] = None,
        pre_phoneme_length: Optional[float] = None,
        post_phoneme_length: Optional[float] = None,
    ) -> bytes:
        """
        WebSocket を通じて Worker へ音声合成リクエストを送信し、
        バイナリ音声データを受信して返却する
        (NodeLease 経由時は NodeLease 側で統計・死活が一元記録されるため record_metrics=False とし二重計上を防ぐ)
        """
        if self.ws.closed:
            raise TTSConnectionError(f"Worker {self.id} WebSocket connection is closed")

        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bytes] = loop.create_future()
        self.pending_requests[req_id] = fut

        # pitch 文字列 ("+10%", "0%") を float に変換
        pitch_val = 0.0
        try:
            pitch_clean = str(pitch).replace("%", "").replace("+", "").strip()
            pitch_val = float(pitch_clean) / 100.0
        except Exception:
            pitch_val = 0.0

        use_precomputed = self.supports_precomputed_query
        req = SynthesizeRequest(
            req_id=req_id,
            chunk_index=chunk_index,
            engine=engine.lower(),
            speaker_id=voice_name,
            text=text,
            speed=speed,
            pitch=pitch_val,
            timeout_ms=int(timeout_seconds * 1000),
            query_data=query_data if use_precomputed else None,
            prosody_detail=prosody_detail if use_precomputed else None,
            pre_phoneme_length=pre_phoneme_length if use_precomputed else None,
            post_phoneme_length=post_phoneme_length if use_precomputed else None,
        )

        t0 = time.time()
        if record_metrics:
            self.total_requests += 1

        async def _send_cancel() -> None:
            try:
                if not self.ws.closed:
                    await self.ws.send_json({"type": "synthesize_cancel", "req_id": req_id})
            except Exception:
                pass

        try:
            payload = {k: v for k, v in asdict(req).items() if v is not None}
            await self.ws.send_json(payload)
            audio_data = await asyncio.wait_for(fut, timeout=timeout_seconds)
            latency_ms = (time.time() - t0) * 1000.0
            if record_metrics:
                self.mark_success(latency_ms)
            else:
                self.last_latency_ms = latency_ms
            return audio_data
        except asyncio.CancelledError:
            await _send_cancel()
            raise
        except asyncio.TimeoutError:
            if record_metrics:
                self.mark_failed(cooldown_seconds=20.0, reason=f"WS synthesis timeout ({timeout_seconds}s)", engine_name=engine)
            await _send_cancel()
            raise TTSConnectionError(f"Worker {self.id} timed out synthesizing text ({timeout_seconds}s)")
        except Exception as e:
            if record_metrics:
                self.mark_failed(cooldown_seconds=15.0, reason=str(e), engine_name=engine)
            raise
        finally:
            self.pending_requests.pop(req_id, None)
            self._chunk_buffers.pop(req_id, None)

    def on_binary_chunk(self, req_id: str, chunk_index: int, is_final: bool, payload: bytes):
        """ワーカーからバイナリ音声フレームを受信した際のディスパッチ (分割フレーム蓄積対応)"""
        fut = self.pending_requests.get(req_id)
        if not fut or fut.done():
            self._chunk_buffers.pop(req_id, None)
            return
        if not is_final:
            buf = self._chunk_buffers.setdefault(req_id, bytearray())
            buf.extend(payload)
            return
        buf = self._chunk_buffers.pop(req_id, None)
        if buf is not None:
            buf.extend(payload)
            fut.set_result(bytes(buf))
        else:
            fut.set_result(payload)

    def on_error(self, req_id: str, error_message: str):
        """ワーカーからのエラー通知ディスパッチ"""
        self._chunk_buffers.pop(req_id, None)
        fut = self.pending_requests.get(req_id)
        if fut and not fut.done():
            fut.set_exception(TTSError(f"Worker {self.id} error: {error_message}"))

    async def close(self):
        """ノード解放・接続切断"""
        # 未処理のリクエストを全てキャンセル
        for req_id, fut in list(self.pending_requests.items()):
            if not fut.done():
                fut.set_exception(TTSConnectionError("Node closed"))
        self.pending_requests.clear()
        self._chunk_buffers.clear()
        if not self.ws.closed:
            try:
                await self.ws.close()
            except Exception:
                pass
        await super().close()
